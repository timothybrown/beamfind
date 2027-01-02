"""Fluke's 8845A and 8846A and Tektronix's DMM4040 and DMM4050, from their manuals.

They took over the 34401A's commands, so this is that driver (``hp34401a.py``) with what
differs. The pages are those of Fluke's Programmers Manual (Rev. 3, 3/11), and with a U those of
Tektronix's Users Manual (077-0361-00). An owner's 8846A gave its name and its readings in the
form that's expected here.

**There are two amps jacks, and no command says which one is measured.** Up to 0.4 A a range
is on the 400 mA jack, and 1, 3 and 10 A are on the 10 A jack, at the front only (U pp. 1-20 to
1-23). So Beamfind sets only fixed ranges for current, and the range names the jack. On older
meters the smaller jack is labelled 100 mA. Firmware 2.0 brought the 0.4 A range (U p. 3-3).

**A second math step, mx+b, turns each reading into another number** (p. 55), beside null, dB
and dBm. While it's on, nothing is measured.

Their network port is a plain socket (p. 15), which Beamfind has no link for.
"""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, ClassVar, Literal

from pydantic import Field

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._scpi_meter import (
    CURRENT,
    FUNCTIONS,
    SELECTS,
    Function,
    MeasureArgs,
    MeasureResult,
    Settings,
    StatusResult,
    _switch,
    amps,
)
from beamfind.instruments.base import (
    CallContext,
    IdentitySequence,
    NotAName,
    ToolError,
    tool,
)
from beamfind.instruments.hp34401a import HP34401A
from beamfind.meter.types import MeterModelRow, ReadArgs, ReadResult, StatusArgs
from beamfind.sim.fluke8846a import Sim8846A, SimLine8846A
from beamfind.sim.hp34401a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Vxi11, kind_of
from beamfind.words import listed
from beamfind.workers import SequenceContext

FLUKE, TEK = "FLUKE", "TEKTRONIX"
_BAUDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)  # p. 6, less 230400
_FRAMES = ((8, "none"), (7, "even"), (7, "odd"))  # p. 7
# An error as the 8842A gives it, in that meter's command set (p. 90).
_ERROR_8842A = re.compile(r"\+1\.00\d\dE\+21")
_OLD_READING = re.compile(r"[+-]?\d\.\d+E[+-]\d+")

MILLIAMPS = (1e-4, 1e-3, 0.01, 0.1, 0.4)
TEN_AMPS = (1.0, 3.0, 10.0)
_VOLTS = (0.1, 1.0, 10.0, 100.0)
_OHMS = tuple(10.0**n for n in range(1, 10))  # U p. 1-19


def _functions(top_ac: float, ohms: tuple[float, ...], ac: tuple[float, ...]) -> dict:
    """What a model can do, with its ranges."""
    takes = {"VOLT:AC": (*_VOLTS, top_ac), "RES": ohms, "FRES": ohms}
    found = {n: replace(f, takes=takes.get(n, f.takes)) for n, f in FUNCTIONS.items()}
    # Read if somebody chose it at the panel, and never chosen, as temperature is.
    found["CAP"] = Function("capacitance", "F", "capacitance")
    return found | amps((*MILLIAMPS, *TEN_AMPS), (*ac, *TEN_AMPS))


# The 8845A's ranges are by an owner's notes on Fluke's own specifications.
# untested: fluke8846-ranges
_BY_MODEL: Mapping[str, dict[str, Function]] = {
    "8845A": _functions(750.0, _OHMS[1:8], MILLIAMPS[2:]),
    "8846A": _functions(1000.0, _OHMS, MILLIAMPS),
    "DMM4040": _functions(750.0, _OHMS, MILLIAMPS),  # U p. 4-4
    "DMM4050": _functions(1000.0, _OHMS, MILLIAMPS),
}
LINEAR_OFF = '"CALCulate:KMATh:STATe OFF" with command_set'
NULL_OFF = '"CALCulate:STATe OFF" with command_set'


