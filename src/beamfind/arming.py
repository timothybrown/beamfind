"""Arming (Design 9.2): a grant the user approves once, with ``bench_arm``'s prompt.

A grant belongs to one session. It covers named channels of named units within a value
envelope, for 1 to 60 minutes or until the session ends, and only on the connection
generation each unit had when it was granted. Inside it, an energizing call needs no
prompt of its own: its commit asks ``covers`` with its final values.

**Two kinds of entry.** A supply's channel is bounded by the most volts and amps
(``ChannelLimit``); a generator's by a signed range, high and low in volts at its
declared load (``LevelRange``). An instrument's entries are all one kind, the kind its
driver's ``ceilings`` returns (``bench_arm`` checks that). A range covers a call's
range when ``grant.low <= low`` and ``high <= grant.high``. A grant naming a range also
keeps the lines that showed it to the user (``shown``).

**Time.** Every grant counts on two clocks: the monotonic one, which stops while the
computer sleeps, and one that counts time asleep (``boot``). Its time left is the
smaller of the two, so a sleep can't stretch what was approved. With no ``boot``,
every grant is refused. One that lasts until the session ends is infinite on both, and
``snapshot`` gives its seconds left as None: no infinity leaves this module but in a
``Grant``.

Grants are kept in memory only, so a service restart ends them all. A grant also ends
at its expiry (on whichever clock says so first), on ``bench_safe`` (``revoke_all``),
once a unit it covers is found lost, meaning absent or set aside (``revoke_unit``
with ``lost``; nothing polls a unit, so a call to it or its timer has to find that),
on a new connection generation for one (``revoke_unit``, or ``covers`` finding one),
when the same session's next grant replaces it, when the session gives it up
(``revoke_session``: bench_release with ``end_approval``), and when its session ends
(the same: the bridge's goodbye, or the grace after its last connection closes; the
grace counts only time awake, but the grant's expiry counts a sleep too).

**Revocation epochs.** A request for a grant waits (``bench_arm`` identifies its
units first), and a grant approved before an emergency stop must not take effect
after it. So ``revoke_all`` moves a global epoch, and ``revoke_session``, a
``revoke_unit`` that ends a session's grant, and each new grant move that session's
epoch. A takeover (``revoke_unit`` with ``taken_back``: the user took a unit's panel
back, Task 31) also moves that unit's takeover epoch, which never moves back: a
takeover ends every approval on the unit, so a request begun before it is refused
even if the unit was reclaimed by the time it would be granted (backlog 1; final
review F9). A loss moves that unit's loss epoch in the same way, since a request may
have recorded the connection that was lost. ``bench_arm`` reads
``epochs(session)`` as it starts and passes them to
``grant(since=...)``, which refuses (``Superseded``) if the global or the session's
epoch has moved since (a bench_safe, the session ending, or a newer bench_arm from
the same session ran while it waited), or the takeover or loss epoch of a unit the
envelope names. The comparison is under the lock that issues the grant. That
refusal ends nothing, so an older request never replaces or ends a newer one's grant.

``covers`` runs at a commit, under the worker's item lock: it takes this module's
lock only briefly, and never waits on anything else or does I/O. It fails closed: a
value that isn't a finite magnitude is never covered, and a call stating no values
isn't either. A grant bounds on-time too (ruling R76, D2(a)): a call's output timer
must end within it, so its ``timer_s`` is at most the seconds the grant has left.

Session tokens are never shown: ``Grant``'s repr leaves out its session, and
``snapshot`` gives ``public_id``.
"""

import logging
import math
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from beamfind.config import ChannelLimit
from beamfind.journal import public_id
from beamfind.words import UNTIL_SESSION_ENDS

log = logging.getLogger(__name__)

# A grant's length, in minutes: at most an hour (the user's, 2026-12-09), or
# UNTIL_SESSION_ENDS, with no time limit (the user's, 2026-12-29).
MIN_MINUTES = 1.0
MAX_MINUTES = 60.0

