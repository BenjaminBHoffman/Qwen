# Continuing in a new chat

This project was built over one long conversation, which grew too long to continue reliably. Everything a new chat
needs is in the repository and the files below; nothing depends on that conversation.

## What to upload to the new chat

1. `assistant.zip`: the whole repository, with these docs inside it.
2. `qwen-spec.md`, `build-prompt-qwen.md`, `build-prompt.md`, and `assistant-spec.md` (also inside the zip, under
   `docs/spec/`; uploading them separately lets the new chat read them first).
3. `NEW_CHAT.md` (this file), `HANDOFF.md`, `BUILD_PLAN.md`, and `DESIGN.md` (also inside the zip, under `docs/`).
4. `pydantic-shim.zip`: only for testing in a sandbox without package access (see below).

## The first message to paste

> I'm continuing a project from another chat. Read `build-prompt-qwen.md` first, then `build-prompt.md`,
> `qwen-spec.md`, `NEW_CHAT.md`, `HANDOFF.md`, `DESIGN.md`, and `BUILD_PLAN.md`. Unzip `assistant.zip` and run the
> test suite to confirm the starting point. Every phase of the Qwen pivot is built; help me through the live checks
> in `HANDOFF.md` on my Mac, starting with building the app, and fix what they find.

## Where the project stands

- A local-first personal assistant for one Mac (Python 3.12) with six capabilities (the job applier, research, mail
  and calendar, messages, errands, and images), a voice window with swappable personas, memory with learning on its
  own, a gatekeeper and approvals for everything outbound, and remote access from the iPhone and PC over Tailscale.
- Q1 is done (sessions 25 and 26): PersonaPlex is gone, the name is Qwen, personas shape the brain, and the owner's
  `pytest` passed on the Mac. Q2, the lifecycle, is built (session 27): asleep, dozing, awake, and working, with the
  local model run by the voice server. Q3, waking with "Qwen wake up", is built (session 28), with a model the owner
  trains on the Mac; its tests and setup passed there. Q4 is in three parts: Q4a (the task queue, the planner, and
  Muse Glimmer 1.5 as the planner model) is built (session 29); Q4b (schedules and deferral, session 30) and Q4c
  (the gatekeeper, session 31) are built too. Q5 (announcements: said first, then a notification when nobody
  answers; quiet hours and Focus; reminders) is built (session 32). Q6 is in two parts: Q6a (the streaming brain
  with tools, lookups in the turn, remembered turns, the weather, streamed answers in the window) is built (session
  33), and Q6b, the core's audio stream for the Mac app (turns found on the Mac, Parakeet's streaming recognition,
  interruptions, `assistant talk`), is built (session 34). Q7, the native Mac app (`macos/Qwen`), is built (session
  35): its core half is tested here, and the Swift app is written but has never been compiled, so building it on the
  Mac comes first. Q8, personas and capabilities (with voice cloning, setup sheets, reading the web without asking,
  and MCP servers), is built (session 36). Q9, the local browser, models, and acceptance, is built (session 37):
  every phase of the pivot is done, and every requirement is mapped to tests (BUILD_PLAN.md). What's left is the
  Mac's part: building the app, and the live checks in HANDOFF.md.
