# Qwen

Qwen is a personal, local-first assistant for one owner's Mac, reachable from their iPhone, PC, and Siri over
Tailscale. It runs its models only while it needs them, dozing and sleeping when it doesn't, and wakes when you say
"Qwen wake up". It talks (Parakeet, Kokoro, an optional wake word, and swappable personas: Qwen by default, Jarvis and
Ultron as examples), remembers, tracks goals, works in the background and says what it did (then posts a notification
if you don't answer), sets reminders, checks the weather, gives a morning brief, researches the web through the
owner's own SearXNG, handles email, texts, and the calendar, runs errands on any website, makes images, learns on its
own, and applies to jobs: it finds postings, tailors the resume without inventing anything, fills Greenhouse, Lever,
Ashby, and Workday forms, and submits only through a strict gate, with the owner's review until each site earns trust.
The local model (Qwen4 on llama.cpp) does the high-volume work; GPT-6.2 Sol tailors resumes. Personal values never
reach a model. The Python package and the command are still called `assistant`.

## Start here

- **Continuing the project in a new chat:** `docs/NEW_CHAT.md`. The Qwen pivot (`docs/spec/qwen-spec.md`) is
  built: phases Q1 to Q9 (Q7 is the native Mac app, in `macos/Qwen`; Q8, personas with cloned voices,
  setup sheets, and MCP servers; Q9, the browser on local models and the acceptance pass), and what's left is
  checking them on the Mac (`docs/HANDOFF.md`).
- **The Mac app:** `macos/Qwen/README.md`; `docs/SETUP.md` ("The Qwen app") builds and installs it.
- **Setting it up:** `docs/SETUP.md`, 23 steps from a fresh Mac.
- **Continuing the build on the Mac:** `docs/HANDOFF.md`.
- **How it's built and why:** `docs/DESIGN.md` (decisions, and the log of interfaces verified), `docs/BUILD_PLAN.md`
  (status, and the acceptance checklist item by item), `docs/architecture.png` and `docs/workflow.png`.
- **Adding a capability:** `docs/PLUGINS.md`, built around `examples/notes-plugin`.

## Tests

```
pip install -e '.[dev]'
playwright install chromium
pytest
```

Browser tests (`*_browser.py`) are marked `browser`; skip them with `pytest -m "not browser"`. No test touches the
network. The diagrams' PNGs are simplified drawings of the `.mermaid` sources; regenerate them from the sources with
Mermaid's CLI (`npx -p @mermaid-js/mermaid-cli mmdc -i docs/architecture.mermaid -o docs/architecture.png`).

## Layout

```
src/assistant/cli.py           the `assistant` command
src/assistant/core/            settings, services, the model layer and every backend, memory, goals, tasks,
                               triggers, reports, the brief, notifications, remote access, LaunchAgents, learning,
                               decision models, the doctor, and the shared safety helpers
src/assistant/voice/           the assistant's routing and brain, personas, the voice server and window, the speech
                               engines
src/assistant/plugins/jobs/    the job applier
src/assistant/plugins/research/ research
macos/Qwen/                    the native Mac app (Swift): menu bar, window, audio, notifications, location
examples/notes-plugin/         an example capability, packaged and tested
tests/                         the suite, with stand-ins for every external service and imitation job sites
docs/                          the guides, the design notes, the plan, and the diagrams
```
