"""Leases (Design 10): which session may write to which unit.

- **A claim** is a call in progress. The worker takes it when a writing sequence leaves
  the queue (its ``admit``) and ends it when the sequence ends (its ``finished``).
  Claims are kept in memory only.
- **A lease** holds a unit for one session between its calls: the automatic lease,
  for ``auto_minutes`` after the session's last write to the unit, or a reservation
  (``bench_reserve``) of 1 to 240 minutes. While another session holds a lease or a
  claim on a unit, ``check_write`` refuses with ``LeaseHeld``.
- **A lease ends** at its expiry, on release, at once when its session's bridge says
  goodbye, or ``grace_s`` after the session's last connection closes, unless the
  session connects again first.
- **Leases persist** in ``leases.json``, written whole to a temporary file, synced, and
  renamed over the old one after each change, so a crash leaves either the old file or
  the new one. Loading it, a holder that was still connected counts as disconnected
  from that moment, so its grace starts then. A holder already disconnected keeps the
  grace it had, so a restart never extends a grace or revives a lease that had ended.
- **Session tokens are never kept or shown.** Sessions are known here by their
  token's SHA-256, and shown by ``public_id``.
- **A session is forgotten** once it has no open connection, lease or claim, and no
  grace still running, so the many short-lived sessions (each connection without a
  hello gets a fresh token) don't accumulate. A session this manager doesn't know
  (never connected, or forgotten) gains no lease: every live caller has an open
  connection, so its session is known.
- **Loading is defensive.** A file that can't be read or parsed, or whose version
  isn't known, is set aside as ``leases.json.bad`` (``set_aside`` says why: a
  takeover it held may be lost, so the App takes every unit back, final review
  F14), and an entry that can't be used (a number too large for a float, say) is
  skipped. A lease ending
  later than any lease could (the wall clock stepped back) is kept, ending no later
  than one set at the load could.
- **Each lease is numbered** (``lease_epoch``), unit by unit, so Plan 2's setup
  save and arm watch can tell a new lease from one they have seen (Task 8). Every lease, a reservation or an automatic lease, gets a number no earlier
  lease on the unit had, unless it carries on the session's own live lease (a
  longer reservation, or a write inside it), which keeps that lease's number. A
  claim that starts with no live lease takes the next number at once, so a save
  made in its call has it, and the first lease after it (its write's automatic
  lease, or a reservation its session makes while it runs) takes that number
  rather than another; a lease after that one gets a new number, even while the
  same call runs (a lease that ends during a call isn't continued by the call's
  automatic lease). A claim inside a live lease keeps that lease's number.
  ``holds_lease`` tells a session's live lease from its running call's claim.
  The numbers are saved with the leases. The number of the lease each unit's
  setup was last kept for (``mark_setup_kept``, ``setup_kept``: a scope's save
  before the first change, Task 16) is saved with the setup ID to its own file
  (``SETUP_MARKS_FILE``), and the leases' file holds the marks it last saw; the
  load takes the larger of the two, so a lease that lasts a restart keeps its
  number and its mark. A saved number that can't be read, or that is behind
  the unit's mark, gives its lease a new number past every mark, so its setup is
  kept again: a second record, never a missing one. A mark that is lost (its
  file stale or unreadable) means the same.
- **Taken back** (Design 5.2, remote while held; Task 31). When the user takes a
  unit's front panel back (its local key or its power switch), ``take_back`` ends
  every lease on it, whoever holds it, and records the takeover, which persists
  across restarts (file version 2; version 1 files still load). While it stands,
  ``reserve`` refuses the unit (``TakenBack``) and no automatic lease is set on it;
  ``check_write`` and ``claim`` ignore it, so turning off still gets through (the
  driver refuses the writes). ``reclaim`` withdraws it (``bench_reclaim``, Task 32).

One lock covers every method: workers call them from their own threads. ``check_write``,
``snapshot``, ``holds_lease``, ``lease_epoch`` and ``setup_kept`` only read; the
others may write the leases' file, under the lock. ``mark_setup_kept`` makes its
mark under the lock and writes the marks' file under the marks' own lock only,
which no lease save takes, so a scope's mark that stalls on the disk holds up no
lease save and no turn-off. ``try_snapshot`` never waits for the lock, for a
reader on the event loop.
"""

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from beamfind import stores
from beamfind.journal import public_id

log = logging.getLogger(__name__)

