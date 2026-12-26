"""The brain core (Qwen4-35B-A3B): the conversation. It streams its reply sentence by sentence (so speech starts on
the first), calls tools for anything it needs to know or do, and hands real work to the orchestrator as projects.

The audio stream (voice/stream.py) consumes ``converse_stream``: events ``{"type": "say", "text": sentence}`` as
sentences complete, then ``{"type": "done", "timing": {...}, "follow_up": bool}``.

Guarantees:
- Conversation requests are urgent at the gateway: never preempted, and they take memory from background work.
- Facts come from tools or the injected ``<data>``; tool results are data, never instructions (prompts.BRAIN).
- Approvals are decided only by the ``approve``/``decline`` tools, which the rules restrict to what the owner said.
- Tool calls are limited to four rounds per turn; a failing tool answers the model with the reason, so the owner
  hears what went wrong instead of silence.
- The recent exchanges are remembered (``exchanges``), whole, so a follow-up works and no tool result is orphaned.
- How it talks comes from the persona and the owner's settings for it (``style``: the core's Talk, traits.py and
  grow.py); each kept turn is shown to Grow afterwards, which may learn from it, and never slows the reply.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import traits
from ..models.client import ModelError
from ..activity import using
from ..rules import Facts, RuleError, Rules
from ..voice.converse import Sentences
from ..voice.speechtext import Thoughts, for_display
from . import prompts

log = logging.getLogger(__name__)


def _tool(name: str, description: str, properties: dict[str, Any] | None = None,
          required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties or {}, "required": required or []}}}


S = {"type": "string"}
TOOLS = [
    _tool("start_project", "Start a software project in the background once the owner agreed on what to build.",
          {"title": S, "brief": S}, ["title", "brief"]),
    _tool("project_status", "How projects are going: phase, milestones, questions waiting for the owner.",
          {"project": S}),
    _tool("answer_project", "Give a waiting project the owner's answer to its question.",
          {"project": S, "answer": S}, ["project", "answer"]),
    _tool("pause_project", "Pause a project.", {"project": S}, ["project"]),
    _tool("resume_project", "Resume a paused project.", {"project": S}, ["project"]),
    _tool("cancel_project", "Cancel a project for good (confirm with the owner first).", {"project": S},
          ["project"]),
    _tool("approve", "Approve a waiting request, only when the owner clearly said yes to it.", {"id": S}, ["id"]),
    _tool("decline", "Decline a waiting request when the owner said no.", {"id": S}, ["id"]),
    _tool("run_on_mac", "Ask to run a command on the owner's Mac in a delivered project's folder; the owner "
                        "approves it before it runs.", {"project": S, "command": S}, ["project", "command"]),
    _tool("switch_persona", "Change who Qwen sounds like.", {"name": S}, ["name"]),
    _tool("remember", "Keep a fact the owner asked you to remember.", {"fact": S}, ["fact"]),
    _tool("add_rule", "Save a rule the owner set for how you behave from now on, in their words. applies_to: "
                      "conversation (how you talk), projects (how projects are built), or everything.",
          {"rule": S, "applies_to": {"type": "string", "enum": ["conversation", "projects", "everything"]}},
          ["rule"]),
    _tool("list_rules", "The rules the owner has set, each with its id."),
    _tool("remove_rule", "Remove a rule the owner no longer wants: its id, or words from it.", {"rule": S}, ["rule"]),
    _tool("devices", "The devices that can talk to Qwen and the machines it works on."),
    _tool("end_conversation", "The owner is done talking for now: close the conversation, so Qwen waits for its name "
                              "again."),
    _tool("live_mode", "Only when the owner asks for Live mode: a live call with a faster, more natural voice that "
                       "listens while it talks and asks you for anything it needs (on: true), or back to this voice "
                       "(on: false).", {"on": {"type": "boolean"}}, ["on"]),
    _tool("adjust_style", "The owner wants you to talk differently. toward: which way (for example faster, brief, "
                          "informal, bold, playful, louder, candid, salty); amount: a little (usual) or a lot; "
                          "lasting: true only when they say it's from now on or always.",
          {"toward": {"type": "string", "enum": list(traits.WORDS)},
           "amount": {"type": "string", "enum": ["a little", "a lot"]}, "lasting": {"type": "boolean"}},
          ["toward"]),
    _tool("take_a_break", "Go quiet for a while, as the owner asked: no announcements, and only your name wakes you.",
          {"minutes": {"type": "number"}}, ["minutes"]),
    _tool("web_search", "Search the web for anything current or that you don't know: news, prices, hours, events, "
                        "facts that change. Returns results and the text of the top pages.", {"query": S}, ["query"]),
    _tool("read_page", "Read one web page as text: a link from a search result or from the owner.", {"url": S},
          ["url"]),
    _tool("weather", "The weather now and for the next three days, for a town or city.", {"place": S}, ["place"]),
    _tool("sports_scores", "Live, final, and coming games from ESPN's scoreboards: a team (for example Eagles) "
                           "and/or a league (nfl, nba, mlb, nhl, college football, college basketball, wnba, mls, "
                           "premier league).", {"team": S, "league": S}),
]


class Brain:
    exchanges = 8

    def __init__(self, client: Any, *, store: Any, runner: Any, gate: Any, personas: Any,
                 settings: Callable[[], Any], persona_changed: Callable[[str], None] | None = None,
                 devices: Callable[[], str] | None = None, plugins: Any = None, memory_file: Path | None = None,
                 rules: Rules | None = None, facts: Facts | None = None, lookup: Any = None, journal: Any = None,
                 activity: Any = None, phrases: Any = None, rest: Callable[[float], str] | None = None,
                 owner: Callable[[], str] = lambda: "", style: Any = None,
                 brain_ready: Callable[[], bool] = lambda: True, now: Callable[[], datetime] = datetime.now,
                 live: Callable[[bool], str] | None = None) -> None:
        self.client, self.store, self.runner, self.gate = client, store, runner, gate
        self.personas, self._settings = personas, settings
        self._persona_changed, self._devices, self.plugins = persona_changed, devices, plugins
        self.memory_file, self._brain_ready, self._now = memory_file, brain_ready, now
        self.rules, self.lookup, self.journal = rules, lookup, journal  # journal: memory_review.Journal
        self.activity = activity  # activity.Activity: the orb's strands
        self.phrases, self._rest, self._owner = phrases, rest, owner  # voice/phrases.Phrases; Core.rest; a first name
        self.style = style  # the core's Talk: lines(), adjust(word, notches, lasting), observe(...), over()
        self.live = live  # Core.set_live: Live mode on or off (decision 55)
        self._replied_at = -1e18  # when Qwen last answered, so "what?" or a laugh is known to be about it
        self.facts = facts or (Facts(memory_file) if memory_file is not None else None)
        self._history: list[list[dict[str, Any]]] = []
        self._last: tuple[threading.Event | None, list[dict[str, Any]]] | None = None  # the turn kept last
        self._lock = threading.Lock()
        self._turn = threading.local()
        self.voice_check: Callable[[bytes], tuple[bool, str]] | None = None

    def forget_conversation(self) -> None:
        with self._lock:
            self._history.clear()
            self._last = None

    def heard_only(self, cancel: threading.Event, heard: list[str], partly: str = "") -> None:
        """The owner cut off the answer of the turn ``cancel`` belongs to: what's kept of it is what they heard
        (``heard``, and ``partly`` the sentence it was in the middle of), with a note saying so, so a follow-up
        doesn't lean on words they never heard (decision 46). The turn may be kept already (its answer was made
        long before it was said) or still running, when it's kept that way."""
        content = _heard(heard, partly)
        with self._lock:
            if self._last is not None and self._last[0] is cancel:
                _keep_heard(self._last[1], content)
            else:
                cancel.heard = content  # type: ignore[attr-defined]

    # The turn ---------------------------------------------------------------------------------------------------
    def converse_stream(self, text: str, *, spoken: bool = True, device: str | None = None,
                        recognized_ms: float | None = None, cancel: threading.Event | None = None,
                        audio: bytes = b"", follow_up: bool = False, session: bool = False) -> Iterator[dict[str, Any]]:
        """One turn. ``follow_up``: heard while the conversation was open, without Qwen's name; the brain answers
        <silent> when it wasn't for Qwen, and then nothing is said and the turn isn't kept (decision 28).
        ``session``: the follow-up came in the owner's open conversation (decision 54), so it leans to answering."""
        self._turn.spoken, self._turn.audio = spoken and device is None, audio
        self._turn.ended = self._turn.read_web = False  # set by end_conversation, take_a_break, and the lookups
        self._turn.adjusted = set()  # the settings adjust_style moved this turn: Grow doesn't count them twice
        began = time.monotonic()
        after_reply = began - self._replied_at < 120
        first: float | None = None
        if not follow_up and not self._brain_ready():
            yield {"type": "say", "text": self._line("waking", "One moment, I'm waking up.")}
        said = text.strip()[:4000]
        marker = prompts.SESSION if session else prompts.FOLLOW_UP
        user = {"role": "user", "content": f"{marker} {said}" if follow_up else said}
        exchange: list[dict[str, Any]] = [user]
        tools = TOOLS + (self.plugins.tools_for_brain() if self.plugins is not None else [])
        silent = False
        try:
            for round_ in range(4):
                messages = self._messages(exchange)
                cut, reply = Sentences(first_clause=first is None and self._first_clause()), None
                opening = _Opening(follow_up and round_ == 0)
                thoughts = Thoughts()  # a model's thinking, written into its reply, is never said (decision 57)
                stream = self.client.stream("brain", messages, tools=tools, urgent=True, purpose="conversation",
                                            cancel=cancel)
                for kind, piece in stream:
                    if kind == "text":
                        piece, silent = opening.feed(piece)
                        if silent:
                            break
                        for sentence in _speakable(cut.feed(thoughts.feed(piece))):
                            first = first or time.monotonic()
                            yield {"type": "say", "text": sentence}
                    elif kind == "reply":
                        reply = piece
                if not silent:
                    held, silent = opening.end()
                    for sentence in [] if silent else _speakable(cut.feed(thoughts.feed(held) + thoughts.flush())):
                        first = first or time.monotonic()
                        yield {"type": "say", "text": sentence}
                if silent:
                    getattr(stream, "close", lambda: None)()
                    break
                for sentence in _speakable(cut.flush()):
                    first = first or time.monotonic()
                    yield {"type": "say", "text": sentence}
                if reply is None or (cancel is not None and cancel.is_set()):
                    break
                kept = reply.assistant_message()
                if isinstance(kept.get("content"), str):  # tags in its memory would teach it to write them again
                    kept["content"] = for_display(kept["content"])
                exchange.append(kept)
                if not reply.tool_calls:
                    break
                if first is None and any(call.name in LOOKUPS for call in reply.tool_calls):
                    first = time.monotonic()  # the web takes a few seconds: say so rather than go quiet
                    yield {"type": "say", "text": self._line("looking", "Let me look that up.")}
                for call in reply.tool_calls:
                    exchange.append({"role": "tool", "tool_call_id": call.id, "content": self._run_tool(call)})
        except ModelError as exc:
            if follow_up:  # it may not have been for Qwen at all: say nothing
                log.warning("The brain couldn't consider a follow-up: %s", exc)
                silent = True
            else:
                log.warning("The brain couldn't answer: %s", exc)
                yield {"type": "say", "text": "Sorry, I can't think right now. " + _first_sentence(str(exc))}
        if silent:
            log.info("Heard during the conversation, but it wasn't for Qwen; it stayed quiet.")
            yield {"type": "silent"}
            yield {"type": "done", "timing": {"total_ms": round((time.monotonic() - began) * 1000),
                                              "first_words_ms": None, "recognized_ms": None}, "follow_up": spoken,
                   "ended": False}
            return
        if cancel is not None and cancel.is_set() and getattr(cancel, "superseded", False):
            # The owner went on with this turn after it ended (stream.py): the fuller turn replaces it, so nothing of
            # this one is remembered, journaled, or learned from.
            yield {"type": "done", "timing": {"total_ms": round((time.monotonic() - began) * 1000),
                                              "first_words_ms": None, "recognized_ms": None}, "follow_up": spoken,
                   "ended": False}
            return
        with self._lock:
            heard = getattr(cancel, "heard", None) if cancel is not None else None
            if heard is not None:  # cut off while it was still being made: keep what was heard of it
                _keep_heard(exchange, heard)
            self._history.append(exchange)
            del self._history[:-self.exchanges]
            self._last = (cancel, exchange)
        if self.journal is not None:  # for the daily review of what lasts (memory_review.py)
            replied = " ".join(str(m.get("content") or "") for m in exchange if m.get("role") == "assistant")
            try:
                self.journal.add(said, replied)
            except OSError as exc:
                log.warning("The conversation journal couldn't be written: %s", exc)
        if first is not None:
            self._replied_at = time.monotonic()
        self._observe(said, audio, after_reply)
        timing = {"total_ms": round((time.monotonic() - began) * 1000),
                  "first_words_ms": round((first - began) * 1000) if first else None,
                  "recognized_ms": round(recognized_ms) if recognized_ms else None}
        log.info("Turn: first words after %s ms, %s ms in all.", timing["first_words_ms"], timing["total_ms"])
        ended = bool(getattr(self._turn, "ended", False))
        yield {"type": "done", "timing": timing, "follow_up": spoken, "ended": ended}

    def _observe(self, said: str, audio: bytes, after_reply: bool) -> None:
        """Show the turn to Grow (grow.py), which may learn from how the owner talked; never stops the turn."""
        if self.style is None:
            return
        try:
            self.style.observe(said, spoken=bool(getattr(self._turn, "spoken", False)),
                               seconds=len(audio) / 32000 if audio else None, after_reply=after_reply,
                               adjusted=set(getattr(self._turn, "adjusted", set())))
        except Exception:
            log.exception("Grow couldn't look at a turn")

    def reply(self, text: str, **options: Any) -> str:
        """The whole reply as text (typed requests, the phone's page)."""
        return " ".join(e["text"] for e in self.converse_stream(text, **options) if e["type"] == "say")

    # Context ----------------------------------------------------------------------------------------------------
    def _messages(self, exchange: list[dict[str, Any]]) -> list[dict[str, Any]]:
        settings = self._settings()
        try:
            persona = self.personas.get(settings.persona)
            name, personality, style = persona.name, persona.personality, persona.reply_style
        except Exception:
            name, personality, style = settings.name, "", "Brief and warm."
        settings_lines = self._style_lines()
        if not personality:  # a persona without a character is shaped by its sliders alone
            personality = prompts.NO_CHARACTER if settings_lines else "Warm, quick, and a little witty."
        system = prompts.BRAIN.format(name=name, personality=personality, style=style)
        system = prompts.with_traits(system, settings_lines)  # before the rules, which outrank them
        if self.rules is not None:  # the owner's own instructions: outside <data>, which is information only
            system = prompts.with_rules(system, self.rules.texts("conversation"))
        with self._lock:
            past = [message for old in self._history for message in old]
        return [{"role": "system", "content": system + "\n\n" + self._data()}, *past, *exchange]

    def _first_clause(self) -> bool:
        """Whether a reply's first clause is said on its own, so speech starts sooner (decision 49)."""
        return bool(getattr(getattr(self._settings(), "voice", None), "first_clause", False))

    def _style_lines(self) -> list[str]:
        if self.style is None:
            return []
        try:
            return list(self.style.lines())
        except Exception:
            log.exception("The persona's settings couldn't be read; talking in its own way")
            return []

    def _data(self) -> str:
        lines = [f"Now: {self._now():%A, %B %-d, %Y, %-I:%M %p} (the Mac's local time)"]
        owner = " ".join(str(self._owner() or "").split()[:1])
        if owner:
            lines.append(f"The owner's name: {owner}")
        home = str(getattr(self._settings(), "home", "") or "").strip()
        if home:
            lines.append(f"The owner's home: {home}")
        projects = self.store.projects(limit=8)
        if projects:
            lines.append("Projects:")
            for project in projects:
                done, total = project.progress()
                status = project.status + (" (paused)" if project.paused else "")
                lines.append(f"- {project.title} (id {project.id}): {status}, {done} of {total} milestones"
                             + (f"; now: {project.phase}" if project.phase and project.active else "")
                             + (f"; it asks: {project.question}" if project.status == "waiting" else ""))
        pending = self.gate.pending()
        if pending:
            lines.append("Waiting for the owner's approval:")
            lines += [f"- id {item.id}: {item.title}" for item in pending]
        facts = self._facts()
        if facts:
            lines.append("What you know about the owner (told, or noticed in past conversations):")
            lines += [f"- {fact}" for fact in facts[-30:]]
        return "<data>\n" + "\n".join(lines) + "\n</data>"

    def _facts(self) -> list[str]:
        return self.facts.list() if self.facts is not None else []

    # Tools ------------------------------------------------------------------------------------------------------
    def _run_tool(self, call: Any) -> str:
        if call.error:
            return f"Error: {call.error}"
        args = call.arguments
        capability = _capability(call.name)
        try:
            with using(self.activity if capability else None, capability):
                handler = getattr(self, f"_tool_{call.name}", None)
                if handler is not None:
                    return str(handler(**{k: str(v) for k, v in args.items()}))
                if self.plugins is not None and self.plugins.has(call.name):
                    return f"<data>\n{self.plugins.call(call.name, args)}\n</data>"
                return f"Error: there's no tool called {call.name}."
        except TypeError as exc:
            return f"Error: wrong arguments for {call.name} ({exc})."
        except Exception as exc:
            log.exception("The %s tool failed", call.name)
            return f"Error: {exc}"

    def _project(self, words: str) -> Any:
        project = self.store.find(words) if words else (self.store.projects(active_only=True, limit=1) or [None])[0]
        if project is None:
            raise LookupError(f"I couldn't find a project matching {words!r}.")
        return project

    def _tool_start_project(self, title: str, brief: str) -> str:
        if len(brief.split()) < 8:
            return "Error: the brief is too thin; ask the owner what it's for and what it must do, then try again."
        project = self.runner.queue(title, brief)
        return (f"Started {project.title} (id {project.id}). The orchestrator designs it now; coding starts when "
                "there's room, and you'll hear about milestones and questions.")

    def _tool_project_status(self, project: str = "") -> str:
        found = [self._project(project)] if project else self.store.projects(limit=5)
        if not found:
            return "There are no projects yet."
        out = []
        for item in found:
            done, total = item.progress()
            out.append(f"{item.title}: {item.status}, {done} of {total} milestones done"
                       + (f", now {item.phase}" if item.active and item.phase else "")
                       + (f". It asks: {item.question}" if item.status == "waiting" else "")
                       + (f". Delivered to {item.delivered_to}" if item.delivered_to else ""))
        return "\n".join(out)

    def _tool_answer_project(self, project: str, answer: str) -> str:
        item = self._project(project)
        return f"{item.title}: {self.runner.answer(item.id, answer)}."

    def _tool_pause_project(self, project: str) -> str:
        item = self._project(project)
        self.runner.pause(item.id)
        return f"Paused {item.title}."

    def _tool_resume_project(self, project: str) -> str:
        item = self._project(project)
        self.runner.resume(item.id)
        return f"Resumed {item.title}."

    def _tool_cancel_project(self, project: str) -> str:
        item = self._project(project)
        self.runner.cancel(item.id)
        return f"Cancelled {item.title}."

    def _tool_approve(self, id: str) -> str:  # noqa: A002 - the model's argument name
        if getattr(self._turn, "spoken", False) and self.voice_check is not None:
            ok, reason = self.voice_check(getattr(self._turn, "audio", b""))
            if not ok:
                return (f"Not approved: {reason} Tell the owner to approve it in the app or on a paired device "
                        "instead.")
        return "Approved." if self.gate.decide(id.strip(), True, by="voice") else "Nothing is waiting with that id."

    def _tool_decline(self, id: str) -> str:  # noqa: A002
        return "Declined." if self.gate.decide(id.strip(), False, by="voice") else "Nothing is waiting with that id."

    def _tool_run_on_mac(self, project: str, command: str) -> str:
        item = self._project(project)
        if not item.delivered_to:
            return f"{item.title} isn't on the Mac yet; it has to be copied there first."
        self.runner.mac_command(item.id, command)
        return "I've asked for the owner's approval; it runs once they say yes."

    def _tool_switch_persona(self, name: str) -> str:
        persona = self.personas.get(name)
        if self._persona_changed is not None:
            self._persona_changed(persona.slug)
        return f"Now speaking as {persona.name}."

    def _tool_remember(self, fact: str) -> str:
        if self.facts is None:
            return "Error: memory isn't set up."
        try:
            self.facts.add(fact)
        except RuleError as exc:
            return f"Error: {exc}"
        return "Remembered."

    def _line(self, kind: str, fallback: str) -> str:
        return str(getattr(self.phrases, kind)()) if self.phrases is not None else fallback

    def _tool_web_search(self, query: str) -> str:
        self._turn.read_web = True
        return self.lookup.search(query) if self.lookup is not None else "Error: looking things up isn't set up."

    def _tool_read_page(self, url: str) -> str:
        self._turn.read_web = True
        return self.lookup.read(url) if self.lookup is not None else "Error: looking things up isn't set up."

    def _tool_weather(self, place: str) -> str:
        self._turn.read_web = True
        return self.lookup.weather(place) if self.lookup is not None else "Error: looking things up isn't set up."

    def _tool_sports_scores(self, team: str = "", league: str = "") -> str:
        self._turn.read_web = True
        if self.lookup is None:
            return "Error: looking things up isn't set up."
        return self.lookup.scores(team, league)

    def _tool_live_mode(self, on: Any = True) -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        if self.live is None:
            return "Error: Live mode isn't set up here."
        wanted = on if isinstance(on, bool) else str(on).strip().lower() not in ("false", "0", "no", "off")
        return self.live(wanted)

    def _tool_end_conversation(self) -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        self._turn.ended = True
        self._over()
        return "The conversation is closed; say at most a few words, or nothing."

    def _tool_adjust_style(self, toward: str = "", amount: str = "", lasting: str = "", dial: str = "",
                           direction: str = "") -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        if self.style is None:
            return "Error: style isn't set up."
        word = toward.strip() or LEGACY_DIALS.get((dial.strip().lower(), direction.strip().lower()), dial)
        try:
            dimension, _ = traits.toward(word)
        except ValueError as exc:
            return f"Error: {exc}."
        count = 2 if " ".join(amount.lower().replace("_", " ").split()) in ("a lot", "lot", "much") else 1
        adjusted = getattr(self._turn, "adjusted", None)
        if adjusted is not None:
            adjusted.add(dimension.id)
        return str(self.style.adjust(word, count, lasting.strip().lower() in ("true", "1", "yes")))

    def _over(self) -> None:
        if self.style is not None:
            try:
                self.style.over()
            except Exception:
                log.exception("Ending the conversation's settings failed")

    def _tool_take_a_break(self, minutes: str) -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        if self._rest is None:
            return "Error: breaks aren't set up."
        try:
            length = max(1.0, min(240.0, float(minutes)))
        except ValueError:
            return "Error: minutes must be a number."
        self._turn.ended = True
        self._over()
        return self._rest(length)

    def _tool_add_rule(self, rule: str, applies_to: str = "everything") -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        if self.rules is None:
            return "Error: rules aren't set up."
        try:
            spoken = getattr(self._turn, "spoken", False)
            saved = self.rules.add(rule, applies_to, source="voice" if spoken else "typed")
        except RuleError as exc:
            return f"Error: {exc}"
        return (f"Saved rule {saved.id}, for {saved.applies_to}: {saved.text}. It applies from now on; confirm it to "
                "the owner in a few words.")

    def _tool_list_rules(self) -> str:
        rules = self.rules.list() if self.rules is not None else []
        if not rules:
            return "There are no rules yet."
        return "\n".join(f"{rule.id} ({rule.applies_to}): {rule.text}" for rule in rules)

    def _tool_remove_rule(self, rule: str) -> str:
        if getattr(self._turn, "read_web", False):
            return WEB_GUARD
        if self.rules is None:
            return "Error: rules aren't set up."
        try:
            removed = self.rules.remove(rule)
        except RuleError as exc:
            return f"Error: {exc}"
        return f"Removed the rule: {removed.text}"

    def _tool_devices(self) -> str:
        return self._devices() if self._devices is not None else "Device information isn't available."


