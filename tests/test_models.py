"""The model layer: settings, file discovery and flags, residency under the 64 GB budget, the gateway, the client."""

from __future__ import annotations

import json
import threading
import time
import unittest

from fakes import FakeLlama, FakeServer, TempHome

from qwenbot import settings
from qwenbot.models import catalog
from qwenbot.models.client import ModelClient, ModelError, extract_json
from qwenbot.models.gateway import Gateway
from qwenbot.models.memory import CRITICAL, NORMAL
from qwenbot.models.scheduler import ModelBusy, Scheduler
from qwenbot.models.server import EngineServer, LlamaServer, ServerError
from qwenbot.util import net


def make_specs(home, ports=None, *, separate_coder=True):
    """All three cores (a separate coder configured), each reading its files from a folder in the test's home."""
    configured = settings.Settings()
    if separate_coder:
        configured.models.coder = settings.ModelSettings("example/Cascade-3-GGUF", "Q3_K_M", 65536, "on", 24.0)
    specs = catalog.specs(configured, home)
    return {role: catalog.Spec(**{**spec.__dict__, "port": (ports or {}).get(role, spec.port),
                                  "folder_override": home.models / role})
            for role, spec in specs.items()}


class SettingsTests(TempHome):
    def test_defaults_without_a_file_and_round_trip(self):
        loaded = settings.load(self.home)
        self.assertEqual(loaded.models.brain.quant, "UD-Q4_K_M")
        settings.save(self.home, loaded)
        text = self.home.settings_file.read_text()
        self.assertIn("Muse Glimmer 1.5", text)
        again = settings.load(self.home)
        self.assertEqual(again, loaded)

    def test_update_by_dotted_names_and_refusals(self):
        changed = settings.update(self.home, {"corner": "top-left", "noca.mac_approval": "once_per_project"})
        self.assertEqual(changed.corner, "top-left")
        self.assertEqual(settings.load(self.home).noca.mac_approval, "once_per_project")
        with self.assertRaises(settings.SettingsError):
            settings.update(self.home, {"corner": "middle"})
        with self.assertRaises(settings.SettingsError):
            settings.update(self.home, {"no.such": 1})

    def test_unknown_keys_are_ignored_and_bad_kinds_named(self):
        self.home.settings_file.write_text("name: Iris\nshiny: true\nmodels:\n  budget_gb: 40\n")
        loaded = settings.load(self.home)
        self.assertEqual((loaded.name, loaded.models.budget_gb), ("Iris", 40.0))
        self.home.settings_file.write_text("port: lots\n")
        with self.assertRaisesRegex(settings.SettingsError, "port must be a whole number"):
            settings.load(self.home)


class CatalogTests(TempHome):
    def test_split_weights_choose_the_first_shard_and_skip_aux_files(self):
        spec = make_specs(self.home)["brain"]
        spec.folder.mkdir(parents=True)
        for name in ("Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf", "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
                     "mmproj-F16.gguf", "mtp-Qwen4-UD-Q4_K_M.gguf", "Qwen4-35B-A3B-UD-Q2_K_XL.gguf"):
            (spec.folder / name).write_bytes(b"")
        self.assertEqual(spec.weights().name, "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf")
        self.assertIsNone(spec.projector(), "the brain is language-only now; Glimmer works NOCA's screens")
        command = spec.command("llama-server")
        self.assertNotIn("--mmproj", command)
        self.assertIn("--lazy-mode", command)
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        self.assertNotIn("--lazy-mode", spec.command("llama-server", without=frozenset({"saver"})))

    def test_missing_weights_say_how_to_download(self):
        with self.assertRaisesRegex(FileNotFoundError, "qwenbot models download coder"):
            make_specs(self.home)["coder"].command("llama-server")

    def test_template_kwargs_per_role_and_aliases(self):
        specs = make_specs(self.home)
        self.assertEqual(specs["brain"].template_kwargs(), {"reasoning_effort": "off"})
        self.assertEqual(specs["orchestrator"].template_kwargs(), {"reasoning_effort": "high"})
        self.assertEqual(specs["coder"].template_kwargs(), {"enable_thinking": True})
        self.assertEqual(catalog.role_of("noca/planning"), "orchestrator")
        self.assertEqual(catalog.role_of("noca/general"), "orchestrator")
        self.assertIsNone(catalog.role_of("gpt-5"))

    def test_glimmer_codes_unless_a_separate_coder_is_set(self):
        merged = make_specs(self.home, separate_coder=False)
        self.assertEqual(sorted(merged), ["brain", "orchestrator"])
        self.assertEqual(catalog.role_of("coder", merged), "orchestrator")
        self.assertEqual(catalog.role_of("coder", make_specs(self.home)), "coder")

    def test_glimmers_draft_and_projector_for_llama_cpp(self):
        spec = make_specs(self.home)["orchestrator"]
        spec.folder.mkdir(parents=True)
        for name in ("Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf", "dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf",
                     "mmproj-Muse-Glimmer-1.5-30B-INT4.gguf"):
            (spec.folder / name).write_bytes(b"")
        command = spec.llama_command("llama-server")
        self.assertEqual(command[command.index("-m") + 1].rsplit("/", 1)[-1], "Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf")
        self.assertEqual(command[command.index("-md") + 1].rsplit("/", 1)[-1],
                         "dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf")
        self.assertIn("draft-dflash2", command)
        self.assertIn("mmproj-Muse-Glimmer-1.5-30B-INT4.gguf", command[command.index("--mmproj") + 1])
        self.assertNotIn("-md", spec.llama_command("llama-server", without=frozenset({"speed"})))

    def test_splash_commands_and_request_options(self):
        specs = make_specs(self.home)
        brain = specs["brain"].splash_command("splash")
        self.assertEqual(brain[:4], ["splash", "serve", "--model", "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"])
        self.assertIn("--language-only", brain)
        self.assertEqual(brain[brain.index("--max-memory") + 1], "24G")
        self.assertEqual(specs["brain"].request_options("splash"),
                         {"temperature": 0.7, "top_p": 0.8, "reasoning_effort": "none"})
        self.assertEqual(specs["orchestrator"].request_options("splash")["reasoning_effort"], "high")
        self.assertNotIn("top_k", specs["orchestrator"].request_options("splash"))


