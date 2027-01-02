"""HP's 3457A multimeter, behind a network adapter.

It was written from the *Operating Manual* 03457-90003 (May 1986), whose printed pages are
given here.

**It says who it is** (``ID?``, p. 3-58), but it marks the end of a message only by its line
feed, since its END is off after power-on (p. 4-51). So the link reads up to that
(``Vxi11.ends_at_lf``).

**It never says its function.** No question asks for it, so ``measure`` always takes one, and
what ``read`` gives has no unit.

**``measure`` orders each reading** (``_order``, ``read_sample``):

1. the trigger on hold, before any other question. While the meter measures by itself, each
   reading takes the place of what's in the output buffer, an answer too (p. 3-29);
2. every setting. The input buffer goes off first, or nobody would know when the rest is done
   (p. 4-66);
3. the trigger event SYN, and before each further reading the function once more, since
   somebody may have chosen another at the panel;
4. all that can be asked has to be as it was ordered, and no error may stand (``_wrong``);
5. the request. In SYN it's the request that starts the measurement, once the output buffer
   and the memory are out of the way (p. 3-42), and any command empties that buffer (p. 3-29).
   So nothing old can come;
6. the range that autorange took, and whether math came on meanwhile.

What's left is a function chosen at the panel within one reading.

``read`` and ``status`` send no setting, so they can't hold the meter. An answer counts only if the
question can have it and it doesn't look like a reading, or if this meter's answers all do. It
is asked for again a few times (``_ask``). At its fastest settings the
meter answers neither.

**With readings in its memory, a request takes one from there,** and it's gone (p. 3-37). ``measure``
switches the memory off, which keeps them (p. 4-79). ``read`` sends no setting, so then it reads
nothing.

**The calibration, the stored settings and the relays of a card are never touched:** the catalog
closes their commands. A card's scan list goes on by itself with each measurement (p. 4-131), so
with one Beamfind gives only the status.
"""

import re
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    NOT_REPORTED,
    CallContext,
    Identity,
    IdentitySequence,
    NotAName,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter import adapter
