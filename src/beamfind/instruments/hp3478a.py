"""HP's 3478A multimeter, behind a network adapter.

It was written from the *Operator's Manual* (03478-90000), whose pages are given here. "SM" is
a page of the *Service Manual* (03478-90001).

It has no ``*IDN?``, so its adapter is asked who it is, and the bench file says that a 3478A
is at that address (``Driver.reached_by``).

**It tells its settings:** ``B`` brings five bytes with the function, the range, the digits, the
switches and the errors (pp. 61 and 62). That changes no setting, but the meter goes to remote,
``B`` clears the errors, and its answer takes the place of a reading that waits (SM 3-13). Any
of the five can be a line feed, so they're read with ``query``, which leaves the last one on.
On each connection the meter gets no setting before an answer that fits a 3478A (``_ask``).

**A reading is a number and nothing else** (SM 3-13). Its unit is that of the settings before it,
and it counts only if ``B`` has the same ones right after it. In autorange its range is told by
its own point and exponent, since the next measurement may be in another one by then.

**``measure`` orders each reading:**

1. ``T4`` and the settings in one message. That ends a measurement under way and drops a
   reading that waits (p. 59, SM 3-13). Then ``B``, which has to show hold and what was asked:
   for a range that the function lacks, the meter takes the nearest without a word (p. 59);
2. ``T3``, by itself, since a setting behind it would drop the measurement. In hold only this
   brings a reading, so if it's lost, none comes;
3. ``B`` again, and at the end ``T1`` and a last ``B``: does the meter go on by itself?

``read`` sends no setting. It drops one reading, which may have begun before the call.

**The calibration** is in a memory that ``C``, ``X`` and ``W`` reach (p. 62, SM 3-11). The catalog never
sends them, and Beamfind sends this meter no free text, since a letter in it could be one.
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
    CallContext,
    FirstListen,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter import adapter
from beamfind.meter.driver import Multimeter
from beamfind.meter.readings import ConfigurationChanged, take_readings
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
from beamfind.sim.hp3478a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import (
    AmbiguousIO,
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Vxi11
from beamfind.workers import SequenceContext

# Builder's numbers. AC takes 1 s at 5½ digits, and 0.6 s more for each change of range (p. 81).
# untested: hp3478a-times
WAIT_S = 8.0
FIRST_S = 3.0  # the first listen on a connection
SETUP_S = 6.0  # setup's, with what the transport keeps back for the adapter's answer


class _Function(NamedTuple):
    """Its lowest range code, and how many ranges it has (p. 61)."""

    word: str
    unit: Literal["V", "A", "ohm"]
    lowest: int
    ranges: int

    def by_range(self) -> dict[float, int]:
        """The code of each range (p. 59)."""
        codes = range(self.lowest, self.lowest + self.ranges)
        return {float(f"3e{code}"): code for code in codes}


# By the number after F, from 1.
_FUNCTIONS = (
    _Function("dc_volts", "V", -2, 5),
    _Function("ac_volts", "V", -1, 4),
    _Function("ohms_2w", "ohm", 1, 7),
    _Function("ohms_4w", "ohm", 1, 7),
    _Function("dc_current", "A", -1, 2),
    _Function("ac_current", "A", -1, 2),
    # Only another program chooses this one. The status has 1 for its one range (p. 61).
    _Function("extended_ohms", "ohm", 7, 1),
)
_BY_WORD = {function.word: function for function in _FUNCTIONS}
_DIGITS = (5.5, 4.5, 3.5)  # by the lowest two bits of the first byte, from 1

# Six digits with the point after the first, second or third, and the exponent. The transport
# has taken off the LF. An overload has 9 there, whatever its digits (SM 3-13).
# untested: hp3478a-overload
_READING = re.compile(rb"([+-](?=[\d.]{7}E)(\d{1,3})\.\d{3,5}E(-3|\+[0369]))\r")

IN_DOUBT = (
    "The meter says that its calibration is in doubt, so its readings may be wrong. Its"
    " battery may be empty. It doesn't say which range that's about."
)
# untested: hp3478a-cal-switch
CAL_IS_ON = (
    "The meter's CAL ENABLE switch is on, so its calibration isn't protected. Have the user"
    " turn it off."
)
FAULTS = {  # by bit of the fourth byte (p. 62)
    1: "the self-test of its RAM failed",
    2: "the self-test of its ROM failed",
    3: "its A/D converter had a slope error",
    4: "its A/D converter failed its own self-test",
    5: "the link to its A/D converter failed",
}
TO_THE_PANEL = "press LOCAL, then INT TRIG"
CHECK = (
    "have the user check that it's on, that its cable is in, and that its address is the one"
    " in the bench file's link"
)
AGAIN = (
    "Beamfind told the meter to measure by itself again, in the settings it has now. Its panel is"
    " locked but for LOCAL."
)
IN_HOLD = (
    "Beamfind couldn't make sure that the meter measures by itself again, so it may wait in"
    f" hold, where its display stands still. The user can {TO_THE_PANEL}."
)
EXTENDED = (
    "In extended ohms the meter has about 10 megohms of its own across the input, so this isn't"
    " the resistance of what's connected."
)
MOVED = (
    "The Front/Rear switch moved during the call, so not all of these readings are from the"
    " same terminals: each says which."
)
AT_THE_REAR = "The meter measured its rear terminals, as its Front/Rear switch says."


def _own_reading(reply: bytes) -> str | None:
    """What ``reply`` says if it's one reading of a 3478A, to show a user in setup."""
    found = _READING.fullmatch(reply)
    if found is None:
        return None
    return "an overload" if found[1].endswith(b"9") else found[1].decode()


