"""A pending arm (Task 22) and what is seen of it between its calls.

``scope_arm`` leaves a Single waiting for its trigger and records a ``PendingArm``
on the driver, one per unit; ``scope_fetch`` takes its record. Each poll of the arm,
the fetch's own included, updates its ``WatchRecord``. The watch's own polls are
Task 23's. Reported times are from ``App.wall``.

The arm ends with the driver's ``end_arm``: a fetch's result or refusal, a cancel
(``scope_configure`` with ``{"run": false}`` alone), or, from Task 23, the watch's
poll, its ``on_drop`` and the lease-end clean-up. ``end_arm`` takes no I/O and
waits on nothing but a lock held only for that and for a look at the leases, so the
worker's thread can call it from ``on_drop`` ahead of its next item.
"""

import math
import re
import time
from bisect import insort
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from beamfind.scope.capture import ReadyResult, _Plan
    from beamfind.scope.counting import CountingScope
    from beamfind.workers import SequenceContext, UnitState

# The watch's schedule (Task 23): a poll every quarter second, each pair of state
# queries well inside its deadline (28 ms median per pair on the bench).
WATCH_INTERVAL_S = 0.25
WATCH_DEADLINE_S = 2.0
# How many of the stimuli sent since its arm an arm keeps: the first and the newest.
STIMULI_KEPT = 16
STARTED_ACQUIRING = (
    "the scope started acquiring again after the arm's record completed: a Single"
    " or Run at the panel"
)
REARMED = (
    "a restart while armed (the trigger state read {state} after the arm's READY):"
    " a Single pressed at the panel or a setting changed there re-arms the scope"
)
MODE_AUTO = "the trigger mode changed at the panel (the trigger state read AUTO)"
SAVED_RUNNING = "the trigger state read SAVE while the scope was acquiring"
# ACQuire:STATE?'s reply with headers on: the short form or the long, with or
# without the leading colon.
_ACQ_HEADERS = (":ACQ:STATE ", "ACQ:STATE ", ":ACQUIRE:STATE ", "ACQUIRE:STATE ")
_REPLY_SPACE = " \t\r\n"
# The catalog's trigger.mode values for the arm's trigger mode put back: the
# lease-end clean-up sends the write alone, with no read-back (Design 5.4).
_MODE_WIRE = {"auto": "AUTO", "normal": "NORMal"}


@dataclass
class WatchRecord:
    """What the arm's polls have seen: the request of the last state read that
    showed READY while running (``last_ready_wall``), the reply of the first that
    showed TRIG while running (``first_triggered_wall``, None if no running poll
    saw one), the reply of the first poll that read the scope stopped
    (``done_wall``), and anything a poll couldn't explain."""

    last_ready_wall: float | None = None
    first_triggered_wall: float | None = None
    done_wall: float | None = None
    unexplained: list[str] = field(default_factory=list)
    polls: int = 0
    saw_stop: bool = False

    def observe_reply(self, entry_id: str, reply: str) -> None:
        """Remember restarts even between polls. Only a poll dates the
        trigger bracket or sets done_wall for the lease-end clean-up."""
        if entry_id == "setup.read":
            # SET? on the 12-12 and 12-13 bench. STATE belongs to the
            # initial ACQ group. Other groups and quoted text don't count.
            match = re.match(r"\*RST;:ACQ:STOPA (?:SEQ|RUNST);STATE ([01]);", reply)
            if not match:
                return
            running = match[1] == "1"
        elif entry_id == "acquire.state":
            running = _running(reply)
        else:
            return
        if running is False:
            self.saw_stop = True
        elif running and (self.saw_stop or self.done_wall is not None):
            _unexplained(self, STARTED_ACQUIRING)

    @property
    def bracket(self) -> tuple[float, float] | None:
        """When the trigger came: after the last READY read went out, and by the
        first TRIG's reply or, with none seen, the Single seen done (Design 5.4)."""
        upper = self.first_triggered_wall
        if upper is None:
            upper = self.done_wall
        if self.last_ready_wall is None or upper is None:
            return None
        if upper < self.last_ready_wall:
            return None
        return (self.last_ready_wall, upper)


