"""What each output of an instrument last read, kept on its ``UnitState``.

A reading that isn't exactly "on" or "off" is unknown. The snapshot and ``turned_on_by``
are replaced, never changed, so a reader on another thread never sees half a change.
"""

from collections.abc import Iterable, Mapping

from beamfind.instruments.base import OutputState, ToolError, live_in
from beamfind.service_timer import TimerBook
from beamfind.words import listed
from beamfind.workers import UnitState


def store(
    state: UnitState,
    outputs: Iterable[str],
    readings: Mapping[str, OutputState],
    timer: TimerBook | None,
    observed: float,
    *,
    whole: bool = False,
    details: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, str]:
    """Store fresh readings as the snapshot, each with its ``details``. With ``whole``,
    every output not in ``readings`` becomes unknown; otherwise it keeps its last
    reading on this connection, under the new time. So the first read once the panel
    may have been used must be of every output, or ``whole``: an off from before would
    pass for one read since. One that is off leaves ``turned_on_by``.

    Returns the timer's operation for each output that is on with one pending. The
    class decides whether it goes before an operation already in ``turned_on_by``."""
    kept = state.snapshot if isinstance(state.snapshot, dict) and not whole else None
    fresh = {"channels": {name: {"live": live} for name, live in readings.items()}}
    channels, timed, owners = {}, {}, dict(state.turned_on_by)
    for name in outputs:
        live = live_in(fresh if name in readings else kept, name)
        pending = timer.pending_op(name) if timer else None
        timer_on = timer.turns_off(name) if timer else None
        extra = (details or {}).get(name, {})
        channels[name] = {"live": live, "timer_on": timer_on, **extra}
        if live == "off":
            owners.pop(name, None)
        elif live == "on" and pending is not None:
            timed[name] = pending
    state.snapshot = {"observed_at": observed, "channels": channels}
    state.snapshot_at = observed
    state.read_outputs(readings)  # never the ones that were kept
    state.turned_on_by = owners
    return timed


def refresh_timers(state: UnitState, timer: TimerBook | None) -> None:
    """A commit or verified OFF can change a timer after the last reading.
    Keep that reading and its time, including an unknown after a fault."""
    snapshot = state.snapshot
    if timer is None or snapshot is None:
        return
    channels = {
        name: {**entry, "timer_on": timer.turns_off(name)}
        for name, entry in snapshot["channels"].items()
    }
    state.snapshot = {**snapshot, "channels": channels}


def not_off(readings: Mapping[str, OutputState]) -> list[str]:
    """A line for each output that these fresh readings don't have as off."""
    return [
        f"{name} reads " + ("on" if live == "on" else "unknown (not read off)")
        for name, live in readings.items()
        if live != "off"
    ]


def not_idle(
    state: UnitState, outputs: Iterable[str], *, trust_off: bool
) -> dict[str, OutputState]:
    """What each output that keeps the instrument busy last read: on, unknown, or an off
    that isn't trusted. While it is unreachable the idle check goes by ``maybe_on``."""
    snapshot = state.snapshot if isinstance(state.snapshot, dict) else None
    last = {} if state.unreachable else {n: live_in(snapshot, n) for n in outputs}
    return {n: live for n, live in last.items() if live != "off" or not trust_off}


def went_first(timer: TimerBook | None, outputs: Iterable[str]) -> str:
    """What came before a call that gave way (``SequenceContext.optional_io``)."""
    views = {output: timer.view(output) for output in outputs if timer}
    due = [output for output, view in views.items() if view and view["overdue"]]
    return f"{listed(due)}'s timer came due" if due else "A turn-off went first"


def gave_way(first: str, unit: str, what: str) -> ToolError:
    """The error of a call that gave way, with what ``went_first``."""
    return ToolError(
        f"{first}, so this {what} of {unit} stopped.",
        unit=unit,
        next_step=f"Once it has finished, call {unit}_status.",
    )
