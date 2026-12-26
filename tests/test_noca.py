"""The workbench and NOCA's services: resizing without shrinking, getting the services back up after the VM restarts,
and setup keeping track of the VM it made. Multipass and noca are stand-ins that keep state like the real ones."""

from __future__ import annotations

import itertools
import json
import subprocess
import unittest
from collections.abc import Callable
from types import SimpleNamespace

from fakes import TempHome

from qwenbot import settings as settings_module
from qwenbot.noca.cli import Noca
from qwenbot.noca.setup import run_setup
from qwenbot.noca.targets import Targets, TargetError, _bytes
from qwenbot.util.procs import Done


class FakeMultipass:
    def __init__(self, *, state: str = "running", cpus: str = "2", memory: str = "2.0GiB", disk: str = "20.0GiB",
                 powers_off: bool = True, stops: bool = True, exists: bool = True) -> None:
        self.state, self.values = state, {"cpus": cpus, "memory": memory, "disk": disk}
        self.powers_off, self.stops, self.exists = powers_off, stops, exists
        self.calls: list[list[str]] = []
        self.colima_running, self.colima_starts = True, True
        self.colima: list[list[str]] = []

    def __call__(self, args, **kwargs):
        command = list(args[1:])
        if args[0].rsplit("/", 1)[-1] == "colima":  # Colima, kept apart from the multipass calls
            self.colima.append(command)
            if command == ["start"] and self.colima_starts:
                self.colima_running = True
            return Done(0 if self.colima_running else 1, "", "" if self.colima_running else "colima is not running")
        self.calls.append(command)
        verb = command[0]
        if verb == "info":
            if not self.exists:
                return Done(2, "", f'info failed: instance "{command[1]}" does not exist')
            return Done(0, json.dumps({"info": {command[1]: {"state": self.state.capitalize(),
                                                             "cpu_count": self.values["cpus"]}}}), "")
        if verb == "get":
            return Done(0, self.values[command[1].rsplit(".", 1)[1]] + "\n", "")
        if verb == "set":
            if self.state != "stopped":
                return Done(2, "", "set failed: instance must be stopped for modification")
            key, value = command[1].split("=", 1)
            self.values[key.rsplit(".", 1)[1]] = value
            return Done(0, "", "")
        if verb == "exec":
            if "poweroff" in command and self.powers_off:
                self.state = "stopped"
                return Done(255, "", "")  # the SSH session ends with the VM
            return Done(0, "", "")
        if verb == "stop":
            if self.stops:
                self.state = "stopped"
                return Done(0, "", "")
            return Done(124, "", "multipass didn't finish within 180 s.")
        if verb == "start":
            self.state = "running"
            return Done(0, "", "")
        return Done(1, "", f"unexpected: {command}")

    def verbs(self) -> list[str]:
        return [c[0] if c[0] != "exec" else "poweroff" for c in self.calls if c[0] not in ("info", "get")]


class FakeNoca:
    """``noca``: services that start (or don't), plus everything setup calls."""

    def __init__(self, *, services_start: bool = True, services_state: str = "running") -> None:
        self.services_start, self.services_state = services_start, services_state
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        command = list(args[1:])
        self.calls.append(command)
        if command[:3] == ["vm", "services", "start"]:
            if self.services_start:
                return Done(0, "services running\n", "")
            return Done(1, "", "[SERVICES] Checking NOCA services\nError: terminal service did not become ready\n")
        if command[:3] == ["vm", "services", "status"]:
            return Done(0 if self.services_state == "running" else 1, json.dumps({"state": self.services_state}), "")
        if command[:2] == ["vm", "create"]:
            return Done(0, "created vm vm-1798137642596347000 at 192.168.252.6\n"
                           "View desktop: http://127.0.0.1:58863/vnc.html?autoconnect=true\n", "")
        if command[:2] == ["router", "status"]:
            return Done(0, "Status: running (PID 42)\n", "")
        if command[:2] == ["sandbox", "info"]:
            return Done(1, "", "Error: sandbox not found\n")
        return Done(0, "", "")

    def services(self) -> list[str]:
        return [c[3] for c in self.calls if c[:3] == ["vm", "services", "start"]]


