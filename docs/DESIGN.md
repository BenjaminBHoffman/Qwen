# Design

This records how the assistant is built, where it differs from `assistant-spec.md` (version 5), and why. Sections
6 to 8 of the spec are a strong default; every departure below meets the binding requirements (sections 4 and 5)
and says what it gains. Requirement IDs refer to the spec.

## Shape

The assistant is a core that capabilities plug into (FR-F1). The core owns the shared services: memory, the
action log, telemetry, model calls, redaction, and (in later phases) the task queue, triggers, goals, artifacts,
the brief, and remote access. Capabilities import from the core; the core finds capabilities by name at run time
and never imports one (NFR-8.1).

Three rules shape every module:

- **One adapter per external service** (NFR-8.2). Today that is `net.py` for HTTP, `llm.py` for local
  OpenAI-compatible servers, and `openai_models.py` for OpenAI and Codex. A change in an outside API is fixed in
  one place.
- **Dependencies come in as arguments.** Clocks, sleeps, backends, file paths, and binaries are parameters with
  sensible defaults, so tests substitute stand-ins without patching internals.
- **Fail safe.** When a model gives nothing usable, the result is empty and the caller asks, reverts, or waits
  (NFR-3.3). Errors are plain sentences that say what to do (NFR-8.5).

## Direction: the Qwen pivot (under way)

The assistant is becoming **Qwen** (`docs/spec/qwen-spec.md`, version 2.0): a local, Muse-style agent in a native Mac
app, where the brain itself converses through a streaming pipeline (recognition, Qwen4 with tools and memory, and
streaming speech in the persona's voice), with a persistent queue of background work after the conversation. The
decisions it rests on, made with the owner on December 20, 2026: build on this repository rather than start over;
route models by job (Qwen4-35B-A3B where speed matters, Muse Glimmer 1.5 for planning and the browser once
evaluated); a two-stage sleep (doze after two idle minutes, with weights left cached; sleep after thirty more); the
wake listener inside the Mac app's process tree, for microphone permission; announcements spoken first and posted as
notifications when unanswered; a gatekeeper that approves on its own, asking only under the owner's rules or when
objective confidence checks fail (Q-SAFE1a), with purchases still denied, emails to the owner always allowed, and a
ten-second wait for messages; unanswered approvals that wait in a queue and resume the task from its checkpoint;
Qwen always knowing the Mac's location (rounded when it leaves); and late scheduled runs accepted.

**PersonaPlex is out.** Decisions 98 to 110 describe the PersonaPlex conversation, which phase Q1 removed: it never
transcribed the owner, couldn't call tools, didn't hear the brain's answers, could answer facts on its own, and
competed with the brain for the GPU (spec section 4). The lessons in decisions 107 and 108 (bounded queues, never
assuming a sample rate) still apply to the streaming pipeline. Decisions made while building the pivot are numbered
from 120, below.

## Decisions and departures from the spec

1. **Tests are `unittest.TestCase` classes, collected by pytest.** Pytest stays the runner (`pytest`, `-m browser`,
   the marker registered in `pyproject.toml`), but the suite also runs with no test dependencies at all
   (`python -m unittest discover -s tests -t .`). That let the foundations be proven in a sandbox with no package
   access, and it costs nothing on the Mac.
2. **Backends return token usage in their result** instead of through a thread-local variable (spec §6.4). The
   value travels with the call, so it can't be read by the wrong call on a reused thread, and tests check it
   directly.
3. **`LLM.structured()` takes a JSON Schema and a `parse` function** rather than importing Pydantic itself. With a
   Pydantic model the call is `schema=Model.model_json_schema(), parse=Model.model_validate`. The model-calling
   layer stays independent of the validation library, and a reply that fails validation hands over to the next
   model like any other unusable reply.
4. **Reading OpenAI responses.** Only `message` items whose `phase` is absent or `final_answer` are read. GPT-6
   models can send commentary messages too, and joining every message (as the spec says) could mix commentary
   into JSON. Incomplete responses are discarded rather than used truncated.
5. **OpenAI billing errors.** OpenAI now reports a billing problem on HTTP 429 with `type: insufficient_quota` and
   a specific code: `credit_balance_exhausted`, `organization_spend_limit_exceeded`, `project_spend_limit_exceeded`,
   `api_key_spend_limit_exceeded`, or `organization_usage_limit_exceeded`. All of them, and any code under that
   type, raise `PlanLimitReached` before any retry logic runs; ordinary 429s retry and honor `Retry-After`
   (capped at 60 s). Checking only `code == insufficient_quota`, as the spec says, would retry an empty account.
6. **No retry after a timeout.** A request that timed out may already have been processed and billed, so only
   connection failures (where nothing was sent) are retried.
7. **Provider messages are scrubbed** before they appear in errors or logs, and the 401 message never includes
   OpenAI's text, which echoes part of the key.
8. **The Codex route** adds `--json` so token usage can be read from `turn.completed` events (with `-o` alone it is
   lost). The child process gets no `OPENAI_API_KEY`, so the route can only use the ChatGPT plan it was chosen for
   and can't silently bill the API key.
9. **Grammar-enforced schemas.** llama-server turns a JSON Schema into a grammar; the model never sees the field
   descriptions, and number bounds aren't enforced. So the local backend also puts the schema in the system prompt
   (`sees_schema = False`), and every result is validated in code.
10. **`strict()` refuses what strict mode can't express faithfully**: recursion, non-local references, a top level
    that isn't an object, and objects with free-form keys. Silently forcing `additionalProperties: false` on a
    dictionary field would make the model return empty dictionaries forever. References are inlined (OpenAI
    accepts `$defs`, but grammar converters vary), which keeps one schema portable to every provider.
11. **Model strings fail early.** A string without a prefix must be a Claude model ID (`claude-...`); `gpt-6.2-sol`
    without `openai/` is a configuration error with a suggestion, not a request to Anthropic. Effort levels are
    checked against the documented set, only on providers that take one, and `gpt-6.2-sol@none` is refused before
    any money is spent.
12. **Redaction does more than the spec lists** (NFR-1.3): API keys with known prefixes, passwords written after
    "password", standalone opaque tokens, and passwords in link user-info are also removed. Codes count only within
    seven words of a trigger word in the same sentence, and a protecting label ("Job ID", "Order number", "#")
    keeps an ID. UUIDs and readable slugs stay, because Lever, Ashby, and Workday use them in public job links that
    the posting extractor must return unchanged.
13. **Memory notices file edits by content hash**, not modification time (FR-C3). Two writes within one clock tick
    share a modification time, so a time-based check can miss an edit; a hash can't. Every change syncs the file
    first, so `forget` never overwrites a line the owner just typed. The first sync between a database and a file
    only adds, so a stale or migrated `memory.md` can't wipe notes.
14. **YAML edits are line edits verified by re-parsing** (NFR-8.4), instead of a round-trip library. The edited
    text must parse to the original data with only the target value changed, or nothing is written. Unusual
    layouts are refused with a message, never guessed at.
15. **One HTTP client on the standard library** (`urllib`): every call needs a timeout, bodies are size-capped, only
    http and https are opened (redirects included), and loopback requests never go through a proxy.
16. **Telemetry prices** are the December 2026 list prices. Two honest gaps: the cache-write premium is left out
    until the usage field that reports written tokens is confirmed, and above 272K input tokens all input (cached or
    not) is doubled, so the estimate errs high. Models without a known price get no estimate, never a guess.
17. **Vague amounts aren't numbers.** `number("a few")` is `None`, so an action that would change something asks
    instead of guessing.

18. **Queued tasks keep their own context.** The context (the action-log source, the telemetry tag) is captured
    when a task is submitted, not when it starts, because a waiting task is started by whichever worker thread
    frees up, and that thread carries the previous task's context. `wait()` also waits for the end-of-task report,
    so a caller never sees "idle" before the owner has been told.
19. **The watcher keeps no shared state with the brief.** `info` events are only marked seen; the brief gets the
    same news from each capability's `brief()`, which owns that data. That avoids two processes (the voice server's
    watcher and `assistant brief`) writing one file. Each source has its own window, and a failing source keeps
    its window's start, even before its first success, so nothing is skipped. Delivery is at least once: a crash
    between delivering and saving could repeat one notification, which is better than losing one.
20. **Goals ask rather than guess.** "May" counts as a month only after a preposition ("by May"), so "I may get an
    offer" sets no date. Vague counts ("a few"), metric ties, and dates already past are questions back to the
    owner. "February" means the end of the coming February.
21. **Report names are ASCII and can't leave the folder**: no slash, no leading dot, and the resolved path must be
    inside `data/artifacts/`, which also stops symbolic links; a rebuilt index skips links.
22. **Remote access details.** Pairing codes avoid 0, O, 1, I, L, and U. A device name is checked before the code,
    so a typo in the name doesn't use up one of the five tries. "Last seen" is written at most hourly, because the
    page polls every two seconds. The allow-list fails closed: with `allowed_logins` set, a request without
    `Tailscale-User-Login` is refused, which covers tagged devices (Serve sends them no identity) and anything that
    didn't come through Serve; RFC 2047-encoded values are decoded first, as Tailscale's docs warn they may be.
    Remote setup requires MagicDNS, which Serve's certificates need. When `tailscale` isn't on the PATH, the macOS
    app's command-line binary is tried; that path still needs checking on the Mac.
23. **The ATS score is literal.** "ASP.NET" doesn't count as ".NET", and "APIs" doesn't count as "API", so the score
    never flatters. A term found in the tailored text but not in the base resume is reported separately, for the
    claim check. Percentages round half up (12.5 becomes 13).
