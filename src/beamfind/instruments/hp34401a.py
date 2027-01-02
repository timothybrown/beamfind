"""HP's 34401A multimeter behind a network adapter or on a serial cable, from its manual.

The pages are those of the User's Guide (34401-90004, Edition 10). In
current another range can change the shunt that the circuit in its one amps jack runs through
(p. 217), and another function probably does. So the result of such a change says that it may
have opened the circuit.

**Over GPIB a reply that nobody read may come out in front of the next one** (pp. 115 and
157), and a trigger delay looks like a reading. Beamfind sends no clear over VXI-11, and
another program on the bus can leave a reply between two calls. So at the start of each call
``_find_place`` asks for the SCPI version, which nothing else looks like, and listens on
until it comes. If ``*IDN?`` got an old reply, its own is still to come, and the worker ends
a connection where that answers another question. So then Beamfind listens first. No command
gives the panel back (p. 178), so each result says that the LOCAL key does.

**Over RS-232 the meter wants ``SYSTem:REMote`` before any other command** (p. 153), so each
call begins with it, and ends with ``SYSTem:LOCal``, which gives the panel back. What came in
unasked is set aside by the link. Owners lost lines that came right after a setting, so
there's a pause.

The meter can't say what its last reading was.
"""

import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field

from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._scpi_meter import (
    _UNREAD,
    FUNCTIONS,
    Function,
    MeasureArgs,
    MeasureResult,
    ScpiMultimeter,
    Settings,
    StatusResult,
    _number,
    _switch,
    amps,
)
from beamfind.instruments.base import (
    CallContext,
    Identity,
    IdentitySequence,
    NotAName,
    ToolError,
    tool,
)
from beamfind.meter.types import MeterModelRow, ReadArgs, ReadResult, StatusArgs
from beamfind.sim.ar488 import SimAr488
from beamfind.sim.hp34401a import Sim34401A, SimLine34401A, sim_adapter
from beamfind.sim.usbgpib import SimUsbGpib
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import NothingHeard, ReplyContract, ReplyKind
from beamfind.transports.line import LineTransport
from beamfind.transports.open import (
    Ar488,
    Serial,
    UsbGpib,
    Vxi11,
    gpib_address,
    kind_of,
)
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.workers import SequenceContext

MAKER, MODEL = "HEWLETT-PACKARD", "34401A"
_FIRMWARE = re.compile(r"\d+-\d+-\d+")  # p. 89
_VERSION = re.compile(r".*(?:19|20)\d\d\.\d", re.DOTALL)  # p. 90, and what's in front
_READING = re.compile(r"[+-]\d\.\d{8}E[+-]\d\d")  # p. 159, an overload too
# Chosen here, the manual gives none: how many old replies there may be, and how long to
# listen for one.
# untested: hp34401a-old-reply
OLD_MAX = 5
_OLD = ReplyContract(ReplyKind.LINE, deadline_s=1.0)

# The serial line (p. 148), always with 2 stop bits.
_BAUDS = (1200, 2400, 4800, 9600)
_SLOW = (300, 600)  # the meter has these too, but a call would run out of time
_FRAMES = ((8, "none"), (7, "even"), (7, "odd"))
# Owners lost lines that came 15 to 50 ms after a setting, or 275 ms after a beep. The
# manual gives no time.
# untested: hp34401a-line-pause
_PAUSE_S = 0.3
# What opening the port can leave in the error list: a byte that made no sense (p. 173), or
# one that came in badly (p. 178).
# untested: hp34401a-port-noise
_NOISE = re.compile(r"(?:-101|\+?51[123]),.*")

# untested: hp34401a-either-answer
_TOP_AC = 750.0  # pp. 17 and 18. A real one may read back as 1000.
_AC_VOLTS = (0.1, 1.0, 10.0, 100.0, _TOP_AC)
_MATH = {"NULL": "null", "DB": "dB", "DBM": "dBm", "AVER": "min-max", "LIM": "limits"}


KEPT_IN_REMOTE = (
    "Beamfind doesn't give the meter's panel back now, since it couldn't read the meter's"
    " function. Its display may show an old value. Press its LOCAL key."
)
CHECK_THE_LINE = (
    "if somebody pressed LOCAL during the call, call again. If the panel doesn't react, its"
    " LOCAL key frees it. Otherwise"
    " check that the meter is on, and that the cable is a null modem that crosses DTR and DSR"
    " too: with three wires the meter hears and never answers. Its I/O MENU needs RS-232, SCPI"
    " and the baud rate and parity in the bench file. A measurement that waits for a trigger"
    " answers nothing until that comes or the meter is switched off, which resets its settings"
)


