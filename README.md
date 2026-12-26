# Qwen

A local voice agent that lives in a corner of your Mac. Talk to it; it designs, plans, and builds software in the
background, in an isolated workbench, and tells you how it went. Every model runs on the Mac.

- **Brain core**: Qwen4-35B-A3B. The conversation: it listens, answers in about a second, and starts projects.
- **Orchestration core**: Muse Glimmer 1.5. Designs each project, plans it in tested milestones, reviews every
  change, writes the code, and works NOCA's screens. (A separate coder can be set again; `qwenbot coders compare`
  measures which codes best on your own work.)
- **Fast engine**: Splash runs both models with speculative decoding, 2 to 3.5 times faster than llama.cpp on an
  M4 Max; llama.cpp takes over automatically where Splash can't run.
- **Speech on the Neural Engine**: speech-swift recognizes you and speaks with Kokoro on the Neural Engine, leaving
  the GPU to the models. Smart Turn hears when you've finished speaking, so replies start sooner and pauses don't
  cut you off.
- **Contained by NOCA**: the coder's every command and file change goes through an NVIDIA NOCA sandbox to a
  workbench VM. Your Mac is touched only with your approval (copying a finished project to it, or running a command
  on it).

## Install

Double-click **Install.command** (if macOS says it can't check it, right-click it and choose Open; or run
`bash Install.command` in Terminal). It installs everything, downloads the two model cores (about 60 GB), sets up
the workbench VM and NOCA's sandboxes, builds the Qwen app, trains the wake phrase, and opens Qwen.

