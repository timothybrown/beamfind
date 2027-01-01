"""A load's bench limits: the most volts, amps and watts at its one input."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Annotated, Final

from pydantic import Field

from beamfind.instruments.base import ModelRow, ToolError
from beamfind.limit_changes import LimitsWords
from beamfind.limits import (
    NONE,
    ChannelPolicy,
    FieldKind,
    LimitField,
    LimitsModel,
    lower_to_rating,
)

INPUT: Final = "INPUT"
_FIELDS: Final = (("volts", "V"), ("amps", "A"), ("watts", "W"))
_KINDS: Final = {"volts": "voltage", "amps": "current", "watts": "power"}


@dataclass(frozen=True)
class LoadModelRow(ModelRow):
    """One load model: what its input is rated for, and the catalog profile that
    says which of its queries are verified. None means the range or step isn't
    known for this model."""

    volts: float
    amps: float
    watts: float
    profile: str
    volts_step: float | None = None
    amps_step: float | None = None
    watts_step: float | None = None
    ohms_step: float | None = None
    ohms_range: tuple[float, float] | None = None
    # The lowest setting in constant voltage. Shown only where it isn't 0.
    volts_low: Annotated[float, Field(exclude_if=lambda volts: not volts)] = 0


def format_value(value: float | Decimal, step: float) -> str:
    """Show the exact setting at its resolution. Never round a request to fit."""
    number, tick = Decimal(str(value)), Decimal(str(step))
    if not number.is_finite() or number % tick:
        raise ValueError(f"{value} isn't a multiple of {step}")
    return format(number.quantize(tick), "f")


def matches(value: float, actual: float | None, step: float) -> bool:
    """Only a reading gets the half-step allowance, never a request."""
    return (
        actual is not None
        and abs(Decimal(str(value)) - Decimal(str(actual))) <= Decimal(str(step)) / 2
    )


def held_to(value: float, actual: float, step: float) -> bool:
    """Whether a shutoff setting reads as approved. A load may round it down, by less than a
    step, and never up."""
    under = Decimal(str(value)) - Decimal(str(actual))
    return 0 <= under < Decimal(str(step))


_SETTINGS = {
    "cc": ("amps", "A"),
    "cv": ("volts", "V"),
    "cr": ("ohms", "Ω"),
    "cp": ("watts", "W"),
}


def setpoint_range(
    row: LoadModelRow, policy: ChannelPolicy, mode: str, highest: float | None = None
) -> tuple[float, float]:
    """The lowest and the highest setpoint that the model and the bench limits allow,
    and ``highest`` where an approval allows less."""
    field, _ = _SETTINGS[mode]
    if getattr(row, f"{field}_step") is None or (
        mode == "cr" and row.ohms_range is None
    ):
        raise ToolError(f"The {row.idn_model}'s {mode} range or step is unknown.")
    if mode == "cr":
        return row.ohms_range
    high = bound(policy, field, row)
    low = row.volts_low if mode == "cv" else 0
    return low, high if highest is None else min(high, highest)


def with_symbol(quantity: str, value: float) -> str:
    """The value as people read it, by mode or by quantity: "0.1 A"."""
    symbol = (
        _SETTINGS[quantity][1] if quantity in _SETTINGS else dict(_FIELDS)[quantity]
    )
    return f"{_exact(value)} {symbol}"


def checked_setpoint(
    row: LoadModelRow,
    policy: ChannelPolicy,
    mode: str,
    value: float | str,
    *,
    raise_tool: str = "limits_raise",
) -> tuple[float, float]:
    """Validate before changing mode. Return the setting and the step for read-back.
    Only a setpoint past the bench limits has a way out: raising them."""
    low, high = setpoint_range(row, policy, mode)
    field, _ = _SETTINGS[mode]
    step = getattr(row, f"{field}_step")
    rated = mode == "cr" or high == getattr(row, field)

    def refused(way: str | None = None) -> ToolError:
        who = f"The {row.idn_model} allows" if rated else "The bench limits allow"
        return ToolError(
            f"Refused {mode} setting {value!r}. {who} a plain decimal from"
            f" {_exact(low)} to {with_symbol(mode, high)} in steps of"
            f" {with_symbol(mode, step)}.",
            next_step=way,
        )

    if isinstance(value, str) and not re.fullmatch(
        r"[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)", value
    ):
        raise refused()
    number = Decimal(str(value))
    if not number.is_finite() or number < Decimal(str(low)):
        raise refused()
    if number > Decimal(str(high)):
        raise refused(
            "choose a lower setting"
            + ("" if rated else f". For more, raise the bench limits with {raise_tool}")
        )
    try:
        return float(format_value(number, step)), step
    except ValueError:
        raise refused() from None


def _above_zero(policy: ChannelPolicy) -> str | None:
    for name, _ in _FIELDS:
        value = policy[name]
        if value != NONE and value <= 0:
            return (
                f'{name} must be above 0, or "none" for the model\'s rating: the load'
                " may read a shutoff setting of 0 as no protection"
            )
    return None


LOAD_LIMITS: Final = LimitsModel(
    fields=tuple(LimitField(name, FieldKind.CEILING) for name, _ in _FIELDS),
    caps=frozenset(),
    cross_check=_above_zero,
)

LIMITS_WORDS = LimitsWords(
    unknown_channels="{name} has only INPUT. Unknown inputs: {channels}",
    unreadable="{error}. Use {name}_limits_raise for a raise.",
    loosens="To loosen a limit, use {name}_limits_raise.",
    unchanged="Lower volts, amps or watts. Leave unchanged values out.",
    channel_unchanged="For {channel}, leave unchanged values out.",
    incomplete="Give volts, amps and watts for {channels} alone.",
)


def by_rating(policy: ChannelPolicy, name: str, row: LoadModelRow) -> bool:
    """Whether the model's rating is what holds: ``policy`` has "none", or more than that.
    The file's limits can be older than the identity."""
    return policy[name] == NONE or policy[name] > getattr(row, name)


