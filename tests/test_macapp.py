"""The Mac app (Q-APP1 to Q-APP6, Q-LOC2): phase Q7, checked from Python.

The Swift code can't be built in the sandbox; its XCTests run on the Mac (``macos/Qwen/build.sh --test``). What can be
proven here is proven here: that the app calls only routes the core has, and every route of the app's API; that the
XCTests' fixtures are the real API's answers (their shapes, field by field); that every message the audio stream
sends is one the app reads, and the other way round; that the bundle asks for the permissions the app uses; and that
the processes the app starts get the same PATH as the core's LaunchAgents, and arguments the core accepts.

``python -m tests.test_macapp --write`` regenerates the fixtures after the API changes.
"""

from __future__ import annotations

import ast
import json
import plistlib
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from assistant.cli import _parser
from assistant.core.launchd import PATH
from assistant.core.lifecycle import Lifecycle
from assistant.core.notify import AppNotices
from assistant.core.schedules import Rule
from assistant.core.taskstore import Step
from assistant.voice import server as voice_server
from assistant.voice.appapi import AppApi
from tests.test_appapi import AppApiTestCase
from tests.test_lifecycle import Clock, Stub

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "macos" / "Qwen"
FIXTURES = APP / "Tests" / "QwenKitTests" / "Fixtures"
STREAM = ROOT / "src" / "assistant" / "voice" / "stream.py"


def swift(folder: str = "Sources") -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted((APP / folder).rglob("*.swift")))


def answers(case: AppApiTestCase) -> dict[str, Any]:
    """What the fixtures show, from the real API: a running task, one waiting for approval, a schedule, a memory, a
    rule, a lifecycle with a model, and a notification for the app."""
    store = case.services.taskstore
    running = store.add("research standing desks under $600", steps=[Step("phone.read", why="see the options")])
    store.claim(running.id)
    waiting = store.add("text Sam that I'm running late", steps=[Step("phone.send")])
    store.claim(waiting.id)
    store.hold_step(waiting.id, 0, "Send it to Sam?")
    case.services.schedules.add("the morning brief", Rule("daily", ((8, 30),)), "every day at 8:30 AM")
    case.services.memory.add("I prefer aisle seats")
    case.post("rules", {"text": "always check with me before texting anyone but Mom"})
    case.server.lifecycle = Lifecycle(resources={"local": Stub("local")}, clock=Clock())
    case.get("summary?notify=1")
    case.services.notifier.send("Qwen: needs your approval", "Text Sam that you're running late?", kind="approval",
                                target=f"task {waiting.id}", urgent=True)
    found = {"summary": case.get("summary?after=0&notify=1"), "tasks": case.get("tasks"),
             "personas": case.get("personas"), "capabilities": case.get("capabilities?check=1"),
             "memory": case.get("memory"), "settings": case.get("settings"), "setup": case.get("setup?name=mail")}
    found["settings"]["home"] = "/Users/you/assistant-home"
    return found


def sent_by_the_core(source: str) -> set[str]:
    """The message types the stream's code sends: the ``"type"`` of each dict it builds (its docstring's examples
    aren't code, so they don't count)."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "type" and isinstance(value, ast.Constant):
                    found.add(value.value)
    return found


def shape(value: Any) -> Any:
    """A JSON value's shape: every key, and each value's kind (a list by its first item)."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    return "null" if value is None else type(value).__name__


class FixtureTests(AppApiTestCase):
    def test_the_swift_tests_fixtures_are_the_real_apis_answers(self) -> None:
        for name, value in answers(self).items():
            with self.subTest(fixture=name):
                kept = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
                self.assertEqual(shape(kept), shape(value),
                                 f"{name}.json is no longer what the API answers: run python -m tests.test_macapp "
                                 "--write")


