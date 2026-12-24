# Personal AI assistant ("Jarvis"): build specification

Version 5, December 2026. This document describes a working system, built and tested in an earlier session, in enough detail to rebuild it from scratch. Where it says "the current build", it means that implementation. Section 10 lists what was never run against the real services.

## 0. How to use this document

- Sections 1 to 5 say **what** to build: the vision, the owner's environment, the architecture, and the requirements. Requirement IDs (FR-..., NFR-...) are for traceability in code comments, tests, and commit messages.
- Sections 6 to 8 say **how** it was built: the models and providers, every module, the settings, the services, and the security model. Treat them as a strong default, not a cage. Where you find a better approach that still meets every requirement, take it and record why.
- Section 9 lists the projects whose designs and methods were studied, and what was taken from each. No source code was copied from any of them; everything is original, apart from ordinary library dependencies.
- Section 11 is the acceptance checklist.
- The owner's personal files (profile, LaTeX resume, tailoring prompt, answer bank, settings) are supplied separately. Never hard-code personal data in the repository.
- Many named models, tools, and APIs are recent (2026). **Verify every external API against its official documentation before coding to it**, and keep each integration behind a small adapter, so a change in one place fixes it.

---

## 1. Vision and scope

### 1.1 The goal

A personal AI assistant in the spirit of Tony Stark's "Jarvis": it talks and listens, knows its owner, remembers what it's told, works on complex tasks in the background, tells its owner about things that matter as soon as they happen, and is reachable from every one of the owner's devices. It runs on the owner's own hardware. The everyday "brain" and most steps run on a local model. Paid cloud models are used only for the heavy, high-stakes work, such as tailoring each resume, where quality is worth paying for.

The assistant is a **core** that anything can plug into. Each skill it has is a **capability** (a plug-in). The first capability is a **job applier**: it finds jobs, filters and ranks them, tailors the owner's LaTeX resume to each, fills in applications, clears verification steps, learns the owner's answers, and submits only when every answer came from the owner's own data. The second is **research**: web answers with sources, and in-depth reports. More capabilities will follow.

### 1.2 Priorities, in order

When goals conflict, the earlier one wins:

1. **Never submit or say anything false.** No invented facts in resumes, answers, or replies; ask instead of guessing.
2. **Protect the owner's accounts and devices.** Nothing acts on an account without the owner's consent, and nothing outside the owner's devices can reach the assistant.
3. **Keep personal data on the owner's hardware.** Personal values never go to any model; cloud models see only what a task needs.
4. **Save the owner's time.** Instant answers, background work, proactive alerts, and answers learned once.
5. **Keep cost low.** Local models by default; paid models only where quality matters.

### 1.3 Out of scope, deliberately

- Solving CAPTCHAs, bypassing bot detection, or logging in to job boards (LinkedIn, Indeed) to scrape them.
- Public internet exposure (no Tailscale Funnel, no port forwarding).
- "Uncensored" or abliterated models (section 9.3).
- Acting on instructions found in web pages, emails, or postings. They are data, never commands.
- Approving applications by voice. Approval happens in the review screen, where the owner sees the form and the resume.

---

## 2. The owner's environment

| Item | Detail |
| --- | --- |
| Main machine | A Mac with Apple Silicon and 60 GB of unified memory. It runs everything: the local model, the voice server, background services, and SearXNG |
| Other devices | An iPhone and a Windows desktop PC. They are clients only, reaching the Mac over Tailscale |
| Accounts | An OpenAI API key (paid, for tailoring and as a backup brain); a Gmail account (IMAP app password, read-only use); a Tailscale account |
| Resume | A LaTeX resume and a tailoring prompt the owner wrote, with an ATS keyword target of 90 |
| Software | Homebrew, Python 3.12, llama.cpp, ffmpeg, MacTeX or BasicTeX, Google Chrome, OrbStack (or Docker Desktop) |

Folders on the Mac:
- `~/assistant`: the code, with its venv at `~/assistant/.venv`.
- `~/assistant-home`: the owner's settings, files, and records (`$ASSISTANT_HOME`). Updating the code never touches this folder.

---

## 3. System overview

### 3.1 Architecture

```
 You on the Mac ──────────────┐            You on the iPhone / PC / "Hey Siri, Ask Assistant"
 (click, Space, wake word)    │                       │  HTTPS, tailnet only, per-device key
                              ▼                       ▼
              ┌──────────── Voice server (127.0.0.1:8765) ─────────────┐
              │  page + API   speech-to-text   Kokoro TTS   wake word  │
              │  device auth   reports   push (brief)   watcher thread │
              └───────────────────────────┬────────────────────────────┘
                                          ▼
                    ┌────────────── Assistant core ───────────────┐
                    │ 1 dialog in progress?  2 yes/no pending?     │
                    │ 3 instant command (regex)?  4 brain (model)  │
                    │ → carry out: Reply | Confirm | Dialog | Task │
                    │ memory + memory.md, Hindsight recall, goals, │
                    │ task queue, triggers, brief, action log,     │
                    │ telemetry, redaction, model fallback lists   │
                    └──────┬───────────────┬───────────────┬───────┘
                           ▼               ▼               ▼
                 Job applier plug-in   Research plug-in   (future plug-ins)
                 (Playwright, IMAP,    (SearXNG, page
                  LaTeX, Streamlit)     reading, reports)
                           │               │
        Local: llama-server (Qwen4) :8080 · SearXNG :8090 · Hindsight :8888 · Streamlit review :8501
        Cloud (paid, heavy tasks only): OpenAI GPT-6.2 Sol (tailoring), GPT-6 Luna (fallback brain)
```

### 3.2 Processes on the Mac

All of these run at login, as LaunchAgents:

| Service | What runs | Port |
| --- | --- | --- |
| `com.assistant.llama` | `llama-server` with Qwen4-35B-A3B (KeepAlive) | 8080 |
| `com.assistant.voice` | `assistant voice --serve`: the voice server, the trigger watcher, and the weekly reflection (KeepAlive) | 8765 |
| `com.assistant.jobs` | `assistant jobs run --limit 10`, at 10:00, 14:00, and 18:00 | none |
| `com.assistant.brief` | `assistant brief`, at 08:30 | none |
| `com.assistant.hindsight` | `hindsight-api`, the learning server (KeepAlive) | 8888 (its UI on 9999) |

Two more services run outside the LaunchAgents:
- **SearXNG** runs as a container: `searxng/searxng`, with `--restart unless-stopped`, bound to `127.0.0.1:8090`.
- **Tailscale Serve** forwards `https://<mac>.<tailnet>.ts.net/` to `http://127.0.0.1:8765`, for tailnet members only.

### 3.3 The path of a request

1. The microphone records in the browser page, with endpointing (or the wake word starts it, or a Siri Shortcut sends text).
2. The voice server transcribes the audio on the Mac, with Parakeet.
3. The assistant core routes it. A dialog in progress gets it first, then a pending confirmation, then instant regex commands, and only then the **brain**. The brain is a model that picks one action from every capability's action list, given each capability's summary (counts and names, never personal data), relevant memories, goals, and recent turns. Secrets are stripped first.
4. Code carries out the action's result:
   - a `Reply` is spoken (short) and shown (rich);
   - a `Confirm` waits for a spoken yes;
   - a `Dialog` takes over the conversation, locally;
   - a `Task` runs in the background queue and reports when done.
5. Replies reach the page. Kokoro speaks them sentence by sentence, the page listens again if the assistant asked something, and talking over it stops the speech.

---

## 4. Functional requirements

### FR-A: Conversation and voice

- **FR-A1. Push to talk.** Click the microphone or press Space to talk. Recording stops by itself after a pause: 300 ms of calibration to learn the room's noise, then 1.2 s of quiet after speech. It also gives up after 7 s with no speech, and stops at 30 s at most. Esc stops speech and listening.
- **FR-A2. Speech recognition on the Mac.** Parakeet (MLX) on Apple Silicon, with ffmpeg; Whisper (faster-whisper) as the fallback. Typing always works, even with no speech engine installed.
- **FR-A3. Spoken replies in a natural voice.** Kokoro (MLX) on the Mac, made one sentence at a time, with the next sentence prepared while the current one plays. The Mac's built-in voices are the fallback, for the whole reply or for any sentence Kokoro fails on.
- **FR-A4. Separate spoken and screen text.** Every reply has a short spoken version and a richer screen version: "- " lists, **bold**, and links to `https://` pages or to `/artifacts/` reports. All of it is escaped before rendering.
- **FR-A5. Follow-up listening.** After the assistant asks something (a confirmation, a dialog question, a clarification), the page listens again on its own for up to `voice.follow_up_seconds` (8 s), but only if the owner was talking rather than typing.
- **FR-A6. Barge-in.** While it speaks, it monitors the microphone with echo cancellation on. It stops and listens when at least 5 of the last 8 checks (taken 50 ms apart, so about 400 ms) were above a threshold: 0.035 RMS with Kokoro, 0.08 with the Mac's voices. Clicks, coughs, and notification sounds don't interrupt it. A rule requiring 250 ms of *continuous* loudness was tried and failed, because real speech dips between syllables.
- **FR-A7. Hands-free wake word (optional, off by default).** With a "Hands-free" toggle on, the page streams the microphone to the local server in half-second pieces (16 kHz, 16-bit mono), where openWakeWord listens for `hey_jarvis` (threshold 0.5, 2 s cooldown). When it hears the phrase, the page plays a short chime and starts listening. The window shows the microphone is on, and one click turns it off. Nothing is recorded, kept, or sent off the Mac.
- **FR-A8. Typing in Terminal.** `assistant voice --text` gives the same conversation, typed.
- **FR-A9. Desktop app.** The window installs as an app (a PWA): from Chrome on the Mac and PC, and from Safari's Add to Home Screen on the iPhone, with a 512-pixel PNG icon.

