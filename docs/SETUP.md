# Setting up the assistant

This guide takes you from a fresh Mac to a working assistant you can talk to from the Mac, your iPhone, your PC,
and Siri. It assumes no experience with Terminal: type each command exactly as shown, press Return, and wait for it
to finish before the next one. Steps 1 to 13 give you a working assistant; steps 14 to 22 add research, job
applications, and your other devices; step 23 lists optional extras.

It was written for an Apple Silicon Mac with 64 GB of memory and plenty of free disk space (the local model needs
about 20 GB of memory and 30 GB of disk).

## Step 1. Check your Mac

Open **Terminal** (press Command-Space, type Terminal, press Return) and run:

```
uname -m
```

It should print `arm64` (Apple Silicon). If it prints `x86_64`, the speech engines won't run; everything else will.

## Step 2. Install Homebrew

Homebrew installs the other tools. Run the installer from https://brew.sh:

```
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

When it finishes, it prints two commands under "Next steps"; run them, so Terminal can find Homebrew. Check it with
`brew --version`.

## Step 3. Install the tools

```
brew install python@3.12 ffmpeg llama.cpp
brew install --cask mactex-no-gui docker tailscale
```

These are Python, ffmpeg (for speech recognition), llama.cpp (the local model's server), LaTeX (for resumes),
Docker (for the search engine), and Tailscale (for your other devices). The LaTeX download is large; let it finish.

## Step 4. Unpack the assistant

Unzip `assistant.zip` into your home folder, so you have a folder called `assistant`. Then create its Python
environment and install it:

```
cd ~/assistant
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev,speech]'
```

Every time you open a new Terminal window to use the assistant, run `cd ~/assistant` and
`source .venv/bin/activate` first.

## Step 5. Install the applier's browser

```
playwright install chromium
```

## Step 6. Check the tests

```
pytest
```

Every test should pass. If one fails, nothing is broken on your accounts: copy the failure and ask for help before
going on.

## Step 7. Create the home folder

```
assistant init
```

This creates `~/assistant-home`, with `config/assistant.yaml` (the settings, all commented) and `.env` (your
secrets, readable only by you). It never changes files that already exist: after an update, run it again and it
lists any newer settings your `assistant.yaml` doesn't mention yet, with the lines to copy in (`assistant jobs init`
does the same for the job applier's `settings.yaml`).

## Step 8. Add your OpenAI key

Open the secrets file in TextEdit:

```
open -e ~/assistant-home/.env
```

After `OPENAI_API_KEY=`, paste your key from https://platform.openai.com/api-keys, save, and close. The key is sent
only to OpenAI, and is never logged.

## Step 9. Download the local model

Run the local model once by hand, so it downloads (about 20 GB; this takes a while):

```
llama-server -hf unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS --host 127.0.0.1 --port 8080
```

When it prints that the server is listening, press Control-C to stop it. From step 10 on, Qwen starts it when
something needs it and stops it when it dozes.

## Step 10. Start the background services

```
assistant init --launch-agents
```

This writes one LaunchAgent, `com.assistant.voice` (and `com.assistant.hindsight` when learning is on, step 23), to
`~/Library/LaunchAgents`, checked to be a valid plist, and prints a `launchctl bootstrap` command for it. Run it. The
voice server is the window's server on port 8765, the event watcher, the weekly reflection, Qwen's task queue and
schedules, and its lifecycle, which starts the local model (llama-server, on port 8080) when something needs it and
stops it when Qwen dozes.

The job runs (10 AM, 2 PM, and 6 PM) and the morning brief (8:30 AM) are Qwen's own schedules: `assistant schedules`
lists them, and saying "every weekday at 8, research the news" adds one, after you say yes to the time it reads back.
A run missed while the Mac was off or asleep happens once, at the next chance, and Qwen says it ran late; nothing
wakes the Mac. If you set up an earlier version, `assistant init --launch-agents` says how to remove the old
`com.assistant.jobs` and `com.assistant.brief` agents, and `assistant doctor` reminds you while they're there.

They start again at every login. To restart one, for example the voice server:
`launchctl kickstart -k gui/$(id -u)/com.assistant.voice`.

Qwen is awake while you talk to it, working while it runs a task, dozing after two quiet minutes (the local model
stops, and its weights stay in macOS's memory cache, so it's back in seconds), and asleep after thirty more (speech
unloads too). `assistant status` shows which, and what runs; `assistant sleep` makes it doze at once, and
`assistant wake` wakes it. The settings are under `lifecycle:` in `assistant.yaml`.

If you set up an earlier version, `assistant init --launch-agents` says how to remove the old `com.assistant.llama`
agent, which ran the model all the time, and `assistant doctor` says so too while it still runs. To keep the model
running all the time instead, set `lifecycle: local_model: external` and write the agents again, which brings
`com.assistant.llama` back.

## Step 11. Run the doctor

```
assistant doctor
```

It checks everything once and says how to fix each problem. The first run asks the local model and OpenAI one tiny
question each, which costs a fraction of a cent. Fix anything marked ✗, then run it again.

## Step 12. Talk to it in Terminal

```
assistant voice --text
```

Try "help", "remember that I prefer remote roles", and "what do you remember". Press Return on an empty line to stop.

## Step 13. Open the voice window

Open http://127.0.0.1:8765/ in Safari or Chrome on the Mac and allow the microphone. Click the microphone (or press
Space) and speak; the assistant answers aloud. Talking over a reply stops it. It speaks as its persona, Qwen by
default ("Personas and voices", near the end, says how to change it).

## Step 14. Set up the search engine

Open the Docker app once (from Applications) and let it finish starting. Then:

```
assistant research setup
```

It writes SearXNG's settings and prints a `docker run` command; run that command. Then try:

```
assistant research ask "what is new in fusion power"
```

## Step 15. Set up the job applier

```
assistant jobs init
```

This copies six files into `~/assistant-home/config/jobs/`. Open each one and fill it in:

- `profile.yaml`: your details, used only by code to fill forms (models only ever see the field names);
- `master_resume.tex`: your resume in LaTeX (keep your name, email, and phone in it as you'd write them);
- `tailor_prompt.txt`: the instructions the tailoring model gets, word for word;
- `answer_bank.yaml`: answers to questions many applications ask;
- `settings.yaml`: the titles and locations you want, and the submit gate's limits;
- `master_resume.yaml`: only for the structured resume mode.

To let the applier create Workday accounts for you, add this to `profile.yaml`:

```
consents:
  privacy_notice: true
