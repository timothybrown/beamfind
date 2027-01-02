"""What each output of an instrument last read, kept on its ``UnitState``.

A reading that isn't exactly "on" or "off" is unknown. The snapshot and ``turned_on_by``
are replaced, never changed, so a reader on another thread never sees half a change.
"""

import re
from collections.abc import Iterable, Mapping

from beamfind.instruments.base import OutputState, ToolError, live_in
from beamfind.service_timer import TimerBook
from beamfind.words import clock_or_date, listed
from beamfind.workers import InstrumentWorker, UnitState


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


# What to do about an output that's on and that Beamfind didn't turn on.
MAY_BE_THEIRS = (
    "It may be the user's own. Tell them, and turn it off only if they ask or it may do"
    " harm."
)


def ours(state: UnitState, output: str) -> str | None:
    """That Beamfind turned this output on or changed it live and hasn't read it off since."""
    if found := state.own_on.get(output) or state.left_on.get(output):
        at = clock_or_date(found.at)
        said = f"Beamfind turned {output} on at {at}"
        if found.live:
            said = f"{output} was on already when Beamfind changed it live at {at}"
        if output not in state.own_on:
            said += ", before its last restart, and it hasn't read off since"
        return f"{said}."
    return None


def own_timer(state: UnitState, output: str) -> tuple[float, bool] | None:
    """When the instrument's own timer has turned an output off, and whether that's known to
    a second. It counts from a moment after the approval. Without one, as for a turn-on
    from before a restart, or if the output read on again after that, it's over at the
    latest that long after the reading."""
    approval = state.approvals.get(state.turned_on_by.get(output, ""))
    channel = ((state.snapshot or {}).get("channels") or {}).get(output, {})
    seconds, read = channel.get("timer_s"), state.snapshot_at
    if not channel.get("timer_on") or seconds is None or read is None:
        return None
    if approval and approval.at + seconds > read:
        return approval.at + seconds, True
    return read + seconds, False


def timed_out(state: UnitState, output: str, now: float) -> bool:
    """Whether its own timer has turned an output off that last read on: nobody tells
    Beamfind, so it's unknown until it's read."""
    own = own_timer(state, output)
    return own is not None and own[0] <= now


def adapter_absence(worker: InstrumentWorker) -> str:
    at, behind = worker.state.no_answer_at, worker.behind_adapter()
    return (
        f"The GPIB adapter at {worker.unit.address} didn't answer at {clock_or_date(at)}, so"
        f" nothing behind it can be reached: {', '.join(behind)}. It may be switched off or"
        " unplugged."
    )


def was_on(worker: InstrumentWorker) -> tuple[list[str], str]:
    """The outputs that may still be on, those with a timer too, and when each was."""
    state = worker.state
    timed = re.findall(r"(\S+) \(due at ", worker.standing_timers())
    names = sorted({*state.maybe_on, *state.left_on})
    said = [
        f" {name} was on at {clock_or_date(state.on_at[name])}."
        if name in state.on_at
        else f" {ours(state, name)}"
        for name in names
        if name in state.on_at or ours(state, name)
    ]
    return sorted({*names, *timed}), "".join(said)


def absence(worker: InstrumentWorker, *, there: bool = False) -> str:
    """What's said of an instrument that doesn't answer (``UnitState.no_answer_at``). That's
    normal, unless an output of it was on or a timer stands. ``there``: it's on USB now, so
    it may have come back since."""
    state, name = worker.state, worker.unit.name
    at = clock_or_date(state.no_answer_at)
    names, was = was_on(worker)
    on = listed(names)
    adapter = adapter_absence(worker) if state.adapter_silent else ""
    if not on and there:
        return f"{name} didn't answer at {at}. The next call tries again."
    if not on:
        unknown = " Its outputs are unknown, not off." if worker._output_bearing else ""
        return adapter or (
            f"{name} didn't answer at {at}. It's switched off or unplugged, which is normal"
            f" if the user isn't using it.{unknown} Ask the user if you need it. The next"
            " call tries again."
        )
    one = len(names) == 1
    still = (
        f"{on} may still be on, and Beamfind can't turn {'it' if one else 'them'} off"
    )
    if adapter:
        return f"{adapter}{was} {still}. Ask the user to look."
    return (
        f"{name} stopped answering at {at}.{was} If its power is off, so"
        f" {'is' if one else 'are'} {on}. If only its cable is out, {still}. Ask the user"
        " to look."
    )


def whose(state: UnitState, on: Iterable[str]) -> list[str]:
    """Who turned on each of these, which are on."""
    return [
        ours(state, output)
        or f"{output} is on, and Beamfind didn't turn it on. {MAY_BE_THEIRS}"
        for output in on
    ]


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
