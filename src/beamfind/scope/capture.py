"""One stopped record, new or on screen, of a scope that counts its records
(``CountingScope``). All poll times use the worker clock."""

import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Annotated, Literal, get_args

from pydantic import AfterValidator, BaseModel, Field

from beamfind.instruments.base import ToolError, ToolInput, ToolResult
from beamfind.scope.captures import (
    CaptureRecord,
    CaptureStaging,
    CaptureStore,
    DigitalChanges,
    DigitalPaths,
)
from beamfind.scope.configure import PODS, Number
from beamfind.scope.summary import (
    ChannelSummary,
    DigitalSummary,
    channel_summary,
    digital_summary,
)
from beamfind.scope.types import (
    AcquisitionSettings,
    ChannelChange,
    DigitalSamples,
    Line,
    LineSettings,
    RecordPlace,
    Source,
    Timebase,
    TriggerChange,
    shown,
)
from beamfind.scope.watch import PendingArm, WatchRecord, by_itself, verdict
from beamfind.transports.base import ContractViolation

if TYPE_CHECKING:
    from beamfind.scope.counting import CountingScope
    from beamfind.scope.waveform import Waveform
    from beamfind.workers import SequenceContext

POLL_S = 0.1
# Allow a stopped change's delayed zero and a completion's delayed count
# (up to 1 s and about 0.6 s respectively on the bench, 2026-12-13).
COUNT_SETTLE_S = 1.0
ZERO_POLL_S = 0.02  # between two looks at a count that was just set to 0
# How far an Average's count can be behind on a scope that needs the zero before RUN
# (up to 0.4 s on a TDS 784C, bench 2026-12-25).
LATE_COUNT_S = 0.4
# A trigger at a READY's read, or the timeout after it, is seen only by a state
# read after it: the wait's last read goes out this soon after. A line trigger
# comes within a mains cycle (20 ms at 50 Hz), so one present as the fill ends
# is seen; a fill that ended between polls admits no trigger a poll later.
# Accepted (Task 22 ruling) as what timeout 0 means: with READY first read at
# the cutoff, a trigger up to this much later, plus that read's own latency,
# can be taken. Polls alone can't tell it from one present as the fill ended.
SHOWN_READ_S = 0.025
STALE_DISPLAY_S = 1.4
# The readiness rule's settle time (Design 5.2): the display is past its stale
# interval (ARMED first at 1.249 to 1.416 s after a RUN, bench 2026-12-13).
SETTLED_S = 2.0
FILL_MARGIN_S = 1.5
# Fit to the two Average runs on 2026-12-19. With delay on and no
# pre-trigger fill, each 0.5 s delay took about 0.65 s including rearm.
REARM_S = 0.06
DELAYED_REARM_S = 0.15
FORCE_S = 0.4
# An arm's READY must then hold this long, over at least HOLD_POLLS polls, with
# no trigger and no stop: a source triggering more than about twice a second
# would trigger the Single at once.
HOLD_S = 0.5
HOLD_POLLS = 2
MAX_SECONDS = 120.0
# What the digital lines add to a call, from the bench's 13 ms a query (2026-12-21):
# turning sixteen on, reading their settings and a logic trigger's, and checking
# them during the transfer. Allowed on top of a call's time where the limit has
# room. Near the limit, three times a long transfer covers it, or with a short
# record at a slow time/div the 10 s margin does.
LINES_SETTINGS_S = 6.0
# The part of it that is still to come before a digital transfer, and the time to
# count and write the changes (0.4 s on a Mac).
LINES_TRANSFER_S = 2.0
NOT_NEW = "can't tell this record is new"
MODE_CHANGED = (
    "the trigger mode was changed at the panel during the capture, so how this "
    "record was triggered is unknown"
)
PANEL = "the panel was used during the fetch"
PANEL_NOTE = (
    "The scope's panel stays live: a Force Trig pressed there during the capture, "
    "or a Single that completed while a channel was being transferred, would look "
    "the same as this trigger."
)
REUSED_NOTE = (
    "This recording was already on the scope when it was read, so how it was "
    "triggered (a real trigger, Auto or a force) is unknown. The stored settings "
    "were read now "
    "and may differ from the record's; the record's own scaling describes it "
    "as acquired."
)
AVERAGE_UNKNOWN = (
    "The acquisition mode is Average, and with a count of 0 the scope doesn't say how many"
    " acquisitions this record is made of. It can be fewer than averages says."
)
COUNT_ZERO = (
    "The scope's acquisition count reads 0: settings changed after this record "
    "was taken, a Single was stopped early, or nothing has been acquired since "
    "power-on. A channel turned on since then returns data that isn't from this "
    "record, and the scope gives no sign of it."
)
COUNT_SAYS_NOTHING = (
    "The volts and times are the record's own. The settings shown are the scope's now, "
    "and its acquisition count doesn't show whether they were changed after the record."
)
NOT_WATCHED = (
    "Beamfind asked the scope nothing between the arm and this fetch. A Single pressed "
    "at its panel in between would look the same."
)
STOPPED_SINGLE = (
    "Beamfind stopped an unfinished Single at {time} and can't tell that a record has "
    "completed since, so the data on screen may be partial, come from different "
    "records or not be a record at all. Take a new capture to be sure."
)
PARTIAL_AVERAGE = (
    "The acquisition count reads {count} of {target}, so the average may be incomplete."
)
# Bench, 2026-12-22.
ENDED_NOTE = "The trigger is where the pattern ended."
TRIGGERING = (
    "the trigger source is already triggering, so a transient can't be caught this way"
)
RECONNECTED = (
    "the scope reconnected (unplugged, power-cycled or re-authorized), so the arm"
    " was lost; arm again"
)
LEASE_ENDED = (
    "the arm ended with the lease: its session no longer holds the scope, so its"
    " record wasn't taken; arm again"
)
MAY_BE_ARMED = (
    "Nothing was sent to stop it, so the scope may still be armed in Normal"
    " trigger mode"
)
STARTED_AGAIN = (
    "the armed Single completed, and the scope was started again at the panel"
    " before the fetch, so its record is gone"
)
RUNSTOP = (
    "the scope was set to run continuously at the panel after the arm, so its Single"
    " is gone"
)
ARM_NOTE = (
    "The scope is waiting for a trigger. Get the recording with `{unit}_fetch`."
    " You can take screenshots with `{unit}_screenshot` or cancel with"
    ' `{unit}_configure` and `{{"run": false}}` alone. Other changes are blocked.'
    " The request ends if this session releases or loses its hold on the scope."
)


# Added to REUSED_NOTE for digital lines.
LINES_REUSED_NOTE = "The digital lines' labels and thresholds were read now too."
NOT_AVERAGED_NOTE = (
    "The digital lines aren't averaged. Their record is from a single acquisition, and "
    "which one is unknown."
)
_LINES: tuple[str, ...] = get_args(Line)


def _distinct(names: list[Source]) -> list[Source]:
    if len(set(names)) != len(names):
        raise ValueError("name each channel once")
    if "digital" in names and not set(names).isdisjoint(_LINES):
        raise ValueError(
            '"digital" is every line that\'s on: give it or single lines, not both'
        )
    return names


# Four channels and sixteen lines are every input there is.
Sources = Annotated[
    list[Source], Field(min_length=1, max_length=20), AfterValidator(_distinct)
]


class CaptureIn(ToolInput):
    channels: Sources
    timeout_s: Number | None = Field(None, ge=0, le=60)
    if_no_trigger: Literal["error", "force"] | None = None
    record: Literal["new", "on_screen"] = "new"


class DigitalCapture(BaseModel):
    """The lines' statistics, first changes and files. The note says why there is no
    change list, when the record has too many changes for one."""

    summary: DigitalSummary
    changes: DigitalChanges
    note: str | None = Field(None, exclude_if=lambda note: note is None)
    paths_on_beamfind: DigitalPaths


class CaptureOut(ToolResult):
    capture_id: str
    trigger: Literal["triggered", "forced", "reused"]
    trigger_wall: float | None
    waited_s: float
    channels_turned_on: list[str]
    summaries: dict[str, ChannelSummary]
    digital: DigitalCapture | None = Field(
        None, exclude_if=lambda digital: digital is None
    )
    settings: dict
    bracket: tuple[float, float] | None = None
    stimulus: tuple[str, float, str] | None = None
    warnings: list[str]


class ArmIn(ToolInput):
    channels: Sources


class ArmOut(ToolResult):
    armed_wall: float
    ready_after_s: float
    channels_turned_on: list[str]


class FetchIn(ToolInput):
    timeout_s: Number = Field(10.0, ge=0, le=60)
    if_no_trigger: Literal["error", "force"] = "error"


type Timeline = list[tuple[float, str, str, str]]


@dataclass(frozen=True)
class ReadyResult:
    ready: bool
    triggered_first: bool
    reset_seen: bool
    ready_wall: float | None
    timeline: Timeline


@dataclass(frozen=True)
class DoneResult:
    done: bool
    reset_seen: bool
    restarted: bool
    timeline: Timeline


