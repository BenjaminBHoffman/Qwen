# Handoff: finishing on the Mac

**Continuing in a new chat?** Start with `docs/NEW_CHAT.md`: what to upload, the first message to paste, and the
project's state. The Qwen pivot (`docs/spec/qwen-spec.md`, phases in `BUILD_PLAN.md`) is under way: Q1 to Q6 are
built, Q1 and Q3 are confirmed on the Mac, Q7 (the Mac app, `macos/Qwen`) and Q8 (personas and capabilities) are
written and their core halves tested, and Q9 (the local browser, models, and acceptance) is done: every phase of
the pivot is built, and the live checks below are what's left.

Every feature in the spec is built and tested in a sandbox that had no package access and no Mac. What's left is to
run it for real on the owner's Mac: install the packages, run the suite with real Pydantic, run `ruff`, and make the
live checks below. The original spec and build prompt are in `docs/spec/`, with the pivot's spec and build prompt.
Then read `docs/BUILD_PLAN.md` (status, and the acceptance checklist item by item) and `docs/DESIGN.md` (177
decisions, and the log of every interface verified).

## Where it stands

- 783 tests pass with no network: unit tests, HTTP stand-ins for every service, fake CLIs, real pdflatex compiles,
  real ffmpeg conversions, and Chromium tests of the voice window, the imitation Greenhouse and Workday sites, the
  structured resume's PDF, the Gmail reader, and the browser agent. They are `unittest.TestCase` classes, collected
  by pytest.
- Run here only against a small Pydantic stand-in (kept outside the repository): every test of settings, the
  assistant, the command line, and the job applier's model steps. They must pass once with real Pydantic.
- Never run here: `ruff` (line length, unused imports, and leftover markers were checked by script), Streamlit (the
  review page), and the real speech engines, Hindsight, Kev, SearXNG, Ollama, Magnitude, Claude, and Codex.

## First steps

1. Follow `docs/SETUP.md` steps 1 to 6 (they install everything, including `pip install -e '.[dev,speech]'`).
2. `pytest`: expect 783 passed, with one skipped until the `wakeword` extra is installed. Any failure in the Pydantic-dependent tests is where real Pydantic differs from the
   stand-in; fix the code, not the test, unless the test asserts Pydantic's own wording.
3. `ruff check .`: its first run (50 findings) was fixed in session 26 against a stand-in, so expect it clean;
   paste anything it still reports, then run `pytest` again.
4. Continue with `docs/SETUP.md` from step 7.
5. Q1's part (the name Qwen, and PersonaPlex removed): `assistant init`, then `assistant doctor`. They name the lines
   of your `assistant.yaml` and persona files left from PersonaPlex; delete or rename them as they say. If you never
   edited `jarvis.yaml` or `ultron.yaml`, delete them and run `assistant init` again for the current versions. To use
   Qwen's own name and persona, set `name: Qwen` and `voice: persona: qwen`. Nothing uses `~/personaplex-edge-q4` any
   more; delete it to free about 6 GB.

## Live checks still owed

Each is noted where it matters in `docs/DESIGN.md`:

- **Flags and wording:** the llama-server flags on the installed build (`llama-server --help`); Claude Code's
  isolation flags (`claude --help`); Codex's `--search` placement and its usage-limit wording; OpenAI's usage field
  for cache writes.
- **Sites:** Greenhouse's, Lever's, and Ashby's confirmation wording; Workday's `data-automation-id` names; Gmail's
  row classes; the sender domains of real verification emails; the SimplifyJobs branch. Every adapter starts
  untrusted, so the first real applications wait in review either way.
- **Mac specifics:** Messages' `attributedBody` decoding against the real database; the Tailscale CLI path from the
  Mac app; the review page under real Streamlit; the speech engines' first downloads and warm-up.
