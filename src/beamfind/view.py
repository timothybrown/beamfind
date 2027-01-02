"""What the door shows of the bench (``door.py``): ``bench_view``, as plain JSON data.

It's made from what the service has in memory and nothing else. It sends nothing, reads no
file, waits for no lock that a disk write can hold, and leaves each connection's notes for
Claude. What it can't tell at once is unknown.

- On and off come from the snapshot. An output is ``on``, ``last_read_off`` or ``unknown``,
  and never plain "off": nearly every panel has a key that takes it back, and Beamfind hears
  of that only at its next call. Values come from ``Kept``, each with when it was read.
- ``bench.word`` is the first of these that fits: ``on``, ``unknown``, ``answering_off``
  (all that could be read was last read off, but an instrument with outputs can't be
  reached), ``last_read_off``. One that can't be reached, and that Beamfind doesn't know to
  have been on, is named in ``not_reached`` and doesn't count as unknown, since it's mostly
  just switched off. One that nothing has tried yet, or that Beamfind left on or that
  went quiet with an output on, is unknown.
- Each field is chosen here by name, and none is an instrument's serial number. Texts that
  may quote one, such as why an identity check failed, are left out.
"""

import math
from operator import itemgetter
from typing import Any

from beamfind import __version__
from beamfind.app import App
from beamfind.bench_tools import (
    LeaseInfo,
    UnitStatus,
    _panel_outputs,
    _unit_status,
)
from beamfind.instruments.base import Driver
from beamfind.scope.driver import DigitalScope
from beamfind.service_timer import TimerBook


def bench_view(app: App, started: float) -> dict[str, Any]:
    """The bench as it is now. ``started`` is the service's start, on the wall clock."""
    assert app.leases is not None
    held, taken_back = app.leases.try_snapshot(), app.leases.try_taken_back_snapshot()
    leases = {entry["unit"]: LeaseInfo.model_validate(entry) for entry in held or ()}
    grants = app.arming.snapshot()
    now = app.wall()
    bench: dict[str, Any] = {
        "word": "last_read_off",
        "on": [],
        "unknown": [],
        "not_reached": [],
        "cannot_switch": [],
        "voltage_left": [],
    }
    instruments = []
    for name in sorted(app.workers):
        driver, state = app.drivers[name], app.workers[name].state
        quiet = (
            state.unreachable
            and not (state.maybe_on or state.left_on)
            and not ((book := app.timer_book(name)) and book.busy_reasons(stops=False))
        )
        unit = _unit_status(app, name, leases, taken_back)
        for output in driver.unused_outputs(unit.snapshot):
            unit.outputs.pop(output, None)
        for output, live in unit.outputs.items():
            own = _own_timer(app, unit, output) if live == "on" else None
            if own and own[0] <= now:  # and nobody told Beamfind
                unit.outputs[output] = "unknown"
        locked = driver.local_key is not None
        if locked or driver.output_bearing:
            known = taken_back is not None
            _panel_outputs(unit, locked=locked, takeover_known=known, old_on="on")
        for output, live in unit.outputs.items():
            if live == "off":
                unit.outputs[output] = "last_read_off"
        if quiet:
            bench["not_reached"].append(name)
        for output, live in unit.outputs.items():
            if live in ("on", "unknown") and not quiet:
                bench[live].append([name, output])
        bench["cannot_switch"] += [[name, *entry] for entry in always_live(driver)]
        for output, text in unit.voltages.items():
            bench["voltage_left"].append([name, output, text])
        instruments.append(
            {
                "name": name,
                "kind": driver.kind,
                "model": unit.model,
                "display": driver.display,
                "health": unit.health,
                "running": unit.busy,
                "holder": unit.lease
                and {"by": unit.lease.label, "until": unit.lease.until_epoch},
                "panel_stop": driver.panel_stop(),
                "outputs": [
                    _output(app, unit, output, grants, now) for output in unit.outputs
                ],
                "readings": _readings(app, unit),
                "picture_at": (shot := app.kept.picture(name)) and shot.taken,
            }
        )
    states = {o["state"] for unit in instruments for o in unit["outputs"]}
    if bench["on"] or bench["unknown"]:
        bench["word"] = "on" if bench["on"] else "unknown"
    elif "unknown" in states:  # of one that can't be reached
        bench["word"] = "answering_off"
    return {
        "time": now,
        "version": __version__,
        "started": started,
        "holders_known": held is not None,
        "bench": bench,
        "instruments": instruments,
    }


