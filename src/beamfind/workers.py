"""Instrument workers (Design 5.2): one thread and one priority queue per instrument.

A tool call becomes a sequence: a function the worker runs on its own thread with a
SequenceContext, as a whole, never interleaved with another sequence on the unit.

- **The commit gate.** An energizing or destructive action passes ``ctx.commit``, the
  point of no return, under the item's lock. Before it, a caller that goes away stops
  the sequence; the gate also refuses after any stop, while draining, when the
  unit isn't healthy or its transport needs recovery, and when ``authorize`` refuses.
  Then the intent is journaled, outside the lock, and every check runs again under
  it once the intent is written (final review F4): a refusal there journals the
  intent as failed, with nothing sent, and its audit event names the operation.
  Only then may the sequence send the write. After it, the worker owns the item to
  its end and journals the outcome, whatever happens to the caller.
- **Stops.** Below, a bench_safe item is any on the route ``"safe"``: bench_safe's own,
  an instrument's own stop (``Driver.own_stop``) or the service timer's.
- **A stop makes earlier calls stale.** bench_safe moves every instrument's count of
  stops (``safe_epoch``), and an instrument's own stop moves that one's, in the same
  step as it is queued. On an instrument with outputs, a call that writes and was made
  before a stop goes no further (``InstrumentWorker._overtaken``): it is refused
  before its preparation, at its commit, and right before each write but clean-up, a
  framing and a write that only takes energy away (``ctx.taking_energy_away``). Never
  a stop, a read or a limits lower. The service timer's stop moves no count, so calls
  that wait behind it still run. Only the running call gives way to it, at its next
  write.
- **An approved call begins soon or not at all.** Somebody who said Yes and saw
  nothing happen may be at the wiring by now. So a call approved in Claude Code's
  prompt or by an arming grant is refused, with nothing of it sent, if it hasn't begun
  ``APPROVED_WAIT_S`` after the server received it. The worker looks as the call
  leaves the queue and again once the unit is prepared, not at the commit gate: a
  sequence under way isn't stopped for being slow.
- **The raise branch** (``ctx.commit_limits``, Setup Assistant stage 1). A raise
  of a unit's limits drops protection, so it is ENERGIZE and commits through the
  same checks, with ``authorize_limits`` (Claude Code's prompt only, the policy in
  force, a raise within the ratings) in place of ``authorize``. Between the intent
  and the second check, the tool's ``recheck`` re-reads what the raise depends on,
  outside the item's lock; a reason it returns refuses, journaled as failed.
- **Admission.** A ``writes=True`` item calls ``admit`` (claim the lease) as it leaves
  the queue, and ``finished`` (release it) when it ends, before the next item leaves.
  Both get the item's own label, and ``finished`` when its stimulus went out, on
  the worker's ``wall`` clock (the App's): the moment just before its last counted
  write was sent, whether or not it committed; None if it wrote nothing.
- **Journal failures never skip clean-up.** An audit or event record that can't be
  written becomes a note on the result and a line in the service log; the sequence
  goes on, so it still returns the instrument to local. Only the intent is a gate: if
  it can't be journaled, the write isn't sent.
- **Clean-up** (``ctx.cleanup()``, and the worker's error collection) gets a window of
  its own once the deadline has passed, so an overrun still returns the instrument to
  local; after ambiguous I/O it is skipped (Global Constraints; ruling R27).
- **Opening and identity** (Design 5.2). An item that finds the transport closed opens
  a new one (``open_transport()``, then ``.open()``; a closed one is never reused).
  Each open is a new connection generation, announced to ``on_generation``. Then
  ``driver.identify`` runs. Only ``*IDN?`` goes out on a connection until an
  ``*IDN?`` reply on it is accepted (``driver.check_identity``): that reply is the
  connection's one identity record, ``UnitState.identity``, which every later
  ``*IDN?`` reply replaces. In the worker's own identify the gate opens only once
  identify's return has been checked against that record; elsewhere (a recheck, or
  a driver's emergency_off identifying in its own sequence) the accepted reply
  opens it. An ``*IDN?`` read that fails once sent (refused, unusable, oversized,
  no reply) drops the record and leaves the connection unidentified, so nothing
  more is written on it until a fresh reply is accepted; a refused reply is the
  query's error. One whose deadline passed before it was sent changes nothing. A
  new connection starts with no record.
  ``driver.on_connect`` runs once per generation, before the
  first item that isn't a bench_safe item. A bench_safe item on a quarantined or
  wedged unit runs neither: its driver's ``emergency_off`` clears the device and
  identifies it before writing (ledger ruling R1), so turning off comes first. A
  bench_safe item that meets ambiguous I/O on its healthy route escalates once,
  within its own deadline, to that emergency route (ruling R76, D3, amending R1):
  the ordinary recovery is skipped and the unit quarantined, and a verified off
  ends the quarantine. A unit lost during that second attempt is absent.
- **The untested notice and the connection's notes.** Whenever an identity is
  accepted and the write gate opens, wherever that happens, the driver's untested
  notice for it (``untested``: a model and firmware it wasn't checked with on a
  bench) stands among the unit's notices, in place of any other, and goes when the
  record does. The generation's first accepted identity also queues that notice and
  the driver's ``connection_notes`` in ``UnitState.connection_notes``. They go
  first in the first result delivered to a caller who will read them (a result
  with notes, or an error reported with its notes), or to bench_status or
  bench_arm (``take_connection_notes``), once; a cancelled call, the worker's own
  items and anything else leave them pending, and they're dropped with their
  connection.
- **Health.** Start-up is INITIALIZING; a unit that's identified is OK; one that's
  gone, or can't be opened or identified, is ABSENT, and the next call opens it again.
  After ambiguous I/O the sequence stops, and the only further I/O is
  ``driver.recover``, whose answer is the health: OK, QUARANTINED (every call is
  refused but a stop, until one verifies every output off or a later recover says
  OK) or WEDGED (each call gets one reopen attempt). Each change to
  ABSENT, QUARANTINED or WEDGED is announced to ``on_unreachable``.
- **A unit without outputs** (its driver's ``quarantine_exit`` is
  ``"reenumeration"``) leaves a quarantine another way, since bench_safe never
  visits it: a quarantine incident, which resets its USB link and probes it once
  (``HangRecovery`` in ``beamfind.scope.incident``). For such a unit a wedge is a
  quarantine, no call passes the quarantine, and the texts give the driver's
  ``quarantine_next_step``. One that nobody has confirmed is absent after a lost reply
  instead, and its next call opens it again (``_set_aside``).
- **Switched off.** People switch on only what they use. Where a new connection found
  nobody to take its first question (``_no_answer``), the unit is absent, with outputs
  or without, and the next call asks again. One that's known by its cable and falls
  silent between two calls, with nothing known to be on, is asked once more on a new
  connection to find that out (``_is_still_silent``).
- **Transport faults** (Design 13) are reported in the error's notes and as its
  ``fault``: the unit, device node, USB path, command in flight, what recovery tried,
  the kernel's lines about the device and its hub, and the next step.
- **Remote while held** (Design 5.2; the user's, 2026-12-11). The driver records the
  unit's remote mode (``ctx.record_remote``) and keeps it in remote only while
  ``ctx.remote_hold()`` says a session holds it. Once nobody holds it, the worker
  hands it back with its own item, which runs the driver's ``hand_back``: asked
  after every item (after ``finished``), every ``hand_back_poll_s`` while idle, and
  by ``request_hand_back`` (the App, after bench_release); and once more at a clean
  stop, whoever holds it. A fault changes no record: after ambiguous I/O, a lost
  device, recovery or a clear, ``remote`` stays as it was, so the next framing on a
  unit left in remote checks for a takeover. A takeover the driver finds
  (``ctx.report_takeover``) goes to ``on_taken_back`` and leaves a standing notice.
  Recording it also counts it (``takeovers``) and marks a re-check: the first item
  that writes once the unit isn't taken back runs ``on_connect`` again first, as on
  a new connection, since while the panel was the user's they may have changed what
  it installed (revision 3.6: a panel Combine and back turns CH1's and CH2's caps
  off). The item decides that once, in ``_prepare``, with the hold lookup its
  ``remote_hold`` then keeps, so no write gets between the reclaim and the
  re-check, and one that finds the unit taken back runs nothing for it and keeps
  the mark. ``reclaimed`` (bench_reclaim, Task 32) withdraws the notice, unless a
  takeover was recorded since bench_reclaim read the count (backlog 1; final
  review F11 and F12).
- **Nothing set up on a unit taken back** (backlog 3; final review F13). Until that
  re-check, ``ctx.taken_back`` says so, and ``on_connect`` (at start-up, after a
  replug, on any reconnection) only reads. A write that finds the unit taken back
  gets no set-up at all (no open, identify or on_connect), so it sends nothing,
  even as the first contact after a replug; a turn-off (SAFE priority) is set up
  as usual.
- **Background items** (``schedule_background``): a sequence the worker runs for
  itself about every ``interval_s`` on its clock, such as the scope's arm watch,
  only when its queue holds nothing else, so calls go first. It claims no lease and
  never reads the error queue (the item's policy, whatever it sends). It never
  opens, identifies, runs on_connect or reopens: it runs only on the connection it
  was scheduled on, open, identified, set up and OK, and otherwise its schedule is
  dropped. The schedule also ends when its sequence returns anything but True or
  meets a fault, on ``cancel_background``, on a drain, as a new connection opens,
  and on any health but OK. Each schedule the worker drops (not one its sequence
  stops or its owner cancels) is reported to its ``on_drop``, on the worker's
  thread. Ambiguous I/O in it, ``ctx.poison`` included, goes to
  ``driver.recover`` as in any item.
- **Putting back** (``Driver.put_changes_back``). What a turn-on changed of the instrument's own
  settings goes back in an item of the worker's own, once the output has read off. So a
  stop answers first and waits for none of it. The worker asks the driver behind each item
  but its own (``changes_due``), and once more at a clean stop. It doesn't ask while idle:
  what can't go back then waits for the next item, since each try takes the panel. Behind
  the start-up it asks only on a model that's confirmed, as any other gets questions alone
  there. The item runs under the hand-back's conditions, and not while the bench file is
  half changed.
- **Busy markers** (``ctx.busy``). A long operation that a query mustn't
  interrupt, such as a scope's transfer, is marked busy in the journal, synced,
  before it starts, and cleared when it ends. A marker still standing at start-up
  was left by a run that died inside one: before its first query the worker waits
  until the marker's time has passed, for at most ``BUSY_WAIT_MAX_S``.
"""

