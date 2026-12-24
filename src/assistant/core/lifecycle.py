"""Qwen's lifecycle (Q-LIFE1 to Q-LIFE4): asleep, dozing, awake, and working, and what each state keeps running.

Why: the models are most of the Mac's memory (about 20 GB for Qwen4, and a few GB for speech). Loaded all day, they
crowd out everything else; loaded only when a state needs them, the Mac stays free, and a doze is quick to wake from,
because the weights stay in macOS's file cache.

The states (decision 127):
- awake: the owner talked to Qwen, or woke it, within the last two minutes (``doze_after``). Speech recognition, the
  voice, and the local model run.
- working: background work runs, and there's no conversation. The local model runs; speech stays only if it was
  already loaded. Qwen holds a power assertion while work runs, and heavy work waits for the Mac to be on power unless
  ``on_battery`` allows it.
- dozing: two quiet minutes with nothing running. Nothing computes: the local model is stopped (its weights stay in
  the file cache), and speech stays loaded if it was, so waking is quick.
- asleep: thirty more quiet minutes (``sleep_after``). Everything is stopped and unloaded.

Rules (Q-LIFE2): a request, the Wake button, a paired device, or the wake phrase make Qwen awake; two quiet minutes
with nothing running make it doze, thirty more make it sleep; a task makes it working, and once the work is done it
dozes when two more quiet minutes have passed. The owner can make it doze or sleep at any time, and wake it again
(Q-LIFE3). Something that borrows a model briefly (a check for news, a command in Terminal) shows as working while it
holds it, without restarting the quiet minutes, so periodic checks don't keep Qwen from ever falling asleep
(decision 130).

Guarantees:
- The state is a function of the clock and what has happened, so it's tested with a fake clock. ``tick`` applies it
  in one place, one change at a time: starting what the state needs and stopping what it doesn't, never stopping a
  server that something else runs.
- Every transition, and every start and stop, is written to ``data/lifecycle.jsonl`` (and logged); ``snapshot``
  reports the state, why it changed, what runs, and the last transitions, for the window and ``assistant status``.
- A resource that fails to start makes its holder's ``hold`` raise ``ResourceError`` with the resource's own reason;
  it never stops the lifecycle or another resource.
- Nothing heavy runs while asleep unless something holds it.

Security assumptions: only code on the Mac changes the state: the conversation, tasks, and the voice server's API,
which checks its token (and, for remote devices, their keys).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import net
from .fsutil import read_json, write_atomic

log = logging.getLogger(__name__)

ASLEEP, DOZING, AWAKE, WORKING = "asleep", "dozing", "awake", "working"
AWAKE_NEEDS = frozenset({"speech", "voice", "local"})
WORK_NEEDS = frozenset({"local"})
KEPT = frozenset({"speech", "voice"})
LABELS = {"local": "the local model", "speech": "speech recognition", "voice": "the voice",
          "power": "the power assertion", "planner": "the planner model (Glimmer)"}
JOURNAL_BYTES, JOURNAL_LINES = 262_144, 1000
TALKING = 8.0
_THREAD = threading.local()
NOT_RUNNING = ("The voice server isn't running, so there's no lifecycle to show; start it with "
               "`launchctl kickstart -k gui/$(id -u)/com.assistant.voice`.")


class ResourceError(RuntimeError):
    """A model or engine couldn't be made ready; the message says why and what to do."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class Resource(Protocol):
    """Something the lifecycle starts and stops: a model server, a speech engine, a power assertion."""

    name: str
    external: bool
    problem: str

    def running(self) -> bool: ...

    def start(self) -> None: ...

    def ready(self, timeout: float) -> bool: ...

    def stop(self) -> None: ...


@dataclass(frozen=True)
class Transition:
    at: str
    before: str
    after: str
    why: str


