"""Supply outputs and the channels that carry them."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Combination:
    output: str
    mode: str
    members: tuple[str, ...]
    carrier: str
    rating: tuple[float, float]
    label: str


# Keithley Series 2200 programming reference p. 2-17 and user manual
# pp. 7, 18-19, 24-25. The panel names the sums, both addressed through CH1.
SERIES_V1V2 = Combination(
    "V1+V2", "series", ("CH1", "CH2"), "CH1", (60.0, 1.5), "CH1 (V1+V2, series)"
)
PARALLEL_I1I2 = Combination(
    "I1+I2", "parallel", ("CH1", "CH2"), "CH1", (30.0, 3.0), "CH1 (I1+I2, parallel)"
)


class SupplyLayout(Protocol):
    @property
    def channels(self) -> tuple[str, ...]: ...

    @property
    def combinations(self) -> tuple[Combination, ...]: ...


def combination_for(layout: SupplyLayout, mode: str | None) -> Combination | None:
    """Match the instrument's uppercase reading to a configuration mode."""
    return next((c for c in layout.combinations if c.mode.upper() == mode), None)


def combination_named(layout: SupplyLayout, name: str) -> Combination | None:
    return next((c for c in layout.combinations if c.output == name), None)


def usable_outputs(layout: SupplyLayout, mode: str | None) -> tuple[str, ...]:
    if mode == "NONE":
        return layout.channels
    active = combination_for(layout, mode)
    if active is None:
        return ()
    return tuple(
        active.output if name == active.carrier else name
        for name in layout.channels
        if name == active.carrier or name not in active.members
    )


def output_for(layout: SupplyLayout, name: str, mode: str | None) -> str:
    active = combination_for(layout, mode)
    return active.output if active and name == active.carrier else name


def refusal(name: str, layout: SupplyLayout, mode: str | None, unit: str) -> str | None:
    """Why this output cannot take a write. Turning off always bypasses this.
    ``unit`` is the supply's name in the bench file, which its tools start with."""
    active = combination_for(layout, mode)
    wanted = combination_named(layout, name)
    if wanted is None and name not in layout.channels:
        return f"this supply has no {name}"
    if mode != "NONE" and active is None:
        reading = "is unreadable" if mode is None else f"reads {mode}"
        return (
            f'the supply mode {reading}: leave it with {unit}_configure(combine="off")'
        )
    if wanted and wanted != active:
        why = f"{name} needs the supply in {wanted.mode}, and it reads {mode}"
        if active:
            return why
        return f'{why}: combine it first with {unit}_configure(combine="{wanted.mode}")'
    if active and name in active.members and name != active.carrier:
        return (
            f"{name} is part of {active.output} while the supply is in {active.mode};"
            f" use {active.carrier}"
        )
    return None


def members_of(layout: SupplyLayout, name: str) -> tuple[str, ...]:
    combination = combination_named(layout, name)
    return combination.members if combination else (name,)
