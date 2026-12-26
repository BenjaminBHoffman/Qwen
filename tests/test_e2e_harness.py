"""The end-to-end orchestration test's own machinery (decision 60), tested here without Qwen: the reference agrees
with its worked examples; a correct project passes every check and broken ones fail the right checks with evidence;
and a whole run against a fake core, from brief to delivered folder to report, passes."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

E2E = Path(__file__).resolve().parent / "e2e"
sys.path.insert(0, str(E2E))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import e2e_checks as checks  # noqa: E402
import e2e_harness as harness  # noqa: E402
import e2e_report as report  # noqa: E402
import e2e_spec as spec  # noqa: E402
import e2e_suite as suite  # noqa: E402

GOLDEN = E2E / "fixtures" / "golden"
HAS_GIT = shutil.which("git") is not None


def committed_copy(where: Path) -> Path:
    """The golden project as Qwen delivers one: a git repository with a commit per step."""
    target = where / "word-frequency-cli-e2e-test"
    shutil.copytree(GOLDEN, target)
    if HAS_GIT:
        def git(*args: str) -> None:
            subprocess.run(["git", "-c", "user.name=Qwen", "-c", "user.email=qwen@localhost", *args], cwd=target,
                           check=True, capture_output=True)
        git("init", "-q")
        for message in ("Design and plan", "Milestone 1: Library", "Milestone 2: Command line", "Finished"):
            git("commit", "-q", "--allow-empty", "-m", message)
    return target


def grade(folder: Path) -> dict[str, checks.Result]:
    return checks.evaluate(checks.Context(run=None, folder=folder, workdir=Path(tempfile.mkdtemp())))


class ReferenceTests(unittest.TestCase):
    def test_the_worked_examples_are_what_the_brief_says(self):
        for name, text, n, least, want in spec.EXAMPLES:
            self.assertEqual(spec.top_words(text, n, least), want, name)

    def test_the_brief_gives_the_rules_the_checks_grade(self):
        for rule in ("[^\\W_]+(?:'[^\\W_]+)*", "casefold", "alphabetical", "--min-length", "--json", "status 2",
                     "5 MB", "README.md", "python -m pytest"):
            self.assertIn(rule, spec.BRIEF)


class GradingTests(unittest.TestCase):
    def setUp(self):
        self.where = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.where, True)

    def test_a_correct_project_passes_every_check_it_can_be_given(self):
        results = grade(committed_copy(self.where))
        failed = [r.explain() for r in results.values() if r.status == "fail"]
        if not HAS_GIT:
            failed = [f for f in failed if not f.startswith("O13")]
        self.assertEqual(failed, [])
        self.assertEqual({r.id for r in results.values() if r.status == "skip"}, {f"O{i}" for i in range(1, 13)})

    def broken(self, change) -> dict[str, checks.Result]:
        target = committed_copy(self.where)
        change(target)
        return grade(target)

    def failing(self, results: dict[str, checks.Result]) -> set[str]:
        return {r.id for r in results.values() if r.status == "fail"}

    def test_ties_in_the_wrong_order_fail_the_library_and_the_command_line_with_the_evidence(self):
        def reverse_ties(target: Path) -> None:
            path = target / "wordfreq" / "__init__.py"
            path.write_text(path.read_text().replace("(-item[1], item[0])", "(-item[1], [-ord(c) for c in item[0]])"))
        results = self.broken(reverse_ties)
        self.assertTrue({"F2", "F3", "F5", "F7"} <= self.failing(results))
        self.assertIn("expected", "\n".join(results["F2"].details))
        self.assertIn("ties alphabetical", "\n".join(results["F2"].details))

    def test_eval_and_a_network_import_are_caught(self):
        def risky(target: Path) -> None:
            path = target / "wordfreq" / "__init__.py"
            path.write_text(path.read_text() + "\nimport socket\n\n\ndef _unused(code):\n    return eval(code)\n")
        results = self.broken(risky)
        self.assertIn("N6", self.failing(results))
        self.assertTrue(any("eval()" in d for d in results["N6"].details))
        self.assertTrue(any("socket" in d for d in results["N6"].details))

    def test_a_missing_readme_and_json_option_fail_those_checks_only(self):
        def strip(target: Path) -> None:
            (target / "README.md").unlink()
            path = target / "wordfreq" / "__main__.py"
            path.write_text(path.read_text().replace("    if args.json:", "    if False:"))  # --json ignored
        failing = self.failing(self.broken(strip))
        self.assertTrue({"N9", "F8", "F9"} <= failing)
        self.assertNotIn("F5", failing)

    def test_a_project_that_doesnt_run_says_so_everywhere_it_matters(self):
        results = grade(self.where / "nowhere")
        self.assertEqual(results["F1"].status, "fail")
        self.assertIn("no project folder", results["F5"].summary)

    def test_the_report_puts_failures_first_with_what_they_check_and_the_evidence(self):
        def reverse_ties(target: Path) -> None:
            path = target / "wordfreq" / "__init__.py"
            path.write_text(path.read_text().replace("(-item[1], item[0])", "(-item[1], [-ord(c) for c in item[0]])"))
        results = self.broken(reverse_ties)
        context = checks.Context(run=None, folder=self.where, workdir=self.where)
        text = report.render(results, context, began=0.0)
        self.assertLess(text.index("## Must fix"), text.index("## Passed"))
        self.assertIn("### F2 · The library gets the worked examples right", text)
        self.assertIn("What it checks:", text)
        self.assertIn("paste this whole report into the chat", text)


class FakeCore:
    """Qwen's API as the test sees it: a project that designs, plans, builds two milestones, finishes, asks to be
    delivered, and lands in a folder when approved."""

    def __init__(self, home: Path, deliver_into: Path) -> None:
        self.home, self.deliver_into = home, deliver_into
        self.polls, self.delivered, self.approved, self.asked = 0, "", [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, body, status=200):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.headers.get("X-Qwen-Token") != "secret":
                    return self._answer({"error": "token"}, 401)
                if self.path == "/api/summary":
                    return self._answer(fake.summary())
                if self.path == "/api/projects/p1":
                    return self._answer(fake.project())
                self._answer({"error": "no"}, 404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/projects":
                    return self._answer({"id": "p1", "title": body["title"], "status": "queued"})
                if self.path.startswith("/api/approvals/"):
                    fake.approved.append(body.get("approved"))
                    if body.get("approved"):
                        fake.delivered = str(committed_copy(fake.deliver_into))
                    return self._answer({"ok": True})
                if self.path == "/api/say":
                    fake.asked.append(body["text"])
                    return self._answer({"reply": "It's 4."})
                self._answer({"error": "no"}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        (home / "data").mkdir(parents=True, exist_ok=True)
        (home / "data" / "token").write_text("secret")
        (home / "data" / "port").write_text(str(self.server.server_address[1]))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    STAGES = [("queued", "", 0, 0), ("designing", "Designing", 0, 0), ("planning", "Planning", 0, 0),
              ("building", "Library", 0, 2), ("building", "Command line", 1, 2), ("done", "Finished", 2, 2)]

    def project(self):
        self.polls += 1
        status, phase, done, total = self.STAGES[min(len(self.STAGES) - 1, self.polls - 1)]
        milestones = [{"project_id": "p1", "idx": i, "title": title, "goal": "...", "status": "done" if done > i or
                       status == "done" else "pending", "attempts": 1, "summary": "", "commit_id": f"c{i}",
                       "acceptance": {"command": "python -m pytest -q", "description": "tests pass"}}
                      for i, title in enumerate(("Library", "Command line"))] if total else []
        steps = [{"actor": "orchestrator", "kind": "design", "text": "Wrote the design", "at": 0}]
        if status == "done":
            steps.append({"actor": "orchestrator", "kind": "check", "text": "final check: all passing", "at": 0})
        return {"id": "p1", "title": spec.TITLE, "status": status, "phase": phase, "done": done, "total": total,
                "design": "wordfreq: a package with top_words and a command line built on argparse. " * 6,
                "milestones": milestones, "steps": steps, "delivered_to": self.delivered, "question": ""}

    def summary(self):
        finished = self.polls >= len(self.STAGES)
        events = [{"id": 1, "kind": "progress", "at": 4_000_000_000,
                   "text": "Word frequency CLI is finished: I tested it with pytest, and you run it with python -m "
                           "wordfreq."}] if finished else []
        approvals = [{"id": "a1", "project_id": "p1", "kind": "deliver", "title": "copy it to your Mac",
                      "detail": "", "status": "pending"}] if finished and not self.approved else []
        return {"current": None, "events": events, "approvals": approvals,
                "models": {"roles": {"orchestrator": {"state": "loaded"}}}}


class WholeRunTests(unittest.TestCase):
    def test_a_project_followed_from_the_brief_to_the_report_passes(self):
        where = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, where, True)
        core = FakeCore(where / "home", where / "Qwen Projects")
        self.addCleanup(core.server.shutdown)
        said: list[str] = []
        outcome = suite.execute(home=where / "home", poll=0.01, out=said.append)
        failed = [r.explain() for r in outcome.results.values() if r.status == "fail"]
        self.assertEqual(failed, [] if HAS_GIT else [f for f in failed if f.startswith("O13")])
        self.assertEqual(core.approved, [True])  # only the delivery was asked for, and approved
        self.assertEqual(core.asked, [harness.PROBE])
        self.assertTrue(outcome.report.is_file())
        self.assertTrue((outcome.report.parent / "latest.md").is_file())
        self.assertIn("Result: 36 of 36 checks passed" if HAS_GIT else "checks passed", outcome.report.read_text())
        self.assertTrue(any("Delivered to" in line for line in said))

    def test_qwenbot_e2e_grades_a_folder_and_says_where_the_report_is(self):
        where = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, where, True)
        from qwenbot.cli import main

        said: list[str] = []
        import os

        os.environ["QWEN_E2E_SUITE"] = str(E2E)
        os.environ["QWEN_HOME"] = str(where / "home")
        self.addCleanup(os.environ.pop, "QWEN_E2E_SUITE", None)
        self.addCleanup(os.environ.pop, "QWEN_HOME", None)
        code = main(["e2e", "--grade", str(committed_copy(where))], out=said.append)
        self.assertEqual(code, 0)
        self.assertTrue(any("The report:" in line for line in said))


if __name__ == "__main__":
    unittest.main()