class EngineResource:
    """A speech engine (``start``, ``unload``, ``wait_ready``, ``available``, ``loading``) as a resource."""

    external = False
    stop_on_close = False

    def __init__(self, name: str, engine: Any) -> None:
        self.name = name
        self.engine = engine

    @property
    def problem(self) -> str:
        return str(getattr(self.engine, "problem", "") or "")

    def running(self) -> bool:
        return bool(self.engine.available or self.engine.loading)

    def start(self) -> None:
        self.engine.start()

    def ready(self, timeout: float) -> bool:
        return bool(self.engine.wait_ready(timeout))

    def stop(self) -> None:
        self.engine.unload()


class Lifecycle:
    """The state machine and the supervisor that applies it. Every method is safe to call from any thread."""

    def __init__(
        self,
        *,
        resources: Mapping[str, Resource] | None = None,
        power: Resource | None = None,
        doze_after: float = 120,
        sleep_after: float = 1800,
        on_battery: str = "wait",
        battery: Callable[[], bool | None] = lambda: None,
        journal: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        grace: float | None = None,
        power_poll: float = 30,
        yield_poll: float = 0.25,
        yield_most: float = 60.0,
    ) -> None:
        self._resources = dict(resources or {})
        self._power = power
        self.doze_after, self.sleep_after, self.on_battery = doze_after, sleep_after, on_battery
        self._battery = battery
        self._journal = journal
        self._clock, self._wall = clock, wall
        self._grace = doze_after if grace is None else grace
        self._power_poll = power_poll
        self._yield_poll, self._yield_most = yield_poll, yield_most
        self._talking_until = 0.0
        self._lock = threading.RLock()
        self._apply = threading.Lock()
        self._closed = threading.Event()
        self._quiet_since = clock() - doze_after
        self._last_interaction: float | None = None
        self._last_work_end: float | None = None
        self._tasks: Counter[str] = Counter()
        self._waiting: Counter[str] = Counter()
        self._holds: Counter[str] = Counter()
        self._leases: dict[str, float] = {}
        self._why = "the voice server started"
        self._asked: str | None = None
        self._reported: dict[str, str] = {}
        self._transitions: deque[Transition] = deque(maxlen=20)
        self._state, self._since = "off", wall()
        self._record("off", DOZING, self._why)

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    # What happens ---------------------------------------------------------------------------------------------------
    def interaction(self, source: str = "voice") -> str:
        """The owner asked for something (a request, speech, a paired device): Qwen is awake."""
        return self._wake(f"a request ({source})")

    def wake(self, source: str = "voice") -> str:
        """The Wake button, the wake phrase, or ``assistant wake``."""
        return self._wake(f"woken ({source})")

    def sleep(self, source: str = "voice", *, full: bool = False) -> str:
        """End the conversation now: doze, or sleep fully. Work that runs carries on, and holds keep what they hold."""
        with self._lock:
            now = self._clock()
            self._last_interaction = self._last_work_end = None
            self._quiet_since = now - self.doze_after - (self.sleep_after if full else 0.0)
            self._asked = f"you asked me to {'sleep' if full else 'doze'} ({source})"
        return self.tick()

    def talking(self) -> bool:
        """Whether the owner is in the middle of a conversation turn: speaking, or hearing Qwen's reply (Q-CONV5)."""
        with self._lock:
            return self._clock() < self._talking_until

    def talk_for(self, seconds: float) -> None:
        """Qwen's reply plays for ``seconds``; the turn lasts that long, and a little after for the owner's answer."""
        with self._lock:
            self._talking_until = max(self._talking_until, self._clock() + seconds + TALKING)

    @contextmanager
    def work(self, name: str, *, heavy: bool = True) -> Iterator[None]:
        """Background work (a task): Qwen is working while it runs; heavy work first waits for power if it must, and
        its model calls give way while the owner is talking (Q-CONV5)."""
        if heavy:
            self._wait_for_power(name)
        was = getattr(_THREAD, "background", False)
        _THREAD.background = True
        with self._lock:
            self._tasks[name] += 1
            self._asked = None
        self.tick()
        try:
            yield
        finally:
            _THREAD.background = was
            with self._lock:
                self._tasks[name] -= 1
                if self._tasks[name] <= 0:
                    del self._tasks[name]
                self._last_work_end = self._clock()
            self.tick()

    @contextmanager
    def hold(self, name: str, *, timeout: float = 240) -> Iterator[None]:
        """Keep ``name`` running for the block (starting it and waiting until it's ready), and briefly after."""
        if getattr(_THREAD, "background", False):
            self._give_way()
        resource = self._resources.get(name)
        if resource is None:
            yield
            return
        with self._lock:
            self._holds[name] += 1
        ready = False
        try:
            self.tick()
            if not resource.ready(timeout):
                raise ResourceError(resource.problem or f"{LABELS.get(name, name).capitalize()} didn't become ready "
                                                         f"within {timeout:.0f} seconds.")
            ready = True
            yield
        finally:
            with self._lock:
                self._holds[name] -= 1
                if self._holds[name] <= 0:
                    del self._holds[name]
                if ready:
                    self._leases[name] = max(self._leases.get(name, 0.0), self._clock() + self._grace)
            self.tick()

    def lease(self, name: str, seconds: float, *, timeout: float = 240) -> None:
        """Keep ``name`` running for ``seconds`` (for another process on the Mac), once it's ready."""
        resource = self._resources.get(name)
        if resource is None:
            return
        with self._lock:
            self._leases[name] = max(self._leases.get(name, 0.0), self._clock() + seconds)
        self.tick()
        if not resource.ready(timeout):
            raise ResourceError(resource.problem or f"{LABELS.get(name, name).capitalize()} didn't become ready "
                                                     f"within {timeout:.0f} seconds.", status=503)

    # Applying it ----------------------------------------------------------------------------------------------------
    def tick(self) -> str:
        """Apply the state: start what it needs and stop what it doesn't. Returns the state."""
        with self._apply:
            running = {name for name, resource in self._resources.items() if _safe(resource.running, False)}
            held = self._power is not None and _safe(self._power.running, False)
            with self._lock:
                now = self._clock()
                self._leases = {name: until for name, until in self._leases.items() if until > now}
                state, why = self._derive(now)
                if state != self._state:
                    self._record(self._state, state, why)
                want = self._wanted(state, running)
                power = bool(self._tasks) or self._busy()
            for name, resource in self._resources.items():
                if name in want and name not in running:
                    self._change(resource, start=True)
                elif name not in want and name in running and not resource.external:
                    self._change(resource, start=False)
            if self._power is not None and power != held:
                self._change(self._power, start=power)
            return state

    def run(self, stopping: threading.Event, interval: float = 2.0) -> None:
        """Tick every ``interval`` seconds until ``stopping`` is set (the voice server's lifecycle thread)."""
        while not stopping.wait(interval):
            try:
                self.tick()
            except Exception:
                log.exception("The lifecycle's check failed; it tries again in %g seconds.", interval)

    def close(self) -> None:
        """Stop the servers this lifecycle started, and the power assertion (the voice server is stopping)."""
        self._closed.set()
        with self._apply:
            for resource in [*self._resources.values(), *([self._power] if self._power else [])]:
                if (getattr(resource, "stop_on_close", True) and not resource.external
                        and _safe(resource.running, False)):
                    self._change(resource, start=False)

    def snapshot(self) -> dict[str, Any]:
        resources = {name: {"running": _safe(resource.running, False), "external": bool(resource.external),
                            "problem": str(resource.problem or "")} for name, resource in self._resources.items()}
        held = self._power is not None and _safe(self._power.running, False)
        battery = _safe(self._battery, None)
        with self._lock:
            return {
                "state": self._state, "since": self._since.isoformat(timespec="seconds"),
                "why": self._transitions[-1].why if self._transitions else "",
                "tasks": sorted(self._tasks.elements()), "waiting_for_power": sorted(self._waiting.elements()),
                "resources": resources, "power": {"held": held, "on_battery": battery},
                "transitions": [asdict(transition) for transition in self._transitions],
            }

    # Inside ---------------------------------------------------------------------------------------------------------
    def _give_way(self) -> None:
        """A background model call waits while the owner is talking, and goes ahead after a minute at most."""
        deadline = self._clock() + self._yield_most
        while self.talking() and self._clock() < deadline and not self._closed.is_set():
            self._closed.wait(self._yield_poll)

    def _wake(self, why: str) -> str:
        with self._lock:
            self._talking_until = max(self._talking_until, self._clock() + TALKING)
            self._last_interaction = self._clock()
            self._why, self._asked = why, None
        return self.tick()

    def _busy(self) -> bool:
        return any(count > 0 for count in self._holds.values()) or bool(self._leases)

    def _derive(self, now: float) -> tuple[str, str]:
        if self._last_interaction is not None and now - self._last_interaction < self.doze_after:
            return AWAKE, self._why
        if self._tasks:
            return WORKING, f"working on {', '.join(sorted(self._tasks))}"
        if self._busy():
            return WORKING, "a model is in use in the background"
        moments = [moment for moment in (self._quiet_since, self._last_interaction, self._last_work_end)
                   if moment is not None]
        quiet = max(moments)
        idle = now - quiet
        if self._last_work_end is not None and quiet == self._last_work_end and idle < self.doze_after:
            return WORKING, "finishing up after work"
        if idle < self.doze_after + self.sleep_after:
            return DOZING, self._asked or f"{_minutes(self.doze_after)} without a conversation or a task"
        return ASLEEP, self._asked or f"{_minutes(self.doze_after + self.sleep_after)} without a conversation or a task"

    def _wanted(self, state: str, running: set[str]) -> set[str]:
        want = {name for name, count in self._holds.items() if count > 0} | set(self._leases)
        if state == AWAKE:
            want |= AWAKE_NEEDS
        elif state == WORKING:
            want |= WORK_NEEDS
        if state != ASLEEP:
            want |= running & KEPT
        return want & set(self._resources)

    def _wait_for_power(self, name: str) -> None:
        if self.on_battery == "allow":
            return
        counted = False
        try:
            while _safe(self._battery, None) is True and not self._closed.is_set():
                if not counted:
                    with self._lock:
                        self._waiting[name] += 1
                    counted = True
                    log.info("%s waits for the Mac to be on power (lifecycle.on_battery: wait).", name)
                self._closed.wait(self._power_poll)
        finally:
            if counted:
                with self._lock:
                    self._waiting[name] -= 1
                    if self._waiting[name] <= 0:
                        del self._waiting[name]

    def _change(self, resource: Resource, *, start: bool) -> None:
        label = LABELS.get(resource.name, resource.name)
        try:
            (resource.start if start else resource.stop)()
        except Exception:
            log.exception("Couldn't %s %s.", "start" if start else "stop", label)
            return
        if start and not _safe(resource.running, False):
            problem = resource.problem or f"{label.capitalize()} didn't start."
            if self._reported.get(resource.name) != problem:
                self._reported[resource.name] = problem
                log.warning("%s", problem)
            return
        self._reported.pop(resource.name, None)
        with self._lock:
            self._write({"event": "started" if start else "stopped", "resource": resource.name,
                         "at": self._wall().isoformat(timespec="seconds")})

    def _record(self, before: str, after: str, why: str) -> None:
        moment = self._wall()
        self._state, self._since = after, moment
        transition = Transition(moment.isoformat(timespec="seconds"), before, after, why)
        self._transitions.append(transition)
        log.info("Lifecycle: %s to %s (%s).", before, after, why)
        self._write({"event": "transition", "at": transition.at, "from": before, "to": after, "why": why})

    def _write(self, entry: dict[str, Any]) -> None:
        if self._journal is None:
            return
        try:
            self._journal.parent.mkdir(parents=True, exist_ok=True)
            with self._journal.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry) + "\n")
            if self._journal.stat().st_size > JOURNAL_BYTES:
                kept = self._journal.read_text(encoding="utf-8").splitlines()[-JOURNAL_LINES:]
                write_atomic(self._journal, "\n".join(kept) + "\n")
        except OSError:
            log.warning("Couldn't write to %s.", self._journal, exc_info=True)


