"""Read now: what somebody at a page asks for through the door (``door.py``).

One ask reads every instrument that's free, once, and comes back at once with which reading
has started and why another hasn't. The values come with the next view (``Kept``).

- **Claude comes first.** An instrument that a session holds or is calling is left alone. So is
  everything behind a GPIB adapter where a session called one in the last ``QUIET_S``: a
  reading that doesn't come can keep the bus for a quarter of a minute.
- **It takes nothing from Claude.** The readings are the worker's ``LOOK`` items, which leave
  the notes on a new connection and the error list.
- **An instrument that was off is tried**, as the next call would, but only by an ask without
  ``repeat``. So is one that nothing but Claude reads.
- **Those behind one adapter take turns**, so the bus is free between them. A stop ends the
  rest of the round.

What to read, and whether it's harmless, is each class's (``Driver.watch_read``).
"""

import asyncio
import logging
import math
from collections.abc import Callable

from beamfind.app import App
from beamfind.instruments.base import Driver
from beamfind.setup_tools import on_usb
from beamfind.transports.base import NothingHeard
from beamfind.workers import (
    LOOK,
    Health,
    InstrumentWorker,
)

log = logging.getLogger(__name__)

QUIET_S = 60.0
READ_S = 60.0
READ = "read"
LOOK_S = 2.0


class ReadNow:
    def __init__(self, app: App) -> None:
        self._app = app
        self._tasks: set[asyncio.Task[None]] = set()
        self._started: set[str] = set()  # being read, or waiting for its turn
        # What came of each one's last reading, until the next: ``READ``, why it failed, or
        # nothing if none was due.
        self._came: dict[str, str] = {}

    def ask(self, *, repeat: bool) -> dict[str, dict]:
        why = {name: self._why_not(name, repeat) for name in sorted(self._app.workers)}
        turns: dict[str, list[str]] = {}
        for name, reason in why.items():
            if reason is None and name not in self._started:
                worker = self._app.workers[name]
                turn = worker.unit.address if _shares_bus(worker) else name
                turns.setdefault(turn or name, []).append(name)
        for names in turns.values():
            self._started.update(names)
            task = asyncio.create_task(self._read_all(names))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return {
            name: {"started": reason is None, "why": reason or None}
            for name, reason in why.items()
        }

    def stop(self) -> None:
        for task in self._tasks:
            task.cancel()

    def _why_not(self, name: str, repeat: bool) -> str | None:
        if name in self._started:
            return None
        if (reason := self._left_alone(name)) is not None:
            return reason
        worker, driver = self._app.workers[name], self._app.drivers[name]
        if worker.state.health is not Health.OK:
            return "off" if repeat else None
        if worker.unconfirmed or type(driver).watch_read is Driver.watch_read:
            return "never"
        if not repeat:
            return None
        came = self._came.get(name, "")
        if came in ("failed", "no_reading"):
            return came
        once = "takes_panel" if driver.watch_takes_panel else None
        once = "shares_bus" if _shares_bus(worker) else once
        return once if came == READ or once is None else ""

    def _left_alone(self, name: str) -> str | None:
        """Why nobody but a session may read it now."""
        worker = self._app.workers[name]
        state, hold = worker.state, self._app.try_hold(name)
        if state.health in (Health.QUARANTINED, Health.WEDGED):
            return "fault"
        if hold == "taken_back":
            return "panel"
        if hold != "free" or state.busy or state.queued or self._app.draining:
            return "in_use"
        if not _shares_bus(worker):
            return None
        address = worker.unit.address
        behind = [
            w
            for w in self._app.workers.values()
            if w.unit.link and w.unit.address == address
        ]
        # Nor may a stop have to wait for what may never answer.
        slow = self._app.drivers[name].watch_listens or state.health is not Health.OK
        lit = slow and any(w.state.maybe_on for w in behind)
        return "bus" if lit or any(w.called_within(QUIET_S) for w in behind) else None

    async def _read_all(self, names: list[str]) -> None:
        """One after another. They all count as started until the round ends, so there's
        never a second one on the same bus."""
        stops = {name: self._app.workers[name].state.safe_epoch for name in names}

        def may_go_on(name: str) -> bool:
            stopped = self._app.workers[name].state.safe_epoch != stops[name]
            return not stopped and self._left_alone(name) is None

        try:
            for name in names:
                if not may_go_on(name):  # a session has come meanwhile, or a stop
                    continue
                self._came.pop(name, None)
                try:
                    self._came[name] = await self._read(name, may_go_on)
                except NothingHeard:  # from one that's only listened to
                    self._came[name] = "no_reading"
                except Exception as e:  # noqa: BLE001 - its health says more
                    log.info("%s: couldn't read it now: %s", name, e)
                    if may_go_on(name):  # else it gave way
                        self._came[name] = "failed"
        finally:
            self._started.difference_update(names)

    async def _read(self, name: str, may_go_on: Callable[[str], bool]) -> str:
        """``READ``, or else why there's nothing new to show."""
        app, worker = self._app, self._app.workers[name]
        driver = app.drivers[name]
        if worker.state.health is not Health.OK:
            await worker.ensure_identified(LOOK)
            if worker.unconfirmed or not may_go_on(name):
                return ""
        if (read := driver.watch_read(app)) is None:
            return ""
        result = await worker.submit(
            read, label=LOOK.label, authority=LOOK, writes=False, deadline_s=READ_S
        )
        shown = result.to_show()
        if all(one.value is None and one.text in (None, "no_data") for one in shown):
            return "no_reading"
        app.kept.offer(name, "read_now", result, reads=True)
        return READ


class OnUsb:
    """Which instruments are on USB now and weren't there when they were last tried. It asks
    them nothing: a thread reads sysfs, at most every ``LOOK_S`` and only while somebody looks
    at the bench and one is absent. What it finds comes with the next look."""

    def __init__(self, app: App) -> None:
        self._app = app
        self._there: set[str] = set()
        self._looked, self._task = -math.inf, None

    def names(self) -> set[str]:
        absent = {
            name: worker.state
            for name, worker in self._app.workers.items()
            if worker.state.health is Health.ABSENT
        }
        age = self._app.monotonic() - self._looked
        if absent and age >= LOOK_S and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._look())
        if age > 3 * LOOK_S:
            return set()
        return {name for name in self._there & absent.keys() if absent[name].missing}

    async def _look(self) -> None:
        try:
            there = await asyncio.to_thread(on_usb, self._app)
        except Exception:
            log.exception("couldn't see what's on USB")
            there = {}
        self._looked = self._app.monotonic()
        self._there = {name for name, on in there.items() if on}


def _shares_bus(worker: InstrumentWorker) -> bool:
    """Whether it's behind a network adapter, where others may be too."""
    return bool(worker.unit.address and worker.unit.link)
