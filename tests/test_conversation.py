"""The streaming conversation (Q-CONV1, Q-CONV2, Q-CONV3, Q-CONV6, Q-CONV7, Q-CONV9): phase Q6a. The model streams its
answer with tool calls; lookups answer in the same turn; follow-ups remember; long work is queued; interruptions stop
the model; and when the model can't stream, the structured brain answers as before."""

from __future__ import annotations

import json
import threading
import time
import types
import unittest
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

from assistant.core.actionlog import current_source, source
from assistant.core.gate import current
from assistant.core.lifecycle import Lifecycle
from assistant.core.llm import (
    LLM,
    ChatRequest,
    Delta,
    LLMError,
    LocalBackend,
    ModelUnavailable,
    Tool,
    ToolCall,
    Turn,
)
from assistant.core.modelref import ModelRef
from assistant.core.plugin import Action, Confirm, Plugin, Reply
from assistant.core.services import start
from assistant.voice.assistant import LATE, Assistant, Sentence
from assistant.voice.converse import FILLER, History, Lookup, Sentences
from tests.helpers import TempDirTestCase, make_home
from tests.test_assistant import FakeBrain, RecordingNotifier
from tests.test_lifecycle import Clock

SETTINGS = """\
plugins: [phone]
brain:
  model: local/qwen4
  lookup_seconds: 2
notify:
  desktop: false
telemetry:
  enabled: false
location:
  place: Springfield
"""
TEXTS = "Sam (3:10 PM): Running late, sorry!"


class Streamer:
    """The local model, streaming scripted rounds: text pieces, tool calls, seconds to wait, or an error to raise.
    It answers structured requests (the fallback brain) through a ``FakeBrain``."""

    sees_schema = True

    def __init__(self) -> None:
        self.rounds: list[list[Any]] = []
        self.requests: list[ChatRequest] = []
        self.closed = 0
        self.fail: Exception | None = None
        self.brain = FakeBrain()

    def complete(self, ref: ModelRef, request: Any) -> Any:
        return self.brain.complete(ref, request)

    def stream(self, ref: ModelRef, request: ChatRequest) -> Iterator[Delta]:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        script = self.rounds.pop(0) if self.rounds else []
        calls: list[ToolCall] = []
        try:
            for piece in script:
                if isinstance(piece, ToolCall):
                    calls.append(piece)
                elif isinstance(piece, int | float):
                    time.sleep(piece)
                elif isinstance(piece, Exception):
                    raise piece
                else:
                    yield Delta(text=piece)
            yield Delta(calls=tuple(calls), finish="tool_calls" if calls else "stop")
        finally:
            self.closed += 1


class Phone(Plugin):
    """A stand-in capability: reading texts is a lookup; sending one acts."""

    name = "phone"
    title = "Phone"
    delay: ClassVar[float] = 0.0
    confidences: ClassVar[list[float | None]] = []

    def actions(self) -> list[Action]:
        return [Action("read", "Read recent texts", run=self._read, lookup=True),
                Action("send", "Text someone", slots=("to", "body"), run=self._send)]

    def _read(self, _slots: Any) -> Reply:
        time.sleep(self.delay)
        return Reply("Sam texted you.", TEXTS)

    def _send(self, slots: Any) -> Confirm:
        Phone.confidences.append(current().confidence)
        return Confirm(f"Text {slots.get('to')}: {slots.get('body')}", lambda: Reply("Sent."))


def call(name: str, arguments: dict[str, Any] | None = None, number: int = 1) -> ToolCall:
    return ToolCall(f"call_{number}", name, json.dumps(arguments or {}))


class ConversationTestCase(TempDirTestCase):
    settings = SETTINGS

    def setUp(self) -> None:
        super().setUp()
        Phone.delay, Phone.confidences = 0.0, []
        self.model = Streamer()
        self.notifier = RecordingNotifier()
        self.services = start(make_home(self.tmp, self.settings), backends={"local": self.model},
                              builtin={"phone": Phone}, notifier=self.notifier)
        self.assistant = Assistant(self.services)

    def turn(self, text: str, cancel: threading.Event | None = None) -> list[Any]:
        return list(self.assistant.stream(text, cancel=cancel))