import asyncio
import hashlib
import logging
import math
import queue
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from enum import IntEnum, StrEnum, auto
from functools import partial
from itertools import chain
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from beamfind.arming import LevelRange
from beamfind.catalog.model import Catalog, Entry, Form, for_unit, is_request
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, render
from beamfind.config import ChannelLimit, UnitConfig
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.journal import Journal, JournalError
from beamfind.kernlog import JOURNALCTL_TIMEOUT_S, kernel_lines
from beamfind.leases import LeaseHeld
from beamfind.limits import ChannelPolicy
from beamfind.transports.base import (
    AmbiguousIO,
    ClearAttempt,
    DeadlineExceeded,
    DeviceGone,
    InstrumentRefused,
    NotSent,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.discovery import DiscoveryError, UsbAccess, hub_path
from beamfind.transports.usbtmc import format_block
from beamfind.words import clock_or_date

if TYPE_CHECKING:
    from beamfind.instruments.base import Driver, Identity
    from beamfind.scope.incident import HangRecovery, QuarantineIncident

log = logging.getLogger(__name__)

Route = Literal["none", "prompt", "arming", "safe"]
Hold = Literal["held", "free", "taken_back"]
RemoteMode = Literal["local", "held", "unknown"]
Status = Literal["done", "failed", "unknown"]
STATUSES: tuple[Status, ...] = ("done", "failed", "unknown")

# The catalog entry for IEEE 488.2's *IDN?, in every catalog: the worker keeps the
# identity record from its replies (``UnitState.identity``).
IDN_ENTRY = "common.idn"
IDENTITY = "*IDN?"
# How the audit log and a fault's report name a reading that nothing asked for.
LISTENED = "listened, nothing sent"
RESTARTING = "the service is restarting"
# What a stop of an instrument's own that failed says to do next.
TURN_OFF_FALLBACK = (
    "Try bench_safe to stop all switchable outputs. Check that they read off"
)
# Why a call that a stop has overtaken goes no further.
STOP_RAN = "a stop ran after this call was made"
BENCH_FILE_FROZEN = (
    "a bench-file change couldn't be completed in memory: run beamfind restart"
)
STOPPED_DURING_CALL = "the service stopped during the call"
CALLER_GONE = "the caller went away"
# The outcome of a commit refused by its second check, once its intent was written
# (final review F4). A raise's recheck sends queries, so its refusals say only that
# the raise was never applied (Sol's review of Task 8).
NOTHING_SENT = "nothing was sent"
NOT_APPLIED = "the raise was never applied"
AFTER_INTENT = f"refused after the intent was written; {NOTHING_SENT}"
RAISE_NOT_APPLIED = f"refused after the intent was written; {NOT_APPLIED}"
# Where an armed call's intent keeps its grant's lines for the unit's signed range.
GRANT_RANGE = "grant_range"
# What a raise's intent records as its kind (``commit_limits``), and the detail keys
# the gate fills in itself.
LIMITS_RAISE = "limits_raise"
_RAISE_KEYS = frozenset({"kind", "before", "after"})
# Remote while held (Design 5.2, the user's, 2026-12-11): what a takeover's notice and
# refusals start with.
TAKEN_BACK = "the user took the panel back"
# Final review F14 (backlog 3): how the notice of a unit taken back for another reason
# than its panel (the lease file set aside at start-up) begins.
TREATED_AS_TAKEN_BACK = "treated as taken back"
# The beginnings of a takeover's notice: one stands at a time.
_TAKEOVER_NOTICES = (TAKEN_BACK, TREATED_AS_TAKEN_BACK)
# How the untested notice begins (``Driver.untested``): one stands at a time, for the
# identity accepted on the connection.
UNTESTED = "Not yet checked on a bench:"
# What that notice adds for an instrument that nobody has confirmed, and then for one
# with outputs. The first of those is what matters most to whoever accepts it.
FROM_MANUAL = "Its commands come from the manual."
TURN_OFF_UNTESTED = "That includes the turn-off, so keep the panel in reach."
ASKS_EACH_TIME = "Every turn-on asks you, and no grant covers it."
# Why no arming grant covers an instrument that nobody has confirmed.
NO_GRANT = (
    "{}'s commands come from its manual and nobody has confirmed them on this model and"
    " firmware, so no arming grant covers it. Call its tools directly, and the user"
    " approves each turn-on"
)
# Builder's number: how often an idle worker asks whether a unit it left in remote is
# still held.
HAND_BACK_POLL_S = 5.0
# Builder's number (ruling R74): the longest the worker's thread waits to learn who
# holds its unit when another thread holds the leases' lock. Past it, the worker's own
# hand-back skips the round, and a sequence that may not wait reads "free".
HOLD_LOOKUP_S = 0.05
# Clean-up's own window once the sequence's deadline has passed (ruling R27).
CLEANUP_S = 5.0
# Builder's numbers. Opening, identifying and on_connect get PREPARE_S (plus any
# start-up wait) before an item's own deadline starts; the driver's recover gets
# RECOVER_S from when it starts; the worker's own items' sequences (the start-up
# snapshot, ensure_identified) get OWN_ITEM_S.
PREPARE_S = 30.0
# The most that a setting may wait on a network, where its instrument's bus can be busy, for
# one with outputs. So no turn-on comes on late. A stop has all of its time.
NETWORK_SET_S = 5.0
# The same for sending a question on a port of its own, which may be dead: a stop waits too.
NETWORK_ASK_S = 10.0
# What to look at when nobody answers at an instrument's own network port.
OWN_PORT_STEP = (
    "check that it's switched on, that its network menu shows {}, and that no other"
    " program is using it, since some allow only one connection"
)
# How long the end of a call waits for a network adapter to close a link (``let_go``).
LET_GO_S = 1.0
RECOVER_S = 30.0
# How many connections a stop tries on an instrument that's never cleared, and the least
# time that it must have left for one more.
REOPENS = 6
REOPEN_S = 5.0
OWN_ITEM_S = 30.0
# How long an approved call may wait to begin once the server has it (the user's
# choice), as long as the bridge lets a call wait for the service.
APPROVED_WAIT_S = 15.0
# The longest start-up waits out a busy marker an earlier run left (``_startup_wait``):
# a marker that says longer, such as one dated by a wrong clock, gets only this.
BUSY_WAIT_MAX_S = 180.0
# How often stop() looks to see whether the running item has finished.
STOP_POLL_S = 0.01
# Queued after every item by stop(), so the thread ends once the queue is empty.
_STOP_PRIORITY = 99
# Queued with no item, after every item, so a worker waiting on its queue comes round:
# a new background schedule, or a dropped one to report.
_WAKE_PRIORITY = 3
# Start-up goes ahead of every other item, bench_safe's included.
_STARTUP_PRIORITY = -1


class Priority(IntEnum):
    SAFE = 0
    NORMAL = 1
    JOB = 2


class Health(StrEnum):
    OK = auto()
    ABSENT = auto()
    INITIALIZING = auto()
    QUARANTINED = auto()
    WEDGED = auto()


# What the user can do about a unit in each state; it ends UnitUnavailable's text and
# a transport fault's report.
NEXT_STEPS: dict[Health, str] = {
    Health.OK: "check its state, then call again",
    Health.ABSENT: (
        "check that it's switched on and connected; the next call opens it again"
    ),
    Health.INITIALIZING: "wait for start-up to finish, then call again",
    Health.QUARANTINED: (
        "call bench_safe to try to clear the connection and stop all switchable"
        " outputs. Check each reading. Reopening or"
        " power-cycling it doesn't end the quarantine"
    ),
    Health.WEDGED: (
        "call again: each call reopens it once; if that keeps failing, power-cycle it"
    ),
}
# The same for a quarantined instrument that only a stop opens again
# (``InstrumentWorker._reopens``).
A_STOP_OPENS_IT = (
    "call its own turn-off for every output, or bench_safe, which stops the other"
    " instruments too. Either opens the connection again. Once each output reads off, it's"
    " back in use. No other call opens it, and power-cycling it doesn't end the quarantine"
)


@dataclass(frozen=True)
class Authority:
    """Who asked, and how the action was approved.

    ``session`` is the session's token (the bridge's or the CLI's); it is None only
    for the worker's own items, such as start-up initialization. A token is never
    shown (ruling R43), so it is left out of the repr, and with it out of the repr
    of everything holding an Authority (CallContext, the worker's items).

    ``safe_epochs`` is each unit's count of stops when the server received the
    call. An item submitted with it keeps that epoch (or the unit's own, if lower),
    so a stop accepted while the call was still on its way to the worker
    makes it stale. It says when the call was made, not who approved it,
    so it doesn't take part in comparing Authorities.

    ``waited`` gives the seconds since the server received the call, time asleep
    included, as a service timer counts it. It takes no part in comparing them either.

    ``grant_shown`` is an armed call's grant's lines for this unit's signed range,
    as the user approved them, which the intent keeps apart from the call's own
    detail; empty for any other call, and for a grant with no range.
    """

    session: str | None = field(repr=False)
    label: str
    route: Route
    grant_id: str | None = None
    safe_epochs: Mapping[str, int] | None = field(default=None, compare=False)
    waited: Callable[[], float] = field(default=lambda: 0.0, compare=False)
    grant_shown: tuple[str, ...] = field(default=(), compare=False)


STARTUP = Authority(None, "start-up", "none")
IDENTIFY = Authority(None, "identify", "none")
# The worker's own item that returns a unit to local once nobody holds it.
HAND_BACK = Authority(None, "hand-back", "none")
# The worker's own item that puts back what a turn-on changed for one run.
PUT_BACK = Authority(None, "put-back", "none")
# A stop that came through the door (``door.py``), which no session sent.
DOOR = Authority(None, "the door", "safe")
# A reading that somebody asked for through the door (``read_now.py``). What it finds that's
# meant for Claude waits for Claude's next call.
LOOK = Authority(None, "read now", "none")
# The worker's own recurring items (``schedule_background``).
BACKGROUND = Authority(None, "background", "none")
# A quarantine incident's probe of a reset link (``HangRecovery``).
PROBE = Authority(None, "the probe of its reset USB link", "none")


@dataclass(frozen=True)
class ReadMark:
    """What held for a unit as the worker handed a result back (``ToolResult``), so that
    ``Kept`` can tell whether its readings still count."""

    number: int  # grows with each result of this unit's worker
    began: float  # wall time at the start of its item: no reading is older
    generation: int
    changed: int
    snapshot: dict | None

    def current(self, state: UnitState) -> bool:
        """Whether nothing has changed since and nobody has read the outputs again. It errs
        one way only, too early."""
        return (
            state.connected
            and state.health is Health.OK
            and state.generation == self.generation
            and state.changed == self.changed
            and state.snapshot is self.snapshot
        )


@dataclass(frozen=True)
class Approval:
    """Who approved an operation, how, and when it was committed (wall time)."""

    label: str
    route: Route
    at: float


@dataclass(frozen=True)
class Ours:
    """That Beamfind turned an output on, or with ``live`` changed one that was on."""

    at: float  # when that was committed, wall time
    live: bool = False


@dataclass
class UnitState:
    """What the service knows about one unit. The worker thread changes it; anything
    may read it."""

    name: str
    connected: bool = False
    generation: int = 0
    # The identity the driver accepted on this connection, from its latest *IDN?
    # reply; None until one passes, and from a refused reply or one that didn't come.
    identity: Identity | None = None
    # Whether one has passed on any connection since the service started; never reset.
    # Set under the worker's lock (``commit_barrier``), before anything can use that
    # identity: ``App.retire_if`` goes by it.
    ever_identified: bool = False
    health: Health = Health.ABSENT
    health_reason: str | None = None
    health_since: float | None = None  # wall time
    busy: str | None = None  # the running call's label
    busy_since: float | None = None  # wall time
    queued: int = 0
    last_error: str | None = None
    snapshot: dict | None = None  # the last state the driver read
    snapshot_at: float | None = None  # wall time
    # Moves before each setting of a call's own or a put-back goes out, before a
    # connection's set-up, wherever the snapshot is dropped, as a recovery starts, and when
    # the watch of an armed scope sees its trigger. On
    # a unit with outputs each call moves it, since it may find them otherwise and say so
    # only in an error. What was read before counts no more.
    changed: int = 0
    # The outputs that may be on: each last read on, or with a turn-on or live change
    # begun and no reading since. Unlike the snapshot it outlasts the connection: the
    # check before a restart goes by it while the unit can't be reached.
    maybe_on: frozenset[str] = frozenset()
    # Those of them that Beamfind turned on or changed live in this run. They outlast the
    # connection too, and only these keep a restart waiting (``daemon``).
    own_on: Mapping[str, Ours] = field(default_factory=dict)
    # Those that an earlier run left that way, from the journal (``Journal.left_on``).
    left_on: Mapping[str, Ours] = field(default_factory=dict)
    # The outputs the running item has read off: they leave those three as it ends. And
    # those that it has read on.
    read_off: frozenset[str] = frozenset()
    read_on: frozenset[str] = frozenset()
    # When each output last read off or on, wall time. It outlasts the connection too, for
    # what's said of an instrument that can't be read.
    off_at: Mapping[str, float] = field(default_factory=dict)
    on_at: Mapping[str, float] = field(default_factory=dict)
    # Whether it was set aside because nothing came back, and nothing has since.
    silent: bool = False
    # When it last answered, wall time. An adapter's own answer isn't one.
    last_answered: float | None = None
    # When it last didn't answer as one that's switched off doesn't (``_no_answer``), until
    # it's identified again or fails another way. And whether that was its adapter.
    no_answer_at: float | None = None
    adapter_silent: bool = False
    # Whether its device wasn't there when it was last tried.
    missing: bool = False
    # The bench file lost this unit without its outputs read off (``App.retire_if``). Set
    # under the worker's lock: no turn-on commits after it, and no restart waits for it.
    left_unread: bool = False
    # When its last reading before that was: only a newer one says that an output is on.
    left_at: float | None = None
    # True only after the current sequence read every output as off; reset when each
    # sequence starts and at commit.
    off_verified: bool = False
    # channel -> the op ID of this instance's output-on that turned it on; cleared
    # when the channel is seen off, and at every new connection.
    turned_on_by: dict[str, str] = field(default_factory=dict)
    # By op ID: the newest commit's, and those in ``turned_on_by``. Replaced, never changed.
    approvals: Mapping[str, Approval] = field(default_factory=dict)
    # Connect-time changes and other reports for status and bench_status.
    notices: list[str] = field(default_factory=list)
    # Notes for the first result delivered on this connection, such as the untested
    # notice: queued as its first identity is accepted, taken by the first caller
    # who will read them (``take_connection_notes``), dropped with the connection.
    connection_notes: list[str] = field(default_factory=list)
    rewired: int = 0  # how often a note on its wiring has changed
    safe_epoch: int = 0  # how many stops were accepted here: see the module docstring
    # Whether the driver left the unit in remote under a session's hold ("held"),
    # returned it to local ("local"), or may have left it in remote ("unknown"); only
    # the driver's record_remote and report_takeover change it. remote_since is the
    # wall time of its last change.
    remote: RemoteMode = "unknown"
    remote_since: float | None = None

    @property
    def unreachable(self) -> bool:
        """Whether the last try to open or identify the unit failed. One that nothing
        has tried yet is ABSENT too, with no time: whether it can be reached isn't
        known."""
        return self.health is Health.ABSENT and self.health_since is not None

    @property
    def gone(self) -> bool:
        """Whether it's as if switched off: unreachable, or set aside for its silence."""
        quiet = self.health is Health.QUARANTINED and self.silent
        return self.unreachable or quiet

    def begin(self, outputs: Iterable[str], at: float) -> None:
        """A commit's outputs count as on, and as Beamfind's, until a reading after it."""
        outputs, lit = frozenset(outputs), self.maybe_on - self.read_off
        before = {n: o for n, o in self.own_on.items() if n not in self.read_off}
        self.own_on = {**{n: Ours(at, n in lit) for n in outputs}, **before}
        self.maybe_on |= outputs
        self.read_off -= outputs
        self.on_at = {n: at for n, at in self.on_at.items() if n not in outputs}

    def end_item(self, began: float) -> None:
        """What the item read off is off as it ends. Its readings are no older than its
        start, ``began``."""
        off = self.read_off
        self.maybe_on -= off
        self.own_on = {n: ours for n, ours in self.own_on.items() if n not in off}
        self.left_on = {n: ours for n, ours in self.left_on.items() if n not in off}
        self.off_at = {**self.off_at, **dict.fromkeys(off, began)}
        self.on_at = {**self.on_at, **dict.fromkeys(self.read_on, began)}
        self.read_off = self.read_on = frozenset()

    def read_outputs(self, readings: Mapping[str, str]) -> None:
        """A driver's fresh readings of its outputs, for ``maybe_on``: on counts at
        once, and off as the item ends, unless the driver has called it unknown by
        then, as when the reply turns out to be in doubt."""
        on = {name for name, live in readings.items() if live == "on"}
        off = {name for name, live in readings.items() if live == "off"}
        self.maybe_on |= on
        self.read_on |= on
        self.read_off = self.read_off.difference(readings) | off

    @property
    def profile(self) -> str | None:
        """The identified model's profile, which a catalog verified per profile
        judges this unit's queries by (``Catalog.unverified``): its row's
        ``profile``, a family's own field. None until an identity is accepted on
        the connection, or for a row without one."""
        identity = self.identity
        return None if identity is None else getattr(identity.row, "profile", None)


class UnitUnavailable(Exception):
    """The unit can't take the call now; ``state`` is the unit's state."""

    def __init__(self, message: str, state: UnitState) -> None:
        super().__init__(message)
        self.state = state


class Refused(Exception):
    """A refusal, with the reason the caller is told."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Cancelled(Exception):
    """The caller went away before the sequence's point of no return."""

    def __init__(self, message: str = f"{CALLER_GONE} before the point of no return"):
        super().__init__(message)


class TurnOffFirst(Exception):
    """Inside ``SequenceContext.optional_io``, a turn-off is queued behind the
    sequence: the command about to go out wasn't sent, so the turn-off goes next."""


# SCPI's question for the next error in the instrument's list, and how its answer begins:
# a number, then a message.
_ERROR_QUERY = re.compile(r":?SYST(EM)?:ERR(OR)?(:NEXT)?\?", re.IGNORECASE)
_ERROR_MESSAGE = re.compile(rb"""\s*[+-]?\d+[\s,]+(["']|[^\W\d])""")


class _SkippedCleanup(TransportError):
    """Clean-up met a poisoned transport, or a call that has ended (``_ended``);
    ``cleanup()`` ends quietly on it."""


class _ItemState(StrEnum):
    QUEUED = auto()
    RUNNING = auto()  # it has left the queue
    # In ctx.commit, its intent being written: not yet committed (final review F4).
    # The commit checks again after the intent, and refuses or commits.
    COMMITTING = auto()
    COMMITTED = auto()  # it has passed ctx.commit
    FINISHED = auto()
    CANCELLED = auto()  # from QUEUED, RUNNING or COMMITTING, never from COMMITTED


@dataclass(eq=False)
class _Background:
    """A recurring background item's schedule (``schedule_background``). The worker
    holds it under its lock, where ``next_due`` (on the worker's clock) changes."""

    key: str
    fn: Callable[[SequenceContext], bool]
    interval_s: float
    deadline_s: float
    generation: int  # the connection it runs on: the unit's when it was scheduled
    next_due: float
    # Called on the worker's thread, with why, when the worker drops the schedule.
    on_drop: Callable[[str], None] | None = None


@dataclass(eq=False)
class _Item:
    """One submitted sequence. ``state``, ``op_id`` and ``outcome_by`` change only
    under ``lock``. The worker's own start-up item has no caller: no loop or future."""

    fn: Callable[[SequenceContext], Any]
    label: str
    authority: Authority
    writes: bool
    deadline_s: float
    priority: Priority
    allow_unhealthy: bool
    safe_epoch: int  # the unit's when the call was received (or submitted)
    loop: asyncio.AbstractEventLoop | None
    future: asyncio.Future | None
    startup: bool = False
    # Whether it only identifies the instrument, or reads its outputs for the check
    # before a restart or a removal: the only calls but a stop that go to one whose user
    # hasn't accepted its commands (``_check_accepted``).
    only_reads_outputs: bool = False
    # The clean stop's hand-back: it runs whoever holds the unit.
    final: bool = False
    # Whether a stop accepted since this call was made refuses it, and its writes give
    # way to any turn-off that waits behind it.
    stale_after_stop: bool = False
    # A background item's schedule; None for every other item. A background item is
    # the worker's own: it never opens, identifies, runs on_connect or reopens.
    background: _Background | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    state: _ItemState = _ItemState.QUEUED
    cancel_reason: str | None = None
    op_id: str | None = None
    # Who journals the outcome: the worker when the sequence ends, or stop() when it
    # gives up on it. Set once, so the outcome is journaled once.
    outcome_by: Literal["worker", "stop"] | None = None

    @property
    def turn_off(self) -> bool:
        return self.priority is Priority.SAFE and not self.startup

    @property
    def follows(self) -> bool:
        """Whether it's the worker's own, behind another item: it never opens, identifies,
        runs on_connect or reopens."""
        return self.authority is HAND_BACK or self.authority is PUT_BACK


@dataclass(frozen=True)
class TransportFault:
    """A transport fault's report (Design 13). The worker adds its ``lines()`` to the
    error's notes and sets it as the error's ``fault``."""

    unit: str
    node: str | None  # the device node, such as /dev/usbtmc1
    usb_path: str | None  # such as 1-8.4
    command: str | None  # the command in flight, if any
    tried: str  # what recovery tried
    kernel_lines: tuple[str, ...]
    next_step: str
    # Reached over a network: ``node`` is its address, and no USB or kernel line applies.
    networked: bool = False

    @property
    def hub(self) -> str | None:
        return None if self.usb_path is None else hub_path(self.usb_path)

    def lines(self, *, instrument: str = "instrument") -> list[str]:
        node, kernel = self.node or "unknown", []
        if self.networked:
            place = [f"connection: {node}"]
        else:
            where = self.usb_path or "unknown"
            if self.hub is not None:
                where += f" (hub {self.hub})"
            place = [f"device node: {node}", f"USB path: {where}"]
            kernel = ["kernel log: no lines about the device or its hub"]
            if self.kernel_lines:
                kernel = ["kernel log:", *(f"  {line}" for line in self.kernel_lines)]
        return [
            f"{instrument}: {self.unit}",
            *place,
            f"command in flight: {self.command or 'none'}",
            f"recovery: {self.tried}",
            *kernel,
            f"next step: {self.next_step}",
        ]


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _check_read_deadline(deadline_s: object) -> None:
    """A read deadline override is None or a positive, finite number of seconds."""
    if deadline_s is None:
        return
    if (
        isinstance(deadline_s, bool)
        or not isinstance(deadline_s, int | float)
        or not (math.isfinite(deadline_s) and deadline_s > 0)
    ):
        raise ValueError(
            f"deadline_s is a positive number of seconds or None, not {deadline_s!r}"
        )


# The replies that ``query_bytes`` reads.
_BYTES = (ReplyKind.BLOCK, ReplyKind.BINARY, ReplyKind.COUNT, ReplyKind.QUIET)


def _reply_bytes(form: Form, reply: bytes) -> bytes:
    """A reply as the byte reads return it. The transport has already taken a
    block's payload and a line's LF; bare bytes come as read, up to the end of the
    message, so their one trailing LF, which ends the message, is removed here."""
    return reply.removesuffix(b"\n") if form.reply is ReplyKind.BINARY else reply


def _reply(form: Form) -> ReplyContract:
    """The reply a query or a request reads: its form's contract."""
    return ReplyContract(form.reply, form.max_bytes, form.deadline_s)


def _find[E: BaseException](error: BaseException | None, kind: type[E]) -> E | None:
    """``error`` if it is a ``kind``, else the first one it was raised from or while
    handling; None if there's none."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, kind):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


class SequenceContext:
    """What a sequence uses to talk to its instrument, on the worker's thread.

    Every command is a catalog form, checked by the driver (``check_wire``) and
    rendered with ``render``, sent with the sequence's deadline, and audited once with
    the op ID (None before the commit).
    """

    def __init__(self, worker: InstrumentWorker, item: _Item, deadline: float) -> None:
        self.unit: UnitState = worker.state
        self.authority: Authority = item.authority
        self.op_id: str | None = None
        self.deadline: float = deadline  # monotonic, on the worker's clock
        self._worker = worker
        self._item = item
        self._notes: list[str] = []
        self._change_id: str | None = None
        self._outcome: tuple[Status, dict] = ("done", {})
        self._wrote = False  # whether any set form may have reached the instrument
        self._writes: list[str] = []  # the caller's writes that went out, in order
        self._reporting = False  # inside report_writes_on_error()
        # The refusal of a write for a stop that ran or waits (``_check_age``).
        self._gave_way: Refused | None = None
        # Its look for a stop, which a link that waits by itself does again.
        self._look: Callable[[], None] | None = None
        # Whether the write that's checked last is one that a stop never holds back.
        self._takes_time = False
        # A stop behind an adapter, before it reads anything after its first OFF: whether
        # that has gone out, whether it has yet to ask who is there, and what to say if
        # that's another one than before.
        self._set_sent = self._ask_after = False
        self._changed = ""
        # Who is there by this connection, as another call asks that again.
        self._proven: Identity | None = None
        # How many of its writes had gone out at its commit (not a raise's, which
        # changes the bench file), and whether a stop refused the next one.
        self._writes_at_commit: int | None = None
        # How many writes may have gone out, and at the commit that, with what was
        # Beamfind's own before it.
        self._sets = 0
        self._own_before: tuple[int, Mapping[str, Ours]] | None = None
        self._first_refused = False
        # On the worker's wall clock: when the last counted write's send began, the
        # call's stimulus (``finished``), None until one counts; and when the send of
        # the command now being sent began.
        self._write_wall: float | None = None
        self._send_wall: float | None = None
        self._framing = 0  # how many framing() blocks are open
        self._taking_away: tuple[str, ...] = ()  # taking_energy_away()'s entries
        self._busy_reason: str | None = None  # the open busy() block's, if any
        # Remote while held: the unit's mode as the item began, and whether this
        # item has reported a takeover, or found the unit taken back when it
        # decided on a re-check (``_prepare``): it then never keeps remote for a
        # hold, and a write is refused.
        self._remote_at_start: RemoteMode = self.unit.remote
        self._took_back = False
        # The worker's count of identities lost (``_unidentify``) as the caller's
        # sequence began, and why the driver last voided one (``identity_stale``):
        # an approved call (route prompt or arming) that loses its identity during
        # its sequence, however, writes nothing more, as it never reopens.
        self._losses_at_sequence: int | None = None
        self._identity_voided: str | None = None
        # The op ID of an intent the commit's second check refused (final review
        # F4): the refusal's audit event names it (backlog 2's M2).
        self._refused_op_id: str | None = None
        # A takeover a bench_safe item found: the worker records it (on_taken_back,
        # which saves the leases) once the item has answered (R73, M1).
        self._deferred_takeover: str | None = None
        self._sent = False  # whether anything was sent to the instrument
        # How often this item's own settings moved the unit's ``changed``, and what was
        # left of that count as its sequence began.
        self._own_changes = self._others_changes = 0
        # _sent is set before a send. The reopen rule counts only sends that return,
        # even when a query's reply is lost.
        self._sends_returned: int = 0
        # Whether the worker leaves the error queue alone at the end (reset by the
        # next command sent).
        self._skip_errors = False
        self._cleaning = 0  # how many cleanup() blocks are open
        self._window: float | None = None  # clean-up's deadline, once it has one
        self._closed = False
        self._started_wall = time.time()
        # Where the item is: start, open, identify, on_connect, sequence, errors or
        # recover.
        self._stage = "start"
        self._reopening: str | None = None  # the note that says so
        self._in_flight: str | None = None  # the command being sent or read
        self._last_sent: str | None = None  # the last command sent (``poison``)
        self._ambiguous: AmbiguousIO | None = None  # the first ambiguous I/O
        self._gone: DeviceGone | None = None  # the first DeviceGone in I/O
        self._fault_after_commit = False
        # A bench_safe item on a quarantined or wedged unit: its driver identifies it.
        self._identity_delegated = False
        # Whether this item opened its transport or used its one reopen of a stale
        # connection.
        self._opened = False
        self._reopened = False
        self._link_lost = False  # with something of this item sent (``link_lost``)
        # Whether bench_safe has escalated to the emergency route after ambiguous I/O
        # (ruling R76, D3).
        self._escalated = False
        # On an instrument that only a stop opens again (``_reopens``): whether it was set
        # aside as this stop began, whether the stop has tried its one clear, and why no
        # reply counts any more (``_lose_step``).
        self._set_aside = False
        self._cleared = False
        self._out_of_step: str | None = None
        # Why nothing more goes out: the call found firmware it may not go on with.
        self._ended: str | None = None
        self._recovering = False
        # What the sequence asked for should the link fail after it (if_link_fails).
        self._link_failed: Callable[[], None] | None = None
        # Inside _as_worker(): connection set-up the worker does for itself.
        self._worker_io = 0
        # Inside optional_io(): the commands sent there, else None.
        self._optional: list[tuple[str, dict | None]] | None = None
        # The arguments of the question whose reply the driver observes now.
        self.asked: Mapping[str, Any] = {}

    @property
    def transport(self) -> Transport | None:
        """The unit's open transport, for the driver's ``recover`` and
        ``emergency_off``."""
        return self._worker._transport

    @property
    def identity_delegated(self) -> bool:
        """Whether this is a bench_safe item on a quarantined or wedged unit, for which
        the worker ran neither ``identify`` nor ``on_connect``: its sequence must be
        the driver's ``emergency_off``, which clears the device and identifies it
        before any write (ledger ruling R1). Otherwise a bench_safe item runs the
        driver's ``make_safe``, the worker having identified the unit."""
        return self._identity_delegated

    @property
    def link_lost(self) -> bool:
        """Whether the link went once something of this item had been sent, and the worker
        opened it again: a stop covers every output then. If it went before that, the
        cable may have been out long before the call."""
        return self._link_lost

    @property
    def set_aside(self) -> bool:
        """Whether the instrument was set aside after a fault as this stop began, or as it
        went on: it covers every output then. Either the driver clears the link and
        identifies it (``identity_delegated``), or the worker has done all that on a new
        connection (``InstrumentWorker._reopens``)."""
        return self._identity_delegated or self._set_aside

    @property
    def out_of_step(self) -> str | None:
        """Why nothing that this stop read counts, if a reply showed that."""
        return self._out_of_step

    def _lose_step(self, why: str) -> None:
        """What a stop reads may answer other questions than it asks. The rest of the stop
        still goes out, but no reply counts any more, and once it ends the instrument is
        set aside as after a lost reply."""
        self._out_of_step = why
        self.note(
            f"{why}, so its answers may belong to other questions, and none of them counts"
        )

    def _in_step(self, form: Form, text: str, reply: bytes) -> bytes:
        """``reply``, unless it's from an instrument that only a stop opens again, and
        answers ``*IDN?`` where that wasn't the question. Then the link is a reply behind,
        and it passed its identity check with the answer to an earlier ``*IDN?``. A stop
        goes on and gets nothing that reads as an output's state. Any other call ends
        here. After a fault, no error message from the stop's closing error read shows
        that too."""
        worker = self._worker
        if not worker._reopens or self._identity_form(form):
            return reply
        identity = (worker._identity_reply or "").encode("latin-1")
        if self._out_of_step is None:
            if reply == identity:
                asked = worker._driver.identity_question()
                why = f"{self.unit.name} answered {text} with its answer to {asked}"
            elif (
                worker.link_remade
                and _ERROR_QUERY.fullmatch(text)
                and not _ERROR_MESSAGE.match(reply)
            ):
                why = f"{self.unit.name} answered {text} with no error message"
            else:
                return reply
            if self.authority.route != "safe":
                self.poison(f"{why}, so the link is a reply behind")
            self._lose_step(why)
        return identity

    def _end_stop(self) -> None:
        """As a sequence ends: set the link aside if a stop found it out of step. After a
        fault, an output that the stop couldn't read shows that too, since its reply may
        have been another question's, and then so was the next output's."""
        transport = self.transport
        if transport is None or transport.poisoned:
            return
        if self._worker.link_remade and self._out_of_step is None:
            outputs = (self.unit.snapshot or {}).get("channels") or {}
            self._worker._link_proved = bool(outputs)
            if any(o.get("live") not in ("on", "off") for o in outputs.values()):
                self._lose_step(
                    f"{self.unit.name}'s answer about an output made no sense"
                )
        if self._out_of_step is not None:
            transport.poison(self._out_of_step)
            sent = self._last_sent or ""
            self._note_fault(AmbiguousIO("read", sent, self._out_of_step))

    def remaining_s(self) -> float:
        return self.deadline - self._worker._clock()

    def clock(self) -> float:
        """The worker's clock now (monotonic; the fake clock in tests), on which a
        driver measures how long something has lasted."""
        return self._worker._clock()

    def remote_hold(self) -> Hold:
        """Whether this item may leave the unit in remote (Design 5.2, remote while
        held): ``"taken_back"`` once the user took the panel back (the worker's
        ``hold``, a takeover this item reported, or the hold lookup the worker made
        for this item as it decided on a re-check); ``"held"`` if a session holds
        the unit and either it was already in remote under a hold when the item
        began or the item is a session's write (not bench_safe's, and not the
        worker's own connection set-up); otherwise ``"free"``. So start-up is always
        free, and bench_safe never takes remote for a hold. It asks ``hold``, which
        may wait on the lease lock.

        It is ``"free"`` too wherever the worker couldn't hand the unit back later:
        in the worker's own recovery, in a bench_safe the worker didn't identify the
        unit for (``identity_delegated``), and on a connection the worker hasn't
        identified and set up (on_connect). Those hand the panel back themselves.

        Only a session's write waits for the leases' lock: it must know whether the
        unit was taken back before it writes, and its claim waited on that lock just
        before. Every other item, bench_safe's included, waits at most
        ``HOLD_LOOKUP_S`` (rulings R73, R74): past that the answer is ``"free"``, so
        the panel is handed back, the safe direction."""
        if self._took_back:
            return "taken_back"
        worker = self._worker
        session_write = (
            self._item.writes
            and self.authority.session is not None
            and self.authority.route != "safe"
            and not self._worker_io
        )
        hold = worker._lookup_hold(block=session_write and not self._recovering)
        if hold is None:
            return "free"
        if hold == "taken_back":
            return hold
        if (
            hold != "held"
            or self._recovering
            or self._identity_delegated
            or not (worker._identified and worker._on_connect_done)
        ):
            return "free"
        if self._remote_at_start == "held" or session_write:
            return "held"
        return "free"

    @property
    def turn_off_waiting(self) -> bool:
        """Whether a turn-off (bench_safe, or this unit's output-off tool) is queued
        behind this sequence: work that is only optional stops at its next safe
        boundary, so the turn-off isn't kept waiting for it. Memory only."""
        return bool(self._worker._turn_off_waiting())

    @property
    def bench_frozen(self) -> bool:
        """Whether the service has a half-finished bench-file change."""
        return self._worker._bench_frozen()

    @property
    def frozen_notice(self) -> str | None:
        """The standing line saying the service is frozen, and why, or None."""
        return self._worker._frozen_notice()

    @property
    def frozen_limit_units(self) -> tuple[UnitConfig, UnitConfig] | None:
        """The previous and renamed unit configurations once this unit's bench-file
        change was renamed but didn't finish, whether it failed before publication
        or during it, if the running driver accepted the renamed one; else None."""
        return self._worker._frozen_limit_units()

    @property
    def taken_back(self) -> bool:
        """Whether the unit is, or may still be, the user's (final review F13): this
        item found it taken back (the hold lookup ``_prepare`` made for it, or a
        takeover it reported), or a takeover was recorded and no write has
        re-checked the unit since (the worker's re-check mark). Every takeover the
        leases hold sets that mark, start-up's included, so it covers them all
        without asking the leases; it stays set after bench_reclaim until the first
        write's re-check. ``on_connect`` only reads then: what it would install
        waits for that re-check, which runs it again."""
        if self._took_back:
            return True
        worker = self._worker
        with worker._lock:
            return worker._recheck_due

    @property
    def takeover_why(self) -> str | None:
        """Why the unit is taken back when that isn't its panel: the reason its
        takeover's notice gives (``mark_taken_back``'s ``why``: the lease file set
        aside at start-up, final review F14). None for a takeover at the panel, so a
        write's refusal says the user took it back only when they did."""
        worker = self._worker
        with worker._lock:
            return worker._takeover_why

    @property
    def remote_at_start(self) -> RemoteMode:
        """The unit's remote mode as this item began: ``"held"`` means a session
        held it in remote before this item, not a hold this call claimed."""
        return self._remote_at_start

    def record_put_back(self, op_id: str | None, due: dict) -> None:
        """Note on disk what's still due, so that a restart puts nothing back twice. If that
        fails, it's logged: the settings are back all the same."""
        try:
            self._worker._journal.put_back(self.unit.name, op_id, due)
        except JournalError:
            log.exception("%s: couldn't note what went back", self.unit.name)

    def record_remote(self, mode: RemoteMode) -> None:
        """Record the unit's remote mode; ``remote_since`` changes only with it."""
        if mode not in ("local", "held", "unknown"):
            raise ValueError(f"a remote mode is local, held or unknown, not {mode!r}")
        self._worker._record_remote(mode)

    def report_takeover(self, detail: str, *, remote: RemoteMode = "local") -> None:
        """The user took the panel back (its local key or the power switch): the
        worker's ``on_taken_back`` ends the unit's leases and grants and records it,
        the unit's remote mode is ``remote`` (local by default; unknown where the
        driver can't read whether the panel is still locked), and a standing notice
        says so. From here this item never keeps remote for a hold. ``"held"`` is
        refused: a takeover never leaves the unit held in remote.

        In a bench_safe item, ``on_taken_back`` and the notice wait until the item
        has answered, still on the worker's thread and before its next item:
        bench_safe never waits on the leases (ruling R73, M1)."""
        if remote == "held":
            raise ValueError("a takeover never leaves the instrument held in remote")
        self._took_back = True
        self.record_remote(remote)
        log.warning("%s: %s: %s", self.unit.name, TAKEN_BACK, detail)
        if self.authority.route == "safe":
            if self._deferred_takeover is None:
                self._deferred_takeover = detail
            return
        self._worker._record_takeover(detail)

    def edit_notices(self, edit: Callable[[list[str]], list[str]]) -> None:
        """Replace the unit's notices with ``edit`` of a copy of them, under the
        worker's lock, as every writer does, so no update is lost to another
        thread's (``reclaimed``)."""
        self._worker._edit_notices(edit)

    @property
    def looking(self) -> bool:
        """Whether this reading is for the door (``LOOK``). Then an error list is left for
        Claude, and what a sequence can't help reading of it goes to ``note``."""
        return self.authority is LOOK

    def skip_error_collection(self) -> None:
        """Leave the error queue unread at the end of this item, unless something
        is sent after this call (such as a refusal that sent nothing)."""
        self._skip_errors = True

    def if_link_fails(self, then: Callable[[], None]) -> None:
        """Have the worker call ``then`` if the link fails once this sequence has
        returned, as its error queue is read: on the worker's thread, after the
        recovery and before the result is delivered. What the sequence read may no
        longer hold, and ``ctx.unit.snapshot`` says what is known now."""
        self._link_failed = then

    def poison(self, reason: str) -> NoReturn:
        """A reply the driver can't make sense of is ambiguous I/O (Global
        Constraints): poison the transport, which then refuses I/O giving
        ``reason``, and raise AmbiguousIO, naming the last command sent, with
        ``reason``. Nothing more is sent on the transport, clean-up and the error
        queue included, before the driver's ``recover``, which then runs as after
        any ambiguous I/O."""
        transport = self.transport
        if transport is not None:
            transport.poison(reason)
        error = AmbiguousIO("read", self._last_sent or "", reason)
        self._note_fault(error)
        raise error

    def clear(self) -> None:
        """Send the transport's own clear (such as a serial meter's Ctrl-C), audited
        under the name it gives (``clear_text``), the attempt and its result, a
        failed or unanswered one included. The clear is bounded by the transport's
        ``clear_budget_s`` within the sequence's deadline. A recovery or turn-off
        on a poisoned link gets the full clear budget. Besides ``*IDN?`` it's
        the one thing that may go out before identity is checked, and in recovery;
        clean-up never sends it. A transport that doesn't describe its clear is refused, with
        nothing sent. A clear that fails raises, and an ambiguous one leaves the
        transport poisoned, so recovery runs as after any ambiguous I/O."""
        if self._closed:
            raise RuntimeError("the sequence has ended; nothing was cleared")
        if self._cleaning:
            raise Refused("clean-up never clears the device")
        transport = self.transport
        if transport is None:
            raise TransportError("the transport isn't open; nothing was cleared")
        text = getattr(transport, "clear_text", None)
        budget = getattr(transport, "clear_budget_s", None)
        if (
            not isinstance(text, str)
            or not text
            or isinstance(budget, bool)
            or not isinstance(budget, int | float)
            or not (math.isfinite(budget) and budget > 0)
        ):
            raise Refused(
                f"{self.unit.name}'s transport doesn't describe a clear it sends, so"
                " nothing was sent"
            )
        end = self._worker._clock() + budget
        if (
            self.deadline < end
            and transport.poisoned
            and (self._recovering or self._item.priority is Priority.SAFE)
        ):
            # The link may already be poisoned, or a late write may have
            # just failed. Keep the time left for the stop itself.
            self.deadline = max(end, self.deadline + budget)
        deadline = min(self.deadline, end)
        self._sent = True
        self._skip_errors = False
        self._in_flight = text
        try:
            transport.clear(deadline)
        except DeadlineExceeded:
            self._in_flight = None  # nothing was sent, so nothing is audited
            raise
        except BaseException as e:
            self._note_fault(e)
            self._audit(text, None, [_describe(e)])
            raise
        self._in_flight = None
        self._audit(text, None, [])

    def identity_stale(self, reason: str) -> None:
        """The instrument reported something that voids the connection's identity,
        such as a serial meter's power-on bit. Nothing is written on the connection
        until a fresh ``*IDN?`` reply is accepted: ``query(IDN_ENTRY)`` in this item,
        or the worker's identify at the next. The identity record goes with its
        profile, and so does the remembered snapshot; ``reason`` is a note on the
        result. The connection's generation stays.

        An approved call (route prompt or arming) writes nothing more in this item,
        even once ``*IDN?`` matches again: as such a call never reopens
        (``InstrumentWorker._stale``), it is never carried onto what is in effect a
        new connection. Its reads still go. The same holds however the identity is
        lost during its sequence (``_check_identity_kept``)."""
        self._identity_voided = reason
        self._worker._unidentify()
        self._worker._reidentify_after = reason
        state = self.unit
        state.changed += 1
        state.snapshot = None
        state.snapshot_at = None
        state.off_verified = False
        self.note(reason)

    @contextmanager
    def framing(self) -> Iterator[None]:
        """What only frames the caller's sequence: a write sequence's
        ``begin_write`` and ``end_write`` (``Driver.write_sequence``), and a driver's
        own navigation that its framing undoes, such as a channel selection. The set
        forms sent inside it don't count as the caller's write, so they leave no
        automatic lease, but they are audited as the caller's. An ENERGIZE or
        DESTRUCTIVE form is refused inside it."""
        self._framing += 1
        try:
            yield
        finally:
            self._framing -= 1

    @contextmanager
    def taking_energy_away(self, *entries: str) -> Iterator[None]:
        """A sequence that only takes energy away, such as disabling a channel in a
        configure that also changes others. ``entries`` are the outputs' switches it turns off:
        inside it, one of those with every argument false or 0 goes out even for a call
        that a stop has overtaken. Any other write is still refused then."""
        outer, self._taking_away = self._taking_away, entries
        try:
            yield
        finally:
            self._taking_away = outer

    @contextmanager
    def optional_io(self, sent: list[tuple[str, dict | None]]) -> Iterator[None]:
        """Work that is only optional, such as a limits change's cap work once the
        bench file is written: before each command, a turn-off queued behind this
        sequence, or a stop accepted since its call was made, raises TurnOffFirst
        instead, so it waits for no more I/O. Each
        command that goes out is appended to ``sent`` as its entry ID (a query's
        ending in "?") and arguments, so the caller can say what a stopped write
        left. Memory only."""
        outer, self._optional = self._optional, sent
        try:
            yield
        finally:
            self._optional = outer

    def restarted(self) -> None:
        """The instrument says that it was switched off and on, and its link didn't
        notice: a new connection begins, which ends every grant and cover for it."""
        self._worker._new_connection()

    def _yield_to_turn_off(self, entry: str, args: dict | None) -> None:
        # All of a ``LOOK`` is optional, but for giving the panel back.
        if self._optional is None and (not self.looking or self._cleaning):
            return
        if self._worker._turn_off_waiting() or self._worker._overtaken(self._item):
            raise TurnOffFirst(f"a turn-off was waiting, so {entry} wasn't sent")
        if self._optional is not None:
            self._optional.append((entry, args))

    @contextmanager
    def busy(self, seconds: float, reason: str) -> Iterator[None]:
        """Mark the unit busy for up to ``seconds`` around a long operation that a
        query mustn't interrupt, such as a scope's waveform transfer or setup
        restore. On entry the journal records, synced, that the unit is busy until
        ``seconds`` from now on the worker's ``wall`` clock (the App's), with
        ``reason``; on exit, whether the body returned or raised, that the marker is
        cleared. Only a service that dies inside leaves the marker standing, and its
        next start-up then waits it out before anything is sent (``_startup_wait``).

        An output-bearing driver must never use this. It would delay its own
        unit's start-up and therefore its turn-off.

        It sends nothing, counts as no write and takes no lease: what the body
        sends is checked and counted as it would be outside it.

        - A marker that can't be journaled is a refusal, before the body runs, so
          nothing goes out unmarked.
        - A clearing that can't be journaled is a note on the result and a line in
          the service log, as for any audit record, and the result stands: the
          marker left standing would only make the next start-up wait it out.
        - After ambiguous I/O in the body the marker is cleared all the same: the
          worker's recovery owns the device from there, and nothing more goes out
          on that connection until it has run; a marker left standing would only
          hold up the next start-up.
        - It doesn't nest (RuntimeError): an inner block's clearing would end the
          outer block's marker while its operation ran."""
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not (math.isfinite(seconds) and seconds > 0)
        ):
            raise ValueError(
                f"busy takes a positive number of seconds, not {seconds!r}"
            )
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"busy takes a reason in words, not {reason!r}")
        if self._busy_reason is not None:
            raise RuntimeError(
                f"already inside ctx.busy for {self._busy_reason}: it doesn't nest,"
                " since the inner block's clearing would end the outer block's marker"
            )
        worker = self._worker
        unit = self.unit.name
        try:
            worker._journal.busy(unit, worker._wall() + seconds, reason)
        except JournalError as e:
            raise Refused(
                f"couldn't journal the busy marker for {reason}: {e}; nothing was"
                " sent for it"
            ) from e
        self._busy_reason = reason
        try:
            yield
        finally:
            self._busy_reason = None
            try:
                worker._journal.busy_cleared(unit)
            except JournalError as e:
                message = (
                    f"the audit log couldn't clear the busy marker for {reason}: {e};"
                    " the next start-up waits it out"
                )
                log.error("%s: %s", unit, message)
                self._notes.append(message)

    def send(self, entry_id: str, args: dict | None = None) -> None:
        """Send the entry's set form. A set form that answers (a request) is refused,
        since its reply would be left unread: ``request`` sends it. A background
        item, which can't commit, is refused an ENERGIZE or DESTRUCTIVE form, and so
        is a framing (``_check_not_framed``). Once rendered, a write of the
        caller's (not a framing's) passes the driver's ``before_write``."""
        self._send(entry_id, args, None)

    def send_block(
        self, entry_id: str, payload: bytes, args: dict | None = None
    ) -> None:
        """Send a set with a final binary argument, framing the bytes here."""
        if not isinstance(payload, bytes):
            raise TypeError("send_block takes bytes")
        if not self._item.writes:
            raise Refused(
                "this call was submitted as read-only, so it can't send a block"
            )
        self._send(entry_id, args, payload)

    def send_codes(self, entry_ids: Sequence[str]) -> None:
        """Send several set forms as one message with nothing between them, for an
        instrument from before SCPI whose program codes may follow each other (HP 3456A
        p. 3-23). Each one is an ordinary setting and is checked as ``send`` checks it.
        Unless all of them may go, none does."""
        texts = []
        for entry_id in entry_ids:
            self._yield_to_turn_off(entry_id, None)
            form = self._form(entry_id, "set")
            plain = not (form.args or form.block_arg or form.raw)
            if form.effect is not Effect.CONFIGURE or not plain:
                raise Refused(f"{form.wire} can't share a message with other codes")
            self._check_cleanup(form)
            self._check_identity(form, "set")
            text = self._render(form, None)
            self._check_set_cited(form, text, entry_id)
            self._before_write(form, text, entry_id, None)
            texts.append(text)
        self._transact("".join(texts), kind="set", form=form, expect=None)

    def _send(self, entry_id: str, args: dict | None, block: bytes | None) -> None:
        self._yield_to_turn_off(entry_id, args)
        form = self._form(entry_id, "set")
        if form.block_arg and block is None:
            raise Refused(f"{form.wire} needs a block: use send_block")
        if block is not None:
            if not form.block_arg:
                raise Refused(f"{form.wire} takes no block")
            if self._worker_io or self._framing:
                raise Refused("a block upload must be the caller's write")
            if form.effect in MARKED_EFFECTS and self.op_id is None:
                raise Refused(f"{form.wire} requires a commit before the upload")
        if is_request("set", form):
            raise Refused(
                f"{form.wire} answers: send it with request, which reads the reply"
            )
        if self._item.background is not None and form.effect in MARKED_EFFECTS:
            raise Refused(
                f"{form.wire} is {form.effect.name}: a background item can't commit,"
                " so it never sends it"
            )
        self._check_not_framed(form)
        self._check_cleanup(form)
        self._check_identity(form, "set")
        text = self._render(form, args)
        self._check_set_cited(form, text, entry_id)
        self._before_write(form, text, entry_id, args)
        if block is None:
            self._transact(text, kind="set", form=form, expect=self._set_reply(form))
        else:
            self._transact(block, kind="set", form=form, expect=None, block_header=text)

    def query(
        self,
        entry_id: str,
        args: dict | None = None,
        *,
        deadline_s: float | None = None,
    ) -> str:
        """Send the entry's query form and return its reply. ``deadline_s`` replaces
        the form's read deadline for this one read; the sequence's deadline still
        bounds it."""
        _check_read_deadline(deadline_s)
        self._yield_to_turn_off(f"{entry_id}?", args)
        form = self._form(entry_id, "query")
        self._check_cleanup(form)
        self._check_identity(form, "query")
        text = self._render(form, args)
        self._check_verified(form, text, entry_id)
        return self._read(entry_id, text, form, deadline_s, args)

    @property
    def asked_for(self) -> bool:
        """Whether somebody made this call, or it's a stop. Else Beamfind acts by itself."""
        return self.authority.session is not None or self.authority.route == "safe"

    def listen(self, contract: ReplyContract) -> bytes:
        """The next message of an instrument that sends one unasked, on a transport that
        can ``listen``. Nothing is sent to it, so no catalog entry stands for this. The
        rest is as for a query: nothing before an accepted identity, the deadlines, the
        faults, and one line in the audit log, which says that Beamfind listened. One that
        has nothing to say in time is no fault (``NothingHeard``).

        While the worker asks who it is and got an answer that it didn't accept, a driver may
        listen on, since that can be an old one. What comes then is judged as the answer."""
        worker = self._worker
        named = worker._identified and self.unit.identity is not None
        if not (named or (self._worker_io and worker._refused_reply is not None)):
            raise Refused(
                f"Beamfind didn't listen to {self.unit.name}: its identity hasn't been"
                " checked on this connection"
            )
        transport = self._usable("a reading")
        deadline = self._io_deadline("a reading")
        self._in_flight = LISTENED
        try:
            heard = transport.listen(contract, deadline)
        except NotSent:
            self._in_flight = None
            raise
        except BaseException as e:
            self._note_fault(e)
            if not getattr(e, "write_not_started", False):
                self._audit(LISTENED, None, [_describe(e)])
            raise
        self._sends_returned += 1
        self._in_flight = None
        self._audit(LISTENED, heard, [])
        self.unit.last_answered = self._worker._wall()
        if not named:
            self._query_reply(IDN_ENTRY, heard)
        return heard

    def prove_adapter(self) -> None:
        """Before an instrument behind a network adapter is asked who it is: ask the adapter,
        and go on only if it's the one in the bench file. Once on each connection. For any
        other instrument, one that can't be asked included, this does nothing."""
        from beamfind.instruments.base import check_adapter  # base imports this module

        transport = self.transport
        if not getattr(transport, "adapter_due", False):
            return
        contract = _reply(self._worker._catalog.entry(IDN_ENTRY).query)
        deadline = self._io_deadline(IDENTITY)
        self._tell_if_stop(transport)
        self._sent, self._in_flight = True, IDENTITY
        try:
            reply = transport.ask_adapter(contract, deadline)
        except NotSent:
            self._in_flight = None
            raise
        except BaseException as e:
            self._note_fault(e)
            self._audit(IDENTITY, None, [_describe(e)])
            raise
        self._in_flight = None
        self._audit(IDENTITY, reply, [])
        check_adapter(self._worker.unit, reply.decode("latin-1"))
        transport.adapter_proved = True

    def query_bytes(
        self,
        entry_id: str,
        args: dict | None = None,
        *,
        deadline_s: float | None = None,
    ) -> bytes:
        """Send the entry's query form, answered by a block or by bare bytes, and
        return the bytes: a block's payload, or every byte up to the end of the
        message but one trailing LF (the scope's ``WAVFrm?``: a preamble, then a
        block). ``deadline_s`` is as for ``query``. A line is read with ``query``,
        and so is the identity entry, whatever its reply: the driver observes every
        identity reply there. A reply by count or silence on a serial line can be read
        either way: here a status byte, there a number in text."""
        _check_read_deadline(deadline_s)
        self._yield_to_turn_off(f"{entry_id}?", args)
        self._check_not_identity(entry_id)
        form = self._form(entry_id, "query")
        if form.reply not in _BYTES:
            raise Refused(
                f"{form.wire} answers with a {form.reply}: read it with query"
            )
        self._check_cleanup(form)
        self._check_identity(form, "query")
        text = self._render(form, args)
        self._check_verified(form, text, entry_id)
        reply = self._transact(
            text, kind="query", form=form, expect=_reply(form), deadline_s=deadline_s
        )
        assert reply is not None
        return _reply_bytes(form, reply)

    def request(
        self,
        entry_id: str,
        args: dict | None = None,
        *,
        deadline_s: float | None = None,
    ) -> bytes:
        """Send the entry's set form that answers (a request, such as the scope's
        ``HARDCopy START``) and return its reply as ``query_bytes`` does; a line
        comes without its LF. ``deadline_s`` is as for ``query``. As a query is, it
        is sent only once verified where the catalog requires it, and it isn't the
        caller's write, so it leaves no lease: an ENERGIZE or DESTRUCTIVE form is
        refused (loading a catalog refuses one too). The identity entry is refused."""
        _check_read_deadline(deadline_s)
        self._check_not_identity(entry_id)
        form = self._form(entry_id, "set")
        if not is_request("set", form):
            raise Refused(f"{form.wire} doesn't answer: send it with send")
        if form.effect in MARKED_EFFECTS:
            raise Refused(
                f"{form.wire} is {form.effect.name}: request sends only forms that"
                " aren't the caller's write"
            )
        self._check_cleanup(form)
        self._check_identity(form, "set")
        text = self._render(form, args)
        self._check_verified(form, text, entry_id)
        reply = self._transact(
            text, kind="request", form=form, expect=_reply(form), deadline_s=deadline_s
        )
        assert reply is not None
        return _reply_bytes(form, reply)

    def direct(self, parsed: ParsedCommand) -> str | None:
        """Send a parsed direct command; return its reply, or None for a set.

        Refuses a command parsed against another catalog, ``internal`` and ``refused``
        forms, an unverified query where the catalog requires verification, and an
        ENERGIZE or DESTRUCTIVE form before this sequence's commit or inside a
        framing.
        """
        entry, form = parsed.entry, parsed.form
        if self._cleaning:
            raise Refused(
                "clean-up sends only the driver's own forms, not direct commands"
            )
        if self._recovering:
            raise Refused(
                "recovery sends only the driver's own forms, not direct commands"
            )
        if self._entry(entry.id, refuse=True) is not entry or form is not getattr(
            entry, parsed.kind, None
        ):
            raise Refused(f"{parsed.text!r} wasn't parsed with {self._model}'s catalog")
        for reason in (entry.refused, form.refused, form.internal):
            if reason is not None:
                raise Refused(for_unit(reason, self.unit.name))
        if form.block_arg:
            raise Refused(f"{form.wire} needs a block: only the driver can send it")
        if form.raw or is_request(parsed.kind, form):  # internal once loaded
            raise Refused(
                f"{form.wire}: only the driver's own sequences send it (a raw form,"
                " or a set form that answers)"
            )
        self._check_identity(form, parsed.kind)
        if form.effect in MARKED_EFFECTS and self.op_id is None:
            raise Refused(
                f"{parsed.text!r} is {form.effect.name}: it is sent only after the"
                " call's commit"
            )
        self._check_not_framed(form)
        text = self._render(form, parsed.args)
        if parsed.kind == "query":
            self._check_verified(form, text, entry.id)
            return self._read(entry.id, text, form, args=parsed.args)
        self._check_set_cited(form, text, entry.id)
        self._before_write(form, text, entry.id, parsed.args)
        self._transact(text, kind="set", form=form, expect=self._set_reply(form))
        return None

    def _before_write(
        self, form: Form, text: str, entry_id: str, args: Mapping | None
    ) -> None:
        """The driver's ``before_write`` for a set form about to go, rendered: one
        the caller's sequence sends, not a framing's or the worker's own, the writes
        ``_count_write`` counts. Then, for every set, the identity again, since what
        the hook read may have voided it, and an approved call's stale identity
        (``identity_stale``). Last, the call's age."""
        if not (self._worker_io or self._framing):
            self._worker._driver.before_write(self, form)
        # What the hook read may have voided the identity (a meter's power-on bit).
        self._check_identity(form, "set")
        self._check_identity_kept(form)
        self._check_age(text, entry_id, args)

    def _check_age(self, text: str, entry_id: str, args: Mapping | None) -> None:
        """Right before a write: refuse one of a call that a stop has overtaken, or that
        a turn-off waits behind, such as the service timer's, which makes no call stale.
        Never clean-up, recovery, the worker's own set-up, what frames the sequence, or
        a write that takes energy away (``taking_energy_away``). A note says what the
        call had already sent.

        A link that waits by itself before it sends looks once more after that
        (``Transport``'s ``last_look``), so a stop accepted meanwhile is in time too."""
        self._look = None
        exempt = (
            self._cleaning
            or self._recovering
            or self._worker_io
            or self._framing
            or (entry_id in self._taking_away and args and not any(args.values()))
        )
        self._takes_time = bool(exempt)
        if exempt or not self._item.stale_after_stop:
            return
        self._look_for_stop(text, entry_id, args)

        def look_again() -> None:
            self._look_for_stop(text, entry_id, args)
            self._send_wall = self._worker._wall()  # it begins now, after the wait

        self._look = look_again

    def _look_for_stop(self, text: str, entry_id: str, args: Mapping | None) -> None:
        # The queue first: that takes the lock under which a stop is accepted.
        waiting = self._worker._turn_off_waiting()
        if self._worker._overtaken(self._item):
            why, then = STOP_RAN, ""
        elif waiting:
            why = f"a turn-off was waiting ({waiting})"
            then = f"; once it has finished, check {self.unit.name}_status first"
        else:
            return
        with suppress(ValueError):  # ``optional_io``'s list is of what went out
            (self._optional or []).remove((entry_id, args))
        refusal = self._gave_way = Refused(f"{why}, so {text} wasn't sent{then}")
        self._first_refused = self._writes_at_commit == len(self._writes)
        if sent := self._writes:
            what = ", ".join(sent) if len(sent) <= 4 else f"{len(sent)} settings"
            refusal.add_note(f"Sent before that: {what}")
        raise refusal

    def _check_identity_kept(self, form: Form) -> None:
        """An approved call (route prompt or arming) whose identity was lost during
        its sequence, any way (``identity_stale``, an ``*IDN?`` reply refused by the
        driver or the instrument, a lost connection), writes nothing more, even
        once it matches again: such a call never reopens (``_stale``), so it is never
        carried onto what is in effect a new connection. Clean-up isn't refused."""
        if (
            self.authority.route not in ("prompt", "arming")
            or self._cleaning
            or self._stage != "sequence"
            or self._losses_at_sequence is None
            or self._worker._identity_losses == self._losses_at_sequence
        ):
            return
        why = self._identity_voided or "it was lost"
        raise Refused(
            f"{form.wire} wasn't sent: {self.unit.name}'s identity went stale during"
            f" this approved call ({why}), so it writes nothing more; a new call may"
        )

    def _read(
        self,
        entry_id: str,
        text: str,
        form: Form,
        deadline_s: float | None = None,
        args: Mapping | None = None,
    ) -> str:
        """Send a query and read its reply (``deadline_s`` as for ``query``). An
        ``*IDN?`` read that fails once sent, however it fails, leaves the connection
        unidentified: there is no reply to accept. One whose deadline passed before
        it was sent (NotSent: nothing went out) leaves the identity as it
        was, so clean-up can still return the instrument to local."""
        try:
            reply = self._transact(
                text,
                kind="query",
                form=form,
                expect=_reply(form),
                deadline_s=deadline_s,
            )
        except NotSent:
            raise
        except BaseException:
            if entry_id == IDN_ENTRY:
                self._worker._unidentify()
            raise
        assert reply is not None
        return self._query_reply(entry_id, reply, args)

    def _query_reply(
        self, entry_id: str, reply: bytes, args: Mapping | None = None
    ) -> str:
        text = reply.decode("latin-1")
        self.asked = args or {}
        if entry_id == IDN_ENTRY:
            self._worker._observe_identity(self, text)
        self._worker._driver.observe_reply(self, entry_id, text)
        return text

    @contextmanager
    def cleanup(self) -> Iterator[None]:
        """Clean-up steps, such as returning to local and collecting errors.

        Inside it only PASSIVE and CONFIGURE forms are sent, ``direct`` and ``commit``
        are refused, and once the sequence's deadline has passed, commands get a window
        of ``CLEANUP_S`` from the first one sent after it (one window per sequence). On
        a poisoned transport it sends nothing and ends quietly at its first command,
        with a note, so it doesn't hide the error that poisoned it.
        """
        self._cleaning += 1
        try:
            yield
        except _SkippedCleanup:
            self._notes.append(
                "clean-up skipped: the transport needs recovery after ambiguous I/O"
            )
        finally:
            self._cleaning -= 1

    @property
    def wrote(self) -> bool:
        """Whether a write of the caller's may have reached the instrument in this
        sequence (``_count_write``): a refusal after one can't say nothing
        changed."""
        return self._wrote

    @property
    def unsent(self) -> bool:
        """Whether this call sent nothing after its commit but what takes energy away,
        because a stop refused its first write, so its outcome is known: failed. False
        after a lost reply or device, and for a raise."""
        return self._first_refused and not self._fault_after_commit

    @contextmanager
    def report_writes_on_error(self) -> Iterator[None]:
        """On failure name the caller's settings sent in this block. Opt in only
        for short, public commands. A returned send doesn't establish acceptance."""
        if self._reporting:
            raise RuntimeError("write reporting is already active")
        self._reporting, start = True, len(self._writes)
        try:
            yield
        except Exception as error:
            sent = self._writes[start:]
            if sent and error is not self._gave_way:  # which says so itself
                error.add_note("Settings sent before the failure: " + ", ".join(sent))
            raise
        finally:
            self._reporting = False

    @property
    def cleaning(self) -> bool:
        """Whether a ``cleanup()`` block is open: its writes put things back, so a
        hook that stops the caller's writes once a cancel is known lets them go."""
        return self._cleaning > 0

    def check_cancelled(self) -> None:
        """Raise Cancelled if the caller has gone and the sequence hasn't committed."""
        with self._item.lock:
            if self._item.state is _ItemState.CANCELLED:
                raise Cancelled()

    def record_change(self, kind: Literal["limits_lower"], detail: dict) -> str:
        """Sync an unmarked change. It gives no authority to send a live command."""
        if kind != "limits_lower" or detail.get("kind") != kind:
            raise ValueError("unexpected change kind")
        if self._change_id is not None or self.op_id is not None:
            raise Refused("this call already has an intent")
        journal = self._worker._journal
        op_id = journal.new_op_id()
        try:
            journal.intent(
                op_id,
                session=self.authority.session,
                label=self.authority.label,
                unit=self.unit.name,
                generation=self.unit.generation,
                effect=Effect.CONFIGURE,
                route="none",
                grant_id=None,
                channels=sorted(detail["after"]),
                values={},
                detail=detail,
                tool=self._item.label,
            )
        except JournalError as e:
            reason = f"couldn't journal the intent: {e}"
            self._worker._journal_failed(op_id, reason)
            raise Refused(reason) from e
        self._change_id = op_id
        return op_id

    def record_outcome(
        self, op_id: str, status: Literal["done", "failed", "unknown"], detail: dict
    ) -> None:
        """Finish only a record_change intent. The worker owns committed outcomes."""
        if self._change_id is None or op_id != self._change_id:
            raise ValueError("no matching change intent")
        self._change_id = None
        try:
            self._worker._journal.outcome(op_id, status, detail)
        except JournalError as e:
            message = f"couldn't journal the outcome of {op_id}: {e}"
            log.error("%s: %s", self.unit.name, message)
            self.note(message)

    def commit(
        self,
        effect: Effect,
        detail: dict,
        values: dict[str, ChannelLimit | LevelRange],
        *,
        timer_s: float | str | None = None,
    ) -> str:
        """The point of no return; returns the op ID. ``values`` are the final values
        per channel: per field, the larger of the stated value and what the instrument
        will hold. A generator's are its signed range (``LevelRange``), the low
        and high every state it leaves lies within. ``timer_s`` is the output timer
        the call arms, if it has one: an armed call's must end within its grant
        (ruling R76, D2(a)), and "none" (a call that turns its timer off) no grant
        allows.

        It runs ``authorize`` under the item's lock, which a cancelling caller on the
        event loop waits for: ``authorize`` must not wait on the event loop. The
        intent is synced outside that lock, and the checks, ``authorize`` included,
        run again after it (final review F4): a refusal then journals the intent's
        outcome as failed, with nothing sent.
        """
        return self._worker._commit(self, effect, detail, values, timer_s)

    def commit_limits(
        self,
        before: Mapping[str, ChannelPolicy],
        after: Mapping[str, ChannelPolicy],
        detail: dict,
        *,
        recheck: Callable[[], str | None],
    ) -> str:
        """A raise of the unit's limits: the point of no return of the commit
        gate's raise branch; returns the op ID. ``before`` is the policy in force
        and ``after`` the raised one, each channel complete; ``detail`` is the rest
        of the intent's detail (the caps read, the reason, the wiring and the
        prepared candidate's hashes), to which the gate adds the kind and both
        policies as JSON.

        In order, as ``commit`` does, with no I/O under the item's lock:

        1. Under the lock, every check ``commit`` runs, with ``authorize_limits``
           in place of ``authorize``: only Claude Code's prompt approves a raise.
        2. The ``limits_raise`` intent (ENERGIZE, no final values), synced.
        3. ``recheck()``, outside the lock: the tool re-reads identity, the policy
           in force and each affected channel's off verdict and cap. A reason it
           returns refuses, as anything it raises does.
        4. Under the lock again, every check again, ``authorize_limits`` included,
           and the same connection. Only then is the raise committed.

        A refusal at 3 or 4 journals the intent's outcome as failed (``refused
        after the intent was written; the raise was never applied``: the recheck's
        reads may have been sent, the raise wasn't), and raises.
        """
        return self._worker._commit_limits(self, before, after, detail, recheck)

    def set_outcome(self, status: Status, detail: dict | None = None) -> None:
        """The outcome to journal if the sequence returns normally after its commit.
        Ambiguous I/O or a lost device after the commit makes it ``unknown`` instead."""
        if status not in STATUSES:
            raise ValueError(
                f"an outcome is one of {', '.join(STATUSES)}, not {status!r}"
            )
        self._outcome = (status, {} if detail is None else detail)

    def note(self, text: str, *, once: bool = False) -> None:
        """With ``once``, not if this call has said it already."""
        if not (once and text in self._notes):
            self._notes.append(text)

    @property
    def safe_epoch(self) -> int:
        """The instrument's count of stops as this call was made. A cover is stamped
        with it, so a stop accepted since, even before the commit returned, ends it."""
        return self._item.safe_epoch

    # Helpers

    @contextmanager
    def _as_worker(self) -> Iterator[None]:
        """The worker's own connection set-up (identity and on_connect) inside an
        item: audited as the worker's, like start-up's commands, and not counted as
        the caller's writes, so it doesn't extend the caller's lease."""
        self._worker_io += 1
        try:
            yield
        finally:
            self._worker_io -= 1

    @property
    def _model(self) -> str:
        return self._worker._catalog.model

    def _entry(self, entry_id: str, *, refuse: bool = False) -> Entry | None:
        try:
            return self._worker._catalog.entry(entry_id)
        except KeyError:
            if refuse:
                return None
            raise ValueError(
                f"{self._model}'s catalog has no entry {entry_id!r}"
            ) from None

    def _form(self, entry_id: str, kind: Literal["set", "query"]) -> Form:
        form = getattr(self._entry(entry_id), kind)
        if form is None:
            raise ValueError(f"{entry_id} has no {kind} form")
        return form

    def _check_cleanup(self, form: Form) -> None:
        if self._cleaning and form.effect not in (Effect.PASSIVE, Effect.CONFIGURE):
            raise Refused(
                f"{form.wire} is {form.effect.name}: clean-up sends only PASSIVE or"
                " CONFIGURE forms"
            )

    def _check_not_framed(self, form: Form) -> None:
        """No ENERGIZE or DESTRUCTIVE form inside ``framing()``: what a framing sends
        isn't counted as the caller's write, and the call's last counted write dates
        its stimulus, so that write is always counted."""
        if self._framing and form.effect in MARKED_EFFECTS:
            raise Refused(
                f"{form.wire} is {form.effect.name}: what a framing sends isn't the"
                " caller's write, so it never sends one"
            )

    def _check_identity(self, form: Form, kind: Literal["set", "query"]) -> None:
        """Until the connection is identified, only the identity query goes out: a
        query that is harmless on one instrument can change another, or go
        unanswered there (Design 5.2). The transport's own clear isn't a form, and
        ``clear`` sends it. Identified means an ``*IDN?`` reply accepted on this
        connection (the identity record), and in the worker's own identify,
        identify's return confirmed against it (``_confirm_identity``). That holds on
        every route: a bench_safe item whose identity is delegated goes to the
        driver's emergency_off, which identifies the device first."""
        if self._worker._identified and self.unit.identity is not None:
            return
        # In a stop of one that's known by its cable the OFF goes first, and the first
        # question behind it finds out who it is (``_know_who``). Its form is the ON's too,
        # which the driver's ``check_wire`` refuses in a stop. No setting goes out.
        by_cable = self._ask_after and self._worker._by_cable
        # What puts it in remote may go in front of that OFF, or between two questions.
        between = self._worker_io and self.asked_for
        if form is self._worker._remote and (by_cable or between):
            return
        asks = kind == "query" and self._set_sent
        if by_cable and (form.effect in MARKED_EFFECTS or asks):
            return
        if kind == "query" and self._identity_form(form):
            return
        raise Refused(
            f"{form.wire} wasn't sent: {self.unit.name}'s identity hasn't been checked"
            " on this connection"
        )

    def _identity_form(self, form: Form) -> bool:
        """Whether ``form`` is the catalog's identity query (``*IDN?``)."""
        try:
            return form is self._worker._catalog.entry(IDN_ENTRY).query
        except KeyError:
            return False

    def _check_verified(self, form: Form, text: str, entry_id: str) -> None:
        """A query, or a set form that answers, goes out only once the bench has
        verified it, where the catalog requires that: a blank record isn't one. A
        form verified per profile is judged by ``text``, as rendered, against this
        unit's identified profile (``UnitState.profile``); before one is known only
        the identity query goes, on any profile's record.

        A manual's page counts too, for the identity query before anyone has answered it
        and for a model that nobody has confirmed (``InstrumentWorker.unconfirmed``)."""
        first = entry_id == IDN_ENTRY and self.unit.identity is None
        manual = first or self._worker.unconfirmed
        unverified = partial(self._worker._catalog.unverified, manual=manual)
        reason = unverified(
            form, text, self.unit.profile, any_profile=entry_id == IDN_ENTRY
        )
        if reason is not None:
            raise Refused(reason)

    def _check_set_cited(self, form: Form, text: str, entry_id: str) -> None:
        """A set goes to a model that nobody has confirmed only with its manual's page
        or a bench record. Any other model's sets need neither."""
        if self._worker.unconfirmed:
            self._check_verified(form, text, entry_id)

    def _check_not_identity(self, entry_id: str) -> None:
        """The identity entry is read only with ``query``, where the driver observes
        every identity reply."""
        from beamfind.instruments.base import IDN_ENTRY  # base imports this module

        if entry_id == IDN_ENTRY:
            raise Refused(
                f"{entry_id} is read only with query, where the driver observes every"
                " identity reply"
            )

    def _render(self, form: Form, args: dict | None) -> str:
        """The text to send for ``form`` with ``args``. The driver checks it first
        (``check_wire``: every command passes here, whoever sends it), then a
        FORBIDDEN form is refused, then ``render`` checks the arguments."""
        self._worker._driver.check_wire(form, args or {})
        if form.effect is Effect.FORBIDDEN:
            raise Refused(f"{form.wire} is forbidden")
        try:
            return render(form, args or {})
        except CommandRefused as e:
            # A catalog's reason names a unit's tool as <unit>_... (for_unit); a
            # refusal of an argument is shown as it is.
            reason = for_unit(e.reason, self.unit.name) if e.catalog else e.reason
            raise Refused(reason) from e

    def _set_reply(self, form: Form) -> ReplyContract | None:
        """What a set reads after it is sent: the prompt, on a transport whose every
        line gets one (its ``prompt_dialect``, as a serial meter's link has), within
        the form's read limits; else nothing, as a USBTMC set reads nothing."""
        if getattr(self.transport, "prompt_dialect", False) is True:
            return ReplyContract(ReplyKind.PROMPT, form.max_bytes, form.deadline_s)
        return None

    def _usable(self, text: str) -> Transport:
        """The open transport, for ``text``. Nothing goes out once the sequence or the
        call has ended, nor on a transport that needs recovery."""
        if self._closed:
            raise RuntimeError(f"the sequence has ended; {text!r} wasn't sent")
        if self._ended is not None:
            if self._cleaning:
                raise _SkippedCleanup(f"{text!r} wasn't sent")
            raise Refused(self._ended)
        transport = self.transport
        if transport is None:
            raise TransportError(f"the transport isn't open; {text!r} wasn't sent")
        if transport.poisoned:  # nothing is sent, so nothing is audited
            if self._cleaning:
                raise _SkippedCleanup(f"{text!r} wasn't sent")
            raise TransportError(
                "the transport needs recovery after ambiguous I/O;"
                f" {text!r} wasn't sent"
            )
        return transport

    def _transact(
        self,
        payload: str | bytes,
        *,
        kind: Literal["set", "query", "request"],
        form: Form,
        expect: ReplyContract | None,
        deadline_s: float | None = None,
        block_header: str | None = None,
    ) -> bytes | None:
        """Send rendered text or a block after its rendered header. Read the reply
        ``expect`` describes, if any, with ``deadline_s`` in place of its read
        deadline if given; audit it once either way. ``kind`` is what it is: a set
        (``send``, a direct set), a query, or a request (a set form that answers).
        Only a set counts as the caller's write (``_count_write``).

        A prompt (a serial meter's line) bounds the send and the read by one line
        deadline: the earlier of the sequence's and the read deadline from now.
        Every other reply keeps the sequence's deadline for both. A set read to its
        prompt counts once it was carried out (``=>``), or once the reply was lost
        (ambiguous: it may have run); one the instrument refused (``?>`` or ``!>``:
        InstrumentRefused, not carried out) doesn't count, isn't a fault, and leaves
        the link usable."""
        if kind == "query" and self._set_sent:
            self._know_who()
        look, self._look = self._look, None
        takes_time, self._takes_time = self._takes_time, False
        # Keep the bytes out of every diagnostic, including the command in
        # flight, partial-write reports and failures before the send.
        if isinstance(payload, bytes):
            if not form.block_arg or block_header is None:
                raise Refused("binary data needs a rendered block form")
            digest = hashlib.sha256(payload).hexdigest()
            text = f"{block_header} <{len(payload)} bytes, sha256={digest}>"
        else:
            text = payload
        transport = self._usable(text)
        if isinstance(payload, bytes):
            send = getattr(transport, "send_bytes", None)
            if send is None:
                raise Refused("this transport cannot send binary blocks")
            separator = "," if " " in block_header else " "
            message = (block_header + separator).encode("ascii") + format_block(payload)
        else:
            send = transport.send
            message = payload
        send_by = deadline = self._io_deadline(text)
        short = self._worker._short_sends
        if (
            (kind == "set" or short or getattr(transport, "own_port", False))
            and isinstance(payload, str)
            and (self._worker._networked or short)
            and self._worker._output_bearing
            and not takes_time
            and self.authority.route != "safe"
        ):
            most = NETWORK_SET_S if kind == "set" else NETWORK_ASK_S
            send_by = min(deadline, self._worker._clock() + most)
        self._tell_if_stop(transport)
        contract = expect
        if contract is not None and deadline_s is not None:
            contract = replace(contract, deadline_s=deadline_s)
        if contract is not None and contract.kind is ReplyKind.PROMPT:
            deadline = min(deadline, self._worker._clock() + contract.deadline_s)
        if kind == "set" and not (
            # The hand-back only gives the panel back.
            self._worker_io or self._framing or self.authority is HAND_BACK
        ):
            self.unit.changed += 1
            self._own_changes += 1
        self._sent, skipped = True, self._skip_errors
        self._skip_errors = False
        # One that never leaves mustn't hide the command that was lost before it on this
        # connection.
        lost, self._in_flight = None if self._reopened else self._in_flight, text
        self._send_wall = self._worker._wall()
        if look is not None and hasattr(transport, "last_look"):
            transport.last_look = look  # last, since only ``send`` takes it out
        try:
            send(message, min(send_by, deadline))
            self._sends_returned += 1
        except DeadlineExceeded as error:
            self._in_flight = None
            if not self._reporting:
                raise
            raise DeadlineExceeded(
                f"deadline passed before sending {text!r}"
            ) from error
        except NotSent:
            self._in_flight = lost
            if self._optional:  # ``optional_io``'s list is of what went out
                self._optional.pop()
            raise
        except Refused:  # from ``last_look``: as if this had never been called
            self._in_flight, self._skip_errors = lost, skipped
            raise
        except BaseException as e:
            self._note_fault(e)
            if getattr(e, "write_not_started", False):
                self._in_flight = lost or text
            else:
                self._count_write(kind, text, uncertain=True)
                self._audit(text, None, [_describe(e)])
            raise
        self._set_sent |= kind == "set"
        if contract is None:
            self._count_write(kind, text)
            self._in_flight = None
            self._audit(text, None, [])
            return None
        try:
            reply = transport.receive(contract, deadline)
            self.unit.silent = False
            if text != IDENTITY or not getattr(transport, "asks_adapter", False):
                self.unit.last_answered = self._worker._wall()
        except InstrumentRefused as e:
            self._in_flight = None
            self._audit(text, None, [_describe(e)])
            raise
        except BaseException as e:
            self._note_fault(e)
            self._count_write(kind, text, uncertain=True)
            self._audit(text, None, [_describe(e)])
            raise
        self._count_write(kind, text)
        self._in_flight = None
        self._audit(text, reply, [])
        return self._in_step(form, text, reply)

    def _tell_if_stop(self, transport: Transport) -> None:
        """On a shared bus a stop goes on trying while it's in use, and nothing else."""
        if hasattr(transport, "waits_for_bus"):
            transport.waits_for_bus = self.authority.route == "safe"
            transport.stop_waits = self._worker._turn_off_waiting

    def _know_who(self) -> None:
        """In a stop that sent its OFF first: before anything is read, ask who is there. A
        wrong answer, or none, counts as a lost reply. What another one would read says
        nothing of the one before, so the stop ends there, and the next one counts."""
        if self._ask_after:
            self._ask_after = False
            try:
                self._worker._identify(self)
            except Exception as error:
                if self._worker._refused_reply is None:
                    raise
                self.poison(f"after the stop it didn't say who it is: {error}")
            self._worker._answered_after_stop()
        if self._changed:
            from beamfind.instruments.base import ToolError

            what, self._changed = self._changed, ""
            raise ToolError(
                f"{what} OFF went to the new one, and nothing was read",
                unit=self.unit.name,
                next_step="Stop it once more, to read that it's off.",
            )

    def _count_write(
        self,
        kind: Literal["set", "query", "request"],
        text: str,
        *,
        uncertain: bool = False,
    ) -> None:
        """A set counts as the caller's write, unless the worker sent it or a
        framing did; a query or a request never does. The
        last one counted dates the call's stimulus: the moment its send began, for
        every call. An energizing write always counts (``_check_not_framed``), so
        the stimulus is never dated before it, and a stray trigger between a call's
        preparation writes and that write comes before it."""
        if kind == "set" and not (self._worker_io or self._framing):
            self._wrote = True
            self._sets += 1
            self._write_wall = self._send_wall
            if not uncertain:
                self._writes.append(text)
            elif self._reporting:
                self.note(f"Delivery uncertain: {text}")

    def _note_fault(self, error: BaseException) -> None:
        """Remember the first lost device and the first ambiguous I/O, and whether
        either came after the commit."""
        if isinstance(error, DeviceGone):
            if self._gone is None:
                self._gone = error
        elif isinstance(error, AmbiguousIO):
            if self._ambiguous is None:
                self._ambiguous = error
        else:
            return
        if self.op_id is not None:
            self._fault_after_commit = True

    def _io_deadline(self, text: str) -> float:
        """The deadline for a command: the sequence's, or after it, clean-up's window."""
        now = self._worker._clock()
        if now < self.deadline:
            return self.deadline
        if not self._cleaning:
            raise DeadlineExceeded(f"the deadline passed before {text!r}")
        if self._window is None:
            self._window = now + CLEANUP_S
        if now >= self._window:
            raise DeadlineExceeded(
                f"the clean-up window passed before sending {text!r}"
            )
        return self._window

    def _audit(self, text: str, reply: bytes | None, errors: list[str]) -> None:
        """Audit a command; a failure is a note and a log line, never an exception,
        so the sequence's clean-up still runs. Every command sent, and only those,
        is audited, once: this is where the last one sent is kept."""
        self._last_sent = text
        try:
            self._worker._journal.audit(
                None if self._worker_io else self.authority.session,
                self.unit.name,
                text,
                reply,
                errors,
                op_id=self.op_id,
            )
        except JournalError as e:
            message = f"the audit log couldn't record {text!r}: {e}"
            log.error("%s: %s", self.unit.name, message)
            self._notes.append(message)