class RemoteLifecycle:
    """The voice server's lifecycle, from another process on this Mac (its port and token are in data/voice.json)."""

    def __init__(self, state_path: Path, *, timeout: float = 300) -> None:
        self.state_path = Path(state_path)
        self.timeout = timeout

    def snapshot(self) -> dict[str, Any] | None:
        """The running server's lifecycle, or ``None`` when no voice server is running."""
        return self._call("GET", "/api/lifecycle", timeout=10)

    def act(self, action: str, **extra: Any) -> dict[str, Any] | None:
        """``wake`` (with ``listen=True``, the window on the Mac listens), ``doze``, or ``sleep``; ``None`` when no
        voice server is running."""
        return self._call("POST", "/api/lifecycle", {"action": action, **extra}, timeout=30)

    def speaking(self) -> bool:
        """Whether Qwen is speaking now (the wake listener ignores the phrase meanwhile); False with no server."""
        try:
            state = self._call("GET", "/api/state", timeout=5)
        except ResourceError:
            return False
        return bool(state and state.get("speaking"))

    @contextmanager
    def hold(self, name: str = "local") -> Iterator[None]:
        """Ask the server to start ``name`` and keep it a while (decision 131); with no server, use what runs."""
        try:
            self._call("POST", "/api/lifecycle/need", {"resource": name}, timeout=self.timeout)
        except ResourceError as exc:
            if exc.status in (500, 503):
                raise
            log.debug("The voice server didn't take the request for %s (%s); carrying on.", name, exc)
        yield

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None, *,
              timeout: float) -> dict[str, Any] | None:
        state = read_json(self.state_path, None)
        if not isinstance(state, dict) or not state.get("token") or not state.get("port"):
            return None
        url = f"http://127.0.0.1:{int(state['port'])}{path}"
        headers = {"X-Assistant-Token": str(state["token"])}
        try:
            if method == "GET":
                response = net.request("GET", url, timeout=timeout, headers=headers)
            else:
                response = net.post_json(url, body or {}, timeout=timeout, headers=headers)
        except net.NetError:
            return None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status >= 400:
            message = data.get("error") if isinstance(data, dict) else None
            raise ResourceError(str(message or f"The voice server answered {response.status}."),
                                status=response.status)
        return data if isinstance(data, dict) else {}