class LookupTurnTests(ConversationTestCase):
    def test_a_lookup_is_answered_in_the_same_turn_from_its_result(self) -> None:
        self.model.rounds = [[call("phone__read")], ["Sam texted at 3:10. ", "He's running late."]]
        self.assertEqual(self.turn("what did Sam text me?"),
                         [Sentence("Sam texted at 3:10."), Sentence("He's running late.")])
        first, second = self.model.requests
        tools = {tool.name: tool for tool in first.tools}
        self.assertEqual(tools["phone__read"].parameters, {"type": "object", "properties": {}})
        self.assertEqual(set(tools["phone__send"].parameters["properties"]), {"to", "body", "confidence"},
                         "an acting tool also says how sure the brain is (Q-SAFE1a)")
        self.assertNotIn("okay", tools, "instant-only commands aren't tools")
        self.assertEqual(second.turns[-2:], (
            Turn("assistant", "", (call("phone__read"),)),
            Turn("tool", f"Sam texted you.\n{TEXTS}", call_id="call_1"),
        ))

    def test_a_follow_up_uses_what_the_lookup_found(self) -> None:
        self.model.rounds = [[call("phone__read")], ["Sam's running late."], ["That was at 3:10."]]
        self.turn("what did Sam text me?")
        self.assertEqual(self.turn("what time was that again?"), [Sentence("That was at 3:10.")])
        remembered = self.model.requests[-1].turns
        self.assertEqual(remembered[0], Turn("user", "what did Sam text me?"), "the words, without that turn's data")
        self.assertIn(Turn("tool", f"Sam texted you.\n{TEXTS}", call_id="call_1"), remembered)
        self.assertEqual(remembered[-1].content.split("\n\n")[-1], "what time was that again?")

    def test_the_turns_data_holds_the_time_and_the_place(self) -> None:
        self.model.rounds = [["Hi."]]
        self.turn("hello")
        data = self.model.requests[0].turns[-1].content
        self.assertTrue(data.startswith("<data>\nNow: "))
        self.assertIn("The Mac is in Springfield.", data)
        self.assertIn("Facts that change", self.model.requests[0].system, "Q-CONV9's rule is the model's")

    def test_an_unknown_tool_is_answered_and_the_model_carries_on(self) -> None:
        self.model.rounds = [[call("no_such")], ["I can't do that."]]
        self.assertEqual(self.turn("do the thing"), [Sentence("I can't do that.")])
        self.assertEqual(self.model.requests[1].turns[-1],
                         Turn("tool", "There's no tool named no_such.", call_id="call_1"))

    def test_an_instant_answer_is_remembered_for_the_brain(self) -> None:
        self.turn("remember that I like tea")
        self.model.rounds = [["You like tea."]]
        self.turn("what do I like to drink?")
        turns = self.model.requests[0].turns
        self.assertEqual(turns[0], Turn("user", "remember that I like tea"))
        self.assertEqual(turns[1].role, "assistant")


class TimeBudgetTests(ConversationTestCase):
    def test_a_slow_lookup_says_a_filler_first(self) -> None:
        Phone.delay = 1.3
        self.model.rounds = [[call("phone__read")], ["Sam is running late."]]
        self.assertEqual(self.turn("what did Sam text me?"), [Sentence(FILLER), Sentence("Sam is running late.")])

    def test_a_lookup_past_the_budget_is_finished_in_the_background_and_announced(self) -> None:
        Phone.delay = 2.6
        self.model.rounds = [[call("phone__read")]]
        self.assertEqual(self.turn("what did Sam text me?"), [Sentence(FILLER), Reply(LATE)])
        self.assertEqual(len(self.model.requests), 1, "the conversation moved on without it")
        deadline = time.monotonic() + 5
        while not self.notifier.sent and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("Sam texted you.", [message for _title, message in self.notifier.sent])