- **The Mac app (Q7), none of which could be built or run in the sandbox.** Install Xcode, then follow `docs/SETUP.md`
  ("The Qwen app"). First: that `macos/Qwen/build.sh --test --install` compiles and the XCTests pass; paste any
  compiler error, since the Swift was checked by reading and against Apple's documentation, never by a compiler. Then
  check, on the Mac:
  - the menu bar icon follows Qwen (asleep, dozing, listening, talking, working with a count, and the approval mark),
    and the window opens in front from the menu;
  - the microphone prompt names Qwen; the wake listener the app starts hears "Qwen wake up" (Q-RISK3: macOS should
    count its microphone as the app's); and the app's log, `data/logs/app-wake.log`, says what it heard;
  - with the speakers (no headphones): talking over Qwen stops it, and Qwen doesn't hear itself (echo cancellation),
    including when the natural voice isn't loaded yet and the Mac's own voice speaks; whether other audio is ducked
    while the engine runs, and that the engine stops (the microphone indicator goes out) once Qwen dozes;
  - after an announcement while Qwen dozes, "okay" is heard, and no banner follows; without an answer, the app's own
    notification appears, and its Approve and Decline decide an approval;
  - the location prompt, and `data/location.json` appearing with the place's name; that the weather is for it;
  - starting at login (the Settings tab), and the app restarting the voice server after a change in Settings;
  - quitting the app stops the voice server it started, and llama-server with it (Activity Monitor);
  - Full Disk Access given to Qwen.app reaches the voice server it runs (texts readable, the doctor's Focus line);
  - that a voice server already running as a LaunchAgent is used rather than a second one started, and that
    `assistant init --launch-agents` then says how to remove the agent;
  - the system voice's buffers (AVSpeechSynthesizer) play, and a device change (plugging in headphones) keeps the
    stream working.
- **The local browser (Q9):**
  - `assistant browser compare` with `local/qwen4` (Chromium shows with `--show`): how many of the six tasks it passes,
    and how long they take; paste the report. This is where Qwen4's tool calls through llama-server meet a real
    browser for the first time.
  - Then with Glimmer once it's downloaded (`--model glimmer/muse-glimmer-1.5`), and only if it passes as well or
    better, `browser: model: [glimmer/muse-glimmer-1.5, local/qwen4]` (Q-MOD3, Q-RISK2: its tool calling's format).
  - A real errand on the local model ("go to opentable.com and find a table for two tonight", declining at the
    booking), and the same errand "with Claude" once `browser: claude:` is set.
  - Memory while an errand runs and Qwen is awake (Activity Monitor), against the budget (Q-MOD2).
- **Personas and capabilities (Q8)**, after the app builds:
  - a persona made, edited, duplicated, and switched in the app, the switch heard at the next sentence;
  - a recording made in the app (the microphone prompt, about ten seconds), then its cloned voice: the first
    download of `mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16`, the built-in voice speaking while it loads, and the
    time from the end of a turn to the cloned voice (`voice server` log), against Kokoro's; if it's too slow, set
    `voice: cloning_model: ""`, or try another of mlx-audio's cloning models;
  - Hear in the Personas tab, for a built-in voice and a cloned one;
  - Gmail's setup sheet with a real app password: the sign-in, then the item `jobagent:imap` in Keychain Access,
    and that the voice server reads it later without macOS asking to allow it; a wrong password saves nothing;
  - an errand that reads several sites asks nothing until it would submit or sign in;
  - an MCP server (for example the filesystem one, with `npx`), its read-only tools answering in a turn, and the
    others asking each time.
- **The audio stream (Q6b):** with headphones on, wake Qwen (`assistant wake`) and run `assistant talk` in
  Terminal, which uses the stream as the Mac app will. Check that a turn ends promptly when you stop, and not in
  your pauses mid-sentence; that "what's the weather" is answered in about a second (the voice server's log has the
  timings); that talking over Qwen stops it at once and is heard as the next request; that Parakeet's words match
  what you said as well as in the window (streaming uses local attention); and that once Qwen dozes, talking does
  nothing until you wake it. Over speakers Qwen may hear itself: that's what the app's echo cancellation is for.
- **The streaming conversation (Q6a):** add `weather` to `plugins:` in `assistant.yaml`, run `assistant location
  "your town, state"`, and restart the voice server. Then, in the voice window: that "what's the weather" is answered
  at once, and "do I need an umbrella tomorrow?" in the same voice after a brief pause; that a long answer starts
  speaking on its first sentence; that talking over it stops it (llama-server's log in `~/assistant-home/logs`
  should show the task cancelled); and that "what did Sam text me?" followed by "what time was that again?" works.
  The voice server's log has a line per turn ("first words after N ms"): Q-CONV1's target is about a second from
  the end of your turn, and the end-of-turn wait (550 ms to 1 s) may need tuning for your pace. Check that Qwen4
  makes tool calls at all: if llama-server's log says `thinking = 1` for it, tool calls may land in reasoning (the
  brain then falls back, and answers more slowly), and `--reasoning off` in its flags is the workaround. From the
  phone over Tailscale, check that answers still arrive sentence by sentence rather than all at once.
- **Announcements (Q5):** with the voice window open on the Mac, say "remind me in 2 minutes to stretch", answer
  yes, and check that it's said at the time, then becomes a banner about twenty seconds later if you don't answer,
  and doesn't if you say "okay". Then check: that during quiet hours (`announce: quiet_hours` in `assistant.yaml`,
  "22:00-07:00" by default) it's shown in the window but not said, and the banner comes at once; whether the
  doctor's `focus` line can read your Focus (it says what it sees; reading it needs Full Disk Access for the Python
  that runs the voice server), and if it can, that a Focus keeps Qwen quiet; that after typing in the window, "Qwen
  wake up" heard by the Terminal listener makes the window say "I'm listening." and listen (decision 157). With
  `notify: ntfy_topic` set and remote access on: that tapping the phone's notification for an approval opens the
  window on it and a tap there decides, and whether the ntfy iPhone app shows the Open, Approve, and Decline buttons
  at all (a secondary source said it may not). How the banner reads (osascript has no buttons, and a click opens
  Script Editor; the Mac app, Q7, replaces it).