def _instead(reply: bytes) -> str:
    return (
        "Something else may be at that address. An HP 3456A sends one digit more, and has the"
        " driver hp3456a. Have the user check the meter's address and link, then call again."
    )


Terminals = Literal["front", "rear"]


class Settings(BaseModel):
    """What the meter's status says is set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    function: str
    range: float = Field(description="The one in use, in V, A or ohms")
    autorange: bool
    digits: float
    autozero: bool
    trigger: Literal["internal", "external", "hold"] = Field(
        description="internal: it measures by itself. external: it waits for SGL TRIG or a"
        " pulse"
    )

    def differences(self, now: Settings) -> dict[str, str]:
        """What isn't in ``now`` as it is here, in words. With autorange the range moves."""
        return {
            name: f"{name} is {getattr(now, name)} and not {getattr(self, name)}"
            for name in type(self).model_fields
            if getattr(self, name) != getattr(now, name)
            and not (name == "range" and self.autorange)
        }


class _Said(NamedTuple):
    """An answer to ``B``."""

    settings: Settings
    terminals: Terminals  # as at the last measurement (p. 62)
    cal_enabled: bool
    line_hz: Literal[50, 60]
    errors: int


# untested: hp3478a-status-form
def _status_in(reply: bytes) -> _Said | None:
    """The five bytes of pp. 61 and 62, or None for anything else."""
    if len(reply) != 5:
        return None
    what, switches, mask, errors, dac = reply
    number, place, digits = what >> 5, what >> 2 & 7, what & 3
    if (
        not number
        or not digits
        or switches >> 7
        or mask & 0x40
        or max(errors, dac) > 63
    ):
        return None
    function = _FUNCTIONS[number - 1]
    if not 1 <= place <= function.ranges:
        return None
    settings = Settings(
        function=function.word,
        range=[*function.by_range()][place - 1],
        autorange=bool(switches & 2),
        digits=_DIGITS[digits - 1],
        autozero=bool(switches & 4),
        trigger="internal"
        if switches & 1
        else "external"
        if switches & 0x40
        else "hold",
    )
    return _Said(
        settings,
        "front" if switches & 0x10 else "rear",
        bool(switches & 0x20),
        50 if switches & 8 else 60,
        errors,
    )