def targets_for(multipass: FakeMultipass, noca: FakeNoca, *, vm: str = "vm-1", state_file=None) -> Targets:
    settings = SimpleNamespace(noca=SimpleNamespace(workbench_vm=vm))
    return Targets(lambda: settings, state_file or "/nonexistent/noca.json", runner=multipass,
                   noca=Noca("noca", runner=noca), sleep=lambda seconds: None, clock=itertools.count(0, 5).__next__)


class SizeTests(unittest.TestCase):
    def test_sizes_are_read_the_ways_multipass_writes_them(self):
        self.assertEqual(_bytes("4.0GiB"), 4 * 1024 ** 3)
        self.assertEqual(_bytes("40G"), 40 * 1024 ** 3)
        self.assertEqual(_bytes("512MiB"), 512 * 1024 ** 2)
        self.assertEqual(_bytes("4294967296"), 4294967296)
        self.assertIsNone(_bytes("lots"))

    def test_a_small_workbench_is_shut_down_from_inside_resized_restarted_and_its_services_started(self):
        multipass, noca = FakeMultipass(), FakeNoca()
        notes = targets_for(multipass, noca).resize("vm-1", cpus=4, memory_gb=4, disk_gb=40)
        self.assertEqual(notes, [])
        self.assertEqual(multipass.verbs(), ["poweroff", "set", "set", "set", "start"])
        self.assertEqual(multipass.values, {"cpus": "4", "memory": "4G", "disk": "40G"})
        self.assertEqual(noca.services(), ["vm-1"])

    def test_a_big_enough_workbench_isnt_restarted_or_shrunk(self):
        multipass = FakeMultipass(cpus="8", memory="8.0GiB", disk="60.0GiB")
        noca = FakeNoca()
        targets_for(multipass, noca).resize("vm-1", cpus=4, memory_gb=4, disk_gb=40)
        self.assertEqual(multipass.verbs(), [])  # no poweroff, set, or start
        self.assertEqual(multipass.values["memory"], "8.0GiB")
        self.assertEqual(noca.services(), ["vm-1"])  # still made sure they run

    def test_only_what_is_short_is_changed(self):
        multipass = FakeMultipass(cpus="6", memory="4.0GiB", disk="20.0GiB")
        targets_for(multipass, FakeNoca()).resize("vm-1", cpus=4, memory_gb=4, disk_gb=40)
        self.assertEqual([c[1] for c in multipass.calls if c[0] == "set"], ["local.vm-1.disk=40G"])
        self.assertEqual(multipass.values["cpus"], "6")

    def test_when_the_guest_wont_power_off_multipass_stop_is_tried(self):
        multipass = FakeMultipass(powers_off=False)
        targets_for(multipass, FakeNoca()).resize("vm-1", cpus=4, memory_gb=4, disk_gb=40)
        self.assertEqual(multipass.verbs()[:2], ["poweroff", "stop"])
        self.assertEqual(multipass.values["cpus"], "4")

    def test_a_workbench_that_wont_shut_down_keeps_its_size_and_still_gets_its_services(self):
        multipass, noca = FakeMultipass(powers_off=False, stops=False), FakeNoca()
        notes = targets_for(multipass, noca).resize("vm-1", cpus=4, memory_gb=4, disk_gb=40)
        self.assertEqual(len(notes), 1)
        self.assertIn("keeps the size NOCA gave it", notes[0])
        self.assertNotIn("set", multipass.verbs())
        self.assertEqual(noca.services(), ["vm-1"])


