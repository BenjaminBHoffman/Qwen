"""Qwen's lifecycle (Q-LIFE1 to Q-LIFE4): the states on a fake clock with stand-in resources, a stand-in llama-server
run as a real child process, the power assertion, speech engines unloading on their own thread, the voice server's
API, the commands, and the scheduled job run."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from assistant.cli import main
from assistant.core.artifacts import Artifacts
from assistant.core.launchd import Programs, agents, stale_llama_agent
from assistant.core.lifecycle import (
    ASLEEP,
    AWAKE,
    DOZING,
    NOT_RUNNING,
    WORKING,
    EngineResource,
    Lifecycle,
    RemoteLifecycle,
    ResourceError,
    describe,
)
from assistant.core.llm import LLM, LocalBackend, ModelUnavailable
from assistant.core.localmodel import LlamaServer, flags
from assistant.core.power import PowerAssertion, on_battery
from assistant.core.remote import Devices
from assistant.plugins.jobs import cli as jobs_cli
from assistant.voice.server import VoiceServer, VoiceSettings
from assistant.voice.speech import _Background
from tests.helpers import TempDirTestCase, free_port, write_fake_cli
from tests.test_assistant import AssistantTestCase
from tests.voice_fakes import FakeConversation, FakeSpeaker

FAKE_LLAMA = '''
import json, signal, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

args = sys.argv[1:]
port = int(args[args.index("--port") + 1])
if "--crash" in args:
    sys.exit(3)
began = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ready = time.monotonic() - began > 0.3
        self.reply(200 if ready else 503, {"status": "ok"} if ready else {"error": {"message": "Loading model"}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.reply(200, {"choices": [{"message": {"role": "assistant", "content": "hello"}}],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 1}})

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
'''


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Stub:
    """A resource that starts and stops at once, or can't start at all."""

    external = False

    def __init__(self, name: str) -> None:
        self.name, self.problem, self.broken, self.up = name, "", False, False

    def running(self) -> bool:
        return self.up

    def start(self) -> None:
        self.up = not self.broken

    def ready(self, timeout: float) -> bool:
        return self.up

    def stop(self) -> None:
        self.up = False


