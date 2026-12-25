"""A whole project, end to end, through the same code the Mac runs: the core's workspace (the workbench made ready,
its home folder found), NOCA Lite carrying every command and file, real git checkpoints, real acceptance commands,
the owner's approval, and delivery (tar in the VM, multipass transfer, unpacked into a new folder). Only the models
are scripted; the workbench is a local folder that really runs what it's sent (fakes.Workbench)."""

from __future__ import annotations

import itertools
import json
import subprocess
import threading
import time

from fakes import FakeClient, FakeServer, TempHome, Workbench, call

from qwenbot import settings as settings_module
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.noca.targets import Targets
from qwenbot.server.core import Core

DESIGN = "# Greeter\n\nA tiny command-line greeting, in two files: hello.txt and greet.sh. " * 4
PLAN = json.dumps({"milestones": [
    {"title": "Greeting", "goal": "Write hello.txt holding the word hello.",
     "acceptance": {"command": "grep -qx hello hello.txt", "description": "hello.txt says hello"}},
    {"title": "Script", "goal": "Write greet.sh, which prints hello.",
     "acceptance": {"command": "bash greet.sh | grep -qx hello", "description": "greet.sh prints hello"}}]})
ACCEPT = json.dumps({"verdict": "accept", "feedback": "It does what the milestone asks."})


class ProjectEndToEndTests(TempHome):
    def setUp(self):
        super().setUp()
        self.delivered_root = self.tmp / "Qwen Projects"
        settings_module.update(self.home, {"noca.workbench_vm": "vm-1", "noca.mac_target": "local",
                                           "work.deliver_to": str(self.delivered_root)})
        self.bench = Workbench(self.tmp)
        script = {
            "orchestrator": [DESIGN, PLAN, ACCEPT, ACCEPT, "I built the greeter, and both of its checks pass."],
            "coder": [call("list_files"), call("write_file", path="hello.txt", content="hello\n"),
                      call("run", command="grep -qx hello hello.txt && echo passed"),
                      call("done", summary="Wrote hello.txt and checked it.", complete=True),
                      call("write_file", path="greet.sh", content="echo hello\n"),
                      call("done", summary="Wrote greet.sh.", complete=True)]}
        self.core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                         noca=Noca("noca", runner=self.bench.noca), transcriber=None, speaker=None)
        self.core.targets = Targets(lambda: self.core.settings, self.home.noca_state, runner=self.bench.multipass,
                                    noca=self.core.noca, sleep=lambda seconds: None,
                                    clock=itertools.count(0, 5).__next__)

    def approve_delivery(self) -> threading.Thread:
        def approve() -> None:
            for _ in range(500):
                for approval in self.core.gate.pending():
                    if approval.kind == "deliver":
                        self.core.gate.decide(approval.id, True, by="test")
                        return
                time.sleep(0.02)

        thread = threading.Thread(target=approve, daemon=True)
        thread.start()
        return thread

    def git(self, folder, *args: str) -> str:
        return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=True).stdout

    def test_a_project_is_built_checkpointed_and_delivered(self):
        project = self.core.runner.queue("Greeter", "A tiny command-line greeting, with a check for each part.")
        workspace = self.core.workspace_for(project)
        self.assertIn(["vm", "services", "start", "vm-1"], self.bench.seen)  # NOCA's services first
        self.assertEqual(workspace.root, f"{self.bench.home}/qwen/greeter")  # the VM's own home, asked once
        approver = self.approve_delivery()
        outcome = self.core.orchestrator.run(project.id, workspace, stop=threading.Event())
        approver.join(5)

        self.assertEqual(outcome, "done")
        finished = self.core.store.project(project.id)
        self.assertEqual([m.status for m in finished.milestones], ["done", "done"])
        built = self.bench.home / "qwen" / "greeter"
        history = self.git(built, "log", "--format=%s").splitlines()
        self.assertEqual(history, ["Milestone 2: Script", "Milestone 1: Greeting", "Design and plan"])
        self.assertEqual([m.commit_id for m in finished.milestones],
                         self.git(built, "log", "--format=%h", "-2").split()[::-1])
        checks = [s.text for s in self.core.store.steps(finished.id, limit=100) if s.kind == "check"]
        self.assertIn("acceptance: exit 0", checks)
        self.assertIn("final check: all passing", checks)

        target = self.delivered_root / "greeter"
        self.assertEqual(finished.delivered_to, str(target))
        self.assertEqual((target / "hello.txt").read_text(), "hello\n")
        self.assertEqual((target / "greet.sh").read_text(), "echo hello\n")
        self.assertIn("Milestone 2: Script", self.git(target, "log", "--format=%s"))  # history came too
        self.assertFalse(list(self.bench.tmp.glob("qwen-*.tgz")), "the archive in the VM is removed")
        said = [event.say for event in self.core.events.recent(50)]
        self.assertIn("I built the greeter, and both of its checks pass.", said)
        self.assertTrue(any(f"is in {target}" in line for line in said))

    def test_a_second_delivery_never_overwrites_the_first(self):
        (self.delivered_root / "greeter").mkdir(parents=True)
        (self.delivered_root / "greeter" / "mine.txt").write_text("keep me")
        project = self.core.runner.queue("Greeter", "A tiny command-line greeting, with a check for each part.")
        approver = self.approve_delivery()
        self.core.orchestrator.run(project.id, self.core.workspace_for(project), stop=threading.Event())
        approver.join(5)
        self.assertEqual((self.delivered_root / "greeter" / "mine.txt").read_text(), "keep me")
        self.assertEqual(self.core.store.project(project.id).delivered_to, str(self.delivered_root / "greeter-2"))