@dataclass
class PendingArm:
    """One unit's arm, from ``scope_arm`` to its end.

    ``session_key`` is the arming session's raw token, as the leases take it;
    ``run_at`` the worker clock at the RUN; ``since`` when the request of the last
    READY read in ``scope_arm`` went out, and ``armed_wall`` when ``scope_arm``
    returned; ``generation`` the connection it ran on, and ``lease_epoch`` the
    unit's lease number as ``scope_arm`` returned, its claim given up and its
    automatic lease set; ``plan`` the record as read at the arm, for the fetch
    (``capture._Plan``); ``stimuli`` what the session, or a timer, sent other units
    from ``since`` on, oldest first, kept by the App under its own lock (``keep``);
    ``set_wall`` when the arm was set, and ``caught_up`` whether ``stimuli`` has what
    was sent before that."""

    session_key: str
    session_public_id: str
    channels: list[str]
    trigger_mode_to_restore: str
    settings_at_arm: dict
    since: float
    armed_wall: float
    generation: int
    lease_epoch: int
    ready: ReadyResult
    run_at: float
    plan: _Plan
    watch: WatchRecord
    stimuli: list[tuple[float, int, str, str]] = field(default_factory=list)
    set_wall: float = 0.0
    caught_up: bool = False

    def keep(self, stimulus: tuple[float, int, str, str]) -> None:
        """Keep a stimulus, (wall, recorded, unit, label), unless it came before
        ``since``. Past ``STIMULI_KEPT``, the oldest but the first goes: the first decides
        whether the record is refused, and the newest are what the note names."""
        insort(self.stimuli, stimulus)
        while self.stimuli and self.stimuli[0][0] < self.since:
            del self.stimuli[0]
        if len(self.stimuli) > STIMULI_KEPT:
            del self.stimuli[1]


class ArmView(BaseModel):
    """A pending arm as ``<instrument>_status`` shows it: who armed, when, what its
    polls have seen, and, if the arm can no longer be fetched, why (``lost``)."""

    session_public_id: str
    armed_wall: float
    last_ready_wall: float | None
    first_triggered_wall: float | None
    done_wall: float | None
    unexplained: list[str]
    polls: int
    bracket: tuple[float, float] | None
    lost: str | None

    @classmethod
    def of(cls, arm: PendingArm, lost: str | None) -> ArmView:
        watch = arm.watch
        return cls(
            session_public_id=arm.session_public_id,
            armed_wall=arm.armed_wall,
            last_ready_wall=watch.last_ready_wall,
            first_triggered_wall=watch.first_triggered_wall,
            done_wall=watch.done_wall,
            unexplained=list(watch.unexplained),
            polls=watch.polls,
            bracket=watch.bracket,
            lost=lost,
        )


def start_watch(driver: CountingScope, unit: str, arm: PendingArm) -> None:
    """Watch ``arm`` from the worker's queue (``schedule_background``, key
    ``arm-watch:<unit>``): every ``WATCH_INTERVAL_S`` the lease check, with no
    I/O, then the state queries (``_poll``). A schedule the worker drops
    (unknown reply, missed deadline, quarantine, replug, drain) ends the arm
    there with no I/O and leaves the notice the next call reports."""

    def on_drop(why: str) -> None:
        # The worker's thread, ahead of its next item: a swap and a notice only.
        if driver.end_arm(why, expected=arm) is arm:
            driver.leave_arm_notice(
                f"The pending arm on {unit} ended ({why}): nothing more was sent"
                " to it, so the scope may still be armed in Normal trigger mode."
            )

    driver.services.schedule_background(
        f"arm-watch:{unit}",
        lambda ctx: _poll(driver, ctx, arm),
        interval_s=WATCH_INTERVAL_S,
        deadline_s=WATCH_DEADLINE_S,
        on_drop=on_drop,
    )


def by_itself(unit: UnitState) -> bool:
    """Whether Beamfind may send this scope anything with no call behind it. Nothing goes
    by itself to a model and firmware that nobody has confirmed: the arm is then watched
    only for its lease, and its end sends nothing."""
    return unit.identity is not None and not unit.identity.unconfirmed


