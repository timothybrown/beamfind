"""What the drivers of the 34461A, the 34401A, Siglent's SDM and the Keithley 2000 share: the
guard, the readings, the settings and what frames each call.

**Beamfind sends no setting and starts no measurement while it can't read the meter's
function.** So ``_guard`` asks ``FUNC?`` right before each setting (``before_write``, which
direct commands pass too) and each single measurement (``_measure``). No command says "only
if", so somebody can still choose another function between the answer and the command. The
settings are read again after each measurement, and one during which they changed isn't
given.

Current is a function like the others (``amps``). A setting that can open the circuit in the
amps jack says so (``_send``).

Each family has its own catalog, with the same IDs, and its own tools. The attributes and
abstract methods of ``ScpiMultimeter`` say what differs. It knows only fresh readings.
``TruevoltLike`` adds what the 34461A shares with meters that took over its commands. The
pages here are the Truevolt guide's (see ``keysight34461a.py``).
"""

import math
import re
import time
from abc import abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Self

from pydantic import Field, PrivateAttr, field_serializer, model_validator

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import ToolError, ToolInput, status_identity
from beamfind.meter.driver import (
    AT_THE_REAR,
    MAY_HAVE_OPENED,
    WHICH_TERMINALS,
    Multimeter,
)
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    NEW_READINGS,
    FunctionWord,
    MeterResult,
    ReadArgs,
    Reading,
    ReadResult,
    SetAndReadResult,
    UnitWord,
    Validity,
    _last_reading,
    _Record,
    new_readings,
    none_read,
)
from beamfind.words import listed
from beamfind.workers import TAKEN_BACK, SequenceContext


@dataclass(frozen=True)
class Function:
    """What Beamfind knows of a measuring function. ``ranges`` and ``null`` begin the
    catalog IDs of its range and null, where it has them, and ``speed`` says whether its
    integration time can be set. ``takes`` are the ranges that can be chosen beside
    "auto"."""

    words: str
    unit: str | None
    ranges: str | None = None
    null: str | None = None
    speed: bool = False
    takes: tuple[float, ...] = ()


VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)  # pp. 338 and 374
OHMS = tuple(10.0**n for n in range(2, 9))  # p. 349
# By their names in FUNC? (p. 309).
FUNCTIONS = {
    "VOLT": Function("DC volts", "V", "voltage.dc", "voltage.dc", True, VOLTS),
    "VOLT:AC": Function("AC volts", "V", "voltage.ac", "voltage.ac", False, VOLTS),
    "VOLT:RAT": Function("DC ratio", "V/V", "voltage.dc", None, True, VOLTS),
    "RES": Function("2-wire ohms", "ohm", "resistance", "resistance", True, OHMS),
    "FRES": Function("4-wire ohms", "ohm", "fresistance", "fresistance", True, OHMS),
    "FREQ": Function("frequency", "Hz", "frequency", "frequency"),
    "PER": Function("period", "s", "period", "period"),
    "TEMP": Function("temperature", None, None, "temperature"),
    "CONT": Function("continuity", "ohm"),
    "DIOD": Function("diode test", "V"),
}


def amps(dc: tuple[float, ...], ac: tuple[float, ...]) -> dict[str, Function]:
    """The two functions for current, with a family's ranges."""
    return {
        "CURR": Function("DC current", "A", "current.dc", "current.dc", True, dc),
        "CURR:AC": Function("AC current", "A", "current.ac", "current.ac", False, ac),
    }


CURRENT = ("CURR", "CURR:AC")
# What measure can choose. Nothing else is ever sent with FUNC.
SELECTS = {
    "dc_volts": "VOLT",
    "ac_volts": "VOLT:AC",
    "dc_current": "CURR",
    "ac_current": "CURR:AC",
    "ohms_2w": "RES",
    "ohms_4w": "FRES",
    "frequency": "FREQ",
    "continuity": "CONT",
    "diode": "DIOD",
}
# What each is called in results, those too that only the panel chooses.
WORDS: dict[str | None, FunctionWord] = {
    name: word for word, name in SELECTS.items()
} | {
    "VOLT:RAT": "dc_ratio",
    "PER": "period",
    "TEMP": "temperature",
    "CAP": "capacitance",
}
# The resolution at each speed in power line cycles, as a part of the range (p. 453).
_RESOLUTION = {0.02: 1e-4, 0.2: 1e-5, 1.0: 3e-6, 10.0: 1e-6, 100.0: 3e-7}
_JUDGED = ("VOLT", "CURR", "RES", "FRES")
_TOO_FAR, _NO_DATA = 9.9e37, 9.91e37  # pp. 374 and 252
_LONGEST_DELAY_S = 1.0  # beside a measurement's own time, within READ?'s 20 s
_VALUE = re.compile(r"([+-]?\d+(?:\.\d*)?(?:E[+-]?\d+)?)(?: +(\S.*))?", re.IGNORECASE)

