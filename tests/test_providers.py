"""The Ollama, Magnitude, Anthropic API, and Claude Code backends (spec §6.4, §6.6, NFR-9.1)."""

from __future__ import annotations

import json
import os
import types
from pathlib import Path
from typing import Any
from unittest import mock

from assistant.core.claude_models import AnthropicMessages, ClaudeCodeCLI
from assistant.core.llm import LLM, Completion, Message, ModelAuthError, ModelUnavailable, PlanLimitReached, Request
from assistant.core.modelref import ModelRef
from assistant.core.ollama_models import OllamaChat
from assistant.core.services import MAGNITUDE_URL, default_backends
from tests.helpers import StandIn, TempDirTestCase, free_port, write_fake_cli

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
          "additionalProperties": False}


def request(*, schema: Any = SCHEMA, web: bool = False) -> Request:
    return Request("Be brief.", (Message("user", "Is it fine?"),), schema, "output", 64, web, 30)


def json_answer(body: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(body).encode()


class OllamaTests(TempDirTestCase):
    def test_the_schema_goes_in_format_and_usage_is_counted(self) -> None:
        with StandIn(json_answer({"message": {"role": "assistant", "content": '{"ok": true}'},
                                  "prompt_eval_count": 21, "eval_count": 5})) as server:
            done = OllamaChat(server.url).complete(ModelRef.parse("ollama/qwen3"), request())
        body = server.requests[0].json()
        self.assertEqual(server.requests[0].path, "/api/chat")
        self.assertEqual((body["model"], body["stream"], body["format"], body["options"]["num_predict"]),
                         ("qwen3", False, SCHEMA, 64))
        self.assertEqual(body["messages"][0], {"role": "system", "content": "Be brief."})
        self.assertEqual((done.text, done.usage.input_tokens if done.usage else 0), ('{"ok": true}', 21))

    def test_missing_models_and_a_stopped_server_say_what_to_do(self) -> None:
        with StandIn(json_answer({"error": "model not found"}, 404)) as server, \
                self.assertRaises(ModelUnavailable) as caught:
            OllamaChat(server.url).complete(ModelRef.parse("ollama/qwen3"), request())
        self.assertIn("ollama pull qwen3", str(caught.exception))
        with self.assertRaises(ModelUnavailable) as caught:
            OllamaChat(f"http://127.0.0.1:{free_port()}").complete(ModelRef.parse("ollama/qwen3"), request())
        self.assertIn("start the Ollama app", str(caught.exception))


class MagnitudeTests(TempDirTestCase):
    def test_magnitude_is_the_openai_compatible_local_backend_at_its_own_address(self) -> None:
        reply = {"choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
                 "usage": {"prompt_tokens": 9, "completion_tokens": 3}}
        with (StandIn(json_answer(reply)) as server,
              mock.patch.dict(os.environ, {"MAGNITUDE_URL": f"{server.url}/inference/v1"})):
            done = default_backends()["magnitude"].complete(ModelRef.parse("magnitude/qwen4"), request())
        self.assertEqual(server.requests[0].path, "/inference/v1/chat/completions")
        self.assertEqual(done.text, '{"ok": true}')
        self.assertTrue(MAGNITUDE_URL.startswith("http://127.0.0.1:10100/"))


class FakeAnthropic:
    """The parts of the Anthropic SDK the backend uses; records every call."""

    def __init__(self, *, raise_: Exception | None = None, stop: str = "end_turn") -> None:
        self.calls: list[dict[str, Any]] = []
        self.raise_, self.stop = raise_, stop
        fake = self

        class Messages:
            def create(self, **params: Any) -> Any:
                fake.calls.append(params)
                if fake.raise_ is not None:
                    raise fake.raise_
                return types.SimpleNamespace(
                    content=[types.SimpleNamespace(type="text", text='{"ok": true}')], stop_reason=fake.stop,
                    usage=types.SimpleNamespace(input_tokens=12, output_tokens=4, cache_read_input_tokens=8))

        class Anthropic:
            def __init__(self, api_key: str) -> None:
                self.messages = Messages()

        self.module = types.SimpleNamespace(Anthropic=Anthropic)


class AnthropicTests(TempDirTestCase):
    def backend(self, fake: FakeAnthropic, key: str = "sk-ant-test") -> AnthropicMessages:
        return AnthropicMessages(api_key=key, sdk=lambda: fake.module)

    def test_structured_output_effort_caching_and_web_search(self) -> None:
        fake = FakeAnthropic()
        llm = LLM({"anthropic": self.backend(fake)})
        found = llm.structured("claude-opus-5-5@medium", system="Be brief.", prompt="Is it fine?", schema=SCHEMA,
                               parse=lambda data: data, step="test")
        self.assertEqual(found, {"ok": True})
        call = fake.calls[0]
        self.assertEqual(call["model"], "claude-opus-5-5")
        self.assertEqual(call["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(call["extra_body"]["output_config"], {"format": {"type": "json_schema", "schema": SCHEMA},
                                                               "effort": "medium"})
        self.assertNotIn("tools", call)
        self.backend(fake).complete(ModelRef.parse("claude-sonnet-5-5"), request(schema=None, web=True))
        self.assertEqual(fake.calls[1]["tools"][0]["name"], "web_search")
        self.assertNotIn("extra_body", fake.calls[1])

    def test_errors_become_the_model_layers_errors(self) -> None:
        def kind(name: str) -> type[Exception]:
            return type(name, (Exception,), {})

        cases = [(kind("AuthenticationError")("invalid x-api-key"), ModelAuthError),
                 (kind("BadRequestError")("Your credit balance is too low to access the API"), PlanLimitReached),
                 (kind("APIConnectionError")("Connection error."), ModelUnavailable)]
        for error, expected in cases:
            with self.subTest(error=type(error).__name__), self.assertRaises(expected):
                self.backend(FakeAnthropic(raise_=error)).complete(ModelRef.parse("claude-opus-5-5"), request())
        with self.assertRaises(ModelAuthError), mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.backend(FakeAnthropic(), key="").complete(ModelRef.parse("claude-opus-5-5"), request())
        with self.assertRaises(ModelUnavailable):
            self.backend(FakeAnthropic(stop="refusal")).complete(ModelRef.parse("claude-opus-5-5"), request())


CLAUDE = r'''
import json, os, sys
args = sys.argv[1:]
prompt_file = args[args.index("--system-prompt-file") + 1]
record = {"args": args, "stdin": sys.stdin.read(), "cwd": os.listdir("."), "key": "ANTHROPIC_API_KEY" in os.environ,
          "system": open(prompt_file).read()}
open(os.environ["CLAUDE_RECORD"], "w").write(json.dumps(record))
mode = os.environ.get("CLAUDE_MODE", "ok")
if mode == "limit":
    print(json.dumps({"type": "result", "is_error": True, "result": "Claude usage limit reached; resets at 5pm"}))
    sys.exit(1)
if mode == "login":
    sys.stderr.write("Invalid API key. Please run /login\n")
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                  "structured_output": {"ok": True}, "usage": {"input_tokens": 30, "output_tokens": 7}}))
'''


class ClaudeCodeTests(TempDirTestCase):
    def run_claude(self, mode: str = "ok", **options: Any) -> tuple[Completion, dict[str, Any]]:
        binary = write_fake_cli(self.tmp, "claude", CLAUDE)
        record = self.tmp / "record.json"
        env = {"CLAUDE_RECORD": str(record), "CLAUDE_MODE": mode, "ANTHROPIC_API_KEY": "sk-ant-should-not-pass"}
        with mock.patch.dict(os.environ, env):
            try:
                ref = ModelRef.parse("claude-code/sonnet@high")
                done = ClaudeCodeCLI(str(binary)).complete(ref, request(**options))
            finally:
                seen = json.loads(record.read_text()) if record.exists() else {}
        return done, seen

    def test_an_isolated_run_on_the_owners_plan(self) -> None:
        done, seen = self.run_claude()
        args = seen["args"]
        self.assertEqual((done.text, done.usage.input_tokens if done.usage else 0), ('{"ok": true}', 30))
        for flag in ("--print", "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--output-format") + 1], "json")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.assertEqual(args[args.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertEqual(args[args.index("--model") + 1], "sonnet")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertEqual(json.loads(args[args.index("--json-schema") + 1]), SCHEMA)
        self.assertEqual((seen["stdin"], seen["system"], seen["cwd"], seen["key"]),
                         ("Is it fine?", "Be brief.", [], False))
        self.assertFalse(Path(args[args.index("--system-prompt-file") + 1]).exists())
        _done, searched = self.run_claude(web=True)
        self.assertEqual(searched["args"][searched["args"].index("--tools") + 1], "WebSearch")

    def test_plan_limits_and_sign_in_problems_are_told_apart(self) -> None:
        with self.assertRaises(PlanLimitReached):
            self.run_claude("limit")
        with self.assertRaises(ModelAuthError) as caught:
            self.run_claude("login")
        self.assertIn("sign in", str(caught.exception))
