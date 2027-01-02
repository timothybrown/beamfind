"""Keithley's 2000 multimeter behind a network adapter or on a serial cable, from its manual.

The pages are those of the User's Manual (2000-900-01 Rev. F). The 2010 and the 2015 aren't
supported: their manuals have more functions and ranges, and the 2015 an output.

**Current goes through the AMPS jack, which works only with INPUTS at the front** (p. 2-22).
At the rear no reading in current is taken, since it could only be 0. One relay picks the
shunt that the circuit there runs through (p. 2-15 of the Repair Manual, 2000-902-01 Rev. B),
so the result of a change in current says that it may have opened the circuit.

**From the factory the meter measures all the time, by itself** (p. 2-14), and so any reading
may be older than the call. ``READ?`` gives an error then, and maybe an old one (p. 5-5), so
it's never sent. ``DATA:FRESh?`` gives no reading twice and waits for the next one (p. 5-38 of
the 2010's manual, and p. 5-4 here, which only names it). The first one can still have been
there before the call, and the second one under way. A moving filter holds as many old ones
as it averages, 10 from the factory (p. 2-15). ``_fresh`` throws all of those away.

**Over RS-232 the panel stays in use** (p. 5-67), so there's nothing to take or give back. The
meter acts on a line at its CR, and the user sets how its replies end (p. 4-7).

**A scanner card's relays are the user's.** No command that could move one is in the catalog.
While a scan is on, only the status works, and while a channel is closed, the function stays:
4-wire ohms closes the channel's partner too (p. 3-24)."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field

from beamfind.catalog.model import Form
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
from beamfind.meter.readings import ConfigurationChanged
from beamfind.meter.types import (
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
)
from beamfind.sim.keithley2000 import SimLine2000, sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Vxi11, kind_of
from beamfind.transports.serial import LineFraming
from beamfind.workers import SequenceContext

MAKER, MODEL = "KEITHLEY INSTRUMENTS INC.", "2000"
# A reading, alone or with the unit and the channel that FORMat can add (p. 5-28).
_READING = re.compile(
    r"([+-]?\d(?:\.\d+)?E[+-]?\d+)([A-Z]*?)(?:4W)?(?:, *\d+[A-Z]*)?", re.IGNORECASE
)
# untested: k2000-other-language
_NO_NAME = re.compile(r"[A-Z]{0,4} *[+-]?\d+\.\d", re.IGNORECASE)
_LANGUAGE = (
    "call this again. If that goes on, this looks like a Keithley 2000 in another language."
    " Press SHIFT, GPIB, ENTER twice, and choose LANG: SCPI"
)
_BAUDS = (1200, 2400, 4800, 9600, 19200)  # p. 4-6
_SLOW = (300, 600)  # the meter has these too, but a call would run out of time
_NOT_KNOWN = (
    "If only readings fail, and the next result has error -113, this meter doesn't know the"
    " command for a new reading. Then Beamfind can't read it: please report that"
)
# untested: k2000-cable
CHECK_THE_LINE = (
    "check that the meter is on, and that the cable is straight, not a null modem. If replies"
    " come garbled, use one with only pins 2, 3 and 5. At the meter, SHIFT, RS232 has to show"
    f" RS232: ON, the bench file's baud rate and TX TERM: LF. {_NOT_KNOWN}"
)
_AC_VOLTS = (0.1, 1.0, 10.0, 100.0, 750.0)
# untested: k2000-top-range
_TOPS = (750.0, 757.5)  # the highest AC range, as pp. A-3 and 5-12 have it

# Chosen here, in seconds: what's kept of the call for the settings after a reading, which
# take 8 at 1200 baud. A third of the rest, for one answer of a repeating filter, is within
# the 20 s that the catalog gives it.
_KEPT_S = 10.0


class K2000Settings(Settings):
    continuous: bool | None = Field(None, description="Whether it measures by itself")
    hold: bool | None = None
    filter: Literal["off", "moving", "repeating"] | None = None
    filter_count: float | None = Field(
        None, description="How many readings it averages"
    )
    scan: Literal["off", "internal", "external"] | None = None


class K2000Status(StatusResult):
    settings: K2000Settings


class K2000MeasureResult(MeasureResult):
    before: K2000Settings
    after: K2000Settings


class K2000MeasureArgs(MeasureArgs):
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", or 0.1, 1, 10, 100 or 1000 V for DC volts, with 750 V as the highest'
            " for AC volts, 0.01, 0.1, 1 or 3 A for DC current, 1 or 3 A for AC current, or"
            " 100 to 1e8 ohms in decades"
        ),
    )
    nplc: float | None = Field(
        default=None,
        description="Power line cycles for DC volts, DC current and ohms: 0.01, 0.1, 1 or"
        " 10",
    )
    trigger: Literal["immediate"] | None = Field(
        default=None,
        description="Measure all the time, with the meter's own delay and hold off",
    )


class Keithley2000(ScpiMultimeter):
    model = "keithley2000"
    display = "vfd matrix green"
    models = (
        MeterModelRow(
            idn_maker=MAKER,
            idn_model=MODEL,
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="keithley2000",
            from_manual=True,
        ),
    )
    vid = None
    # untested: k2000-cable
    reached_by = (
        Vxi11(behind_adapter=True, untried=True),
        Serial(LineTransport, untried=True),
    )
    allow_usb_port = True  # many cables have no serial number
    line_framing = LineFraming(line_ending=b"\r", prompts=(), clear_byte=None)
    catalog_file = "keithley2000.json"
    bench_sheet = "meter-2000"
    family_label = "Keithley 2000"
    checked_text = None
    untested_sentence = "Check the first readings against another meter."
    # untested: k2000-fresh
    unsure = "whether it takes the command that asks for a new reading: its manual only names it"
    absent_next_step = (
        "check that the meter and the adapter are on, that the GPIB cable is in, and that"
        f" the meter has the address in the bench file's link: SHIFT, GPIB shows it. The"
        f" LOCAL key gives its panel back. {_NOT_KNOWN}"
    )
    local_key = "LOCAL"
    identity_sequence = IdentitySequence(again_if_silent=True)
    wiring_keys = frozenset({"volts", "current", "vm_comp"})

    functions: ClassVar[Mapping[str, Function]] = {
        **{name: FUNCTIONS[name] for name in ("VOLT", "RES", "FRES", "CONT", "DIOD")},
        "VOLT:AC": replace(FUNCTIONS["VOLT:AC"], takes=_AC_VOLTS),
        # Their voltage range is never automatic (p. 5-48), and set with command_set.
        "FREQ": replace(FUNCTIONS["FREQ"], ranges=None, takes=()),
        "PER": replace(FUNCTIONS["PER"], ranges=None, takes=()),
        "TEMP": FUNCTIONS["TEMP"],
        # untested: k2000-current
        **amps((0.01, 0.1, 1.0, 3.0), (1.0, 3.0)),  # pp. A-2 and A-3
    }
    spelled: ClassVar[Mapping[str, str]] = {"VOLT": "VOLT:DC", "CURR": "CURR:DC"}
    resolution: ClassVar[Mapping[float, float | None]] = {  # pp. A-2 and A-3
        0.01: 1e-4,
        0.1: 1e-5,
        1.0: 1e-6,
        10.0: 1e-6,
    }
    gates = ()  # p. 5-40
    sides: ClassVar[Mapping[str, str]] = {"1": "front", "0": "rear"}  # p. 5-62
    immediate = (
        ("trigger.source", "IMM"),
        ("sample.count", 1),
        ("trigger.delay.auto", "ON"),
        ("hold", "OFF"),
        ("continuous", "ON"),
    )
    settings_type, status_type = K2000Settings, K2000Status
    measured_type = K2000MeasureResult
    gives_back = False  # p. 4-18
    not_given_back = (
        "The meter's panel stays in remote until its LOCAL key is pressed. It goes on"
        " measuring."
    )
    last_reading_step = "status has Beamfind's last reading"
    diode_open = (  # p. A-2
        "3 V across the diode test at 1 mA, as with some blue LEDs, or 10 V with less"
        " current"
    )
    pulse, pulse_from = "TTL", "TRIGGER LINK connector"  # p. 3-12
    # By a circuit diagram that owners drew.
    # untested: k2000-amps-jack
    jack_conducts = "probably conducts to the front LO in every function"

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._by_line = kind_of(unit, type(self)) == "serial"
        if self._by_line:
            self.gives_back, self.absent_next_step = True, CHECK_THE_LINE
            self.not_given_back = "Over RS-232 the meter's panel stays in use."
        self._card: bool | None = None  # None until it's asked on this connection
        self._each_s = 0.0  # about how long one measurement takes, at the most
        self._against: float | None = None  # the volts of 0 dB, or dBm's ohms
        self._math = False  # whether the panel shows a number of its own

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway | SimLine2000:
        if kind_of(unit, Keithley2000) == "serial":
            return SimLine2000(clock, Keithley2000.line_settings_for(unit))
        assert unit.link is not None and unit.gateway_serial is not None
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
        frame = fields["data_bits"], fields["parity"], fields["stop_bits"]
        if fields["baud"] in _BAUDS and frame == (8, "none", 1):
            return None
        if fields["baud"] in _SLOW:
            return (
                f"{fields['baud']} baud is too slow for Beamfind's calls. Have the user set"
                " 9600 with SHIFT, RS232 at the meter, and give baud 9600"
            )
        return (
            "this meter takes 1200, 2400, 4800, 9600 or 19200 baud, and always 8 data bits,"
            " no parity and 1 stop bit. SHIFT, RS232 at the meter shows the baud rate"
        )

    def _give_back(self, ctx: SequenceContext) -> None:
        if self._by_line:  # it never left the user
            ctx.record_remote("local")
        elif self.not_given_back in ctx.unit.connection_notes:  # this result has it
            self._kept_remote = True
            ctx.record_remote("unknown")
        else:
            super()._give_back(ctx)

    # Who it is

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """The meter says "MODEL 2000" (p. 4-43)."""
        return [f.removeprefix("MODEL ") for f in super().identity_fields(reply)]

    @classmethod
    def _check_form(cls, reply: str, unit: str | None = None) -> None:
        if _NO_NAME.match(reply.strip()):
            raise NotAName(
                f"its answer to *IDN? was a reading, {reply.strip()}",
                unit=unit,
                command="*IDN?",
                next_step=_LANGUAGE,
            )

    def check_identity(self, reply: str) -> Identity:
        self._check_form(reply, self.unit.name)
        return super().check_identity(reply)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        cls._check_form(reply)
        return super().found_identity(reply)

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        self._card = None

    def connection_notes(self, identity: Identity) -> list[str]:
        """``*IDN?`` alone has put it in remote, and no call may follow."""
        return [] if self._by_line else [self.not_given_back]

    # What its base asks for

    def _settings(self, ctx: SequenceContext) -> Settings:
        now = super()._settings(ctx)
        name = now.function or ""
        more: dict[str, Any] = {
            "continuous": _switch(ctx.query("continuous")),
            "hold": _switch(ctx.query("hold")),
            "scan": self._scan(ctx),
        }
        self._math = _switch(ctx.query("math")) is not False
        if now.range == _TOPS[1]:
            more["range"] = _TOPS[0]
        if name in ("FREQ", "PER"):
            more["range"] = _number(ctx.query(f"{self.functions[name].null}.range"))
        if name in self.functions:
            more |= self._filter(ctx, self.functions[name], name)
            self._each_s = self._takes(ctx, now)
        return now.model_copy(update=more)

    def _filter(self, ctx: SequenceContext, kind: Function, name: str) -> dict:
        """None in these four functions (p. 3-4)."""
        on = name not in ("FREQ", "PER", "CONT", "DIOD") and _switch(
            ctx.query(f"{kind.null}.filter")
        )
        if not on:
            return {"filter": "off" if on is False else None}
        kinds = {"MOV": "moving", "REP": "repeating"}
        said = ctx.query(f"{kind.null}.filter.type").strip()[:3].upper()
        count = _number(ctx.query(f"{kind.null}.filter.count"))
        return {"filter": kinds.get(said) if count else None, "filter_count": count}

    def _takes(self, ctx: SequenceContext, now: Settings) -> float:
        """Rather too long. The manual has the times without autozero (pp. A-2 and A-4), and
        the delays on p. 3-9."""
        name = now.function
        delay = 0.0 if now.auto_delay else now.delay_s or 0.0
        if name in ("VOLT:AC", "CURR:AC"):
            kind = self.functions[name]
            lowest = _number(ctx.query(f"{kind.ranges}.bandwidth")) or 0
            return delay + (2.0 if lowest < 30 else 0.8 if lowest < 300 else 0.5)
        if name in ("FREQ", "PER"):
            gate = _number(ctx.query(f"{self.functions[name].null}.gate"))
            return delay + (gate or 1.0) + 0.5
        cycles = now.nplc or 1.0
        if name == "TEMP":
            cycles = _number(ctx.query("temperature.nplc")) or 10.0
        high = now.range or 0  # ohms wait longer there
        slow = 0.3 if high > 1e6 else 0.12 if high == 1e6 else 0.03
        return delay + 3 * cycles / 50 + slow

    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        """dB and dBm are units of volts here (pp. 5-74 and 5-75)."""
        volts = {"VOLT": "voltage.dc", "VOLT:AC": "voltage.ac"}
        kind = volts.get(self._own_name(self._answer.strip('"')))
        if kind is None:
            return {"scaling": "off"}
        unit = ctx.query(f"{kind}.unit").strip()
        given = {"V": "off", "DB": "dB", "DBM": "dBm"}.get(unit)
        if given in ("dB", "dBm"):
            self._against = _number(ctx.query(f"{kind}.{unit.lower()}"))
        return {"scaling": given, "scaling_waits": False}

    def _null(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        """Rel, which never waits for a first reading (p. 5-43)."""
        on = _switch(ctx.query(f"{kind.null}.null")) if kind.null else False
        value = _number(ctx.query(f"{kind.null}.null.value")) if on else None
        return {"null": on, "null_value": value, "null_waits": False}

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        return {"amps_terminals": "3A"}  # the only ones

    def _no_jack(self, now: Settings) -> str | None:
        if now.terminals != "front":
            where = now.terminals or "unknown"
            return f"the AMPS jack works only at the front, and INPUTS is {where}"
        return None

    def _reads_as(self, reply: str, sent: str | float) -> bool:
        if sent == _TOPS[0]:
            return _number(reply) in _TOPS
        return super()._reads_as(reply, sent)

    # A new reading

    def _waits(self, now: Settings) -> list[str]:
        assert isinstance(now, K2000Settings)
        waits = []
        for value, wanted, what in (
            (now.continuous, True, "continuous triggering"),
            (now.hold, False, "hold"),
        ):
            if value is not wanted:
                state = {True: "on", False: "off", None: "unknown"}[value]
                waits.append(f"{what} is {state}")
        # How often it's triggered doesn't matter while it begins again by itself.
        once = now.model_copy(update={"trigger_count": 1, "samples": 1})
        return waits + super()._waits(once)

    # untested: k2000-filter-count
    def _counts(self, now: Settings) -> tuple[int, int]:
        """How many readings may hold something from before the call, and how many
        measurements each reading takes. The old ones are one that nobody has asked for yet,
        the one under way, and with a moving filter as many again as it averages, but for
        one. A filter that couldn't be read counts as the longest of both kinds."""
        assert isinstance(now, K2000Settings)
        count = 1 if now.filter == "off" else int(now.filter_count or 100)
        old = 1 if now.filter == "repeating" else count
        return old + 1, 1 if now.filter == "moving" else count

    def _check_ready(self, now: Settings) -> None:
        assert isinstance(now, K2000Settings)
        self._no_scan(now.scan)
        super()._check_ready(now)

    def _check_time(self, ctx: SequenceContext, now: Settings) -> None:
        old, each = self._counts(now)
        whole = each * self._each_s * (old + 1)
        if whole > ctx.remaining_s() - _KEPT_S:
            raise ToolError(
                f"Beamfind asked for no reading: with the filter ({now.filter or 'unknown'},"
                f" {now.filter_count or '?'}) and the speed as they are, a new one could take"
                f" about {whole:.0f} s, which is too long for a call.",
                unit=self.unit.name,
                next_step=(
                    "ask the user, then average fewer readings or switch the filter off"
                    " with command_set (command_search with AVERage finds it), or choose"
                    " a faster speed"
                ),
            )

    def _fresh(self, ctx: SequenceContext, now: Settings, index: int) -> str:
        if index == 1:
            self._check_time(ctx, now)
        for _ in range(self._counts(now)[0] if index == 1 else 0):
            ctx.query("fresh")
            ctx.check_cancelled()
        reply = ctx.query("fresh")
        match = _READING.fullmatch(reply.strip())
        if match is None:
            ctx.poison(f"{reply!r} isn't one reading")
        unit = match[2].upper()
        if unit and unit not in now.gives():
            raise ConfigurationChanged(
                f"The meter gave a reading in {unit}, and its function has {now.unit}."
            )
        return match[1]

    def read_sample(self, ctx: SequenceContext, *args: Any) -> list[Reading]:
        """It goes on measuring, so an automatic range may have moved behind the reading, or
        for it alone, if it's more than 120% of the range (p. 3-3). Then nobody knows the
        reading's own."""
        before = self._seen
        [reading] = super().read_sample(ctx, *args)
        moved = before and self._seen and before.range != self._seen.range
        top = reading.range if reading.modifiers == 0 else None  # else rel is in it
        if moved or top and abs(reading.value or 0) > 1.2 * top:
            unknown = dict.fromkeys(("range", "range_code", "resolution"))
            reading = reading.model_copy(update=unknown)
        return [reading]

    # The scanner card

    def _scan(self, ctx: SequenceContext) -> str | None:
        said = ctx.query("scan").strip()[:3].upper()
        return {"NON": "off", "INT": "internal", "EXT": "external"}.get(said)

    def _no_scan(self, scan: str | None) -> None:
        if scan != "off":
            raise ToolError(
                f"The meter's scan setting is {scan or 'unknown'}. In a scan each step"
                " switches a relay, and a reading can be any channel's. So Beamfind gives"
                " only its status then.",
                unit=self.unit.name,
                next_step=(
                    "have the user end the scan at the meter with SHIFT, HALT, then call"
                    " this again"
                ),
            )

    def _guard(self, ctx: SequenceContext, *, begun: bool) -> str:
        """Somebody may have started a scan since the call began. The function is asked
        last, right before what goes out."""
        self._no_scan(self._scan(ctx))
        return super()._guard(ctx, begun=begun)

    # untested: k2000-card-partner
    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        if form.wire == "FUNCtion" and (closed := self._closed(ctx)) is not None:
            raise ToolError(
                "Beamfind doesn't change the function while the scanner card has a channel"
                f" closed, or may have one (the meter gave {closed!r}): that could switch the"
                " channel's partner too, whatever is wired there.",
                unit=self.unit.name,
                next_step=(
                    "leave function out if it's the right one already. Otherwise have the"
                    " user press OPEN at the meter when the circuit can take it"
                ),
            )
        super().before_write(ctx, form)

    def _closed(self, ctx: SequenceContext) -> str | None:
        """What the meter says of the card's closed channels, or None if that's exactly how
        it says that there are none. 11 is the relay that chooses between two and four
        wires (p. 5-34)."""
        if self._card is None:
            self._card = ctx.query("card").strip() != "0"
        if not self._card:
            return None
        said = ctx.query("channels").strip()
        return None if said in ("(@)", "(@11)") else said

    # What a result says about its number

    def _state_notes(self, now: Settings) -> list[str]:
        assert isinstance(now, K2000Settings)
        notes = []
        if now.scan != "off":
            notes.append(
                f"The scan setting is {now.scan or 'unknown'}, so Beamfind takes no reading"
                " and sends no setting."
            )
        if now.filter is None:
            notes.append("Beamfind couldn't read what the meter's filter does.")
        elif now.filter != "off":
            count = f"{now.filter_count or 0:g}"
            which = f"the last {count}" if now.filter == "moving" else f"{count} new"
            notes.append(f"The filter is on: it averages {which} measurements.")
        if now.null:
            value = "?" if now.null_value is None else f"{now.null_value:g}"
            notes.append(f"Rel is on: the meter takes {value} off each reading.")
        if now.scaling in ("dB", "dBm"):
            what = "volts" if now.scaling == "dB" else "ohms"
            against = "an unknown value" if self._against is None else self._against
            notes.append(
                f"The meter gives readings in {now.scaling}, against {against} {what}, not"
                " in volts."
            )
        if self._math:
            notes.append(
                "mX+b or percent is on, so the meter's display shows another number than"
                " Beamfind's."
            )
        if now.null is None or now.scaling is None:
            notes.append(_UNREAD)
        return notes

    def _status(self, ctx: SequenceContext) -> StatusResult:
        result = super()._status(ctx)
        ctx.note(
            f"The bench file says of the amps jack: {self.unit.wiring['current']}. That"
            f" jack {self.jack_conducts}. Check the wiring."
        )
        if (closed := self._closed(ctx)) is not None:
            ctx.note(f"The scanner card has channels closed, or may have: {closed!r}.")
        return result

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> K2000Status:
        """Read the meter's function, terminals, range, trigger, filter, rel, dB and scan, and
        show Beamfind's last reading. It works during a scan too, and changes nothing.
        Like every call over GPIB, it puts the meter in remote until the user presses its
        LOCAL key. It goes on measuring. Over RS-232 the panel stays in use.
        The meter can't say where the leads are. Check the wiring with the user. Null means
        unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" gives one that began after this call. The meter measures all the time, so
        Beamfind first throws away what may be older, also in its filter, which can take
        some seconds. "settled" (DC volts, DC current and ohms only) looks for three readings
        within three steps of the meter's resolution on one range. "burst" takes count readings,
        with statistics. Both use timeout_s within a 60-second call.
        "latest" is refused, since that reading's age isn't known: the status tool has
        Beamfind's last one.
        During a scan, or if the function can't be read, nothing is read. Nor is it if the
        meter waits for a trigger or hold is on, or in current with INPUTS at the rear.
        Resistance, continuity and diode tests pass up to about 1 mA through the circuit.
        A reading isn't given if the settings changed while it was taken.
        Check validity, partial, reason and notes before using a value."""
        if args.mode == "latest":
            unit = self.unit.name
            raise ToolError(
                "Beamfind doesn't ask this meter for its latest reading, since its age isn't"
                " known. Nothing was sent.",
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
    async def measure(
        self, call: CallContext, args: K2000MeasureArgs
    ) -> K2000MeasureResult:
        """Set what you give of function, range, speed and trigger, read each back, and then
        take count new readings. The settings stay. With count 0 it only sets. If a setting
        didn't take, the call stops, says why and gives no reading.
        Check the wiring first. Resistance, continuity and diode tests pass up to about
        1 mA through the circuit, depending on the range.
        Before hazardous voltages, go through the meter's input limits with the user: at
        most 1000 V peak from HI to LO, 750 V RMS in AC, with at most 400 V DC in an AC
        range, and 500 V peak from LO to earth. No range is a permission.
        Current goes through the AMPS jack at the front, in series: at most 3 A, from no
        more than 250 V. A lead left there probably shorts what it touches in every function.
        A change into, within or out of current can open that circuit. If something is
        connected there, ask the user first.
        It refuses every change during a scan. While a channel of a scanner card is closed,
        it changes no function. The user does those things at the panel.
        Each function keeps its own range, speed, filter and rel. Frequency has a voltage
        range that's never automatic, 10 V from the factory: command_set changes it.
        Check stopped, validity, partial, reason and notes before using a value."""
        return await self._submit(
            call,
            "measure",
            lambda ctx: self._set_and_read(ctx, args, call.app.wall),
        )
