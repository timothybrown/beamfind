"""What supplies share of their bench limits: the fields, and how a rating bounds them.

A channel's limits are volts and amps, each a number or "none", which leaves only the
rating to bound it, and the line above which a turn-on needs the person's extra
confirmation. A supply that can be asked for a cap of its own adds that field."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from beamfind.config import ChannelLimit
from beamfind.instruments.base import ModelRow
from beamfind.limits import NONE, ChannelPolicy, FieldKind, LimitField

SUPPLY_FIELDS: Final = (
    LimitField("volts", FieldKind.CEILING, minimum=0),
    LimitField("amps", FieldKind.CEILING, minimum=0),
    LimitField("high_voltage_v", FieldKind.CEILING, minimum=0, default=30),
)
# volts and amps, with their units, as the limits' fields and every refusal name them.
QUANTITIES: Final = (("volts", "V"), ("amps", "A"))

type Rating = tuple[float, float]  # volts, amps


def resolved(policy: ChannelPolicy, rating: Rating) -> ChannelLimit:
    """The bounds ``policy`` sets on an output with this rating: each "none" is the
    rating."""
    volts, amps = (
        rated if policy[name] == NONE else policy[name]
        for (name, _), rated in zip(QUANTITIES, rating, strict=True)
    )
    return ChannelLimit(volts=volts, amps=amps)


def above_rating(output: str, policy: ChannelPolicy, rating: Rating) -> str | None:
    """Why ``policy`` can't be ``output``'s: a limit above its rating, named as
    ``<output>.<field>``, as the limits model names its own refusals."""
    for (name, unit), rated in zip(QUANTITIES, rating, strict=True):
        value = policy[name]
        if value != NONE and value > rated:
            return (
                f"{output}.{name}: {value:g} {unit} is above {output}'s rating,"
                f" {rated:g} {unit}"
            )
    return None


def unlimited(output: str, policy: ChannelPolicy, rating: Rating) -> str | None:
    """The warning for each of ``output``'s quantities whose limit is "none", naming
    the rating that alone bounds it, or None if each has a number."""
    unbounded = [
        (name, f"{rated:g} {unit}")
        for (name, unit), rated in zip(QUANTITIES, rating, strict=True)
        if policy[name] == NONE
    ]
    if not unbounded:
        return None
    names = " or ".join(name for name, _ in unbounded)
    ratings = ", ".join(rated for _, rated in unbounded)
    return f"{output} has no {names} limit: only its {ratings} rating bounds it"


@dataclass(frozen=True)
class Rated:
    """What an output is rated for, and the steps that its settings go in."""

    volts: float
    amps: float
    volts_step: Decimal
    amps_step: Decimal


@dataclass(frozen=True)
class SupplyModelRow(ModelRow):
    """One supply model, with its outputs. One without any is only recognised."""

    channels: tuple[str, ...]

    @property
    def supported(self) -> bool:
        return bool(self.channels)

    def channel_names(self) -> tuple[str, ...]:
        return self.channels
