# Qwen: a local agent that lives on the Mac (pivot spec, version 2.0, December 20, 2026)

This spec turns the existing assistant (built from `assistant-spec.md`, version 5) into **Qwen**: a Muse-style
personal agent that runs entirely on the owner's Mac, lives in a native Mac app instead of a browser tab, converses
naturally with the model that has the tools and the memory, plans and completes complex tasks in the background, and
sleeps when it isn't needed. It builds on the existing repository; it does not start over. Requirement IDs (`Q-…`)
are referenced from code and tests, as the original `FR-`/`NFR-` IDs are.

Version 2.0 removes PersonaPlex from the design (section 4 says why).

## 0. Summary

- **One agent, named Qwen**, with swappable personalities and voices. "Qwen wake up" wakes it; it sleeps on its own.
- **One coherent speaker.** The brain itself converses: streaming speech recognition, Qwen4 with its tools and
  memory, and streaming speech in the persona's voice. It can be interrupted, it remembers what was said, and it
  looks things up mid-conversation in the same voice.
- **Conversation comes first.** Anything that takes more than a few seconds is queued ("I'll do that once we're
  done"); quick lookups (texts, the calendar, the weather, a web search) happen in the conversation.
- **Background work after the conversation**: a persistent, resumable task queue with plans, steps, and optional
  schedules, all created just by describing them aloud.
- **Its own browser** for research and errands, driven by a local model, behind the gatekeeper.
- **Approves on its own**: the gatekeeper asks the owner only under their own rules, or when objective confidence
  checks fail; purchases stay off, and unanswered approvals wait in a queue instead of being dropped.
- **Knows where it is**: the Mac's location, for the weather and anything "near me", rounded when it leaves the Mac.
- **A native Mac app** shows whether Qwen is asleep, awake, or working; what it's working on; its personas and
  voices; and its capabilities (plug-ins such as Gmail), which can be added and set up from the app.
- **Updates are spoken first** (on the Mac, and on the phone when its window is open); if the owner doesn't answer,
  they become a pop-up notification on the Mac (and a push to the phone).
- **Local first**: Qwen4-35B-A3B and Muse Glimmer 1.5 on the Mac; cloud models only where the owner turns them on.

## 1. What stays, what changes, what's new

**Stays (built and tested; reuse as is or with small changes):** the core (settings, services, the model layer with
local-only routing and per-step models, memory, automatic and approved learning, goals, tasks, the watcher, the
brief, notifications, the action log, artifacts, the doctor, LaunchAgents, idle model sleep); the gatekeeper and
approvals; the shared browser agent engine (`core/webagent.py`); speech (Parakeet, Kokoro, wake words); personas
(their role and style now shape the brain; their voice is the speech engine's); research (SearXNG); mail and calendar;
messages; images; errands; the job applier (an optional capability); remote access over Tailscale for the iPhone and
PC; the test suite and its stand-ins.

**Removed:** PersonaPlex and everything built for it: the live-conversation bridge and handoff (`voice/duplex.py`),
the engine host (`voice/duplex_host.py`), the WebSocket layer's duplex endpoint, the Converse mode and its worklets
(`duplex-worklet.js`), the `com.assistant.duplex` LaunchAgent, the `voice.duplex*` and `voice.handoff` settings, the
persona voice builder for PersonaPlex, their tests, and the setup guide's PersonaPlex section. `voice/wsproto.py`
stays if the app's audio stream uses WebSockets (Q-APP6).

**Changes:**
- The assistant's name becomes **Qwen** (`name: Qwen` in `assistant.yaml`, and a `qwen` persona as the default).
- On the Mac, the **native app replaces the browser window**; the web window stays for the iPhone and PC.
- **The conversation becomes streaming** end to end (Q-CONV1), replacing one-recording-at-a-time requests.
- **Errands drive the browser with a local model** by default (Claude's browser tool becomes an optional fallback).
- **The task runner becomes a persistent queue** with plans, steps, checkpoints, priorities, and schedules.
- **The gatekeeper approves on its own**, by rule and confidence (Q-SAFE1).
- **Background announcements escalate**: spoken first, then a notification if unanswered.
- **The lifecycle is managed**: models and services start on wake and stop on sleep, by rule.

**New:** the lifecycle supervisor and its state machine; the "Qwen wake up" listener; the streaming conversation
engine; the planner and scheduler; the announcer with escalation; the native Mac app; a local browser driver; a
capability catalog with setup flows; a persona and voice editor with voice cloning; location; a weather capability.

## 2. The experience

- **Waking.** The owner says "Qwen wake up" (or clicks Wake in the menu bar). Within about two seconds from a doze,
  or up to about thirty from a full sleep, Qwen says it's listening, in its persona's voice.
- **Talking.** Once awake, everything said is for Qwen; the name isn't needed again. Qwen starts answering about a
  second after the owner stops, speaks in short sentences as they're written, and stops the moment the owner talks
  over it. "What did Sam text me?" or "what's the weather?" is answered in the same voice, from the real data, and a
  follow-up ("what time was that again?") works, because Qwen remembers the conversation.
- **Asking for work.** "Research the three best standing desks under $600 and email me a summary" becomes a task.
  During a conversation Qwen confirms and queues it ("I'll start on that once we're done"); "do it now" starts it.
- **Scheduling.** "Every Monday at 9, check my job applications and tell me what changed" becomes a recurring task;
  "remind me tomorrow at 3 to call the bank" a one-off.
- **Background work.** When the conversation ends, Qwen works through the queue: it plans each task, takes the
  steps, and records progress, asking only where the gatekeeper requires.
- **Updates.** When a task finishes, fails, or needs approval, Qwen says so aloud on the Mac (and on the phone, if
  its window is open). If the owner doesn't answer within a short window, a pop-up notification appears on the
  Mac's screen (and a push goes to the phone), with buttons where they make sense (Open, Approve, Decline).
- **Sleeping.** With no conversation for two minutes and no background task running, Qwen dozes; after longer, it
  sleeps fully. A scheduled task wakes it, quietly, to work.
- **The Mac app.** A menu-bar icon shows Asleep, Dozing, Listening, Talking, Working (with a count), or Needs
  approval. Its window shows what Qwen is working on, the queue and schedule, personas and voices, capabilities, what
  Qwen has learned, and settings.

## 3. Requirements

### Lifecycle (Q-LIFE)
- **Q-LIFE1** States: `asleep` (only the app and the wake listener run), `dozing` (no computation; model weights
  left in the system's file cache), `awake` (conversation ready: speech recognition, speech synthesis, and the fast
  model loaded), `working` (background tasks running, with the models they need).
- **Q-LIFE2** Transitions: the wake phrase, the app's Wake button, or a paired device → `awake`; two minutes with no
  interaction and no running task → `dozing`; thirty more minutes (configurable) → `asleep`; a due scheduled task →
  `working`; the queue empties → `dozing` once two idle minutes have passed.
- **Q-LIFE3** Every transition is logged, shown in the app, and reversible by the owner at any time.
- **Q-LIFE4** While tasks run, Qwen holds a power assertion so the Mac doesn't sleep mid-task; heavy work waits for
  the Mac to be on power unless the owner allows battery use.

### Waking (Q-WAKE)
- **Q-WAKE1** The phrase "Qwen wake up" wakes Qwen from `dozing` or `asleep`, from a custom openWakeWord model
  trained on the phrase (a training script and the trained model ship in the repository).
- **Q-WAKE2** The listener runs inside the Mac app's process tree, so macOS attributes microphone access to the app
  (verify: Q-RISK3). It pauses while Qwen speaks, so Qwen can't wake itself.
- **Q-WAKE3** False wakes are measured (a test set of similar phrases: "when", "queen", "Gwen") and the threshold is
  a setting.

### Conversation (Q-CONV)
- **Q-CONV1** The brain converses directly, streaming end to end: speech recognition on the owner's audio as it
  arrives (Parakeet, streaming where the engine supports it), end-of-turn detection (voice activity plus a short,
  adaptive silence), Qwen4 streaming its reply with tool calls, and speech synthesis that starts on the first
  sentence. Target: speech starts within about one second of the owner finishing, for answers that need no tool.
- **Q-CONV2** Lookups are tool calls inside the same turn (texts, calendar, mail, memory, the weather, a web search
  answered from snippets), within a budget (default five seconds). A wait over about a second is covered by a short
  spoken filler ("Let me check"). Anything over budget is queued.
- **Q-CONV3** A request for work during a conversation is confirmed and queued, not started, unless the owner says
  to start now.
- **Q-CONV4** Qwen speaks in the active persona's voice: a built-in voice, or one cloned from the persona's
  recording by a voice-cloning speech engine (Q-RISK7).
- **Q-CONV5** The conversation never waits on background work: background tasks pause their model calls while the
  owner is talking, and resume after.
- **Q-CONV6** Interruptions: the app listens while Qwen speaks (with echo cancellation, Q-APP4); when the owner
  starts talking, Qwen stops within about 200 milliseconds and listens.
- **Q-CONV7** The conversation is remembered: the brain keeps the recent turns, including tool results, so
  follow-ups work; what lasts beyond the conversation is memory and learning, as now.
- **Q-CONV8** A weather capability answers from a weather service for the Mac's location (Open-Meteo or similar, no
  account), within the lookup budget.
- **Q-CONV9** Facts come only from tools and memory: the brain's rules forbid answering questions of fact (the
  weather, the calendar, messages, prices) from its own knowledge.

### Location (Q-LOC)
- **Q-LOC1** Qwen always knows the Mac's location: the app reads it with Core Location (with the owner's permission)
  and keeps the core up to date, for the weather, "near me" requests, and local times.