class ServerFallbackTests(TempHome):
    def test_a_rejected_flag_group_is_dropped_and_named(self):
        spec = make_specs(self.home)["brain"]
        spec.folder.mkdir(parents=True)
        (spec.folder / "q-UD-Q4_K_M.gguf").write_bytes(b"")
        launched = []

        class Process:
            def __init__(self, command, **kwargs):
                launched.append(command)
                self.pid, self.returncode = 99, None
                self._exit = "--spec-type" in command
                if self._exit:
                    kwargs["stdout"].write(b"error: invalid argument: --spec-type\n")

            def poll(self):
                return 1 if self._exit else None

            def terminate(self):
                self._exit = True

            def wait(self, timeout=None):
                return 1

        health = lambda url: None if not launched or "--spec-type" in launched[-1] else 200  # noqa: E731
        server = LlamaServer(spec, self.home.logs, self.home.data / "brain.pid", binary="llama-server",
                             popen=Process, identify=lambda pid: "", health=health)
        server.start(ready_timeout=5)
        self.assertEqual(server.dropped, ["speed"])
        self.assertNotIn("--spec-type", launched[-1])
        self.assertIn("--lazy-mode", launched[-1])

    def test_splash_failing_falls_back_to_llama_cpp_once(self):
        spec = make_specs(self.home)["brain"]
        started = []

        class Engine:
            def __init__(self, engine, ok):
                self.engine, self.ok, self.problem, self.dropped, self.up = engine, ok, "", [], False

            pid = 7

            def running(self):
                return self.up

            def start(self, ready_timeout=600):
                started.append(self.engine)
                if not self.ok:
                    raise ServerError(f"{self.engine} said no")
                self.up = True

            def stop(self):
                self.up = False

        splash, llama = Engine("splash", False), Engine("llama.cpp", True)
        server = EngineServer(spec, self.home.logs, self.home.data, make={"splash": lambda: splash,
                                                                          "llama.cpp": lambda: llama})
        server.start()
        self.assertEqual((server.engine, started), ("llama.cpp", ["splash", "llama.cpp"]))
        server.stop()
        server.start()
        self.assertEqual(started, ["splash", "llama.cpp", "llama.cpp"], "a failed engine isn't retried this run")
        self.assertIn("splash said no", server.fallbacks["splash"])


