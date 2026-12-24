# Build plan

This is the working plan for rebuilding the assistant described in `assistant-spec.md` (version 5). It is kept
current as the build moves. Requirement IDs (FR-…, NFR-…) refer to the spec; "§" refers to its sections.

**Now: the Qwen pivot.** Every phase of version 5 is done. Every phase of the pivot, Q1 to Q9, is built and tested
in the sandbox (sessions 25 to 37), and Q1 and Q3 are confirmed on the Mac; what's left is the Mac's part: building
the app, and the live checks in `docs/HANDOFF.md`. The
pivot turns the assistant into Qwen, as `docs/spec/qwen-spec.md` describes (Q-… IDs); its phases are under "Pivot:
Qwen" at the end of this file, and `docs/NEW_CHAT.md` says how to continue it in a new chat.

## Status

| Phase | State | Proof |
| --- | --- | --- |
| 1. Foundations | **Done.** Every core module, settings, services, the `assistant` command, the doctor, and every model backend: local, OpenAI, Codex, Ollama, Magnitude, the Anthropic API, Claude Code, and decision models. | `python -m unittest discover -s tests -t .` (also collected by `pytest`); the Pydantic-dependent tests ran here against a stand-in. |
| 2. The voice core | **Done.** The task queue, the voice server and window, routing and the brain, serving and Terminal chat, and the speech engines: `speech.py` (Parakeet, else faster-whisper, with ffmpeg), `tts.py` (Kokoro), `wakeword.py` (openWakeWord). | `test_voice_server`, `test_voice_browser`, `test_assistant`, `test_speech` |
| 3. The job applier | **Done.** Discovery (feeds, lists, alerts, Hacker News), filtering, fit scoring, LaTeX and structured tailoring with claim checks, field mapping, answer tiers, the Greenhouse, Lever, Ashby, and Workday adapters, codes, accounts, the gate, the review screen, answering by voice, inbox updates, decision models, model comparison, the browser agent, and every `assistant jobs` command. | `test_jobs`, `test_flow_browser`, `test_workday_browser`, `test_tailoring`, `test_review`, `test_inbox`, `test_leads`, `test_decisions`, `test_evaluate`, `test_structured_browser`, `test_agent_browser`, and the earlier Phase 3 tests |
| 4. Research | **Done.** `research/config.py`, `search.py` (SearXNG and page reading), `plugin.py` (quick answers with sources, in-depth reports, Local Deep Research as an option), `cli.py` (`assistant research setup`, `ask`, `report`). | `test_research` |
| 5. Agency | **Done.** Tasks, the watcher, goals, reports, the brief, notifications, memory. | `test_tasks`, `test_triggers`, `test_goals`, `test_artifacts`, `test_memory`, `test_assistant` |
| 6. Learning | **Done.** `core/learning.py` (Hindsight banks, recall, weekly suggestions, consent), the jobs capability's outcome listener, notes retained, recall merged into the brain, the doctor's check. | `test_learning` |
| 7. Remote access | **Done.** Pairing, device keys, bearer keys for Siri, the allow-list, push, `assistant remote` and `assistant devices`. | `test_remote`, `test_voice_server`, `test_cli` |
| 8. Docs and packaging | **Done.** `SETUP.md` (23 steps), `PLUGINS.md` with the tested `examples/notes-plugin`, `requirements.txt`, the diagrams, the LaunchAgents and `assistant init --launch-agents`. | `test_docs`, `test_launchd` |

All 783 tests pass (`python -m unittest discover -s tests -t .`, also collected by `pytest`), in place and from a fresh
extraction of the zip, against the Pydantic stand-in; one is skipped until the `wakeword` extra is installed. The
session log below says what each session added.

**Built ahead of order.** In session 3 the owner chose to keep building in the sandbox, so the modules of later
phases that need no Pydantic were built early, each with its tests, while Phase 1's Pydantic modules wait. A phase
still counts as done only when all its modules are in and its suite passes; the order of the remaining work is
unchanged.

**The Pydantic stand-in.** This sandbox still can't install packages. From session 8 on, code that needs Pydantic is
written to Pydantic v2's real API and exercised here against a small stand-in kept outside the repository (it is not
shipped). Those tests must be run once with real Pydantic on the Mac; until then, treat them as unproven there.

**Why Phase 1 was split.** The sessions so far ran in a sandbox with no package access: `pydantic`, `pytest`, `ruff`,
and the macOS tools could not be installed. Everything that could be proven there with the standard library (plus
PyYAML, which was present) was built and tested; everything that needs Pydantic waits, rather than shipping code
that has never run. Without ruff, line lengths (120), unused imports, and leftover markers were checked by script;
`ruff check` must still run once packages can be installed.

**Session log.**
- Session 1: read the spec, verified the 2026 interfaces this phase codes to (docs/DESIGN.md has the log), wrote
  this plan and the first modules.
- Session 2: wrote the tests and `llm.py` and `openai_models.py`. Review and tests found and fixed: memory changes
  that could overwrite unsynced `memory.md` edits, a modification-time check that could miss edits, redirects to
  non-http schemes, telemetry counting failed calls as unpriced, long-context pricing of cached input, phone
  numbers with spaces being mistaken for codes, and a half-second shutdown delay in the test stand-ins (the suite
  went from 18 s to 3 s).
- Session 3: built the task queue, the watcher, reports, goals, remote access, the ATS score, and the submit gate,
  and verified Tailscale Serve's identity headers and `tailscale status --json`. Tests found and fixed: a failing
  source whose window slid forward on each retry (it now keeps its start), and an impossible ISO date (month 13)
  crashing while the error message was built.
- Session 4: built the voice server and the window, with browser tests in real Chromium fed speech-like audio, and
  checked how Tailscale Serve forwards requests. Found and fixed: a test helper that never sent the empty Host it
  claimed to; and the CSP proved strict enough to block Playwright's in-page polling, so the tests poll from Python
  and the CSP stays as it is. The window was reviewed in screenshots, light and dark.
