"""Keysight's 34461A multimeter over USB, from its manual. Nobody on the project owns one.

The pages are those of the Truevolt Series Operating and Service Guide (34460-90901,
Edition 13).

**Beamfind has no command that puts this meter into a current function. It sends no
setting and starts no measurement when the meter's last answer is current.** The manual
doesn't say whether a circuit in an amps jack stays closed when the function, the range or
the control changes. So ``_guard`` asks
``FUNC?`` right before each setting (``before_write``, which direct commands pass too)
and each single measurement (``_measure``). An answer it doesn't know counts as current.
No command says "only if", so somebody can still choose current between the answer and the
command. The settings are read again after each measurement, and one during which they
changed isn't given.

Any query may put the meter in remote (p. 81 says so of its two larger sisters), so each
call gives the panel back at its end, except in current or while a session holds the
meter. No query tells whether it's in remote. The model's catalog has no command for a
current setting, nor one that starts a measurement but ``READ?``, which is the driver's
own.
"""

import math
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import Field, model_validator

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Identity,
    IdentitySequence,
    ToolError,
    ToolInput,
    status_identity,
    tool,
)
from beamfind.meter.driver import MeterDriver
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    MeterResult,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
    Validity,
    _last_reading,
    _Record,
)
from beamfind.sim.keysight34461a import Sim34461A
from beamfind.transports.open import Usbtmc
from beamfind.words import listed
from beamfind.workers import TAKEN_BACK, SequenceContext

KEYSIGHT, AGILENT = "Keysight Technologies", "Agilent Technologies"


@dataclass(frozen=True)
class _NamedRow(MeterModelRow):
    """A model that Beamfind only knows by name."""

    @property
    def supported(self) -> bool:
        return False


def _row(cls: type[MeterModelRow], maker: str, model: str, pid: str | None = None):
    return cls(
        idn_maker=maker,
        idn_model=model,
        pid=pid,
        name_seen=False,
        bench_checked=frozenset(),
        profile=f"k{model.lower()}",
        from_manual=True,
    )


# The names are at pp. 265 and 266: newer firmware can still give Agilent's. The guide
# has no USB ID. Several projects on GitHub use this one for a 34461A.
ROWS = (
    _row(MeterModelRow, KEYSIGHT, "34461A", "1301"),
    _row(MeterModelRow, AGILENT, "34461A", "1301"),
    *(_row(_NamedRow, KEYSIGHT, model) for model in ("34460A", "34465A", "34470A")),
    _row(_NamedRow, AGILENT, "34460A"),
)


@dataclass(frozen=True)
class _Function:
    """What Beamfind knows of a measuring function. ``ranges`` and ``null`` begin the
    catalog IDs of its range and null, where it has them, and ``speed`` says whether its
    integration time can be set."""

    words: str
    unit: str | None
    ranges: str | None = None
    null: str | None = None
    speed: bool = False


# By their names in FUNC? (p. 309).
_FUNCTIONS = {
    "VOLT": _Function("DC volts", "V DC", "voltage.dc", "voltage.dc", True),
    "VOLT:AC": _Function("AC volts", "V AC", "voltage.ac", "voltage.ac"),
    "VOLT:RAT": _Function("DC ratio", "V/V", "voltage.dc", None, True),
    "RES": _Function("2-wire ohms", "ohm", "resistance", "resistance", True),
    "FRES": _Function("4-wire ohms", "ohm", "fresistance", "fresistance", True),
    "FREQ": _Function("frequency", "Hz", "frequency", "frequency"),
    "PER": _Function("period", "s", "period", "period"),
    "TEMP": _Function("temperature", None, None, "temperature"),
    "CONT": _Function("continuity", "ohm"),
    "DIOD": _Function("diode test", "V DC"),
}
_CURRENT = {
    "CURR": _Function("DC current", "A DC", "current.dc", "current.dc"),
    "CURR:AC": _Function("AC current", "A AC", "current.ac", "current.ac"),
}
# What configure can choose. Nothing else is ever sent with FUNC.
_SELECTS = {
    "dc_volts": "VOLT",
    "ac_volts": "VOLT:AC",
    "ohms_2w": "RES",
    "ohms_4w": "FRES",
    "frequency": "FREQ",
    "continuity": "CONT",
    "diode": "DIOD",
}
_VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)  # pp. 338 and 374
_OHMS = tuple(10.0**n for n in range(2, 9))  # p. 349
_RANGES = tuple(sorted({*_VOLTS, *_OHMS}))
# The resolution at each speed in power line cycles, as a part of the range (p. 453).
_RESOLUTION = {0.02: 1e-4, 0.2: 1e-5, 1.0: 3e-6, 10.0: 1e-6, 100.0: 3e-7}
_JUDGED = ("VOLT", "RES", "FRES")
_TOO_FAR, _NO_DATA = 9.9e37, 9.91e37  # pp. 374 and 252
_LONGEST_DELAY_S = 1.0  # beside a measurement's own time, within READ?'s 20 s
_VALUE = re.compile(r"([+-]?\d+(?:\.\d*)?(?:E[+-]?\d+)?)(?: +(\S.*))?", re.IGNORECASE)

