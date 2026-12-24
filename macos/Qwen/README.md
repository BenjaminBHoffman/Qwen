# Qwen.app

The native Mac app (phase Q7 of `docs/spec/qwen-spec.md`): a menu bar item and a window for Qwen, with its own
microphone and speakers (Apple's voice processing, so you can talk over Qwen), native notifications with Approve and
Decline, the Mac's location, and starting at login. It runs the voice server and the wake listener itself.

It holds no logic of its own: everything it shows comes from the core's API (`src/assistant/voice/appapi.py`), and
the core keeps working without it.

## Building

Needs Xcode (from the App Store) and the repository's virtual environment:

```
source .venv/bin/activate
macos/Qwen/build.sh --test --install
```

`--test` runs QwenKit's XCTests (`swift test`), `--install` puts the app in `~/Applications` and opens it, and
`--sign "Apple Development: you@example.com"` signs it with your own identity instead of ad hoc. `docs/SETUP.md`
("The Qwen app") has the whole setup, including what to remove once the app runs the voice server.

## Layout

- `Sources/QwenKit`: what can be tested without the Mac's devices: the API's models and client, the audio stream's
  messages, reading WAV, resampling, location rounding, the restart policy, and the menu bar's look.
- `Sources/Qwen`: the app: the menu bar and window (SwiftUI), the audio engine, the processes it runs, notifications,
  location, and the login item.
- `Tests/QwenKitTests`: XCTests against a stand-in of the core's API; `Fixtures` are the real API's answers, kept in
  step by `tests/test_macapp.py` (regenerate them with `python -m tests.test_macapp --write` after changing the API).