NO_SUCH_GRANT = "no such grant (replaced or revoked)"
EXPIRED = "the grant expired"
ANOTHER_SESSION = "another session's grant"
NO_VALUES = "the call states no channel values to check against the grant"
# A call's timer_s that arms no output timer (the owner's, fix round 1; open question
# 13): the user's own approval only, never an arming grant's, since nothing would end
# what it turned on by the grant's end (ruling R76, D2(a)).
NO_TIMER = "none"
NO_TIMER_UNDER_GRANT = (
    "timer_s none is never allowed under an arming grant. Choose a timer that"
    " fits any time left on the grant. To choose no timer, call the tool directly"
    " for approval."
)
SUPERSEDED = (
    "bench_safe (or a newer bench_arm, or bench_release with end_approval) ran while"
    " arming; nothing was granted"
)
# Where the service has no clock that counts time asleep, a grant is refused rather
# than counted on a clock that stops while the computer sleeps.
NO_SLEEP_CLOCK = (
    "Beamfind has no clock that counts time asleep, and a grant must count that"
    " time too, so nothing can be armed here"
)

# What ``epochs`` gives: the global epoch, the session's, each unit's takeover epoch,
# and each unit's loss epoch with that loss in words (a unit missing from one had none
# then).
Epochs = tuple[int, int, dict[str, int], dict[str, tuple[int, str]]]


def taken_back_while_arming(units: list[str]) -> str:
    """``Superseded``'s reason when ``units`` were taken back while arming."""
    owners = " and ".join(f"{unit}'s" for unit in units)
    return (
        f"the user took {owners} panel back while arming, which ends every approval"
        " on it, even once it is reclaimed (if it is still taken back, bench_reclaim,"
        " which the user approves, comes first); nothing was granted"
    )


_FIELDS = (("volts", "V"), ("amps", "A"))

# A signed level in volts: finite, never a bool, an int kept as a float.
Level = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class LevelRange(BaseModel):
    """A generator channel's signed range, in volts at its declared load: the values
    a commit carries, a grant's entry, and the limits its driver resolves (a "none"
    taken as the rated window). Strict: finite, non-boolean bounds, high at least
    low, and no other keys. Built with keywords."""

    model_config = ConfigDict(extra="forbid")

    high: Level
    low: Level

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not self.high >= self.low:
            raise ValueError("high must be at least low")
        return self


# What a grant's entry or a commit's value is: one of the two kinds.
type Bound = ChannelLimit | LevelRange


class Superseded(ValueError):
    """Grants were ended, the session granted again, or a unit the request names was
    taken back or lost, after the request began (``grant``'s ``since``). It ends
    nothing.

    ``taken_back``, ``lost``: only a takeover, or a loss, of a unit it names
    superseded it; the global and the session's epochs hadn't moved since it began
    (backlog 1's review).
    """

    def __init__(
        self,
        reason: str = SUPERSEDED,
        *,
        taken_back: bool = False,
        lost: bool = False,
    ) -> None:
        super().__init__(reason)
        self.taken_back = taken_back
        self.lost = lost


@dataclass(frozen=True)
class Grant:
    """What the user approved. ``session`` is the session's token, so it is left out
    of the repr; show ``public_id(session)`` instead."""

    id: str
    session: str = field(repr=False)
    label: str
    envelope: dict[str, dict[str, Bound]]
    generations: dict[str, int]
    # The expiry on the monotonic clock. A copy that ``active`` or ``grant`` returns
    # has it moved to the effective expiry, as of when the copy was made, so
    # ``expires_monotonic - monotonic()`` is its time left. Infinite, as is
    # ``expires_boot``, for a grant that lasts until its session ends.
    expires_monotonic: float
    # The expiry on the clock that counts time asleep.
    expires_boot: float
    # A grant with a range: each instrument's lines that showed it, as checked.
    shown: dict[str, list[str]] = field(default_factory=dict)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_magnitude(value: object) -> bool:
    """A finite number, not negative; an int too large for a float isn't one."""
    if not _is_number(value):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number >= 0


def length_s(minutes: object) -> float:
    """A grant's length in seconds, infinite for UNTIL_SESSION_ENDS. ValueError unless
    it is that text or 1 to 60 minutes: an infinite number is refused."""
    if minutes == UNTIL_SESSION_ENDS:
        return math.inf
    if not _is_number(minutes) or not MIN_MINUTES <= minutes <= MAX_MINUTES:
        raise ValueError(
            f"a grant lasts {MIN_MINUTES:g} to {MAX_MINUTES:g} minutes or"
            f' "{UNTIL_SESSION_ENDS}", not {_show(minutes)}'
        )
    return minutes * 60