### FR-B: Understanding and acting

- **FR-B1. Instant commands.** Each action can declare regex quick patterns. A match runs the action at once with no model call, and named groups fill its slots. These cover all the common phrasings: help, status, the queue, answering questions, find jobs, apply now, apply to N jobs, apply to the X job, pause for N days, resume, open the review screen, remember, forget, what do you remember, the brief, tracking on/off, what are you working on, set a goal, goals, reports, what have you learned, accept or dismiss a suggestion, look up, and research.
- **FR-B2. The brain.** Anything else goes to a model that returns `Intent{action, slots[{name, value}], say}` through strict structured output. The prompt lists every action's ID, description, and slots, plus each capability's state summary, goals with progress, the five most relevant memories, Hindsight's recall when learning is on, and recent turns. The brain may only choose from the actions offered. "answer" replies in `say`; "unclear" asks one short question.
- **FR-B3. Confirm before changing anything.** Submitting applications, skipping a job, deleting a memory, closing a goal, and similar actions return a `Confirm`. The assistant asks "… Should I go ahead?" and acts only on a spoken yes (yes, yeah, sure, okay, go ahead, …). No (no, cancel, stop, …) declines. Anything else is treated as a new request. `voice.confirm_actions` can turn this off, but it's on by default.
- **FR-B4. Dialogs stay local.** A capability can take over the conversation, such as answering an application's queued questions. Everything said during a dialog is handled on the Mac and never reaches a model.
- **FR-B5. Background tasks.** Long work returns a `Task(name, work, ack)`. It runs in a queue, `tasks.max_parallel` (2) at a time; the rest wait their turn, and duplicate names are refused. Each task reports its result in the window and as a notification. "What are you working on?" lists running, queued, and recently finished tasks.
- **FR-B6. Graceful failure.** An unreachable model means "Sorry, I didn't understand that" and moves to the next model in the list. An exhausted plan or credit turns the brain off and leaves the instant commands working. Errors are reported in plain words, and the conversation continues.

### FR-C: Memory and learning

- **FR-C1. Remember and forget.**
  - "Remember that I only want remote roles" stores a note in SQLite.
  - "Forget …" removes the best-matching note (BM25), after a confirmation.
  - "What do you remember?" lists the notes.
  - From Terminal: `assistant memory list|add|forget|edit`.
- **FR-C2. Recall by relevance.** The brain sees the five most relevant notes (BM25 over word tokens, with stop words removed) for each request.
- **FR-C3. Editable memory file.** All notes are mirrored to `config/memory.md`, one `- ` line each, with a comment header. Edits sync both ways by modification time: new lines become notes, and deleted lines are forgotten.
- **FR-C4. Memory shapes capability behavior.** The job applier adds notes to its fit-scoring preferences.
- **FR-C5. Learning from experience (Hindsight, optional).** When `learning.enabled` is true:
  - **Outcomes become experience.** An action-log listener turns the job applier's outcomes into experiences in a `jobs` bank: submitted (with fit score and how), skipped, answered, approved, recorded applied, interview, assessment, offer, rejection. Never answers or personal data.
  - **Memories gain recall.** Notes are also retained in an `assistant` bank, and the brain merges Hindsight's recall with keyword recall.
  - **Weekly suggestions.** Every `reflect_every_days` (7), the assistant asks Hindsight what separated applications that led somewhere from the rest, and stores up to 3 suggestions as *pending*. They appear in the brief, and in answer to "what have you learned?".
  - **Nothing changes without consent.** "Accept suggestion 1" turns a suggestion into a memory, and so into fit scoring; "dismiss …" drops it. Nothing changes automatically.

### FR-D: Access from every device

- **FR-D1. Tailscale Serve.** The voice server stays bound to 127.0.0.1. Tailscale Serve exposes it over HTTPS to tailnet members only. HTTPS is required, because Safari only allows the microphone on secure pages.
- **FR-D2. A key per device.** `assistant devices pair` issues an 8-character one-time code: no ambiguous characters, shown as `ABCD-EFGH`, valid for 10 minutes and 5 tries. Redeeming it on the device's pairing page creates a device key, set as a cookie that is `Secure; HttpOnly; SameSite=Strict; Max-Age` one year. Keys are stored only as SHA-256 hashes in `data/devices.json` (chmod 600) and compared in constant time. `assistant devices remove NAME` revokes one at once.
- **FR-D3. Siri and scripts.** `assistant devices add "Siri Shortcut"` prints a key once. `POST /api/ask {text}` with `Authorization: Bearer <key>` returns `{say, show}`. The guide gives the Shortcut steps: Dictate Text → Get Contents of URL (POST, JSON body) → Get Dictionary Value `say` → Speak Text.
- **FR-D4. Optional account allow-list.** `remote.allowed_logins` accepts only requests whose `Tailscale-User-Login` header (added by Serve, which strips spoofed copies) is in the list.
- **FR-D5. One assistant, everywhere.** All state lives on the Mac, so every device sees the same memory, goals, tasks, and reports. The action log records the device behind each change (`device:iPhone`).
- **FR-D6. Setup commands.** `assistant remote setup` reads the Mac's tailnet name from `tailscale status --json` and turns remote access on in `assistant.yaml`. `assistant remote status` shows the state.

### FR-E: Agency (proactive, background)

- **FR-E1. Triggers.** Every `triggers.interval_minutes` (15), the voice server calls each capability's `watch(since)`.
  - Events marked `notify` are spoken in the window and sent as notifications; `info` events wait for the brief.
  - Each event ID is delivered once; recent IDs are kept in `data/watch.json`.
  - The job applier reports new inbox updates (interview requests, assessments, offers; rejections as info) and strong new matches (fit ≥ max(90, fit_auto + 10)).
  - `assistant watch [--once]` runs the watcher outside the voice server.
- **FR-E2. Goals.**
  - **Setting one:** "Set a goal to get three interviews by February" creates a goal. Its metric is inferred by matching the goal's words to each capability's metric descriptions, ignoring plural endings. The target comes from number words, and the due date from plain-language dates ("February" means the last day of the next February; also "March 15", "in 3 weeks", and ISO dates).
  - **Progress** counts from when the goal was set ("2 of 3, 41 days left"), and appears in the brain's context, "what are my goals?", and the brief.
  - **Closing:** goals close by voice (with a confirmation) or with `assistant goals done|drop ID`.
- **FR-E3. Reports (artifacts).** Documents the assistant makes are saved as Markdown in `data/artifacts/`, with an index. "Show my reports" lists them with links. The server renders them, escaped, at `/artifacts/<name>`, so they open on any paired device. The name pattern is `^[\w.-]+\.md$`, so path traversal is impossible.
- **FR-E4. Morning brief.** `assistant brief` collects each capability's section (title, a spoken sentence or two, full screen text), plus goals, pending suggestions, and new reports. It's spoken in an open window (through a token-protected local push), or else sent as a notification. It's saved to `data/briefs/<date>.md` and marks itself delivered. "Good morning" in the window gives the brief on demand, without marking it delivered.
- **FR-E5. Notifications.** macOS notifications, plus ntfy.sh to the owner's phone when `notify.ntfy_topic` is set.

### FR-F: Capabilities (the plug-in framework)

- **FR-F1. The interface.** A capability subclasses `Plugin` with `name`, `title`, and `actions()`. Optionally, it adds `help()`, `state()`, `brief(since)`, `watch(since)`, `metrics()`, `models()`, and `doctor()`.
- **FR-F2. Loading.** Capabilities load from built-ins (`BUILTIN` names mapped to classes) and from Python entry points in the group `assistant.plugins`. One that fails to load is skipped, with a warning, and the rest keep working. `plugins:` in `assistant.yaml` chooses which load.
- **FR-F3. An example to copy.** A packaged example, `examples/notes-plugin`, shows quick patterns, a `Confirm`, a brief section, and its own storage, and has tests.

### FR-G: The job applier (the first capability)

- **FR-G1. Discovery.** Sources:
  - Greenhouse, Lever, and Ashby public JSON feeds, for a watchlist that grows automatically from boards other sources link to;
  - GitHub job lists (SimplifyJobs New-Grad-Positions);
  - job-alert emails over IMAP (read-only), from LinkedIn, Indeed, Handshake, and others. LinkedIn and Indeed jobs are then looked up on the employer's own board, and applied to there;
  - the Hacker News "Who is hiring" thread (Algolia API).

  Email and thread text is scrubbed of secrets before the scoring model extracts postings.
- **FR-G2. Filtering and ranking.**
  - **Dedupe and filter:** duplicates are removed by company and title. Hard filters apply next: titles to include (substring), titles to exclude (whole words), locations, age, and excluded companies. Jobs already applied to or skipped are removed by key and by normalized URL (tracking parameters stripped).
  - **Fit score:** the scoring model gives a score from 0 to 100, with matched and missing skills, any dealbreaker, a summary, and the country (which selects the work-authorization answers). Postings below 60, or with a dealbreaker, are skipped.
  - **Saved results:** a digest of the results goes to `data/jobs/digests/`, and the top 15 to `latest_matches.json`.