class InstrumentWorker:
    """One unit's thread and priority queue. See the module docstring."""

    def __init__(
        self,
        unit: UnitConfig,
        driver: Driver,
        open_transport: Callable[[], Transport],
        catalog: Catalog,
        journal: Journal,
        *,
        # (authority, unit, *, label)
        admit: Callable[..., None],
        # (authority, unit, generation, effect, values, *, timer_s)
        authorize: Callable[..., None],
        # (authority, unit, wrote, *, label, stimulus_wall)
        finished: Callable[..., None],
        on_generation: Callable[[str, int], None],
        on_unreachable: Callable[[str, Health], None] = lambda unit, health: None,
        drain_turn_offs: bool = False,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        kernel_log: Callable[[str, float], list[str]] = kernel_lines,
        hold: Callable[[str], Hold] = lambda unit: "free",
        on_taken_back: Callable[[str, str], list[dict]] = lambda unit, detail: [],
        hand_back_poll_s: float | None = None,
        try_hold: Callable[[str, float], Hold | None] | None = None,
        wall: Callable[[], float] = time.time,
        usb: UsbAccess | None = None,
        bench_frozen: Callable[[], bool] = lambda: False,
        frozen_limit_units: Callable[
            [], tuple[UnitConfig, UnitConfig] | None
        ] = lambda: None,
        frozen_notice: Callable[[], str | None] = lambda: None,
        # (authority, unit, generation, before, after): without one, every raise
        # is refused.
        authorize_limits: Callable[..., None] | None = None,
        # Around the open of the device on a USB path, which setup may be asking.
        device_lock: Callable[
            [str | None], AbstractContextManager[None]
        ] = lambda usb_path: nullcontext(),
        # Every instrument behind the same network adapter, this one too.
        behind_adapter: Callable[[], list[str]] = list,
    ) -> None:
        self.unit = unit
        self.behind_adapter = behind_adapter
        self.state = UnitState(name=unit.name)
        self.draining = False
        self._marks = 0  # how many results it has marked (``_mark``)
        self._called_at = -math.inf  # when a session last called it, on ``_clock``
        self._driver = driver
        self._by_cable = getattr(driver, "known_by_its_cable", False)
        sequence = getattr(driver, "identity_sequence", None)
        remote = None if sequence is None else sequence.remote
        self._remote = None if remote is None else catalog.entry(remote).set
        self._open_transport = open_transport
        self._device_lock = device_lock
        self._catalog = catalog
        self._journal = journal
        self._left_noted: dict[str, dict] = {}  # what the newest ``left_on`` mark says
        self._admit = admit
        self._authorize = authorize
        self._authorize_limits = (
            _no_limits_raise if authorize_limits is None else authorize_limits
        )
        self._finished = finished
        self._on_generation = on_generation
        self._on_unreachable = on_unreachable
        self._drain_turn_offs = drain_turn_offs
        self._bench_frozen = bench_frozen
        self._frozen_limit_units = frozen_limit_units
        self._frozen_notice = frozen_notice
        self._clock = clock
        self._sleep = sleep
        # The wall clock that dates each call's stimulus (``finished``): the App's.
        self._wall = wall
        self._kernel_log = kernel_log
        if hand_back_poll_s is not None and not (
            isinstance(hand_back_poll_s, (int, float))
            and math.isfinite(hand_back_poll_s)
            and hand_back_poll_s > 0
        ):
            raise ValueError(
                "hand_back_poll_s is None or a positive number of seconds, not"
                f" {hand_back_poll_s!r}"
            )
        self._hold = hold
        # hold waiting at most the given seconds: None if it can't tell by then (the
        # App's, when another thread holds the leases' lock). Without one, hold is
        # asked.
        self._try_hold = try_hold
        self._on_taken_back = on_taken_back
        self._hand_back_poll_s = hand_back_poll_s
        self._transport: Transport | None = None
        # The open connection: whether identify has passed on it, and whether
        # on_connect has run; and the generation whose notes for its first result
        # were queued (``_accepted``). The worker thread alone changes them.
        self._identified = False
        self._on_connect_done = False
        self._reidentify_after: str | None = None
        self._notes_queued: int | None = None
        # How many times an identity was lost (``_unidentify``), on any connection.
        self._identity_losses = 0
        # The last identity accepted on any connection (``unconfirmed``).
        self._last_identity: Identity | None = None
        self._identity_reply: str | None = None  # and its *IDN? reply
        # Why the address behind an adapter isn't asked *IDN? again, if it isn't.
        self._asked_in_vain: Callable[[], Exception] | None = None
        self._refused_reply: str | None = None  # the last *IDN? reply not accepted
        # Whether one that is asked at each call, whose link was let go, has to say again
        # who it is.
        self._ask_first = False
        # The last device node and USB path seen, for reports while it's absent; and
        # when the device last answered without a fault (wall time).
        self._node: str | None = None
        self._usb_path: str | None = None
        self._networked = False  # as the last transport said
        self._last_good_wall: float | None = None
        self._startup_queued = False
        self._startup_waited = False
        # The standing notice that on_connect hasn't completed on this connection.
        self._connect_notice: str | None = None
        self._queue: queue.PriorityQueue[tuple[int, int, _Item | None]] = (
            queue.PriorityQueue()
        )
        # Guards state.queued, state.safe_epoch, state.busy*, state.generation, the
        # health fields, draining and the fields below. Lock order: an item's lock,
        # then this one; never the reverse.
        self._lock = threading.Lock()
        self._seq = 0
        self._pending: set[_Item] = set()  # submitted, not yet dequeued
        self._current: _Item | None = None
        self._thread: threading.Thread | None = None
        self._stop_queued = False
        # Remote while held: whether a hand-back item is queued, and whether the
        # driver has recorded a remote mode since this start. A driver that never
        # records one (it has no remote mode to leave, or never enters it) is never
        # handed back.
        self._hand_back_pending = False
        self._remote_tracked = False
        # Background items' schedules, by key (``schedule_background``), and the
        # ones the worker dropped, with why, whose on_drop its thread calls next
        # (``_report_drops``).
        self._background: dict[str, _Background] = {}
        self._drops: list[tuple[_Background, str]] = []
        # Takeovers recorded on this unit (``_takeover_notice``): bench_reclaim reads
        # the count before its save, and ``reclaimed`` withdraws the notice only if
        # it hasn't moved (backlog 1; final review F11).
        self._takeovers = 0
        # The ``why`` of the takeover last recorded (``_takeover_notice``), None for
        # one at the panel; a write's refusal gives it (``takeover_why``; backlog
        # 3's review, Minor 2). ``reclaimed`` clears it with the notice.
        self._takeover_why: str | None = None
        # Set as a takeover is recorded: the first item that writes once the unit
        # isn't taken back runs on_connect again first (``_prepare``; revision 3.6,
        # final review F12).
        self._recheck_due = False
        # Set when the worker thread takes stop()'s marker: no more queued work.
        self._stopped = False
        self._exited = threading.Event()
        # Why the last stop() returned False, in words for the service log and the
        # daemon's exit (Task 22); None after a stop() that returned True.
        self.unfinished: str | None = None
        # A quarantine on a unit that leaves it by re-enumeration (the driver's
        # quarantine_exit): what recovers it, or None for any other unit; the USB
        # access that uses (``SysfsUsb``, a simulated device's ``SimUsb``, or None
        # without any); and the incident under way, if any, which the worker thread
        # replaces under the lock.
        self._recovery: HangRecovery | None = None
        if driver.quarantine_exit == "reenumeration":
            from beamfind.scope.incident import HangRecovery  # it imports this module

            self._recovery = HangRecovery(self)
        self._usb = usb
        self._incident: QuarantineIncident | None = None
        # Whether the unit has outputs: only then do refusals and notices say that
        # turning them off still works (Task 8).
        self._output_bearing = driver.output_bearing
        self._short_sends = getattr(driver, "short_sends", False) is True
        self._asked_each_call = self._output_bearing or getattr(
            driver, "asked_each_call", False
        )
        # Whether the driver has every transport to it barred from a clear.
        self._barred = getattr(driver, "no_class_requests", None) is not None
        # Or says itself that a lost reply takes a new connection.
        self._barred |= getattr(driver, "reopens_after_lost_reply", False) is True
        # Whether the running stop opened the link again after a fault, or gave up on it.
        # What it reads is shown, but ends no timer (``TimerBook.in_doubt``). Once one such
        # stop has read every output, the link has proved itself for the next.
        self.link_remade = False
        self._link_proved = False
        # The outputs whose service timer is pending or due, in words; the App sets it.
        self.standing_timers: Callable[[], str] = lambda: ""
        # Why every call but bench_safe's is refused (``refuse_calls``), if it is.
        self._refusal: str | None = None

    @property
    def unconfirmed(self) -> bool:
        """Whether the instrument's commands come from its manual, and nobody has
        confirmed them on its model and firmware (``Identity.unconfirmed``). The last
        identity accepted says so, also once its connection is lost, and the next one
        decides anew. Before the first, it's any instrument whose driver has such a
        model."""
        identity = self._last_identity
        if identity is not None:
            return identity.unconfirmed
        return any(row.from_manual for row in type(self._driver).models)

    @property
    def _reopens(self) -> bool:
        """Whether nothing is sent after a lost reply until the link is opened again, for
        a stop if it has outputs (``_identify_for_stop``): an instrument that nobody has
        confirmed, one with outputs whose driver bars the clear or says so itself
        (``Driver.reopens_after_lost_reply``), and any on a network,
        whose transport has none, since then no recovery or stop of the driver's own could
        go on. The last two don't go by the firmware, so a model that gets confirmed
        keeps its way back."""
        barred = self._output_bearing and self._barred
        return self.unconfirmed or barred or self._networked

    @property
    def _accepted_by_user(self) -> bool:
        """Whether the user accepts the instrument's commands as they are."""
        return self.unit.unconfirmed or not self.unconfirmed

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                raise RuntimeError(f"{self.unit.name}'s worker has already started")
            self._thread = threading.Thread(
                target=self._run, name=f"worker-{self.unit.name}", daemon=True
            )
        self._thread.start()

    def initialize(self) -> None:
        """Queue start-up ahead of every other item, bench_safe's included, and return
        at once. Start-up opens and identifies the unit, runs ``on_connect`` and takes
        a snapshot; the health is INITIALIZING until it ends. It is the worker's own
        item: it claims no lease, so another session's lease never blocks its
        protective writes. App.start calls it once (Task 18)."""
        with self._lock:
            if self._startup_queued:
                raise RuntimeError(f"{self.unit.name}'s start-up is already queued")
            if self.draining:
                raise UnitUnavailable(f"{self.unit.name}: {RESTARTING}", self.state)
            self._startup_queued = True
            item = _Item(
                fn=self._startup,
                label="start-up",
                authority=STARTUP,
                writes=False,
                deadline_s=OWN_ITEM_S,
                priority=Priority.SAFE,
                allow_unhealthy=False,
                safe_epoch=self.state.safe_epoch,
                loop=None,
                future=None,
                startup=True,
                only_reads_outputs=True,
            )
            self._seq += 1
            self._pending.add(item)
            self.state.queued += 1
            if self.state.health not in (Health.QUARANTINED, Health.WEDGED):
                # Not journaled: this runs on the caller's thread, the event loop.
                self._apply_health(
                    Health.INITIALIZING, "start-up: opening and identifying it"
                )
            self._queue.put((_STARTUP_PRIORITY, self._seq, item))

    def called_within(self, seconds: float) -> bool:
        """Whether a session's call ran on it, or waited, that lately."""
        return self._clock() - self._called_at < seconds

    async def ensure_identified(self, authority: Authority = IDENTIFY) -> int:
        """Open and identify the unit if it isn't (with ``on_connect``, as for any
        call), and return its connection generation. It writes nothing of its own
        (bench_arm, Task 19)."""
        return await self.submit(
            self._generation,
            label=authority.label,
            authority=authority,
            writes=False,
            deadline_s=OWN_ITEM_S,
            only_reads_outputs=True,
        )

    async def submit[T](
        self,
        fn: Callable[[SequenceContext], T],
        *,
        label: str,
        authority: Authority,
        writes: bool,
        deadline_s: float,
        priority: Priority = Priority.NORMAL,
        allow_unhealthy: bool = False,
        overtakes: bool = False,
        outlives_stops: bool = False,
        only_reads_outputs: bool = False,
    ) -> T:
        """Queue ``fn`` and wait for its result. If this wait is cancelled before the
        sequence commits, the sequence is skipped or stopped; after, it runs on.
        A sessionless safe item runs on through a drain even if its wait ends. Its
        commit is refused after any stop accepted since the call was received
        (``authority.safe_epochs``), or, without that, since now, and so is an earlier
        write on an instrument with outputs, unless it ``outlives_stops`` (a limits
        lower). An instrument's own stop ``overtakes``: the count moves as it is queued.
        A call that ``only_reads_outputs`` goes to an instrument whose commands the user
        hasn't accepted, as a stop does and nothing else (``_check_accepted``).

        A quarantined unit refuses every call but a bench_safe item's, which passes
        ``allow_unhealthy=True`` (ledger ruling R1). A unit told to refuse its calls
        (``refuse_calls``) refuses every call but those of route ``"safe"``,
        bench_safe's, whatever ``allow_unhealthy`` says. One that leaves a
        quarantine by re-enumeration takes every call, and its worker refuses each
        unless it finds a reset USB link to probe and the probe passes
        (``_check_health``). While the worker drains,
        only bench_safe's items (route ``"safe"``) are taken, until stop()'s marker
        leaves the queue: turning off is never blocked by a condition that isn't a
        safety problem (ruling R36).
        """
        if type(writes) is not bool:
            raise TypeError(f"writes must be True or False, not {writes!r}")
        if not isinstance(authority, Authority):
            raise TypeError(f"authority must be an Authority, not {authority!r}")
        if not (math.isfinite(deadline_s) and deadline_s > 0):
            raise ValueError(
                f"the deadline must be a positive number of seconds, not {deadline_s!r}"
            )
        if allow_unhealthy and authority.route != "safe":
            raise ValueError(
                "allow_unhealthy is only for a stop's items, whose route is 'safe'"
            )
        loop = asyncio.get_running_loop()
        received = (authority.safe_epochs or {}).get(self.unit.name)
        with self._lock:
            if self._stopped or (self.draining and authority.route != "safe"):
                raise UnitUnavailable(f"{self.unit.name}: {RESTARTING}", self.state)
            if self._refusal is not None and authority.route != "safe":
                raise UnitUnavailable(self._refusal, self.state)
            if (
                self.state.health is Health.QUARANTINED
                and not allow_unhealthy
                and self._recovery is None
            ):
                raise UnitUnavailable(self._unavailable_text(), self.state)
            if overtakes:
                self.safe_epoch_moved()
            epoch = self.state.safe_epoch
            if isinstance(received, int) and not isinstance(received, bool):
                epoch = min(epoch, received)  # never later than the unit's own
            item = _Item(
                fn=fn,
                label=label,
                authority=authority,
                writes=writes,
                deadline_s=deadline_s,
                priority=Priority(priority),
                allow_unhealthy=allow_unhealthy,
                safe_epoch=epoch,
                stale_after_stop=writes
                and self._output_bearing
                and authority.route != "safe"
                and priority is not Priority.SAFE
                and not outlives_stops,
                only_reads_outputs=only_reads_outputs,
                loop=loop,
                future=loop.create_future(),
            )
            if authority.session is not None:
                self._called_at = self._clock()
            self._seq += 1
            self._pending.add(item)
            self.state.queued += 1
            self._queue.put((item.priority, self._seq, item))
        assert item.future is not None
        try:
            return await item.future
        except asyncio.CancelledError:
            if (
                self.draining
                and authority.route == "safe"
                and authority.session is None
            ):
                # The service stopped waiting. A stop it already queued still
                # goes before the end-of-queue marker when the worker resumes.
                raise
            # Never held for long: a commit syncs its intent outside the item's lock
            # (F4, F16). One COMMITTING (writing its intent, or a raise in its
            # recheck) hasn't committed.
            with item.lock:
                if item.state in (
                    _ItemState.QUEUED,
                    _ItemState.RUNNING,
                    _ItemState.COMMITTING,
                ):
                    item.state = _ItemState.CANCELLED
                    item.cancel_reason = CALLER_GONE
            raise

    def refuse_calls(self, reason: str) -> None:
        """From now on, refuse every call but bench_safe's (route ``"safe"``) as it
        is submitted, with ``reason``: for a unit whose driver lacks what its
        sequences need (the App's attach failed), or a scope whose opener gave a
        transport the guard refused (``App._fail_closed``). Only for a unit without outputs,
        so no turn-off is ever refused for it. It can't be undone."""
        if self._output_bearing:
            raise ValueError(
                f"{self.unit.name} has outputs: refusing its calls would refuse its"
                " turn-off too"
            )
        with self._lock:
            self._refusal = reason

    def begin_safe(self) -> int:
        """Start a bench_safe: every item submitted before now is stale."""
        with self._lock:
            return self.safe_epoch_moved()

    def safe_epoch_moved(self) -> int:
        """``begin_safe`` for a caller already holding this unit's commit barrier
        (``App.begin_safe``, which moves every unit's epoch in one step)."""
        self.state.safe_epoch += 1
        return self.state.safe_epoch

    def _overtaken(self, item: _Item) -> bool:
        """Whether a stop was accepted since a call that it makes stale was made."""
        return item.stale_after_stop and item.safe_epoch < self.state.safe_epoch

    def request_hand_back(self, *, block: bool = True) -> bool:
        """Queue one hand-back item if the unit may be in remote (its ``remote`` is
        ``"held"`` or ``"unknown"``), it is healthy and its connection is open,
        identified, past on_connect and not poisoned, the worker isn't draining or
        stopped, none is queued already, and ``hold`` doesn't say ``"held"``.
        Returns whether it queued one. It asks ``hold``, which may wait on the lease
        lock, so call it off the event loop; with ``block`` False it doesn't wait,
        and queues nothing if it can't tell now. The item checks every condition
        again when it runs, and sends nothing if one no longer holds."""
        with self._lock:
            if self._hand_back_pending or not self._can_hand_back():
                return False
        hold = self._lookup_hold(block=block)
        if hold is None or hold == "held":
            return False
        with self._lock:
            if self._hand_back_pending or not self._can_hand_back():
                return False
            item = self._hand_back_item()
            self._hand_back_pending = True
            self._queue_own(item)
            return True

    def _queue_own(self, item: _Item) -> None:
        """With the lock held: queue the worker's own item."""
        self._seq += 1
        self._pending.add(item)
        self.state.queued += 1
        self._queue.put((item.priority, self._seq, item))

    @property
    def stopped(self) -> bool:
        """Whether it takes nothing any more, a stop included: the service is ending."""
        return self._stopped

    def schedule_background(
        self,
        key: str,
        fn: Callable[[SequenceContext], bool],
        *,
        interval_s: float,
        deadline_s: float,
        on_drop: Callable[[str], None] | None = None,
    ) -> None:
        """Run ``fn`` as the worker's own item (``Priority.JOB``) about every
        ``interval_s`` on the worker's clock, the first ``interval_s`` from now,
        whenever the queue holds nothing else then: a call queued meanwhile goes
        first. Each run's deadline is ``deadline_s``, at most ``OWN_ITEM_S`` (as for
        the worker's own items). Scheduling ``key`` again replaces its schedule. It
        may be called from any thread, a sequence's included.

        The item claims no lease, reads no error queue and never opens, identifies,
        runs on_connect or reopens: it runs only on the connection open now, while
        that is identified, set up and OK, and otherwise sends nothing and its
        schedule is dropped. A unit that isn't OK, or a worker draining or stopped,
        drops it here. It is dropped too when ``fn`` returns anything but True,
        raises or meets a fault (ambiguous I/O, which goes to ``driver.recover`` as
        in any item, or a lost device), on a drain, as a new connection opens, and
        on any health but OK.

        Whenever the worker drops the schedule, here included, ``on_drop`` is called
        with a short reason, once, on the worker's thread; a failure in it is
        logged. It isn't called when ``fn`` stops the schedule (returning anything
        but True without a fault), on ``cancel_background``, or when scheduling the
        key again replaces it."""
        for name, value in (("interval_s", interval_s), ("deadline_s", deadline_s)):
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not (math.isfinite(value) and value > 0)
            ):
                raise ValueError(
                    f"{name} is a positive number of seconds, not {value!r}"
                )
        if deadline_s > OWN_ITEM_S:
            raise ValueError(
                f"deadline_s is at most {OWN_ITEM_S:g} s, as for the worker's own"
                f" items, not {deadline_s!r}"
            )
        with self._lock:
            schedule = _Background(
                key=key,
                fn=fn,
                interval_s=interval_s,
                deadline_s=deadline_s,
                generation=self.state.generation,
                next_due=self._clock() + interval_s,
                on_drop=on_drop,
            )
            self._background.pop(key, None)  # replaced: its owner's doing
            if self.draining or self._stopped:
                self._dropped(schedule, RESTARTING)
            elif self.state.health is not Health.OK:
                self._dropped(schedule, f"{self.unit.name} is {self.state.health}")
            else:
                self._background[key] = schedule
                self._wake()

    def cancel_background(self, key: str) -> None:
        """Drop ``key``'s schedule, if it has one, without calling its on_drop. A
        run already going finishes first, and isn't followed by another."""
        with self._lock:
            self._background.pop(key, None)

    def background_scheduled(self, key: str) -> bool:
        """Whether ``key`` has a schedule now."""
        with self._lock:
            return key in self._background

    def mark_taken_back(self, since_epoch: float, *, why: str | None = None) -> None:
        """The standing notice for a takeover recorded before this start (App.start
        calls it before the worker's thread starts). ``why`` is for a unit taken back
        for another reason than its panel: the lease file set aside at start-up
        (final review F14), which the notice then gives instead of a key."""
        self._takeover_notice(since_epoch, [], before_start=True, why=why)

    def takeovers(self) -> int:
        """How many takeovers this worker has recorded. bench_reclaim reads it before
        its save, for ``reclaimed``."""
        with self._lock:
            return self._takeovers

    def reclaimed(self, seen: int) -> bool:
        """The user approved bench_reclaim, which read ``takeovers()`` as ``seen``
        before saving the reclaim: withdraw the takeover notice and return True. If
        a takeover was recorded since (the count moved), its notice stands, and
        this returns False: a unit can't be taken back again until it is held
        again, so that is a new takeover, which the leases record too, unless the
        reclaim's save came after it.

        The re-check of what on_connect installs (revision 3.6: a panel Combine and
        back leaves CH1's and CH2's caps at 10.5 V, off) isn't this method's: the
        takeover marked it as it was recorded, so a write the reclaim lets through
        before this runs still makes it. It sends nothing."""
        with self._lock:
            if self._takeovers != seen:
                return False
            self.state.notices = [
                n for n in self.state.notices if not n.startswith(_TAKEOVER_NOTICES)
            ]
            self._takeover_why = None
            return True

    @property
    def incident(self) -> QuarantineIncident | None:
        """The quarantine incident under way on a unit that leaves a quarantine by
        re-enumeration, if any."""
        with self._lock:
            return self._incident

    def take_connection_notes(self) -> list[str]:
        """The notes pending for the connection's first delivered result, which this
        clears, so each is delivered once: bench_status, which reads cached state
        without an item, and bench_arm, whose identify item returns only a
        generation, take them as the worker's own delivery does."""
        with self._lock:
            notes, self.state.connection_notes = self.state.connection_notes, []
        return notes

    def _lookup_hold(self, *, block: bool) -> Hold | None:
        """``hold`` for this unit; without ``block``, ``try_hold`` (if given), which
        waits at most ``HOLD_LOOKUP_S`` and gives None when it can't tell by then."""
        if block or self._try_hold is None:
            return self._hold(self.unit.name)
        return self._try_hold(self.unit.name, HOLD_LOOKUP_S)

    def _record_takeover(self, detail: str) -> None:
        """``on_taken_back`` (which never fails the item), then the notice."""
        try:
            ended = self._on_taken_back(self.unit.name, detail)
        except Exception:  # the takeover still stands on the unit
            log.exception("%s: on_taken_back failed", self.unit.name)
            ended = []
        self._takeover_notice(time.time(), ended)

    def _edit_notices(self, edit: Callable[[list[str]], list[str]]) -> None:
        with self._lock:
            self.state.notices = edit(list(self.state.notices))

    def _record_remote(self, mode: RemoteMode) -> None:
        with self._lock:
            self._remote_tracked = True
            if mode != self.state.remote:
                self.state.remote = mode
                self.state.remote_since = time.time()

    def _takeover_notice(
        self,
        since_epoch: float,
        ended: list[dict],
        *,
        before_start: bool = False,
        why: str | None = None,
    ) -> None:
        """The standing notice of a takeover, replacing any earlier one; with
        ``why``, the reason a unit is taken back without its panel (F14). The list
        is replaced, not changed, so a reader never sees it change."""
        try:
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since_epoch))
        except OverflowError, OSError, ValueError, TypeError:
            when = "an unknown time"
        # A unit with outputs: turning them off still works (the turn-off rule).
        turning_off = (
            ". Stop requests still work through bench_safe and"
            f" {self.unit.name}_{self._driver.turn_off_suffix}. Check the readings."
            if self._output_bearing
            else "."
        )
        if why is not None:
            notice = (
                f"{TREATED_AS_TAKEN_BACK} since {when}: {why}. Writes to"
                f" {self.unit.name} are refused until then{turning_off}"
            )
        else:
            key = self._driver.local_key
            how = f"its {key} key or its power switch" if key else "its power switch"
            ended_text = "".join(
                f" {lease['label']}'s lease ({lease['holder_id']}) ended."
                for lease in ended
            )
            notice = (
                f"{TAKEN_BACK} at {when}"
                + (", before this start" if before_start else "")
                + f", with {how}.{ended_text} Writes to {self.unit.name} are refused"
                f" until the user approves bench_reclaim{turning_off}"
            )
        with self._lock:
            self.state.notices = [
                n for n in self.state.notices if not n.startswith(_TAKEOVER_NOTICES)
            ] + [notice]
            self._takeover_why = why
            self._takeovers += 1
            self._recheck_due = True

    def _can_hand_back(self, *, stopping: bool = False) -> bool:
        """With the lock held: whether a hand-back may go out on the open connection
        (``stopping``: the clean stop's, past the drain)."""
        return (
            self._remote_tracked
            and self._driver.local_key is not None
            and self.state.remote in ("held", "unknown")
            and self._can_follow(stopping)
        )

    def _can_follow(self, stopping: bool) -> bool:
        """With the lock held: whether an item of the worker's own may go out on the open
        connection, behind another one or at the clean stop."""
        transport = self._transport
        return (
            (stopping or not (self.draining or self._stopped))
            and self.state.health is Health.OK
            and self.state.connected
            and transport is not None
            and not transport.poisoned
            and self._identified
            and not self._ask_first
            and self._on_connect_done
        )

    def _hand_back_item(self, *, final: bool = False) -> _Item:
        """The worker's own hand-back item: it never opens, identifies or runs
        on_connect (``_attempt``). The clean stop's (``final``) ignores holds."""
        return _Item(
            fn=self._driver.hand_back,
            label=HAND_BACK.label,
            authority=HAND_BACK,
            writes=False,
            deadline_s=OWN_ITEM_S,
            priority=Priority.NORMAL,
            allow_unhealthy=False,
            safe_epoch=self.state.safe_epoch,
            loop=None,
            future=None,
            final=final,
        )

    def _can_put_back(self, *, stopping: bool = False) -> bool:
        """With the lock held: whether a put-back is due and may go out now."""
        return (
            self._can_follow(stopping)
            and not self._bench_frozen()
            and self._driver.changes_due(self.state)
        )

    def _put_back_item(self, *, final: bool = False) -> _Item:
        item = self._hand_back_item(final=final)
        return replace(
            item,
            fn=self._driver.put_changes_back,
            label=PUT_BACK.label,
            authority=PUT_BACK,
        )

    def _maybe_put_back(self, behind: _Item) -> None:
        """Queue a put-back if one is due behind this item and nothing else is queued. If
        something is, that one asks again as it ends. A failure is logged."""
        identity = self.state.identity
        if behind.startup and (identity is None or identity.unconfirmed):
            return
        try:
            with self._lock:
                if self._queue.empty() and self._can_put_back():
                    self._queue_own(self._put_back_item())
        except Exception:  # a bug: logged; the worker keeps serving
            log.exception("%s: couldn't check what to put back", self.unit.name)

    def _maybe_hand_back(self, *, block: bool = True) -> None:
        """``request_hand_back`` from the worker's own thread, which a failure there
        (in ``hold``, say) must never stop: it is logged."""
        try:
            self.request_hand_back(block=block)
        except Exception:  # logged; the worker keeps serving
            log.exception("%s: couldn't check whether to hand back", self.unit.name)

    def drain(self) -> None:
        """Refuse new calls and cancel queued ones; a running item's commit refuses.
        bench_safe's items (route ``"safe"``) are kept, and still taken, until
        the worker stops (ruling R36). With ``drain_turn_offs``, keep every turn-off
        already queued, with its original admission checks. Background items'
        schedules end."""
        with self._lock:
            self.draining = True
            self._drop_background(RESTARTING)
            # A queued hand-back or put-back isn't cancelled: it sends nothing while
            # draining, and the stop's own follow the marker.
            pending = [
                i
                for i in self._pending
                if i.authority.route != "safe"
                and not i.follows
                and not (self._drain_turn_offs and i.turn_off)
            ]
        for item in pending:
            with item.lock:
                if item.state is not _ItemState.QUEUED:
                    continue
                item.state = _ItemState.CANCELLED
                item.cancel_reason = RESTARTING
            self._settle(
                item,
                error=UnitUnavailable(f"{self.unit.name}: {RESTARTING}", self.state),
            )

    async def stop(self, drain_s: float) -> bool:
        """Drain, then wait up to ``drain_s`` for the worker to exit.

        True if no committed sequence, and no bench_safe item, was left running.
        With ``drain_turn_offs``, a queued or running turn-off also prevents success.
        Otherwise that sequence's outcome is journaled as unknown (a bench_safe
        item's outputs are unknown), its caller is told so, it is named in the
        service log, and it returns False; a later stop() returns False again (for a
        bench_safe item, while it still runs). A committed item whose sequence has
        returned, with its outcome journaled, but is still reading the error queue,
        doesn't count as running, and nor does one still COMMITTING (writing its
        intent, or a raise running its recheck, whose reads may still be on the
        wire): its commit checks again after that, and refuses (F4). If the item
        can't be checked within ``drain_s`` (its lock is held, as by a commit whose
        ``authorize`` hangs), it is reported in the service log and to its caller,
        and it returns False: nothing is journaled for it.

        ``unfinished`` then says which of these it was, and whether the unknown
        outcome was journaled (it says "journaled as unknown" only when it was); it
        is None after a stop() that returned True.
        """
        self.drain()
        with self._lock:
            if not self._stop_queued:
                self._stop_queued = True
                self._seq += 1
                self._queue.put((_STOP_PRIORITY, self._seq, None))
        return await asyncio.to_thread(self._finish_stopping, drain_s)

    # The worker thread

    def _run(self) -> None:
        try:
            while not self._stopped:
                self._report_drops()
                timeout, background = self._wait()
                try:
                    priority, _, item = self._queue.get(timeout=timeout)
                except queue.Empty:
                    if background:  # nothing queued when a background item fell due
                        self._run_background()
                        continue
                    # Idle for hand_back_poll_s: is it still held? It doesn't wait on
                    # the leases (R74): a busy lock skips a round.
                    self._maybe_hand_back(block=False)
                    continue
                if item is None:
                    if priority == _STOP_PRIORITY:
                        self._end_of_queue()
                    continue
                try:
                    self._run_item(item, queued=True)
                except BaseException as e:  # a bug in the worker: keep serving
                    log.exception(
                        "%s: the worker failed running %s", self.unit.name, item.label
                    )
                    self._settle(
                        item, error=RuntimeError(f"internal error in the worker: {e!r}")
                    )
        finally:
            self._exited.set()

    def _wait(self) -> tuple[float | None, bool]:
        """How long the worker waits on its queue, and whether that wait ends when a
        background item falls due: ``hand_back_poll_s``, or, if it is sooner, the
        next background item's due time on the worker's clock, capped at the longest
        wait the platform allows (a wait that ends early is worked out again). With
        no background item, the hand-back poll's wait, as it always was."""
        with self._lock:
            due = min((s.next_due for s in self._background.values()), default=None)
        if due is None:
            return self._hand_back_poll_s, False
        wait = min(max(0.0, due - self._clock()), threading.TIMEOUT_MAX)
        poll = self._hand_back_poll_s
        if poll is not None and poll < wait:
            return poll, False
        return wait, True

    def _run_background(self) -> None:
        """Claim the background item due first, if one is due now and nothing is
        queued, under the lock that every item is queued under, so whatever was
        queued by then goes first. Then run it. Its next run falls due
        ``interval_s`` after this one started.

        Its schedule is kept only if its sequence returned True with no fault and
        nothing dropped, replaced or cancelled it meanwhile. If the sequence raised
        or met a fault, the worker drops the schedule (``on_drop``); one that
        returned anything else stopped it. AmbiguousIO it raised without the
        transport, which poisons itself on ambiguous I/O, poisons the transport
        here, so the driver's recover runs as after any ambiguous I/O. A failure
        here, a bug in the worker, is logged and drops the schedule; the worker
        keeps serving."""
        with self._lock:
            if not self._queue.empty():  # an item, or a marker, queued meanwhile
                return
            schedule = min(
                self._background.values(), key=lambda s: s.next_due, default=None
            )
            now = self._clock()
            if schedule is None or schedule.next_due > now:
                return
            schedule.next_due = now + schedule.interval_s
            safe_epoch = self.state.safe_epoch
        kept = False
        why: str | None = None  # why the worker drops it, if it does

        def run(ctx: SequenceContext) -> None:
            nonlocal kept, why
            try:
                keep = schedule.fn(ctx)
            except BaseException as e:
                why = f"it raised {_describe(e)}"
                ambiguous = _find(e, AmbiguousIO)
                transport = ctx.transport
                if ambiguous is not None and transport is not None:
                    if not transport.poisoned:  # raised without the transport
                        transport.poison(f"{schedule.key} raised {ambiguous}")
                    ctx._note_fault(ambiguous)  # so recovery runs, as after any
                raise
            # A fault it caught still ends it. (A lost device also changes the
            # health, which drops every schedule.)
            fault = ctx._ambiguous or ctx._gone
            if fault is not None:
                why = f"it met {_describe(fault)}"
            else:
                kept = keep is True

        item = _Item(
            fn=run,
            label=schedule.key,
            authority=BACKGROUND,
            writes=False,
            deadline_s=schedule.deadline_s,
            priority=Priority.JOB,
            allow_unhealthy=False,
            safe_epoch=safe_epoch,
            loop=None,
            future=None,
            background=schedule,
        )
        try:
            self._run_item(item)
        except BaseException as e:  # a bug in the worker: keep serving
            log.exception(
                "%s: the worker failed running %s", self.unit.name, schedule.key
            )
            kept, why = False, f"the worker failed running it: {_describe(e)}"
        with self._lock:
            if why is not None:
                self._drop_schedule(schedule, why)
            elif not kept and self._background.get(schedule.key) is schedule:
                del self._background[schedule.key]  # its sequence stopped it

    def _drop_background(self, why: str) -> None:
        """With the lock held: the worker drops every schedule, for ``why``."""
        for schedule in self._background.values():
            self._dropped(schedule, why)
        self._background.clear()

    def _drop_schedule(self, schedule: _Background, why: str) -> None:
        """With the lock held: the worker drops ``schedule``, for ``why``, if it is
        still its key's schedule (not cancelled, replaced or dropped already)."""
        if self._background.get(schedule.key) is schedule:
            del self._background[schedule.key]
            self._dropped(schedule, why)

    def _dropped(self, schedule: _Background, why: str) -> None:
        """With the lock held: report a schedule the worker dropped. Its on_drop is
        called on the worker's thread (``_report_drops``), which a wake marker
        brings round if none is due already."""
        if not self._drops:
            self._wake()
        self._drops.append((schedule, why))

    def _wake(self) -> None:
        """With the lock held: queue a marker that brings the worker's thread
        round, to report drops and work out its wait again."""
        self._seq += 1
        self._queue.put((_WAKE_PRIORITY, self._seq, None))

    def _report_drops(self) -> None:
        """On the worker's thread: log each schedule the worker dropped and call
        its on_drop with why. A failure in on_drop is logged; the worker keeps
        serving."""
        with self._lock:
            drops, self._drops = self._drops, []
        for schedule, why in drops:
            log.info(
                "%s: dropped background item %s: %s", self.unit.name, schedule.key, why
            )
            if schedule.on_drop is None:
                continue
            try:
                schedule.on_drop(why)
            except BaseException:  # its owner's bug: keep serving
                log.exception(
                    "%s: on_drop failed for background item %s",
                    self.unit.name,
                    schedule.key,
                )

    def _can_run_background(self, schedule: _Background) -> bool:
        """With the lock held: whether a background item may run on the open
        connection: the one it was scheduled on, identified, past on_connect, not
        poisoned, and OK, with the worker neither draining nor stopped."""
        transport = self._transport
        return (
            not (self.draining or self._stopped)
            and self.state.health is Health.OK
            and self.state.generation == schedule.generation
            and self.state.connected
            and transport is not None
            and not transport.poisoned
            and self._identified
            and not self._ask_first
            and self._on_connect_done
        )

    def _end_of_queue(self) -> None:
        """Only a safe submission racing the stop marker can still be queued.
        When draining turn-offs, put the marker back behind it. Check under the
        submission lock so no accepted turn-off can slip past the last check."""
        self._report_drops()  # the drain's
        left: list[_Item] = []
        with self._lock:
            if self._drain_turn_offs and not self._queue.empty():
                self._seq += 1
                self._queue.put((_STOP_PRIORITY, self._seq, None))
                return
            self._stopped = True
            while True:
                try:
                    _, _, item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    self._pending.discard(item)
                    self.state.queued -= 1
                    left.append(item)
        for item in left:
            with item.lock:
                if item.state is _ItemState.QUEUED:
                    item.state = _ItemState.CANCELLED
                    item.cancel_reason = RESTARTING
            self._settle(
                item,
                error=UnitUnavailable(f"{self.unit.name}: {RESTARTING}", self.state),
            )

        # The clean stop hands the unit back, whoever holds it, before the thread
        # exits: stop() waits for that, up to its drain time.
        try:
            with self._lock:
                due = self._can_put_back(stopping=True)
            if due:
                self._run_item(self._put_back_item(final=True))
        except Exception:  # a bug: logged, and the panel still goes back
            log.exception("%s: the stop's put-back failed", self.unit.name)
        with self._lock:
            needed = self._can_hand_back(stopping=True)
        if needed:
            try:
                self._run_item(self._hand_back_item(final=True))
            except Exception:  # a bug: logged, and the thread ends
                log.exception("%s: the stop's hand-back failed", self.unit.name)

    def _run_item(self, item: _Item, *, queued: bool = False) -> None:
        """Run one item. One that came off the queue (``queued``) stops counting as
        queued under the same lock that makes it current, so the worker never looks
        idle in between."""
        with item.lock:
            skipped = item.state is _ItemState.CANCELLED
            if not skipped:
                item.state = _ItemState.RUNNING
        if skipped:
            with self._lock:
                if queued:
                    self._pending.discard(item)
                    self.state.queued -= 1
                if item.authority is HAND_BACK:
                    self._hand_back_pending = False
            self._event(
                "cancelled",
                item,
                {"call": item.label, "stage": "queued", "reason": item.cancel_reason},
            )
            if item.startup:
                self._startup_ended(Cancelled(item.cancel_reason or CALLER_GONE))
            # One that stood behind a stop: the put-back was left to it.
            if not item.follows:
                self._maybe_put_back(item)
            if item.authority is not HAND_BACK:
                self._maybe_hand_back(block=False)
            return

        ctx = SequenceContext(self, item, self._clock() + item.deadline_s)
        began = self._wall()
        with self._lock:
            if queued:
                self._pending.discard(item)
                self.state.queued -= 1
            self._current = item
            self.state.busy = item.label
            self.state.busy_since = ctx._started_wall
            health_at_start = self.state.health
        self.state.off_verified = self.link_remade = False
        admitted = ran = False
        result: Any = None
        error: BaseException | None = None
        try:
            error = self._waited_too_long(item) or self._frozen_refusal(item)
            error = error or self._check_health(item, ctx)
            if error is None and item.writes:
                try:
                    self._admit(item.authority, self.unit.name, label=item.label)
                    admitted = True
                except BaseException as e:  # noqa: BLE001 - its exception is the refusal (R2)
                    error = e
                    self._event(
                        "refused",
                        item,
                        {"call": item.label, "stage": "admission", "reason": str(e)},
                        ctx._notes,
                    )
            if error is None:
                result, error, ran = self._attempt(item, ctx)
                # A background item never reopens: its schedule ends instead.
                gone = None
                if item.background is None:
                    gone = self._stale(item, ctx, error)
                if gone is not None:
                    # Outside the except clause that caught it, so a failure of the
                    # second attempt isn't chained to the stale connection's.
                    self._reopen_stale(item, ctx, gone)
                    result, error, ran = self._attempt(item, ctx)
                ambiguous = self._escalation(item, ctx, error)
                if ambiguous is not None:
                    self._escalate(item, ctx, ambiguous)
                    result, error, ran = self._attempt(item, ctx)
                stage = ctx._stage
                # A refused *IDN? while opening or identifying stays as it is: the
                # identity check failed, and the link is closed below.
                if isinstance(error, InstrumentRefused) and stage not in (
                    "open",
                    "identify",
                ):
                    error = self._instrument_refusal(error)
                self._record_stop(item, error, ctx._notes, ctx._refused_op_id)
                if item.op_id is not None:
                    self._journal_outcome(item, *self._outcome(ctx, error), ctx._notes)
                # A hand-back that sent nothing leaves the error queue unread, and a
                # background item always does (its policy, whatever it sent).
                collect = (
                    ran and item.background is None and (not item.follows or ctx._sent)
                )
                collected = self._collect_errors(ctx, error) if collect else None
                if collect:  # an answer to that read may show a link out of step too
                    ctx._end_stop()
                self._note_standing_timers(ctx, error)
                error = self._after(item, ctx, error, collected, stage, health_at_start)
                nothing_sent = _find(error, NotSent) is not None and not (
                    ctx._sends_returned or ctx._ambiguous or ctx._escalated
                )
                if nothing_sent and item.authority is not HAND_BACK:
                    # Its panel is as it was, so no hand-back goes out by itself while
                    # another program has it.
                    self.state.remote = ctx._remote_at_start
        finally:
            ctx._closed = True
            if ctx._own_before and ctx._own_before[0] == ctx._sets:
                self.state.own_on = ctx._own_before[1]  # nothing went out after all
            self.state.end_item(began)
            self._note_left_on()
            if item.startup:
                try:
                    self._startup_ended(error)
                except Exception:
                    log.exception("%s: couldn't end start-up", self.unit.name)
            if admitted:
                try:
                    self._finished(
                        item.authority,
                        self.unit.name,
                        ctx._wrote,
                        label=item.label,
                        stimulus_wall=ctx._write_wall,
                    )
                except BaseException as e:
                    message = f"couldn't release the claim on {self.unit.name}: {_describe(e)}"
                    log.exception("%s: %s", self.unit.name, message)
                    ctx._notes.append(message)
            let_go = getattr(self._transport, "let_go", None)
            if let_go is not None:  # on a network, whose bus or port others share
                let_go(self._clock() + LET_GO_S)
                # From here on anybody can put another instrument at that address. A
                # connection to a port of its own stays with the one that it leads to.
                behind = getattr(self._transport, "asks_behind", False)
                self._ask_first = self._asked_each_call and behind
            elif self._by_cable:
                self._ask_first = True
            with item.lock:
                if item.state in (_ItemState.RUNNING, _ItemState.COMMITTED):
                    item.state = _ItemState.FINISHED
                cancelled = item.state is _ItemState.CANCELLED
            # After finished, so a hold that ended with this item is seen; queued
            # before the item stops being current, so the worker never looks idle
            # in between. It doesn't wait on the leases (R74): if their lock is busy,
            # the next idle poll asks again. A put-back goes first: it needs remote too.
            if not item.follows:
                self._maybe_put_back(item)
            if item.authority is not HAND_BACK:
                self._maybe_hand_back(block=False)
            deferred = ctx._deferred_takeover
            with self._lock:
                if item.authority is HAND_BACK:
                    self._hand_back_pending = False
                if item.authority.session is not None:
                    self._called_at = self._clock()
                self._current = None
                if deferred is None:
                    self.state.busy = None
                    self.state.busy_since = None
                else:
                    self.state.busy = f"{item.label}: recording the takeover"
                if error is not None and not isinstance(error, Cancelled):
                    self.state.last_error = f"{item.label}: {_describe(error)}"
            if error is None:
                self._mark(result, ctx, began)
            self._deliver(item, result, error, ctx._notes, cancelled)
            if deferred is not None:
                # A bench_safe item's takeover, once it has answered (R73, M1):
                # still before the next item, which mustn't write until it stands.
                try:
                    self._record_takeover(deferred)
                finally:
                    with self._lock:
                        self.state.busy = None
                        self.state.busy_since = None

    def _mark(self, result: Any, ctx: SequenceContext, began: float) -> None:
        """Mark a tool's result, unless something but the call's own settings changed the
        unit since its sequence began, such as a power cycle or a recovery. What a call
        puts back after its readings doesn't make them untrue."""
        state = self.state
        if (
            hasattr(result, "_mark")
            and state.changed - ctx._own_changes == ctx._others_changes
        ):
            self._marks += 1
            result._mark = ReadMark(
                self._marks,
                began,
                state.generation,
                state.changed,
                state.snapshot,
            )

    def _attempt(
        self, item: _Item, ctx: SequenceContext
    ) -> tuple[Any, BaseException | None, bool]:
        """Prepare the unit as the item needs, then run its sequence. Returns the
        result, the error and whether the sequence itself started."""
        ran = False
        try:
            ctx.check_cancelled()
            if refusal := self._frozen_refusal(item):
                raise refusal
            if self._overtaken(item):
                raise Refused(f"{STOP_RAN}, so nothing was sent")
            if item.authority is HAND_BACK:
                # The worker's own: never opens, identifies or runs on_connect. It
                # checks again that it is still needed (the clean stop's ignores the
                # hold), and if not, sends nothing.
                # A busy leases' lock (None) skips it too: the next poll asks again,
                # and nothing is handed back on a guess (R74).
                if not item.final and self._lookup_hold(block=False) in ("held", None):
                    return None, None, False
                with self._lock:
                    if not self._can_hand_back(stopping=item.final):
                        return None, None, False
            elif item.authority is PUT_BACK:
                # If nobody can say now whether the panel is the user's, the next item's.
                if self._lookup_hold(block=item.final) is None:
                    return None, None, False
                with self._lock:
                    if not self._can_put_back(stopping=item.final):
                        return None, None, False
            elif item.background is not None:
                # The worker's own recurring item: never opens, identifies or runs
                # on_connect. Cancelled or replaced since it was claimed, it doesn't
                # run. Off the connection it was scheduled on, or on one that isn't
                # identified, set up and OK, it sends nothing and the worker drops
                # its schedule.
                schedule = item.background
                with self._lock:
                    current = self._background.get(schedule.key) is schedule
                    ready = current and self._can_run_background(schedule)
                    if current and not ready:
                        self._drop_schedule(
                            schedule,
                            "the instrument isn't open, identified, set up and OK on"
                            f" connection {schedule.generation}",
                        )
                if not ready:
                    return None, None, False
            else:
                self._prepare(item, ctx)
            ctx._stage = "sequence"
            ctx._losses_at_sequence = self._identity_losses
            ctx.check_cancelled()
            if refusal := self._frozen_refusal(item) or self._waited_too_long(item):
                raise refusal
            ran = True
            if self._output_bearing and not item.follows and item.background is None:
                self.state.changed += 1
            ctx._others_changes = self.state.changed - ctx._own_changes
            return item.fn(ctx), None, ran
        except BaseException as e:  # noqa: BLE001 - handed to the caller
            return None, e, ran
        finally:
            if ran:
                ctx._end_stop()

    def _instrument_refusal(self, error: InstrumentRefused) -> Refused:
        """A line the instrument refused (``?>`` or ``!>``) that the sequence didn't
        handle: a plain refusal for the caller, not a transport fault. It wasn't
        carried out, so it counted as no write, and the link is still in step."""
        refused = Refused(
            f"{self.unit.name} refused {error.command!r} ({error.prompt}, {error.kind}),"
            " so it wasn't carried out; the link is still usable"
        )
        refused.__cause__ = error
        for note in getattr(error, "__notes__", ()):
            refused.add_note(note)
        return refused

    def _stale(
        self, item: _Item, ctx: SequenceContext, error: BaseException | None
    ) -> DeviceGone | None:
        """The DeviceGone that permits one reopen within this item. A replug can
        leave an older descriptor dead while the device is back. Cancellation ends
        the call. A loss on a descriptor opened or reopened by this item means the
        device is gone. After ambiguous I/O its state is unknown.

        A hand-back skips _prepare, so even with route "none" and _opened unset it
        can only use an existing connection to return control to the panel.

        A "prompt" or "arming" call never reopens. The owner may power-cycle or
        replug the device to stop the call between approval and its first send.
        Carrying that call onto a new connection could undo the owner's stop.
        Route "none" reopens only before any send has completed: a send that raised
        may be resent, which is safe because route none only reads, configures or
        turns off, and the new connection is identified and re-read first.
        Route "safe" can reopen even after a send. Turning off comes first.
        """
        if (
            error is None
            or isinstance(error, Cancelled)
            or item.follows
            or ctx._reopened
            or ctx._opened
            or ctx._ambiguous is not None
        ):
            return None
        route = item.authority.route
        may_retry = route == "safe" or (route == "none" and ctx._sends_returned == 0)
        if not may_retry:
            return None
        return ctx._gone or _find(error, DeviceGone)

    def _reopen_stale(
        self, item: _Item, ctx: SequenceContext, gone: DeviceGone
    ) -> None:
        """Close the stale connection and drop what was known about it, as ``_lost``
        does. Keep the health so the next attempt follows the same preparation
        rules. The worker identifies the new connection for an ordinary call. For
        bench_safe on a quarantined or wedged unit, the driver's emergency_off
        clears the device and identifies it before any write. Turning off comes first.
        """
        self._close()
        state = self.state
        state.changed += 1
        state.snapshot = None
        state.snapshot_at = None
        state.off_verified = False
        state.turned_on_by = {}  # replaced, not cleared, so a reader never sees it change
        ctx._reopened = True
        ctx._link_lost = ctx._sends_returned > 0
        ctx._gone = None
        # ctx._in_flight is kept: if the reopen fails too, the fault report names the
        # command the stale connection lost. The second attempt's commands replace it.
        ctx._stage = "start"
        message = (
            f"Beamfind lost the connection to {self.unit.name}, which may have been"
            f" unplugged or switched off ({_describe(gone)}). {item.label} is trying to"
            " reopen it once"
        )
        log.warning("%s", message)
        ctx.note(message)
        ctx._reopening = message
        # In the audit log too: a healthy unit never passes through ABSENT here, so
        # no health change records the replug.
        try:
            self._journal.event(
                "notice",
                self.unit.name,
                {"notice": message},
                session=item.authority.session,
            )
        except JournalError as e:
            problem = f"the audit log couldn't record the reopen: {e}"
            log.error("%s: %s", self.unit.name, problem)
            ctx.note(problem)

    def _escalation(
        self, item: _Item, ctx: SequenceContext, error: BaseException | None
    ) -> AmbiguousIO | None:
        """The ambiguous I/O a bench_safe item met on its healthy route, if it may
        escalate (ruling R76, D3, amending R1): a bench_safe item (route ``"safe"``,
        ``allow_unhealthy``) that the worker identified the unit for, whose attempt
        left the transport poisoned, with time left before its deadline. Not after
        a cancellation, a lost device or its one escalation, and not on the
        emergency route itself: then the ordinary recovery decides."""
        if (
            item.authority.route != "safe"
            or not item.allow_unhealthy
            or ctx._escalated
            or ctx._identity_delegated
            or self.link_remade
            or isinstance(error, Cancelled)
            or ctx._gone is not None
        ):
            return None
        transport = self._transport
        if transport is None or not transport.poisoned:
            return None
        if ctx.remaining_s() <= 0:
            ctx.note(
                f"{item.label} met ambiguous I/O with no time left before its"
                " deadline, so it didn't escalate to its emergency route"
            )
            return None
        found = ctx._ambiguous or _find(error, AmbiguousIO)
        if found is None:  # poisoned some other way, such as a failed clear
            detail = "no error" if error is None else _describe(error)
            found = AmbiguousIO(
                "read", ctx._in_flight or "", f"the transport needs recovery: {detail}"
            )
        return found

    def _escalate(self, item: _Item, ctx: SequenceContext, error: AmbiguousIO) -> None:
        """Ruling R76 (D3): the same bench_safe item tries once more, on the
        emergency route, within what is left of its own deadline plus any
        extra time needed for the audited clear. The ordinary
        recovery is skipped: the unit is quarantined, as a recovery with no evidence
        would leave it, and the next attempt is delegated, so the driver's
        emergency_off clears the device, identifies it, then turns every output off
        and verifies it. A verified off ends the quarantine, as after any bench_safe
        on a quarantined unit, and so does a recover that says OK. Anything less
        leaves it quarantined, or absent if it is lost meanwhile (``_lost``)."""
        ctx._escalated = True
        ctx._out_of_step = None
        self._link_proved = False
        clear = getattr(self._transport, "clear_text", None) or "a link clear"
        if self._reopens:
            clear = "a new connection"
        message = (
            f"{item.label} met ambiguous I/O on its healthy route ({_describe(error)}),"
            f" so it escalated once to its emergency route with {clear},"
            " an identity check, then turn-off and verification"
        )
        log.warning("%s: %s", self.unit.name, message)
        ctx.note(message)
        # The first attempt's verdicts and faults are not the second's.
        self.state.off_verified = False
        ctx._ambiguous = None
        ctx._stage = "start"
        self._set_health(
            Health.QUARANTINED,
            f"{_describe(error)} during {item.label}, which escalated to its"
            " emergency route",
        )

    def _frozen_refusal(self, item: _Item) -> Refused | None:
        if (
            self._bench_frozen()
            and item.writes
            and item.priority is not Priority.SAFE
            and item.authority.route != "safe"
            and item.authority is not HAND_BACK
        ):
            return Refused(BENCH_FILE_FROZEN)
        return None

    def _waited_too_long(self, item: _Item) -> Refused | None:
        """Why an approved call mustn't begin any more (module docstring), or None."""
        approved = item.authority.route in ("prompt", "arming")
        if not approved or item.authority.waited() < APPROVED_WAIT_S:
            return None
        return Refused(
            f"{item.label} waited over {APPROVED_WAIT_S:g} s for {self.unit.name}, so"
            " it was not sent and did not run. If it's still wanted, call it again once"
            f" bench_status shows {self.unit.name} ready; a marked tool asks the user"
            " by itself"
        )

    def _check_health(
        self, item: _Item, ctx: SequenceContext
    ) -> UnitUnavailable | None:
        """Refuse an item that left the queue after its unit was quarantined, unless
        it is a bench_safe item. A worker's own item behind another checks the health
        itself, and on an unhealthy unit sends nothing, quietly.

        A unit that leaves a quarantine by re-enumeration has nothing for bench_safe
        to turn off, so no item passes its quarantine: on a reset USB link, the item
        first probes it, and goes on only if the probe made the unit OK.
        """
        if item.follows or item.background is not None:
            return None
        with self._lock:
            quarantined = self.state.health is Health.QUARANTINED
        if quarantined and self._recovery is not None:
            self._recovery.probe_if_reset(ctx)
        with self._lock:
            bypass = item.allow_unhealthy and self._recovery is None
            if self.state.health is not Health.QUARANTINED or bypass:
                return None
            error = UnitUnavailable(self._unavailable_text(), self.state)
        self._event(
            "refused",
            item,
            {"call": item.label, "stage": "health", "reason": str(error)},
            ctx._notes,
        )
        return error

    # Opening, identity and on_connect

    def _prepare(self, item: _Item, ctx: SequenceContext) -> None:
        """Open, identify and run on_connect as the item needs, before its sequence.

        Preparing gets ``PREPARE_S`` (plus any start-up wait); the item's own deadline
        then starts afresh, so connecting doesn't eat into the sequence's time.
        Start-up first finishes a re-authorization an earlier run left half done
        (``HangRecovery``).
        """
        if item.startup and self._recovery is not None:
            self._recovery.finish_reauthorization()
        safe = item.authority.route == "safe"
        if self._identified and not self._may_go(item):
            # Its firmware may be new since a power cycle, and somebody may have confirmed
            # that one, so ask before the call is refused.
            self._unidentify()
        # A turn-off (a unit's output-off tool, or bench_safe) needs identity, but
        # never waits for the protective set-up, frozen or not: turning off is never
        # blocked by anything that isn't itself a safety problem, and the set-up's
        # own I/O could stop it. The next connect that isn't a turn-off installs
        # the caps.
        connect = not safe and not (item.writes and item.priority is Priority.SAFE)
        with self._lock:
            health = self.state.health
            recheck = self._recheck_due
        if item.writes and not safe and recheck:
            # After a takeover (revision 3.6; backlog 1): decided once, with the
            # blocking hold lookup begin_write's remote_hold would make, which this
            # item then keeps if it says taken back. Taken back: no re-check, and
            # the mark stays (a write is refused; a turn-off goes on, and ends in
            # local). Otherwise the reclaim is saved: on_connect again, as on a new
            # connection; until it completes, calls that write are refused.
            if self._lookup_hold(block=True) == "taken_back":
                ctx._took_back = True
                if item.priority is not Priority.SAFE:
                    # Final review F13 (backlog 3): a write the unit refuses before
                    # any I/O while the user holds its panel gets no set-up either,
                    # so nothing at all is sent for it, even as the first contact
                    # after a replug (no open, identify or on_connect). A turn-off
                    # (SAFE priority: a unit's output-off tool) is set up as usual,
                    # and its on_connect only reads.
                    return
            else:
                with self._lock:
                    self._recheck_due = False
                self._on_connect_done = False
        delegated = safe and health in (Health.QUARANTINED, Health.WEDGED)
        afresh = False
        if safe and self._output_bearing and self._reopens:
            # One way for every stop, a due timer's too: a new connection, on which the
            # worker asks who it is. The stop then runs as on a healthy one, so no driver
            # clears it. One that has proved itself stays, and is only asked again.
            ctx._set_aside, delegated = delegated, False
            afresh = not self._identified or (ctx._set_aside and not self._link_proved)
        if afresh:
            self.link_remade = ctx._set_aside
            self._close()
        elif ctx._set_aside:
            self._unidentify()
        if delegated:
            # Turning off comes first: emergency_off clears the device and identifies
            # it before any write (ledger ruling R1); on_connect waits for a later
            # item. Granted whether or not this item opens the transport: an earlier
            # bench_safe may have left it open and unidentified.
            ctx._identity_delegated = True
        if health is Health.WEDGED and not safe and self._transport is not None:
            self._close()  # a wedged unit gets one reopen attempt per call
        # A stop on a connection that has proved who is there sends its OFF first. That's of
        # this connection only: on a second try it may be a new one.
        asks = self._ask_first and self._identified and not delegated
        # Every stop of one that's known by its cable does, on a new connection too. Its
        # second try has sent that OFF, and asks first.
        by_cable = safe and self._by_cable and not ctx._escalated
        ctx._ask_after = safe and (asks or by_cable)
        ctx._proven = self.state.identity if asks and not safe else None
        if asks:
            self._identified = safe
        needed = (
            self._transport is None
            or (not delegated and not self._identified)
            or (connect and not self._on_connect_done)
        )
        if not needed:
            return
        if not ctx._escalated:  # which goes on within the stop's own time
            # A stop that goes on has short tries (``service_timer.STOP_TRY_S``).
            most = min(PREPARE_S, item.deadline_s) if safe else PREPARE_S
            ctx.deadline = self._clock() + most
        ctx._window = None
        if self._transport is None:
            ctx._stage = "open"
            ctx._opened = True
            self._open(stop=safe)
            ctx.deadline += self._startup_wait()
        if not delegated:
            if not self._identified and not by_cable:
                ctx._stage = "identify"
                if afresh or ctx._set_aside:
                    self._identify_for_stop(ctx)
                else:
                    self._identify(ctx)
                # Identified: OK, from ABSENT, from WEDGED (this call's reopen
                # attempt), and from whatever an item racing start-up left. Start-up
                # itself stays INITIALIZING until it ends. A quarantined unit never
                # gets here: its items are refused, or are bench_safe's (delegated).
                # After a fault, only outputs that read off end that.
                keeps = ctx._set_aside or (
                    item.startup and health is Health.INITIALIZING
                )
                if health is not Health.OK and not keeps:
                    self._set_health(
                        Health.OK,
                        f"identified on connection {self.state.generation}"
                        + (
                            ", reopened after it wedged"
                            if health is Health.WEDGED
                            else ""
                        ),
                    )
            # Only now is its firmware known, which may be new since a power cycle.
            ctx._stage = "start"
            self._check_accepted(item)
            connect = connect and self._may_set_up(item)
            if connect and not self._on_connect_done:
                self._connect(item, ctx)
        if not ctx._escalated:
            ctx.deadline = self._clock() + item.deadline_s
        ctx._window = None

    def _identify(self, ctx: SequenceContext) -> None:
        if self._asked_in_vain is not None and ctx.authority.route != "safe":
            raise self._asked_in_vain()
        with ctx._as_worker():
            ctx.prove_adapter()
            self._refused_reply = None
            try:
                identity = self._driver.identify(ctx)
            except Exception as error:
                self._keep_from_asking(ctx, error)
                raise
        self._confirm_identity(identity)
        self._ask_first = False
        self.ask_again()

    def _answered_after_stop(self) -> None:
        """One that's known by its cable said who it is after a stop's OFF, on a connection
        that may be new. After a fault only outputs that read off end that."""
        if self.state.health is Health.ABSENT:
            self._set_health(
                Health.OK, f"identified on connection {self.state.generation}"
            )

    def _keep_from_asking(self, ctx: SequenceContext, error: Exception) -> None:
        """On a bus the address alone leads to an instrument, so a wrong one may be there,
        which each ``*IDN?`` could disturb. If it took the first one and said that it's
        another, or nothing, it isn't asked again before a restart of the service or an
        approved ``bench_identify_network`` that knows it (``ask_again``). One that has
        said who it is since the last restart may just be busy, and is asked again until
        four fields name another, or always if it has outputs, which it's asked about at
        each call. So is one that didn't take the question, since it was probably off. One
        that's alone behind its adapter is asked by each call, since that disturbs no other.
        Silence counts only in a session's call: people press "Read now" while an instrument
        is still starting up."""
        shares = not getattr(self._transport, "alone", False)
        if not (shares and getattr(self._transport, "asks_behind", False)):
            return
        from beamfind.instruments.base import NotAName, ToolError, fields_in

        if _find(error, NotAName):  # a reading in its place says nothing of another one
            return
        reply = self._refused_reply
        driver = type(self._driver)
        if self.state.ever_identified and (
            self._output_bearing or reply is None or len(fields_in(driver, reply)) != 4
        ):
            return
        lost = _find(error, AmbiguousIO)
        if reply is None and (ctx.looking or lost is None or lost.phase != "read"):
            return
        said = "gave no answer that Beamfind could read"
        if reply is not None:
            said = f"answered {reply.strip()[:80]!r}"
        self._asked_in_vain = partial(
            ToolError,
            f"{self.unit.link} was asked {driver.identity_question()} once and {said}, so"
            " another instrument may be at that address. Beamfind doesn't ask it again by"
            " itself. Nothing was sent now",
            unit=self.unit.name,
            next_step="have the user check the GPIB address set on the instrument, and link"
            " in the bench file. Once it's right, or if it was only starting up, ask it"
            " again with bench_identify_network, which the user approves",
        )

    @property
    def given_up(self) -> bool:
        """Whether the instrument isn't asked who it is any more (``_keep_from_asking``)."""
        return self._asked_in_vain is not None

    def ask_again(self) -> None:
        """It's the right one, as it said itself, or to setup, with the user's approval."""
        self._asked_in_vain = None

    def _note_standing_timers(
        self, ctx: SequenceContext, error: BaseException | None
    ) -> None:
        """Say with a stop's result that a timer still stands, if one does, where what
        the stop read couldn't end it (``link_remade``)."""
        standing = self.standing_timers() if self.link_remade and error is None else ""
        if standing:
            ctx.note(
                f"a timer still stands on {standing}, since no reading ends one on a"
                " connection that was just opened again after a fault. It sends OFF once"
                " more when it's due. Another turn-off that reads off ends it before that"
            )

    def _names_another(self, reply: str) -> bool:
        """Whether ``reply`` can only be another instrument's whole ``*IDN?`` answer: four
        fields, a maker that the driver lists and a serial that isn't this unit's. A late
        answer to another question may look like less, and this unit's own is no other."""
        fields = [field.strip() for field in reply.split(",")]
        makers = {row.idn_maker.casefold() for row in type(self._driver).models}
        return (
            len(fields) == 4
            and fields[0].casefold() in makers
            and fields[2] != self.unit.instrument_serial
        )

    def _identify_for_stop(self, ctx: SequenceContext) -> None:
        """As a stop begins, ask who it is. Without the right answer, clear the link
        once, the last resort, and ask once more. If that fails too, the way to stop it is
        its panel or its power switch. The clear's own time comes on top of the stop's.
        Another instrument's whole answer (``_names_another``) isn't a link in trouble, so
        it gets no clear."""
        tried, said = "", "still didn't say who it is"
        reopens = (
            REOPENS if getattr(self._driver, "never_cleared", False) is True else 0
        )
        hurry = getattr(self._transport, "hurry", None)
        if hurry is not None and ctx._opened:
            hurry(asks=True)
        while True:
            self._refused_reply = None
            try:
                return self._identify(ctx)
            except Exception as error:
                if (
                    isinstance(error, Cancelled)
                    or ctx._gone
                    or _find(error, DeviceGone)
                ):
                    raise
                failed = error
            if self._names_another(self._refused_reply or ""):
                said = "says that it's another instrument"
                break
            clear = getattr(self._transport, "clear_for_stop", None)
            if clear is None or ctx._cleared:
                break
            if reopens:
                # An older answer can still be on its way, or come first. So it's asked
                # again on new connections, and never cleared.
                reopens -= 1
                if not reopens or ctx.remaining_s() < REOPEN_S:
                    break
                try:
                    self._close()
                    self._open(stop=True)
                except Exception as error:  # noqa: BLE001 - reported below
                    failed = error
                    ctx._note_fault(error)
                    break
                tried, ctx._ambiguous = " several times", None
                continue
            ctx._cleared = True
            tried, began = " and tried to clear it once", self._clock()
            # The audit log's name for it, from a link where it's no USBTMC clear.
            named = getattr(self._transport, "clear_for_stop_text", "USBTMC clear")
            try:
                clear(ctx.deadline)
            except Exception as error:  # noqa: BLE001 - reported below
                failed = error
                ctx._note_fault(error)
                if not isinstance(error, DeadlineExceeded):  # that one never went out
                    ctx._audit(named, None, [_describe(error)])
                break
            ctx._audit(named, None, [])
            tried = " and cleared it once"
            ctx.deadline += self._clock() - began
            ctx._ambiguous = None  # the lost answer is dealt with
        from beamfind.instruments.base import ToolError

        self.link_remade = True  # no further try
        name = self.unit.name
        how = "opened" if ctx._opened else "used"
        again = " again" if ctx._opened else ""
        raise ToolError(
            f"Beamfind {how} {name}'s connection{again}{tried}, and it {said} ({failed})."
            " Its outputs are unknown and may be on.",
            unit=name,
            next_step=self._by_hand(),
        ) from failed

    def _by_hand(self) -> str:
        """How to stop an instrument that Beamfind can't."""
        way = "Stop it at its panel, or switch its power off. "
        return f"{'' if self._port_hangs else way}{self._driver.panel_stop()}".rstrip()

    @property
    def _port_hangs(self) -> bool:
        """Whether its own network port is known to, and then its panel may be dead too."""
        return bool(getattr(self._driver, "own_port", "")) and self._driver.on_own_port

    def _may_go(self, item: _Item) -> bool:
        """Whether an instrument whose commands the user hasn't accepted takes this."""
        exempt = item.only_reads_outputs or item.authority.route == "safe"
        return exempt or self._accepted_by_user

    def _check_accepted(self, item: _Item) -> None:
        """Refuse a call to an identified instrument whose commands come from its manual
        and that nobody has confirmed, unless its entry says that the user accepts that
        (``UnitConfig.unconfirmed``). Every stop goes, and so do the reads of its outputs
        that let it be stopped, removed or left for a restart."""
        if self._may_go(item):
            return
        assert self.state.identity is not None
        untested = f" {TURN_OFF_UNTESTED}" if self._output_bearing else ""
        raise Refused(
            f"{self.unit.name} is {self.state.identity.named}.{untested}"
            f" {self._way_to_accept()}"
        )

    def _unattended(self, item: _Item) -> bool:
        """Whether Beamfind does this by itself on an instrument that nobody has
        confirmed. It then only asks who it is and reads its outputs: what else a
        connection needs waits for somebody's call, which can name what failed. A stop
        that is due isn't held back."""
        authority = item.authority
        alone = authority.session is None and authority.route != "safe"
        return alone and self.unconfirmed

    def _may_set_up(self, item: _Item) -> bool:
        """Whether a new connection's set-up may go out for this item. On an instrument
        that nobody has confirmed, it waits for somebody's call, and for the user to
        accept the instrument's commands."""
        # One that a page only tries is asked who it is, and no more.
        tried = item.authority is LOOK and item.only_reads_outputs
        return self._accepted_by_user and not (tried or self._unattended(item))

    def _way_to_accept(self) -> str:
        """What that means until the user accepts it, and how they do."""
        how = (
            "is refused until the user accepts that. If they do, add `unconfirmed = true`"
            " to its entry with bench_file_edit and restart Beamfind."
        )
        if not self._output_bearing:
            return f"Every call {how}"
        stop = f"{self.unit.name}_{self._driver.turn_off_suffix}"
        return f"Every call but a turn-off {how} {stop} and bench_safe still work."

    def _connect(self, item: _Item, ctx: SequenceContext) -> None:
        """Run on_connect, the generation's protective set-up.

        If it fails without a transport fault, a read-only call goes on with a note
        (so status still works), and a call that writes is refused: each item retries
        it until it succeeds. A fault (ambiguous I/O, a lost device) or a cancelled
        caller stops the item as usual.
        """
        ctx._stage = "on_connect"
        self.state.changed += 1  # it may install caps, also once the user reclaimed it
        try:
            with ctx._as_worker():
                self._driver.on_connect(ctx)
        except Exception as e:
            transport = self._transport
            faulted = ctx._gone is not None or transport is None or transport.poisoned
            if faulted or isinstance(e, Cancelled):
                raise
            generation = self.state.generation
            if item.writes:
                by_hand = ", stop at the panel."
                if self._port_hangs:
                    by_hand = f": {self._by_hand()}"
                # A unit with outputs: say what still turns them off (the turn-off
                # rule); one without has none to turn off.
                turning_off = (
                    ". Try bench_safe to stop all switchable outputs. Check that they"
                    f" read off. If that fails{by_hand}"
                    if self._output_bearing
                    else ""
                )
                raise Refused(
                    f"{self.unit.name}'s set-up on connection {generation} (on_connect)"
                    f" failed, so calls that write are refused until it succeeds:"
                    f" {_describe(e)}{turning_off}"
                ) from e
            log.warning(
                "%s: on_connect failed; %s goes on read-only: %s",
                self.unit.name,
                item.label,
                _describe(e),
            )
            self._connect_notice = (
                f"on_connect hasn't completed on connection {generation}: its"
                " protections may not be installed, so calls that write are refused"
                " until it does"
            )
            self._notice(self._connect_notice, once=True)
            ctx.note(
                f"{self.unit.name}'s set-up (on_connect) didn't complete:"
                f" {_describe(e)}; calls that write are refused until it does"
            )
            return
        self._on_connect_done = True
        self._withdraw_connect_notice()

    def _withdraw_connect_notice(self) -> None:
        """Drop the standing notice once on_connect has run, or its connection has
        closed. The list is replaced, not changed, so a reader never sees it change."""
        text, self._connect_notice = self._connect_notice, None
        if text is not None:
            self._edit_notices(lambda notices: [n for n in notices if n != text])

    def _open(self, *, stop: bool = False) -> None:
        """Open a new connection: whatever ``open_transport`` returns now, never a
        closed transport again (a re-enumerated device has a new node, Task 5).

        Anything it raises is the open's failure, ``DiscoveryError`` (which isn't a
        TransportError) included; ``_after`` sorts them out.
        """
        transport = self._open_transport()
        self._node = getattr(transport, "node", None) or self._node
        self._usb_path = getattr(transport, "usb_path", None) or self._usb_path
        self._networked = getattr(transport, "networked", False) is True
        if hasattr(transport, "waits_for_bus"):
            transport.waits_for_bus = stop
        if self._networked:
            self._usb_path = None  # an earlier transport's
        try:
            with self._device_lock(getattr(transport, "usb_path", None)):
                transport.open()
        except BaseException:
            self._audit_opening_clear(transport)
            try:
                transport.close()
            except Exception as e:  # noqa: BLE001 - the open's own error matters more
                log.warning("%s: closing a failed open: %s", self.unit.name, e)
            raise
        self._audit_opening_clear(transport)
        self._transport = transport
        if self._recovery is not None:
            self._recovery.opened(transport)
        self._unidentify()
        self._new_connection()

    def _new_connection(self) -> None:
        """Begin the next connection generation, on a link just opened, or on one whose
        instrument has restarted (``_observe_identity``, ``restarted``)."""
        self._on_connect_done = False
        state = self.state
        # A new connection drops what was cached about the last one (Design 5.2),
        # the record of the channels this service turned on included: a channel
        # live on a new connection counts as found on, since a power cycle with
        # Output Recall on may have brought it back by itself (bench 2026-12-13).
        # Replaced, not cleared, so a reader never sees it change. Dropped before
        # the generation moves, so bench_status, which reads the generation first
        # and without the lock, never pairs the new one with the old snapshot.
        state.changed += 1
        state.snapshot = None
        state.snapshot_at = None
        state.off_verified = False
        state.turned_on_by = {}
        with self._lock:
            self._drop_background("a new connection was opened")
            self.state.generation += 1
            generation = self.state.generation
            self.state.connection_notes = []
        state.connected = True
        self._last_good_wall = time.time()
        try:
            self._on_generation(self.unit.name, generation)
        except BaseException:
            log.exception(
                "%s: on_generation failed for connection %d; closing it",
                self.unit.name,
                generation,
            )
            self._close()
            raise

    def _audit_opening_clear(self, transport: Transport) -> None:
        """Audit the clear the transport's ``open()`` sent by itself, if it reports
        one (``opening_clear``): as the worker's own command, answered or not,
        without sending another. A transport that sends none reports none."""
        attempt = getattr(transport, "opening_clear", None)
        if not isinstance(attempt, ClearAttempt):
            return
        errors = [] if attempt.error is None else [_describe(attempt.error)]
        try:
            self._journal.audit(None, self.unit.name, attempt.text, None, errors)
        except JournalError as e:
            log.error(
                "%s: the audit log couldn't record %r: %s",
                self.unit.name,
                attempt.text,
                e,
            )

    def _startup_wait(self) -> float:
        """After the transport's own opening probes and before the worker's
        first query, wait once for what the earlier run may have left running.
        Returns the time waited.

        That is a busy marker for this unit (``Journal.busy_until``), which a run
        leaves only if it died inside ``SequenceContext.busy`` or couldn't journal
        the clearing: until its time has passed on the ``wall`` clock, at most
        ``BUSY_WAIT_MAX_S``, so nothing, the identity query included, interrupts an
        operation such as a scope's transfer (``_busy_wait``). Recheck the wall
        after each sleep because the monotonic clock can run ahead of it."""
        if self._startup_waited:
            return 0.0
        self._startup_waited = True
        marker = self._busy_wait()
        if marker is None:
            return 0.0
        until, limit = marker
        waited = 0.0
        while True:
            wait = min(until - self._wall(), limit - self._clock())
            if wait <= 0:
                return waited
            self._sleep(wait)
            waited += wait

    def _busy_wait(self) -> tuple[float, float] | None:
        """The marker's wall expiry and a single monotonic deadline for the
        whole wait, or None if no live marker stands. Log and journal it once.

        A file that can't be read is logged and not waited on: it is no sign
        that a marker stands, and the wait would hold up every item on the unit, a
        turn-off included, for up to ``BUSY_WAIT_MAX_S``. At worst the first query
        then meets a unit still busy, and its fault goes to recovery as any does."""
        try:
            until = self._journal.busy_until(self.unit.name)
        except Exception as e:  # noqa: BLE001 - unreadable: logged, not waited on
            log.warning(
                "%s: couldn't read the busy marker an earlier run may have left (%s);"
                " not waiting for it",
                self.unit.name,
                _describe(e),
            )
            return None
        if until is None:
            return None
        limit = self._clock() + BUSY_WAIT_MAX_S
        left = until - self._wall()
        if not left > 0:
            return None
        wait = min(left, BUSY_WAIT_MAX_S)
        message = (
            f"a busy marker an earlier run left says {self.unit.name} may be busy for"
            f" another {left:.1f} s; waiting {wait:.1f} s before the first query"
        )
        log.warning("%s: %s", self.unit.name, message)
        try:
            self._journal.event("notice", self.unit.name, {"notice": message})
        except JournalError as e:
            log.error(
                "%s: the audit log couldn't record the busy wait: %s", self.unit.name, e
            )
        return until, limit

    def _startup(self, ctx: SequenceContext) -> None:
        """Start-up's own sequence: once opened, identified and connected, a snapshot.
        An instrument that nobody has confirmed gives only its outputs' states."""
        read = self._driver.snapshot
        if self._unattended(ctx._item):
            read = self._driver.idle_read()
            if read is None:  # it has no outputs
                return
        snapshot = read(ctx)
        self.state.snapshot = snapshot
        self.state.snapshot_at = time.time()

    def _startup_ended(self, error: BaseException | None) -> None:
        """End INITIALIZING: OK if the unit is identified, ABSENT if not. A fault
        during start-up, or an item that raced it, may already have set the health."""
        with self._lock:
            initializing = self.state.health is Health.INITIALIZING
        identified = self._transport is not None and self._identified
        if initializing:
            if identified:
                self._set_health(Health.OK, "identified at start-up")
            else:
                why = "it wasn't identified" if error is None else _describe(error)
                self._set_health(Health.ABSENT, f"start-up couldn't identify it: {why}")
        if identified and error is not None:
            self._notice(f"start-up didn't finish: {_describe(error)}")

    def _generation(self, ctx: SequenceContext) -> int:
        return self.state.generation

    def _observe_identity(self, ctx: SequenceContext, reply: str) -> None:
        """An ``*IDN?`` reply on the open connection, from any query: the driver's
        identify, a direct query, recovery's or emergency_off's. Accepted, it
        replaces the identity record, the only way the record is set, and
        identifies the connection, except in the worker's own identify (the
        ``identify`` stage), where ``_confirm_identity`` does that once it has
        checked identify's return. Refused (any failure of the check counts), the
        connection is unidentified (``_unidentify``) and the refusal is raised, so
        the call fails with it, naming the fields that failed, rather than with
        what that leaves refused.

        Firmware that nobody has confirmed, where the last reply on this connection gave
        a confirmed one, means that it restarted: a new connection begins, which ends
        every grant and cover for it. A call that may not go on with that ends here, with
        nothing more sent."""
        try:
            identity = self._driver.check_identity(reply)
        except Exception as e:
            self._refused_reply = reply
            if self._identified:  # an identify that fails reports itself
                log.warning(
                    "%s: it said that it's %r, which its identity check refuses (%s): the"
                    " connection is unidentified until it passes again",
                    self.unit.name,
                    reply,
                    _describe(e),
                )
            self._unidentify()
            raise
        with self._lock:
            self.state.ever_identified = True
        if (changed := self._changed_places(identity)) or (
            identity.unconfirmed
            and not self.unconfirmed
            and self._notes_queued == self.state.generation
        ):
            self._new_connection()
        self.state.identity = self._last_identity = identity
        self._identity_reply = reply
        if changed:  # whoever notices it, a timer too
            start = f"{self.unit.link} now says"
            self._edit_notices(
                lambda notices: [
                    *(notice for notice in notices if not notice.startswith(start)),
                    changed,
                ]
            )
        if changed and ctx.authority.route == "safe":
            ctx._changed = changed
        elif changed and ctx.authority.route != "none":
            raise Refused(
                f"{changed} Nothing was sent, as this was approved for that one"
            )
        elif changed:
            ctx.note(changed)
        if ctx._stage != "identify":
            self._identified = True
            self._accepted(identity)
            try:
                self._check_accepted(ctx._item)
            except Refused as e:
                ctx._ended, ctx._skip_errors = str(e), True
                raise

    def _changed_places(self, identity: Identity) -> str:
        """What to say if one with outputs, at an address behind an adapter, is another
        one of its family than the one that answered last."""
        last = self._last_identity
        if (
            last is None
            or not self._output_bearing
            or not getattr(self._transport, "asks_behind", False)
            or (last.row, last.serial) == (identity.row, identity.serial)
        ):
            return ""
        return (
            f"{self.unit.link} now says that it's a {identity.row.idn_model}, serial number"
            f" {identity.serial}, and it was a {last.row.idn_model}, serial number"
            f" {last.serial}. If the one before was on, it still is. Check it at its panel."
        )

    def _confirm_identity(self, identity: Identity | None) -> None:
        """After the driver's identify: the connection is identified, and the write
        gate opens, only if the latest ``*IDN?`` reply on it was accepted (the
        record, which only ``_observe_identity`` sets) and identify returned that
        same identity. Until then nothing but ``*IDN?`` went out. Anything else is
        refused, with nothing written."""
        record = self.state.identity
        if record is not None and identity == record:
            self._identified = True
            self._accepted(record)
            return
        self._unidentify()
        latest = "wasn't accepted" if record is None else f"names {record!r}"
        raise Refused(
            f"{self.unit.name}'s identity wasn't confirmed on this connection: its"
            f" driver's identify gave {identity!r}, but its latest answer"
            f" {latest}; nothing was written"
        )

    def _accepted(self, identity: Identity) -> None:
        """The connection is identified as ``identity``: the record is set and the
        write gate open, wherever that happened (the worker's identify, a re-check,
        recovery's, a delegated emergency_off). The driver's untested notice for it
        stands, in place of any other. On the generation's first accepted identity
        only, that notice and the driver's notes for the connection are queued for
        its first delivered result (``_deliver``, ``take_connection_notes``): one
        accepted again on the same connection queues nothing."""
        if not self._accepted_by_user:
            # On another firmware than when it was set up: nothing the worker does by
            # itself goes to it any more, such as a hand-back.
            self._on_connect_done = False
        notice = self._driver.untested(identity)
        if getattr(self._driver, "untried", "") and not identity.unconfirmed:
            notice = self._driver.untried_notice(identity)
        if notice is not None and not self._accepted_by_user:
            notice += f" {self._way_to_accept()}"
        self._stand_untested(notice)
        # A power-on may have ended the previous item before it could recheck.
        reason, self._reidentify_after = self._reidentify_after, None
        if reason and self._on_connect_done:
            with self._lock:
                if self.state.health is Health.OK:
                    self._apply_health(Health.OK, f"identified again after {reason}")
        generation = self.state.generation
        away, self.state.no_answer_at = self.state.no_answer_at, None
        if self._notes_queued == generation:
            return
        again, self._notes_queued = self._notes_queued is not None, generation
        notes = [] if notice is None else [notice]
        if away is not None and again:
            since = self.state.health_since
            notes.append(
                f"{self.unit.name} is back, after being off or unplugged since"
                f" {clock_or_date(since if self.state.unreachable else away)}. Its settings"
                " may be its power-on ones, and approvals for it have ended."
            )
        notes += self._driver.connection_notes(identity)
        with self._lock:
            self.state.connection_notes = notes

    def _stand_untested(self, notice: str | None) -> None:
        """Make ``notice`` the unit's one standing untested notice, or with None,
        withdraw it. The list is replaced, not changed, and only if it changes."""
        with self._lock:
            notices = self.state.notices
            kept = [n for n in notices if not n.startswith(UNTESTED) or n == notice]
            if notice is not None and notice not in kept:
                kept.append(notice)
            if kept != notices:
                self.state.notices = kept

    def _unidentify(self) -> None:
        """No accepted identity on this connection: the record goes, with its
        untested notice, and nothing more is written on it until a fresh ``*IDN?``
        reply is accepted."""
        self.state.identity = None
        self._identified = False
        self._identity_losses += 1  # an approved call's sequence checks it
        self._stand_untested(None)

    def _close(self) -> None:
        transport, self._transport = self._transport, None
        self._unidentify()
        self._reidentify_after = None
        self._on_connect_done = False
        self.state.connected = False
        with self._lock:
            self.state.connection_notes = []
        self._withdraw_connect_notice()
        if transport is not None:
            try:
                transport.close()
            except Exception as e:  # noqa: BLE001 - it is closed either way
                log.warning("%s: closing the transport: %s", self.unit.name, e)

    # Faults, recovery and health

    def _after(
        self,
        item: _Item,
        ctx: SequenceContext,
        error: BaseException | None,
        collected: BaseException | None,
        stage: str,
        health_at_start: Health,
    ) -> BaseException | None:
        """Deal with a transport fault the item met, and report it (Design 13).
        Returns the error to hand the caller."""
        # The connection that met the fault, for its report: a quarantine
        # incident's probe may open another before the report is made.
        where = (self._node, self._usb_path, self._last_good_wall)
        generation = self.state.generation
        gone = ctx._gone or _find(error, DeviceGone) or _find(collected, DeviceGone)
        self.state.missing = gone is not None
        transport = self._transport
        tried: str | None = None
        command = ctx._in_flight
        # With an output that it knows to be on, it says so, and nothing is taken for off.
        known_on = self.state.maybe_on or self.standing_timers()
        lost = self._no_answer(ctx, error, stage) or (
            stage == "identify"
            and not (known_on or self.state.left_on or ctx.turn_off_waiting)
            and self._is_still_silent(ctx, error)
        )
        off = lost and not known_on
        silent = lost and self._plainly_off(ctx, error)
        calm = silent and not (known_on or self.state.left_on)
        said = self._note_silence(error) if silent else ""
        if error is not None and stage in ("open", "identify") and not silent:
            self.state.no_answer_at = None
        why = None if error is None else _describe(error)
        if off:
            why = (
                f"it didn't answer during {item.label}, so it's probably switched off or"
                f" not connected ({why})"
            )
        if gone is not None:
            tried = self._lost(item, ctx, gone)
            if off:
                self._unreachable(why)
        elif transport is not None and transport.poisoned:
            ambiguous = (
                ctx._ambiguous
                or _find(error, AmbiguousIO)
                or _find(collected, AmbiguousIO)
            )
            if ambiguous is None:  # poisoned some other way, such as a failed clear
                detail = "no error" if error is None else _describe(error)
                ambiguous = AmbiguousIO(
                    "read", command or "", f"the transport needs recovery: {detail}"
                )
            command = ambiguous.command or command
            tried = self._recover(item, ctx, ambiguous, off=off)
            if not lost and ctx._gone is not None and ctx._gone.nobody:
                # Its recovery asked once more, and not one byte came either.
                silent, said = True, self._note_silence(None)
                calm = not (known_on or self.state.left_on)
        elif error is not None and stage == "open":
            tried = f"opened it afresh, which failed: {_describe(error)}"
            self._unreachable(
                why if off else f"couldn't open it for {item.label}: {why}"
            )
        # A wrong name in a call that isn't a stop, or a bus too busy to ask: nothing that
        # was read or approved counts any more, but the connection stays while it's whole,
        # so that a stop's OFF still goes first.
        stands = (
            error is not None
            and stage == "identify"
            and ctx._proven is not None
            and self._transport is not None
            and not self._transport.poisoned
        )
        if stands:
            self._new_connection()
        elif error is not None and stage in ("open", "identify"):
            self._close()  # any failure while opening or identifying closes it
            if stage == "identify" and gone is None and ctx._gone is None:
                from beamfind.instruments.base import ToolError

                if isinstance(error, ToolError):
                    label = getattr(self._driver, "instrument_label", "instrument")
                    detail = "\n".join(error.lines(instrument=label))
                    reason = f"{type(error).__name__}: {detail}"
                else:
                    reason = _describe(error)
                self._unreachable(
                    why
                    if off
                    else f"its identity check failed during {item.label}: {reason}"
                )
                if tried is None and isinstance(error, TransportError):
                    tried = "closed the transport; the next call opens it again"
        if not self._identified and (error is not None or tried is not None):
            # Open can fail before the driver's first call. Let the driver
            # invalidate readings and give the operator its stop instructions.
            failed = getattr(self._driver, "on_link_failure", None)
            if failed is not None:
                failed(ctx, calm=calm)
            elif (
                silent
                and not calm
                and (stop := getattr(self._driver, "panel_stop", str)())
            ):
                ctx.note(stop)
        if stands:
            self.state.identity, self._identified = ctx._proven, True
            self._accepted(ctx._proven)
        if tried is not None and self._recovery is not None:
            with self._lock:
                begins = (
                    self.state.health is Health.QUARANTINED and self._incident is None
                )
            if begins:
                tried += f"; {self._run_incident(ctx)}"
        fault = None
        if tried is None:
            if self._transport is not None and not self._transport.poisoned:
                self._last_good_wall = time.time()
            self._end_quarantine_if_verified(item)
        else:
            fault = self._fault(ctx, command, tried, where)
            label = getattr(self._driver, "instrument_label", "instrument")
            lines = fault.lines(instrument=label)
            if calm:  # nothing's wrong, so that's for the log only
                log.info("%s: %s", self.unit.name, "\n".join([str(why), *lines]))
                known = (ctx._reopening, str(ctx._gone))
                ctx._notes = [n for n in ctx._notes if n not in known]
                step = getattr(self._driver, "if_it_is_on", None)
                if gone is None and step:  # the port was there
                    ctx.note(step)
                if self._on_a_shared_bus and isinstance(error, AmbiguousIO):
                    ctx.note(str(error))  # the bus may have been busy
                if self.unit.address and not self.unit.link:  # which may have moved
                    look = OWN_PORT_STEP.format(self.unit.address)
                    ctx.note(f"next step: {look}")
            else:
                ctx._notes.extend(lines)
                if error is not None:
                    _attach(error, fault)
                elif ctx._link_failed is not None:
                    ctx._link_failed()
        with self._lock:
            still_wedged = self.state.health is Health.WEDGED
            text = self._unavailable_text()
        if (
            error is not None
            and stage in ("open", "identify")
            and health_at_start is Health.WEDGED
            and still_wedged
        ):
            # This call's one reopen attempt failed: the unit is still unavailable.
            unavailable = UnitUnavailable(text, self.state)
            unavailable.__cause__ = error
            unavailable.add_note(f"one reopen was tried: {_describe(error)}")
            if fault is not None:
                _attach(unavailable, fault)
            error = unavailable
        elif silent and isinstance(error, TransportError):
            error.args = (said,)  # what it was is in the log and the health's reason
        if error is not None and stage in ("open", "identify"):
            # A caller deciding when to retry may already have heard of a
            # newer connection by the time it receives this error.
            try:
                error.preparation_generation = generation  # type: ignore[attr-defined]
            except AttributeError:
                pass
        return error

    def _lost(self, item: _Item, ctx: SequenceContext, error: DeviceGone) -> str:
        """The device went away: unplugged, power-cycled or re-enumerated. Close the
        transport and drop what was known about its state. Returns what was tried.

        The unit is absent, unless it was quarantined before this item: that lasts
        until a stop verifies its outputs off or a later recover says OK. The
        quarantine of this item's own escalation (``_escalate``) only let its second
        attempt go ahead, so it ends with that attempt."""
        self._close()
        state = self.state
        state.changed += 1
        state.snapshot = None
        state.snapshot_at = None
        state.off_verified = False
        state.turned_on_by = {}  # replaced, not cleared, so a reader never sees it change
        with self._lock:
            quarantined = state.health is Health.QUARANTINED and not ctx._escalated
        if quarantined:
            until = (
                f": {self.next_step(Health.QUARANTINED)}"
                if self._recovery is not None
                else " until a stop verifies its outputs off"
            )
            self._notice(
                f"{state.name} went away (unplugged, switched off or cut off) during"
                f" {item.label} while quarantined; it stays quarantined{until}"
            )
            return "closed the transport; it stays quarantined"
        state.no_answer_at = None if error.answered else self._wall()
        state.adapter_silent = False
        self._set_health(
            Health.ABSENT,
            f"the device went away during {item.label}: {_describe(error)}",
        )
        return "closed the transport; the next call opens it again"

    def _note_silence(self, error: BaseException | None) -> str:
        """Keep when it didn't answer, and say so."""
        from beamfind.output.readings import absence  # it imports this module

        self.state.no_answer_at = self._wall()
        self.state.adapter_silent = getattr(error, "adapter", False)
        return absence(self)

    @property
    def _on_a_shared_bus(self) -> bool:
        """Whether it's behind a network adapter, where others may be too."""
        return bool(self.unit.address and self.unit.link)

    def _plainly_off(self, ctx: SequenceContext, error: BaseException | None) -> bool:
        """Whether ``_no_answer`` may be said as "it's switched off": not where it's as
        likely something else, such as one in local that wasn't sent the command for
        remote, an adapter that gives another reason, or an address that was changed."""
        if not isinstance(error, AmbiguousIO):
            return not getattr(error, "elsewhere", False)
        if error.phase == "read":
            return self._remote is None or ctx.asked_for
        return error.silent or not self._on_a_shared_bus

    def _no_answer(
        self, ctx: SequenceContext, error: BaseException | None, stage: str
    ) -> bool:
        """Whether opening it, or its first question on a new connection, failed as with
        an instrument that's switched off: there's no such device, a GPIB adapter found
        nobody to take the question, or a serial cable stayed silent, which can't say
        whether anybody is at its end. One that took the question and kept silent is on."""
        if stage == "open":
            return isinstance(error, DeviceGone) or getattr(error, "nobody", False)
        if stage != "identify" or not isinstance(error, AmbiguousIO) or ctx._proven:
            return False
        behind = getattr(self._transport, "asks_behind", False)
        return error.nobody and (behind or error.phase == "read")

    def _is_still_silent(
        self, ctx: SequenceContext, error: BaseException | None
    ) -> bool:
        """Whether one that's known by its cable is probably switched off: a call's first
        question got not one byte, and ``*IDN?`` gets none on a port that's opened again
        either. One that answers there is set aside, as after any lost reply."""
        silent = isinstance(error, AmbiguousIO) and error.silent
        named = self._refused_reply is not None  # a wrong name came before that
        if not (self._by_cable and ctx._proven and silent) or named:
            return False
        self._close()
        ctx._window, ctx.deadline = None, self._clock() + RECOVER_S
        try:
            self._open()
            self._identify(ctx)
        except AmbiguousIO as again:
            error.silent = again.nobody
        except DeviceGone:
            return False
        except Exception:
            log.exception("%s: asking once more who it is failed", self.unit.name)
            error.silent = False
        else:
            error.silent = False  # it's there
        ctx._ambiguous = error  # whatever came of asking again
        return error.silent

    def _recover(
        self, item: _Item, ctx: SequenceContext, error: AmbiguousIO, *, off: bool
    ) -> str:
        """Run the driver's recover, the only I/O after ambiguous I/O, with a deadline
        of its own; its answer sets the health. Returns what was tried. Nothing goes to
        an instrument that has to be opened again first (``_reopens``)."""
        self.state.changed += 1
        if self._reopens:
            if ctx.out_of_step is not None:  # and no second try put that right
                ctx.note(f"Take every output as unknown. {self._by_hand()}")
            return self._set_aside(item, error, off=off)
        ctx._stage = "recover"
        ctx.deadline = self._clock() + RECOVER_S
        ctx._window = None
        ctx._recovering = True
        failure: str | None = None
        result: object = None
        try:
            result = self._driver.recover(ctx, error)
        except BaseException as e:  # a failed recovery quarantines; it's logged
            gone = _find(e, DeviceGone)
            if gone is not None:
                ctx._gone = ctx._gone or gone
                return f"recovery found the device gone; {self._lost(item, ctx, gone)}"
            log.exception(
                "%s: recover failed after %s; quarantined", self.unit.name, item.label
            )
            failure = _describe(e)
        finally:
            ctx._recovering = False
        transport = self._transport
        if failure is not None or not (
            isinstance(result, Health)
            and result in (Health.OK, Health.QUARANTINED, Health.WEDGED)
        ):
            tried = (
                f"recover failed ({failure})"
                if failure is not None
                else f"recover returned {result!r}, not ok, quarantined or wedged"
            )
            health = Health.QUARANTINED
        elif result is Health.OK and (transport is None or transport.poisoned):
            tried = "recover returned ok, but the transport still needs recovery"
            health = Health.WEDGED
        else:
            assert isinstance(result, Health)
            health = result
            tried = f"recover returned {health}"
        if health is Health.WEDGED and self._recovery is not None:
            # No reopen per call: its quarantine incident resets the link instead.
            health = Health.QUARANTINED
            tried += "; an instrument that comes back by re-enumeration is quarantined instead"
        reason = f"{_describe(error)} during {item.label}"
        with self._lock:
            current = self.state.health
        if health is Health.OK:
            if current in (Health.QUARANTINED, Health.WEDGED):
                self._set_health(Health.OK, f"recovered after {reason}")
            return tried
        self._close()
        tried += "; closed the transport"
        if health is Health.WEDGED and current is Health.QUARANTINED:
            # Only OK from recover, or a stop verifying all off, ends a quarantine.
            self._notice(
                f"{self.unit.name} wedged again ({reason}) while quarantined; it stays"
                " quarantined"
            )
        else:
            self._set_health(health, reason)
        return tried

    def _set_aside(self, item: _Item, error: AmbiguousIO, *, off: bool) -> str:
        """After a lost reply on an instrument that ``_reopens``: close the link with
        nothing more sent, and forget what was read. Only a stop opens it again. One
        without outputs has no stop, so it's absent and its next call does, and so is one
        that's probably switched ``off``. Returns what was done."""
        self._close()
        state = self.state
        # One that answers only in remote may be silent because Local was pressed.
        asks = getattr(self._driver, "identity_sequence", None)
        in_local = self._by_cable and asks is not None and asks.remote is not None
        state.silent = error.silent and not in_local
        state.changed += 1
        state.snapshot = None
        state.snapshot_at = None
        state.off_verified = False
        state.turned_on_by = {}  # replaced, not cleared, so a reader never sees it change
        if off:
            self._unreachable(_describe(error))  # in plain words soon (``_after``)
        else:
            health = Health.QUARANTINED if self._output_bearing else Health.ABSENT
            self._set_health(health, f"{_describe(error)} during {item.label}")
        return (
            "closed the transport with nothing more sent, since its link isn't cleared but"
            " opened again"
        )

    def _unreachable(self, reason: str) -> None:
        """The unit couldn't be opened or identified: ABSENT, unless it is quarantined
        or wedged, which only recovery or a stop that reads every output off ends."""
        with self._lock:
            if self.state.health in (Health.QUARANTINED, Health.WEDGED):
                return
        self._set_health(Health.ABSENT, reason)

    def _end_quarantine_if_verified(self, item: _Item) -> None:
        """End a quarantine or wedge after a stop, bench_safe's or the instrument's own,
        confirms that every switchable output is off without a fault."""
        if item.authority.route != "safe" or not self.state.off_verified:
            return
        transport = self._transport
        if transport is None or transport.poisoned:
            return
        with self._lock:
            unhealthy = self.state.health in (Health.QUARANTINED, Health.WEDGED)
        if unhealthy:
            self._set_health(
                Health.OK, f"{item.label} verified every switchable output off"
            )

    def _run_incident(self, ctx: SequenceContext) -> str:
        """Begin a quarantine incident in the item that met the fault, right after
        recover quarantined the unit. Returns what it did, in words, for the fault
        report."""
        assert self._recovery is not None
        return self._recovery.begin(ctx)

    def _set_incident(self, incident: QuarantineIncident | None) -> None:
        with self._lock:
            self._incident = incident

    def _journal_notice(self, text: str) -> None:
        """Log a notice and journal it, without its standing in the unit's list."""
        log.warning("%s: %s", self.unit.name, text)
        try:
            self._journal.event("notice", self.unit.name, {"notice": text})
        except JournalError as e:
            log.error(
                "%s: the audit log couldn't record a notice: %s", self.unit.name, e
            )

    def _turn_off_waiting(self) -> str | None:
        """The label of a turn-off queued behind the running item, or None: bench_safe's,
        a unit's own, the service timer's or the clean stop's (a SAFE item, not the
        startup's)."""
        with self._lock:
            return next((i.label for i in self._pending if i.turn_off), None)

    def _fault(
        self,
        ctx: SequenceContext,
        command: str | None,
        tried: str,
        where: tuple[str | None, str | None, float | None],
    ) -> TransportFault:
        """The report on a transport fault on the connection ``where`` describes
        (its node, USB path and when it last answered without one), with the
        kernel's lines since then."""
        node, usb_path, last_good_wall = where
        # journalctl may take JOURNALCTL_TIMEOUT_S on this thread, so a waiting
        # turn-off would wait for a report that is only advice (final review F27).
        turn_off_waiting = self._turn_off_waiting()
        if usb_path is None:
            lines: tuple[str, ...] = (
                "no USB path is known: it hasn't been found since the service started",
            )
        elif turn_off_waiting:
            skipped = (
                "not read: a turn-off is waiting, and reading the kernel log can take"
                f" up to {JOURNALCTL_TIMEOUT_S:g} s"
            )
            lines = (skipped,)
        else:
            since = ctx._started_wall
            if last_good_wall is not None:
                since = min(since, last_good_wall)
            try:
                lines = tuple(self._kernel_log(usb_path, since))
            except Exception as e:  # noqa: BLE001 - the report goes on without them
                lines = (f"the kernel log couldn't be read: {_describe(e)}",)
        with self._lock:
            health = self.state.health
        return TransportFault(
            unit=self.unit.name,
            node=node,
            usb_path=usb_path,
            command=command,
            tried=tried,
            kernel_lines=lines,
            next_step=self.next_step(health),
            networked=self._networked,
        )

    def _set_health(self, health: Health, reason: str) -> None:
        """Change the health, with its reason and time, announce a unit found absent or
        set aside to ``on_unreachable``, and journal the change as a notice. The worker
        thread calls it."""
        with self._lock:
            changed, previous = self._apply_health(health, reason)
        if not changed:
            return
        if health in (Health.ABSENT, Health.QUARANTINED, Health.WEDGED):
            try:  # before the journal, which can wait on the disk
                self._on_unreachable(self.unit.name, health)
            except Exception:
                log.exception("%s: on_unreachable failed", self.unit.name)
        level = logging.INFO if health is Health.OK else logging.WARNING
        log.log(level, "%s is %s: %s", self.unit.name, health, reason)
        try:
            self._journal.event(
                "notice",
                self.unit.name,
                {"health": str(health), "previous": str(previous), "reason": reason},
            )
        except JournalError as e:
            log.error(
                "%s: the audit log couldn't record the health change: %s",
                self.unit.name,
                e,
            )

    def _apply_health(self, health: Health, reason: str) -> tuple[bool, Health]:
        """With the lock held: set the health. The same health again keeps its time,
        and a quarantine or wedge keeps its first reason too (what was in flight).
        A change to any health but OK ends every background item's schedule."""
        state = self.state
        previous = state.health
        if health is previous:
            if health not in (Health.QUARANTINED, Health.WEDGED):
                state.health_reason = reason
            return False, previous
        state.health = health
        state.health_reason = reason
        state.health_since = time.time()
        if health is not Health.OK:
            self._drop_background(f"{state.name} is {health}")
        return True, previous

    def _unavailable_text(self) -> str:
        """With the lock held: "<unit> is <health> since <time>: <reason>; <next>",
        with where a quarantine incident's recovery stands before the next step."""
        state = self.state
        since = (
            "start-up"
            if state.health_since is None
            else time.strftime("%H:%M:%S", time.localtime(state.health_since))
        )
        reason = state.health_reason or "no reason was recorded"
        incident = self._incident
        if (
            state.health is Health.QUARANTINED
            and incident is not None
            and incident.outcome is not None
        ):
            reason += f"; {incident.outcome}"
        return (
            f"{state.name} is {state.health} since {since}: {reason};"
            f" {self.next_step(state.health)}"
        )

    def next_step(self, health: Health) -> str:
        """What the user can do about the unit in ``health``."""
        if health is Health.QUARANTINED and self._recovery is not None:
            return self._recovery.next_step
        if health is Health.QUARANTINED and self._reopens:
            return A_STOP_OPENS_IT
        if health is Health.ABSENT and self.unit.address and not self.unit.link:
            first = f"{self._by_hand()} Then " if self._port_hangs else ""
            look = OWN_PORT_STEP.format(self.unit.address)
            return f"{first}{look}. The next call connects again"
        if health is Health.ABSENT and self._driver.absent_next_step is not None:
            return self._driver.absent_next_step
        return NEXT_STEPS[health]

    def _notice(self, text: str, *, once: bool = False) -> None:
        """A report for status and bench_status, also journaled as a notice. With
        ``once``, a notice already standing isn't logged or journaled again. The list
        is replaced under the lock, as every writer does (``reclaimed``)."""
        with self._lock:
            standing = text in self.state.notices
            if not standing:
                self.state.notices = [*self.state.notices, text]
        if standing and once:
            return
        self._journal_notice(text)

    # The commit gate and the journal

    def _commit(
        self,
        ctx: SequenceContext,
        effect: Effect,
        detail: dict,
        values: dict[str, ChannelLimit | LevelRange],
        timer_s: float | str | None = None,
    ) -> str:
        """The point of no return (``SequenceContext.commit``), in three steps (final
        review F4):

        1. Under the item's lock, every check (``_commit_check``). The item is then
           committing, not yet committed.
        2. The intent, written and synced outside the lock, so that a caller going
           away, stop() and bench_safe don't wait for the sync.
        3. Under the lock again, every check again, ``authorize`` included, which
           checks the grant's expiry too: what happened during the sync refuses the
           call now. Then the commit point (``_commit_point``), which a bench_safe
           begun during that check still refuses. A refusal journals the intent's
           outcome as failed, since nothing was sent, and raises. Otherwise the
           item is committed.
        """
        item = ctx._item
        for channel, value in values.items():
            if not isinstance(value, (ChannelLimit, LevelRange)):
                raise TypeError(
                    f"{channel}'s final values must be a ChannelLimit or a"
                    f" LevelRange, not {value!r}"
                )
        if len({type(value) for value in values.values()}) > 1:
            raise TypeError("one commit's final values are all of one kind")
        with item.lock:
            generation = self._commit_check(ctx, effect, values, timer_s)
            item.state = _ItemState.COMMITTING
        op_id = self._write_intent(
            item, generation, effect, values.keys(), values, detail
        )
        refusal: BaseException | None = None
        with item.lock:
            try:
                self._commit_check(ctx, effect, values, timer_s, written=True)
                begun = (
                    (values or self.unit.limits) if effect is Effect.ENERGIZE else ()
                )
                self._commit_point(ctx, op_id, generation, NOTHING_SENT, begun)
            except BaseException as e:  # noqa: BLE001 - journaled as failed, then raised
                refusal = e
                if item.state is _ItemState.COMMITTING:
                    item.state = _ItemState.RUNNING
        if refusal is not None:
            self._refused_after_intent(ctx, op_id, refusal, AFTER_INTENT)
        ctx._writes_at_commit = len(ctx._writes)
        return op_id

    def _commit_limits(
        self,
        ctx: SequenceContext,
        before: Mapping[str, ChannelPolicy],
        after: Mapping[str, ChannelPolicy],
        detail: dict,
        recheck: Callable[[], str | None],
    ) -> str:
        """A raise's point of no return (``SequenceContext.commit_limits``): the
        steps ``_commit`` takes, with ``authorize_limits`` in place of
        ``authorize`` (ruling F8), and the tool's ``recheck`` between the intent
        and the second check, outside the item's lock. Both checks and the intent
        use one copy of ``before`` and ``after``, taken as it begins; a proposal
        that no longer matches it at the second check is refused."""
        item = ctx._item
        authority = item.authority
        for name, policies in (("before", before), ("after", after)):
            if not isinstance(policies, Mapping) or not all(
                isinstance(policy, Mapping) for policy in policies.values()
            ):
                raise TypeError(
                    f"a raise's {name} maps each channel to its policy, not"
                    f" {policies!r}"
                )
        if not isinstance(detail, dict):
            raise TypeError(f"a raise's detail is a dict, not {detail!r}")
        if taken := sorted(detail.keys() & _RAISE_KEYS):
            raise ValueError(
                f"a raise's detail can't set {', '.join(taken)}: the gate records them"
            )
        if not callable(recheck):
            raise TypeError(f"a raise's recheck must be callable, not {recheck!r}")
        # The one copy the checks and the intent use (Sol's review of Task 8).
        proposed = _policies_copy(before), _policies_copy(after)
        record = {
            "kind": LIMITS_RAISE,
            "before": _policies_json(proposed[0]),
            "after": _policies_json(proposed[1]),
            **detail,
        }

        def authorize(generation: int) -> None:
            self._authorize_limits(
                authority, self.unit.name, generation, proposed[0], proposed[1]
            )

        with item.lock:
            generation = self._commit_check(
                ctx, Effect.ENERGIZE, {}, None, authorize=authorize
            )
            item.state = _ItemState.COMMITTING
        op_id = self._write_intent(
            item, generation, Effect.ENERGIZE, proposed[1].keys(), {}, record
        )
        refusal: BaseException | None = None
        try:
            reason = recheck()
            if reason is not None:
                if not isinstance(reason, str):
                    raise TypeError(
                        f"a raise's recheck returns a reason or None, not {reason!r}"
                    )
                raise Refused(reason)
        except BaseException as e:  # noqa: BLE001 - journaled as failed, then raised
            refusal = e
            self._uncommit(item)
        else:
            with item.lock:
                try:
                    self._raise_checked_again(ctx, authorize)
                    now = _policies_json(before), _policies_json(after)
                    if _typed(now) != _typed((record["before"], record["after"])):
                        raise Refused(
                            "the raise's proposal changed after its intent was"
                            f" written; {NOT_APPLIED}"
                        )
                    self._commit_point(ctx, op_id, generation, NOT_APPLIED)
                except BaseException as e:  # noqa: BLE001 - journaled, then raised
                    refusal = e
                    if item.state is _ItemState.COMMITTING:
                        item.state = _ItemState.RUNNING
        if refusal is not None:
            self._refused_after_intent(ctx, op_id, refusal, RAISE_NOT_APPLIED)
        return op_id

    def _raise_checked_again(
        self, ctx: SequenceContext, authorize: Callable[[int], None]
    ) -> None:
        """A raise's second check, with the item's lock held: every check again,
        ``authorize_limits`` included. Its queries may have been sent, so its
        refusals say the raise was never applied."""
        self._commit_check(
            ctx,
            Effect.ENERGIZE,
            {},
            None,
            written=True,
            authorize=authorize,
            nothing=NOT_APPLIED,
        )

    def _commit_point(
        self,
        ctx: SequenceContext,
        op_id: str,
        generation: int,
        nothing: str,
        begun: Iterable[str] = (),
    ) -> None:
        """With the item's lock held, its second check passed: the last checks and
        the transition to COMMITTED, as one step under the worker's lock, with no
        I/O. The App's ``begin_safe`` moves every unit's epoch, and its
        ``_freeze`` publishes, under that lock (``commit_barrier``), so a bench_safe begun,
        a drain, or a freeze published before this step refuses the item, and one
        after it finds the item committed; so do a new connection and the deadline
        passing during the second check (Sol's review of Task 8). ``begun`` are the
        outputs that count as on from here, until a reading after it."""
        item = ctx._item
        with self._lock:
            self._at_commit_point(ctx, generation, nothing)
            item.state = _ItemState.COMMITTED
            item.op_id = op_id
            ctx.op_id = op_id
            owners, known = {*self.state.turned_on_by.values()}, self.state.approvals
            who = item.authority
            self.state.approvals = {op: known[op] for op in owners & known.keys()} | {
                op_id: Approval(who.label, who.route, self._wall())
            }
            self.state.off_verified = False
            ctx._own_before = ctx._sets, self.state.own_on
            alike = [self._driver.driven_with(output) for output in begun]
            self.state.begin(chain(*alike), self._wall())

    def _at_commit_point(
        self, ctx: SequenceContext, generation: int, nothing: str
    ) -> None:
        """``_commit_point``'s checks, with the worker's lock held."""
        if ctx._item.safe_epoch < self.state.safe_epoch:
            raise Refused(STOP_RAN)
        if self.draining:
            raise Refused(RESTARTING)
        if self.state.generation != generation:
            raise Refused(
                f"{self.unit.name}'s connection was replaced during this call;"
                f" {nothing}"
            )
        if self._bench_frozen():
            raise Refused(BENCH_FILE_FROZEN)
        if self.state.left_unread:
            raise Refused(
                f"{self.unit.name} was removed from the bench file during this call;"
                f" {nothing}"
            )
        if ctx.remaining_s() <= 0:
            raise DeadlineExceeded(f"the deadline passed before the commit; {nothing}")

    @contextmanager
    def commit_barrier(self) -> Iterator[None]:
        """Hold off this unit's commit points (``_commit_point``) while the App
        publishes a freeze or begins a bench_safe, so a commit either saw it or
        finished before it; and the record of its first identity, while the App
        retires it for want of one. Brief and in memory, as ``begin_safe`` is."""
        with self._lock:
            yield

    def take_left_on(self, last: Mapping[str, Any]) -> None:
        """What the last run left on (``_note_left_on``), if it's this instrument's."""
        if last["serial"] == self.unit.known_as:
            left = last["outputs"]
            self.state.left_on = {name: Ours(**ours) for name, ours in left.items()}
            self._left_noted = left

    def _note_left_on(self) -> None:
        """Keep on disk which outputs Beamfind turned on and hasn't read off since, so that
        the next run doesn't take them for the user's. Each item that changes them does so
        as it ends, after all that it sends, since a run can die without a stop."""
        state = self.state
        left = {n: asdict(o) for n, o in {**state.left_on, **state.own_on}.items()}
        if left == self._left_noted:
            return
        try:
            self._journal.left_on(self.unit.name, self.unit.known_as, left)
            self._left_noted = left
        except JournalError:
            log.exception("%s: couldn't note what stays on", self.unit.name)

    def _write_intent(
        self,
        item: _Item,
        generation: int,
        effect: Effect,
        channels: Iterable[str],
        values: Mapping[str, ChannelLimit | LevelRange],
        detail: dict,
    ) -> str:
        """Journal and sync a committing item's intent; return its op ID. A failure,
        sorting the channels and formatting the values included, puts the item back
        to running (``_uncommit``), and one the journal reports is a refusal.

        Each kind of value is written by its own fields: a supply's volts and amps,
        a generator's high and low. An armed call's grant's lines for this unit's
        range (``Authority.grant_shown``) go in the detail under ``grant_range``,
        apart from the call's own detail, which may not use that key."""
        authority = item.authority
        op_id: str | None = None
        try:
            # Inside the guarded step, so a failure here can't strand the item as
            # committing (backlog 2's M3).
            if authority.route == "arming" and authority.grant_shown:
                if GRANT_RANGE in detail:
                    raise TypeError(f"a call's own detail can't use {GRANT_RANGE}")
                detail = {**detail, GRANT_RANGE: list(authority.grant_shown)}
            op_id = self._journal.new_op_id()
            self._journal.intent(
                op_id,
                session=authority.session,
                label=authority.label,
                unit=self.unit.name,
                generation=generation,
                effect=effect,
                route=authority.route,
                grant_id=authority.grant_id,
                channels=sorted(channels),
                values={
                    channel: (
                        {"high": value.high, "low": value.low}
                        if isinstance(value, LevelRange)
                        else {"volts": value.volts, "amps": value.amps}
                    )
                    for channel, value in values.items()
                },
                detail=detail,
                tool=item.label,
            )
        except JournalError as e:
            self._uncommit(item)
            reason = f"couldn't journal the intent: {e}"
            # The record may be on disk without its sync; an outcome keeps it from
            # being reported as incomplete for ever.
            if op_id is not None:
                self._journal_failed(op_id, reason)
            raise Refused(reason) from e
        except BaseException:
            self._uncommit(item)
            raise
        return op_id

    def _refused_after_intent(
        self, ctx: SequenceContext, op_id: str, refusal: BaseException, start: str
    ) -> None:
        """Journal an intent a later check refused as failed, its reason after
        ``start`` (what was or wasn't sent), name it in the refusal's audit event,
        and raise the refusal."""
        why = refusal.reason if isinstance(refusal, Refused) else str(refusal)
        self._journal_failed(op_id, f"{start}: {why or _describe(refusal)}")
        ctx._refused_op_id = op_id
        raise refusal

    def _commit_check(
        self,
        ctx: SequenceContext,
        effect: Effect,
        values: dict[str, ChannelLimit | LevelRange],
        timer_s: float | str | None,
        *,
        written: bool = False,
        authorize: Callable[[int], None] | None = None,
        nothing: str | None = None,
    ) -> int:
        """With the item's lock held: raise unless the commit may go on (Cancelled
        if the caller has gone, DeadlineExceeded, otherwise Refused), and return the
        connection generation ``authorize`` was given. Before the intent is
        ``written`` the item is running; after it, committing. ``authorize``, given
        the generation, replaces the App's ``authorize`` (a raise's
        ``authorize_limits``), after the same checks. ``nothing`` replaces what its
        refusals say wasn't done."""
        item = ctx._item
        authority = item.authority
        if nothing is None:
            nothing = NOTHING_SENT if written else "nothing was journaled or sent"
        if item.state is _ItemState.CANCELLED:
            raise Cancelled()
        if item.state is not (_ItemState.COMMITTING if written else _ItemState.RUNNING):
            raise Refused("this call has already passed its point of no return")
        if ctx._cleaning:
            raise Refused("clean-up can't commit")
        if ctx._recovering:
            raise Refused("recovery can't commit")
        if ctx._gone is not None:
            # DeviceGone doesn't poison the transport, so check it here.
            raise Refused(f"the device went away during this call; {nothing}")
        if authority.route == "safe":
            raise Refused(
                "a bench_safe sequence never commits: turning off isn't energizing"
            )
        if not item.writes:
            raise Refused("this call was submitted as read-only, so it can't energize")
        if self._bench_frozen():
            raise Refused(BENCH_FILE_FROZEN)
        with self._lock:
            unit_epoch = self.state.safe_epoch
            draining = self.draining
            generation = self.state.generation
            health = self.state.health
        if item.safe_epoch < unit_epoch:
            raise Refused(STOP_RAN)
        if draining:
            raise Refused(RESTARTING)
        if health is not Health.OK:
            raise Refused(
                f"{self.unit.name} is {health}: nothing energizing is sent to it"
            )
        transport = self._transport
        if transport is None:
            raise Refused(f"the transport isn't open; {nothing}")
        if transport.poisoned:
            raise Refused(
                f"the transport needs recovery after ambiguous I/O; {nothing}"
            )
        if ctx.remaining_s() <= 0:
            raise DeadlineExceeded(f"the deadline passed before the commit; {nothing}")
        try:
            if authorize is None:
                self._authorize(
                    authority,
                    self.unit.name,
                    generation,
                    effect,
                    values,
                    timer_s=timer_s,
                )
            else:
                authorize(generation)
        except Refused:
            raise
        except Exception as e:  # unexpected: still a refusal, with its traceback
            log.exception(
                "%s: authorize failed for %s; refused", self.unit.name, item.label
            )
            raise Refused(str(e) or _describe(e)) from e
        return generation

    @staticmethod
    def _uncommit(item: _Item) -> None:
        """A commit that stopped at its intent: the item is running again, unless
        its caller went away meanwhile."""
        with item.lock:
            if item.state is _ItemState.COMMITTING:
                item.state = _ItemState.RUNNING

    def _journal_failed(self, op_id: str, reason: str) -> None:
        """Journal an operation that sent nothing as failed, if the journal can."""
        try:
            self._journal.outcome(op_id, "failed", {"reason": reason})
        except JournalError as e:
            log.error(
                "%s: couldn't journal operation %s as failed: %s",
                self.unit.name,
                op_id,
                e,
            )

    @staticmethod
    def _outcome(
        ctx: SequenceContext, error: BaseException | None
    ) -> tuple[Status, dict]:
        """A committed item's outcome: unknown if it raised, or met ambiguous I/O or a
        lost device after the commit; otherwise what the sequence set. One that a stop
        refused before it sent anything (``ctx.unsent``) failed."""
        if error is not None and ctx.unsent:
            return "failed", {"reason": str(error)}
        if error is not None:
            return "unknown", {"error": _describe(error)}
        fault = ctx._ambiguous or ctx._gone
        if ctx._fault_after_commit and fault is not None:
            return "unknown", {"error": _describe(fault)}
        return ctx._outcome

    def _record_stop(
        self,
        item: _Item,
        error: BaseException | None,
        notes: list[str],
        refused_op_id: str | None = None,
    ) -> None:
        """Record a call stopped by cancellation before its commit, or by Refused. A
        sequence that ran to its end after its caller left isn't recorded cancelled.
        One the commit's second check stopped (``refused_op_id``) names the intent
        it journaled as failed (backlog 2's M2)."""
        if isinstance(error, Cancelled) and item.op_id is None:
            reason = item.cancel_reason or str(error)
            self._event(
                "cancelled",
                item,
                {"call": item.label, "stage": "running", "reason": reason},
                notes,
                op_id=refused_op_id,
            )
        elif isinstance(error, Refused):
            self._event(
                "refused",
                item,
                {"call": item.label, "stage": "running", "reason": error.reason},
                notes,
                op_id=refused_op_id,
            )

    def _event(
        self,
        kind: Literal["cancelled", "refused"],
        item: _Item,
        detail: dict,
        notes: list[str] | None = None,
        *,
        op_id: str | None = None,
    ) -> None:
        """An audit event about the item, naming its operation: the committed one,
        or ``op_id``, an intent refused after it was written."""
        try:
            self._journal.event(
                kind,
                self.unit.name,
                detail,
                item.op_id or op_id,
                session=item.authority.session,
            )
        except JournalError as e:
            message = f"the audit log couldn't record that {item.label} was {kind}: {e}"
            log.error("%s: %s", self.unit.name, message)
            if notes is not None:
                notes.append(message)

    def _journal_outcome(
        self, item: _Item, status: Status, detail: dict, notes: list[str]
    ) -> bool:
        """Journal the item's outcome, unless stop() has; False if it had."""
        with item.lock:
            if item.outcome_by is not None:
                return False
            item.outcome_by = "worker"
        assert item.op_id is not None
        try:
            self._journal.outcome(item.op_id, status, detail)
        except JournalError as e:
            message = f"couldn't journal the outcome ({status}) of operation {item.op_id}: {e}"
            log.error("%s: %s", self.unit.name, message)
            notes.append(message)
        return True

    def _collect_errors(
        self, ctx: SequenceContext, error: BaseException | None
    ) -> Exception | None:
        """Read the instrument's error queue once, unless the transport is poisoned or
        the device has gone. Returns what stopped the read, if anything.

        The read passes the write gate like any other: it is refused, and the
        refusal returned, unless the connection is identified (an ``*IDN?`` reply
        accepted on it). After a failed bench_safe sequence that the worker didn't
        identify for (on a quarantined or wedged unit), the queue isn't read at all:
        the device's identity may be unknown."""
        transport = self._transport
        if transport is None or transport.poisoned or ctx._gone is not None:
            return None
        if (
            ctx._skip_errors or ctx.looking
        ):  # the sequence asked (skip_error_collection)
            return None
        if self._unattended(ctx._item):
            return None
        if ctx._identity_delegated and error is not None:
            return None
        ctx._stage = "errors"
        found: list[str] = []
        try:
            with ctx.cleanup():
                found = self._driver.collect_errors(ctx)
        except Exception as e:  # noqa: BLE001 - noted and logged; the call's result stands
            message = f"couldn't read the error queue: {_describe(e)}"
            log.warning("%s: %s", self.unit.name, message)
            ctx._notes.append(message)
            return e
        ctx._notes.extend(found)
        return None

    def _deliver(
        self,
        item: _Item,
        result: Any,
        error: BaseException | None,
        notes: list[str],
        cancelled: bool,
    ) -> None:
        """Attach the notes and hand the result or error to the caller.

        The notes pending for the connection's first result go first, and only to a
        caller who will read them: an item with a caller, not cancelled, whose
        result has a ``notes`` list or whose error the caller is shown with its notes
        (``_reported``). Otherwise they stay pending for the next. What a ``LOOK`` noted
        joins them."""
        if item.authority is LOOK:
            with self._lock:
                left = self.state.connection_notes
                self.state.connection_notes = list(dict.fromkeys([*left, *notes]))
            self._settle(item, result, error)
            return
        if (
            item.future is not None
            and not cancelled
            and item.authority is not DOOR  # a page, which shows no notes
            and (
                isinstance(getattr(result, "notes", None), list)
                if error is None
                else _reported(error)
            )
        ):
            pending = self.take_connection_notes()
            if error is None:
                result.notes[:0] = pending
            else:
                notes = [*pending, *notes]
        if notes:
            if cancelled:
                log.info(
                    "%s: notes on %s, whose caller went away: %s",
                    self.unit.name,
                    item.label,
                    notes,
                )
            elif error is not None:
                for note in notes:
                    error.add_note(note)
            elif isinstance(getattr(result, "notes", None), list):
                result.notes.extend(notes)
            else:
                log.info("%s: notes on %s: %s", self.unit.name, item.label, notes)
        if error is not None and not isinstance(error, Exception):
            error = RuntimeError(f"the sequence raised {_describe(error)}")
        self._settle(item, result, error)

    def _settle(
        self, item: _Item, result: Any = None, error: BaseException | None = None
    ) -> None:
        """Resolve the caller's Future on its loop, unless it is already done. The
        worker's own start-up item has no caller: a failure goes to the service log."""
        if item.future is None or item.loop is None:
            if error is not None:
                notes = "".join(f"\n  {n}" for n in getattr(error, "__notes__", ()))
                log.warning(
                    "%s: %s failed: %s%s",
                    self.unit.name,
                    item.label,
                    _describe(error),
                    notes,
                )
            return
        future = item.future

        def resolve() -> None:
            if future.done():  # cancelled by the caller, or settled already
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        try:
            item.loop.call_soon_threadsafe(resolve)
        except RuntimeError:  # the caller's loop has closed
            log.warning(
                "%s: dropped the result of %s: its event loop has closed",
                self.unit.name,
                item.label,
            )

    def _finish_stopping(self, drain_s: float) -> bool:
        """stop()'s waiting and reporting, off the event loop. Every wait, the item's
        lock included, ends when ``drain_s`` has passed on the worker's clock."""
        end = self._clock() + drain_s
        with self._lock:
            started = self._thread is not None
        if started:
            while not self._exited.is_set():
                left = end - self._clock()
                if left <= 0:
                    break
                self._sleep(min(STOP_POLL_S, left))
        item, queued = self._stopping_items()
        # A committed operation ahead of a turn-off still needs its outcome
        # recorded and reported. Leave the turn-off for the worker to run.
        finished = self._finish_current(item, end, drain_s)
        return self._report_turn_offs(queued) and finished

    def _stopping_items(self) -> tuple[_Item | None, list[str]]:
        # _run_item moves a turn-off from pending to current under this same
        # lock, even if it has already taken it out of the queue.
        with self._lock:
            queued = []
            if self._drain_turn_offs:
                queued = [i.label for i in self._pending if i.turn_off]
            return self._current, queued

    def turn_offs_finished(self) -> bool:
        """Check once more after the App stops submitting turn-offs. A worker
        whose drain expired may still have accepted one since it reported."""
        if not self._drain_turn_offs:
            return True
        item, queued = self._stopping_items()
        if item is not None and item.turn_off:
            queued.append(item.label)
        return self._report_turn_offs(queued)

    def _report_turn_offs(self, labels: list[str]) -> bool:
        if not labels:
            return True
        message = (
            f"Unfinished turn-off at the end of the drain ({', '.join(sorted(labels))})."
            " Outputs are unknown. Call bench_safe once the service is back."
        )
        if self.unfinished is None:
            self.unfinished = message
        elif message not in self.unfinished:
            self.unfinished += f" {message}"
        return False

    def _finish_current(self, item: _Item | None, end: float, drain_s: float) -> bool:
        if item is None:
            self.unfinished = None
            return True
        if not self._acquire_by(item.lock, end):
            # Its holder is stuck, such as a commit whose authorize hangs.
            message = (
                f"couldn't check {item.label} within the drain time: it may have"
                " committed, and if so its outcome isn't journaled; check bench_status"
            )
            log.error("%s: %s", self.unit.name, message)
            self._settle(
                item, error=UnitUnavailable(f"{self.unit.name}: {message}", self.state)
            )
            self.unfinished = message
            return False
        try:
            # Turn-offs never commit, but one still running hasn't finished.
            turning_off = (
                item.authority.route == "safe"
                or (self._drain_turn_offs and item.turn_off)
            ) and item.state is not _ItemState.FINISHED
            if not turning_off and item.state is not _ItemState.COMMITTED:
                # It never committed, and its commit refuses now: one COMMITTING
                # (writing its intent, or a raise in its recheck) checks again
                # before it commits (F4).
                if item.state is _ItemState.COMMITTING:
                    # Backlog 2's M1: the service log says why the next start may
                    # list that intent as unfinished. What the call wrote before
                    # its commit (such as caps or timers, the master off) may have
                    # gone out, and its clean-up may undo some of it once the intent
                    # write resumes; only the write its intent gates certainly didn't.
                    log.warning(
                        "%s: %s was writing its intent, or rechecking after it, when"
                        " the drain ended; the write its intent gates (such as the"
                        " master's OUTPUT ON) was never sent, nor was a raise's bench"
                        " file written, and its commit refuses; what it wrote before"
                        " its commit (such as output_on's caps and timers)"
                        " may already have been sent, and its clean-up may undo some"
                        " of it; if the process ends first, the next start lists the"
                        " intent as unfinished",
                        self.unit.name,
                        item.label,
                    )
                self.unfinished = None
                return True
            claimed_by = item.outcome_by
            if claimed_by is None and not turning_off:
                item.outcome_by = "stop"
        finally:
            item.lock.release()
        if turning_off:
            message = (
                f"{item.label} was still turning {self.unit.name}'s outputs off when"
                f" the {drain_s:g} s drain ran out, so they are unknown: call bench_safe"
                " again once the service is back"
            )
            log.error("%s: %s", self.unit.name, message)
            self._settle(
                item, error=UnitUnavailable(f"{self.unit.name}: {message}", self.state)
            )
            self.unfinished = message
            return False
        if claimed_by == "worker":
            self.unfinished = None
            return True  # the sequence had returned and its outcome is journaled
        if claimed_by == "stop":
            # An earlier stop() journaled it as unknown (or said it couldn't), and
            # said so; its words stand.
            if self.unfinished is None:  # not expected: say only what is known
                self.unfinished = (
                    f"{item.label} (operation {item.op_id}) was still running after"
                    " the drain, and an earlier stop gave up on it: its outcome is"
                    " unknown; check bench_status"
                )
            return False
        running = (
            f"{item.label} (operation {item.op_id}) was still running when the drain"
            " ended"
        )
        try:
            self._journal.outcome(
                item.op_id, "unknown", {"reason": STOPPED_DURING_CALL}
            )
        except JournalError as e:
            log.error(
                "%s: couldn't journal operation %s as unknown: %s",
                self.unit.name,
                item.op_id,
                e,
            )
            self.unfinished = (
                f"{running}, and writing its unknown outcome to the journal failed"
                f" ({e}): its outcome isn't journaled; check bench_status"
            )
        else:
            self.unfinished = (
                f"{running}: its outcome is journaled as unknown; check bench_status"
            )
        self._settle(
            item,
            error=UnitUnavailable(
                f"{self.unit.name}: {STOPPED_DURING_CALL} (operation {item.op_id});"
                " its outcome is unknown: check bench_status",
                self.state,
            ),
        )
        return False

    def _acquire_by(self, lock: threading.Lock, end: float) -> bool:
        """Take ``lock`` if it comes free before ``end`` on the worker's clock."""
        while not lock.acquire(blocking=False):
            left = end - self._clock()
            if left <= 0:
                return False
            self._sleep(min(STOP_POLL_S, left))
        return True