def _show(value: object) -> str:
    """A value for a message: its repr, cut short. An int past repr's digit limit has
    none, so its type is shown instead."""
    try:
        text = repr(value)
    except ValueError:
        return f"a {type(value).__name__} too long to show"
    return text if len(text) <= 40 else f"{text[:37]}..."


def _number(value: float) -> str:
    """6.0 as "6.0" and 5.0004 as "5.0004"."""
    return repr(float(value))


def _is_level(value: object) -> bool:
    """A finite number; an int too large for a float isn't one."""
    if not _is_number(value):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number)


def _range_problem(value: object) -> str | None:
    """Why ``value`` isn't a usable signed range, or None."""
    if not isinstance(value, LevelRange):
        return f"isn't a signed range (high and low): {_show(value)}"
    high, low = getattr(value, "high", None), getattr(value, "low", None)
    for bound in (high, low):
        if not _is_level(bound):
            return f"{_show(bound)} V isn't a finite level"
    if not high >= low:
        return f"its high, {_number(high)} V, is below its low, {_number(low)} V"
    return None


def outside_limits(value: object, limits: LevelRange) -> str | None:
    """Why the signed range ``value`` isn't within the signed bench ``limits`` in
    force, or None: it isn't a usable range, or its low is below theirs, or its high
    above theirs. Exact, bounds included: the generator's resolver quantizes a
    "none" inward, so a range copied from the shown limits passes. (``covers``
    checks a grant's own range itself.)"""
    problem = _range_problem(value)
    if problem is not None:
        return f"the range {problem}"
    assert isinstance(value, LevelRange)
    if not limits.low <= value.low:
        return "The requested low is below the bench file's low limit"
    if not value.high <= limits.high:
        return "The requested high is above the bench file's high limit"
    return None


def _range_exceeds(bound: Bound, ceiling: Bound) -> bool:
    """Whether a grant's entry no longer fits a changed ceiling when either is a
    signed range: the other kind, or a range outside it."""
    return (
        not isinstance(ceiling, LevelRange)
        or outside_limits(bound, ceiling) is not None
    )


def _bound_json(limit: Bound) -> dict[str, float]:
    """A grant's entry as numbers, each kind by its own fields."""
    if isinstance(limit, LevelRange):
        return {"high": limit.high, "low": limit.low}
    return {"volts": limit.volts, "amps": limit.amps}


def _copy(grant: Grant, expires_monotonic: float) -> Grant:
    """A copy whose envelope and generations can be changed without changing the
    grant itself, with this ``expires_monotonic`` (the effective expiry)."""
    return Grant(
        grant.id,
        grant.session,
        grant.label,
        {
            unit: {channel: limit.model_copy() for channel, limit in channels.items()}
            for unit, channels in grant.envelope.items()
        },
        dict(grant.generations),
        expires_monotonic,
        grant.expires_boot,
        {unit: list(lines) for unit, lines in grant.shown.items()},
    )