@dataclass
class CaptureSequence:
    """Evidence for one RUN, shared by readiness, completion and force polls.

    A stopped state ends the wait. Only a settled count can then confirm the
    record. Trigger state alone says nothing once stopped (bench 2026-12-13).
    """

    driver: CountingScope
    ctx: SequenceContext
    started: float
    pretrigger_s: float = 0.0
    # The least pre-trigger fill and the least whole record the timebase as read
    # allows (_spans). Without them, the fill is taken to be exactly pretrigger_s
    # less the margin, as for a trigger whose place in the record is known.
    earliest_s: float | None = None
    shortest_record_s: float | None = None
    # Average rearms between its acquisitions, and only its count tells a
    # restart there. A Sample Single acquires once.
    average: bool = False
    expected: int | None = field(default=None, kw_only=True)
    # The count was set to 0 before RUN (_zero), so whatever it reads is this run's.
    zeroed: bool = field(default=False, kw_only=True)
    # Normal trigger mode was confirmed before the RUN, so every running poll
    # reads the setting. Otherwise only once a trigger may have been seen.
    normal_set: bool = False
    timeline: Timeline = field(default_factory=list)
    reset_seen: bool = False
    fresh: bool = False
    ready_wall: float | None = None
    # The worker clock when READY counted. The pre-trigger fill was done by then.
    ready_at: float | None = None
    trigger_wall: float | None = None
    triggered_at: float | None = None
    restarted: bool = False
    mode_changed: bool = False
    running: bool = True
    count: int = 0
    forced: bool = False
    possible_trigger: bool = False
    # When the latest trigger state read went out, and what it showed.
    state_at: float | None = None
    state: str | None = None
    # The worker clock from which this Single's READY showed the fill done: a
    # fresh READY's first read, or a held READY's (``ready_held``) count.
    ready_shown_at: float | None = None
    ready_held: bool = False
    # The App's wall clock at the request of the latest state read that showed
    # READY while running, confirmed by a later run state read still running:
    # no trigger came before it (an arm's bracket). ``_ready_unconfirmed`` is
    # the latest such read not yet confirmed.
    ready_request_wall: float | None = None
    _ready_unconfirmed: float | None = None
    # The worker clock at the first READY read once the display had settled
    # and the fill could be done. This Single's fill was done by then, though
    # without a visible change READY doesn't count for some time yet.
    settled_at: float | None = None
    # Called after each wait poll (a fetch's, to update its arm's watch). It may
    # refuse with a ToolError.
    on_poll: Callable[[CaptureSequence], None] | None = None
    _high_count: int = 0
    _previous: str | None = None
    _ready_since: float | None = None
    # When the last poll that showed no trigger on a current display read the
    # state, before the trigger was established. The trigger came after it.
    _untriggered_at: float | None = None

    @property
    def earliest(self) -> float:
        # The wait budget includes a margin. Only the shortest pre-trigger fill
        # bounds when this Single could first show READY or TRIG (Prog 2-347).
        if self.earliest_s is not None:
            return self.earliest_s
        return max(0.0, self.pretrigger_s - FILL_MARGIN_S)

    @property
    def shortest_record(self) -> float:
        # A count can't be this Single's before a whole record could be made.
        if self.shortest_record_s is not None:
            return self.shortest_record_s
        return 2 * max(0.0, self.pretrigger_s - FILL_MARGIN_S)

    @property
    def _average_ends_by(self) -> float:
        # An Average Single acquires at least twice, so it can't end before
        # the rest of its first record and the next one's pre-trigger part,
        # together at least a whole record, have filled after its trigger. The
        # trigger came after the fill and after the last poll that didn't
        # show it.
        after = self.started + self.earliest
        if self._untriggered_at is not None:
            after = max(after, self._untriggered_at)
        return after + self.shortest_record

    def _current(self, at: float, minimum: float) -> bool:
        # A change alone can be old (ARMED, TRIG, ARMED on 2026-12-12).
        # A fresh READY establishes this arm independently. Without one,
        # allow for the previous display throughout its settling interval.
        # A sequence with no pre-trigger budget models no settling delay.
        settling = (
            0
            if self.ready_wall is not None
            else min(STALE_DISPLAY_S, self.pretrigger_s)
        )
        return at >= self.started + max(minimum, settling)

    def observe_count(self, count: int, at: float) -> None:
        if count < self._high_count and (self.average or count == 0):
            self.restarted = True
        if count == 0:
            self.reset_seen = True
        elif self.reset_seen and (
            not self.running or self._current(at, self.shortest_record)
        ):
            # The old count can arrive even after a zero (2026-12-13,
            # 0, 1 at 0.179 s, 0 at 0.458 s). A running scope needs time
            # to acquire the whole of its first record.
            self._high_count = max(self._high_count, count)
        self.count = count

    def poll(self) -> None:
        self._poll()
        if self.on_poll is not None:
            self.on_poll(self)

    def _poll(self) -> None:
        self.ctx.check_cancelled()
        self.running = self.driver.poll_running(self.ctx)
        # A READY read is evidence of no trigger only once a later run state
        # read shows the scope still running: one that stopped meanwhile
        # leaves READY on its display (Design 5.4).
        if self.running and self._ready_unconfirmed is not None:
            self.ready_request_wall = self._ready_unconfirmed
        self._ready_unconfirmed = None
        # Time each observation at the request. A slow reply later in the
        # poll cannot turn a provisional count or state into new evidence.
        count_at = self.ctx.clock()
        self.observe_count(self.driver.poll_acquisition_counter(self.ctx), count_at)
        state_at = self.ctx.clock()
        state_wall = self.driver.services.wall()
        state = self.driver.poll_trigger_state(self.ctx)
        # A trigger state is first seen at its own reply.
        reply_wall = self.driver.services.wall()
        self.state_at, self.state = state_at, state
        if self.running and state == "ready":
            self._ready_unconfirmed = state_wall
        now = self.ctx.clock()
        established = self.triggered_at is not None
        armed_once = (
            self.ready_wall is not None or self.settled_at is not None or established
        )
        caught_up = False
        # The first Average record can finish between NUMACq? and ARMED.
        # Confirm a zero immediately, before the mode query. A fall from
        # an established count already proves a restart and stays final.
        if (
            self.average
            and self.running
            and state == "armed"
            and armed_once
            and self.count == 0
            and not self.restarted
        ):
            at = now
            if self.zeroed:  # a record's count may still be on its way
                self.driver.sleep(LATE_COUNT_S)
                at = self.ctx.clock()
            self.observe_count(self.driver.poll_acquisition_counter(self.ctx), at)
            # ARMED was read before the wait, and the Average may be over by now.
            caught_up = self.zeroed and self.count > 0
        self.timeline.append((now, str(int(self.running)), str(self.count), state))
        if state != "ready":
            self._ready_since = None
        elif self._ready_since is None:
            self._ready_since = now
        if self._previous is not None and self._previous != state:
            self.fresh = True
        if self.running and (self.normal_set or self.possible_trigger or established):
            # The setting has no stale display. Anything but the Normal set
            # before the RUN is a panel change (Design 5.3), whatever the
            # state shows: a mode change can hide a rearm behind the previous
            # state and leave no count yet. Once stopped, the settings read
            # after the wait check it.
            try:
                mode = self.ctx.query("trigger.mode").strip(" \t\r\n").upper()
            except ContractViolation as error:
                # Consumed whole or not, a reply over its size is unknown.
                self.ctx.poison(
                    f"the trigger mode reply broke its size contract during the"
                    f" acquisition ({error})"
                )
            if mode == "AUTO":
                self.restarted = self.mode_changed = True
                return
            if mode not in ("NORM", "NORMAL"):
                self.ctx.poison("couldn't read the trigger mode during the acquisition")
        if not self.reset_seen:
            return
        # A continuous TRIG can hide the transition to this Single. Require
        # two reads since reset, the latter requested past the stale interval.
        # Only the latter can date a trigger, and only after the earliest fill.
        held_trigger = (
            self._previous == state == "triggered"
            and state_at > self.started + STALE_DISPLAY_S
        )
        self._previous = state
        # A poll isn't atomic. A rearm can show between the acquisition
        # state read and the trigger read, even on the completion poll. Once
        # stopped, READY and AUTO can be left over (bench 2026-12-12).
        # On 2026-12-19 a natural Average showed ARMED at count 5 of
        # 16. An entire acquisition can pass between polls. A credible,
        # nondecreasing partial count identifies an inter-record refill
        # even if no TRIG was sampled. At the target it must be a new run.
        progress = (
            self.average
            and self.expected is not None
            and 0 < self.count == self._high_count
        )
        # With delay on, the trigger and rearm can both fall between
        # polls. READY with partial progress also proves a trigger, subject
        # to the early READY restart check below.
        between = (
            progress and self.count < self.expected and state in ("armed", "ready")
        )
        if (
            (
                state == "armed"
                and not (between or caught_up)
                and (armed_once or progress)
            )
            or (state == "auto" and established)
            # Only Auto mode shows AUTO. Inside the display window it can be
            # the previous Single's.
            or (self.running and state == "auto" and self._current(state_at, 0.0))
            # Once a Sample Single has triggered it fills and stops, so READY
            # again is a rearm. Keep the early READY guard for Average:
            # it can't have finished two acquisitions yet.
            or (
                self.running
                and state == "ready"
                and established
                and (not self.average or now < self._average_ends_by)
            )
        ):
            self.restarted = True
        if not self.running or self.restarted:
            return
        # Neither READY nor TRIG can belong to this Single before the
        # pre-trigger data could have filled (Prog 2-347).
        filled = state_at >= self.started + self.earliest
        # Without a visible change, a READY read once the display has settled
        # is still this Single's (bench 2026-12-13), and ARMED after it is a
        # rearm.
        if (
            state == "ready"
            and filled
            and self.settled_at is None
            and state_at >= self.started + SETTLED_S
        ):
            self.settled_at = now
        self.possible_trigger = filled and self.fresh and state == "triggered"
        if (
            filled
            and self._ready_since is not None
            and self.ready_wall is None
            and (self.fresh or now >= self._ready_since + 2.0 + self.pretrigger_s)
        ):
            self.ready_wall = self.driver.services.wall()
            self.ready_at = now
            # The READY shown for this Single: a fresh one from its first
            # read. A held one can be the previous acquisition's until it
            # counts (bench 2026-12-13), so from then. Never before this
            # Single's fill could be done: an earlier READY is another's.
            self.ready_held = not self.fresh
            shown = now if self.ready_held else self._ready_since
            self.ready_shown_at = max(shown, self.started + self.earliest)
        # A fresh READY makes its own poll current, even inside the stale
        # interval. Include it in the lower bound for a later Average trigger.
        if (
            state != "triggered"
            and not between
            and self.triggered_at is None
            and self._current(state_at, 0.0)
        ):
            self._untriggered_at = state_at
        if (
            (self.possible_trigger or held_trigger or between)
            and self.triggered_at is None
            and self._current(state_at, self.earliest)
        ):
            self.triggered_at = now
            self.trigger_wall = reply_wall

    def pause(self, deadline: float) -> bool:
        self.ctx.check_cancelled()
        left = deadline - self.ctx.clock()
        if left <= 0:
            return False
        self.driver.sleep(min(POLL_S, left))
        return True


def wait_ready(
    seq: CaptureSequence,
    *,
    pretrigger_s: float,
    deadline: float,
    force_average: bool = False,
) -> ReadyResult:
    seq.pretrigger_s = pretrigger_s
    while True:
        seq.poll()
        # An arm cannot promise to catch a transient once it might already
        # have triggered. This alone does not prove a later panel restart.
        triggered = seq.reset_seen and (
            not seq.running or seq.possible_trigger or seq.triggered_at is not None
        )
        if seq.restarted or triggered or seq.ready_wall is not None or not seq.running:
            break
        # An Average needs the time for its remaining forces. Its first
        # settled READY suffices even when this poll first saw it.
        if force_average and seq.settled_at is not None:
            break
        if not seq.pause(deadline):
            break
    return ReadyResult(
        not seq.restarted and seq.ready_wall is not None,
        not seq.restarted and triggered and seq.ready_wall is None,
        seq.reset_seen,
        seq.ready_wall,
        seq.timeline.copy(),
    )


