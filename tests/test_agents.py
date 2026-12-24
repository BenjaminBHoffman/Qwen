"""The coding and orchestration cores against scripted models, the workspace over a fake Lite transport, and the
noca wrapper's parsing."""

from __future__ import annotations

import json
import threading
import unittest

from fakes import FakeClient, FakeWorkspace, TempHome, call

from qwenbot.agents.coder import Coder
from qwenbot.agents.orchestrator import Orchestrator, check_plan
from qwenbot.agents.workspace import LiteTransport, Workspace, WorkspaceError
from qwenbot.noca.cli import LiteResponse, Noca, NocaError
from qwenbot.util.procs import Done
from qwenbot.work.events import EventFeed
from qwenbot.work.gate import Gate
from qwenbot.work.runner import Runner
from qwenbot.work.store import Store

DESIGN = "# Design\n" + "A small command-line tool that converts recipes between servings. " * 6
PLAN = json.dumps({"milestones": [
    {"title": "Scaffold", "goal": "Create the package and a pytest setup.",
     "acceptance": {"command": "pytest -q tests/test_setup.py", "description": "tests run"}},
    {"title": "Scaling", "goal": "Scale ingredient quantities.",
     "acceptance": {"command": "pytest -q tests/test_scale.py", "description": "scaling works"}}]})


def accept(feedback="Looks right."):
    return json.dumps({"verdict": "accept", "feedback": feedback})


class CoderTests(unittest.TestCase):
    def test_tools_run_against_the_workspace_and_errors_are_explained(self):
        workspace = FakeWorkspace()
        workspace.files["app.py"] = "x = 1\nx = 1\n"
        client = FakeClient({"coder": [
            call("edit_file", path="app.py", old="x = 1", new="x = 2"),
            call("write_file", path="app.py", content="x = 2\n"),
            call("run", command="python app.py"),
            call("done", summary="Set x to 2 and ran it.", complete=True)]})
        steps = []
        result = Coder(client, lambda *a: steps.append(a)).attempt(
            workspace, project="Demo", design=DESIGN, milestone={"title": "X", "goal": "set x", "acceptance": {}})
        self.assertTrue(result.complete)
        self.assertEqual(workspace.files["app.py"], "x = 2\n")
        tool_results = [m["content"] for m in client.calls[1][1] if m["role"] == "tool"]
        self.assertIn("appears 2 times", tool_results[0])
        self.assertIn("python app.py", workspace.ran)

    def test_words_instead_of_tools_end_the_attempt_after_three(self):
        client = FakeClient({"coder": ["I think it's done."] * 3})
        result = Coder(client, lambda *a: None).attempt(FakeWorkspace(), project="P", design="d",
                                                        milestone={"title": "t", "goal": "g", "acceptance": {}})
        self.assertFalse(result.complete)
        self.assertEqual(result.turns, 3)

    def test_old_tool_output_is_shortened_when_the_context_grows(self):
        coder = Coder(FakeClient(), lambda *a: None)
        coder.context_chars = 5000
        messages = [{"role": "system", "content": "s"}] + [
            {"role": "tool", "tool_call_id": str(n), "content": "x" * 2000} for n in range(10)]
        coder._compact(messages)
        self.assertIn("[older output shortened]", messages[1]["content"])
        self.assertEqual(len(messages[-1]["content"]), 2000)


