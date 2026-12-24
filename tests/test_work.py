"""The work store, the gate, and the announcement feed."""

from __future__ import annotations

import threading
import time
import unittest

from fakes import TempHome

from qwenbot.work.events import EventFeed
from qwenbot.work.gate import Gate, Stopped
from qwenbot.work.store import Store


class StoreTests(TempHome):
    def setUp(self):
        super().setUp()
        self.store = Store(self.home.db)

    def test_projects_get_unique_slugs_and_survive_reopening(self):
        first = self.store.create_project("Weather app!", "a small weather app")
        second = self.store.create_project("Weather app", "another")
        self.assertEqual((first.slug, second.slug), ("weather-app", "weather-app-2"))
        self.store.set_plan(first.id, [{"title": "Scaffold", "goal": "make it", "acceptance": {"command": "true"}}])
        self.store.update_milestone(first.id, 0, status="done", commit_id="abc123")
        again = Store(self.home.db).project(first.id)
        self.assertEqual(again.milestones[0].commit_id, "abc123")
        self.assertEqual(again.progress(), (1, 1))

    def test_next_runnable_skips_paused_and_waiting(self):
        a = self.store.create_project("A", "a")
        b = self.store.create_project("B", "b")
        self.store.update(a.id, paused=True)
        self.assertEqual(self.store.next_runnable().id, b.id)
        self.store.update(b.id, status="waiting")
        self.assertIsNone(self.store.next_runnable())

    def test_find_by_words(self):
        self.store.create_project("Recipe scaler web app", "x")
        target = self.store.create_project("Budget tracker CLI", "y")
        self.assertEqual(self.store.find("the budget tracker").id, target.id)

    def test_approvals_are_decided_once_and_reused_after_restart(self):
        p = self.store.create_project("P", "p")
        first = self.store.request_approval(p.id, "mac", "Run xcodebuild", "xcodebuild -scheme App")
        again = self.store.request_approval(p.id, "mac", "Run xcodebuild", "xcodebuild -scheme App")
        self.assertEqual(first.id, again.id)
        self.assertTrue(self.store.decide(first.id, True, by="app"))
        self.assertFalse(self.store.decide(first.id, False, by="voice"))
        self.store.consume(first.id)
        fresh = self.store.request_approval(p.id, "mac", "Run xcodebuild", "xcodebuild -scheme App")
        self.assertNotEqual(fresh.id, first.id)

    def test_log_entries_are_capped(self):
        p = self.store.create_project("P", "p")
        self.store.log(p.id, 0, "coder", "tool", "x" * 1000, "y" * 10000)
        step = self.store.steps(p.id)[0]
        self.assertEqual((len(step.text), len(step.detail)), (300, 4000))


class GateTests(TempHome):
    def setUp(self):
        super().setUp()
        self.store = Store(self.home.db)
        self.events = EventFeed()
        self.mode = "each_time"
        self.gate = Gate(self.store, self.events, lambda: self.mode)
        self.project = self.store.create_project("P", "p")

    def _ask_in_background(self, stop=None):
        results = []
        stop = stop or threading.Event()

        def ask():
            try:
                results.append(self.gate.ask(self.project.id, "mac", "Run make", "make install", stop=stop))
            except Stopped:
                results.append("stopped")

        thread = threading.Thread(target=ask)
        thread.start()
        for _ in range(100):
            if self.gate.pending():
                break
            time.sleep(0.02)
        return thread, results

    def test_asks_aloud_and_waits_for_the_owner(self):
        thread, results = self._ask_in_background()
        pending = self.gate.pending()
        self.assertEqual(len(pending), 1)
        event = self.events.recent()[-1]
        self.assertEqual((event.kind, event.target), ("approval", pending[0].id))
        self.assertTrue(self.gate.decide(pending[0].id, True, by="voice"))
        thread.join(3)
        self.assertEqual(results, [True])

    def test_each_time_asks_again_after_use_but_once_per_project_doesnt(self):
        thread, results = self._ask_in_background()
        self.gate.decide(self.gate.pending()[0].id, True, by="app")
        thread.join(3)
        self.gate.done(self.project.id, "mac", "make install")
        thread, results = self._ask_in_background()
        self.assertEqual(len(self.gate.pending()), 1)
        self.gate.decide(self.gate.pending()[0].id, False, by="app")
        thread.join(3)
        self.assertEqual(results, [False])
        self.mode = "once_per_project"
        self.store.request_approval(self.project.id, "deliver", "Copy", "to ~/x")
        self.gate.decide(self.store.pending_approvals()[0].id, True, by="app")
        self.assertTrue(self.gate.ask(self.project.id, "deliver", "Copy", "to ~/y", stop=threading.Event()))

    def test_stopping_the_project_ends_the_wait(self):
        stop = threading.Event()
        thread, results = self._ask_in_background(stop)
        stop.set()
        thread.join(3)
        self.assertEqual(results, ["stopped"])


class EventTests(unittest.TestCase):
    def test_asking_events_become_notices_once_when_unanswered(self):
        now = [100.0]
        feed = EventFeed(clock=lambda: now[0])
        asked = feed.add("approval", "May I?")
        feed.add("done", "Finished.")
        answered = feed.add("question", "Which color?")
        feed.heard(answered.id, "ack")
        now[0] += 25
        self.assertEqual([e.id for e in feed.notices()], [asked.id])
        self.assertEqual(feed.notices(), [])
        self.assertEqual([e.id for e in feed.after(asked.id)], [asked.id + 1, answered.id])


if __name__ == "__main__":
    unittest.main()