def wait_done(
    seq: CaptureSequence, *, deadline: float, ready: ReadyResult | None
) -> DoneResult:
    if ready is not None:
        seq.reset_seen |= ready.reset_seen
        if ready.ready:
            seq.ready_wall = ready.ready_wall
    while True:
        seq.poll()
        if seq.restarted or not seq.running or not seq.pause(deadline):
            break
    return DoneResult(
        not seq.running and not seq.restarted,
        seq.reset_seen,
        seq.restarted,
        seq.timeline.copy(),
    )


def settle_count(
    seq: CaptureSequence, *, expected: int, limit_s: float = 2.0
) -> int | None:
    deadline = seq.ctx.clock() + limit_s
    while True:
        seq.ctx.check_cancelled()
        at = seq.ctx.clock()
        count = seq.driver.poll_acquisition_counter(seq.ctx)
        seq.observe_count(count, at)
        if seq.restarted or count > expected:
            return None
        if count == expected:
            return count
        if not seq.pause(deadline):
            return None


@dataclass(frozen=True)
class _Spans:
    """Seconds of a record before and after its trigger, the bounds the timebase
    as read allows: ``earliest`` the least before it, ``before`` and ``after`` the
    most before and after it, ``shortest`` and ``longest`` the least and most a
    whole record takes."""

    earliest: float
    before: float
    after: float
    shortest: float
    longest: float
    rearm_s: float = REARM_S


def _spans(
    base: Timebase, unit: str, divisions: int, place: RecordPlace | None = None
) -> _Spans:
    """As the family places the record (``record_place``). Else, with the delay on, the record's centre is the delay after the trigger (Prog
    2-167, 2-168). With it off, HORizontal:POSition (Prog 2-169), which isn't read,
    can put the trigger anywhere in the record. Unread, the delay mode can be
    either. A record takes its ``divisions`` however it lies."""
    if place is not None:
        before, after = place.before_s, place.after_s
        return _Spans(before, before, after, place.seconds, before + after)
    assert base.seconds_per_div is not None
    record = divisions * base.seconds_per_div
    cases = []
    if base.delay_on is not False:
        if base.delay_s is None:
            raise ToolError(
                "couldn't read the horizontal delay, so where the trigger is in the "
                "record isn't known",
                unit=unit,
            )
        before = max(0.0, record / 2 - base.delay_s)
        after = max(0.0, record / 2 + base.delay_s)
        # Attribution relies on no more than a whole record before the trigger,
        # however far past the record's end the delay puts it: the manual's
        # account of such a delay hasn't been checked on the bench.
        rearm = DELAYED_REARM_S if before == 0 else REARM_S
        cases.append(
            _Spans(min(before, record), before, after, record, before + after, rearm)
        )
    if base.delay_on is not True:
        cases.append(_Spans(0.0, record, record, record, record))
    return _Spans(
        min(c.earliest for c in cases),
        max(c.before for c in cases),
        max(c.after for c in cases),
        record,
        max(c.longest for c in cases),
        max(c.rearm_s for c in cases),
    )


@dataclass(frozen=True)
class _Asked:
    """What a call asked for, in its order, with the lines "digital" meant in their
    place. Each channel has a transfer of its own, and one holds every line."""

    names: tuple[str, ...] = ()

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(name for name in self.names if name in _LINES)

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(name for name in self.names if name not in _LINES)


def _is_on(driver: CountingScope, ctx: SequenceContext, name: str) -> bool:
    """Refuse a reply that says neither. Unknown is never taken as off."""
    if name not in _LINES:
        return driver.channel_on(ctx, name)
    on = driver.line_on(ctx, name)
    if on is None:
        raise ToolError(f"couldn't read whether {name} is on", unit=ctx.unit.name)
    return on


def _asked(driver: CountingScope, ctx: SequenceContext, names: list[Source]) -> _Asked:
    """Settle what the call asked for as it starts. "digital" is the lines on now."""
    if "digital" not in names:
        return _Asked(tuple(names))
    on = [line for line in driver.digital_lines(ctx) if _is_on(driver, ctx, line)]
    if not on:
        raise ToolError(
            "no digital line is on",
            unit=ctx.unit.name,
            next_step=(
                "for a new capture or arm, name the lines to record, such as D0. An"
                " on-screen read needs a line that is on now. Turn one on, then read"
                " the screen, with no new capture"
            ),
        )
    at = names.index("digital")
    return _Asked((*names[:at], *on, *names[at + 1 :]))


@dataclass(frozen=True)
class _Transfer:
    """The point budget, bytes per point and count that must hold throughout.
    ``points`` bounds the digital record too, which can have half as many as a
    channel's. ``width`` is a channel's, and follows the acquisition mode. The
    lines' is always 4."""

    points: int
    width: Literal[1, 2]
    expected: int
    # Only for an on-screen transfer. Its count and current NUMAVG need
    # not coincide, and points is an upper bound, not a length we armed.
    screen_target: int | None = field(default=None, kw_only=True)
    asked: _Asked = field(default=_Asked(), kw_only=True)

    @property
    def average(self) -> bool:
        """The acquisition mode, also with no channel to read."""
        return self.width == 2

    @property
    def transfer_s(self) -> float:
        # Per-channel rates measured on the bench, 2026-12-13.
        return self.points * self.width / (454000 if self.width == 1 else 505000)

    def allowed_s(self, seconds: float) -> float:
        """A call's deadline, given its admitted time."""
        extra = LINES_SETTINGS_S if self.asked.lines else 0.0
        return min(MAX_SECONDS, seconds + extra)

    @property
    def line_points(self) -> int:
        return self.points if self.asked.lines else 0

    @property
    def lines_s(self) -> float:
        # The bench took 9.1 s for 1.25M points, 2026-12-21.
        return self.line_points * 4 / 505000

    @property
    def total_s(self) -> float:
        return len(self.asked.channels) * self.transfer_s + self.lines_s

    @property
    def carries(self) -> str:
        """The transfers, for a refusal."""
        parts = []
        if channels := len(self.asked.channels):
            parts.append(
                f"{self.points} points × {self.width} bytes × {channels} channels"
            )
        if self.asked.lines:
            parts.append(f"{self.points} points × 4 bytes for the digital lines")
        return " + ".join(parts)

    def check_space(
        self, store: CaptureStore, channels: int, *, digital_points: int = 0
    ) -> None:
        """Count analog channels and, if present, one digital collection."""
        from beamfind.scope.captures import MAX_CHANGE_ROWS

        expected = (self.points * self.width + 64 * 1024) * channels
        if digital_points:
            # Two bytes per stored word and up to 48 bytes per change row.
            expected += digital_points * 2 + MAX_CHANGE_ROWS * 48
        store.check_space(expected)


@dataclass(frozen=True)
class _Plan(_Transfer):
    timeout_s: float
    force: bool
    spans: _Spans
    ceiling: float

    @property
    def pretrigger_s(self) -> float:
        return self.spans.before + FILL_MARGIN_S

    @property
    def fill_s(self) -> float:
        return self.spans.after

    @property
    def placed(self) -> bool:
        # The delay as read places the trigger in the record (Prog 2-168).
        # Otherwise the fill before it and after it can each be up to a whole
        # record, but together make one record.
        return self.spans.before + self.spans.after <= self.spans.longest

    def trigger_deadline(
        self,
        started: float,
        ready_at: float | None,
        *,
        shown_at: float | None = None,
        armed_at: float | None = None,
    ) -> float:
        """The latest a trigger is waited for: the margin and the timeout after the
        longest pre-trigger fill. Where the trigger's place isn't read, a READY
        that counted (``ready_at``) shows the fill was done, so it's then the
        margin and the timeout after that READY, if sooner, but never sooner than
        the latest a trigger anywhere in the record completes by ``end``. A READY
        counted while the fill went on is followed by ARMED, which refuses, unless
        the display caught up within the margin.

        The timeout counts after the fill as the scope shows it, however slow: a
        read just after the timeout from ``shown_at`` (``SHOWN_READ_S``), if later,
        so a trigger within the timeout after that READY is seen. ``shown_at`` is
        this Single's READY: a fresh one's first read, or a held one's when it
        counted. A fill shown done before the deadline above keeps it, so a fast
        fill accepts no later trigger than before. Until a READY
        counts, ARMED read at ``armed_at``, at or after the margin and the timeout,
        shows the fill still going on, so the wait goes on for its READY. Whatever
        this allows, the wait ends by ``end``, which the budget admits."""
        latest = started + self.pretrigger_s + self.timeout_s
        end = self.end(started)
        deadline = latest
        if not self.placed and ready_at is not None:
            fills = self.spans.longest - self.spans.after
            deadline = min(
                latest,
                FILL_MARGIN_S + self.timeout_s + max(started + fills, ready_at),
            )
        if shown_at is not None:
            return max(deadline, min(shown_at + self.timeout_s + SHOWN_READ_S, end))
        if armed_at is not None and armed_at >= latest:
            return end
        return deadline

    def end(self, started: float) -> float:
        """Bound the first acquisition alone until a trigger is established."""
        return started + FILL_MARGIN_S + self.timeout_s + self.spans.longest + 1

    @property
    def remaining_average_s(self) -> float:
        """Time for the natural acquisitions after the first trigger's record.
        Forced captures reserve their own cadence for the missing records."""
        if self.force:
            return 0.0
        return (self.expected - 1) * (self.spans.longest + self.spans.rearm_s)

    @property
    def force_gap_s(self) -> float:
        # Allow a record plus 0.06 s to rearm, 0.27 s for a force in
        # READY and 0.02 s margin. The extra 0.09 s before a delayed
        # natural edge can trigger overlaps the force wait.
        return max(FORCE_S, self.spans.longest + 0.35)

    def budget(self, ctx: SequenceContext, slow_s: float) -> None:
        """``slow_s`` is what a slow scope needs beyond the preparation's 5 s."""
        if self.force or self.expected == 1:
            extra = self.force_gap_s * (self.expected - 1) if self.force else 0
            more = f"{extra:g} s for forces, {self.expected} acquisitions"
        else:
            extra = self.remaining_average_s
            later = self.expected - 1
            more = (
                f"{self.spans.longest * later:g} s for the {later} records after the first"
                f" + {self.spans.rearm_s * later:g} s to rearm, {self.expected} acquisitions"
            )
        transfer = self.total_s
        if self.placed:
            pre, fill = self.pretrigger_s, self.fill_s
            filling = f"{pre:g} s pre-trigger + {fill:g} s fill"
        else:
            pre, fill = FILL_MARGIN_S + self.spans.longest, 0.0
            filling = (
                f"{pre:g} s pre-trigger and fill together ({self.spans.longest:g} s "
                f"for the record, the trigger's place in it unread, "
                f"+ {FILL_MARGIN_S:g} s)"
            )
        seconds = 5 + slow_s + self.timeout_s + pre + fill + 3 * transfer + 10 + extra
        if seconds > MAX_SECONDS:
            # Keep enough precision to show why a near-limit call was refused.
            duration = (
                f"{seconds:.2f}" if round(seconds, 2) > MAX_SECONDS else str(seconds)
            )
            raise ToolError(
                f"capture needs {duration} s, over the 120 s limit "
                f"({self.carries}, "
                f"{5 + slow_s:g} s preparation + {self.timeout_s:g} s timeout + {filling} "
                f"+ 3 × {transfer:.3f} s transfer + 10 s margin + {more})",
                unit=ctx.unit.name,
            )
        # The worker admitted this call with the ceiling. Charge the preflight
        # to this same item's deadline, beginning before HEADer OFF.
        ctx.deadline -= MAX_SECONDS - self.allowed_s(seconds)

    def fetch_seconds(self) -> float:
        """A fetch's time, from its call: 5 s preparation, its timeout, the most
        of a record after the trigger (``_spans``: the trigger can be anywhere
        in it), 3 times its transfers' estimate and a 10 s margin."""
        transfer = self.total_s
        return 5 + self.timeout_s + self.spans.after + 3 * transfer + 10

    def check_fetch(self, unit: str) -> float:
        """Refuse a fetch over the 120 s limit; otherwise the time it may take."""
        seconds = self.fetch_seconds()
        if seconds > MAX_SECONDS:
            duration = (
                f"{seconds:.2f}" if round(seconds, 2) > MAX_SECONDS else str(seconds)
            )
            raise ToolError(
                f"the fetch needs {duration} s, over the 120 s limit "
                f"({self.carries}, "
                f"5 s preparation + {self.timeout_s:g} s timeout + "
                f"{self.spans.after:g} s after the trigger "
                f"+ 3 × {self.total_s:.3f} s transfer + 10 s margin)",
                unit=unit,
            )
        return self.allowed_s(seconds)


