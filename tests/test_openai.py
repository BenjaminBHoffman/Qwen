"""OpenAI's Responses API and the Codex CLI, against local stand-ins (§6.3, NFR-1.4, NFR-5.3)."""

from __future__ import annotations

import json
import os
import time
import unittest
from typing import Any
from unittest import mock

from assistant.core.llm import (
    Completion,
    LLMError,
    Message,
    ModelAuthError,
    ModelUnavailable,
    PlanLimitReached,
    Request,
    strict,
)
from assistant.core.modelref import ModelRef
from assistant.core.openai_models import BILLING_CODES, CodexCLI, OpenAIResponses
from assistant.core.telemetry import Usage
from tests.helpers import Recorded, StandIn, TempDirTestCase, free_port, write_fake_cli

KEY = "sk-test-not-a-real-key-0000"
SOL = ModelRef.parse("openai/gpt-6.2-sol@medium")


def _output(text: str) -> dict[str, Any]:
    return {"status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 1200, "output_tokens": 300, "input_tokens_details": {"cached_tokens": 200}}}


def _request(timeout: float = 5) -> Request:
    return Request("s", (Message("user", "u"),), timeout=timeout)


class RequestTests(unittest.TestCase):
    def test_the_request_follows_the_documented_shape(self) -> None:
        schema = strict({"type": "object", "properties": {"latex": {"type": "string"}}})
        request = Request("SYSTEM", (Message("user", "USER"),), json_schema=schema, schema_name="tailored",
                          web_search=True, timeout=5)
        with StandIn((200, {}, _output("{}"))) as server:
            OpenAIResponses(api_key=KEY, base_url=server.url + "/v1").complete(SOL, request)
        recorded = server.requests[0]
        self.assertEqual(recorded.path, "/v1/responses")
        self.assertEqual(recorded.headers.get("Authorization"), f"Bearer {KEY}")
        self.assertEqual(recorded.json(), {
            "model": "gpt-6.2-sol", "instructions": "SYSTEM", "input": "USER", "max_output_tokens": 32000,
            "store": False, "reasoning": {"effort": "medium"},
            "text": {"format": {"type": "json_schema", "name": "tailored", "strict": True, "schema": schema}},
            "tools": [{"type": "web_search"}],
        })
        self.assertNotIn(KEY, recorded.body.decode())

    def test_optional_parts_are_sent_only_when_asked(self) -> None:
        request = Request("S", (Message("user", "a"), Message("assistant", "b"), Message("user", "c")), timeout=5)
        with StandIn((200, {}, _output("x"))) as server:
            OpenAIResponses(api_key=KEY, base_url=server.url + "/v1").complete(ModelRef.parse("openai/gpt-6-luna"),
                                                                               request)
        body = server.requests[0].json()
        self.assertEqual(body["input"], [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                                         {"role": "user", "content": "c"}])
        for key in ("reasoning", "text", "tools"):
            self.assertNotIn(key, body)

    def test_the_key_and_address_can_come_from_the_environment(self) -> None:
        with StandIn((200, {}, _output("x"))) as server, mock.patch.dict(
            os.environ, {"OPENAI_API_KEY": KEY, "OPENAI_BASE_URL": server.url + "/v1"}
        ):
            OpenAIResponses().complete(ModelRef.parse("openai/gpt-6-luna@low"), _request())
        self.assertEqual(server.requests[0].headers.get("Authorization"), f"Bearer {KEY}")

    def test_a_missing_key_stops_before_any_request(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}), self.assertRaises(ModelAuthError):
            OpenAIResponses(base_url=f"http://127.0.0.1:{free_port()}/v1").complete(SOL, _request())


