"""Keithley's 195A and 195, behind a network adapter.

It was written from the 195A's instruction manual, 195A-901-01 Rev F, whose pages are given
here, and checked against the 195's, 195-901-01 Rev C.

**With the Model 1950 option it measures current, and Beamfind leaves that alone.** Entering it,
leaving it and changing its range move relays in the circuit (pp. 7-12 to 7-14). ``F3`` and
``F4`` select it, and so could ``H``, which presses a key (p. 4-27): none is in the catalog.
Every other ``F`` would leave it. So ``look_first`` asks for the function right before each
string of settings, the one that puts the trigger back too, and none goes out unless the
answer is volts or ohms. Somebody can still press AMPS between the answer and the string.
In current ``read`` and ``status`` work, and ``measure`` is refused.

**A string sets everything that changes a number,** in this order, since at the panel each
function brings a rate and a filter of its own (p. 2-5): function, range, rate, filter, zero,
the readings from the converter and not from its buffer, and their form.

**It measures in T1,** once for each time that it's asked to talk, so that each reading is
ordered. **The trigger then goes back to T0,** not to T6, with which the meter wakes up. A
continuous mode starts with its trigger (p. 4-18), and that of T6 is the TRIG key or a pulse,
which Beamfind can't give. So one more reading is taken after ``T0``, and thrown away: it starts
the measurements again, and with them the display. An overload froze a 197A there, and that's
why the 197 stays in ``T0``. Nobody has tried a 195A.

**Two bytes of the status word are no text:** those of the delay (p. 4-20, note 8).

**Never sent,** and not in the catalog: ``V`` and ``L1``, which calibrate the meter and store
that (pp. 4-25 and 4-26).
"""

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import Field, StrictBool

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._keithley_x import (
    KINDS,
    MAKER,
    ONE_S,
    TRIGGERS,
    Heard,
    KeithleyRow,
    KeithleyX,
    Trigger,
)
from beamfind.instruments.base import (
    SUMMARY_MAX,
    CallContext,
    IdentitySequence,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter.types import (
    MeterResult,
    Reading,
    ReadResult,
    StatusArgs,
    _last_reading,
)
from beamfind.sim.keithley_x import SimKeithley195, sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import ReplyContract, ReplyKind, TransportError
from beamfind.workers import Refused, SequenceContext

# By the number after F (p. 4-15).
_FUNCTIONS = ("VDC", "VAC", "OHMS", "ADC", "AAC", "TEMPERATURE", "TEMPERATURE")
_LETTERS = {name: letters for letters, (name, _) in KINDS.items()}
# By the number after R (Table 4-12, p. 4-17).
_AMPS = ("auto", "20uA", "200uA", "2mA", "20mA", "200mA", "2A", "2A")
_RANGES = {
    "VDC": ("auto", "20mV", "200mV", "2V", "20V", "200V", "1000V", "1000V"),
    "VAC": ("auto", "200mV", "200mV", "2V", "20V", "200V", "700V", "700V"),
    "OHMS": (
        *("auto", "20ohm", "200ohm", "2kohm", "20kohm", "200kohm"),
        *("2Mohm", "20Mohm"),
    ),
    "ADC": _AMPS,
    "AAC": _AMPS,
}
# By the number after S: the digits worth reading and the samples averaged (Table 4-13).
_RATES = (
    (3.5, 1),
    *((4.5, average) for average in (1, 2, 4, 8, 16)),
    *((5.5, average) for average in (1, 2, 4, 8)),
)
# One sample, from the trigger to the first byte (specifications).
_SAMPLE_S = {3.5: 0.017, 4.5: 0.03, 5.5: 0.114}
_FILTERS = (
    1,
    64,
    32,
    8,
)  # what each averages, by the number after P (Table 4-14, p. 4-18)
LONGEST_S = (
    8.0  # one reading that still fits in a call twice, with all that's around it
)
STANDS_STILL = (
    "Beamfind couldn't make the meter measure by itself again, so its display may stand still at"
    " an old value. If its decimal point doesn't flash, the user presses PRGM and then 9, and you"
    " take a reading."
)
# untested: keithley195-function-wait
FUNCTION_S = 2.0  # until a new function has settled, as others who drive a 195 wait

# untested: keithley195-filter
FILTERED = (
    "Nobody has checked yet that a filtered reading has nothing in it from before the call."
    " Compare it with one without the filter."
)
NOT_ZEROED = (
    "The meter's multiplexing is off, so it doesn't correct its own zero and gain. PRGM and"
    " then 2 at its panel changes that."
)
# untested: keithley195-no-option
NO_OPTION = ". AC volts need the Model 1950 option, which not every 195A has"


class MeasureArgs(ToolInput):
    function: Literal["VDC", "VAC", "OHMS"] = Field(
        description="VAC needs the meter's Model 1950 option"
    )
    range: str = Field(
        default="auto",
        description="auto. For VDC also 20mV, 200mV, 2V, 20V, 200V or 1000V. VAC lacks"
        " 20mV and ends at 700V. For OHMS 20ohm, 200ohm, 2kohm, 20kohm, 200kohm, 2Mohm or"
        " 20Mohm",
    )
    digits: float = Field(
        default=5.5,
        description="3.5, 4.5 or 5.5: how many digits are worth reading. More is slower",
    )
    average: int = Field(
        default=1,
        strict=True,
        description="Samples in each reading: 1, 2, 4 or 8, with 4.5 digits also 16, and"
        " with 3.5 only 1",
    )
    filter: StrictBool = Field(
        default=False,
        description="The meter's own FILTER, which averages 64 of those and takes 64 times"
        " as long",
    )
    rel: StrictBool | None = Field(
        default=None,
        description="Left out, ZERO stays as it is in this function. true makes what is"
        " connected now the baseline, so this call reads about 0 and later ones the"
        " difference. false switches it off",
    )
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")


class _Settings(MeterResult):
    """What the status word says."""

    function: str
    range: str | None = Field(
        description="The one in use, or auto if the meter says so. None in temperature"
    )
    digits: float = Field(description="How many digits of a value are worth reading")
    average: int = Field(description="Samples in each reading")
    filter: int = Field(
        description="How many of those the filter averages: 64 with FILTER on, 32 or 8 as"
        " the panel chooses without it, or 1"
    )
    relative: bool = Field(description="Whether ZERO is on in this function")


class MeasureResult(_Settings, ReadResult):
    """Readings that Beamfind ordered with these settings."""

    def summary(self) -> str:
        what = (
            f"{self.function}, range {self.range}, {self.digits} digits, ZERO"
            f" {'on' if self.relative else 'off'}."
        )
        return f"{what} {ReadResult.summary(self)}"[:SUMMARY_MAX]


class StatusResult(_Settings):
    model: str | None
    trigger: Trigger
    multiplexed: bool = Field(description="Whether it corrects its own zero and gain")
    notice: str | None
    last_reading: Reading | None

    def summary(self) -> str:
        text = (
            f"Keithley {self.model}: {self.function}, range {self.range},"
            f" {self.digits} digits, ZERO {'on' if self.relative else 'off'}, trigger"
            f" {self.trigger}."
        )
        if self.last_reading is not None:
            text += _last_reading(self.last_reading)
        if self.notice and self.notice not in self.notes:
            text += f" {self.notice}"
        return self._summary(text)


def _said(word: re.Match[str]) -> dict[str, str | float | bool | None]:
    """The settings in a status word, by ``_Settings``' names."""
    function = _FUNCTIONS[int(word["function"])]
    ranges = _RANGES.get(function)
    digits, average = _RATES[int(word["rate"])]
    return {
        "function": function,
        "range": ranges and ranges[int(word["range"])],
        "digits": digits,
        "average": average,
        "filter": _FILTERS[int(word["filter"])],
        "relative": word["relative"] == "1",
    }


def _takes_s(digits: float, average: int, filtered: int) -> float:
    return _SAMPLE_S[digits] * average * filtered


def _row(model: str) -> KeithleyRow:
    return KeithleyRow(
        idn_maker=MAKER,
        idn_model=model,
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        # Its own, so that one's bench report doesn't count for the other.
        profile=f"keithley{model.lower()}",
        from_manual=True,
        digits=6,
    )


class Keithley195(KeithleyX):
    model = "keithley195"
    models = (_row("195A"), _row("195"))
    catalog_file = "keithley195.json"
    family_label = "Keithley 195"
    bench_sheet = "meter-keithley"
    unsure = (
        "whether each reading that it measures is a new one, and whether its keys work while"
        " its REMOTE light is on"
    )
    untested_sentence = "Compare its first readings with the meter's display."
    identity_sequence = IdentitySequence(question="U0X")
    absent_next_step = (
        "check that the meter is on, and that its bus address is the one in the bench file's"
        " link: PRGM and then 3 at its panel shows it, 16 from the factory, and 40 or 41"
        " means that it only talks. If Beamfind says that it doesn't ask the address again"
        " by itself, ask it again with bench_identify_network, which the user approves"
    )
    rel_key = "ZERO"
    wait_s = 10.0
    if_silent = (
        "Have the user check that it's on, that its cable is in, and that its address is the"
        " one in the bench file's link. If the decimal point on its display stands still, it"
        " waits for a trigger: PRGM and then 9 at its panel ends that"
    )
    # The model, a space, then trigger, function, range, end signal, two of the buffer, rate,
    # service requests, zero, two of the delay, multiplexing, self-test, format, source, filter
    # and two for how a reply ends (Table 4-15, p. 4-20).
    # untested: keithley195-word
    word_form = re.compile(
        r"195A? ?(?P<trigger>[0-7])(?P<function>[0-6])(?P<range>[0-7])[01]..(?P<rate>\d)."
        r"(?P<relative>[01])..(?P<multiplex>[017]).[0-5](?P<source>[01])(?P<filter>[0-3])"
        r"[0-?]{2}",
        re.DOTALL,
    )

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
            unit.link,
            unit.gateway_serial,
            clock=clock,
            sleep=time.sleep,
            meter=SimKeithley195,
        )

    def look_first(self, ctx: SequenceContext) -> None:
        """The guard of the module docstring."""
        self._refuse_current(self._word(ctx))

    def _refuse_current(self, word: re.Match[str]) -> None:
        function = _FUNCTIONS[int(word["function"])]
        if function not in ("VDC", "VAC", "OHMS"):
            kind = "temperature" if function == "TEMPERATURE" else "current"
            raise ToolError(
                f"The meter is in {kind}, where Beamfind only listens, so it sent no"
                " setting.",
                unit=self.unit.name,
                next_step=f"use {self.unit.name}_read, or have the user choose volts or ohms"
                " at its panel, once the circuit can take that",
            )

    def _measure(
        self,
        ctx: SequenceContext,
        args: MeasureArgs,
        rate: int,
        wall: Callable[[], float],
    ) -> MeasureResult:
        before = self._word(ctx)
        self._refuse_current(before)
        was = _said(before)
        # One from before the call may still be under way.
        old_s = _takes_s(was["digits"], was["average"], was["filter"])
        if old_s > LONGEST_S:
            raise ToolError(
                f"The meter's settings take about {old_s:.0f} s for each reading, so one"
                " from before could still come in this call. No setting was sent.",
                unit=self.unit.name,
                next_step="have the user switch the meter off and on, once nothing is on its"
                " amps jack, which ends those settings, then call again",
            )
        ranges = _RANGES[args.function]
        asked = {
            "function": args.function,
            "digits": args.digits,
            "average": args.average,
            "filter": 64 if args.filter else 1,
        }
        # In autorange a 197A's word has the range in use, where the manual has 0. Nobody has
        # seen a 195A's, so there any range fits.
        # untested: keithley195-auto-digit
        if args.range != "auto":
            asked["range"] = args.range
        same = was["function"] == args.function
        # Each function has a baseline of its own (p. 4-18).
        rel = was["relative"] if args.rel is None and same else args.rel
        settings = [
            f"F{_FUNCTIONS.index(args.function)}",
            f"R{ranges.index(args.range)}",
            f"S{rate}",
            f"P{args.filter:d}",
            *(["Z0"] if args.rel is not None else []),
            "B0",
            "G4",
            "T1",
        ]

        def chosen(word: re.Match[str]) -> bool:
            now = _said(word)
            return now | asked == now and word["trigger"] + word["source"] == "10"

        def fits(after: re.Match[str], heard: list[Heard]) -> bool:
            now, letters = _said(after), _LETTERS[args.function]
            return (
                rel in (None, now["relative"])
                and all(one.letters == letters for one in heard)
                and all(
                    one.relative is now["relative"]
                    for one in heard
                    if one.value is not None
                )
            )

        try:
            taken, after = self._order(
                ctx,
                settings,
                args.count,
                wall,
                chosen,
                fits,
                baseline=bool(args.rel),
                range_code=ranges.index(args.range) or None,
                settles_s=max(ONE_S if same else FUNCTION_S, 1.2 * old_s),
                hint=NO_OPTION if args.function == "VAC" else "",
            )
        finally:
            self._run_again(ctx)
        if was | asked != was:
            taken.notes.append(
                f"The meter keeps these settings. Before the call it was in"
                f" {was['function']}, range {was['range']}, with {was['digits']} digits."
            )
        # untested: keithley195-trigger-back
        if before["trigger"] != "0":
            had = TRIGGERS[int(before["trigger"])]
            taken.notes.append(
                f"The meter's trigger was {had} before. Now it's continuous on talk."
            )
        if args.filter:
            taken.notes.append(FILTERED)
        if after["multiplex"] != "0":
            taken.notes.append(NOT_ZEROED)
        return MeasureResult(**dict(self._explained(taken)), **_said(after))

    # untested: keithley-display-runs
    # untested: keithley195-overload-freeze
    def _run_again(self, ctx: SequenceContext) -> None:
        """Let the meter measure by itself again, and its display with it."""
        if not ctx.wrote:  # nothing reached it, so nothing changed
            return
        again = False
        try:
            with ctx.cleanup():
                self._send(ctx, "T0")
                ctx.listen(ReplyContract(ReplyKind.LINE, 256, self.wait_s))
                again = True
        except TransportError, Refused, ToolError:  # the worker reports a fault
            pass
        if not again:
            ctx.note(STANDS_STILL)

    # The tools

    # untested: keithley-remote-keys
    @tool(name="measure", title="Take a measurement", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Take one or more readings in the function, range and rate you give, with their
        unit, each measured after this call began.
        In current this is refused, and the meter is only listened to: use the read tool. No
        call can put it into current or take it out. That's for the user at its panel.
        Check the wiring first, and take the leads off a source before a change to ohms. The
        input takes 1000 V DC or peak, and 700 V rms in VAC, but in OHMS only 250 V rms or
        360 V peak. A range is no permission. For ohms, switch the circuit off and discharge
        it first: the meter sends up to 2 mA through it.
        This overwrites what the user set at the panel, and the settings stay after the call.
        Leave rel out unless the user asks: they may have set a baseline by hand, and both
        true and false lose it.
        Nobody should use the panel during the call. If a setting changed meanwhile, no
        reading is given. The meter's REMOTE light stays on afterwards, and nobody has checked
        yet whether its keys work then.
        A call takes about 2 s, and 1 s more after a change of function. The filter makes each
        reading take 1 to 8 s, and what would take longer is refused. After a call with the
        filter, or with FILTER on at the panel, the next one waits up to 9 s first, so that
        nothing from before comes in. No new reading begins after 45 s. If the display stands
        still after an overload and the meter doesn't answer any more, have the user switch it
        off and on, once nothing is on its amps jack. Check validity, partial, reason and notes
        before using a value."""
        name, ranges = self.unit.name, _RANGES[args.function]

        def refuse(what: str, step: str) -> None:
            raise ToolError(f"{what} Nothing was sent.", unit=name, next_step=step)

        if args.range not in ranges:
            refuse(
                f"{args.range} isn't a range of {args.function}.",
                f"use {', '.join(dict.fromkeys(ranges))}",
            )
        if (args.digits, args.average) not in _RATES:
            refuse(
                f"There's no rate with {args.digits:g} digits and an average of"
                f" {args.average}.",
                "use an average of 1, 2, 4 or 8, with 4.5 digits also 16, and with 3.5 only 1",
            )
        takes_s = _takes_s(args.digits, args.average, 64 if args.filter else 1)
        if takes_s > LONGEST_S:
            refuse(
                f"With the filter that takes about {takes_s:.0f} s for each reading, which is"
                " too long for a call.",
                "use a smaller average or fewer digits, or leave the filter out",
            )
        rate = _RATES.index((args.digits, args.average))
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, rate, call.app.wall)
        )

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Ask the meter for its model, function, range, rate, filter, ZERO and trigger, and
        show the last reading that Beamfind took. This changes no setting, in current either,
        but the meter's REMOTE light comes on and stays on. It can't tell which of its front
        and rear inputs is in use, its baseline or its firmware."""

        def ask(ctx: SequenceContext) -> StatusResult:
            word, identity = self._word(ctx), ctx.unit.identity
            multiplexed = word["multiplex"] == "0"
            if not multiplexed:
                ctx.note(NOT_ZEROED)
            return StatusResult(
                **_said(word),
                model=identity.row.idn_model if identity else None,
                trigger=TRIGGERS[int(word["trigger"])],
                multiplexed=multiplexed,
                notice=self.untested(identity) if identity else None,
                last_reading=self.last_sample[0] if self.last_sample else None,
            )

        return await self._passive(call, "status", ask)
