"""HP's 5335A universal counter with Option 040, behind a network adapter.

It was written from the counter's Operating and Service Manual (05335-90021). The pages here
are those printed in it, and "add. p." is a page of its addendum for firmware 1.1. Only that
option lets a program set the inputs (p. 3-30), and the counter can't say whether it has it.

It has no ``*IDN?``, so its adapter is asked who it is, and the bench file says that a 5335A
is at that address (``Driver.reached_by``).

**A reading is one letter, a number and CR LF, with no end signal** (p. 3-32; bench
2026-12-23). The letter gives the unit (p. 3-33), but not the input. So every reply is read
up to its line feed (``ReplyContract.until_lf``), which is all that this driver asks of its
link beyond what the 3456A's does.

**There are two firmware versions, and the counter doesn't say which it has.** The one on the
bench sends no total of 0, as 1.0 does, and its gate wasn't 1.5 ms too long. This driver does
what's right on both (add. pp. 3 to 7):

- 1.1 may send the last measurement's letter first, and then the right one. The first of two
  is ignored. It may send its settings with one byte too many as well.
- 1.0 leaves out the zero of ``0.001``.
- 1.0 needs ``TR0`` before ``AU1``, or auto trigger only lights its key.
- 1.0 ends at a gate of 1 s, and is open 1.5 ms longer than set. On both the time is only good
  to about 2 % and 2 ms (p. 3-31), which matters for a total.
- 1.0 counts wrong totals in its normal cycle. So each total has a start of its own, in single
  cycle.
- 1.0 sends no total if nothing crosses the trigger level, and 1.1 sends 0.
- ``GO`` and ``GC`` differ, so they aren't in the catalog. A total runs over a set gate time,
  and one that somebody starts and stops isn't offered.

**How old a reading is.** The counter drops a reading that nobody listens for when it's done
(``WA0``, p. 3-34), so what ``read`` hears ended during the call. It may have begun before.
``measure`` starts a new measurement after its settings, so there it's new.

**No signal means no reading, for ever.** Then ``ctx.listen`` ends at its time limit, and the
connection stays good (bench 2026-12-24).

**Auto trigger on input B gives no reading while nothing is on input A** (bench 2026-12-26). The
manual doesn't say so.

**50 ohms is on only while a call runs.** At 50 ohms the input takes 5 V rms and no more
(p. 1-2), so ``measure`` needs to know the highest voltage that may come, and puts both inputs
back to 1 megohm at the end, after a failure too.

The counter reports nothing back, so a command that it refused shows only on its display
(p. 3-28), and each result says so.
"""

import re
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import Field, StrictBool

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    NOT_REPORTED,
    SUMMARY_MAX,
    CallContext,
    FirstListen,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter.adapter import StatusResult, adapter_status
