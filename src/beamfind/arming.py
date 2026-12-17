"""Arming (Design 9.2): a grant the user approves once, with ``bench_arm``'s prompt.

A grant belongs to one session. It covers named channels of named units within a value
envelope, for 1 to 60 minutes, and only on the connection generation each unit had
when it was granted. Inside it, an energizing call needs no prompt of its own: its
commit asks ``covers`` with its final values.

Grants are kept in memory only, so a service restart ends them all. A grant also ends
at its expiry (on the monotonic clock), on ``bench_safe`` (``revoke_all``), on a new
connection generation for any unit it covers (``revoke_unit``, or ``covers`` finding
one), when the same session's next grant replaces it, and when its session ends
(``revoke_session``: the bridge's goodbye, or the grace after its last connection
closes).

**Revocation epochs.** A request for a grant waits (``bench_arm`` identifies its
units first), and a grant approved before an emergency stop must not take effect
after it. So ``revoke_all`` moves a global epoch, and ``revoke_session``, a
``revoke_unit`` that ends a session's grant, and each new grant move that session's
epoch. A takeover (``revoke_unit`` with ``taken_back``: the user took a unit's panel
back, Task 31) also moves that unit's takeover epoch, which never moves back: a
takeover ends every approval on the unit, so a request begun before it is refused
even if the unit was reclaimed by the time it would be granted (backlog 1; final
review F9). ``bench_arm`` reads ``epochs(session)`` as it starts and passes them to
``grant(since=...)``, which refuses (``Superseded``) if the global or the session's
epoch has moved since (a bench_safe, the session ending, or a newer bench_arm from
the same session ran while it waited), or the takeover epoch of a unit the envelope
names. The comparison is under the lock that issues the grant. That refusal ends
nothing, so an older request never replaces or ends a newer one's grant.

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

from beamfind.config import ChannelLimit
from beamfind.journal import public_id

log = logging.getLogger(__name__)

# A grant's length, in minutes: at most an hour (the user's, 2026-12-09).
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
    "timer_s none (no output timer) is never allowed under an arming grant: what a"
    " grant turns on must be off by its end; give a timer_s that ends within it, or"
    " call the tool directly, for the user's approval"
)
SUPERSEDED = "bench_safe (or a newer bench_arm) ran while arming; nothing was granted"

# What ``epochs`` gives: the global epoch, the session's, and each unit's takeover
# epoch (a unit missing from it had none then).
Epochs = tuple[int, int, dict[str, int]]


def taken_back_while_arming(units: list[str]) -> str:
    """``Superseded``'s reason when ``units`` were taken back while arming."""
    owners = " and ".join(f"{unit}'s" for unit in units)
    return (
        f"the user took {owners} panel back while arming, which ends every approval"
        " on it, even once it is reclaimed (if it is still taken back, bench_reclaim,"
        " which the user approves, comes first); nothing was granted"
    )


_FIELDS = (("volts", "V"), ("amps", "A"))


class Superseded(ValueError):
    """Grants were ended, the session granted again, or a unit the request names was
    taken back, after the request began (``grant``'s ``since``). It ends nothing.

    ``taken_back``: only a takeover of a unit it names superseded it; the global
    and the session's epochs hadn't moved since it began (backlog 1's review).
    """

    def __init__(self, reason: str = SUPERSEDED, *, taken_back: bool = False) -> None:
        super().__init__(reason)
        self.taken_back = taken_back


@dataclass(frozen=True)
class Grant:
    """What the user approved. ``session`` is the session's token, so it is left out
    of the repr; show ``public_id(session)`` instead."""

    id: str
    session: str = field(repr=False)
    label: str
    envelope: dict[str, dict[str, ChannelLimit]]
    generations: dict[str, int]
    expires_monotonic: float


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


def _copy(grant: Grant) -> Grant:
    """A copy whose envelope and generations can be changed without changing the
    grant itself."""
    return Grant(
        grant.id,
        grant.session,
        grant.label,
        {
            unit: {channel: limit.model_copy() for channel, limit in channels.items()}
            for unit, channels in grant.envelope.items()
        },
        dict(grant.generations),
        grant.expires_monotonic,
    )