class ReadyTests(unittest.TestCase):
    def test_devices_tab_start_starts_the_vm_and_then_nocas_services(self):
        multipass, noca = FakeMultipass(state="stopped"), FakeNoca()
        targets_for(multipass, noca).start("workbench")
        self.assertEqual(multipass.verbs(), ["start"])
        self.assertEqual(noca.services(), ["vm-1"])

    def test_stop_shuts_the_guest_down_and_ready_brings_the_vm_and_services_back(self):
        multipass, noca = FakeMultipass(), FakeNoca()
        targets = targets_for(multipass, noca)
        targets.stop("workbench")
        self.assertEqual((multipass.state, multipass.verbs()), ("stopped", ["poweroff"]))
        targets.ready("vm-1")
        self.assertEqual(multipass.state, "running")
        self.assertEqual(noca.services(), ["vm-1"])

    def test_the_mac_gets_its_services_without_any_vm_commands(self):
        multipass, noca = FakeMultipass(), FakeNoca()
        targets_for(multipass, noca).ready("local", vm=False)
        self.assertEqual(multipass.calls, [])
        self.assertEqual(noca.services(), ["local"])

    def test_degraded_counts_as_up_because_only_the_terminal_is_used(self):
        noca = FakeNoca(services_start=False, services_state="degraded")
        targets_for(FakeMultipass(), noca).ready("local", vm=False)  # no exception

    def test_services_that_stay_down_fail_with_one_line_and_nocas_output_as_a_note(self):
        noca = FakeNoca(services_start=False, services_state="stopped")
        with self.assertRaises(TargetError) as caught:
            targets_for(FakeMultipass(), noca).ready("vm-1")
        error = caught.exception
        self.assertIn("NOCA's services on vm-1 didn't start (stopped)", str(error))
        self.assertNotIn("\n", str(error))
        self.assertIn("[SERVICES] Checking NOCA services", "".join(error.__notes__))


class Equipper:
    """Multipass for equipping: the toolchain's marker is there or not, and installing answers as Ubuntu would."""

    def __init__(self, marked: bool = False, installs: bool = True) -> None:
        self.marked, self.installs, self.calls = marked, installs, []

    def __call__(self, args, **kwargs):
        command = list(args[1:])
        self.calls.append(command)
        if command[3:5] == ["test", "-f"]:
            return Done(0 if self.marked else 1, "", "")
        if command[3:6] == ["sudo", "bash", "-c"]:
            if not self.installs:
                return Done(100, "", "E: Unable to locate package gh")
            said, self.marked = ("already" if self.marked else "installed"), True
            return Done(0, f"{said}\n", "")
        return Done(0, "", "")


class AddressTests(TempHome):
    def test_the_workbench_address_comes_from_multipass(self):
        def runner(args, **kwargs):
            return Done(0, json.dumps({"info": {"vm-1": {"state": "Running", "ipv4": ["192.168.252.5", "10.0.0.2"]}}}),
                        "")

        targets = targets_for(runner, FakeNoca())
        self.assertEqual(targets.vm_info("vm-1")["address"], "192.168.252.5")
        stopped = targets_for(lambda args, **kw: Done(0, json.dumps({"info": {"vm-1": {"state": "Stopped"}}}), ""),
                              FakeNoca())
        self.assertEqual(stopped.vm_info("vm-1")["address"], "")