def _checked_envelope(envelope: object) -> dict[str, dict[str, Bound]]:
    """A copy of the envelope. It must name at least one unit, each with at least one
    channel, each limit a ChannelLimit of finite magnitudes or a LevelRange of finite
    levels, high at least low, and every limit of one instrument of the same kind:
    ValueError otherwise, or TypeError for something that isn't a dict or one of
    the two."""
    if not isinstance(envelope, dict):
        raise TypeError(f"a grant's envelope is a dict, not {_show(envelope)}")
    if not envelope:
        raise ValueError("a grant's envelope must name at least one instrument")
    copy: dict[str, dict[str, Bound]] = {}
    for unit, channels in envelope.items():
        if not isinstance(unit, str) or not isinstance(channels, dict):
            raise TypeError(
                f"{_show(unit)}: a grant's channels are a dict, not {_show(channels)}"
            )
        if not channels:
            raise ValueError(
                f"a grant's envelope must name at least one channel of {unit}"
            )
        copy[unit] = {}
        kinds = {type(limit) for limit in channels.values()}
        if kinds == {LevelRange}:
            for channel, limit in channels.items():
                if not isinstance(channel, str):
                    raise TypeError(
                        f"{unit}: a grant's channel is text, not {_show(channel)}"
                    )
                problem = _range_problem(limit)
                if problem is not None:
                    raise ValueError(f"{unit} {channel}: a grant's range {problem}")
                copy[unit][channel] = limit.model_copy()
            continue
        if LevelRange in kinds:
            raise ValueError(
                f"{unit}: a grant gives each instrument's channels one kind of limit,"
                " a signed range or volts and amps, not both"
            )
        for channel, limit in channels.items():
            if not isinstance(channel, str) or not isinstance(limit, ChannelLimit):
                raise TypeError(
                    f"{unit} {_show(channel)}: a grant's limit is a ChannelLimit, not"
                    f" {_show(limit)}"
                )
            for name, symbol in _FIELDS:
                value = getattr(limit, name, None)
                if not _is_magnitude(value):
                    raise ValueError(
                        f"{unit} {channel}: a grant's limit is a finite magnitude,"
                        f" not {_show(value)} {symbol}"
                    )
            copy[unit][channel] = limit.model_copy()
    return copy