from beamfind.meter.driver import Counter
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
)
from beamfind.sim.hp5335a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import (
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Vxi11
from beamfind.workers import SequenceContext

if TYPE_CHECKING:
    from beamfind.app import App

# A letter or a space, 14 characters with the number at their end, and the exponent. The
# transport has taken off the LF. A second letter in front is firmware 1.1's (add. p. 7).
_READING = re.compile(
    rb"[A-Z ]?([FSVRTABMNX ])(?=.{14}E) *([+-](?=\.?\d)\d*\.?\d*E[+-]\d\d)\r"
)
# What each letter says (p. 3-33): the function, and the unit if there is one.
_LETTERS = {
    "F": ("frequency", "Hz"),
    "S": ("time", "s"),
    "V": ("voltage", "V"),
    "R": ("ratio", "(no unit)"),
    "T": ("total", "counts"),
    "A": ("trigger level A", "V"),
    "B": ("trigger level B", "V"),
}
SETTINGS_BYTES = (30, 31)  # the answer to PQ (p. 3-29, add. p. 6)

# Builder's numbers. How long the first reading on a connection may take before the counter
# is asked for its settings; how long ``read`` waits for each (bench: 6.45 s with the gate
# knob fully up); what setup waits; and what ``measure`` waits beyond the gate time. Asked
# before a slow reading is out, the counter sends that instead (bench 2026-12-26), so the
# first is longer than any gate of the knob.
FIRST_S = 8.0
READ_S = 15.0
SETUP_S = 8.0
BEYOND_GATE_S = 5.0
# One command takes the counter 25 to 75 ms (p. 3-33), and auto trigger needs 3 s
# (p. 3-36). Nobody may listen before that: it may hang the counter.
# untested: hp5335a-listen-early
COMMAND_S = 0.06
AUTO_S = 3.0

# What measure always sends, after the function, since each function brings back its own
# math, statistics, gate and cycle (p. 3-3): no math, no statistics, the normal gate, no
# service request, the normal display, no external arming, and the inputs separate.
_FIXED = "WA0 SR0 SO0 DR0 MD0 SD0 SM0 SS0 RH0 XE0 CY1 CO0 GM0"
_GATES = {0.01: "GA.01", 0.1: "GA.1", 1: "GA1"}
_FUNCTIONS = {
    ("frequency", "A"): ("FN1", "F"),
    ("frequency", "B"): ("FN17", "F"),
    ("period", "A"): ("FN9", "S"),
    ("total", "A"): ("FN3", "T"),
    ("trigger_levels", "A"): ("FN1", "A"),  # and then FN14
    ("trigger_levels", "B"): ("FN17", "A"),
}
# Both of these leave the function that they need at the end of a call.
_FOR_ONE_CALL = ("total", "trigger_levels")
LOW_V, HIGH_V = 5, 50  # what 50 ohms or x1 may see, and what 1 megohm with x10 may

NO_UNIT = "No unit: ask the user what the counter's panel shows."
WHAT_IT_SHOWS = (
    "The letter with a reading doesn't say which input it's from, nor whether the counter's"
    " math or statistics changed the number. Ask the user what the panel shows. The reading"
    " ended during the call, but may have begun before it. If another program left the"
    " counter's WAIT mode on, the first may be old."
)
OLD_TOTAL = (
    "With firmware 1.0 a total from the panel is right only if its cycle is SINGLE. Ask the"
    " user, or use the measure tool for a total over a gate time."
)
NO_SIGNAL = (
    "Probably nothing crosses the trigger level. Have the user look at the TRIGGER light of"
    " that input: flashing is right, on means that the level is too low, and off that it's"
    " too high (p. 3-8). Check the cable and the source too. Auto trigger needs 50 mV rms and"
    " 30 Hz, a level in volts 25 mV rms and about 1 Hz, and x10 ten times the voltage"
)
NO_AUTO_ON_B = (
    "On input B auto trigger gives no reading while nothing is on input A. Give the level in"
    " volts as trigger, such as 0 for a signal around 0 V. If that isn't it: "
)
CHECK_IT = (
    "Have the user check that the counter is on, that its cable is in, and that its address"
    " is the one in the bench file's link"
)
NOT_CONFIRMED = (
    "The counter confirms no setting. Ask the user whether its display shows an error, such"
    " as Error 1.0 or 1.1. If so, don't use this reading."
)
OVERWRITTEN = (
    "What was set at the counter's panel is overwritten, and Beamfind couldn't tell what it"
    " was. The panel is locked but for the LOCAL key."
)
ROUGH_GATE = (
    "The gate time is only good to about 2 % and 2 ms, and with firmware 1.0 it's 1.5 ms"
    " longer still. So don't work out a frequency from a total. Measure the frequency."
)
UNSTEADY = (
    "The readings differ by more than 0.1 %. Either the signal changes, or the trigger also"
    " counts noise or ringing. Try trigger_levels, another trigger level, or the low-pass for"
    " a signal under 100 kHz."
)


def _parse(reply: bytes) -> tuple[str, float] | None:
    """The letter and the number of one reading, or None if it isn't one."""
    found = _READING.fullmatch(reply)
    return None if found is None else (found[1].decode(), float(found[2]))


def _own_reading(reply: bytes) -> str | None:
    """What ``reply`` says if it's one reading of a 5335A, to show a user in setup."""
    if (parsed := _parse(reply)) is None:
        return None
    _, unit = _LETTERS.get(parsed[0], (None, "(unit unknown)"))
    return f"{parsed[1]:.12g} {unit}"


def _instead(reply: bytes) -> str:
    return (
        "Something else may be at that address. Have the user check the counter's address"
        " and link, then call again."
    )


class CounterReadArgs(ToolInput):
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")


class MeasureArgs(ToolInput):
    max_v: float = Field(
        strict=True,
        gt=0,
        allow_inf_nan=False,
        description="The highest voltage that the source can put on this input, DC plus AC"
        " peak. Ask the user if you aren't sure. Up to 5 V everything works, up to 50 V only"
        " 1Mohm with x10, and more is refused",
    )
    function: Literal["frequency", "period", "total", "trigger_levels"] = Field(
        default="frequency",
        description="total counts the events during one gate time. trigger_levels gives the"
        " levels in use on both inputs, in volts",
    )
    input: Literal["A", "B"] = Field(
        default="A",
        description="period and total work on A only. On B, trigger auto works only while"
        " A has a signal too, so give a level in volts, such as 0",
    )
    gate_s: float = Field(
        default=0.1, description="0.01, 0.1 or 1: longer gives more digits (7, 8 or 9)"
    )
    count: int = Field(
        default=3,
        strict=True,
        ge=1,
        description="Readings to take. trigger_levels takes one",
    )
    trigger: Literal["auto"] | float = Field(
        default="auto",
        description="auto finds the middle of a repeating signal of 30 Hz or more. For a"
        " slower, small or irregular one give the level in volts at the input: -5 to 5 in"
        " steps of 0.01, or -50 to 50 in steps of 0.1 with x10",
    )
    slope: Literal["+", "-"] = "+"
    impedance: Literal["1Mohm", "50ohm"] = Field(
        default="1Mohm", description="50ohm only while the call runs"
    )
    coupling: Literal["DC", "AC"] = "DC"
    attenuator: Literal["x1", "x10"] | None = Field(
        default=None, description="Left out, it's x10 if max_v is over 5"
    )
    lowpass: StrictBool = Field(
        default=False, description="For a signal under 100 kHz with noise on it"
    )

    @property
    def tenfold(self) -> bool:
        return (
            self.max_v > LOW_V if self.attenuator is None else self.attenuator == "x10"
        )

    @property
    def level(self) -> float | None:
        """The trigger level as the counter gets it, or None for auto trigger. At x10 it's
        a tenth of the one at the input (p. 3-7)."""
        if self.trigger == "auto":
            return None
        return round(self.trigger / (10 if self.tenfold else 1), 2) + 0.0


class CounterReadResult(ReadResult):
    def _what(self) -> str:
        return "Counter"

    def summary(self) -> str:
        noun = "reading" if self.samples == 1 else "readings"
        parts = [f"{self._what()}: {self.samples} {noun}."]
        if self.reason:
            parts.append(self.reason)
        for r in self.readings[-2:]:
            if r.sample_index == self.samples:
                parts.append(
                    f"Last {r.function or 'reading'}: {r.value!r} {r.unit or '(unit unknown)'}."
                )
        return self._summary(" ".join(parts))


class CounterMeasureResult(CounterReadResult):
    """Readings that Beamfind ordered with these settings."""

    function: str
    input: str
    gate_s: float
    trigger: Literal["auto"] | float = Field(
        description="auto, or the level that was set, in volts at the input"
    )
    slope: str
    impedance: str = Field(description="During the call. Now both inputs have 1Mohm")
    coupling: str
    attenuator: str
    lowpass: bool

    def _what(self) -> str:
        return f"{self.function}, input {self.input}, gate {self.gate_s:g} s"

    def summary(self) -> str:
        return super().summary()[:SUMMARY_MAX]


class HP5335A(Counter):
    model = "hp5335a"
    models = (
        MeterModelRow(
            idn_maker="HP",
            idn_model="5335A",
            pid=None,
            name_seen=False,
            # The counter can't say which firmware it has, so this holds for each one. Tried
            # was all but a count by the MANUAL key (2026-12-26).
            bench_checked=frozenset({NOT_REPORTED}),
            profile="hp5335a",
            from_manual=True,
        ),
    )
    vid = None
    reached_by = (Vxi11(behind_adapter=True),)
    catalog_file = "hp5335a.json"
    family_label = "HP 5335A"
    suggested_name = "counter"
    bench_sheet = "counter5335a"
    checked_text = "one 5335A, whose firmware is not reported"
    untested_sentence = "Compare its first readings with the counter's display."
    absent_next_step = (
        "check that the adapter has power and is on the network, and that the bench file"
        " has its address. It must answer *IDN? by itself. The next call opens the"
        " connection again"
    )
    wiring_keys = frozenset({"input_a", "input_b", "rear"})
    first_listen = FirstListen(
        SETUP_S,
        _own_reading,
        _instead,
        "It sends a reading only while it measures. Have the user check that the counter is"
        " on and its GPIB cable is in, connect a signal to input A, such as 1 V at 1 kHz,"
        " choose FREQ A and turn the gate knob down, until the display counts. Then call"
        " again.",
        until_lf=True,
    )

    # The connection on which a reply in the 5335A's own form came last.
    _known_on: int | None = None
    # The input that may still have 50 ohms, since a call couldn't set it back. Every status
    # and reading says so until a call can.
    _left_at_50: str | None = None
    # Whether the last call broke off, so that the counter may still be doing its commands.
    _busy = False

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

    def limit_notices(self) -> list[str]:
        """It has no limits, but bench_status shows these lines at all times."""
        return self._warning()

    def _warning(self) -> list[str]:
        if self._left_at_50 is None:
            return []
        line = (
            f"Input {self._left_at_50} may still have 50 ohms, which takes 5 V and no more:"
            " Beamfind couldn't set it back to 1 megohm. Before anything else is connected,"
            " have the user press LOCAL, and the 50 ohm key if its light is on. The next"
            f" {self.unit.name}_measure sets it back too, and ends this warning."
        )
        return [line]

    # Readings

    def _hear(
        self, ctx: SequenceContext, index: int, wait_s: float, hint: str
    ) -> tuple[str, float]:
        """The letter and number of the counter's next reading."""
        if ctx.remaining_s() < wait_s:
            hint = "The call's time limit came first"
        try:
            reply = ctx.listen(
                ReplyContract(ReplyKind.LINE, deadline_s=wait_s, until_lf=True)
            )
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {wait_s:.3g} s. {hint}."
            ) from silent
        if (parsed := _parse(reply)) is not None:
            self._known_on = ctx.unit.generation
            return parsed
        self._known_on = None
        what = f"What {self.unit.link} sent isn't one reading of a 5335A."
        if index > 1:  # those before it stand
            raise ConfigurationChanged(f"{what} {CHECK_IT}.")
        raise ToolError(
            what,
            unit=self.unit.name,
            next_step=f"{CHECK_IT[0].lower()}{CHECK_IT[1:]}. bench_log has the reply",
        )

    def _reading(
        self, letter: str, value: float, index: int, now: float, *, second: bool = False
    ) -> Reading:
        function, unit = _LETTERS.get(letter, (None, None))
        return Reading(
            display="secondary" if second else "primary",
            function=function,
            unit=unit,
            range_code=None,
            value=value,
            validity="ok",
            read_at=now,
            acquisition="fresh",
            may_be_arbitrarily_old=False,
            sample_index=index,
        )

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        letter, value = self._hear(ctx, index, READ_S, f"{NO_SIGNAL}. {CHECK_IT}")
        return [self._reading(letter, value, index, wall())]

    # Readings that Beamfind orders (see the module docstring)

    def _send(self, ctx: SequenceContext, codes: list[str]) -> None:
        """Send device commands as one message, and wait until the counter has done them."""
        ctx.send_codes([f"code.{code.lower()}" for code in codes])
        # untested: hp5335a-listen-early
        self.sleep(COMMAND_S * len(codes) + (AUTO_S if "AU1" in codes else 0))
        ctx.check_cancelled()

    def _check_it_is_one(self, ctx: SequenceContext) -> None:
        """Before the first setting on a connection, a reply in the 5335A's own form.
        Without a signal no reading comes, so the counter is asked for its settings. That
        changes none (p. 3-29)."""
        if self._known_on == ctx.unit.generation:
            return
        try:
            self._hear(ctx, 1, FIRST_S, CHECK_IT)
            return
        except NothingHeard:
            ctx.send_codes(["code.pq"])
        self.sleep(0.5)
        try:
            reply = ctx.listen(ReplyContract(ReplyKind.BINARY, deadline_s=2.0))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading, and didn't answer when it was asked for"
                f" its settings. No setting was sent. {CHECK_IT}."
            ) from silent
        first, _, rest = reply.partition(b"\n")
        if _parse(first) is not None:  # one that was done just then
            reply = rest
        if len(reply) not in SETTINGS_BYTES:
            raise ToolError(
                f"{self.unit.link} was asked for its settings and sent {len(reply)} bytes,"
                " not the 30 of a 5335A. Something else may be at that address. No setting"
                " was sent.",
                unit=self.unit.name,
                next_step="have the user check the counter's address and the bench file's"
                " link",
            )
        self._known_on = ctx.unit.generation

    def _settings(self, args: MeasureArgs) -> list[str]:
        """Every setting but a trigger level in volts, in the order they go out."""
        here, other = args.input, "B" if args.input == "A" else "A"
        auto = args.level is None
        own = {
            "S": args.slope == "-",
            "A": args.coupling == "AC",
            "X": args.tenfold,
            "F": args.lowpass,
            "Z": args.impedance == "50ohm",
        }
        return [
            _FUNCTIONS[args.function, here][0],
            *_FIXED.split(),
            _GATES[args.gate_s],
            f"{other}Z0",
            f"{other}X1",
            *(f"{here}{key}{on:d}" for key, on in own.items()),
            # The panel's levels first, or auto trigger doesn't start (p. 3-34).
            *(["TR0", "AP1", "BP1", "AU1"] if auto else ["AP0", "BP0", "AU0", "TR1"]),
        ]

    def _order(
        self,
        args: MeasureArgs,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """One reading in ``args``' settings, in place of ``read_sample``. What is under way
        from before them is given up by RE, or by the change of function."""
        if args.function == "trigger_levels":
            self._send(ctx, ["WA1", "FN14"])  # so that B's isn't lost (p. 3-34)
        elif args.function == "total":  # one for each start (add. p. 4)
            self._send(ctx, ["CY3", "WA1", "RE"] if index == 1 else ["RE"])
        elif index == 1:
            self._send(ctx, ["RE"])
        hint = NO_SIGNAL
        if args.input == "B" and args.level is None:
            hint = NO_AUTO_ON_B + NO_SIGNAL[0].lower() + NO_SIGNAL[1:]
        if args.function == "total":
            hint = f"A counter with firmware 1.0 sends no total of 0. {NO_SIGNAL}"
        expected = _FUNCTIONS[args.function, args.input][1]
        readings = []
        for letter in "AB" if expected == "A" else expected:
            got, value = self._hear(ctx, index, args.gate_s + BEYOND_GATE_S, hint)
            if got != letter:
                raise ToolError(
                    f"{self.unit.name} sent another kind of reading than was ordered."
                    " Nothing of it was used.",
                    unit=self.unit.name,
                    next_step="have the user look at its display: Error 1.0 or 1.1 is a"
                    " command that it refused. Nobody may use the panel during the call",
                )
            readings.append(
                self._reading(letter, value, index, wall(), second=letter == "B")
            )
        return readings

    def _warn(self, ctx: SequenceContext) -> None:
        for line in self._warning():
            ctx.note(line)

    # untested: hp5335a-listen-early
    def _let_it_finish(self) -> None:
        """After a call that broke off, wait as long as its commands can take."""
        if self._busy:
            self.sleep(2.0)
            self._busy = False

    def _put_back(self, ctx: SequenceContext, args: MeasureArgs) -> None:
        """1 megohm on both inputs, and a counter that goes on measuring."""
        if not ctx.wrote:  # nothing reached it, so nothing changed
            return
        back = ["AZ0", "BZ0"]  # first, in case it refuses another
        if args.function in _FOR_ONE_CALL:
            back += ["FN1", "WA0", "CY1"]
        if args.impedance == "50ohm":
            self._left_at_50 = args.input
        self._busy = True
        try:
            with ctx.cleanup():
                ctx.send_codes([f"code.{code.lower()}" for code in back])
                self._left_at_50 = None
                self.sleep(COMMAND_S * len(back))  # the next call may listen at once
                self._busy = False
        except TransportError:  # the worker reports the fault
            pass
        self._warn(ctx)
        ctx.note(OVERWRITTEN)

    def _measure(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> CounterMeasureResult:
        self._let_it_finish()
        self._check_it_is_one(ctx)
        ctx.check_cancelled()  # that may have taken 10 s, and 50 ohms is next
        try:
            self._send(ctx, self._settings(args))
            if args.level is not None:
                ctx.send(f"code.{args.input.lower()}t", {"volts": args.level})
                self.sleep(2 * COMMAND_S)
            taken = take_readings(
                self,
                ctx,
                ReadArgs(
                    mode="burst",
                    count=1 if args.function == "trigger_levels" else args.count,
                ),
                wall,
                partial(self._order, args),
            )
        finally:
            self._put_back(ctx, args)
        taken.notes += [NOT_CONFIRMED, *self._doubts(args, taken)]
        level = args.level
        return CounterMeasureResult(
            **dict(taken),
            function=args.function,
            input=args.input,
            gate_s=args.gate_s,
            trigger="auto"
            if level is None
            else round(level * (10 if args.tenfold else 1), 2),
            slope=args.slope,
            impedance=args.impedance,
            coupling=args.coupling,
            attenuator="x10" if args.tenfold else "x1",
            lowpass=args.lowpass,
        )

    def _doubts(self, args: MeasureArgs, taken: ReadResult) -> list[str]:
        """What may be wrong with a number that looks right (p. 1-2)."""
        values = [r.value for r in taken.readings if r.value is not None]
        if args.function == "trigger_levels" or not values:
            return []
        notes = [ROUGH_GATE] if args.function == "total" else []
        spread = max(values) - min(values)
        if spread > max(values) / 1000 and (args.function != "total" or spread > 2):
            notes.append(UNSTEADY)
        if args.function == "total":
            return notes
        hz = sorted(v if args.function == "frequency" else 1 / v for v in values if v)
        if not hz:
            return notes
        low, high = hz[0], hz[-1]
        most = 200e6 if (args.function, args.input) == ("frequency", "A") else 100e6
        least = 30 if args.trigger == "auto" else 0
        if args.coupling == "AC":
            least = 200e3 if args.impedance == "50ohm" else 30
        if args.lowpass:
            most = 100e3
        if low < least or high > most:
            notes.append(
                f"In these settings the counter is good for {least:g} Hz to {most:g} Hz, and"
                " a reading lies outside. Don't rely on it."
            )
        return notes

    # The tools

    @tool(name="measure", title="Measure with the counter", effect=Effect.CONFIGURE)
    async def measure(
        self, call: CallContext, args: MeasureArgs
    ) -> CounterMeasureResult:
        """Measure a frequency, a period or a total, or the trigger levels, in the settings
        you give. Each measurement begins after the settings, whatever the panel was set to.
        Check the wiring first, and know the highest voltage that the source can give
        (max_v): over 5 V rms destroys the input at 50 ohms, and at 1 megohm above 100 kHz
        too unless x10 is on. 50 ohms loads the circuit: 3.3 V drives 66 mA into it. Use it
        for a source that expects it, such as a generator set to 50 ohms. It's on only while
        the call runs.
        This overwrites what the user set at the panel, and can't notice what that was.
        Nobody should touch the panel or its knobs during the call. The panel is then locked
        but for LOCAL.
        A signal needs 50 mV rms and 30 Hz with auto trigger, 25 mV with a level, and ten times
        that at x10. At x1 it may have 5 V peak to peak at most, or 2.5 V above 100 MHz. A goes to 200 MHz for a frequency and to 100 MHz otherwise, and B to 100 MHz.
        Work out a ratio yourself, from two frequencies. For a doubtful frequency measure
        trigger_levels with the same arguments: the level should lie in the middle of the
        signal. A total counts for one gate time, and can't be started and stopped by hand.
        A call takes 6 s or more with auto trigger, and 3 s with a level. No new reading
        begins after 60 s. The counter confirms no setting: ask the user what its display
        shows. Check partial, reason and notes before using a value."""
        self._check(args)
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, call.app.wall)
        )

    def _check(self, args: MeasureArgs) -> None:
        """Refuse what the counter can't do, or what could damage it, before anything is
        sent."""

        def refuse(what: str, step: str) -> None:
            raise ToolError(
                f"{what} Nothing was sent.", unit=self.unit.name, next_step=step
            )

        key = f"input_{args.input.lower()}"
        wired, noted = self.unit.wiring.get(key, "unknown"), self.unit.noted_on(key)
        ask = f"as noted on {noted}, input {args.input} goes to {wired!r}: ask the user"
        if args.max_v > HIGH_V:
            refuse(
                f"{args.max_v:g} V is too much for the counter: with x10 it measures up to"
                f" {HIGH_V} V.",
                f"{ask} for a divider or a 10:1 probe, and give the voltage behind it",
            )
        if args.max_v > LOW_V and (args.impedance == "50ohm" or not args.tenfold):
            refuse(
                f"Over {LOW_V} V only 1Mohm with x10 is safe, and max_v is"
                f" {args.max_v:g} V.",
                f"use 1Mohm and x10. If the source can't give that much, {ask}, and"
                " give the right max_v",
            )
        if args.gate_s not in _GATES:
            refuse(f"There's no gate of {args.gate_s:g} s.", "use 0.01, 0.1 or 1")
        if (args.function, args.input) not in _FUNCTIONS:
            refuse(
                f"The counter measures a {args.function} on input A only.",
                "use input A, or measure the frequency on B",
            )
        if args.level is not None and not abs(args.level) <= LOW_V:
            most = HIGH_V if args.tenfold else LOW_V
            refuse(
                f"A trigger level of {args.trigger:g} V is outside -{most} to {most} V.",
                "give a level inside the signal",
            )

    @tool(name="status", title="Counter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Check that the counter's adapter is the one in the bench file, and show the last
        reading that Beamfind took. This asks the counter nothing. Ask the user what its
        panel shows.
        lock says whether other programs on the network were kept off the counter during the
        last call. Between calls they can use it. It's unknown until the first reading."""

        def ask(ctx: SequenceContext) -> StatusResult:
            self._warn(ctx)
            return adapter_status(self, ctx, NO_UNIT)

        return await self._passive(call, "status", ask)

    @tool(name="read", title="Take a counter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: CounterReadArgs) -> CounterReadResult:
        """Take one or more readings of whatever the counter is set to, and change nothing.
        A reading comes with its unit where the counter gives it, but not with the input
        that it's from: ask the user what the panel shows. To choose what is measured, use
        the measure tool, which changes the settings.
        A reading ended during the call, and may have begun before it. No signal means no
        reading: the call ends after 15 s and says what to check. No new reading begins
        after 60 s. Check partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    watch_listens = True

    def watch_read(self, app: App) -> Callable[[SequenceContext], CounterReadResult]:
        """It listens for one reading. In WAIT the counter keeps the last one for whoever
        listens first, however old it is (``WA1``)."""

        def read(ctx: SequenceContext) -> CounterReadResult:
            result = self._read(ctx, CounterReadArgs(), app.wall)
            old = {"may_be_arbitrarily_old": True}
            result.readings = [r.model_copy(update=old) for r in result.readings]
            return result

        return self._that_reads(read)

    def _read(
        self, ctx: SequenceContext, args: CounterReadArgs, wall: Callable[[], float]
    ) -> CounterReadResult:
        self._warn(ctx)
        self._let_it_finish()
        taken = take_readings(self, ctx, ReadArgs(mode="burst", count=args.count), wall)
        taken.notes.append(WHAT_IT_SHOWS)
        if any(reading.unit is None for reading in taken.readings):
            taken.notes.append(NO_UNIT)
        if any(reading.function == "total" for reading in taken.readings):
            taken.notes.append(OLD_TOTAL)
        return CounterReadResult(**dict(taken))
