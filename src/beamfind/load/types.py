"""A load's tool arguments, and its readings."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import Field, StrictFloat, StrictInt

from beamfind.instruments.base import OutputState, ToolInput, ToolResult
from beamfind.load.limits import LoadModelRow

type Mode = Literal["cc", "cv", "cr", "cp"]
MODES: tuple[Mode, ...] = ("cc", "cv", "cr", "cp")
QUANTITIES = ("volts", "amps", "watts")
TRIPS = ("ovp", "ocp", "opp")
LimitTables = dict[str, dict[str, StrictInt | StrictFloat | Literal["none"]]]


class StatusArgs(ToolInput):
    """Read the whole load."""

    after: LimitTables | None = Field(
        None, description="Proposed volts, amps and watts for INPUT"
    )


class LoadStatus(ToolResult):
    """Null fields and unknown switches have no trustworthy reading in this call."""

    model: str
    firmware: str
    serial: str
    row: LoadModelRow
    limits: str
    change: str | None = None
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


class ConfigureArgs(ToolInput):
    """Change the mode, the active setpoint or both."""

    mode: Mode | None = None
    setpoint: StrictFloat | StrictInt | str | None = Field(
        default=None,
        description="Plain decimal in amps (cc), volts (cv), ohms (cr) or watts (cp).",
    )


class ConfigureResult(ToolResult):
    """The mode as read and, if requested, the setpoint as read."""

    mode: Mode
    setpoint: float | None


class LowerArgs(ToolInput):
    limits: LimitTables = Field(min_length=1)


class RaiseArgs(ToolInput):
    before: LimitTables = Field(min_length=1)
    after: LimitTables = Field(min_length=1)
    change: str = Field(description="Copy the change line exactly from status.")


class LoadLimitsResult(ToolResult):
    op_id: str
    change: str
    before: LimitTables
    after: LimitTables


class NoArgs(ToolInput):
    """No arguments."""


class InputOffArgs(ToolInput):
    """No arguments: a load has one input. The server lets only this turn-off's own
    arguments through while the service restarts."""


@dataclass(frozen=True)
class Measurements:
    volts: float | None
    amps: float | None
    watts: float | None
    trip_flags: dict[str, bool | None] = field(
        default_factory=lambda: dict.fromkeys(TRIPS)
    )

    def __str__(self) -> str:
        def show(value: float | None, symbol: str) -> str:
            return f"{value:g} {symbol}" if value is not None else f"unknown {symbol}"

        return f"{show(self.volts, 'V')}, {show(self.amps, 'A')} and {show(self.watts, 'W')}"