class SourceTests(unittest.TestCase):
    def test_the_app_calls_only_routes_the_core_has_and_every_route_of_its_api(self) -> None:
        app_routes = {route for _method, route in AppApi(None, None, AppNotices()).routes}  # type: ignore[arg-type]
        server_routes = {route for _method, route in voice_server._ROUTES}
        called = {path.split("?")[0] for path in re.findall(r'"(/api/[a-z/]+(?:\?[^"]*)?)', swift())}
        called |= set(re.findall(r"/api/stream", swift()))
        self.assertTrue(called, "the app calls the core")
        self.assertEqual(called - app_routes - server_routes, set(), "every route the app calls exists")
        self.assertEqual(app_routes - called, set(), "and the app covers the whole of its API")
        self.assertIn("/api/stream", called)

    def test_every_message_the_stream_sends_is_one_the_app_reads_and_back(self) -> None:
        core = STREAM.read_text(encoding="utf-8")
        sent = sent_by_the_core(core)
        read = set(re.findall(r'case "([a-z]+)":', (APP / "Sources" / "QwenKit" / "StreamMessages.swift").read_text(
            encoding="utf-8")))
        self.assertEqual(sent, {"ready", "state", "heard", "say", "reply", "stop", "done", "event", "error"})
        self.assertEqual(sent - read, set(), "the app reads every kind of message the core sends")
        written = set(re.findall(r'"type":\s*"([a-z]+)"', swift().replace('\\"', '"')))
        handled = set(re.findall(r'kind == "([a-z]+)"', core)) | {"hello"}
        self.assertEqual(written, {"hello", "played", "ack", "text", "stop"})
        self.assertEqual(written - handled, set(), "and the core handles every kind the app sends")

    def test_the_bundle_asks_for_what_the_app_uses(self) -> None:
        info = plistlib.loads((APP / "Info.plist").read_bytes())
        self.assertEqual((info["CFBundleExecutable"], info["CFBundlePackageType"], info["LSMinimumSystemVersion"]),
                         ("Qwen", "APPL", "14.0"))
        self.assertIs(info["LSUIElement"], True, "a menu bar app, without a Dock icon")
        for key in ("NSMicrophoneUsageDescription", "NSLocationUsageDescription"):
            self.assertGreater(len(info[key]), 20, f"{key}: macOS refuses the request without it")
        self.assertEqual(info["NSAppTransportSecurity"], {"NSAllowsLocalNetworking": True},
                         "plain HTTP to 127.0.0.1 only, never anywhere else")
        self.assertEqual({info["QwenHome"], info["QwenAssistant"]}, {"~/assistant-home", ""}, "build.sh fills these")

    def test_the_build_script_builds_with_xcodebuild_and_signs_the_bundle(self) -> None:
        script = APP / "build.sh"
        self.assertTrue(script.stat().st_mode & 0o100, "executable")
        text = script.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/bin/bash\n"))
        for needed in ("set -euo pipefail", "xcodebuild", "-scheme Qwen", "codesign --force --sign", "plutil -lint",
                       "QwenAssistant", "QwenHome", "swift test"):
            self.assertIn(needed, text)
        self.assertEqual(subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode, 0)
        manifest = (APP / "Package.swift").read_text(encoding="utf-8")
        self.assertTrue(manifest.startswith("// swift-tools-version:5.9"), "Swift 5 language mode")
        self.assertIn(".macOS(.v14)", manifest)

    def test_the_apps_children_get_the_launch_agents_path_and_arguments_the_core_takes(self) -> None:
        processes = (APP / "Sources" / "Qwen" / "Processes.swift").read_text(encoding="utf-8")
        self.assertIn(f'static let searchPath = "{PATH}"', processes)
        model = (APP / "Sources" / "Qwen" / "AppModel.swift").read_text(encoding="utf-8")
        self.assertIn('arguments: ["voice", "--serve"]', model)
        self.assertIn('arguments: ["wakeword", "listen", "--parent", String(getpid())]', model)
        parsed = _parser().parse_args(["wakeword", "listen", "--parent", "4242"])
        self.assertEqual(parsed.parent, 4242)
        self.assertTrue(_parser().parse_args(["voice", "--serve"]).serve)

    def test_the_token_goes_only_in_a_header_and_the_location_out_only_rounded(self) -> None:
        sources = swift()
        self.assertEqual(re.findall(r"\.write\(to:|createFile\(", sources), ["createFile("],
                         "the only file the app writes is its children's log")
        self.assertIn('forHTTPHeaderField: "X-Assistant-Token"', sources)
        self.assertNotIn("UserDefaults.standard.set(address", sources)
        reporter = (APP / "Sources" / "Qwen" / "SystemServices.swift").read_text(encoding="utf-8")
        found = re.search(r"let rounded = CLLocation\(latitude: Coordinates\.rounded\(point\.0\), longitude: "
                          r"Coordinates\.rounded\(point\.1\)\)\n.*\n.*reverseGeocodeLocation\(rounded\)", reporter)
        self.assertIsNotNone(found, "the town's name is asked with the rounded position, never the exact one")


if __name__ == "__main__" and "--write" in sys.argv:
    class Write(AppApiTestCase):
        def test_write(self) -> None:
            for name, value in answers(self).items():
                (FIXTURES / f"{name}.json").write_text(json.dumps(value, indent=2, sort_keys=True) + "\n",
                                                       encoding="utf-8")

    sys.argv.remove("--write")
    unittest.main(defaultTest="Write")
elif __name__ == "__main__":
    unittest.main()