- Session 5: built history, the LaTeX placeholders and sandboxed compile, code extraction, option matching, and run
  control, after re-reading the spec's FR-G sections. Probed pdflatex first: kpathsea honours `openin_any=p` from the
  environment, absolute reads fail, and `\write18` runs nothing. Tests found and fixed: a code followed by a comma
  was ignored, and a refused file read was reported only as "Emergency stop" (kpathsea writes the reason to
  pdflatex's output, not the log).
- Session 6: verified the Greenhouse, Lever, and Ashby feeds and the SimplifyJobs list against their documentation,
  then built discovery and the LaunchAgent generator. All their tests passed on the first run; the assertions were
  reviewed to make sure they pin down exact behaviour rather than merely running the code.
- Session 7: built field reading and filling and the Greenhouse adapter, against an imitation Greenhouse site in
  Chromium. Writing the site exposed a combobox flaw (typed search text would have been submitted when no option
  fit), fixed before the tests ran. Wrote docs/HANDOFF.md for continuing on the Mac.
- Session 8: the owner's Mac is an M4 Max with 64 GB and over 100 GB free, so the spec's defaults stand. Built
  settings, service wiring, notifications, the brief, the doctor, the `assistant` command, and the assistant's
  routing, brain, and core actions; then the jobs settings and examples, filters, fit scoring, and the jobs
  capability. Tests found a test mistake (recent turns legitimately mention a note that recall correctly left out),
  an assertion that couldn't fail, and a privacy test that checked too little; all fixed.
- Session 9: built applying: tailoring's checks and fix rounds, term extraction, mapping, answer tiers, the review
  queue, the browser profile, and the pipeline. The end-to-end acceptance test passes: review, approval, then
  submission on the next run, with no profile value in any prompt. Tests found two real problems (a correct
  country-group mapping was discarded; an unreachable model failed a whole application instead of handing its fields
  to the owner), both fixed with regression tests.
- Session 10: built the review screen's rules and page, answering by voice, the code readers, Keychain accounts,
  and the Lever, Ashby, and Workday adapters, with an imitation Workday tenant. The Workday acceptance tests passed
  on the first run. A test found that spoken numbers ("five to seven years") didn't match choices; fixed. Then inbox
  updates, where reading the history's record type first caught a wrong field name before any test ran.
  A test that failed once in six runs was traced and fixed: it recorded an application before setting the goal
  that counts it, and passed only when both fell in the same second.
- Session 11: verified the /v1/systemone format against llama.cpp's announcement, then built decision models,
  model comparison, structured mode, and leads from alert emails and Hacker News. Tests caught a wrong field name
  (ModelRef has `model`, not `name`); trimming an overlong page was made about four times faster by halving; and the
  structured resume check now really requires one page.
- Session 12: verified SearXNG's search API, Local Deep Research's Python API, and Hindsight's client, then built
  research (Phase 4) and learning (Phase 6). The research tests passed on the first run; a learning test had an
  assertion that couldn't fail, made real before it counted.
- Session 13: verified parakeet-mlx, mlx-audio's Kokoro, openWakeWord, Claude Code's flags (secondary sources), and
  Anthropic's browser use tool (its documentation), then built the speech engines, the Ollama, Magnitude, Anthropic,
  and Claude Code backends, and the browser agent. Tests caught a wrong field name (`json_schema`), a test's frame
  count, and a startup moment that logged a traceback for an expected state; all fixed.
- Session 14: wrote SETUP.md (23 steps, every command checked against the real parser), PLUGINS.md around the tested
  example plug-in, requirements.txt, and the diagrams; added `assistant init --launch-agents` and the spec's
  `research deep` name. Every feature in the spec is now built; what remains is the live checks in HANDOFF.md.
  A test that failed once in four fresh runs was the earlier goal-order mistake, repeated in the example plug-in's
  test; fixed and checked over 25 runs.
- Session 15: the owner's first `pytest` on the Mac failed 4 subtests in 2 tests. The LaTeX sandbox let a compile read a
  file in macOS's temporary folder (an inherited TEXMFOUTPUT); it's now pinned and backed by a recorder check that
  doesn't depend on TeX's configuration. Chromium's Mac fonts produced the "ﬂ" ligature in extracted text; text is
  now normalized and structured resumes avoid ligatures. Three regression tests added.
- Session 16: on the Mac, the sandbox fix broke one test: setting TEXMF_OUTPUT_DIRECTORY made TeX Live 2024+ treat it as
  --output-directory, so errors named the resume by its absolute path and the parser missed the line. The variable
  is now removed instead, and the parser accepts any path. Two regression tests added.
- Session 17: the local model now sleeps when idle. Speech recognition failed on the owner's Mac: MLX models were
  loaded on one thread and used on request threads ("There is no Stream(gpu, 0) in current thread"). Each engine now
  runs every model call on its own worker thread; a test with an MLX-like model reproduces the failure without the
  fix. Errors now carry their reason, and the window no longer blames the connection for the Mac's own errors.
- Session 18: live conversation. Researched PersonaPlex (NVIDIA), its MLX port PersonaPlex Edge, and the open-jarvis
  and open-ultron projects; built personas (Jarvis first, swappable files, a rights rule for recordings), the engine
  host (Edge unchanged, in its own environment, plus persona voices from recordings), a dependency-free WebSocket
  layer, the bridge with the handoff to the assistant for actions, and the window's Converse mode, tested end to end
  with a fake engine, including in Chromium.
- Session 19: after an update, the owner's assistant.yaml didn't show the new voice settings (init never edits an
  existing file). `assistant init` and `assistant jobs init` now name any settings a file doesn't list, with the
  template's lines to copy in.
- Session 20: pytest stalled in test_persona.py on the owner's Mac: a test of `assistant duplex serve` read the real
  home folder, found PersonaPlex Edge installed, and replaced the test process with the engine. Reproduced with a
  fake Edge; the tests now keep Edge's location inside their own folder, and no test can replace the test process.
- Session 21: Converse was very delayed and silent on the owner's Mac. Fixed the causes found in the code: unbounded
  queuing when the engine fell behind, an assumed 24 kHz browser rate (proven with Chromium at 48 kHz), a context
  that could start suspended, the brain running on every sentence, a floor that could stay taken, and long voice
  prefill. The window now shows the delay.
- Session 22: email, texts, calendar, errands on any website, images, and learning on its own, behind a gatekeeper for
  every outbound action and an approvals queue for background work; the browser agent engine is now shared. Tests
  found three real bugs: invalid settings templates, an approval that could be decided twice, and settings files
  that didn't exist before first use.
- Session 23: planned the Qwen pivot with the owner (docs/spec/qwen-spec.md, phases Q1 to Q9 below) and prepared the
  handoff to a new chat (docs/NEW_CHAT.md). Fixed a timing assumption in a live-conversation test, found by running
  the suite from a fresh extraction several times.
- Session 24: with the owner, removed PersonaPlex from the Qwen design (spec version 2.0, section 4): the brain now
  converses directly through a streaming pipeline, and phase Q1 removes the PersonaPlex code.
- Session 25: Q1 in the sandbox. Removed PersonaPlex: the bridge, the engine host, the worklet, the WebSocket
  endpoint, Converse mode, the `duplex` and `persona voices` commands, the LaunchAgent, the doctor's check, the
  handoff path in the brain, and their tests and guides. Reading the settings first showed that deleting the fields
  would have broken the owner's own `assistant.yaml` and persona files (every section rejects unknown keys), so
  retired settings are dropped, and `init`, `persona`, and the doctor say which lines to delete or rename (decision
  120). The persona now shapes the brain everywhere, Terminal included (121); its voice is Kokoro's (122); the name
  and default persona are Qwen (125). Tests: 499, with a guard against PersonaPlex returning. One existing test pinned
  the brain's instructions to the fixed rules alone; it now pins them, just as exactly, to the rules and the persona.
- Session 26: the owner's first `ruff check .` on the Mac: 50 findings, of which the paste showed 39. A stand-in
  checker reproduced every one of the 39 it implements (the two en dashes were found by listing every non-ASCII
  character), and the 11 the paste didn't show were reconciled exactly: six unused `noqa` comments, two unsorted
  import blocks, a module-level type variable, a `try`/`except`/`pass`, and a split string. All 50 are fixed
  (decision 126); none was a live bug, though one closure (B023) would have read the wrong tab with two webmail
  sources. 499 tests pass; `ruff check .` on the Mac is the proof.
- Session 27: Q2, the lifecycle (decisions 127 to 133). Verified MLX's cache call and llama-server's `/health`
  against their sources first. Designing it showed that counting the watcher's model calls as activity would keep
  Qwen from ever falling asleep, so borrowed models don't restart the quiet minutes (decision 130). Built the state
  machine, the managed llama-server (tested as a real child process: start, health, stop, adoption after a crash,
  someone else's server, crash limits), the power assertion, unloading speech on its own thread, the voice
  server's lifecycle API, `assistant status`, `wake`, and `sleep`, "go to sleep", scheduled job runs that wait for
  power, and the doctor's checks. 523 tests pass, the new ones in three runs in dev mode without warnings; the three
  that failed first were the tests' own expectations, each traced before it was changed.
- Session 28: Q3, waking (decisions 134 to 137). Verifying openWakeWord's training turned up that its trainer fails
  on Python 3.12 in 2026, so the model is trained here with numpy on openWakeWord's own features (its model.py read
  for the exact shapes), from clips macOS's `say` writes (its manual page read for the WAV flags). Built the clips,
  training with ONNX export, the false-wake measurement, the listener, and `assistant wakeword clips`, `record`,
  `train`, `test`, and `listen`. Writing the tests caught three positive clips sharing one file name; a test then
  found the evaluation padding clips with digital silence, which a model trained over room sound can't hear through
  (decision 136); and measuring held-out detection showed two augmented copies of each clip weren't enough, so
  training makes four (decision 134). 539 tests pass; the ONNX export's test runs once the wakeword extra is
  installed.
- Session 29: Q4a, the task queue and the planner (decisions 138 to 141). Researched Muse Glimmer 1.5 first: stronger
  than Qwen4 at multi-step work and a third of the output tokens, but about a quarter of its speed on an M4 Max, with
  reasoning that can't be turned off, so it plans in the background and never answers in the conversation. Split Q4
  into three parts, and built the first: tasks in SQLite with checkpoints and crash recovery, planning in the
  background from the registry's actions only, the executor, Glimmer as a second llama-server started on demand,
  voice and Terminal control, and `assistant tasks compare`. The tests found that the queue's `NOT IN (NULL)` matched
  nothing, so no task would ever have started, and an edit script's check caught a property that called itself.
  557 tests pass.
- Session 30: Q4b, schedules and deferral (decisions 142 to 146). Schedules from speech, read back with the next run
  and kept after a yes; missed runs once, late; the job runs and the brief moved from their LaunchAgents into the
  scheduler; work asked for in a conversation held until it ends; background model calls giving way while the owner
  talks; `assistant schedules`. The calendar's date parser moved into the core, since the core can't import a
  capability. Plan steps now name `capability.action`. The tests caught `str.capitalize()` lowercasing "AM", and a
  test of their own that leaked a time zone into the rest. 573 tests pass.
- Session 31: Q4c, the gatekeeper (decisions 147 to 150). It approves on its own unless the owner's rules or the
  five confidence checks say to ask, and says why when it asks. Emails to the owner's own address always go, a
  message approved on its own waits ten seconds and "stop" cancels it, rules are set by voice, and background
  approvals wait in place, then in the queue. Task steps carry fingerprints, so nothing is sent twice. The tests and
  writing them found three problems: the person and site checks applied to calendar events; a late approval would
  have waited another fifteen minutes; and the wiring ran before the gatekeeper existed. 582 tests pass.
- Session 32: Q5, announcements (decisions 151 to 159). Verified ntfy's buttons and click links against its
  documentation first, and how the Mac keeps its Focus state: reading it needs Full Disk Access without an app, so
  it's a best effort until Q7, and quiet hours (10 PM to 7 AM by default) are the rule that always works. Built the
  announcer (said in the open windows first; a notification when nobody answers within twenty seconds, or when no
  window said it within ten; mid-conversation, held for the pause and mentioned briefly; quiet hours and Focus notify
  at once), the windows' reports, the approval card a notification opens, view-only ntfy buttons, reminders as their
  own step, and instant "okay" and "thanks". Found and fixed, each with a test that failed first: reminders went to
  the planner; "tonight" meant 9 AM and "at 3" alone wasn't understood (in Q4b's parser and the calendar's); the
  Mac's window didn't listen after "I'm listening." when last typed into (decision 135); two races found in review;
  and the executor tried to fail a finished task when announcing raised. 644 tests pass; the new browser tests passed
  three runs in a row.
- Session 33: Q6a, the streaming conversation's brain (decisions 160 to 169). Verified first: llama-server's streamed
  tool calls and the bug that can hide them in reasoning, that a hang-up stops it, Open-Meteo's forecast and
  geocoding, and that Parakeet can transcribe as audio arrives (Q-RISK10, for Q6b). Built: the model layer's
  streaming with tool calls; the brain streaming sentence by sentence on local models only, with the actions as
  tools, lookups answered in the same turn within a budget (a filler past a second, the background past five),
  acting tools ending the turn with the gatekeeper's confidence, and the turns remembered with their results; the
  rules for facts; streamed answers to the window, with interruptions stopping the model; speech from the first
  sentence; an adaptive end of turn; the weather; and `assistant location`. The end of a turn to speech measured 36
  to 50 ms with stand-ins. 684 tests pass; the new browser tests passed three runs in a row.
- Session 34: Q6b, the core's audio stream for the Mac app (decisions 170 to 176), so Q6 is complete. Built: a
  WebSocket on the voice server (this Mac only, with the token); the app's audio at its own rate, converted to 16
  kHz; turns found in the core, with the room measured first, a 300 ms pre-roll, and quiet that adapts to what was
  said; Parakeet recognizing as the audio arrives, on its own thread, with the whole turn as the fallback; each
  sentence voiced and sent back as it's written; talking over Qwen stopping it and becoming the next turn; turns only
  while awake; and `assistant talk` to try it from Terminal. Found by tests: without measuring the room first, a
  noisy room looked like speech and opened a 30-second turn; and Q6a's window could ask for its voices out of order
  (decision 177). End of speech to Qwen's voice measured 631 to 633 ms
  with stand-ins, and a stop arrived within 300 ms of the owner talking over Qwen. 708 tests pass; the stream's tests
  passed three runs in a row.
- Session 35: Q7, the Mac app (decisions 178 to 190). Verified Apple's interfaces first (the verification log), which
  changed the design twice: voice processing gives 3 to 9 channels, of which only channel 0 converts correctly, and
  the app can't read Focus without an entitlement it can't have, so Full Disk Access given to the app reaches the
  core's own reading instead, now that the voice server is the app's child. Built the core's half: the app's API,
  notifications handed to the app, announcements said on the stream with the listening after them, the latest
  location fix, `--parent` for the wake listener, and one-line lists in assistant.yaml. Then the Swift package: the
  client library with XCTests on fixtures that are the real API's answers, and the app (the menu bar, the window's six
  tabs, the audio engine, the processes it runs, notifications, location, the login item, and `build.sh`). A test
  found the app could miss being told to listen after an announcement (11 failures in 12 runs; decision 182). The
  Swift code can't be built here: Python checks what it can (`tests/test_macapp.py`), and its build and XCTests are
  live checks. 756 tests pass; the stream's tests passed several runs in a row.
