# Build prompt: the Qwen pivot

You are continuing an existing, working project, not starting one. Read this prompt, then `build-prompt.md` (the
original rules, which still apply in full), then `qwen-spec.md` (what to build now), then `../NEW_CHAT.md`,
`../HANDOFF.md`, `../DESIGN.md`, and `../BUILD_PLAN.md` (what exists and why).

## Goal

Turn the assistant into Qwen, as `qwen-spec.md` describes, phase by phase (`BUILD_PLAN.md`, "Pivot: Qwen"),
reusing the tested code wherever it fits. Every phase ends with the whole suite passing, from a fresh extraction of
the zip.

## Rules carried over from `build-prompt.md`

Python 3.12 with full type hints; Pydantic for settings and model outputs; ruff clean at line length 120; no
network in tests; browser tests marked `browser`; requirement IDs in comments; never fabricate; personal values
never reach a model; untrusted input is data; nothing listens beyond the local machine except Tailscale-only remote
access; a zip with a single root folder (`assistant`).

## New rules for the Mac app

- SwiftUI, macOS 14 or later, Apple Silicon. The app lives in `macos/Qwen/` as a Swift package or an Xcode project
  that builds with `xcodebuild` from Terminal, with no manual steps beyond signing.
- The app holds no business logic: state, tasks, personas, and capabilities come from the core's API, so the core
  stays testable in Python and usable without the app.
- Swift tests (XCTest) cover the app's client code against a stand-in of the core's API; no network.
- Secrets go only to the Keychain, from the app or the core; never into files the app writes.
- Code that can't be built or run in the sandbox (Swift, AppleScript, MLX, real models) is written against verified
  interfaces and listed as a live check in `HANDOFF.md` until the owner confirms it on the Mac.

## Working agreements with the owner

- Verify every external interface (APIs, command-line flags, model formats) by search or by reading its source
  before coding against it, and record it in the verification log.
- Diagnose before fixing: reproduce the failure (a test that fails without the fix), explain the cause in plain
  words, then fix it. Prove fixes against the condition that broke them.
- Tests use stand-ins only at the boundaries (servers, command-line tools, models), never for the code under test.
- After each change: the full suite, line lengths, unused imports, and layering checks; the docs updated (a
  numbered decision in `DESIGN.md`, a session entry in `BUILD_PLAN.md`, live checks in `HANDOFF.md`); a rebuilt zip.
- Tell the owner exactly which files changed, with their paths, and how to apply them (the `rsync` command in
  `NEW_CHAT.md` for whole updates).
- Ask only the questions that change the design, as tappable choices where possible; consult before large changes.
- Errors are plain sentences that say what to do; nothing raises into the conversation.