class ActingTests(ConversationTestCase):
    def test_an_acting_tool_ends_the_turn_with_its_own_question_and_its_confidence(self) -> None:
        self.model.rounds = [["Okay. ", call("phone__send", {"to": "Sam", "body": "on my way", "confidence": 0.62})]]
        self.assertEqual(self.turn("text Sam on my way"), [
            Sentence("Okay."), Reply("Text Sam: on my way. Should I go ahead?", follow_up=True)])
        self.assertEqual((Phone.confidences, len(self.model.requests)), ([0.62], 1))
        self.assertEqual(self.turn("yes"), [Reply("Sent.")], "the answer goes to the question, instantly")

    def test_a_long_request_is_confirmed_and_queued_during_a_conversation(self) -> None:
        self.services.lifecycle = Lifecycle(clock=Clock())
        self.services.lifecycle.interaction("the Mac")
        self.services.executor = types.SimpleNamespace(kick=lambda: None)
        goal = "research the best standing desks under $600 and email me a summary"
        self.model.rounds = [[call("task", {"goal": goal, "confidence": 0.9})]]
        [reply] = self.turn(goal)
        self.assertTrue(reply.say.startswith("I've queued that as task 1, to start once we're done talking."))
        record = self.services.taskstore.get(1)
        self.assertEqual((getattr(record, "goal", None), getattr(record, "deferred", None)), (goal, True))


class InterruptionTests(ConversationTestCase):
    def test_an_interruption_stops_the_turn_and_closes_the_models_stream(self) -> None:
        self.model.rounds = [["One. ", 0.2, "Two. ", 0.2, "Three."]]
        cancel = threading.Event()
        pieces = []
        for piece in self.assistant.stream("count", cancel=cancel):
            pieces.append(piece)
            cancel.set()
        self.assertEqual((pieces, self.model.closed), ([Sentence("One.")], 1))
        self.model.rounds = [["Okay."]]
        self.turn("go on")
        self.assertEqual(self.model.requests[-1].turns[1], Turn("assistant", "One. (interrupted)"))

    def test_a_turn_abandoned_by_its_reader_still_closes_the_model_and_is_remembered(self) -> None:
        self.model.rounds = [["One. ", 0.1, "Two. ", "Three."]]
        pieces = self.assistant.stream("count")
        self.assertEqual(next(pieces), Sentence("One."))
        pieces.close()
        self.assertEqual(self.model.closed, 1)
        self.assertEqual(self.assistant._turns[-1], ("count", "One."))


class FallbackTests(ConversationTestCase):
    def test_a_model_that_cant_stream_or_says_nothing_leaves_the_turn_to_the_structured_brain(self) -> None:
        self.model.fail = ModelUnavailable("the local model server isn't answering")
        self.model.brain.answers = [{"action": "answer", "slots": [], "say": "Hello there."}]
        self.assertEqual(self.turn("hello"), [Reply("Hello there.")])
        self.model.fail = None
        self.model.rounds = [[]]
        self.model.brain.answers = [{"action": "answer", "slots": [], "say": "Hi again."}]
        self.assertEqual(self.turn("hello again"), [Reply("Hi again.")], "nothing usable, as when a call is "
                         "mistaken for reasoning")

    def test_a_stream_that_breaks_after_speaking_apologizes(self) -> None:
        self.model.rounds = [["Sam texted. ", LLMError("the connection broke")]]
        self.assertEqual(self.turn("what did Sam say?"),
                         [Sentence("Sam texted."), Sentence("Sorry, I lost my train of thought.")])

    def test_handle_joins_the_sentences_into_one_reply_for_siri_and_terminal(self) -> None:
        self.model.rounds = [["It's 4 PM. ", "Anything else?"]]
        self.assertEqual(self.assistant.handle("what time is it"),
                         [Reply("It's 4 PM. Anything else?", follow_up=True)])


class CloudOnlyTests(ConversationTestCase):
    settings = SETTINGS.replace("model: local/qwen4", "model: openai/gpt-6-luna@low")

    def setUp(self) -> None:
        TempDirTestCase.setUp(self)
        Phone.delay, Phone.confidences = 0.0, []
        self.model = Streamer()
        self.notifier = RecordingNotifier()
        self.services = start(make_home(self.tmp, self.settings), backends={"openai": self.model},
                              builtin={"phone": Phone}, notifier=self.notifier)
        self.assistant = Assistant(self.services)

    def test_tool_results_never_go_to_a_cloud_model(self) -> None:
        self.model.brain.answers = [{"action": "phone.read", "slots": [], "say": ""}]
        self.assertEqual(self.turn("what did Sam text me?"), [Reply("Sam texted you.", TEXTS)])
        self.assertEqual(self.model.requests, [], "no streaming conversation with a cloud model")