class HPMeasureArgs(MeasureArgs):
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", or 0.1, 1, 10, 100 or 1000 V for DC volts, with 750 V as the highest'
            " for AC volts, 0.01, 0.1, 1 or 3 A for DC current, 1 or 3 A for AC current, or"
            ' 100 to 1e8 ohms in decades. Frequency takes "auto" alone'
        ),
    )


class HP34401A(ScpiMultimeter):
    model = "hp34401a"
    display = "vfd alpha green"
    models = (
        MeterModelRow(
            idn_maker=MAKER,
            idn_model=MODEL,
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="hp34401a",
            from_manual=True,
        ),
    )
    vid = None
    # untested: hp34401a-links
    reached_by = (
        Vxi11(behind_adapter=True, untried=True),
        Serial(LineTransport, untried=True),
        Ar488(untried=True),  # untested: ar488-switch
        UsbGpib(untried=True),  # untested: usbgpib-instruments
    )
    allow_usb_port = True  # many cables have no serial number
    line_framing = LineFraming(
        line_ending=b"\n", prompts=(), clear_byte=None, after_set_s=_PAUSE_S
    )
    catalog_file = "hp34401a.json"
    bench_sheet = "meter34401a"
    family_label = "HP 34401A"
    checked_text = None
    untested_sentence = "Check the first readings against another meter."
    # untested: hp34401a-amps-jack
    unsure = "what its amps jack does while the meter is in another function"
    absent_next_step = (
        "check that the meter and the adapter are on, that the GPIB cable is in, and that"
        " the meter's I/O MENU has the address in the bench file's link, HP-IB and SCPI."
        " A measurement that waits for a trigger answers nothing until that comes, another"
        " program sends a device clear or the meter is switched off, which resets its"
        " settings"
    )
    local_key = "LOCAL"
    # untested: hp34401a-name-again
    identity_sequence = IdentitySequence(again_if_silent=True)
    wiring_keys = frozenset({"volts", "current", "vm_comp"})

    # untested: hp34401a-current
    functions: ClassVar[Mapping[str, Function]] = {
        name: replace(kind, takes=_AC_VOLTS) if name == "VOLT:AC" else kind
        for name, kind in FUNCTIONS.items()
        if name != "TEMP"
    } | amps((0.01, 0.1, 1.0, 3.0), (1.0, 3.0))  # pp. 217 and 219
    # untested: hp34401a-either-answer
    spelled: ClassVar[Mapping[str, str]] = {
        "VOLT": "VOLT:DC",
        "VOLT:RAT": "VOLT:DC:RAT",
        "CURR": "CURR:DC",
    }
    gives_back = False
    not_given_back = (
        "The meter's panel stays in remote, and its display may show an old value, until"
        " its LOCAL key is pressed."
    )
    last_reading_step = "status has Beamfind's last reading"
    # Its range is 1 V (p. 61), and 120% of that shows.
    diode_open = "1.2 V across the diode test, as with many LEDs"
    pulse = "5 V"  # p. 83
    # By the service guide's circuit diagram. Nobody has measured it.
    # untested: hp34401a-amps-jack
    jack_conducts = "probably conducts to LO in every function"
    # What a meter that took over its commands may answer otherwise.
    version_form: ClassVar[re.Pattern[str]] = _VERSION
    reading_form: ClassVar[re.Pattern[str]] = _READING
    line_step: ClassVar[str] = CHECK_THE_LINE  # what to do if it says nothing there

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._by_line = kind_of(unit, type(self)) == "serial"
        if self._by_line:
            self.gives_back, self.not_given_back = True, KEPT_IN_REMOTE
            self.absent_next_step = self.line_step
        # The function by its last name since SYSTem:REMote went out. None is unknown.
        self._named: str | None = None
        self._opened = False  # whether the port has been opened since the last call
        self._behind = False  # whether *IDN? got an old reply
        self._math: str | None = None  # what's on: "" for nothing, None for unknown
        self._against: float | None = None  # dB's stored value in dBm, or dBm's ohms

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway | SimLine34401A | SimAr488 | SimUsbGpib:
        kind = kind_of(unit, HP34401A)
        if kind == "serial":
            return SimLine34401A(clock, HP34401A.line_settings_for(unit))
        assert unit.link is not None
        if kind != "adapter":
            there = {gpib_address(unit.link): Sim34401A(clock=clock)}
            if kind == "usbgpib":
                return SimUsbGpib(there, clock=clock)
            return SimAr488(there, unit.gateway_serial)
        assert unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    # Its serial line

    def validate_unit(self, unit: UnitConfig) -> None:
        super().validate_unit(unit)
        by_line = kind_of(unit, type(self)) == "serial"
        if by_line and (problem := self.line_problem(unit.model_dump())):
            raise ConfigError(f"meter {unit.name}: {problem}")

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        frame = fields["data_bits"], fields["parity"]
        if fields["baud"] in _BAUDS and frame in _FRAMES and fields["stop_bits"] == 2:
            return None
        if fields["baud"] in _SLOW:
            return (
                f"{fields['baud']} baud is too slow for Beamfind's calls. Have the user set"
                " 9600 in the meter's I/O MENU, and give baud 9600"
            )
        return (
            "this meter takes 1200, 2400, 4800 or 9600 baud, 8 data bits with no"
            " parity or 7 with even or odd, and always 2 stop bits. Its I/O MENU shows the"
            " baud rate and the parity"
        )

    @classmethod
    def line_settings_for(cls, unit: UnitConfig) -> LineSettings:
        """The pause runs from when a line is handed to the port. So it's longer by the
        time that the longest one takes to go out, which is 0.46 s at 1200 baud."""
        settings = super().line_settings_for(unit)
        own = settings.framing
        pause = own.after_set_s + 11 * own.max_line_bytes / settings.baud
        return replace(settings, framing=replace(own, after_set_s=pause))

    # Who it is

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """From the maker's name on: a character of an old reply may stand before it."""
        return super().identity_fields(reply[max(reply.find(MAKER), 0) :])

    @classmethod
    def _check_form(cls, reply: str, unit: str | None = None) -> None:
        """The serial field is always 0, and three numbers follow (p. 89)."""
        if _READING.fullmatch(reply.strip()):
            raise NotAName(
                f"its answer to *IDN? was a reading, {reply.strip()}, so it's an old one",
                unit=unit,
                command="*IDN?",
                next_step=(
                    "call this again. If that goes on over RS-232, its HP-IB ADDR may be 31,"
                    " with which it sends readings by itself (p. 91 of its User's Guide):"
                    " set another one in its I/O MENU"
                ),
            )
        maker, model, serial, firmware, *_ = [*cls.identity_fields(reply), *[""] * 4]
        if (maker, model) != (MAKER, MODEL):
            return
        if serial != "0" or not _FIRMWARE.fullmatch(firmware):
            raise ToolError(
                f"it calls itself a {MODEL}, but doesn't give a 0 and three firmware"
                " numbers after that, as a real one does. It's probably a newer meter that"
                " was set to give that name, such as Keysight's 34461A",
                command="*IDN?",
                next_step=(
                    "if it's a 34461A, choose 34461A as its SCPI ID in the user settings at"
                    " its panel, and add it with the keysight34461a driver"
                ),
            )

    def check_identity(self, reply: str) -> Identity:
        self._behind = self._behind or len(self.identity_fields(reply)) != 4
        self._check_form(reply, self.unit.name)
        return super().check_identity(reply)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        cls._check_form(reply)
        return super().found_identity(reply)

    # As a call begins and ends

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        self._opened = True

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        if turning_off or ctx.remote_hold() != "taken_back":  # else nothing is sent
            if self._by_line:
                self._take(ctx)
            else:
                self._find_place(ctx)
        found = super().begin_write(ctx, turning_off=turning_off)
        if self._by_line:
            # untested: hp34401a-port-noise
            opened, self._opened = self._opened, False
            return [e for e in found if not (opened and _NOISE.fullmatch(e))]
        # An old reply leaves -410, and listening in vain -420 (p. 177). Neither is news.
        return [e for e in found if not e.startswith(("-410,", "-420,"))]

    def _take(self, ctx: SequenceContext) -> None:
        self._named = None
        with ctx.framing():
            ctx.send("remote")

    def _function(self, ctx: SequenceContext) -> str | None:
        self._named = None  # also if no answer comes
        self._named = super()._function(ctx)
        return self._named

    # untested: hp34401a-panel-unasked
    def hand_back(self, ctx: SequenceContext) -> None:
        """Over RS-232 it asks nothing. In local the meter may not answer, and would then
        count as absent, only because somebody pressed LOCAL. The port is Beamfind's alone,
        and in remote no other key works (p. 153). So either the meter is still in the
        function that it named last, or the panel is the user's already, where SYSTem:LOCal
        should change nothing. If the function isn't known, nothing goes out."""
        if not self._by_line:
            super().hand_back(ctx)
        elif not self._kept_remote:
            self._kept_remote = self._named not in self.functions
            ctx.record_remote("unknown")
            if not self._kept_remote:
                with ctx.framing():
                    ctx.send("local")
                ctx.record_remote("local")

    # untested: hp34401a-old-reply
    def _find_place(self, ctx: SequenceContext) -> None:
        """Ask for the version, and listen on until it comes. Where only the old reply was
        kept, nothing more comes, and it's asked once more."""
        with suppress(NothingHeard):
            for _ in range(OLD_MAX if self._behind else 0):
                ctx.listen(_OLD)
        self._behind = False
        reply, again = ctx.query("system.version"), True
        for _ in range(OLD_MAX):
            if self.version_form.fullmatch(reply.strip()):
                return
            try:
                reply = ctx.listen(_OLD).decode("latin-1")
            except NothingHeard:
                if not again:
                    break
                reply, again = ctx.query("system.version"), False
        ctx.poison(f"{reply!r} isn't an answer to SYSTem:VERSion?")

    # What its base asks for

    def _measure(self, ctx: SequenceContext, now: Settings, index: int) -> str:
        """A reading in the meter's whole form. One that lost its sign on the way would
        be another number."""
        reply = super()._measure(ctx, now, index)
        # untested: hp34401a-line-pause
        if self._by_line:  # it may have beeped, for a closed circuit, say
            self.sleep(_PAUSE_S)
        if not self.reading_form.fullmatch(reply.strip()):
            ctx.poison(f"{reply!r} isn't one reading")
        return reply

    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        """One math operation is on at a time (p. 63)."""
        state = _switch(ctx.query("math"))
        self._math = None if state is None else ""
        if state:
            self._math = _MATH.get(ctx.query("math.function").strip())
        if self._math is None:
            return {"scaling": None}
        if self._math not in ("dB", "dBm"):
            return {"scaling": "off"}
        self._against = _number(ctx.query(f"math.{self._math.lower()}"))
        waits = self._math == "dB" and self._is_0(self._against)
        return {"scaling": self._math, "scaling_waits": waits}

    def _null(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        if self._math != "null":
            return {"null": None if self._math is None else False}
        value = _number(ctx.query("math.null"))
        return {"null": True, "null_value": value, "null_waits": self._is_0(value)}

    @staticmethod
    def _is_0(value: float | None) -> bool | None:
        """Whether null or dB may still wait for its first reading (pp. 66 and 67)."""
        return None if value is None else value == 0

    @property
    def zero_step(self) -> str:
        """What to do about a null or dB that may wait for its first reading."""
        off = '"CALCulate:STATe OFF" with command_set'
        if self._math is None:
            return f"have the user look which math is on at the panel, or send {off}"
        loses = (
            "Readings are in volts then"
            if self._math == "dB"
            else "If the 0 is a real one, it takes nothing off, so that loses nothing"
        )
        local = "" if self._by_line else " press LOCAL and"
        return (
            f"call bench_release, then have the user{local} wait for a reading at"
            f" the panel, which becomes the stored value. It's 0 now. Or send {off}. {loses}"
        )

    def _settings(self, ctx: SequenceContext) -> Settings:
        now = super()._settings(ctx)
        # untested: hp34401a-either-answer
        if now.range == 1000 and now.function in ("VOLT:AC", "FREQ", "PER"):
            return now.model_copy(update={"range": _TOP_AC})
        return now

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        return {"amps_terminals": "3A"}  # the only ones

    def _reads_as(self, reply: str, sent: str | float) -> bool:
        # untested: hp34401a-either-answer
        if sent == _TOP_AC:
            return _number(reply) in (_TOP_AC, 1000)
        return super()._reads_as(reply, sent)

    def _state_notes(self, now: Settings) -> list[str]:
        if self._math is None:
            return [_UNREAD]
        if now.null:
            value = now.null_value
            value = "an unknown value" if value is None else f"{value:g}"
            waits = " It may still wait for its first one." if now.null_waits else ""
            return [f"Null is on: the meter takes {value} off each reading.{waits}"]
        if now.scaling != "off":
            against = "unknown" if self._against is None else f"{self._against:g}"
            what = "less a stored value of" if now.scaling == "dB" else "into"
            unit = "dBm" if now.scaling == "dB" else "ohms"
            given = (
                f"The meter gives readings in {now.scaling}, {what} {against} {unit}"
            )
            return [f"{given}, not in volts."]
        if self._math:
            what = {"min-max": "Min-max", "limits": "The limit test"}[self._math]
            return [f"{what} is on. It takes in each reading, and changes no number."]
        return []

    def _status(self, ctx: SequenceContext) -> StatusResult:
        result = super()._status(ctx)
        ctx.note(
            f"The bench file says of the amps jack: {self.unit.wiring['current']}. That"
            f" jack {self.jack_conducts}. Check the wiring."
        )
        interface = int((result.firmware or "0-0-0").split("-")[1])
        note, link, first = "08", "a GPIB", 2
        if self._by_line:
            note, link, first = "07", "an RS-232", 3
        if first <= interface <= 4:
            ctx.note(
                f"Its interface firmware is {interface}. HP's service note 34401A-{note} is"
                f" said to name {link} fault in {first} to 4, so replies may go missing."
            )
        return result.model_copy(update={"serial": None})  # it's always 0

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, terminals, range, trigger, null and dB, and show
        Beamfind's last reading. It starts no measurement.
        Like every call, it puts the meter in remote, where the display stands still and
        may show an old value. Over GPIB only the LOCAL key at its panel gives the panel
        back. Over RS-232 Beamfind does as each call ends, but not while a session holds the
        meter.
        The meter can't say where the leads are. Check the wiring with the user. Null means
        unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "settled" (DC volts, DC current and ohms only) looks for
        three readings within three steps of the meter's resolution on one range. "burst" takes
        count fresh readings, with statistics. Both use timeout_s within a 60-second call.
        "latest" is refused, since the meter can't be asked for its last reading: the
        status tool has Beamfind's.
        If the function can't be read, nothing is measured. Nor is it if the meter waits for a
        trigger or has a null that may wait for its first reading.
        Resistance, continuity and diode tests pass up to about 1 mA through the circuit.
        A reading isn't given if the settings changed while it was taken.
        Each measurement gives a 5 V pulse at the rear VM Comp connector, as the panel's
        own ones do.
        Over GPIB the meter then stays in remote until the user presses its LOCAL key.
        Over RS-232 Beamfind gives the panel back, but not while a session holds the meter.
        Check validity, partial, reason and notes before using a value."""
        return await self._take_reading(call, args)

    async def _take_reading(self, call: CallContext, args: ReadArgs) -> ReadResult:
        if args.mode == "latest":
            unit = self.unit.name
            raise ToolError(
                "This meter can't be asked for its last reading, so nothing was sent.",
                unit=unit,
                next_step=(
                    f"{unit}_status has Beamfind's last reading, and {unit}_read with mode"
                    ' "fresh" takes a new one'
                ),
            )
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: HPMeasureArgs) -> MeasureResult:
        """Set what you give of function, range, speed and trigger, read each back, and then
        take count new readings. The settings stay. With count 0 it only sets. If a setting
        didn't take, the call stops, says why and gives no reading.
        Check the wiring first. Resistance, continuity and diode tests pass up to about
        1 mA through the circuit, depending on the range.
        Before hazardous voltages, go through the meter's input limits with the user: at
        most 1000 V DC or 750 V AC from HI to LO, 500 V peak from LO to earth, and on the
        mains 300 V AC, only at an outlet. No range is a permission.
        Current goes through the amps jack (I), in series: at most 3 A, from no more than
        250 V. A lead left there probably shorts what it touches in every function. A change
        into, within or out of current can open that circuit. If something is connected
        there, ask the user first.
        Each function keeps its own range and speed. A change of function switches null, dB
        and the other math off and clears their values.
        Check stopped, validity, partial, reason and notes before using a value."""
        return await self._submit(
            call,
            "measure",
            lambda ctx: self._set_and_read(ctx, args, call.app.wall),
        )
