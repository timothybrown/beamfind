"""The service timer: how Beamfind tries to stop a channel, across reconnects and restarts.

It serves every kind of instrument whose outputs Beamfind turns off at a
deadline: a driver says it has one through its hook, ``Driver.service_timer``
(``TimerHooks``), which makes its book and turns one channel off. Its texts take
the instrument's kind (``instrument``) and its off tool's name (``off_tool``)
from the class that makes its book.

**Obligations.** Every turn-on, and every live change that needs its own
approval, commits with a timer: a deadline for Beamfind to try to turn the
channel off. The class plans it before
its commit (``TimerBook.plan``, whose ``detail()`` goes in the intent's detail),
records it as soon as the commit returns, before anything energizing is sent
(``begin``), and settles it with the operation's outcome (``settle``):

- a commit that succeeded ("done") replaces every earlier obligation on its
  channels, with its own, or with none for a timer of ``"none"``;
- one whose outcome is unknown, or not yet known, keeps them all and adds its
  own, unless its own is ``"none"``: uncertainty keeps the earliest deadline;
- one that failed changes nothing: its own is dropped.

The earliest deadline on a channel is the one that fires.

**Only a Beamfind OFF read off ends one.** A turn-off route takes ``before_off``
just before it sends OFF, and passes that mark to ``verified_off`` once the
channel reads off. Every obligation recorded before the mark ends; nothing else
ends one. A panel change, the user turning the channel off and on, a reconnect
or a restart doesn't.

**Waking.** The App runs ``run_timer`` for each timed instrument. The loop rechecks
deadlines at least every second so it catches a deadline that passed during
suspend. It waits less if ``wait_s()`` gives a shorter delay. The book calls
``Wakeup.set`` through ``on_change`` to end the wait immediately from any thread
when a commit, a settled outcome, a released claim, a new connection or a
restore could bring a turn-off forward.
A loop that exits unexpectedly (``stopped``) is not restarted: until the
service restarts, ``plan`` refuses every new timer, ``"none"`` too, so no
turn-on and no live change that commits runs, and every turn-off route still works.

**When one is due** the App submits the timer's item (``run_due``), on the safe
route that bench_safe uses: no lease, no grant revoked, at ``Priority.SAFE`` and
past a quarantine. It checks that its operation is still the channel's earliest
due obligation, then requests a stop on that channel only. It uses the emergency
route where the worker delegated identity, stamped as a sessionless stimulus.
Until a stop is confirmed it retries every ``RETRY_S`` and at each new connection
(``on_generation``), and a standing notice names the channel and the deadline.

**A stop that somebody asked for** over a network, whose bus or port can be busy for longer
than a call waits, stands here from the moment it's asked for (``stop_asked``). If it's
still there when the call is over, Beamfind goes on with it as with a timer that's due,
until the output reads off after an OFF. Meanwhile the instrument takes no turn-on and no
live change, so an old stop never undoes a newer one. A restart forgets it, and so
waits for it if something was on there (``Driver.busy_reasons``).

**When the service stops** the App turns off each instrument that has a timer
pending and whose driver gives a ``clean_stop`` (a load's does), before its
deadline. One whose driver gives none stays as it is (a generator's), and so does
an output with a timer of ``"none"``.

**The end record** (``END_RECORD``), one small JSON file per timed instrument
in the state directory, holds for each instrument serial and channel the newest
operation a verified Beamfind off ended, so an instrument swapped out and back
keeps its own. It is written after the verified read,
never before the OFF, with no lock held that a turn-off needs. A write that fails
leaves the timer ended in memory. A restart can restore it and prompt another
stop request. It also keeps, for each serial and channel, what a verified off
covered of a journal that couldn't all be read (each damaged line, by its place
and length), so that one gives its notice until then and not at every start.

**After a restart** ``restore`` replays the journal's operations in order, per
instrument serial and channel, by the same rules, then ends every obligation at
or before the operation the end record names. An overdue one fires at once. A
journal that can't be read gives every channel a standing notice naming the
instrument's off tool.

**Time.** Deadlines are on a clock that counts time asleep, which the book's
maker gives it (``CLOCK_BOOTTIME`` in the service, the injected fake clock in
tests).
The intent records the deadline's wall time. A restart uses it to restore
the deadline on that clock. The wall clock's jumps aren't checked for.

**Locks.** One in-memory lock, held briefly, never across I/O or the disk.

The intent detail this module writes and the replay reads, under
``TIMER_DETAIL``: ``serial`` (the instrument's), ``channels`` (a list),
``timer_s`` (seconds, or ``"none"``) and ``deadline_wall`` (the deadline's wall
time; None for ``"none"``).
"""

import asyncio
import json
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

import anyio
import anyio.to_thread

from beamfind.arming import NO_TIMER
from beamfind.journal import INTENTS, Journal
from beamfind.stores import write_json_atomic
from beamfind.transports.base import AmbiguousIO, DeviceGone, NotSent
from beamfind.workers import Authority, Priority

if TYPE_CHECKING:
    from beamfind.workers import SequenceContext, UnitState

log = logging.getLogger(__name__)

# The key of the intent detail the replay reads (module docstring).
TIMER_DETAIL = "service_timer"
# How often a due turn-off is tried again until the channel reads off.
RETRY_S = 10.0
# The timers a commit may arm, in seconds, inclusive, besides "none".
MIN_TIMER_S = 1.0
MAX_TIMER_S = 60_000.0
# The timer's item's deadline: bench_safe's own.
TIMER_ITEM_S = 30.0
# What stands for the operation of a stop that goes on, and how long each of its tries has.
# They come every ``RETRY_S`` for as long as nothing answers, and some adapters take nothing
# else meanwhile, such as another supply's turn-off.
STOP = "a stop"
STOP_TRY_S = 5.0
# The item's label, and the label of its sessionless stamp.
TIMER_LABEL = "service timer"
# The authority the timer's item runs with: the safe route, as bench_safe's
# turn-off, with no session.
TIMER_AUTHORITY = Authority(None, "timer", "safe")
# How every standing notice of the timer begins, so the item can replace them.
NOTICE_PREFIX = "Service timer:"
# The end record's file name in the state directory, one per timed instrument by
# its name in the bench file, and the pattern that finds every one: an
# instrument moved to another name keeps its ends.
END_RECORD = "timer-ended-{unit}.json"
END_RECORDS = "timer-ended-*.json"

Reading = Literal["off", "on", "unknown"]
Result = Literal["stale", "off", "on", "unknown", "failed"]


BOOTTIME_REQUIRED = (
    "Beamfind requires Linux CLOCK_BOOTTIME to count time spent in suspend"
    " for arming grants and service timers."
)


def suspend_counting_clock() -> Callable[[], float]:
    """The Linux clock that counts time spent in suspend."""
    boottime = getattr(time, "CLOCK_BOOTTIME", None)
    if boottime is None:
        raise RuntimeError(BOOTTIME_REQUIRED)

    def clock() -> float:
        return time.clock_gettime(boottime)

    return clock


def _clock_text(wall: float) -> str:
    """A wall time as a clock time; one the system can't show (from damaged
    history) is shown as unknown rather than stopping a notice."""
    try:
        return time.strftime("%H:%M:%S", time.localtime(wall))
    except OverflowError, OSError, ValueError:
        return "an unknown time"