- Session 36: Q8, personas and capabilities (decisions 191 to 198). Verified mlx-audio's voice-cloning interface and
  the current MCP revision first; MCP's had changed (no initialize handshake since July 2026), so the client probes
  and falls back for older servers. Built: creating, editing, duplicating, and switching personas live, recordings
  with their rights statement and transcript, previews, and a speaker that uses the cloned voice once it has loaded
  and Kokoro until then; setup sheets, Gmail first, with the app password tried before it's kept in the Keychain;
  reading the web never asks (the errand test that pinned the old rule was replaced by two); and MCP servers, whose
  read-only tools are lookups and whose others always ask unless trusted. The app gained the persona editor, guided
  recording, import, previews, and setup sheets. The cloned voice's latency, the recording, and Gmail's sheet on the
  real Keychain are live checks. 775 tests pass.
- Session 37: Q9, the local browser, models, and acceptance (decisions 199 to 204). The browser agent got a second
  loop on local models, through the model layer's tool calling, on the same executors; `browser:` in assistant.yaml
  routes it by job, with Claude per errand or as a fallback, both off. Writing the fallback caught that errands
  can't tell "completed", so it now waits for a run that gave up; a test caught that a link called "Book a table"
  asked for approval before the booking asked again (link navigation is now reading), and that the errands prompt
  still said other sites ask. The evaluation set (`assistant browser compare`) runs six checked tasks on imitation
  sites, and told three scripted models apart. The acceptance pass maps all 55 requirements to tests, enforced by
  `tests/test_acceptance.py`. 783 tests pass.

