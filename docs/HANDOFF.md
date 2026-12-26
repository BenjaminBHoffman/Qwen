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

- [ ] Devices tab, View workspace: Qwen's workspace window opens with the workbench's desktop, connected without asking
      for a password. If it asks, `noca vm credentials <vm>` shows the password; paste what that command prints into
      the chat (with the password blanked out) so Qwen can read it next time. Watch keeps your mouse out; Use it lets
      you type in the VM.
- [ ] The first View workspace: macOS asks whether Qwen may find devices on your local network; Allow. If it says
      Qwen is kept off the local network, turn Qwen on in System Settings > Privacy & Security > Local Network (after
      a new build of the app, macOS may ask again).
- [ ] If it says NOCA still has the workbench at an old address: Multipass gave the VM a new one, and NOCA keeps the
      address it had when made. Note what `noca vm credentials <vm>` shows (the SSH and VNC passwords), then run
      `noca vm remove <vm>`, `noca vm add --kind multipass --name <vm> --instance <vm> --user ubuntu
      --password-stdin` (with the SSH password piped in), and `noca sandbox link qwen-work <vm>` (NOCA's documented
      commands). If the window then asks for a password, the VNC one you noted works.
- [ ] After restarting the Mac, and after Stop and Start in the Devices tab, View workspace still works (the core opens
      the tunnel again; its log is `~/qwen-home/data/logs/desktop-tunnel.log`).
