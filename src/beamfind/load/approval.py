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
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from beamfind.config import ChannelLimit
from beamfind.cover import CoverReasons
from beamfind.instruments.base import ToolError
from beamfind.limits import NONE, ChannelPolicy
from beamfind.load.limits import (
    _FIELDS,
    INPUT,
    LoadModelRow,
    _exact,
    bound,
    rating_problems,
)
from beamfind.load.types import Mode

# The timer a preview proposes when none is asked for.
DEFAULT_TIMER_S: Final = 600
# What a preview leaves between an armed call's timer and its grant's end, for the
# calls in between.
GRANT_SLACK_S: Final = 30
# A source below this reads as no source: a level near zero would trip as it comes up.
SOURCE_V: Final = Decimal("0.5")
# The preview's margins: a tenth, and at least this much.
_MARGIN: Final = Decimal("0.1")
_MIN_MARGIN: Final = {"volts": Decimal("0.5"), "amps": Decimal("0.01")}

# Why a session can't change the setpoint while the input is on.
COVER_REASONS: Final = CoverReasons(
    missing="this session has no approval in force to change {name}",
    other_session="the approval to change {name} belongs to another session",
    reconnected="{name} reconnected since the turn-on was approved",
    bench_safe="bench_safe ran since the turn-on was approved",
    deadline="the timer's deadline has passed",
    grant_ended="the grant behind the turn-on has ended",
)

_TRIPPED: Final = {
    "ovp": "over-voltage",
    "ocp": "over-current",
    "opp": "over-power",
}
_LIMITED: Final = {"volts": "voltage", "amps": "current", "watts": "power"}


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

    def __str__(self) -> str:
        return (
            f"{_exact(self.volts)} V, {_exact(self.amps)} A or {_exact(self.watts)} W"
        )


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
            f"A {_LIMITED[quantity]} level of {_exact(float(value))} {symbol} is 0 at"
            f" the {row.idn_model}'s step of {_exact(step_of(row, quantity))} {symbol}."
            " A protection level of 0 may mean no protection, so give at least one step."
        )
    return level


def trip_levels(
    row: LoadModelRow,
    policy: ChannelPolicy,
    max_volts: float,
    max_amps: float,
    *,
    name: str,
) -> Levels:
    """The levels that hold an envelope, once it is checked against the bench limits
    as it was given: rounding never brings a request inside them."""
    if problems := rating_problems(policy, row):
        raise ToolError(
            " ".join(problems), next_step=f"lower it with {name}_limits_lower first"
        )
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
        return "The source's voltage couldn't be read."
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


def proposed_amps(mode: Mode, setpoint: float, volts: float) -> Decimal | None:
    """The most amps to propose, from the current the mode implies at this voltage.
    None where nothing implies one: the bench limit then."""
    value, read = _decimal(setpoint), _decimal(volts)
    if mode == "cc":
        return _with_margin(value, "amps")
    if mode == "cv" or read < SOURCE_V or not value:
        return None
    return _with_margin(read / value if mode == "cr" else value / read, "amps")


def clipped(row: LoadModelRow, quantity: str, *bounds: float | Decimal | None) -> float:
    """The lowest of these, rounded down to the load's step. None is no bound."""
    lowest = min(Decimal(str(b)) for b in bounds if b is not None)
    return round_down(lowest, step_of(row, quantity))


# The text people approve


def _listed(words: Collection[str]) -> str:
    *first, last = words
    return f"{', '.join(first)} and {last}" if first else last


def _ratings_that_apply(row: LoadModelRow, policy: ChannelPolicy) -> list[str]:
    return [
        f"No {_LIMITED[quantity]} limit is set, so the {row.idn_model}'s"
        f" {_exact(getattr(row, quantity))} {symbol} rating applies."
        for quantity, symbol in _FIELDS
        if policy[quantity] == NONE
    ]


def input_on_notes(
    row: LoadModelRow,
    policy: ChannelPolicy,
    mode: Mode,
    setpoint: float,
    levels: Levels,
    timer_s: float | str,
    tripped: Collection[str],
    trip_time: str,
) -> list[str]:
    """The lines a turn-on is approved with, in the prompt's order."""
    shown = _exact(setpoint)
    does = {
        "cc": f"The load draws {shown} A.",
        "cv": (
            f"The load pulls the source down toward {shown} V and draws whatever"
            " current that takes."
        ),
        "cr": f"The load acts as a {shown} Ω resistor.",
        "cp": f"The load draws {shown} W, so its current rises as the voltage falls.",
    }
    notes = [
        does[mode],
        (
            f"The load turns its own input off within {trip_time} of seeing more than"
            f" {levels}. More can flow until then, so limit the source too."
        ),
        (
            "While the input is on, this session may change the setpoint without"
            " asking, inside those limits."
        ),
        "Beamfind won't turn the input off by itself."
        if timer_s == "none"
        else (
            f"Beamfind turns the input off after {_exact(timer_s)} s. It can do that"
            " only while Beamfind is running, the computer is awake and the USB link"
            " is up."
        ),
    ]
    if tripped:
        those = "that trip" if len(tripped) == 1 else "those trips"
        notes.append(
            f"The load tripped on {_listed([_TRIPPED[flag] for flag in tripped])}"
            f" earlier. Turning the input on clears {those}."
        )
    return [*notes, *_ratings_that_apply(row, policy)]


def grant_notes(
    row: LoadModelRow,
    policy: ChannelPolicy,
    grant: ChannelLimit,
    name: str,
    trip_time: str,
) -> list[str]:
    """What a grant on this load must show, since its armed calls aren't prompted. The
    watts are the volts times the amps, which a later raise of the limits can't move."""
    volts, amps = _held(row, "volts", grant.volts), _held(row, "amps", grant.amps)
    most = _decimal(volts) * _decimal(amps)
    first = [
        (
            f"{name} {INPUT} up to {_exact(volts)} V and {_exact(amps)} A, so at most"
            f" {_exact(float(most))} W."
        )
    ]
    if policy["watts"] != NONE and _decimal(policy["watts"]) < most:
        limit = _exact(policy["watts"])
        first.append(f"The bench limit of {limit} W is lower and applies.")
    return [
        " ".join([*first, *_ratings_that_apply(row, policy)]),
        f"{name}: each armed input-on's timer is due by the grant's end.",
        (
            f"{name}: its input can keep drawing if Beamfind stops or the USB link"
            f" drops. Its own trips act within {trip_time}, so limit the source too."
        ),
    ]


def clock_text(wall: float | None) -> str | None:
    return None if wall is None else time.strftime("%H:%M:%S", time.localtime(wall))
