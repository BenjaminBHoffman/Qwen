"""Tailoring's checks and fix rounds, the mapping rules, and review accounting (FR-G3, FR-G6, FR-G9, NFR-3.1).

The tailoring tests compile with the real pdflatex."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from assistant.core.llm import LLM, Completion, ModelUnavailable, Request
from assistant.core.modelref import ModelRef
from assistant.plugins.jobs.ats import Term
from assistant.plugins.jobs.forms import AnswerBank, Field, FieldMap, LabelCache, map_fields, resolve
from assistant.plugins.jobs.history import History
from assistant.plugins.jobs.latex_tailor import CLAIM_RULES, Contact, tailor
from assistant.plugins.jobs.review_queue import QueueItem, ReviewQueue
from tests.fixtures import RESUME
from tests.helpers import TempDirTestCase

PROMPT = "Tailor this resume."
WHO = Contact(name="Jordan Rivera", email="jordan.rivera@example.com", phone="+1 (555) 010-4477", location="Boston, MA")


@dataclass
class Scripted:
    """The tailoring model replies with each function of the placeholdered resume in turn; the verifier rejects any
    line that mentions a team it led."""

    replies: list[Callable[[str], str]]
    tailor_requests: list[Request] = field(default_factory=list)
    sees_schema: bool = True

    def complete(self, ref: ModelRef, request: Request) -> Completion:
        last = request.messages[-1].content
        if request.system == CLAIM_RULES:
            lines = re.findall(r"^(\d+)\. (.*)$", last.split("Tailored lines:", 1)[1], re.MULTILINE)
            verdicts = [{"number": int(n), "supported": "Led a team" not in text,
                         "problem": "" if "Led a team" not in text else "no team is mentioned"} for n, text in lines]
            return Completion(json.dumps({"lines": verdicts}))
        self.tailor_requests.append(request)
        resume = request.messages[0].content.split("The resume (LaTeX):\n", 1)[1].split("\n\nThe job posting:", 1)[0]
        return Completion(self.replies.pop(0)(resume) if self.replies else "")


def reworded(resume: str) -> str:
    return resume.replace("Built Python pipelines", "Designed and built Python pipelines")


def invented(resume: str) -> str:
    return resume.replace(r"\item Wrote", r"\item Led a team of 12 engineers. Wrote")


class TailorTests(TempDirTestCase):
    def run_tailor(self, *replies: Callable[[str], str], terms: tuple[Term, ...] = ()) -> tuple[object, Scripted]:
        model = Scripted(list(replies))
        made = tailor(LLM({"local": model}), tailor_models="local/a", verify_models="local/b", prompt=PROMPT,
                      base_tex=RESUME, contact=WHO, posting="Python and Docker.", terms=terms, fix_rounds=2)
        return made, model

    def test_a_supported_rewrite_is_kept_with_the_real_contact_details(self) -> None:
        made, model = self.run_tailor(reworded)
        self.assertFalse(made.reverted)
        self.assertIn("Designed and built", made.tex)
        self.assertIn("jordan.rivera@example.com", made.tex)
        self.assertNotIn("PLACEHOLDER", made.tex)
        self.assertEqual(len(model.tailor_requests), 1)
        self.assertEqual(model.tailor_requests[0].system, PROMPT)
        self.assertNotIn("Jordan", model.tailor_requests[0].messages[0].content)

    def test_an_unsupported_claim_is_sent_back_and_fixed(self) -> None:
        made, model = self.run_tailor(invented, reworded)
        self.assertFalse(made.reverted)
        self.assertNotIn("Led a team", made.tex)
        fix = model.tailor_requests[1].messages[-1].content
        self.assertIn("Fix these problems", fix)
        self.assertIn("no team is mentioned", fix)

    def test_problems_that_remain_mean_the_owners_own_resume_is_used(self) -> None:
        made, model = self.run_tailor(invented, invented, invented)
        self.assertTrue(made.reverted)
        self.assertEqual(made.tex, RESUME)
        self.assertEqual(len(model.tailor_requests), 3)
        self.assertTrue(any("isn't supported" in problem for problem in made.problems))
        made, _model = self.run_tailor(lambda _resume: "I can't help with that.")
        self.assertEqual((made.reverted, made.problems), (True, ("The tailoring model returned nothing usable.",)))

    def test_a_dropped_placeholder_is_caught_and_sent_back(self) -> None:
        made, model = self.run_tailor(lambda resume: resume.replace("PLACEHOLDEREMAIL", ""), reworded)
        self.assertFalse(made.reverted)
        self.assertIn("jordan.rivera@example.com", made.tex)
        self.assertEqual(len(model.tailor_requests), 2)

    def test_a_low_ats_score_asks_once_more_for_terms_the_original_supports(self) -> None:
        drop = lambda resume: reworded(resume).replace(", Docker.", ".")  # noqa: E731
        made, model = self.run_tailor(drop, reworded, terms=(Term("Python", True), Term("Docker")))
        self.assertIn("Docker", model.tailor_requests[1].messages[-1].content)
        self.assertEqual((made.reverted, made.ats.score if made.ats else None), (False, 100))


class MappingTests(TempDirTestCase):
    FIELDS: ClassVar[list[Field]] = [
        Field("#email", "Email", "email", True),
        Field("#auth", "Authorized to work here?", "radio", True, ("Yes", "No")),
        Field("#ssn", "Social Security Number", "text", True),
        Field("#why", "Why us?", "textarea", True),
        Field("#terms", "I agree to the terms", "checkbox", True),
        Field("#years", "Years of Python?", "text", False),
    ]
    PROFILE: ClassVar[dict[str, Any]] = {
        "email": "jordan.rivera@example.com",
        "work_authorization": {"US": "Yes", "CA": "No"},
        "consents": {"terms": True},
    }

    def mapping(self, answer: object) -> tuple[dict[str, FieldMap], list[str]]:
        prompts: list[str] = []

        class Model:
            sees_schema = True

            def complete(self, ref: ModelRef, request: Request) -> Completion:
                prompts.append(request.messages[0].content)
                if isinstance(answer, Exception):
                    raise answer
                return Completion(json.dumps(answer))

        found = map_fields(LLM({"local": Model()}), "local/m", self.FIELDS, profile_names=["email",
                           "work_authorization.CA", "work_authorization.US", "consents.terms"],
                           bank_questions=["Years of Python?"])
        return found, prompts

    def test_only_listed_names_survive_and_values_are_never_shown(self) -> None:
        found, prompts = self.mapping({"fields": [
            {"key": "#email", "source": "profile", "name": "email"},
            {"key": "#auth", "source": "profile", "name": "work_authorization"},
            {"key": "#why", "source": "profile", "name": "salary_history"},
            {"key": "#nope", "source": "profile", "name": "email"},
            {"key": "#years", "source": "bank", "name": "Years of Python?"}]})
        self.assertEqual(sorted(found), ["#auth", "#email", "#years"])
        self.assertIn("Profile fields answered for the job's country:\n- work_authorization", prompts[0])
        self.assertNotIn("work_authorization.US", prompts[0])
        self.assertNotIn("jordan.rivera", prompts[0])
        with self.assertLogs("assistant.core.llm", level="WARNING"):
            self.assertEqual(self.mapping(ModelUnavailable("down"))[0], {})

    def test_tiers_always_ask_consents_country_and_company_answers(self) -> None:
        mapping = {"#email": FieldMap(key="#email", source="profile", name="email"),
                   "#auth": FieldMap(key="#auth", source="profile", name="work_authorization"),
                   "#ssn": FieldMap(key="#ssn", source="profile", name="email"),
                   "#why": FieldMap(key="#why", source="draft", name=""),
                   "#terms": FieldMap(key="#terms", source="profile", name="consents.terms"),
                   "#years": FieldMap(key="#years", source="bank", name="Years of Python?")}
        (self.tmp / "bank.yaml").write_text("answers:\n  Years of Python?: \"4\"\nby_company:\n  Acme:\n"
                                            "    Years of Python?: \"5\"\n")
        fills = resolve(self.FIELDS, mapping=mapping, cache=LabelCache(self.tmp / "cache.json"), profile=self.PROFILE,
                        bank=AnswerBank(self.tmp / "bank.yaml"), company="Acme", country="CA",
                        draft=lambda _field: "A drafted answer.")
        self.assertEqual({fill.key: (fill.tier, fill.value) for fill in fills}, {
            "#email": ("data", "jordan.rivera@example.com"), "#auth": ("data", "No"), "#ssn": ("always_ask", None),
            "#why": ("generated", "A drafted answer."), "#terms": ("data", True), "#years": ("data", "5")})
        unconsented = resolve(self.FIELDS[4:5], mapping={}, cache=LabelCache(self.tmp / "cache.json"), profile={},
                              bank=AnswerBank(self.tmp / "none.yaml"), company="Acme", country="US",
                              draft=lambda f: None)
        self.assertEqual(unconsented[0].tier, "always_ask")

    def test_an_approved_mapping_in_the_label_cache_wins(self) -> None:
        cache = LabelCache(self.tmp / "cache.json")
        cache.put(self.FIELDS[0], "profile", "email")
        fills = resolve(self.FIELDS[:1], mapping={}, cache=cache, profile=self.PROFILE,
                        bank=AnswerBank(self.tmp / "none.yaml"), company="Acme", country="US", draft=lambda f: None)
        self.assertEqual((fills[0].tier, fills[0].source), ("data", "profile:email"))


class ReviewTests(TempDirTestCase):
    def test_only_corrections_break_the_trust_streak(self) -> None:
        history = History(self.tmp / "agent.db")
        queue = ReviewQueue(self.tmp / "queue", history=history)
        for key, change in (("acme:one", {"#consent": True}), ("acme:two", {"#email": "other@example.com"})):
            history.record(company="Acme", title=key.split(":")[1], status="queued")
            queue.save(QueueItem(key=key, job={"key": key}, adapter="greenhouse", reasons=[], notes=[], resume_pdf="",
                                 resume_ok=True, fills=[
                                     {"key": "#email", "label": "Email", "value": "a@example.com", "tier": "data"},
                                     {"key": "#consent", "label": "Consent", "value": None, "tier": "always_ask"}]))
            queue.approve(key, change)
            if key == "acme:one":
                self.assertEqual(history.clean_streak("greenhouse"), 1)
        self.assertEqual(history.clean_streak("greenhouse"), 0)
        self.assertEqual([item.status for item in queue.items()], ["approved", "approved"])
        queue.skip("acme:one")
        self.assertEqual(history.get("acme:one").status, "skipped")


class UnreachableTests(TempDirTestCase):
    def test_an_unreachable_tailoring_model_means_the_owners_resume(self) -> None:
        class Down:
            sees_schema = True

            def complete(self, ref: ModelRef, request: Request) -> Completion:
                raise ModelUnavailable("connection refused")

        with self.assertLogs("assistant.core.llm", level="WARNING"):
            made = tailor(LLM({"local": Down()}), tailor_models="local/a", verify_models="local/b", prompt=PROMPT,
                          base_tex=RESUME, contact=WHO, posting="Python.")
        self.assertTrue(made.reverted)
        self.assertIn("couldn't be reached", made.problems[0])