def _checked_envelope(envelope: object) -> dict[str, dict[str, ChannelLimit]]:
    """A copy of the envelope. It must name at least one unit, each with at least one
    channel, each limit a ChannelLimit of finite magnitudes: ValueError otherwise, or
    TypeError for something that isn't a dict or a ChannelLimit."""
    if not isinstance(envelope, dict):
        raise TypeError(f"a grant's envelope is a dict, not {_show(envelope)}")
    if not envelope:
        raise ValueError("a grant's envelope must name at least one unit")
    copy: dict[str, dict[str, ChannelLimit]] = {}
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

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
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

    def epochs(self, session: str) -> Epochs:
        """The global and ``session``'s revocation epochs now, and every unit's
        takeover epoch, for ``grant``'s ``since``."""
        with self._lock:
            return (
                self._epoch,
                self._session_epochs.get(session, 0),
                dict(self._takeover_epochs),
            )

    def _superseded(
        self, session: str, units: list[str], since: Epochs
    ) -> Superseded | None:
        """Under the lock: the refusal of a request that began at ``since``
        (``epochs``) for a grant on ``units``, if it is superseded now, or None."""
        everyone, mine, takeovers = since
        if (everyone, mine) != (self._epoch, self._session_epochs.get(session, 0)):
            return Superseded()
        taken = sorted(
            unit
            for unit in set(units)
            if self._takeover_epochs.get(unit, 0) != takeovers.get(unit, 0)
        )
        if not taken:
            return None
        return Superseded(taken_back_while_arming(taken), taken_back=True)

    def grant(
        self,
        session: str,
        label: str,
        envelope: dict[str, dict[str, ChannelLimit]],
        minutes: float,
        generations: dict[str, int],
        since: Epochs | None = None,
        *,
        still: Callable[[], bool] = lambda: True,
    ) -> Grant:
        """Grant ``envelope`` to ``session`` for ``minutes``, replacing the session's
        earlier grant, whose ID then covers nothing.

        ``generations`` gives each unit's connection generation, recorded after the
        unit was identified. Raises ValueError unless ``minutes`` is finite and 1 to
        60, the envelope names at least one unit and each of its units at least one
        channel, each limit is a finite magnitude, and each unit has a generation of
        at least 1 that is still its newest; TypeError for an argument of the wrong
        type. (``bench_arm`` checks the envelope against the bench file first.)

        ``since``, from ``epochs(session)`` as the request began: if the global or
        the session's epoch has moved, or the takeover epoch of a unit the envelope
        names, under the lock that issues the grant, it raises ``Superseded`` (a
        ValueError) and changes nothing.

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
                session, label, envelope, minutes, generations, since, still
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
        envelope: dict[str, dict[str, ChannelLimit]],
        minutes: float,
        generations: dict[str, int],
        since: Epochs | None,
        still: Callable[[], bool],
    ) -> Grant:
        if not isinstance(label, str):
            raise TypeError(f"a grant's label is text, not {_show(label)}")
        if not _is_number(minutes) or not MIN_MINUTES <= minutes <= MAX_MINUTES:
            raise ValueError(
                f"a grant lasts {MIN_MINUTES:g} to {MAX_MINUTES:g} minutes, not"
                f" {_show(minutes)}"
            )
        checked = _checked_envelope(envelope)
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
                self._clock() + minutes * 60,
            )
            if not still():
                raise ValueError(
                    "the unit's limits changed while the grant was checked: arm again"
                )
            self._grants[grant_id] = grant
            self._by_session[session] = grant_id
            self._session_changed(session)  # an older request in flight is stale
            return _copy(grant)

    def covers(
        self,
        grant_id: str,
        session: str,
        unit: str,
        generation: int,
        values: dict[str, ChannelLimit],
        *,
        timer_s: float | str | None = None,
    ) -> str | None:
        """None if the grant covers these final values on ``unit``'s connection
        ``generation``, and the call's output timer, ``timer_s``, ends within the
        grant: at most the seconds it has left now (ruling R76, D2(a)), so what a
        grant lets turn on is off by the time it ends. Otherwise the reason it
        doesn't. A generation other than the one recorded ends the whole grant. A
        ``timer_s`` of None (a call that arms no timer, such as a cap write) isn't
        checked here; NO_TIMER (a call that turns its timer off) is refused."""
        with self._lock:
            grant = self._grants.get(grant_id) if isinstance(grant_id, str) else None
            if grant is None:
                return NO_SUCH_GRANT
            now = self._clock()
            if now >= grant.expires_monotonic:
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
                    return f"{channel} isn't in the grant"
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
            if timer_s == NO_TIMER:
                return NO_TIMER_UNDER_GRANT
            if timer_s is not None:
                left = grant.expires_monotonic - now
                if not (_is_magnitude(timer_s) and timer_s <= left):
                    return (
                        f"its timer_s, {_show(timer_s)} s, would outlive the grant,"
                        f" which has {left:.0f} s left: an armed call's timer_s is at"
                        f" most {math.floor(left)} s now (or call the tool directly,"
                        " for the user's approval)"
                    )
            return None

    def active(self, session: str) -> Grant | None:
        """The session's grant, unless it has ended."""
        with self._lock:
            grant = self._grants.get(self._by_session.get(session, ""))
            if grant is None or self._clock() >= grant.expires_monotonic:
                return None
            return _copy(grant)

    def revoke_all(self, reason: str) -> None:
        """End every grant, and refuse every request already begun (bench_safe)."""
        with self._lock:
            count = len(self._grants)
            self._grants.clear()
            self._by_session.clear()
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
    ) -> None:
        """End every grant covering ``unit``: it has a new connection generation, or
        the user took its front panel back (Task 31); ``reason`` says which in the
        log. Each session whose grant ended refuses its requests already begun.

        Given that ``generation``, a later grant recorded on an older one is refused,
        so a reconnection between identifying the unit and granting can't leave a
        grant on the old connection. With ``taken_back`` (``App.on_taken_back``),
        the unit's takeover epoch moves too, in the same hold of the lock, so every
        request already begun whose envelope names it is refused, whichever session
        made it, even if the unit is reclaimed before its grant would be made.
        """
        with self._lock:
            if generation is not None:
                self._generations[unit] = max(
                    self._generations.get(unit, 0), generation
                )
            if taken_back:
                self._takeover_epochs[unit] = self._takeover_epochs.get(unit, 0) + 1
            ended = [g for g in self._grants.values() if unit in g.envelope]
            for grant in ended:
                self._remove(grant)
                self._session_changed(grant.session)
        for grant in ended:
            log.info("arming: grant %s revoked: %s (%s)", grant.id, unit, reason)

    def revoke_exceeding(
        self, unit: str, ceilings: Mapping[str, ChannelLimit], *, reason: str
    ) -> list[str]:
        """End whole grants whose envelope exceeds a changed ceiling on this unit."""
        with self._lock:
            ended = [
                grant
                for grant in self._grants.values()
                if any(
                    name in ceilings
                    and (
                        bound.volts > ceilings[name].volts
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

    def revoke_session(self, session: str) -> None:
        """End the session's grant, and refuse its requests already begun: its
        session ended, or (from bench_arm) it asked for a new one."""
        with self._lock:
            grant = self._remove_session_grant(session)
            self._session_changed(session)
        if grant is not None:
            log.info("arming: grant %s revoked: its session ended", grant.id)

    def snapshot(self) -> list[dict]:
        """Each grant in force: its ID, its session's public ID, label, envelope and
        seconds left. No token."""
        with self._lock:
            now = self._clock()
            live = [g for g in self._grants.values() if now < g.expires_monotonic]
            return [
                {
                    "id": grant.id,
                    "session_id": public_id(grant.session),
                    "label": grant.label,
                    "envelope": {
                        unit: {
                            channel: {"volts": limit.volts, "amps": limit.amps}
                            for channel, limit in channels.items()
                        }
                        for unit, channels in grant.envelope.items()
                    },
                    "seconds_left": grant.expires_monotonic - now,
                }
                for grant in sorted(live, key=lambda g: (g.expires_monotonic, g.id))
            ]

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