NOT_GIVEN_BACK = (
    "Beamfind doesn't give the meter's panel back now, since that might start it measuring"
    " by itself. Press Local at the meter when the circuit can take it."
)


class Settings(_Record):
    """The meter's settings as last read. None is unknown."""

    function: str | None = Field(description="As FUNC? names it, such as VOLT:AC")
    terminals: Literal["front", "rear"] | None
    amps_terminals: Literal["3A", "10A"] | None = None  # in current only
    # In the function's unit, or in volts for frequency and period.
    range: float | None = None
    autorange: bool | None = None
    unit: str | None = Field(default=None, description="The unit of a reading")
    nplc: float | None = Field(default=None, description="Power line cycles")
    null: bool | None = None
    null_value: float | None = None
    null_waits: bool | None = None  # for a first reading, which becomes the null value
    scaling: Literal["off", "dB", "dBm"] | None
    scaling_waits: bool | None = None  # the same for the reference of dB
    trigger_source: str | None
    trigger_count: float | None = Field(description="9.9e37 is without end")
    samples: float | None
    auto_delay: bool | None
    delay_s: float | None


class StatusResult(MeterResult):
    model: str | None
    firmware: str | None
    serial: str | None
    notice: str | None
    remote: Literal["held", "taken_back", "unknown"]
    settings: Settings
    current_jack: str | None = Field(description="As the bench file says")
    last_reading: Reading | None

    def summary(self) -> str:
        now = self.settings
        kind = (_FUNCTIONS | _CURRENT).get(now.function or "")
        parts = [f"Meter {self.model or 'model unknown'} (remote {self.remote})."]
        parts.append(f"Function: {kind.words if kind else 'unknown'}.")
        if now.amps_terminals:
            parts.append(f"Terminals: {now.amps_terminals}.")
        parts.append(f"Front/Rear switch: {now.terminals or 'unknown'}.")
        if kind and kind.ranges:
            auto = {True: ", automatic", False: ", fixed"}.get(now.autorange, "")
            parts.append(f"Range: {now.range or 'unknown'}{auto}.")
        if self.last_reading:
            parts.append(_last_reading(self.last_reading).strip())
        if self.notice and self.notice not in self.notes:
            parts.append(self.notice)
        return self._summary(" ".join(parts))


class ConfigureArgs(ToolInput):
    function: Literal[*_SELECTS] | None = None
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", or 0.1, 1, 10, 100 or 1000 V (for frequency too), or 100 to 1e8'
            " ohms in decades"
        ),
    )
    nplc: float | None = Field(
        default=None,
        description="Power line cycles for DC volts and ohms: 0.02, 0.2, 1, 10 or 100",
    )
    trigger: Literal["immediate"] | None = Field(
        default=None, description="One reading at once, with the meter's own delay"
    )

    @model_validator(mode="after")
    def _something(self) -> Self:
        if not self.model_dump(exclude_none=True):
            raise ValueError("say what to change: no setting was given")
        return self


class ConfigureResult(MeterResult):
    """The settings before and after. ``sent`` has the requested settings that read back
    as asked, and ``stopped`` says why the call stopped, if it did."""

    before: Settings
    after: Settings
    sent: list[str]
    stopped: str | None = None

    def summary(self) -> str:
        return self.settings_summary(self.sent, self.stopped, [])