def _seconds(value: object) -> float | None:
    """``value`` as a finite float, or None if it isn't a number that is one (a
    bool, a string, NaN, infinity, or an integer too large for a float)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        found = float(value)
    except OverflowError:
        return None
    return found if math.isfinite(found) else None


def _describe(error: BaseException) -> str:
    return str(error) or type(error).__name__


def _check_timer(timer_s: object, *, bounded: bool = True) -> float | str:
    """``timer_s`` checked: ``"none"``, or seconds from ``MIN_TIMER_S`` to
    ``MAX_TIMER_S`` inclusive. A journaled one (``bounded`` False) need only be a
    positive number: it is history, and a timer it armed stands whatever it was."""
    if timer_s == NO_TIMER and isinstance(timer_s, str):
        return NO_TIMER
    seconds = _seconds(timer_s)
    if (
        seconds is None
        or seconds <= 0
        or (bounded and not MIN_TIMER_S <= seconds <= MAX_TIMER_S)
    ):
        raise ValueError(
            f"a timer is {MIN_TIMER_S:.0f} to {MAX_TIMER_S:.0f} seconds, or"
            f' "none", not {timer_s!r}'
        )
    return timer_s if isinstance(timer_s, float) or bounded else seconds


def _check_channels(
    channels: Iterable[str], known: Iterable[str] | None = None
) -> tuple[str, ...]:
    """``channels`` as a tuple: one or more names, each once, each one of
    ``known`` if given. A name given alone, as a string, is refused, so it can't
    become a channel for each of its letters: TypeError."""
    if isinstance(channels, str | bytes):
        raise TypeError(f"channels are a list of names, not the string {channels!r}")
    found = tuple(channels)
    if not found or not all(isinstance(c, str) and c for c in found):
        raise ValueError(f"a timer needs one or more channel names, not {found!r}")
    if len(set(found)) != len(found):
        raise ValueError(f"a channel is named twice in {found!r}")
    if known is not None:
        unknown = [c for c in found if c not in set(known)]
        if unknown:
            raise ValueError(f"no such channel: {', '.join(unknown)}")
    return found


@dataclass(frozen=True)
class Obligation:
    """A deadline for Beamfind to try to turn ``channel`` off. ``seq`` orders the
    commits as the journal does; ``deadline`` is on the suspend-counting clock and
    ``deadline_wall`` on the wall clock."""

    op_id: str
    serial: str
    channel: str
    seq: int
    deadline: float
    deadline_wall: float
    timer_s: float


@dataclass(frozen=True)
class TimerPlan:
    """A commit's timer, planned before its commit: its deadline counts from then.
    ``deadline`` and ``deadline_wall`` are None for ``"none"``."""

    serial: str
    channels: tuple[str, ...]
    timer_s: float | str
    deadline: float | None
    deadline_wall: float | None

    def detail(self) -> dict:
        """What goes in the commit's intent detail for the replay."""
        return {
            TIMER_DETAIL: {
                "serial": self.serial,
                "channels": list(self.channels),
                "timer_s": self.timer_s,
                "deadline_wall": self.deadline_wall,
            }
        }


# The end record in memory: for each instrument serial and channel, the newest
# operation whose obligation a verified Beamfind off ended.
type Ended = dict[tuple[str, str], str]
# What a verified Beamfind off covered of a damaged journal, by serial and channel.
type Covered = dict[tuple[str, str], set[str]]


@dataclass(frozen=True)
class OffMark:
    """Taken just before a turn-off route sends OFF (``before_off``): the newest
    obligation recorded then, None if there was none."""

    channel: str
    seq: int | None


@dataclass(frozen=True)
class Claim:
    """A due obligation the App is about to submit the timer's item for."""

    channel: str
    op_id: str


@dataclass(frozen=True)
class TimerAttempt:
    """How a timer's item went: ``stale`` (its operation was no longer the
    channel's earliest due obligation, so nothing was sent), the channel's reading
    after the OFF, or ``failed`` (the item raised, or never ran). ``detail`` says
    why it failed, or what the end record's write met."""

    channel: str
    op_id: str
    result: Result
    detail: str | None = None


@dataclass
class _Channel:
    obligations: list[Obligation] = field(default_factory=list)
    # A stop that somebody asked for and that hasn't been read off yet. Its wall time is
    # when it was asked for.
    stop: Obligation | None = None
    # After an attempt that didn't read off: its operation, and when on the clock
    # that operation may be tried again. None to try at once.
    retry: tuple[str, float] | None = None
    in_flight: bool = False
    # Claimed by an item that stopped before reaching it (an earlier channel's
    # turn-off raised): it goes first in the next, so one channel that keeps
    # failing never keeps another from its OFF.
    passed_over: bool = False
    # What couldn't be read of the journal at start, while no verified off has
    # followed: the lines and operations, or why none of it could be.
    unreadable: tuple[str, ...] = ()


def _apply(
    obligations: list[Obligation], own: Obligation | None, seq: int, status: str
) -> list[Obligation]:
    """A channel's obligations after the commit ``seq`` with ``status``: done
    replaces every earlier one; failed changes nothing; anything else (unknown, or
    no outcome yet) keeps them and adds its own. ``own`` is None for ``"none"``."""
    if status == "failed":
        return [o for o in obligations if o.seq != seq]
    if status == "done":
        kept = [o for o in obligations if o.seq >= seq]
    else:
        kept = list(obligations)
    if own is not None and all(o.seq != seq for o in kept):
        kept.append(own)
    return kept


class BadTimerDetail(ValueError):
    """A journaled ``TIMER_DETAIL`` the replay can't read."""


def _plan_from_detail(found: object) -> TimerPlan:
    """A journaled ``TIMER_DETAIL``, checked; BadTimerDetail if it isn't one."""
    if not isinstance(found, Mapping):
        raise BadTimerDetail("its timer detail isn't an object")
    serial = found.get("serial")
    if not isinstance(serial, str) or not serial:
        raise BadTimerDetail(f"its timer detail has no serial ({serial!r})")
    channels = found.get("channels")
    if not isinstance(channels, list):
        raise BadTimerDetail(f"its timer detail has no channel list ({channels!r})")
    channels = _check_channels(channels)
    timer_s = _check_timer(found.get("timer_s"), bounded=False)
    wall = None
    if timer_s != NO_TIMER:
        wall = _seconds(found.get("deadline_wall"))
        if wall is None:
            raise BadTimerDetail(
                f"its timer detail has no deadline ({found.get('deadline_wall')!r})"
            )
    return TimerPlan(serial, channels, timer_s, None, wall)


def _serial_in(found: object) -> str | None:
    """The serial that a timer detail names, even one that can't be read whole."""
    serial = found.get("serial") if isinstance(found, Mapping) else None
    return serial if isinstance(serial, str) and serial else None


