"""The workspace window (decision 43): the workbench's desktop through a tunnel the core keeps open, the routes the
app opens it with, and the trail of what Qwen runs and writes there."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fakes import FakeClient, FakeServer, FakeWorkspace, TempHome

from qwenbot.agents.workspace import Workspace
from qwenbot.models import catalog
from qwenbot.noca.cli import NocaError
from qwenbot.noca.desktop import Desktop, DesktopError, vnc_password
from qwenbot.noca.targets import TargetError
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.util import net
from qwenbot.util.procs import Done
from qwenbot.work.trail import Trail


class Child:
    """A ``noca vm tunnel`` process: running until it's stopped, or until it exits by itself (``exits``)."""

    def __init__(self, exits: bool = False) -> None:
        self.code = 1 if exits else None
        self.stopped = False

    def poll(self):
        return self.code

    def terminate(self) -> None:
        self.stopped, self.code = True, -15

    def wait(self, timeout=None):
        return self.code

    def kill(self) -> None:
        self.code = -9


class Noca:
    """Just enough of the noca command for the desktop: its binary, environment, and ``vm credentials``."""

    binary, env = "/usr/local/bin/noca", {"DOCKER_HOST": "unix:///tmp/colima.sock"}  # changes, as noca's are

    def __init__(self, answers: dict[tuple[str, ...], str] | None = None) -> None:
        self.answers = answers or {}
        self.asked: list[tuple[str, ...]] = []

    def call(self, *args: str, timeout: float = 300, check: bool = True):
        self.asked.append(args)
        if args not in self.answers:
            raise NocaError(f"`noca {' '.join(args)}` failed (exit 1)")
        return Done(0, self.answers[args], "")


class DesktopCase(TempHome):
    def setUp(self):
        super().setUp()
        self.up = False  # whether the tunnel answers on its port
        self.started: list[list[str]] = []
        self.children: list[Child] = []
        self.environments: list[dict | None] = []
        self.exits = False
        self.log_line = ""
        self.noca = Noca({("vm", "credentials", "vm-1", "--output", "json"):
                          '{"vnc": {"password": "s3cret&#1"}, "ssh": {"password": "other"}}'})
        self.now = [0.0]

    def popen(self, argv, **options):
        self.started.append(argv)
        self.environments.append(options.get("env"))
        if self.log_line:
            options["stdout"].write(self.log_line.encode() + b"\n")
        child = Child(exits=self.exits)
        self.children.append(child)
        if not self.exits:
            self.up = True
        return child

    def desktop(self) -> Desktop:
        def sleep(seconds: float) -> None:
            self.now[0] += seconds

        return Desktop(self.noca, self.home.logs, popen=self.popen, answers=lambda url: self.up,
                       clock=lambda: self.now[0], sleep=sleep)


