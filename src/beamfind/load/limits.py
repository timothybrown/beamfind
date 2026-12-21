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
    says which of its queries are verified."""

    volts: float
    amps: float
    watts: float
    profile: str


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