It stops only for your password (Homebrew and Multipass need it) and for macOS's own permission prompts
(microphone, notifications). If the old assistant is installed, the installer turns its background services off
(its LaunchAgents are renamed `.off`, so it's reversible), moves its app aside as `Qwen (old).app`, and brings over
its personas, voice recordings, and the "Qwen wake up" model you trained, so you don't train it again. Expect an hour or more the first time, most of it downloading. If anything stops it,
fix what it says and run it again: finished steps are skipped and downloads resume.

Needs: a Mac with Apple silicon and macOS 15 or later (Splash needs an M3 or newer and macOS 26.4+); 64 GB of
memory (it works with less, slowly); about 90 GB free.

## Use

- **Start**: double-click Qwen on your Desktop (the installer puts it there).
- **Talk**: start with its name: "Hey Qwen", "Qwen, you there?", "Qwen, what's on today?", or end with it ("What's
  the weather, Qwen?"). After that, just talk: the conversation stays open, like a call, until you say "that's all", tap the orb, or say
  nothing to it for a minute and a half (`voice.conversation_mode`, `voice.session_quiet_seconds`). With your voice
  recorded (Devices tab, voice ID), someone else still needs the name. Take your time: a command can
  run two minutes, pauses mid-thought don't end it (`voice.patience` in qwen.yaml: quick, normal, or patient), and if
  you go on after Qwen has started thinking, it stops and hears you out, then answers all of it. It ignores
  everything else in the room: other people, the TV, noises. "Stop" or "wait" interrupts it, and it remembers only what you heard (with `voice.barge_in: listen` in qwen.yaml,
  anything you say to it over an answer does too, and "mm-hm" doesn't); "never mind" or "that's
  all" ends the conversation; "take five" (or "give me ten minutes") quiets it until the time's up or you call it. It
  speaks unprompted only about the work you gave it.
- **Live mode** (a trial): "Qwen, go live" hands the conversation to NVIDIA's VoiceChat, which listens while it
  talks and asks Qwen for anything it needs to know or do. "Goodbye" or a tap on the orb brings Qwen back. It uses its
  own voice, English only, and about 9 GB more memory while it runs (`qwenbot live on|off|status`).
- **Build something**: describe it ("make me a command-line tool that tracks my running times"). Qwen asks a
  question or two, then starts a project. You'll hear when milestones finish, when it needs a decision, and when
  it's done; then it offers to copy the project to `~/Qwen Projects`.
- **The orb**: a living core of circuit traces, with an orbiting structure for each of Qwen's capabilities (web
  search, orchestration, coding, your Mac, memory, and every plugin you add). While Qwen uses one, strands of light
  run from the core to it. It ripples with your voice, lights up while it thinks, swells as it speaks, and turns
  red-orange when something needs you; point at a structure to see its name. Click the orb to open or close the
  panel; hold or drag it to move it to another corner.
- **Looking things up**: ask for the weather, a score ("how are the Eagles doing?"), the news, or anything current;
  Qwen searches the web, reads pages (Obscura renders ones drawn by JavaScript), and answers from what it found.
- **The panel**: drag it to any corner; the chevron opens the tabs.
  - **Home**: approve or decline what's waiting, answer questions, follow projects and models.
  - **Chat**: type to Qwen here, and see everything you and Qwen said, as it's said, for this session only: the last
  200 messages, held in memory and gone when Qwen quits. Clear empties it.
  - **Personas**: each has its own character, voice, and speaking speed; switching changes all three. Under the list,
  Customize sets how each one talks, on sliders between two ways of talking (Polite to Bold, Formal to Informal,
  Brief to Thorough, Slower to Faster, and more), plus its accent and a female or male voice. With Grow on, Qwen
  keeps what you ask for ("shorter answers", "be funnier", "talk slower") and slowly picks up how you talk (swear
  casually and it loosens up; cut it off and it gets briefer), a notch at a time, listing each change and why, with
  Undo. With Grow off, what you ask for lasts for the conversation, unless you say "from now on". Names it says
  wrong go in `voice.pronounce` in qwen.yaml, as "Word=Respelling" or, exactly, as "Word=/phonemes/" (added to the
  voice's own dictionary when Qwen starts). If it misses "Hey Qwen", say it again straight away: it learns how
  recognition heard the name. `voice.sensitivity` (low, normal, high) sets how soft a voice it hears.
- **Rules**: how Qwen behaves from now on. Say "from now on, never use emoji" (or "always", "I prefer") and Qwen
    keeps the rule and follows it every time; rules for projects reach the orchestrator and coder too. Add or delete
    rules here, and see what Qwen remembers.
  - **Plugins**: Qwen's cores and services, and MCP servers you add (read-only tools work at once; any other tool
    only once you trust it).
  - **Devices**: View workspace opens Qwen's workspace window: the workbench's desktop, in the app, beside a live
    trail of each command Qwen runs, each file it writes, and each checkpoint (Watch Qwen work, on a project, opens it
    too). Also phones and PCs that talk to Qwen over Tailscale (pair them here), the machines it works on (the
    workbench VM, and this Mac with its approval setting), and voice ID: record 12 seconds, and a spoken "yes"
    approves something only in your voice (an extra check; the app's buttons still work).
  - **Personas**: who Qwen sounds like. Edit the personality and voice, or give a persona a voice to clone from a
    clip you upload or record, with a statement of who is speaking and why you may use their voice. Personas from
    the old assistant (`~/assistant-home`) come over with their recordings. "Describe a voice" designs a new one
    from a sentence (Qwen3-TTS VoiceDesign) and keeps it as the persona's voice.

In Terminal, the command is `qwenbot` (not `qwen`, which Alibaba's Qwen Code already uses): `qwenbot doctor`
checks everything is in place; `qwenbot selftest` (with the app open) uses each part once, end to end, and says
what to fix; `qwenbot say "..."` and `qwenbot project "title" "brief"` work without talking;
`qwenbot voice name` tunes how Qwen says its own name; `qwenbot wakeword
train` retrains the wake phrase if you change it in `~/qwen-home/config/qwen.yaml`.

## How it fits together

```
Qwen.app (corner panel, orb, tabs; microphone and speakers with echo cancellation)
  └─ qwenbot serve (the core, on 127.0.0.1)
       ├─ brain (Qwen4) ── tools: projects, approvals, personas, plugins, memory
       ├─ runner ─ orchestrator (Glimmer) ─ coder (Glimmer) ─ workspace ─ noca task send ─▶ NOCA sandbox ─▶ workbench VM
       ├─ gateway (127.0.0.1:47610) ─ scheduler ─ Splash (or llama.cpp) per core  ◀── NOCA's router (:8090)
       └─ speech-server (Parakeet, Kokoro, voiceprints on the Neural Engine), Smart Turn, Qwen3-TTS cloning,
          wake phrase, phone page (over Tailscale Serve)
```

On a 64 GB Mac both cores stay loaded together (about 45 GB), so nothing swaps: coding carries on while you talk.
See `docs/DESIGN.md`.

## For developers

```
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
cd tests && python -m unittest        # or: pytest
macos/Qwen/build.sh --test           # the app's own tests need the full Xcode
```

No test touches the network or the real home folder; NOCA, llama-server, and the models are stand-ins.
`docs/HANDOFF.md` lists what only a real Mac can confirm.

```
Install.command          the installer
src/qwenbot/models/        the cores: catalog, llama-server, scheduler, gateway, client
src/qwenbot/agents/        brain, orchestrator, coder, workspace, prompts, web search
src/qwenbot/work/          projects store, runner, approvals gate, announcements
src/qwenbot/noca/          the noca command, setup, targets (workbench VM, this Mac)
src/qwenbot/voice/         speech, voice, wake phrase, the audio stream (ported from the old project)
src/qwenbot/server/        the core's HTTP API, wiring, and the phone page
macos/Qwen/             the Mac app (SwiftUI) and its build script
```