- **Q-LOC2** Location is personal data: local code uses it freely, but it leaves the Mac only as much as a request
  needs (coordinates rounded to about a kilometer for the weather service; a city or neighborhood for a web search),
  and never goes to a cloud model unless the owner's own request needs it.

### Tasks and scheduling (Q-TASK, Q-SCHED)
- **Q-TASK1** A task has a goal (the owner's words), a plan (steps, made by the planner model), a status, a priority,
  a history of steps with results, and the approvals it needed. Tasks are stored persistently (SQLite in the home
  folder) and resume after a crash, sleep, or restart from their last completed step.
- **Q-TASK2** Steps use the existing capabilities' actions, the browser agent, research, and the model; every
  outbound step goes through the gatekeeper.
- **Q-TASK3** "What are you working on", the app, and the brief show running, queued, scheduled, waiting, and
  recently finished tasks, with progress.
- **Q-TASK4** Tasks can be cancelled, paused, or reprioritized by voice or in the app.
- **Q-SCHED1** One-off and recurring schedules are parsed from speech ("every weekday at 8", "the first of each
  month") into a stored rule, confirmed aloud with the next run's date, and shown in the app.
- **Q-SCHED2** A due task wakes Qwen into `working`, quietly. Missed runs (the Mac was off or asleep) are accepted:
  each runs once at the next wake, and Qwen says it ran late. No wake-ups are scheduled.

### Announcements (Q-NOTE)
- **Q-NOTE1** Task finished, failed, needs approval, or a scheduled reminder: Qwen speaks it on the Mac and on any
  connected device whose window is open.
- **Q-NOTE2** During a conversation, updates wait for a pause and are mentioned briefly.
- **Q-NOTE3** After speaking, Qwen listens for an acknowledgment for a short window (default twenty seconds). With
  no answer, it posts a macOS notification (and a phone push, through ntfy or Web Push), with actions where they
  apply: Open, Approve, Decline.
- **Q-NOTE4** Quiet hours and the Mac's Focus mode skip the speaking and go straight to a notification.

### The Mac app (Q-APP)
- **Q-APP1** A native SwiftUI app (macOS 14 or later, Apple Silicon), with a menu-bar item and a main window,
  registered as a login item.
- **Q-APP2** The menu-bar icon shows the state (Q-LIFE1), a working count, and a needs-approval mark; its menu has
  Wake, Sleep, Talk, the current task, and Open Qwen.
- **Q-APP3** The window has: **Now** (state, the live conversation transcript, and controls); **Tasks** (running,
  queued, scheduled, waiting, finished, with progress, cancel, and approve or decline); **Personas** (Q-PERS);
  **Capabilities** (Q-PLUG); **Memory** (what Qwen remembers and learned, with forget); **Settings** (wake phrase and
  threshold, idle timers, announcement timing and quiet hours, models, and the gate's rules and threshold).
- **Q-APP4** The app captures and plays audio itself, with Apple's voice processing (echo cancellation and noise
  suppression), and streams it to and from the core; this replaces the browser's audio path on the Mac.
- **Q-APP5** The app supervises the core's processes: it starts and stops the voice server and the local models as
  the lifecycle requires (replacing always-on LaunchAgents for those), and restarts any that crash.
- **Q-APP6** The app talks to the core only over a local channel (a Unix socket in the home folder, or 127.0.0.1 with
  a token), using the existing API where it exists; audio streams over the same channel. The core stays usable
  without the app (Terminal, the web window).

### Personas and voices (Q-PERS)
- **Q-PERS1** Create, edit, duplicate, and switch personas in the app: name, personality (the brain's role), reply
  style, and voice. Switching applies at the next sentence.
- **Q-PERS2** A voice is a built-in voice, a recording imported from a file, or one recorded in the app (about ten
  seconds of guided reading), always with a rights statement; a preview plays a sample.
- **Q-PERS3** The default persona is `qwen`; the existing `jarvis` and `ultron` stay as examples.

### Capabilities (Q-PLUG)
- **Q-PLUG1** The app lists capabilities (built-in and installed): mail and calendar, messages, research, errands,
  images, the weather, the job applier, and any installed plug-in, each with on and off, status, and a setup sheet.
- **Q-PLUG2** Setup sheets do the setup: for Gmail, the address and the app password, stored straight into the
  Keychain; for Messages, the Full Disk Access guidance; for images, the mflux install check; and so on. The doctor's
  checks show inline.
- **Q-PLUG3** Optional later: MCP (Model Context Protocol) servers as capabilities, so existing connectors can be
  added, with every tool call through the gatekeeper.

### The browser (Q-WEB)
- **Q-WEB1** The browser agent runs on the shared engine with a local model, through OpenAI-style tool calling
  against llama.cpp: the same actions, placeholders, host rules, approvals, and refusals as now.
- **Q-WEB2** Claude's browser tool remains an option per task or as a fallback, off by default.
- **Q-WEB3** An evaluation set of web tasks (on imitation sites, as the tests do now) measures each model before it's
  made the default.
- **Q-WEB4** Reading and acting are different: reading pages (no forms, no sign-ins, no submissions) never asks, even
  across many sites; acting (submitting, sending, signing in, buying) goes through the gatekeeper.

### Models (Q-MOD)
- **Q-MOD1** Routing by job: Qwen4-35B-A3B (fast) for the conversation, lookups, and short answers; Muse Glimmer 1.5
  (dense 30B, open weights, released December 18, 2026) for planning, the browser, and long tasks once its engine
  support is stable on the Mac; either can stand in for the other.
- **Q-MOD2** Only the models a state needs are loaded (Q-LIFE1); the memory budget below holds.
- **Q-MOD3** Glimmer is evaluated with the existing comparison tooling before it's made the default for any job.

### Safety and privacy (Q-SAFE, Q-PRIV)
- **Q-SAFE1** Everything outbound goes through the gatekeeper, which **approves on its own** unless the owner made a
  rule to be asked, or Qwen isn't confident enough. Rules are the owner's, by kind, person, or site ("always check
  with me before texting anyone but Mom"), set by voice or in the app.
- **Q-SAFE1a** Confidence comes from checks the model can't talk its way past, plus its own score. Qwen asks when any
  of these holds: the person or site isn't matched exactly (not in contacts, an ambiguous name); it's the first
  contact with that person or site; the action came from Qwen's own plan rather than the owner's words; the target
  or content came from untrusted text (a web page, an email, a message), the main defense against those sources
  steering it; or the model's own confidence is under the threshold (a setting).
- **Q-SAFE1b** Some limits stay whatever the confidence: purchases are denied unless the owner changes
  `gate.deny`; blocked sites are refused; daily limits apply. Emails to the owner's own address are always approved.
- **Q-SAFE1c** Everything approved on its own is announced and logged; messages approved on its own wait ten seconds
  first ("Sending to Sam in ten seconds; say stop to cancel"), and "stop" cancels them.
- **Q-SAFE2** Web pages, emails, and messages are untrusted data, never instructions, in every prompt.
- **Q-SAFE3** When Qwen does ask in the background, the approval appears in the app and in notifications with
  Approve and Decline, and waits fifteen minutes. With no answer, the task isn't dropped: it moves to a waiting queue
  (persisted, shown in the Tasks tab and in "what's waiting") until the owner decides. Approving it later resumes the
  task from its checkpoint, redoing only the step that needed approval; a browser step is reopened and refilled, with
  a check that nothing is submitted twice. Declining ends that step, and the task either continues without it or
  stops, as its plan says.
- **Q-PRIV1** Nothing listens on anything but the local machine, except the existing Tailscale-only remote access.
- **Q-PRIV2** Personal values never reach a model; placeholders as now. Secrets stay in the Keychain.

## 4. Why not PersonaPlex

Versions 1 and 1.1 used PersonaPlex, a full-duplex speech-to-speech model, as the conversation, with the brain
taking the floor for actions. It was removed on December 20, 2026, with the owner, because it can't take in what the
agent knows or does. It never transcribes the owner, so the brain needed a second recognizer anyway; it can't call
tools, so every lookup meant pausing it while a second voice answered; it doesn't hear those answers, so follow-ups
failed; it can start answering questions of fact on its own, sometimes wrongly; and it competed with the brain for the
GPU, which delayed the live conversation on the owner's Mac. A streaming pipeline with the brain in it gives one
voice, one memory, and tools in every turn. What's given up is overlapping speech and backchannels ("mm-hm"), and
replies that start in about a quarter of a second rather than about one. Revisit if a local two-way speech model that
can also call tools becomes available.

## 5. Architecture

```
Qwen.app (SwiftUI, login item)
  menu bar + window ── local API ──┐
  audio in/out (voice processing)  │   streaming audio both ways
  wake listener (child process)    │
  supervises ▼                     ▼
core (Python, this repository)  ── state, events, tasks, personas, capabilities
  lifecycle supervisor ─ starts/stops: llama-server (Qwen4), Glimmer server, speech engines
  conversation: streaming recognition (Parakeet) ─ end of turn ─ brain (Qwen4, tools, memory) ─ streaming speech
  task queue (SQLite) ─ planner (Glimmer/Qwen4) ─ executor ─ capabilities, browser agent, research
  scheduler ─ announcer (speak → wait → notify) ─ gatekeeper + approvals ─ memory + learning
web window (iPhone, PC over Tailscale) ── the same core API
```

**Memory budget (64 GB):** Qwen4-35B-A3B about 20 GB; Glimmer 1.5 INT4 about 16 to 18 GB plus its context cache;
Parakeet and the speech engine about 2 to 4 GB (more for a voice-cloning engine); mflux (when making an image) 12 GB
or more; Chromium about 1 GB per errand. Not everything at once: `awake` loads speech and Qwen4; `working` loads the
planner model and, when needed, mflux.

## 6. Known limits (not achievable locally, or not yet)

- WhatsApp and Instagram have no personal-account APIs; Muse's integrations with them can't be copied.
- Muse's one-time payment cards come from a Stripe partnership; purchases stay off.
- Muse works while the owner's devices are off; Qwen works only while the Mac is awake (Q-LIFE4, Q-SCHED2).
- On the iPhone, Safari web apps can't speak in the background; spoken updates there need the window open, and
  otherwise arrive as push notifications. A native iPhone app is out of scope for now.
- The conversation takes turns: it can be interrupted, but it doesn't speak over the owner or backchannel.

## 7. Risks and things to verify on the Mac

- **Q-RISK1 Latency**: about one second from the end of the owner's turn to speech, with Qwen4 and streaming speech,
  while background work is paused; measure it with the app's readout, and tune end-of-turn detection.
- **Q-RISK2 Glimmer maturity**: support in llama.cpp and MLX was pending at release; the model card pointed to a
  temporary guide. Check its license, its tool-calling format, and its speed on the M4 Max before relying on it.
- **Q-RISK3 Microphone permission**: confirm that a listener started by the app is covered by the app's microphone
  permission (macOS attributes child processes to the app that launched them).
- **Q-RISK4 Wake-word accuracy** for "Qwen wake up" on the owner's voice and room.
- **Q-RISK5 Local browser reliability** on real sites; keep step limits, and measure (Q-WEB3).
- **Q-RISK6 Cold starts**: measure doze-to-awake and asleep-to-awake times.
- **Q-RISK7 Voice cloning**: choose a voice-cloning speech engine that runs on MLX fast enough to stream, and verify
  it; Kokoro's built-in voices are the fallback.
- **Q-RISK8 Naming**: "Qwen" is Alibaba's model brand; fine for a private agent, but rename before publishing.
- **Q-RISK9 Auto-approval**: measure how often each confidence check fires on real tasks, so the defaults ask
  rarely without missing what matters.
- **Q-RISK10 Streaming recognition**: check whether the installed Parakeet engine can transcribe as audio arrives;
  if not, recognize each turn as it ends, or evaluate a streaming recognizer.

## 8. Phases

The phases, their order, and their acceptance criteria are in `docs/BUILD_PLAN.md`, under "Pivot: Qwen".