def describe(snapshot: Mapping[str, Any]) -> str:
    """The snapshot in a few plain lines, for ``assistant status``."""
    lines = [f"Qwen is {snapshot.get('state', 'unknown')} (since {_clock(snapshot.get('since'))}: "
             f"{snapshot.get('why') or 'no reason given'})."]
    resources: Mapping[str, Mapping[str, Any]] = snapshot.get("resources") or {}
    running = [LABELS.get(name, name) for name, info in resources.items() if info.get("running")]
    stopped = [LABELS.get(name, name) for name, info in resources.items() if not info.get("running")]
    if running:
        lines.append(f"Running: {', '.join(running)}.")
    if stopped:
        lines.append(f"Stopped: {', '.join(stopped)}.")
    for name, info in resources.items():
        if info.get("problem"):
            lines.append(f"{LABELS.get(name, name).capitalize()}: {info['problem']}")
    if snapshot.get("tasks"):
        lines.append(f"Working on: {', '.join(snapshot['tasks'])}.")
    if snapshot.get("waiting_for_power"):
        lines.append(f"Waiting for power: {', '.join(snapshot['waiting_for_power'])}.")
    if (snapshot.get("power") or {}).get("held"):
        lines.append("Keeping the Mac awake while work runs.")
    transitions = snapshot.get("transitions") or []
    if transitions:
        lines.append("Recently:")
        lines += [f"  {_clock(item.get('at'))} {item.get('before')} to {item.get('after')}: {item.get('why')}"
                  for item in transitions[-5:]]
    return "\n".join(lines)


def _safe[D](call: Callable[[], D], default: D) -> D:
    try:
        return call()
    except Exception:
        log.exception("A lifecycle check failed.")
        return default


def _minutes(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:g} seconds"
    minutes = round(seconds / 60)
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _clock(stamp: Any) -> str:
    try:
        return datetime.fromisoformat(str(stamp)).astimezone().strftime("%H:%M")
    except ValueError:
        return "?"