class SchedulerTests(TempHome):
    def setUp(self):
        super().setUp()
        self.specs = make_specs(self.home)
        self.servers = {role: FakeServer(role) for role in catalog.ROLES}
        self.pressure = NORMAL
        self.scheduler = Scheduler(self.specs, self.servers, budget_gb=46.0, pressure=lambda: self.pressure,
                                   resident=lambda pid: None)

    def test_brain_and_orchestrator_fit_together(self):
        self.scheduler.set_presence("awake")
        with self.scheduler.hold("brain"), self.scheduler.hold("orchestrator"):
            self.assertTrue(self.servers["brain"].up and self.servers["orchestrator"].up)

    def test_coding_waits_while_awake_then_takes_the_brains_room_when_dozing(self):
        self.scheduler.set_presence("awake")
        self.scheduler.release(self.scheduler.acquire("brain"))
        got = []
        worker = threading.Thread(target=lambda: got.append(self.scheduler.acquire("coder", timeout=10)))
        worker.start()
        time.sleep(0.8)
        self.assertFalse(got, "the coder mustn't evict the brain while the owner is talking")
        self.scheduler.set_presence("dozing")
        worker.join(5)
        self.assertTrue(got and self.servers["coder"].up)
        self.assertFalse(self.servers["brain"].up)

    def test_waking_preempts_background_work_for_the_brain(self):
        self.scheduler.set_presence("dozing")
        orchestrator = self.scheduler.acquire("orchestrator")
        coder = self.scheduler.acquire("coder")

        def finish_when_preempted():
            coder.cancel.wait(5)
            self.scheduler.release(coder)

        threading.Thread(target=finish_when_preempted).start()
        self.scheduler.set_presence("awake")
        brain = self.scheduler.acquire("brain", urgent=True, preemptible=False, timeout=5)
        self.assertTrue(coder.preempted)
        self.assertFalse(orchestrator.preempted and self.servers["coder"].up)
        self.assertTrue(self.servers["brain"].up)
        self.scheduler.release(brain)
        self.scheduler.release(orchestrator)

    def test_tick_unloads_the_brain_after_dozing_and_idle_models_later(self):
        clock = [0.0]
        scheduler = Scheduler(self.specs, self.servers, budget_gb=46.0, pressure=lambda: NORMAL,
                              resident=lambda pid: None, clock=lambda: clock[0], presence="awake")
        scheduler.release(scheduler.acquire("brain"))
        scheduler.release(scheduler.acquire("orchestrator"))
        scheduler.set_presence("dozing")
        clock[0] = 31
        self.assertEqual(scheduler.tick(), ["brain"])
        clock[0] = 700
        self.assertEqual(scheduler.tick(), ["orchestrator"])

    def test_critical_pressure_loads_nothing_new_without_unloading(self):
        self.scheduler.set_presence("dozing")
        held = self.scheduler.acquire("orchestrator")
        self.pressure = CRITICAL
        with self.assertRaises(ModelBusy):
            self.scheduler.acquire("coder", timeout=1)
        with self.assertRaises(ModelBusy):
            self.scheduler.acquire("brain", timeout=1)
        self.scheduler.release(held)
        with self.assertRaises(ModelBusy):
            self.scheduler.acquire("brain", timeout=1)
        with self.scheduler.hold("brain", urgent=True, timeout=3):
            self.assertFalse(self.servers["orchestrator"].up)

    def test_measured_sizes_only_tighten_the_budget(self):
        from qwenbot.models.memory import Observed
        observed = Observed(self.home.observed)
        observed.record("orchestrator", 30.0)
        observed.record("orchestrator", 10.0)
        scheduler = Scheduler(self.specs, self.servers, budget_gb=46.0, observed=observed, pressure=lambda: NORMAL)
        self.assertEqual(scheduler.size("orchestrator"), 30.0)
        self.assertEqual(scheduler.size("brain"), 24.0)

    def test_a_failed_load_is_reported_and_frees_the_slot(self):
        self.servers["coder"].fail = True
        with self.assertRaises(ModelBusy):
            self.scheduler.acquire("coder", timeout=2)
        self.assertIn("failed", self.scheduler.status()["roles"]["coder"]["problem"])
        with self.scheduler.hold("orchestrator", timeout=2):
            pass