- **The gatekeeper (Q4c):** trim `gate.ask` in `assistant.yaml` (SETUP.md, "What Qwen does on its own"), then
  check: the first text to a contact asks and says why; the next goes after ten seconds, and "stop" cancels one;
  "always check with me before texting anyone but Mom" works by voice; and a background approval shows as a
  notification, then waits in `assistant tasks` after fifteen minutes.
- **Schedules and deferral (Q4b):** remove the old `com.assistant.jobs` and `com.assistant.brief` agents once
  (`assistant init --launch-agents` prints how), then check: that `assistant schedules` shows the job runs and the
  brief at your local times; that a run missed overnight (the Mac asleep) happens once in the morning and says it ran
  late; that the 8:30 brief and the job runs come from the voice server now; and that a long task asked for in
  conversation waits until you're done talking, while the conversation stays quick.
- **The task queue and Glimmer (Q4a):** that tasks survive a restart of the voice server; Glimmer's file name in
  Meta's GGUF repository (SETUP.md's `hf download`); that llama-server's `--jinja` handles its reasoning and our strict
  JSON together (an empty reply is the known risk); whether its template reads `reasoning_effort`; and its times
  against Qwen4's in `assistant tasks compare`, with the memory both use when loaded together.
- **Waking (Q3), confirmed on the Mac on December 21** (tests and setup). For reference, the checks were: how macOS's voices say "kwen wake
  up" (adjust `--sounds-like` if they say it oddly); how long training takes; that the ONNX export's test passes with
  the extra installed; that `assistant wakeword record` and `listen` get the microphone in Terminal; how often it
  hears you, and how often it wakes for something else, from `assistant wakeword test` (Q-RISK4); and that it doesn't
  wake while Qwen speaks through the speakers.
- **The lifecycle (Q2):** after updating, run `assistant init --launch-agents` and remove the old
  `com.assistant.llama` agent as it says (or set `lifecycle: local_model: external`), then `assistant status`. Then
  check on the Mac: that the voice server starts and stops llama-server (`assistant wake`, then `assistant sleep`)
  and that it exits with the voice server; how long a doze takes to wake from (model weights in the file cache)
  and a full sleep (Q-RISK6); that the voice server's memory drops after a sleep, in Activity Monitor (speech
  unloaded, MLX's cache cleared); `pmset -g assertions` showing caffeinate while a task runs; and a scheduled job
  run on battery being skipped.
- **Personas (Q1):** the three shipped voices (`af_heart`, `bm_george`, and `am_onyx`) under Kokoro on the Mac, and
  how the brain's replies sound with each persona's role, which stand-ins can't judge.
- **New capabilities:** the AppleScript for Calendar (`writable`, `make new event`) and Messages (`participant`, the
  service types) on the installed macOS, and the Automation prompts they raise; Gmail's IMAP and SMTP with the app
  password, and its Drafts mailbox name; decoding `attributedBody` from the real Messages database; mflux's flags on
  the installed version and its first download; errands with a real Claude model and the DuckDuckGo start page;
  what the local model chooses to learn on its own.
- **Services:** Hindsight's provider settings (point it at llama-server as an OpenAI-compatible provider) and its
  `--host 127.0.0.1`; Kev on port 9931; Magnitude's address.

## Conventions to keep

- Every external service sits behind one module; everything a module depends on comes in as an argument (clocks,
  fetchers, backends, binaries), so tests use stand-ins (`tests/helpers.py`, `tests/voice_fakes.py`,
  `tests/sites.py`, `tests/fixtures.py`).
- Browser tests live in `*_browser.py` files (marked `browser` by `tests/conftest.py`) and poll from Python, because
  the window's Content-Security-Policy blocks Playwright's in-page eval.
- Errors are plain sentences that say what to do. Messages and logs never contain answers, contact details, codes,
  or keys. Personal values never reach a model.
- Fail safe: when something is ambiguous or a model returns nothing usable, ask the owner, revert, or wait.