## How each phase ends

A phase is done only when the whole suite passes, `ruff check` is clean at a line length of 120, and this file and
`docs/DESIGN.md` record what changed. Tests never touch the network: every external service has a stand-in
(NFR-9.1). Browser tests are marked `browser` and drive real Chromium with fake media (NFR-9.2).

## Phase 1: Foundations

| Module | Requirements | State |
| --- | --- | --- |
| `pyproject.toml`, `src/assistant/` layout | NFR-8.1 (the core never imports a capability) | done |
| `core/fsutil.py`: atomic writes, private files | build rules (atomic state writes), NFR-2.3 | done |
| `core/net.py`: the one HTTP client | NFR-4.5 (timeouts), NFR-9.1 | done |
| `core/redact.py`: `scrub()` | NFR-1.3 | done |
| `core/actionlog.py`: append-only log, source context, listeners | FR-I2, FR-D5, NFR-7.4 | done |
| `core/telemetry.py`: calls table, prices, `timed()`, `tag()`, `report()` | FR-I3, NFR-5.1, NFR-5.2 | done |
| `core/memory.py`: SQLite notes, BM25, `memory.md` sync | FR-C1, FR-C2, FR-C3 | done |
| `core/plugin.py`: results, `Action`, `Plugin`, `load_plugins`, `number` | FR-F1, FR-F2, FR-B1 (pattern matching) | done |
| `core/yamledit.py`: `set_scalar()` keeping comments | NFR-8.4 | done |
| `core/modelref.py`: the model-string grammar | §6.4 | done |
| `core/llm.py`: fallback lists, `strict()`, `text/chat/structured`, the local backend | §6.2, §6.4, NFR-7.1, FR-B6 | done |
| `core/openai_models.py`: Responses API and Codex CLI | §6.3, NFR-1.4, NFR-5.3 | done |
| `core/claude_models.py`: Anthropic SDK and `claude -p` | §6.6 | to do (verify flags first) |
| Ollama and Magnitude backends in `llm.py` | §6.4 | to do (verify Magnitude first) |
| `core/settings.py`: home layout, `CoreSettings`, `load_dotenv`, `ConfigError` | NFR-8.3, NFR-2.3, §7.2, §7.3 | to do (needs Pydantic) |
| `core/services.py`: `start()` wiring | §6.3 (key loading), FR-I2, FR-I3 | to do |
| `cli.py`: `assistant init / memory / log / telemetry / plugins`, exit code 2 on config errors | §7.8, FR-C1, FR-I2, FR-I3 | to do |
| `core/doctor.py` skeleton: models de-duplicated, port free | FR-I1 | to do |

Tests that prove it: `test_fsutil_net`, `test_redact`, `test_actionlog`, `test_modelref`, `test_telemetry`,
`test_memory`, `test_plugin`, `test_yamledit`, `test_llm`, `test_openai` (done, 137 tests); `test_config`, `test_cli`,
`test_claude_code`, and a Pydantic round-trip of `Intent` (to do). The privacy part of §11 starts here: redaction keeps dates, salaries, and job IDs.

## Phase 2: The voice core

