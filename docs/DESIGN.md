# Design

Qwen is built from the old "Qwen" assistant (the uploaded project): its voice pipeline, wake-word trainer, pairing,
MCP client, power assertion, and search adapter are ported nearly unchanged; everything about models, work,
containment, and the app is new. Ported modules keep their original comments, including the old requirement IDs
(`Q-CONV1` and so on), for traceability to the old project's specs.

## Decisions

1. **A lean build on the old project.** Kept: streaming speech (Parakeet, Kokoro, Qwen3-TTS cloning through
   mlx-audio), the audio WebSocket and its turn detection and barge-in, the wake-word trainer, device pairing,
   MCP, the power assertion, SearXNG search, and the Mac app's audio engine and process supervision. Dropped: the
   job applier, mail, texts, calendar, errands, images, weather, LaTeX, the review page, and every cloud model path
   (OpenAI, Claude, Codex). The plugin interface (MCP) is how capabilities come back.

2. **No Pydantic.** Settings and personas are dataclasses checked by plain code (settings.py, personas.py), so the
   tests are the authority everywhere, including sandboxes without packages. The settings file is written from a
   commented template; notes added by hand aren't kept (the file says so).

3. **One llama-server per core** (models/catalog.py, models/server.py), on ports 47620 to 47622, 127.0.0.1 only, with
   `--jinja` for each GGUF's own chat template. Optional flag groups (Qwen4's n-gram table on the SSD, its
   multi-token prediction) are dropped automatically if a llama.cpp build rejects them, and the doctor names what
   was dropped, so a renamed flag costs speed or memory rather than the whole core. Reasoning effort goes per
   request: `reasoning_effort` for Qwen4 (off for conversation) and Glimmer (high), `enable_thinking` for Cascade-3.
   Files are downloaded by `hf download` into `~/qwen-home/models/<role>` and found by quant name, first shard first.

