"""The meter's effect table: what each operation does to the circuit the meter's
current input is wired into, by profile, in the state read in the same sequence.

A meter has no output, but its current input is in series with whatever the
current lead is wired to. Entering current measurement can complete that circuit
through the meter and leaving it can open it. The table decides when these
changes or a range or rate change need approval (``meter_current_path``, marked)
and when an ordinary setting is allowed (``meter_configure`` and the catalog's
direct sets, unmarked). It serves all three routes: ``meter_configure`` judges each of its steps with
``judge``, ``meter_current_path`` reckons the whole call's ``current_path`` with
``reckon_path``, and the catalog's live predicates ask ``judge`` for the form
about to be sent.

The rules (each a ``Row`` in ``ROWS``, with one outcome per profile):

- An operation matching several rows takes the strictest: refused, then
  ENERGIZE, then CONFIGURE (whose probe obligations add up). One matching no row
  is ENERGIZE.
- An operation whose effect depends on a display that wasn't read is ``unread``:
  the unmarked routes refuse it, naming the way.
- A CONFIGURE that rests on the 10 A jack carries a probe obligation: ``before``
  (a probe in the same sequence, made in a primary DC or AC current function
  before the step, must confirm the 10 A jack, or the step needs the prompt) or
  ``after`` (the probe runs right after the entry, in the same sequence). Direct
  commands never run a probe, so they refuse both.

Range-affecting operations (``RANGE_AFFECTING``) are the range command,
autorange, fixing the range, and every modifier that can fix the range or give it
back: REL, MIN MAX and dB, set or cleared. DBCLR also clears dB power, REL and
MIN MAX (DMM4020 Users Manual p. 4-19). On the Fluke 45 profile any of them, or a
rate change, with a current function on either display needs the prompt: a real
Fluke 45 moves between its current inputs by itself in autorange (Fluke 45 Users
Manual p. 2-5), and some range codes depend on the rate (p. 5-25). On the
DMM4020 profile these are ordinary settings even though the mA range relay
briefly breaks the circuit (about 4 ms on the bench, 2026-12-13). Its range
codes don't depend on the rate (DMM4020 p. 4-22).

What the catalog alone decides (and the table repeats only as notes): ``*RST``
is internal and unused, since it can change the current path; ``SAVE`` is
DESTRUCTIVE and ``CALL`` ENERGIZE, and no tool sends either; ``RWLS``, ``LWLS``
and ``*TST?`` are FORBIDDEN.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

from beamfind.effects import Effect

DMM4020 = "dmm4020"  # the DMM4020's own commands, which the 8808A shares
FLUKE45 = "fluke45"  # a Fluke 45, or a meter emulating one
PROFILES = (DMM4020, FLUKE45)

# Functions, by their command mnemonics. Only DC and AC current can be probed: the
# bench hasn't shown the probe in AC+DC current.
# untested: fluke45-probe-acdc
DC_AC_CURRENT = frozenset({"ADC", "AAC"})
AC_DC_CURRENT = "AACDC"
CURRENT = DC_AC_CURRENT | {AC_DC_CURRENT}
NON_CURRENT = frozenset({"VDC", "VAC", "VACDC", "FREQ", "OHMS", "CONT", "DIODE"})
FUNCTIONS = CURRENT | NON_CURRENT
OFF = "off"  # the secondary display, off

RANGE_AFFECTING = frozenset(
    {
        "RANGE",
        "AUTO",
        "FIXED",
        "REL",
        "RELSET",
        "RELCLR",
        "MIN",
        "MAX",
        "MNMX",
        "MINSET",
        "MAXSET",
        "MNMXSET",
        "MMCLR",
        "DB",
        "DBPOWER",
        "DBCLR",
    }
)
TRIGGER_TYPES = frozenset({1, 2, 3})  # 4 and 5 listen on the rear trigger input

type Display = Literal["primary", "secondary"]
type Probe = Literal["before", "after"]
type CurrentPath = Literal[
    "enters", "leaves", "changes function", "changes range", "changes rate"
]


# The operations


@dataclass(frozen=True)
class Function:
    """Select ``function`` on ``display``; ``OFF`` on the secondary clears it
    (CLR2). A function on the primary turns the secondary off."""

    display: Display
    function: str


@dataclass(frozen=True)
class Wires:
    """The wire mode, 2 or 4 (resistance only)."""

    wires: int


@dataclass(frozen=True)
class RangeOp:
    """A range-affecting operation, by its mnemonic (``RANGE_AFFECTING``)."""

    op: str


@dataclass(frozen=True)
class Rate:
    rate: str


@dataclass(frozen=True)
class Trigger:
    type: int


@dataclass(frozen=True)
class Neutral:
    """An operation that leaves the functions, the range and the rate alone: a
    trigger (``*TRG``), Touch Hold, compare, the dB reference."""

    op: str


type Operation = Function | Wires | RangeOp | Rate | Trigger | Neutral


# The state an operation is judged in


@dataclass(frozen=True)
class Displays:
    """Each display's function as read in this sequence: a mnemonic, ``OFF`` for a
    secondary read as off, or None when it wasn't read (unknown)."""

    primary: str | None
    secondary: str | None

    @property
    def known(self) -> bool:
        return self.primary in FUNCTIONS and (
            self.secondary in FUNCTIONS or self.secondary == OFF
        )

    @property
    def current(self) -> dict[Display, str]:
        """The displays in a current function, with it."""
        found: dict[Display, str] = {}
        if self.primary in CURRENT:
            found["primary"] = self.primary
        if self.secondary in CURRENT:
            found["secondary"] = self.secondary
        return found


