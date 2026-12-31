"""What a person approves when a load's input turns on: the trip levels that hold it,
the setpoints they allow, a preview's proposal, and the text the server writes.

**The envelope** is the most volts the source may show and the most amps the load may
draw. The load's own trip levels hold it whatever Beamfind does, so each one is
rounded down to the load's step before it is compared, shown or written: what is
approved is what the load can hold. The power level isn't asked for. It is the bench
file's watts or the volts times the amps, whichever is lower.

**The notes** are the server's own lines, compared word for word with the call's.

Nothing here talks to a load or knows a family's commands.
"""

import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from types import MappingProxyType
from typing import Final

from beamfind.config import ChannelLimit
from beamfind.cover import CoverReasons
from beamfind.instruments.base import ToolError
from beamfind.limits import ChannelPolicy
from beamfind.load.limits import (
    _FIELDS,
    _KINDS,
    INPUT,
    LoadModelRow,
    _exact,
    bound,
    by_rating,
    with_symbol,
)
from beamfind.load.types import MODES, TRIPS, Mode
from beamfind.words import listed

# The timer a preview proposes when none is asked for.
DEFAULT_TIMER_S: Final = 600
# What a preview leaves between an armed call's timer and its grant's end, for the
# calls in between.
GRANT_SLACK_S: Final = 30
# A source below this reads as no source: a level near zero would trip as it comes up.
SOURCE_V: Final = Decimal("0.5")
NO_VOLTAGE: Final = "The source's voltage couldn't be read."
# The preview's margins: a tenth, and at least this much.
_MARGIN: Final = Decimal("0.1")
_MIN_MARGIN: Final = {"volts": Decimal("0.5"), "amps": Decimal("0.01")}

# Why a session can't change the setpoint while the input is on.
COVER_REASONS: Final = CoverReasons(
    missing="this session has no approval in force to change {name}",
    other_session="the approval to change {name} belongs to another session",
    reconnected="{name} reconnected since the turn-on was approved",
    stopped="a stop ran since the turn-on was approved",
    deadline="the timer's deadline has passed",
    grant_ended="the grant behind the turn-on has ended",
)

# What each of the load's warnings is about, in the words that people read. Each load has
# the first three (``TRIPS``), and some have more.
_HIGH: Final = {
    "ovp": "voltage",
    "ocp": "current",
    "opp": "power",
    "otp": "temperature",
}
WARNINGS: Final = tuple(_HIGH)


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def step_of(row: LoadModelRow, quantity: str) -> float:
    step = getattr(row, f"{quantity}_step")
    if step is None:
        raise ToolError(f"The {row.idn_model}'s step in {quantity} is unknown.")
    return step