| Module | Requirements |
| --- | --- |
| `voice/assistant.py`: routing (dialog, then confirmation, then instant commands, then the brain), core actions, `_present`, 12 turns kept and 6 shown to the brain | FR-B1 to FR-B6, FR-A4, §7.4 |
| `core/tasks.py`: `TaskRunner` with a parallel limit, a queue, de-duplication, and the action-log source carried into workers | FR-B5, NFR-7.4 |
| `voice/server.py`: every endpoint in §7.5; Host, token, Origin, CSP, `nosniff`, a 25 MB cap; `voice.json` at chmod 600; push refused for remote requests | NFR-2.1, NFR-2.2, NFR-2.3 |
| `voice/page.html`: endpointing (300 ms calibration, 1.2 s quiet, 7 s no-speech, 30 s cap), Kokoro by the sentence with one prefetched, follow-up listening, barge-in (5 of the last 8 checks at 50 ms), hands-free, quick replies, light and dark themes, PWA manifest | FR-A1, FR-A3 to FR-A7, FR-A9, NFR-10 |
| `voice/speech.py`, `voice/tts.py`, `voice/wakeword.py` behind adapters; background warm-up | FR-A2, FR-A3, FR-A7, NFR-4.4 |
| `assistant voice --serve / --text` | FR-A8 |

Tests: routing order, confirmations (yes, no, anything else), dialogs never reaching a model, instant commands
under 100 ms with no model call (NFR-4.1), two tasks in parallel and a third queued, and every server security check.
Browser tests (`browser`): links render escaped, Kokoro is requested per sentence, the page listens after a
question, barge-in with a speech-like WAV via `--use-file-for-fake-audio-capture`, and the wake word starts listening.

## Phase 3: The job applier