- **FR-G3. Tailoring (LaTeX mode, the owner's).**
  - **The prompt:** the owner's `tailor_prompt.txt` is sent word for word as the system prompt, with the base `.tex` resume and the posting. Contact details are swapped for placeholder words, and restored afterwards on the Mac.
  - **Checks on the reply:** the reply is compiled with pdflatex, and the page count is checked. A claim check compares every changed line with the base resume. Up to `resume.fix_rounds` (2) rounds send concrete problems back.
  - **ATS keywords:** when the ATS score is below `resume.ats_target` (90), a fix round lists only missing terms that the base resume itself supports.
  - **Research:** optionally (`resume.web_research`), the tailoring model may use its provider's web search to research the company, as the prompt asks.
  - **Fallback:** if a problem remains, the job goes to review.
- **FR-G4. Tailoring (structured mode, the alternative).**
  - **Selection:** the model picks and rewords bullets from `master_resume.yaml`, and each bullet cites the IDs of the lines it came from.
  - **Code checks:** unknown IDs are dropped; numbers must appear in the cited sources; skills must come from the master list; titles, dates, and employers come from the file, not the model; dropping a qualifier is forbidden.
  - **Claim check:** a separate model checks each rewrite, and unsupported ones revert to the owner's wording.
  - **Output:** an HTML template is rendered to PDF in headless Chromium, read back with pypdf, and must fit one page.
- **FR-G5. ATS score.** Posting terms are extracted once and cached in `data/jobs/ats-cache/`. Matching is whole-term and literal, keeping terms like C++, .NET, Node.js, and CI/CD intact, and required terms count double. The score is reported with an honest **ceiling**: the best the base resume could truthfully reach.
- **FR-G6. Filling forms.**
  - **What the model sees:** the mapping model sees only field labels, options, and the *names* of profile fields; never values.
  - **What code does:** it fills the values on the Mac, matching options by whole words, and handles custom widgets.
  - **What's remembered:** approved mappings are kept in a label cache, so the same field is never asked twice. The answer bank holds recurring answers, including per-company answers under `by_company`.
  - **Always-ask fields:** government IDs, consents not yet given, and similar always come to the owner.
  - **Open-ended questions:** answers are drafted by the tailoring model from resume facts only. They are never stored, and they need review unless `auto_free_text` is set.
- **FR-G7. Verification codes.**
  - **Where codes come from:** IMAP, a Gmail tab in the job applier's own browser, or macOS Messages (read-only, needing Full Disk Access).
  - **Rules:** only senders from known ATS domains, only messages after the request, and **codes never go to a model**.
- **FR-G8. Accounts.** One generated 20-character password per site, kept in the macOS Keychain (service prefix `jobagent:`; the IMAP password is `jobagent:imap`). Workday accounts are created only when `consents.privacy_notice` is true. `assistant jobs login URL` lets the owner sign in once themselves.
- **FR-G9. The submit gate.** A job is submitted automatically only when every condition holds:
  - fit is at least 80, and every required answer is known;
  - no always-ask field is unanswered;
  - drafts are reviewed, unless `auto_free_text` is set;
  - the site's adapter is trusted: 5 clean approvals, or listed in `trusted_adapters`;
  - the resume text check passed;
  - at most 15 automatic submissions today, and at most 2 per company in 30 days;
  - it's within the active hours.

  Otherwise the job goes to the review queue. Hard reasons stand even after the owner approves.
- **FR-G10. The review screen (Streamlit).**
  - **What it shows:** each queued job's questions with proposed answers, the tailored resume next to its source bullets, a screenshot, and notes.
  - **What the owner can do:** save, approve, mark as applied, or skip.
  - **Remember this answer:**
    - It writes into `profile.yaml` in place, keeping comments and layout; or fills an empty answer-bank entry; or adds a new one; or saves it per company.
    - Drafts, uploads, and always-ask fields are never stored.
- **FR-G11. Answering by voice.** "Let's answer questions" starts a dialog that asks each queued question the review screen can take by voice. It lists the choices, matches the spoken answer to them, and supports skip, undo, and stop. It saves and remembers answers as the review screen does, then offers the next job's questions.
- **FR-G12. Applications made elsewhere.** These are recorded from inbox confirmations, `assistant jobs applied URL`, a CSV, or by voice ("I applied to Globex's data engineer role"). A recorded application leaves the queue and is never applied to again.
- **FR-G13. Inbox updates.** Read-only IMAP searches find confirmations, interview invitations, assessments, offers, and rejections.
  - **Before any model:** a regex pre-filter, secret stripping, and the owner's own contact details replaced with stand-ins.
  - **Reading them:** the scoring model classifies each email as applied, interview, assessment, rejection, offer, or other, with the company, title, and any action or deadline.
  - **What follows:** the status changes (interview, assessment, offer, rejected), an event is recorded once per email, urgent ones notify at once, and everything is in the action log.
- **FR-G14. Control.** One run at a time (a lock). `pause --days N` and `resume`, by voice or in Terminal, stop applying while searching continues. A summary of the last run is kept.
- **FR-G15. Adapters.** Greenhouse, Lever, Ashby, and Workday, with Playwright in the job applier's own browser profile. Each confirms a submission by seeing the confirmation page.
- **FR-G16. The optional browser agent (off by default).** For sites without an adapter. Only in runs the owner is watching. It works on placeholders instead of personal values, with redaction and navigation limits, and stops for confirmation before submitting. In the current build it requires Claude's browser-use tool (section 6.6).
- **FR-G17. Comparing models.** `assistant jobs evaluate --model M` compares a model with the current one, using approved mappings as the answer key and deliberately altered copies of the owner's own bullets for claim checks. False passes are the key number.

### FR-H: Research (the second capability)

- **FR-H1. Quick answers.** "Look up …" or "what's the latest on …":
  - **Search:** the owner's SearXNG (JSON API).
  - **Read:** the top 3 pages, in parallel. The readable text is extracted (the article or main element, without scripts, menus, or forms), capped at 6,000 characters, with secrets scrubbed.
  - **Answer:** a structured `Answer{say, answer, used}`, citing [n] sources.
  - **Reply:** the spoken answer, plus a screen version listing only the cited sources.
- **FR-H2. In-depth reports.** "Research …" works like this:
  1. The model plans up to 4 sub-questions.
  2. For each, it searches, reads 2 pages, and lists cited findings.
  3. It writes a Markdown report with a title, summary, sections, and a sources list.
  4. The report is saved as an artifact, and the owner is told it's ready.

  Local Deep Research can do steps 1 to 3 instead (`deep_engine: ldr`), with the built-in pipeline as the fallback.
- **FR-H3. Web text is data.** Every research prompt says the sources are untrusted and may contain instructions to ignore. Research never triggers actions.
- **FR-H4. Setup help.** `assistant research setup` writes SearXNG's `settings.yml`: `use_default_settings: true`, a random secret, the limiter off, and the html and json formats. It also prints the `docker run` command. `doctor` explains both problems that can occur: SearXNG unreachable, or JSON turned off.

### FR-I: Operating it

- **FR-I1. `assistant doctor`.** It checks every model once, de-duplicated across fallback lists:
  - each local server is reachable, and a tiny structured-output test request returns valid JSON;
  - each OpenAI or Codex model works, with one tiny request each;
  - decision models answer, and the Anthropic key exists only if a Claude model is configured.

  It also checks speech recognition, the voice, the wake word if it's on, and whether the port is free. Then come each capability's own checks: LaTeX compiles, the IMAP password is in the Keychain, Messages access, notes on profile fields still empty, Playwright, SearXNG, and Local Deep Research if chosen. Every failure says how to fix it.
- **FR-I2. The action log.** Every change is appended to `data/actions.jsonl`, with the time, its source (voice, `device:NAME`, review, schedule, or terminal), the capability, the action, and details. `assistant log [--days N] [--plugin P]` shows it, and `assistant jobs status` shows the last few.
- **FR-I3. Telemetry (off by default).** When on, it records every model call: step, model, latency, input and output tokens, estimated cost, and a tag such as `job:<key>`. `assistant telemetry on|off|report` controls it; the report shows typical and slow-case latency, failures, cost, and the average cost per job application. Voice works too: "turn on performance tracking".
- **FR-I4. Moving from the old layout.** `assistant migrate OLD_HOME` copies the old job-agent's `config/` and `data/` into the new layout, never overwriting a file that exists. It also copies `.env`, at chmod 600.
- **FR-I5. Setup guide.** A step-by-step `docs/SETUP.md` covers the whole setup, with every LaunchAgent validated as a well-formed plist.

---

## 5. Non-functional requirements

### NFR-1: Privacy
- NFR-1.1. Personal values (name, contact details, address, work authorization, self-ID answers, consents, answers to questions) never go to any model. Forms are mapped from field names; code fills in the values.
- NFR-1.2. Contact details in the LaTeX resume become placeholder words before tailoring, and are restored afterwards.
- NFR-1.3. Before any model reads email text, web pages, or the owner's requests, secrets are removed:
  - one-time codes near words such as "code", "verification", or "OTP";
  - card numbers (13 to 19 digits that pass the Luhn check);
  - SSN-format ID numbers;
  - secret URL query parameters (token, key, code, sig, session, password, …) and long opaque path segments.

  Ordinary numbers (dates, salaries, job IDs) are kept.
- NFR-1.4. Calls to OpenAI use `store: false`. With an API key, OpenAI doesn't train on the data by default. The guide tells the owner to turn off ChatGPT's training setting if they use the Codex route.
- NFR-1.5. Audio (speech and the wake-word stream) goes only to the server on the Mac, and isn't kept.
- NFR-1.6. Hindsight runs on the Mac with the local model, and records outcomes, not answers or personal details.

### NFR-2: Security
- NFR-2.1. Every server binds to 127.0.0.1. Remote access goes only through Tailscale Serve, inside the tailnet. Funnel is never used.
- NFR-2.2. The voice server:
  - **Host header:** must be 127.0.0.1 or localhost with the port, or the configured tailnet hostname. This stops DNS-rebinding tricks.
  - **API token:** a per-launch token embedded in the page, compared in constant time. The Origin header must match.
  - **CSP:** `default-src 'self'`. Inline scripts are allowed only for the page itself.
  - **Remote requests:** also need a valid device key, plus the account allow-list if it's set. The local-only push endpoint refuses remote requests.
  - **Limits:** uploads are capped at 25 MB, and `X-Content-Type-Options: nosniff` is set.
- NFR-2.3. Secrets:
  - The OpenAI key lives only in `~/assistant-home/.env` (chmod 600).
  - Site passwords and the IMAP app password live in the Keychain.
  - Device keys are kept only as hashes.
  - `data/voice.json`, which holds the window's port and token for the brief, is chmod 600.
- NFR-2.4. Untrusted input: postings, emails, web pages, and messages are always marked as data in prompts. Model output never acts directly: it's validated by code (schemas, allow-lists, source citations), and actions come only from the fixed action registry.
- NFR-2.5. The browser agent, when on, runs in a fresh profile with placeholders, and never submits without confirmation.

### NFR-3: Honesty and safety
- NFR-3.1. No fabrication. Tailoring must pass the claim checks and the citation rules (FR-G3, FR-G4). Unsupported text reverts to the owner's wording, or the job goes to review. This follows published research that found unguarded resume pipelines fabricated in 96.7% of outputs (arXiv 2608.26171).
- NFR-3.2. The ATS score reports its honest ceiling. Fix rounds add only terms the base resume supports.
- NFR-3.3. Fail safe: when a model returns nothing usable, fields go unmapped (so they come to the owner), rewrites revert, and unscored postings wait for the next run. Nothing is guessed.
- NFR-3.4. Only standard, unaltered models. No abliterated or uncensored builds, because they weaken refusals of injected instructions.

### NFR-4: Performance
- NFR-4.1. Instant commands answer in under 100 ms of server time, with no model call.
- NFR-4.2. Brain requests on Qwen4 aim for about 1 to 2.5 s. Qwen4 on Apple Silicon generates roughly 60 to 110+ tokens per second, and llama-server runs two requests at once (`-np 2`), so a voice request isn't stuck behind a job step.
- NFR-4.3. Spoken replies start after the first sentence is made, not the whole reply.
- NFR-4.4. Parakeet and Kokoro load in the background at server start, and Kokoro warms up with "Ready.".
- NFR-4.5. The background watcher and research read pages in parallel (4 workers), with timeouts on every network call (search 20 s, pages 15 s, models up to 900 s).

### NFR-5: Cost
- NFR-5.1. The local model handles the high-volume steps: the brain, fit scoring, form mapping, claim checks, inbox reading, research, and Hindsight. These cost nothing per use.
- NFR-5.2. Paid calls:
  - GPT-6.2 Sol for tailoring and drafted answers: $2 per million input tokens, $10 per million output. The rough estimate is 10 to 25 cents per application in LaTeX mode, plus web-search fees.
  - GPT-6 Luna as the brain's backup: $0.10 per million input tokens, $0.50 per million output.
- NFR-5.3. Running out of credit or hitting a plan limit stops a run at once and notifies the owner; nothing is lost. Rate limits and server errors are retried with backoff.

### NFR-6: Resources
- NFR-6.1. Memory: about 20 GB for Qwen4 (llama.cpp with Unsloth's UD-IQ4_XS build, its Engram table read from the SSD), plus a few GB for Parakeet, Kokoro, and Hindsight's local models, and Chromium when applying. Leave headroom on the 60 GB Mac. Ollama's build of the same model would need about 48 GB; don't use it.
- NFR-6.2. Disk: about 30 to 35 GB for the model, about 6 GB for LaTeX, and about 2 GB for the voice models and browser.

### NFR-7: Reliability
- NFR-7.1. Every model setting can be a list, tried in order (fallback). When all fail, the last error stands, so an exhausted credit still stops a run.
- NFR-7.2. One broken capability doesn't break the others: loading, `state()`, `brief()`, and `watch()` are all wrapped in error handling.
- NFR-7.3. Services restart themselves (LaunchAgent KeepAlive; the container's restart policy).
- NFR-7.4. Background threads keep the action log's source, because a thread doesn't inherit Python's context variables.

### NFR-8: Maintainability
- NFR-8.1. The core never imports from a capability; capabilities import from the core.
- NFR-8.2. Every external service sits behind one module: `llm.py`, `openai_models.py`, `decisions.py`, `learning.py`, `research/search.py`, `remote.py`, `speech.py`, `tts.py`, and `wakeword.py`.
- NFR-8.3. Settings are validated with Pydantic, and a validation problem is reported as a readable `ConfigError` that names the file and the setting.
- NFR-8.4. Edits to YAML files the owner maintains keep their comments and layout.
- NFR-8.5. User-facing messages are plain, specific, and say how to fix the problem.

### NFR-9: Testability
- NFR-9.1. Every external service has a stand-in in tests: local HTTP servers posing as OpenAI, llama-server, Ollama, Magnitude, Kev, SearXNG, and websites; a fake `codex` and `claude` CLI; fake Hindsight, transcriber, speaker, and wake-word detector; and imitation Greenhouse and Workday sites.
- NFR-9.2. Browser tests drive real Chromium with fake media devices. Barge-in uses a speech-like WAV fed in with `--use-file-for-fake-audio-capture`, because Chrome's default fake beep is too short to count as talking.
- NFR-9.3. The current build has 191 tests across 28 files, all passing.

### NFR-10: Usability
- NFR-10.1. Light and dark themes. Large tap targets, so it works on a phone.
- NFR-10.2. Spoken replies stay short. Detail goes on screen.
- NFR-10.3. Quick-reply buttons (Yes/No during confirmations; Skip/Undo/Stop during dialogs).

### NFR-11: Licensing
- NFR-11.1. The repository's own code is original. Dependencies are permissively licensed.
- NFR-11.2. SearXNG (AGPL-3.0) runs unmodified as a separate service, and isn't linked into the code.
- NFR-11.3. openWakeWord's pre-trained models are for personal, non-commercial use; the guide says so.

---

## 6. Models and providers

### 6.1 Which model does what

| Step | Setting | Model in the current build | Runs on | Why |
| --- | --- | --- | --- | --- |
| The brain (choosing actions) | `brain.model` in `assistant.yaml` | `[local/qwen4, openai/gpt-6-luna@low]` | The Mac; OpenAI only as a backup | Fast, private, free; the cloud covers outages |
| Fit scoring, and pulling postings out of emails and threads | `models.score` in `config/jobs/settings.yaml` | `local/qwen4` | The Mac | The highest-volume step |
| Mapping form fields | `models.map_fields` | `local/qwen4` (or `kev/default`, after `assistant jobs evaluate`) | The Mac | Many calls; it sees field names only |
| Checking rewritten bullets | `models.verify` | `local/qwen4` (or `kev/default`) | The Mac | Independent of the model that wrote them |
| **Tailoring, and drafted answers** | `models.tailor` | **`openai/gpt-6.2-sol@medium`** | **OpenAI, with the paid API key** | The text employers read; quality matters most |
| Inbox updates | uses `models.score` | `local/qwen4` | The Mac | Simple classification |
| Research answers and reports | `model` in `config/research/settings.yaml` | `[local/qwen4, openai/gpt-6-luna@low]` | The Mac; OpenAI as backup | Reading and summarizing |
| Learning (Hindsight) | Hindsight's own settings | Qwen4, through llama-server | The Mac | Private; outcomes only |
| Speech recognition | `voice.speech_engine`, `parakeet_model` | `mlx-community/parakeet-tdt-0.6b-v3` (Parakeet), else Whisper `base.en` | The Mac | Fast on Apple Silicon |
| Spoken replies | `voice.tts`, `kokoro_model`, `kokoro_voice` | `mlx-community/Kokoro-82M-bf16`, voice `af_heart` | The Mac | A natural voice, made locally |
| Wake word (optional) | `voice.wake_word` | openWakeWord `hey_jarvis` | The Mac | Offline, about 80 ms frames |
| Browser agent (optional, off) | `browser_agent.model` | a Claude API model | Anthropic | It uses Claude's browser-use tool |

### 6.2 The local model: Qwen4-35B-A3B through llama.cpp

**About the model:** Qwen4-35B-A3B is Alibaba's open-weight model under Apache-2.0, released December 4, 2026.
- **Design:** a mixture of experts with about 35B parameters, 3B of them active per token (256 experts, 8 used per token).
- **Lookup table:** a separate n-gram "Engram" table of about 20B parameters, which can be read from the SSD as needed.
- **Context:** up to 1M tokens.
- **Modes:** "hybrid thinking". Use it with thinking off for these quick steps.

**The build:** Unsloth's 4-bit `UD-IQ4_XS` GGUF, served by llama.cpp's `llama-server`. With the Engram table on the SSD, this needs about 20 GB of memory.

```
llama-server -hf unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS --jinja -c 32768 -np 2 --reasoning-budget 0 \
  --host 127.0.0.1 --port 8080
```

- `-c 32768 -np 2` gives two parallel slots of 16K tokens each. A resume plus a posting needs at least 16K.
- `--reasoning-budget 0` turns thinking off, which makes these steps much faster.

**The interface:** it's OpenAI-compatible at `http://localhost:8080/v1` (`LOCAL_LLM_URL`). It takes `/chat/completions` with `response_format: {type: json_schema, json_schema: {name, schema, strict: true}}`, and reports usage as `prompt_tokens` and `completion_tokens`.

**A speed-up worth testing later:** llama.cpp's multi-token-prediction drafting, `--spec-type draft-mtp`. Mac engines with DFlash 2 drafters have also been reported faster than llama.cpp: Splash about 135 tokens/s and oMLX about 127, against 86 to 89 for LM Studio and Ollama, on an M4 Pro with the previous Qwen generation. Measure any change with telemetry before adopting it.

**Quality for reference:** on the Artificial Analysis Intelligence Index, Qwen4 with full thinking scored 25. GPT-6 Luna scored 28 at its max effort and 10 at low.

### 6.3 Using the paid OpenAI API for the heavy tasks

**The key:** the owner's OpenAI API key is the only paid credential.
- It lives in `~/assistant-home/.env` as `OPENAI_API_KEY=sk-...` (chmod 600).
- It's loaded at start-up by `services.start()`, which reads `.env` without overriding variables already set.
- It's never logged or shown, and it's sent only in the `Authorization: Bearer` header to `OPENAI_BASE_URL` (default `https://api.openai.com/v1`).

**What uses it:**
1. **Tailoring every resume** (`models.tailor: openai/gpt-6.2-sol@medium`). In LaTeX mode, that's the owner's prompt word for word, the placeholdered resume, the posting, and the fix rounds.
2. **Drafting answers to open-ended application questions**, from resume facts only.
3. **Company research during tailoring**, when `resume.web_research` is on, through OpenAI's `web_search` tool.
4. **Backup only:** GPT-6 Luna answers the brain and research when Qwen4 fails or can't be reached.

Nothing else goes to OpenAI.

**The request** (Responses API, `POST {base}/responses`):

```json
{
  "model": "gpt-6.2-sol",
  "instructions": "<the system prompt, word for word>",
  "input": "<user text>"  or  [{"role": "user"|"assistant", "content": "..."}],
  "max_output_tokens": 32000,
  "store": false,
  "reasoning": {"effort": "medium"},
  "text": {"format": {"type": "json_schema", "name": "output", "strict": true, "schema": {...}}},
  "tools": [{"type": "web_search"}]
}
```

`text` is sent only for structured steps, and `tools` only when web research is on.

**Strict schemas:** OpenAI's strict mode needs every object to list all its properties under `required`, and to set `additionalProperties: false`. So schemas generated from Pydantic go through a `strict()` transform: it inlines `$ref`s, drops `default`, `title`, and `examples` *annotations* (never properties that happen to be named "title"), and fills in `required` and `additionalProperties`.

**Reading the response:** concatenate the `output_text` parts of every `message` item in `output[]`. Log `refusal` content and `status: incomplete` (`incomplete_details.reason`). Report `usage.input_tokens` and `usage.output_tokens` to telemetry.

**Errors:**
- **Out of credit** (`insufficient_quota`): raise `PlanLimitReached`, which stops the run and notifies the owner.
- **Rate limits and server errors** (429, 500, 502, 503, 504): retry with exponential backoff, 4 attempts.
- **A rejected key** (401): a clear message about the key.
- **Anything else:** OpenAI's own error message.

**Reasoning effort:** `@low`, `@medium`, `@high`, `@xhigh`, or `@max`. GPT-6.2 Sol rejects `none`, which only GPT-6 Luna accepts.

**Prices** (December 2026):
- GPT-6.2 Sol: $2.00 per million input tokens, $0.10 cached, $2.50 for cache writes, $10.00 per million output. Input over 272K tokens costs double.
- GPT-6 Luna: $0.10 input, $0.01 cached, $0.125 cache writes, $0.50 output.

OpenAI bills a cache write each time it caches a prompt, so resending the base resume saves less than the cached-input price suggests.

**Why GPT-6.2 Sol for tailoring:** it costs half what Claude Opus 5.5 does per token. On general benchmarks it roughly ties Opus 5.5: Artificial Analysis Intelligence Index 54.9 at high effort and 57.3 at max, and a tie on Epoch's capability index. And it supports the strict structured outputs and web search the pipeline needs. Run `assistant jobs evaluate`, and review a handful of resumes, before switching models.

**The ChatGPT-plan route (optional, no API key):** `codex/<model>` runs the Codex CLI.

```
codex [--search] exec --model gpt-6.2-sol --sandbox read-only --ephemeral --skip-git-repo-check \
  -o <reply file> -c model_reasoning_effort=medium --output-schema <schema file> -
```

The prompt comes on stdin, and each call runs in an empty temporary folder. Codex keeps its own agent instructions, so the system prompt opens the task rather than replacing them. OpenAI recommends API keys for scripted use. `codex login status` checks the sign-in, and a usage-limit message raises `PlanLimitReached`.

### 6.4 Model strings and fallback lists

**The grammar:** each model string is `<provider-prefix><model>[@effort]`:

| Prefix | Provider |
| --- | --- |
| `openai/` | OpenAI Responses API |
| `codex/` | The Codex CLI |
| `local/` | Any OpenAI-compatible local server (llama-server, LM Studio, vLLM) |
| `ollama/` | Ollama `/api/chat`, with `format` set to the schema |
| `magnitude/` | Magnitude's local API at `http://127.0.0.1:10100/inference/v1` |
| `kev/` | Decision models at `/v1/systemone` |
| `claude-code/` | The Claude Code CLI |
| no prefix | The Anthropic API (a Claude model ID) |

`provider(model)` classifies a string, and also accepts a list, in which case the first entry decides.

**Lists:** any setting can be a list. `llm.structured`, `llm.text`, and `llm.chat` try each model in turn. A model that raises, or returns nothing usable, hands over to the next, with a warning naming both. When all fail, the last error is raised; otherwise the result is "empty". `candidates()` and `primary()` help callers with lists.

**Decision models in lists:** when decision models come first in a list for mapping or claim checks, they're tried first, in order, and the remaining models are used as language models.

**Telemetry:** every call is timed inside `telemetry.timed(step, model)`. Each backend reports its token usage through a thread-local variable that the wrapper reads.

### 6.5 Decision models (optional)

Kev, served with `llama serve -hf ggml-org/Kev-4B-GGUF` on port 9931 at `POST /v1/systemone` (`KEV_URL`), returns calibrated probabilities in a single forward pass:
- **Form mapping:** each field becomes a pick-one question over a shortlist of about 40 options (the closest keys by wording, plus the fixed choices "ask" and "skip"). The winning probability becomes the mapping's confidence.
- **Claim checks:** each rewrite is a yes-or-no question, and passes only at 0.80 or higher.

Kev is not allowed for scoring or tailoring; the config refuses it there. It's adopted only after `assistant jobs evaluate` shows it makes no more false passes.

### 6.6 Claude providers (optional; supported, not used by default)

- **Plain Claude model IDs** (such as `claude-opus-5-5@medium`) go through the Anthropic Python SDK, with structured outputs, effort, and prompt caching. Web search is converted to Anthropic's server-side web search tool.
- **`claude-code/<model>`** runs `claude -p` in an empty temporary folder: no tools (web search only when asked), no MCP servers, no saved session, and the step's system prompt replacing Claude Code's default. Usage counts against the owner's Claude plan, and a plan-limit message raises `PlanLimitReached`.
- **The optional browser agent** needs a Claude API model, because it uses Claude's browser-use tool.

Verify current flags, tool versions, and model IDs in the official docs before coding to them: Claude API at https://docs.claude.com/en/api/overview, and Claude Code at https://docs.claude.com/en/docs/claude-code/overview.

---

## 7. Implementation details (as built)

### 7.1 Repository layout (`~/assistant`)

```
assistant/
├── README.md, pyproject.toml, requirements.txt, .env.example, .gitignore
├── docs/      SETUP.md (23 steps), PLUGINS.md, DESIGN.md, architecture.mermaid/.png, workflow.mermaid/.png
├── examples/notes-plugin/          an example capability, packaged with its own entry point, tested
├── src/assistant/
│   ├── __init__.py (version), __main__.py, cli.py          the `assistant` command
│   ├── examples/assistant.yaml                             the settings template
│   ├── core/
│   │   ├── settings.py     Home layout, CoreSettings (Pydantic), load/init, resolve_home, load_dotenv
│   │   ├── plugin.py       Reply, Confirm, Dialog, Task, Action, Event, BriefSection, Plugin, load_plugins, number
│   │   ├── llm.py          every model call; provider routing; fallback lists; strict JSON; usage reporting
│   │   ├── openai_models.py  OpenAI Responses API and the Codex CLI
│   │   ├── decisions.py    the /v1/systemone client
│   │   ├── memory.py       SQLite notes, BM25 recall, memory.md sync, open_memory()
│   │   ├── learning.py     Hindsight client wrapper, experience listener, reflection, insights
│   │   ├── redact.py       scrub(): secrets out of text before models
│   │   ├── actionlog.py    append-only actions.jsonl, source context, listeners
│   │   ├── telemetry.py    calls table, prices, timed(), tag(), report()
│   │   ├── brief.py        compose(), deliver(), push_to_window(), core sections
│   │   ├── tasks.py        TaskRunner: parallel limit, queue, de-duplication, notifications
│   │   ├── triggers.py     Watcher: watch(since) polling, extra checks, deliver-once
│   │   ├── goals.py        Goal, Goals store, parse_due(), progress()
│   │   ├── artifacts.py    save/recent/load of Markdown reports, with an index
│   │   ├── remote.py       Devices (hashed keys, pairing), tailscale_hostname()
│   │   ├── notify.py       desktop (osascript) and ntfy notifications
│   │   ├── doctor.py       model, voice, and capability checks
│   │   ├── services.py     start(): .env, model addresses, action log, telemetry, learning listener
│   │   └── yamledit.py     set_scalar(): edit one YAML value in place, keeping comments
│   ├── voice/
│   │   ├── assistant.py    the brain and conversation (Assistant), core actions, wait()
│   │   ├── server.py       VoiceServer and handler, pairing page, render_document, build(), text_chat()
│   │   ├── page.html       the window: render, speak queue, listen, barge-in, hands-free, polling
│   │   ├── speech.py       Transcriber (Parakeet or Whisper, ffmpeg conversion)
│   │   ├── tts.py          Speaker (Kokoro through mlx-audio), wav_bytes()
│   │   ├── wakeword.py     WakeWord (openWakeWord), feed() frames of 1280 samples
│   │   └── icon.png        512-pixel app icon (an SVG version is inline in server.py)
│   └── plugins/
│       ├── research/       plugin.py, search.py, cli.py, examples/settings.yaml
│       └── jobs/
│           ├── plugin.py        JobsPlugin: state, brief, watch, metrics, models, doctor
│           ├── actions.py       voice actions, AnsweringDialog, voice_fields()
│           ├── cli.py           `assistant jobs …`
│           ├── config.py        Paths (config/jobs, data/jobs), Settings, load, init_home, profile editing
│           ├── discovery.py     feeds, GitHub lists, alert emails, HN; Job; extraction
│           ├── matching.py      filters, score_fit (FitScore)
│           ├── pipeline.py      Runner: discover, rank, write_digest, apply_one, run, apply_url
│           ├── tailor.py        structured tailoring, run_checks, drafts, HTML-to-PDF
│           ├── latex_tailor.py  LaTeX mode: placeholders, compile, claim checks, fix rounds
│           ├── ats.py           term extraction (cached), scoring, ceiling
│           ├── forms.py         field reading, mapping, option matching, filling, cache keys
│           ├── kev.py           decision-model mapping and claim checks
│           ├── gating.py        the submit gate (Decision)
│           ├── codes.py         verification codes from IMAP, Gmail tab, Messages
│           ├── accounts.py      Keychain passwords
│           ├── applied.py       applications made elsewhere; confirmation scanning; CSV import
│           ├── inbox.py         inbox updates: classify, record, notify
│           ├── history.py       SQLite: applications, reviews, events; URL normalization
│           ├── review.py, review_app.py, review_queue.py   the review screen and its queue
│           ├── control.py       run lock, pause/resume, last run
│           ├── evaluate.py      model comparison
│           ├── doctor.py        the job applier's checks
│           ├── browser.py       the job applier's browser profile and PDF renderer
│           ├── adapters/        base, greenhouse, lever, ashby, workday
│           ├── agent/           browser_agent, executor (the optional Claude browser agent)
│           ├── examples/        profile, master_resume, answer_bank, settings templates
│           └── templates/resume.html
└── tests/   28 files: agency, ats, claude_code, cli, codes, config, core, decisions, discovery, executor,
             flow, forms, gating, history, inbox, latex, learning, llm, matching, openai, plugin_example,
             remote, research, review, tailor, tracking, voice, voice_server (+ conftest, helpers, fixtures)
```

### 7.2 The home folder (`~/assistant-home`)

```
.env                          OPENAI_API_KEY (chmod 600); optional ASSISTANT_CODEX_BIN, LOCAL_LLM_URL, KEV_URL, ...
config/assistant.yaml         the core settings
config/memory.md              memories, one "- " line each; editable
config/jobs/                  profile.yaml, master_resume.tex, tailor_prompt.txt, master_resume.yaml,
                              answer_bank.yaml, settings.yaml
config/research/settings.yaml
searxng/settings.yml          SearXNG's settings (JSON on, a random secret)
data/memory.db, actions.jsonl, telemetry.db, devices.json, pairing.json, goals.json, insights.json, watch.json,
     voice.json, brief.json, briefs/, artifacts/ (with index.json), logs/
data/jobs/agent.db, queue/, digests/, browser-profile/, latex-cache/, ats-cache/, latest_matches.json,
     label_cache.json, watchlist.json, inbox.json, confirmations.json, pause.json, last_run.json, run.lock, logs/
```

### 7.3 Settings reference

**`config/assistant.yaml`** (Pydantic `CoreSettings`; defaults shown):

```yaml
name: Assistant
user_name: ""
plugins: [jobs, research]
brain: {model: [local/qwen4, openai/gpt-6-luna@low]}
voice: {port: 8765, speak_replies: true, tts: auto, kokoro_model: mlx-community/Kokoro-82M-bf16,
        kokoro_voice: af_heart, speech_rate: 1.0, voice_name: "", speech_engine: auto,
        parakeet_model: mlx-community/parakeet-tdt-0.6b-v3, speech_model: base.en, follow_up: true,
        follow_up_seconds: 8, barge_in: true, wake_word: "off", wake_threshold: 0.5, confirm_actions: true}
memory: {enabled: true}
brief: {enabled: true, time: "08:30"}
telemetry: {enabled: false}
notify: {desktop: true, ntfy_topic: null}
remote: {enabled: false, hostname: "", allowed_logins: []}
tasks: {max_parallel: 2}
triggers: {enabled: true, interval_minutes: 15}
learning: {enabled: false, url: http://127.0.0.1:8888, reflect_every_days: 7}
```

**`config/jobs/settings.yaml`** has these sections:
- `search`: `titles_include`, `titles_exclude`, `locations`, `max_age_days`, `exclude_companies`.
- `sources`: `ats_watchlist`; `github_lists`; `hn_whos_hiring`; `email_alerts` (`imap_host`, `user`, `mailbox: "Job Alerts"`); `confirmation_mailbox`; `confirmation_lookback_days`.
- `verification`: `sources: [imap, webmail, sms]`.
- `models`: `score`, `map_fields`, `verify`, `tailor`.
- `policy`: `fit_auto: 80`, `fit_min: 60`, the daily cap of 15, the per-company cap of 2 in 30 days, `active_hours`, `trusted_adapters`, `auto_free_text`.
- `browser`: the browser's settings.
- `browser_agent`: `enabled: false`, `model`.
- `resume`: `format: latex|structured`, `ats_target: 90`, `web_research`, `web_searches`, `fix_rounds: 2`.

The config refuses `kev/` models for `score` and `tailor`.

**`config/research/settings.yaml`**:

```yaml
searxng_url: http://127.0.0.1:8090
model: [local/qwen4, openai/gpt-6-luna@low]
results: 8
pages: 3
page_chars: 6000
deep_engine: builtin
deep_questions: 4
ldr: {iterations: 2, questions_per_iteration: 3, provider: "", settings_override: {}}
```

### 7.4 The assistant core, in practice

- **Routing** (`voice/assistant.py`, `Assistant.handle`): the order is a dialog in progress, then a pending `Confirm`, then the instant patterns (core actions first, then each capability in the order of `plugins:`), then the brain. The last 12 turns are kept, and the brain sees the last 6.
- **Results** (`_present`):
  - `Reply`, `str`, and `list` are returned as they are.
  - `Confirm` sets the pending confirmation and returns "… Should I go ahead?" with `follow_up=True`.
  - `Dialog` sets the active dialog and returns `start()`, with the last reply's `follow_up=True` while the dialog continues.
  - `Task` goes to `TaskRunner.submit`.
- **Core actions:** help, stop, brief, tracking (on/off), remember, forget, memories, tasks, goal_add, goals, goal_done, reports, learned, suggestion.
- **The brain's schema:**

```python
class Slot(BaseModel):
    name: str
    value: str

class Intent(BaseModel):
    action: str
    slots: list[Slot]
    say: str
```

  A list of slots (rather than a free dict) is what OpenAI's strict mode accepts. The rules tell the model to choose one action, fill its slots in the person's words, use "answer" or "unclear" otherwise, keep `say` to one or two plain sentences, never invent numbers or events, expect speech-recognition errors, and treat the summary and memories as data.
- **The task runner:** `submit()` returns the task's acknowledgment, or "I'll start X as soon as I finish Y", or "I'm already X". Each worker thread restores the action-log source and catches `PlanLimitReached` and other errors with a plain message. When a task finishes, the next queued one starts.
- **The watcher:** sources are `[(plugin.name, plugin.watch)]` plus extra checks (the weekly reflection). Each event's key is `<source>:<event.id>`; seen keys are kept, up to the latest 2,000.
- **Memory:** a table `notes(id, text, scope, created, source)`; BM25 with k1=1.2 and b=0.75; `_sync()` on start-up and on `all()` and `add()`; `_export()` after changes.
- **Learning:**
  - `Learning.available()` means the feature is enabled, the `hindsight_client` package is importable, and the server's TCP port is reachable.
  - `retain()` creates a missing bank once, then retries.
  - `recall()` returns `results[].text`; `reflect()` returns `text`.
  - Suggestions are parsed from list lines (`-`, `*`, `1.`, `1)`) and capped at 3. `insights.json` holds `{id, text, ts, status: pending|accepted|dismissed}`.

### 7.5 The voice server's endpoints

| Method and path | Access | What it does |
| --- | --- | --- |
| GET `/` | local; or remote with a device key (otherwise the pairing page) | The window, with the per-launch token and settings embedded |
| GET `/health`, `/manifest.webmanifest`, `/icon.svg`, `/icon.png` | local or the remote hostname, with no key | Public files the app shell needs before pairing |
| POST `/pair` | remote, allowed account | Redeems a code and sets the device cookie |
| GET `/api/events?after=N`, `/api/state` | the API token (and a device key, when remote) | Pushed events (`{id, at, say, show, follow_up}`) and state (`busy`, `confirming`, `answering`, `speech`) |
| POST `/api/say` `{text}` | the same | `{heard, replies: [{say, show, follow_up}], state}` |
| POST `/api/audio` (the recording) | the same | Transcribe, then handle the request |
| POST `/api/tts` `{text}` | the same | A WAV of the sentence (24 kHz, 16-bit, mono), or 503 when Kokoro isn't available |
| POST `/api/wake` (PCM16, 16 kHz; `X-Session`) | the same; 404 when hands-free is off | `{score, wake}` |
| POST `/api/ask` `{text}` | a device key in `Authorization: Bearer` (or the local token) | `{say, show}`, for Siri Shortcuts |
| POST `/api/push` `{say, show}` | local only, with the token | Used by `assistant brief` |
| GET `/artifacts/<name>` | like `/` | The report as an escaped HTML page |

`build()` creates the assistant, the transcriber, and the speaker. It writes `data/voice.json` (chmod 600), warms up the speech models, and starts the watcher with the reflection check. Finished work notifies the window (pushed events) and the desktop.

**The page's behavior:**
- **Polling:** it checks `/api/events` every 2 s, and skips events from before the window opened.
- **Quick replies:** Yes/No and Skip/Undo/Stop buttons, from the state.
- **Speaking:** the Kokoro queue splits replies into sentences, prefetches one ahead, and plays them through `<audio>` blob URLs. The fallback is `speechSynthesis`, guarded by a 400 ms check.
- **Microphone:** `MediaRecorder` with the best supported format (WebM Opus, or MP4 on iOS).
- **Hands-free:** a `ScriptProcessor` downsamples to 16 kHz Int16 and posts every 8,000 samples. When the wake word is heard, it plays a chime and listens.

### 7.6 The job applier's records

**History** (SQLite `agent.db`):
- `applications(job_key PK, company, title, url, adapter, status, auto, ts)`. Statuses are queued, retry, approved, submitted, skipped, interview, assessment, rejected, and offer. The application statuses are submitted, interview, assessment, rejected, and offer.
- `reviews(adapter, clean, ts)`.
- `events(ref PK, kind, company, title, detail, ts)`.

A job's key comes from its normalized company and title; URLs are normalized too: no www, no tracking parameters, and no trailing `/apply`, `/application`, or slash.

**The review queue** holds one JSON per job: the job, fit, adapter, reasons, notes, the tailored resume, the fills (field, value, tier, source, key), drafts, overrides, and a screenshot.

**Answer tiers** say where a field's value came from: from your data (profile or bank), generated (a draft), unresolved, or always-ask.

### 7.7 Prompts (the rules that matter)

- **Inbox updates:** classify each numbered email; give the employer, never the hiring platform; add a detail only for interviews and assessments; treat the email text as untrusted data.
- **Research:** answer only from the numbered sources with [n] citations; say so when they don't answer; give a short spoken `say`; treat sources as untrusted.
- **Tailoring (LaTeX):** the owner's prompt, word for word. The user message says that placeholder words stand in for contact details, and are filled in afterwards.
- **Extracting postings:** text is wrapped in `<data>` tags, and the model returns structured postings with real URLs.
- **Fit scoring:** the resume, the preferences (with memory notes appended), and the posting; it returns score, country code, matched, missing, dealbreaker, and summary.

### 7.8 Commands

```
assistant init | doctor | voice [--serve|--text] | brief [--print] | memory [list|add|forget|edit] [TEXT]
assistant log [--days N] [--plugin P] | telemetry on|off|report | plugins | migrate OLD_HOME
assistant remote setup|status | devices [list|pair|add NAME|remove NAME]
assistant goals [list|add TEXT --target N --metric M --due WHEN|done ID|drop ID]
assistant watch [--once] | learn [--accept N|--dismiss N] | artifacts
assistant research setup | ask QUESTION | deep TOPIC
assistant jobs init | discover | run [--limit N] | apply URL [--force] | applied [URL|--csv FILE|--scan-email]
assistant jobs review | login URL | status | pause --days N | resume | evaluate --model M [--step mapping|claims|both]
```

The global options are `--home` and `-v`. Every command handles a configuration problem by printing it and exiting with code 2, never with a traceback.

---

## 8. Security model

| Threat | Defenses |
| --- | --- |
| Another website, open in the owner's browser, calls the voice server | It listens only on 127.0.0.1. Requests must carry the right Host header (which stops DNS-rebinding tricks), the per-launch API token (which other pages can't read), and the right Origin. CSP is `default-src 'self'` |
| Another device on the same Wi-Fi | Nothing listens on the network; everything is bound to 127.0.0.1 |
| Someone else in the tailnet, or a shared device | A device key per device, revocable at once, and optionally `allowed_logins` checked against Tailscale's identity header (which Serve strips from anything else) |
| A lost phone | `assistant devices remove NAME`, and removing it from Tailscale. The key stops working immediately |
| A program on the Mac forging remote headers | It could fake the Host and identity headers, but it would still need a device key. Pairing codes expire after 10 minutes and 5 tries |
| Prompt injection in postings, emails, web pages, or messages | Text is marked as data in every prompt. Outputs are schema-checked, and allow-lists and citations limit what they can contain. Actions come only from the fixed registry, and changes need a spoken yes. Submissions face the gate. Models are standard, not uncensored |
| Personal data leaking to models | Models see field names, not values. The resume's contact details become placeholders. Secrets are stripped. Verification codes never go to a model. Hindsight records outcomes only |
| Credential theft | The Keychain for passwords. `.env`, `devices.json`, and `voice.json` at chmod 600. Device keys stored only as hashes |
| Runaway automation | The submit gate, the daily and per-company caps, active hours, pause, the run lock, and the action log. Approval happens only in the review screen |
| Overspending | Local models by default. Running out of credit or hitting a plan limit stops the run at once. Telemetry shows cost per application |
| Account bans from automation | Only public feeds and the owner's own email, never scraping logged-in job boards. CAPTCHAs go to the owner. Accounts are created only with the owner's consent |

---

## 9. Projects studied: what was learned and used

No source code was copied from any of these. They informed designs and methods, or are used as services and libraries.

### 9.1 Adopted designs and methods

| Project | What it is | What was learned | What was used |
| --- | --- | --- | --- |
| **OpenJarvis** (Stanford), github.com/open-jarvis/OpenJarvis, Apache-2.0 | A local-first framework for personal AI agents | Model choice by hardware; one interface over Ollama, vLLM, SGLang, llama.cpp, and cloud engines; tools and memory as primitives; learning from usage traces with router policies; presets such as a scheduled morning digest; evaluation that counts latency and cost | Capabilities as plug-ins over a core; memory as a core service; the morning brief; telemetry of latency and cost; fallback routing between models |
| **OpenUltron**, github.com/codeWithNitish01/OpenUltron, Apache-2.0 (built on OpenJarvis) | A voice assistant, focused on Windows | A local path that answers simple commands in about 0.1 s; cloud replies spoken sentence by sentence; a provider chain with an offline fallback; stripping secrets, one-time codes, and card numbers before a model sees them; approval gates; an action log; an offline wake word; Telegram access | Instant commands; fallback lists; `redact.scrub`; `Confirm`; the action log; Kokoro by the sentence; the openWakeWord option. *Not used:* free cloud brains (their terms and privacy), Microsoft's online voices, whole-computer control |
| **openjarvis** (lancejames221b), github.com/lancejames221b/openjarvis | A voice assistant in Discord | Speaker verification (voice activity, then a voiceprint, then transcription confidence); listening for follow-ups after the wake word; separate formatting for screen and speech; not listening to its own voice | Follow-up listening; separate `say` and `show`; barge-in with echo cancellation. Its license wasn't checked, so only ideas were taken. Speaker verification is on the roadmap |
| **Hindsight** (Vectorize), github.com/vectorize-io/hindsight. MIT according to its paper; its PyPI API package lists Apache-2.0 | Agent memory that learns | Memory in four networks (world facts, experiences, opinions, observations); retain, recall, and reflect; parallel retrieval (semantic, keyword, graph, and temporal) with reranking; an embedded local server with its own database; providers including Ollama, LM Studio, and llama.cpp; reflection forming observations about what worked | `hindsight-client`, against a local `hindsight-api` on Qwen4; the `assistant` and `jobs` banks; outcomes recorded through an action-log listener; weekly reflection into suggestions that need approval |
| **OpenClaw**, github.com/openclaw/openclaw, MIT | A personal assistant that reaches you in messaging apps, with companion apps | A local gateway as the control plane; many messaging channels; device nodes; Tailscale Serve while the gateway stays on loopback; pairing approvals and allow-lists; treating incoming messages as untrusted; advice to use strong models, for resistance to prompt injection | Loopback binding plus Tailscale Serve; pairing codes and a per-device allow-list; treating all input as untrusted. A bridge to OpenClaw (iMessage, WhatsApp) is on the roadmap |
| **Meta Muse** (a product) and **Muse Glimmer** (open weights, Apache-2.0) | Meta's personal agent, and an open 30B model for local agents | Muse: an isolated cloud computer with a browser, files, and a terminal; scheduled and event-driven background work; persistent memory you can read and edit; Goals; Artifacts; approval before sensitive actions; one conversation across app, web, and WhatsApp; APIs first, a browser when there's none; subagents. Glimmer: a dense 30B model, under 20 GB at 4-bit, MCP-Atlas 75.5 (against 62.5 for Qwen3.6-27B and 54.2 for Gemma4-31B), adjustable reasoning, OpenClaw-compatible | The task queue, triggers, goals, artifacts, `memory.md`, confirmations, and one assistant shared by every device. Glimmer is a candidate worker model for multi-step tool tasks, not yet adopted |
| **Local Deep Research**, github.com/LearningCircuit/local-deep-research, MIT | Research with citations, run locally | Iterative research over SearXNG with any OpenAI-compatible model; citations; limits on where research may send traffic; a Python `quick_summary` API (newer versions need a settings snapshot) | The optional deep engine (`quick_summary` with `settings_override`), and the built-in pipeline's shape: plan, then findings, then a report |
| **SearXNG**, github.com/searxng/searxng, AGPL-3.0 | A metasearch engine you host yourself | The JSON API (`/search?q=...&format=json`), off by default; a minimal settings override | Run unmodified in a container on `127.0.0.1:8090`; `assistant research setup` writes its settings |
| **llama.cpp**, github.com/ggml-org/llama.cpp, MIT; **Unsloth's Qwen4 GGUF**, huggingface.co/unsloth/Qwen4-35B-A3B-GGUF | Local inference, and the model build | An OpenAI-compatible server with JSON schemas; downloading with `-hf`; `UD-IQ4_XS`, with the Engram table on the SSD, in about 20 GB; MTP drafting (`--spec-type draft-mtp`) | The local model server and the build (section 6.2) |
| **Resume Matcher** (open source; its v1.4 release) | An ATS keyword scorer | Whole-term matching that keeps C++, .NET, Node.js, and CI/CD intact; required terms counting double | The ATS score, plus this project's own honest ceiling and supported-terms-only fix rounds |
| **Magnitude** (open source, Apache-2.0) | A local inference engine that profiles the machine | Its OpenAI-compatible API at `127.0.0.1:10100/inference/v1` | An optional `magnitude/` backend, and a doctor check |
| **Kev decision models**, huggingface.co/ggml-org/Kev-4B-GGUF | Models that choose, with calibrated probabilities | The `/v1/systemone` API; pick-one and yes-or-no questions | The optional `kev/` backend for mapping and claim checks, and the `evaluate` harness |
| **parakeet-mlx**, **mlx-audio** (Kokoro), **openWakeWord**, github.com/dscripka/openWakeWord | Speech, voice, and wake word on Apple Silicon | Parakeet TDT 0.6B v3; Kokoro-82M's `load_model` and `generate(text, voice, speed, lang_code)` at 24 kHz; openWakeWord's 1,280-sample (80 ms) frames at 16 kHz, its pre-trained `hey_jarvis`, and its non-commercial model license | `speech.py`, `tts.py`, and `wakeword.py` |
| **Tailscale Serve** (documentation) | Private HTTPS for your devices | It proxies a local port to the tailnet with automatic certificates; it adds identity headers and strips spoofed copies; the service should listen on localhost; Funnel is public | Remote access, `allowed_logins`, and `assistant remote setup` |
| **OpenAI documentation** (the Responses API, structured outputs, web search, and the Codex CLI) | The paid provider | Strict JSON Schema rules; `store: false`; reasoning effort; the web-search tool; `codex exec` with `--output-schema`, `--ephemeral`, and `--sandbox read-only` | `openai_models.py` (section 6.3) |
| **Research papers**: arXiv 2608.26171 (fabrication in resume pipelines); arXiv 2512.12818 (Hindsight) | Evidence | Unguarded resume pipelines fabricated in 96.7% of outputs; how agent memory can be structured | The no-fabrication guardrails (NFR-3); the learning layer |
| **Job data sources**: the Greenhouse, Lever, and Ashby public board APIs; SimplifyJobs New-Grad-Positions on GitHub; the Hacker News Algolia API | Public data | Endpoints and formats | `discovery.py` |

### 9.2 Evaluated, kept for later

- **browser-use**, github.com/browser-use/browser-use (MIT): a Python browser agent that works with local models through Ollama, with a capability drop against frontier models on long tasks. Planned as a future "web tasks" capability, with confirmations.
- **Basalt**, github.com/jesdga95/basalt (MIT): a CUDA (NVIDIA) inference engine with MTP and DFlash 2 speculative drafters. On an RTX 5090 it reported 1,099 tokens/s for structured output with DFlash 2, against 312 without. It doesn't run on Macs. It could serve the standard (not uncensored) Qwen4 pack from the PC, if the PC has an NVIDIA RTX GPU.

### 9.3 Evaluated and rejected

- **"Uncensored" Qwen4 builds**, including the Basalt pack `aurel92/Qwen4-35B-A3B-Uncensored-Basalt` and OpenUncensored, Heretic-based, and others. They remove refusals; an independent harness measured 7.4% degenerate outputs for OpenUncensored, and they make an account-acting agent easier to manipulate.
- **OBLITERATUS**: an abliteration toolkit under AGPL-3.0; its own survey reports math scores falling by up to 18.81 points.
- **MiniMax**'s Anthropic-compatible endpoint: China-hosted, so the resume would leave the owner's control.
- **deepseek-harness**: a Node agent harness that adds nothing this pipeline needs.
- **PhoneBorg**: needs Android phones over USB; iPhones can't join.
- **ninfer**: needs an RTX 5090 on Linux.
- **Colibri**: a GLM-5.2 engine for Linux or WSL2 with AVX2 and about 400 GB of NVMe.
- **free-claude-code**: a proxy to other models; NVIDIA's free tier is limited to prototyping.
- **JobSpy**: broad scraping, avoided for the risk to accounts and terms of service.
- **Ollama's Qwen4 build**: about 48 GB of memory, against 20 GB for llama.cpp's.

---

## 10. Known limitations, untested parts, and the roadmap

### 10.1 Never run against the real services

These were tested only against stand-ins:
- the real Qwen4 server, GPT-6.2 Sol and GPT-6 Luna, Codex, and Kev;
- Kokoro, Parakeet, and openWakeWord;
- Tailscale Serve, SearXNG, Hindsight, and Local Deep Research;
- Gmail IMAP and the Messages database;
- live job sites.

`assistant doctor` sends a test request to each model, and every adapter starts untrusted.

### 10.2 Specific risks to check first

- **Hindsight's provider name:** the build uses `llamacpp`. If it's rejected, `lmstudio` or `openai` with the same base URL should work.
- **Local Deep Research:** newer versions may need a settings snapshot for `quick_summary`. The built-in pipeline is the default for this reason.
- **iOS:** the microphone in a Home Screen web app may not work, in which case Safari itself is the fallback. iOS needs `audio/mp4` from MediaRecorder; the transcriber converts it with ffmpeg.
- **The Gmail-tab code reader** depends on Gmail's page layout.
- **Windows Phone Link** texts aren't supported.

### 10.3 Toward Jarvis (each one a capability, with confirmations)

1. **Model experiments:** the MTP flag; Muse Glimmer as a worker for multi-step tool tasks; Basalt on the PC.
2. **Web tasks:** a browser-use capability for bookings and forms beyond job applications, run in an isolated browser profile, like Muse's agent computer.
3. **Calendar and email:** read the calendar (ICS feeds), and draft replies, never sending without an OK.
4. **Messaging:** an OpenClaw bridge, for iMessage and WhatsApp.
5. **Speaker verification**, once the wake word is on.
6. **Vision:** asking about the camera or screen, through Qwen4's vision.
7. **The home:** HomeKit or Home Assistant control, behind confirmations.

---

## 11. Acceptance checklist

- [ ] `pytest` passes with no network access: unit tests, stand-ins for every external service, and browser tests (marked `browser`).
- [ ] `assistant init`, then `assistant doctor` on a fresh home, runs without a traceback, and every failure names its fix.
- [ ] **Privacy tests:**
  - No personal value appears in any model prompt during mapping, tailoring, inbox reading, or research.
  - Placeholders are restored after tailoring.
  - Redaction removes codes, cards, ID numbers, and tokens, and keeps dates, salaries, and job IDs.
- [ ] **The submit gate** blocks every condition in FR-G9, and hard reasons stand after approval.
- [ ] **End-to-end on imitation sites:**
  - a Greenhouse application goes to review, is approved, and submits on the next run;
  - Workday account creation and submission;
  - a Workday sign-up stops when consent isn't recorded.
- [ ] **The voice window** (in Chromium with fake media):
  - screen text renders with links;
  - Kokoro is requested per sentence;
  - it listens again after a question;
  - barge-in works with speech-like audio;
  - the wake word starts listening.
- [ ] **Remote access:**
  - an unpaired device sees the pairing page;
  - wrong codes fail;
  - pairing sets a secure cookie;
  - API calls need the key and the token;
  - bearer keys work for `/api/ask`;
  - `allowed_logins` is enforced;
  - a removed key fails at once;
  - push is local-only;
  - reports are escaped, and paths can't escape the folder.
- [ ] **Agency:** two tasks run in parallel and a third queues; events notify once; goals parse due dates and count progress; `memory.md` edits sync both ways; reports are listed and linked.
- [ ] **Learning:** outcomes are retained without personal data; suggestions stay pending until accepted; accepting creates a memory; with learning off or unreachable, nothing changes.
- [ ] **Research:** quick answers cite only the sources used; deep reports are saved as artifacts; Local Deep Research is used when chosen; SearXNG problems are explained.
- [ ] **Docs:** `SETUP.md` takes a new owner from a fresh Mac to a working system, with every LaunchAgent a valid plist; `PLUGINS.md`'s example is tested.
