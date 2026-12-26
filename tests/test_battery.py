"""Project work rests only when the battery runs low (decision 63): on battery below lifecycle.battery_floor_percent
(20), no project starts and a running one pauses at its next step; it carries on once charging or back above."""

from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace

from fakes import TempHome

from qwenbot import power
from qwenbot import settings as settings_module
from qwenbot.work.events import EventFeed
from qwenbot.work.gate import Stopped
from qwenbot.work.runner import Runner
from qwenbot.work.store import Store

ON_BATTERY = ("Now drawing from 'Battery Power'\n"
              " -InternalBattery-0 (id=4653155)\t{}%; discharging; 3:41 remaining present: true\n")
CHARGING = ("Now drawing from 'AC Power'\n"
            " -InternalBattery-0 (id=4653155)\t{}%; charging; 1:02 remaining present: true\n")
DESKTOP = "Now drawing from 'AC Power'\n"


def pmset(text):
    return lambda *args, **kwargs: SimpleNamespace(stdout=text, returncode=0)


class ReadingTests(unittest.TestCase):
    def test_the_charge_and_the_source_are_read_from_pmset(self):
        self.assertEqual(power.battery(pmset(ON_BATTERY.format(85))), (True, 85))
        self.assertEqual(power.battery(pmset(CHARGING.format(12))), (False, 12))
        self.assertEqual(power.battery(pmset(DESKTOP)), (False, None))

        def missing(*args, **kwargs):
            raise OSError("no pmset")
        self.assertEqual(power.battery(missing), (None, None))

    def test_work_rests_only_on_battery_below_the_floor(self):
        self.assertEqual(power.low_battery(20, pmset(ON_BATTERY.format(19))), (True, 19))
        self.assertEqual(power.low_battery(20, pmset(ON_BATTERY.format(20))), (False, 20))
        self.assertEqual(power.low_battery(20, pmset(ON_BATTERY.format(85))), (False, 85))
        self.assertEqual(power.low_battery(20, pmset(CHARGING.format(5))), (False, 5))  # charging: carry on
        self.assertEqual(power.low_battery(0, pmset(ON_BATTERY.format(3))), (False, 3))  # 0: never rests
        self.assertEqual(power.low_battery(100, pmset(ON_BATTERY.format(99))), (True, 99))  # 100: whenever on battery
        self.assertEqual(power.low_battery(20, pmset(DESKTOP)), (False, None))


class Orchestrator:
    """Runs until stopped, or until told it's done."""

    def __init__(self):
        self.runs, self.done = [], threading.Event()

    def run(self, project_id, workspace, *, stop):
        self.runs.append(project_id)
        while not stop.is_set() and not self.done.is_set():
            time.sleep(0.01)
        if stop.is_set():
            raise Stopped()
        return "done"


class RunnerTests(TempHome):
    def setUp(self):
        super().setUp()
        self.store, self.events = Store(self.home.data / "test.db"), EventFeed()
        self.charge = [(True, 15)]  # on battery, at 15%
        self.orchestrator = Orchestrator()
        self.runner = Runner(self.store, self.events, self.orchestrator, lambda project: None,
                             low_battery=lambda: (self.charge[0][0] and self.charge[0][1] < 20, self.charge[0][1]),
                             floor=lambda: 20, power_check=0.05)
        self.runner.start()
        self.addCleanup(self.runner.shutdown)

    def wait(self, condition, seconds=8.0):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            self.runner._wake.set()
            time.sleep(0.02)
        return condition()

    def said(self):
        return [event.say for event in self.events.recent(20)]

    def test_below_the_floor_on_battery_nothing_starts_and_the_reason_is_shown(self):
        project = self.store.create_project("Word frequency CLI", "Build a word frequency tool for texts.")
        self.assertTrue(self.wait(lambda: self.store.project(project.id).phase.startswith("Waiting: battery")))
        self.assertEqual(self.orchestrator.runs, [])
        self.assertEqual(sum("battery is at 15%" in text for text in self.said()), 1)  # told once
        self.charge[0] = (True, 60)  # still on battery, but above the floor: it starts
        self.assertTrue(self.wait(lambda: self.orchestrator.runs == [project.id]))
        self.assertTrue(any("Back to Word frequency CLI" in text for text in self.said()))

    def test_a_running_project_pauses_when_the_battery_runs_low_and_carries_on_when_charging(self):
        self.charge[0] = (True, 80)
        project = self.store.create_project("Word frequency CLI", "Build a word frequency tool for texts.")
        self.assertTrue(self.wait(lambda: self.orchestrator.runs == [project.id]))
        self.charge[0] = (True, 18)
        self.assertTrue(self.wait(lambda: any("paused Word frequency CLI" in text for text in self.said())))
        self.assertTrue(self.wait(lambda: self.runner.current is None))
        self.assertFalse(self.store.project(project.id).paused)  # not paused by the owner: it comes back by itself
        self.charge[0] = (False, 18)  # plugged in
        self.assertTrue(self.wait(lambda: self.orchestrator.runs == [project.id, project.id]))
        self.orchestrator.done.set()


class SettingTests(TempHome):
    def test_twenty_percent_by_default_and_work_on_battery_becomes_never_resting(self):
        self.assertEqual(settings_module.Settings().lifecycle.battery_floor_percent, 20)
        self.assertIn("battery_floor_percent: 20", settings_module.render(settings_module.Settings()))
        settings_module.save(self.home, settings_module.Settings())
        text = self.home.settings_file.read_text().replace("battery_floor_percent: 20", "work_on_battery: true")
        self.home.settings_file.write_text(text)
        synced = settings_module.sync(self.home)
        self.assertIn("lifecycle.battery_floor_percent", synced.added)
        self.assertIn("lifecycle.work_on_battery", synced.removed)
        self.assertEqual(settings_module.load(self.home).lifecycle.battery_floor_percent, 0)


if __name__ == "__main__":
    unittest.main()