def _output(
    app: App, unit: UnitStatus, output: str, grants: list[dict], now: float
) -> dict[str, Any]:
    state = app.workers[unit.name].state
    approval = state.approvals.get(state.turned_on_by.get(output, ""))
    book = app.timer_book(unit.name)
    timer = None
    if book and (due := timer_of(book, output)):
        left = due["seconds_left"]
        timer = {"off_at": now + left, "overdue": due["overdue"], "by": "beamfind"}
    elif unit.outputs[output] == "on" and (own := _own_timer(app, unit, output)):
        # Without a time if that isn't known.
        off_at = own[0] if own[1] else None
        timer = {"off_at": off_at, "overdue": False, "by": "instrument"}
    return {
        "name": output,
        "state": unit.outputs[output],
        "read_at": unit.observed_at,
        "timer": timer,
        "no_timer": output in unit.no_timer,
        "approved_by": approval
        and {"by": approval.label, "route": approval.route, "at": approval.at},
        "may_turn_on": [
            {"by": grant["label"], "seconds_left": grant["seconds_left"]}
            for grant in grants
            if output in grant["envelope"].get(unit.name, {})
        ],
        "wired_to": app.drivers[unit.name].unit.wiring.get(output),
    }


def always_live(driver: Driver) -> list[tuple[str | None, str]]:
    """Each output that no stop reaches or that can't be read: its name, if the driver gives
    one, and what it is. A scope names its own, such as the signal for its probes."""
    named = driver.fixed_outputs()
    more = driver.outputs_inventory() if isinstance(driver, DigitalScope) else ()
    return [*named.items(), *((None, one) for one in more if one not in named.values())]


def timer_of(book: TimerBook, output: str) -> dict | None:
    """When Beamfind turns it off. With one switch for all, that's when the first is due."""
    names = book.channels if book.one_switch else [output]
    due = [view for name in names if (view := book.view(name))]
    return min(due, key=itemgetter("seconds_left"), default=None)


def _own_timer(app: App, unit: UnitStatus, output: str) -> tuple[float, bool] | None:
    """When the instrument's own timer has turned an output off, and whether that's known to
    a second. It counts from a moment after the approval. Without one, as for a turn-on
    from before a restart, it's over at the latest that long after the reading."""
    state = app.workers[unit.name].state
    approval = state.approvals.get(state.turned_on_by.get(output, ""))
    channel = ((unit.snapshot or {}).get("channels") or {}).get(output, {})
    seconds, read = channel.get("timer_s"), unit.observed_at
    if not channel.get("timer_on") or seconds is None or read is None:
        return None
    return (approval.at if approval else read) + seconds, approval is not None


def _readings(app: App, unit: UnitStatus) -> list[dict[str, Any]]:
    """What the newest result says that still counts and has something to show. An output
    that's unknown, or isn't there in this mode, has none."""
    known = {None} | {o for o, live in unit.outputs.items() if live != "unknown"}
    kept = app.kept.current(unit.name, app.workers[unit.name].state)
    for result in sorted(kept.values(), key=lambda r: r._mark.number, reverse=True):
        if shown := app.drivers[unit.name].to_show(result):
            return [
                {
                    "name": one.name,
                    "output": one.output,
                    "value": _finite(one.value),
                    "unit": one.unit,
                    "resolution": one.resolution,
                    "text": one.text,
                    "read_at": one.read_at or result._mark.began,
                    "may_be_older": one.may_be_older,
                }
                for one in shown
                if one.output in known
            ]
    return []


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None