class PartsTests(unittest.TestCase):
    def test_a_lookup_says_when_its_slow_and_when_its_late(self) -> None:
        quick = Lookup(lambda: "found", filler_after=0.2, budget=0.4)
        self.assertEqual((list(quick.steps()), quick.result(1)), ([], "found"))
        slow = Lookup(lambda: time.sleep(0.5) or "late", filler_after=0.1, budget=0.2)
        self.assertEqual(list(slow.steps()), ["filler", "late"])
        self.assertEqual(slow.result(2), "late")

        def broken() -> None:
            raise RuntimeError("no network")

        failing = Lookup(broken, filler_after=0.5, budget=1)
        list(failing.steps())
        with self.assertRaisesRegex(RuntimeError, "no network"):
            failing.result(1)

    def test_a_lookup_runs_in_the_callers_context(self) -> None:
        with source("device:iPhone"):
            lookup = Lookup(current_source, filler_after=0.5, budget=1)
        list(lookup.steps())
        self.assertEqual(lookup.result(1), "device:iPhone")

    def test_sentences_come_as_theyre_complete(self) -> None:
        cut = Sentences()
        self.assertEqual(cut.feed("It's 41 degrees"), [])
        self.assertEqual(cut.feed(" and raining. Sam texted at 4 p.m. to"), ["It's 41 degrees and raining."])
        self.assertEqual(cut.feed("day! Dr. Lee moved it to 3.5 hours later? **Bring** an"),
                         ["Sam texted at 4 p.m. today!", "Dr. Lee moved it to 3.5 hours later?"])
        self.assertEqual(cut.feed(" umbrella.\n- one\n"), ["Bring an umbrella.", "one"])
        self.assertEqual(cut.flush(), [])
        self.assertEqual((cut.feed("no end"), cut.flush()), ([], ["no end"]))

    def test_the_history_keeps_whole_exchanges_within_its_limits_and_scrubbed(self) -> None:
        history = History(exchanges=2, characters=61)
        history.add([Turn("user", "my key is sk-proj-abcdefghijklmnopqrstuvwxyz123456")])
        self.assertEqual(history.turns(), [Turn("user", "my key is [SECRET]")])
        history.add([Turn("user", "a" * 30), Turn("tool", "b" * 30, call_id="c")])
        self.assertEqual([turn.content[:1] for turn in history.turns()], ["a", "b"], "the oldest exchange went")
        history.add([Turn("user", "c")])
        self.assertEqual([turn.content for turn in history.turns()], ["a" * 30, "b" * 30, "c"])
        history.add([Turn("user", "d")])
        self.assertEqual([turn.content for turn in history.turns()], ["c", "d"], "two exchanges at most")


class Events:
    """A stand-in llama-server streaming scripted server-sent events, and noticing when the client hangs up."""

    def __init__(self, *lines: str | float, status: int = 200) -> None:
        self.lines, self.status = lines, status
        self.bodies: list[dict[str, Any]] = []
        self.hung_up = threading.Event()

    def __enter__(self) -> Events:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                owner.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(owner.status)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for line in owner.lines:
                        if isinstance(line, float):
                            time.sleep(line)
                            continue
                        self.wfile.write(f"{line}\n\n".encode())
                        self.wfile.flush()
                except OSError:
                    owner.hung_up.set()

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()