class TunnelTests(DesktopCase):
    def test_the_tunnel_is_started_kept_and_started_again_when_it_stops_answering(self):
        desktop = self.desktop()
        view = desktop.open("vm-1")
        self.assertEqual(self.started, [["/usr/local/bin/noca", "vm", "tunnel", "vm-1", "--local-port", "47650"]])
        parts = urlsplit(view["url"])
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", "http://127.0.0.1:47650/vnc.html")
        self.assertEqual(parse_qs(parts.query), {"view_only": ["1"]})  # watching only, unless asked
        fragment = parse_qs(parts.fragment)
        self.assertEqual(fragment["password"], ["s3cret&#1"])  # in the fragment, which the page never sends
        self.assertEqual((fragment["autoconnect"], fragment["resize"]), (["1"], ["scale"]))
        self.assertEqual((view["signed_in"], view["port"], view["vm"]), (True, 47650, "vm-1"))
        desktop.open("vm-1", view_only=False)
        self.assertEqual(len(self.started), 1)  # the same tunnel, still answering
        self.up = False  # the helper died, or the VM restarted
        self.assertIn("view_only=0", desktop.open("vm-1", view_only=False)["url"])
        self.assertEqual(len(self.started), 2)
        self.assertTrue(self.children[0].stopped)
        desktop.open("vm-2")
        self.assertEqual(self.started[-1][3], "vm-2")  # another workbench: another tunnel
        desktop.stop()
        self.assertTrue(self.children[-1].stopped)

    def test_the_tunnel_gets_the_whole_environment_with_nocas_changes_on_top(self):
        # Found live: given only noca's DOCKER_HOST, `noca vm tunnel` stopped at once with "$HOME is not defined".
        import os

        self.desktop().open("vm-1")
        given = self.environments[0]
        self.assertEqual(given["HOME"], os.environ["HOME"])
        self.assertTrue(given["PATH"].startswith(os.environ.get("PATH", "")))
        self.assertEqual(given["DOCKER_HOST"], "unix:///tmp/colima.sock")

    def test_a_tunnel_that_wont_open_says_why_and_names_a_busy_port(self):
        self.exits, self.log_line = True, "Error: listen tcp 127.0.0.1:47650: bind: address already in use"
        with self.assertRaises(DesktopError) as caught:
            self.desktop().open("vm-1")
        message = str(caught.exception)
        self.assertIn("address already in use", message)
        self.assertIn("set noca.desktop_port in qwen.yaml", message)
        self.assertIn("desktop-tunnel.log", message)

    def test_no_route_to_host_says_where_macos_lets_qwen_in_and_old_lines_dont_count(self):
        # Found live: three old "$HOME is not defined" lines, then the tunnel refused by Local Network privacy.
        self.home.logs.mkdir(parents=True, exist_ok=True)
        (self.home.logs / "desktop-tunnel.log").write_text("$HOME is not defined\n" * 3)
        self.exits = True
        self.log_line = ("Error: connect SSH tunnel to ubuntu@192.168.252.5:22: dial tcp 192.168.252.5:22: connect: "
                         "no route to host")
        desktop = Desktop(self.noca, self.home.logs, popen=self.popen, answers=lambda url: False,
                          clock=lambda: self.now[0], sleep=lambda s: None, address=lambda vm: "192.168.252.5")
        with self.assertRaises(DesktopError) as caught:
            desktop.open("vm-1")
        message = str(caught.exception)
        self.assertIn("connect: no route to host", message)
        self.assertNotIn("$HOME", message)  # only this attempt's lines are read
        self.assertIn("System Settings > Privacy & Security > Local Network", message)

    def test_a_workbench_multipass_moved_is_told_apart_from_a_refusal(self):
        self.exits = True
        self.log_line = "Error: connect SSH tunnel to ubuntu@192.168.252.5:22: connect: no route to host"
        desktop = Desktop(self.noca, self.home.logs, popen=self.popen, answers=lambda url: False,
                          clock=lambda: self.now[0], sleep=lambda s: None, address=lambda vm: "192.168.64.7")
        with self.assertRaisesRegex(DesktopError, "NOCA still has the workbench at 192.168.252.5, but Multipass has "
                                                  "it at 192.168.64.7 now"):
            desktop.open("vm-1")

    def test_a_tunnel_that_never_answers_gives_up_in_seconds(self):
        def popen(argv, **options):
            self.started.append(argv)
            return Child()  # running, but nothing ever answers

        desktop = Desktop(self.noca, self.home.logs, popen=popen, answers=lambda url: False,
                          clock=lambda: self.now[0], sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))
        with self.assertRaisesRegex(DesktopError, "gave no answer"):
            desktop.open("vm-1")

    def test_without_a_password_the_page_asks_for_it(self):
        self.noca.answers = {}
        view = self.desktop().open("vm-1")
        self.assertFalse(view["signed_in"])
        self.assertNotIn("password", view["url"])
        self.assertEqual(self.noca.asked, [("vm", "credentials", "vm-1", "--output", "json"),
                                           ("vm", "credentials", "vm-1")])  # JSON first, then the table

    def test_the_password_is_read_once_and_kept_in_memory_only(self):
        desktop = self.desktop()
        desktop.open("vm-1")
        desktop.open("vm-1")
        self.assertEqual(len(self.noca.asked), 1)
        on_disk = b"".join(path.read_bytes() for path in self.home.root.rglob("*") if path.is_file())
        self.assertNotIn(b"s3cret", on_disk)