LEASES_FILE = "leases.json"
# The setup marks' own file (``mark_setup_kept``), written apart from the leases so
# a mark's disk write never makes a lease save wait.
SETUP_MARKS_FILE = "setup-kept.json"
MARKS_VERSION = 1
# Version 2 added the takeovers (Task 31); version 1 files still load.
FILE_VERSION = 2
# The automatic lease after a write: the user's (2026-12-11), 3 minutes, since it now
# keeps the 2230 in remote mode (it was 10). Builder's numbers (Global Constraints):
# the grace after a session's last connection closes, and a reservation's length.
AUTO_MINUTES = 3.0
GRACE_S = 300.0
RESERVE_MIN_MINUTES = 1.0
RESERVE_MAX_MINUTES = 240.0
# The purpose shown for an automatic lease, and for a claim with no lease beneath it.
AUTO_PURPOSE = "automatic, after its last write"
CLAIM_PURPOSE = "a call in progress"
# The detail of a takeover whose record in the file couldn't be read.
UNREADABLE_TAKEOVER = "the record couldn't be read"
# Final review F14 (backlog 3): why every unit is taken back when the lease file is
# set aside at start-up (a takeover it held may be lost), as refusals give it; and
# the detail its takeover records.
UNUSABLE_FILE_CAUSE = "the lease file couldn't be read"
UNUSABLE_FILE = (
    f"{UNUSABLE_FILE_CAUSE}; the user approves bench_reclaim before software takes"
    " control again"
)


def taken_back_cause(unit: str, detail: object) -> str:
    """Why ``unit`` is taken back, from its takeover's recorded ``detail``, for a
    refusal: the lease file set aside (F14), else the user at its front panel."""
    if detail == UNUSABLE_FILE:
        return f"{unit} is treated as taken back, as {UNUSABLE_FILE_CAUSE}"
    return f"the user took {unit}'s front panel back"


class TakenBack(ValueError):
    """``reserve`` named units that are taken back: the user took their front
    panels back, or the lease file was set aside (F14; ``details``, each unit's
    recorded detail, says which). As a ValueError it reaches the client as Refused
    (``App.lease_call``), as ``Superseded`` does."""

    def __init__(
        self, units: list[str], details: dict[str, object] | None = None
    ) -> None:
        self.units = list(units)
        details = details or {}
        causes = "; ".join(taken_back_cause(u, details.get(u)) for u in self.units)
        it = "it" if len(self.units) == 1 else "they"
        them = "it" if len(self.units) == 1 else "them"
        super().__init__(
            f"{causes}: {it} can't be reserved, and writes to {them} are refused,"
            " until the user approves bench_reclaim"
        )


class LeaseHeld(Exception):
    """Another session holds the unit: who, why, and until when.

    ``until_epoch`` is None while the holder's call is running.
    """

    def __init__(
        self,
        unit: str,
        holder_label: str,
        holder_id: str,
        purpose: str,
        until_epoch: float | None,
    ) -> None:
        until = (
            "until its call ends"
            if until_epoch is None
            else f"until {_when(until_epoch)}"
        )
        super().__init__(
            f"{unit} is held by {holder_label} ({holder_id}) {until}; purpose: {purpose}"
        )
        self.unit = unit
        self.holder_label = holder_label
        self.holder_id = holder_id
        self.purpose = purpose
        self.until_epoch = until_epoch


def _when(epoch: float) -> str:
    """A wall time as local date and time, or as a number if it has none."""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))
    except OverflowError, OSError, ValueError, TypeError:
        pass
    try:
        return f"epoch {float(epoch)!r}"
    except OverflowError, ValueError, TypeError:
        return "a time too far off to show"


@dataclass
class _Lease:
    holder: str  # the SHA-256 of the holder's token
    holder_id: str  # its public_id
    label: str
    purpose: str
    expires: float  # wall time


@dataclass
class _Claim:
    holder: str
    holder_id: str
    label: str
    # The number the claim took, starting with no live lease, for the first lease
    # after it; None once a lease has it, or if the claim started inside one.
    epoch: int | None = None


@dataclass
class _Session:
    open: set[str] = field(default_factory=set)  # connection IDs
    # Wall time the session's last connection closed (or the leases were loaded);
    # None while it has a connection open, or before it has had one.
    disconnected_at: float | None = None
    ended: bool = False  # its bridge said goodbye