| Modules | Requirements |
| --- | --- |
| `discovery.py` (Greenhouse, Lever, Ashby feeds; SimplifyJobs lists; alert emails; HN via Algolia), `matching.py` | FR-G1, FR-G2, FR-C4 |
| `latex_tailor.py` (placeholders, pdflatex, page count, claim checks, fix rounds), `tailor.py` (structured mode, citations, HTML to PDF), `ats.py` (cached terms, whole-term matching, ceiling) | FR-G3, FR-G4, FR-G5, NFR-1.2, NFR-3.1, NFR-3.2 |
| `forms.py`, `kev.py`, `core/decisions.py` (Kev's `/v1/systemone`) | FR-G6, §6.5, NFR-1.1 |
| `codes.py`, `accounts.py` (Keychain behind an adapter) | FR-G7, FR-G8 |
| `gating.py`, `review*.py` (Streamlit), `actions.py` (answering by voice) | FR-G9, FR-G10, FR-G11 |
| `applied.py`, `inbox.py`, `history.py`, `control.py`, `evaluate.py`, `doctor.py` | FR-G12 to FR-G14, FR-G17, FR-I1 |
| `adapters/` (Greenhouse, Lever, Ashby, Workday), `browser.py`, the optional `agent/` | FR-G15, FR-G16, NFR-2.5 |

Tests: every gate condition blocks and hard reasons stand after approval; privacy tests proving that no personal
value reaches any prompt during mapping, tailoring, or inbox reading; placeholders are restored; codes never reach
a model; end-to-end runs on imitation Greenhouse (queued, approved, submitted next run) and Workday sites (account
creation and submission; sign-up stops without recorded consent).

## Phase 4: Research

`plugins/research/` with `search.py` (SearXNG JSON) behind an adapter; pages read in parallel (4 workers, 15 s each),
text capped at 6,000 characters and scrubbed; `Answer{say, answer, used}` with [n] citations; in-depth reports saved
as artifacts (`core/artifacts.py` storage lands here); the optional Local Deep Research engine with the built-in
pipeline as the fallback; `assistant research setup`. Requirements: FR-H1 to FR-H4, NFR-4.5. Tests: answers cite
only the sources used, deep reports are saved, LDR is used when chosen, and both SearXNG failures are explained.

## Phase 5: Agency

`core/triggers.py` (deliver-once, 2,000 keys), `core/goals.py` (metrics by wording, number words, plain-language
due dates), artifact listing and `/artifacts/<name>`, `core/brief.py` (compose, deliver, token-protected push),
`core/notify.py` (osascript, ntfy). Requirements: FR-E1 to FR-E5. Tests: events notify once, goals parse dates and
count progress, `memory.md` edits sync both ways, and reports are listed and linked.

## Phase 6: Learning

`core/learning.py`: `available()`, `retain()`, `recall()`, `reflect()` behind the Hindsight client; the action-log
listener that turns outcomes into experiences; weekly reflection into at most 3 pending suggestions; accept and
dismiss. Requirements: FR-C5, NFR-1.6. Tests: outcomes are retained without personal data, suggestions stay pending
until accepted, accepting creates a memory, and with learning off or unreachable nothing changes.

## Phase 7: Remote access

`core/remote.py`: pairing codes (`ABCD-EFGH`, 10 minutes, 5 tries), device keys as SHA-256 hashes compared in
constant time, bearer keys for Siri, `allowed_logins`, `tailscale status --json`; the pairing page; `assistant remote`
and `assistant devices`. Requirements: FR-D1 to FR-D6, NFR-2.2. Tests: every remote item in §11.

## Phase 8: Docs and packaging

`docs/SETUP.md` (from a fresh Mac to Siri Shortcuts; every LaunchAgent parsed by `plistlib` in a test, and
`plutil -lint` in the guide), `docs/PLUGINS.md` built around `examples/notes-plugin` with its tests (FR-F3),
`docs/DESIGN.md`, `README.md`, `requirements.txt` generated from `pyproject.toml`, and a final zip with one root
folder. Requirements: FR-I4, FR-I5, NFR-11.

## External interfaces

Each one sits behind a single adapter module. "Verified" means checked against current official documentation
in this build; details and sources are in `docs/DESIGN.md`.

| Interface | Phase | State |
| --- | --- | --- |
| OpenAI Responses API, strict structured outputs, error codes | 1 | verified (differences recorded) |
| `gpt-6.2-sol`, `gpt-6-luna`: IDs, prices, effort values | 1 | verified |
| Codex CLI (`codex exec` flags, `--json` usage events) | 1 | verified, except where `--search` goes and the usage-limit wording |
| llama-server (OpenAI-compatible chat, `response_format`, `-np`, reasoning flags) | 1, 8 | verified (Engram flags missing from the spec) |
| Qwen4-35B-A3B and Unsloth's `UD-IQ4_XS` GGUF | 1, 8 | verified |
| Claude API (structured outputs, API version header), Claude Code CLI | 1 | partly verified; CLI flags and effort placement before coding |
| Kev decision models (`/v1/systemone`) | 3 | verified |
| Hindsight client and server | 6 | verified (bind host and provider names differ from the spec) |
| Magnitude | 1 | to verify |
| SearXNG JSON API, Local Deep Research | 4 | to verify |
| mlx-audio Kokoro, parakeet-mlx, openWakeWord | 2 | to verify |
| Tailscale Serve and its identity headers; `tailscale status --json` | 7 | verified (the macOS app's CLI path is still to check) |
| Playwright with fake media flags | 2, 3 | verified in use: `--use-file-for-fake-audio-capture` drives endpointing and barge-in in Chromium 158 |
| Greenhouse, Lever, Ashby feeds; SimplifyJobs | 3 | verified (the SimplifyJobs branch is still to check live) |
| Hacker News "Who is hiring" (Algolia API) | 3 | to verify |
| Claude's browser tool for the optional agent | 3 | to verify that it exists in this form |

## Risks

1. **Environment.** Without package access, nothing that needs Pydantic can run. The remaining phases need an
   environment that can install dependencies and, for live checks, macOS (Keychain, `osascript`, launchd, MLX).
2. **Memory (NFR-6.1).** The spec's `llama-server` command lacks the flags that keep Qwen4's Engram table on the
   SSD (`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`, per Unsloth's guide). Without them the
   model may need about 30 GB instead of 20. SETUP.md must include them, and the doctor should measure memory.
3. **Hindsight binds to `0.0.0.0` by default.** The LaunchAgent must pass `--host 127.0.0.1` (NFR-2.1), and the
   doctor should check what each port listens on.
4. **Cost estimates.** OpenAI now bills cache writes separately; the usage field that reports them is not yet
   confirmed, so estimates leave out the write premium until it is.
5. **Codex route.** The usage-limit message is matched by wording, which needs a live check; the child process gets
   no `OPENAI_API_KEY`, so the route can only use the ChatGPT plan it was chosen for.
6. **Prompt injection** through postings, emails, and pages. Mitigated by marking data in every prompt, the fixed
   action registry, schema validation, and the submit gate; the browser agent stays off by default.
7. **Browser-test timing** (barge-in, endpointing). Thresholds are deterministic; any flaky test is run repeatedly
   to prove the cause before it is fixed.
8. **Imitation sites** can drift from real Greenhouse and Workday; every adapter starts untrusted (FR-G9).
9. **iOS** may block the microphone in Home Screen web apps; Safari itself is the fallback (§10.2).

## Acceptance checklist (§11) to tests

| §11 item | Phase | Tests |
| --- | --- | --- |
| `pytest` passes with no network | all | whole suite |
| `assistant init`, then `assistant doctor`, with no traceback | 1 | `test_cli` |
| Privacy: no personal value in prompts; placeholders restored; redaction | 1, 3, 4 | `test_redact`, `test_latex` (done: placeholders hide every form and restore exactly; a leak stops the send; codes never meet a model); `test_forms` mapping, `test_inbox`, `test_research` (to do) |
| The submit gate | 3 | `test_gating` (done) |
| End-to-end on imitation sites | 3 | `test_flow` (browser) |
| The voice window | 2 | `test_voice_browser` (done: safe links, a voice request per sentence, listening after a spoken question, barge-in, short sounds ignored, the wake word) |
| Remote access | 7 | `test_remote`, `test_voice_server` (done: pairing page, wrong codes, secure cookie, key and token, bearer keys, allow-list, revocation, local-only push, escaped reports) |
| Agency | 2, 5 | `test_tasks`, `test_triggers`, `test_goals`, `test_artifacts`, `test_memory` (done) |
| Learning | 6 | `test_learning` |
| Research | 4 | `test_research` |
| Docs | 8 | `test_docs` (plists, the example plug-in) |

## Acceptance checklist, item by item

Every item in the spec's acceptance checklist (§11) has tests. They all pass here; those that need Pydantic ran
against the stand-in described above and must pass once more with real Pydantic on the Mac.

| Item | Tests |
| --- | --- |
| `pytest` passes with no network; stand-ins for every service; browser tests marked | the whole suite (`tests/conftest.py` marks `*_browser.py`) |
| `assistant init`, then `assistant doctor`, with no traceback and every failure naming its fix | `test_cli.InitAndDoctorTests` |
| Privacy: no personal value in mapping, tailoring, inbox, or research prompts | `test_flow_browser`, `test_tailoring`, `test_jobs`, `test_inbox`, `test_leads`, `test_research`, `test_agent_browser` |
| Privacy: placeholders restored after tailoring | `test_tailoring`, `test_latex` |
| Privacy: redaction removes codes, cards, IDs, and tokens, and keeps dates, salaries, and job IDs | `test_redact` |
| The submit gate blocks every FR-G9 condition, and hard reasons stand after approval | `test_gating` |
| Greenhouse: to review, approved, submitted on the next run | `test_flow_browser` |
| Workday: account creation and submission; a sign-up stops without consent | `test_workday_browser` |
| The voice window: links, Kokoro per sentence, listening again, barge-in, the wake word | `test_voice_browser`, `test_speech` |
| Remote access: pairing, wrong codes, secure cookie, key and token, bearer keys, allow-list, revocation, local-only push, escaping, paths | `test_voice_server`, `test_remote` |
| Agency: parallel tasks and a queue, events once, goals and progress, `memory.md` sync | `test_tasks`, `test_triggers`, `test_goals`, `test_memory` |
| Learning: outcomes without personal data, pending suggestions, accepting makes a memory | `test_learning` |
| Research: only cited sources, reports saved, Local Deep Research when chosen, SearXNG problems explained | `test_research` |
| Docs: `SETUP.md` from a fresh Mac, every LaunchAgent a valid plist, `PLUGINS.md`'s example tested | `test_docs` (runs the example's own tests too), `test_launchd` |

## Q- requirements, item by item

The acceptance pass for the Qwen pivot (Q9): every requirement in `docs/spec/qwen-spec.md`, with the tests that cover
it, and what only the Mac can confirm (`docs/HANDOFF.md`). `tests/test_acceptance.py` checks that every requirement in
the spec has a row and that every test named here exists; `QwenKitTests` are the app's XCTests, run on the Mac.

| Requirement | Tests | On the Mac |
| --- | --- | --- |
| Q-LIFE1 | `test_lifecycle.StateTests`, `test_lifecycle.EngineTests`, `test_lifecycle.LlamaServerTests` | the lifecycle on the Mac (Q2) |
| Q-LIFE2 | `test_lifecycle.StateTests`, `test_stream.AwakeTests`, `test_wakeword.ServerTests` |  |
| Q-LIFE3 | `test_lifecycle.ServerTests`, `test_lifecycle.SleepCommandTests`, `test_appapi.SummaryTests` |  |
| Q-LIFE4 | `test_lifecycle.PowerTests` | the power assertion during a task |
| Q-WAKE1 | `test_wakeword.TrainingTests`, `test_wakeword.ModelTests`, `test_wakeword.ListenerTests` | confirmed on the Mac, December 21 |
| Q-WAKE2 | `test_wakeword.ListenerTests`, `test_macapp.SourceTests` | the listener under the app (Q-RISK3) |
| Q-WAKE3 | `test_wakeword.EvaluationTests`, `test_wakeword.ClipTests` |  |
| Q-CONV1 | `test_conversation.LocalStreamingTests`, `test_stream.AudioStreamTests`, `test_stream.RecognitionTests`, `test_voice_server.StreamingTests` | the latency per turn (Q-RISK1) |
| Q-CONV2 | `test_conversation.LookupTurnTests`, `test_conversation.TimeBudgetTests` |  |
| Q-CONV3 | `test_conversation.ActingTests`, `test_stream.AwakeTests` |  |
| Q-CONV4 | `test_speech.CloningTests`, `test_appapi.PersonaEditingTests` | a cloned voice's latency (Q-RISK7) |
| Q-CONV5 | `test_schedules.YieldTests` |  |
| Q-CONV6 | `test_stream.AudioStreamTests`, `test_stream.AppStreamTests`, `test_voice_browser.BargeInTests` | echo cancellation in the app |
| Q-CONV7 | `test_history.HistoryTests`, `test_conversation.LookupTurnTests` |  |
| Q-CONV8 | `test_weather.WeatherTests`, `test_weather.FixTests` |  |
| Q-CONV9 | `test_conversation.LookupTurnTests` |  |
| Q-TASK1 | `test_queue.StoreTests`, `test_queue.PlannerTests` |  |
| Q-TASK2 | `test_queue.ExecutorTests`, `test_gatekeeper.ThroughTests` |  |
| Q-TASK3 | `test_queue.BrainTests`, `test_appapi.TaskTests` |  |
| Q-TASK4 | `test_queue.CommandTests`, `test_appapi.TaskTests` |  |
| Q-SCHED1 | `test_schedules.ParseTests`, `test_schedules.BrainTests` |  |
| Q-SCHED2 | `test_schedules.SchedulerTests`, `test_schedules.ExecutorTests` | the schedules on the Mac (Q4b) |
| Q-SAFE1 | `test_gatekeeper.ChecksTests`, `test_gatekeeper.ThroughTests` |  |
| Q-SAFE1a | `test_gatekeeper.ChecksTests`, `test_conversation.LookupTurnTests` | how often each check fires (Q-RISK9) |
| Q-SAFE1b | `test_gatekeeper.ChecksTests`, `test_gate.GatekeeperTests` |  |
| Q-SAFE1c | `test_gatekeeper.ThroughTests`, `test_gatekeeper.VoiceTests` |  |
| Q-SAFE2 | `test_gatekeeper.ChecksTests`, `test_messages.MessagesTests`, `test_mail.MailTests` |  |
| Q-SAFE3 | `test_gate.ApprovalTests`, `test_announce.ApprovalTests`, `test_appapi.SummaryTests` | the app's and the phone's Approve and Decline |
| Q-NOTE1 | `test_announce.SpeakThenNotifyTests`, `test_stream.AppStreamTests`, `test_voice_browser.AnnouncementWindowTests` |  |
| Q-NOTE2 | `test_announce.ConversationTests` |  |
| Q-NOTE3 | `test_announce.NotificationTests`, `test_stream.AppStreamTests`, `test_appapi.SummaryTests` | a notification when nobody answers (Q5) |
| Q-NOTE4 | `test_announce.QuietHoursTests`, `test_announce.FocusTests` | whether Focus can be read |
| Q-APP1 | `test_macapp.SourceTests`, `QwenKitTests.StateTests` | building the app; the login item |
| Q-APP2 | `test_appapi.SummaryTests`, `QwenKitTests.StateTests` | the menu bar |
| Q-APP3 | `test_appapi.TaskTests`, `test_appapi.PersonaAndCapabilityTests`, `test_appapi.MemoryAndSettingsTests`, `QwenKitTests.CoreClientTests` | the window's tabs |
| Q-APP4 | `test_stream.ResamplerTests`, `QwenKitTests.AudioTests` | echo cancellation; changing devices |
| Q-APP5 | `test_wakeword.ListenerTests`, `test_launchd.FileTests`, `QwenKitTests.StateTests` | the processes the app runs |
| Q-APP6 | `test_appapi.SecurityTests`, `test_stream.ChannelTests`, `QwenKitTests.CoreClientTests` |  |
| Q-PERS1 | `test_appapi.PersonaEditingTests`, `test_persona.PersonaTests` |  |
| Q-PERS2 | `test_appapi.PersonaEditingTests`, `QwenKitTests.CoreClientTests` | recording in the app |
| Q-PERS3 | `test_persona.PersonaTests` |  |
| Q-PLUG1 | `test_appapi.PersonaAndCapabilityTests`, `test_plugin.LoadingTests` |  |
| Q-PLUG2 | `test_appapi.SetupSheetTests`, `QwenKitTests.CoreClientTests` | Gmail's sheet with the real Keychain |
| Q-PLUG3 | `test_mcp.ClientTests`, `test_mcp.CapabilityTests` | an MCP server on the Mac |
| Q-WEB1 | `test_errands_local_browser.LocalErrandTests`, `test_webeval_browser.EvaluationTests` | Qwen4's tool calls on real sites |
| Q-WEB2 | `test_errands_local_browser.LocalErrandTests`, `test_errands_browser.ErrandTests` |  |
| Q-WEB3 | `test_webeval_browser.EvaluationTests` | `assistant browser compare` on the Mac |
| Q-WEB4 | `test_gatekeeper.ChecksTests`, `test_errands_browser.ErrandTests`, `test_errands_local_browser.LocalErrandTests` |  |
| Q-MOD1 | `test_queue.GlimmerTests`, `test_errands_local_browser.LocalErrandTests` |  |
| Q-MOD2 | `test_lifecycle.StateTests`, `test_queue.GlimmerTests` | memory in Activity Monitor while working |
| Q-MOD3 | `test_queue.GlimmerTests`, `test_webeval_browser.EvaluationTests` | Glimmer measured (Q-RISK2) |
| Q-LOC1 | `test_appapi.LocationAndRestartTests`, `test_weather.LocationTests` | the location prompt |
| Q-LOC2 | `test_weather.FixTests`, `test_macapp.SourceTests`, `QwenKitTests.StateTests` |  |
| Q-PRIV1 | `test_voice_server.HostAndHeaderTests`, `test_launchd.AgentTests`, `test_remote.TailscaleTests` |  |
| Q-PRIV2 | `test_redact.SecretTests`, `test_errands_local_browser.LocalErrandTests`, `test_appapi.SetupSheetTests` |  |

## Pivot: Qwen

Under way (spec version 2.0). **Q1** is done: the owner's `pytest` passed on the Mac with real Pydantic after
session 26's ruff fixes. **Q2** is built and tested in the sandbox (session 27): the lifecycle runs the local model
as a child of the voice server, as agreed, replacing the always-on `com.assistant.llama`; its live checks are in
`docs/HANDOFF.md`. **Q3**, waking with "Qwen wake up", is done: its tests and setup passed on the Mac. **Q4** is in
three parts: **Q4a** (the task queue, the planner, and Muse Glimmer 1.5 as the planner model) is built (session 29);
**Q4b** (schedules and deferral, session 30) and **Q4c** (the gatekeeper, session 31) are built too, so Q4 is
complete in the sandbox. **Q5** (announcements) is built (session 32), with its live checks in `docs/HANDOFF.md`.
**Q6** was built in two parts (decision 160): **Q6a**, the streaming brain over the window's existing paths
(session 33), and **Q6b**, the core's audio stream for the Mac app, with the end of the turn found on the Mac and
recognition as the audio arrives (session 34). **Q7**, the Mac app, is built (session 35): the core's half is tested
here, and the Swift app is written against verified interfaces, so building it and its XCTests on the Mac are live
checks (`docs/HANDOFF.md`). **Q8**, personas and capabilities, is built (session 36), with MCP servers as the
option Q-PLUG3 describes. **Q9**, the local browser, models, and acceptance, is built (session 37): every Q-
requirement is mapped to tests below. That completes the pivot's phases; the rest is on the Mac.

Each phase ends like every phase before it: the whole suite passing from a
fresh extraction, the docs updated, and a rebuilt zip. Swift code and anything that can't run in the sandbox is
listed as a live check.

| Phase | Scope (requirement IDs in `qwen-spec.md`) | Done when |
| --- | --- | --- |
| Q1. Groundwork | Run the suite with real Pydantic and `ruff` on the Mac and fix what differs; remove PersonaPlex and everything built for it (the bridge and handoff, the engine host, the Converse mode and its worklets, the duplex endpoint, LaunchAgent, settings, and tests, and the setup guide's section; spec section 1); the name Qwen and a `qwen` persona as the default. | `pytest` and `ruff check .` clean on the Mac; no PersonaPlex code, settings, or docs left; `assistant doctor` clean for every enabled capability. |
| Q2. Lifecycle | The supervisor and its states, asleep, dozing, awake, and working, with the idle rules (two minutes to doze, thirty more to sleep), starting and stopping the models and engines on demand instead of keeping them always on, and power assertions while tasks run (Q-LIFE1 to 4). | State-machine tests with a fake clock and stand-in processes; nothing heavy runs while asleep; every transition logged and reported. |
| Q3. Waking | "Qwen wake up": a training script for the custom wake-word model, the listener (paused while Qwen speaks), and a false-wake test set (Q-WAKE1 to 3). | Detection tests on recorded and generated clips, positive and negative; the threshold as a setting. |
| Q4a. The task queue and the planner | The persistent queue: goals, plans, steps, checkpoints, priorities, cancel and pause, resuming after a crash; the planner, which plans only with the registry's actions and has every plan checked by code; Muse Glimmer 1.5 as the planner model, run on demand as a second llama-server with Qwen4 as the fallback, and `assistant tasks compare` to measure it on the Mac (Q-TASK1 to 4, Q-MOD1, Q-MOD3). | Resume after a simulated crash; plans checked against the registry; an approved step carried out once; Glimmer started only when a plan needs it. |
| Q4b. Schedules and deferral | Recurring schedules from speech, with late runs accepted; the job runs and the brief moved from their LaunchAgents into the scheduler; deferring work during conversation, and pausing background model calls while the owner talks (Q-SCHED1 to 2, Q-CONV3, Q-CONV5). | Schedule-parsing tests; deferral and missed-run tests. |
| Q4c. The gatekeeper | Approving on its own, with the owner's rules and the confidence checks, emails to the owner always allowed, the ten-second wait for messages, and approvals that wait fifteen minutes and then join the waiting queue, resuming from the checkpoint when approved (Q-SAFE1 to 3). | A test for each confidence check; a late approval resuming the right step, with nothing submitted twice. |
| Q5. Announcements | Speak first, on the Mac and any open window; listen for an acknowledgment; then a notification on the Mac and a push to the phone; quiet hours and Focus (Q-NOTE1 to 4). | Escalation tests on a fake clock; nothing spoken during quiet hours. |
| Q6. The conversation | The streaming conversation engine in the core: recognition as audio arrives (or per turn, Q-RISK10), end-of-turn detection, Qwen4 streaming its reply with tool calls inside the turn and a filler for waits, speech that starts on the first sentence, interruptions, remembered turns, facts only from tools, and the weather capability (Q-CONV1 to 9). | End-to-end tests with stand-in recognition, model, and speech: a lookup answered in the same turn, a follow-up that needs the previous answer, an interruption stopping speech, a long request queued; latency measured against the target. |
| Q7. The Mac app | SwiftUI menu bar and window, the local API client, audio in and out with voice processing streaming to the conversation engine, supervising the core's processes, the login item, notifications with actions, and the Mac's location (Q-APP1 to 6, Q-LOC1 to 2). | XCTest client tests against a stand-in API; live checks for microphone permission, echo cancellation, location, and notifications; the location never leaves the Mac unrounded. |
| Q8. Personas and capabilities | Creating and switching personas and voices (recording, importing, previewing, with a rights statement, and voice cloning), and the capability catalog with setup sheets, Gmail first; reading the web without approvals; MCP servers as an option (Q-PERS1 to 3, Q-CONV4, Q-PLUG1 to 3, Q-WEB4). | API tests in Python and client tests in Swift; a cloned voice streaming within the latency target, or Kokoro as the fallback. |
| Q9. Local browser, models, and acceptance | The browser agent on a local model through llama.cpp tool calling, routing models by job (Glimmer, once measured, for the browser and long tasks), an evaluation set of web tasks on imitation sites, and an acceptance pass over every Q- requirement (Q-WEB1 to 3, Q-MOD1 to 3). | The errand tests pass with a scripted local model; an evaluation report compares the models; every Q- requirement mapped to tests. |