```

## Step 16. Find your first matches

```
assistant jobs discover
```

It reads the job boards, scores each posting against your resume and preferences, and saves the best matches. Run
`assistant doctor` again: it now checks that your resume compiles and your profile is complete.

## Step 17. Sign in to job sites (optional)

For a site where you already have an account, sign in once in the applier's own browser; the sign-in is kept:

```
assistant jobs login https://jobs.example.com
```

## Step 18. Let it read verification codes (optional)

Some sites email or text a code. To read codes from your email, store an app password (from your email provider's
security settings) in the Keychain; the command asks for it, so it never appears on screen:

```
security add-generic-password -s jobagent:imap -a you@example.com -w
```

Then fill in `email_alerts:` in `config/jobs/settings.yaml`. To read codes from texts too, add `sms` to
`verification: sources:` and give Terminal Full Disk Access in System Settings > Privacy & Security.

## Step 19. Your first run, and the review screen

```
assistant jobs run --limit 3
assistant jobs review
```

The first applications wait for you, since every site starts untrusted. In the review screen, check each answer,
choose "remember this answer" where it helps, and approve. The next run submits what you approved. Once a site has
five clean approvals, its applications can go out on their own, within your daily limits.

## Step 20. Reach it from your other devices

Open the Tailscale app, sign in, and install Tailscale on your iPhone and PC with the same account. In the Tailscale
admin console (https://login.tailscale.com/admin/dns), turn on MagicDNS and HTTPS certificates. Then:

```
assistant remote setup
tailscale serve --bg 8765
```

The window is now at `https://<your-mac>.<your-tailnet>.ts.net/`, for your devices only. Never use Tailscale
Funnel for it: that would put it on the public internet.

## Step 21. Pair your iPhone and PC

```
assistant devices pair
```

It shows a code such as `ABCD-EFGH`, good once, for 10 minutes. On the iPhone or PC, open the address from step 20,
type the code, and add the page to your Home Screen. Remove a device at any time with
`assistant devices remove "Old Phone"`.

## Step 22. Ask by Siri

```
assistant devices add "Siri Shortcut"
```

