"""Which model cores are loaded, given the Mac's memory (decision 4 in docs/DESIGN.md).

On a 64 GB Mac the three cores don't fit together (about 24 + 18.5 + 26.5 GB against a 46 GB budget), so they share:

- While you're talking (presence ``awake``), the brain is loaded and nothing evicts it. Background work uses what's
  left: the orchestrator fits beside the brain; the coder doesn't, so coding waits for the conversation to end,
  as background work always does while you talk.
- When Qwen dozes, the brain is unloaded once idle, and the orchestrator and coder fit together, so background work
  runs without swapping.
- When you wake Qwen mid-task, the brain takes priority: idle models are unloaded first; if that isn't enough, the
  background leases are preempted (their requests are cancelled and retried later), then their models unloaded.

Guarantees:
- A lease is held for every request in flight; a model with a lease is never unloaded except by preemption, which
  only an ``urgent`` request (the conversation) can cause, and only of ``preemptible`` leases.
- Sizes are the larger of the setting's estimate and what was measured (memory.py), so the budget only tightens.
- At critical memory pressure nothing new loads without first unloading something.
- One load at a time; loading and unloading happen outside the lock, so status stays readable.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import memory
from .catalog import ROLES, Spec

log = logging.getLogger(__name__)


class Server(Protocol):
    problem: str

    @property
    def pid(self) -> int | None: ...

    def running(self) -> bool: ...

    def start(self, ready_timeout: float = ...) -> None: ...

    def stop(self) -> None: ...


class ModelBusy(RuntimeError):
    """The model couldn't be loaded in time (memory taken by work that can't be interrupted, or a stop)."""


@dataclass(eq=False)
class Lease:
    role: str
    purpose: str
    preemptible: bool
    cancel: threading.Event = field(default_factory=threading.Event)

    @property
    def preempted(self) -> bool:
        return self.cancel.is_set()


class Scheduler:
    idle_unload = 600.0
    brain_doze_grace = 30.0
    measure_every = 60.0

    def __init__(self, specs: Mapping[str, Spec], servers: Mapping[str, Server], *, budget_gb: float,
                 observed: memory.Observed | None = None, pressure: Callable[[], int] = memory.pressure,
                 resident: Callable[[int], float | None] = memory.resident_gb,
                 clock: Callable[[], float] = time.monotonic, presence: str = "dozing") -> None:
        self.specs, self.servers = dict(specs), dict(servers)
        self.budget_gb = budget_gb
        self._observed, self._pressure, self._resident, self._clock = observed, pressure, resident, clock
        self.presence = presence
        self._cv = threading.Condition()
        self._loaded: set[str] = {role for role, server in self.servers.items() if server.running()}
        self._loading: str | None = None
        self._unloading: set[str] = set()
        self._leases: dict[str, list[Lease]] = {role: [] for role in self.specs}
        self._last_used: dict[str, float] = {role: clock() for role in self.specs}
        self._measured: dict[str, float] = {}
        self._presence_since = clock()
        self.problems: dict[str, str] = {}
        # Decision 51: how long each role may sit idle before it's unloaded (``idle_unload`` for the rest), and
        # whether something still needs a role though it's idle (a project running keeps Glimmer).
        self.idle_after: dict[str, float] = {}
        self.keep: Callable[[str], bool] | None = None

    # Sizes ----------------------------------------------------------------------------------------------------------
    def size(self, role: str) -> float:
        seen = self._observed.get(role) if self._observed is not None else 0.0
        return max(self.specs[role].estimate_gb, seen)

    def used_gb(self) -> float:
        return sum(self.size(role) for role in self._loaded)

    # Leases ---------------------------------------------------------------------------------------------------------
    @contextmanager
    def hold(self, role: str, **options: Any) -> Iterator[Lease]:
        lease = self.acquire(role, **options)
        try:
            yield lease
        finally:
            self.release(lease)

    def acquire(self, role: str, *, purpose: str = "", preemptible: bool = True, urgent: bool = False,
                timeout: float | None = None, stop: threading.Event | None = None) -> Lease:
        """A lease on ``role``'s model, loading it first if needed (and unloading others to make room)."""
        if role not in self.specs:
            raise KeyError(role)
        deadline = None if timeout is None else self._clock() + timeout
        with self._cv:
            while True:
                if stop is not None and stop.is_set():
                    raise ModelBusy("Stopped while waiting for a model.")
                if role in self._loaded and self._loading != role:
                    return self._lease(role, purpose, preemptible)
                if self._loading is None:
                    plan = self._plan(role, urgent=urgent)
                    if plan is not None:
                        self._loading = role
                        for victim in plan:
                            self._loaded.discard(victim)
                            self._unloading.add(victim)
                        break
                    if urgent:
                        self._preempt_for(role)
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    raise ModelBusy(f"The {self.specs[role].title} couldn't be loaded in time; other work held the "
                                    "memory it needs.")
                self._cv.wait(0.5 if remaining is None else min(0.5, remaining))
        return self._load(role, plan, purpose, preemptible)

    def release(self, lease: Lease) -> None:
        with self._cv:
            leases = self._leases.get(lease.role, [])
            if lease in leases:
                leases.remove(lease)
            self._last_used[lease.role] = self._clock()
            self._cv.notify_all()
        self._measure(lease.role)

    # Presence and housekeeping ----------------------------------------------------------------------------------
    def set_presence(self, state: str) -> None:
        with self._cv:
            if state != self.presence:
                self.presence, self._presence_since = state, self._clock()
            self._cv.notify_all()

    def tick(self) -> list[str]:
        """Unload what nobody needs: idle models after ``idle_unload``, and the brain soon after Qwen dozes."""
        now = self._clock()
        victims: list[str] = []
        with self._cv:
            if self._loading is not None:
                return []
            for role in sorted(self._loaded):
                if self._leases[role]:
                    continue
                idle = now - self._last_used[role]
                away = self.presence != "awake" and now - self._presence_since >= self.brain_doze_grace
                if role != "brain" and self._kept(role):
                    continue
                limit = self.idle_after.get(role, self.idle_unload)
                if idle >= limit or (role == "brain" and away and idle >= self.brain_doze_grace):
                    victims.append(role)
            self._loaded.difference_update(victims)
        for role in victims:
            log.info("Unloading the %s; nothing has used it lately.", self.specs[role].title)
            self.servers[role].stop()
        if victims:
            with self._cv:
                self._cv.notify_all()
        return victims

    def _kept(self, role: str) -> bool:
        try:
            return bool(self.keep(role)) if self.keep is not None else False
        except Exception:
            log.exception("Asking whether the %s is still needed failed; it may unload.", role)
            return False

    def unload_all(self) -> None:
        with self._cv:
            roles = list(self._loaded)
            self._loaded.clear()
        for role in roles:
            self.servers[role].stop()

    def status(self) -> dict[str, Any]:
        with self._cv:
            roles = {}
            for role in self.specs:
                state = ("loading" if self._loading == role else "unloading" if role in self._unloading
                         else "loaded" if role in self._loaded else "unloaded")
                server = self.servers[role]
                roles[role] = {"state": state, "in_use": len(self._leases[role]), "size_gb": round(self.size(role), 1),
                               "title": self.specs[role].title, "engine": str(getattr(server, "engine", "") or ""),
                               "problem": self.problems.get(role, "") or getattr(server, "problem", "")}
            return {"presence": self.presence, "budget_gb": self.budget_gb, "used_gb": round(self.used_gb(), 1),
                    "roles": roles}

    # Inside ---------------------------------------------------------------------------------------------------------
    def _lease(self, role: str, purpose: str, preemptible: bool) -> Lease:
        lease = Lease(role, purpose, preemptible)
        self._leases[role].append(lease)
        self._last_used[role] = self._clock()
        return lease

    def _evictable(self, role: str, *, urgent: bool) -> bool:
        return not (role == "brain" and self.presence == "awake" and not urgent)

    def _plan(self, role: str, *, urgent: bool) -> list[str] | None:
        """The idle models to unload so ``role`` fits, or ``None`` when it can't fit now.

        At critical memory pressure, background loads may only swap (what's unloaded must make up what's loaded),
        while the conversation unloads everything idle and then loads if the budget allows: a person is waiting.
        """
        need = self.size(role)
        loaded = [r for r in self._loaded if r != role]
        idle = [r for r in loaded if not self._leases[r] and self._evictable(r, urgent=urgent)]
        idle.sort(key=lambda r: (r == "brain", self._last_used[r]))
        if self._pressure() >= memory.CRITICAL:
            freed = sum(self.size(r) for r in idle)
            kept = sum(self.size(r) for r in loaded if r not in idle)
            if urgent:
                return idle if need <= self.budget_gb - kept or not kept else None
            return idle if idle and need <= freed else None
        free = self.budget_gb - sum(self.size(r) for r in loaded)
        if need <= free:
            return []
        if not loaded:
            log.warning("The %s needs %.1f GB, more than the %.1f GB budget; loading it alone.",
                        self.specs[role].title, need, self.budget_gb)
            return []
        plan: list[str] = []
        for victim in idle:
            plan.append(victim)
            free += self.size(victim)
            if need <= free:
                return plan
        return None

    def _preempt_for(self, role: str) -> None:
        for other in self._loaded:
            if other == role:
                continue
            for lease in self._leases[other]:
                if lease.preemptible and not lease.cancel.is_set():
                    log.info("Pausing %s's request (%s) so the %s can load.", other, lease.purpose or "work",
                             self.specs[role].title)
                    lease.cancel.set()

    def _load(self, role: str, plan: list[str], purpose: str, preemptible: bool) -> Lease:
        try:
            for victim in plan:
                log.info("Unloading the %s to make room for the %s.", self.specs[victim].title,
                         self.specs[role].title)
                self.servers[victim].stop()
                with self._cv:
                    self._unloading.discard(victim)
            self.servers[role].start()
        except Exception as exc:
            with self._cv:
                self._loading = None
                self._unloading.difference_update(plan)
                self.problems[role] = str(exc)
                self._cv.notify_all()
            raise ModelBusy(str(exc)) from exc
        with self._cv:
            self._loaded.add(role)
            self._loading = None
            self.problems.pop(role, None)
            lease = self._lease(role, purpose, preemptible)
            self._cv.notify_all()
        return lease

    def _measure(self, role: str) -> None:
        if self._observed is None or self._clock() - self._measured.get(role, -1e9) < self.measure_every:
            return
        self._measured[role] = self._clock()
        pid = self.servers[role].pid
        size = self._resident(pid) if pid else None
        if size:
            self._observed.record(role, size)


def run_housekeeping(scheduler: Scheduler, stop: threading.Event, every: float = 15.0) -> threading.Thread:
    def loop() -> None:
        while not stop.wait(every):
            try:
                scheduler.tick()
            except Exception:
                log.exception("Model housekeeping failed; it carries on.")

    thread = threading.Thread(target=loop, name="model-housekeeping", daemon=True)
    thread.start()
    return thread


__all__ = ["ROLES", "Lease", "ModelBusy", "Scheduler", "run_housekeeping"]