def _acquisitions_per_record(driver: CountingScope, ctx: SequenceContext) -> int:
    unit = driver.unit.name
    # Unlike acquisition_get, these two queries don't read a pre-RUN count.
    # Preserve the actual mode word in a refusal, including panel-only modes.
    mode = ctx.query("acquire.mode").strip(" \t\r\n").upper()
    count = 1
    if mode in ("AVE", "AVERAGE"):
        word = ctx.query("acquire.numavg").strip(" \t\r\n")
        if (
            not word.isascii()
            or not word.removeprefix("+").isdecimal()
            or int(word) not in driver.capabilities.average_counts
        ):
            raise ToolError("couldn't read the average count", unit=unit)
        count = int(word)
    elif mode not in ("SAM", "SAMPLE"):
        raise ToolError(
            f"capture requires Sample or Average, acquisition mode read {mode!r}",
            unit=unit,
        )
    return count


def _preflight(
    driver: CountingScope, ctx: SequenceContext, args: CaptureIn, store: CaptureStore
) -> _Plan:
    unit = driver.unit.name
    asked = _asked(driver, ctx, args.channels)
    count = _acquisitions_per_record(driver, ctx)
    base = driver.timebase_get(ctx)
    points, scale = base.record_length_actual, base.seconds_per_div
    if points is None or scale is None:
        raise ToolError(
            "couldn't read the time per division and record length", unit=unit
        )
    driver.check_single(ctx, base, asked.names)
    plan = _Plan(
        points,
        1 if count == 1 else 2,
        count,
        10 if args.timeout_s is None else args.timeout_s,
        args.if_no_trigger == "force",
        _placed(driver, ctx, base, asked),
        ctx.deadline,
        asked=asked,
    )
    plan.check_space(store, len(asked.channels), digital_points=plan.line_points)
    caps = driver.capabilities
    slow_s = caps.setup_s
    if caps.turn_on_s:
        off = [ch for ch in asked.channels if not driver.channel_on(ctx, ch)]
        slow_s += caps.turn_on_s * len(off)
    plan.budget(ctx, slow_s)
    return plan


def _placed(
    driver: CountingScope, ctx: SequenceContext, base: Timebase, asked: _Asked
) -> _Spans:
    place = driver.record_place(ctx, base, asked.names)
    divisions = driver.capabilities.record_divisions
    return _spans(base, ctx.unit.name, divisions, place)


def _zero(driver: CountingScope, ctx: SequenceContext) -> bool:
    """Bring the stopped scope's count to 0 before RUN, if the family can
    (``zero_count``), and say whether it is. Any count after RUN is then a new record's,
    also when that was over before the first look at it. It has to read 0 twice, and
    without that nothing is armed."""
    if not driver.zeroes_count:
        return False
    driver.zero_count(ctx)
    until = ctx.clock() + COUNT_SETTLE_S
    zeros = 0
    while zeros < 2:
        ctx.check_cancelled()
        zeros = zeros + 1 if driver.poll_acquisition_counter(ctx) == 0 else 0
        if ctx.clock() >= until and not zeros:
            raise ToolError(
                "the scope's acquisition count didn't go to 0 before the start, so a new"
                " record couldn't be told from the old one. Nothing was started",
                unit=ctx.unit.name,
                next_step="call again, and leave the scope's panel alone meanwhile",
            )
        driver.sleep(ZERO_POLL_S)
    driver.count_restarted()
    return True


def _force(seq: CaptureSequence, plan: _Plan) -> None:
    ctx = seq.ctx
    # Keep the first wait's history. READY can be stale for the entire fill.
    # Once READY was read on a settled display the fill was done, and a force
    # sent while ARMED acts when the fill ends (bench 2026-12-13), so one
    # more poll is enough; a held READY wouldn't count until the fill and the
    # settle time had passed again, too late for the record's fill after it.
    until = min(ctx.deadline - 5, ctx.clock() + 2 + plan.pretrigger_s)
    if seq.settled_at is not None:
        until = ctx.clock()
    ready = wait_ready(
        seq, pretrigger_s=plan.pretrigger_s, deadline=until, force_average=seq.average
    )
    if seq.restarted or not seq.running or not ready.reset_seen:
        return
    # Average can read TRIG between acquisitions (bench 2026-12-13). Even
    # the first natural trigger may have preceded the first READY poll.
    if not ready.ready and not ready.triggered_first and seq.settled_at is None:
        return
    if not plan.average and seq.triggered_at is not None:
        # A signal can arrive during the extra wait for a trustworthy READY.
        # It still gets its post-trigger fill, without a force from us.
        wait_done(
            seq,
            deadline=min(ctx.deadline - 2, seq.triggered_at + plan.fill_s + 1),
            ready=ready,
        )
        return
    # NUMACq can lag by more than one fast force interval. Pace this many
    # attempts by the fill time, then ask how many are still missing. Only
    # the scope's stopped state and settled count establish completion.
    while seq.running and not seq.restarted:
        # The last acquisition can finish between STATE? and NUMACq?.
        # Even a batch of zero forces needs the completion poll below.
        missing = plan.expected - seq.count
        for remaining in range(missing, 0, -1):
            if ctx.remaining_s() < 5 + plan.force_gap_s * (remaining - 1):
                raise ToolError(
                    "can't finish the forces with 5 s left", unit=seq.driver.unit.name
                )
            seq.driver.force_trigger(ctx)
            seq.forced = True
            if remaining > 1:
                until = ctx.clock() + plan.force_gap_s
                # Fit the last poll inside the gap. Starting it when the
                # next force is due adds four query times to every record.
                poll_s = 0.0
                while seq.pause(until - poll_s):
                    start = ctx.clock()
                    seq.poll()
                    if not seq.running or seq.restarted:
                        return
                    poll_s = ctx.clock() - start
                # A shorter poll can leave time to wait, but too little
                # for another poll at the observed cost.
                while seq.pause(until):
                    pass
        if missing > 0 and ctx.remaining_s() < 5:
            raise ToolError(
                "can't finish the forces with 5 s left", unit=seq.driver.unit.name
            )
        last = ctx.clock()
        wait_done(
            seq,
            deadline=min(ctx.deadline - 2, last + plan.fill_s + 1),
            ready=ready,
        )
        if not plan.average or seq.count >= plan.expected:
            return
        # A slow Average can need longer to rearm than to finish its last
        # record. Only a retry incurs this extra wait. It can run past the
        # time admitted, up to the worker's 120 s ceiling, so it can take
        # the transfer reserve: the fetch then refuses if too little is left
        # to transfer each channel safely.
        retry_at = last + plan.force_gap_s
        extra = retry_at - ctx.clock()
        if seq.running and not seq.restarted and extra > 0:
            ctx.deadline = min(plan.ceiling, ctx.deadline + extra)
            wait_done(seq, deadline=min(ctx.deadline - 2, retry_at), ready=ready)


