"""Decision-model mapping and claim checks (spec §6.5).

- Mapping: each field becomes a pick-one question over a shortlist of about 40 options (the saved-answer names
  closest to its label by wording, plus "ask" and "skip"). The winning probability is the mapping's confidence;
  below ``MINIMUM``, or "ask" or "skip", the field is left for the owner.
- Claim checks: each rewritten line is a yes-or-no question, and passes only at 0.80 or higher.

Decision models see what the mapping model sees: field labels, options, and the *names* of saved answers, never a
value (NFR-1.1).
"""

from __future__ import annotations

from collections.abc import Sequence

from ...core.decisions import DecisionError, Decisions, choice_of, noul
from ...core.memory import tokens
from ...core.modelref import ModelRef
from .forms import Field, FieldMap

ASK, SKIP = "ask", "skip"
SHORTLIST = 38
MINIMUM = 0.5
PASS = 0.80
_HINTS = {"email": {"email"}, "tel": {"phone", "mobile"}, "url": {"linkedin", "github", "website", "url"}}


def shortlist(field: Field, profile_names: Sequence[str], bank_questions: Sequence[str]) -> dict[str, str]:
    """The closest saved-answer names to the field, as option keys with descriptions, plus ask and skip."""
    wanted = set(tokens(field.label)) | _HINTS.get(field.kind, set())
    scored = [(len(wanted & set(tokens(name.replace("_", " ").replace(".", " ")))), f"profile:{name}",
               name.replace("_", " ").replace(".", " ")) for name in profile_names]
    scored += [(len(wanted & set(tokens(question))), f"bank:{question}", question) for question in bank_questions]
    scored.sort(key=lambda item: (-item[0], item[1]))
    options = {key: description for _score, key, description in scored[:SHORTLIST]}
    options[ASK] = "none of these; ask the candidate"
    options[SKIP] = "the field is optional and can be left empty"
    return options


def map_fields(decisions: Decisions, ref: ModelRef, fields: Sequence[Field], *, profile_names: Sequence[str],
               bank_questions: Sequence[str]) -> dict[str, FieldMap]:
    questions = {}
    for index, field in enumerate(fields):
        choices = f"; its options are {', '.join(field.options[:12])}" if field.options else ""
        questions[f"field_{index}"] = {
            "type": "choice", "criteria": shortlist(field, profile_names, bank_questions),
            "instructions": f"Which saved answer fills the form field \"{field.label}\" ({field.kind}){choices}?"}
    answers = decisions.ask("A job application form's fields, and the names of the candidate's saved answers.",
                            questions, model=ref.model or "default", step="map_fields")
    mapped = {}
    for index, field in enumerate(fields):
        picked = choice_of(answers[f"field_{index}"])
        source, _, name = picked.choice.partition(":")
        if picked.confidence < MINIMUM or source not in ("profile", "bank") or not name:
            mapped[field.key] = FieldMap(key=field.key, source="unknown", name="")
        else:
            mapped[field.key] = FieldMap(key=field.key, source=source, name=name)  # type: ignore[arg-type]
    return mapped


def check_claims(decisions: Decisions, ref: ModelRef, *, base: str, lines: Sequence[str]) -> list[str]:
    questions = {f"line_{n}": {"type": "noul", "instructions": "Is every fact in this line stated in the original "
                               f"resume? Rewording is fine; a new fact is not. The line: {line}"}
                 for n, line in enumerate(lines, start=1)}
    answers = decisions.ask(f"The original resume:\n{base}", questions, model=ref.model or "default", step="verify")
    problems = []
    for n, line in enumerate(lines, start=1):
        chance = noul(answers[f"line_{n}"])
        if chance < PASS:
            problems.append(f"Line {n} isn't supported by the original resume (the check gave it {chance:.2f}): "
                            f"{line[:160]}")
    return problems


def leading(models: Sequence[str]) -> tuple[list[ModelRef], list[str]]:
    """The decision models at the front of a list, and the rest (spec §6.4)."""
    refs = [ModelRef.parse(name) for name in models]
    count = next((index for index, ref in enumerate(refs) if not ref.is_decision_model), len(refs))
    return refs[:count], list(models[count:])


__all__ = ["DecisionError", "check_claims", "leading", "map_fields", "shortlist"]