class FlukeSettings(Settings):
    # The range says which jack it is.
    _follow: ClassVar[tuple[str, ...]] = ("range", "amps_terminals")


class FlukeMeasureArgs(MeasureArgs):
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", or 0.1, 1, 10, 100 or 1000 V, with 750 V as the highest for AC on an'
            " 8845A or DMM4040, or 10 to 1e9 ohms in decades, 100 to 1e8 on an 8845A. For"
            " current always give one: 1e-4, 0.001, 0.01, 0.1 or 0.4 A on the 400 mA jack,"
            " without 0.4 if it's labelled 100 mA,"
            ' or 1, 3 or 10 A on the 10 A jack. Frequency takes "auto" alone'
        ),
    )


class Fluke8846A(HP34401A):
    model = "fluke8846a"
    display = "vfd matrix green"
    models = tuple(
        MeterModelRow(
            idn_maker=maker,
            idn_model=name,
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="fluke8846a",
            from_manual=True,
        )
        for maker, name in (
            (FLUKE, "8845A"),
            (FLUKE, "8846A"),
            (TEK, "DMM4040"),
            (TEK, "DMM4050"),
        )
    )
    # untested: fluke8846-links
    reached_by = (
        Vxi11(behind_adapter=True, untried=True),
        Serial(LineTransport, untried=True),
    )
    catalog_file = "fluke8846a.json"
    bench_sheet = "meter8846a"
    family_label = "Fluke 8845A/8846A"
    # untested: fluke8846-amps-jacks
    unsure = "what its amps jacks do while the meter is in another function"
    absent_next_step = (
        "check that the meter and the adapter are on, that the GPIB cable is in, and that"
        " the meter's port is IEEE488, with the address in the bench file's link and the"
        " 8845A/8846A command set. A measurement that waits for a trigger answers nothing"
        " until that comes or the meter is switched off, which resets its settings"
    )
    # untested: fluke8846-line
    line_step = (
        "if somebody pressed LOCAL during the call, call again. If the panel doesn't react,"
        " LOCAL frees it, on F1. Otherwise check that the meter is on, and that the cable is"
        " a null modem. At the meter, the port has to be RS232, with COMPUTER, an end of line"
        " of LF or CR LF, no flow control, and the baud rate, parity and stop bits in the"
        " bench file. The command set has to be the 8845A/8846A's. A measurement that waits"
        " for a trigger answers nothing until that comes or the meter is switched off, which"
        " resets its settings"
    )
    identity_sequence = IdentitySequence(again_if_silent=True)
    current_jacks = frozenset({"100mA", "400mA", "10A", "none"})
    functions = _BY_MODEL["8846A"]
    _whole = None  # its model's own, whatever the jack
    settings_type = FlukeSettings
    # U pp. 1-16, 1-19 and 3-9. In ohms 1 PLC has some noise beside that.
    resolution: ClassVar[Mapping[float, float | None]] = {
        0.02: 1e-4,
        0.2: 1e-5,
        1.0: 1e-5,
        10.0: 1e-6,
        100.0: 1e-6,
    }
    digits_of: ClassVar[Mapping[float, float]] = {0.4: 1.0, 3.0: 10.0}  # U p. 1-20
    # untested: fluke8846-replies
    sides: ClassVar[Mapping[str, str]] = {  # with quotes on p. 51
        **HP34401A.sides,
        '"FRON"': "front",
        '"REAR"': "rear",
    }
    version_form = re.compile(r"\D*\d{1,4}\.\d{1,2}")
    # As an owner's gave it, as the manual shows it (p. 22), and an overload.
    reading_form = re.compile(
        r"[+-]\d\.\d{8}E[+-]\d\d|[+-]\d\.\d{4}E[+-]\d|\+?9\.9\d*E\+37"
    )
    diode_open = "5 V across the diode test, or 10 V if it's set to that"
    pulse, pulse_from = "5 V", "trigger connector"  # U p. 1-15
    # untested: fluke8846-amps-jacks
    jack_conducts = "probably conducts to LO in every function"

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway | SimLine8846A:
        if kind_of(unit, Fluke8846A) == "serial":
            line = Fluke8846A.line_settings_for(unit)
            return SimLine8846A(clock, line, serial=unit.instrument_serial)
        assert unit.link is not None and unit.gateway_serial is not None
        at = {"clock": clock, "sleep": time.sleep, "meter": Sim8846A}
        return sim_adapter(unit.link, unit.gateway_serial, **at)

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        frame = fields["data_bits"], fields["parity"]
        stops = fields["stop_bits"] in (1, 2)
        if fields["baud"] in _BAUDS and frame in _FRAMES and stops:
            return None
        return (
            f"these meters take {listed(map(str, _BAUDS), 'or')} baud here, 8 data bits with"
            " no parity or 7 with even or odd, and 1 or 2 stop bits. The port's menu shows"
            " what's set"
        )

    # Who it is

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """From the maker's name on: a character of an old reply may stand before it."""
        starts = [at for name in (FLUKE, TEK) if (at := reply.upper().find(name)) >= 0]
        return super(HP34401A, cls).identity_fields(reply[min(starts, default=0) :])

    @classmethod
    def _check_form(cls, reply: str, unit: str | None = None) -> None:
        said, command = reply.strip(), "*IDN?"
        if _ERROR_8842A.fullmatch(said):
            raise ToolError(
                "its answer to *IDN? is an error in the form of a Fluke 8842A's, so it's set"
                " to that meter's commands. Among those, the * put it back to DC volts and its"
                " other power-on settings",  # pp. 86 and 87
                unit=unit,
                command=command,
                next_step="have the user choose its own command set at the panel: INSTR SETUP,"
                " then COMMANDS",
            )
        if _OLD_READING.fullmatch(said):
            raise NotAName(
                f"its answer to *IDN? was a reading, {said}, so it's an old one",
                unit=unit,
                command=command,
                next_step="call this again",
            )
        if command in said.upper() or said.endswith(">"):
            raise NotAName(
                "it sent the question back, or a prompt, so its RS-232 port is set for a"
                " terminal",
                unit=unit,
                command=command,
                # Set to the Fluke 45's commands, it takes no notice of COMPUTER (p. 8).
                next_step="have the user choose its own command set at the panel (INSTR SETUP,"
                " then COMMANDS), and then COMPUTER in the menu of its RS-232 port",
            )
        if [*cls.identity_fields(reply), "", ""][:2] == [FLUKE, "45"]:
            raise ToolError(
                "it calls itself a Fluke 45. An 8845A, 8846A, DMM4040 or DMM4050 does that"
                " while it's set to that meter's commands",
                unit=unit,
                command=command,
                next_step="if it's one of those, have the user choose its own command set at"
                " the panel: INSTR SETUP, then COMMANDS",
            )

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        assert ctx.unit.identity is not None
        self._whole = _BY_MODEL[ctx.unit.identity.row.idn_model]
        self._fit_the_jack()

    def take_notes(self, unit: UnitConfig) -> None:
        super().take_notes(unit)
        self._fit_the_jack()

    def _fit_the_jack(self) -> None:
        """The 100 mA jack doesn't take the 400 mA range. What was last read names the jack
        by the note too, and another name mustn't pass for a change at the panel."""
        if self._seen is not None and self._seen.amps_terminals in ("100mA", "400mA"):
            named = {"amps_terminals": self._small_jack}
            self._seen = self._seen.model_copy(update=named)
        if self._whole is None:  # nobody has said which model it is
            return
        self.functions = self._whole
        if self.unit.current_jack == "100mA":
            self.functions = self.functions | {
                n: replace(f, takes=tuple(r for r in f.takes if r != MILLIAMPS[-1]))
                for n, f in self.functions.items()
                if n in CURRENT
            }

    # What its base asks for

    def _own_name(self, name: str) -> str:
        # untested: fluke8846-replies
        return "TEMP" if name in ("TEMP:RTD", "TEMP:FRTD") else super()._own_name(name)

    def _settings(self, ctx: SequenceContext) -> Settings:
        """The highest AC range really is 1000 V on two of the models."""
        top = self.functions["VOLT:AC"].takes[-1]
        reads = super() if top == 750 else super(HP34401A, self)
        now = reads._settings(ctx)
        if now.function not in CURRENT or now.range is None:
            return now
        jack = self._small_jack if now.range < TEN_AMPS[0] else "10A"
        return now.model_copy(update={"amps_terminals": jack})

    @property
    def _small_jack(self) -> str:
        return "100mA" if self.unit.current_jack == "100mA" else "400mA"

    def _unchanged(self, ctx: SequenceContext, before: Settings) -> Settings:
        """In a burst an automatic range may go to the other jack and back."""
        now = super()._unchanged(ctx, before)
        self._note_jack(ctx, now)
        return now

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        return {}  # its range says it (``_settings``)

    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        found, linear = super()._scaling(ctx), _switch(ctx.query("math.linear"))
        if linear is None:
            return {"scaling": None}
        return {"scaling": "Mx-B"} if linear else found

    def _check_ready(self, now: Settings) -> None:
        if now.scaling == "Mx-B":
            raise ToolError(
                "Beamfind started no measurement: mx+b is on, which turns each reading into"
                " another number.",
                unit=self.unit.name,
                next_step=f"have the user agree to switch it off, then send {LINEAR_OFF}",
            )
        super()._check_ready(now)

    def _state_notes(self, now: Settings) -> list[str]:
        if now.scaling == "Mx-B":
            return ["mx+b is on: the meter turns each reading into another number."]
        return super()._state_notes(now)

    def _no_jack(self, now: Settings) -> str | None:
        if now.amps_terminals is None:
            return "Beamfind couldn't read the range, which says which amps jack it is"
        if now.amps_terminals == "10A" and now.terminals != "front":
            return (
                "it's on a range of the 10 A jack, which is at the front only, and the"
                f" Front/Rear switch is {now.terminals or 'unknown'}"
            )
        return None

    # untested: fluke8846-auto-current
    def _range_steps(
        self, kind: Function, wanted: str | float | None
    ) -> list[tuple[str, str | float]]:
        now, jack = self._seen, self.unit.current_jack
        assert now is not None
        steps, same = [], self.functions.get(now.function or "") == kind
        if isinstance(wanted, float | int) and not (same and now.autorange is False):
            # untested: fluke8846-fixed-range
            steps = [(f"{kind.ranges}.range.auto", "OFF")]
        if not (kind.ranges or "").startswith("current."):
            return steps + super()._range_steps(kind, wanted)
        if wanted is None and same:
            return []
        if wanted not in kind.takes:
            low = [f"{r:g}" for r in kind.takes if r <= MILLIAMPS[-1]]
            high = [f"{r:g}" for r in kind.takes if r > MILLIAMPS[-1]]
            lead = (
                f" By the bench file the lead is in {jack}." if jack != "none" else ""
            )
            if jack == "100mA":
                lead += " Above 100 mA, use the 1 A range, with the lead in 10A."
            raise self._unsent(
                f"Give a range for {kind.words}, since it chooses the amps jack:"
                f" {listed(low, 'or')} A on {self._small_jack}, or"
                f" {listed(high, 'or')} A on 10A.{lead}"
            )
        assert isinstance(wanted, float | int)
        if wanted > MILLIAMPS[-1] and now.terminals != "front":
            raise self._unsent(
                "The 10 A jack is at the front only, and the Front/Rear switch is"
                f" {now.terminals or 'unknown'}."
            )
        return steps + super()._range_steps(kind, wanted)

    # untested: fluke8846-null-stays
    def _steps(self, args: MeasureArgs, function: str) -> list[tuple[str, str | float]]:
        """Null stays on over a change of function, with its old value (p. 51)."""
        now = self._seen
        assert now is not None
        if args.count and now.scaling == "Mx-B":
            self._check_ready(now)
        chosen = SELECTS[args.function] if args.function else function
        if chosen != function and now.null is not False:
            raise ToolError(
                "Null is on, or couldn't be read, and it would go on taking its value off in"
                " the new function. No setting was sent.",
                unit=self.unit.name,
                next_step=f"send {NULL_OFF}, then call this again",
            )
        return super()._steps(args, function)

    # untested: fluke8846-second-display
    def _reads_otherwise(
        self, ctx: SequenceContext, entry: str, sent: str | float
    ) -> str | None:
        wrong = super()._reads_otherwise(ctx, entry, sent)
        if wrong and entry == "function":
            wrong += ". If its second display is on, have the user press 2ND MEAS until it's off"
        return wrong

    def _status(self, ctx: SequenceContext) -> StatusResult:
        return super(HP34401A, self)._status(ctx)

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, terminals, range, trigger, null, dB and mx+b, and show
        Beamfind's last reading. It starts no measurement.
        Like every call, it puts the meter in remote. Over RS-232 Beamfind gives the panel
        back as each call ends, but not while a session holds the meter. Over GPIB only
        LOCAL does, on F1 at its panel.
        In current the range says which amps jack is measured. The meter can't say where the
        leads are. Check the wiring with the user. Null means unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "settled" (DC volts, DC current and ohms only) looks for
        three readings within three steps of the meter's resolution on one range. "burst" takes
        count fresh readings, with statistics. Both use timeout_s within a 60-second call.
        "latest" is refused: the status tool has Beamfind's last reading.
        If the function can't be read, nothing is measured. Nor is it if the meter waits for a
        trigger, has mx+b on, or has a null that may wait for its first reading.
        If current is measured on another jack than the bench file's lead is in, the notes
        say so.
        Resistance, continuity and diode tests pass up to about 1 mA through the circuit, and 5
        mA in the 10 ohm range, with up to 13 V if it's open.
        A reading isn't given if the settings changed while it was taken.
        Each measurement gives a pulse at the rear trigger connector, as the panel's own ones
        do.
        Over GPIB the meter then stays in remote until the user presses LOCAL, on F1.
        Over RS-232 Beamfind gives the panel back, but not while a session holds the meter.
        Check validity, partial, reason and notes before using a value."""
        return await self._take_reading(call, args)

    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: FlukeMeasureArgs) -> MeasureResult:
        """Set what you give of function, range, speed and trigger, read each back, and then
        take count new readings. The settings stay. With count 0 it only sets. If a setting
        didn't take, the call stops, says why and gives no reading.
        Check the wiring first. Resistance, continuity and diode tests pass up to about 1 mA
        through the circuit, and 5 mA in the 10 ohm range, with up to 13 V if it's open.
        Before hazardous voltages, go through the input's limits in guide/fluke-8846a.md with
        the user. No range is a permission.
        Current goes through one of two amps jacks, in series: through mA at most 100 mA or 400
        mA, as it's labelled, or 10 A through 10A, which is at the front only. The range chooses
        the jack that's measured, so always give one. A lead left there probably shorts what it
        touches in every function.
        A change into, within or out of current can open that circuit. If something is
        connected there, ask the user first.
        Each function keeps its own range and speed. Null stays on over a change of function,
        so that is refused until null is off.
        Check stopped, validity, partial, reason and notes before using a value."""
        return await self._submit(
            call,
            "measure",
            lambda ctx: self._set_and_read(ctx, args, call.app.wall),
        )