@dataclass(frozen=True)
class Bench:
    """What a judgement depends on beyond the displays: the identified profile, the
    bench file's declared current jack, and whether a wiring mismatch is recorded
    (an unreadable record counts as recorded)."""

    profile: str | None
    jack: str | None
    mismatch: bool


def after(op: Operation, before: Displays) -> Displays:
    """The displays as ``op`` is expected to leave them."""
    if isinstance(op, Function):
        if op.display == "primary":
            return Displays(op.function, OFF)
        return Displays(before.primary, op.function)
    return before


@dataclass(frozen=True)
class Change:
    """One operation with the displays before and after it."""

    op: Operation
    before: Displays
    after: Displays

    def entered(self, display: Display, functions: Iterable[str]) -> bool:
        was, now = getattr(self.before, display), getattr(self.after, display)
        return now in functions and was != now

    def left(self, functions: frozenset[str]) -> bool:
        """A display that was in one of ``functions`` ends in another, or off."""
        return any(
            getattr(self.before, d) in functions
            and getattr(self.after, d) != getattr(self.before, d)
            for d in ("primary", "secondary")
        )


# The outcomes


@dataclass(frozen=True)
class Conditional:
    """CONFIGURE when every condition in ``needs`` holds, with the probe
    obligations in ``probe``; ENERGIZE otherwise. Conditions:
    ``declared_10a`` (the bench file declares the 10 A jack), ``no_mismatch`` (none
    recorded), ``probe_possible`` (the primary is in DC or AC current, where the
    probe runs, before the step)."""

    needs: frozenset[str]
    probe: frozenset[Probe]


type Outcome = Effect | Conditional


@dataclass(frozen=True)
class Row:
    """One row of the table: which changes it covers, and its outcome per profile."""

    name: str
    applies: Callable[[Change], bool]
    outcomes: dict[str, Outcome]


def _is_function(change: Change, functions: Iterable[str], display=None) -> bool:
    op = change.op
    return (
        isinstance(op, Function)
        and op.function in functions
        and (display is None or op.display == display)
    )


def _no_current(change: Change) -> bool:
    return not change.before.current and not change.after.current


C, E = Effect.CONFIGURE, Effect.ENERGIZE
_TEN_AMP = frozenset({"declared_10a", "no_mismatch"})

