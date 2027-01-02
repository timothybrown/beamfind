"""A load's tool arguments, and its readings."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field, GetPydanticSchema, StrictFloat, StrictInt

from beamfind.config import ChannelLimit
from beamfind.instruments.base import OutputState, Shown, ToolInput, ToolResult
from beamfind.load.limits import LoadModelRow
from beamfind.service_timer import MAX_TIMER_S

type Mode = Literal["cc", "cv", "cr", "cp"]
MODES: tuple[Mode, ...] = ("cc", "cv", "cr", "cp")
QUANTITIES = ("volts", "amps", "watts")
TRIPS = ("ovp", "ocp", "opp")
SETPOINT_UNITS = {"cc": "A", "cv": "V", "cr": "ohm", "cp": "W"}
LimitTables = dict[str, dict[str, StrictInt | StrictFloat | Literal["none"]]]
Setpoint = StrictFloat | StrictInt | str
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
# The prompt shows it only if it was asked for.
Asked = Annotated[Number | None, Field(exclude_if=lambda number: number is None)]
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


def shown_setting(mode: Mode, value: float | None) -> Shown:
    return Shown("set", value, SETPOINT_UNITS[mode], text=mode, output="INPUT")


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
        description="This session's approval to change the setting without asking:"
        " its mode, how far, and the load's own limits as they were then",
    )

    def to_show(self) -> list[Shown]:
        found = [
            Shown(what, self.readings.get(what), unit, output="INPUT")
            for what, unit in (("volts", "V"), ("amps", "A"), ("watts", "W"))
        ]
        if self.mode:
            found.append(shown_setting(self.mode, self.setpoints.get(self.mode)))
        return [one for one in found if one.value is not None or one.text]


class ConfigureArgs(ToolInput):
    """Change the mode, the active setpoint or both."""

    mode: Mode | None = None
    setpoint: Setpoint | None = Field(
        default=None,
        description="The setting, a plain decimal in amps (cc), volts (cv), ohms (cr) or"
        " watts (cp).",
    )


class ConfigureResult(ToolResult):
    """The mode as read and, if requested, the setpoint as read."""

    mode: Mode
    setpoint: float | None
    input: OutputState = Field(
        description="The input as read after a live change, or before one made with it"
        " off. The load can still take about half a second to shut off, so check its"
        " status a second later."
    )

    def to_show(self) -> list[Shown]:
        known = self.setpoint is not None
        return [shown_setting(self.mode, self.setpoint)] if known else []


# The same help for the preview's arguments and the call's: it may be all that shows
# beside a number.
MAX_VOLTS = "Only if the user asks for one: the load shuts off at this voltage"
MAX_AMPS = "Only if the user asks for one: the load shuts off at this current, in amps"
MAX_WATTS = "Only if the user asks for one: the load shuts off above this power"
CHANGE_TO = (
    "Only if the user asks for a range: how far this session may change the setting without"
    " asking again. In cc and cp that's higher than setpoint, in cv and cr lower"
)
TIMER = (
    'Seconds before Beamfind tries to stop the load, from 10, or "none" for no timer'
)


class InputOnArgs(ToolInput):
    """What the user approves, in the order the prompt shows it."""

    mode: Mode = Field(
        description="Constant current (cc), voltage (cv), resistance (cr) or power (cp)"
    )
    setpoint: Number = Field(
        description="The setting in amps (cc), volts (cv), ohms (cr) or watts (cp)"
    )
    change_to: Asked = Field(None, description=CHANGE_TO)
    max_volts: Asked = Field(None, description=MAX_VOLTS)
    max_amps: Asked = Field(None, description=MAX_AMPS)
    max_watts: Asked = Field(None, description=MAX_WATTS)
    timer_s: TimerSeconds = Field(description=TIMER)
    notes: list[str] = Field(description="Copy exactly from the preview")


def _grant_schema(schema, handler):
    result = handler(schema)
    handler.resolve_ref_schema(result)["description"] = (
        "Maximum shutoff settings in volts and amps"
    )
    return result


GrantLimit = Annotated[
    ChannelLimit, GetPydanticSchema(get_pydantic_json_schema=_grant_schema)
]


class PreviewInputOnArgs(ToolInput):
    """Nothing that was left out is set, but for the bench file's own limits and timer."""

    mode: Mode | None = Field(None, description="Leave out for the active mode")
    setpoint: Setpoint | None = Field(
        None, description="Leave out for the mode's stored setting"
    )
    change_to: Number | None = Field(None, description=CHANGE_TO)
    max_volts: Number | None = Field(None, description=MAX_VOLTS)
    max_amps: Number | None = Field(None, description=MAX_AMPS)
    max_watts: Number | None = Field(None, description=MAX_WATTS)
    timer_s: TimerSeconds | None = Field(
        None,
        description=TIMER + ". Leave out for the bench file's timer_default_s, or none",
    )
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
    levels: dict[str, float | None] = Field(
        description="The load's own shutoff settings during this run"
    )
    readings: dict[str, float | None] = dict.fromkeys(QUANTITIES)
    timer_s: float | Literal["none"]
    deadline: str | None

    def to_show(self) -> list[Shown]:
        return [shown_setting(self.mode, self.setpoint)]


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
    """No arguments: a load has one input."""


@dataclass(frozen=True)
class Measurements:
    volts: float | None
    amps: float | None
    watts: float | None
    trip_flags: dict[str, bool | None] = field(
        default_factory=lambda: dict.fromkeys(TRIPS)
    )
    # The quantities that the load says it's holding at its own setting. It hasn't
    # tripped, so their trip flags read False.
    holding: tuple[str, ...] = ()

    def values(self) -> dict[str, float | None]:
        return {quantity: getattr(self, quantity) for quantity in QUANTITIES}

    def __str__(self) -> str:
        def show(value: float | None, symbol: str) -> str:
            return f"{value:g} {symbol}" if value is not None else f"unknown {symbol}"

        return f"{show(self.volts, 'V')}, {show(self.amps, 'A')} and {show(self.watts, 'W')}"