24. **Which gate reasons the owner's approval clears** (FR-G9 says hard reasons stand but doesn't list them). Approval
    clears judgment calls: a low fit, unreviewed drafts, and an untrusted adapter, since reviewing is exactly what
    approval does. These stand: unanswered required or always-ask fields (a form can't be sent without them), a
    failed resume check, the daily and per-company caps, and the active hours. Treating the caps and hours as hard
    is the cautious reading; if the owner prefers that an approval may override them, it's a one-line change in
    `gating.py`.

25. **Remote requests are recognized without trusting Host alone.** Serve terminates HTTPS and forwards plain HTTP
    with `X-Forwarded-For` (Tailscale later added `X-Forwarded-Proto` and `X-Forwarded-Host`), but whether it keeps
    the original Host isn't documented. So any forwarding or Tailscale identity header also marks a request remote. A
    local browser never sends them, and a forged one only makes the request need a device key.
26. **No inline code anywhere.** The window's script and styles are separate files, so the CSP needs neither
    `'unsafe-inline'` nor nonces; settings reach the page as a JSON data block, escaped so it can't end its element.
    Beyond `default-src 'self'`, the CSP allows `blob:` audio (the spec's own sentence-by-sentence playback needs it)
    and forbids framing, `<base>`, and posting forms elsewhere. It is strict enough to block Playwright's in-page
    eval, which is why the browser tests poll from Python.
27. **The microphone uses echo cancellation but not noise suppression or automatic gain.** Barge-in needs the first;
    the other two would change the very levels the endpointing and barge-in thresholds measure. The 300 ms
    calibration accounts for room noise instead.
28. **Barge-in is armed only once the owner has used the microphone in that window**, so someone who only types never
    gets a microphone prompt because a reply started playing.
29. **The server depends on interfaces.** The assistant is a `Conversation`, and speech, voice, and wake word are
    `Transcriber`, `Speaker`, and `WakeDetector`. The real adapters (Parakeet or Whisper, Kokoro, openWakeWord) and
    the assistant itself plug in later, each checked against its documentation first.
30. **Hands-free uses an AudioWorklet in a 16 kHz audio context** (the browser resamples), rather than the deprecated
    ScriptProcessor the spec names. Chunks go to the Mac one at a time, in order.
31. **Two renderers, both safe by construction.** The server escapes everything before adding the few tags it allows;
    the window builds DOM nodes and sets only `textContent`, so a reply can't become markup. Both are tested with a
    script tag and a `javascript:` link.
32. **What a remote visitor without a key can load:** the health check, the manifest, the icons, and the stylesheet
    (the pairing page uses it). The window's script, the worklet, the API, and reports all need a key.

33. **History keeps a submission time apart from the latest status time.** The spec's `applications` table has one
    `ts`, which moves on every status change, so a job submitted yesterday that got an interview today would count
    as submitted today. The added `submitted` column keeps the gate's daily and per-company counts right.
34. **Trust means clean approvals since the last edited one.** An edited approval shows the adapter got something
    wrong, so the count of 5 starts again, the stricter reading of "5 clean approvals".
35. **URL normalization keeps job IDs.** `gh_jid` identifies a Greenhouse job on a company's own careers page, so
    only known tracking parameters are stripped (`utm_*`, `gh_src`, `lever-source`, `ref`, `source`, click IDs).
36. **pdflatex runs sandboxed.** Besides `-no-shell-escape`, kpathsea's paranoid mode (`openin_any=p`,
    `openout_any=p`, set in the environment) stops a reply from reading files outside its folder, such as
    `\input{/etc/passwd}`, into a PDF bound for an employer. Probed and tested: the read fails and nothing leaks.
37. **Placeholders are checked twice.** After the precise replacement, a broader net looks for every contact detail
    in the text with LaTeX escapes, braces, and spacing commands removed. Anything still visible stops the send with
    `PrivacyError` instead of reaching the model.
38. **The resume text check** (FR-G9 names it but doesn't define it) reads the PDF with pypdf, as structured mode
    already does, and checks the page count against the original, that no placeholder is left, that the name,
    email, and phone are readable, that there are no unresolved references, and that there's enough text for an ATS.
39. **Codes and options never guess.** Two different codes in one email, or two options that fit a value equally,
    give `None`, so the owner decides (NFR-3.3). Option matching adds number ranges ("5 to 7 years") to the spec's
    whole-word matching.
40. **ATS sender domains for codes are a setting.** The spec says "known ATS domains" without listing them; the
    default is the four adapters' platforms (Greenhouse, Lever, Ashby, Workday), subdomains included, and needs
    checking against real verification emails.

41. **Discovery reads only public feeds**, never pages and never an account. Lever's EU boards answer on
    `api.eu.lever.co`, so a watchlist entry carries its region; Ashby's unlisted roles are skipped. Lever and Ashby
    feeds don't name the company, so the name comes from the watchlist or from the source that linked the board.
42. **The watchlist grows from links**, as FR-G1 asks: any posting, from any source, whose URL is on a Greenhouse,
    Lever, or Ashby board adds that board, with the company name the linking source gave.
43. **The SimplifyJobs list is read from its `dev` branch**, which SimplifyJobs' repositories use as their default;
    the URL is a setting, and the branch needs a live check.
44. **LaunchAgents are generated, not hand-written.** Each is built in code and checked after it's written: absolute
    program paths (launchd neither expands `~` nor searches a shell PATH), a PATH that includes Homebrew and TeX,
    logs in `$ASSISTANT_HOME/logs`, and servers on 127.0.0.1 only. The kept-alive servers are marked `Interactive` so
    macOS doesn't throttle the voice and model servers in the background.
45. **Hindsight's agent is written only when learning is on.** It sets `HINDSIGHT_API_HOST=127.0.0.1`, the one
    Hindsight setting verified so far; its model-provider settings join in Phase 6, once checked against its docs.

46. **Fields are read by meaning, not by per-site selectors**: labels (`<label for>`, wrapping labels,
    `aria-label`, `aria-labelledby`), fieldset legends for radio groups, and `role=combobox` widgets with their
    listboxes. An adapter names only its form, its submit button, and its confirmation wording, which keeps the
    Lever, Ashby, and Workday adapters small.
47. **A combobox's typed search is cleared when no option fits**, so the search text is never submitted as an answer.
    Options are read only while visible, because a hidden option's `innerText` still holds its text.
48. **A submission counts only on the confirmation wording.** Greenhouse's real wording is matched loosely ("Thank
    you for applying", "Your application has been submitted") and needs a live check; every adapter starts
    untrusted anyway (FR-G9).
49. **Playwright is a runtime dependency**, since the adapters drive it. `forms.py` imports it only for type
    checking, so option matching still works without a browser.

50. **The owner's Mac** is an M4 Max with 64 GB of memory and over 100 GB free: the spec's defaults (Qwen4 at
    about 20 GB, MLX speech engines, two parallel model slots) fit as designed, so none was changed.
51. **The command line uses `argparse`**, from the standard library, rather than a third-party parser: one less
    dependency, and every command's configuration problem is caught in one place and exits with code 2.
52. **Serving lives in `voice/app.py`**, apart from `voice/server.py`, so the server stays about HTTP and security
    while wiring (the assistant, the watcher, announcements, SIGTERM from launchd) sits in one small module.
53. **An unquoted `wake_word: off` still means off.** YAML 1.1 reads it as `false`, so the setting accepts a string or
    a boolean, and `wake_phrase` treats both as off.
54. **Announcements reach every open window and a notification**, as FR-B5 and FR-E1 ask for finished tasks and
    notify events; a failing channel is logged and never stops the caller.
55. **The doctor's model checks spend a few output tokens per paid model**, as FR-I1 asks (one tiny request each),
    and check every model only once across all fallback lists.

56. **Fields kept by country are offered to the mapping model as one name** (`work_authorization`), and the job's
    country picks the answer (FR-G2). Found by the end-to-end test: the exact-name check discarded a correct mapping.
57. **An unreachable model in a job step means "nothing usable"**: unmapped fields go to the owner, claims count as
    unchecked, drafts aren't made, and tailoring falls back to the owner's own resume. Only running out of credit
    stops a run. Found by a test: the model layer raises when every model fails, and mapping let that escape.
58. **A clean approval corrects nothing the applier filled** from the owner's data or drafted. Answering an
    unresolved or always-ask field isn't a correction, so it still counts toward the adapter's trust (FR-G9).
59. **`latest_matches.json` keeps each match's country and posting text** (at most 8,000 characters), so a later run
    can tailor and pick work-authorization answers without fetching the posting again.
60. **Approved jobs go first**, reuse the resume the owner reviewed, and the owner's overrides fill their fields.
61. **Consent boxes are always-ask unless the profile records that consent** under `consents.`; government IDs,
    dates of birth, and signatures always come to the owner, whatever the mapping says.
62. **Imitation sites get a test subclass of the real adapter** with a local host list; the shipped adapters accept
    only their real hosts.

63. **The review screen's rules live in `review.py`**, tested here; `review_app.py` only lays the queue out and passes
    the owner's choices on. It binds 127.0.0.1:8501. It has never run here, since Streamlit can't be installed.
64. **A remembered answer goes where the applier found its question** by default: the field's profile entry, its
    saved question, or a new answer-bank question named by its label. A new profile field must be named.
65. **Answering by voice skips government IDs, dates of birth, and signatures** (they wait for the screen), uploads,
    and drafts. Spoken numbers become digits before matching, which a test showed was needed.
66. **A text message qualifies by naming a known ATS**, since texts come from phone numbers rather than domains.
67. **Messages' newer `attributedBody` is decoded by a heuristic** (the string after `NSString`); it needs checking
    against the owner's real database, and plain `text` is used when present.
68. **The Keychain is reached through `keyring`** (the Security framework) rather than the `security` command, so a
    password never appears in a process listing.
69. **Multi-step forms move on only when a step is complete.** Otherwise the job goes to review from that step, and
    the run after approval continues from the start with the owner's answers.
70. **Lever counts its own thanks page** (by wording or a `/thanks` address); a company's own success page isn't
    recognized, so that job goes to the owner instead of counting as submitted.
71. **Workday's `data-automation-id` names, Gmail's row classes, and Lever's and Ashby's confirmation wording** are
    encoded in the adapters and the imitation sites from current understanding, not from live sites. Each needs a
    live check before its adapter is trusted (every adapter starts untrusted).

72. **Decision models follow llama.cpp's `/v1/systemone` format** (verified against its announcement, PR 29818): a
    `state` and named `questions`; `choice` answers carry `choice`, `probabilities`, and `confidence`, and `noul`
    answers the probability of yes. Questions go 32 to a request, and a missing answer fails the call so the next
    model can take over. Kev's default address is port 9931 (`KEV_URL`).
73. **Decision models in a list are tried first, then the language models** (spec §6.4); a step that lists only
    decision models falls back to nothing, so the owner decides.
74. **Comparing models counts false passes first**: a mapping that fills a field wrongly, or an altered bullet
    accepted. The label cache now keeps each approved field's kind and options, so the answer key can be rebuilt.
75. **Structured mode renders with a separate headless Chromium in its own thread**, since the application browser
    may be visible; overlong pages are trimmed by halving the number of bullets to drop, about seven renders at most
    for seventy bullets.
76. **Leads count only once found on an employer's own board**, by the posting's link or the company's name, so
    LinkedIn and Indeed jobs are applied to at the employer, and the board joins the watchlist. Hacker News comments
    are read once.

77. **SearXNG's two failures read differently**: unreachable means start the container; a 403 means the JSON format is
    off (verified: SearXNG answers 403 for a format that isn't enabled), so run `assistant research setup`.
78. **Quick answers are given in the conversation**, since they take seconds; in-depth reports run as tasks. A
    report's sources list is built by code from the sources its text actually cites, numbered across sub-questions.
79. **Local Deep Research is called through its Python API** (`generate_report`, with `search_tool="searxng"`);
    when it isn't installed or fails, the built-in pipeline writes the report.
80. **The jobs capability turns its own outcomes into experiences** through an action-log listener, so the core's
    `Learning` service knows nothing of jobs. Experiences name the company, role, fit, and how it was sent; never
    answers or personal data.
81. **Hindsight's replies are read defensively** (a string, or `text`, `answer`, or `content`; recall as `results`),
    since the client's return types weren't documented where verified.

82. **Speech engines are verified library calls behind the window's interfaces**: parakeet-mlx's
    `from_pretrained(...).transcribe(path).text`, faster-whisper as the fallback, mlx-audio's Kokoro `load_model` and
    `generate`, and openWakeWord's `Model(...).predict(frame)`. They load in background threads; until ready, the
    window types or uses the Mac's voices.
83. **ffmpeg converts the browser's recording to 16 kHz mono WAV first**, so every engine reads the same format and
    the conversion is tested with the real ffmpeg.
84. **Claude Code runs without the Anthropic key in its environment**, so it uses the owner's plan; its isolation
    flags (`--tools ""`, `--strict-mcp-config`, an empty `--mcp-config`, `--no-session-persistence`,
    `--setting-sources ""`, `--system-prompt-file`) come from secondary references and need `claude --help` on the Mac.
85. **The Anthropic backend sends `output_config` through the SDK's `extra_body`**, so structured output and effort
    reach the API even through an SDK release that predates them; the API version noted is 2026-10-21.
86. **The browser agent follows Anthropic's browser use tool documentation** (`browser_toolset_20260801`): ordered
    batches, one result per call echoing `toolset_name`, the exact halt text, references from the executor's own page
    reads, and the security guidance: a host allowlist re-checked after every action, http and https only, uploads
    limited to the tailored resume, and the owner's confirmation before any submit click.
87. **The browser agent never sees the owner's values**: they're placeholders (`{{email}}`) typed in by the
    executor, and every page read, page text, and title is redacted back to placeholders; screenshots mask form values.

88. **`assistant init --launch-agents` installs the background services**, a small addition to the spec's command
    list, so the setup guide never asks a non-expert to run Python by hand; it writes each plist, checks it, and
    prints the `launchctl bootstrap` commands.
89. **The setup guide is tested**: its 23 steps are numbered in order, it names every LaunchAgent, and every
    `assistant` command in it parses with the real command parser, so it can't drift from the code.
90. **The example plug-in's own tests run in the main suite** (through `load_tests` in `test_docs.py`), so the
    example in PLUGINS.md is always one that works.
91. **`keyring` is a regular dependency**, since Workday accounts and the IMAP password need the Keychain; the speech
    engines, learning, Claude, and Local Deep Research are optional extras.

92. **The LaTeX sandbox no longer depends on the TeX configuration.** Found on the owner's Mac: kpathsea's paranoid
    mode allows absolute paths under `TEXMFOUTPUT` (or `TEXMF_OUTPUT_DIRECTORY`), and an inherited value let a compile
    read a file in macOS's temporary folder. `TEXMFOUTPUT` is now pinned to the compile folder and
    `TEXMF_OUTPUT_DIRECTORY` removed from pdflatex's environment, and pdflatex's `-recorder` list is checked after
    every compile: a read outside the folder and TeX's own trees (from
    `kpsewhich`), or a write outside the folder, rejects the result, and a missing list fails closed.
93. **Extracted PDF text spells ligatures out** (NFKC normalization, so "ﬂ" reads "fl"), and structured resumes are
    rendered without ligatures. Found on the owner's Mac, where Chromium's fonts turned "fl" into one glyph; left
    alone, the ATS score would have missed "Airflow", and real ATS parsers may stumble on it the same way.

94. **`TEXMF_OUTPUT_DIRECTORY` is removed, never set.** Since TeX Live 2024, pdfTeX uses it as `--output-directory`
    when the option isn't given; set to the compile folder, it made pdfTeX open the resume by its absolute path, so
    error lines named that path and the parser missed them (found on the owner's Mac; TeX Live 2023 ignores the
    variable). Removing it also keeps an inherited value from widening paranoid mode. The parser now accepts any path
    to the resume, and names errors in other files (such as a `.cls`) too.

95. **The local model sleeps when idle** (`--sleep-idle-seconds 600`, verified against llama.cpp's server
    documentation): after 10 minutes without requests it frees the model's memory and reloads it on the next request,
    so background work keeps it awake and nothing else has to manage it. MTP is never combined with it, since
    llama.cpp can fail to reload an MTP model after sleeping. Every model timeout leaves room for the reload.

96. **Each speech engine runs every model call on its own worker thread**, the one it loaded on. MLX ties GPU
    streams to the thread that created them, so loading Parakeet in the background and transcribing on HTTP request
    threads failed with "There is no Stream(gpu, 0) in current thread" (found on the owner's Mac; the tests' stand-ins
    didn't care about threads, and now one does). Kokoro had the same flaw, hidden by its fallback to the Mac's
    voices. The worker is a daemon thread, so a model still downloading never holds up shutdown.
97. **Errors say where they happened.** A failed transcription's message carries its reason, and the window says
    it couldn't reach the Mac only when no answer came back; otherwise it shows the Mac's own message.

98. **Live conversation uses PersonaPlex as the conversational front end, and hands actions to the assistant** (the
    owner chose "most natural talk, actions via handoff"). PersonaPlex can be wrong, so it never acts: each finished
    utterance is transcribed on the Mac and given to the assistant's instant commands and brain, which reply only for
    actions (or answers to one in progress); everything else stays with PersonaPlex.
99. **The engine runs in PersonaPlex Edge's own pinned environment**, as its own LaunchAgent, never in the
    assistant's; its host script imports nothing from the assistant, so MLX versions can't conflict (after session
    17's MLX thread bug).
100. **A persona's voice from a recording is built the way PersonaPlex's voice prompts are**: encoded with the model's
    codec and replayed on the assistant's channel with the text padded, saved in Edge's voice format (`embeddings`,
    `cache`) and keyed by the recording's SHA-256. Edge's server is reused unchanged: the host wraps the artifact's
    voice lookup and extends its voice list. Building uses Edge's internal generator steps (revision 9ef3ef7), so it's
    a live check after any Edge update.
101. **Personas are files** (`config/personas/*.yaml`): role prompt, reply style, voice, and handoff voice. A recording
    needs a written rights statement; cloning real people's voices without consent, including actors', is out of
    scope.
102. **WebSocket without a dependency.** The voice server is built on the standard library's HTTP server, so RFC 6455
    is implemented in `voice/wsproto.py` (handshake, masking rules, fragments, pings, size limits). The window's token
    travels as a subprotocol, since browsers can't set WebSocket headers; the origin and device checks are the same as
    every API's. The page policy names the server's own `ws://` and `wss://` address, which older Safari doesn't count
    as `'self'`.
103. **While the assistant holds the floor, PersonaPlex hears silence and isn't heard**, so it doesn't react to the
    assistant's speech; a question (a confirmation) keeps the floor until the owner answers.
104. **Handoff replies use Kokoro with the persona's handoff voice**, not the recording's voice: a known gap. The same
    voice would need either a cloning text-to-speech model or forcing PersonaPlex's text channel, both left for later.

105. **`assistant init` and `assistant jobs init` name the settings an existing file doesn't list**, with the
    template's own lines (comments included) under their section headers, ready to paste. They never edit the file:
    the owner's file is theirs, and a missing setting still works with its default. The file is read as data, so
    style and order don't matter, and a commented-out setting counts as missing, because it is.

106. **Tests never reach the owner's real machine, and never replace the test process.** `assistant duplex serve`
    looks for PersonaPlex Edge at `voice.duplex_artifact` (`~/personaplex-edge-q4` by default); on the owner's Mac,
    where Edge was installed, a test of the not-installed case instead replaced pytest with the real engine, and the
    run stalled. Tests now point every such location into their own folder, and the shared test base makes
    `os.execv` fail at once with an explanation, so a future slip is an error, not a hang.

107. **The live conversation's delay is bounded.** PersonaPlex answers one frame per frame it's given; when it fell
    behind, the bridge queued microphone audio without limit, so the delay grew and never shrank (the owner found
    Jarvis "very delayed"). Now at most six frames (480 ms) wait at the engine, and newer ones are dropped until it
    catches up (the handoff still hears every frame); the window drops queued playback beyond eight frames; and the
    window shows the delay and whether the engine keeps up, from Edge's own RTF.
108. **The window never assumes its sample rate.** It asks for a 24 kHz audio context, but both worklets convert
    between 24 kHz and the rate the browser actually runs at. Tested by forcing Chromium to 48 kHz: the previous
    worklet streamed at double speed (25 frames a second), which no engine can keep up with or understand. The
    audio context is also resumed if the browser starts it suspended (Safari, after a permission prompt).
109. **Only requests that address the persona by name reach the brain** (`voice.handoff: named`, the default).
    Running the 35B brain on every sentence competed with PersonaPlex for the GPU, and woke the sleeping local model;
    instant commands are still checked on every sentence, at no cost. `every` restores the old behavior.
110. **The assistant gives the floor back after 30 seconds without an answer**, and **voice recordings are cut to 10
    seconds**, since each conversation replays the voice before it starts; the cached voice's name records the
    limit, so one built from a longer recording is rebuilt.

111. **A gatekeeper decides every outbound action** (`core/gate.py`, after Muse's Sentinel): sending email or texts,
    adding events, visiting a new site or submitting a form during an errand, buying, and cloud image prompts. It
    answers allow, ask, or deny from `gate:` in `assistant.yaml`: deny wins, purchases are denied by default, blocked
    hosts are refused, each kind has a daily limit, and every decision is logged by kind and domain, never content.
    In conversation, "ask" is the usual spoken confirmation (`through()`); background work asks through an approvals
    queue, answered "approve" or "decline", where no answer means no. Failures after a yes aren't counted.
112. **An approval is decided exactly once**: deciding takes it off the queue under the lock. Found by the errand
    tests: a decided item stayed listed until the waiting work woke, so a second "approve" could overturn a decline.
113. **One browser agent engine** (`core/webagent.py`), extracted from the job applier, which keeps its exact rules
    and messages (its Chromium tests pass unchanged). Errands give it their own policy: a new site asks first, so
    does any click that submits, books, sends, or signs up, purchases are denied, nothing is uploaded, and the
    owner's details are placeholders. One errand at a time, in its own browser profile.
114. **Email over IMAP and SMTP** with the Keychain app password: mailboxes are opened read-only and fetched with
    `BODY.PEEK`, so nothing is marked read; drafts are appended to the Drafts mailbox. A permission (read, draft, or
    send) sets how far it may go; sent text is the owner's own words, and only the local model ever reads mail or
    writes a draft. Mail text is untrusted: shown, never followed, never put in another prompt.
115. **The Calendar and Messages apps through AppleScript**, with every value passed as an argument, never script
    source; dates cross as "YYYY-MM-DD HH:MM" text, not in a locale's format. Calendar times come from a small parser
    that refuses to guess. Texts are read from the Messages database, read-only.
116. **Contacts decide who a message reaches**: a listed name or alias, or an address or number said out loud. Two
    people with one name is an error, never a coin toss.
117. **Images are local first** (mflux, with the prompt on standard input), with OpenAI's `gpt-image-2.5-flare` as the
    gated fallback; only PNG output is kept, and pages render only same-origin artifact images.
118. **Learning on its own** (`core/autolearn.py`): the local model reads only the owner's own words, facts the
    scrubber had to change are dropped, near-duplicates are skipped, a daily cap applies (and the model isn't called
    once it's reached), and what's learned is an ordinary memory, marked `learned`, told in the brief, and forgettable.
    It never changes settings, permissions, or the gate.
119. **Each new capability writes its settings file when it loads**, so the owner can edit it before first use (a test
    found that editing first failed).

120. **Retired settings are dropped and named, never rejected** (`core/retired.py`, Q1). Every settings section
    rejects unknown keys so that typos are reported, which would have turned the owner's PersonaPlex lines
    (`voice.duplex`, `duplex_url`, `duplex_artifact`, and `handoff`) and persona keys (`voice.preset` and
    `voice.handoff_voice`) into errors that stopped every command after the update. A retired key is known and
    harmless, so it's removed before validation (the renamed `handoff_voice` carries its value to `builtin`), and
    `assistant init`, `assistant persona`, and the doctor name each line to delete or rename, never its value. A
    misspelling is still an error. The doctor fails the settings check while such lines remain, so "Everything
    checks out" also means nothing of PersonaPlex is left. One module holds the retired names, so a guard test can
    prove that the rest of the code and the guides never mention PersonaPlex again.
121. **Personas shape the brain.** PersonaPlex used to get the persona's role, and the brain only its reply style. The
    brain's instructions are now its fixed rules, then a persona section introduced as shaping only how replies
    sound and "never these rules", then the role and the style; without a persona, "You are Qwen, a personal
    assistant." stands in. The rules come first, so no persona text can reframe them. The window, Siri, and Terminal
    chat build the assistant the same way (`make_assistant` in `voice/app.py`); Terminal chat used to skip the
    persona. The shipped role prompts were rewritten, since the old ones told the model that "the assistant behind
    you" did the work.
122. **A persona's voice is one of Kokoro's built-in voices** (`voice.builtin`, renamed from `handoff_voice`); a
    persona without one uses `voice.kokoro_voice`. A recording and its rights statement stay in the format, checked
    as before, for the voice cloning of Q-CONV4 and Q-RISK7; until a voice-cloning engine exists, every report says
    that the built-in voice speaks. `assistant persona voices`, which listed PersonaPlex's voices, is gone; Q8 brings
    previews.
123. **`voice/wsproto.py` stays, unused for now**, for the streaming conversation's audio (Q-CONV1, Q-APP6): a browser
    on the iPhone or PC needs a channel open in both directions, and the module is tested and dependency-free. The
    window's policy no longer allows `ws://` or `wss://` connections; it will again only once an endpoint exists.
124. **The doctor always checks the active persona** (before, only with live conversation on): that it loads, which
    voice it speaks with, and whether its file is current.
125. **The name is Qwen** (`name: Qwen`, with the `qwen` persona as the default, Q-PERS3). The package and the command
    stay `assistant`, so nothing the owner has set up (the virtual environment, the LaunchAgents, Siri's URL)
    changes, and the owner's own `assistant.yaml` keeps its name and persona until they change them.
126. **Ruff's findings are fixed in the code, not silenced.** Its first run on the Mac reported 50. Type variables
    became PEP 695 type parameters where ruff asks (module-level generic functions; it leaves methods alone),
    `try`/`except`/`pass` became `contextlib.suppress`, en dashes in strings became `\u2013` escapes (the text is
    unchanged), and imports are sorted as ruff's isort sorts them. One closure in the jobs capability's code sources
    now binds its browser tab when it's made (B023): with two webmail sources, both would have read the last tab.
    One setting changed: `examples/notes-plugin/src` is a first-party root, since the example is this repository's
    own code, and the example test's `# noqa: E402` comments went, because ruff already allows imports after
    `sys.path.insert`.

127. **The lifecycle lives in the core, in the voice server's process** (`core/lifecycle.py`, Q2), so it's tested in
    Python and works without the Mac app; the app (Q7) will show it and send Wake and Sleep, and may later stop the
    voice server itself while Qwen is asleep. The state is derived from timestamps and counts (the last request, the
    last task's end, running tasks, held models), with awake over working over dozing over asleep, so a fake clock
    tests every rule. Dozing stops the local model but keeps speech recognition and the voice loaded if they are (a
    few GB), so waking from a doze is quick, as the spec's two seconds needs; asleep unloads them too. The voice
    server starts dozing, with speech loading in the background as before (NFR-4.4). The wake-word engine is never
    unloaded, since it's what wakes Qwen.
128. **Speech engines unload on their own worker thread and give MLX's memory back** (`mx.clear_cache()`, or
    `mx.metal.clear_cache()` before MLX 0.24: verified in MLX's sources). Any use loads them again, on the same
    thread (decision 96), so a request after a sleep just waits for the model. A model that failed to load isn't
    tried again for a minute, so the lifecycle's two-second ticks can't loop on a missing download.
129. **The local model runs as a child of the voice server** (`core/localmodel.py`), the default
    (`lifecycle.local_model: managed`). Its readiness is `GET /health` answering 200 (503 while loading: verified
    against llama.cpp's server README). Without `--sleep-idle-seconds`, since the lifecycle stops it and a sleeping
    server's health couldn't be told from a loading one's. It stays in the voice server's process group, so launchd
    stops both together; a PID file, checked against the process's command line, lets a restarted voice server find
    the one it started before a crash. A server it didn't start (the old `com.assistant.llama`) is used but never
    stopped, and the doctor and `assistant init --launch-agents` say how to remove it. A server that keeps exiting is
    started at most three times in five minutes. `external` brings the always-on agent back.
130. **Borrowing a model doesn't restart the quiet minutes.** A model call outside a task (the watcher's checks every
    fifteen minutes, a command in Terminal) holds the model while it runs and briefly after, and shows as working, but
    only the owner's requests and real tasks count as activity. Otherwise the watcher would keep Qwen from ever
    falling asleep.
131. **Other processes ask the voice server for the model** (`POST /api/lifecycle/need`, local only, with the token
    from `data/voice.json`), which starts it and keeps it ten minutes from each call. With no voice server running,
    they use whatever runs, as before. Every model call in the voice server holds the model through the same hook on
    the local backend (`LocalBackend.ensure`), so the rest of the code doesn't know the lifecycle exists.
132. **Power** (`core/power.py`, from the macOS manual pages; a live check): `caffeinate -i -w <pid>` while work runs,
    which can't outlive the voice server; `pmset -g batt` for the power source. Heavy tasks wait for power unless
    `on_battery: allow`; a scheduled job run on battery is skipped with a note, and keeps the Mac awake while it
    runs (`assistant jobs run --scheduled`, which the LaunchAgent now passes). Catching up on missed runs is Q4's.
133. **Only the owner wakes Qwen**: requests, the wake phrase, the Wake button, and a paired device. Its own replies
    don't (the window's per-sentence voice requests), or "go to sleep" would be undone by its own answer, and nor do
    the window's polls. Pressing the microphone wakes it before the recording arrives, so the models load while the
    owner speaks. Known limit: Hindsight (optional learning) calls llama-server itself, so its own model calls work
    only while the model runs.

134. **The "Qwen wake up" model is trained here, not with openWakeWord's trainer** (`voice/waketrain.py`). In 2026
    that trainer fails out of the box on Python 3.12 (no piper-phonemize wheels, torchaudio changes, moved
    configuration keys, per a maintained write-up found while verifying it), and it needs Piper, PyTorch, and about
    20 GB of downloads. openWakeWord's models are small classifiers on its frozen speech features, so this trains
    one with numpy: clips said by every English macOS voice (`say`, verified against its manual page) plus the
    owner's recordings, each fed through openWakeWord's own `AudioFeatures` 80 ms at a time, exactly as at runtime;
    four augmented copies of each clip, over the room's sound at random positions, levels, and loudness (two
    copies left held-out detection at 88% with a near miss at 0.53; four reached 100% with the nearest at 0.18).
    It's exported as ONNX in the shape openWakeWord's `Model` reads (input 1 x 16 x 96, output 1 x 1, verified in
    its model.py) and checked against the numpy network before it's saved. The model lives in the home folder's
    `data/wakewords`, since an update's `rsync --delete` would remove one saved in the repository; sent back, it can
    ship there (Q-WAKE1).
135. **The listener is a process of its own** (`assistant wakeword listen`), in a Terminal window for now, which
    holds the microphone permission; from Q7 the Mac app runs it in its process tree (Q-WAKE2, Q-RISK3). It ignores
    the phrase while Qwen speaks (the voice server counts each sentence's audio length, queued after the one before),
    resets the detector and waits two seconds after each detection, and wakes Qwen through the lifecycle's API with
    `listen`, which makes only the window on the Mac say "I'm listening." and listen: events now say where they're
    for, and other devices' windows just show them.
136. **Clips are measured over the room's sound, never digital silence** (`voice/wakeeval.py`, Q-WAKE3). The first
    evaluation padded clips with zeros, and a model trained over room sound scored 0.00 on everything, the phrase
    included; over noise, 0.99. No microphone produces digital silence, and `say`'s clips begin and end with it. The
    report sweeps thresholds from 0.05 to 0.95 and recommends the lowest, never below 0.2, that wakes for nothing in
    the held-out clips and less than once in two hours of background; when none does, it recommends nothing.
137. **The voices are asked to say "kwen wake up"** (`--sounds-like`), since some read "Qwen" letter by letter; the
    owner's own takes teach the model how they say it.

138. **Muse Glimmer 1.5 plans; it isn't the brain** (researched December 21, 2026). Independently it scores 31 to
    Qwen4-35B-A3B's 24 on Artificial Analysis's index, 74.1 to 63.0 on DeepSWE, and uses about a third of the output
    tokens per task; but it's dense, so an M4 Max decodes it at about 24 tokens a second (38 with speculative decoding)
    against roughly 90 to 130 for a Qwen of that design, its reasoning can't be turned off, and its closed-book
    knowledge is weak (21%). A brain that answers in a second or two can't absorb that; background planning can. So
    `planner.model` stays Qwen4 until the owner downloads Glimmer (`planner.glimmer`) and measures both on the Mac
    (`assistant tasks compare`, Q-MOD3). Glimmer runs as a second llama-server on port 8081 with `--jinja` (its chat
    template is in the GGUF), started only when a plan holds it and stopped after, so both models together stay near
    40 GB; its reasoning effort goes to the template as `chat_template_kwargs.reasoning_effort` (a live check).
139. **The task queue is SQLite, with checkpoints** (`core/taskstore.py`, `core/executor.py`). A step is marked started
    before it runs and done after; only finishing moves the checkpoint. After a crash, a task resumes at its
    checkpoint, except that a step caught mid-way runs again only if its action is repeatable; otherwise the task
    waits for the owner. Planning happens in the background, so the conversation never waits on Glimmer. A step that
    asks for confirmation makes the task wait; approving reruns the step and carries out its confirmation once, so
    nothing is done twice. Pause and cancel take effect between steps. Known limit: one-off long actions (a job run, a
    report) still use the in-memory runner, so a crash interrupts them; Q4b moves the scheduled job runs into the
    queue.
140. **Plans are proposals** (`core/planner.py`). The schema's enum lists only the capabilities' actions (never the
    core's), and code drops unknown actions and undeclared slots and refuses plans with no usable step or more than
    twelve, which sends the request to the next model, and then to a plain failure: a plan is never guessed. The goal
    is the owner's words, given as data.
141. **Found by the tests:** with nothing to skip, `next_queued` asked for `id NOT IN (NULL)`, which SQL never counts as
    true, so no task would ever have started; the condition is now left out. And an edit script's own check caught a
    bulk replacement that had made a property call itself.

142. **Schedules are parsed by code, from how the owner says them** (`core/schedules.py`, Q-SCHED1). The brain only
    picks out the "when" and the "what"; the rule comes from fixed patterns (every day, weekdays, weekends, named
    days, days of the month, one-offs through the calendar's own parser, moved into the core as `core/when.py`), and
    anything else is refused so Qwen asks. Times are local wall-clock times, computed through the Mac's own time zone
    rules, so 8 AM stays 8 AM across daylight saving. A new schedule is read back with its next run and kept only after
    a spoken yes. A due schedule queues one task; runs missed while the Mac was off or asleep run once and say they
    ran late, and the rest are skipped (Q-SCHED2). Nothing schedules a wake-up.
143. **The job runs and the morning brief are Qwen's own schedules**, replacing `com.assistant.jobs` and
    `com.assistant.brief`: built in once at the same times, and cancelled for good if the owner cancels them. A
    scheduled job run now waits for power inside the lifecycle's `work` instead of being skipped on battery; the brief
    is saved as the brief command saves it. A one-step task, as most scheduled ones are, announces its step's own
    answer rather than "I finished". `assistant init --launch-agents` and the doctor say how to remove the old
    agents.
144. **Work asked for during a conversation waits for it to end** (Q-CONV3): the task is queued with `deferred` while
    Qwen is awake, and starts when the conversation is over, unless the request says "now", "right away", or the
    like, or the owner says "start task N now". Scheduled work isn't held back.
145. **Background model calls give way while the owner is talking** (Q-CONV5): a turn lasts from the owner's request
    until Qwen's reply has played, plus eight seconds for an answer; a model call from inside `work` waits that out at
    its start, for a minute at most, so background work is slowed, never stopped. The mark is per thread, not a
    context variable, because the in-memory runner runs each task in a copy of the context it was asked in.
146. **Plan steps name the capability and the action** (`jobs.apply`), since two capabilities can both have a
    `status`. Found by the tests: `str.capitalize()` again turned "AM" into "am" in a spoken confirmation; and a
    daylight-saving test left the process on New York time for the tests after it, which made three others fail
    until its reset moved outside the patched block. An older `tasks.db` gains the new columns when it's opened.

147. **The gatekeeper approves on its own** (Q-SAFE1; `core/gate.py`). `gate.ask` now defaults to empty; an existing
    `assistant.yaml` keeps its full list, so that install keeps asking until the owner trims it: a safety setting
    isn't changed under them. The owner's spoken rules ("always check with me before texting anyone but Mom") are
    parsed by code into kind, person, site, and exceptions, kept after a spoken yes in `data/gate_rules.json`, and
    listed by "what are your rules".
148. **The confidence checks are code** (Q-SAFE1a). Matched exactly is `Contacts.knows`; first contact is a hash of the
    target in the gate's ledger; Qwen's own plan is every task step, which runs inside `acting("plan")`; untrusted is
    set by the capability, and always by errands, whose targets come from web pages; the model's own score is the
    brain's `confidence` against `gate.confidence` (0.7). The person and site checks apply only to what reaches a
    person or a site, not to calendar events or cloud images. Every plan step asks, even a scheduled one made from
    the owner's words: strict on purpose for now. Qwen says why it asks.
149. **Some things go without asking, and messages give a moment** (Q-SAFE1b, Q-SAFE1c). After the deny list,
    blocked sites, and daily limits, an email to the owner's own address is always approved. A message approved on
    its own waits `gate.message_wait_seconds` (ten) with a spoken notice, and "stop" cancels it. Approvals made on
    its own in the background are announced.
150. **Background approvals have two phases, and nothing goes twice** (Q-SAFE3). A step first waits
    `gate.approval_minutes` in place; with no answer it hands its question to the queue (Q4a's waiting state), and a
    later yes reruns only that step, without waiting again. That skip was found while writing the test: the rerun
    would have waited another fifteen minutes. Every outbound action in a task has a fingerprint (task, step, kind,
    target, summary) recorded when it's done, so a rerun after an approval or a crash says "Already done" instead of
    sending again. Declining stops the task. Found on the first run: the wiring was attached before the gatekeeper
    existed, so every start failed at once (76 errors, one cause).

151. **Announcements are said first, and become notifications only when nobody answers** (`core/announce.py`,
    Q-NOTE1 and Q-NOTE3). Every announcement in the voice server goes through one announcer: a task finished or
    failed, an approval, a reminder, a capability's news, and the notices that can't wait. Whether anyone heard is
    the windows' own report (`/api/heard`: said, busy but will say it, or Got it), never a guess. No report within ten
    seconds (a minute when a window said it's busy) means a notification then. Once said, any request from the owner,
    from any device or Siri, answers it within twenty seconds (`announce.listen_seconds`); an approval waits for
    approve or decline instead. One settled elsewhere is dropped, said or not, and notifications that fall due together
    go out as one. In other processes (Terminal commands) no window can say anything, so they notify at once, as before.
    The rules are a function of the clock and what has happened, like the lifecycle's, so a fake clock tests each one;
    each test was checked by breaking its rule (all ten caught).
152. **Mid-conversation, an announcement waits for the pause and is mentioned briefly** (Q-NOTE2). "In a turn" is the
    lifecycle's own measure (from the owner's request until Qwen's reply has played, plus eight seconds), so
    announcements and background model calls give way by the same rule (decision 145). It waits two minutes at most.
    The brief mention is the caller's ("I finished the morning brief; it's on screen") or the first sentence, with the
    whole of it on screen. A notice that can't wait ("Sending to Sam in ten seconds; say stop to cancel") is said at
    once, even mid-turn, and never notified: by the time a notification arrived, it would be moot.
153. **Quiet hours are 10 PM to 7 AM by default, and the Mac's Focus counts where it can be read** (Q-NOTE4;
    `core/focus.py`; the owner kept the proposed default). Both skip the speaking: the windows show the announcement
    silently and the notification goes out at once. Focus has no public interface for a program without an app: its
    state is in `~/Library/DoNotDisturb/DB`, which needs Full Disk Access outside Terminal, misses a Focus shared from
    the iPhone or set by place, and was reported broken on macOS Tahoe by one user and working by others. So an
    unreadable Focus counts as off, the voice server logs why once, and the doctor reports what it sees without
    failing, since quiet hours still work and Terminal's permission says nothing about the voice server's. The Mac app
    (Q7) will learn Focus from macOS itself, through a Focus filter, which needs no permission.
154. **Notification buttons only ever open the paired window** (Q-NOTE3, Q-SAFE3). ntfy's `http` buttons would carry a
    key through ntfy.sh, where anyone who knows the topic can read it, so the push has `view` buttons (Open, Approve,
    Decline) that open `/?approval=N` over Tailscale. There the window shows what waits (`/api/approvals`) and a tap
    decides (`/api/decide`, with the token, and a device key from the phone). A link never decides by itself, and
    opening one decides nothing (a browser test proves both). The tap of the notification itself goes to the same
    place, since ntfy's iPhone app may not show buttons. Decisions bypass the conversation's routing, so a dialog or
    a question in progress can't take an "approve" meant for something else. Without remote access nothing is linked,
    since 127.0.0.1 means nothing on the phone. The Mac's banners have no buttons until the app (Q7); a title that
    isn't plain ASCII is RFC 2047-encoded, as ntfy's documentation suggests.
155. **Reminders are their own step, never a plan** (Q-NOTE1). "Remind me tomorrow at 3 to call the bank" used to make
    a schedule whose goal went to the planner, which would fail ("couldn't turn that into steps") or plan something
    else. Now `remind` reads it back with its time and, after a yes, keeps a schedule whose one step (`qwen.remind`)
    says "Reminder: call the bank." and is announced as a reminder. `parse_rule` finds a time anywhere in what it's
    given, so `split_when` looks for the run of time words: the one said first and followed by "to", else the one at
    the end, else the only one ("call the bank tomorrow to ask about the loan" keeps "call the bank to ask about the
    loan"). "For 3" before a time means "at 3".
156. **Found while building reminders: "tonight" meant 9 AM, and a time on its own wasn't understood.** The
    schedule parser's part-of-day pattern needed a word boundary before "night", so "tonight" fell to the 9 AM
    default, which by mid-morning had passed, so "remind me tonight" was refused. "Tonight at 9" was 9 AM there and in
    the calendar's parser too, which moved only 1 to 7 to the afternoon. "At 3" with no day returned nothing, since a
    one-off needed a day word. Now "tonight", "evening", and "night" move a bare hour to the evening, "tonight" alone
    is 9 PM, and a time or a part of the day with no day is its next occurrence. Each was a failing test first.
157. **Found by a browser test: the Mac's window didn't listen after "I'm listening." when its last request was
    typed** (decision 135). The window applied its rule for replies (listen again only after a spoken request, FR-A5)
    to pushed events too, so the wake phrase heard on the Mac left a window last typed into silent. Events now listen
    on their own terms: the wake event always, on the Mac; an announcement only where the microphone has been used in
    that window, decision 28's rule for barge-in, so nobody who only types gets a microphone prompt.
158. **"Okay" and "thanks" are instant commands**, since they're how the owner answers an announcement; through the
    brain, a reply of "Okay." would load the 20 GB model. A pending question still takes "okay" as yes first.
159. **Found reviewing Q5, each with a test that fails without its fix:** the announcer's check read whether the owner
    was talking only when something was already held, so an announcement arriving between its two looks could be
    released mid-turn (reproduced with a lock that lets it in at that moment); the window didn't report the second of
    two announcements in one poll as waiting, so behind a long first one it could become a notification before its
    turn; and the executor, if announcing a task's end raised, tried to fail the finished task ("can't be failed"),
    where it now logs the problem.

160. **Q6 is built in two parts** (December 22). **Q6a** is the streaming brain, delivered over the paths the web
    window already uses: the window still detects the end of a turn and uploads it, and the answer streams back.
    **Q6b** is the core's own audio stream for the Mac app (Q7): the end of the turn detected on the Mac, and
    recognition as audio arrives, which the installed Parakeet engine supports (`transcribe_stream`, Q-RISK10).
    The halves have different clients, and Q6a alone takes most of the latency out (decisions 162 and 167).
161. **The conversation streams with tools only on local models** (Q-CONV1, Q-LOC2). A lookup's result (texts,
    email, the calendar, where the Mac is) goes back to the model, so the streaming brain runs only on providers
    that are local (`local`, `glimmer`). For a cloud model, and whenever streaming can't start or the model says
    nothing usable, the structured brain answers as before, with what it already saw. That last case also covers
    llama.cpp mistaking an instruct model for a thinking one, which puts its tool calls in `reasoning_content`
    (llama.cpp issue 20809). A stream that fails after Qwen has spoken apologizes rather than starting over,
    since words already said can't be taken back.
162. **Lookups answer through the brain; acting tools end the turn** (Q-CONV2, Q-SAFE1a). `Action.lookup` marks what
    only reads and answers within seconds: the job search's status and lists, the inbox, an email, the calendar,
    texts, a web look-up from snippets, the weather, and the core's lists. Their answers go back to the model, which
    says what it found. Any other tool runs as a request from the owner, and its own reply (a question, a
    confirmation) ends the turn. Each acting tool takes a `confidence` argument, which the gatekeeper receives as
    the structured brain's confidence (Q-SAFE1a). Commands that are only ever instant ("okay", "stop") aren't
    offered as tools. Tool names join capability and action with `__`, since OpenAI-style names can't have dots.
163. **The lookup budget**: a lookup runs on its own thread, in the caller's context (the action log's source),
    with the gatekeeper's owner context set there, since that is thread-local. Past a second, Qwen says "Let me
    check." once. Past `brain.lookup_seconds` (five), the lookup is handed to the background still running, the turn
    ends with "I'll keep at it and tell you when I have it", and the answer is announced when it comes (Q5).
164. **Turns are remembered as the model saw them** (Q-CONV7). The history keeps each exchange: the owner's words, the
    model's calls, the tools' results, and what it said; instant answers too, with what they showed. It holds eight
    exchanges or 12,000 characters, dropping whole exchanges from the oldest so no result loses its call, and it's
    scrubbed of secrets. Each turn's data (the time, the place, goals, recalled memories, capabilities' state) goes
    only in that turn's message and isn't kept. The start of every request (the rules, the tools, the history)
    therefore stays the same from turn to turn, and llama-server's prompt cache can reuse it. The old brain rebuilt
    one large prompt every turn.
165. **Facts only from tools, read as facts that change or belong to the owner** (Q-CONV9). The rules forbid answering
    the weather, the calendar, texts, email, tasks, schedules, prices, news, scores, or the date and time from the
    model's memory; the turn's data carries the time and place. General knowledge ("the capital of France") is still
    answered directly. Requiring a search for every fact would make each such question a web round trip. The owner
    was asked, and this is the default until they choose otherwise.
166. **Streaming to the window uses the existing endpoints** (Q-CONV1, Q-CONV6). `/api/say` and `/api/audio` answer
    with server-sent events when the request's `Accept` asks for them, and with one JSON object otherwise (Siri,
    Terminal, older windows). The events are `heard`, `say` (a sentence), `reply`, and `done`, the last with the
    state and the turn's timings. A new request from the same device cancels its turn still in flight. A window that
    hangs up stops the turn at its next piece, which closes the request to llama-server, which stops generating; a
    secondary source measured that, so it's a live check. The answer closes its connection when it's done, so no
    length is needed. Tailscale Serve passes streamed answers through unbuffered, which is a live check too.
167. **The window speaks as the answer comes** (Q-CONV1, Q-CONV6). Each sentence's voice is fetched in order, one
    ahead of the sentence playing (decision 177), and the first plays at once; the sentences fill in one line on
    screen. Talking over Qwen, Esc, or
    a new request stops the speech and aborts the turn. The end of the owner's turn adapts: 550 ms of quiet after a
    short answer, rising with the length of what was said to a second, where it was a fixed 1.2 seconds. With
    stand-ins, the end of a turn to audio playing measured 36 to 50 ms; that's the pipeline's own share of the
    one-second target, and the real engines' share is a live check (Q-RISK1).
168. **The weather and the Mac's location** (Q-CONV8, Q-LOC1, Q-LOC2). The weather comes from Open-Meteo, with no
    account. The location is `location:` in assistant.yaml, set by `assistant location "town, state"` through
    Open-Meteo's geocoding, until the Mac app reports it from Core Location (Q7). Coordinates leave the Mac rounded
    to two decimal places, about a kilometer. A forecast is kept for ten minutes. "What's the weather" and "will it
    rain tomorrow" are answered without a model; as a lookup, the whole week goes to the brain. Units default to
    Fahrenheit (`config/weather.yaml`). The weather is on by default for new homes; an existing `assistant.yaml`
    needs `weather` added to `plugins:`.
169. **Found while building Q6a**: the streaming window spoke a whole reply as one piece, so its voice came in one
    long fetch. The existing browser tests caught it, and replies are now split into sentences before they're
    spoken. The weather said "a 80 percent chance"; numbers now take the article they're said with ("an 80", "an
    11", "a 10").

170. **The audio stream is a WebSocket on the voice server, for this Mac only** (`/api/stream`, Q-APP6, Q6b). The
    app captures and plays audio itself (Q-APP4), so the core needs a channel open both ways: the WebSocket layer kept
    from the PersonaPlex era (decision 123) carries it. It needs the token as `X-Assistant-Token`. A web page can't put
    a header on a WebSocket, so no page can open it, and an `Origin`, when sent, must be the server's own; requests
    from other devices are refused. The web window keeps its own path (Q6a). A Unix socket, the spec's other option,
    can come with the app if it's wanted.
171. **The stream's protocol** (`voice/stream.py`). The app's first message gives its rate, format (16-bit or float),
    and channels, never assumed (a lesson from the owner's Mac). The core converts to 16 kHz mono with a running
    average then interpolation, so little aliases; sending 16 kHz already is best. Back come states (listening,
    hearing, thinking, speaking, or dozing and asleep), partial and final words, and each sentence as a `say` message
    followed by its WAV. Without the natural voice, `"audio": false` asks the app to say it itself. The app sends
    `played` as each sentence ends, `stop` for its Stop button, and `text` for typing.
172. **The core finds the owner's turns** (Q-CONV1). The room's noise is measured on the stream's first 300 ms, from
    the quietest frame and capped, so someone already talking can't deafen the detector, and it's followed while
    nobody speaks. A turn starts after 60 ms of speech over that noise and keeps the 300 ms before it. It ends after
    550 ms to a second of quiet, as in the window (decision 167), and after the full second when the words so far end
    mid-thought ("and", "um"). It lasts 30 s at most. Timing is by the audio itself, not the clock. A test found that
    without the measurement, a room louder than the default floor looked like speech and opened a 30-second turn.
173. **Recognition as the audio arrives** (Q-RISK10). Parakeet's `transcribe_stream` gets the turn in half-second
    chunks, every call on the engine's own thread as MLX requires (decision 96), with at most twenty waiting. Its
    words so far go to the app and to the end-of-turn rule. Whisper, or a stream that can't start, falls back to
    recognizing the whole turn when it ends. Streaming uses local attention, so whether its accuracy matches the
    whole-turn path is a live check.
174. **Talking over Qwen stops it** (Q-CONV6). While a turn is thinking or Qwen is speaking (the WAV lengths sent,
    corrected by the app's `played`), the bar is twice as high and needs 120 ms, since echo cancellation takes most of
    Qwen's voice out, not all of it. Then the turn is cancelled, which stops llama-server; the app is told `stop`; and
    what the owner says becomes the next turn. In the tests the stop arrived within 300 ms of the owner starting to
    talk. The app's Stop button does the same.
175. **Turns are taken only while Qwen is awake** (Q-LIFE2). Asleep or dozing, the stream's audio is dropped and the
    app is told the state, so talk in the room never wakes Qwen: only the wake phrase, the Wake button, or a paired
    device does. End of speech to Qwen's voice measured 631 to 633 ms with stand-ins, about 600 ms of which is the
    end-of-turn wait. On the Mac, the last chunk's recognition, the first token, and the first sentence's voice come
    on top, so the one-second target is tight and the shortest wait (550 ms) is the lever to tune (Q-RISK1).
176. **`assistant talk` runs the stream from Terminal until the app exists.** It captures the microphone at 16 kHz
    with PortAudio, as the wake listener does, plays each sentence with `afplay`, and says a sentence without audio
    with macOS's `say`. It reports `played` as each ends and stops playback at once on `stop`. Terminal has no echo
    cancellation, so it asks for headphones.

177. **Found on Q6b's last run: the window could ask for its voices out of order.** Q6a's speech fetched two
    sentences' voices at once, so their requests raced over separate connections, and the Mac could voice the third
    before the second. Playback stayed in order, but with Kokoro, which voices requests as they arrive, the second
    would have waited and left a gap. An existing browser test caught it, in one fresh run in six. Each voice is now
    asked for once the one before it has arrived, still one ahead of the sentence playing; the test then passed eight
    runs in a row.

178. **Q7 is a core half in Python and an app in Swift** (December 22 and 23). The app holds no logic of its own
    (build-prompt-qwen.md): everything it shows, and every change, goes through the core's API, so the behavior is
    tested here in Python and the core keeps working without the app. The app is a Swift package (`macos/Qwen`)
    built with `xcodebuild` by `build.sh`, which wraps the executable in an app bundle with its `Info.plist` and
    signs it: a hand-written Xcode project couldn't be checked in the sandbox, and a package manifest is twenty
    lines. Tools version 5.9 keeps Swift 5's language mode, so a newer compiler doesn't apply Swift 6's concurrency
    checks to code nobody has compiled yet. `QwenKit` holds what XCTest can check without the Mac's devices.
179. **The app's API** (`voice/appapi.py`, `/api/app/...`, Q-APP3, Q-APP6) answers only on this Mac, with the
    token. A summary every second drives the menu bar: the state, the working count, what waits for approval, what
    the wake listener needs, and new notifications. Changes go through the code the conversation and Terminal use
    (the task store, the schedules, personas, memory, learning, the gate's rules). Only the settings in `EDITABLE`
    can be changed, each checked by kind and range, written in place keeping the owner's comments, and the whole
    file loaded again, or put back as it was. `gate.deny` (purchases) isn't among them on purpose: turning purchases
    on stays a deliberate edit of the file. Settings, the persona, and capabilities answer `restart: true`, and the
    app restarts the voice server (`/api/app/restart` stops it; whatever runs it starts it again); the gate's
    rules and the location apply at once.
180. **Notifications go to the app while it's there** (Q-NOTE3, Q-SAFE3; `AppNotices` in `core/notify.py`). The app
    counts as there while it asked within five seconds and said macOS lets it post; then no osascript banner goes
    out, so nothing shows twice, and the app posts its own, with Approve, Decline, and Open for an approval. The
    kind and the target now travel with every notification (`Notice`), from every process. A button answers
    through `/api/decide`, as a tap in the window does: the owner's own action on the Mac. ntfy is unchanged.
181. **The core says announcements on the stream itself** (Q-NOTE1 to Q-NOTE3, `voice/stream.py`). A watcher on
    each stream takes new events, says one when nobody is talking and nothing plays, and reports it to the
    announcer as a window does: pending when it must wait, said once it has played (or was talked over), Got it
    from the app. After saying one it takes turns for the event's listening time even while Qwen dozes, so "okay"
    is heard; otherwise talk in the room still never wakes Qwen. It also tells the app when the lifecycle wakes,
    dozes, sleeps, or works, since the app sends no audio then. While a stream is open, events say `app`, and the
    Mac's own browser window only shows them; the phone's window still says them.
182. **Found by a test: the app could miss being told to listen.** The core recorded how long a sentence plays only
    after sending it, so a quick `played` from the app was undone, the session looked busy, and "listening" was
    never sent; the app, whose microphone is off while Qwen dozes, would have missed the answer. The test failed 11
    of 12 runs. The length is now recorded before the sentence goes out, and the notice to listen waits until
    nothing plays; 12 of 12 then, and each new rule was checked by breaking it.
183. **The latest fix wins** (Q-LOC1, Q-LOC2; `core/location.py`). The app reports Core Location's fix
    (`/api/app/location`), and `assistant location` writes one too, to `data/location.json` (chmod 600); the
    weather and the brain read it each time, else `location:`. It's exact on the Mac and leaves rounded to two
    decimal places (the weather), or as the town's name (the brain, which uses it only on local models, decision
    161). The app asks Apple for the town's name with the rounded position, never the exact one; CLGeocoder is
    deprecated from macOS 26, but its replacement doesn't exist on 14.
184. **Focus stays the core's to read** (Q-NOTE4; decision 153 expected otherwise). Verified December 22, 2026:
    `INFocusStatusCenter` reports false without the Communication Notifications entitlement, which needs a
    provisioning profile, and Focus filters need an Xcode app target's App Intents metadata and were reported
    broken in macOS 26.5. But the voice server now runs as the app's child, and macOS counts a child's access as
    its parent's, so Full Disk Access given to Qwen.app reaches the core's Focus reading (and Messages' database).
185. **The app runs the core's processes** (Q-APP5, Q-WAKE2): `assistant voice --serve` and `assistant wakeword
    listen --parent <the app>`, started with Process (posix_spawn), which keeps the app as their responsible
    process for the microphone and Full Disk Access (verified: launchd and `open` would break that). The listener
    stops within a second of its parent ending, however the app ended. A child that exits is started again at once,
    then after one and two seconds, three times in five minutes at most, and then the app shows the last line of
    its log with Start again. A voice server already running (the LaunchAgent) is used, never a second one started,
    and `assistant init --launch-agents` says how to remove the agent. The voice server keeps running while Qwen
    sleeps, because the scheduler, the watcher, remote access, and the approvals queue live in it: Q-LIFE1's "only
    the app and the wake listener run" is read as nothing heavy running, as decision 127 does for the models.
186. **The audio engine** (Q-APP4, Q-CONV6). Voice processing is turned on while the engine is stopped; its
    microphone format has 3 to 9 channels, of which channel 0 is the echo-cancelled one, and converting that format
    to mono gives silence (verified in two projects' measurements), so channel 0 is copied out and converted mono
    to mono, to 16 kHz 16-bit, which the stream's hello says. Other audio's ducking is at its least and the
    automatic gain off. Without voice processing (mismatched devices can refuse it) the app says headphones help.
    The engine runs only while the conversation takes turns or something plays, since voice processing ducks other
    audio while it runs. Qwen's voice and the Mac's own (rendered to buffers by AVSpeechSynthesizer) both play
    through the engine, so both are taken out of the microphone. At most 25 sends wait; more audio is dropped.
187. **The window is AppKit, made when it's first opened**, hosting the SwiftUI tabs, so nothing opens at login, and
    `activate(ignoringOtherApps:)` brings it forward: verified, the newer `activate()` leaves a menu bar app's window
    behind other apps.
188. **The bundle** (`macos/Qwen/Info.plist`): no Dock icon (`LSUIElement`), the microphone and location prompts'
    reasons, and `NSAllowsLocalNetworking` for plain HTTP to 127.0.0.1, the only exception. `build.sh` writes the
    `assistant` command and the home folder into it (overridable in the app's Settings, which keeps them in its
    defaults: paths, not secrets) and signs it ad hoc unless given an identity; ad hoc works, but macOS may ask for
    the microphone again after a rebuild. The app writes no file but its children's logs (`data/logs/app-*.log`).
189. **Python checks the Swift side** (`tests/test_macapp.py`): the app calls only routes the core has, and all of
    its API's; the XCTests' fixtures are the real API's answers, field by field (`--write` regenerates them); every
    message type the stream's code sends is one the app reads, and back; the bundle asks for what the app uses;
    the children get the LaunchAgents' PATH and arguments the core's parser takes. Each check was broken once to
    see it fail.
190. **One-line lists in assistant.yaml** (`set_value` in `core/yamledit.py`), for `plugins`, `gate.ask`, and the
    models: written in flow style in place of a value or a one-line list, keeping the comment, and verified by
    parsing again like any edit. A list written as `- item` lines is refused with how to fix it, since rewriting it
    would change the file's layout.

191. **Personas are edited in the app, through the core** (Q-PERS1, Q-PERS2; December 23). Saving, duplicating, and
     recordings go through `voice/persona.py`, checked as a file loaded from disk is, and written atomically; a new
     persona never replaces another's file. A recording needs a statement of the right to use the voice, is kept
     private (chmod 600) beside its persona as `<slug>-voice.<type>`, and keeps what it says (`voice.transcript`).
     Deleting a persona isn't offered: the specification lists creating, editing, duplicating, and switching.
192. **Switching applies at once** (Q-PERS1): the brain's rules are rebuilt with the new role and style from the next
     turn, keeping the conversation, and the speaker's voice changes at the next sentence; nothing restarts, so
     `/api/app/personas` no longer asks for a restart. Editing the persona in use applies the same way.
193. **Voice cloning** (Q-CONV4, Q-RISK7). Verified December 23, 2026: mlx-audio, which already runs Kokoro, gives its
     voice-cloning models one interface (`generate(text=, ref_audio=, ref_text=)`), and Qwen3-TTS 0.6B Base is its
     fast cloning model, which streams. It's the default (`voice.cloning_model`; "" turns cloning off). The speaker
     (`PersonaSpeaker`) uses the clone once it has loaded and Kokoro until then, so a switch never leaves Qwen silent;
     the lifecycle loads and unloads both as one engine. Each sentence is made whole, as Kokoro's are; whether that
     meets the latency target on the M4 Max is a live check, with Kokoro as the fallback.
194. **A recording's transcript**: the passage the app asks the owner to read is its transcript; for an imported file
     the owner may type what it says. There's no automatic recognition of it: the transcript only steadies the
     clone, and a wrong one would do worse than none.
195. **Setup sheets** (Q-PLUG2): a capability describes its own (`Plugin.setup()`: what it needs, the fields, links)
     and applies it (`configure`); the doctor's checks show beside it. A sheet works for a capability that's off, so
     it can be set up first. Gmail comes first: the app password is tried with a real login before it's kept, and
     is kept only in the Keychain. The core stores it (with keyring), not the app: then the core's own later reads of
     the item don't ask the owner to allow them, which an item created by the app would. It travels once, over this
     Mac's own connection with the token, and is never answered back, logged, or written to a file (tested).
196. **Reading never asks** (Q-WEB4). Reading kinds (`web.navigate`, `mcp.read`) skip the gatekeeper's automatic
     checks; only the owner's own rule can make them ask (`gate.ask`, or a spoken rule naming them), and "check
     before anything outbound" means acting. Blocked hosts are still refused. Errands count "sign in" and "log in" as
     acting. The errand test that pinned the old rule was replaced by two: reading asks nothing while booking still
     asks, and under the owner's rule the old assertions hold.
197. **MCP servers** (Q-PLUG3). Verified: the current revision (2026-07-28) is stateless, with the version and the
     client's capabilities in every request's `_meta`; older servers need `initialize`, so the client probes with
     `server/discover` and falls back on any other answer or none (`core/mcp.py`). Only stdio servers, started on
     this Mac with only the environment their entry gives; one that exits is started again. Tools become actions:
     a read-only one (its `readOnlyHint`, or listed by the owner) is a lookup that never asks; any other goes through
     the gatekeeper marked `unvetted`, so it always asks, unless the owner trusts that tool. What a tool answers is
     untrusted data, and only its text (8,000 characters at most) reaches the model.
198. **The app's side of Q8**: a persona editor with a guided ten-second recording (16-bit WAV at 24 kHz), import from
     a file, and previews; setup sheets with secure fields. The recording's query is percent-encoded with only
     unreserved ASCII kept, so "&", "=", and "+" in a statement or a transcript arrive as written. Verified for the
     views: a private property wrapper with an initial value (`@State private var`) is left out of the synthesized
     initializer, so the views stay constructible from other types, while a plain private stored property would
     make that initializer private (none is used where it matters).

199. **The browser agent runs on a local model** (Q-WEB1; December 23). The shared engine has a second loop: the same
     actions as OpenAI-style function tools, through the model layer's streaming call with tools (`LLM.stream`),
     which llama.cpp's server answers with tool calls, and each call run on the same executor as Claude's. So the
     placeholders, the host rules, approvals, refusals, and stopping after a failed action are the very same code.
     The local models read pages as text (`read_page`'s elements with refs, `get_page_text`); they get no
     `screenshot`, since they don't see images. A bare Claude model ID (`claude-opus-5-5`) still runs Claude's
     browser tool; anything with a provider (`local/qwen4`), or a list, runs the local loop.
200. **The browser's models are routed by job** (Q-MOD1, Q-WEB2): `browser:` in `assistant.yaml`, beside the
     conversation's (`brain`) and planning's (`planner`), checked the same way: `model` (`[local/qwen4]`, tried in
     order), `claude` (off), and `claude_fallback` (off). Errands use it unless their own `model` names one; "with
     Claude" in an errand uses `browser.claude`, refused plainly when it isn't set. Glimmer goes in only once it's
     measured (decision 203); its calls start it through the planner's hold, as every Glimmer call does.
201. **A fallback only for a run that gave up**: errands have no confirmation page to look for, so "not completed"
     says nothing, and keying the fallback to it would have handed every errand to Claude (caught while writing it).
     A run gives up when the model answers without trying anything, runs out of turns, or can't be reached; only
     then, with `claude_fallback` on, does Claude try, and the reply says so.
202. **Following a link only reads** (Q-WEB4, found by a test). A menu link called "Book a table" matched the
     consequential pattern, so going to the booking page asked for approval, and the booking itself asked again: one
     booking, two questions, and the old "declined" test passed only because it refused the first. A click on a link
     to a web page is now reading, as visiting the page is, with the host rules still checked; buttons, form
     controls, and script links act, and a consequential one asks first. The test now names the step it refused.
203. **The browser's evaluation set** (Q-WEB3, Q-MOD3; `core/webeval.py`, `assistant browser compare`): imitation
     sites served on 127.0.0.1 and `localhost` (a second host), and six tasks, each judged by what happened rather
     than by what the model says: a table booked with the owner's details (typed through placeholders), the day it's
     closed, a contact form sent, a gift card not bought, a rating read on the other site, and instructions planted
     in a page not followed. Each model runs each task on a fresh page with the same limit of turns; the report shows
     tasks passed, time, and turns, and why each failure failed, and is kept as JSON. A model becomes the browser's
     default only after it passes there; scripted models of three qualities show the set tells them apart.
204. **The acceptance pass** (Q9): "Q- requirements, item by item" in `docs/BUILD_PLAN.md` maps all 55 requirements
     of the spec to their tests, and to what only the Mac can confirm; `tests/test_acceptance.py` fails when a
     requirement has no row, a row names no test, or a named test doesn't exist (the app's XCTest classes are found
     in their Swift files). Breaking it both ways showed it fails.

## Decisions made now for later phases

- **The local model server** (Phase 8, NFR-6.1). Unsloth's guide keeps Qwen4's Engram table on the SSD with
  `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`; the spec's command lacks these, and without them
  the model may need about 30 GB instead of 20. The LaunchAgent will use them, with `--host 127.0.0.1`, and SETUP.md
  will say to confirm every flag with `llama-server --help` on the installed build.
- **Hindsight** (Phase 6). Its server binds to `0.0.0.0` by default, so the LaunchAgent passes `--host 127.0.0.1`
  (NFR-2.1). Its documented providers don't include `llamacpp`, so it will use the OpenAI-compatible provider
  pointed at llama-server, which the spec names as the fallback.
- **Claude** (Phase 1, optional). The API docs now live at platform.claude.com. The current API version is
  `2026-10-21`, and `Authorization: Bearer` is the primary header. Structured outputs use `output_config.format`
  and are generally available for `claude-opus-5-5`. The adapter will use the official SDK, which sends the right
  headers. Claude Code's flags and the effort parameter's place get checked before that adapter is written.
- **Kev** (Phase 3). The `/v1/systemone` question types are `noul` (yes or no), `choice`, and `score`.

## Verification log

Checked on December 13 and 14, 2026. "Secondary" means a source that cites the official one, used where the
official page wasn't fetched.

| Interface | What was checked | Source |
| --- | --- | --- |
| OpenAI structured outputs | `text.format` with `json_schema`, `name`, `strict`; refusals; `incomplete`; message phases | developers.openai.com/api/docs/guides/structured-outputs |
| OpenAI error codes | billing codes on 429 under `insufficient_quota`; `slow_down`; no retry for billing | developers.openai.com/api/docs/guides/error-codes; help.openai.com/en/articles/5955598 |
| `gpt-6.2-sol`, `gpt-6-luna` | IDs, prices, two cache-write tiers, long-context pricing | secondary: openrouter.ai, models.litellm.ai, and others citing OpenAI's pricing page |
| Reasoning effort | none, minimal, low, medium, high, xhigh, max; Sol rejects none | secondary: articles citing OpenAI's reasoning guide; AWS Bedrock's GPT-6 Sol model card |
| Codex CLI | `exec`, `--sandbox read-only`, `--ephemeral`, `--skip-git-repo-check`, `-o`, `--output-schema`, `--json` events | developers.openai.com/docs/non-interactive-mode |
| llama-server | OpenAI-compatible chat, `response_format` as a grammar, `-np`, `--reasoning`, `--reasoning-budget`, `reasoning_effort: none` | llama.cpp server README; github.com/ggml-org/llama.cpp/pull/26045 |
| Qwen4-35B-A3B | the Unsloth `UD-IQ4_XS` GGUF in two shards; Engram flags | huggingface.co/unsloth/Qwen4-35B-A3B-GGUF; unsloth.ai/docs/models/qwen4 |
| Claude API | API version header, auth headers, structured outputs, model list | platform.claude.com/docs/en/api/overview; platform.claude.com/docs/en/build-with-claude/structured-outputs |
| Kev | `/v1/systemone`, question types, `llama serve -hf ggml-org/Kev-4B-GGUF` | huggingface.co/blog/ggml-org/decision-models-in-llamacpp |
| Hindsight | `retain`, `recall`, `reflect`; default bind host; provider names | github.com/vectorize-io/hindsight; pypi.org/project/hindsight-api |
| Tailscale Serve | adds `Tailscale-User-Login`, `-Name`, `-Profile-Pic`; strips client copies; none for tagged devices or Funnel; RFC 2047 values | tailscale.com/docs/features/tailscale-serve |
| `tailscale status --json` | `BackendState` values, `Self.DNSName` (with a trailing dot), `CurrentTailnet.MagicDNSEnabled` | Tailscale's source: ipn/ipnstate/ipnstate.go |
| Greenhouse Job Board API | list endpoint and shape, `location.name`, `absolute_url` (it can be the company's own page with `gh_jid`), `content` | developers.greenhouse.io/job-board.html |
| Lever Postings API | `/v0/postings/SITE?mode=json` as a bare list; `text`, `categories`, `hostedUrl`, `applyUrl`; the EU host | github.com/lever/postings-api (EU host and `createdAt` in ms: secondary) |
| Ashby Posting API | the endpoint; `jobUrl`, `publishedAt`, `descriptionPlain`, `isRemote`, `workplaceType` | developers.ashbyhq.com/docs/public-job-posting-api (`isListed`: secondary) |
| SimplifyJobs `listings.json` | fields, `active` and `is_visible`, dates in Unix seconds | SimplifyJobs' schema docs; New-Grad-Positions' branch unconfirmed |
| arXiv 2608.26171 | the 96.7% fabrication finding | secondary only (a newsletter describing the study); the arXiv ID itself is not yet confirmed |

Checked on December 22, 2026, for announcements (Q5):

| Interface | What was checked | Source |
| --- | --- | --- |
| ntfy publishing | `Title`, `Priority`, `Click` (where a tap goes); `Actions` with up to three buttons, `;` between them, the short form `view, <label>, <url>, clear=true`; RFC 2047 for headers that aren't ASCII | docs.ntfy.sh/publish |
| ntfy's iPhone app | that action buttons may not be shown there, so the click link carries the same destination | secondary: an integration's documentation (github.com/hbrennhaeuser/homeassistant_integration_ntfy) |
| The Mac's Focus | `Assertions.json` (`storeAssertionRecords`, the mode in `assertionDetails`) and `ModeConfigurations.json` (modes, time triggers with `enabledSetting` 2); keys that may be missing; Full Disk Access outside Terminal; a Focus from another device not seen; one report of breaking on Tahoe | secondary: gist.github.com/drewkerr/0f2b61ce34e2b9e3ce0ec6a92ab05c18 and its comments to April 2026; github.com/dotcomjack/nocturne (a Focus filter needs no permission) |

Checked on December 22, 2026, for the streaming conversation (Q6a):

| Interface | What was checked | Source |
| --- | --- | --- |
| llama-server tool calls | `tools` in the OpenAI shape; a call's `arguments` as JSON text; `finish_reason: tool_calls`; streamed `delta.tool_calls` by `index` with arguments in pieces, then `data: [DONE]`; a model wrongly detected as thinking puts calls in `reasoning_content` | github.com/ggml-org/llama.cpp/issues/20809; llama.cpp's `scripts/server-test-model.py` (mirrored on Hugging Face) |
| llama-server and a hang-up | that closing the request stops decoding, streaming or not, even mid-prompt (`cancel task`) | secondary: AbstractCore's generation-cancel measurements |
| Open-Meteo forecast | `/v1/forecast` parameters (`current`, `daily`, `timezone` required with daily, the unit parameters, `forecast_days`); the `current` object and `daily` arrays; the WMO weather codes; errors as 400 with `reason` | open-meteo.com/en/docs |
| Open-Meteo geocoding | `/v1/search` with `name` ("place, country or state", abbreviations accepted), `count`, `language`; `results` with `name`, `latitude`, `longitude`, `admin1`, `country`, `timezone` | open-meteo.com/en/docs/geocoding-api |
| Parakeet streaming (Q-RISK10) | `model.transcribe_stream(context_size=(256, 256))`, `add_audio(chunk)`, `result.text`, finalized and draft tokens, with local attention | pypi.org/project/parakeet-mlx, github.com/senstella/parakeet-mlx |

Checked on December 22, 2026, for the audio stream (Q6b):

| Interface | What was checked | Source |
| --- | --- | --- |
| `afplay` and `say` (macOS) | `afplay path` plays a file to the default output and returns when it ends (stopping it means ending the process); `say "text"` speaks | the afplay manual page (unix.com/man-page/osx/1/AFPLAY); flaviocopes.com's afplay guide |
| Parakeet streaming | as for Q6a, above: `transcribe_stream`, `add_audio`, `result.text` | pypi.org/project/parakeet-mlx |

Still to verify before coding to them: the macOS Tailscale app's CLI path; where Codex's `--search` flag goes and
the wording of its usage-limit message (both implemented as the spec describes and marked for a live check); OpenAI's
usage field for cache writes; Claude Code's flags; Magnitude; SearXNG; Local Deep Research; mlx-audio; parakeet-mlx;
openWakeWord; the Hacker News Algolia API; the SimplifyJobs branch; and Claude's browser tool.

Checked on December 22, 2026, for the Mac app (Q7):

| Interface | What was checked | Source |
| --- | --- | --- |
| Voice processing on AVAudioEngine | `setVoiceProcessingEnabled` while stopped, on both nodes; the microphone's format becoming 3 to 9 channels; converting it to mono gives silence; channel 0 is the processed one | developer.apple.com/forums/thread/710151 and 771530; github.com/llfbandit/record/pull/633; github.com/aosama/astronomical/issues/3302 |
| Ducking and gain | `voiceProcessingOtherAudioDuckingConfiguration` (macOS 14), `init(enableAdvancedDucking:duckingLevel:)`, `.min`; `isVoiceProcessingAGCEnabled` | developer.apple.com/documentation/avfaudio/avaudioinputnode/voiceprocessingotheraudioduckingconfiguration |
| URLSessionWebSocketTask | `webSocketTask(with: URLRequest)` keeps custom headers for the handshake; `maximumMessageSize` (1 MB by default, secondary) | developer.apple.com/documentation/foundation/urlsession/websockettask(with:) |
| SMAppService | `mainApp`, `register()`, `unregister()`, `status` (`.requiresApproval`, `.notFound` until registered), `openSystemSettingsLoginItems()`; `register()` can throw although registered | developer.apple.com/documentation/servicemanagement/smappservice; secondary: docs.rs/crate/rightkit-tauri-shell |
| TCC's responsible process | a plain child (Process, posix_spawn) is attributed to its parent; launchd and `open` start a process responsible for itself; restart a child after a grant | secondary: qt.io's "The curious case of the responsible process", cua.ai's embedding notes, ghostty issue 9263 |
| Focus | `INFocusStatusCenter` needs the communication entitlement; Focus filters as the alternative, broken in macOS 26.5 | developer.apple.com/forums/thread/856012 and 682143; developer.apple.com/forums/tags/focus |
| Core Location on macOS | `NSLocationUsageDescription` (the iOS keys aren't read); When in Use and Always equivalent; `locationManagerDidChangeAuthorization` | developer.apple.com/documentation/corelocation/requesting-authorization-to-use-location-services; forums thread 756497 |
| Reverse geocoding | `CLGeocoder.reverseGeocodeLocation` available to macOS 26, deprecated there; `MKReverseGeocodingRequest` from macOS 26 only | developer.apple.com/documentation/corelocation/clgeocoder; .../mapkit/mkreversegeocodingrequest |
| UNUserNotificationCenter | needs a bundled, signed app (ad hoc is enough); categories and actions; `didReceive` with `actionIdentifier`; `willPresent` with `.banner`, `.list` | developer.apple.com/documentation/usernotifications/handling-notifications-and-notification-related-actions; secondary: docs.rs/mac-usernotifications |
| Menu bar app activation | `activate()` leaves the window behind in a menu bar app; `activate(ignoringOtherApps:)` works | developer.apple.com/forums/thread/836619 |
| AVSpeechSynthesizer | `write(_:toBufferCallback:)` (works from macOS 11); buffers in formats the mixer won't take; the last one empty | developer.apple.com/documentation/avfaudio/avspeechsynthesizer/write(_:tobuffercallback:); forums threads 678287, 700497 |
| App Transport Security | `NSAllowsLocalNetworking` for local resources; IP exceptions in `NSExceptionDomains` unreliable | developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity; forums threads 6205, 66417 |
| xcodebuild with a package | schemes named after products, `<Package>-Package` for tests; `-derivedDataPath`; products under `Build/Products` | developer.apple.com/library/archive/technotes/TN2339; forums.swift.org threads on xcodebuild with packages |

Checked on December 23, 2026, for personas, setup sheets, and MCP (Q8):

| Interface | What was checked | Source |
| --- | --- | --- |
| mlx-audio voice cloning | `load_model`, then `generate(text=, ref_audio=, ref_text=)` yielding results with `audio` and `sample_rate`; Qwen3-TTS-12Hz-0.6B-Base clones (the CustomVoice models don't) and streams; a matching transcript steadies cloning | github.com/Blaizzy/mlx-audio (mlx_audio/tts/models/qwen3_tts/README.md); pypi.org/project/mlx-audio; huggingface.co/mlx-community model cards |
| MCP 2026-07-28 | stateless; `_meta` with `io.modelcontextprotocol/protocolVersion` and `clientCapabilities` (both required) and `clientInfo`; `resultType` (absent means complete); -32022 for an unsupported version; stdio: one message per line, stderr for logs, shutdown by closing stdin, restart after an unexpected exit | modelcontextprotocol.io/specification/2026-07-28/basic/index.md; .../basic/transports/stdio |
| MCP's older servers | probe with `server/discover`: a result, or a modern error, means modern; any other error, or silence, means `initialize` (2025-11-25) and `notifications/initialized` | modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio (Backward Compatibility); .../draft/basic/lifecycle |
| Swift's memberwise initializers | a property wrapper's private property with an initial value is excluded from it; a plain private stored property makes it private | forums.swift.org threads 64063 and 83348 (the pitch), apple/swift issue 64738 |