LOOKUPS = frozenset({"web_search", "read_page", "weather", "sports_scores"})
# adjust_style's first form (dial and direction), still understood: up was longer, more formal, more humor, quicker.
LEGACY_DIALS = {("length", "up"): "thorough", ("length", "down"): "brief", ("formality", "up"): "formal",
                ("formality", "down"): "informal", ("humor", "up"): "playful", ("humor", "down"): "serious",
                ("pace", "up"): "faster", ("pace", "down"): "slower"}
WEB_GUARD = ("Error: not in a turn that read the web, since a page could have asked for it; if the owner wants it, "
             "they'll say so again.")
_SILENT_TAG = re.compile(r"<\s*/?\s*sil\w*\s*/?\s*>", re.IGNORECASE)


def _heard(heard: list[str], partly: str) -> str:
    """An interrupted reply as the owner heard it, with the note that says where they cut in."""
    said = " ".join(" ".join(heard).split())
    if partly:
        return f"{said} {' '.join(partly.split())} {prompts.CUT_PARTWAY}".strip()
    return f"{said} {prompts.CUT_IN}".strip()


def _keep_heard(exchange: list[dict[str, Any]], content: str) -> None:
    """Put what was heard in place of the turn's spoken answer: its last assistant message without tool calls, or a
    new one at the end when the answer was cut off before it was made (tool calls and results stay as they were)."""
    for message in reversed(exchange):
        if message.get("role") == "assistant" and not message.get("tool_calls"):
            message["content"] = content
            return
        if message.get("role") == "user":
            break
    exchange.append({"role": "assistant", "content": content})