def _number(reply: str) -> float | None:
    match = _VALUE.fullmatch(reply.strip())
    return float(match[1]) if match and match[2] is None else None


def _reads_as(reply: str, sent: str | float) -> bool:
    if isinstance(sent, str):
        return reply.strip().strip('"') == {"ON": "1"}.get(sent, sent)
    value = _number(reply)
    return value is not None and math.isclose(value, sent, rel_tol=1e-6)


def _differences(old: Settings, new: Settings) -> list[str]:
    """What changed, by what was read both times. A range that the meter chooses, and
    what follows from another function, isn't a change of its own."""

    def differs(name: str) -> bool:
        a, b = getattr(old, name), getattr(new, name)
        return None not in (a, b) and a != b

    if differs("function"):
        names = ["function"]
    else:
        names = [name for name in Settings.model_fields if differs(name)]
        if old.autorange or new.autorange:
            names = [name for name in names if name != "range"]
    return [f"{name} {getattr(old, name)} -> {getattr(new, name)}" for name in names]


_UNREAD = "Beamfind couldn't read whether null or scaling changes readings."


def _state_notes(now: Settings) -> list[str]:
    """What makes the number something else than the input (pp. 102, 103 and 219)."""
    notes = []
    if now.null:
        value = "an unknown value" if now.null_value is None else f"{now.null_value:g}"
        notes.append(f"Null is on: the meter takes {value} off each reading.")
    if now.scaling not in ("off", None):
        notes.append(
            f"Scaling is on: readings are in {now.scaling}, not in volts, and 0 can also"
            " mean a result out of bounds."  # p. 220
        )
    if now.null is None or now.scaling is None:
        notes.append(_UNREAD)
    return notes


def _reading_notes(readings: list[Reading], now: Settings) -> list[str]:
    notes = []
    if any(r.validity in ("overload", "underload") for r in readings):
        if now.scaling != "off":  # p. 220
            why = "a scaled result out of bounds, which may not be an overload"
        elif now.function == "DIOD":  # p. 244. p. 78 says 5 V.
            why = "open: more than about 5 V across the diode test"
        elif now.function == "CONT":  # p. 242
            why = "more than the fixed 1 kohm range shows, as with an open circuit"
        else:
            why = "an input beyond the range"
        notes.append(f"The meter's 9.9E37 isn't a number. Here it means {why}.")
    if now.function in ("FREQ", "PER") and any(r.value == 0 for r in readings):
        notes.append("0 can mean that the meter found no signal.")  # p. 282
    if now.function == "TEMP":  # p. 168
        notes.append(
            "Beamfind can't tell whether the probe set in the meter is the one connected."
        )
    return notes


