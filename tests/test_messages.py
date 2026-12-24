"""Text messages: reading the Messages database read-only, and sending through an osascript stand-in."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from assistant.core.notify import Notifier
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.plugins.messages.plugin import APPLE_EPOCH, MessagesPlugin, _attributed
from assistant.voice.assistant import Assistant
from tests.helpers import TempDirTestCase, write_fake_cli

BLOB = (b"streamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92"
        b"\x84\x84\x84\x08NSString\x01\x94\x84\x01+\x0bHello there\x86")


class MessagesTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        database = self.tmp / "chat.db"
        with sqlite3.connect(database) as db:
            db.executescript("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);"
                             "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, text TEXT, "
                             "attributedBody BLOB, is_from_me INTEGER, handle_id INTEGER);")
            stamp = lambda hours: int(((datetime.now(timezone.utc) - timedelta(hours=hours)) - APPLE_EPOCH)  # noqa
                                      .total_seconds() * 1_000_000_000)
            db.execute("INSERT INTO handle VALUES (1, '+15550102233')")
            db.executemany("INSERT INTO message (date, text, attributedBody, is_from_me, handle_id) VALUES "
                           "(?, ?, ?, ?, 1)", [(stamp(1), "On my way!", None, 0), (stamp(0.5), None, BLOB, 0),
                                               (stamp(0.2), "Mine, not theirs", None, 1),
                                               (stamp(48), "Too old", None, 0)])
        self.sent = self.tmp / "sent.json"
        osascript = write_fake_cli(self.tmp, "osascript", f"""
import json, pathlib, sys
pathlib.Path({str(self.sent)!r}).write_text(json.dumps({{"script": sys.stdin.read(), "args": sys.argv[2:]}}))
print("ok")
""")

        class Plugin(MessagesPlugin):
            def __init__(self, ctx: Any) -> None:
                super().__init__(ctx, osascript=str(osascript), database=database)

        self.home = Home(self.tmp / "home")
        init_home(self.home)
        self.home.assistant_yaml.write_text("plugins: [messages]\nnotify:\n  desktop: false\n")
        self.home.contacts.write_text("contacts:\n  - name: Mom\n    phone: \"+1 555 010 2233\"\n")
        self.assistant = Assistant(start(self.home, backends={}, builtin={"messages": Plugin},
                                         notifier=Notifier(desktop=False)))

    def say(self, text: str) -> Any:
        return self.assistant.handle(text)[0]

    def test_reading_shows_their_recent_texts_by_name(self) -> None:
        reply = self.say("read my texts")
        self.assertEqual(reply.say, "You have 2 texts; the latest is from Mom.")
        self.assertIn("Hello there", reply.show)
        self.assertIn("On my way!", reply.show)
        self.assertNotIn("Mine, not theirs", reply.show)
        self.assertNotIn("Too old", reply.show)

    def test_sending_needs_permission_and_a_yes_and_passes_text_as_data(self) -> None:
        self.assertIn("only allowed to read", self.say("text Mom I'm running late").say)
        settings = self.home.config / "messages.yaml"
        settings.write_text(settings.read_text().replace("permission: read", "permission: send"))
        question = self.say("text Mom I'm running late")
        self.assertEqual(question.say, "Text Mom at +1 555 010 2233: \"I'm running late\"? I'm asking because I "
                                       "haven't done that with Mom before. Should I go ahead?")
        self.assertFalse(self.sent.exists())
        self.assertEqual(self.say("yes").say, "Sent to Mom.")
        sent = json.loads(self.sent.read_text())
        self.assertEqual(sent["args"], ["+1 555 010 2233", "I'm running late", "iMessage"])
        self.assertNotIn("running late", sent["script"], "the text is an argument, never script source")
        self.assertIn("add them to your contacts", self.say("text Bobby hello there").say)

    def test_attributed_bodies_are_decoded(self) -> None:
        self.assertEqual((_attributed(BLOB), _attributed(None), _attributed(b"junk")), ("Hello there", "", ""))