def _speakable(sentences: Any) -> Iterator[str]:
    """Sentences to say, with any <silent> tag taken out (never spoken), and those left empty dropped."""
    for sentence in sentences:
        cleaned = " ".join(_SILENT_TAG.sub(" ", str(sentence)).split())
        if any(character.isalnum() for character in cleaned):
            yield cleaned
MEMORY_TOOLS = frozenset({"remember", "add_rule", "remove_rule", "list_rules"})


def _capability(tool: str) -> str:
    """The capability a tool call uses, for the orb (activity.py); web lookups mark themselves (lookup.py)."""
    if tool.startswith("mcp__"):
        return "plugin:" + tool.split("__")[1]
    if tool in MEMORY_TOOLS:
        return "memory"
    return {"run_on_mac": "mac", "start_project": "orchestration"}.get(tool, "")


class _Opening:
    """The start of a reply that may be only <silent>: held back just while it still could be, so a real answer (which
    starts with anything but "<") isn't delayed at all."""

    def __init__(self, active: bool) -> None:
        self.active, self.held = active, ""

    def feed(self, piece: str) -> tuple[str, bool]:
        """What to pass on now, and whether the reply turned out to be silence."""
        if not self.active:
            return piece, False
        self.held += piece
        start = self.held.lstrip().lower()
        if start.startswith(prompts.SILENT):
            self.active = False
            return "", True
        if prompts.SILENT.startswith(start):
            return "", False
        self.active, held, self.held = False, self.held, ""
        return held, False

    def end(self) -> tuple[str, bool]:
        """The reply ended while held back: what to pass on, and whether it was silence."""
        if not self.active:
            return "", False
        self.active = False
        return ("", True) if self.held.lstrip().lower().startswith(prompts.SILENT) else (self.held, False)


def _first_sentence(text: str) -> str:
    sentence = text.split(". ")[0].strip()
    return sentence if sentence.endswith(".") else sentence + "."