def chunk(delta: dict[str, Any] | None = None, finish: str | None = None, **more: Any) -> str:
    choices = [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if delta is not None or finish else []
    return "data: " + json.dumps({"choices": choices, **more})


REF = ModelRef.parse("local/qwen4")


class LocalStreamingTests(unittest.TestCase):
    def test_text_streams_in_pieces_and_the_request_follows_the_openai_shape(self) -> None:
        with Events(chunk({"content": "It's "}), chunk({"content": "41."}), chunk(finish="stop"),
                    chunk(usage={"prompt_tokens": 900, "completion_tokens": 4,
                                 "prompt_tokens_details": {"cached_tokens": 850}}), "data: [DONE]") as server:
            request = ChatRequest("rules", (Turn("user", "weather?"),
                                            Turn("assistant", "", (ToolCall("c1", "weather__forecast", "{}"),)),
                                            Turn("tool", "41 and rain", call_id="c1")),
                                  (Tool("weather__forecast", "Say the weather", {"type": "object",
                                                                                  "properties": {}}),))
            pieces = list(LocalBackend(server.url).stream(REF, request))
        self.assertEqual([piece.text for piece in pieces[:-1]], ["It's ", "41."])
        self.assertEqual((pieces[-1].finish, pieces[-1].calls, getattr(pieces[-1].usage, "cached_tokens", None)),
                         ("stop", (), 850))
        body = server.bodies[0]
        self.assertEqual((body["stream"], body["stream_options"], body["model"]),
                         (True, {"include_usage": True}, "qwen4"))
        self.assertEqual(body["tools"], [{"type": "function", "function": {
            "name": "weather__forecast", "description": "Say the weather",
            "parameters": {"type": "object", "properties": {}}}}])
        self.assertEqual(body["messages"][1:], [
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "weather__forecast", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "41 and rain"},
        ])

    def test_tool_calls_come_together_from_their_pieces(self) -> None:
        with Events(chunk({"tool_calls": [{"index": 0, "id": "a", "type": "function",
                                           "function": {"name": "phone__send", "arguments": ""}}]}),
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"to": "Sa'}}]}),
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'm"}'}}]}),
                    chunk({"tool_calls": [{"index": 1, "id": "b", "function": {"name": "phone__read",
                                                                               "arguments": "{}"}}]}),
                    chunk(finish="tool_calls"), "data: [DONE]") as server:
            pieces = list(LocalBackend(server.url).stream(REF, ChatRequest("s", (Turn("user", "u"),))))
        self.assertEqual(pieces, [Delta(calls=(ToolCall("a", "phone__send", '{"to": "Sam"}'),
                                               ToolCall("b", "phone__read", "{}")), finish="tool_calls")])
        self.assertEqual(pieces[0].calls[0].parsed(), {"to": "Sam"})

    def test_failures_become_plain_errors(self) -> None:
        request = ChatRequest("s", (Turn("user", "u"),))
        with Events("data: {}", status=503) as server, self.assertRaisesRegex(ModelUnavailable, "still loading"):
            list(LocalBackend(server.url).stream(REF, request))
        with Events("data: {}", status=500) as server, self.assertRaisesRegex(LLMError, "returned 500"):
            list(LocalBackend(server.url).stream(REF, request))
        with self.assertRaises(ModelUnavailable):
            list(LocalBackend("http://127.0.0.1:9/v1").stream(REF, request))

    def test_closing_the_stream_hangs_up_so_the_server_stops(self) -> None:
        with Events(chunk({"content": "One. "}), *([0.1, chunk({"content": "more "})] * 40)) as server:
            pieces = LocalBackend(server.url).stream(REF, ChatRequest("s", (Turn("user", "u"),)))
            self.assertEqual(next(pieces).text, "One. ")
            pieces.close()
            self.assertTrue(server.hung_up.wait(5), "llama-server notices and cancels the task")


class StreamFallbackTests(unittest.TestCase):
    def test_a_model_hands_over_only_before_its_first_piece_and_backends_that_cant_stream_are_skipped(self) -> None:
        failing, working = Streamer(), Streamer()
        failing.fail = ModelUnavailable("down")
        working.rounds = [["Hello."]]
        llm = LLM({"local": failing, "glimmer": working, "openai": FakeBrain()})
        with self.assertLogs("assistant.core.llm", level="WARNING") as logged:
            pieces = list(llm.stream(["local/qwen4", "glimmer/muse-glimmer-1.5"], system="s",
                                     turns=[Turn("user", "u")], step="conversation"))
        self.assertEqual([piece.text for piece in pieces], ["Hello.", ""])
        self.assertIn("trying 'glimmer/muse-glimmer-1.5' next", logged.output[0])
        with self.assertLogs("assistant.core.llm", level="WARNING"), self.assertRaises(LLMError):
            list(llm.stream(["openai/gpt-6-luna@low"], system="s", turns=[Turn("user", "u")], step="conversation"))