class Keysight34461A(MeterDriver):
    model = "keysight34461a"
    reached_by = (Usbtmc(),)
    models = ROWS
    vid = "2a8d"
    catalog_file = "keysight34461a.json"
    family_label = "Keysight 34461A"
    bench_sheet = "meter34461a"
    checked_text = None
    untested_sentence = (
        "Check the first readings against another meter. Before hazardous voltages, the"
        " manual asks for a full self-test at the panel with every lead off (p. 15)."
        " Report any refused command."
    )
    # No instructions_paragraph: a bench with every family has no room for one more
    # (``beamfind.server``), so the tools' descriptions say it all.
    absent_next_step = (
        "check that the meter is switched on and its USB cable is in. The next call"
        " opens the link again. An old measurement may still be running. If the panel"
        " doesn't react, press Local"
    )
    local_key = "Local"  # p. 150
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a 34461A, since nobody has seen"
        " what one does there"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})
    current_jacks = frozenset({"3A", "10A", "none"})
    # From the same reports as the 34461A's own ID.
    named_ids: ClassVar[Mapping[str, str]] = {
        "2a8d:0101": "It's probably a Keysight 34465A, which Beamfind doesn't support yet.",
        "0957:1a07": "It's probably an older 34461A, from Agilent. Beamfind knows only the"
        " newer USB ID, 2a8d:1301.",
    }

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._seen: Settings | None = None  # the settings as last read
        self._framed: SequenceContext | None = None  # the call that begin_write let in
        self._kept_remote = False  # not given back, and only a call asks again
        self._answer = ""  # FUNC?'s last reply

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> Sim34461A:
        return Sim34461A(clock=clock, serial=unit.instrument_serial)

    # Who it is

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        if model != "34401A":
            return said
        return (
            f"{said}. A 34461A can give that name, and so can a 34460A (p. 150 of the"
            " Truevolt guide). If it's a 34461A, choose 34461A as its SCPI ID in the"
            " user settings at its panel, then try again"
        )

    def row_problem(self, row: MeterModelRow) -> str | None:
        if not row.supported:
            return f"Beamfind doesn't support the {row.idn_model} yet"
        return None

    def connection_notes(self, identity: Identity) -> list[str]:
        note = (
            "Asking the meter who it is may have put its panel in remote. The next call"
            " gives the panel back, except in current, or press Local. Going back to"
            " local clears its stored readings."
        )
        return [note]

    # The guard against current

    def _function(self, ctx: SequenceContext) -> str | None:
        """The function as the meter names it now, or None if that makes no sense."""
        self._answer = ctx.query("function").strip()
        name = self._answer.removeprefix('"').removesuffix('"')
        known = name in _FUNCTIONS or name in _CURRENT
        return name if known and self._answer == f'"{name}"' else None

    def _guard(self, ctx: SequenceContext, *, begun: bool) -> str:
        """The function, asked now, if it isn't current. Nothing that changes the meter
        or starts a measurement goes out without this right before it. ``begun`` says
        whether the call has done something already."""
        function = self._function(ctx)
        if function in _FUNCTIONS:
            return function
        if function is None:
            where = (
                "Beamfind couldn't read which function the meter is in (FUNC? gave"
                f" {self._answer!r}), so it takes it for current."
            )
        else:
            now = self._settings(ctx)
            amps = {"3A": "3 A terminals", "10A": "10 A terminals"}
            at = [amps.get(now.amps_terminals or ""), now.terminals]
            words = [_CURRENT[function].words, *filter(None, at)]
            where = f"The meter is in {', '.join(words)}."
        sent = (
            "It sent no further setting and no further measurement."
            if begun
            else "It sent no change of function and no new measurement."
        )
        raise ToolError(
            f"{where} Beamfind doesn't switch this meter into or out of current, or"
            " measure in it: that could disturb the circuit in its amps jack."
            f" {sent}",
            unit=self.unit.name,
            next_step=(
                f"{'call bench_release, then ' if ctx.remote_hold() == 'held' else ''}"
                "when the circuit can take it, have the user choose another function at"
                " the meter, and call this again"
            ),
        )

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        self._guard(ctx, begun=ctx.wrote)
        self._seen = None  # until it's read again

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        gates = (0.01, 0.1, 1)  # p. 333. The meter would round another one.
        if form.wire == "FREQuency:APERture" and args.get("value") not in gates:
            raise ToolError(
                "The gate time can be 0.01, 0.1 or 1 second", unit=self.unit.name
            )
        if form.wire == "FUNCtion" and args.get("value") not in _SELECTS.values():
            raise ToolError(
                f"Beamfind never selects {args.get('value')!r} on this meter",
                unit=self.unit.name,
            )

    # Reading the settings

    def _settings(self, ctx: SequenceContext) -> Settings:
        def number(entry: str) -> float | None:
            return _number(ctx.query(entry))

        def switch(entry: str) -> bool | None:
            return {"0": False, "1": True}.get(ctx.query(entry).strip())

        function = self._function(ctx)
        now: dict[str, Any] = {
            "function": function,
            "terminals": {"FRON": "front", "REAR": "rear"}.get(
                ctx.query("terminals").strip()
            ),
            "trigger_source": ctx.query("trigger.source").strip() or None,
            "trigger_count": number("trigger.count"),
            "samples": number("sample.count"),
            "auto_delay": switch("trigger.delay.auto"),
            "delay_s": number("trigger.delay"),
        }
        scaled = switch("scaling")
        names = {"DB": "dB", "DBM": "dBm"}
        now["scaling"] = "off" if scaled is False else None
        if scaled:
            now["scaling"] = names.get(ctx.query("scaling.function").strip())
            now["scaling_waits"] = now["scaling"] != "dBm" and switch("scaling.auto")
        kind = (_FUNCTIONS | _CURRENT).get(function or "")
        if kind is None:
            return Settings(**now)
        if kind.ranges is not None:
            now["range"] = number(f"{kind.ranges}.range")
            now["autorange"] = switch(f"{kind.ranges}.range.auto")
        if function in _CURRENT:
            amps = {3.0: "3A", 10.0: "10A"}.get(number(f"{kind.ranges}.terminals"))
            now["amps_terminals"] = amps
            if amps != "3A":  # the range queries are the 3 A input's (p. 322)
                fixed = amps == "10A"
                now["range"] = 10.0 if fixed else None
                now["autorange"] = False if fixed else None
        if kind.speed:
            now["nplc"] = number(f"{kind.ranges}.nplc")
        now["null"] = False if kind.null is None else switch(f"{kind.null}.null")
        if now["null"]:
            now["null_value"] = number(f"{kind.null}.null.value")
            now["null_waits"] = switch(f"{kind.null}.null.auto")
        now["unit"] = kind.unit
        if function == "TEMP":
            unit = ctx.query("temperature.unit").strip()
            now["unit"] = {"C": "°C", "F": "°F", "K": "K"}.get(unit)
        if now["scaling"] != "off":
            now["unit"] = now["scaling"]
        return Settings(**now)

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
            if self._seen is not None and self._seen.function not in _FUNCTIONS:
                ctx.note(NOT_GIVEN_BACK)  # nor when the session lets it go
        else:
            self._give_back(ctx)

    def hand_back(self, ctx: SequenceContext) -> None:
        if not self._kept_remote:
            self._give_back(ctx)

    def _give_back(self, ctx: SequenceContext) -> None:
        """``SYST:LOC`` (p. 397), but not in current."""
        ctx.record_remote("unknown")
        self._kept_remote = self._function(ctx) not in _FUNCTIONS
        if self._kept_remote:
            ctx.note(NOT_GIVEN_BACK)
        else:
            with ctx.framing():
                ctx.send("local")
            ctx.record_remote("local")

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """Empty the error list, which holds 20 (p. 394). Not once the panel has been
        given back, when the worker asks too: that could take it again."""
        errors: list[str] = []
        while self._framed is ctx and len(errors) < 21:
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

    def _check_ready(self, now: Settings) -> None:
        """Refuse a fresh reading that might never come (pp. 302 and 425 to 431), or that
        would change what the meter subtracts (pp. 222 and 373)."""
        unit = self.unit.name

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
        if waits:
            raise ToolError(
                "Beamfind started no measurement, since the meter isn't set for one"
                f" immediate reading: its {listed(waits)}.",
                unit=unit,
                next_step=(
                    f'{unit}_configure with trigger "immediate" sets that. {unit}_read'
                    ' with mode "latest" gives the last reading'
                ),
            )
        for on, waiting, what in (
            (now.null is not False, now.null_waits, "null"),
            (now.scaling != "off", now.scaling_waits, "dB scaling"),
        ):
            if on and waiting is not False:
                raise ToolError(
                    f"Beamfind started no measurement: {what} may be waiting for its first"
                    " reading, which would become the new zero.",
                    unit=unit,
                    next_step=(
                        "have the user take that reading at the panel, or switch it off"
                        " with command_set (command_search finds it)"
                    ),
                )

    def _measure(self, ctx: SequenceContext, now: Settings, index: int) -> str:
        """The one place that sends ``READ?``."""
        if now.function in _FUNCTIONS:  # or else the guard says why not
            self._check_ready(now)
        ctx.check_cancelled()
        if self._guard(ctx, begun=index > 1) != now.function:
            raise ConfigurationChanged("The meter's function changed.")
        return ctx.query("read")

    def _unchanged(self, ctx: SequenceContext, before: Settings) -> Settings:
        """The settings after a measurement, if they are those from before it."""
        now = self._seen = self._settings(ctx)
        changed = _differences(before, now)
        if now.function is None:
            changed = [f"function {before.function} -> unknown"]
        if changed:
            maybe = " It may have been taken in current."
            raise ConfigurationChanged(
                "The meter's settings changed during a measurement, so Beamfind doesn't"
                f" give its reading: {'; '.join(changed)}."
                f"{'' if now.function in _FUNCTIONS else maybe}"
            )
        return now

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        now = self._seen
        assert now is not None  # read as the call began, or after the last sample
        try:
            if latest:
                reply = ctx.query("data.last")
            else:
                reply = self._measure(ctx, now, index)
        except ToolError as refused:
            if index == 1:
                raise
            raise ConfigurationChanged(refused.what) from refused
        read_at = wall()
        match = _VALUE.fullmatch(reply.strip())
        if match is None or bool(match[2]) > latest:
            ctx.poison(f"{reply!r} isn't one reading")
        if not latest:
            now = self._unchanged(ctx, now)
        value, unit = float(match[1]), match[2] if latest else now.unit
        validity: Validity = "ok"
        if math.isclose(value, _NO_DATA, rel_tol=1e-6):
            validity = "no_data"
        elif abs(value) >= _TOO_FAR:
            validity = "overload" if value > 0 else "underload"
        reach = None if latest else now.range
        plain = now.scaling == "off"
        part = _RESOLUTION.get(now.nplc or 0) if now.function in _JUDGED else None
        reading = Reading(
            display="primary",
            function=now.function,
            unit=unit,
            range_code=_RANGES.index(reach) + 1 if reach in _RANGES else None,
            range=reach,
            value=value if validity == "ok" else None,
            validity=validity,
            read_at=read_at,
            acquisition="latest" if latest else "fresh",
            may_be_arbitrarily_old=latest,
            sample_index=index,
            modifiers=0 if plain and now.null is False else None,
            resolution=part * reach if part and reach and plain else None,
        )
        return [reading], before

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        now = self._seen
        assert now is not None
        judged = now.function in _JUDGED and now.scaling == "off"
        if args.mode == "settled" and now.function in _FUNCTIONS and not judged:
            raise ToolError(
                "Beamfind can't judge when this reading has settled: it knows the meter's"
                " resolution only for DC volts and ohms without scaling. It started no"
                " measurement.",
                unit=self.unit.name,
                next_step="take a burst and compare its readings",
            )
        result = take_readings(self, ctx, args, wall)
        state = _state_notes(now)
        if not state and any(r.modifiers is None for r in result.readings):
            state = [_UNREAD]
        for note in (*state, *_reading_notes(result.readings, now)):
            ctx.note(note)
        return result

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, terminals, range, trigger, null and scaling, and
        show Beamfind's last reading. It works in a current function too and starts no
        measurement.
        Like every call, it may put the meter in remote and gives the panel back at its
        end. That can stop readings running at the panel and clears the stored ones. In
        current it doesn't give the panel back: the user presses Local.
        The meter can't say whether it's in remote or where the leads are. Check the
        wiring with the user. Null means unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    def _status(self, ctx: SequenceContext) -> StatusResult:
        now, unit = self._seen, ctx.unit
        assert now is not None
        for note in _state_notes(now):
            ctx.note(note)
        ctx.note(
            f"The rear VM Comp connector ({self.unit.wiring['vm_comp']}) gives a 3.3 V"
            " pulse after each measurement, the panel's own ones too."  # p. 457
        )
        if self.last_sample and self.last_sample[0].modifiers != 0:
            ctx.note(
                "Null or scaling was on, or unknown, when the last reading was taken."
            )
        jack = self.unit.current_jack
        if jack in ("3A", "10A") and now.function not in _CURRENT:  # p. 18
            ctx.note(
                f"The bench file has a lead in the {jack.replace('A', ' A')} jack. That"
                " jack may still conduct to LO, whatever the meter shows. Check the"
                " wiring."
            )
        model, firmware = status_identity(unit.identity)
        hold = ctx.remote_hold()
        return StatusResult(
            model=model,
            firmware=firmware,
            serial=unit.identity.serial if unit.identity else None,
            notice=self.untested(unit.identity) if unit.identity else None,
            remote="unknown" if hold == "free" else hold,
            settings=now,
            current_jack=jack,
            last_reading=self.last_sample[0] if self.last_sample else None,
        )

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "latest" gives the meter's last one, of unknown
        age, and works in current too. "settled" (DC volts and ohms only) looks for three
        readings within three steps of the meter's resolution on one range. "burst" takes
        count fresh readings, with statistics. Both use timeout_s within a 60-second call.
        In a current function, or if the function can't be read, only "latest" works.
        A fresh reading is refused if the meter waits for a trigger or has a null that
        waits for its first reading.
        Resistance, continuity and diode tests pass up to about 1 mA through the circuit.
        A reading isn't given if the settings changed while it was taken.
        Each measurement gives a 3.3 V pulse at the rear VM Comp connector, as the panel's
        own ones do.
        The call may put the meter in remote. It gives the panel back at its end unless a
        session holds the meter, which clears the stored readings and can end readings
        running at the panel.
        Check validity, partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    @tool(name="configure", title="Change meter settings", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Set the function, then the range, the speed and the trigger, and read each back.
        Check the wiring first. Resistance, continuity and diode tests pass up to about
        1 mA through the circuit, depending on the range.
        Before hazardous voltages, go through the input's limits in guide/meter.md with
        the user. No range is a permission.
        It never selects current, and refuses every change while the meter is in current:
        then the user chooses another function at the panel first.
        Each function keeps its own settings and null. 2-wire and 4-wire ohms share theirs.
        A change of function switches scaling off and clears the stored readings.
        Check sent, stopped and the settings read back."""
        return await self._submit(
            call, "configure", lambda ctx: self._configure(ctx, args)
        )

    def _steps(
        self, args: ConfigureArgs, function: str
    ) -> list[tuple[str, str | float]]:
        """The settings asked for as catalog entries and values, in order."""

        def refuse(what: str) -> ToolError:
            return ToolError(f"{what} No setting was sent.", unit=self.unit.name)

        steps: list[tuple[str, str | float]] = []
        if args.function is not None:
            function = _SELECTS[args.function]
            steps.append(("function", function))
        kind = _FUNCTIONS[function]
        if args.range is not None:
            if kind.ranges is None:
                raise refuse(f"Beamfind has no range to set for {kind.words}.")
            takes = _OHMS if function in ("RES", "FRES") else _VOLTS
            if args.range == "auto":
                steps.append((f"{kind.ranges}.range.auto", "ON"))
            elif args.range in takes:
                steps.append((f"{kind.ranges}.range", args.range))
            else:
                known = listed((f"{r:g}" for r in takes), "or")
                raise refuse(f"The range for {kind.words} can be auto, {known}.")
        if args.nplc is not None:
            if not kind.speed:
                raise refuse(f"nplc is for DC volts and ohms, not {kind.words}.")
            if args.nplc not in _RESOLUTION:
                known = listed((f"{n:g}" for n in _RESOLUTION), "or")
                raise refuse(f"nplc can be {known}.")
            steps.append((f"{kind.ranges}.nplc", args.nplc))
        if args.trigger is not None:
            steps += [
                ("trigger.source", "IMM"),
                ("trigger.count", 1),
                ("sample.count", 1),
                ("trigger.delay.auto", "ON"),
            ]
        return steps

    def _configure(self, ctx: SequenceContext, args: ConfigureArgs) -> ConfigureResult:
        with self.changing(ctx) as found:
            before = self._seen
            assert before is not None
            steps = self._steps(args, self._guard(ctx, begun=False))
            sent, stopped = [], None
            with ctx.report_writes_on_error():
                for entry, value in steps:
                    ctx.check_cancelled()
                    ctx.send(entry, {"value": value})
                    shown = value if isinstance(value, str) else f"{value:g}"
                    reply = ctx.query(entry).strip()
                    if not _reads_as(reply, value):
                        stopped = f"{entry} reads {reply}, not {shown}."
                        break
                    sent.append(f"{entry} {shown}")
                after = self._seen = self._settings(ctx)
            errors = self.collect_errors(ctx)
            if errors:
                stopped = f"{stopped or ''} The meter reported {'; '.join(errors)}."
            if after.function not in _FUNCTIONS:
                where = _CURRENT[after.function].words if after.function else "unknown"
                stopped = (
                    f"{stopped or ''} The meter's function is now {where}. The last"
                    " setting may have reached it in current."
                )
        return ConfigureResult(
            before=before,
            after=after,
            sent=sent,
            stopped=stopped and stopped.strip(),
            notes=[f"An error from before this call: {error}" for error in found],
        )