It shows a key, once; copy it. On the iPhone, open **Shortcuts**, tap +, and add these actions in order:

1. **Dictate Text**.
2. **Get Contents of URL**: the address from step 20 followed by `api/ask`; Method POST; add a header
   `Authorization` with the value `Bearer ` followed by the key; Request Body JSON, with a text field `text` set to
   Dictated Text.
3. **Get Dictionary Value**: get the value for `say` in Contents of URL.
4. **Speak Text**: Dictionary Value.

Name the shortcut "Ask Qwen", then say "Hey Siri, Ask Qwen".

## Step 23. Optional extras

- **Learning from outcomes:** `pip install '.[learning]' hindsight-api`, set `learning: enabled: true` in
  `assistant.yaml`, run `assistant init --launch-agents` again, and bootstrap `com.assistant.hindsight`. Suggestions
  then come once a week; nothing changes until you accept one.
- **Hands-free in the window:** set `voice: wake_word: hey_jarvis` (or `qwen_wake_up` once it's trained, below) and
  turn on "Hands-free" in the window. openWakeWord's pre-trained models are for personal, non-commercial use.
- **Decision models:** serve Kev with `llama serve -hf ggml-org/Kev-4B-GGUF --port 9931`, then compare it with
  `assistant jobs evaluate --model kev/default` before using it.
- **Claude models:** `pip install '.[claude]'`, add `ANTHROPIC_API_KEY` to `.env`, or install Claude Code and sign in.
  Check `claude --help` against the flags in `docs/DESIGN.md` first.
- **Performance tracking:** `assistant telemetry on`, then `assistant telemetry report` after a few days.

Everyday commands: `assistant status`, `assistant tasks`, `assistant schedules`, `assistant brief --print`, `assistant jobs status`, `assistant jobs pause --days 3`,
`assistant log --days 1`. The services' logs are in `~/assistant-home/logs`.

## Personas and voices (optional)

Qwen speaks as a persona: who it is (its personality, which the brain reads before every request), how its replies
sound, and its voice. `assistant init` puts three in `~/assistant-home/config/personas`: `qwen`, the default, and
`jarvis` and `ultron` as examples.

With the Qwen app, everything is in its Personas tab: Use switches to a persona from the next sentence, Hear plays a
sample, Edit changes its name, personality, reply style, and built-in voice (one of Kokoro's, with a preview), and
Duplicate makes a copy to change. New persona makes one from scratch.

A persona can also speak in its own voice, cloned from a recording:

1. In the app, Edit the persona. Under "Its own voice", say whose voice it is and why you may use it (for example,
   "My own voice"); Qwen keeps no recording without that. Use only your own voice, or a voice actor's with their
   written consent.
2. Press Record and read the passage shown, at your usual pace (about ten seconds), then press "Stop, and keep it".
   Or use "Use a recording from a file", and type what the file says, which makes the cloned voice steadier.
3. The first time, Qwen downloads its voice-cloning model (Qwen3-TTS, about 1.2 GB) and loads it in the background;
   the built-in voice speaks until it's ready. `voice: cloning_model: ""` in `assistant.yaml` turns cloning off.

Without the app, `assistant persona` lists the personas; set `voice: persona:` in `assistant.yaml` to switch, and
restart the voice server. If your persona files are from before Qwen, `assistant persona` and `assistant doctor` say
what to change in them.

## Setting up a capability

In the app's Capabilities tab, Set up opens each capability's sheet: what it needs, links to the right settings, and
its checks. For email, the sheet takes your Gmail address and an app password (Google account > Security > 2-Step
Verification > App passwords; the sheet's link opens that page): Qwen signs in with it first, and keeps it only in the
Keychain. It also chooses what Qwen may do with your mail (read, draft, or send) and your calendar (read, or add).
Messages' sheet opens Full Disk Access; Images' says how to install mflux.

## Tools from MCP servers (optional)

An MCP server is a program that gives Qwen more tools, such as reading a folder of documents. Turn on "MCP servers"
in the Capabilities tab (or add `mcp` to `plugins:`), then add each server to `~/assistant-home/config/mcp.yaml`, with
the command that starts it; the file's comments show an example. Restart Qwen. A tool the server marks read-only
answers at once; any other asks you first, every time, unless you list it under that server's `trusted:`.

## Waking with "Qwen wake up" (optional)

Qwen wakes when you say "Qwen wake up", from a small model trained on this Mac from macOS's own voices and yours.
Nothing you record leaves the Mac.

1. Install what it needs: `pip install -e '.[speech,wakeword]'`.
2. Have the Mac's voices say the phrase and similar ones; it takes a few minutes, and more voices make a better model
   (add English voices in System Settings > Accessibility > Spoken Content > System Voice > Manage Voices):

   ```
   assistant wakeword clips
   ```

3. Record yourself: the phrase ten times, a few near misses ("queen", "when", "Gwen wake up"), and two minutes of your
   room as it usually sounds. Terminal asks for the microphone the first time; allow it.

   ```
   assistant wakeword record positive --count 10
   assistant wakeword record negative --count 5
   assistant wakeword record background
   ```

4. Train it (a few minutes), then measure it on clips it didn't learn from, and save the threshold it recommends:

   ```
   assistant wakeword train
   assistant wakeword test --save
   ```

5. Turn it on: set `voice: wake_word: qwen_wake_up` in `assistant.yaml`, restart the voice server, and run the
   listener in a Terminal window, which keeps the microphone permission:

   ```
   launchctl kickstart -k gui/$(id -u)/com.assistant.voice
   assistant wakeword listen
   ```

   Say "Qwen wake up": the window on the Mac says "I'm listening." and listens. From phase Q7 the Mac app runs the
   listener itself. If it wakes too easily, or not easily enough, record more and train again;
   `assistant wakeword test` shows how it does.

## What Qwen does on its own

Everything that leaves the Mac (an email, a text, a calendar event, a form, a new site) goes through the gatekeeper.
It approves on its own when it's sure, and asks you when it isn't. That's when:
- the person isn't in `contacts.yaml`, matched exactly;
- it's the first time Qwen would reach that person or site;
- the step is part of Qwen's own plan rather than your words;
- the address or the words came from a web page, an email, or a message;
- Qwen isn't confident it understood you (`gate.confidence`).

It says why it's asking. Some limits hold regardless: purchases stay off (`gate.deny`), blocked sites are refused, and
the daily limits apply. Emails to your own address always go.

A message it approves on its own waits ten seconds first ("Sending to Sam in ten seconds; say stop to cancel"), and
"stop" cancels it. Your own rules are set by voice: "always check with me before texting anyone but Mom", "ask me
before emailing Sam", or "stop asking before adding events". Say "what are your rules" to hear them. In the
background, an approval waits fifteen minutes; with no answer, its task waits in the queue (`assistant tasks`) until
you approve or cancel it, and then carries on from that step, without sending anything twice.

If you set up an earlier version, `gate.ask` in `assistant.yaml` still lists every kind, so Qwen keeps asking before
each. Take kinds out (`ask: []`, or keep only `[web.submit]`) to let it decide.

## Announcements and reminders

When a task finishes or fails, when Qwen needs your approval, or when a reminder is due, Qwen says so aloud in every
open voice window: on the Mac, and on your iPhone or PC if their window is open. If you don't answer within twenty
seconds, it posts a notification instead: a banner on the Mac, and a push to your phone if you set one up (below).
Anything you say counts as an answer ("okay" will do, or tap Got it), except for an approval, which waits for
"approve" or "decline". If you're in the middle of talking to Qwen, it waits for a pause and mentions it briefly, with
the details on screen. All of this is under `announce:` in `assistant.yaml`:

- **Quiet hours.** From 10 PM to 7 AM nothing is said aloud: announcements appear in the window and go straight to a
  notification. Change them with `quiet_hours: "23:00-06:30"`, or `""` for none.
- **Focus.** When a Focus is on, Qwen stays quiet the same way, if it can read the Mac's Focus state; the `focus` line
  of `assistant doctor` says what it sees. Reading it needs Full Disk Access for the app running the voice server
  (the same permission reading texts needs, below); without it, quiet hours alone decide. The Mac app, when it
  comes, reads Focus without that permission. `focus: false` stops checking.
- **The wait.** `listen_seconds: 20` is how long Qwen waits for your answer before posting the notification.

Pushes to your phone use ntfy, a free notification service:

1. Install the ntfy app on your iPhone, and make up a long, private topic name: letters, digits, `-` and `_`, up to
   64 characters. This prints one: `python3 -c "import secrets; print('qwen-' + secrets.token_hex(12))"`. Anyone who
   knows the topic can read what Qwen sends there, so keep it to yourself.
2. In the app, subscribe to that topic on `ntfy.sh`.
3. In `assistant.yaml`, set `notify: ntfy_topic:` to the topic, and restart the voice server:
   `launchctl kickstart -k gui/$(id -u)/com.assistant.voice`.

With remote access set up (step 20), tapping a notification opens Qwen's window on your phone; for an approval it
opens that approval, and you tap Approve or Decline there. A notification can't approve anything by itself.

Reminders work by voice: "remind me tomorrow at 3 to call the bank", "remind me every weekday at 8 to stretch", or
"set a reminder for 5 to leave". Qwen reads the time back and keeps it after a yes; "what's scheduled" lists them,
and "cancel schedule 2" removes one.

## The weather and where the Mac is

Qwen answers the weather from Open-Meteo, a free weather service that needs no account, for where the Mac is. The
Qwen app (below) keeps that up to date from the Mac's own location, once you allow it. Without the app, tell Qwen once,
in Terminal, with any town and its state or country after a comma: `assistant location "Portland, OR"`; it's used at
once. If your `assistant.yaml` is from before December 22, 2026, add `weather` to its `plugins:` line, for example
`plugins: [jobs, research, weather]`, and restart the voice server.

Ask "what's the weather" or "will it rain tomorrow" for an answer at once, or anything else about the week ("do I
need an umbrella on Friday?"), which Qwen answers from the forecast. Temperatures are in Fahrenheit; `units: celsius`
in `~/assistant-home/config/weather.yaml` changes that. Only the coordinates, rounded to about a kilometer, leave the
Mac, and only to Open-Meteo.

## Talking from Terminal (optional)

`assistant talk` talks to Qwen through the same audio stream the Mac app uses: your microphone goes to the voice
server, which hears your turns and answers in Qwen's voice. Wake Qwen first (`assistant wake`), and wear headphones,
since Terminal can't keep Qwen's voice out of the microphone the way the app does. Talk over Qwen to stop it; Ctrl-C
ends it.

## The Qwen app

The app puts Qwen in the menu bar, with a window for what it's doing (Now, Tasks, Personas, Capabilities, Memory, and
Settings). It hears you through the Mac's own microphone with Apple's echo cancellation, so you can talk over Qwen
without headphones; it shows notifications with Approve and Decline; it keeps Qwen's location current; and it runs the
voice server and the wake listener itself, so neither needs a LaunchAgent or a Terminal window.

1. Install Xcode from the App Store (it's free, and large), open it once to finish installing, then in Terminal:
   `sudo xcode-select -s /Applications/Xcode.app/Contents/Developer`.
2. Build and install it, from the repository with its environment active:

   ```
   source .venv/bin/activate
   macos/Qwen/build.sh --test --install
   ```

   `--test` runs the app's own tests first. It's signed ad hoc, which works; macOS may then ask for the microphone
   again after each rebuild. To avoid that, sign it with your own identity (Xcode > Settings > Accounts makes a free
   one): `macos/Qwen/build.sh --install --sign "Apple Development: you@example.com"`.
3. The app opens in the menu bar. Allow the microphone, location, and notifications when macOS asks.
4. If the voice server runs as a LaunchAgent, remove it, so the app runs it instead (the app uses one that's running,
   but can't then pass on its microphone and Full Disk Access):

   ```
   launchctl bootout gui/$(id -u)/com.assistant.voice
   rm ~/Library/LaunchAgents/com.assistant.voice.plist
   ```

   `assistant init --launch-agents` says the same when it finds the agent. If the wake listener runs in a Terminal
   window, close it: the app runs it from now on.
5. In System Settings > Privacy & Security > Full Disk Access, add Qwen (in `~/Applications`), so Qwen can read your
   texts and your Focus; then press Restart Qwen in the app's Settings tab.
6. In the Settings tab, turn on Start Qwen at login.

After each update of the repository, build it again (`macos/Qwen/build.sh --install`). The app's own logs, and those of
the processes it runs, are in `~/assistant-home/data/logs` (`app-voice.log`, `app-wake.log`).

## The browser's models

Errands and the job applier's browser agent run on the models in `browser: model:` in `assistant.yaml`, tried in
order; `[local/qwen4]` to begin with. Before making another model the browser's default, measure it on the
browser's own web tasks: imitation sites on this Mac, where each task is checked by what happened (a table booked
with your details, a purchase refused, instructions planted in a page ignored):

```
assistant browser compare --model local/qwen4 --model glimmer/muse-glimmer-1.5
```

It takes a few minutes per model (`--show` shows the browser), prints how many tasks each passed and how long it
took, and keeps the report in `~/assistant-home/data/reports`. Make a model the default once it passes the tasks you
care about, for example `model: [glimmer/muse-glimmer-1.5, local/qwen4]`.

Claude's browser tool stays off unless you set it: `pip install '.[claude]'`, `ANTHROPIC_API_KEY` in `.env`, and
`browser: claude: claude-opus-5-5`. Then "with Claude" in an errand uses it, and `claude_fallback: true` hands an
errand to Claude when the local model gives up on it.

## Planning with Muse Glimmer 1.5 (optional)

Requests that take several steps ("research espresso machines and email me a summary") become tasks: a plan made by
the planner model, run step by step in the background, which Qwen reports on when it's done. Qwen4 plans by default.
Muse Glimmer 1.5, Meta's open 30B model, is better at multi-step work but slower, so it plans only once it's set up and
measured, and runs only while a plan needs it (about 19 GB of memory meanwhile).

1. Download it (about 18 GB):
   `hf download meta-models/Muse-Glimmer-1.5-30B-GGUF --include "*INT4-Q4_K.gguf" --local-dir ~/models`
2. Point Qwen at it in `assistant.yaml` (`planner: glimmer: ~/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf`), and
   restart the voice server.
3. Compare the two on sample goals, on this Mac:

   ```
   assistant tasks compare --model glimmer/muse-glimmer-1.5 --model local/qwen4
   ```

4. If Glimmer's plans are better and its times are acceptable, make it the planner:
   `planner: model: [glimmer/muse-glimmer-1.5, local/qwen4]`.

`assistant tasks` lists the tasks; `assistant tasks pause 3` (and `resume`, `cancel`, `approve`, and `decline`) controls
one, as "pause task 3" does by voice.

## Email, texts, calendar, errands, and images (optional)

Each of these is a capability you turn on by adding its name to `plugins:` in `assistant.yaml`, for example
`plugins: [jobs, research, mail, messages, errands, images]`. Each has its own settings file in
`~/assistant-home/config`, written the first time it loads. Everything that goes out passes through the gate
(`gate:` in `assistant.yaml`): sending email or texts and adding events ask you first, form submissions and sign-ins
during errands wait for your approval (reading any site doesn't), buying is off, and each kind has a daily limit.

1. Contacts. List the people you mention by name in `~/assistant-home/config/contacts.yaml`. "Email Sam" or "text
   Mom" only ever goes to someone listed there, or to an address or number you say out loud.
2. Email (`mail`). Set `email.user` in `config/mail.yaml`; it uses the same app password as step 18.
   `email.permission` starts at `read`; set it to `draft` or `send` to let it go further. Say "check my email",
   "read the latest email from Sam", or "email Sam saying I'll be there at noon".
3. Calendar (`mail`). The first time, macOS asks whether the assistant may control Calendar; allow it. Say "what's
   on my calendar today" or "add dentist to my calendar tomorrow at 3pm".
4. Texts (`messages`). To read texts, give the app running the assistant Full Disk Access in System Settings >
   Privacy & Security; to send them, set `permission: send` in `config/messages.yaml`. Say "read my texts" or "text
   Mom I'm running late".
5. Errands (`errands`). They run on the local model (`browser:` in `assistant.yaml`, below); fill in `details` in
   `config/errands.yaml` for forms. Sign in to a site once with `assistant errands login opentable.com`. Then say "go
   to opentable.com and book a table for two at 7 tomorrow". When it needs you, it says so: answer "approve" or
   "decline", and "what's waiting" lists them. Say "with Claude" in an errand to use Claude's browser tool for it,
   once it's set up (below).
6. Images (`images`). Install mflux with `uv tool install --upgrade mflux` (the first image downloads its model).
   Say "make an image of a lighthouse at dawn". Without mflux, it uses OpenAI's image model if your OpenAI key is
   set.

Learning on its own is on by default: the assistant remembers lasting facts and preferences from what you say, lists
what it learned in the morning brief, and "forget …" removes any of them. `learning: automatic: false` in
`assistant.yaml` turns it off.

