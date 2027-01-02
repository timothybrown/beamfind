"""Keithley's 195A and 195, behind a network adapter.

It was written from the 195A's instruction manual, 195A-901-01 Rev F, whose pages are given
here, and checked against the 195's, 195-901-01 Rev C.

**It measures AC and current only with the Model 1950 option,** and nothing tells whether it has
one. Without it the range that follows would be set in another function. So for current the
function goes out first and alone, and only a status word that has it lets the rest go
(``_enter``). Entering current, leaving it and changing its range move relays in the circuit
(pp. 7-12 to 7-14), and the result says so.

``look_first`` asks for the function right before each string of settings. In temperature, or
if it can't be read, none goes out, and only ``read`` and ``status`` work.

**A string sets everything that changes a number,** in this order, since at the panel each
function brings a rate and a filter of its own (p. 2-5): function, range, rate, filter, zero,
the readings from the converter and not from its buffer, and their form.

**It wakes up in T6,** continuous on its external trigger (p. 4-13), so the first ``measure`` sends
``T0``, and the meter stays there.

**Two bytes of the status word are no text:** those of the delay (p. 4-20, note 8).

**Never sent,** and not in the catalog: ``V`` and ``L1``, which calibrate the meter and store
that (pp. 4-25 and 4-26).
"""

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, StrictBool

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._keithley_x import (
    KINDS,
    MAKER,
    ONE_S,
    TRIGGERS,
    UNKNOWN_FUNCTION,
    KeithleyRow,
    KeithleyX,
    flag,
    named,
    on_off,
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
    shown,
)
from beamfind.sim.keithley_x import SimKeithley195, sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.workers import SequenceContext