4. **Memory: a budget and three rules** (models/scheduler.py). Since decision 19, only the brain and Glimmer
   load, and they fit together, so these rules bite only if a separate coder is set. Estimates (24, 18.5, and 26.5 GB) against a 46 GB
   budget on a 64 GB Mac, raised by what's measured, never lowered. While you're talking, the brain is loaded and
   nothing evicts it; background work uses what's left (the orchestrator fits, the coder doesn't, so coding waits).
   When Qwen dozes, the brain unloads after 30 idle seconds and the orchestrator and coder fit together. When you
   wake it, the brain takes priority: idle models unload first, then background requests are preempted (cancelled
   upstream, answered 503 `qwen_preempted`) and retried by their callers. At critical memory pressure, background
   loads may only swap; the conversation unloads everything idle and loads if the budget allows. Found by tests and
   fixed: a model chosen for unloading could be leased before it stopped (it's now marked unloading under the lock).

5. **One gateway for every model call** (models/gateway.py), on 127.0.0.1:47610, OpenAI-compatible. A request names
   a role (or `noca/planning`, `noca/general`), and the gateway holds a lease for exactly as long as it runs,
   loading the model first. It fills in each role's template options and sampling when the request doesn't. It
   refuses requests with an `Origin` header or a non-JSON body, so a web page can't drive it. Found by tests and
   fixed: http.client drops an HTTP/1.0 response's socket from the connection, so cutting off a preempted stream
   needed the socket captured right after the request is sent.

6. **NOCA: Lite for the coder, the router for NOCA's own tasks** (noca/). NOCA's managed configuration sends every
   non-planner role to one model alias, so its autonomous agent can't use Cascade-3 for terminal work without a
   custom agent image. Lite mode is NOCA's documented path for an outside agent choosing each action: Qwen's coder
   sends every command and file operation with `noca task send`, and the sandbox validates, sends, and records it.
   The router still points at the gateway (`noca/planning` to the orchestrator, `noca/general` to the brain, both
   multimodal), ready for NOCA's own computer-use tasks. Two Lite sandboxes: one linked to the workbench VM, one to
   this Mac. Output is read defensively (the last top-level JSON object; found by tests: an inner object was taken
   at first), and a missing Lite session is started and the request retried.

7. **The workbench by default, the Mac with approval** (work/gate.py). Projects are built in a Multipass VM that
   `noca vm create` makes (given at least 4 CPUs, 4 GB, 40 GB, never less than NOCA gave it; NOCA's services are started
   again whenever the VM restarts, before each project, and before each approved Mac command). Two things touch the Mac,
   and both ask first, showing the exact path or command: copying a finished project out (`deliver`), and running a
   command in a delivered project's folder (`mac`). `noca.mac_approval: each_time` (the default) asks every time; a yes
   is used once. `once_per_project` asks once per kind per project. Decisions come only from the app's buttons, a paired
   device, or the brain's approve/decline tools, which its rules restrict to what you said.

8. **Orchestration in checkpointed milestones** (agents/orchestrator.py, work/store.py). Design, then a plan of
   milestones, each with a shell command that exits 0 only when it works, then building. The orchestrator runs
   each acceptance command itself and reviews the diff; a milestone whose command failed is never accepted,
   whatever the models say. Accepted milestones are committed to git in the project: that's the checkpoint, so a
   crash redoes at most one milestone. After three failed attempts it asks you: keep trying, skip it, or stop.
   At the end it runs every check again, summarises aloud, and offers delivery.

9. **The coder's loop** (agents/coder.py, agents/workspace.py). Tools: run, read, write, exact-edit, list, search,
   done. Ordinary commands run synchronously (up to 9.5 minutes); longer ones run asynchronously and are polled
   (found by tests: at first every command would have gone asynchronous with a five-second wait). File tools can't
   leave the project folder. Older tool output is shortened as the conversation grows; three answers without tools
   end the attempt.

10. **The brain** (agents/brain.py). Streams its reply sentence by sentence; tools for projects, approvals, Mac
    commands, personas, memory, and devices; asks at most two questions before starting a vague project, and
    refuses a brief too thin to build from. Its context carries the time, the projects, and what's waiting, as data.
    If the model is cold, it says "One moment, I'm waking up" first.

11. **Voice** (voice/, ported). The wake phrase is a setting ("Qwen wake up"); training generates the phrase and near
    misses from macOS's voices (`qwenbot wakeword train`), so renaming Qwen is one command. A persona's voice clip
    needs a statement of who is speaking and why you may use the voice, is stored chmod 600, and is cloned with
    Qwen3-TTS; the built-in Kokoro voice speaks until the clone has loaded.

12. **The app holds no logic** (macos/Qwen). A floating, borderless panel on every Space, snapping to the nearest
    corner when dropped; the orb (an original design: a glowing sphere whose size, colour, rings, and ripples follow
    the conversation's state and the voice level, static under Reduce Motion); tabs for Home, Plugins, Devices, and
    Personas. Everything comes from the core's API and the audio stream. It builds with `swift build`, so the
    command line tools are enough; its tests need Xcode.

13. **The installer** (Install.command). One file, idempotent (a marker per finished step), logged to
    `~/qwen-home/data/logs/install.log`. It asks for your password once and keeps it fresh, pins the NOCA release it
    finds, and resumes interrupted downloads. What only you can do: the password, and macOS's permission prompts.

14. **Paired devices** (devices.py, server/api.py). Remote access is off until you turn it on in the Devices tab,
    which runs `tailscale serve` (never Funnel). The phone's page needs a device key from a one-time pairing code;
    requests must arrive on the tailnet name, pass `remote.allowed_logins`, and carry the key.

15. **Plugins are MCP servers** (plugins/). Read-only tools (by their `readOnlyHint`) are offered to the brain at
    once; any other tool only after you trust it in the Plugins tab, since the brain can't ask a server what a tool
    will change. Results reach the brain as data, at most 8,000 characters.

16. **Delivery** (noca/targets.py). The project is packed in the VM (`multipass exec ... tar`, leaving dependency
    folders behind, keeping git history), copied out with `multipass transfer`, and unpacked into a new folder under
    `~/Qwen Projects`, never over an existing one.

17. **The name is Qwen; the plumbing avoids collisions.** The assistant, the app, the persona, and the wake phrase
    ("Qwen wake up", which macOS's voices are asked to say as "kwen wake up", since some spell "Qwen" out) are
    Qwen. The command is `qwenbot` and the Python package `qwenbot`, because Alibaba's Qwen Code installs a `qwen`
    command. The home folder is `~/qwen-home`. Ports are 47600 (the core), 47610 (the gateway), 47620 to 47622 (the
    cores), and 47630 (SearXNG), away from the old assistant's 8765, 8080, and 8081, and from common dev servers.
    The app's bundle ID is `local.qwen.agent`, not the old app's `local.qwen.app`, so it starts with fresh settings.

18. **Taking over from the old assistant** (Install.command, `qwenbot import-old`). Both can't run at once on one
    Mac: two brains, one microphone, and two apps called Qwen. The installer turns the old LaunchAgents
    (`com.assistant.*`) off by renaming them `.off`, quits the old app, and moves it aside as `Qwen (old).app`
    instead of deleting it. It brings over the old personas (with recordings that have a rights statement), the
    trained `qwen_wake_up` model, and your own wake-phrase recordings. The old project's own folder and
    `~/assistant-home` are left as they are.

19. **Glimmer writes the code; Cascade-3 is optional** (research, December 24). Among open models under 40B,
    Glimmer 1.5 leads agentic coding (Terminal-Bench 4.1 34.9 against Qwen4's 21.2; DeepSWE 74.1 against 63.0;
    Cascade-3's own card: 55.4), writes about a third of Qwen4's tokens per task, resists prompt injection better
    (attack success 1.3% against 6.5%), and declines more often instead of guessing. With the brain (24 GB) and
    Glimmer (21 GB) both resident inside the 46 GB budget, nothing swaps and coding continues while you talk.
    "coder" requests go to Glimmer unless ``models.coder`` names a separate model (catalog.role_of).

20. **Splash first, llama.cpp as fallback** (models/server.py's EngineServer). Splash (Inco AI, Apache 2.0) runs
    Qwen4 and Glimmer with DFlash2 speculative decoding and per-model Metal kernels: on a Mac Studio M4 Max, Glimmer
    1.5 ran at 55-102 tok/s against 28.6 on llama.cpp, Qwen4 at 204-324. It needs an M3 or newer and macOS 26.4+,
    runs only the model families it packages (both of ours), and takes the whole GPU working set unless capped, so
    each core gets ``--max-memory`` from its estimate and ``--idle-release off`` (the scheduler decides residency).
    If Splash isn't installed or a core won't start on it, llama.cpp serves that core for the rest of the run, and
    the doctor and the Plugins tab say which engine each core is on. Both engines read the same download in the
    Hugging Face cache. Requests are shaped per engine (gateway.prepare): Splash takes ``reasoning_effort`` ("none"
    switches reasoning off) and the Hub model name; llama.cpp takes ``chat_template_kwargs`` and the role.

21. **Comparing coders on your own work** (work/compare.py; ``qwenbot coders compare``). One brief, built once per
    coder (Glimmer, Qwen4, or a separate coder), each in its own workbench folder, with Glimmer designing and
    reviewing every run; the report lists status, milestones, attempts, tokens, and minutes. Every project now
    records its coder, tokens, and start and finish times.

22. **Smart Turn decides when you've finished** (voice/turn.py, voice/stream.py). Smart Turn v3.2 (Pipecat, BSD-2;
    the audio-in ONNX export, 11 MB, about 20-40 ms on the CPU, 93% accurate) is asked once a pause reaches 260 ms
    after at least 400 ms of speech: finished means the reply starts now, instead of after 550-1000 ms of silence;
    not finished means up to two seconds more before the turn ends anyway. Without the model it falls back to the
    silence rule.

23. **Speech on the Neural Engine** (voice/neural.py). speech-swift's ``speech-server`` (Apache 2.0, ``brew install
    speech``) runs as the core's child on 127.0.0.1:47640: recognition through ``/v1/audio/transcriptions`` with the
    ``parakeet`` alias (Parakeet TDT on the Neural Engine), falling back to ``/transcribe`` if the alias is unknown;
    Kokoro through ``/speak`` (Core ML on the Neural Engine); voiceprints through ``/embed-speaker``. This leaves the
    GPU to the two language models. Every engine falls back to the in-process GPU engines when the server is missing
    or fails. Cloned persona voices stay on the GPU (Qwen3-TTS through mlx-audio), since the server's cloning isn't
    documented.

24. **Voice ID for spoken approvals** (voice/voiceid.py). Enrolment: one 12-second recording, cut into 3-second
    windows, averaged into a voiceprint (chmod 600). A spoken "yes" approves only if the turn's voiceprint is within
    ``voice.voice_id_threshold`` (cosine, 0.55 by default) of yours; otherwise the brain is told to send you to the
    app. Typed requests, the app's buttons, and paired devices aren't affected. A voiceprint measures how alike
    voices sound, not who is speaking, and a recording can pass: it's an extra check, never the only one.

25. **Designed voices** (voice/tts.py's VoiceDesigner, personas.design_voice). "Describe a voice" runs Qwen3-TTS
    VoiceDesign (1.7B, 8-bit, loaded only while designing) on a fixed passage and keeps the result as the persona's
    clip, marked as a synthetic voice, so the cloning voice keeps it consistent sentence to sentence.

26. **Rules the owner sets** (rules.py, the Rules tab). "From now on...", "always", "never", "I prefer": the brain saves
    the rule with add_rule, in the owner's words, says what it covers, and confirms; when a correction sounds lasting,
    it asks first. A rule covers the conversation, projects, or everything, and lives in `config/rules.json`. Every
    turn, the brain's system prompt lists the conversation's rules as the owner's instructions, after its own rules
    and outside the `<data>` it treats as information; the orchestrator and the coder get the project rules in the
    design, plan, code, and review prompts, and the spoken summary gets the conversation's. Rules never change what
    needs approval (the gate doesn't read them). Facts ("remember that...") stay data, in `config/memory.md`; the
    Rules tab lists both, and adds and deletes them.

27. **The look, and speaking without the microphone** (Theme.swift, OrbView.swift, Audio.swift). A dark HUD lit in
    amber: thin lines, corner brackets, monospaced labels. The orb is an original design: a turning sphere of about
    900 light fragments gathered in patches, a white-hot swirling core, and rings, ticks, a scanner, and brackets
    around it, always moving, brighter and faster while it thinks or speaks. Found live (December 2026): the app
    readied its audio only once the microphone was allowed, so without that permission every sentence was dropped
    unheard. The speakers are now set up at launch, and the microphone, with echo cancellation, joins when allowed
    (`defaults write local.qwen.agent echoCancellation -bool NO` turns echo cancellation off). The app logs its audio
    and stream to `data/logs/app.log`, and `qwenbot selftest` checks the voice from the words to the speakers.

28. **Who Qwen answers** (voice/address.py, voice/stream.py). Found live (December 2026): while awake, Qwen answered
    every turn it heard, including other people, the TV, and noises, and each answer kept it awake. Now the app
    streams the microphone whenever it runs (the wake listener already held the microphone, so nothing new is
    recorded), and the core recognises each turn on this Mac, then keeps it only if a sentence starts with Qwen's
    name ("Qwen, ...", "Hey Qwen, ...", as recognition spells it: `voice.name_sounds_like`, plus the active
    persona's name), or the conversation is open: for `voice.follow_up_seconds` after Qwen last spoke, asked
    something, or was woken. Those turns, without the name, reach the brain marked as such, and it answers `<silent>`
    when they aren't meant for it; a silent turn is neither said nor remembered. Everything else is dropped unseen:
    never shown, sent to a model, or logged beyond its first word (for tuning the name's spellings). Talking over Qwen
    stops it only for its name or a short "stop", "wait", or "never mind", and its own voice heard back is ignored.
    Qwen speaks unprompted only for the work it was given: milestones, questions, approvals, and finished projects.
    `voice.needs_name: false` brings back answering everything while awake.

29. **Looking things up, and the tools to build** (agents/lookup.py, noca/targets.py). Found live: asked for the
    weather or a game's score, the brain said it had no real-time data, because it had no tools for the web. It now
    has weather (Open-Meteo, keyless), sports_scores (ESPN's public scoreboards), web_search (the local SearXNG, top
    pages read), and read_page, and says "Let me look that up." while it does; the coder has search_web and
    read_page for documentation. Only public addresses are read, redirects included, so no page or result can
    steer Qwen at this Mac, the local network, or Tailscale. The workbench gets a toolchain once (Ubuntu's packages:
    git, build tools, Python, Node, Go, Rust, Java, Docker, gh, ripgrep, jq, sqlite3), from the installer or before
    the next project; `qwenbot noca equip` reruns it. Deploying stays on the Mac and behind approval: run_on_mac in
    the delivered folder, with gh on the Mac for GitHub.

30. **Obscura, for pages drawn by JavaScript** (agents/lookup.py, December 2026). Obscura is an Apache-2.0 headless
    browser engine in Rust that runs page scripts in V8, with an Apple-silicon build and a one-shot
    `obscura fetch URL --dump markdown`; it refuses private addresses by default. Qwen uses it only as a fallback:
    a page whose plain HTML has almost no text is rendered with it. It doesn't replace anything Chrome-like here
    (Qwen never drove Chrome; NOCA's own browser in the VM is for screen tasks), and its stealth mode, which defeats
    sites' bot detection, stays off. The installer fetches the latest release into ~/.local/bin; without it, pages
    are still read plainly.

31. **Memory: files, not Hindsight** (memory_review.py, December 2026). Hindsight (MIT, by Vectorize) keeps memory in
    PostgreSQL with pgvector, bundles embedding and reranking models (an image of several GB), wants about 2 GB of
    RAM, and calls an LLM on every retain. For one owner, whose memory fits in the brain's prompt whole every turn,
    that buys retrieval Qwen doesn't need and costs model time its conversations need. Muse, Meta's agent, does this
    with Markdown files (MEMORY.md: facts, preferences, commitments) that it consolidates from its logs; Qwen does
    the same: rules.json and memory.md, shown in the Rules tab, the brain saving lasting facts as they come up, and
    a daily review while it dozes that notes what the day's turns showed ("(noticed)"). Hindsight is the step to
    take if the memory outgrows the prompt.

32. **The orb shows Qwen's capabilities, and what it's using** (activity.py, OrbView.swift). A living core (a sphere
    of circuit traces with sparks, rings turning around a white-hot nucleus, a beam while it thinks), a mantle and a
    ring of data around it, and an orbiting structure for each capability: web search, orchestration, coding, the
    Mac, memory, and one per enabled plugin, so a plugin the owner adds gets its own. Strands with light running
    along them join the core to each capability in use. The core marks use where the work happens (the lookups, the
    orchestrator's calls, each coding attempt, Mac commands, memory, plugin tools), each lingering three seconds,
    and lists the capabilities in the summary the app reads every second. Found live (December 2026): the orb's
    SwiftUI gestures (a hold-and-drag paired exclusively with a tap) never delivered the click, and its HUD drew
    corner brackets; the mouse is now AppKit's (OrbHitView: accepts the first click while the panel isn't key, never
    drags the window by itself, round hit area), and the brackets are gone.

33. **A conversation that feels human** (voice/phrases.py, voice/address.py, voice/stream.py, agents/brain.py).
    Found live (December 2026): "Hey Qwen" set off "I'm listening." again and again. The wake listener's
    microphone has no echo cancellation, so it heard Qwen's greeting, took it for the wake phrase just after its
    guard ran out, and asked for another. While the app's stream is up (it hears the same words, through echo
    cancellation), the listener now only wakes Qwen and never speaks. "Hey Qwen" and "Qwen, you there?" reach the
    brain, which greets back in its own words; while it's still loading, a quick varied line answers instead (with
    the owner's first name now and then, from qwen.yaml's `owner` or the Mac account). The brain is told to talk like
    a quick-witted friend, with no stock assistant lines. "Never mind", "forget it", "that's all" end the
    conversation (the name is needed again); "stop", "wait" only stop the sentence; other wordings reach the brain's
    end_conversation tool. "Take five" and its kin reach take_a_break: announcements wait, the models may unload, and
    only the name wakes Qwen. The <silent> rule now lives only in the marker on the turns it's for, and a <silent>
    tag is never spoken. In a turn that read the web, the tools that change Qwen's own state (ending, breaks, rules)
    are refused, since a page could have asked for them. Recognition: half a second of audio before each turn
    (was 0.3 s), recognition's spellings of the name become "Qwen" before the brain sees them, and the self-test
    runs a known sentence in Qwen's voice through the recognizer, to tell a recognizer's mistakes from a
    microphone's or a room's.

34. **A Desktop launcher with the orb as its icon** (Icon.swift, build.sh, Install.command). The app draws its own
    icon: one still frame of the living orb, by the same painter, on a dark macOS-shaped plate (`Qwen --render-icon
    PATH`); build.sh makes AppIcon.icns from it with sips and iconutil before signing. The installer links the app
    onto the Desktop; opening it while Qwen runs brings the orb back. Finder shows every icon as a still image, so the
    launcher can't move; the orb comes alive once Qwen is open.

35. **What the voice is given, and which voice** (voice/pronounce.py, voice/neural.py, server/core.py). Found live
    (December 2026), the text window right and the voice wrong: speech-swift's English Kokoro front-end has no
    number rules (every number came out as "ex"), splits contractions its dictionary lacks ("what-s up"), and
    guessed at "Qwen". Each sentence is now normalized just before speech, and only the spoken copy: numbers,
    money, percentages, temperatures, times, dates, ordinals, years, scores, and arithmetic in words (spaced, since
    the dictionary has "forty" and "four" but not "forty-four"); units, symbols, and abbreviations spoken; links as
    "a link"; contractions as a same-sounding dictionary word or the full words; and pronunciations, Qwen's own
    ("Kwen") and the owner's (`voice.pronounce`). Personas kept one voice because the core used speech-server's
    `/speak`, which ignored the voice; it now uses the documented `/v1/audio/speech`, with the persona's voice and
    speed (`/speak` remains for servers without it), a voice the server lacks falls back to the default and is named
    in the self-test, and switching personas clears the last few exchanges, which would otherwise carry the old
    persona's manner on. The persona's character now leads the brain's prompt, with the general way of talking
    after it, deferring to it. Also: searches for live things ask for the last day's pages first, and a persona's
    voice preview no longer lends its voice to a sentence spoken at the same moment.

36. **Learning how the owner likes to be talked to** (style.py, until decision 39 made these four dials four of a
    persona's sliders, and Grow the learning). Four dials, from -2 to +2 around the persona's own way: length,
    formality, humor, and pace. The owner moves them in any words (adjust_style); the daily review moves
    one a step when the day clearly showed it, and sees where the owner cut Qwen short; the brain reads them every
    turn, the pace sets the voice's speed, and the Rules tab shows and resets them. The brain also mirrors the
    owner's own words for things. Behind it (research, December 2026): lexical alignment with the user improves
    satisfaction; a compact per-user steering state learned from feedback was preferred to none; and adaptation is
    accepted best as gradual learning the user can see and undo.

37. **Hearing "Hey Qwen" the first time, and saying "Qwen" right** (voice/lexicon.py, voice/address.py,
    voice/stream.py, Audio.swift). Found live (December 2026): "Hey Qwen" often took several tries, and the voice
    said "Q-wen". Saying: speech-swift's English Kokoro looks a word up in its dictionary first and only then asks a
    neural guesser, which reads spelling the English way, so every respelling stayed a guess; its server loads the
    dictionary from its model cache as it starts, so the core adds Qwen's name there (kwˈɛn, one syllable) before
    starting it, along with the owner's "Word=/phonemes/" pronunciations, touching only English pronunciation
    dictionaries and only those entries. Hearing: a turn starts at a lower bar (2.2 times the room's noise, from 3,
    and a lower floor; `voice.sensitivity` low, normal, or high), voice processing's gain control lifts a quiet or
    distant voice (`defaults write local.qwen.agent micBoost -bool NO` turns it off), more of recognition's
    spellings of the name count, a turn that wasn't for Qwen logs its first two words (where a misheard name shows),
    and a repeat teaches: "hey owen, what's the weather" left unanswered, then "hey qwen, what's the weather" within
    20 seconds, and "owen" joins `voice.name_sounds_like`, unless it's an ordinary word. The self-test says the name
    in Qwen's voice, has it recognized, and shows how it was spelled and whether that counts.

    Found live afterwards (December 2026): the dictionaries were on the owner's Mac but held no "qwen" after Qwen
    started (the edit didn't stay), and the voice said "Ken-wen", which recognition heard as "Kenwen": its guesser
    read the respelling "Kwen" as two syllables. The spoken spelling is now "Quen" ("qu" is how English spells /kw/),
    which doesn't need the dictionary; `qwenbot voice name` says a few spellings in Qwen's voice, hears each back
    through the recognizer, and keeps the first heard as its name in voice.pronounce; and an entry of the owner's for a
    word now replaces Qwen's own (Qwen's used to run first and change "Qwen" before the owner's could find it). The
    self-test's dictionary line is a note; the line that matters is the name heard back.

38. **qwen.yaml keeps up with each version** (settings.py `sync`, personas.py `sync`). Found live (December 2026):
    `voice.sensitivity` was nowhere in the owner's qwen.yaml, because the file was written only when a setting
    changed, so settings added by an update never appeared in it (they still took their defaults). The installer
    now runs `qwenbot settings sync`, and the core does the same as it starts: settings the file lacks are added
    with their defaults, settings this version no longer has are dropped, every value in the file is kept, and the
    old file stays as qwen.yaml.bak; a file that isn't valid YAML is left alone. Persona files get the same (a new
    voice.speed, for one). A test checks that the file written lists every setting there is.

39. **Personas you tune, and Grow** (traits.py, grow.py, personas.py, PersonasView.swift's Customize). Under the
    persona list, Customize shows one persona's sliders, each between two ways of talking, in quarter notches, with the
    middle as the persona's own way: Polite to Bold, Formal to Informal, Reserved to Warm, Serious to Playful, Calm to
    Lively, Goes along to Pushes back, Clean to Salty (its own swearing), Waits to be asked to Takes initiative,
    Down-to-earth to Imaginative, Plain to Technical, Brief to Thorough, and for the voice, Slower to Faster and
    Quieter to Louder. Accent and female or male aren't spectra: Kokoro's built-in voices come in fixed sets named
    for both (af_, am_, bf_, bm_), so they choose a voice, and any other accent is designed with Qwen3-TTS
    VoiceDesign from a description the core writes, colored by the persona's warmth and energy. The sliders away from
    the middle reach the brain a line each (only those, so a persona left alone costs no prompt), after its character
    and before the owner's rules, which outrank them; a rule against swearing removes the swearing line, and a line
    after them says none of it changes honesty or approvals. The pace multiplies the persona's speed (about 9% a
    notch; built-in voices only, since cloning takes no speed) and the volume is a gain on each sentence, -12 to +6 dB,
    never clipping. Grow, a toggle per persona, learns three ways. Asked: "talk faster" moves a notch at once and is
    kept; with Grow off it lasts until the conversation ends ("never mind", end_conversation, a break, dozing, or ten
    quiet minutes); "from now on" moves the slider itself either way. Noticed: cues in how the owner talks only build
    evidence, which halves every three days, and a setting moves a notch when the evidence is strong and spans two
    conversations (three for swearing), at most once a day per setting and twice a day in all, and never more than
    two notches from where the owner put it (one for the pace; none for imagination and volume, which only move when
    asked). The cues: swearing for emphasis loosens formality and, slowly, its own swearing, while swearing at Qwen or
    at something broken is frustration and makes it briefer and calmer; slang, emoji, and lowercase typing, or formal
    phrases; laughing after a reply, or "not funny"; "tell me more"; "get to the point"; "just answer", or "any
    ideas?"; plain or technical words; "what?" just after a spoken reply; how fast the owner speaks; and cutting Qwen
    off. A cue in a turn where the owner also asked for that change isn't counted twice. Reviewed: the daily review
    may move up to two settings a notch, under the same caps. Every change is listed with its reason in plain words
    ("A notch toward Informal: you swear now and then"), with Undo (not learned again for 30 days), Keep (the changes
    become the sliders' own settings), and Reset; moving a slider by hand clears what was learned for it, and the
    Rules tab lists the same changes. Grow keeps only scores, counts, and reasons, never what was said, in
    `data/grow/`, and moves a damaged file aside rather than stop the core. Why (research, December 2026, after decision
    36's): aligning with the user's style improves satisfaction; a compact per-user steering state learned from
    feedback was preferred to none; adaptation is accepted best as gradual learning the user can see and undo; and
    people value adjusting a voice's speed, tone, and volume. Communication accommodation theory adds that converging
    on someone's way of talking reads as rapport while overshooting reads as mimicry, hence slow, capped learning.
    `qwenbot selftest` asks Qwen4 one question at Brief and at Thorough, since only the real model shows the words
    work. What decision 36's dials learned carries over once (config/style.json becomes style.json.migrated). Found by
    tests: saving a persona from the app, and adding a clip, reset its voice speed to 1.0; and appcontract read a
    comment after a Swift property as part of its type, so the optional RulesInfo.style was checked as required.

40. **Listening to longer commands** (voice/stream.py, voice/address.py, voice/speech.py). Found live (December 2026):
    Qwen went to thinking mid-sentence and missed the rest of a command, and after a longer command went straight back
    to idle. One cause did both: Smart Turn was asked 260 ms into any pause, and a complete-sounding first clause ended
    the turn; while Qwen thought, the owner's voice had to be twice as loud to be heard (the bar for Qwen's own voice,
    though nothing was playing); and what was heard was taken for talking over Qwen, so without the name it was
    dropped. Now: a pause must be longer before the turn ends (`voice.patience`: "normal" waits 700 ms after a short
    answer, rising with what was said to 1.6 s; "patient" more; "quick" is how it was), and Smart Turn is asked later
    in a long turn (up to 700 ms into the pause) and must be 75% sure to end one longer than 2.5 s, with three seconds
    after its "not finished"; a turn may run `voice.longest_turn_seconds` (two minutes, was 30 s); the louder bar
    applies only while Qwen's voice plays. And a turn that ended too soon is continued: speech while Qwen still
    thinks about the owner's turn, before it has said a word, stops the answer at once, and what's added joins the
    turn, which is answered whole; within four seconds of the turn's end while Qwen has begun to answer, the same,
    unless the words are its own voice heard back (now also five words or more nearly all from what it just said).
    "Never mind" drops the whole of it, "hold on" waits up to 15 s for the rest, and a sound that isn't words lets the
    turn go on as it was. A superseded fragment leaves nothing in the brain's memory, journal, or Grow. After Qwen asks
    a question, the conversation stays open twice as long. Hearing "Qwen, ...": the built-in spellings of the name now
    always count (qwen.yaml's list used to replace them, so spellings added later never reached an install), up to
    three openers come before it ("okay so um", "excuse me", "hey there"), and the name as an aside (", Qwen," or
    ", Qwen?" at the end) reaches the brain as a turn it may stay silent for; "normal" sensitivity hears a softer
    voice (2.0 times the room's noise, from 2.2). Recognition on the Neural Engine is whole-turn, so it had no words
    while the owner spoke and the orb couldn't show it had heard its name: the turn so far is now glanced at in the
    background at 1.5 s and each time it doubles, quietly (a failed glance changes nothing and never moves recognition
    to the GPU), so "hearing" and the words show while the owner speaks.

41. **The Chat tab** (chat.py, ChatView.swift). What the owner and Qwen said, as it's said: the owner's words while
    they speak, each turn that was for Qwen, Qwen's answer sentence by sentence, and its updates. For the session only:
    the core holds the last 200 messages in memory and never writes them anywhere, so they're gone when Qwen quits,
    and Clear empties them at once. A follow-up the brain finds wasn't for Qwen never appears (decision 28), since the
    owner's words are added only once Qwen answers; a turn continued after it ended (decision 40) is one message. The
    summary carries the transcript's version, so the app fetches it only when it changed, and at once while the tab
    is open. The daily review's journal (decision 31) is separate and unchanged: it keeps turns on disk for 30 days.
    Typing to Qwen moved here from the Home tab, in a box pinned under the transcript; a typed request goes through
    the stream when it's up, else through `/api/say`, which now goes through the core's turn too (it used to call
    the brain directly, so such a turn, and the phone page's, never reached the transcript).

42. **The panel stays on its screen** (QwenApp.swift, Corner.swift). Found live (December 2026): opening the panel at
    a bottom corner sometimes left the orb below the screen. The hosting view passed SwiftUI's sizes to the window, so
    the content and the frame the controller set raced, and the window could grow past the bottom edge. Now only the
    controller sizes the window (`sizingOptions = []`); the panel's frame is fitted to the screen it's on (shorter on
    a short screen) and kept wholly inside it (`Corner.frame`); and it's placed again whenever the displays or the
    Dock change.

43. **Qwen's workspace window** (noca/desktop.py, work/trail.py, WorkspaceWindow.swift). Found live (December 2026):
    View opened the browser on a page that couldn't load. The "View desktop" link that `noca vm create` prints is
    `http://127.0.0.1:<port>/vnc.html`, served by a localhost noVNC tunnel it starts detached (NOCA's CLI README), and
    nothing starts that tunnel again: after a Mac restart, a Stop and Start of the workbench, or the helper exiting,
    the saved link pointed at nothing. Now the core runs `noca vm tunnel VM --local-port 47650` (`noca.desktop_port`)
    itself, as its own child: started when the desktop is asked for, again whenever it stops answering, and stopped
    with the core or the workbench; a stopped workbench is booted first (Colima and NOCA's services aren't needed to
    watch, so a cold start stays within the app's wait). The VM's VNC password is read from `noca vm credentials`
    (JSON or its table; kept in memory only) and given to noVNC in the link's fragment, which never leaves the page,
    so the view connects by itself; the link goes only to the Mac app. The desktop is shown in the app rather than a
    browser, as Muse shows its agent's browser: a resizable window with the desktop in a web view that keeps nothing
    on disk, watching only by default (a stray click can't disturb the work; Use it lets the mouse and keyboard
    through), beside a live trail of what Qwen does: each command with whether it worked and the end of its output,
    each file written, each checkpoint, and the project's announcements. The trail is there because the coder's
    commands run through NOCA's terminal service, which draws nothing on the desktop; like the chat, it's held in
    memory for the session only. Open in browser remains, without the password. Found while building it: the core
    called the runner's `current` property as a function, so every doze raised; the daily review never ran, and
    falling asleep never unloaded the voices or forgot the conversation. Found live afterwards: the tunnel was given
    only noca's own setting (DOCKER_HOST) as its whole environment, so it stopped at once with "$HOME is not
    defined"; it now gets the whole environment with noca's setting on top, as every command does (util/procs.py).
    Found live next: "connect: no route to host" to the workbench's address. Since macOS 15, a program an app starts
    may connect to the local network only once the app is allowed under Privacy & Security > Local Network, and macOS
    asks only when the app itself connects through the Network framework; the core and the tunnel are Qwen.app's
    children, and Qwen.app had never asked, so the tunnel was refused without a question (it worked at setup, from
    Terminal). It's not NOCA's doing, and removing NOCA wouldn't help: anything Qwen starts that reaches the VM's
    address, multipass exec included, is held to the same rule. Now the app declares NSLocalNetworkUsageDescription,
    asks the core to boot the workbench and say where it is, and connects there itself first (LocalNetwork.swift), so
    macOS asks once and the tunnel gets through; a refusal says where to allow Qwen. The same error from a VM that
    Multipass has moved (NOCA keeps the address it had when made) is told apart by comparing the two.

44. **The workbench's coding tools, version 2** (noca/targets.py, Install.command, selftest.py). Ubuntu 24.04's packages
    left Node at 18, past its end of life, and Rust at 1.75, too old for many current crates. Node.js (the newest LTS)
    and Go (the newest stable release) now come from nodejs.org and go.dev, each checked against its published SHA-256
    before it's unpacked; Rust from rustup (stable, with rustfmt and clippy) for the user the coder runs as, linked onto
    everyone's PATH; uv and ruff for Python; Docker Compose and Buildx; Maven; a browser's system libraries for
    end-to-end tests (Playwright fetches its browser per project); and tree, fd, tmux, and file. After an install
    NOCA's services start again, so the terminal the coder works in is in the docker group it was just added to (a
    running process keeps the groups it began with, so Docker needed sudo until the VM restarted). The marker is
    toolchain-2, so every workbench is equipped again, before its next project or at the next install. `qwenbot
    selftest` builds and tests a small project in Python, Node, Go, Rust, and Java in the workbench, as the coder
    would, and uses Docker without sudo. Found live: the tools were there, yet Docker failed for the coder, and
    `qwenbot noca equip` said "already there" and did nothing. Every equip now also checks, as root in the VM, that
    Docker runs, that the coder is in its group, and that none of NOCA's services (ports 8000 to 8002) began before
    the coder joined it; if one did, it starts them again. The self-test shows Docker's own words when it fails.

45. **Talking over Qwen holds its voice, then the words decide** (voice/stream.py, StreamMessages.swift, Audio.swift).
    Found in review (December 2026): speech over Qwen's voice was judged only once the turn had ended and been
    recognized whole, and only the name or a stop counted, so Qwen talked on through "no, the other one". Now the
    app's hello lists the features it handles (`pause`, `cue`), and the core sends only those. When the owner talks
    over Qwen (the louder bar, for 120 ms), the core holds its voice at once (`pause`) and their words decide: Qwen's
    own voice heard back, a listener's word ("mm-hm", "yeah, right", "oh nice": `Addressing.is_backchannel`), a voice
    that isn't the owner's (decision 47), or talk over an announcement outside a conversation lets it go on
    (`resume`; what's left plays later by the time it was held); "stop" stops it; anything else said in the
    conversation interrupts, as a follow-up the brain may stay silent for. "Yes" just after a question is an answer,
    not a listener's word. Two seconds of talk-over stops Qwen without waiting for the end (`BARGE_COMMIT_MS`). Every
    talk-over ends in a resume or a stop; a hold nothing decides is released after 15 s, by the core and by the app on
    its own. Found while building it: the app's `schedule` started the player for every new sentence, which would
    have undone a hold, so a held player now stays held. While Qwen only thinks, nothing plays, and decision 40
    decides as before. `voice.barge_in: words` (or an older app) keeps the old rule. Why: people stop mid-word to
    listen, and most speech over a speaker is a listener's acknowledgment, which mustn't stop it.

46. **Remembering only what was heard** (voice/stream.py, agents/brain.py, agents/prompts.py). Before: a reply made in
    full was remembered in full however little of it was heard (it's made long before it's said), and one cut off
    while being made left no answer in the brain's memory at all. Now the stream keeps each sentence it sends with
    its turn; when an answer is cut off (talked over, the Stop button, "never mind") it tells the core which
    sentences the app had reported played, read before the stop (which makes the app report the cut ones too), and
    the one it was partway through. The brain keeps that in place of the spoken answer, with a note ("[The owner cut
    in here.]"), whether the turn was kept already or is still being made; tool calls and results stay as they were.
    The prompt says what the note means, and never to write one. A turn replaced by a fuller one (decision 40) is
    still forgotten whole.

47. **Your own voice keeps the conversation open** (voice/stream.py, voice/voiceid.py, server/core.py). Decision 28 kept
    a conversation open for `voice.follow_up_seconds` (8 s) after Qwen spoke, for anyone, so most turns needed the
    name. With a voiceprint (decision 24's enrolment), the owner's own voice now keeps it open for
    `voice.conversation_seconds` (120 s) after the last exchange, while Qwen is awake: such a turn reaches the brain
    as a follow-up (it may stay silent) unless the voiceprint says it's someone else (cosine below
    `voice.owner_voice_match`, 0.4: looser than approvals' 0.55, since a wrong guess here costs a reply, not an
    approval). A turn too short to tell counts, as does one speech-server can't check. Anyone else still has 8 s;
    without a voiceprint nothing changes. Whose voice it is gets told beside recognition, on its own thread, and only
    for turns where it matters (talk-over during an answer, and turns past the 8 s), so it adds no time;
    `Core.owner_enrolled` reads the voiceprint file at most every 5 s. "Never mind", end_conversation, a break, and
    dozing close it; the orb shows listening while it's open; the 300 ms knock filter doesn't drop a quick "yes" in it.

48. **Recognizing at the pause** (voice/speech.py, voice/stream.py). Recognition on the Neural Engine is whole-turn
    (decision 40), so it began only once the turn had ended, after Smart Turn's verdict or the silence. Now, 160 ms
    into a pause after some speech (`SETTLE_MS`), `TurnAudio.settle` recognizes the turn so far in the background
    with the quiet recognizer the glances use; if that pause ends the turn, `finish` returns those words at once.
    Speaking again drops it (`unsettle`), and the next pause starts it again; a failed, empty, or slow (1.5 s) result
    falls back to recognizing the whole turn. Parakeet streaming on the GPU needs none.

49. **The first clause on its own** (voice/converse.py, agents/brain.py). Speech began only once a reply's whole first
    sentence was written and voiced. With `voice.first_clause` (on), `Sentences` hands the voice a reply's first
    clause as soon as it's written: after at least four words, and never at a number's comma ("1,000") or an
    abbreviation ("e.g.,"). Only the first, so the rest keeps whole-sentence prosody; turn it off if the split
    sounds choppy in a persona's voice.

50. **Listening sounds** (server/core.py, voice/stream.py, the app's `cue`). In a long turn for Qwen (3 s or more of
    speech, in the conversation or once the words showed its name), when Smart Turn says the owner isn't finished at
    a pause, Qwen now and then (at most every 10 s) plays a soft "uh-huh", "yeah", "right", or "okay" in the persona's
    voice, at 60% of its loudness. `Core.cue_audio` makes them once per voice, in the background, and is never waited
    for; switching persona makes them again. Only when nothing of Qwen's plays, only for an app whose hello lists
    `cue`, with `voice.listening_sounds` on. They go as a `cue` (id 0: never a caption, and its played report is
    ignored), and while one plays the louder bar applies, so its echo isn't taken for the owner going on. Why: a
    cascade can't make listener sounds itself, so this is a careful stand-in: rare, soft, and only mid-thought.

51. **Glimmer leaves memory soon after the work** (models/scheduler.py, server/core.py). Every model unloaded after 10
    idle minutes (`Scheduler.idle_unload`), so Glimmer's 21 GB stayed 10 minutes after each project. Now
    `models.orchestrator_idle_minutes` (3) sets how long Glimmer, and a separate coder, stays after its last request,
    and a running project keeps it however long it sits idle between requests (`Scheduler.keep`, from the runner),
    so a long test command doesn't cost a reload. Talking alone needs the brain and speech, about half the memory
    of both cores, leaving the rest for the owner's own work.

52. **Found live: Qwen answering its own echo, and slower replies** (voice/stream.py, voice/address.py, settings.py).
    With decisions 45 to 51 on the owner's Mac (December 2026), "Hey Qwen" got "I'm here, Ben" again and again, the
    weather got its first few words over and over, and replies took 2 to 3 seconds. Replayed in tests: Qwen's own
    voice leaks past echo cancellation for a moment as it starts, enough to count as talking over it; decision 45
    held the voice at once, which cut the leak to a word or three ("I'm", "It's 44"); the echo rules need two words
    making up most of a sentence, or five, so the fragment passed for the owner going on (decision 40), and the
    answer started again, leaked again, and so on. Before decision 45 the leak ran on with the voice and was known
    as Qwen's own. Now a fragment of up to six words, every one in a sentence Qwen just said (as written, or as its
    voice said it: "forty four"), is its own voice, both when talk-over is decided and in decision 40's
    continuation; "stop" still stops it. And the trials go back behind switches until they're checked on the Mac:
    `voice.barge_in` is words again by default (as before decision 45), with listen (Qwen talks on, then decision
    45's rules decide on the words) and pause (held at once: headphones) to ask for; `voice.listening_sounds` and
    the new `voice.eager_recognition` are off. Settings sync moves a qwen.yaml still holding the values that shipped
    (pause, true) to the new defaults, once; a value the owner chose is kept (`REVISED_DEFAULTS`). The slower replies
    weren't reproduced here, so each likely cause is now bounded: recognition at every pause could queue whole-turn
    recognitions on speech-server ahead of the turn's own (now one at a time, and off); a turn could wait up to 2 s
    for its voiceprint (now 0.6 s, then unknown); and listening sounds were made again at each conversation's start,
    competing with the reply's voice (now only when the voice changes, and ahead of time). The core's log now says
    what each talk-over came to ("Talk-over while Qwen spoke: ignore.").

53. **Qwen doesn't stop on its own words** (voice/phrases.py, voice/stream.py). Found on the owner's Mac (December
    2026): Qwen stopped mid-answer, most often while it looked something up. Its own lines said "One sec, looking it
    up." and "Coming, one second.", and "one sec" and "one second" are stop phrases; heard back through the speakers,
    two words that are only part of a sentence pass the echo rules, so Qwen stopped itself. Now none of its own
    lines says a stop phrase (a test checks every list), and speech that began over its voice whose words all come
    from a sentence it just said is its own voice, before any name or stop is looked for, both when talk-over is
    decided and in decision 40's continuation, unless the voiceprint says it's the owner. This reverses decision
    52's "stop still stops it": a "stop" Qwen itself is saying no longer counts. Any other stop phrase, "Qwen, stop",
    and the orb still stop it.

54. **Conversation mode** (voice/stream.py, agents/brain.py, the app's orb). Qwen listens to the whole room, so it
    needed its name for almost every turn (8 s of follow-up, decision 28; minutes only with a voiceprint, decision
    47), which made it hard to talk to; a call (ChatGPT Voice) is a session the person opened, so everything said is
    for it. Now, with `voice.conversation_mode` (on), calling Qwen by name, by the wake phrase, or with a tap on the
    orb opens a session: everything said is for Qwen until the owner says "that's all", taps the orb again, or says
    nothing to it for `voice.session_quiet_seconds` (90; only answered turns keep it open, so the TV can't). Such
    turns reach the brain with a marker that leans to answering (prompts.SESSION; it may still stay out of side
    chatter). With a voiceprint, someone else's voice needs the name once the first few seconds after an answer
    pass. Not during a break, nor while Qwen dozes.

55. **Live mode** (live.py, live_tools.py, the brain's live_mode tool, the app). GPT-Live is a full-duplex voice model
    that listens while it talks, with a backend model it delegates reasoning and tools to; the voice model itself
    can only delegate or end the call (its system card, December 2026). Live mode is that shape on this Mac:
    NVIDIA's Nemotron VoiceChat 11B, run by speech-swift's `speech voice-chat` with its own microphone, speakers,
    and Apple's echo cancellation, holds the conversation, and through `qwenbot live-tools`, a stdio MCP server with
    two tools, it asks Qwen's brain (ask_qwen: the owner's request as a spoken turn, the answer back in ASCII, about
    400 characters at most, since VoiceChat replays results token by token) or ends the call (end_call). Asked for
    by voice ("go live"), `qwenbot live on`, or POST /api/live; it starts once Qwen's own reply has played, and ends
    with a goodbye, a tap on the orb, `qwenbot live off`, or after `live.max_minutes` (30). Qwen's stream drops
    microphone audio and holds announcements meanwhile, and the app lets go of its microphone. What it gives up for
    now: VoiceChat's own voice rather than a persona's, English only, a few seconds per delegated question, and about
    9 GB more memory. Not verified here: the top-level shape of speech-swift's MCP file (the fields are its
    documented ones: command, args, env, enabledTools); `live.mcp_config` can name a file of the owner's own.

56. **Qwen's voice as one continuous stream** (QwenKit/PlaybackQueue.swift, Audio.swift). Each sentence was a clip on
    a player node: a device change (a Bluetooth profile switch, another app taking the microphone) stopped the engine
    and lost the clip that was playing, which the app then reported as played, and holds and stops cut the sound
    mid-wave. Now sentences join one queue that an AVAudioSourceNode pulls from on the audio thread (no allocation
    there; finished sentences are reported from the main thread every 50 ms). The queue outlives the engine, so after
    a device change the sentence goes on where it was; holds and resumes fade over 4 ms; each sentence's ends are
    faded as it's added. `defaults write local.qwen.agent continuousPlayback -bool NO` goes back to clips, which now
    play again from the cut sentence after a device change.

57. **Only words reach the voice** (voice/speechtext.py, agents/brain.py, voice/stream.py, server/core.py). Found on
    the owner's Mac (December 2026): Qwen said "<speak>Going quiet.</speak>" aloud, tags and all. The brain had
    wrapped a reply in SSML, and nothing between the model and the voice took tags out: only markdown's bullets
    and asterisks, and <silent>. Markup handed to a voice is read out or garbled, and so are links, code, and emoji,
    whether the model wrote them or copied them from a web page. Now `for_speech` cleans everything said: thinking
    (<think>...</think>, even unfinished) goes entirely; other tags go and keep their words; entities are decoded
    first, so escaped tags go too; links keep their words and bare URLs become "a link"; code, markdown, and symbols
    go. The brain takes thinking out as the reply streams (`Thoughts`, across pieces), keeps its replies in memory
    without tags (a tagged reply would teach the next to use them), and its prompt says to write only words; the
    stream and Core.voice clean again as a net.

58. **A steady pace** (voice/pacing.py, voice/stream.py). Found on the owner's Mac: awkward pauses mid-sentence and
    between sentences. Each sentence was voiced alone, so a short one (or a reply's first clause, decision 49)
    before a long one left the speakers waiting while the long one was made; each sentence kept the voice's own
    lead-in and tail of silence, so two met with a gap that depended on the voice, not the words; and sentences
    already written were still made one by one. Now, with `voice.steady_pace` (on): an answer's events are read
    ahead on their own thread (`_Feed`), and what has arrived is said together, as much as the voice can make before
    what plays ends (`Pacer`, which learns this voice's speed), up to 260 characters, past which some voices garble;
    a first clause waits up to 0.8 s for the rest when the voice is slow; each piece's silence is trimmed to 25 ms
    and a person's pause added (0.26 s after a sentence, 0.32 after a question, 0.14 after a clause). A pause longer
    than planned is logged with the voice's speed. The app frees finished audio outside its playback lock, so the
    speakers never wait on memory being freed.

59. **Each persona's orb** (personas.py, QwenKit/OrbLook.swift, OrbView.swift, OrbLookViews.swift). The Personas
    tab's editor has an Orb section: a live preview in the state picked (rests, listens, thinks, speaks, needs you);
    a color for each part (core, center, shell, rings, nodes, strands, surge, and the attention color) from swatches,
    the system color picker, or Own (Qwen's amber, which shifts with what it's doing); sliders for the closed orb's
    size (0.6 to 1.5), the surge of energy while it's active (0 calm to 2 vivid: what's above idle is scaled, and
    the beam follows), how fast it turns, and the halo; and switches for the capability labels, the ripples while
    it hears you, and the sparks. It's kept in the persona's file (`orb:`), so each persona can look its own way, and
    settings sync gives older files the section with Qwen's own look. A chosen color keeps its hue and is lit as each
    state lights the orb (dimmer dozing, brighter speaking), and leans toward the attention color when something
    needs the owner (`OrbPalette`); with nothing chosen it draws exactly as before.

60. **An end-to-end orchestration test** (tests/e2e/, `qwenbot e2e`). The unit tests check each part with fakes; this
    checks the whole of it on the owner's Mac. It gives Qwen, through the app's own API, a small project specified
    exactly (wordfreq: a word frequency library and command line, with a regular expression for a word, an order,
    and every error), follows it to delivery (approving only the copy to the Mac, answering a question with "use
    your best judgment", asking Qwen something mid-build, sampling which models are loaded), and grades a copy of
    what was delivered with 36 checks: 13 on the orchestration (design, testable plan, every milestone done, the
    final check, time, questions, the spoken summary, delivery, approvals, staying quick to talk to, Glimmer at
    work, a commit per step), 11 functional (the library against worked examples and 300 random texts graded by a
    reference implementation of the brief; the command line's file and standard input, options, JSON, empty input,
    errors, and unicode), and 12 non-functional (5 MB under 5 s, memory, its own tests, what they cover, standard
    library only, nothing unsafe, code that compiles and lints, the README, the design documents, no secrets or
    stray files, the same output every time). Each check says what it checks; a failure says what happened, with
    the commands, exit statuses, and output. The report (data/logs/e2e/latest.md, with JSON beside it) puts
    failures first, then the project's timeline, its last steps, and the end of the core's log, and is meant to be
    pasted back into the chat. `pytest tests/e2e` (with QWEN_E2E=1) runs it as a test per check: a "must" check
    failing fails, a "should" check failing is an expected failure with its reason. A correct reference project
    and broken copies of it, and a whole run against a fake core, test the test itself (tests/test_e2e_harness.py).

61. **Beside the orb, only your words** (PanelView.swift). The open panel showed Qwen's spoken words next to the
    orb, which crowded out what it had heard. Now it shows what you said, as Qwen heard it (to check a question came
    through), and a status line under it; Qwen's replies and announcements are in the Chat tab, with yours.

62. **Found in the owner's logs: echo cancellation never on, the brain unloading too soon, and App Nap**
    (Audio.swift, AppModel.swift, voice/stream.py, server/core.py). From app.log, app-core.log, and the wake log of
    December 24 to 26, 2026, on a MacBook Pro (Mac16,5) with its own speakers and microphone:
    - Every launch logged "no echo cancellation (... -10849)": the engine was prepared for the speakers before the
      microphone was allowed, and voice processing can't be changed in a prepared engine (kAudioUnitErr_Initialized).
      The two launches with the microphone already allowed turned it on, but the engine then failed to start
      (-10875) with the speakers' format at 0 Hz, and fell back to none. So Qwen heard itself: 37 talk-overs ignored,
      25 answers started again as if the owner had gone on, 36 follow-ups answered with silence, and its own words
      ("you're welcome", "one sec", "got it") logged as speech that wasn't for it. Now build() always stops the
      engine (stop also undoes prepare), makes a new engine if -10849 comes anyway, connects the mixer to the
      speakers in a real format when voice processing is on, and logs the formats it used. The app's hello says
      whether echo cancellation is on (features "echo-cancelled" or "echo-open"); without it, the core starts no
      turn while Qwen speaks or for 0.35 s after, so it can't hear itself (talking over it then takes the orb).
    - 12 of the 27 slow first replies waited 13 to 21 s for the brain to load again: it unloaded 30 s after Qwen
      dozed, and after 10 idle minutes. Now both wait `models.brain_idle_minutes` (45); memory pressure still
      unloads it sooner. Warm replies took a median of 254 ms to their first words.
    - A one-second sentence was reported played 8.7 hours after it began, while the display slept: App Nap slowed
      the app's timers. The app now holds a user-initiated, latency-critical activity for its whole life (idle
      system sleep is still allowed).

63. **Project work rests only when the battery runs low** (power.py, work/runner.py, settings.py). Projects waited for
    wall power whenever the Mac was on battery (`lifecycle.work_on_battery`, off), and said so once, silently, so a
    project could sit queued for half an hour with no visible reason. Now `lifecycle.battery_floor_percent` (20):
    on battery below it, no project starts (a queued one's phase says "Waiting: battery below 20%"), and a running
    one is paused at its next step, checked every minute, with a spoken word; it carries on where it was once the
    Mac is charging or back above the floor, without the owner's pause. 0 never rests; 100 rests whenever on battery.
    A file that had `work_on_battery: true` gets 0. A charge pmset doesn't give, or a reading that fails, never
    stops the work.