ROWS: tuple[Row, ...] = (
    Row(
        "a non-current function or the wire mode, with no current function before"
        " or after",
        lambda c: (
            (_is_function(c, NON_CURRENT) or isinstance(c.op, Wires)) and _no_current(c)
        ),
        {DMM4020: C, FLUKE45: C},
    ),
    Row(
        "a range-affecting operation or a rate change with no current function on"
        " either display",
        lambda c: isinstance(c.op, RangeOp | Rate) and not c.before.current,
        {DMM4020: C, FLUKE45: C},
    ),
    Row(
        "a non-current secondary added, changed or cleared while a current primary"
        " stays as it is",
        lambda c: (
            _is_function(c, NON_CURRENT | {OFF}, "secondary")
            and c.before.primary in CURRENT
            and c.before.secondary not in CURRENT
        ),
        {DMM4020: C, FLUKE45: C},
    ),
    Row(
        "entering DC or AC current on the primary",
        lambda c: c.entered("primary", DC_AC_CURRENT),
        {DMM4020: Conditional(_TEN_AMP, frozenset({"after"})), FLUKE45: E},
    ),
    Row(
        "a range-affecting operation in a current function",
        lambda c: isinstance(c.op, RangeOp) and c.before.primary in CURRENT,
        {DMM4020: C, FLUKE45: E},
    ),
    Row(
        "a range-affecting operation on a non-current display while the other is a"
        " current function",
        lambda c: (
            isinstance(c.op, RangeOp)
            and c.before.primary not in CURRENT
            and c.before.secondary in CURRENT
        ),
        {DMM4020: C, FLUKE45: E},
    ),
    Row(
        "a rate change while either display is a current function",
        lambda c: isinstance(c.op, Rate) and bool(c.before.current),
        {DMM4020: C, FLUKE45: E},
    ),
    Row(
        "leaving DC or AC current (a primary change clears a current secondary, and"
        " so does CLR2)",
        lambda c: c.left(DC_AC_CURRENT),
        {
            DMM4020: Conditional(frozenset({"probe_possible"}), frozenset({"before"})),
            FLUKE45: E,
        },
    ),
    Row(
        "entering DC or AC current on the secondary",
        lambda c: c.entered("secondary", DC_AC_CURRENT),
        {
            DMM4020: Conditional(_TEN_AMP | {"probe_possible"}, frozenset({"before"})),
            FLUKE45: E,
        },
    ),
    Row(
        # untested: fluke45-probe-acdc
        "entering or leaving AC+DC current",
        lambda c: (
            c.entered("primary", {AC_DC_CURRENT})
            or c.entered("secondary", {AC_DC_CURRENT})
            or c.left(frozenset({AC_DC_CURRENT}))
        ),
        {DMM4020: E, FLUKE45: E},
    ),
    Row(
        "clearing a non-current secondary",
        lambda c: (
            _is_function(c, {OFF}, "secondary") and c.before.secondary not in CURRENT
        ),
        {DMM4020: C, FLUKE45: C},
    ),
    Row(
        "trigger types 1 to 3, a trigger, and the modifiers that leave the range alone",
        lambda c: (
            isinstance(c.op, Neutral)
            or (isinstance(c.op, Trigger) and c.op.type in TRIGGER_TYPES)
        ),
        {DMM4020: C, FLUKE45: C},
    ),
    Row(
        "trigger types 4 and 5 (the rear trigger input, which nothing drives)",
        lambda c: isinstance(c.op, Trigger) and c.op.type not in TRIGGER_TYPES,
        {DMM4020: Effect.FORBIDDEN, FLUKE45: Effect.FORBIDDEN},
    ),
)


@dataclass(frozen=True)
class Judgement:
    """An operation's effect in a state: CONFIGURE (with the probe obligations in
    ``probe``), ENERGIZE, or FORBIDDEN (refused on every route). ``unread``: it
    depends on a display that wasn't read, so it counts as ENERGIZE. ``rows`` names
    the rows it matched, and ``unmet`` the conditions that made a conditional row
    ENERGIZE."""

    effect: Effect
    probe: frozenset[Probe] = frozenset()
    unread: bool = False
    rows: tuple[str, ...] = ()
    unmet: tuple[str, ...] = field(default=())

    @property
    def ordinary(self) -> bool:
        """CONFIGURE with no probe: what a direct set may send."""
        return self.effect is Effect.CONFIGURE and not self.probe


