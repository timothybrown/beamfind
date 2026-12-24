"""What supplies share of their bench limits. Volts and amps are each a number or "none",
which leaves only the rating. A cap asks for the supply's own shutoff at that limit, so it
needs a number. A supply without one of the shutoffs leaves its cap out of ``caps``."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, NamedTuple

from beamfind.config import ChannelLimit
from beamfind.instruments.base import ModelRow
from beamfind.limits import NONE, ChannelPolicy, FieldKind, LimitField, LimitsModel

SUPPLY_FIELDS: Final = (
    LimitField("volts", FieldKind.CEILING, minimum=0),
    LimitField("amps", FieldKind.CEILING, minimum=0),
    LimitField("high_voltage_v", FieldKind.CEILING, minimum=0, default=30),
    LimitField("supply_volts_cap", FieldKind.CAP, needs_numeric=("volts",)),
    LimitField("supply_amps_cap", FieldKind.CAP, needs_numeric=("amps",)),
)
SUPPLY_LIMITS: Final = LimitsModel(
    SUPPLY_FIELDS, caps=frozenset({"supply_volts_cap", "supply_amps_cap"})
)
# volts and amps, with their units, as the limits' fields and every refusal name them.
QUANTITIES: Final = (("volts", "V"), ("amps", "A"))


class Shutoff(NamedTuple):
    """How a supply's own shutoff takes its level: the step, which is also the lowest,
    and how far off it may act, as a share of the level and a fixed part. None if no
    guide says."""

    step: Decimal
    tolerance: tuple[Decimal, Decimal] | None


class Rated(NamedTuple):
    """What an output is rated for, the steps that its settings go in, and its shutoffs
    on volts and amps."""

    volts: float
    amps: float
    volts_step: Decimal
    amps_step: Decimal
    shutoffs: Mapping[str, Shutoff]


# The functions below take a ``Rated``, or just the volts and amps of one.


def resolved(policy: ChannelPolicy, rating: Sequence) -> ChannelLimit:
    """The bounds ``policy`` sets on an output: each "none" is the rating."""
    volts, amps = (
        rated if policy[name] == NONE else policy[name]
        for (name, _), rated in zip(QUANTITIES, rating, strict=False)
    )
    return ChannelLimit(volts=volts, amps=amps)


def above_rating(output: str, policy: ChannelPolicy, rating: Sequence) -> str | None:
    """Why ``policy`` can't be ``output``'s: a limit above its rating, named as
    ``<output>.<field>``, as the limits model names its own refusals."""
    for (name, unit), rated in zip(QUANTITIES, rating, strict=False):
        value = policy[name]
        if value != NONE and value > rated:
            return (
                f"{output}.{name}: {value:g} {unit} is above {output}'s rating,"
                f" {rated:g} {unit}"
            )
    return None


def unlimited(output: str, policy: ChannelPolicy, rating: Sequence) -> str | None:
    """The warning for quantities whose limit is "none", or None if there are none."""
    unbounded = [
        (name, f"{rated:g} {unit}")
        for (name, unit), rated in zip(QUANTITIES, rating, strict=False)
        if policy[name] == NONE
    ]
    if not unbounded:
        return None
    names = " or ".join(name for name, _ in unbounded)
    ratings = ", ".join(rated for _, rated in unbounded)
    return f"{output} has no {names} limit: only its {ratings} rating bounds it"


@dataclass(frozen=True)
class SupplyModelRow(ModelRow):
    """One supply model, with its outputs. One without any is only recognised."""

    channels: tuple[str, ...]

    @property
    def supported(self) -> bool:
        return bool(self.channels)

    def channel_names(self) -> tuple[str, ...]:
        return self.channels