# By the number after F (p. 4-15).
_FUNCTIONS = (
    *("dc_volts", "ac_volts", "ohms", "dc_current", "ac_current"),
    *("temperature", "temperature"),
)
_CURRENT = ("dc_current", "ac_current")
_LETTERS = {name: letters for letters, (name, unit) in KINDS.items() if unit != "dB"}
# By the number after R (Table 4-12, p. 4-17).
_AMPS = (2e-3, 0.02, 0.2, 2.0, 2.0)
_RANGES: dict[str, tuple[str | float, ...]] = {
    "dc_volts": ("auto", 0.02, 0.2, 2.0, 20.0, 200.0, 1000.0, 1000.0),
    "ac_volts": ("auto", 0.2, 0.2, 2.0, 20.0, 200.0, 700.0, 700.0),
    "ohms": ("auto", 20.0, 200.0, 2e3, 2e4, 2e5, 2e6, 2e7),
    # untested: keithley195-current
    "dc_current": ("auto", 2e-5, 2e-4, *_AMPS),
    "ac_current": ("auto", 2e-4, 2e-4, *_AMPS),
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
NO_OPTION = (
    ". AC volts and current need the Model 1950 option, which not every 195A has"
)


class MeasureArgs(ToolInput):
    function: Literal[*_RANGES] = Field(
        description="AC and current need the meter's Model 1950 option. ohms has 2 or 4"
        " wires, by the leads"
    )
    range: Literal["auto"] | float = Field(
        default="auto",
        description='"auto", or 0.02, 0.2, 2, 20, 200 or 1000 V. ac_volts lacks 0.02 and ends'
        " at 700. For ohms 20 to 2e7, and for dc_current 2e-5 to 2 A, in decades."
        " ac_current lacks 2e-5",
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
    range: float | str | None = Field(
        description="The one in use, or auto if the meter says so. None in temperature"
    )
    digits: float | str = Field(
        description="How many digits of a value are worth reading"
    )
    average: int | str = Field(description="Samples in each reading")
    filter: int | str = Field(
        description="How many of those the filter averages: 64 with FILTER on, 32 or 8 as"
        " the panel chooses without it, or 1"
    )
    relative: bool | None = Field(description="Whether ZERO is on in this function")


class MeasureResult(_Settings, ReadResult):
    """Readings that Beamfind ordered with these settings."""

    def summary(self) -> str:
        what = (
            f"{self.function}, range {shown(self.range)}, {self.digits} digits, ZERO"
            f" {on_off(self.relative)}."
        )
        return f"{what} {ReadResult.summary(self)}"[:SUMMARY_MAX]


class StatusResult(_Settings):
    model: str | None
    trigger: str
    multiplexed: bool | None = Field(
        description="Whether it corrects its own zero and gain"
    )
    notice: str | None
    last_reading: Reading | None

    def summary(self) -> str:
        text = (
            f"Keithley {self.model}: {self.function}, range {shown(self.range)},"
            f" {self.digits} digits, ZERO {on_off(self.relative)}, trigger"
            f" {self.trigger}."
        )
        if self.last_reading is not None:
            text += _last_reading(self.last_reading)
        if self.notice and self.notice not in self.notes:
            text += f" {self.notice}"
        return self._summary(text)


def _said(word: re.Match[str]) -> dict[str, Any]:
    """The settings in a status word, by ``_Settings``' names."""
    function = named(_FUNCTIONS, word["function"])
    ranges = _RANGES.get(function)
    unknown = f"unknown ({word['rate']})"
    digits, average = named(_RATES, word["rate"], (unknown, unknown))
    return {
        "function": function,
        "range": ranges and named(ranges, word["range"]),
        "digits": digits,
        "average": average,
        "filter": named(_FILTERS, word["filter"]),
        "relative": flag(word["relative"]),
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
    display = "led numeric red"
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
    # The model, a space and 18 bytes: trigger, function, range, end signal, two of the buffer, rate,
    # service requests, zero, two of the delay, multiplexing, self-test, format, source, filter
    # and two for how a reply ends (Table 4-15, p. 4-20).
    # untested: keithley195-word
    word_form = re.compile(
        r"195A?+ ?+(?P<trigger>.)(?P<function>.)(?P<range>.)...(?P<rate>.)."
        r"(?P<relative>.)..(?P<multiplex>.)..(?P<source>.)(?P<filter>.)..",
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
        self._refuse_others(self._word(ctx))

    def _refuse_others(self, word: re.Match[str]) -> None:
        function = named(_FUNCTIONS, word["function"])
        if function not in _RANGES:
            kind = "temperature" if function == "temperature" else UNKNOWN_FUNCTION
            raise ToolError(
                f"The meter is in {kind}, where Beamfind only listens, so it sent no"
                " setting.",
                unit=self.unit.name,
                next_step=f"use {self.unit.name}_read, or have the user choose volts or ohms"
                " at its panel",
            )

    # untested: keithley195-no-option
    def _enter(self, ctx: SequenceContext, function: str) -> None:
        """Into current, with nothing else in the string."""
        self.look_first(ctx)
        with self.noting_current(ctx, True):  # but not if it didn't go
            self._string(ctx, f"F{_FUNCTIONS.index(function)}")
            now = named(_FUNCTIONS, self._word(ctx)["function"])
            if now != function:
                raise ToolError(
                    f"The meter didn't go to {function}, and is in {now}. No other setting"
                    " was sent, and no reading is given.",
                    unit=self.unit.name,
                    next_step=f"look at its display{NO_OPTION}",
                )

    def _measure(
        self,
        ctx: SequenceContext,
        args: MeasureArgs,
        rate: int,
        wall: Callable[[], float],
    ) -> MeasureResult:
        before = self._word(ctx)
        self._refuse_others(before)
        was = _said(before)
        # One from before the call may still be under way.
        rate_was = named(_RATES, before["rate"], (5.5, 8))
        old_s = _takes_s(*rate_was, named(_FILTERS, before["filter"], 64))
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
        # AC current has no R1 (Table 4-12), and its lowest is R2.
        lowest = 2 if (args.function, args.range) == ("ac_current", 2e-4) else 0
        code = ranges.index(args.range, lowest)
        settings = [
            f"F{_FUNCTIONS.index(args.function)}",
            f"R{code}",
            f"S{rate}",
            f"P{args.filter:d}",
            *(["Z0"] if args.rel is not None else []),
            "B0",
            "G4",
        ]

        def chosen(word: re.Match[str]) -> bool:
            now = _said(word)
            fixed = args.range in ("auto", now["range"])
            return fixed and now["function"] == args.function and word["source"] == "0"

        amps = {args.function, was["function"]} & {*_CURRENT}
        if not same and args.function in amps:
            self._enter(ctx, args.function)
        # untested: keithley195-overload-freeze
        taken, after = self._order(
            ctx,
            before,
            settings,
            args.count,
            wall,
            chosen,
            _LETTERS[args.function],
            rel,
            baseline=bool(args.rel),
            range_code=code or None,
            settles_s=max(ONE_S if same else FUNCTION_S, 1.2 * old_s),
            hint=NO_OPTION if args.function == "ac_volts" else "",
            opens=bool(amps) and not (same and was["range"] == args.range),
            # The one that waits in the meter, and one that began while it settled.
            drops=1 if same else 2,
        )
        said = _said(after)
        if was | asked != was:
            taken.notes.append(
                f"The meter keeps these settings. Before the call it was in"
                f" {was['function']}, range {shown(was['range'])}, with {was['digits']} digits."
            )
        if any(said[name] != asked[name] for name in ("digits", "average", "filter")):
            taken.notes.append(
                f"The meter measured with {said['digits']} digits, an average of"
                f" {said['average']} and a filter of {said['filter']}, not all as asked."
            )
        if said["filter"] != 1:
            taken.notes.append(FILTERED)
        if after["multiplex"] in ("1", "7"):
            taken.notes.append(NOT_ZEROED)
        return MeasureResult(**dict(self._explained(taken)), **said)

    # The tools

    # untested: keithley-remote-keys
    @tool(name="measure", title="Take a measurement", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Take one or more readings in the function, range and rate you give, with their
        unit, each measured after this call began.
        Check the wiring first, and take the leads off a source before a change to ohms. The
        input takes 1000 V DC or peak, and 700 V rms in AC, but in ohms only 250 V rms or
        360 V peak. A range is no permission. For ohms, switch the circuit off and discharge
        it first: the meter sends up to 2 mA through it.
        Current goes through the AMPS jack, in series: at most 2 A, from no more than 250 V. A
        change into, within or out of current can open that circuit. If something is
        connected there, ask the user first.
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
                f"{shown(args.range)} isn't a range of {args.function}.",
                f"use {', '.join(dict.fromkeys(map(shown, ranges)))}",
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
        show the last reading that Beamfind took. This changes no setting, but
        the meter's REMOTE light comes on and stays on. It can't tell which of its front
        and rear inputs is in use, its baseline or its firmware."""

        def ask(ctx: SequenceContext) -> StatusResult:
            word, identity = self._word(ctx), ctx.unit.identity
            multiplexed = {"0": True, "1": False, "7": False}.get(word["multiplex"])
            if multiplexed is False:
                ctx.note(NOT_ZEROED)
            return StatusResult(
                **_said(word),
                model=identity.row.idn_model if identity else None,
                trigger=named(TRIGGERS, word["trigger"]),
                multiplexed=multiplexed,
                notice=self.untested(identity) if identity else None,
                last_reading=self.last_sample[0] if self.last_sample else None,
            )

        return await self._passive(call, "status", ask)