def _wait(
    seq: CaptureSequence, plan: _Plan, window: tuple[float, float] | None = None
) -> float:
    """Wait for the trigger and the record. A fetch gives its own ``window``: the
    latest a trigger is waited for, counted from the fetch, and the latest its
    record's fill is then waited for."""
    ctx = seq.ctx

    def deadline() -> float:
        if window is not None:
            latest, end_by = window
            if seq.triggered_at is None:
                return latest
            return max(latest, min(seq.triggered_at + plan.fill_s + 1, end_by))
        filled = seq.ready_at
        if plan.force and seq.settled_at is not None:
            # A force follows, and its record must fit in the time admitted,
            # so the timeout runs from the first READY that showed the fill
            # was done, even before it counts.
            filled = seq.settled_at if filled is None else min(filled, seq.settled_at)
        armed = (
            seq.state_at
            if seq.state == "armed" and seq.reset_seen and seq.triggered_at is None
            else None
        )
        # A force's record must fit in the time admitted, so a held READY,
        # counted late, doesn't move its deadline.
        shown = None if plan.force and seq.ready_held else seq.ready_shown_at
        latest = plan.trigger_deadline(
            seq.started, filled, shown_at=shown, armed_at=armed
        )
        if seq.triggered_at is None:
            return latest
        # Allow the rest of a record triggered just before the timeout to fill,
        # within the time admitted.
        end = min(seq.triggered_at + plan.fill_s + 1, plan.end(seq.started))
        return max(latest, end) + plan.remaining_average_s

    counted = 0
    extension = 0.0
    # The last state read goes out at or after the deadline, so a trigger just
    # before it is seen, and then given its fill.
    while True:
        seq.poll()
        if seq.restarted or not seq.running:
            break
        assert seq.state_at is not None
        until = deadline() + extension
        if (
            seq.average
            and not plan.force
            and seq.triggered_at is not None
            and counted < seq._high_count < plan.expected
        ):
            # Each natural acquisition can wait for another edge, even
            # on LINE. A new credible count earns time for the next record
            # and rearm plus the same second of grace as the first record.
            # Move both deadlines equally to preserve the transfer reserve.
            counted = seq._high_count
            next_by = seq.state_at + plan.spans.longest + plan.spans.rearm_s + 1
            extra = min(next_by - until, plan.ceiling - ctx.deadline)
            if extra > 0:
                ctx.deadline += extra
                extension += extra
                until += extra
        if seq.state_at >= until:
            break
        seq.pause(until)
    if seq.running and not seq.restarted and seq.reset_seen:
        if plan.force:
            _force(seq, plan)
        elif seq.triggered_at is not None:
            raise ToolError(
                "the scope triggered but the record didn't complete in time",
                unit=seq.driver.unit.name,
            )
        else:
            raise ToolError(
                f"no trigger in {plan.timeout_s:g} s; scope stopped; nothing captured",
                unit=seq.driver.unit.name,
            )
    waited = ctx.clock() - seq.started
    if seq.mode_changed:
        raise ToolError(MODE_CHANGED, unit=seq.driver.unit.name)
    if seq.restarted:
        raise ToolError(
            f"{NOT_NEW}. Possible panel restart during the acquisition",
            unit=seq.driver.unit.name,
        )
    if (
        not seq.reset_seen
        or seq.running
        or settle_count(seq, expected=plan.expected) is None
    ):
        raise ToolError(NOT_NEW, unit=seq.driver.unit.name)
    return waited


def _check_record(driver: CountingScope, ctx: SequenceContext, expected: int) -> None:
    ctx.check_cancelled()
    running = driver.poll_running(ctx)
    count = driver.poll_acquisition_counter(ctx)
    if running or count != expected:
        raise ToolError(PANEL, unit=ctx.unit.name)


def _settings(seq: CaptureSequence, plan: _Plan) -> dict:
    driver, ctx = seq.driver, seq.ctx
    trigger = driver.trigger_get(ctx)
    if trigger.mode is None:
        raise ToolError(
            "couldn't read the trigger mode after the acquisition", unit=ctx.unit.name
        )
    if trigger.mode != "normal":
        raise ToolError(MODE_CHANGED, unit=ctx.unit.name)
    acq = driver.acquisition_get(ctx)
    base = driver.timebase_get(ctx)
    if (
        acq.running is not False
        or acq.numacq != plan.expected
        or acq.mode != ("average" if plan.average else "sample")
        or (plan.average and acq.averages != plan.expected)
        or base.record_length_actual != plan.points
    ):
        raise ToolError(NOT_NEW, unit=ctx.unit.name)
    return {
        "trigger": shown(trigger),
        "acquisition": shown(acq),
        "timebase": shown(base),
        "channels": {
            ch: shown(driver.channel_get(ctx, ch)) for ch in plan.asked.channels
        },
    }


def _settings_now(
    driver: CountingScope, ctx: SequenceContext, plan: _Plan
) -> dict | None:
    """What a capture compares its settings with at its end, on a scope whose count
    doesn't show that one was changed at the panel. None on any other."""
    if not driver.zeroes_count:
        return None
    return {
        "timebase": shown(driver.timebase_get(ctx)),
        "trigger": shown(driver.trigger_get(ctx)),
        "channels": {
            ch: shown(driver.channel_get(ctx, ch)) for ch in plan.asked.channels
        },
    }


def _line_settings(
    driver: CountingScope,
    ctx: SequenceContext,
    asked: _Asked,
    *,
    on_screen: bool = False,
) -> dict[str, LineSettings]:
    """Every digital line's settings, read once for all of them, or none if no line
    was asked for. Refuse unless each line asked for reads as on: the scope sends an
    off line's samples too, but they aren't meant to be read. The record on screen
    has every line, so one turned on now can be read from it."""
    if not asked.lines:
        return {}
    settings = driver.digital_get(ctx, timebase=False).lines
    for line in asked.lines:
        on = settings[line].enabled
        if on is None:
            raise ToolError(f"couldn't read whether {line} is on", unit=ctx.unit.name)
        if not on:
            raise ToolError(
                f"{line} is off, so its samples can't be used",
                unit=ctx.unit.name,
                next_step=f"turn {line} on, then read the screen again"
                if on_screen
                else f"turn {line} on, then take a new capture",
            )
    return settings


def _store_lines(
    stage: CaptureStaging,
    asked: _Asked,
    samples: DigitalSamples,
    settings: dict[str, LineSettings],
    trigger: dict,
) -> list[str]:
    """Stage the digital record, and return what couldn't be read of its settings.
    A label or threshold among that is left out, never made up."""
    labels = {
        line: label
        for line in asked.lines
        if (label := settings[line].label) is not None
    }
    thresholds = {}
    for pod, first in PODS.items():
        # The eight lines share one setting, so any that read gives it.
        n = int(first[1:])
        volts = {settings[line].threshold_v for line in _LINES[n : n + 8]} - {None}
        if len(volts) == 1:
            thresholds[pod] = volts.pop()
    active = {
        "edge": ("source", "slope"),
        "pattern": ("pattern", "when"),
        "state": ("pattern", "clock"),
    }.get(trigger["type"], ())
    stage.add_digital(
        samples.data,
        asked=asked.lines,
        on=[line for line, read in settings.items() if read.enabled],
        labels=labels,
        thresholds_v=thresholds,
        t0_s=samples.t0_s,
        dt_s=samples.dt_s,
        points=samples.points,
        record_length=samples.record_length,
        trigger={name: trigger[name] for name in ("type", *active)},
        raw=samples.raw,
    )
    return [
        *(f"{line}'s label" for line in asked.lines if line not in labels),
        *(f"the {pod} threshold" for pod in PODS if pod not in thresholds),
        *(f"whether {n} is on" for n, read in settings.items() if read.enabled is None),
    ]


class _ScreenRead:
    """Keep an on-screen waveform's read deadline inside its busy marker.

    waveform_read chooses the marker duration from the record length it
    discovers, which can differ from today's timebase. Delegate all I/O to
    the same worker context, shortening its deadline only inside that marker.
    """

    # For a family whose record doesn't say all of the settings it was made with, and whether
    # the count shows that none was changed since.
    reads_screen = True

    def __init__(self, ctx: SequenceContext, unchanged: bool):
        self.ctx = ctx
        self.unchanged = unchanged

    def __getattr__(self, name):
        return getattr(self.ctx, name)

    @contextmanager
    def busy(self, seconds: float, reason: str):
        ctx = self.ctx
        deadline = ctx.deadline
        # Leave room for the kernel's minimum 100 ms read timeout.
        limit = ctx.clock() + seconds - 0.2
        with ctx.busy(seconds, reason):
            ctx.deadline = min(deadline, limit)
            try:
                yield
            finally:
                ctx.deadline = deadline


@dataclass
class _Waves:
    """A record as fetched: each channel's waveform, the digital samples if lines were
    asked for, and what couldn't be read of the lines' settings."""

    channels: dict[str, Waveform] = field(default_factory=dict)
    digital: DigitalSamples | None = None
    unread: list[str] = field(default_factory=list)


def _fetch(
    driver: CountingScope,
    ctx: SequenceContext,
    plan: _Transfer,
    stage: CaptureStaging,
    settings: dict,
    lines: dict[str, LineSettings],
) -> _Waves:
    """Transfer and stage each channel, then the digital lines all at once."""
    waves = _Waves()
    suspects = []
    transfer = ctx
    if plan.screen_target is not None:
        transfer = _ScreenRead(ctx, plan.expected > 0 and not driver.zeroes_count)

    def check(what: str, seconds: float) -> None:
        _check_record(driver, ctx, plan.expected)
        if ctx.remaining_s() < seconds + 2:
            raise ToolError(
                f"not enough time left to fetch {what} safely", unit=ctx.unit.name
            )

    for ch, channel in settings["channels"].items():
        check(ch, 3 * plan.transfer_s)
        raw = driver.waveform_read(transfer, ch, width=plan.width)
        _check_record(driver, ctx, plan.expected)
        wf = driver.to_waveform(raw)
        # A new acquisition must match the timebase we armed. For an older
        # record waveform_read verifies its own full length against WAVFrm?.
        if plan.screen_target is not None:
            # The composition follows the live mode (Prog 2-126, B-2).
            # WFID can still describe a record from before a restore. Do
            # not keep a narrow transfer of an Average, or the converse.
            # A scope that has no word for it leaves it out.
            composition = "SINGULAR_YT" if plan.average else "COMPOSITE_YT"
            if wf.provenance.get("composition", composition) != composition:
                raise ToolError(PANEL, unit=ctx.unit.name)
            description = wf.provenance["wfid"].rsplit(",", 1)[-1].strip()
            other = "Sample" if plan.average else "Average"
            if description.lower() == f"{other.lower()} mode":
                raise ToolError(
                    f"{ch}'s record says {other} but the current acquisition mode"
                    " differs, so the transfer can't be verified",
                    unit=ctx.unit.name,
                )
        elif wf.codes.size != plan.points:
            raise ToolError(PANEL, unit=ctx.unit.name)
        unsure = plan.screen_target is not None and driver.zeroes_count
        if (plan.expected == 0 or unsure) and driver.may_be_placeholder(wf):
            suspects.append(ch)
        elif driver.zeroes_count and driver.may_be_placeholder(wf):
            ctx.note(
                f"All of {ch}'s samples are the lowest there is. Either the signal lay below"
                " the screen throughout, or the channel was off as the record was taken."
            )
        waves.channels[ch] = driver.keep_channel(stage, raw, wf, channel)
    if plan.asked.lines:
        check("the digital lines", 3 * plan.lines_s + LINES_TRANSFER_S)
        raw = driver.digital_read(transfer, plan.asked.lines)
        _check_record(driver, ctx, plan.expected)
        waves.digital = driver.to_digital(raw)
        waves.unread = _store_lines(
            stage, plan.asked, waves.digital, lines, settings["trigger"]
        )
    if suspects:
        names, one = " and ".join(suspects), len(suspects) == 1
        again = f"read it again without {names}. A new capture would replace it"
        # The lines' samples show that there is a recording, and so does a count, or a
        # channel that has one.
        others = len(waves.channels) > len(suspects)
        if (
            waves.digital is not None
            or plan.expected
            or (others and driver.zeroes_count)
        ):
            raise ToolError(
                f"the scope has a recording, but {names} {'is' if one else 'are'} off"
                f" the scale throughout in it, or {'isn' if one else 'aren'}'t part of"
                " it",
                unit=ctx.unit.name,
                next_step=(
                    again
                    if others or waves.digital is not None
                    else "take a new capture, with the trace back on the screen"
                ),
            )
        was = "was" if one else "were"
        later = f", or {names} {was} turned on after it" if driver.zeroes_count else ""
        raise ToolError(
            f"either the scope has no recording{later}, or {names} {was} off the scale"
            " throughout",
            unit=ctx.unit.name,
            next_step=again
            if len(waves.channels) > len(suspects)
            else "take a new capture, with a longer timeout or a trigger that comes, and"
            " with a larger volts_per_div if the signal was off the scale",
        )
    # A RUN can leave the previous count visible for 0.46 s (bench 2026-12-13).
    driver.sleep(0.5)
    if (
        plan.screen_target is not None
        and _acquisitions_per_record(driver, ctx) != plan.screen_target
    ):
        raise ToolError(PANEL, unit=ctx.unit.name)
    _check_record(driver, ctx, plan.expected)
    return waves