- [ ] While a project builds, the window's trail shows each command, file, and checkpoint as it happens.
- [ ] The next project (or `qwenbot noca equip`) installs version 2 of the coding tools; `qwenbot selftest` then shows
      "Building and testing in the workbench" with Python, Node, Go, Rust, Java, and Docker.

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
- [ ] "Qwen" is one syllable, "kwen". If `qwenbot selftest`'s "Hearing its own name" isn't ok, run `qwenbot voice
      name` with the app open (it tries spellings in Qwen's voice and keeps the one heard as its name), quit and
      reopen Qwen, and run the self-test again. "Hey Qwen" from across the room is heard the first time, or after one
      repeat, which teaches it; `grep "wasn't for Qwen" ~/qwen-home/data/logs/app-core.log` shows how it was heard.
- [ ] Switching personas changes the voice and the manner at once; `qwenbot selftest` names a persona voice that
      speech-server doesn't have.
- [ ] "Qwen, shorter answers" and "Qwen, talk slower" take effect at once and show in the Rules tab, which resets
      them.
- [ ] Personas tab, Customize (under the persona list): the sliders appear in three groups (Manner, Thinking,
      Voice); dragging one and letting go saves it once (`~/qwen-home/personas/<name>.yaml`, under traits), and the
      next reply follows it. Center all sliders puts them back to the persona's own way.
- [ ] Grow on: "Qwen, talk faster" is a notch faster at once and appears under What Grow learned, with Undo and the
      day; Keep all moves the sliders there. Grow off: it lasts until "never mind" or two quiet minutes, and "Qwen,
      from now on talk faster" moves the slider itself.
- [ ] Hear plays the persona at its own pace and loudness; the Volume slider makes Qwen quieter or louder.
- [ ] Accent (American, British) and Female or Male pick among the built-in voices; Another accent, then Design the
      voice, makes one in about half a minute that the persona keeps.
- [ ] `qwenbot selftest` shows "The Customize sliders, on Qwen4" with fewer words at Brief than at Thorough.
- [ ] A long command with pauses in it ("Qwen, make me a tool that tracks my runs... and saves them... with weekly
      totals") is heard to the end and answered once, whole. Going on just after Qwen starts thinking stops it and
      it hears you out. If it still cuts in, set `voice.patience: patient` in qwen.yaml; if it's slow to answer
      short things, `quick`.
- [ ] "Qwen, ..." shows "hearing" within about two seconds of starting to speak, with your words; "What's the
      weather, Qwen?" is answered; after Qwen asks a question, you have time to answer without its name.
- [ ] Chat tab: each turn and answer appears as it happens, your words while you speak; typing in its box at the
      bottom (the Home tab has none now) sends to Qwen and shows at once; Clear empties it; after quitting and
      reopening Qwen it's empty.
- [ ] Opening the panel at each corner, on each screen, keeps the whole panel and the orb on the screen, on a short
      screen too; unplugging or rearranging a display moves it back into a corner.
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

## 8. The conversation (decisions 45 to 52)

First, with the defaults (decision 52 put the trials behind switches):

- [ ] `qwenbot settings sync` says `voice.barge_in` and `voice.listening_sounds` went back to their safer defaults
      (only if qwen.yaml still had pause and true).
- [ ] "Hey Qwen" is greeted once; "what's the weather?" is answered whole, once.
- [ ] Short answers start about as soon as before the update (the core's log: "first words after N ms"). If they're
      still slow, paste the lines around a slow turn from `~/qwen-home/data/logs/core.log`.
- [ ] After cutting it off with "stop", "what were you saying?" gets a recap of only what you heard.
- [ ] With voice ID recorded (Devices tab), half a minute after an answer, a question without the name is answered;
      someone else, or the TV, isn't. If your own voice is missed, lower `voice.owner_voice_match` (0.4) a little; if
      others get in, raise it.
- [ ] Memory: three minutes after a project finishes, Activity Monitor shows about 21 GB freed (`qwenbot models
      status`: the orchestrator unloaded); during a project's long test command it stays loaded.

Then the trials, one at a time, quitting and reopening Qwen after each change to qwen.yaml:

- [ ] `voice.barge_in: listen`: talking over an answer ("actually, make it shorter") stops it once you finish, and is
      answered; "mm-hm" doesn't. The core's log says what each talk-over came to ("Talk-over while Qwen spoke: ...").
      If any says follow_up while you said nothing, its own voice got through: go back to words and tell me.
- [ ] `voice.barge_in: pause`, with headphones: it holds within about a fifth of a second (app.log: "audio: held") and
      goes on from where it stopped for "mm-hm" ("audio: going on"). Through the speakers, only if listen was clean.
- [ ] `voice.eager_recognition: true`: short answers start sooner, never later; a long command with pauses is still
      heard to the end.
- [ ] `voice.listening_sounds: true`: in a long, thinking-aloud request, an occasional soft "uh-huh" that sounds like
      the persona and doesn't cut you off.
- [ ] The first clause said on its own (on by default) doesn't sound chopped; if it does, `voice.first_clause: false`.

## 9. Talking to Qwen (decisions 53 to 56)

- [ ] `macos/Qwen/build.sh --install` compiles (new: QwenKit/PlaybackQueue.swift, the source node in Audio.swift),
      and `build.sh --test` passes PlaybackQueueTests. If the app plays nothing, `defaults write local.qwen.agent
      continuousPlayback -bool NO` and reopen Qwen goes back to a clip per sentence; tell me what app.log says.
- [ ] Ask something that needs a lookup through the speakers: Qwen says "Just a moment, looking it up." and doesn't
      stop itself. The core's log has no "Talk-over while Qwen spoke: stop." you didn't say.
- [ ] Conversation mode: "Qwen, what's the weather?", then a minute later "and tomorrow?" without the name is
      answered; a tap on the orb (or "that's all") ends it, and after a minute and a half of saying nothing it ends
      by itself (the orb stops showing listening).
- [ ] Unplug or switch the speakers mid-sentence: app.log says "the devices changed" and "Qwen's voice goes on where
      it was", and you hear the rest of the sentence. Holding and stopping no longer click.
- [ ] `qwenbot doctor` shows Live mode ready (if not: `brew upgrade speech`). Then "Qwen, go live": once it has said
      so, VoiceChat answers in its own voice (the first time, it downloads about 9 GB). Ask it something current
      ("what's the weather?"): it should say it's checking, then answer from Qwen. "Goodbye" or a tap on the orb
      brings Qwen back. `~/qwen-home/data/logs/live.log` has VoiceChat's own output; if it never asks Qwen, compare
      `~/qwen-home/config/live-mcp.json` with speech-swift's `Examples/VoiceChatMCP/apple-reminders.json` and tell me
      how its top level differs.

## 10. Pace, clean speech, and the orb (decisions 57 to 59)

- [ ] `build.sh --install` compiles (new: QwenKit/OrbLook.swift, Qwen/OrbLookViews.swift) and `build.sh --test`
      passes OrbLookTests.
- [ ] Ask for something with a few sentences ("tell me about tomorrow's weather and what to wear"): an even pace, no
      long gaps between or inside sentences. If one still drags, the core's log has "Qwen's voice paused N ms"
      with how fast the voice is; send me those lines. `voice.steady_pace: false` goes back to one sentence at a
      time.
- [ ] Ask it to "take five": it says its words, never a tag. Nothing it says reads out markup, links, or symbols.
- [ ] Personas > Edit > Orb: each color, slider, and switch changes the preview at once; Save orb changes the orb in
      the corner (Size changes the closed orb's size); another persona keeps its own look; "Qwen's own look" resets
      it. If the system color picker opens behind the panel, the swatches and Own still work.

## 11. The end-to-end orchestration test (decision 60)

- [ ] With the Qwen app open and nothing else being built: `qwenbot e2e`. It gives Qwen the wordfreq project and
      prints each status change while it waits (20 to 60 minutes), then the 36 checks, and where the report is
      (`~/qwen-home/data/logs/e2e/latest.md`). If anything failed, paste that report into the chat.
- [ ] As pytest instead (a test per check): `~/qwen-home/venv/bin/pip install pytest`, then
      `QWEN_E2E=1 ~/qwen-home/venv/bin/python -m pytest ~/qwen-home/app/tests/e2e -v`.
- [ ] To grade again without building again: `qwenbot e2e --project ID` (the id is in the report), or a folder:
      `qwenbot e2e --grade "~/Qwen Projects/word-frequency-cli-e2e-test"`.
- [ ] The open panel shows what you said, as heard, beside the orb, and Qwen's replies only in the Chat tab.

## 12. Echo cancellation and staying warm (decision 62)

- [ ] After the update, open Qwen and run `grep -E "echo cancellation|couldn't start" ~/qwen-home/data/logs/app.log
      | tail -5`. Wanted: "speakers ready (...); microphone on, echo cancellation on" and "stream: connecting (...,
      echo cancellation on)", with no "couldn't start" after it. If it still says off, send me those lines and the
      "echo cancellation formats" line.
- [ ] With it on: Qwen no longer stops or starts its answers over by itself, and saying "Qwen, stop" over it works.
- [ ] Ask something, wait 20 minutes, ask again: the second answer starts in about a second, not 13 to 21.
