"""Decision models: the /v1/systemone client, and Kev mapping and claim checks (spec §6.5, FR-G6, FR-G3)."""

from __future__ import annotations

import json
from typing import Any

from assistant.core.decisions import DecisionError, Decisions
from assistant.core.llm import LLM, Completion, Request
from assistant.core.modelref import ModelRef
from assistant.plugins.jobs import kev
from assistant.plugins.jobs.forms import Field, map_fields
from assistant.plugins.jobs.latex_tailor import check_claims
from tests.helpers import Recorded, StandIn, TempDirTestCase, free_port

FIELDS = [Field("#email", "Email", "email", True), Field("#auth", "Authorized to work in the US?", "radio", True,
                                                         ("Yes", "No")), Field("#why", "Why us?", "textarea", True)]
NAMES = ["email", "phone", "work_authorization", "linkedin"]


def answer(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 200, {"Content-Type": "application/json"}, json.dumps({"model": "ggml-org/Kev-4B-GGUF", "answers": body,
                                                                  "usage": {"input_tokens": 10, "output_tokens": 0}}
                                                                 ).encode()


def chosen(choice: str, confidence: float) -> dict[str, Any]:
    return {"type": "choice", "choice": choice, "confidence": confidence, "probabilities": {choice: confidence}}


class LanguageModel:
    sees_schema = True

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, ref: ModelRef, request: Request) -> Completion:
        self.calls += 1
        return Completion(json.dumps({"fields": [{"key": "#email", "source": "profile", "name": "email"}],
                                      "lines": [{"number": 1, "supported": True, "problem": ""}]}))


class ClientTests(TempDirTestCase):
    def test_the_request_and_reply_follow_the_systemone_format(self) -> None:
        with StandIn(answer({"q": chosen("billing", 0.86)})) as server:
            picked = Decisions(server.url).choice("A customer message.", "Which team?", {"billing": "payments",
                                                                                          "shipping": None})
        self.assertEqual((picked.choice, picked.confidence), ("billing", 0.86))
        (request,) = server.requests
        self.assertEqual(request.path, "/v1/systemone")
        self.assertEqual(request.json(), {"state": "A customer message.", "questions": {"q": {
            "type": "choice", "instructions": "Which team?", "criteria": {"billing": "payments", "shipping": None}}}})

    def test_questions_are_batched_and_every_one_must_come_back(self) -> None:
        def echo(recorded: Recorded) -> tuple[int, dict[str, str], bytes]:
            names = recorded.json()["questions"]
            return answer({name: {"type": "noul", "noul": 0.9} for name in names})

        with StandIn(echo) as server:
            questions = {f"l{n}": {"type": "noul", "instructions": "?"} for n in range(40)}
            answers = Decisions(server.url).ask("s", questions)
        self.assertEqual((len(answers), [len(r.json()["questions"]) for r in server.requests]), (40, [32, 8]))
        with StandIn(answer({})) as server, self.assertRaises(DecisionError) as caught:
            Decisions(server.url).ask("s", {"a": {"type": "noul", "instructions": "?"}})
        self.assertIn("unanswered", str(caught.exception))
        with self.assertRaises(DecisionError) as caught:
            Decisions(f"http://127.0.0.1:{free_port()}").ask("s", {"a": {"type": "noul", "instructions": "?"}})
        self.assertIn("couldn't be reached", str(caught.exception))


class KevTests(TempDirTestCase):
    def test_mapping_keeps_confident_picks_and_leaves_the_rest_to_the_owner(self) -> None:
        with StandIn(answer({"field_0": chosen("profile:email", 0.97), "field_1": chosen("profile:work_authorization",
                                                                                          0.41),
                             "field_2": chosen("ask", 0.88)})) as server:
            mapped = kev.map_fields(Decisions(server.url), ModelRef.parse("kev/default"), FIELDS, profile_names=NAMES,
                                    bank_questions=["Why do you want this job?"])
        self.assertEqual({key: (m.source, m.name) for key, m in mapped.items()},
                         {"#email": ("profile", "email"), "#auth": ("unknown", ""), "#why": ("unknown", "")})
        sent = json.dumps(server.requests[0].json())
        self.assertIn("profile:work_authorization", sent)
        self.assertIn('"ask"', sent)
        options = server.requests[0].json()["questions"]["field_0"]["criteria"]
        self.assertEqual(next(iter(options)), "profile:email")
        self.assertLessEqual(len(options), 40)

    def test_claims_pass_only_at_eighty_percent(self) -> None:
        with StandIn(answer({"line_1": {"type": "noul", "noul": 0.93}, "line_2": {"type": "noul", "noul": 0.79}})) as s:
            problems = kev.check_claims(Decisions(s.url), ModelRef.parse("kev/default"), base="Built pipelines.",
                                        lines=["Built data pipelines.", "Led a team of 12."])
        self.assertEqual(len(problems), 1)
        self.assertIn("Line 2", problems[0])
        self.assertIn("0.79", problems[0])


class ListTests(TempDirTestCase):
    def test_decision_models_first_then_language_models_when_they_fail(self) -> None:
        language = LanguageModel()
        llm = LLM({"local": language})
        with StandIn(answer({"field_0": chosen("profile:email", 0.97), "field_1": chosen("skip", 0.9),
                             "field_2": chosen("ask", 0.9)})) as server:
            mapped = map_fields(llm, ["kev/default", "local/qwen4"], FIELDS, profile_names=NAMES, bank_questions=[],
                                decisions=Decisions(server.url))
        self.assertEqual((mapped["#email"].source, language.calls), ("profile", 0))
        down = Decisions(f"http://127.0.0.1:{free_port()}")
        with self.assertLogs("assistant.plugins.jobs.forms", level="WARNING"):
            fallback = map_fields(llm, ["kev/default", "local/qwen4"], FIELDS, profile_names=NAMES,
                                  bank_questions=[], decisions=down)
        self.assertEqual((fallback["#email"].name, language.calls), ("email", 1))
        self.assertEqual(check_claims(llm, ["kev/default", "local/qwen4"], base="b", lines=["l"], decisions=down), [])
        self.assertEqual(language.calls, 2)
        self.assertIsNone(check_claims(llm, ["kev/default"], base="b", lines=["l"], decisions=down))