class EquipTests(TempHome):
    def test_the_workbench_gets_its_coding_tools_once(self):
        runner, noca = Equipper(), FakeNoca()
        targets = targets_for(runner, noca)
        self.assertFalse(targets.equipped("vm-1"))
        self.assertEqual(targets.equip("vm-1"), "installed")
        scripts = [call[-1] for call in runner.calls if call[3:6] == ["sudo", "bash", "-c"]]
        self.assertIn("docker.io docker-compose-v2 docker-buildx gh", scripts[0])
        self.assertIn("echo checked", scripts[1])  # and the Docker check after it
        self.assertIn(["vm", "services", "restart", "vm-1"], noca.calls)  # so the terminal is in the docker group
        self.assertTrue(targets.equipped("vm-1"))
        restarts = noca.calls.count(["vm", "services", "restart", "vm-1"])
        self.assertEqual(targets.equip("vm-1"), "already there")
        self.assertEqual(noca.calls.count(["vm", "services", "restart", "vm-1"]), restarts)  # nothing new: no restart

    def test_tools_already_there_still_get_docker_set_right_for_the_coder(self):
        # Found live: the tools were there, yet Docker failed for the coder, whose terminal began before it joined
        # the docker group; equip now says so and starts NOCA's services again.
        class Stale(Equipper):
            def __call__(self, args, **kwargs):
                if "echo checked" in (args[-1] if args else ""):
                    self.calls.append(list(args))
                    return Done(0, "stale\nchecked\n", "")
                return super().__call__(args, **kwargs)

        runner, noca = Stale(), FakeNoca()
        targets = targets_for(runner, noca)
        targets.equip("vm-1")
        before = noca.calls.count(["vm", "services", "restart", "vm-1"])
        self.assertEqual(targets.equip("vm-1"), "already there; Docker set right for the coder")
        self.assertEqual(noca.calls.count(["vm", "services", "restart", "vm-1"]), before + 1)

    def test_the_tools_are_current_and_each_download_is_checked(self):
        from qwenbot.noca.targets import EQUIP, TOOLCHAIN, TOOLCHAIN_MARK

        self.assertTrue(TOOLCHAIN_MARK.endswith("toolchain-2"))  # so every workbench is equipped again
        for old in ("nodejs", "npm", "golang-go", "rustc", "cargo"):  # Ubuntu's are too old: from their makers instead
            self.assertNotIn(old, TOOLCHAIN.split())
        self.assertIn("https://nodejs.org/dist/index.json", EQUIP)
        self.assertIn('grep "  $file\\$" | (cd "$work" && sha256sum -c --quiet -)', EQUIP)  # Node's checksum
        self.assertIn('echo "$go_sum  $work/$go_file" | sha256sum -c --quiet -', EQUIP)  # Go's
        self.assertIn('curl --proto "=https" --tlsv1.2 -fsSL https://sh.rustup.rs', EQUIP)
        self.assertIn("go env -w GOTOOLCHAIN=auto", EQUIP)
        self.assertIn("pipx install --force", EQUIP)
        self.assertIn('|| echo "note: the browser libraries', EQUIP)  # optional: never fails the install
        self.assertNotIn("@", EQUIP.replace("playwright@latest", ""))  # every placeholder filled
        checked = subprocess.run(["bash", "-n"], input=EQUIP, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_a_failed_install_says_why(self):
        with self.assertRaises(TargetError) as caught:
            targets_for(Equipper(installs=False), FakeNoca()).equip("vm-1")
        self.assertIn("Unable to locate package gh", str(caught.exception))

    def test_a_project_announces_the_install_only_when_the_tools_are_missing(self):
        from fakes import FakeClient, FakeServer
        from qwenbot.models import catalog
        from qwenbot.server.core import Core
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        runner = Equipper()
        core.targets = targets_for(runner, FakeNoca())
        project = core.store.create_project("Greeter", "Greets people.")
        core._equip("vm-1", project)
        core._equip("vm-1", project)
        said = [event.say for event in core.events.recent(10) if "coding tools" in event.say]
        self.assertEqual(len(said), 1)
        self.assertEqual(sum(1 for call in runner.calls if "echo installed" in (call[-1] if call else "")), 1)


class ColimaTests(unittest.TestCase):
    def test_colima_is_started_when_it_isnt_running_and_left_alone_when_it_is(self):
        multipass = FakeMultipass()
        targets_for(multipass, FakeNoca()).ready("local", vm=False)
        self.assertEqual(multipass.colima, [["status"]])
        multipass.colima_running = False
        targets_for(multipass, FakeNoca()).ready("local", vm=False)
        self.assertEqual(multipass.colima[1:], [["status"], ["start"]])

    def test_colima_that_wont_start_says_so_before_any_noca_call(self):
        multipass, noca = FakeMultipass(), FakeNoca()
        multipass.colima_running = multipass.colima_starts = False
        with self.assertRaises(TargetError) as caught:
            targets_for(multipass, noca).ready("vm-1")
        self.assertIn("Colima (Docker for NOCA's sandboxes) didn't start", str(caught.exception))
        self.assertEqual(noca.calls, [])


class SetupTests(TempHome):
    def run_setup(self, multipass: Callable[..., Done], noca: FakeNoca) -> tuple[list, list[str]]:
        said: list[str] = []
        targets = Targets(lambda: settings_module.load(self.home), self.home.noca_state, runner=multipass,
                          noca=Noca("noca", runner=noca), sleep=lambda seconds: None,
                          clock=itertools.count(0, 5).__next__)
        steps = run_setup(self.home, Noca("noca", runner=noca), targets, tag="v0.0.2",
                          gateway_url="http://127.0.0.1:47610", say=said.append)
        return steps, said

    def test_a_new_workbench_is_saved_resized_and_ready(self):
        multipass, noca = FakeMultipass(exists=False), FakeNoca()
        original = multipass.__call__

        def appears(args, **kwargs):  # the VM exists once noca has made it
            if args[1] == "info" and any(c[:2] == ["vm", "create"] for c in noca.calls):
                multipass.exists = True
            return original(args, **kwargs)

        steps, said = self.run_setup(appears, noca)
        workbench = next(step for step in steps if step.name == "Create the workbench VM")
        self.assertTrue(workbench.ok, workbench.message)
        self.assertIn("Created the workbench vm-1798137642596347000, with NOCA's services running", workbench.message)
        self.assertEqual(settings_module.load(self.home).noca.workbench_vm, "vm-1798137642596347000")
        self.assertEqual(multipass.values["cpus"], "4")
        self.assertEqual(noca.services(), ["vm-1798137642596347000"])

    def test_the_name_is_kept_when_services_fail_so_the_next_run_repairs_instead_of_making_another(self):
        multipass, noca = FakeMultipass(), FakeNoca(services_start=False, services_state="stopped")
        settings_module.update(self.home, {"noca.workbench_vm": ""})
        multipass.exists = False
        made = []

        def runner(args, **kwargs):
            if args[1] == "info" and made:
                multipass.exists = True
            return multipass(args, **kwargs)

        def noca_runner(args, **kwargs):
            if list(args[1:3]) == ["vm", "create"]:
                made.append(True)
            return noca(args, **kwargs)

        said: list[str] = []
        targets = Targets(lambda: settings_module.load(self.home), self.home.noca_state, runner=runner,
                          noca=Noca("noca", runner=noca_runner), sleep=lambda s: None,
                          clock=itertools.count(0, 5).__next__)
        first = run_setup(self.home, Noca("noca", runner=noca_runner), targets, tag="v0.0.2",
                          gateway_url="http://127.0.0.1:47610", say=said.append)
        self.assertFalse(next(s for s in first if s.name == "Create the workbench VM").ok)
        self.assertEqual(settings_module.load(self.home).noca.workbench_vm, "vm-1798137642596347000")
        self.assertIn("      NOCA printed:", said)  # NOCA's output, under the step that failed

        noca.services_start = True
        second = run_setup(self.home, Noca("noca", runner=noca_runner), targets, tag="v0.0.2",
                           gateway_url="http://127.0.0.1:47610", say=said.append)
        workbench = next(s for s in second if s.name == "Create the workbench VM")
        self.assertTrue(workbench.ok, workbench.message)
        self.assertIn("The workbench vm-1798137642596347000 is ready", workbench.message)
        self.assertEqual(len(made), 1)  # never a second VM

    def test_multipass_not_answering_doesnt_make_a_second_workbench(self):
        settings_module.update(self.home, {"noca.workbench_vm": "vm-1"})
        multipass, noca = FakeMultipass(), FakeNoca()

        def silent(args, **kwargs):
            multipass.calls.append(list(args[1:]))
            return Done(3, "", "cannot connect to the multipass socket")

        steps, said = self.run_setup(silent, noca)
        workbench = next(step for step in steps if step.name == "Create the workbench VM")
        self.assertFalse(workbench.ok)
        self.assertIn("cannot connect to the multipass socket", workbench.message)
        self.assertFalse(any(c[:2] == ["vm", "create"] for c in noca.calls))


if __name__ == "__main__":
    unittest.main()