def _poll(driver: CountingScope, ctx: SequenceContext, arm: PendingArm) -> bool:
    """One watch poll; False ends the schedule. An arm already ended sends
    nothing. Then the lease check: an arm whose session no longer holds the
    lease, or whose lease epoch changed, ends here and is cleaned up. Otherwise
    ``TRIGger:STATE?`` then ``ACQuire:STATE?``. Once done, check only the run
    state. On a bus that others share nothing is asked, since each poll would take it
    from them: the trigger then came between the arm and the fetch."""
    unit = driver.unit.name
    services = driver.services
    with driver._arm_lock:
        # In one step, since scope_arm gives the arm its lease's number as it returns.
        if driver._pending_arm is not arm:
            return False
        over = (
            not services.holds_lease(unit, arm.session_key)
            or services.lease_epoch(unit) != arm.lease_epoch
        )
        if over:
            driver._pending_arm = None
    if over:
        _lease_end(driver, ctx, arm)
        return False
    if not by_itself(ctx.unit) or driver.shares_bus:
        return True
    watch = arm.watch
    if watch.done_wall is not None:
        # The trigger state means nothing once stopped.
        running = _acquiring(driver, ctx)
        watch.polls += 1
        if running:
            _unexplained(watch, STARTED_ACQUIRING)
        return True
    asked = services.wall()
    state = driver.poll_trigger_state(ctx)
    answered = services.wall()
    running = _acquiring(driver, ctx)
    read = services.wall()
    watch.polls += 1
    if not running:
        # Done: the trigger came before this reply, or before the trigger
        # state's if that read it.
        if watch.first_triggered_wall is None:
            watch.first_triggered_wall = answered if state == "triggered" else read
        watch.done_wall = read
        ctx.unit.changed += 1  # a status from before doesn't count any more
    elif state == "ready":
        if watch.first_triggered_wall is None:
            watch.last_ready_wall = asked
        else:
            _unexplained(watch, REARMED.format(state="READY"))
    elif state == "triggered":
        if watch.first_triggered_wall is None:
            watch.first_triggered_wall = answered
            ctx.unit.changed += 1
    elif state == "armed":
        _unexplained(watch, REARMED.format(state="ARMED"))
    elif state == "auto":
        _unexplained(watch, MODE_AUTO)
    else:
        _unexplained(watch, SAVED_RUNNING)
    return True


def _unexplained(watch: WatchRecord, what: str) -> None:
    if what not in watch.unexplained:
        watch.unexplained.append(what)


def _running(reply: str) -> bool | None:
    text = reply.strip(_REPLY_SPACE).upper()
    for header in _ACQ_HEADERS:
        if text.startswith(header):
            text = text.removeprefix(header).strip(_REPLY_SPACE)
            break
    return {"0": False, "1": True}.get(text)


def _acquiring(driver: CountingScope, ctx: SequenceContext) -> bool:
    """One ``ACQuire:STATE?``, its header tolerated: a reply in neither form is
    ambiguous I/O (``ctx.poison``), so nothing more is sent before recovery."""
    reply = driver._poll_read(ctx, lambda: ctx.query("acquire.state"), "run state")
    running = _running(reply)
    if running is None:
        ctx.poison(
            f"{driver.unit.name}'s run state read as none of its known forms while"
            " the arm was watched"
        )
    return running


def _lease_end(driver: CountingScope, ctx: SequenceContext, arm: PendingArm) -> None:
    """The lease-end clean-up, under the ``cleanup`` permit: STOP unless the
    watch saw the Single done and not started again, then the arm's trigger
    mode put back, each sent once with nothing read (Design 5.4's exact
    clean-up). A STOP leaves the warning that the record on screen may be partial
    (``record_lease_stop``). The notice says what was sent."""
    from beamfind.scope.capture import LEASE_ENDED, MAY_BE_ARMED

    unit = driver.unit.name
    mode = arm.trigger_mode_to_restore
    ended = f"The pending arm on {unit} ended: {LEASE_ENDED}."
    if not by_itself(ctx.unit):
        driver.leave_arm_notice(f"{ended} {MAY_BE_ARMED}.")
        return
    driver.leave_arm_notice(
        f"{ended} Its clean-up didn't finish, so the scope may still be armed in"
        f" Normal trigger mode. It was {mode} before."
    )
    watch = arm.watch
    stop = watch.done_wall is None or STARTED_ACQUIRING in watch.unexplained

    def clean(ctx: SequenceContext) -> None:
        with ctx.cleanup():
            if stop:
                wall = driver.services.wall()
                driver.stop(ctx)
                driver.record_lease_stop(wall)
            driver.end_single(ctx)
            ctx.send("trigger.mode", {"mode": _MODE_WIRE[mode]})

    driver.in_sequence(ctx, clean, writes=True, arm_permit="cleanup")
    sent = (
        "the scope was sent a STOP and its trigger mode"
        if stop
        else "the scope was seen stopped, and was sent its trigger mode"
    )
    driver.leave_arm_notice(
        f"{ended} Beamfind cleaned up: {sent} ({mode}). What was sent wasn't read back."
    )