def bound(policy: ChannelPolicy, name: str, row: LoadModelRow) -> float:
    """The most volts, amps or watts that ``policy`` allows, never above the rating."""
    return float(getattr(row, name) if by_rating(policy, name, row) else policy[name])


def _exact(value: float) -> str:
    """The number in plain digits, neither rounded nor with an exponent: people
    approve this text."""
    digits = format(Decimal(repr(float(value))), "f")
    return digits.rstrip("0").rstrip(".") if "." in digits else digits


def limit_line(policy: ChannelPolicy, row: LoadModelRow | None) -> str:
    """The limits as people see them everywhere. Until the load is identified
    (``row`` None) a "none" has no number to show."""
    shown = []
    for name, unit in _FIELDS:
        if row is not None and by_rating(policy, name, row):
            rating = f"{_exact(getattr(row, name))} {unit}"
            shown.append(f"{rating} (the {row.idn_model}'s rating)")
        elif policy[name] == NONE:
            shown.append(f"the model's rating in {name}")
        else:
            shown.append(f"{_exact(policy[name])} {unit}")
    volts, amps, watts = shown
    return f"{INPUT} up to {volts}, {amps} and {watts}"


def rating_problems(
    policy: ChannelPolicy,
    row: LoadModelRow,
    *,
    before: ChannelPolicy | None = None,
) -> list[str]:
    """Excessive limits may already be in the file, and then the input isn't turned on. A
    new one must fit."""
    problems = []
    for field, symbol in _FIELDS:
        allowed = getattr(row, field)
        value = policy[field]
        if value == NONE or (before is not None and before[field] == value):
            continue
        if value > allowed:
            problems.append(
                f"A limit of {_exact(value)} {symbol} is above the"
                f" {row.idn_model}'s rating of {_exact(allowed)} {symbol}."
            )
    return problems


def above_rating(
    policy: ChannelPolicy, row: LoadModelRow, name: str
) -> tuple[str, str] | None:
    """Why the input can't be turned on with these limits, and what to do about it."""
    rating = {field: getattr(row, field) for field, _ in _FIELDS}
    if way := lower_to_rating(name, INPUT, policy, rating):
        problems = " ".join(rating_problems(policy, row))
        return f"{problems} So the input can't be turned on.", way
    return None


def step_problems(
    policy: ChannelPolicy, row: LoadModelRow, *, before: ChannelPolicy | None = None
) -> list[str]:
    """Protection rounds down. An existing low limit can be repaired separately."""
    problems = []
    for field, symbol in _FIELDS:
        value = policy[field]
        if value == NONE or (before is not None and before[field] == value):
            continue
        step = getattr(row, f"{field}_step")
        if step is not None and value < step:
            problems.append(
                f"A limit of {_exact(value)} {symbol} is below the {row.idn_model}'s"
                f" step of {_exact(step)} {symbol}. The load would hold it as 0,"
                " which may mean no protection."
            )
    return problems


def shutoff_last_read(name: str, quantity: str) -> str:
    """How each notice about a shutoff setting begins."""
    return f"{name}'s {_KINDS[quantity]} shutoff last read"


def level_problems(
    levels: Mapping[str, float | None], policy: ChannelPolicy, row: LoadModelRow
) -> list[str]:
    """Every protection level that prevents lowering limits with the input on."""
    problems = []
    for field, symbol in _FIELDS:
        level = levels.get(field)
        ceiling = bound(policy, field, row)
        if by_rating(policy, field, row):  # a load's own can be above that
            continue
        if level is None or not isfinite(level):
            problems.append(f"The {_KINDS[field]} shutoff setting is unknown.")
        elif level <= 0:
            problems.append(
                f"The {_KINDS[field]} shutoff setting reads {_exact(level)} {symbol}, so"
                " protection may be disabled."
            )
        elif level > ceiling:
            problems.append(
                f"The {_KINDS[field]} shutoff setting reads {_exact(level)} {symbol},"
                f" above the {_exact(ceiling)} {symbol} limit."
            )
    return problems


def limit_warnings(
    policy: ChannelPolicy,
    row: LoadModelRow | None,
    name: str,
    levels: Mapping[str, float],
) -> list[str]:
    """Judge the last readings against the same limits the caller is showing."""
    warnings = [limit_line(policy, row)] if NONE in policy.values() else []
    if row is not None:
        if above := above_rating(policy, row, name):
            warnings.append(" ".join(above))
        for problem in step_problems(policy, row):
            warnings.append(
                f"{problem} Use {name}_limits_raise before turning the input on."
            )
        for field, symbol in _FIELDS:
            level = levels.get(field)
            ceiling = bound(policy, field, row)
            over = level is not None and level > ceiling
            if over and not by_rating(policy, field, row):
                warnings.append(
                    f"{shutoff_last_read(name, field)} {_exact(level)} {symbol}, above the"
                    f" {_exact(ceiling)} {symbol} bench limit. The next {name}_input_on"
                    f" sets it. {INPUT} has to be off for this. If it isn't yours, ask the"
                    " user first."
                )
    return warnings