class GatewayTests(TempHome):
    def setUp(self):
        super().setUp()
        self.llama = FakeLlama(self._answer)
        self.specs = make_specs(self.home, {role: self.llama.port for role in catalog.ROLES})
        self.servers = {role: FakeServer(role) for role in catalog.ROLES}
        self.scheduler = Scheduler(self.specs, self.servers, budget_gb=46.0, pressure=lambda: NORMAL,
                                   resident=lambda pid: None)
        self.gateway = Gateway(self.scheduler, self.specs, port=0, acquire_timeout=5)
        self.gateway.start()

    def tearDown(self):
        self.gateway.stop()
        self.llama.close()
        super().tearDown()

    def _answer(self, body):
        if body.get("stream"):
            return [{"content": "Hel"}, {"content": "lo."}] * (40 if body.get("long") else 1)
        return {"choices": [{"message": {"content": json.dumps(body.get("chat_template_kwargs"))},
                             "finish_reason": "stop"}]}

    def test_requests_load_the_role_and_get_its_template_options(self):
        reply = ModelClient(self.gateway.url).chat("noca/planning", [{"role": "user", "content": "hi"}])
        self.assertEqual(json.loads(reply.content), {"reasoning_effort": "high"})
        self.assertTrue(self.servers["orchestrator"].up)
        for _ in range(50):
            if self.scheduler.status()["roles"]["orchestrator"]["in_use"] == 0:
                break
            time.sleep(0.02)
        self.assertEqual(self.scheduler.status()["roles"]["orchestrator"]["in_use"], 0)
        self.assertEqual(self.llama.bodies[-1]["top_k"], 64)

    def test_requests_are_shaped_for_splash(self):
        prepared = self.gateway.prepare("brain", {"model": "brain", "messages": []}, "splash")
        self.assertEqual(prepared["model"], "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M")
        self.assertEqual(prepared["reasoning_effort"], "none")
        self.assertNotIn("chat_template_kwargs", prepared)
        mine = self.gateway.prepare("orchestrator", {"model": "coder", "reasoning_effort": "low"}, "splash")
        self.assertEqual(mine["reasoning_effort"], "low")
        llama = self.gateway.prepare("orchestrator", {"model": "coder", "reasoning_effort": "low"}, "llama.cpp")
        self.assertEqual(llama["chat_template_kwargs"], {"reasoning_effort": "low"})
        self.assertNotIn("reasoning_effort", llama)

    def test_the_requests_own_options_win(self):
        reply = ModelClient(self.gateway.url).chat("brain", [{"role": "user", "content": "hi"}],
                                                   extra={"chat_template_kwargs": {"reasoning_effort": "low"}})
        self.assertEqual(json.loads(reply.content), {"reasoning_effort": "low"})

    def test_web_pages_and_unknown_models_are_refused(self):
        url = f"{self.gateway.url}/v1/chat/completions"
        page = net.post_json(url, {"model": "brain", "messages": []}, timeout=5, headers={"Origin": "http://evil"})
        self.assertEqual(page.status, 403)
        plain = net.request("POST", url, body=b"{}", headers={"Content-Type": "text/plain"}, timeout=5)
        self.assertEqual(plain.status, 415)
        unknown = net.post_json(url, {"model": "gpt-9", "messages": []}, timeout=5)
        self.assertEqual(unknown.status, 404)

    def test_streams_pass_through_as_they_come(self):
        pieces = list(ModelClient(self.gateway.url).stream("brain", [{"role": "user", "content": "hi"}]))
        text = "".join(piece for kind, piece in pieces if kind == "text")
        self.assertEqual(text, "Hello.")
        self.assertEqual(pieces[-1][0], "reply")

    def test_a_preempted_stream_is_cut_off_and_retryable(self):
        self.llama.delay = 0.05
        self.scheduler.set_presence("dozing")
        client = ModelClient(self.gateway.url)
        events, errors = [], []

        def background():
            try:
                for event in client.stream("coder", [{"role": "user", "content": "go"}], urgent=False,
                                           extra={"long": True}):
                    events.append(event)
            except ModelError as exc:
                errors.append(str(exc))

        worker = threading.Thread(target=background)
        worker.start()
        time.sleep(0.4)
        self.scheduler.set_presence("awake")
        lease = self.scheduler.acquire("brain", urgent=True, preemptible=False, timeout=5)
        worker.join(5)
        self.scheduler.release(lease)
        self.assertTrue(errors, "the background stream should have been told it was preempted")
        self.assertTrue(self.servers["brain"].up)
        self.assertFalse(self.servers["coder"].up)


class ClientTests(unittest.TestCase):
    def test_extract_json_from_fences_and_prose(self):
        self.assertEqual(extract_json('Plan:\n```json\n{"a": [1, 2]}\n```'), {"a": [1, 2]})
        self.assertEqual(extract_json('Here you go: [{"x": 1}] thanks'), [{"x": 1}])
        self.assertIsNone(extract_json("no json here {oops"))

    def test_background_calls_retry_when_busy(self):
        answers = iter([503, 503, 200])
        waits = []

        class Response:
            def __init__(self, status):
                self.status = status

            def json(self):
                if self.status == 200:
                    return {"choices": [{"message": {"content": "done"}}]}
                return {"error": {"type": "qwen_busy", "message": "busy"}}

        original = net.post_json
        net.post_json = lambda *a, **k: Response(next(answers))
        try:
            reply = ModelClient("http://127.0.0.1:9", sleep=waits.append).chat("coder", [])
        finally:
            net.post_json = original
        self.assertEqual(reply.content, "done")
        self.assertEqual(waits, [2.0, 4.0])


if __name__ == "__main__":
    unittest.main()
