"""A load's tool arguments, and its readings."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field, GetPydanticSchema, StrictFloat, StrictInt

from beamfind.config import ChannelLimit
from beamfind.instruments.base import OutputState, ToolInput, ToolResult
from beamfind.load.limits import LoadModelRow
from beamfind.service_timer import MAX_TIMER_S

type Mode = Literal["cc", "cv", "cr", "cp"]
MODES: tuple[Mode, ...] = ("cc", "cv", "cr", "cp")
QUANTITIES = ("volts", "amps", "watts")
TRIPS = ("ovp", "ocp", "opp")
LimitTables = dict[str, dict[str, StrictInt | StrictFloat | Literal["none"]]]
Setpoint = StrictFloat | StrictInt | str
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
# The shortest timer leaves room for the paced writes between the commit, where it
# starts, and the turn-on. "none" is for prompted calls only: a grant refuses it.
MIN_TIMER_S = 10.0
TimerSeconds = (
    Annotated[
        float,
        Field(strict=True, ge=MIN_TIMER_S, le=MAX_TIMER_S, allow_inf_nan=False),
    ]
    | Literal["none"]
)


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
    timer: dict | None = Field(
        None,
        description="The pending turn-off: its deadline, and whether it is overdue",
    )
    cover: dict | None = Field(
        None,
        description="What this session may change the setpoint within without asking",
    )


class ConfigureArgs(ToolInput):
    """Change the mode, the active setpoint or both."""

    mode: Mode | None = None
    setpoint: Setpoint | None = Field(
        default=None,
        description="Plain decimal in amps (cc), volts (cv), ohms (cr) or watts (cp).",
    )


class ConfigureResult(ToolResult):
    """The mode as read and, if requested, the setpoint as read."""

    mode: Mode
    setpoint: float | None
    input: OutputState = Field(description="The input as this call read it")


class InputOnArgs(ToolInput):
    """What the user approves, in the order the prompt shows it."""

    mode: Mode = Field(
        description="Constant current (cc), voltage (cv), resistance (cr) or power (cp)"
    )
    setpoint: Number = Field(
        description="In amps (cc), volts (cv), ohms (cr) or watts (cp)"
    )
    max_volts: Number = Field(description="The most volts the source may show")
    max_amps: Number = Field(description="The most amps the load may draw")
    timer_s: TimerSeconds = Field(
        description="Seconds until Beamfind turns the input off, from 10, or"
        ' "none" for no automatic turn-off'
    )
    notes: list[str] = Field(description="Copy exactly from the preview")


def _grant_schema(schema, handler):
    result = handler(schema)
    handler.resolve_ref_schema(result)["description"] = (
        "The most volts and amps, both given as numbers."
    )
    return result


GrantLimit = Annotated[
    ChannelLimit, GetPydanticSchema(get_pydantic_json_schema=_grant_schema)
]


class PreviewInputOnArgs(ToolInput):
    """Anything left out is proposed."""

    mode: Mode | None = Field(None, description="Leave out for the active mode")
    setpoint: Setpoint | None = Field(
        None, description="Leave out for the mode's stored setpoint"
    )
    max_volts: Number | None = None
    max_amps: Number | None = None
    timer_s: TimerSeconds | None = None
    grant: dict[str, GrantLimit] | None = Field(
        None, description="A proposed grant's volts and amps for INPUT, for its notes"
    )


class PreviewInputOnResult(ToolResult):
    arguments: InputOnArgs | None = Field(
        description="The exact input_on arguments, or null while blocked"
    )
    blocked: list[str]
    readings: dict[str, float | None] = dict.fromkeys(QUANTITIES)
    grant_notes: list[str] | None = None


class InputOnResult(ToolResult):
    """The readings are from right after the turn-on, while the current settles."""

    op_id: str
    outputs: dict[str, OutputState]
    mode: Mode
    setpoint: float
    levels: dict[str, float] = Field(description="The load's trip levels, read back")
    readings: dict[str, float | None] = dict.fromkeys(QUANTITIES)
    timer_s: float | Literal["none"]
    deadline: str | None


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

    def values(self) -> dict[str, float | None]:
        return {quantity: getattr(self, quantity) for quantity in QUANTITIES}

    def __str__(self) -> str:
        def show(value: float | None, symbol: str) -> str:
            return f"{value:g} {symbol}" if value is not None else f"unknown {symbol}"

        return f"{show(self.volts, 'V')}, {show(self.amps, 'A')} and {show(self.watts, 'W')}"