class OrchestratorTests(TempHome):
    def setUp(self):
        super().setUp()
        self.store = Store(self.home.db)
        self.events = EventFeed()
        self.gate = Gate(self.store, self.events, lambda: "each_time")
        self.workspace = FakeWorkspace()
        self.workspace.commands = {"pytest": (0, "2 passed"), "git rev-parse": (0, "abc123")}

    def make(self, script, **options):
        self.client = FakeClient(script)
        return Orchestrator(self.client, self.store, self.gate, self.events, **options)

    def test_a_project_goes_from_brief_to_done_with_checkpoints(self):
        orchestrator = self.make({
            "orchestrator": [DESIGN, PLAN, accept(), accept(), "I built a recipe scaler, and its tests pass."],
            "coder": [call("write_file", path="tests/test_setup.py", content="def test(): pass\n"),
                      call("done", summary="Set up pytest.", complete=True),
                      call("run", command="pytest -q"), call("done", summary="Added scaling.", complete=True)]})
        project = self.store.create_project("Recipe scaler", "Scale recipes by servings.")
        outcome = orchestrator.run(project.id, self.workspace, stop=threading.Event())
        self.assertEqual(outcome, "done")
        finished = self.store.project(project.id)
        self.assertEqual([m.status for m in finished.milestones], ["done", "done"])
        self.assertEqual(finished.milestones[0].commit_id, "c2")
        self.assertIn("docs/PLAN.md", self.workspace.files)
        said = [e.say for e in self.events.recent()]
        self.assertTrue(any("2 milestones" in s for s in said))
        self.assertIn("I built a recipe scaler, and its tests pass.", said)

    def test_a_failing_check_is_never_accepted_and_ends_in_a_question(self):
        self.workspace.commands = {"pytest": (1, "1 failed"), "git rev-parse": (0, "abc")}
        orchestrator = self.make({
            "orchestrator": [DESIGN, PLAN] + [accept("fine")] * 2,
            "coder": [call("done", summary="Done!", complete=True)] * 2}, review_rounds=2)
        project = self.store.create_project("Recipe scaler", "Scale recipes.")
        self.assertEqual(orchestrator.run(project.id, self.workspace, stop=threading.Event()), "waiting")
        waiting = self.store.project(project.id)
        self.assertIn("stuck on milestone 1", waiting.question)
        self.assertEqual(waiting.milestones[0].status, "pending")
        reviews = [s.text for s in self.store.steps(project.id) if s.kind == "review"]
        self.assertTrue(all(text.startswith("revise") for text in reviews))
        runner = Runner(self.store, self.events, orchestrator, lambda p: self.workspace)
        self.assertEqual(runner.answer(project.id, "skip it"), "skipping that milestone")
        self.assertEqual(self.store.project(project.id).milestones[0].status, "skipped")

    def test_a_bad_plan_is_asked_for_again_with_the_reason(self):
        orchestrator = self.make({"orchestrator": ['{"milestones": [{"title": "x"}]}', PLAN]})
        project = self.store.create_project("P", "p")
        self.store.update(project.id, design=DESIGN, status="planning")
        milestones = orchestrator._plan(self.store.project(project.id), threading.Event())
        self.assertEqual(len(milestones), 2)
        retry = self.client.calls[-1][1][-1]["content"]
        self.assertIn("needs a title and a goal", retry)

    def test_delivery_waits_for_approval(self):
        delivered = []
        orchestrator = self.make({"orchestrator": [DESIGN, PLAN, accept(), accept(), "Done."],
                                  "coder": [call("done", summary="ok", complete=True)] * 2},
                                 deliver=lambda project: delivered.append(project.slug) or "~/Qwen Projects/x")
        project = self.store.create_project("Delivered thing", "b")

        def approve_when_asked():
            for _ in range(200):
                pending = self.gate.pending()
                if pending:
                    self.gate.decide(pending[0].id, True, by="test")
                    return
                threading.Event().wait(0.02)

        threading.Thread(target=approve_when_asked).start()
        orchestrator.run(project.id, self.workspace, stop=threading.Event())
        self.assertEqual(delivered, ["delivered-thing"])
        self.assertEqual(self.store.project(project.id).delivered_to, "~/Qwen Projects/x")

    def test_check_plan_rules(self):
        self.assertEqual(check_plan({"milestones": []}, 5)[1], "it has no milestones list.")
        good, problem = check_plan(json.loads(PLAN), 5)
        self.assertEqual((len(good), problem), (2, ""))
        self.assertIn("between 1 and 1", check_plan(json.loads(PLAN), 1)[1])


class WorkspaceTests(unittest.TestCase):
    class Transport:
        def __init__(self):
            self.requests = []

        def request(self, service, method, path, body=None, *, timeout=120):
            self.requests.append((path, body))
            if path == "/command/execute":
                return LiteResponse(200, {"success": True, "output": "hi", "error": "", "return_code": 0})
            if path == "/file/read":
                return LiteResponse(200, {"success": True, "output": "file text"})
            return LiteResponse(200, {"success": True})

    def test_paths_stay_inside_the_project_and_writes_make_folders(self):
        transport = self.Transport()
        workspace = Workspace(transport, "/home/ubuntu/qwen/demo")
        with self.assertRaises(WorkspaceError):
            workspace.resolve("../../etc/passwd")
        workspace.write("src/app.py", "print(1)\n")
        self.assertTrue(transport.requests[0][1]["command"].startswith("mkdir -p -- /home/ubuntu/qwen/demo/src"))
        self.assertEqual(transport.requests[1], ("/file/write", {"path": "/home/ubuntu/qwen/demo/src/app.py",
                                                               "content": "print(1)\n"}))
        self.assertEqual(workspace.read("src/app.py"), "file text")
        self.assertEqual(workspace.run("echo hi"), (0, "hi"))

    def test_long_commands_run_asynchronously(self):
        class Async(self.Transport):
            def request(inner, service, method, path, body=None, *, timeout=120):
                if path == "/command/execute-async":
                    return LiteResponse(200, {"operation_id": "op1"})
                if path == "/operation/op1":
                    return LiteResponse(200, {"status": "completed",
                                              "result": {"output": "built", "return_code": 0}})
                return super().request(service, method, path, body, timeout=timeout)

        workspace = Workspace(Async(), "/w", sleep=lambda s: None)
        self.assertEqual(workspace.run("make", timeout=3600), (0, "built"))


