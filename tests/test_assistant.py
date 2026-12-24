"""The assistant's routing, brain, and core actions (FR-B1 to FR-B6, FR-C1, FR-C2; spec §7.4)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from assistant.core.llm import Completion, ModelUnavailable, PlanLimitReached, Request
from assistant.core.modelref import ModelRef
from assistant.core.notify import Notifier
from assistant.core.plugin import Action, Confirm, Dialog, Metric, Plugin, Reply, Task
from assistant.core.services import Services, start
from assistant.voice.assistant import ASK, BRAIN_RULES, DIDNT_UNDERSTAND, PERSONA, Assistant
from tests.helpers import TempDirTestCase, make_home

SETTINGS = """\
# test settings
plugins: [notes]
brain:
  model: local/qwen4
notify:
  desktop: false
telemetry:
  enabled: false
"""


@dataclass
class FakeBrain:
    """The local model, answering with scripted intents (or errors) and recording what it was shown."""

    answers: list[Any] = field(default_factory=list)
    requests: list[Request] = field(default_factory=list)
    sees_schema: bool = True

    def complete(self, ref: ModelRef, request: Request) -> Completion:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else {"action": "unclear", "slots": [], "say": "Say again?"}
        if isinstance(answer, Exception):
            raise answer
        return Completion(json.dumps(answer))


class Quiz(Dialog):
    def __init__(self) -> None:
        self.asked = 0

    def start(self) -> Reply:
        self.asked = 1
        return Reply("First question?")

    def handle(self, text: str) -> Reply:
        self.asked += 1
        return Reply("Second question?") if self.asked == 2 else Reply("All done.")

    @property
    def done(self) -> bool:
        return self.asked > 2


class NotesPlugin(Plugin):
    name = "notes"
    title = "Notes"
    written: ClassVar[list[str]] = []

    def actions(self) -> list[Action]:
        return [
            Action("add_note", "Write a note", slots=("text",), run=self.add, quick=(r"note (?P<text>.+)",)),
            Action("clear", "Clear all notes",
                   run=lambda _s: Confirm("Clear all notes", run=lambda: Reply("Cleared."))),
            Action("quiz", "Start a quiz", run=lambda _s: Quiz(), quick=(r"quiz me",)),
            Action("sync", "Sync notes in the background", run=lambda _s: Task("syncing notes", lambda: "Synced.",
                                                                                 "I'll sync your notes.")),
            Action("helpful", "Also matches help", run=lambda _s: Reply("plugin help"), quick=(r"help",)),
        ]

    def add(self, slots: Mapping[str, str]) -> Reply:
        self.written.append(slots.get("text", ""))
        return Reply("Noted.")

    def state(self) -> str:
        return f"{len(self.written)} notes written"

    def metrics(self) -> list[Metric]:
        return [Metric("notes", "notes written", lambda _since: len(self.written))]


class RecordingNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__(desktop=False)
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, message: str, *, link: str = "", urgent: bool = False,
             actions: Sequence[tuple[str, str]] = (), kind: str = "", target: str = "") -> list[str]:
        self.sent.append((title, message))
        return []


class AssistantTestCase(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        NotesPlugin.written = []
        self.brain = FakeBrain()
        self.notifier = RecordingNotifier()
        self.home = make_home(self.tmp, SETTINGS)
        self.services: Services = start(self.home, backends={"local": self.brain}, builtin={"notes": NotesPlugin},
                                        notifier=self.notifier)
        self.assistant = Assistant(self.services)

    def say(self, text: str) -> list[Reply]:
        return self.assistant.handle(text)

    def first(self, text: str) -> Reply:
        return self.say(text)[0]


class RoutingTests(AssistantTestCase):
    def test_instant_commands_never_call_the_model(self) -> None:
        self.assertEqual(self.first("Remember that I like tea.").say, "Okay, I'll remember that.")
        self.assertEqual(self.first("note buy milk").say, "Noted.")
        self.assertEqual(self.first("What do you remember?").show, "- I like tea")
        self.assertEqual(self.brain.requests, [])

    def test_core_actions_come_before_capabilities(self) -> None:
        self.assertNotEqual(self.first("help").say, "plugin help")

    def test_changes_wait_for_a_spoken_yes(self) -> None:
        self.say("remember that I like tea")
        asked = self.first("forget tea")
        self.assertEqual(asked.say, f"Forget \"I like tea\". {ASK}")
        self.assertTrue(asked.follow_up)
        self.assertTrue(self.assistant.status()["confirming"])
        self.assertEqual(self.first("yes").say, "Okay, it's forgotten.")
        self.assertEqual(self.services.memory.all() if self.services.memory else None, [])

    def test_no_declines_and_anything_else_is_a_new_request(self) -> None:
        self.say("remember that I like tea")
        self.say("forget tea")
        self.assertEqual(self.first("no").say, "Okay, I won't.")
        self.say("forget tea")
        self.assertEqual(self.first("note pay rent").say, "Noted.")
        self.assertFalse(self.assistant.status()["confirming"])
        self.assertEqual(len(self.services.memory.all() if self.services.memory else []), 1)

    def test_dialogs_stay_local_and_keep_listening_until_done(self) -> None:
        start = self.first("quiz me")
        self.assertEqual((start.say, start.follow_up, self.assistant.status()["answering"]),
                         ("First question?", True, True))
        self.assertEqual((self.first("my secret answer").say, self.first("another").say),
                         ("Second question?", "All done."))
        self.assertFalse(self.assistant.status()["answering"])
        self.assertEqual(self.brain.requests, [])

    def test_confirmations_can_be_turned_off(self) -> None:
        self.services.settings.voice.confirm_actions = False
        self.brain.answers.append({"action": "notes.clear", "slots": [], "say": ""})
        self.assertEqual(self.first("wipe everything in notes").say, "Cleared.")


class BrainTests(AssistantTestCase):
    def test_the_brain_sees_the_actions_state_memories_and_turns_as_data(self) -> None:
        self.say("remember that I only want remote roles")
        self.say("remember that my favorite color is green")
        self.brain.answers.append({"action": "notes.add_note", "slots": [{"name": "text", "value": "remote roles"},
                                                                         {"name": "bogus", "value": "x"}], "say": ""})
        self.assertEqual(self.first("could you jot down that remote roles matter, code 482913").say, "Noted.")
        request = self.brain.requests[0]
        prompt = request.messages[0].content
        self.assertEqual(request.system, f"{BRAIN_RULES}\n{PERSONA}\nYou are Qwen, a personal assistant.")
        for piece in ("- notes.add_note: Write a note. Slots: text.", "- answer:", "<data>", "Notes: 0 notes written",
                      "- I only want remote roles", "Owner: remember that I only want remote roles", "</data>"):
            self.assertIn(piece, prompt)
        self.assertNotIn("- my favorite color is green", prompt)
        self.assertIn("Owner: remember that my favorite color is green", prompt)
        self.assertIn("[CODE]", prompt)
        self.assertNotIn("482913", prompt)
        self.assertEqual(NotesPlugin.written, ["remote roles"])

    def test_answers_questions_and_unchosen_actions(self) -> None:
        self.brain.answers += [{"action": "answer", "slots": [], "say": "It's Tuesday."},
                               {"action": "unclear", "slots": [], "say": "Which job?"},
                               {"action": "delete_everything", "slots": [], "say": ""}]
        self.assertEqual(self.first("what day is it").say, "It's Tuesday.")
        self.assertTrue(self.first("apply to that one").follow_up)
        self.assertEqual(self.first("do something strange").say, DIDNT_UNDERSTAND)

    def test_unreachable_models_mean_sorry(self) -> None:
        self.brain.answers.append(ModelUnavailable("down"))
        with self.assertLogs("assistant", level="WARNING"):
            self.assertEqual(self.first("what's the plan").say, DIDNT_UNDERSTAND)

    def test_out_of_credit_turns_the_brain_off_but_instant_commands_still_work(self) -> None:
        self.brain.answers.append(PlanLimitReached("credit_balance_exhausted"))
        with self.assertLogs("assistant", level="WARNING"):
            self.assertIn("out of credit", self.first("what's the plan").say)
        self.assertTrue(any("out of credit" in message for _title, message in self.notifier.sent))
        self.assertIn("only instant commands", self.first("another question").say)
        self.assertEqual(len(self.brain.requests), 1)
        self.assertEqual(self.first("note still works").say, "Noted.")

    def test_twelve_turns_are_kept_and_the_brain_sees_six(self) -> None:
        for index in range(12):
            self.say(f"note item {index}")
        self.say("something unusual")
        prompt = self.brain.requests[0].messages[0].content
        self.assertIn("Owner: note item 11", prompt)
        self.assertIn("Owner: note item 6", prompt)
        self.assertNotIn("Owner: note item 5", prompt)


class CoreActionTests(AssistantTestCase):
    def test_goals_are_set_listed_and_closed(self) -> None:
        added = self.first("Set a goal to write three notes by February")
        self.assertIn("write three notes by February", added.say)
        self.say("note one")
        self.assertIn("1 of 3", self.first("what are my goals").say)
        self.assertIn(ASK, self.first("close goal 1").say)
        self.assertEqual(self.first("yes").say, "Okay, that goal is done.")
        self.assertEqual(self.services.goals.list(), [])

    def test_a_goal_without_a_count_is_a_question(self) -> None:
        reply = self.first("set a goal to write notes")
        self.assertTrue(reply.follow_up)
        self.assertIn("How many", reply.say)

    def test_tasks_tracking_reports_and_learning(self) -> None:
        self.brain.answers.append({"action": "notes.sync", "slots": [], "say": ""})
        self.assertEqual(self.first("sync my notes in the background please").say, "I'll sync your notes.")
        self.services.tasks.wait(5)
        self.assertIn("Synced.", self.first("what are you working on").show)
        self.assertEqual(self.first("turn on performance tracking").say, "Performance tracking is on.")
        self.assertIn("  enabled: true\n", self.home.assistant_yaml.read_text())
        self.assertIn("# test settings", self.home.assistant_yaml.read_text())
        self.assertEqual(self.first("show my reports").say, "You don't have any reports yet.")
        self.assertIn("Learning is off", self.first("what have you learned").say)

    def test_the_brief_on_demand_is_not_marked_delivered(self) -> None:
        reply = self.first("good morning")
        self.assertTrue(reply.say.startswith("Good "))
        self.assertFalse(self.home.brief.exists())

    def test_help_lists_core_and_capability_actions(self) -> None:
        reply = self.first("what can you do")
        self.assertIn("**Notes**", reply.show)
        self.assertIn("- Write a note", reply.show)
        self.assertIn("Notes", reply.say)


class FailureTests(AssistantTestCase):
    def test_a_failing_action_is_reported_plainly(self) -> None:
        def broken(_slots: Mapping[str, str]) -> Reply:
            raise RuntimeError("https://example.com/x?token=abc123 failed")

        self.assistant._actions.insert(0, ("", None, Action("boom", "Explode", run=broken, quick=(r"explode",))))
        with self.assertLogs("assistant", level="ERROR"):
            reply = self.first("explode")
        self.assertEqual(reply.say, "Sorry, explode didn't work.")
        self.assertIn("token=REDACTED", reply.show)


class PersonaBrainTests(AssistantTestCase):
    """The persona shapes the brain (Q-PERS): its role and style follow the fixed rules, and never replace them."""

    def test_the_role_and_style_follow_the_rules(self) -> None:
        styled = Assistant(self.services, role="You are Jarvis, a British AI.", style="Speak like Jarvis.")
        styled.handle("what's the weather like on mars")
        self.assertEqual(self.brain.requests[-1].system,
                         f"{BRAIN_RULES}\n{PERSONA}\nYou are Jarvis, a British AI.\nSpeak like Jarvis.")

    def test_without_a_persona_the_name_stands_in(self) -> None:
        self.assistant.handle("what's the weather like on mars")
        self.assertIn(f"\nYou are {self.services.settings.name}, a personal assistant.",
                      self.brain.requests[-1].system)