class ReadingTests(unittest.TestCase):
    def read(self, body: dict[str, Any]) -> Completion:
        with StandIn((200, {}, body)) as server:
            return OpenAIResponses(api_key=KEY, base_url=server.url + "/v1").complete(SOL, _request())

    def test_only_the_final_answer_is_read(self) -> None:
        completion = self.read({"status": "completed", "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "Thinking..."}]},
            {"type": "message", "phase": "final_answer",
             "content": [{"type": "output_text", "text": '{"ok": '}, {"type": "output_text", "text": "true}"}]},
        ], "usage": {"input_tokens": 10, "output_tokens": 5}})
        self.assertEqual(completion, Completion('{"ok": true}', Usage(10, 5, 0)))

    def test_refusals_and_incomplete_responses_count_as_nothing_usable(self) -> None:
        refusal = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "refusal", "refusal": "I can't help with that."}]}]}
        incomplete = {**_output('{"latex": "\\\\documentclass'), "status": "incomplete",
                      "incomplete_details": {"reason": "max_output_tokens"}}
        for body in (refusal, incomplete):
            with self.subTest(status=body["status"]), self.assertLogs("assistant.core.openai_models", "WARNING"):
                self.assertEqual(self.read(body).text, "")

    def test_usage_includes_cached_tokens(self) -> None:
        self.assertEqual(self.read(_output("hi")).usage, Usage(1200, 300, 200))


class ErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sleeps: list[float] = []

    def backend(self, url: str) -> OpenAIResponses:
        return OpenAIResponses(api_key=KEY, base_url=url + "/v1", sleep=self.sleeps.append)

    def test_every_billing_error_stops_at_once_without_a_retry(self) -> None:
        for code in [*sorted(BILLING_CODES), "some_future_limit"]:
            with self.subTest(code=code):
                self.sleeps.clear()
                body = {"error": {"type": "insufficient_quota", "code": code, "message": "You exceeded your quota."}}
                with StandIn((429, {}, body)) as server, self.assertRaises(PlanLimitReached) as caught:
                    self.backend(server.url).complete(SOL, _request())
                self.assertEqual((len(server.requests), self.sleeps), (1, []))
                self.assertIn("billing", str(caught.exception))

    def test_rate_limits_are_retried_honoring_retry_after(self) -> None:
        slow_down = (429, {"Retry-After": "2"}, {"error": {"type": "rate_limit_error", "code": "slow_down",
                                                           "message": "Slow down."}})
        with StandIn(slow_down, (200, {}, _output("done"))) as server:
            result = self.backend(server.url).complete(SOL, _request())
        self.assertEqual((result.text, self.sleeps, len(server.requests)), ("done", [2.0], 2))

    def test_retry_after_is_capped_at_a_minute(self) -> None:
        wait = (429, {"Retry-After": "3600"}, {"error": {"message": "wait"}})
        with StandIn(wait, (200, {}, _output("ok"))) as server:
            self.backend(server.url).complete(SOL, _request())
        self.assertEqual(self.sleeps, [60.0])

    def test_server_errors_back_off_exponentially_and_stop_after_four_attempts(self) -> None:
        with (StandIn((500, {}, {"error": {"message": "server error"}}), (502, {}, "bad gateway"), (503, {}, {}),
                      (504, {}, {"error": {"message": "upstream timeout"}})) as server,
              self.assertRaises(LLMError) as caught):
            self.backend(server.url).complete(SOL, _request())
        self.assertEqual((self.sleeps, len(server.requests)), ([1.0, 2.0, 4.0], 4))
        self.assertIn("504", str(caught.exception))

    def test_a_rejected_key_names_the_key_and_never_shows_it(self) -> None:
        body = {"error": {"message": f"Incorrect API key provided: {KEY}.", "code": "invalid_api_key"}}
        with StandIn((401, {}, body)) as server, self.assertRaises(ModelAuthError) as caught:
            self.backend(server.url).complete(SOL, _request())
        self.assertIn("OPENAI_API_KEY", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_other_errors_show_openai_message_scrubbed(self) -> None:
        leaked = "sk-proj-abcdefghijklmnop1234567890"
        body = {"error": {"message": f"Invalid schema near {leaked}", "type": "invalid_request_error"}}
        with StandIn((400, {}, body)) as server, self.assertRaises(LLMError) as caught:
            self.backend(server.url).complete(SOL, _request())
        self.assertIn("Invalid schema", str(caught.exception))
        self.assertNotIn(leaked, str(caught.exception))

    def test_a_timed_out_request_is_never_retried(self) -> None:
        def slow(_request: Recorded) -> tuple[int, dict[str, str], dict[str, Any]]:
            time.sleep(1.0)
            return 200, {}, _output("late")

        with StandIn(slow) as server, self.assertRaises(ModelUnavailable):
            self.backend(server.url).complete(SOL, _request(timeout=0.2))
        self.assertEqual((len(server.requests), self.sleeps), (1, []))

    def test_an_unreachable_server_is_retried_then_reported(self) -> None:
        with self.assertRaises(ModelUnavailable):
            self.backend(f"http://127.0.0.1:{free_port()}").complete(SOL, _request())
        self.assertEqual(self.sleeps, [1.0, 2.0, 4.0])


FAKE_CODEX = r'''
import json, os, sys, time
args = sys.argv[1:]
record = {"argv": args, "stdin": sys.stdin.read(), "cwd_entries": os.listdir(".")}
record["has_key"] = "OPENAI_API_KEY" in os.environ
if "--output-schema" in args:
    with open(args[args.index("--output-schema") + 1]) as handle:
        record["schema"] = json.load(handle)
with open(os.environ["FAKE_CODEX_LOG"], "a") as handle:
    handle.write(json.dumps(record) + "\n")
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
if mode == "limit":
    sys.stderr.write("ERROR: You've hit your usage limit. Try again later.\n")
    sys.exit(1)
if mode == "auth":
    sys.stderr.write("Error: Not logged in. Run codex login\n")
    sys.exit(1)
if mode == "crash":
    sys.stderr.write("thread 'main' panicked\n")
    sys.exit(101)
if mode == "slow":
    time.sleep(5)
with open(args[args.index("-o") + 1], "w") as handle:
    handle.write('{"ok": true}')
print(json.dumps({"type": "thread.started"}))
usage = {"input_tokens": 900, "cached_input_tokens": 100, "output_tokens": 40}
print(json.dumps({"type": "turn.completed", "usage": usage}))
'''


class CodexTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.cli = write_fake_cli(self.tmp, "codex", FAKE_CODEX)
        self.log_path = self.tmp / "codex-calls.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {"FAKE_CODEX_LOG": str(self.log_path), "OPENAI_API_KEY": KEY}))

    def run_codex(self, mode: str = "ok", request: Request | None = None) -> Completion:
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODE": mode}):
            return CodexCLI(binary=str(self.cli)).complete(
                ModelRef.parse("codex/gpt-6.2-sol@medium"), request or Request("SYSTEM", (Message("user", "USER"),),
                                                                                timeout=10)
            )

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def test_flags_prompt_schema_reply_and_usage(self) -> None:
        schema = strict({"type": "object", "properties": {"ok": {"type": "boolean"}}})
        completion = self.run_codex(request=Request("SYSTEM", (Message("user", "USER"),), json_schema=schema,
                                                    timeout=10))
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[:9], ["exec", "--model", "gpt-6.2-sol", "--sandbox", "read-only", "--ephemeral",
                                    "--skip-git-repo-check", "--json", "-o"])
        self.assertEqual(argv[10:13], ["-c", "model_reasoning_effort=medium", "--output-schema"])
        self.assertEqual(argv[-1], "-")
        self.assertEqual(call["schema"], schema)
        self.assertEqual(call["stdin"], "SYSTEM\n\nUSER")
        self.assertEqual(completion, Completion('{"ok": true}', Usage(900, 40, 100)))

    def test_it_runs_in_an_empty_folder_without_the_api_key(self) -> None:
        self.run_codex()
        call = self.calls()[0]
        self.assertEqual((call["cwd_entries"], call["has_key"]), ([], False))

    def test_web_search_goes_before_exec(self) -> None:
        self.run_codex(request=Request("S", (Message("user", "U"),), web_search=True, timeout=10))
        self.assertEqual(self.calls()[0]["argv"][:2], ["--search", "exec"])

    def test_plan_limits_sign_in_problems_and_crashes_are_told_apart(self) -> None:
        for mode, error in (("limit", PlanLimitReached), ("auth", ModelAuthError), ("crash", LLMError)):
            with self.subTest(mode=mode), self.assertRaises(LLMError) as caught:
                self.run_codex(mode)
            self.assertIs(type(caught.exception), error)

    def test_a_missing_cli_and_a_timeout_are_unavailable(self) -> None:
        with self.assertRaises(ModelUnavailable):
            CodexCLI(binary=str(self.tmp / "no-such-codex")).complete(ModelRef.parse("codex/gpt-6.2-sol"), _request())
        with self.assertRaises(ModelUnavailable):
            self.run_codex("slow", request=Request("S", (Message("user", "U"),), timeout=0.5))