# What the last reading's unit may be, in capitals and without blanks, by the function, the
# unit of temperature or the scaling. The guides give only VDC (p. 252), and the rest are
# guesses at how it's spelled.
# untested: k34461a-last-unit
# untested: sdm-last-unit
_GIVEN = {
    "VOLT": ("VDC", "V"),
    "VOLT:AC": ("VAC", "V"),
    "CURR": ("ADC", "A"),
    "CURR:AC": ("AAC", "A"),
    "VOLT:RAT": ("", "V/V"),
    **dict.fromkeys(("RES", "FRES", "CONT"), ("OHM", "OHMS")),
    "DIOD": ("VDC", "V"),
    "FREQ": ("HZ",),
    "PER": ("S", "SEC"),
    "CAP": ("F", "FAR", "FARAD"),
    "°C": ("C", "CEL", "DEGC"),
    "°F": ("F", "FAR", "DEGF"),
    "K": ("K", "KEL"),
    "dB": ("DB",),
    "dBm": ("DBM",),
}
# And what those say while the function isn't known. F and FAR can be two things.
_SAYS: dict[str, UnitWord] = {
    **dict.fromkeys(("VDC", "VAC", "V"), "V"),
    **dict.fromkeys(("ADC", "AAC", "A"), "A"),
    "V/V": "V/V",
    "OHM": "ohm",
    "OHMS": "ohm",
    "HZ": "Hz",
    "S": "s",
    "SEC": "s",
    "FARAD": "F",
    "C": "°C",
    "CEL": "°C",
    "DEGC": "°C",
    "DEGF": "°F",
    "K": "K",
    "KEL": "K",
    "DB": "dB",
    "DBM": "dBm",
}


class Settings(_Record):
    """The meter's settings as last read. None is unknown."""

    function: str | None  # as FUNC? names it, and in a result by its word
    terminals: Literal["front", "rear"] | None
    amps_terminals: Literal["3A", "10A", "100mA", "400mA"] | None = None  # in current
    # In the function's unit, or in volts for frequency and period.
    range: float | None = None
    autorange: bool | None = None
    unit: str | None = Field(default=None, description="The unit of a reading")
    nplc: float | None = Field(default=None, description="Power line cycles")
    null: bool | None = None
    null_value: float | None = None
    null_waits: bool | None = None  # for a first reading, which becomes the null value
    scaling: Literal["off", "dB", "dBm", "percent", "Mx-B"] | None
    scaling_waits: bool | None = None  # the same for the reference of dB
    trigger_source: str | None
    trigger_count: float | None = Field(description="9.9e37 is without end")
    samples: float | None
    auto_delay: bool | None
    delay_s: float | None
    # What the meter may change by itself while its range is automatic.
    _follow: ClassVar[tuple[str, ...]] = ("range",)

    @field_serializer("function")
    def _word(self, name: str | None) -> FunctionWord | None:
        return WORDS.get(name)

    def gives(self) -> tuple[str, ...]:
        """What the meter may call the unit of a reading now. Nothing fits if the scaling
        couldn't be read."""
        if self.scaling is None:
            return ()
        scaled = self.scaling if self.scaling != "off" else None
        kind = self.unit if self.function == "TEMP" else self.function
        return _GIVEN.get(scaled or kind or "", ())


class StatusResult(MeterResult):
    model: str | None
    firmware: str | None
    serial: str | None
    notice: str | None
    remote: Literal["held", "taken_back", "unknown"]
    settings: Settings
    current_jack: str | None = Field(description="As the bench file says")
    last_reading: Reading | None
    _rear: bool = PrivateAttr(default=True)  # as the driver's

    def summary(self) -> str:
        now = self.settings
        kind = (FUNCTIONS | amps((), ())).get(now.function or "")
        parts = [f"Meter {self.model or 'model unknown'} (remote {self.remote})."]
        words = kind.words if kind else WORDS.get(now.function, "unknown")
        parts.append(f"Function: {words}.")
        if now.amps_terminals:
            parts.append(f"Terminals: {now.amps_terminals}.")
        if self._rear:
            parts.append(f"Front/Rear switch: {now.terminals or 'unknown'}.")
        if kind and kind.ranges:
            auto = {True: ", automatic", False: ", fixed"}.get(now.autorange, "")
            parts.append(f"Range: {now.range or 'unknown'}{auto}.")
        if self.last_reading:
            parts.append(_last_reading(self.last_reading).strip())
        if self.notice and self.notice not in self.notes:
            parts.append(self.notice)
        return self._summary(" ".join(parts))


class MeasureArgs(ToolInput):
    function: Literal[*SELECTS] | None = None
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", which is all that frequency takes, or 0.1, 1, 10, 100 or 1000 V, or'
            " 100 to 1e8 ohms in decades. For current 1e-4, 0.001, 0.01, 0.1, 1 or 3 A on"
            ' the 3 A jack, or 10 for the 10 A jack. "auto" takes the jack in the bench file'
        ),
    )
    nplc: float | None = Field(
        default=None,
        description="Power line cycles for DC volts, DC current and ohms: 0.02, 0.2, 1,"
        " 10 or 100",
    )
    trigger: Literal["immediate"] | None = Field(
        default=None, description="One reading at once, with the meter's own delay"
    )
    count: int = Field(default=1, strict=True, ge=0, description=NEW_READINGS)

    @model_validator(mode="after")
    def _something(self) -> Self:
        if not self.count and self.model_dump(exclude_none=True) == {"count": 0}:
            raise ValueError("say what to change: with count 0 nothing is read")
        return self


