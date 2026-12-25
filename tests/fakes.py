"""Stand-ins for everything outside the code under test: llama-server, the model client, `noca`, and NOCA's terminal
controller. Nothing here touches the network beyond 127.0.0.1."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from qwenbot.home import Home  # noqa: E402
from qwenbot.models.client import Reply, ToolCall  # noqa: E402
from qwenbot.util.procs import Done  # noqa: E402


class TempHome(unittest.TestCase):
    """A test with its own home folder; QWEN_HOME points at it so nothing reaches the real one."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_home = os.environ.get("QWEN_HOME")
        os.environ["QWEN_HOME"] = str(self.tmp / "home")
        self.home = Home(self.tmp / "home").ensure()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("QWEN_HOME", None)
        else:
            os.environ["QWEN_HOME"] = self._old_home
        self._tmp.cleanup()


class FakeLlama:
    """A llama-server: /health, and /v1/chat/completions answered by ``reply(body)`` (a dict for a whole reply, or a
    list of SSE delta dicts when the request streams). ``delay`` slows each streamed chunk."""

    def __init__(self, reply: Callable[[dict[str, Any]], Any] | None = None, *, delay: float = 0.0) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.reply = reply or (lambda body: {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
        self.delay = delay
        self.disconnected = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.bodies.append(body)
                answer = fake.reply(body)
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    try:
                        for delta in answer:
                            time.sleep(fake.delay)
                            event = {"choices": [{"delta": delta, "finish_reason": None}]}
                            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                            self.wfile.flush()
                        self.wfile.write(b"data: [DONE]\n\n")
                    except OSError:
                        fake.disconnected.set()
                else:
                    data = json.dumps(answer).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class FakeServer:
    """A model server for the scheduler: starts and stops instantly, and counts."""

    def __init__(self, role: str, *, fail: bool = False) -> None:
        self.role, self.fail = role, fail
        self.up = False
        self.starts = self.stops = 0
        self.problem = ""

    @property
    def pid(self) -> int | None:
        return 4242 if self.up else None

    def running(self) -> bool:
        return self.up

    def start(self, ready_timeout: float = 300.0) -> None:
        if self.fail:
            raise RuntimeError(f"{self.role} failed to start")
        self.starts += 1
        self.up = True

    def stop(self) -> None:
        if self.up:
            self.stops += 1
        self.up = False


class FakeClient:
    """The model client, scripted: ``script[role]`` is a list of replies (Reply, str, or callable(messages, tools)
    returning one), taken in order. Every call is recorded."""

    def __init__(self, script: dict[str, list[Any]] | None = None) -> None:
        self.script = {role: list(items) for role, items in (script or {}).items()}
        self.calls: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    def chat(self, role: str, messages: Any, *, tools: Any = None, **options: Any) -> Reply:
        self.calls.append((role, [dict(m) for m in messages], tools))
        queue = self.script.get(role) or []
        if not queue:
            raise AssertionError(f"No scripted reply left for {role}; it was asked: {messages[-1]}")
        item = queue.pop(0)
        if callable(item):
            item = item(messages, tools)
        return item if isinstance(item, Reply) else Reply(content=str(item))

    def stream(self, role: str, messages: Any, *, tools: Any = None, **options: Any):
        reply = self.chat(role, messages, tools=tools, **options)
        for word in reply.content.split(" "):
            if word:
                yield "text", word + " "
        yield "reply", reply


def call(name: str, **arguments: Any) -> Reply:
    """A reply that calls one tool."""
    return Reply(tool_calls=[ToolCall(f"call_{name}", name, arguments, json.dumps(arguments))])


class FakeWorkspace:
    """A workspace in memory: files in a dict, commands answered by ``commands`` (prefix -> (code, output))."""

    def __init__(self, root: str = "/home/ubuntu/qwen/projects/demo") -> None:
        self.root = root
        self.files: dict[str, str] = {}
        self.commands: dict[str, tuple[int, str]] = {}
        self.ran: list[str] = []

    def run(self, command: str, *, cwd: str | None = None, timeout: int = 600, quiet: bool = False) -> tuple[int, str]:
        self.ran.append(command)
        for prefix, result in self.commands.items():
            if command.startswith(prefix):
                return result
        return 0, ""

    def read(self, path: str) -> str:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path: str, content: str) -> None:
        self.files[path] = content

    def exists(self, path: str) -> bool:
        return path in self.files

    def listing(self, path: str = "", depth: int = 2) -> str:
        return "\n".join(sorted(self.files)) or "(empty)"

    def ensure(self) -> None:
        self.ensured = True

    def commit(self, message: str) -> str:
        self.commits = getattr(self, "commits", []) + [message]
        return f"c{len(self.commits)}"

    def diff(self, since: str = "") -> str:
        return "\n".join(f"+++ {name}" for name in sorted(self.files))


class Workbench:
    """``noca`` and ``multipass`` for one workbench VM whose /tmp and home folder are local folders, so its commands,
    files, git, and tar really run (in those folders, with HOME pointing at the VM's home)."""

    def __init__(self, root: Path) -> None:
        self.tmp, self.home = root / "vm-tmp", root / "vm-home"
        self.tmp.mkdir()
        self.home.mkdir()
        self.services = "running"
        self.read_shape = "content"  # or "odd": /file/read answers in a shape Qwen doesn't know
        self.finishes = True  # whether an async operation ever reports finishing
        self.operations: dict[str, dict] = {}
        self.seen: list[list[str]] = []
        self.played: list[str] = []  # files afplay was asked to play
        self.tools_missing: list[str] = []  # coding tools the workbench lacks
        self.builds_failing: list[str] = []  # languages whose small project doesn't build or test there

    def local(self, text: str) -> str:
        """The VM's /tmp paths (Qwen's are all /tmp/qwen-...) in a command or path, as their local folder."""
        return str(self.tmp) if text == "/tmp" else text.replace("/tmp/qwen-", f"{self.tmp}/qwen-")

    def execute(self, body: dict) -> dict:
        if "echo tools-checked" in body["command"]:  # the coding tools: as installed, less any a test takes away
            output = "".join(f"missing-{tool}\n" for tool in self.tools_missing) + "tools-checked\n"
            return {"success": True, "output": output, "error": "", "return_code": 0}
        if "echo builds-checked" in body["command"]:  # a small project in each language, as the workbench builds them
            languages = ("python", "node", "go", "rust", "java", "docker")
            output = "".join(f"{name}-ok\n" for name in languages if name not in self.builds_failing)
            return {"success": True, "output": output + "node-version v26.4.1\nbuilds-checked\n", "error": "",
                    "return_code": 0}
        done = self.shell(["bash", "-c", self.local(body["command"])], cwd=self.local(body["working_directory"]))
        return {"success": done.returncode == 0, "output": done.stdout, "error": done.stderr,
                "return_code": done.returncode}

    def shell(self, argv: list[str], cwd: str = "/") -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"})

    def controller(self, method: str, path: str, body: dict | None) -> tuple[int, object]:
        if path == "/command/execute":
            return 200, self.execute(body)
        if path == "/command/execute-async":
            self.operations["op-1"] = self.execute(body)
            return 200, {"operation_id": "op-1"}
        if path.startswith("/operation/"):
            result = self.operations[path.rsplit("/", 1)[1]]
            return 200, {"status": "completed", "result": result} if self.finishes else {"status": "busy"}
        if path == "/file/write":
            Path(self.local(body["path"])).write_text(body["content"])
            return 200, {"success": True}
        if path == "/file/read":
            text = Path(self.local(body["path"])).read_text()
            return 200, {"success": True, "content": text} if self.read_shape == "content" else {"text": text}
        return 404, {"detail": "no such route"}

    def noca(self, args, **kwargs) -> Done:
        command = list(args[1:])
        self.seen.append(command)
        if command[:3] == ["vm", "services", "status"]:
            return Done(0, json.dumps({"state": self.services}), "")
        if command[:3] in (["task", "session", "start"], ["vm", "services", "start"]) or command[:1] == ["version"]:
            return Done(0, "", "")
        if command[:2] == ["router", "probe"]:
            return Done(0, "Router probe succeeded.\n", "")
        if command[:2] == ["task", "send"]:
            options = dict(zip(command[3::2], command[4::2], strict=False))
            body = json.loads(options["--json"]) if "--json" in options else None
            status, answer = self.controller(options["--method"], options["--path"], body)
            return Done(0, "progress line\n" + json.dumps({"ok": True, "data": {"status_code": status,
                                                                              "body": answer}}), "")
        return Done(1, "", f"unexpected noca {command}")

    def multipass(self, args, **kwargs) -> Done:
        command = list(args[1:])
        if command[:1] == ["info"]:
            return Done(0, json.dumps({"info": {command[1]: {"state": "Running", "cpu_count": "4"}}}), "")
        if command[:1] == ["get"]:
            return Done(0, {"cpus": "4", "memory": "4.0GiB", "disk": "40.0GiB"}[command[1].rsplit(".", 1)[1]], "")
        if command[:1] == ["exec"]:
            done = self.shell([self.local(arg) for arg in command[command.index("--") + 1:]])
            return Done(done.returncode, done.stdout, done.stderr)
        if command[:1] == ["transfer"]:
            shutil.copy(self.local(command[1].split(":", 1)[1]), command[2])
            return Done(0, "", "")
        if Path(args[0]).name == "obscura":
            return Done(0, "Example Domain\nThis domain is for use in documentation examples.", "")
        if Path(args[0]).name == "afplay":
            self.played.append(command[0])
            return Done(0, "", "")
        if Path(args[0]).name == "system_profiler":
            return Done(0, json.dumps({"SPAudioDataType": [{"_items": [
                {"_name": "Studio Display Speakers"},
                {"_name": "MacBook Pro Speakers", "coreaudio_default_audio_output_device": "spaudio_yes"}]}]}), "")
        if Path(args[0]).name == "colima":
            return Done(0, "", 'level=info msg="colima is running"\n')
        if command == ["-x", "Qwen"] or args[0] == "pgrep":
            return Done(0, "123\n", "")
        return Done(1, "", f"unexpected {args}")
