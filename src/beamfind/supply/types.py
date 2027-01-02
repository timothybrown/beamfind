"""A supply's tool arguments, and its readings."""

from dataclasses import dataclass
from typing import Annotated, Literal, NamedTuple, Protocol

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt

from beamfind.instruments.base import OutputState, Shown, ToolInput, ToolResult
from beamfind.service_timer import MAX_TIMER_S

type Quantity = Literal["volts", "amps"]
type Regulation = Literal["CV", "CC", "UR"]
Number = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


@dataclass(frozen=True)
class Measured:
    """What an output gives. ``regulation`` is asked only of one that reads on."""

    volts: float | None = None
    amps: float | None = None
    watts: float | None = None
    regulation: Regulation | None = None


class Trip(NamedTuple):
    """One of an output's own shutoffs, as it read. None is unread, or the level of one
    that has none."""

    level: float | None
    on: OutputState
    tripped: bool | None


class Connected(NamedTuple):
    """What a family read of the supply itself, a line each: all of it, and what
    belongs in a connection's first result."""

    setup: list[str]
    first: list[str]


LimitTables = dict[
    str, dict[str, StrictBool | StrictInt | StrictFloat | Literal["none"]]
]


class StatusArgs(ToolInput):
    full: bool = Field(
        False, description="Also read what the fields movers and setup say"
    )
    after: LimitTables | None = Field(
        None, description="Every output's limits as a raise would have them"
    )


class OutputStatus(BaseModel):
    """Null is unread, but for regulation, which only an output that's on has."""

    output: OutputState
    volts_set: float | None
    amps_set: float | None
    volts: float | None = Field(description="Measured, as are the amps and watts")
    amps: float | None
    watts: float | None
    regulation: Regulation | None = Field(
        description="Constant voltage (CV), constant current (CC) or between them (UR)"
    )


class Supplies(Protocol):
    volts: float | None
    amps: float | None
    volts_set: float | None
    amps_set: float | None
    regulation: str | None


def shown_output(name: str, output: Supplies) -> list[Shown]:
    """What an output gives and is set to, and how it regulates."""
    numbers = {"volts": "V", "amps": "A", "volts_set": "V", "amps_set": "A"}
    found = [
        Shown(what, getattr(output, what), unit, output=name)
        for what, unit in numbers.items()
    ]
    if output.regulation:
        found.append(Shown("regulation", text=output.regulation, output=name))
    return [one for one in found if one.value is not None or one.text]


def shown_set(name: str, volts: float | None, amps: float | None) -> list[Shown]:
    """What an output is set to, after a turn-on or a change."""
    found = (("volts_set", volts, "V"), ("amps_set", amps, "A"))
    return [Shown(*one, output=name) for one in found if one[1] is not None]


class SupplyStatus(ToolResult):
    model: str
    firmware: str
    serial: str
    change: str | None = Field(description="The change line for limits_raise")
    notices: list[str]
    outputs: dict[str, OutputStatus]
    timers: dict[str, dict] = Field(
        description="When Beamfind tries to turn an output off, for each with a timer"
    )
    movers: list[str] | None = Field(
        description="What is on, or couldn't be read, and can change an output by itself"
    )
    setup: list[str] | None = Field(description="The options and power-on setting")
    errors: list[str]

    def to_show(self) -> list[Shown]:
        return [
            one for name, o in self.outputs.items() for one in shown_output(name, o)
        ]


class ConfigureArgs(ToolInput):
    channel: str = Field(description="The output to set, such as CH1. It must be off")
    volts: Number | None = None
    amps: Number | None = None


class ConfigureResult(ToolResult):
    """Both settings as the supply holds them now."""

    channel: str
    volts: float | None
    amps: float | None

    def to_show(self) -> list[Shown]:
        return shown_set(self.channel, self.volts, self.amps)


# The shortest timer leaves room for what goes out between the commit, where it starts,
# and the turn-on.
MIN_TIMER_S = 30.0
DEFAULT_TIMER_S = 3600  # what a preview proposes under a grant, which needs one
TimerSeconds = (
    Annotated[
        float,
        Field(strict=True, ge=MIN_TIMER_S, le=MAX_TIMER_S, allow_inf_nan=False),
    ]
    | Literal["none"]
)
TIMER = (
    "Beamfind tries to turn off within this many seconds of {}, from 30. Or"
    ' "none" for no timer'
)
Channels = Annotated[
    list[str],
    Field(min_length=1, description="The outputs, in the order they go on"),
]


class Expect(ToolInput):
    """What an output is set to, as the supply holds it now."""

    volts: Number
    amps: Number


HIGH_VOLTAGE = "The line for an output above its high-voltage line, word for word"


class OutputOnArgs(ToolInput):
    """What the person approves, in the order the prompt shows it."""

    channels: Channels
    expect: dict[str, Expect] = Field(
        description="What each output is set to, as the supply holds it now"
    )
    timer_s: TimerSeconds = Field(description=TIMER.format("switching on"))
    high_voltage: str | None = Field(
        None, description=HIGH_VOLTAGE, exclude_if=lambda text: text is None
    )
    notes: list[str] = Field(description="Copy exactly from the preview")


class OutputOnResult(ToolResult):
    """What a turn-on or a live change did. The notes say what didn't go as asked, and
    first which outputs came on if not all of them did."""

    op_id: str
    outputs: dict[str, OutputState] = Field(description="Every output, as read after")
    set_to: dict[str, tuple[float | None, float | None]] = Field(
        description="The volts and amps that each is set to"
    )
    measured: dict[str, Measured]
    timer_s: float | Literal["none"]
    deadline: str | None = Field(description="When Beamfind tries to turn them off")

    def to_show(self) -> list[Shown]:
        return [one for name, to in self.set_to.items() for one in shown_set(name, *to)]


class SetLiveArgs(ToolInput):
    """What changes comes last, where a long prompt opens."""

    channel: str = Field(description="The output to change, such as CH1. It must be on")
    expect_before: Expect
    timer_s: TimerSeconds | None = Field(
        None,
        description=TIMER.format("the change")
        + ". Leave out to keep the timer that it has",
    )
    high_voltage: str | None = Field(
        None,
        description="Only if the new volts are above the output's high_voltage_v in the"
        " bench file, or 30 if it gives none: this with your numbers, word for word, as"
        " CH1: 36 V, above your 30 V high-voltage line",
    )
    volts: Number | None = None
    amps: Number | None = None


class PreviewOnArgs(ToolInput):
    channels: Channels
    timer_s: TimerSeconds | None = Field(
        None,
        description="Only if the user asks for a time. Left out, it's the bench file's"
        " timer_default_s, or none",
    )


class PreviewOnResult(ToolResult):
    arguments: OutputOnArgs | None = Field(
        description="The exact output_on arguments, or null while blocked"
    )
    blocked: str | None = Field(description="The first reason why output_on won't run")


class LowerArgs(ToolInput):
    limits: LimitTables = Field(
        min_length=1, description="For each output, only the fields to lower"
    )


class RaiseArgs(ToolInput):
    before: LimitTables = Field(min_length=1)
    after: LimitTables = Field(min_length=1)
    change: str = Field(description="Copy the change line exactly from status.")


class SupplyLimitsResult(ToolResult):
    op_id: str
    change: str
    before: LimitTables
    after: LimitTables