@dataclass(frozen=True)
class Verdict:
    """The fetch's label for its record, or its refusal, a note to add, and the
    stimulus to publish: the last one surely before the trigger, if that is known."""

    label: Literal["triggered", "forced"] | None
    refusal: str | None
    note: str | None
    stimulus: tuple[str, float, str] | None = None


# A service timer can turn an output, or a load's input, off while the fetch waits,
# and that can set off the trigger.
LATER = (
    "A timer's turn-off, or another call of this session's, while this fetch waited could"
    " also be the cause. Beamfind didn't check."
)


def verdict(
    arm: PendingArm,
    stimuli: list[tuple[str, float, str]],
    forced: bool,
    began: float,
) -> Verdict:
    """The fetched record's label from the watch's bracket and the session's stimuli
    elsewhere from the arm to the fetch's start (``stimulus_snapshot``'s, one look
    before the wait, so a timer's later turn-off isn't in it): forced whenever
    Beamfind forced it; refused when the bracket ends before every stimulus;
    triggered otherwise. The note gives the times: the last stimulus before the
    bracket, those inside it, which may have come before the trigger or after it, and
    whether others followed. If the trigger may have come after ``began``, the
    fetch's start, it adds ``LATER``, and no stimulus is called the last before it."""
    bracket = arm.watch.bracket
    later = f" {LATER}" if bracket is None or bracket[1] > began else ""
    if forced:
        note = None
        if bracket is not None:
            note = f"The watch saw READY until {_hms(bracket[0])}."
        return Verdict("forced", None, note, stimuli[-1] if stimuli else None)
    if not stimuli:
        return Verdict(
            "triggered",
            None,
            "There was nothing to compare the trigger with: neither this session nor a"
            " Beamfind timer wrote to another instrument between the arm and this"
            f" fetch.{later}",
        )
    _, at, label = stimuli[0]
    if bracket is None:
        return Verdict(
            None,
            f"couldn't place the trigger against {label} at {_hms(at)}: the"
            " watch has no window for it; the scope is stopped; arm again",
            None,
        )
    lower, upper = bracket
    if upper < at:
        return Verdict(
            None,
            f"triggered between {_hms(lower)} and {_hms(upper)},"
            f" {at - upper:.1f} s before {label} at {_hms(at)}; this record"
            " doesn't show it; the scope is stopped; arm again",
            None,
        )
    before = [s for s in stimuli if s[1] <= lower]
    inside = [s for s in stimuli if lower < s[1] <= upper]
    followed = stimuli[len(before) + len(inside) :]
    # A full list may lack some between its first and its second.
    gap = len(stimuli) >= STIMULI_KEPT and len(before) < 2
    note = f"The trigger came between {_hms(lower)} and {_hms(upper)}"
    if before:
        note += f", after {_named(before[-1])}"
        if not (inside or gap or later):
            note += ", the last that this session or a Beamfind timer sent before it"
    note += "."
    if inside:
        note += (
            " What falls inside that window may have come before the trigger or after"
            f" it: {', '.join(map(_named, inside))}."
        )
    if gap:
        note += (
            f" Others between {_named(stimuli[0])} and {_named(stimuli[1])} may be"
            " missing: Beamfind keeps the first stimulus since the arm and the newest"
            f" {STIMULI_KEPT - 1}."
        )
    if len(followed) == 1:
        note += f" {_named(followed[0])} followed the trigger."
    elif followed:
        note += f" Others followed the trigger, the last {_named(followed[-1])}."
    known = before[-1] if before and not (gap or later) else None
    return Verdict("triggered", None, note + later, known)


def _named(stimulus: tuple[str, float, str]) -> str:
    _, at, label = stimulus
    return f"{label} at {_hms(at)}"


def _hms(wall: float) -> str:
    """A wall time as local time to the hundredth of a second, cut short."""
    hundredths = math.floor(wall * 100) % 100
    return f"{time.strftime('%H:%M:%S', time.localtime(wall))}.{hundredths:02d}"