def _run_state(driver: CountingScope, ctx: SequenceContext) -> str | None:
    running = driver.running(ctx)
    if running is None:
        return None
    return driver.stop_after(ctx) if running else "stopped"


def _stop(
    driver: CountingScope, ctx: SequenceContext, seq: CaptureSequence | None = None
) -> bool | None:
    """Confirm STOP and return the run state observed at the write."""
    # An unfinished Sample can't have added to the count after its reset. An
    # Average's last one can still be on its way at STOP.
    zero = seq is not None and seq.reset_seen and not seq.average and seq.count == 0
    was_running, running = driver.stop_and_check(ctx, count=0 if zero else None)
    if running is not False:
        raise ToolError("couldn't confirm that the scope stopped", unit=ctx.unit.name)
    return was_running


def _cleanup(
    driver: CountingScope,
    ctx: SequenceContext,
    restore: str | None,
    seq: CaptureSequence | None,
) -> bool | None:
    stopped = False
    with ctx.cleanup():
        try:
            before = _stop(driver, ctx, seq)
            stopped = True
            driver.end_single(ctx)
            return before
        finally:
            # A failed confirmation mustn't prevent the put-back. Ambiguous
            # I/O, including during cleanup itself, belongs to recovery.
            if restore and ctx.transport is not None and not ctx.transport.poisoned:
                accepted = driver.trigger_set(ctx, TriggerChange(mode=restore))
                if accepted.mode != restore:
                    raise ToolError(
                        "couldn't confirm the original trigger mode was restored",
                        unit=ctx.unit.name,
                    )
                # A sequence exists only once Normal was confirmed and armed.
                if (
                    stopped
                    and seq is not None
                    and restore != "normal"
                    and not driver.zeroes_count
                ):
                    driver.count_restarted()


def _say_left(ctx: SequenceContext, unit: str, restore: str | None) -> None:
    """After a lost reply nothing more is sent, so the trigger mode stays as the call set
    it, and the next one would take that for the user's."""
    lost = ctx.transport is None or ctx.transport.poisoned
    if lost and ctx.wrote and restore not in (None, "normal"):
        ctx.note(
            f"{unit}'s trigger mode was {restore}, and this call may have left it at normal."
            f" Set it with {unit}_configure before the next recording."
        )


def _turn_on(
    driver: CountingScope, ctx: SequenceContext, names: list[str], points: int
) -> None:
    """Turn them on. On a scope where more channels can leave each a shorter record than
    the ``points`` that the call was planned with, stop there if it did."""
    for name in names:
        if name in _LINES:
            read = driver.line_set(ctx, name, enabled=True)
        else:
            read = driver.channel_set(ctx, name, ChannelChange(enabled=True))
        if read.enabled is not True:
            raise ToolError(f"couldn't confirm {name} is on", unit=ctx.unit.name)
    if not (names and driver.zeroes_count):
        return
    if (now := driver.timebase_get(ctx).record_length_actual) != points:
        raise ToolError(
            f"with {' and '.join(names)} on, the record length changed from {points} to"
            f" {now or 'one that was not read'}. Nothing was recorded",
            unit=ctx.unit.name,
            next_step="call again. The channels stay on, and the scope is stopped",
        )


def capture_new(
    driver: CountingScope,
    ctx: SequenceContext,
    args: CaptureIn,
    store: CaptureStore,
    session: str,
) -> CaptureOut:
    identity = ctx.unit.identity
    assert identity is not None
    plan = _preflight(driver, ctx, args, store)
    # An unknown selection reply refuses. Resolve every channel and line
    # before the first enable so a later refusal leaves all of them alone.
    turn_on = [name for name in plan.asked.names if not _is_on(driver, ctx, name)]
    original = driver.trigger_get(ctx).mode
    if original is None:
        raise ToolError(
            "couldn't read the trigger mode before arming", unit=ctx.unit.name
        )

    if _run_state(driver, ctx) is None:
        raise ToolError("couldn't read the run state before arming", unit=ctx.unit.name)
    with store.stage() as stage:
        restore = None
        before_stop = None
        seq = None
        try:
            _turn_on(driver, ctx, turn_on, plan.points)
            _stop(driver, ctx)
            restore = original
            if driver.trigger_set(ctx, TriggerChange(mode="normal")).mode != "normal":
                raise ToolError(
                    "couldn't confirm Normal trigger mode", unit=ctx.unit.name
                )
            settings_at_start = _settings_now(driver, ctx, plan)
            zeroed = _zero(driver, ctx)  # after every setting, right before RUN
            driver.arm_single(ctx)
            seq = CaptureSequence(
                driver,
                ctx,
                ctx.clock(),
                plan.pretrigger_s,
                earliest_s=plan.spans.earliest,
                shortest_record_s=plan.spans.shortest,
                average=plan.average,
                expected=plan.expected,
                normal_set=True,
                reset_seen=zeroed,
                zeroed=zeroed,
            )
            if driver.stop_after(ctx) != "sequence":
                raise ToolError(NOT_NEW, unit=ctx.unit.name)
            waited = _wait(seq, plan)
            driver.completed_acquisition()
            taken = driver.services.wall()
            settings = _settings(seq, plan)
            lines = _line_settings(driver, ctx, plan.asked)
            waves = _fetch(driver, ctx, plan, stage, settings, lines)
            if settings_at_start is not None:
                settled = _settings(seq, plan)
                _check_unchanged(settings_at_start, settled, ctx.unit.name, "start")
        finally:
            if ctx.wrote and ctx.transport is not None and not ctx.transport.poisoned:
                before_stop = _cleanup(driver, ctx, restore, seq)
            _say_left(ctx, ctx.unit.name, restore)

        return _publish(
            ctx,
            store,
            plan,
            stage,
            before_stop,
            waves,
            taken=taken,
            session=session,
            trigger_wall=seq.trigger_wall,
            label="forced" if seq.forced else "triggered",
            bracket=None,
            waited=waited,
            turn_on=turn_on,
            settings=settings,
        )


def _partial(driver: CountingScope, count: int, target: int) -> ToolError:
    # NUMAVG can change without clearing a completed record's count.
    readings = f"the acquisition count is {count}, NUMAVG is {target}"
    if count < min(driver.capabilities.average_counts):
        reason = f"partial Average: {readings}"
    else:
        reason = (
            "can't establish Average completion from the current settings "
            f"({readings}). The record may be partial"
        )
    return ToolError(reason, unit=driver.unit.name, next_step="re-run the capture")


def capture_on_screen(
    driver: CountingScope,
    ctx: SequenceContext,
    args: CaptureIn,
    store: CaptureStore,
    session: str,
) -> CaptureOut:
    """Read a stopped record. There is no arm, STOP or trigger to put back."""
    unit = ctx.unit.name
    if driver.poll_running(ctx):
        raise ToolError(
            "the scope is running",
            unit=unit,
            next_step="press Single or Stop, or take a new capture",
        )
    asked = _asked(driver, ctx, args.channels)
    # NUMACq can lag both a completion and a stopped change (up to 1 s on the
    # bench, 2026-12-13), including our own trigger-mode put-back. Let it settle.
    driver.sleep(COUNT_SETTLE_S)
    ctx.check_cancelled()
    target = _acquisitions_per_record(driver, ctx)
    average = target != 1
    running = driver.poll_running(ctx)
    if running:
        raise ToolError(PANEL, unit=unit)
    count = driver.poll_acquisition_counter(ctx)
    acq = AcquisitionSettings(
        mode="average" if average else "sample",
        averages=target if average else None,
        numacq=count,
        running=running,
    )
    same = driver.judge_count(count, target)
    warnings = []
    if same and driver.stopped_single_wall is not None:
        at = time.localtime(driver.stopped_single_wall)
        warnings.append(
            STOPPED_SINGLE.format(time=time.strftime("%Y-%m-%d %H:%M:%S", at))
        )
    if count == 0:
        warnings.append(COUNT_ZERO)
        if average:
            warnings.append(AVERAGE_UNKNOWN)
    elif count < target:
        if not warnings:
            raise _partial(driver, count, target)
        warnings.append(PARTIAL_AVERAGE.format(count=count, target=target))
    if count and driver.zeroes_count:
        warnings.append(COUNT_SAYS_NOTHING)

    channels = {}
    for ch in asked.channels:
        channel = driver.channel_get(ctx, ch)
        if channel.enabled is None:
            raise ToolError(f"couldn't read whether {ch} is on", unit=unit)
        if not channel.enabled:
            raise ToolError(f"{ch} is off, so its record can't be read", unit=unit)
        driver.check_restored_channel(ch)
        channels[ch] = shown(channel)
    lines = _line_settings(driver, ctx, asked, on_screen=True)
    for line in asked.lines:
        driver.check_restored_channel(line)
    settings = {
        "trigger": shown(driver.trigger_get(ctx)),
        "acquisition": shown(acq),
        "timebase": shown(driver.timebase_get(ctx)),
        "channels": channels,
    }
    # A restore can change the live length without changing the record.
    # Allow for the family's longest actual record (Prog 2-129, B-1).
    plan = _Transfer(
        1_250_000,
        2 if average else 1,
        count,
        screen_target=target,
        asked=asked,
    )
    plan.check_space(store, len(channels), digital_points=plan.line_points)
    ctx.deadline -= MAX_SECONDS - (5 + 3 * plan.total_s + 10)
    taken = driver.services.wall()
    with store.stage() as stage:
        waves = _fetch(driver, ctx, plan, stage, settings, lines)
        return _publish(
            ctx,
            store,
            plan,
            stage,
            None,
            waves,
            taken=taken,
            session=session,
            label="reused",
            trigger_wall=None,
            bracket=None,
            waited=0,
            turn_on=[],
            settings=settings,
            warnings=warnings,
        )