from beamfind.meter.driver import AT_THE_REAR, Multimeter
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    NEW_READINGS,
    MeterModelRow,
    Reading,
    ReadResult,
    SetAndReadResult,
    StatusArgs,
    new_readings,
    none_read,
    shown,
)
from beamfind.sim.hp3457a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import (
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Vxi11
from beamfind.workers import SequenceContext


class _Function(NamedTuple):
    """Its catalog entry, its unit and its ranges (p. 4-62)."""

    entry: str
    unit: Literal["V", "A", "ohm", "Hz", "s"]
    ranges: tuple[float, ...]


_VOLTS = (0.03, 0.3, 3.0, 30.0, 300.0)
_AC_AMPS = (0.03, 0.3, 1.0)
_OHMS = (30.0, 300.0, 3e3, 3e4, 3e5, 3e6, 3e7, 3e9)
_FUNCTIONS = {
    "dc_volts": _Function("function.dc_volts", "V", _VOLTS),
    "ac_volts": _Function("function.ac_volts", "V", _VOLTS),
    "ac_dc_volts": _Function("function.ac_dc_volts", "V", _VOLTS),
    "ohms_2w": _Function("function.ohms_2w", "ohm", _OHMS),
    "ohms_4w": _Function("function.ohms_4w", "ohm", _OHMS),
    "dc_current": _Function("function.dc_current", "A", (3e-4, 3e-3, 0.03, 0.3, 1.5)),
    "ac_current": _Function("function.ac_current", "A", _AC_AMPS),
    "ac_dc_current": _Function("function.ac_dc_current", "A", _AC_AMPS),
    "frequency": _Function("function.frequency", "Hz", _VOLTS),
    "period": _Function("function.period", "s", _VOLTS),
}
_COUNTS = ("frequency", "period")
_PERIODS = (0.0005, 0.005, 0.1, 1.0, 10.0, 100.0)  # of the mains (p. 4-88)
AUTO, SYN = 1, 5  # what TRIG? and TARM? say (p. 4-161)
FRONT, NOTHING = 1, 0  # and TERM? (p. 4-154)
OVERLOAD = 1e38  # p. 2-35

_READING = re.compile(rb"([ +-]\d\.\d{7}E[+-]\d\d)\r")  # p. 3-29
# Some HP meters have a space for the plus, so one is taken here too.
# untested: hp3457a-answers
_NUMBER = re.compile(r"[+-]?\d+(?:\.\d*)?(?:E[+-]?\d+)?")

_LIKE_A_READING = re.compile(r"[+-]?\d\.\d{7}E[+-]\d\d")  # stripped

# Builder's numbers: what a reading's wait begins with, and how much later than asked the
# adapter may give one up, since the meter holds the bus until it has it (p. 3-42).
# untested: hp3457a-times
FIRST_S, LATE_S = 3.0, 30.0

# untested: hp3457a-answers-replaced
TRIES = 5  # for a question whose answer a reading can replace


class TooFast(ToolError):
    """What came was no answer to the question, each time."""


def _whole(most: float) -> Callable[[tuple[float, ...]], bool]:
    return lambda said: (
        len(said) == 1 and said[0] == int(said[0]) and 0 <= said[0] <= most
    )


def _one_of(*choices: float) -> Callable[[tuple[float, ...]], bool]:
    return lambda said: len(said) == 1 and said[0] in choices


TROUBLE = {  # by bit of the error register (p. 4-52)
    1: "The meter reports a hardware error. AUXERR? at its panel tells which, and clears it"
    " (p. 3-56).",
    2: "The meter reports an error in a calibration.",
    4: "The meter reports that it was triggered too fast.",
}
ERRORS = {
    8: "a syntax error",
    16: "it doesn't know a command",
    32: "it doesn't know a value",
    64: "a value is out of its range",
    128: "a value is missing",
    256: "it left out a value",
}
# untested: hp3457a-calibration-bits
CALIBRATION = {
    512: "The meter says that it isn't calibrated, or that its calibration is bad, so its"
    " readings may be wrong.",
    1024: "The meter says that it needs its autocal, so its readings may be less exact. The"
    " user can start that at the panel, with every lead off.",
}
MATHS = {  # p. 4-77
    3: "CTHRM", 4: "DB", 5: "DBM", 6: "FILTER", 8: "FTHRM", 9: "NULL", 10: "PERC",
    11: "PFAIL", 12: "RMS", 13: "SCALE", 14: "STAT",
}  # fmt: skip
_EVENTS = {1: "AUTO", 2: "EXT", 4: "HOLD", 5: "SYN"}
_FEW, _ON = _whole(1e4), _one_of(0, 1)
# What each question can have for an answer (the pages of chapter 4 that the catalog names).
_ANSWERS = {
    "system.error": _whole(2047),
    "input.terminals": _one_of(0, 1, 2),
    "input.card": _one_of(0, 44491, 44492),
    "input.scan_list": _FEW,
    "memory.count": _FEW,
    "trigger.event": _one_of(*_EVENTS),
    "trigger.arm": _one_of(*_EVENTS),
    "trigger.readings": lambda said: len(said) == 2 and said[1] in (1, 2, 5, 6),
    "math": lambda said: len(said) == 2 and {*said} <= {0, *MATHS},
    "speed.plc": _one_of(0, *_PERIODS),
    "autozero": _ON,
    "fixed_input": _ON,
    "offset_compensation": _ON,
    "range": _one_of(*(r for f in _FUNCTIONS.values() for r in f.ranges)),
}
NO_UNIT = (
    "No unit: the meter can't say its function. Ask the user what its display shows."
)
HOLD_IT = "have the user press LOCAL, and then TRIG HOLD"
TO_THE_PANEL = "press LOCAL, and then TRIG AUTO"
STANDS_STILL = (
    "Beamfind couldn't make sure that the meter measures by itself again, so its display may"
    f" stand still. The user can {TO_THE_PANEL}."
)
LOST = (
    "A reading took the place of the meter's answer about its errors, and asking clears them."
    " So an error, or a warning about its calibration, may have been lost."
)
KEPT = (
    "The meter's memory has {} readings, which stay there. If it was still recording, it isn't"
    " now. MEM CONT at the panel goes on with it. MEM FIFO or MEM LIFO would erase them."
)
SCANS = (
    "A card in the meter has a list of channels to scan. Each measurement could switch its"
    " relays, so Beamfind gives only the status."
)
OPEN = (
    "The meter has all its terminals switched off (TERM OPEN), so it measures nothing."
)
HANDS_OFF = "have the user leave its panel alone during the call, then call again"
CHECK = (
    "have the user check that it's on, that its cable is in, and that its address is the one"
    " in the bench file's link"
)


class Settings(BaseModel):
    """What the meter says is set. It can't say its function."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    range: float = Field(description="The one in use, also in autorange")
    line_periods: float = Field(description="Of the mains, for each measurement")
    autozero: bool
    fixed_input: bool = Field(
        description="10 megohms across the input in every DC range"
    )
    offset_compensation: bool
    math: list[str] = Field(description="What changes its readings, if anything")
    trigger: str
    stored_readings: int = Field(description="How many are in its own memory")
    terminals: Literal["front", "rear", "none"]


class HPReading(Reading):
    terminals: Literal["front", "rear"]


class ReadArgs(ToolInput):
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")


class HPReadResult(ReadResult):
    readings: list[HPReading]


class MeasureArgs(ToolInput):
    function: Literal[*_FUNCTIONS] = Field(
        description="Always needed, since the meter can't say which one it's in"
    )
    range: Literal["auto"] | float = Field(
        default="auto",
        description='"auto", or 0.03, 0.3, 3, 30 or 300 V; 0.0003, 0.003, 0.03, 0.3 or 1.5 A DC;'
        " 0.03, 0.3 or 1 A AC; 30 to 3e7 ohms in decades, or 3e9. For frequency and period"
        " it's the signal's size, in V or A",
    )
    signal: Literal["volts", "current"] = Field(
        default="volts", description="What frequency and period are taken from"
    )
    line_periods: float | None = Field(
        default=None,
        description="Periods of the mains for each measurement: 0.0005 (3.5 digits), 0.005,"
        " 0.1, 1 (6.5 digits), 10 or 100. More are slower and quieter. Left out, it stays",
    )
    autozero: StrictBool | None = Field(
        default=None,
        description="False: twice as fast, and less exact as the meter warms up or cools."
        " Left out, it stays",
    )
    lowest_hz: Literal[20, 400] = Field(
        default=20,
        description="AC, frequency and period: 400 is faster, for signals from 400 Hz on",
    )
    count: int = Field(default=1, strict=True, ge=0, description=NEW_READINGS)


class MeasureResult(SetAndReadResult):
    readings: list[HPReading]


class StatusResult(adapter.StatusResult):
    settings: Settings
    card: Literal["44491A", "44492A"] | None = Field(description="In its rear slot")
    last_reading: HPReading | None

    def summary(self) -> str:
        now = self.settings
        math = f", math {' and '.join(now.math)}" if now.math else ""
        text = (
            f"Range {shown(now.range)}, {now.line_periods:g} line periods, autozero"
            f" {'on' if now.autozero else 'off'}{math}, trigger {now.trigger},"
            f" {now.terminals} terminals. It can't say its function."
        )
        return self._summary(f"{text} {super().summary()}")


class _Order(NamedTuple):
    """What ``measure`` asked for."""

    function: str
    unit: str  # of the range, which in frequency and period is the signal's
    range: float | None  # None for autorange
    begin: tuple[tuple[str, dict], ...]  # what goes out again before each reading
    expects: dict[
        str, tuple[float, ...]
    ]  # each question's answer, right before a request
    wait_s: float


class HP3457A(adapter.Refusals, Multimeter):
    model = "hp3457a"
    models = (
        MeterModelRow(
            idn_maker="HP",
            idn_model="3457A",
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="hp3457a",
            from_manual=True,
        ),
    )
    vid = None
    # untested: hp3457a-end
    reached_by = (Vxi11(behind_adapter=True, late_s=LATE_S, ends_at_lf=True),)
    identity_sequence = IdentitySequence(question="ID?")
    catalog_file = "hp3457a.json"
    family_label = "HP 3457A"
    display = "lcd alpha grey"
    suggested_name = "dmm"
    bench_sheet = "meter3457a"
    checked_text = None
    # untested: hp3457a-request-starts
    unsure = "whether each request starts a new measurement, as its manual says"
    untested_sentence = "Compare its first readings with the meter's display."
    absent_next_step = (
        "check that the meter and its adapter have power, that the cable is in, and that the"
        " bench file has the adapter's address and the meter's"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})

    # What's being measured, or None for whatever the meter is set to.
    _order: _Order | None = None
    _held = False  # whether its trigger is on hold, or on SYN for a request
    _alike: bool | None = (
        None  # whether its answers look like readings, once it's known
    )
    _amps = False  # whether the last function that Beamfind chose was a current
    _calibration = 0  # the bits of that kind that it has reported on this connection
    _reported_on: int | None = None

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway:
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        found = re.fullmatch(r"HP(\d{4}[A-Z])", reply.strip())
        if found is None:
            return super().identity_fields(reply)
        return ["HP", found[1], "none", NOT_REPORTED]

    @staticmethod
    def _check_form(reply: str, unit: str | None = None) -> None:
        """While it measures by itself, a reading can take the name's place (``_ask``)."""
        if _LIKE_A_READING.fullmatch(reply.strip()):
            raise NotAName(
                f"its answer to ID? was a reading, {reply.strip()}, which had taken the name's"
                " place",
                unit=unit,
                command="ID?",
                next_step=f"call this again. If that goes on, {HOLD_IT}, then call again. A"
                " measurement lets it run again",
            )

    def check_identity(self, reply: str) -> Identity:
        self._check_form(reply, self.unit.name)
        return super().check_identity(reply)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        cls._check_form(reply)
        return super().found_identity(reply)

    # Questions

    def _ask(self, ctx: SequenceContext, entry: str) -> tuple[float, ...]:
        """What the meter answers. While it measures by itself, a new reading can take the
        answer's place (p. 3-29). So only what this question can have counts, and it goes out
        again a few times."""
        for tries in range(TRIES):
            reply = ctx.query(entry).strip()
            parts = [part.strip() for part in reply.split(",")]
            if all(map(_NUMBER.fullmatch, parts)):
                numbers = tuple(map(float, parts))
                if self._answers(ctx, entry, parts, numbers):
                    if tries and entry == "system.error":
                        ctx.note(LOST, once=True)
                    return numbers
        raise TooFast(
            f"{self.unit.link} answered {reply[:40]!r}, which can't be the answer. The meter"
            " may measure so fast that its readings take the place of its answers."
            + ("" if ctx.wrote else " No setting was sent."),
            unit=self.unit.name,
            next_step=f"use {self.unit.name}_measure, which holds the meter first, or"
            f" {HOLD_IT}. bench_log has the answers",
        )

    def _answers(
        self,
        ctx: SequenceContext,
        entry: str,
        parts: list[str],
        numbers: tuple[float, ...],
    ) -> bool:
        """Whether this is the question's answer and no reading, which can be 0 or 5 too."""
        fits = _ANSWERS[entry](numbers)
        if (
            len(parts) == 2
        ):  # no reading has two, so this shows what an answer looks like
            self._alike = any(map(_LIKE_A_READING.fullmatch, parts))
        elif self._held:  # no reading comes. What some ranges read back as isn't known
            return fits or (entry == "range" and numbers[0] > 0)
        elif fits and _LIKE_A_READING.fullmatch(parts[0]):
            if entry in ("range", "speed.plc"):  # these may well look like one
                return numbers[0] != 0
            if self._alike is None:
                with suppress(TooFast):
                    self._ask(ctx, "trigger.readings")
            return bool(self._alike)
        return fits

    def _errors(self, ctx: SequenceContext) -> int:
        """The error register, which this empties: what's wrong with a command. The rest is
        about the meter and is told. The calibration's bits come with every result on this
        connection, since the meter may say them once."""
        if self._reported_on != ctx.unit.generation:
            self._calibration, self._reported_on = 0, ctx.unit.generation
        found = int(self._ask(ctx, "system.error")[0])
        self._calibration |= found & sum(CALIBRATION)
        for bit, text in (TROUBLE | CALIBRATION).items():
            if (found | self._calibration) & bit:
                ctx.note(text, once=True)
        return found & sum(ERRORS)

    def _terminals(self, ctx: SequenceContext) -> int:
        """Which ones are in use, if Beamfind can measure there."""
        terminals = int(self._ask(ctx, "input.terminals")[0])
        if terminals == NOTHING:
            step = (
                "have the user choose the front terminals at the panel, with TERM FRONT"
            )
            raise self._error(ctx, OPEN, step)
        card = self._ask(ctx, "input.card")[0]
        if card and self._ask(ctx, "input.scan_list")[0]:
            step = "have the user empty the list at the panel"
            raise self._error(ctx, SCANS, step)
        return terminals

    def _math(self, ctx: SequenceContext) -> list[str]:
        codes = self._ask(ctx, "math")
        return [MATHS[int(code)] for code in codes if code]

    # Readings

    def _hear(self, ctx: SequenceContext, wait_s: float) -> float | None:
        """The meter's next reading, or None for an overload."""
        try:
            reply = ctx.listen(ReplyContract(ReplyKind.LINE, deadline_s=wait_s))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {wait_s:.0f} s. If somebody was at"
                f" its panel, call again. Otherwise {CHECK}."
            ) from silent
        found = _READING.fullmatch(reply)
        if found is None:
            raise self._error(
                ctx,
                f"What {self.unit.link} sent isn't a reading of a 3457A in its text format.",
                f"use {self.unit.name}_measure, which sets that format. bench_log has the reply",
            )
        value = float(found[1])
        return None if abs(value) >= OVERLOAD else value

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        order, function, unit, wait_s = self._order, None, None, LATE_S
        if order is not None:
            function, unit = order.function, _FUNCTIONS[order.function].unit
            wait_s = order.wait_s
            if index > 1:  # ``_measure`` has done the first one's
                for entry, args in order.begin:
                    ctx.send(entry, args)
                if wrong := self._wrong(ctx, order):
                    what = f"The meter isn't set as asked: {wrong}."
                    self._throw_away(ctx, index, what, HANDS_OFF)
        elif index == 1:
            self._hear(ctx, wait_s)  # it may have begun before the call
        value, read_at = self._hear(ctx, wait_s), wall()
        # untested: hp3457a-range-of-last
        [span], math = self._ask(ctx, "range"), self._math(ctx)
        terminals = int(self._ask(ctx, "input.terminals")[0])
        if terminals == NOTHING:
            self._throw_away(ctx, index, OPEN, HANDS_OFF)
        if order is not None and (math or order.range not in (None, span)):
            what = f"math ({' and '.join(math)})" if math else "another range"
            what = f"Somebody chose {what} during the measurement."
            self._throw_away(ctx, index, what, HANDS_OFF)
        changed = (
            f"The meter's math changed it: {' and '.join(math)}." if math else None
        )
        reading = HPReading(
            display="primary",
            function=function,
            unit=unit,
            # In frequency and period it's the signal's, in another unit.
            range=None if function in _COUNTS else span,
            value=value,
            validity="overload" if value is None else "ok",
            read_at=read_at,
            acquisition="fresh",
            may_be_arbitrarily_old=False,
            sample_index=index,
            not_the_input=changed,
            terminals="front" if terminals == FRONT else "rear",
        )
        return [reading]

    def _take(
        self, ctx: SequenceContext, count: int, wall: Callable[[], float]
    ) -> ReadResult:
        taken = take_readings(self, ctx, new_readings(count, ctx.remaining_s()), wall)
        if any(reading.terminals == "rear" for reading in taken.readings):
            taken.notes.append(AT_THE_REAR)
        return taken

    # Readings that Beamfind orders (see the module docstring)

    def _checked(
        self, ctx: SequenceContext, args: MeasureArgs
    ) -> tuple[str, float | None]:
        """The range's unit, and the range or None for auto, before anything is sent."""
        function, (_, unit, ranges) = args.function, _FUNCTIONS[args.function]
        counts = function in _COUNTS
        if counts and args.signal == "current":
            unit, ranges = "A", _AC_AMPS
        elif counts:
            unit = "V"
        elif args.signal != "volts":
            raise self._error(
                ctx, "signal is for frequency and period.", "leave it out"
            )
        span = None if args.range == "auto" else float(args.range)
        if span not in (None, *ranges):
            raise self._error(
                ctx,
                f"{function} has no range of {shown(span)}.",
                f"use auto, {', '.join(map(shown, ranges))}",
            )
        if args.line_periods not in (None, *_PERIODS):
            choices = ", ".join(f"{n:g}" for n in _PERIODS)
            what = f"The meter has no {args.line_periods:g} line periods."
            raise self._error(ctx, what, f"use {choices}")
        return unit, span

    def _trigger(self, ctx: SequenceContext) -> str:
        """What it's on before the call. If readings hide the answer, it runs by itself."""
        try:
            return _EVENTS[int(self._ask(ctx, "trigger.event")[0])]
        except TooFast:
            return "AUTO"

    def _wrong(self, ctx: SequenceContext, order: _Order) -> str:
        """What isn't as ordered, in words, or nothing."""
        found = []
        if errors := self._errors(ctx):
            found += [text for bit, text in ERRORS.items() if errors & bit]
        for entry, expected in order.expects.items():
            if (now := self._ask(ctx, entry)) != expected:
                said, asked = (
                    ", ".join(f"{n:g}" for n in one) for one in (now, expected)
                )
                found.append(f"{entry.replace('.', ' ')} reads {said} and not {asked}")
        return "; ".join(found)

    def _ordered(
        self,
        ctx: SequenceContext,
        args: MeasureArgs,
        unit: str,
        span: float | None,
        terminals: int,
    ) -> tuple[list[tuple[str, dict | None]], _Order]:
        """The settings to send, in their order, and what has to hold before each request."""
        function, (entry, own, _) = args.function, _FUNCTIONS[args.function]
        counts, ohms = function in _COUNTS, own == "ohm"
        slow = counts or function.startswith("ac")
        [periods], [zero] = self._ask(ctx, "speed.plc"), self._ask(ctx, "autozero")
        [compensated] = self._ask(ctx, "offset_compensation")
        choose = (entry, {"range": "AUTO" if span is None else span})
        sends = [
            ("input.buffer", {"state": "OFF"}),
            ("trigger.arm", {"event": "AUTO"}),
            ("trigger.readings", {"count": 1, "event": "AUTO"}),
            ("memory.mode", {"mode": "OFF"}),
            ("output.format", {"format": "ASCII"}),
            ("math", {"operation": "OFF"}),
        ]
        if ohms:
            sends.append(("fixed_input", {"state": "OFF"}))
        if counts:
            source = "ACV" if args.signal == "volts" else "ACI"
            sends.append(("function.source", {"source": source}))
        if slow:
            sends.append(("ac_band", {"hertz": str(args.lowest_hz)}))
        sends.append(choose)
        # Behind the function, so it alone counts (p. 4-89). As it was too, since a resolution
        # that somebody chose with the function can have raised it (p. 4-91).
        periods = args.line_periods or periods or _PERIODS[0]
        sends.append(("speed.plc", {"periods": periods}))
        if args.autozero is not None:
            zero = float(args.autozero)
            sends.append(("autozero", {"state": "ON" if args.autozero else "OFF"}))
        sends.append(("delay", None))
        expects = {
            "trigger.arm": (AUTO,),
            "trigger.readings": (1, AUTO),
            "trigger.event": (SYN,),
            "math": (0, 0),
            "speed.plc": (periods,),
            "autozero": (zero,),
            "input.terminals": (terminals,),
        }
        if ohms:
            expects["fixed_input"] = (0,)
        if span is not None:
            expects["range"] = (span,)
        # At 50 Hz, with its zero, its offset and up to 2 s to settle, and in autorange on a
        # few ranges (pp. 3-44, 4-27).
        each = periods / 50 * (1 + zero) * (1 + (compensated if ohms else 0)) + 2
        wait_s = FIRST_S + each * (3 if span is None else 1)
        begin = (choose, ("trigger.event", {"event": "SYN"}))
        return sends, _Order(function, unit, span, begin, expects, wait_s)

    def _run_again(self, ctx: SequenceContext, event: str) -> None:
        """Let the meter measure by itself again, whatever went wrong, or put its trigger back
        if no other setting was sent."""
        back = False
        with suppress(TransportError, ToolError), ctx.cleanup():
            ctx.send("trigger.event", {"event": event})
            back = self._trigger(ctx) == event
        if not back:
            ctx.note(STANDS_STILL)

    def _measure(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        with ctx.report_writes_on_error(), self.changing(ctx):
            unit, span = self._checked(ctx, args)
            amps, lost = unit == "A", []
            event = self._trigger(ctx)
            try:
                # First of all, or a reading could take the place of an answer.
                ctx.send("trigger.event", {"event": "HOLD"})
                self._held = True
                terminals = self._terminals(ctx)
                self._errors(ctx)  # those from before
                sends, order = self._ordered(ctx, args, unit, span, terminals)
                if math := self._math(ctx):
                    back = "MATH CONT,CONT" if len(math) > 1 else "MATH CONT"
                    lost.append(
                        f"math ({' and '.join(math)}), which {back} brings back"
                    )
                if "fixed_input" in order.expects and self._ask(ctx, "fixed_input")[0]:
                    lost.append(
                        "the fixed input of 10 megohms, which ohms would measure too"
                    )
                if lost:  # said first, so it's there however the call goes on
                    ctx.note(f"Beamfind switched off {' and '.join(lost)}.")
                if stored := int(self._ask(ctx, "memory.count")[0]):
                    ctx.note(KEPT.format(stored))
                event = "AUTO"
                for entry, values in sends:
                    chooses = entry.startswith("function.")
                    # untested: hp3457a-current-path
                    with self.noting_current(ctx, chooses and (amps or self._amps)):
                        ctx.send(entry, values)
                self._amps, self._order = amps, order
                ctx.send(*order.begin[-1])
                wrong = self._wrong(ctx, order)
                stopped = f"The meter isn't set as asked: {wrong}." if wrong else None
                taken = none_read(stopped)
                if args.count and not stopped:
                    taken = dict(self._take(ctx, args.count, wall))
            finally:
                self._order, self._held = None, False
                if ctx.wrote:
                    self._run_again(ctx, event)
        sent = [f"function {args.function}", f"range {shown(args.range)}"]
        if args.line_periods is not None:
            sent.append(f"line_periods {args.line_periods:g}")
        if args.autozero is not None:
            sent.append(f"autozero {'on' if args.autozero else 'off'}")
        return MeasureResult(**taken, sent=[] if stopped else sent, stopped=stopped)

    def _settings(self, ctx: SequenceContext) -> Settings:
        def one(entry: str) -> float:
            return self._ask(ctx, entry)[0]

        terminals = {0: "none", 1: "front"}.get(int(one("input.terminals")), "rear")
        return Settings(
            range=one("range"),
            line_periods=one("speed.plc"),
            autozero=bool(one("autozero")),
            fixed_input=bool(one("fixed_input")),
            offset_compensation=bool(one("offset_compensation")),
            math=self._math(ctx),
            trigger=_EVENTS[int(one("trigger.event"))],
            stored_readings=int(one("memory.count")),
            terminals=terminals,
        )

    # The tools

    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Set the function, and the range, speed or autozero if given, check what the meter
        can tell of them, and take new readings with their unit, each measured after this call
        began. Give the function each time, since the meter can't say which one it's in.
        Check the wiring first, and take the leads off a source before a change to ohms. The
        input takes 450 V peak between HI and LO and from either to earth, and the ohms sense
        terminals 350 V peak. A range is no permission. For ohms, switch the circuit off and
        discharge it first.
        Current goes through the I terminal, in series: at most 1.5 A, from a source of at most
        250 V, behind a 1.5 A fuse. Have the circuit switched off before the leads are moved.
        This overwrites what the user set at the panel, and switches math off: the notes say
        what was on. If a setting didn't take, stopped says so and nothing is read. Nobody
        should use the panel during the call. Afterwards the meter measures by itself in these
        settings.
        A reading at 10 line periods takes about half a second, at 100 several seconds, and
        more in autorange or AC. No new reading begins after about 50 s. terminals says whether
        each reading is from the front or the rear. Check validity, partial, reason and notes
        before using a value."""
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, call.app.wall)
        )

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> HPReadResult:
        """Take new readings of whatever the meter is set to. No setting is sent, so they have
        no unit: the meter can't say its function. Ask the user what its display shows, or use
        measure. The meter goes to remote, which locks its panel but for LOCAL.
        One reading is dropped first, since it may have begun before the call. If the meter
        doesn't trigger by itself, or has readings in its own memory, nothing is read, and the
        call says why. The same goes for a meter that measures so fast that its readings take
        the place of its answers. Check validity, partial, reason and notes before using a
        value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> HPReadResult:
        self._terminals(ctx)
        self._errors(ctx)
        events = [
            self._ask(ctx, "trigger.event")[0],
            self._ask(ctx, "trigger.arm")[0],
            self._ask(ctx, "trigger.readings")[-1],
        ]
        measure = f"{self.unit.name}_measure"
        if events != [AUTO] * 3:
            raise self._error(
                ctx,
                "The meter doesn't measure by itself, so no new reading comes.",
                f"have the user {TO_THE_PANEL}, then call again. Or use {measure}",
            )
        # untested: hp3457a-memory-empty
        if stored := int(self._ask(ctx, "memory.count")[0]):
            raise self._error(
                ctx,
                f"The meter has {stored} readings in its own memory. Reading it now could take"
                " an old one out of there for good.",
                f"use {measure}, which leaves them alone",
            )
        self._order = None
        taken = self._take(ctx, args.count, wall)
        taken.notes.append(NO_UNIT)
        return HPReadResult(**dict(taken))

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Ask the meter for what it can tell: its range, speed, autozero, math, trigger,
        terminals and errors, but not its function. This changes no setting. The meter goes to
        remote, which locks its panel but for LOCAL, a reading that waits in it is thrown away,
        and its errors are cleared. lock says whether other programs were kept off it during the
        last call."""

        def ask(ctx: SequenceContext) -> StatusResult:
            known = dict(adapter.adapter_status(self, ctx, NO_UNIT, asks=False))
            settings = self._settings(ctx)  # if that fails, the errors are still there
            errors = self._errors(ctx)
            if found := [text for bit, text in ERRORS.items() if errors & bit]:
                ctx.note(f"The meter reported: {'; '.join(found)}.")
            [card] = self._ask(ctx, "input.card")
            return StatusResult(
                **known,
                settings=settings,
                card=f"{card:.0f}A" if card else None,
            )

        return await self._passive(call, "status", ask)