def until(condition: Any, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


class LifecycleTestCase(TempDirTestCase):
    def make(self, **options: Any) -> Lifecycle:
        self.clock = Clock()
        self.stubs = {name: Stub(name) for name in ("speech", "voice", "local")}
        self.power = Stub("power")
        self.battery: bool | None = None
        options.setdefault("battery", lambda: self.battery)
        return Lifecycle(resources=self.stubs, power=self.power, journal=self.tmp / "lifecycle.jsonl", clock=self.clock,
                         power_poll=0.01, **options)

    def running(self) -> set[str]:
        return {name for name, stub in self.stubs.items() if stub.up}


class StateTests(LifecycleTestCase):
    def test_it_starts_dozing_and_sleeps_after_thirty_more_quiet_minutes(self) -> None:
        life = self.make()
        self.assertEqual((life.tick(), self.running()), (DOZING, set()))
        self.clock.advance(29 * 60)
        self.assertEqual(life.tick(), DOZING)
        self.clock.advance(60)
        self.assertEqual(life.tick(), ASLEEP)

    def test_a_request_wakes_it_and_quiet_minutes_make_it_doze_then_sleep(self) -> None:
        life = self.make()
        self.assertEqual(life.interaction("the Mac"), AWAKE)
        self.assertEqual(self.running(), {"speech", "voice", "local"})
        self.clock.advance(119)
        self.assertEqual(life.tick(), AWAKE)
        self.clock.advance(1)
        self.assertEqual(life.tick(), DOZING)
        self.assertEqual(self.running(), {"speech", "voice"}, "the model stops; speech stays, so waking is quick")
        self.clock.advance(30 * 60)
        self.assertEqual((life.tick(), self.running(), self.power.up), (ASLEEP, set(), False),
                         "nothing heavy runs while asleep")

    def test_work_makes_it_working_and_it_dozes_two_minutes_after_the_last_task(self) -> None:
        life = self.make()
        self.clock.advance(40 * 60)
        self.assertEqual(life.tick(), ASLEEP)
        with life.work("a job run"):
            self.assertEqual((life.state, self.running()), (WORKING, {"local"}), "work needs only the model")
            self.assertTrue(self.power.up, "the Mac is kept awake while work runs")
            self.clock.advance(600)
            self.assertEqual(life.tick(), WORKING)
        self.assertFalse(self.power.up)
        self.assertEqual((life.state, self.running()), (WORKING, {"local"}), "the model stays for more work")
        self.clock.advance(120)
        self.assertEqual((life.tick(), self.running()), (DOZING, set()))
        self.clock.advance(30 * 60)
        self.assertEqual(life.tick(), ASLEEP)

    def test_borrowing_the_model_doesnt_keep_it_from_sleeping(self) -> None:
        """A check for news that needs the model shows as working while it holds it; the quiet minutes go on."""
        life = self.make(grace=30)
        self.clock.advance(29.5 * 60)
        self.assertEqual(life.tick(), DOZING)
        with life.hold("local"):
            self.assertEqual((life.state, self.running(), self.power.up), (WORKING, {"local"}, True))
        self.clock.advance(29)
        self.assertEqual(life.tick(), WORKING, "kept a little longer, for the next call")
        self.clock.advance(1)
        self.assertEqual((life.tick(), self.running()), (ASLEEP, set()), "the quiet minutes kept counting")

    def test_the_owner_can_doze_sleep_and_wake_it_at_any_time(self) -> None:
        life = self.make()
        life.interaction("the Mac")
        self.assertEqual(life.sleep("the Mac"), DOZING)
        self.assertEqual(self.running(), {"speech", "voice"})
        self.assertEqual(life.wake("the Wake button"), AWAKE)
        self.assertEqual((life.sleep("the Mac", full=True), self.running()), (ASLEEP, set()))
        self.assertEqual(life.snapshot()["why"], "you asked me to sleep (the Mac)")
        with life.work("a report"):
            self.assertEqual(life.sleep("the Mac"), WORKING, "asking it to doze never stops work that runs")

    def test_heavy_work_waits_for_power_unless_battery_use_is_allowed(self) -> None:
        life = self.make()
        self.battery = True
        started = threading.Event()

        def task() -> None:
            with life.work("a report"):
                started.set()

        thread = threading.Thread(target=task)
        thread.start()
        self.assertTrue(until(lambda: life.snapshot()["waiting_for_power"] == ["a report"]))
        self.assertFalse(started.is_set())
        self.battery = False
        thread.join(5)
        self.assertTrue(started.is_set())
        self.assertEqual(life.snapshot()["waiting_for_power"], [])
        self.battery = True
        with life.work("checking for news", heavy=False):
            self.assertEqual(life.state, WORKING)
        allowed = self.make(on_battery="allow")
        self.battery = True
        with allowed.work("a report"):
            self.assertEqual(allowed.state, WORKING)

    def test_every_transition_is_journaled_and_reported(self) -> None:
        life = self.make()
        life.interaction("the Mac")
        self.clock.advance(120)
        life.tick()
        lines = [json.loads(line) for line in (self.tmp / "lifecycle.jsonl").read_text().splitlines()]
        moves = [(line["from"], line["to"]) for line in lines if line["event"] == "transition"]
        self.assertEqual(moves, [("off", DOZING), (DOZING, AWAKE), (AWAKE, DOZING)])
        events = [(line["event"], line.get("resource")) for line in lines if line["event"] != "transition"]
        self.assertIn(("started", "local"), events)
        self.assertIn(("stopped", "local"), events)
        snapshot = life.snapshot()
        self.assertEqual([(item["before"], item["after"]) for item in snapshot["transitions"]], moves)
        self.assertEqual(snapshot["why"], "2 minutes without a conversation or a task")
        text = describe(snapshot)
        self.assertTrue(text.startswith("Qwen is dozing (since "))
        self.assertIn("Running: speech recognition, the voice.", text)
        self.assertIn("Stopped: the local model.", text)
        self.assertIn("awake to dozing: 2 minutes without a conversation or a task", text)

    def test_a_resource_that_cant_start_is_reported_to_whoever_needs_it(self) -> None:
        life = self.make()
        self.stubs["local"].broken = True
        self.stubs["local"].problem = "llama-server isn't installed; run `brew install llama.cpp`."
        with self.assertRaisesRegex(ResourceError, "brew install llama.cpp"), life.hold("local", timeout=0):
            pass
        self.assertEqual(life.tick(), DOZING, "a failure stops nothing else, and leaves nothing held")


class EngineTests(unittest.TestCase):
    def test_an_engine_unloads_and_reloads_on_its_own_thread(self) -> None:
        class Model:
            def __init__(self) -> None:
                self.home = threading.get_ident()

            def run(self) -> str:
                if threading.get_ident() != self.home:
                    raise RuntimeError("There is no Stream(gpu, 0) in current thread.")
                return "ok"

        loads: list[Model] = []
        engine = _Background(lambda: loads.append(Model()) or loads[-1])
        cleared: list[int] = []
        with mock.patch.dict(sys.modules, {"mlx.core": types.SimpleNamespace(clear_cache=lambda: cleared.append(1))}):
            resource = EngineResource("speech", engine)
            self.assertFalse(resource.running())
            self.assertTrue(resource.ready(5), "it loads on demand")
            self.assertEqual(engine.call(engine.model().run), "ok")
            resource.stop()
            self.assertEqual((engine.available, resource.running(), cleared), (False, False, [1]))
            model = engine.model(wait=5)
            self.assertEqual((engine.call(model.run), len(loads)), ("ok", 2), "used again, it loads again")

    def test_a_model_that_failed_to_load_isnt_tried_again_for_a_minute(self) -> None:
        tries: list[int] = []

        def broken() -> Any:
            tries.append(1)
            raise OSError("not downloaded")

        engine = _Background(broken)
        self.assertFalse(engine.wait_ready(5))
        self.assertFalse(engine.wait_ready(0.1))
        self.assertEqual(len(tries), 1)
        self.assertIn("not downloaded", engine.problem)
        engine.retry_after = 0
        self.assertFalse(engine.wait_ready(5))
        self.assertEqual(len(tries), 2)


class LlamaServerTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.script = write_fake_cli(self.tmp, "llama-server", FAKE_LLAMA)
        self.port = free_port()

    def server(self, *extra: str, **options: Any) -> LlamaServer:
        made = LlamaServer([str(self.script), "--port", str(self.port), *extra], port=self.port,
                           logs=self.tmp / "logs", pid_file=self.tmp / "llama.pid", **options)
        self.addCleanup(made.stop)
        return made

    def test_it_starts_once_waits_for_its_health_and_stops(self) -> None:
        llama = self.server()
        self.assertFalse(llama.running())
        llama.start()
        first = llama._process
        llama.start()
        self.assertIs(llama._process, first, "one at a time")
        self.assertEqual(json.loads((self.tmp / "llama.pid").read_text()), {"pid": first.pid, "port": self.port})
        self.assertTrue(llama.ready(10), "ready once /health answers 200, after its 503s")
        llama.stop()
        self.assertEqual((llama.running(), first.poll() is not None, (self.tmp / "llama.pid").exists()),
                         (False, True, False))

    def test_a_server_it_didnt_start_is_used_and_never_stopped(self) -> None:
        other = subprocess.Popen([str(self.script), "--port", str(self.port)])
        self.addCleanup(lambda: (other.terminate(), other.wait(5)))
        llama = self.server()
        self.assertTrue(until(llama.running))
        self.assertTrue(llama.external)
        self.assertIn("launchctl bootout gui/$(id -u)/com.assistant.llama", llama.problem)
        llama.stop()
        self.assertIsNone(other.poll(), "someone else's server keeps running")

    def test_one_it_started_before_a_crash_is_found_again_and_stopped(self) -> None:
        first = self.server()
        first.start()
        self.assertTrue(first.ready(10))
        orphan, first._process = first._process, None
        again = self.server()
        self.assertEqual((again.running(), again.external), (True, False), "adopted by its PID file")
        again.stop()
        self.assertEqual(orphan.wait(1), 0, "it ended at the SIGTERM before stop returned, as llama-server does")

    def test_a_server_that_keeps_crashing_is_started_at_most_three_times_in_five_minutes(self) -> None:
        clock = Clock()
        llama = self.server("--crash", clock=clock)
        for _ in range(3):
            llama.start()
            self.assertTrue(until(lambda: not llama.running()))
        llama.start()
        self.assertIn("stopped 3 times in 5 minutes", llama.problem)
        self.assertFalse(llama.running())
        clock.advance(301)
        llama.start()
        self.assertEqual(llama.problem, "", "after five minutes it tries again")

    def test_the_model_layer_holds_the_model_for_each_call(self) -> None:
        clock = Clock()
        life = Lifecycle(resources={"local": self.server()}, clock=clock)
        backend = LocalBackend(f"http://127.0.0.1:{self.port}/v1")
        backend.ensure = lambda: life.hold("local", timeout=10)
        llm = LLM({"local": backend})
        self.assertEqual(llm.text("local/qwen4", system="s", prompt="hi", step="test"), "hello")
        self.assertEqual(life.state, WORKING, "held a little after the call")
        clock.advance(121)
        self.assertEqual(life.tick(), DOZING)
        self.assertFalse(life.snapshot()["resources"]["local"]["running"])
        broken = Lifecycle(resources={"local": self.server("--crash")}, clock=clock)
        backend.ensure = lambda: broken.hold("local", timeout=5)
        with self.assertRaisesRegex(ModelUnavailable, "isn't available"):
            backend.complete(*_one_call())


def _one_call() -> tuple[Any, Any]:
    from assistant.core.llm import Message, Request
    from assistant.core.modelref import ModelRef

    return ModelRef.parse("local/qwen4"), Request("s", (Message("user", "hi"),), None, "output", 16, False, 10)


class PowerTests(unittest.TestCase):
    def test_pmset_says_where_the_power_comes_from(self) -> None:
        def answer(text: str) -> Any:
            return lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=text, stderr="")

        def missing(*args: Any, **kwargs: Any) -> Any:
            raise FileNotFoundError("pmset")

        self.assertIs(on_battery(answer("Now drawing from 'Battery Power'\n -InternalBattery-0\t80%\n")), True)
        self.assertIs(on_battery(answer("Now drawing from 'AC Power'\n")), False)
        self.assertIsNone(on_battery(answer("")))
        self.assertIsNone(on_battery(missing))

    def test_the_assertion_is_one_process_that_ends_when_it_stops(self) -> None:
        held = PowerAssertion([sys.executable, "-c", "import time; time.sleep(60)"])
        held.start()
        first = held._process
        held.start()
        self.assertIs(held._process, first)
        held.stop()
        self.assertEqual((held.running(), first.poll() is not None), (False, True))
        with mock.patch("shutil.which", return_value="/usr/bin/caffeinate"):
            self.assertEqual(PowerAssertion()._argv(), ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])


class ServerTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stubs = {name: Stub(name) for name in ("speech", "voice", "local")}
        self.life = Lifecycle(resources=self.stubs, clock=Clock())
        self.server = VoiceServer(FakeConversation(), settings=VoiceSettings(port=0),
                                  devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"),
                                  artifacts=Artifacts(self.tmp / "artifacts"), state_path=self.tmp / "voice.json",
                                  speaker=FakeSpeaker(), lifecycle=self.life)
        self.server.start()
        self.addCleanup(self.server.stop)

    def call(self, method: str, path: str, body: Any = None, **headers: str) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        merged = {"Host": f"127.0.0.1:{self.server.port}", **headers}
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None:
            merged["Content-Type"] = "application/json"
        connection.request(method, path, body=payload, headers=merged)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        if "json" not in (response.getheader("Content-Type") or ""):
            return response.status, data
        return response.status, json.loads(data or b"null")

    def token(self) -> dict[str, str]:
        return {"X-Assistant-Token": self.server.token}

    def test_the_state_needs_the_token_and_the_owners_requests_wake_it(self) -> None:
        self.assertEqual(self.call("GET", "/api/lifecycle")[0], 401)
        self.assertEqual(self.call("GET", "/api/lifecycle", **self.token())[1]["state"], DOZING)
        origin = {"Origin": f"http://127.0.0.1:{self.server.port}"}
        self.assertEqual(self.call("POST", "/api/tts", {"text": "Okay."}, **self.token(), **origin)[0], 200)
        self.assertEqual(self.life.state, DOZING, "Qwen's own replies don't wake it")
        self.assertEqual(self.call("POST", "/api/say", {"text": "hello"}, **self.token(), **origin)[0], 200)
        self.assertEqual(self.life.state, AWAKE)
        self.assertEqual(self.call("GET", "/api/events?after=0", **self.token())[1]["lifecycle"], AWAKE)

    def test_wake_doze_and_sleep_from_the_window_or_terminal(self) -> None:
        for action, state in (("doze", DOZING), ("wake", AWAKE), ("sleep", ASLEEP)):
            with self.subTest(action=action):
                status, snapshot = self.call("POST", "/api/lifecycle", {"action": action}, **self.token())
                self.assertEqual((status, snapshot["state"]), (200, state))
        self.assertEqual(self.call("POST", "/api/lifecycle", {"action": "explode"}, **self.token())[0], 400)
        evil = {"Origin": "https://evil.example"}
        self.assertEqual(self.call("POST", "/api/lifecycle", {"action": "wake"}, **self.token(), **evil)[0], 403)

    def test_programs_on_the_mac_can_ask_for_a_model_and_remote_devices_cant(self) -> None:
        self.assertEqual(self.call("POST", "/api/lifecycle/need", {"resource": "local"}, **self.token()),
                         (200, {"ready": True}))
        self.assertEqual((self.life.state, self.stubs["local"].up), (WORKING, True))
        remote = {"X-Forwarded-For": "100.64.0.2"}
        self.assertEqual(self.call("POST", "/api/lifecycle/need", {"resource": "local"}, **self.token(), **remote)[0],
                         403)
        self.assertEqual(self.call("POST", "/api/lifecycle/need", {"resource": "disk"}, **self.token())[0], 400)
        self.stubs["speech"].broken, self.stubs["speech"].problem = True, "Parakeet couldn't load: no disk space."
        self.assertEqual(self.call("POST", "/api/lifecycle/need", {"resource": "speech"}, **self.token()),
                         (503, {"error": "Parakeet couldn't load: no disk space."}))

    def test_commands_and_other_processes_reach_the_running_server(self) -> None:
        remote = RemoteLifecycle(self.tmp / "voice.json")
        self.assertEqual(remote.snapshot()["state"], DOZING)
        with remote.hold("local"):
            self.assertTrue(self.stubs["local"].up)
        self.assertEqual(remote.act("wake")["state"], AWAKE)
        nobody = RemoteLifecycle(self.tmp / "missing.json")
        self.assertIsNone(nobody.snapshot())
        with nobody.hold("local"):
            pass
        home = self.tmp / "home"
        (home / "data").mkdir(parents=True)
        (home / "data" / "voice.json").write_text((self.tmp / "voice.json").read_text())
        for args, code, first in ((["status"], 0, "Qwen is awake"), (["sleep", "--full"], 0, "Qwen is working"),
                                  (["wake"], 0, "Qwen is awake")):
            with self.subTest(args=args):
                lines: list[str] = []
                self.assertEqual(main(["--home", str(home), *args], out=lines.append), code)
                self.assertTrue(lines[0].startswith(first), lines[0])
        asleep = RemoteLifecycle(self.tmp / "voice.json").act("sleep")
        self.assertIn("a model is in use in the background", asleep["why"],
                      "asking it to sleep never stops a model another program holds")
        lines = []
        self.assertEqual(main(["--home", str(self.tmp / "nowhere"), "status"], out=lines.append), 1)
        self.assertEqual(lines, [NOT_RUNNING])