def _key(session: str) -> str:
    """The session's name here: its token's SHA-256, so no token is kept or written."""
    if not isinstance(session, str) or not session:
        raise ValueError(f"a lease needs the session's token, not {session!r}")
    return hashlib.sha256(session.encode()).hexdigest()


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"a lease's {name} is text, not {value!r}")
    return value


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class LeaseManager:
    """See the module docstring."""

    def __init__(
        self,
        path: Path,
        auto_minutes: float = AUTO_MINUTES,
        grace_s: float = GRACE_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not _is_number(auto_minutes) or not 0 < auto_minutes < math.inf:
            raise ValueError(f"auto_minutes must be positive, not {auto_minutes!r}")
        if not _is_number(grace_s) or not 0 <= grace_s < math.inf:
            raise ValueError(
                f"grace_s must be finite and not negative, not {grace_s!r}"
            )
        self._dir = Path(path)
        self._file = self._dir / LEASES_FILE
        self._partial = self._dir / f"{LEASES_FILE}.partial"
        # The setup marks' own file, written by ``mark_setup_kept`` only, one mark
        # at a time (``_mark_lock``), never under the lock.
        self._marks_file = self._dir / SETUP_MARKS_FILE
        self._mark_lock = threading.Lock()
        self._auto_s = auto_minutes * 60
        self._grace_s = grace_s
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict[str, _Lease] = {}  # unit -> lease
        self._claims: dict[str, _Claim] = {}  # unit -> claim
        self._sessions: dict[str, _Session] = {}  # key -> session
        self._taken_back: dict[str, dict] = {}
        self._epochs: dict[str, int] = {}  # unit -> its latest lease's number
        # unit -> the number of the lease its setup was last kept for
        self._setup_kept: dict[str, int] = {}
        # Why the file was set aside as it loaded (it couldn't be read or used), or
        # None: the App then takes every unit back (final review F14).
        self.set_aside: str | None = None
        self._setup_ids: dict[str, str] = {}  # IDs for the corresponding marks only
        # Still private to the constructor. No need to hold the lease lock
        # while reading the marks file.
        self._load_marks()
        with self._lock:
            self._load()
            # No lease number is behind a mark, whatever the leases' file held
            # (none, or one set aside): a later lease never takes a marked number.
            for unit, kept in self._setup_kept.items():
                self._epochs[unit] = max(self._epochs.get(unit, 0), kept)

    # Writes

    def check_write(self, unit: str, session: str) -> None:
        """Raise ``LeaseHeld`` if another session holds a lease or a claim on ``unit``."""
        key = _key(session)
        with self._lock:
            self._check(unit, key, self._clock())

    def claim(self, unit: str, session: str, label: str) -> None:
        """``check_write``, then hold ``unit`` for this session's call until ``unclaim``."""
        key = _key(session)
        _text(label, "label")
        with self._lock:
            now = self._clock()
            self._check(unit, key, now)
            epoch = None
            if self._live_lease(unit, now) is None:
                epoch = self._new_epoch(unit)
            self._claims[unit] = _Claim(key, public_id(session), label, epoch)

    def unclaim(self, unit: str, session: str, label: str, wrote: bool) -> None:
        """End the call's claim; if it wrote, set the automatic lease. The claim ends
        first, whatever else fails."""
        key = _key(session)
        with self._lock:
            now = self._clock()
            claim = self._claims.get(unit)
            epoch = None  # the claim's own number, for the lease its write leaves
            if claim is not None and claim.holder == key:
                epoch = claim.epoch
                del self._claims[unit]
            elif claim is not None:
                log.warning(
                    "%s: a call of %s ended while %s holds the claim; it is kept",
                    unit,
                    public_id(session),
                    claim.holder_id,
                )
            try:
                if wrote:
                    self._touch(unit, key, session, _text(label, "label"), epoch)
            finally:
                self._tidy(now)

    def touch(self, unit: str, session: str, label: str) -> None:
        """The automatic lease: until now plus ``auto_minutes``, never shortening a
        later expiry the session already has.

        Ignored once the session said goodbye, and for a session this manager doesn't
        know: one that never connected, or one forgotten after its goodbye or its
        grace. Neither has an open connection, and every live caller has one.
        """
        key = _key(session)
        _text(label, "label")
        with self._lock:
            self._touch(unit, key, session, label)
            self._tidy(self._clock())

    def reserve(
        self, units: list[str], session: str, label: str, minutes: float, purpose: str
    ) -> None:
        """Hold every unit in ``units`` for ``minutes``, or none of them.

        Raises ``ValueError`` for bad arguments, ``LeaseHeld`` if another session holds
        any of the units, and ``OSError`` if the reservation can't be saved, in which
        case nothing is reserved.
        """
        units = _unit_list(units)
        _text(label, "label")
        _text(purpose, "purpose")
        if len(units) == 0:
            raise ValueError("a reservation needs at least one instrument")
        if len(set(units)) != len(units):
            raise ValueError(f"a reservation names each instrument once, not {units!r}")
        if not _is_number(minutes) or not (
            RESERVE_MIN_MINUTES <= minutes <= RESERVE_MAX_MINUTES
        ):
            raise ValueError(
                f"a reservation lasts {RESERVE_MIN_MINUTES:g} to"
                f" {RESERVE_MAX_MINUTES:g} minutes, not {minutes!r}"
            )
        key = _key(session)
        with self._lock:
            now = self._clock()
            taken = [unit for unit in units if unit in self._taken_back]
            if taken:
                raise TakenBack(
                    taken, {u: self._taken_back[u].get("detail") for u in taken}
                )
            self._prune(now)
            state = self._sessions.get(key)
            if state is None:
                raise ValueError(
                    "this session has no open connection: it never connected, or its"
                    " bridge said goodbye or disconnected"
                )
            if state.ended:
                raise ValueError("this session's bridge has said goodbye")
            for unit in units:
                self._check(unit, key, now)
            before = dict(self._leases)
            epochs = dict(self._epochs)
            claimed = {unit: claim.epoch for unit, claim in self._claims.items()}
            beginning = [u for u in units if self._live_lease(u, now) is None]
            for unit in units:
                self._leases[unit] = _Lease(
                    key, public_id(session), label, purpose, now + minutes * 60
                )
            # Numbered before the save, so the file holds each new lease's own
            # number: one saved with the number before it would be taken, after
            # a sudden stop, for the lease before, whose setup was kept.
            for unit in beginning:
                self._number_lease(unit, key, None)
            try:
                self._save(now)
            except BaseException:
                self._leases, self._epochs = before, epochs
                for unit, epoch in claimed.items():
                    self._claims[unit].epoch = epoch
                raise
            self._tidy(now)

    def release(self, units: list[str], session: str) -> None:
        """End this session's leases on ``units``; others' leases are left alone."""
        units = _unit_list(units)
        key = _key(session)
        with self._lock:
            now = self._clock()
            released = False
            for unit in units:
                lease = self._leases.get(unit)
                if lease is not None and lease.holder == key:
                    del self._leases[unit]
                    released = True
            if released:
                self._persist(now)
            self._tidy(now)

    # Connections

    def connection_opened(self, session: str, connection_id: str) -> None:
        key = _key(session)
        with self._lock:
            now = self._clock()
            # A lease whose grace has run out ends now, before the session is
            # connected again, so a late reconnection never revives it.
            self._prune(now)
            state = self._sessions.setdefault(key, _Session())
            state.open.add(connection_id)
            state.ended = False
            was_disconnected = state.disconnected_at is not None
            state.disconnected_at = None
            if was_disconnected and self._holds(key):
                self._persist(now)
            self._tidy(now)

    def connection_closed(self, session: str, connection_id: str) -> None:
        """Start the grace when the session's last open connection closes. A close for
        a connection that isn't open (a stale one, after the session connected again)
        is ignored."""
        key = _key(session)
        with self._lock:
            now = self._clock()
            state = self._sessions.get(key)
            if state is not None and connection_id in state.open:
                state.open.discard(connection_id)
                if not state.open and not state.ended:
                    state.disconnected_at = now
                    if self._holds(key):
                        self._persist(now)
            self._tidy(now)

    def has_open_connection(self, session: str) -> bool:
        """Whether the session has a connection open now."""
        key = _key(session)
        with self._lock:
            state = self._sessions.get(key)
            return state is not None and bool(state.open)

    def session_ended(self, session: str) -> None:
        """The bridge's goodbye: its leases end at once. A call still running keeps
        its claim until it ends, and sets no lease."""
        key = _key(session)
        with self._lock:
            now = self._clock()
            state = self._sessions.setdefault(key, _Session())
            state.ended = True
            state.open.clear()
            state.disconnected_at = now
            ended = [
                unit for unit, lease in self._leases.items() if lease.holder == key
            ]
            for unit in ended:
                del self._leases[unit]
            if ended:
                self._persist(now)
            self._tidy(now)

    # Status

    def holds_lease(self, unit: str, session: str) -> bool:
        """Whether ``session`` holds a live lease on ``unit`` (an automatic lease or
        a reservation, within its grace): never a running call's claim alone.
        ``session`` is the raw token, as ``claim`` takes it (``Authority.session``
        carries it), hashed as ``claim`` hashes it."""
        key = _key(session)
        with self._lock:
            lease = self._live_lease(unit, self._clock())
            return lease is not None and lease.holder == key

    def lease_epoch(self, unit: str) -> int:
        """``unit``'s latest lease number (the module docstring), a running claim's
        included: 0 before the first since this manager started."""
        with self._lock:
            return self._epochs.get(unit, 0)

    def setup_kept(self, unit: str) -> int:
        """The number of the lease ``unit``'s setup was last kept for
        (``mark_setup_kept``), or 0 for none."""
        with self._lock:
            return self._setup_kept.get(unit, 0)

    def live_setup_id(self, unit: str) -> str | None:
        """The automatic save of the live lease, never a claim or an old mark."""
        with self._lock:
            if self._live_lease(unit, self._clock()) is None:
                return None
            if self._epochs.get(unit) != self._setup_kept.get(unit):
                return None
            return self._setup_ids.get(unit)

    def mark_setup_kept(
        self, unit: str, epoch: int, setup_id: str | None = None
    ) -> None:
        """Record that ``unit``'s setup was kept for lease ``epoch``, and save the
        marks to their own file (``SETUP_MARKS_FILE``). The mark is made under the
        lock, in memory; the file is written under the marks' own lock only, which
        no lease save takes, so a disk that stalls this write, on the scope's
        worker, holds up no lease save or check, a turn-off's included. Each
        write holds every mark made before it. One that fails is logged: after a
        restart the setup is then kept again, a second record (the leases' file
        also holds the marks it last saw, and the load takes the larger)."""
        if type(epoch) is not int or epoch < 0:
            raise ValueError(f"a lease number is a whole number, not {epoch!r}")
        with self._lock:
            self._setup_kept[unit] = epoch
            if setup_id is None:
                self._setup_ids.pop(unit, None)
            else:
                self._setup_ids[unit] = setup_id
        with self._mark_lock:
            with self._lock:
                marks = dict(sorted(self._setup_kept.items()))
                ids = dict(sorted(self._setup_ids.items()))
            try:
                stores.write_json_atomic(
                    self._marks_file,
                    {"version": MARKS_VERSION, "setup_kept": marks, "setup_ids": ids},
                )
            except Exception as e:  # noqa: BLE001 - logged, as _persist does
                log.error("couldn't save %s: %s", self._marks_file, e)

    def try_hold(self, unit: str, timeout: float = 0.0) -> tuple[bool, bool] | None:
        """``(taken back, held)``, as ``taken_back`` and ``is_held`` give them, or
        None if another thread holds the lock (saving the leases, say) for longer
        than ``timeout`` seconds: for the worker's own lookups and bench_safe, which
        never wait on it for longer (rulings R73, R74)."""
        if timeout > 0:
            taken = self._lock.acquire(timeout=timeout)
        else:
            taken = self._lock.acquire(blocking=False)
        if not taken:
            return None
        try:
            now = self._clock()
            held = unit in self._claims or self._live_lease(unit, now) is not None
            return unit in self._taken_back, held
        finally:
            self._lock.release()

    def is_held(self, unit: str) -> bool:
        """Whether any session holds the unit: a live lease (its grace included) or
        a running claim."""
        with self._lock:
            now = self._clock()
            return unit in self._claims or self._live_lease(unit, now) is not None

    # Taken back (the module docstring)

    def take_back(self, unit: str, detail: str) -> list[dict]:
        """The user took ``unit``'s front panel back: end every lease on it, whoever
        holds it, and record the takeover. A running claim is kept: its call ends on
        its own and leaves no automatic lease. A unit already taken back keeps its
        first ``since_epoch``. A failed save is logged, and the record holds in
        memory. Returns each lease that ended, as ``{"holder_id", "label",
        "purpose"}`` (never a token)."""
        with self._lock:
            now = self._clock()
            lease = self._live_lease(unit, now)
            self._leases.pop(unit, None)
            first = self._taken_back.get(unit, {}).get("since_epoch", now)
            self._taken_back[unit] = {"since_epoch": first, "detail": detail}
            self._persist(now)
            self._tidy(now)
        if lease is None:
            return []
        return [
            {
                "holder_id": lease.holder_id,
                "label": lease.label,
                "purpose": lease.purpose,
            }
        ]

    def taken_back(self, unit: str) -> dict | None:
        """The unit's takeover, ``{"since_epoch": float, "detail": str}``, or None."""
        with self._lock:
            record = self._taken_back.get(unit)
            return None if record is None else dict(record)

    def taken_back_snapshot(self) -> dict[str, dict]:
        """Every unit's takeover, as ``taken_back`` gives it."""
        with self._lock:
            return {unit: dict(record) for unit, record in self._taken_back.items()}

    def reclaim(self, units: list[str]) -> list[str]:
        """Withdraw the takeovers on ``units``; returns the units it cleared, in the
        order given. If the save raises (``OSError``), nothing changes."""
        units = _unit_list(units)
        with self._lock:
            before = dict(self._taken_back)
            cleared = []
            for unit in units:
                if self._taken_back.pop(unit, None) is not None:
                    cleared.append(unit)
            if cleared:
                try:
                    self._save(self._clock())
                except BaseException:
                    self._taken_back = before
                    raise
            return cleared

    def snapshot(self) -> list[dict]:
        """Each held unit: its holder's public ID, label, purpose, when the hold ends
        (None while only a call holds it), and whether a call is running. No token."""
        with self._lock:
            return self._snapshot()

    def try_snapshot(self) -> list[dict] | None:
        """``snapshot``, or None at once if another thread holds the lock (saving
        the leases, say): for a caller on the event loop that must not wait, such as
        the daemon's idle check (Task 22)."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._snapshot()
        finally:
            self._lock.release()

    # Under the lock

    def _snapshot(self) -> list[dict]:
        now = self._clock()
        entries = []
        for unit in sorted(self._leases.keys() | self._claims.keys()):
            lease = self._live_lease(unit, now)
            claim = self._claims.get(unit)
            if claim is not None:
                own = (
                    lease
                    if lease is not None and lease.holder == claim.holder
                    else None
                )
                entries.append(
                    {
                        "unit": unit,
                        "holder_id": claim.holder_id,
                        "label": claim.label,
                        "purpose": CLAIM_PURPOSE if own is None else own.purpose,
                        "until_epoch": None if own is None else self._end(own),
                        "running": True,
                    }
                )
            elif lease is not None:
                entries.append(
                    {
                        "unit": unit,
                        "holder_id": lease.holder_id,
                        "label": lease.label,
                        "purpose": lease.purpose,
                        "until_epoch": self._end(lease),
                        "running": False,
                    }
                )
        return entries

    def _check(self, unit: str, key: str, now: float) -> None:
        lease = self._live_lease(unit, now)
        claim = self._claims.get(unit)
        if claim is not None and claim.holder != key:
            purpose = CLAIM_PURPOSE
            if lease is not None and lease.holder == claim.holder:
                purpose = lease.purpose
            raise LeaseHeld(unit, claim.label, claim.holder_id, purpose, None)
        if lease is not None and lease.holder != key:
            raise LeaseHeld(
                unit, lease.label, lease.holder_id, lease.purpose, self._end(lease)
            )

    def _touch(
        self, unit: str, key: str, session: str, label: str, epoch: int | None = None
    ) -> None:
        """``touch``, under the lock; ``epoch`` is the number of the claim whose
        write this is, if it took one (``unclaim``)."""
        if unit in self._taken_back:
            return  # no lease on a unit the user took back
        state = self._sessions.get(key)
        if state is None or state.ended:
            return  # no open connection: see touch
        now = self._clock()
        lease = self._live_lease(unit, now)
        claim = self._claims.get(unit)
        if (lease is not None and lease.holder != key) or (
            claim is not None and claim.holder != key
        ):
            holder = claim.holder_id if claim is not None else lease.holder_id
            log.warning(
                "%s: %s wrote to it while %s holds it; no lease set",
                unit,
                public_id(session),
                holder,
            )
            return
        until = now + self._auto_s
        if lease is not None and lease.expires >= until:
            return
        self._leases[unit] = _Lease(key, public_id(session), label, AUTO_PURPOSE, until)
        if lease is None:  # a new lease, not the session's own live one carried on
            self._number_lease(unit, key, epoch)
        self._persist(now)

    def _new_epoch(self, unit: str) -> int:
        """The unit's next lease number, taken now."""
        self._epochs[unit] = self._epochs.get(unit, 0) + 1
        return self._epochs[unit]

    def _number_lease(self, unit: str, key: str, epoch: int | None) -> None:
        """A lease has begun on a unit with no live lease (the module docstring): it
        takes the number its session's running claim took, if no lease has had that
        number yet (``epoch``, the claim's own, from its write; or the claim's, still
        running, for a reservation), and otherwise a new one."""
        claim = self._claims.get(unit)
        if epoch is None and claim is not None and claim.holder == key:
            epoch, claim.epoch = claim.epoch, None
        if epoch is None or epoch != self._epochs.get(unit):
            self._new_epoch(unit)

    def _end(self, lease: _Lease) -> float:
        """When the lease ends: its expiry, or its holder's grace if that's sooner."""
        state = self._sessions.get(lease.holder)
        if state is None or state.disconnected_at is None:
            return lease.expires
        return min(lease.expires, state.disconnected_at + self._grace_s)

    def _live_lease(self, unit: str, now: float) -> _Lease | None:
        lease = self._leases.get(unit)
        if lease is None or now >= self._end(lease):
            return None
        return lease

    def _holds(self, key: str) -> bool:
        return any(lease.holder == key for lease in self._leases.values())

    def _prune(self, now: float) -> None:
        """Forget leases that have ended."""
        for unit in [u for u in self._leases if self._live_lease(u, now) is None]:
            del self._leases[unit]

    def _tidy(self, now: float) -> None:
        """Forget leases that have ended, then each session with nothing left to
        remember: no open connection, lease or claim, and no grace still running.

        A goodbye starts a grace too, so a reservation arriving just after it is
        still refused; a claim keeps its session, so a call that ends after the
        goodbye sets no lease. Methods call this last, after they have used the
        session's record, so a record is never dropped between a claim ending and
        its automatic lease.
        """
        self._prune(now)
        busy = {lease.holder for lease in self._leases.values()}
        busy |= {claim.holder for claim in self._claims.values()}
        idle = [
            key
            for key, state in self._sessions.items()
            if not state.open
            and key not in busy
            and (
                state.disconnected_at is None
                or now >= state.disconnected_at + self._grace_s
            )
        ]
        for key in idle:
            del self._sessions[key]

    def _persist(self, now: float) -> None:
        """Save, logging a failure: the leases held in memory stay right, and a
        restart would at worst lose this change."""
        try:
            self._save(now)
        except Exception as e:  # noqa: BLE001 - logged; callers mustn't fail on it
            log.error("couldn't save %s: %s", self._file, e)

    def _save(self, now: float) -> None:
        """Write the leases whole, under the lock: to a temporary file, synced, then
        renamed over the old one, and the directory synced so the rename lasts.

        It raises only before the rename, so a caller that undoes its change on an
        error never leaves the file holding what memory doesn't.
        """
        self._prune(now)
        holders = {lease.holder for lease in self._leases.values()}
        data = {
            "version": FILE_VERSION,
            "taken_back": dict(sorted(self._taken_back.items())),
            "leases": {
                unit: {
                    "holder": lease.holder,
                    "holder_id": lease.holder_id,
                    "label": lease.label,
                    "purpose": lease.purpose,
                    "expires_epoch": lease.expires,
                }
                for unit, lease in sorted(self._leases.items())
            },
            "disconnected": {
                key: self._sessions[key].disconnected_at
                for key in sorted(holders)
                if key in self._sessions
                and self._sessions[key].disconnected_at is not None
            },
            "epochs": dict(sorted(self._epochs.items())),
            "setup_kept": dict(sorted(self._setup_kept.items())),
        }
        text = json.dumps(data, allow_nan=False, indent=1) + "\n"
        fd = os.open(self._partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self._partial, self._file)
        try:
            directory = os.open(self._dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as e:
            log.error("couldn't sync %s after saving the leases: %s", self._dir, e)

    def _set_aside(self, problem: str) -> None:
        """Keep a lease file that can't be read or used as ``leases.json.bad``, and
        start with no leases, so bench_safe still works; ``set_aside`` says why
        (final review F14: the App then takes every unit back). Moved aside, it
        isn't overwritten by the next save."""
        bad = self._file.with_name(f"{LEASES_FILE}.bad")
        self.set_aside = problem
        log.error(
            "%s can't be used (%s); starting with no leases, and keeping it as %s",
            self._file,
            problem,
            bad,
        )
        try:
            os.replace(self._file, bad)
        except OSError as e:
            log.error("couldn't set %s aside: %s", self._file, e)

    def _load_marks(self) -> None:
        """Read the setup marks' own file (``mark_setup_kept``). One that is
        missing, can't be read or isn't a marks file is logged and left out:
        its marks are then lost, and their setups kept again, a second record."""
        try:
            data = json.loads(self._marks_file.read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as e:
            log.warning(
                "%s can't be read (%s); its marks are left out", self._marks_file, e
            )
            return
        if not isinstance(data, dict) or data.get("version") != MARKS_VERSION:
            log.warning(
                "%s isn't a marks file; its marks are left out", self._marks_file
            )
            return
        self._setup_kept = _numbers(
            data.get("setup_kept"), self._marks_file, "setup mark"
        )
        ids = data.get("setup_ids")
        if isinstance(ids, dict):
            self._setup_ids = {
                unit: value
                for unit, value in ids.items()
                if self._setup_kept.get(unit) and isinstance(value, str) and value
            }

    def _load(self) -> None:
        """Read the leases; each holder that was still connected counts as
        disconnected from now. A file that can't be read or used is logged and set
        aside (``_set_aside``)."""
        try:
            raw = self._file.read_bytes()
        except FileNotFoundError:
            return
        except OSError as e:
            self._set_aside(f"it couldn't be read: {e}")
            return
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as e:  # not UTF-8, or not JSON
            data, problem = None, str(e)
        else:
            problem = _file_problem(data)
        if problem is not None:
            self._set_aside(problem)
            return

        leases, disconnected = data["leases"], data.get("disconnected", {})
        now = self._clock()
        # The lease numbers and the setup marks (none in older files): what can't
        # be read is left out, so its lease gets a new number below.
        # A mark in either file counts: the larger of the two, unit by unit.
        epochs = _numbers(data.get("epochs"), self._file, "lease number")
        marks = _numbers(data.get("setup_kept"), self._file, "setup mark")
        for unit, kept in marks.items():
            if kept > self._setup_kept.get(unit, 0):
                # Only the marks file pairs a setup ID with its lease number.
                self._setup_ids.pop(unit, None)
                self._setup_kept[unit] = kept
        for unit in epochs.keys() | self._setup_kept.keys():
            self._epochs[unit] = max(epochs.get(unit, 0), self._setup_kept.get(unit, 0))
        # Version 1 had no takeovers. An entry that can't be read keeps its unit
        # taken back, from now.
        for unit, entry in data.get("taken_back", {}).items():
            record = _parse_takeover(entry)
            if record is None:
                log.warning(
                    "%s: the takeover of %s couldn't be read; it stands from now",
                    self._file,
                    unit,
                )
                record = {"since_epoch": now, "detail": UNREADABLE_TAKEOVER}
            self._taken_back[unit] = record
        # No lease is ever set to end later than this after it is set.
        furthest = now + max(RESERVE_MAX_MINUTES * 60, self._auto_s)
        for unit, entry in leases.items():
            if unit in self._taken_back:
                continue
            try:
                lease = _parse_lease(entry)
            except Exception as e:  # noqa: BLE001 - any bad entry is skipped
                log.warning("%s: skipping the lease on %s: %s", self._file, unit, e)
                continue
            if lease.expires > furthest:
                # Most likely the wall clock stepped back: keep the lease, ending no
                # later than a lease set now could.
                log.warning(
                    "%s: the lease on %s ends later than any lease can; it now ends"
                    " %.0f s from now",
                    self._file,
                    unit,
                    furthest - now,
                )
                lease.expires = furthest
            self._leases[unit] = lease
            if epochs.get(unit, 0) < max(1, self._setup_kept.get(unit, 0)):
                # Its number wasn't saved, or can't be its own: a new one, past
                # every mark, so its setup is kept again.
                self._new_epoch(unit)
            if lease.holder not in self._sessions:
                since = _finite(disconnected.get(lease.holder, now))
                if since is None:
                    log.warning(
                        "%s: %s's disconnection time isn't a finite number; it counts"
                        " as disconnected from now",
                        self._file,
                        lease.holder_id,
                    )
                    since = now
                self._sessions[lease.holder] = _Session(disconnected_at=min(since, now))
        # Records the load as each connected holder's disconnection, and drops the
        # leases that ended while the service was down.
        self._persist(now)
        self._tidy(now)


def _file_problem(data: object) -> str | None:
    """Why a parsed lease file can't be used, or None if it can."""
    version = data.get("version") if isinstance(data, dict) else None
    if type(version) is not int or version not in (1, FILE_VERSION):
        return f"not a version 1 or {FILE_VERSION} lease file"
    if not isinstance(data.get("leases"), dict):
        return "its leases aren't an object"
    if not isinstance(data.get("disconnected", {}), dict):
        return "its disconnected sessions aren't an object"
    # Version 1 had none; one that has a takeovers entry anyway is read like 2's.
    if not isinstance(data.get("taken_back", {}), dict):
        return "its takeovers aren't an object"
    return None


def _numbers(value: object, file: Path, what: str) -> dict[str, int]:
    """Each unit's whole number from the file's object, leaving out (with a log
    line) what isn't one: a missing object is none."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        log.warning("%s: its %ss aren't an object; none is used", file, what)
        return {}
    numbers = {}
    for unit, number in value.items():
        if type(number) is int and 0 < number < 2**53:
            numbers[unit] = number
        else:
            log.warning(
                "%s: %s's %s %r isn't one; it's left out", file, unit, what, number
            )
    return numbers


def _finite(value: object) -> float | None:
    """The value as a finite float, or None: not a number, not finite, or an int too
    large for a float."""
    if not _is_number(value):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_takeover(entry: object) -> dict | None:
    """A takeover from the file, or None if it can't be read."""
    if isinstance(entry, dict):
        since = _finite(entry.get("since_epoch"))
        detail = entry.get("detail")
        if since is not None and isinstance(detail, str) and _writable(detail):
            return {"since_epoch": since, "detail": detail}
    return None


def _parse_lease(entry: object) -> _Lease:
    """A lease from the file; raises saying what's wrong with it."""
    if not isinstance(entry, dict):
        raise TypeError("it isn't an object")
    texts = [entry.get(name) for name in ("holder", "holder_id", "label", "purpose")]
    if not all(isinstance(text, str) for text in texts):
        raise TypeError("its holder, holder_id, label and purpose must be text")
    if not all(_writable(text) for text in texts):
        # A lone surrogate, which json.loads accepts: shown to other sessions, it
        # would break every reply that carries it (Task 21 review round 1).
        raise ValueError("its text can't be written as UTF-8")
    expires = _finite(entry.get("expires_epoch"))
    if expires is None:
        raise ValueError("its expires_epoch isn't a finite number")
    holder, holder_id, label, purpose = texts
    return _Lease(holder, holder_id, label, purpose, expires)


def _writable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _unit_list(units: object) -> list[str]:
    if not isinstance(units, (list, tuple)) or not all(
        isinstance(u, str) for u in units
    ):
        raise ValueError(
            f"instruments must be a list of instrument names, not {units!r}"
        )
    return list(units)