class Arming:
    """See the module docstring."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        boot: Callable[[], float] | None = None,
    ) -> None:
        """Every grant counts on both clocks: ``clock``, the monotonic one, and
        ``boot``, which counts time asleep too. Without ``boot`` (no clock supplied
        that counts time asleep) every grant is refused (``NO_SLEEP_CLOCK``), never
        counted on ``clock`` alone, which stops while the computer sleeps. A test
        gives its one fake clock as both."""
        self._clock = clock
        self._boot = boot
        self._lock = threading.Lock()
        self._grants: dict[str, Grant] = {}  # grant ID -> grant
        self._by_session: dict[str, str] = {}  # session token -> grant ID
        # The newest connection generation known for each unit, from revoke_unit.
        self._generations: dict[str, int] = {}
        # Revocation epochs (module docstring): revoke_all's, and each session's. A
        # session's entry stays after it ends, so a request that read it can still
        # see it move; it is one int per session the service has seen.
        self._epoch = 0
        self._session_epochs: dict[str, int] = {}
        # Each unit's takeover epoch (module docstring): how many takeovers were
        # recorded on it. One int per unit ever taken back.
        self._takeover_epochs: dict[str, int] = {}
        # Each unit's loss epoch: how many times it was found absent or was set aside,
        # and the last of them in words.
        self._losses: dict[str, tuple[int, str]] = {}
        # Each session whose last grant a unit ended, until something replaces it:
        # the grant's ID and why it ended (``ended``).
        self._ended: dict[str, tuple[str, str]] = {}

    def epochs(self, session: str) -> Epochs:
        """The global and ``session``'s revocation epochs now, and every unit's
        takeover and loss epochs, for ``grant``'s ``since``."""
        with self._lock:
            return (
                self._epoch,
                self._session_epochs.get(session, 0),
                dict(self._takeover_epochs),
                dict(self._losses),
            )

    def _superseded(
        self, session: str, units: list[str], since: Epochs
    ) -> Superseded | None:
        """Under the lock: the refusal of a request that began at ``since``
        (``epochs``) for a grant on ``units``, if it is superseded now, or None."""
        everyone, mine, takeovers, losses = since
        if (everyone, mine) != (self._epoch, self._session_epochs.get(session, 0)):
            return Superseded()
        taken = sorted(
            unit
            for unit in set(units)
            if self._takeover_epochs.get(unit, 0) != takeovers.get(unit, 0)
        )
        if taken:
            return Superseded(taken_back_while_arming(taken), taken_back=True)
        for unit in sorted(set(units)):
            loss = self._losses.get(unit)
            if loss is not None and loss != losses.get(unit):
                return Superseded(
                    f"while arming, {loss[1]}. Nothing was granted", lost=True
                )
        return None

    def grant(
        self,
        session: str,
        label: str,
        envelope: dict[str, dict[str, Bound]],
        minutes: float | str,
        generations: dict[str, int],
        since: Epochs | None = None,
        *,
        still: Callable[[], bool] = lambda: True,
        shown: Mapping[str, list[str]] | None = None,
    ) -> Grant:
        """Grant ``envelope`` to ``session`` for ``minutes``, a number or
        UNTIL_SESSION_ENDS, replacing the session's earlier grant, whose ID then covers
        nothing.

        ``generations`` gives each unit's connection generation, recorded after the
        unit was identified. Raises ValueError unless ``minutes`` is that text or 1 to
        60, the envelope names at least one unit and each of its units at least one
        channel, each limit is a finite magnitude (or each of an instrument's is a
        signed range of finite levels, high at least low), and each unit has a
        generation of at least 1 that is still its newest; TypeError for an argument
        of the wrong type. (``bench_arm`` checks the envelope against the bench file
        first.) ``shown`` gives the lines that showed an instrument's range to the
        user, kept with the grant: only for an instrument the envelope names.

        ``since``, from ``epochs(session)`` as the request began: if the global or
        the session's epoch has moved, or the takeover or loss epoch of a unit the
        envelope names, under the lock that issues the grant, it raises
        ``Superseded`` (a ValueError) and changes nothing.

        ``still`` rechecks the envelope's limits revisions under the arming lock
        immediately before publication. It must never block or acquire a lock.

        **Any other refused grant still ends the session's earlier grant,** whatever
        the refusal, ValueError or TypeError, and grants nothing: bench_arm calls
        this only after the user approved its prompt, and asking for a new grant
        means the earlier one (perhaps a wider one) is no longer wanted. Only a
        missing session token, which names no session, changes nothing.
        """
        if not isinstance(session, str) or not session:
            raise ValueError(f"a grant needs the session's token, not {_show(session)}")
        if since is not None:
            units = (
                [unit for unit in envelope if isinstance(unit, str)]
                if isinstance(envelope, dict)
                else []
            )
            with self._lock:
                refusal = self._superseded(session, units, since)
            if refusal is not None:
                raise refusal  # whatever else is wrong: it changes nothing
        try:
            return self._grant(
                session, label, envelope, minutes, generations, since, still, shown
            )
        except Superseded:
            # A newer request, or what ended grants since, decides: ending the
            # session's grant now could end a newer request's.
            raise
        except BaseException:
            with self._lock:
                earlier = self._remove_session_grant(session)
                self._session_changed(session)
            if earlier is not None:
                log.info(
                    "arming: grant %s revoked: its replacement was refused", earlier.id
                )
            raise

    def _grant(
        self,
        session: str,
        label: str,
        envelope: dict[str, dict[str, Bound]],
        minutes: float | str,
        generations: dict[str, int],
        since: Epochs | None,
        still: Callable[[], bool],
        shown: Mapping[str, list[str]] | None,
    ) -> Grant:
        if not isinstance(label, str):
            raise TypeError(f"a grant's label is text, not {_show(label)}")
        lasts = length_s(minutes)
        checked = _checked_envelope(envelope)
        lines: dict[str, list[str]] = {}
        for unit, given in (shown or {}).items():
            if unit not in checked:
                raise ValueError(f"shown lines for {_show(unit)}, which isn't armed")
            if not isinstance(given, list) or not all(
                isinstance(line, str) for line in given
            ):
                raise TypeError(f"{unit}: shown lines are text, not {_show(given)}")
            lines[unit] = list(given)
        if self._boot is None:
            raise ValueError(NO_SLEEP_CLOCK)
        if not isinstance(generations, dict):
            raise TypeError(f"generations must be a dict, not {_show(generations)}")
        recorded: dict[str, int] = {}
        for unit in checked:
            generation = generations.get(unit)
            if (
                not isinstance(generation, int)
                or isinstance(generation, bool)
                or generation < 1
            ):
                raise ValueError(
                    f"{unit} needs a connection generation of at least 1, not"
                    f" {_show(generation)}: identify it before arming"
                )
            recorded[unit] = generation
        grant_id = uuid.uuid4().hex
        with self._lock:
            if since is not None and (
                refusal := self._superseded(session, list(checked), since)
            ):
                raise refusal
            for unit, generation in recorded.items():
                newest = self._generations.get(unit, 0)
                if generation < newest:
                    raise ValueError(
                        f"{unit} reconnected while arming (connection {newest}, not"
                        f" {generation}); arm again"
                    )
            self._remove_session_grant(session)
            grant = Grant(
                grant_id,
                session,
                label,
                checked,
                recorded,
                self._clock() + lasts,
                self._boot() + lasts,
                lines,
            )
            if not still():
                raise ValueError(
                    "the instrument's limits changed while the grant was checked: arm again"
                )
            self._grants[grant_id] = grant
            self._by_session[session] = grant_id
            self._ended.pop(session, None)
            self._session_changed(session)  # an older request in flight is stale
            return self._effective(grant, self._clock())

    @property
    def counts_sleep(self) -> bool:
        """Whether a grant can be given: there is a clock that counts time asleep
        (``boot``)."""
        return self._boot is not None

    def _left(self, grant: Grant, now: float) -> float:
        """Under the lock: the grant's seconds left, ``now`` being the monotonic
        clock's reading: the smaller of its time left on that clock and on the one
        that counts time asleep (without which no grant is given)."""
        return min(grant.expires_monotonic - now, grant.expires_boot - self._boot())

    def _effective(self, grant: Grant, now: float) -> Grant:
        """Under the lock: a copy of the grant, its expiry on the monotonic clock
        moved to its effective one (``Grant.expires_monotonic``)."""
        return _copy(grant, now + self._left(grant, now))

    def covers(
        self,
        grant_id: str,
        session: str,
        unit: str,
        generation: int,
        values: dict[str, Bound],
        *,
        timer_s: float | str | None = None,
        show: Callable[[dict[str, LevelRange]], list[str]] | None = None,
    ) -> str | None:
        """None if the grant covers these final values on ``unit``'s connection
        ``generation``, and the call's output timer, ``timer_s``, ends within the
        grant. A timer that fits does not guarantee a physical stop by expiry.
        Otherwise the reason it
        doesn't. A generation other than the one recorded ends the whole grant. A
        ``timer_s`` of None (a call that arms no timer, such as a cap write) isn't
        checked here; NO_TIMER (a call that turns its timer off) is refused.

        A channel the grant gives a signed range covers a call's signed range inside
        it, bounds included; any other kind of value is refused. The grant has ended
        once either of its clocks says so (``_left``).

        ``show``, the unit's driver's lines for a grant's ranges at the declared
        load in force now (``Driver.limit_lines``), must give exactly the lines the
        grant was approved with (``Grant.shown``), or the grant doesn't cover the
        call: a range approved at one load never bounds a call at another. It is
        computed from memory alone, so it neither blocks nor does I/O. (The signed
        limits in force bound every call at the App's gate, apart from this.)"""
        with self._lock:
            grant = self._grants.get(grant_id) if isinstance(grant_id, str) else None
            if grant is None:
                ended = self._ended.get(session)
                if ended is None or ended[0] != grant_id:
                    return NO_SUCH_GRANT
                return (
                    f"the approval ended because {ended[1]}. Request a new grant with"
                    " bench_arm."
                )
            now = self._clock()
            left = self._left(grant, now)
            if left <= 0:
                return EXPIRED
            if grant.session != session:
                return ANOTHER_SESSION
            limits = grant.envelope.get(unit)
            if limits is None:
                return f"{unit} isn't in the grant"
            if grant.generations[unit] != generation:
                self._remove(grant)
                self._session_changed(grant.session)  # as revoke_unit does
                return f"{unit} reconnected since the grant"
            if not isinstance(values, dict) or not values:
                return NO_VALUES
            for channel, value in sorted(values.items(), key=lambda item: str(item[0])):
                limit = limits.get(channel)
                if limit is None:
                    return (
                        f"{channel} isn't in the grant, which must cover every output"
                        " that the call turns on"
                    )
                if isinstance(limit, LevelRange):
                    problem = _range_problem(value)
                    if problem is not None:
                        return f"{channel}'s final range {problem}"
                    if not limit.low <= value.low:
                        return (
                            f"{channel} {_number(value.low)} V is below the grant's"
                            f" low of {_number(limit.low)} V. Choose a range inside"
                            " the grant or request a new grant with bench_arm."
                        )
                    if not value.high <= limit.high:
                        return (
                            f"{channel} {_number(value.high)} V is above the grant's"
                            f" high of {_number(limit.high)} V. Choose a range inside"
                            " the grant or request a new grant with bench_arm."
                        )
                    continue
                if not isinstance(value, ChannelLimit):
                    return (
                        f"{channel}'s final values aren't a ChannelLimit:"
                        f" {_show(value)}"
                    )
                for name, symbol in _FIELDS:
                    stated = getattr(value, name, None)
                    most = getattr(limit, name)
                    if not _is_magnitude(stated):
                        return (
                            f"{channel} {_show(stated)} {symbol} isn't a finite"
                            " magnitude"
                        )
                    if not stated <= most:
                        return (
                            f"{channel} {_number(stated)} {symbol} is above the grant's"
                            f" {_number(most)} {symbol}"
                        )
            ranges = {
                channel: limit
                for channel, limit in limits.items()
                if isinstance(limit, LevelRange)
            }
            if ranges and show is not None:
                approved = grant.shown.get(unit)
                try:
                    now_shown = [f"{unit} {line}" for line in show(ranges)]
                except Exception:  # noqa: BLE001 - any failure is a refusal
                    now_shown = None
                if now_shown != approved:
                    was = "; ".join(approved or []) or "nothing"
                    reads = "; ".join(now_shown) if now_shown else "nothing it shows"
                    return (
                        f"the user approved {was}, which now reads {reads}, as the"
                        " generator's declared load changed since the grant: arm"
                        " again"
                    )
            if timer_s == NO_TIMER:
                return NO_TIMER_UNDER_GRANT
            if timer_s is not None:
                if not _is_magnitude(timer_s):
                    return f"its timer_s, {_show(timer_s)}, isn't a finite magnitude"
                if not timer_s <= left:
                    return (
                        f"its timer_s, {_show(timer_s)} s, would outlive the grant,"
                        f" which has about {left:g} s left. The timer must fit the"
                        " time remaining when Beamfind approves the call. Choose a"
                        " shorter timer or call the tool directly for approval."
                    )
            return None

    def active(self, session: str) -> Grant | None:
        """The session's grant, unless it has ended."""
        with self._lock:
            grant = self._grants.get(self._by_session.get(session, ""))
            now = self._clock()
            if grant is None:
                return None
            # Read the time left once: a sleep between two readings could end it.
            effective = self._effective(grant, now)
            return effective if effective.expires_monotonic > now else None

    def ended(self, session: str) -> str | None:
        """Why a unit ended the session's last grant, such as "the load couldn't be
        reached", or None: nothing said why, the grant had already expired, or
        something has replaced or ended it since."""
        with self._lock:
            ended = self._ended.get(session)
            return None if ended is None else ended[1]

    def revoke_all(self, reason: str) -> None:
        """End every grant, and refuse every request already begun (bench_safe)."""
        with self._lock:
            count = len(self._grants)
            self._grants.clear()
            self._by_session.clear()
            self._ended.clear()
            self._epoch += 1
        if count:
            log.info("arming: %d grant(s) revoked: %s", count, reason)

    def revoke_unit(
        self,
        unit: str,
        generation: int | None = None,
        *,
        reason: str = "reconnected",
        taken_back: bool = False,
        lost: bool = False,
        why: str | None = None,
    ) -> None:
        """End every grant covering ``unit``: it has a new connection generation, the
        user took its front panel back (Task 31), or it was found lost; ``reason``
        says which in the log. Each session whose grant ended refuses its requests
        already begun.

        Given that ``generation``, a later grant recorded on an older one is refused,
        so a reconnection between identifying the unit and granting can't leave a
        grant on the old connection. With ``taken_back`` (``App.on_taken_back``),
        the unit's takeover epoch moves too, in the same hold of the lock, so every
        request already begun whose envelope names it is refused, whichever session
        made it, even if the unit is reclaimed before its grant would be made.

        With ``lost`` (``App.on_unreachable``: it is absent or was set aside), the
        unit's loss epoch moves likewise, and nothing is logged: a turn-off may be
        next, which must not wait for a log, and the unit's change of health is in
        the audit log. ``why`` says in words what happened to the unit, for each
        session whose grant this ended (``ended``, ``covers``); a loss needs it.
        """
        if lost and why is None:
            raise ValueError("a loss says why")
        with self._lock:
            if generation is not None:
                self._generations[unit] = max(
                    self._generations.get(unit, 0), generation
                )
            if taken_back:
                self._takeover_epochs[unit] = self._takeover_epochs.get(unit, 0) + 1
            if lost:
                self._losses[unit] = self._losses.get(unit, (0, ""))[0] + 1, why
            ended = [g for g in self._grants.values() if unit in g.envelope]
            now = self._clock()
            for grant in ended:
                self._remove(grant)
                self._session_changed(grant.session)
                if why is not None and self._left(grant, now) > 0:
                    self._ended[grant.session] = grant.id, why
        if lost:
            return
        for grant in ended:
            log.info("arming: grant %s revoked: %s (%s)", grant.id, unit, reason)

    def revoke_exceeding(
        self, unit: str, ceilings: Mapping[str, Bound], *, reason: str
    ) -> list[str]:
        """End whole grants whose envelope exceeds a changed ceiling on this unit: a
        signed range not inside the new signed limits, bounds included, or an entry
        of the other kind, ends its grant too."""
        with self._lock:
            ended = [
                grant
                for grant in self._grants.values()
                if any(
                    name in ceilings
                    and (
                        _range_exceeds(bound, ceilings[name])
                        if isinstance(bound, LevelRange)
                        or isinstance(ceilings[name], LevelRange)
                        else bound.volts > ceilings[name].volts
                        or bound.amps > ceilings[name].amps
                    )
                    for name, bound in grant.envelope.get(unit, {}).items()
                )
            ]
            for grant in ended:
                self._remove(grant)
                self._session_changed(grant.session)
        for grant in ended:
            log.info("arming: grant %s revoked: %s (%s)", grant.id, unit, reason)
        return [grant.id for grant in ended]

    def revoke_session(self, session: str, reason: str = "its session ended") -> bool:
        """End the session's grant, and refuse its requests already begun: its
        session ended, it asked for a new one (bench_arm) or it gave this one up
        (bench_release). Returns whether a grant was still in force; ``reason`` is
        for the log."""
        with self._lock:
            grant = self._remove_session_grant(session)
            in_force = grant is not None and self._left(grant, self._clock()) > 0
            self._ended.pop(session, None)
            self._session_changed(session)
        if grant is not None:
            log.info("arming: grant %s revoked: %s", grant.id, reason)
        return in_force

    def snapshot(self) -> list[dict]:
        """Each grant in force: its ID, its session's public ID, label, envelope and
        seconds left (``_left``), None with no time limit; and for a grant with a
        range, the lines that showed it (``shown``). No token."""
        with self._lock:
            now = self._clock()
            left = {grant.id: self._left(grant, now) for grant in self._grants.values()}
            live = [g for g in self._grants.values() if left[g.id] > 0]
            entries = []
            for grant in sorted(live, key=lambda g: (left[g.id], g.id)):
                seconds = left[grant.id]
                entry = {
                    "id": grant.id,
                    "session_id": public_id(grant.session),
                    "label": grant.label,
                    "envelope": {
                        unit: {
                            channel: _bound_json(limit)
                            for channel, limit in channels.items()
                        }
                        for unit, channels in grant.envelope.items()
                    },
                    "seconds_left": None if seconds == math.inf else seconds,
                }
                if grant.shown:
                    entry["shown"] = {
                        unit: list(lines) for unit, lines in grant.shown.items()
                    }
                entries.append(entry)
            return entries

    def _session_changed(self, session: str) -> None:
        """Under the lock: move the session's epoch."""
        self._session_epochs[session] = self._session_epochs.get(session, 0) + 1

    def _remove_session_grant(self, session: str) -> Grant | None:
        """Under the lock: remove the session's grant, if it has one, and return it."""
        grant = self._grants.get(self._by_session.get(session, ""))
        if grant is not None:
            self._remove(grant)
        return grant

    def _remove(self, grant: Grant) -> None:
        """Under the lock."""
        self._grants.pop(grant.id, None)
        if self._by_session.get(grant.session) == grant.id:
            del self._by_session[grant.session]
