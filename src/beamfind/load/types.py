"""A load's tool arguments, and its readings."""

from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from beamfind.instruments.base import OutputState, ToolInput, ToolResult
from beamfind.load.limits import LoadModelRow

type Mode = Literal["cc", "cv", "cr", "cp"]
MODES: tuple[Mode, ...] = ("cc", "cv", "cr", "cp")
QUANTITIES = ("volts", "amps", "watts")
TRIPS = ("ovp", "ocp", "opp")


class StatusArgs(ToolInput):
    """Read the whole load."""


class LoadStatus(ToolResult):
    """Null fields and unknown switches have no trustworthy reading in this call."""

    model: str
    firmware: str
    serial: str
    row: LoadModelRow
    limits: str
    notices: list[str] = Field(default_factory=list)
    input: OutputState = "unknown"
    input_reason: str | None = None
    mode: Mode | None = None
    setpoints: dict[Mode, float | None] = dict.fromkeys(MODES)
    readings: dict[str, float | None] = dict.fromkeys(QUANTITIES)
    levels: dict[str, float | None] = dict.fromkeys(QUANTITIES)
    trip_flags: dict[str, bool | None] = dict.fromkeys(TRIPS)
    remote_sense: OutputState = "unknown"
    short: OutputState = "unknown"
    test_program: str | None = None


class NoArgs(ToolInput):
    """No arguments."""


class InputOffArgs(ToolInput):
    """No arguments: a load has one input. The server lets only this turn-off's own
    arguments through while the service restarts."""


@dataclass(frozen=True)
class Measurements:
    readings: dict[str, float | None]
    trip_flags: dict[str, bool | None]

    def __str__(self) -> str:
        def show(name: str, symbol: str) -> str:
            value = self.readings[name]
            return f"{value:g} {symbol}" if value is not None else f"unknown {name}"

        return f"{show('volts', 'V')}, {show('amps', 'A')} and {show('watts', 'W')}"
