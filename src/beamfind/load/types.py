"""A load's tool arguments, and its readings."""

from dataclasses import dataclass

from beamfind.instruments.base import ToolInput


class NoArgs(ToolInput):
    """No arguments."""


class InputOffArgs(ToolInput):
    """No arguments: a load has one input. The server lets only this turn-off's own
    arguments through while the service restarts."""


@dataclass(frozen=True)
class Measurements:
    volts: float
    amps: float
    watts: float

    def __str__(self) -> str:
        return f"{self.volts:g} V, {self.amps:g} A and {self.watts:g} W"