class HPReading(Reading):
    terminals: Terminals = Field(description="Which ones the meter measured")


class ReadArgs(ToolInput):
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")


class HPReadResult(ReadResult):
    readings: list[HPReading]


class MeasureArgs(ToolInput):
    function: (
        Literal[
            *("dc_volts", "ac_volts", "ohms_2w", "ohms_4w", "dc_current", "ac_current")
        ]
        | None
    ) = Field(
        default=None, description="Left out, it stays. So does each of the others"
    )
    range: Literal["auto"] | float | None = Field(
        default=None,
        description='"auto", or 0.03 (DC only), 0.3, 3, 30 or 300 V, 30 to 3e7 ohms in decades,'
        ' or 0.3 or 3 A. Left out with another function than before, it\'s "auto"',
    )
    digits: float | None = Field(
        default=None, description="5.5, 4.5 or 3.5. Fewer are faster"
    )
    autozero: StrictBool | None = Field(
        default=None,
        description="False: the meter measures its own zero only when a setting changes, so"
        " DC and ohms are faster and less accurate. In ohms_4w it then keeps the zero of the old"
        " leads: after a change of leads use True",
    )
    count: int = Field(default=1, strict=True, ge=0, description=NEW_READINGS)


class MeasureResult(SetAndReadResult):
    readings: list[HPReading]
    before: Settings
    after: Settings | None = Field(description="Null if the last status didn't come")


class StatusResult(adapter.StatusResult):
    settings: Settings
    terminals: Terminals = Field(
        description="Which ones it measured last. The switch may have moved since"
    )
    cal_enabled: bool = Field(description="Whether its CAL ENABLE switch is on")
    line_hz: Literal[50, 60] = Field(description="The mains frequency that it's set to")
    last_reading: HPReading | None

    def summary(self) -> str:
        now = self.settings
        text = (
            f"{now.function}, range {shown(now.range)}"
            f"{' (automatic)' if now.autorange else ''}, {now.digits} digits, autozero"
            f" {'on' if now.autozero else 'off'}, trigger {now.trigger},"
            f" {self.terminals} terminals."
        )
        return self._summary(f"{text} {super().summary()}")