def round_down(value: float | Decimal, step: float) -> float:
    """The highest multiple of ``step`` that isn't above ``value``, which is 0 or more."""
    tick = _decimal(step)
    return float(Decimal(str(value)) // tick * tick)


@dataclass(frozen=True)
class Levels:
    """The load's three trip levels, each at its step."""

    volts: float
    amps: float
    watts: float


@dataclass(frozen=True)
class Approved:
    """What a turn-on's approval lets its session change the setpoint within."""

    mode: Mode
    levels: Levels


def _held(row: LoadModelRow, quantity: str, value: float | Decimal) -> float:
    level = round_down(value, step_of(row, quantity))
    if level <= 0:
        symbol = dict(_FIELDS)[quantity]
        raise ToolError(
            f"A {_KINDS[quantity]} shutoff setting of {_exact(float(value))} {symbol} is 0 at"
            f" the {row.idn_model}'s step of {_exact(step_of(row, quantity))} {symbol}."
            " A shutoff setting of 0 may mean no protection, so give at least one step."
        )
    return level


def trip_levels(
    row: LoadModelRow,
    policy: ChannelPolicy,
    max_volts: float,
    max_amps: float,
) -> Levels:
    """The levels that hold an envelope, once it is checked against the bench limits
    as it was given: rounding never brings a request inside them."""
    for quantity, value in (("volts", max_volts), ("amps", max_amps)):
        limit = bound(policy, quantity, row)
        if _decimal(value) > _decimal(limit):
            symbol = dict(_FIELDS)[quantity]
            raise ToolError(
                f"max_{quantity} {_exact(value)} {symbol} is above the bench limit of"
                f" {_exact(limit)} {symbol}.",
                next_step=f"give at most {_exact(limit)} {symbol}",
            )
    volts, amps = _held(row, "volts", max_volts), _held(row, "amps", max_amps)
    most = min(_decimal(bound(policy, "watts", row)), _decimal(volts) * _decimal(amps))
    return Levels(volts, amps, _held(row, "watts", most))


def highest_setpoint(
    row: LoadModelRow, levels: Levels, mode: Mode, cc_margin_steps: int
) -> float | None:
    """The highest setpoint these levels allow, or None where only the model's range
    does. A load may trip at its current level, so ``cc`` stays a margin under it."""
    if mode == "cc":
        margin = cc_margin_steps * _decimal(step_of(row, "amps"))
        return float(_decimal(levels.amps) - margin)
    return {"cv": levels.volts, "cp": levels.watts, "cr": None}[mode]


def source_problem(
    row: LoadModelRow, levels: Levels, volts: float | None
) -> str | None:
    """Why this reading of the source's voltage doesn't allow a turn-on, or None. A
    reading at the level could trip the input at once."""
    if volts is None:
        return NO_VOLTAGE
    lowest = _decimal(volts) + _decimal(step_of(row, "volts"))
    if lowest <= _decimal(levels.volts):
        return None
    return (
        f"The source reads {_exact(volts)} V, so max_volts must be at least"
        f" {_exact(float(lowest))} V, not {_exact(levels.volts)} V."
    )


# A preview's proposal


def _with_margin(value: Decimal, quantity: str) -> Decimal:
    return value + max(value * _MARGIN, _MIN_MARGIN[quantity])


def proposed_volts(volts: float) -> Decimal | None:
    """The most volts to propose for a source that reads ``volts``, or None for no
    proposal of its own: the bench limit then."""
    read = _decimal(volts)
    return _with_margin(read, "volts") if read >= SOURCE_V else None


def _implied_amps(mode: Mode, setpoint: float, volts: float) -> Decimal | None:
    """The current that the setting implies at this voltage, or None if it implies
    none."""
    value, read = _decimal(setpoint), _decimal(volts)
    if mode == "cc" or (mode == "cp" and not value):  # no power is no current
        return value
    if mode == "cv" or read < SOURCE_V:
        return None
    return read / value if mode == "cr" else value / read


def _to_step(row: LoadModelRow, amps: Decimal, rounding: str) -> float:
    tick = _decimal(step_of(row, "amps"))
    return float((amps / tick).to_integral_value(rounding) * tick)


def proposed_amps(
    row: LoadModelRow, mode: Mode, setpoint: float, volts: float
) -> float | None:
    """The most amps to propose, from the current the mode implies at this voltage. It
    is rounded up to the load's step, which keeps the whole margin. None where nothing
    implies one: the bench limit then."""
    implied = _implied_amps(mode, setpoint, volts)
    if implied is None:
        return None
    return _to_step(row, _with_margin(implied, "amps"), ROUND_CEILING)


def tight_amps_note(
    row: LoadModelRow, mode: Mode, setpoint: float, volts: float, max_amps: float
) -> str | None:
    """A warning if ``max_amps`` is under a tenth above the current that the setting
    implies, or None. The current can pass a level that close as it rises. The
    preview's own proposal warns only if a bench limit or a grant holds it lower."""
    implied = _implied_amps(mode, setpoint, volts)
    if implied is None:
        return None
    least = implied * (1 + _MARGIN)
    if _decimal(max_amps) >= least:
        return None
    shown = with_symbol("amps", _to_step(row, implied, ROUND_HALF_EVEN))
    room = with_symbol("amps", _to_step(row, least, ROUND_CEILING))
    return (
        "The load may shut itself off as it turns on: max_amps is"
        f" {with_symbol('amps', max_amps)}, less than {_MARGIN:.0%} above the {shown}"
        f" that this setting implies. At least {room} leaves more room."
    )


def clipped(row: LoadModelRow, quantity: str, *bounds: float | Decimal | None) -> float:
    """The lowest of these, rounded down to the load's step. None is no bound."""
    lowest = min(Decimal(str(b)) for b in bounds if b is not None)
    return round_down(lowest, step_of(row, quantity))


# The text people approve


def high(flags: Collection[str]) -> str:
    """What these warnings report: "high current and high voltage"."""
    return listed([f"high {_HIGH[flag]}" for flag in flags])


def trips_in(flags: Mapping[str, bool | None]) -> list[str]:
    """The trip flags that read set."""
    return [flag for flag, state in flags.items() if state]


def shutoff_problem(flags: Mapping[str, bool | None]) -> str | None:
    """Why these trip flags don't allow a turn-on, or None if all three read clear. A
    turn-on seldom clears a trip but it can, so a flag that wasn't read is refused
    too: a load that shut itself off never starts again unseen."""
    if tripped := trips_in(flags):
        return (
            f"The load shut itself off for {high(tripped)}. Switch it off and on at its"
            " power switch, then try again."
        )
    if any(flags.get(flag) is None for flag in TRIPS):
        return "Beamfind couldn't read whether the load had shut itself off. Try again."
    return None


def _shuts_off(
    levels: Levels,
    at_level: Collection[str],
    holds: Collection[str],
    amps_hold: bool,
) -> str:
    """What makes the load shut off: reaching a setting, or only passing it. And where
    it doesn't, but holds. Without ``amps_hold`` nobody says that it holds at its amps in
    this mode."""
    reached, passed, held = [], [], []
    # untested: bk-amps-in-cv
    unsaid = "amps" in holds and not amps_hold
    for quantity in ("amps", "volts", "watts"):
        shown = with_symbol(quantity, getattr(levels, quantity))
        if quantity in holds:
            if not (unsaid and quantity == "amps"):
                held.append(shown)
        else:
            (reached if quantity in at_level else passed).append(shown)
    parts = [f"at {listed(reached, 'or')}"] if reached else []
    if passed:
        parts.append(f"above {listed(passed, 'or')}")
    says = f"The load itself should shut off {', or '.join(parts)}."
    if held:
        says += (
            f" At {listed(held, 'or')} it doesn't shut off: it holds there, and goes on"
            " drawing."
        )
    if unsaid:
        says += (
            f" Its manual doesn't say that it holds at {with_symbol('amps', levels.amps)}"
            " in this mode, so more can flow."
        )
    return says


def _ratings_that_apply(
    row: LoadModelRow, policy: ChannelPolicy, levels: Levels
) -> list[str]:
    """The model's ratings that set these levels, with no lower bench limit to do it."""
    return [
        f"The bench uses the {row.idn_model}'s {_exact(getattr(row, quantity))}"
        f" {symbol} rating."
        for quantity, symbol in _FIELDS
        if by_rating(policy, quantity, row)
        and getattr(levels, quantity)
        == round_down(getattr(row, quantity), step_of(row, quantity))
    ]


def goes_back_to(levels: Mapping[str, float | None]) -> str:
    """What the load's own shutoffs go back to: "go back to 155 V, 22 A and 320 W"."""
    shown = [
        f"no shutoff in {quantity}" if level is None else with_symbol(quantity, level)
        for quantity, level in levels.items()
    ]
    return f"go back to {listed(shown)}"


def _turns_on(mode: Mode, setpoint: float) -> str:
    """The first note. It says that this turns the load on, and what it aims for."""
    shown = with_symbol(mode, setpoint)
    if mode == "cp":
        above = "Falling" if setpoint else "Above 0 W, falling"
        return (
            f"Turn on the load with a {shown} power target. {above} voltage can"
            " increase the current."
        )
    return {
        "cc": f"Turn on the load with a {shown} target.",
        "cv": (
            f"Turn on the load to pull the source voltage down toward {shown} if it is"
            " higher."
        ),
        "cr": f"Turn on the load as a {shown} resistor.",
    }[mode]


def _may_set(mode: Mode, allowed: tuple[float, float]) -> list[str]:
    """What the session may change while the input is on. In cv and cr the setting
    doesn't bound the current, so a second note says what can."""
    low, most = _exact(allowed[0]), with_symbol(mode, allowed[1])
    span = f"{low} to {most}" if mode in ("cv", "cr") else f"up to {most}"
    notes = [f"With the input on, this session may set {span} without asking."]
    if mode == "cv":
        notes.append("The load can draw high current trying to lower the voltage.")
    if mode == "cr":
        notes.append("Lower resistance can draw more current.")
    return notes


def _timer_notes(timer_s: float | str) -> list[str]:
    if timer_s == "none":
        return ["No timer. The input can stay on indefinitely."]
    return [
        (
            f"Beamfind tries to turn the input off after {_exact(timer_s)} s, including"
            " setup."
        ),
        (
            "The input can stay on if Beamfind fails, the computer sleeps or USB"
            " disconnects."
        ),
    ]


def input_on_notes(
    row: LoadModelRow,
    policy: ChannelPolicy,
    mode: Mode,
    setpoint: float,
    levels: Levels,
    timer_s: float | str,
    *,
    allowed: tuple[float, float],
    trip_time: str,
    at_level: Collection[str],
    holds: Collection[str] = (),
    amps_hold_in: Collection[Mode] = MODES,
    amps_doubt: str = "",
    own_levels: Mapping[str, float | None] = MappingProxyType({}),
) -> list[str]:
    """The lines a turn-on is approved with, in the prompt's order: the most important
    first. ``allowed`` is what a live change is checked against."""
    return [
        _turns_on(mode, setpoint),
        *_may_set(mode, allowed),
        _shuts_off(levels, at_level, holds, mode in amps_hold_in),
        f"Shutoff can take {trip_time}.",
        "Current can go higher before then, so limit it at the source."
        + (amps_doubt and f" {amps_doubt}"),
        *(
            [
                f"The load's own shutoffs {goes_back_to(own_levels)} once the input reads off."
            ]
            if own_levels
            else []
        ),
        *_timer_notes(timer_s),
        *_ratings_that_apply(row, policy, levels),
    ]


def grant_notes(
    row: LoadModelRow,
    policy: ChannelPolicy,
    grant: ChannelLimit,
    name: str,
    trip_time: str,
    holds: Collection[str] = (),
    amps_hold_in: Collection[Mode] = MODES,
) -> list[str]:
    """What a grant on this load must show, since its armed calls aren't prompted. A
    grant can cover other instruments too, so each line names the load. The watts are
    the volts times the amps, which a later raise of the limits can't move."""
    volts, amps = _held(row, "volts", grant.volts), _held(row, "amps", grant.amps)
    most = _decimal(volts) * _decimal(amps)
    ceiling = _decimal(bound(policy, "watts", row))
    levels = Levels(volts, amps, _held(row, "watts", min(most, ceiling)))
    lower = not by_rating(policy, "watts", row) and ceiling < most
    limits = [
        (
            f"{name}: approved shutoff settings go up to {_exact(amps)} A,"
            f" {_exact(volts)} V and {_exact(float(most))} W."
        ),
        *(
            [f"The bench limit is {_exact(policy['watts'])} W now, so that applies."]
            if lower
            else []
        ),
        *_ratings_that_apply(row, policy, levels),
    ]
    at = listed([quantity for quantity in ("amps", "watts") if quantity in holds], "or")
    held = (
        f"{name}: at its {at} setting it doesn't shut off: it holds there, and goes on"
        " drawing."
    )
    # untested: bk-amps-in-cv
    unsaid = [mode for mode in MODES if "amps" in holds and mode not in amps_hold_in]
    if unsaid:
        held += (
            " Its manual doesn't say that it holds at its amps in"
            f" {listed(unsaid, 'or')}, so more can flow there."
        )
    return [
        (
            f"This session may turn on {name} {INPUT} in any mode and change its setting"
            " without asking again."
        ),
        " ".join(limits),
        (
            f"{name}: voltage mode (cv) allows up to {_exact(volts)} V and resistance"
            " mode (cr) allows the full resistance range. Neither mode sets the current."
        ),
        *([held] if holds else []),
        f"{name}: its own shutoff can take {trip_time}.",
        f"{name}: current can go higher before then, so limit it at the source.",
        (
            f"{name}: every turn-on under this grant needs a timer, which ends by the"
            " grant's expiry if it has one."
        ),
        (
            f"{name}: {INPUT} can stay on past its timer if Beamfind fails, the computer"
            " sleeps or USB disconnects."
        ),
    ]


def clock_text(wall: float | None) -> str | None:
    return None if wall is None else time.strftime("%H:%M:%S", time.localtime(wall))