def replay(
    operations: Sequence[Mapping[str, Any]],
    ended: Mapping[tuple[str, str], str | Iterable[str]],
    *,
    clock_now: float,
    wall_now: float,
) -> Replayed:
    """The obligations standing after ``operations`` (``Journal.operations()``,
    oldest first), keyed by instrument serial and channel. Each operation's
    ``seq`` is its place in ``operations``. ``ended`` is the end records: for
    each serial and channel, the operations they name (from every unit's record,
    since an instrument can move to another unit name). Every obligation at or
    before the newest of them that armed a timer on that serial and channel
    ends; one that didn't ends nothing, and is reported. Deadlines are put back on the
    clock from their wall times, as of ``clock_now`` and ``wall_now``. A deadline
    later than its own timer from now can't be one a commit made, so it is brought
    in to that, the earlier, safer time."""
    standing: dict[tuple[str, str], list[Obligation]] = {}
    # For each serial and channel, the place of each operation that armed a
    # timer there: one a verified off could have ended. A failed commit, or one
    # of "none", armed none.
    places: dict[tuple[str, str], dict[str, int]] = {}
    problems: list[tuple[str | None, str]] = []
    questionable: list[str] = []
    for seq, operation in enumerate(operations):
        detail = operation.get("detail")
        if not isinstance(detail, Mapping) or TIMER_DETAIL not in detail:
            continue
        op_id = operation.get("op_id")
        if not isinstance(op_id, str):
            why = f"an operation with a timer has no op ID ({op_id!r})"
            problems.append((_serial_in(detail[TIMER_DETAIL]), why))
            continue
        try:
            plan = _plan_from_detail(detail[TIMER_DETAIL])
        except (ValueError, OverflowError, TypeError) as e:
            why = f"operation {op_id}: {e}"
            problems.append((_serial_in(detail[TIMER_DETAIL]), why))
            continue
        status = str(operation.get("status"))
        for channel in plan.channels:
            own = None
            if plan.deadline_wall is not None:
                assert not isinstance(plan.timer_s, str)
                wall = min(plan.deadline_wall, wall_now + plan.timer_s)
                own = Obligation(
                    op_id=op_id,
                    serial=plan.serial,
                    channel=channel,
                    seq=seq,
                    deadline=clock_now + (wall - wall_now),
                    deadline_wall=wall,
                    timer_s=plan.timer_s,
                )
            key = (plan.serial, channel)
            if own is not None and status != "failed":
                places.setdefault(key, {})[op_id] = seq
            standing[key] = _apply(standing.get(key, []), own, seq, status)
    for (serial, channel), obligations in standing.items():
        named = ended.get((serial, channel))
        if named is None or not obligations:
            continue
        armed = places.get((serial, channel), {})
        through = None
        for op_id in sorted([named] if isinstance(named, str) else set(named)):
            if op_id not in armed:
                questionable.append(
                    f"the end record names operation {op_id} for {serial}"
                    f" {channel}, which isn't one of its timers: it ends nothing"
                )
            elif through is None or armed[op_id] > through:
                through = armed[op_id]
        if through is not None:
            standing[serial, channel] = [o for o in obligations if o.seq > through]
    return Replayed(standing, problems, questionable)


class Replayed(NamedTuple):
    """What ``replay`` found: the obligations standing, by serial and channel;
    each timer detail that couldn't be read, with the serial it names, or None
    (``unreadable``: that instrument's channels get the standing notice, or every
    instrument's); and each end-record line that names an operation that
    isn't a timer of its serial and channel (``questionable``: it ended
    nothing, which errs toward one extra OFF)."""

    standing: dict[tuple[str, str], list[Obligation]]
    unreadable: list[tuple[str | None, str]]
    questionable: list[str]


class Stamps(Protocol):
    """The App's sessionless stamp (``App.sessionless_started`` and
    ``App.record_stimulus``)."""

    def sessionless_started(self, unit: str, *, label: str) -> None: ...

    def record_stimulus(
        self, unit: str, *, label: str, stimulus_wall: float | None
    ) -> None: ...


class ChannelTurnOff(Protocol):
    """The class's turn-off of one channel, in the turn-off orders: OFF, then the
    verifying read, which it returns. ``emergency`` asks for the route of an
    instrument whose identity the worker delegated (bench_safe's
    ``emergency_off``): clear, identify, then OFF. It sends each OFF inside
    ``with sending():``, and nothing else there, so the item knows that OFF may
    have gone out, ambiguously or not, and when its send began. A
    ``DeadlineExceeded`` out of that block (the send refused before any I/O)
    withdraws it: that OFF never went out. With no such block, no OFF went out,
    and a read of off ends nothing."""

    def __call__(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]],
    ) -> Reading: ...


class Submit(Protocol):
    """``InstrumentWorker.submit``."""

    async def __call__(
        self,
        fn: Callable[[SequenceContext], list[TimerAttempt]],
        *,
        label: str,
        authority: Authority,
        writes: bool,
        deadline_s: float,
        priority: Priority,
        allow_unhealthy: bool,
    ) -> list[TimerAttempt]: ...


class TimerStopped(RuntimeError):
    """The timer loop has exited, so no new timer is planned: nothing would
    send its OFF (``TimerBook.plan``)."""