class NocaTests(unittest.TestCase):
    def test_vm_names_and_lite_envelopes_are_read(self):
        outputs = {
            "vm": Done(0, "Building noca-vm-base...\nCreated vm-1a2b3c\n"
                          "View desktop: https://127.0.0.1:6080/vnc\n", ""),
            "task": Done(0, 'progress...\n{"ok": true, "data": {"status_code": 200, "body": {"output": "x"}}}\n', ""),
        }
        noca = Noca("noca", runner=lambda args, **k: outputs[args[1]])
        self.assertEqual(noca.vm_create("v0.0.1"), ("vm-1a2b3c", "https://127.0.0.1:6080/vnc"))
        response = noca.send("qwen-work", "terminal", "POST", "/command/execute", {"command": "ls"})
        self.assertEqual((response.status, response.body), (200, {"output": "x"}))

    def test_a_missing_session_is_started_and_the_request_retried(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args[1:4])
            if args[1:3] == ["task", "session"]:
                return Done(0, "{}", "")
            if len([c for c in calls if c[:2] == ["task", "send"]]) == 1:
                return Done(2, '{"ok": false, "error": {"code": "no_running_session", "message": "none"}}', "")
            return Done(0, '{"data": {"status_code": 200, "body": {}}}', "")

        transport = LiteTransport(Noca("noca", runner=runner), "qwen-work")
        self.assertEqual(transport.request("terminal", "GET", "/health").status, 200)
        self.assertIn(["task", "session", "start"], calls)

    def test_failures_carry_nocas_error_code(self):
        noca = Noca("noca", runner=lambda args, **k: Done(5, '{"error": {"code": "service_timeout", '
                                                            '"message": "timed out"}}', ""))
        with self.assertRaises(NocaError) as caught:
            noca.send("sb", "terminal", "POST", "/command/execute", {})
        self.assertEqual(caught.exception.code, "service_timeout")

    def test_a_lite_session_that_is_already_running_counts(self):
        # Seen live on the Mac: without -o json, NOCA says this on stderr in text, not JSON.
        noca = Noca("noca", runner=lambda args, **k: Done(1, "", "Error: noca-agent: session_running: "
                                                                   "session_running\n"))
        noca.session_start("qwen-work")  # no exception

    def test_other_session_errors_still_fail_with_their_code(self):
        noca = Noca("noca", runner=lambda args, **k: Done(2, "", "Error: noca-agent: invalid_configuration: "
                                                                   "missing service URL\n"))
        with self.assertRaises(NocaError) as caught:
            noca.session_start("qwen-work")
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertIn("A Lite session on qwen-work couldn't start", str(caught.exception))

    def test_a_missing_session_named_in_text_is_started_and_the_request_retried(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args[1:4])
            if args[1:3] == ["task", "session"]:
                return Done(0, "{}", "")
            if len([c for c in calls if c[:2] == ["task", "send"]]) == 1:
                return Done(2, "", "Error: noca-agent: no_running_session: no Lite session is running\n")
            return Done(0, '{"data": {"status_code": 200, "body": {}}}', "")

        transport = LiteTransport(Noca("noca", runner=runner), "qwen-work")
        self.assertEqual(transport.request("terminal", "GET", "/health").status, 200)
        self.assertIn(["task", "session", "start"], calls)

    def test_a_failure_names_the_whole_command_and_shows_what_noca_printed(self):
        # The first install's error was only "exit status 255": the step that failed was in the lines above.
        printed = ("[CHECK] Checking Multipass availability\n"
                   "[CONNECT] Validating SSH connectivity to 192.168.252.6:22\n"
                   "Error: exit status 255\n")
        noca = Noca("noca", runner=lambda args, **k: Done(1, "", printed))
        with self.assertRaises(NocaError) as caught:
            noca.vm_create("v0.0.2")
        error = caught.exception
        self.assertEqual(str(error), "`noca vm create --service-tag v0.0.2` failed (exit 1): exit status 255")
        self.assertIn("Validating SSH connectivity to 192.168.252.6:22", error.detail)
        self.assertNotIn("exit status 255", error.detail)  # already in the message
        self.assertEqual(error.__notes__, ["NOCA printed:\n" + error.detail])  # what tracebacks and setup show
        self.assertEqual(error.exit_code, 1)

    def test_long_output_keeps_its_end_and_secrets_are_scrubbed(self):
        printed = "".join(f"step {n}\n" for n in range(100)) + ("Authorization: Bearer "
                                                                 "sk-ant-abc123def456ghi789jkl012mno345pqr678\n")
        noca = Noca("noca", runner=lambda args, **k: Done(1, printed, "Error: denied\n"))
        with self.assertRaises(NocaError) as caught:
            noca.call("router", "start")
        error = caught.exception
        self.assertNotIn("\n", str(error))  # one line: safe to show or speak
        self.assertIn("step 99", error.detail)
        self.assertNotIn("step 10\n", error.detail)
        self.assertTrue(error.detail.startswith("...\n"))
        self.assertNotIn("sk-ant-abc123", error.detail + "".join(error.__notes__))


if __name__ == "__main__":
    unittest.main()