def _line_notes(plan: _Transfer, waves: _Waves, *, reused: bool) -> list[str]:
    """What a reader of the lines' record needs to know, each once."""
    digital = waves.digital
    if digital is None:
        return []
    notes = []
    if reused:
        notes.append(LINES_REUSED_NOTE)
    if plan.average:
        notes.append(NOT_AVERAGED_NOTE)
    for wf in waves.channels.values():
        if (wf.codes.size, wf.dt) != (digital.points, digital.dt_s):
            notes.append(
                f"The digital lines have {digital.points} samples {digital.dt_s:g} s"
                f" apart, and the channels have {wf.codes.size} samples {wf.dt:g} s"
                " apart. Match them by time, never by sample number."
            )
            break
    if waves.unread:
        notes.append(
            f"Couldn't read {', '.join(waves.unread)}, so the capture leaves that out."
        )
    return notes


def _digital_capture(
    store: CaptureStore, record: CaptureRecord, samples: DigitalSamples
) -> DigitalCapture:
    import numpy as np

    digital = record.digital
    assert digital is not None
    note = None
    if digital.changes.state == "too busy":
        note = (
            f"The lines asked for change at {digital.changes.rows - 1} samples, too"
            " often for a change list. digital.bin has every sample."
        )
    return DigitalCapture(
        summary=digital_summary(np.frombuffer(samples.data, dtype="<u2"), digital),
        changes=digital.changes,
        note=note,
        paths_on_beamfind=store.digital_paths(record.id, digital),
    )


def _publish(
    ctx: SequenceContext,
    store: CaptureStore,
    plan: _Transfer,
    stage: CaptureStaging,
    before_stop: bool | None,
    waves: _Waves,
    *,
    taken: float,
    session: str,
    trigger_wall: float | None,
    label: Literal["triggered", "forced", "reused"],
    bracket: tuple[float, float] | None,
    waited: float,
    turn_on: list[str],
    settings: dict,
    warnings: Sequence[str] = (),
    stimulus: tuple[str, float, str] | None = None,
    note: str | None = None,
) -> CaptureOut:
    """Keep a verified record. A new Single must also pass the clean-up's STOP.
    A fetch's ``stimulus`` and its verdict's ``note`` go with it."""
    identity = ctx.unit.identity
    assert identity is not None
    if label != "reused" and before_stop is not False:
        raise ToolError(
            PANEL if before_stop else "couldn't verify the final run state",
            unit=ctx.unit.name,
        )
    ctx.check_cancelled()
    summaries = {ch: channel_summary(wf) for ch, wf in waves.channels.items()}
    notes = [] if label == "forced" else [PANEL_NOTE]
    if label == "reused":
        notes.insert(0, REUSED_NOTE)
    if note is not None:
        notes.append(note)
    when = settings["trigger"].get("when") or ""
    if label == "triggered" and when.startswith(("longer_than", "shorter_than")):
        notes.append(ENDED_NOTE)
    notes += _line_notes(plan, waves, reused=label == "reused")
    warnings = list(warnings)
    for ch, stats in summaries.items():
        if stats.clipped:
            warnings.append(f"{ch} has {stats.clipped} clipped samples")
        if stats.sentinels:
            warnings.append(f"{ch} has {stats.sentinels} sentinel codes")
    ctx.check_cancelled()
    record = stage.publish(
        unit=ctx.unit.name,
        model=identity.row.idn_model,
        firmware=identity.firmware,
        taken_wall=taken,
        session_public_id=session,
        label=label,
        bracket=bracket,
        stimulus=stimulus,
        numacq=plan.expected,
        averages=settings["acquisition"]["averages"] if plan.average else None,
        settings=settings,
        notes=notes,
        warnings=warnings,
    )
    return CaptureOut(
        capture_id=record.id,
        trigger=record.label,
        trigger_wall=trigger_wall,
        waited_s=waited,
        channels_turned_on=turn_on,
        summaries=summaries,
        digital=waves.digital and _digital_capture(store, record, waves.digital),
        settings=settings,
        bracket=bracket,
        stimulus=stimulus,
        notes=record.notes,
        warnings=warnings,
    )


def _arm_plan(
    driver: CountingScope, ctx: SequenceContext, args: ArmIn, store: CaptureStore
) -> tuple[_Plan, str, Timebase]:
    """The arm's checks before any write: Sample only, then the fetch's record
    size and time (at its default timeout) as ``_preflight`` checks a capture's."""
    unit = driver.unit.name
    mode = ctx.query("acquire.mode").strip(" \t\r\n").upper()
    if mode not in ("SAM", "SAMPLE"):
        # An Average Single rearms between its acquisitions, so READY doesn't
        # show it waiting for the first trigger.
        raise ToolError(
            f"an arm requires Sample acquisition, acquisition mode read {mode!r}",
            unit=unit,
        )
    base = driver.timebase_get(ctx)
    points, scale = base.record_length_actual, base.seconds_per_div
    if points is None or scale is None:
        raise ToolError(
            "couldn't read the time per division and record length", unit=unit
        )
    asked = _asked(driver, ctx, args.channels)
    driver.check_single(ctx, base, asked.names)
    spans = _placed(driver, ctx, base, asked)
    plan = _Plan(points, 1, 1, 10, False, spans, ctx.deadline, asked=asked)
    plan.check_space(store, len(asked.channels), digital_points=plan.line_points)
    plan.check_fetch(unit)
    # The arm's own wait must fit too: 5 s preparation, the pre-trigger fill
    # with its margin, 3 s for a slow display, the READY hold, and 5 s left.
    display = 3 + driver.capabilities.run_s
    seconds = 5 + plan.pretrigger_s + display + HOLD_S + 5
    left = ctx.remaining_s()
    if seconds > left:
        raise ToolError(
            f"the arm needs {seconds:g} s to show READY (5 s preparation +"
            f" {plan.pretrigger_s:g} s pre-trigger fill + {display:g} s display + {HOLD_S:g} s"
            f" hold + 5 s margin), more than the {left:.2f} s left of the 120 s"
            " limit; nothing armed",
            unit=unit,
        )
    return plan, mode, base


def _check_arm(seq: CaptureSequence, unit: str) -> None:
    """Refuse an arm whose Single isn't known to be the one sent."""
    if seq.mode_changed:
        raise ToolError(
            "the trigger mode was changed at the panel during the arm; nothing armed",
            unit=unit,
        )
    if seq.restarted:
        raise ToolError(
            "possible panel restart while arming, so the Single waiting isn't"
            " known to be this one; nothing armed",
            unit=unit,
        )


def _hold_ready(seq: CaptureSequence, unit: str) -> None:
    """Keep polling once READY counted: it must hold, with no trigger and no
    stop, for HOLD_S and HOLD_POLLS polls, or the source is already triggering."""
    assert seq.ready_at is not None
    bound = seq.ctx.deadline - 5
    polls = 0
    while True:
        if not seq.pause(bound):
            raise ToolError(
                f"the time admitted ran out while READY held for {HOLD_S:g} s;"
                " nothing armed",
                unit=unit,
            )
        seq.poll()
        polls += 1
        _check_arm(seq, unit)
        if not seq.running or seq.state != "ready":
            raise ToolError(TRIGGERING, unit=unit)
        assert seq.state_at is not None
        if polls >= HOLD_POLLS and seq.state_at >= seq.ready_at + HOLD_S:
            return


