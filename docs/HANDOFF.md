# Checks on the Mac

Everything here was built and tested in a sandbox without a Mac, a GPU, NOCA, or the models: the Python core is
tested against stand-ins (fake llama-servers, a fake `noca`, scripted models), including every answer the app
decodes, checked against the app's own Models.swift. The Swift app first compiled on the owner's Mac in December
2026. These are the checks that need your Mac, in order.

Start with `qwenbot selftest`, with the app open. In a few minutes it loads both models, runs a command, a file,
and a long command in the workbench through NOCA Lite as the coder does, copies a file out as delivery does, and
checks what the app reads; where NOCA answers in a shape Qwen doesn't expect, it shows the answer. When anything
fails, paste its output (and `qwenbot doctor`'s) into the chat.

## 1. The installer

- [ ] If the old assistant was set up: the installer turns off its LaunchAgents (`~/Library/LaunchAgents/
      com.assistant.*.plist.off`), moves its app to `~/Applications/Qwen (old).app`, and reports the personas and
      the "Qwen wake up" model it brought over. Nothing else of the old project changes.

- [ ] `Install.command` runs to the end. If it stops, the last lines say which step; run it again after fixing it.
- [ ] Homebrew's install accepts the cached password (`NONINTERACTIVE=1` with `sudo -v` first).
- [ ] `brew install --cask multipass` and `tailscale` finish without asking again.
- [ ] NOCA's latest release has CLI archives and `install.sh` (`noca version` works afterwards). If the release has
      none yet, NOCA's docs say to build the CLI from source; tell me and I'll add that path.

## 2. The models and engines

- [ ] `qwenbot prepare` starts both cores on Splash (the Plugins tab and `qwenbot doctor` show the engine). If Splash
      fails, the log `~/qwen-home/data/logs/model-<role>.log` says why, and llama.cpp takes over.
- [ ] Splash reuses the Hugging Face cache that `qwenbot models download` filled, instead of downloading the models
      again (watch the disk during `qwenbot prepare`).
- [ ] Splash accepts `--max-memory 24G`, `--idle-release off`, `--max-context 32K` and `--language-only` (a rejected
      flag is dropped automatically and named in the doctor), and answers `/health` or `/v1/models` once ready.
- [ ] Through Splash, Qwen4 honours `"reasoning_effort": "none"` and Glimmer's tool calls come back as tool calls.
- [ ] Speed on your MacBook: Glimmer's tokens per second in Splash's log while it codes (55-102 on a Mac Studio
      M4 Max).

- [ ] `qwenbot models status` shows all three. The file names match the quants in `qwen.yaml`:
      `UD-Q4_K_M` (Qwen4, two files: weights and the n-gram table) and `INT4-Q4_K` (Glimmer, Meta's own GGUF, with
      its DFlash2 draft and vision projector).
- [ ] `~/qwen-home/data/logs/model-brain.log`: llama-server accepts `--load-mode mmap --lazy-mode on
      -ot per_layer_token_embd=CPU` (look for the table marked for lazy reading) and `--spec-type draft-mtp`. If it
      didn't, the core dropped them on its own; `qwenbot doctor` says which.
- [ ] Tool calls come back as tool calls (not text) from all three through llama-server's `--jinja` templates.
- [ ] Glimmer's template reads `chat_template_kwargs.reasoning_effort`; Cascade-3's reads `enable_thinking`.
- [ ] Memory: with the brain and orchestrator loaded, and then the orchestrator and coder, Activity Monitor's
      memory pressure stays green. `data/observed-memory.json` records what each really used; if any is far above
      its estimate, lower `models.budget_gb` or the coder's quant (`Q3_K_M`, 19.8 GB).

## 3. NOCA and the workbench

- [ ] `qwenbot noca setup` finishes every step. Things I couldn't confirm from NOCA's docs:
  - [ ] the name `noca vm create` prints is also the Multipass instance's name (delivery uses it);
  - [ ] `noca vm add local` names the target in its output (otherwise it's recorded as `local`);
  - [ ] `noca sandbox create ... --lite` makes a Lite sandbox, and `noca sandbox link` accepts the target;
  - [ ] `noca task send ... -o json` prints one JSON object whose `data` holds `status_code` and `body`;
  - [ ] the terminal controller's `/file/read` answers with the text in `output` or `content`.
- [ ] `multipass info <vm>` shows at least 4 CPUs, 4 GB, 40 GB, and no mounts from the Mac.
- [ ] `noca vm services status <vm>` says running after setup, after Stop and Start in the Devices tab, and
      after the Mac restarts and a project begins (NOCA's services don't come back with the VM by themselves).
- [ ] The workbench's user and home (`/home/ubuntu` expected; Qwen asks the VM and remembers it).

## 4. The app

- [x] `macos/Qwen/build.sh --install` compiles with the command line tools (December 2026, macOS 27 SDK), after
      two fixes: SwiftUI's `@State` is now a macro whose plugin only Xcode has, so the app uses no SwiftUI macros
      (a view keeps its state in an ObservableObject; `tests/test_swift_sources.py` checks), and Processes.swift
      was missing `import QwenKit`. The linker's "search path ... not found" warnings are harmless.
- [ ] The panel appears in the bottom-right corner, floats over other windows on every Space, drags, and snaps to
      the nearest corner; the chevron opens the tabs.
- [ ] The microphone prompt names Qwen; after allowing it, tapping the orb says "I'm listening." and listens.
- [ ] Qwen is heard through the speakers, with the microphone allowed or not (`qwenbot selftest` plays a sample
      without the app, then has the app speak; `~/qwen-home/data/logs/app.log` shows what the app's audio did).
- [ ] The orb: a living core with a structure orbiting for each capability (five, plus one per plugin); strands
      reach web search during a lookup, and orchestration and coding during a project; pointing at a structure
      names it; no corner brackets; still under Reduce Motion.
- [ ] Rules: "From now on, call me Ben" appears in the Rules tab, and the next reply follows it; deleting it there
      stops it.
- [ ] Closed, the panel is the orb alone; a click opens and closes it with the orb staying put; holding it, then
      dragging, moves it, and it settles in the nearest corner.
- [ ] "Qwen, what's the weather?" and "Qwen, what's the Eagles score?" get a quick "one sec" and live answers.
- [ ] "Hey Qwen" gets one greeting in Qwen's own words, never a loop; "never mind" ends it; "Qwen, take 5" quiets it,
      and its name wakes it early.
- [ ] Qwen is on the Desktop with the orb as its icon; double-clicking it starts Qwen, or brings the orb back.
- [ ] Spoken right: "Qwen", "what's up", "It's 44 degrees", "43 plus 50 is 93" (the text window keeps the digits).
- [ ] After an update, qwen.yaml lists the new settings (the installer's "Bringing qwen.yaml up to date" step
      says which), with your values kept; `qwenbot settings sync` does it on demand.
- [ ] "Qwen" is one syllable; `qwenbot selftest` shows it in speech-swift's dictionary, and how recognition hears
      it said; "Hey Qwen" from across the room is heard the first time, or after one repeat, which teaches it.
- [ ] Switching personas changes the voice and the manner at once; `qwenbot selftest` names a persona voice that
      speech-server doesn't have.
- [ ] "Qwen, shorter answers" and "Qwen, talk slower" take effect at once and show in the Rules tab, which resets
      them.
- [ ] `qwenbot selftest`'s speech recognition check scores 85% or more (if so, misheard words come from the
      microphone or the room, not the recognizer).
- [ ] `qwenbot selftest` shows the coding tools in the workbench and the web lookups answering.
- [ ] Talking over Qwen stops it (echo cancellation through the speakers; headphones if not).
- [ ] A notification with Approve and Decline appears when an approval goes unanswered for about 20 seconds.

## 5. Voice

- [ ] `qwenbot doctor` shows speech on the Neural Engine. The first `qwenbot prepare` downloads speech-swift's models.
- [ ] speech-server knows the `parakeet` transcription alias (`grep parakeet ~/qwen-home/data/logs/core.log`: if it
      says "doesn't know the parakeet alias", recognition uses `/transcribe`, which may run on the GPU).
- [ ] Smart Turn: short answers ("yes", "do it") get a reply noticeably sooner than before, and a pause mid-sentence
      ("make it... blue") doesn't cut you off.
- [ ] Voice ID: record 12 seconds in the Devices tab, then approve something aloud (it works); have someone else say
      yes (it refuses and sends them to the app). Adjust `voice.voice_id_threshold` if it's too strict or loose.
- [ ] Voice design: "Describe a voice" in the Personas tab, then Hear.

- [ ] `qwenbot wakeword train` finishes; "Qwen wake up" wakes it, and its own voice doesn't.
- [ ] Who Qwen answers: "Qwen, what's the time?" is answered; a reply within a few seconds needs no name; talking to
      someone else, the TV, and noises get nothing. If it misses "Qwen, ...", `grep "wasn't for Qwen"
      ~/qwen-home/data/logs/app-core.log` shows how recognition spelled the first word; add that spelling to
      `voice.name_sounds_like` in qwen.yaml.
- [ ] Recording a 10-second clip in the Personas tab, then Hear: the cloned voice plays. Compare how quickly
      replies start against the built-in voice (the core's log has "first words after N ms").
- [ ] Some built-in voice names come from memory (three were verified in the old project); Hear each in the picker.

## 6. A whole project

- [ ] "Make me a small command-line tool that converts temperatures, with tests." Qwen asks a question or two,
      starts it, designs and plans it, builds each milestone in the workbench (watch its desktop from the Devices
      tab), and tells you when it's done.
- [ ] Saying yes to copying it puts it in `~/Qwen Projects/<name>`, with its git history.
- [ ] Talking while it codes: the conversation stays quick, coding pauses, and resumes about two minutes after.
- [ ] Quitting and reopening the app mid-project: the project resumes at its last finished milestone.

## 7. Paired devices

- [ ] Devices tab, remote access on: `tailscale serve --bg <port>` starts (the exact syntax is a live check; the
      tab shows Tailscale's error if not). On the phone, `https://<mac>.<tailnet>.ts.net/remote`, pair with the
      code, hold to talk, approve something.
