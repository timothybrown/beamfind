"""A supply's tool arguments, and its readings."""

from dataclasses import dataclass
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, Field

from beamfind.instruments.base import OutputState, ToolInput, ToolResult

type Quantity = Literal["volts", "amps"]
type Regulation = Literal["CV", "CC", "UR"]
Number = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


@dataclass(frozen=True)
class Measured:
    """What an output gives. None is unread. ``regulation`` is asked only of one that
    reads on."""

    volts: float | None = None
    amps: float | None = None
    watts: float | None = None
    regulation: Regulation | None = None


class Connected(NamedTuple):
    """What a family found out about the supply itself: everything, a line each, and
    those of the lines that belong in a connection's first result."""

    setup: list[str]
    first: list[str]


class StatusArgs(ToolInput):
    full: bool = Field(
        False,
        description="Also read what can change an output by itself, the options and"
        " the power-on setting",
    )


class OutputStatus(BaseModel):
    """One output. Null is unread, but for regulation, which only an output that's on
    has."""

    output: OutputState
    volts_set: float | None
    amps_set: float | None
    volts: float | None = Field(description="Measured at the output")
    amps: float | None
    watts: float | None
    regulation: Regulation | None = Field(
        description="Constant voltage (CV), constant current (CC) or between them (UR)"
    )


class SupplyStatus(ToolResult):
    model: str
    firmware: str
    serial: str
    notices: list[str]
    outputs: dict[str, OutputStatus]
    movers: list[str] | None = Field(
        None,
        description="With full: what is on, or couldn't be read, and can change an"
        " output by itself",
    )
    setup: list[str] | None = Field(
        None, description="With full: the options and the power-on setting"
    )
    errors: list[str]


class ConfigureArgs(ToolInput):
    output: str = Field(description="The output to set, such as CH1. It must be off")
    volts: Number | None = None
    amps: Number | None = None


class ConfigureResult(ToolResult):
    """Both settings as the supply holds them now."""

    output: str
    volts: float | None
    amps: float | None
