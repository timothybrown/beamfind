"""A load's bench limits: the most volts, amps and watts at its one input."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from beamfind.instruments.base import ModelRow
from beamfind.limits import (
    NONE,
    ChannelPolicy,
    FieldKind,
    LimitField,
    LimitsModel,
)

INPUT: Final = "INPUT"
_FIELDS: Final = (("volts", "V"), ("amps", "A"), ("watts", "W"))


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


def _above_zero(policy: ChannelPolicy) -> str | None:
    for name, _ in _FIELDS:
        value = policy[name]
        if value != NONE and value <= 0:
            return (
                f'{name} must be above 0, or "none" for the model\'s rating: the load'
                " may read a protection level of 0 as no protection"
            )
    return None


LOAD_LIMITS: Final = LimitsModel(
    fields=tuple(LimitField(name, FieldKind.CEILING) for name, _ in _FIELDS),
    caps=frozenset(),
    cross_check=_above_zero,
)


def bound(policy: ChannelPolicy, name: str, row: LoadModelRow) -> float:
    """The number ``policy`` sets for volts, amps or watts, a "none" being the
    model's rating."""
    value = policy[name]
    return float(getattr(row, name) if value == NONE else value)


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
        if policy[name] != NONE:
            shown.append(f"{_exact(policy[name])} {unit}")
        elif row is None:
            shown.append(f"the model's rating in {name}")
        else:
            rating = f"{_exact(getattr(row, name))} {unit}"
            shown.append(f"{rating} (the {row.idn_model}'s rating)")
    volts, amps, watts = shown
    return f"{INPUT} up to {volts}, {amps} and {watts}"


def limit_warnings(
    policy: ChannelPolicy, row: LoadModelRow | None, name: str
) -> list[str]:
    """A missing ceiling resolves on identification. An excessive one needs a lower."""
    warnings = [limit_line(policy, row)] if NONE in policy.values() else []
    if row is not None:
        for field, symbol in _FIELDS:
            allowed = getattr(row, field)
            value = bound(policy, field, row)
            if value > allowed:
                warnings.append(
                    f"The bench limit of {_exact(value)} {symbol} exceeds the"
                    f" {row.idn_model}'s rating of {_exact(allowed)} {symbol}."
                    f" Use {name}_limits_lower before turning the input on."
                )
    return warnings