def arm_new(
    driver: CountingScope,
    ctx: SequenceContext,
    args: ArmIn,
    store: CaptureStore,
    *,
    session_key: str,
    session_public_id: str,
) -> tuple[ArmOut, PendingArm]:
    """Leave a new Sample Single waiting for its trigger, READY shown: the
    capture's steps 1 to 4, then its readiness wait. Any refusal once a write
    went stops the scope and puts its trigger mode back."""
    unit = ctx.unit.name
    plan, mode, base = _arm_plan(driver, ctx, args, store)
    # As capture_new: every channel and line resolved, and the mode and run state
    # read, before the first write.
    turn_on = [name for name in plan.asked.names if not _is_on(driver, ctx, name)]
    original = driver.trigger_get(ctx).mode
    if original is None:
        raise ToolError("couldn't read the trigger mode before arming", unit=unit)
    if _run_state(driver, ctx) is None:
        raise ToolError("couldn't read the run state before arming", unit=unit)
    restore = None
    armed = False
    seq = None
    try:
        _turn_on(driver, ctx, turn_on, plan.points)
        # What the fetch compares its record's settings with.
        channels = {
            ch: shown(driver.channel_get(ctx, ch)) for ch in plan.asked.channels
        }
        lines = _line_settings(driver, ctx, plan.asked)
        _stop(driver, ctx)
        restore = original
        conditions = driver.trigger_set(ctx, TriggerChange(mode="normal"))
        if conditions.mode != "normal":
            raise ToolError("couldn't confirm Normal trigger mode", unit=unit)
        zeroed = _zero(driver, ctx)
        driver.arm_single(ctx)
        seq = CaptureSequence(
            driver,
            ctx,
            ctx.clock(),
            plan.pretrigger_s,
            earliest_s=plan.spans.earliest,
            shortest_record_s=plan.spans.shortest,
            average=False,
            normal_set=True,
            reset_seen=zeroed,
        )
        if driver.stop_after(ctx) != "sequence":
            raise ToolError(
                "couldn't confirm the scope runs a Single; nothing armed", unit=unit
            )
        # The pre-trigger fill with its margin, and 3 s for a display slow to
        # show READY, or more on a slower scope, within the time admitted.
        slow_s = 3.0 + driver.capabilities.run_s
        bound = min(ctx.deadline - 5, seq.started + plan.pretrigger_s + slow_s)
        ready = wait_ready(seq, pretrigger_s=plan.pretrigger_s, deadline=bound)
        _check_arm(seq, unit)
        if ready.triggered_first:
            raise ToolError(TRIGGERING, unit=unit)
        if not ready.ready:
            raise ToolError(
                f"the scope didn't reach READY in {bound - seq.started:g} s;"
                " nothing armed",
                unit=unit,
            )
        _hold_ready(seq, unit)
        armed = True
    finally:
        if (
            not armed
            and ctx.wrote
            and ctx.transport is not None
            and not ctx.transport.poisoned
        ):
            _cleanup(driver, ctx, restore, seq)
        if not armed:
            _say_left(ctx, unit, restore)
    assert seq.ready_at is not None and ready.ready_wall is not None
    assert seq.ready_request_wall is not None  # the hold confirmed a READY read
    armed_wall = driver.services.wall()
    pending = PendingArm(
        session_key=session_key,
        session_public_id=session_public_id,
        channels=list(plan.asked.names),
        trigger_mode_to_restore=original,
        settings_at_arm={
            "acquisition_mode": mode,
            "timebase": shown(base),
            "trigger": shown(conditions),
            "channels": channels,
            "lines": {line: lines[line] for line in plan.asked.lines},
        },
        since=seq.ready_request_wall,
        armed_wall=armed_wall,
        generation=ctx.unit.generation,
        lease_epoch=driver.services.lease_epoch(unit),
        ready=ready,
        run_at=seq.started,
        plan=plan,
        # No trigger came before the request of the hold's last READY read.
        watch=WatchRecord(last_ready_wall=seq.ready_request_wall),
    )
    out = ArmOut(
        armed_wall=armed_wall,
        ready_after_s=seq.ready_at - seq.started,
        channels_turned_on=turn_on,
        notes=[ARM_NOTE.format(unit=unit)],
    )
    return out, pending


_SETTING_LABELS = {
    "enabled": "on or off state",
    "volts_per_div": "scale",
    "offset_v": "offset",
    "scale_per_div": "scale",
    "amps_per_volt": "amps per volt",
    "position_div": "vertical position",
    "probe_ratio": "probe ratio",
    "probe_type": "probe type",
    "bandwidth_limit": "bandwidth limit",
    "seconds_per_div": "time per division",
    "delay_s": "delay",
    "delay_on": "delay mode",
    "record_length_nominal": "record length",
    "record_length_actual": "acquired record length",
    "level_v": "level",
    "holdoff_s": "holdoff",
}


def _check_unchanged(at_arm: dict, read: dict, unit: str, since: str = "arm") -> None:
    """Refuse a record taken with other timebase, channel or trigger settings than
    the arm's, or a capture's at its start: a change at the panel while armed starts a
    new acquisition, and one after it leaves the record with settings that aren't its."""
    pairs = [("the timebase", at_arm["timebase"], read["timebase"])]
    pairs += [
        (ch, settings, read["channels"].get(ch, {}))
        for ch, settings in at_arm.get("channels", {}).items()
    ]
    was, now = at_arm["trigger"], read["trigger"]
    # Another type or source has other conditions, so what it leaves empty wasn't
    # unread: the change that was read says enough.
    changes = {
        k: v for k, v in was.items() if None not in (v, now.get(k)) and now[k] != v
    }
    pairs.append(("the trigger", changes or was, now))
    for what, before, after in pairs:
        # A setting read at the arm but not now: no evidence either way.
        unread = [
            _SETTING_LABELS.get(k, k.replace("_", " "))
            for k, v in before.items()
            if v is not None and after.get(k) is None
        ]
        if unread:
            raise ToolError(
                f"couldn't read {what}'s {', '.join(unread)}, so can't tell the"
                f" record is the {since}'s",
                unit=unit,
            )
    for what, before, after in pairs:
        changed = [k for k, v in before.items() if v is not None and after.get(k) != v]
        if changed:
            raise ToolError(
                f"{NOT_NEW}: {what}'s {', '.join(changed)} changed since the {since},"
                " so the scope began another acquisition"
                + (
                    ""
                    if since == "arm"
                    else " or the settings read aren't the record's"
                ),
                unit=unit,
            )


def _check_lines_unchanged(
    at_arm: dict[str, LineSettings], read: dict[str, LineSettings], unit: str
) -> None:
    """The same for the digital lines, which _line_settings already read as on. A
    label or threshold that can't be read shows no change, so it refuses nothing."""
    for line, before in at_arm.items():
        after = read[line]
        changed = [
            what
            for what, was, now in (
                ("label", before.label, after.label),
                ("threshold", before.threshold_v, after.threshold_v),
            )
            if None not in (was, now) and was != now
        ]
        if changed:
            raise ToolError(
                f"{NOT_NEW}: {line}'s {' and '.join(changed)} changed since the arm,"
                " so the panel was used while the scope waited",
                unit=unit,
                next_step=(
                    "arm again, and leave the panel's settings alone until the fetch finishes"
                ),
            )


def fetch_new(
    driver: CountingScope,
    ctx: SequenceContext,
    arm: PendingArm,
    args: FetchIn,
    store: CaptureStore,
    stage: CaptureStaging | None,
    *,
    refusal: str | None = None,
    arrived: float | None = None,
    stimuli: list[tuple[str, float, str]],
) -> CaptureOut:
    """Take the pending arm's record: the capture's steps 5 to 11, the timeout
    counted from the call's arrival at the driver (``arrived``, on the worker
    clock; this sequence's start without it). Whatever the outcome, the scope
    is stopped and its trigger mode put back; a ``refusal`` (the arm lost) does
    only that, and has no ``stage``. The record's label is the watch's
    ``verdict`` against ``stimuli``, what the session sent elsewhere since the arm."""
    unit = ctx.unit.name
    started, began = ctx.clock(), driver.services.wall()
    if arrived is None:
        arrived = started
    plan = replace(
        arm.plan,
        timeout_s=args.timeout_s,
        force=args.if_no_trigger == "force",
        ceiling=ctx.deadline,
    )
    watch = arm.watch
    watched = by_itself(ctx.unit) and not driver.shares_bus
    polls = 0
    late = False  # the trigger was already there at the first look after the arm

    def note(seq: CaptureSequence) -> None:
        nonlocal polls, late
        polls += 1
        late |= polls == 1 and not watched and seq.triggered_at is not None
        if (
            polls == 1
            and (watch.done_wall is not None or watch.saw_stop)
            and seq.running
        ):
            raise ToolError(STARTED_AGAIN, unit=unit)
        watch.polls += 1
        if (
            seq.running
            and not seq.restarted
            and seq.ready_request_wall is not None
            and watch.first_triggered_wall is None
        ):
            # A READY a later run read confirmed still running: no trigger came
            # before its request.
            watch.last_ready_wall = seq.ready_request_wall
        if not seq.running:
            if watch.done_wall is None:
                # The first poll that read stopped (Design 5.4).
                watch.done_wall = driver.services.wall()
        elif seq.triggered_at is not None and watch.first_triggered_wall is None:
            watch.first_triggered_wall = seq.trigger_wall

    with stage or nullcontext():
        before_stop = None
        seq = None
        try:
            if refusal is not None:
                raise ToolError(refusal, unit=unit)
            after = driver.stop_after(ctx)
            if after != "sequence":
                raise ToolError(
                    RUNSTOP if after == "runstop" else "couldn't read the run mode",
                    unit=unit,
                )
            if watch.unexplained:
                raise ToolError(
                    f"the arm's watch saw {'; '.join(watch.unexplained)}, so its"
                    " record can't be trusted",
                    unit=unit,
                )
            seq = CaptureSequence(
                driver,
                ctx,
                arm.run_at,
                plan.pretrigger_s,
                earliest_s=plan.spans.earliest,
                shortest_record_s=plan.spans.shortest,
                average=False,
                normal_set=True,
                on_poll=note,
            )
            # The arm's evidence: the count reset, and READY counted.
            seq.reset_seen = True
            seq.ready_wall = arm.ready.ready_wall
            if arm.ready.timeline:
                seq._previous = arm.ready.timeline[-1][3]
            latest = arrived + plan.timeout_s
            _wait(seq, plan, window=(latest, latest + plan.fill_s + 1 + POLL_S))
            # Whatever the verdict, since its refusal says to read the record on screen.
            driver.completed_acquisition()
            judged = verdict(arm, stimuli, seq.forced, began)
            if judged.refusal is not None:
                raise ToolError(
                    judged.refusal,
                    unit=unit,
                    next_step="the record should still be on the scope: to see it, use"
                    f' {unit}_capture with record="on_screen"',
                )
            waited = ctx.clock() - started
            taken = driver.services.wall()
            settings = _settings(seq, plan)
            lines = _line_settings(driver, ctx, plan.asked)
            _check_unchanged(arm.settings_at_arm, settings, unit)
            _check_lines_unchanged(arm.settings_at_arm["lines"], lines, unit)
            waves = _fetch(driver, ctx, plan, stage, settings, lines)
            if driver.zeroes_count:
                _check_unchanged(arm.settings_at_arm, _settings(seq, plan), unit)
        finally:
            if ctx.transport is not None and not ctx.transport.poisoned:
                before_stop = _cleanup(driver, ctx, arm.trigger_mode_to_restore, seq)

        # The first trigger the driver saw, the watch's or this fetch's, so it
        # falls within the bracket (whose upper end is the watch's).
        seen = [
            w for w in (watch.first_triggered_wall, seq.trigger_wall) if w is not None
        ]
        if late:  # the bracket says between when
            seen = []
        said = judged.note
        if not watched:  # a forced one's note speaks of the watch
            said = f"{'' if seq.forced else judged.note or ''} {NOT_WATCHED}".strip()
        return _publish(
            ctx,
            store,
            plan,
            stage,
            before_stop,
            waves,
            taken=taken,
            session=arm.session_public_id,
            trigger_wall=min(seen, default=None),
            label=judged.label or "triggered",
            bracket=watch.bracket,
            waited=waited,
            turn_on=[],
            settings=settings,
            stimulus=judged.stimulus,
            note=said,
        )
