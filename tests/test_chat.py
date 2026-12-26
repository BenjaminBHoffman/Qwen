"""The Chat tab's transcript (decision 41): what the owner and Qwen said, as it's said, for this session only, held in
memory and never written anywhere."""

from __future__ import annotations

import threading
import unittest

from fakes import FakeClient, FakeServer, TempHome

from qwenbot.chat import ChatLog
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server import api
from qwenbot.server.core import Core
from qwenbot.util import net
from qwenbot.util.procs import Done


class LogTests(unittest.TestCase):
    def test_messages_grow_change_and_only_the_last_two_hundred_are_kept(self):
        chat = ChatLog(clock=lambda: 1_798_000_000.0)
        mine = chat.add("you", "  Qwen, what's   the weather? ")
        reply = chat.add("qwen", "Sunny.")
        chat.extend(reply, "Seventy degrees.")
        listed = chat.listing()
        self.assertEqual([(m["who"], m["text"]) for m in listed["messages"]],
                         [("you", "Qwen, what's the weather?"), ("qwen", "Sunny. Seventy degrees.")])
        self.assertRegex(listed["messages"][0]["time"], r"^\d\d:\d\d$")
        self.assertEqual((listed["version"], listed["limit"]), (3, 200))
        self.assertTrue(chat.revise(mine, "Qwen, what's the weather this weekend?"))
        self.assertEqual(chat.last("you"), mine)
        self.assertEqual(chat.add("you", "   "), 0)  # no words, no message
        for number in range(250):
            chat.add("you", f"message {number}")
        self.assertEqual(len(chat.listing()["messages"]), 200)
        self.assertEqual(chat.listing()["messages"][0]["text"], "message 50")
        self.assertFalse(chat.revise(mine, "gone"))  # long since dropped
        chat.clear()
        self.assertEqual(chat.listing()["messages"], [])


class CoreTests(TempHome):
    def core(self, script: list) -> Core:
        core = Core(self.home, client=FakeClient({"brain": script}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def said(self, core: Core) -> list[tuple[str, str, str]]:
        return [(m["who"], m["kind"], m["text"]) for m in core.chat.listing()["messages"]]

    def test_a_turn_and_its_answer_sentence_by_sentence(self):
        core = self.core(["It's sunny. About seventy degrees."])
        list(core.converse_stream("Qwen, what's the weather?", spoken=True))
        self.assertEqual(self.said(core), [("you", "spoken", "Qwen, what's the weather?"),
                                           ("qwen", "spoken", "It's sunny. About seventy degrees.")])

    def test_typed_and_phone_turns_are_marked(self):
        core = self.core(["Done.", "Done."])
        list(core.converse_stream("Add milk to the list", spoken=False))
        list(core.converse_stream("Add eggs too", spoken=True, device="iPhone"))
        self.assertEqual([kind for who, kind, _ in self.said(core) if who == "you"], ["typed", "phone"])

    def test_a_follow_up_that_wasnt_for_qwen_never_appears_and_one_that_was_does(self):
        core = self.core(["<silent>", "Sure, at six."])
        list(core.converse_stream("Did you feed the cat?", spoken=True, follow_up=True))
        self.assertEqual(self.said(core), [])
        list(core.converse_stream("And remind me at six", spoken=True, follow_up=True))
        self.assertEqual(self.said(core), [("you", "spoken", "And remind me at six"),
                                           ("qwen", "spoken", "Sure, at six.")])

    def test_a_turn_the_owner_went_on_with_is_one_message(self):
        core = self.core(["Sure.", "On it: a CSV, and weekly totals."])
        cancel = threading.Event()
        cancel.superseded = True  # type: ignore[attr-defined]
        cancel.set()
        list(core.converse_stream("Qwen, make me a tool that", spoken=True, cancel=cancel))
        list(core.converse_stream("Qwen, make me a tool that tracks runs in a CSV", spoken=True,
                                  continues="Qwen, make me a tool that"))
        self.assertEqual(self.said(core), [("you", "spoken", "Qwen, make me a tool that tracks runs in a CSV"),
                                           ("qwen", "spoken", "On it: a CSV, and weekly totals.")])

    def test_updates_appear_as_they_are_announced(self):
        core = self.core([])
        core.events.add("progress", "Milestone 2 of 3 is done: the CSV import works.")
        self.assertEqual(self.said(core), [("qwen", "update", "Milestone 2 of 3 is done: the CSV import works.")])

    def test_nothing_of_the_transcript_is_written_anywhere(self):
        core = self.core(["The password reminder is set."])
        list(core.converse_stream("Qwen, remind me about zebra-paprika-42", spoken=False))
        self.assertTrue(any("zebra-paprika-42" in m["text"] for m in core.chat.listing()["messages"]))
        journal = (self.home.data / "conversations").resolve()
        written = [path for path in self.home.root.rglob("*") if path.is_file()
                   and journal not in path.resolve().parents and b"zebra-paprika-42" in path.read_bytes()]
        self.assertEqual(written, [])  # only the daily review's own journal keeps turns (decision 31)


class ApiTests(TempHome):
    def setUp(self):
        super().setUp()
        self.c = Core(self.home, client=FakeClient({"brain": ["Hi there."]}),
                      servers={r: FakeServer(r) for r in catalog.ROLES},
                      noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.c.scheduler.release(self.c.scheduler.acquire("brain"))
        self.c.settings.port = 0
        self.token = self.home.new_token()
        self.server = api.build(self.c)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def get(self, path):
        return net.request("GET", self.base + path, timeout=5, headers={"X-Qwen-Token": self.token}).json()

    def test_typing_without_the_stream_is_a_typed_turn_in_the_transcript(self):
        reply = net.post_json(self.base + "/api/say", {"text": "Qwen, what's up?"}, timeout=5,
                              headers={"X-Qwen-Token": self.token}).json()
        self.assertEqual(reply, {"reply": "Hi there."})
        chat = self.get("/api/chat")["messages"]
        self.assertEqual([(m["who"], m["kind"], m["text"]) for m in chat],
                         [("you", "typed", "Qwen, what's up?"), ("qwen", "spoken", "Hi there.")])

    def test_the_tab_reads_the_transcript_and_the_summary_says_when_it_changed(self):
        before = self.get("/api/summary")["chat_version"]
        list(self.c.converse_stream("Qwen, hello", spoken=True))
        self.assertGreater(self.get("/api/summary")["chat_version"], before)
        chat = self.get("/api/chat")
        self.assertEqual([m["text"] for m in chat["messages"]], ["Qwen, hello", "Hi there."])
        cleared = net.post_json(self.base + "/api/chat/clear", {}, timeout=5,
                                headers={"X-Qwen-Token": self.token}).json()
        self.assertEqual(cleared["messages"], [])


if __name__ == "__main__":
    unittest.main()