class MeasureResult(SetAndReadResult):
    before: Settings
    after: Settings


def _number(reply: str) -> float | None:
    match = _VALUE.fullmatch(reply.strip())
    return float(match[1]) if match and match[2] is None else None


def _switch(reply: str) -> bool | None:
    return {"0": False, "OFF": False, "1": True, "ON": True}.get(reply.strip())


def _differences(old: Settings, new: Settings) -> list[str]:
    """What changed, by what was read both times. A range or a trigger delay that the meter
    chooses, and what follows from another function, isn't a change of its own."""

    def differs(name: str) -> bool:
        a, b = getattr(old, name), getattr(new, name)
        return None not in (a, b) and a != b

    if differs("function"):
        return [f"function {WORDS[old.function]} -> {WORDS[new.function]}"]
    names = [name for name in type(new).model_fields if differs(name)]
    if old.autorange or new.autorange:
        names = [name for name in names if name not in new._follow]
    if old.auto_delay and new.auto_delay:  # it follows the range
        names = [name for name in names if name != "delay_s"]
    return [f"{name} {getattr(old, name)} -> {getattr(new, name)}" for name in names]


_UNREAD = "Beamfind couldn't read whether null or scaling changes readings."


class ScpiMultimeter(Multimeter):
    """See the module docstring."""

    # What differs from one family to the next.
    functions: Mapping[str, Function] = FUNCTIONS
    # Each speed it takes, in power line cycles, and its steps there as a part of the range.
    # None is for one whose steps aren't known.
    resolution: Mapping[float, float | None] = _RESOLUTION
    # Ranges whose last digit is another range's.
    digits_of: ClassVar[Mapping[float, float]] = {}
    # p. 333. It would round another one. Empty for one that takes any.
    gates: Sequence[float] = (0.01, 0.1, 1)
    rear: ClassVar[bool] = True  # whether it has a Front/Rear switch
    # What it answers for each position.
    sides: ClassVar[Mapping[str, str]] = {"FRON": "front", "REAR": "rear"}
    error_list: ClassVar[bool] = True  # whether it has one that can be read
    continuity_open: ClassVar[str] = "1 kohm"  # the fixed range of continuity (p. 242)
    # A name of ``functions`` as it's sent, if it's another. It may read back either way.
    spelled: ClassVar[Mapping[str, str]] = {}
    gives_back: bool = True  # whether a command gives the panel back
    not_given_back: str  # the note when Beamfind doesn't
    last_reading_step: ClassVar[str]  # where the last reading is, after the unit's name
    zero_step: ClassVar[str] = (  # what to do about a null that may wait
        "have the user take that reading at the panel, or switch it off with command_set"
        " (command_search finds it)"
    )
    diode_open: ClassVar[str]  # the voltage that the diode test shows as an overload
    pulse: ClassVar[str]  # what the VM Comp connector gives
    pulse_from: ClassVar[str] = "VM Comp connector"
    jack_conducts: ClassVar[str]  # what a lead in the amps jack may do

    # What ``trigger`` "immediate" sets, in order.
    immediate: ClassVar[Sequence[tuple[str, str | float]]] = (
        ("trigger.source", "IMM"),
        ("trigger.count", 1),
        ("sample.count", 1),
        ("trigger.delay.auto", "ON"),
    )
    # A family with more settings has its own.
    settings_type: ClassVar[type[Settings]] = Settings
    status_type: ClassVar[type[StatusResult]] = StatusResult
    measured_type: ClassVar[type[MeasureResult]] = MeasureResult

    @abstractmethod
    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        """``scaling``, and ``scaling_waits`` if it's on."""

    @abstractmethod
    def _null(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        """``null`` in this function, and its value and ``null_waits`` if it's on."""

    @abstractmethod
    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        """In current: ``amps_terminals``, and the range if it isn't the one just read."""

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._seen: Settings | None = None  # the settings as last read
        self._framed: SequenceContext | None = None  # the call that begin_write let in
        self._kept_remote = False  # not given back, and only a call asks again
        self._answer = ""  # FUNC?'s last reply
        self._expected: str | None = (
            None  # the function that measure's settings are for
        )
        self._going = False  # whether a setting passed the guard

    # The guard, and the note on current

    def _own_name(self, name: str) -> str:
        """The name that ``functions`` has for one that the meter may give or take."""
        return next((own for own, sent in self.spelled.items() if sent == name), name)

    def _function(self, ctx: SequenceContext) -> str | None:
        """The function as the meter names it now, or None if that makes no sense."""
        self._answer = ctx.query("function").strip()
        given = self._answer.removeprefix('"').removesuffix('"')
        name = self._own_name(given)
        known = name in self.functions
        return name if known and self._answer == f'"{given}"' else None

    def _guard(self, ctx: SequenceContext, *, begun: bool) -> str:
        """The function, asked now, if Beamfind knows it. Nothing that changes the meter
        or starts a measurement goes out without this right before it. ``begun`` says
        whether the call has done something already."""
        function = self._function(ctx)
        if function in self.functions:
            return function
        sent = (
            "It sent no further setting and no further measurement."
            if begun
            else "It sent no change of function and no new measurement."
        )
        raise ToolError(
            "Beamfind couldn't read which function the meter is in (FUNC? gave"
            f" {self._answer!r}). {sent}",
            unit=self.unit.name,
            next_step=(
                f"{'call bench_release, then ' if ctx.remote_hold() == 'held' else ''}"
                "have the user choose another function at the meter, and call this again"
            ),
        )

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        function = self._guard(ctx, begun=ctx.wrote)
        if self._expected not in (None, function):
            raise ToolError(
                f"Somebody chose {self.functions[function].words} at the meter during the"
                " call, so no further setting was sent.",
                unit=self.unit.name,
                next_step="have the user leave the panel alone, then call this again",
            )
        self._seen, self._going = None, True  # until it's read again

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        timed = form.wire in ("FREQuency:APERture", "PERiod:APERture")
        if timed and self.gates and args.get("value") not in self.gates:
            gates = listed((f"{gate:g}" for gate in self.gates), "or")
            raise ToolError(f"The gate time can be {gates} second", unit=self.unit.name)
        if form.wire == "FUNCtion" and args.get("value") not in {
            self.spelled.get(name, name) for name in SELECTS.values()
        }:
            raise ToolError(
                f"Beamfind never selects {args.get('value')!r} on this meter",
                unit=self.unit.name,
            )

    def _send(
        self, ctx: SequenceContext, before: Settings, entry: str, value: str | float
    ) -> None:
        """One setting of ``_steps``. If it changes current, the call says that this may have
        opened the circuit, also if it fails after that, and not if nothing went out."""
        self._going, moves = False, self._moves(before, entry, value)
        try:
            ctx.send(entry, {"value": value})
        finally:
            if moves and self._going:
                ctx.note(MAY_HAVE_OPENED, once=True)

    def _moves(self, before: Settings, entry: str, value: str | float) -> bool:
        """Whether this is a change into, within or out of current."""
        now, what = self._expected, entry.rpartition("current.")[2][3:]
        if entry == "function":
            chosen = self._own_name(str(value))
            return chosen != now and (now in CURRENT or chosen in CURRENT)
        if not entry.startswith("current.") or what == "nplc":
            return False
        if now != before.function:
            return True
        if what == "range.auto":
            return before.autorange is not True
        if what == "terminals":
            return before.amps_terminals != f"{value:g}A"
        return before.autorange is not False or before.range != value

    # Reading the settings

    def _settings(self, ctx: SequenceContext) -> Settings:
        def number(entry: str) -> float | None:
            return _number(ctx.query(entry))

        function = self._function(ctx)
        side = ctx.query("terminals").strip() if self.rear else ""
        now: dict[str, Any] = {
            "function": function,
            "terminals": self.sides.get(side),
            "trigger_source": ctx.query("trigger.source").strip() or None,
            "trigger_count": number("trigger.count"),
            "samples": number("sample.count"),
            "auto_delay": _switch(ctx.query("trigger.delay.auto")),
            "delay_s": number("trigger.delay"),
        }
        now |= self._scaling(ctx)
        kind = self.functions.get(function or "")
        if kind is None:
            return self.settings_type(**now)
        if kind.ranges is not None:
            now["range"] = number(f"{kind.ranges}.range")
            now["autorange"] = _switch(ctx.query(f"{kind.ranges}.range.auto"))
        if function in CURRENT:
            now |= self._amps(ctx, kind)
        if kind.speed:
            now["nplc"] = number(f"{kind.ranges}.nplc")
        now |= self._null(ctx, kind)
        now["unit"] = kind.unit
        if function == "TEMP":
            unit = ctx.query("temperature.unit").strip()
            now["unit"] = {"C": "°C", "F": "°F", "K": "K"}.get(unit)
        if now["scaling"] != "off":
            now["unit"] = now["scaling"]
        return self.settings_type(**now)

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._seen = self._settings(ctx)
        return self._seen.model_dump(mode="json")

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """With the setting that the command changes, which may not be one of ours."""
        state = self.snapshot(ctx)
        if parsed.entry.query is not None:
            state[parsed.entry.header] = ctx.query(parsed.entry.id).strip()
        return state

    def forget(self) -> None:
        super().forget()
        self._seen = None

    # What frames each call

    def on_connect(self, ctx: SequenceContext) -> None:
        self._kept_remote = False
        if ctx.unit.remote != "held":
            self.forget()
            ctx.record_remote("unknown")  # ``*IDN?`` has just been asked

    def _taken_back(self, ctx: SequenceContext) -> ToolError:
        return ToolError(
            f"{ctx.takeover_why or TAKEN_BACK}, so no setting was sent",
            unit=self.unit.name,
            next_step=(
                "settings wait until the user approves bench_reclaim. Readings still"
                " work"
            ),
        )

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Empty the error list and read the settings. If a session held the meter and
        they aren't what Beamfind last read, somebody has taken the panel back."""
        self._framed = None
        if not turning_off and ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        self._framed, self._kept_remote = ctx, False
        if ctx.unit.remote != "held":
            ctx.record_remote("unknown")
        found = self.collect_errors(ctx)
        old, self._seen = self._seen, self._settings(ctx)
        if old is not None and (changed := _differences(old, self._seen)):
            detail = (
                f"{self.unit.name}'s settings changed at its panel, or from another"
                f" program, since Beamfind last read them: {'; '.join(changed)}."
            )
            ctx.note(detail)
            if ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back":
                ctx.report_takeover(detail, remote="unknown")
                if not turning_off:
                    raise self._taken_back(ctx)
        return found

    def end_write(self, ctx: SequenceContext) -> None:
        if self._framed is not ctx or not ctx.unit.identity:
            return
        for error in self.collect_errors(ctx):
            ctx.note(f"The meter reported {error}")
        self._framed = None
        if ctx.remote_hold() == "held":
            ctx.record_remote("held")
            if self._seen is not None and self._seen.function not in self.functions:
                ctx.note(self.not_given_back)  # nor when the session lets it go
        else:
            self._give_back(ctx)

    # untested: k34461a-panel-back
    def hand_back(self, ctx: SequenceContext) -> None:
        if not self._kept_remote:
            self._give_back(ctx)

    def _give_back(self, ctx: SequenceContext) -> None:
        """``SYST:LOC`` (p. 397), unless the function is unknown or the family can't."""
        ctx.record_remote("unknown")
        self._kept_remote = (
            not self.gives_back or self._function(ctx) not in self.functions
        )
        if self._kept_remote:
            ctx.note(self.not_given_back)
        else:
            with ctx.framing():
                ctx.send("local")
            ctx.record_remote("local")

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """Empty the error list, which holds 20 (p. 394). Not once the panel has been
        given back, when the worker asks too: that could take it again."""
        errors: list[str] = []
        while self.error_list and self._framed is ctx and len(errors) < 21:
            reply = ctx.query("system.error").strip()
            if re.match(r"[+-]?0+,", reply):
                break
            errors.append(reply)
        return errors

    @contextmanager
    def reading(self, ctx: SequenceContext) -> Iterator[list[str]]:
        with super().reading(ctx) as found:
            yield [f"An error from before this call: {error}" for error in found]

    # Measuring

    def _waits(self, now: Settings) -> list[str]:
        """Why a fresh reading might never come (pp. 302 and 425 to 431)."""

        def shown(value: float | None) -> str:
            if value == _TOO_FAR:
                return "without end"
            return "unknown" if value is None else f"{value:g}"

        waits = []
        if now.trigger_source != "IMM":
            waits.append(f"trigger source is {now.trigger_source or 'unknown'}")
        if now.trigger_count != 1:
            waits.append(f"trigger count is {shown(now.trigger_count)}")
        if now.samples != 1:
            waits.append(f"sample count is {shown(now.samples)}")
        slow = now.delay_s is None or now.delay_s > _LONGEST_DELAY_S
        if not now.auto_delay and slow:
            waits.append(f"trigger delay in seconds is {shown(now.delay_s)}")
        return waits

    def _check_ready(self, now: Settings) -> None:
        """Refuse a fresh reading that might never come, or that would change what the
        meter subtracts (pp. 222 and 373)."""
        unit = self.unit.name
        if now.function in CURRENT and (why := self._no_jack(now)):
            raise ToolError(
                f"Beamfind started no measurement: {why}.",
                unit=unit,
                next_step="have the user look at the Front/Rear switch and the leads",
            )
        self._check_trigger(now)
        for on, waiting, what in (
            (now.null is not False, now.null_waits, "null"),
            (now.scaling != "off", now.scaling_waits, "dB scaling"),
        ):
            if on and waiting is not False:
                raise ToolError(
                    f"Beamfind started no measurement: {what} may be waiting for its first"
                    " reading, which would become the new zero.",
                    unit=unit,
                    next_step=self.zero_step,
                )

    def _check_trigger(self, now: Settings) -> None:
        """Refuse a reading that might never come."""
        unit = self.unit.name
        if waits := self._waits(now):
            raise ToolError(
                "Beamfind started no measurement, since the meter isn't set for one"
                f" immediate reading: its {listed(waits)}.",
                unit=unit,
                next_step=(
                    f'{unit}_measure with trigger "immediate" sets that.'
                    f" {unit}_{self.last_reading_step}"
                ),
            )

    def _no_jack(self, now: Settings) -> str | None:
        """Why the meter can't measure current as it stands, if it can't."""
        return None

    def _measure(self, ctx: SequenceContext, now: Settings, index: int) -> str:
        """The one place that asks for a fresh reading."""
        if now.function in self.functions:  # or else the guard says why not
            self._check_ready(now)
        ctx.check_cancelled()
        if self._guard(ctx, begun=index > 1 or ctx.wrote) != now.function:
            raise ConfigurationChanged("The meter's function changed.")
        return self._fresh(ctx, now, index)

    def _fresh(self, ctx: SequenceContext, now: Settings, index: int) -> str:
        """A reading that began after this call did, or for a later sample after the one
        before it."""
        return ctx.query("read")

    def _unchanged(self, ctx: SequenceContext, before: Settings) -> Settings:
        """The settings after a measurement, if they are those from before it."""
        now = self._settings(ctx)
        changed = _differences(before, now)
        if now.function is None:
            changed = [f"function {WORDS.get(before.function)} -> unknown"]
        if changed:
            # They stay unseen, so the next change finds that somebody took the panel.
            raise ConfigurationChanged(
                "The meter's settings changed during a measurement, so Beamfind doesn't"
                f" give its reading: {'; '.join(changed)}."
            )
        self._seen = now
        if now.function in CURRENT and (why := self._no_jack(now)):
            raise ConfigurationChanged(f"Beamfind doesn't give the reading: {why}.")
        return now

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """A fresh one."""
        now = self._seen
        assert now is not None  # read as the call began, or after the last sample
        assert not latest
        try:
            reply = self._measure(ctx, now, index)
        except ToolError as refused:
            if index == 1:
                raise
            raise ConfigurationChanged(refused.what) from refused
        read_at = wall()
        match = _VALUE.fullmatch(reply.strip())
        if match is None or match[2]:
            ctx.poison(f"{reply!r} isn't one reading")
        now = self._unchanged(ctx, now)
        ranges = self.functions[now.function or ""].takes
        # In hertz, dB or dBm the range would be one of volts.
        reach = now.range if ranges and now.scaling in ("off", None) else None
        judged = now.function in _JUDGED and now.scaling == "off"
        part = self.resolution.get(now.nplc or 0) if judged else None
        full = self.digits_of.get(reach or 0, reach)
        reading = self._reading(
            now,
            match[1],
            unit=now.unit,
            range_code=ranges.index(reach) + 1 if reach in ranges else None,
            range=reach,
            read_at=read_at,
            acquisition="fresh",
            may_be_arbitrarily_old=False,
            sample_index=index,
            # Rounded, or three steps could be a hair more than three times this.
            resolution=float(f"{part * full:.6g}") if part and full else None,
        )
        return [reading]

    def _reading(self, now: Settings, number: str, **more: Any) -> Reading:
        value = float(number)
        validity: Validity = "ok"
        if math.isclose(value, _NO_DATA, rel_tol=1e-6):
            validity = "no_data"
        elif abs(value) >= _TOO_FAR:
            validity = "overload" if value > 0 else "underload"
        return Reading(
            display="primary",
            function=WORDS.get(now.function),
            value=value if validity == "ok" else None,
            validity=validity,
            modifiers=0 if now.scaling == "off" and now.null is False else None,
            **more,
        )

    # What a result says about its number

    def _state_notes(self, now: Settings) -> list[str]:
        """What makes the number something else than the input (pp. 102, 103 and 219)."""
        notes = []
        if now.null:
            value = (
                "an unknown value" if now.null_value is None else f"{now.null_value:g}"
            )
            notes.append(f"Null is on: the meter takes {value} off each reading.")
        if now.scaling not in ("off", None):
            notes.append(
                f"Scaling is on: readings are in {now.scaling}, not in volts, and 0 can"
                " also mean a result out of bounds."  # p. 220
            )
        if now.null is None or now.scaling is None:
            notes.append(_UNREAD)
        return notes

    def _note_jack(self, ctx: SequenceContext, now: Settings) -> None:
        """If current is measured on another jack than the bench file's lead is in, or on
        none that works."""
        if now.function in CURRENT and (why := self._no_jack(now)):
            ctx.note(f"The meter can't measure current as it stands: {why}.")
            return
        there, lead = now.amps_terminals, self.unit.current_jack
        if now.function not in CURRENT or None in (there, lead) or there == lead:
            return
        where = f"in the {lead} jack" if lead != "none" else "in no amps jack"
        ctx.note(
            f"The meter measures on its {there} jack, and by the bench file the lead is"
            f" {where}. Check the leads: a reading of 0 can mean that there's none.",
            once=True,
        )

    def _reading_notes(self, readings: list[Reading], now: Settings) -> list[str]:
        notes = []
        if any(r.validity in ("overload", "underload") for r in readings):
            if now.scaling != "off":  # p. 220
                why = "a scaled result out of bounds, which may not be an overload"
            elif now.function == "DIOD":
                why = f"open: more than about {self.diode_open}"
            elif now.function == "CONT":  # p. 242
                fixed = f"the fixed {self.continuity_open} range"
                why = f"more than {fixed} shows, as with an open circuit"
            else:
                why = "an input beyond the range"
            notes.append(f"The meter's 9.9E37 isn't a number. Here it means {why}.")
        if now.function in ("FREQ", "PER") and any(r.value == 0 for r in readings):
            notes.append("0 can mean that the meter found no signal.")  # p. 282
        if now.function == "TEMP":  # p. 168
            notes.append(
                "Beamfind can't tell whether the probe set in the meter is the one"
                " connected."
            )
        return notes

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        now = self._seen
        assert now is not None
        judged = now.function in _JUDGED and now.scaling == "off"
        if args.mode == "settled" and now.function in self.functions and not judged:
            raise ToolError(
                "Beamfind can't judge when this reading has settled: it knows the meter's"
                " resolution only for DC volts, DC current and ohms without scaling. It"
                " started no measurement.",
                unit=self.unit.name,
                next_step="take a burst and compare its readings",
            )
        result = take_readings(self, ctx, args, wall)
        state = self._state_notes(now)
        if not state and any(r.modifiers is None for r in result.readings):
            state = [_UNREAD]
        for note in (*state, *self._reading_notes(result.readings, now)):
            ctx.note(note)
        if self.rear and result.readings and now.terminals != "front":
            side = AT_THE_REAR if now.terminals else WHICH_TERMINALS
            if now.terminals and args.mode == "latest":
                side = (
                    "The meter's Front/Rear switch is at the rear now, but maybe wasn't"
                    " when this was measured."
                )
            ctx.note(side)
        self._note_jack(ctx, self._seen or now)  # an automatic range may have moved
        return result

    # What the tools do

    def _status(self, ctx: SequenceContext) -> StatusResult:
        now, unit = self._seen, ctx.unit
        assert now is not None
        for note in self._state_notes(now):
            ctx.note(note)
        self._note_jack(ctx, now)
        pulse = (
            f"The rear {self.pulse_from} gives a {self.pulse} pulse after each"
            " measurement, the panel's own ones too."
        )
        ctx.note(self.unit.noted(pulse, "vm_comp"))
        if self.last_sample and self.last_sample[0].modifiers != 0:
            ctx.note(
                "Null or scaling was on, or unknown, when the last reading was taken."
            )
        jack = self.unit.current_jack
        if jack not in (None, "none") and now.function not in CURRENT:
            shown = re.sub(r"(m?A)$", r" \1", jack)
            ctx.note(
                f"As noted on {self.unit.noted_on('current_jack')}, a lead is in the"
                f" {shown} jack. That jack {self.jack_conducts}. Check the wiring."
            )
        model, firmware = status_identity(unit.identity)
        hold = ctx.remote_hold()
        result = self.status_type(
            model=model,
            firmware=firmware,
            serial=unit.identity.serial if unit.identity else None,
            notice=self.untested(unit.identity) if unit.identity else None,
            remote="unknown" if hold == "free" else hold,
            settings=now,
            current_jack=jack,
            last_reading=self.last_sample[0] if self.last_sample else None,
        )
        result._rear = self.rear
        return result

    def _unsent(self, what: str) -> ToolError:
        return ToolError(f"{what} No setting was sent.", unit=self.unit.name)

    def _range_steps(
        self, kind: Function, wanted: str | float | None
    ) -> list[tuple[str, str | float]]:
        """The steps to this range. None leaves it as it is."""
        if wanted is None:
            return []
        if kind.ranges is None:
            raise self._unsent(f"Beamfind has no range to set for {kind.words}.")
        if wanted == "auto":
            return [(f"{kind.ranges}.range.auto", "ON")]
        if not kind.takes:
            raise self._unsent(f"The range for {kind.words} can only be auto.")
        if wanted not in kind.takes:
            known = listed((f"{r:g}" for r in kind.takes), "or")
            raise self._unsent(f"The range for {kind.words} can be auto, {known}.")
        return [(f"{kind.ranges}.range", wanted)]

    def _steps(self, args: MeasureArgs, function: str) -> list[tuple[str, str | float]]:
        """The settings asked for as catalog entries and values, in order."""
        steps: list[tuple[str, str | float]] = []
        if args.function is not None:
            function = SELECTS[args.function]
            steps.append(("function", self.spelled.get(function, function)))
        kind = self.functions[function]
        if args.range is not None or args.function is not None:
            steps += self._range_steps(kind, args.range)
        if args.nplc is not None:
            if not kind.speed:
                raise self._unsent(
                    f"nplc is for DC volts, DC current and ohms, not {kind.words}."
                )
            if args.nplc not in self.resolution:
                known = listed((f"{n:g}" for n in self.resolution), "or")
                raise self._unsent(f"nplc can be {known}.")
            steps.append((f"{kind.ranges}.nplc", args.nplc))
        if args.trigger is not None:
            steps += self.immediate
        return steps

    def _reads_as(self, reply: str, sent: str | float) -> bool:
        if sent in ("ON", "OFF"):
            return _switch(reply) is (sent == "ON")
        if isinstance(sent, str):
            return self._own_name(reply.strip().strip('"')) == self._own_name(sent)
        value = _number(reply)
        return value is not None and math.isclose(value, sent, rel_tol=1e-6)

    def _reads_otherwise(
        self, ctx: SequenceContext, entry: str, sent: str | float
    ) -> str | None:
        """What a setting reads, if it isn't what was sent. The automatic range may have had
        a fixed one's number already, so that one counts only with autorange off."""
        wanted = {entry: sent}
        if entry.endswith(".range"):
            wanted[f"{entry}.auto"] = "OFF"
        for asked, value in wanted.items():
            reply = ctx.query(asked).strip()
            if not self._reads_as(reply, value):
                shown = value if isinstance(value, str) else f"{value:g}"
                return f"{asked} reads {reply}, not {shown}"
        return None

    @contextmanager
    def _in(self, function: str | None) -> Iterator[None]:
        """While its settings go out, ``before_write`` holds each to this function."""
        self._expected = function
        try:
            yield
        finally:
            self._expected = None

    def _set_and_read(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        """The settings, each read back, and then new readings in them. A meter that waits for
        a trigger gets no setting, and one that didn't take them all gives no reading."""
        with ctx.report_writes_on_error(), self.changing(ctx) as found:
            before = self._seen
            assert before is not None
            if args.count and args.trigger is None:
                self._check_trigger(before)
            steps = self._steps(args, self._guard(ctx, begun=False))
            sent, stopped = [], None
            with self._in(before.function):
                for entry, value in steps:
                    ctx.check_cancelled()
                    self._send(ctx, before, entry, value)
                    if wrong := self._reads_otherwise(ctx, entry, value):
                        stopped = f"{wrong}."
                        break
                    if entry == "function":
                        self._expected = self._own_name(str(value))
                    shown = value if isinstance(value, str) else f"{value:g}"
                    sent.append(f"{entry} {shown}")
                function = self._expected
            after = self._seen = self._settings(ctx)
            errors = self.collect_errors(ctx)
            if errors:
                stopped = f"{stopped or ''} The meter reported {'; '.join(errors)}."
            if after.function != function:
                kind = self.functions.get(after.function or "")
                stopped = (
                    f"{stopped or ''} The meter's function is now"
                    f" {kind.words if kind else 'unknown'}, so somebody may have changed"
                    " it during the call."
                )
            stopped = stopped and stopped.strip()
            taken = none_read(stopped)
            if args.count and not stopped:
                # They're all asked for again, as somebody may have changed one since.
                for entry, value in steps:
                    if wrong := self._reads_otherwise(ctx, entry, value):
                        stopped = f"{wrong}, so it may have been changed."
                        taken = none_read(stopped)
                        break
            if args.count and not stopped:
                asked = new_readings(args.count, ctx.remaining_s())
                taken = dict(self._read(ctx, asked, wall))
            else:  # no reading comes that would say so
                self._note_jack(ctx, after)
        notes = [f"An error from before this call: {error}" for error in found]
        taken["notes"] = [*notes, *taken.get("notes", [])]
        return self.measured_type(
            **taken, before=before, after=after, sent=sent, stopped=stopped
        )


class TruevoltLike(ScpiMultimeter):
    """One that speaks as the 34461A does: a null of its own for each function, dB and dBm
    by ``CALCulate:SCALe``, and ``DATA:LAST?``, which gives the last reading's unit too."""

    display = "lcd screen"
    last_reading_step = 'read with mode "latest" gives the last reading'
    # By what the meter calls them, in capitals.
    scales: ClassVar[Mapping[str, str]] = {"DB": "dB", "DBM": "dBm"}

    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        scaled = _switch(ctx.query("scaling"))
        if not scaled:
            return {"scaling": "off" if scaled is False else None}
        kind = self.scales.get(ctx.query("scaling.function").strip().upper())
        waits = kind != "dBm" and _switch(ctx.query("scaling.auto"))
        return {"scaling": kind, "scaling_waits": waits}

    def _null(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        if kind.null is None:
            return {"null": False}
        now: dict[str, Any] = {"null": _switch(ctx.query(f"{kind.null}.null"))}
        if now["null"]:
            now["null_value"] = _number(ctx.query(f"{kind.null}.null.value"))
            now["null_waits"] = _switch(ctx.query(f"{kind.null}.null.auto"))
        return now

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """``latest`` is the meter's last measurement (p. 252). It counts only in a unit
        that fits the function and the scaling. Another one is from another function or
        no reading, and volts may be meant as dBm."""
        if not latest:
            return super().read_sample(ctx, latest, index, wall)
        now = self._seen
        assert now is not None
        reply = ctx.query("data.last")
        read_at = wall()
        match = _VALUE.fullmatch(reply.strip())
        if match is None:
            ctx.poison(f"{reply!r} isn't one reading")
        given = (match[2] or "").upper().replace(" ", "")
        empty = math.isclose(float(match[1]), _NO_DATA, rel_tol=1e-6)
        # Without a function there's no unit to expect, only one to know.
        plain = now.scaling not in ("percent", "Mx-B")  # else it isn't what it says
        fits = now.gives() if now.function else _SAYS if plain else ()
        if not empty and given not in fits:
            expected = (
                f"a reading in {now.unit}, as its function and scaling would give now"
                if now.unit
                else "one whose unit Beamfind can be sure of"
            )
            fresh = f'{self.unit.name}_read with mode "fresh" takes a new one'
            again = "call this again, or have the user look at the meter's display"
            raise ToolError(
                f"The meter gave {reply.strip()!r} as its last reading. That isn't"
                f" {expected}. So Beamfind doesn't use it.",
                unit=self.unit.name,
                next_step=fresh if now.function in self.functions else again,
            )
        reading = self._reading(
            now,
            match[1],
            unit=now.unit or _SAYS.get(given),
            range_code=None,
            read_at=read_at,
            acquisition="latest",
            may_be_arbitrarily_old=True,
            sample_index=index,
        )
        return [reading]