# Each condition, met or not, in the words the refusals use.
CONDITIONS = {
    "declared_10a": 'the bench file declares the 10 A jack (current_jack = "10A")',
    "no_mismatch": "no wiring mismatch is recorded",
    "probe_possible": (
        "the primary display is in DC or AC current, where the 10 A jack can be probed"
    ),
}

_STRICTNESS = {Effect.FORBIDDEN: 2, Effect.ENERGIZE: 1, Effect.CONFIGURE: 0}


def _holds(condition: str, change: Change, bench: Bench) -> bool:
    if condition == "declared_10a":
        return bench.jack == "10A"
    if condition == "no_mismatch":
        return not bench.mismatch
    if condition == "probe_possible":
        return change.before.primary in DC_AC_CURRENT
    raise ValueError(f"no such condition: {condition!r}")


def _depends_on_displays(op: Operation) -> bool:
    return not isinstance(op, Neutral | Trigger)


def judge(op: Operation, before: Displays, bench: Bench) -> Judgement:
    """``op``'s effect, run on ``before`` (the displays read in this sequence,
    carried forward by the earlier steps) with ``bench``."""
    if bench.profile not in PROFILES:
        return Judgement(Effect.ENERGIZE, rows=("no profile identified",))
    if _depends_on_displays(op) and not before.known:
        return Judgement(Effect.ENERGIZE, unread=True)
    change = Change(op, before, after(op, before))
    effect = Effect.CONFIGURE
    probe: set[Probe] = set()
    rows: list[str] = []
    unmet: list[str] = []
    for row in ROWS:
        if not row.applies(change):
            continue
        rows.append(row.name)
        outcome = row.outcomes[bench.profile]
        if isinstance(outcome, Conditional):
            missing = [c for c in sorted(outcome.needs) if not _holds(c, change, bench)]
            if missing:
                unmet += missing
                outcome = Effect.ENERGIZE
            else:
                probe |= outcome.probe
                outcome = Effect.CONFIGURE
        if _STRICTNESS[outcome] > _STRICTNESS[effect]:
            effect = outcome
    if not rows:
        return Judgement(Effect.ENERGIZE)
    if effect is not Effect.CONFIGURE:
        probe = set()
    return Judgement(effect, frozenset(probe), rows=tuple(rows), unmet=tuple(unmet))


def judge_steps(
    ops: Iterable[Operation], before: Displays, bench: Bench
) -> list[Judgement]:
    """Each of a call's operations judged, in order, before anything is sent: each
    in the state it will run in, the displays read in this sequence carried
    forward by what each earlier operation is expected to do (``after``)."""
    judged = []
    state = before
    for op in ops:
        judged.append(judge(op, state, bench))
        state = after(op, state)
    return judged


def reckon_path(
    before: Displays, after_all: Displays, ops: Iterable[Operation]
) -> CurrentPath | None:
    """What a whole call does to the current path, from the displays before it and
    after its last step, by the current functions it enters and leaves (a display
    whose current function changes leaves one and enters another): ``enters``
    (one entered, none left, even beside another that stays), ``leaves`` (the
    reverse), ``changes function`` (one left for another); else, with a current
    function on either display throughout, ``changes range`` for a range-affecting
    operation and ``changes rate`` for a rate change; otherwise None, untouched.
    Displays must be known (``Displays.known``)."""
    was, now = before.current, after_all.current
    entered = {(d, f) for d, f in now.items() if was.get(d) != f}
    left = {(d, f) for d, f in was.items() if now.get(d) != f}
    if entered and left:
        return "changes function"
    if entered:
        return "enters"
    if left:
        return "leaves"
    if not was:
        return None
    ops = list(ops)
    if any(isinstance(op, RangeOp) for op in ops):
        return "changes range"
    if any(isinstance(op, Rate) for op in ops):
        return "changes rate"
    return None