def _no_limits_raise(*args: object) -> None:
    """A worker given no ``authorize_limits`` refuses every raise."""
    raise Refused("this worker has no check for raising limits, so it refuses one")


def _policies_json(policies: Mapping[str, ChannelPolicy]) -> dict[str, dict]:
    """Each channel's policy as a JSON table, for the intent's detail."""
    return {channel: dict(policy) for channel, policy in sorted(policies.items())}


def _typed(value: object) -> object:
    """``value`` with each scalar paired with its type, so that comparing two tells
    True from 1 (Sol's re-review of Task 8)."""
    if isinstance(value, Mapping):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return type(value), [_typed(item) for item in value]
    return type(value), value


def _policies_copy(
    policies: Mapping[str, ChannelPolicy],
) -> Mapping[str, ChannelPolicy]:
    """A read-only copy of each channel's policy: a raise's one copy of its
    proposal."""
    return MappingProxyType(
        {
            channel: MappingProxyType(dict(policy))
            for channel, policy in sorted(policies.items())
        }
    )


def _attach(error: BaseException, fault: TransportFault) -> None:
    """Set ``fault`` on the error, if the error takes attributes."""
    try:
        error.fault = fault  # type: ignore[attr-defined]
    except AttributeError:
        pass


def _reported_errors() -> tuple[type[Exception], ...]:
    """The failures the caller is shown as they are, with their notes: the server's
    (and bench_safe's) ``REPORTED``. Any other is an internal error to the caller,
    its text and notes kept for the service log."""
    # Imported here: the driver base imports this module.
    from beamfind.instruments.base import ToolError

    return (
        ToolError,
        LeaseHeld,
        UnitUnavailable,
        Refused,
        Cancelled,
        TransportError,
        DiscoveryError,
    )


def _reported(error: BaseException) -> bool:
    """Whether the caller is shown ``error`` with its notes (``_reported_errors``)."""
    return isinstance(error, _reported_errors())