class HP3478A(Multimeter):
    model = "hp3478a"
    models = (
        MeterModelRow(
            idn_maker="HP",
            idn_model="3478A",
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="hp3478a",
            from_manual=True,
        ),
    )
    vid = None
    reached_by = (Vxi11(behind_adapter=True),)
    catalog_file = "hp3478a.json"
    family_label = "HP 3478A"
    suggested_name = "dmm"
    bench_sheet = "meter3478a"
    checked_text = None
    # untested: hp3478a-b-in-hold
    unsure = (
        "whether it tells its settings while it waits in hold, which measure relies on"
    )
    untested_sentence = "Compare its first readings with the meter's display."
    absent_next_step = (
        "check that the meter and its adapter have power, that the cable is in, and that the"
        " bench file has the adapter's address and the meter's. The adapter must answer *IDN?"
        " by itself. The next call opens the connection again"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})
    first_listen = FirstListen(
        SETUP_S,
        _own_reading,
        _instead,
        "Have the user check that the meter is on and its GPIB cable is in. In hold, or while it"
        f" waits for SGL TRIG, it sends nothing: they {TO_THE_PANEL}, and you call again."
        " After that, SHIFT and then SRQ show its GPIB address.",
    )

    # The connection on which its status has had a 3478A's form.
    _known_on: int | None = None
    # What each reading's settings have to be, and those of the last status.
    _expected: Settings | None = None
    _last: Settings | None = None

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

    # The status and readings

    def _error(self, ctx: SequenceContext, what: str, step: str) -> ToolError:
        nothing = "" if ctx.wrote else " No setting was sent."
        return ToolError(f"{what}{nothing}", unit=self.unit.name, next_step=step)

    def _ask(self, ctx: SequenceContext) -> _Said:
        """The meter's status, with what the user has to know of it as notes."""
        new = self._known_on != ctx.unit.generation
        if new:  # the transport writes only to one that it has listened to
            # untested: hp3478a-listen-first
            with suppress(NothingHeard):
                ctx.listen(ReplyContract(ReplyKind.LINE, deadline_s=FIRST_S))
        self._known_on = None
        try:
            reply = ctx.query("status.binary").encode("latin-1")
        except AmbiguousIO as lost:
            lost.add_note(f"The meter didn't tell its settings: {CHECK}.")
            raise
        said = _status_in(reply)
        if said is None:
            raise self._error(
                ctx,
                f"What {self.unit.link} answered isn't the status of a 3478A. Something else"
                " may be at that address.",
                f"{CHECK}, then call again. bench_log has the answer",
            )
        faults = [text for bit, text in FAULTS.items() if said.errors >> bit & 1]
        # untested: hp3478a-faults
        if new and faults:  # as something else's answer could say too
            raise self._error(
                ctx,
                f"If a 3478A is at {self.unit.link}, it reports a fault: {', '.join(faults)}.",
                "have the user look at its display. It has cleared this report, so you can"
                " call again, but don't trust its readings before it has been checked",
            )
        self._known_on = ctx.unit.generation
        if faults:
            ctx.note(f"The meter reports a fault: {', '.join(faults)}.", once=True)
        if said.errors & 1:
            ctx.note(IN_DOUBT, once=True)
        if said.cal_enabled:
            ctx.note(CAL_IS_ON, once=True)
        self._last = said.settings
        return said

    def _hear(self, ctx: SequenceContext) -> tuple[float | None, float | None]:
        """The meter's next reading and its range (SM 3-13), or twice None for an overload."""
        try:
            reply = ctx.listen(ReplyContract(ReplyKind.LINE, deadline_s=WAIT_S))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {WAIT_S:g} s. If somebody was at"
                f" its panel, call again. Otherwise {CHECK}."
            ) from silent
        found = _READING.fullmatch(reply)
        if found is None:
            self._known_on = None
            raise self._error(
                ctx,
                f"What {self.unit.link} sent isn't one reading of a 3478A.",
                f"{CHECK}, then call again. bench_log has the reply",
            )
        if found[1].endswith(b"9"):
            return None, None
        return float(found[1]), float(f"3e{int(found[3]) + len(found[2]) - 1}")

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """One in the settings that are expected, which the status confirms after it."""
        expected = self._expected
        assert expected is not None
        if expected.trigger == "hold":
            ctx.send_codes(["code.t3"])
        try:
            if expected.trigger != "hold" and index == 1:
                # untested: hp3478a-first-dropped
                self._hear(ctx)
            (value, span), read_at = self._hear(ctx), wall()
            now, terminals, *_ = self._ask(ctx)
        except ToolError as odd:
            if index == 1:
                raise
            raise ConfigurationChanged(odd.what) from odd  # those before it stand
        function = _BY_WORD[expected.function]
        if not now.autorange:
            span = now.range
        elif span is None:  # autorange goes up to its highest one first
            span = max(function.by_range())
        if changed := expected.differences(now):
            self._throw_away(
                ctx,
                index,
                "The meter's settings changed during the measurement:"
                f" {', '.join(changed.values())}.",
                "have the user leave its panel alone during the call, then call again",
            )
        # untested: hp3478a-rear-current
        if function.unit == "A" and terminals == "rear":
            self._throw_away(
                ctx,
                index,
                "The meter measured its rear terminals, which have none for current.",
                "have the user switch the circuit off, leave only the leads on A and INPUT LO,"
                " and press the Front/Rear switch so that it's out, then call again",
            )
        extended = function.word == "extended_ohms"  # none of the shared words
        reading = HPReading(
            display="primary",
            function="ohms_2w" if extended else function.word,
            unit=function.unit,
            range=span,
            value=value,
            validity="overload" if value is None else "ok",
            read_at=read_at,
            acquisition="fresh",
            may_be_arbitrarily_old=False,
            sample_index=index,
            not_the_input=EXTENDED if extended else None,
            terminals=terminals,
        )
        return [reading]

    def _throw_away(
        self, ctx: SequenceContext, index: int, what: str, step: str
    ) -> None:
        if index > 1:  # those before it stand
            raise ConfigurationChanged(
                f"{what} So that reading isn't given. Next, {step}."
            )
        raise self._error(ctx, f"{what} So no reading is given.", step)

    def _take(
        self,
        ctx: SequenceContext,
        count: int,
        expected: Settings,
        wall: Callable[[], float],
    ) -> ReadResult:
        self._expected = expected
        taken = take_readings(self, ctx, new_readings(count, ctx.remaining_s()), wall)
        sides = {reading.terminals for reading in taken.readings}
        if "rear" in sides:
            taken.notes.append(MOVED if len(sides) > 1 else AT_THE_REAR)
        return taken

    # Readings that Beamfind orders (see the module docstring)

    def _wanted(
        self, ctx: SequenceContext, now: Settings, args: MeasureArgs
    ) -> tuple[list[str], dict[str, str], Settings]:
        """The codes to send, what they ask for in words, and the settings they lead to."""
        function = _BY_WORD[args.function or now.function]
        chosen = args.range
        if chosen is None and function.word != now.function:
            chosen = "auto"  # or one from before would go along unnoticed
        codes, asked, to = ["T4"], {}, {"trigger": "hold"}
        if args.function is not None:
            codes.append(f"F{_FUNCTIONS.index(function) + 1}")
            asked["function"] = to["function"] = function.word
        if chosen == "auto":
            codes.append("RA")
            asked["range"], to["autorange"] = "auto", True
        elif chosen is not None:
            if (code := function.by_range().get(chosen)) is None:
                raise self._error(
                    ctx,
                    f"{function.word} has no range of {shown(chosen)}.",
                    f"use auto, {', '.join(map(shown, function.by_range()))}",
                )
            codes.append(f"R{code}")
            asked["range"] = shown(chosen)
            to |= {"range": chosen, "autorange": False}
        if args.digits is not None:
            if args.digits not in _DIGITS:
                raise self._error(
                    ctx, f"There's no {args.digits:g} digits.", "use 5.5, 4.5 or 3.5"
                )
            codes.append(f"N{int(args.digits)}")
            asked["digits"], to["digits"] = str(args.digits), args.digits
        if args.autozero is not None:
            codes.append(f"Z{args.autozero:d}")
            asked["autozero"] = "on" if args.autozero else "off"
            to["autozero"] = args.autozero
        return codes, asked, now.model_copy(update=to)

    def _run_again(self, ctx: SequenceContext) -> None:
        """Let the meter measure by itself again, whatever went wrong. A code can get lost
        without a word, so it's asked whether it does."""
        runs, self._last = False, None
        with suppress(TransportError, ToolError), ctx.cleanup():
            ctx.send_codes(["code.t1"])
            runs = self._ask(ctx).settings.trigger == "internal"
        ctx.note(AGAIN if runs else IN_HOLD)

    def _measure(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        with ctx.report_writes_on_error(), self.changing(ctx):
            before = self._ask(ctx).settings
            codes, asked, wanted = self._wanted(ctx, before, args)
            try:
                ctx.send_codes([f"code.{code.lower()}" for code in codes])
                # untested: hp3478a-b-in-hold
                wrong = wanted.differences(self._ask(ctx).settings)
                stopped = None
                if wrong:
                    said = ", ".join(wrong.values())
                    stopped = f"The meter didn't take every setting: {said}."
                taken = none_read(stopped)
                if args.count and not stopped:
                    taken = dict(self._take(ctx, args.count, wanted, wall))
            finally:
                if ctx.wrote:
                    self._run_again(ctx)
        if {"function", "autorange"} & {*wrong}:  # a code means another range there
            asked.pop("range", None)
        return MeasureResult(
            **taken,
            sent=[
                f"{name} {text}" for name, text in asked.items() if name not in wrong
            ],
            stopped=stopped,
            before=before,
            after=self._last,
        )

    # The tools

    # untested: hp3478a-a-terminal
    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Set the function, range, digits or autozero, check that the meter took them, and
        take new readings with their unit, each measured after this call began.
        Check the wiring first, and take the leads off a source before a change to ohms. The
        input takes 303 V rms or 450 V peak between HI and LO, and 500 V peak from either to
        earth, but in ohms only 350 V peak. A range is no permission. For ohms, switch the
        circuit off and discharge it first: the meter sends up to 1 mA through it, and has up
        to 6.5 V with nothing connected.
        Current goes through the A terminal at the front, in series: at most 3 A, from a source
        of less than 250 V, behind a 3 A fuse. Have the circuit switched off first, and every
        lead but those on A and INPUT LO taken off. A probably conducts to LO in every
        function, so a lead there would short a voltage: take it out before you measure one.
        This overwrites what the user set at the panel. If a setting didn't take, stopped says
        so and nothing is read. Nobody should use the panel during the call: a reading during
        which a setting changed isn't given. Afterwards the meter measures by itself in these
        settings, with its panel locked but for LOCAL.
        A reading takes about half a second at 5.5 digits. In AC it takes 1 s, and 0.6 s more for
        each change of range. The first call on a connection listens for up to 3 s first. No new reading
        begins after about 50 s. terminals says whether each reading is from the front or the
        rear: one from the wrong side looks like any other. Check validity, partial, reason and
        notes before using a value."""
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, call.app.wall)
        )

    # untested: hp3478a-panel
    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> HPReadResult:
        """Take new readings of whatever the meter is set to, with their unit. No setting is
        sent, but the meter goes to remote, which locks its panel but for LOCAL.
        One reading is dropped first, since it may have begun before the call. If somebody
        changes a setting meanwhile, that reading isn't given. In hold, or while the meter waits
        for SGL TRIG, nothing is read, and the call says what to press. No new reading begins
        after about 50 s. Check validity, partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> HPReadResult:
        now = self._ask(ctx).settings
        if now.trigger != "internal":
            waits = (
                "is in hold"
                if now.trigger == "hold"
                else "waits for SGL TRIG or a pulse"
            )
            raise self._error(
                ctx,
                f"The meter {waits}, so no new reading comes by itself.",
                f"have the user {TO_THE_PANEL}, then call again. Or use"
                f" {self.unit.name}_measure, after which it measures by itself",
            )
        return HPReadResult(**dict(self._take(ctx, args.count, now, wall)))

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Ask the meter for its function, range, digits, autozero, trigger, switches and
        errors, check that its adapter is the one in the bench file, and show the last reading
        that Beamfind took. This changes no setting, but the meter goes to remote, which locks
        its panel but for LOCAL, and it clears its errors. It can't say who it is or which
        firmware it has. lock says whether other programs were kept off it during the last
        call."""

        def ask(ctx: SequenceContext) -> StatusResult:
            known = dict(adapter.adapter_status(self, ctx, ""))
            settings, terminals, cal_enabled, line_hz, _ = self._ask(ctx)
            return StatusResult(
                **known,
                settings=settings,
                terminals=terminals,
                cal_enabled=cal_enabled,
                line_hz=line_hz,
            )

        return await self._passive(call, "status", ask)