class AgentAndRunTests(TempDirTestCase):
    def test_the_lifecycle_runs_the_model_unless_it_is_external(self) -> None:
        programs = Programs(Path("/Users/owner/assistant-home"), Path("/opt/assistant/bin/assistant"),
                            Path("/opt/homebrew/bin/llama-server"))
        self.assertNotIn("com.assistant.llama", agents(programs))
        external = agents(programs, local_model="external")["com.assistant.llama"]["ProgramArguments"]
        self.assertEqual(external[1:], flags(8080, sleep_idle=True))
        self.assertNotIn("--sleep-idle-seconds", flags(8080), "the lifecycle stops a managed server itself")
        self.assertEqual(stale_llama_agent(self.tmp, "managed"), "")
        (self.tmp / "com.assistant.llama.plist").write_text("old")
        self.assertIn("launchctl bootout gui/$(id -u)/com.assistant.llama", stale_llama_agent(self.tmp, "managed"))
        self.assertEqual(stale_llama_agent(self.tmp, "external"), "")

    def test_a_scheduled_job_run_waits_for_power_and_keeps_the_mac_awake(self) -> None:
        home = str(self.tmp / "home")
        main(["--home", home, "init"], out=lambda _line: None)
        lines: list[str] = []
        with (mock.patch.object(jobs_cli, "on_battery", return_value=True),
              mock.patch.object(jobs_cli, "_plugin") as plugin):
            self.assertEqual(main(["--home", home, "jobs", "run", "--scheduled"], out=lines.append), 0)
        self.assertIn("on battery power", lines[0])
        plugin.assert_not_called()
        with (mock.patch.object(jobs_cli, "on_battery", return_value=False),
              mock.patch.object(jobs_cli, "_plugin") as plugin, mock.patch.object(jobs_cli, "held_awake") as awake,
              mock.patch.object(jobs_cli, "_print")):
            self.assertEqual(main(["--home", home, "jobs", "run", "--scheduled", "--limit", "2"], out=lines.append), 0)
        plugin.return_value.run_once.assert_called_once_with(limit=2)
        awake.assert_called_once_with()


class SleepCommandTests(AssistantTestCase):
    def test_go_to_sleep_dozes_when_there_is_a_lifecycle(self) -> None:
        self.assertIn("nothing to put to sleep", self.first("go to sleep").say)
        self.services.lifecycle = Lifecycle(clock=Clock())
        self.services.lifecycle.interaction()
        self.assertEqual(self.first("please go to sleep").say, "Okay, I'll doze. Talk to me when you need me.")
        self.assertEqual(self.services.lifecycle.state, DOZING)


if __name__ == "__main__":
    unittest.main()