class TimerBook:
    """One timed instrument's obligations, for the instrument ``serial`` and its
    ``channels``. Any thread may call it: its one lock is held only in memory.

    Its texts name the instrument by ``unit`` (its name in the bench file) and
    its kind, ``instrument``, as its class words it, and tell the user to turn it
    off with ``off_tool`` (the name of the tool that turns its outputs off) or
    bench_safe.

    ``clock`` counts time asleep (``CLOCK_BOOTTIME`` in the service; the one
    fake clock in tests); ``wall`` is the App's wall clock, which dates the
    deadlines in the journal and the stimulus stamp. ``write`` writes the end
    record (``stores.write_json_atomic``).

    ``edit_notices`` publishes the standing notices: given an edit of the unit's
    notices, it applies it (the worker's own notice edit). The book calls it,
    with no lock of its own held, whenever its notices may have changed: at
    ``restore``, ``settle``, ``verified_off``, a failed attempt and each
    ``claim_due``, where a deadline passing shows. It must work in memory only,
    and its caller must hold no lock that it takes. Without it, only the timer's
    item publishes them, through its context (``sync_notices``).

    ``on_change`` (``Wakeup.set``) is called, with no lock of the book's held,
    whenever a turn-off may have come sooner: ``begin``, ``settle``,
    ``release``, ``attempt_failed``, ``on_generation`` and ``restore``. It may
    be called from any thread, and must not block.

    ``on_update`` refreshes the cached timer flags after the worker changes
    obligations, outside the lock and before any end record goes to disk.

    ``in_doubt``, which the App sets, says whether the running stop is on a link that
    was opened again after a fault (``InstrumentWorker.link_remade``). Whatever it reads
    then ends no timer: its replies may still belong to other questions, which can show
    after the reading. The next stop, on a link that has proved itself, ends it.

    ``first_off(ctx, channel, wait, sending)``, which a driver with several outputs may
    set, sends one channel's OFF and reads nothing. ``wait`` says that another one went
    out just before it, and it calls ``sending`` as the send begins.

    ``one_switch``, which a driver may set too, says that each turn-off turns every channel
    off. Then a stop that goes on stands once, for all of them: one for each would send the
    whole turn-off as many times in one try, and not all of that fits in its time."""

    first_off: Callable[..., None] | None = None
    one_switch = False

    def __init__(
        self,
        unit: str,
        serial: str,
        channels: Iterable[str],
        state_dir: Path,
        *,
        instrument: str,
        off_tool: str,
        clock: Callable[[], float],
        wall: Callable[[], float] = time.time,
        write: Callable[[Path, Any], None] = write_json_atomic,
        edit_notices: Callable[[Callable[[list[str]], list[str]]], None] | None = None,
        on_change: Callable[[], None] | None = None,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        if not isinstance(serial, str) or not serial:
            raise ValueError(
                f"a timer book needs the instrument's serial, not {serial!r}"
            )
        self.unit = unit
        self.serial = serial
        self.instrument = instrument
        self.off_tool = off_tool
        self.clock = clock
        self.wall = wall
        self.path = Path(state_dir) / END_RECORD.format(unit=unit)
        self._write = write
        self._edit_notices = edit_notices
        self._on_change = on_change
        self._on_update = on_update
        self._lock = threading.Lock()
        self._channels = {name: _Channel() for name in _check_channels(channels)}
        self._seq = 0
        # Committed and not yet settled: op ID -> (plan, seq).
        self._commits: dict[str, tuple[TimerPlan, int]] = {}
        self._ended: Ended = {}
        self._covered: Covered = {}
        self._dirty = False  # the end record in memory hasn't been written yet
        self._version = 0
        self._stopped = False
        self._connections = 0  # the newest generation announced (``on_generation``)
        self.in_doubt: Callable[[], bool] = lambda: False

    # Commits

    def plan(self, channels: Iterable[str], timer_s: float | str | None) -> TimerPlan:
        """The timer of a commit about to be made on ``channels``. None, from a live change
        that names no timer, keeps what stands: their earliest deadline, with the seconds
        left until then, or none, since the plan of a commit that's done replaces all before
        it. ValueError for a
        timer that isn't 1 to 60,000 seconds or ``"none"``, and TimerStopped,
        whatever the timer, once the loop has stopped."""
        channels, stands = _check_channels(channels, self._channels), None
        if timer_s is None:
            found = filter(None, map(self.earliest, channels))
            stands = min(found, key=lambda one: one.deadline, default=None)
            left = 0.0 if stands is None else stands.deadline - self.clock()
            timer_s = NO_TIMER if stands is None else max(MIN_TIMER_S, round(left, 1))
        timer_s = _check_timer(timer_s)
        if self.is_stopped():
            raise TimerStopped(f"{self.unit}'s service timer has stopped")
        if stands is not None:
            ends = stands.deadline, stands.deadline_wall
            return TimerPlan(self.serial, channels, timer_s, *ends)
        if timer_s == NO_TIMER:
            return TimerPlan(self.serial, channels, NO_TIMER, None, None)
        assert not isinstance(timer_s, str)
        return TimerPlan(
            self.serial,
            channels,
            timer_s,
            self.clock() + timer_s,
            self.wall() + timer_s,
        )

    def expired(self, plan: TimerPlan, wait_s: float = 0.0) -> bool:
        """Whether ``plan``'s deadline will have passed in ``wait_s``: the stop line the
        class checks right before ON. Never for a timer of ``"none"``."""
        return plan.deadline is not None and self.clock() + wait_s >= plan.deadline

    def begin(self, op_id: str, plan: TimerPlan) -> None:
        """Record a commit's obligation as its commit returns, before anything it
        energizes is sent: uncertain until ``settle``."""
        if plan.serial != self.serial:
            raise ValueError(
                f"The timer names serial {plan.serial}."
                f" This {self.instrument} has serial {self.serial}."
            )
        _check_channels(plan.channels, self._channels)
        with self._lock:
            if op_id in self._commits:
                raise ValueError(f"operation {op_id} has already begun")
            seq = self._seq
            self._seq += 1
            self._commits[op_id] = (plan, seq)
            for name in plan.channels:
                channel = self._channels[name]
                own = None
                if plan.deadline is not None and plan.deadline_wall is not None:
                    assert not isinstance(plan.timer_s, str)
                    own = Obligation(
                        op_id=op_id,
                        serial=plan.serial,
                        channel=name,
                        seq=seq,
                        deadline=plan.deadline,
                        deadline_wall=plan.deadline_wall,
                        timer_s=plan.timer_s,
                    )
                channel.obligations = _apply(channel.obligations, own, seq, "pending")
        self._updated()
        self._changed()

    def settle(self, op_id: str, status: str) -> bool:
        """The commit's outcome, as journaled: done, failed or unknown. False if
        ``op_id`` hadn't begun or has already settled; it then changes nothing."""
        settled = self._settle(op_id, status)
        self._updated()
        self.publish()
        self._changed()
        return settled

    def _settle(self, op_id: str, status: str) -> bool:
        with self._lock:
            found = self._commits.pop(op_id, None)
            if found is None:
                return False
            plan, seq = found
            for name in plan.channels:
                channel = self._channels[name]
                before = channel.obligations
                channel.obligations = _apply(before, None, seq, status)
            return True

    # A stop that somebody asked for

    def stop_asked(self, channels: list[str]) -> Callable[[list[str]], list[str]]:
        """What this returns takes, once the call is over, the channels that it didn't read
        off. The timer goes on with those, and it says so."""
        due, wall = self.clock() + TIMER_ITEM_S, self.wall()
        own = {
            n: Obligation(STOP, self.serial, n, -1, due, wall, 0.0)
            for n in ([*self._channels][:1] if self.one_switch else channels)
            if n in self._channels and not self.is_stopped()
        }

        def over(left: list[str]) -> list[str]:
            now = self.clock()
            left = [*own] if left and self.one_switch else left
            with self._lock:
                for n, stop in own.items():
                    goes_on = replace(stop, deadline=now) if n in left else None
                    self._channels[n].stop = goes_on
            self.publish()
            self._changed()
            return [
                f"Beamfind goes on trying to turn off {names}, every {RETRY_S:.0f} s, until"
                " it reads off. Until then nothing can be turned on or changed live there. If"
                " something was on there, a restart of Beamfind waits for that."
                for names in filter(None, [" and ".join(self.stopping())])
            ]

        with self._lock:
            for n, stop in own.items():
                self._channels[n].stop = stop
        return over

    def stop_over(self, channel: str) -> None:
        with self._lock:
            self._channels[channel].stop = None
        self.publish()

    def stopping(self) -> list[str]:
        """The channels whose stop hasn't been read off yet."""
        with self._lock:
            going = [n for n, c in self._channels.items() if c.stop is not None]
            return [*self._channels] if going and self.one_switch else going

    # Reading

    def obligations(self, channel: str) -> list[Obligation]:
        """The channel's obligations, in commit order."""
        with self._lock:
            found = self._channels.get(channel)
            return [] if found is None else list(found.obligations)

    @property
    def channels(self) -> list[str]:
        return list(self._channels)

    def earliest(self, channel: str) -> Obligation | None:
        """The channel's obligation that fires first."""
        with self._lock:
            found = self._channels.get(channel)
            return None if found is None else self._earliest(found.obligations)

    def turns_off(self, channel: str) -> bool:
        """Whether a timer will turn the channel off. With one switch any channel's does."""
        names = self._channels if self.one_switch else [channel]
        return any(self.earliest(name) is not None for name in names)

    def pending_op(self, channel: str) -> str | None:
        """The newest operation whose obligation stands on the channel: a channel
        read on while it does is Beamfind's."""
        with self._lock:
            found = self._channels.get(channel)
            if found is None or not found.obligations:
                return None
            return max(found.obligations, key=lambda o: o.seq).op_id

    def view(self, channel: str) -> dict | None:
        """The channel's timer for status: the deadline as a clock time, the
        seconds left, and whether it is overdue; None with no obligation."""
        now = self.clock()
        found = self.earliest(channel)
        if found is None:
            return None
        return {
            "operation": found.op_id,
            "deadline": _clock_text(found.deadline_wall),
            "seconds_left": max(0.0, found.deadline - now),
            "overdue": found.deadline <= now,
        }

    def busy_reasons(self, *, stops: bool = True) -> list[str]:
        """Why the unit isn't idle, for the timer: each channel with an obligation, and
        each that may have one the journal couldn't show; a stop that Beamfind goes on
        with (``stops``); and an end that isn't on disk yet, or the next start would
        switch off what the user has turned on since."""
        now = self.clock()
        lines = [
            f"Beamfind is still trying to turn off {self.unit} {name}, until it reads off."
            f" If {self.unit} is switched off, switch it on once, or have Claude remove it."
            for name in (self.stopping() if stops else ())
        ]
        if self._dirty:
            lines.append(
                f"Beamfind confirmed a stop on {self.unit} but hasn't saved that yet, and"
                " without it the next start would send another one. If this stays, check"
                " the disk."
            )
        with self._lock:
            for name, channel in sorted(self._channels.items()):
                found = self._earliest(channel.obligations)
                off = (
                    f"Use {self.off_tool} or bench_safe and check that"
                    f" {name} reads off."
                )
                if channel.unreadable:
                    lines.append(
                        f"{self.unit} {name} may have a timer pending (the journal"
                        f" couldn't be read at start). {off}"
                    )
                if found is None:
                    continue
                at = _clock_text(found.deadline_wall)
                if found.deadline <= now:
                    lines.append(
                        f"{self.unit} {name}'s timer was due at {at}."
                        f" Beamfind has not confirmed a stop it sent. {off}"
                    )
                else:
                    lines.append(
                        f"{self.unit} {name}'s timer is pending until {at}, when Beamfind"
                        f" turns it off. Wait, or ask the user whether {self.off_tool} may"
                        " do that now."
                    )
        return lines

    def publish(self, ctx: SequenceContext | None = None) -> None:
        """Replace the unit's standing timer notices with ``notices()``, through
        ``edit_notices``, or else ``ctx``'s; with neither, nothing. It never
        raises: a notice that can't be published never stops a turn-off."""
        edit = self._edit_notices
        if edit is None and ctx is not None:
            edit = ctx.edit_notices
        if edit is None:
            return
        try:
            lines = self.notices()
            edit(
                lambda notices: (
                    [n for n in notices if not n.startswith(NOTICE_PREFIX)] + lines
                )
            )
        except Exception:
            log.exception(
                "%s: the service timer's notices couldn't be published", self.unit
            )

    def stopped(self) -> None:
        """The timer loop exited unexpectedly. Only a restart restores it."""
        with self._lock:
            self._stopped = True
        # Keep this warning separate from the replaceable deadline notices.
        # A worker publishing an older snapshot mustn't erase it.
        if self._edit_notices is not None:
            warning = (
                f"{self.unit}'s service timer stopped unexpectedly."
                " Automatic turn-off is unavailable until the service restarts."
                f" Use {self.off_tool} or bench_safe and check the result."
            )
            self._edit_notices(lambda notices: [*notices, warning])
        self.publish()

    def is_stopped(self) -> bool:
        """Whether the timer loop has exited: nothing would send a timed OFF."""
        with self._lock:
            return self._stopped

    def notices(self) -> list[str]:
        """List channels due for a stop without confirmation, channels that may have a
        timer the journal couldn't show, and with one switch the timer that ends first, if
        they aren't all alike."""
        now = self.clock()
        lines = []
        with self._lock:
            ends = [self._earliest(c.obligations) for c in self._channels.values()]
            first = self._earliest([end for end in ends if end is not None])
            alike = len({end and end.deadline for end in ends}) == 1
            if self.one_switch and not alike and first.deadline > now:
                lines.append(
                    f"{NOTICE_PREFIX} {self.unit} {first.channel}'s timer ends first, at"
                    f" {_clock_text(first.deadline_wall)}, and turns all outputs off."
                )
            for name, channel in sorted(self._channels.items()):
                if channel.unreadable:
                    lines.append(
                        f"{NOTICE_PREFIX} {self.unit} {name} may have a timer"
                        f" Beamfind can't see (the journal couldn't be read at"
                        f" start: {'; '.join(channel.unreadable)}). Use"
                        f" {self.off_tool} or"
                        " bench_safe. Only a confirmed stop clears the timer."
                    )
                found = self._earliest(channel.obligations)
                if channel.stop is not None and channel.stop.deadline <= now:
                    all_of = " and ".join(self._channels if self.one_switch else [name])
                    lines.append(
                        f"{NOTICE_PREFIX} a stop of {self.unit} {all_of} was asked for at"
                        f" {_clock_text(channel.stop.deadline_wall)}, and it hasn't read off"
                        f" yet. Beamfind tries again every {RETRY_S:.0f} s. Until then"
                        f" nothing on {self.unit} can be turned on or changed live."
                    )
                if found is not None and found.deadline <= now:
                    overdue = (
                        f"{NOTICE_PREFIX} {self.unit} {name} was due to turn off at"
                        f" {_clock_text(found.deadline_wall)}."
                        " Beamfind has not confirmed a stop it sent"
                    )
                    if self._stopped:
                        lines.append(f"{overdue}.")
                    else:
                        lines.append(
                            f"{overdue}. It tries again after {RETRY_S:.0f} s or on"
                            f" reconnection. Use {self.off_tool} or bench_safe"
                            " and check the result."
                        )
        return lines

    # Turning off

    def before_off(self, channel: str) -> OffMark:
        """Taken by every Beamfind turn-off route just before it sends OFF."""
        with self._lock:
            found = self._channels.get(channel)
            obligations = [] if found is None else found.obligations
            newest = max((o.seq for o in obligations), default=None)
            return OffMark(channel, newest)

    def verified_off(self, channel: str, mark: OffMark | None) -> bool:
        """``channel`` read off after the OFF ``mark`` was taken for: every
        obligation recorded before the mark ends, and the end record names the
        newest of them. A read of off with no OFF (``mark`` None) ends nothing, nor
        does one that is ``in_doubt``. True if an obligation ended. Call
        ``write_end_record`` after it."""
        ended = not self.in_doubt() and self._verified_off(channel, mark)
        self._updated()
        self.publish()
        return ended

    def _verified_off(self, channel: str, mark: OffMark | None) -> bool:
        if mark is None:
            return False
        if mark.channel != channel:
            raise ValueError(f"the mark is {mark.channel}'s, not {channel}'s")
        with self._lock:
            found = self._channels.get(channel)
            if found is None:
                return False
            if found.unreadable:
                self._covered.setdefault((self.serial, channel), set()).update(
                    found.unreadable
                )
                found.unreadable = ()
                self._dirty = True
                self._version += 1
            if mark.seq is None:
                return False
            ended = [o for o in found.obligations if o.seq <= mark.seq]
            found.obligations = [o for o in found.obligations if o.seq > mark.seq]
            if not ended:
                return False
            newest = max(ended, key=lambda o: o.seq)
            self._ended[newest.serial, channel] = newest.op_id
            self._dirty = True
            self._version += 1
            return True

    def write_end_record(self) -> str | None:
        """Write the end record if it changed, after a verified off and outside
        the lock; None, or what stopped the write. A failure leaves the timer
        ended in memory, and the next call tries again."""
        with self._lock:
            if not self._dirty:
                return None
            version = self._version
            record = {
                "unit": self.unit,
                "ended": [
                    {"serial": serial, "channel": name, "op_id": op_id}
                    for (serial, name), op_id in sorted(self._ended.items())
                ],
                "covered": [
                    {"serial": serial, "channel": name, "lines": sorted(lines)}
                    for (serial, name), lines in sorted(self._covered.items())
                ],
            }
        try:
            self._write(self.path, record)
        except Exception as e:  # noqa: BLE001 - the timer has ended all the same
            problem = (
                f"Beamfind confirmed the stop on {self.unit} but could not save"
                f" that confirmation ({_describe(e)}). After a restart it may"
                " request another stop."
            )
            log.error("%s: %s", self.unit, problem)
            return problem
        with self._lock:
            self._dirty = self._version != version
            if not self._dirty:
                return None
        # Another writer may have been faster, with more. Its record is the one to keep.
        return self.write_end_record()

    # The App's wake

    def claim_due(self) -> list[Claim]:
        """Each channel whose earliest obligation is due, not tried within
        ``RETRY_S``, and not already claimed: claimed until ``release``. Those an
        earlier item passed over come first."""
        now = self.clock()
        claims = []
        with self._lock:
            ordered = sorted(
                self._channels.items(),
                key=lambda item: (not item[1].passed_over, item[0]),
            )
            for name, channel in ordered:
                found = self._next(channel)
                if found is None or found.deadline > now or channel.in_flight:
                    continue
                if self._retry_at(channel, found) > now:
                    continue
                channel.in_flight = True
                claims.append(Claim(name, found.op_id))
        self.publish()
        return claims

    def passed_over(self, channels: Iterable[str], reached: bool = False) -> None:
        """Mark ``channels`` as claimed but not reached by an item that stopped
        (``reached`` False), or as reached now (True)."""
        with self._lock:
            for name in channels:
                if name in self._channels:
                    self._channels[name].passed_over = not reached

    def release(self, channel: str) -> None:
        with self._lock:
            if channel in self._channels:
                self._channels[channel].in_flight = False
        self._changed()

    def check(self, channel: str, op_id: str) -> bool:
        """Whether ``op_id`` is still the channel's earliest obligation, and due."""
        now = self.clock()
        with self._lock:
            found = self._next(self._channels[channel])
        return found is not None and found.op_id == op_id and found.deadline <= now

    @property
    def connections(self) -> int:
        """The newest connection generation ``on_generation`` announced."""
        with self._lock:
            return self._connections

    def attempt_failed(self, channel: str, op_id: str, connection: int) -> None:
        """A due turn-off of ``op_id``'s obligation, made on the connection
        ``connection`` (``connections`` as it ran), didn't read off: that
        operation is tried again in ``RETRY_S``. A failure from before a newer
        connection changes nothing: the new one retries at once."""
        with self._lock:
            found = self._channels.get(channel)
            if found is not None and connection == self._connections:
                found.retry = (op_id, self.clock() + RETRY_S)
        self.publish()
        self._changed()

    def on_generation(self, generation: int, *, by_timer: bool = False) -> None:
        """The worker opened connection ``generation`` to the unit (the App's
        ``on_generation``, which every open announces, whatever route opened
        it): a due turn-off is tried again at once. One that the timer's own item
        opened (``by_timer``) says nothing new of the instrument, so the channels that
        item isn't for keep their pause. One no newer than the last announced changes
        nothing."""
        with self._lock:
            if generation <= self._connections:
                return
            self._connections = generation
            for channel in self._channels.values():
                if channel.in_flight or not by_timer:
                    channel.retry = None
        self._changed()

    def wait_s(self) -> float:
        """Seconds until the next turn-off, capped at ``RETRY_S``, or 0 if due.
        The App further limits each wait to one second."""
        wake = self.next_wake()
        if wake is None:
            return RETRY_S
        return min(RETRY_S, max(0.0, wake - self.clock()))

    def _updated(self) -> None:
        if self._on_update is not None:
            try:
                self._on_update()
            except Exception:
                log.exception("%s: couldn't update the timer flags", self.unit)

    def _changed(self) -> None:
        """Tell the App's wait that a turn-off may have come sooner; never
        raises."""
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception:
            log.exception("%s: the service timer couldn't wake the App", self.unit)

    def next_wake(self) -> float | None:
        """When, on the clock, the next turn-off comes due; None with none."""
        times = []
        with self._lock:
            for channel in self._channels.values():
                found = self._next(channel)
                if found is None or channel.in_flight:
                    continue
                times.append(max(found.deadline, self._retry_at(channel, found)))
        return min(times, default=None)

    # Start-up

    def restore_from(self, journal: Journal) -> list[str]:
        """At start-up, before the service serves: ``restore`` from ``journal``,
        with what its reader skipped. A journal that can't be read, or whose
        intents file had lines the reader skipped, gives every channel the
        standing notice, unless a verified off has covered those lines since; every
        readable obligation still stands."""
        try:
            operations = journal.operations()
        except Exception as e:  # noqa: BLE001 - JournalError, OSError: unreadable
            return self.restore(None, why=_describe(e))
        skipped = [d for d in journal.diagnostics if f"{INTENTS}, line" in d]
        return self.restore(operations, skipped=skipped)

    def restore(
        self,
        operations: Sequence[Mapping[str, Any]] | None,
        *,
        why: str | None = None,
        skipped: Sequence[str] = (),
    ) -> list[str]:
        """Replay ``operations`` (``Journal.operations()``) and the end records
        for this unit's serial (``restore_from`` gives it the journal's). None
        means the journal couldn't be read (``why``), and ``skipped`` names lines
        its reader skipped. Either way every channel gets a standing notice,
        published at once, but for the lines that a verified off of that channel has
        covered since. Returns what couldn't be read, less what every channel has
        covered. Reads the disk, so it runs where start-up does its file I/O."""
        problems = self._restore(operations, why, list(skipped))
        self.publish()
        self._changed()
        return problems

    def _restore(
        self,
        operations: Sequence[Mapping[str, Any]] | None,
        why: str | None,
        skipped: list[str],
    ) -> list[str]:
        problems: list[str] = []
        ended: Ended = {}
        covered: Covered = {}
        named: dict[tuple[str, str], set[str]] = {}
        try:
            paths = sorted(self.path.parent.glob(END_RECORDS))
        except OSError as e:
            paths = [self.path]
            problems.append(f"the end records couldn't be listed ({_describe(e)})")
        for path in paths:
            entries, lines, problem = self._read_end_record(path)
            if problem is not None:
                problems.append(problem)
            if path.name == self.path.name:
                ended, covered = entries, lines
            for key, op_id in entries.items():
                named.setdefault(key, set()).add(op_id)
        if operations is None:
            reason = why or "the journal couldn't be read"
            with self._lock:
                self._ended, self._covered = ended, covered
                for channel in self._channels.values():
                    channel.unreadable = (reason,)
            return problems
        keyed, unread, questionable = replay(
            operations, named, clock_now=self.clock(), wall_now=self.wall()
        )
        bad = [why for serial, why in unread if serial in (None, self.serial)]
        for serial, text in unread:
            if serial not in (None, self.serial):
                log.warning(
                    "%s: not its timer (serial %s): %s", self.unit, serial, text
                )
        problems.extend(questionable)
        with self._lock:
            self._ended, self._covered = ended, covered
            self._seq = max(self._seq, len(operations))
            for (serial, name), obligations in keyed.items():
                if serial != self.serial or not obligations:
                    continue
                if name not in self._channels:
                    # Never a timer for a channel that isn't real: the notice
                    # stands instead.
                    bad.extend(
                        f"operation {o.op_id} names {name}, which {self.unit}"
                        " doesn't have"
                        for o in obligations
                    )
                    continue
                self._channels[name].obligations = list(obligations)
            # The journal's own diagnostics report skipped lines: they are in the
            # notice, not repeated in what this returns.
            for name, channel in self._channels.items():
                done = covered.get((self.serial, name), ())
                channel.unreadable = tuple(
                    line for line in skipped + bad if line not in done
                )
            left = {why for c in self._channels.values() for why in c.unreadable}
            problems.extend(why for why in bad if why in left)
        return problems

    @staticmethod
    def _read_end_record(path: Path) -> tuple[Ended, Covered, str | None]:
        """An end record's entries, and the lines it covers; a missing file has none,
        and one that can't be read is taken as empty, which errs toward one extra
        OFF. An older version's has no covered lines."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, {}, None
        except (OSError, ValueError, RecursionError) as e:
            return {}, {}, f"{path.name} couldn't be read ({_describe(e)})"
        found = data.get("ended") if isinstance(data, dict) else None
        if not isinstance(found, list):
            return {}, {}, f"{path.name} isn't an end record"
        entries: Ended = {}
        for entry in found:
            if isinstance(entry, dict) and all(
                isinstance(entry.get(k), str) for k in ("serial", "channel", "op_id")
            ):
                entries[entry["serial"], entry["channel"]] = entry["op_id"]
        covered: Covered = {}
        lines = data.get("covered")
        for entry in lines if isinstance(lines, list) else ():
            if (
                isinstance(entry, dict)
                and all(isinstance(entry.get(k), str) for k in ("serial", "channel"))
                and isinstance(entry.get("lines"), list)
            ):
                covered[entry["serial"], entry["channel"]] = {
                    line for line in entry["lines"] if isinstance(line, str)
                }
        return entries, covered, None

    @staticmethod
    def _retry_at(channel: _Channel, earliest: Obligation) -> float:
        """With the lock held: when ``earliest`` may be tried again, -inf if at
        once. A failure of another operation never holds it back."""
        if channel.retry is None or channel.retry[0] != earliest.op_id:
            return -math.inf
        return channel.retry[1]

    @staticmethod
    def _earliest(obligations: list[Obligation]) -> Obligation | None:
        return min(obligations, key=lambda o: (o.deadline, o.seq), default=None)

    def _next(self, channel: _Channel) -> Obligation | None:
        """With the lock held: what fires first there, a stop that goes on included."""
        stop = [channel.stop] if channel.stop is not None else []
        return self._earliest([*channel.obligations, *stop])


class NewBook(Protocol):
    """A timed driver's way to make its book (``TimerHooks.new_book``). The App
    calls it once, at start-up, before the worker connects: the driver makes a
    ``TimerBook`` for ``unit`` (its name in the bench file) in ``state_dir``,
    with its own serial, channels and words, keeps it, and returns it.
    ``state`` is its worker's, for the book's ``on_update``; the App gives the
    rest of the book's arguments alike to every timed driver."""

    def __call__(
        self,
        unit: str,
        state_dir: Path,
        *,
        state: UnitState,
        clock: Callable[[], float],
        wall: Callable[[], float],
        edit_notices: Callable[[Callable[[list[str]], list[str]]], None],
        on_change: Callable[[], None],
    ) -> TimerBook: ...


@dataclass(frozen=True)
class TimerHooks:
    """What a driver whose outputs have a service timer gives the App
    (``Driver.service_timer``): ``new_book``, which makes and keeps its book,
    and ``turn_off``, its turn-off of one channel for the timer's item.

    ``clean_stop`` is for a driver whose outputs mustn't outlast the service: as
    the service stops, it runs on the worker, turns off every channel with a
    timer pending, its deadline still ahead or not, and returns whether it had
    any to turn off. Without it, the outputs stay as they are. It can turn off one without
    a timer too. ``left_on`` then says whether that hasn't read off."""

    new_book: NewBook
    turn_off: ChannelTurnOff
    clean_stop: Callable[[SequenceContext], bool] | None = None
    left_on: Callable[[], bool] = lambda: False


def sync_notices(ctx: SequenceContext, book: TimerBook) -> None:
    """Replace the unit's standing timer notices with the book's
    (``TimerBook.publish``), through the book's ``edit_notices`` or else
    ``ctx``."""
    book.publish(ctx)


class TimerItem:
    """The timer's worker item for the ``claims`` due on one unit together, and
    any that come due before it finishes its OFFs (added to ``claims``, and
    released by the item itself as it ends, since its caller may have stopped
    waiting before it ran). For each, unless its operation is no longer the channel's earliest due
    obligation, it turns that channel off, by the emergency route where the
    worker delegated identity. A read of off after an OFF ends the channel's
    obligations; anything else is tried again in ``RETRY_S``, recorded once, here,
    against its operation and the connection it ran on. If several are due as it starts,
    each gets an OFF before any is read (``TimerBook.first_off``), since an answer that
    doesn't come ends the item. That one counts for nothing: a channel's obligations end
    by its own OFF and reading after it. Once every channel was
    sent OFF, the end record is written. After a failure the worker may run the item
    again, so ``run_due`` writes it then, and only a channel that the item never reached
    waits for that.

    It is stamped as one sessionless stimulus whatever happens to the OFFs:
    dated as the last OFF's send began, or None if no OFF went out. ``ran`` says
    whether the worker ran it; ``attempts`` holds how each claim it reached went,
    also when it raised."""

    def __init__(
        self,
        book: TimerBook,
        claims: Sequence[Claim],
        *,
        stamps: Stamps,
        turn_off: ChannelTurnOff,
    ) -> None:
        self.book = book
        self.claims = list(claims)
        self.stamps = stamps
        self.turn_off = turn_off
        self.ran = False
        self.attempts: list[TimerAttempt] = []
        self.taken: list[Claim] = []  # claims it took itself, and releases

    def __call__(self, ctx: SequenceContext) -> list[TimerAttempt]:
        self.ran = True
        book, stamps = self.book, self.stamps
        # The connection the worker opened for this item is counted by now.
        connection = book.connections
        started = reached_all = False
        sent_wall: float | None = None

        def stamp() -> None:
            nonlocal sent_wall
            sent_wall = book.wall()

        try:
            first = self.claims if len(self.claims) > 1 and book.first_off else ()
            if first and (ctx.set_aside or ctx.transport.poisoned):
                first = ()  # after a fault each stop is on its own, as the loop has it
            for index, claim in enumerate(first):
                if not book.check(claim.channel, claim.op_id):
                    continue
                if not started:
                    stamps.sessionless_started(book.unit, label=TIMER_LABEL)
                    started = True
                before = sent_wall
                try:
                    book.first_off(ctx, claim.channel, index > 0, stamp)
                except AmbiguousIO, DeviceGone, OSError:
                    book.passed_over(c.channel for c in first[index:])
                    raise
                except Exception as e:  # noqa: BLE001 - the loop meets it again
                    sent_wall = before
                    ctx.note(f"{claim.channel}'s first OFF failed: {_describe(e)}")
            index = 0
            while True:
                if index == len(self.claims):
                    # Any channel that came due while this item waited or ran is
                    # turned off here too, before the end record's disk wait.
                    taken = book.claim_due()
                    self.taken.extend(taken)
                    self.claims.extend(taken)
                    if index == len(self.claims):
                        reached_all = True
                        break
                claim = self.claims[index]
                index += 1
                book.passed_over([claim.channel], reached=True)
                if not book.check(claim.channel, claim.op_id):
                    self.attempts.append(
                        TimerAttempt(claim.channel, claim.op_id, "stale")
                    )
                    continue
                if not started:
                    stamps.sessionless_started(book.unit, label=TIMER_LABEL)
                    started = True
                marks: list[OffMark] = []

                @contextmanager
                def sending(
                    channel: str = claim.channel, marks: list[OffMark] = marks
                ) -> Iterator[None]:
                    nonlocal sent_wall
                    before = sent_wall
                    marks.append(book.before_off(channel))
                    sent_wall = book.wall()
                    try:
                        yield
                    except (NotSent, DeviceGone, OSError) as error:
                        if isinstance(error, NotSent) or getattr(
                            error, "write_not_started", False
                        ):
                            # This OFF never went out. Keep any earlier stamp.
                            marks.pop()
                            sent_wall = before
                        raise

                reading: Reading = "unknown"
                detail = None
                try:
                    got = self.turn_off(
                        ctx,
                        claim.channel,
                        emergency=ctx.identity_delegated,
                        sending=sending,
                    )
                except BaseException as e:
                    book.attempt_failed(claim.channel, claim.op_id, connection)
                    self.attempts.append(
                        TimerAttempt(claim.channel, claim.op_id, "failed", _describe(e))
                    )
                    # Nothing more goes out on this item after a failure: the
                    # channels it didn't reach go first in the next.
                    book.passed_over(c.channel for c in self.claims[index:])
                    raise
                reading = got if got in ("off", "on") else "unknown"
                if reading == "off" and not marks:
                    reading, detail = "unknown", "it read off, but no OFF was sent"
                if reading == "off" and book.in_doubt():
                    reading = "unknown"
                    detail = "it read off, but on a link opened again after a fault"
                if reading == "off":
                    book.verified_off(claim.channel, marks[-1])
                    book.stop_over(claim.channel)
                else:
                    book.attempt_failed(claim.channel, claim.op_id, connection)
                self.attempts.append(
                    TimerAttempt(claim.channel, claim.op_id, reading, detail)
                )
        finally:
            # Each step whatever the one before it met: the stamp, the notices,
            # the end record and the claims the item took.
            try:
                if started:
                    # Dated as the last OFF's send began; None if none went out.
                    stamps.record_stimulus(
                        book.unit, label=TIMER_LABEL, stimulus_wall=sent_wall
                    )
            finally:
                try:
                    sync_notices(ctx, book)
                    if reached_all:
                        self._write_end_record(ctx)
                finally:
                    for claim in self.taken:
                        book.release(claim.channel)
        return list(self.attempts)

    def _write_end_record(self, ctx: SequenceContext) -> None:
        """The end record, if a channel read off; what stopped it goes in the
        notes and on each such attempt. It never raises."""
        if not any(a.result == "off" for a in self.attempts):
            return
        problem = self.book.write_end_record()
        if problem is not None:
            ctx.note(problem)
            self.attempts = [
                replace(a, detail=problem) if a.result == "off" else a
                for a in self.attempts
            ]


def timer_item(
    book: TimerBook,
    claims: Sequence[Claim],
    *,
    stamps: Stamps,
    turn_off: ChannelTurnOff,
) -> TimerItem:
    """The timer's worker item for ``claims`` (``TimerItem``)."""
    return TimerItem(book, claims, stamps=stamps, turn_off=turn_off)


async def run_due(
    book: TimerBook, *, submit: Submit, stamps: Stamps, turn_off: ChannelTurnOff
) -> list[TimerAttempt]:
    """Submit one timer item for every due obligation of ``book``'s unit, on the
    safe route (``TIMER_AUTHORITY``, ``Priority.SAFE``, past a quarantine), and
    say how each went. One that fails, or whose item never runs, is tried again
    in ``RETRY_S``; one the item didn't reach, at the next wake. Its own claims
    are released here, even if this is cancelled, and those the item took up as
    it ran by the item, whenever it runs, so none is left never to fire."""
    claims = book.claim_due()
    if not claims:
        return []
    item = timer_item(book, claims, stamps=stamps, turn_off=turn_off)
    try:
        return await submit(
            item,
            label=TIMER_LABEL,
            authority=TIMER_AUTHORITY,
            writes=True,
            deadline_s=STOP_TRY_S
            if all(claim.op_id == STOP for claim in claims)
            else TIMER_ITEM_S,
            priority=Priority.SAFE,
            allow_unhealthy=True,
        )
    except Exception as e:  # noqa: BLE001 - reported, and tried again
        why = _describe(e)
        log.warning("%s: the service timer's turn-off failed: %s", book.unit, why)
        reached = {a.channel for a in item.attempts}
        if not any(a.result == "failed" for a in item.attempts):
            # The worker may have opened a connection for this item that
            # failed to identify. Delay that generation's retry, even if it
            # opened after submission. A later reconnect must still act now.
            connection = getattr(e, "preparation_generation", book.connections)
            for claim in item.claims:
                if claim.channel not in reached:
                    book.attempt_failed(claim.channel, claim.op_id, connection)
        attempts = list(item.attempts)
        # An end verified earlier in the item is never lost to a later failure. Not on
        # one of the threads that a turn-off needs.
        if any(a.result == "off" for a in attempts):
            one = anyio.CapacityLimiter(1)
            await anyio.to_thread.run_sync(book.write_end_record, limiter=one)
        return attempts + [
            TimerAttempt(c.channel, c.op_id, "failed", why)
            for c in item.claims
            if c.channel not in reached
        ]
    finally:
        for claim in claims:
            book.release(claim.channel)


class Wakeup:
    """The App's interruptible wait for ``run_timer``. Made on the event loop
    that waits; ``set`` may be called from any thread, never blocks and never
    raises. A ``set`` after ``clear`` ends the next ``wait`` at once."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()

    def set(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._event.set)
        except RuntimeError:  # the loop has closed: nothing waits
            pass

    def clear(self) -> None:
        """On the event loop, before reading the book for the next wait."""
        self._event.clear()

    async def wait(self, timeout: float) -> None:
        """Until ``set``, or ``timeout`` seconds."""
        with anyio.move_on_after(max(0.0, timeout)):
            await self._event.wait()


async def run_timer(
    book: TimerBook,
    wakeup: Wakeup,
    *,
    submit: Submit,
    stamps: Stamps,
    turn_off: ChannelTurnOff,
) -> None:
    """The App's timer loop for one timed instrument, whose book was given
    ``wakeup.set`` as ``on_change``; it runs until cancelled. Each round clears
    the wakeup before it reads the book, so a change made while it runs or
    waits ends the next wait at once."""
    while True:
        wakeup.clear()
        delay: float
        try:
            await run_due(book, submit=submit, stamps=stamps, turn_off=turn_off)
            delay = book.wait_s()
        except Exception:
            log.exception("%s: the service timer's round failed", book.unit)
            delay = RETRY_S
        # The event loop's clock stops during suspend. Recheck the book's
        # suspend-counting clock within a second of resuming.
        await wakeup.wait(min(delay, 1.0))