- **783 tests pass** in the build sandbox, in place and from a fresh extraction of the zip, with a small Pydantic
  stand-in there (the sandbox couldn't install Pydantic). Real Pydantic runs on the owner's Mac.
- **On the owner's Mac**, the whole suite last passed after Q1 (session 26, with real Pydantic and ruff), and Q3's
  tests and setup passed there on December 21. Q2 and Q4 to Q9 haven't run on the Mac yet: run `pytest` there
  first, then build the app.
- `HANDOFF.md` lists every live check still owed: interfaces written against documentation that haven't run on the
  real Mac (AppleScript for Calendar and Messages, Gmail over IMAP and SMTP, mflux, real Claude
  errands, and more).

## The owner's setup

- MacBook Pro, Apple M4 Max, 64 GB of memory, over 100 GB free; macOS current as of December 2026.
- The repository is in a folder called `Auto_Job_App`, a Git repository synced with GitHub; the Python environment is
  `.venv` inside it. The home folder is `~/assistant-home` (settings, personas, data, logs).
- Installed and in use: Homebrew, Python 3.12, llama.cpp (Qwen4-35B-A3B on port 8080, sleeping after 10 idle
  minutes), MacTeX (TeX Live 2024 or later), ffmpeg, Chromium for Playwright, the speech engines, PersonaPlex Edge at
  `~/personaplex-edge-q4` (nothing uses it since Q1: it can be deleted), Gmail with an app
  password in the Keychain (`jobagent:imap`).
- The owner uses the job applier with a LaTeX resume, and has a Jarvis-style persona in mind for the voice.

## Lessons from the owner's Mac

These bugs appeared only on the real Mac; don't reintroduce them (details in `DESIGN.md`, decisions 92 to 110):
- TeX Live 2024 and later treat `TEXMF_OUTPUT_DIRECTORY` as `--output-directory`, and an inherited `TEXMFOUTPUT`
  widens paranoid mode: the LaTeX sandbox pins one and removes the other, and checks pdflatex's recorder list.
- Chromium's Mac fonts produce ligatures ("ﬂ") in PDF text: text is normalized, and structured resumes avoid them.
- MLX models work only on the thread that loaded them ("There is no Stream(gpu, 0) in current thread"): every speech
  engine runs model calls on its own worker thread.
- A test once replaced the test process with the real PersonaPlex engine (`os.execv`): tests never touch the real
  home folder, and the shared test base makes `os.execv` fail at once.
- The PersonaPlex conversation was delayed and silent: queues must be bounded, a browser's sample rate must never
  be assumed, and suspended audio contexts must be resumed. These still apply to the streaming pipeline that
  replaces it.

## Testing in a sandbox without package access

```
mkdir -p /home/claude/shims && unzip pydantic-shim.zip -d /home/claude/shims
cd assistant && PYTHONPATH=src:/home/claude/shims python3 -m unittest discover -s tests -t .
```

The stand-in covers only what this code uses; real Pydantic is the authority, on the Mac.

## Updating the owner's repository

The owner replaces the repository's contents with each new zip, keeping `.git` and `.venv`:

```
cd ~/path/to/Auto_Job_App
git add -A && git commit -m "Before update"
rsync -a --delete --exclude .git --exclude .venv ~/Downloads/assistant/ ./
source .venv/bin/activate && pip install -e '.[dev,speech,claude]' && pytest
```

## Open threads at the end of the last chat

- Q1's part on the Mac: `ruff check .` (its first 50 findings are fixed, session 26) and `pytest` with real Pydantic,
  then `assistant init` and `assistant doctor`,
  which name the PersonaPlex lines left in the owner's `assistant.yaml` and persona files. The owner's file keeps
  its own `name` and `voice.persona` (probably Jarvis) until they change them.
- Q2's live checks (HANDOFF.md): removing the old `com.assistant.llama` agent once, then the lifecycle on the Mac.
- Q3's passed on the Mac (December 21).
- Q4a's (HANDOFF.md): Glimmer's download and its measurement against Qwen4 with `assistant tasks compare`.
- Q4b's: removing the old job-run and brief agents once, then the schedules on the Mac (HANDOFF.md).
- Q4c's: trimming `gate.ask`, then the gatekeeper's checks, the message wait, and rules by voice (HANDOFF.md).
- Q5's (HANDOFF.md): a reminder said, then a banner when unanswered; quiet hours; whether Focus can be read; the
  window listening after "Qwen wake up"; the phone's approval link, and whether ntfy's iPhone app shows buttons.
- Web Push for the phone (no ntfy app, end to end encrypted) was offered as a later option; ntfy stays for now.
- Q6a's (HANDOFF.md): `weather` in `plugins:` and `assistant location`; Qwen4's tool calls through llama-server; the
  latency per turn in the voice server's log; interruptions stopping llama-server; streaming over Tailscale.
- Q6b's (HANDOFF.md): `assistant talk` with headphones, for turn-taking, latency, interruptions, and streaming
  recognition's accuracy; the app (Q7) uses the same stream, `/api/stream` (decisions 170 to 176).
- Q7's (HANDOFF.md): install Xcode, build the app (`macos/Qwen/build.sh --test --install`), and paste any compiler
  error; then the microphone, echo cancellation, notifications, location, the login item, and the processes it runs.
  Removing the `com.assistant.voice` agent once the app runs the voice server (SETUP.md, "The Qwen app").
- Q8's (HANDOFF.md): a recording and its cloned voice's latency against Kokoro's; Gmail's setup sheet with the real
  Keychain; an MCP server.
- Q9's (HANDOFF.md): `assistant browser compare` with Qwen4, then Glimmer, before changing `browser: model:`; a real
  errand on the local model.
- Q-CONV9 is read as facts that change or belong to the owner (decision 165); the owner was asked whether every
  factual question should need a search instead, and hasn't chosen yet.

- The plug-ins of session 22 (mail, messages, errands, images, the gatekeeper, learning on its own) haven't been
  set up on the Mac.
- The owner's decisions of December 20 are in `qwen-spec.md` version 2.0: PersonaPlex is removed and the brain
  converses directly (section 4); the gatekeeper approves on its own (with the confidence checks of Q-SAFE1a);
  approvals wait in a queue and resume from the checkpoint; Qwen always knows the Mac's location; late runs are
  accepted.
- Muse Glimmer 1.5 was released on December 18, 2026; its engine support on the Mac, license, and tool-calling
  format need checking before it's used (`qwen-spec.md`, Q-RISK2).
