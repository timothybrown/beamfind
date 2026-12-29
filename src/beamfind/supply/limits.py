"""What supplies share of their bench limits. Volts and amps are each a number or "none",
which leaves only the rating. A cap asks for the supply's own shutoff at that limit, so it
needs a number. A supply without one of the shutoffs leaves its cap out of ``caps``."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, NamedTuple

from beamfind.config import ChannelLimit
from beamfind.instruments.base import ModelRow
from beamfind.limit_changes import LimitsWords, Policies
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
# Each field as a change of the limits shows it, with its unit. A cap has none.
_SHOWN: Final = {
    "volts": ("volts", "V"),
    "amps": ("amps", "A"),
    "high_voltage_v": ("high-voltage line", "V"),
    "supply_volts_cap": ("own over-voltage shutoff", ""),
    "supply_amps_cap": ("own over-current shutoff", ""),
}
LIMITS_WORDS: Final = LimitsWords(
    unknown_channels="{name} has no {channels}.",
    unreadable="{error}. Use {name}_limits_raise for a raise.",
    loosens="To loosen a limit, use {name}_limits_raise.",
    unchanged="Lower a limit or ask for a shutoff. Leave unchanged values out.",
    channel_unchanged="For {channel}, leave unchanged values out.",
    incomplete="Give every field for each of {channels}, as bench_status shows them.",
)
# volts and amps, with their units, as the limits' fields and every refusal name them.
QUANTITIES: Final = (("volts", "V"), ("amps", "A"))


class Shutoff(NamedTuple):
    """How a supply's own shutoff takes its level: the step, the lowest, and how far off
    it may act, as a share of the level and a fixed part. None if no guide says."""

    step: Decimal
    lowest: Decimal
    tolerance: tuple[Decimal, Decimal] | None


class Rated(NamedTuple):
    """What an output is rated for, the steps that its settings go in, its shutoffs on
    volts and amps that have a level, and the lowest amps it can be set to. With ``negative``
    its volts lie below zero, and every setting and limit of them is given without the minus
    sign. What it measures keeps its sign."""

    volts: float
    amps: float
    volts_step: Decimal
    amps_step: Decimal
    shutoffs: Mapping[str, Shutoff]
    lowest_amps: Decimal = Decimal(0)
    negative: bool = False

    def signed(self, volts: float | None) -> float | None:
        """A setting as it is at the terminals."""
        return -volts if self.negative and volts else volts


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


def change_line(unit: str, before: Policies, after: Policies) -> str:
    """What changes, and only that, for each output. A person approves a raise by it."""

    def shown(value: float | str | bool, symbol: str) -> str:
        if isinstance(value, bool):
            return "asked for" if value else "not asked for"
        if value == NONE:
            return value
        return f"{Decimal(str(value)).normalize():f} {symbol}"

    changes = []
    for output, new in after.items():
        fields = [
            f"{name} {shown(before[output][field], symbol)} → {shown(new[field], symbol)}"
            for field, (name, symbol) in _SHOWN.items()
            if before[output][field] != new[field]
        ]
        if fields:
            changes.append(f"{output} {', '.join(fields)}")
    return f"{unit} {'; '.join(changes)}"


@dataclass(frozen=True)
class SupplyModelRow(ModelRow):
    """One supply model, with its outputs. One without any is only recognised."""

    channels: tuple[str, ...]

    @property
    def supported(self) -> bool:
        return bool(self.channels)

    def channel_names(self) -> tuple[str, ...]:
        return self.channels