class PasswordTests(unittest.TestCase):
    def test_every_shape_noca_might_print(self):
        for text, wanted in (
            ("NAME            VALUE\nSSH_PASSWORD    p@ss\nVNC_PASSWORD    s3cret!\nNOVNC_TUNNEL    noca vm tunnel x",
             "s3cret!"),
            ("SSH password: abc\nVNC password: xY9==\n", "xY9=="),
            ("| VNC_PASSWORD | a=b |\n", "a=b"),
            ("vnc_password k3y", "k3y"),
            ('{"ssh": {"password": "no"}, "vnc": {"password": "yes!"}, "novnc_url": "http://x"}', "yes!"),
            ('{"VNC_PASSWORD": "flat=", "SSH_PASSWORD": "no"}', "flat="),
            ("SSH_PASSWORD  p\nNOVNC_URL  http://127.0.0.1:6081/vnc.html", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(vnc_password(text), wanted)


class RouteTests(TempHome):
    def setUp(self):
        super().setUp()
        self.core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                         noca=__import__("qwenbot.noca.cli", fromlist=["Noca"]).Noca(
                             "noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.core.settings.noca.workbench_vm = "vm-1"
        self.booted: list[str] = []
        self.core.targets.boot = self.booted.append
        self.core.targets.vm_info = lambda name: {"state": "running"}
        self.core.settings.port = 0
        self.token = self.home.new_token()
        self.server = api.build(self.core)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def post(self, path, body=None):
        return net.post_json(self.base + path, body or {}, timeout=5, headers={"X-Qwen-Token": self.token})

    def get(self, path):
        return net.request("GET", self.base + path, timeout=5, headers={"X-Qwen-Token": self.token})

    def test_the_app_opens_the_desktop_with_the_vm_booted_first(self):
        opened = []
        self.core.desktop = SimpleNamespace(open=lambda vm, view_only: opened.append((vm, view_only)) or {
            "url": "http://127.0.0.1:47650/vnc.html?view_only=0#autoconnect=1", "signed_in": True, "port": 47650,
            "vm": vm}, stop=lambda: None, page=lambda: "http://127.0.0.1:47650/vnc.html")
        answer = self.post("/api/targets/workbench/desktop", {"view_only": False})
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual((self.booted, opened), (["vm-1"], [("vm-1", False)]))
        self.assertTrue(answer.json()["signed_in"])
        from pathlib import Path as _Path

        from qwenbot import appcontract
        models = appcontract.load(_Path(__file__).resolve().parents[1] / "macos/Qwen/Sources/QwenKit/Models.swift")
        self.assertEqual(appcontract.problems(answer.json(), "DesktopView", models), [])  # as the app decodes it
        targets = self.get("/api/devices").json()["targets"]
        self.assertEqual(targets[0]["desktop_url"], "http://127.0.0.1:47650/vnc.html")  # Qwen's, not setup's

    def test_why_it_couldnt_open_reaches_the_app(self):
        def fails(vm, view_only):
            raise DesktopError("The workbench's desktop didn't open: no route to host.")

        self.core.desktop = SimpleNamespace(open=fails, stop=lambda: None, page=lambda: "")
        answer = self.post("/api/targets/workbench/desktop")
        self.assertEqual((answer.status, answer.json()["error"]),
                         (503, "The workbench's desktop didn't open: no route to host."))

        def no_vm(name):
            raise TargetError("The workbench vm-1 didn't start: instance is deleted")

        self.core.targets.boot = no_vm
        self.assertIn("didn't start", self.post("/api/targets/workbench/desktop").json()["error"])
        self.assertEqual(self.post("/api/targets/mac/desktop").status, 503)  # only the workbench has a desktop

    def test_the_desktop_isnt_for_paired_devices(self):
        answer = net.post_json(self.base + "/api/targets/workbench/desktop", {}, timeout=5)  # no token: not the app
        self.assertEqual(answer.status, 401)

    def test_boot_starts_the_workbench_and_says_where_it_is(self):
        self.core.targets.vm_info = lambda name: {"state": "running", "address": "192.168.252.9"}
        answer = self.post("/api/targets/workbench/boot")
        self.assertEqual((answer.status, answer.json(), self.booted), (200, {"address": "192.168.252.9"}, ["vm-1"]))

        def fails(name):
            raise TargetError("The workbench vm-1 didn't start: instance is deleted")

        self.core.targets.boot = fails
        self.assertEqual(self.post("/api/targets/workbench/boot").status, 503)

    def test_stopping_the_workbench_closes_the_tunnel(self):
        closed = []
        self.core.desktop = SimpleNamespace(stop=lambda: closed.append(True), page=lambda: "")
        self.core.targets.power_off = lambda name: True
        self.assertEqual(self.post("/api/targets/workbench/stop").status, 200)
        self.assertEqual(closed, [True])

    def test_the_window_reads_the_trail_with_the_project_being_built(self):
        self.core.trail.add("command", "pytest -q", "3 passed", True, "Run tracker")
        listing = self.get("/api/workspace").json()
        self.assertEqual([(e["kind"], e["text"], e["ok"]) for e in listing["entries"]],
                         [("command", "pytest -q", True)])
        self.assertEqual(listing["project"], "")


class Transport:
    """NOCA's terminal, answering every command the same way."""

    def __init__(self, code: int = 0, output: str = "ok\n") -> None:
        self.code, self.output, self.sent = code, output, []

    def request(self, service, method, path, body=None, *, timeout=120):
        self.sent.append((path, body))
        answer = {"success": self.code == 0, "output": self.output, "error": "", "return_code": self.code}
        if path == "/file/write":
            answer = {"success": True}
        return SimpleNamespace(status=200, body=answer)


class TrailTests(unittest.TestCase):
    def test_commands_files_and_checkpoints_go_on_the_trail_and_housekeeping_doesnt(self):
        trail = Trail()
        workspace = Workspace(Transport(1, "1 failed\n"), "/home/ubuntu/qwen/tracker",
                              trail=trail.recorder("Run tracker"))
        workspace.run("pytest -q")
        workspace.write("src/app.py", "print('hi')\nprint('there')\n")  # its mkdir is housekeeping
        workspace.exists("README.md")
        workspace.listing()
        entries = trail.listing()["entries"]
        self.assertEqual([(e["kind"], e["text"], e["ok"]) for e in entries],
                         [("command", "pytest -q", False), ("file", "src/app.py", None)])
        self.assertEqual((entries[0]["detail"], entries[1]["detail"], entries[0]["project"]),
                         ("1 failed", "2 lines", "Run tracker"))

    def test_a_checkpoint_is_recorded_with_its_commit(self):
        trail = Trail()
        workspace = Workspace(Transport(0, "a1b2c3d\n"), "/w", trail=trail.recorder("Tracker"))
        self.assertEqual(workspace.commit("Milestone 1: the CSV store"), "a1b2c3d")
        self.assertEqual([(e["kind"], e["text"], e["detail"]) for e in trail.listing()["entries"]],
                         [("commit", "Milestone 1: the CSV store", "a1b2c3d")])

    def test_only_the_last_entries_are_kept_and_a_broken_trail_never_stops_the_work(self):
        trail = Trail(limit=3)
        for number in range(5):
            trail.add("note", f"step {number}")
        self.assertEqual([e["text"] for e in trail.listing()["entries"]], ["step 2", "step 3", "step 4"])

        def broken(*args):
            raise RuntimeError("the trail is full")

        workspace = Workspace(Transport(), "/w", trail=broken)
        self.assertEqual(workspace.run("make test"), (0, "ok\n"))

    def test_the_fake_workspace_takes_the_same_options(self):
        self.assertEqual(FakeWorkspace().run("git status", quiet=True), (0, ""))


class PresenceTests(TempHome):
    """Found while building the workspace window: the core called the runner's ``current``, a property, as a
    function, so every doze raised, the daily review never ran, and sleep never unloaded the voices."""

    def test_dozing_reviews_the_day_and_sleeping_unloads_the_voices(self):
        unloaded: list[str] = []
        speaker = SimpleNamespace(available=True, use=lambda **options: None, start=lambda: None,
                                  unload=lambda timeout=30: unloaded.append("speaker"), wav=lambda text: b"")
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=__import__("qwenbot.noca.cli", fromlist=["Noca"]).Noca(
                        "noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=speaker)
        reviewed = threading.Event()
        core._review_memory = reviewed.set
        core._presence_changed("dozing")
        self.assertTrue(reviewed.wait(2))
        core.brain._history.append([{"role": "user", "content": "hi"}])
        core._presence_changed("asleep")
        self.assertEqual(unloaded, ["speaker"])
        self.assertEqual(core.brain._history, [])


if __name__ == "__main__":
    unittest.main()
