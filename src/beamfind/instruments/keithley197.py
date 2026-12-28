"""Keithley's 197, 197A, 175 and 175A with their IEEE-488 interface, behind a network adapter.

It was written from the 197's interface manual, 1973-901-01 Rev C, whose pages are given here,
and from the 175's, 1753-901-01 Rev E ("1753"). "UM" is the 197A's users manual, 197A-901-01
Rev C. The codes are the same on both. The 175 has a digit less in its readings, and its status
word lacks one for the data logger (1753 pp. 3-12 and 3-14).

**The function is a button on the panel, and no code changes it.** Only the volts and ohms ranges,
REL, dB and the trigger can be set (p. 4-4). So no message puts the meter into current or takes it
out, or changes a current range. In current ``measure`` is refused, and ``read`` listens.

**It stays in ``T0``,** in which it measures by itself, as from power-on. ``T1``, one measurement
for each time that it's asked to talk, isn't in the catalog: after an overload in ``T1``, the
``T0`` that ended it froze a real 197A 3 times out of 7 (bench 2026-12-27). It answered nothing any
more until it was switched off and on. In ``T0`` it sends each reading once, and the next one
0.32 s later, so what comes after the one that's thrown away is as new as in ``T1``. ``T0`` goes
out only if another program had chosen another trigger.

**In autorange the status word has the range in use** (bench 2026-12-27), where the manual has 0
(p. 4-7). So nothing tells whether AUTO is on, and the digit can change by itself. The one button
for megohms has three ranges, and with open leads the digit was 7. So 5, 6 and 7 are taken for
2, 20 and 200 megohms.

**A range that was set stays,** and the buttons still show the old one, by which the meter goes from
power-on (p. 4-5). The manual doesn't say what a button does after that.

**REL takes the next reading as its baseline** (UM p. 2-6) and the meter doesn't tell it. There's one
baseline, which belongs to the function that it was set in. So ``measure`` leaves REL alone
unless it's asked. If it's asked for a baseline, it switches REL off first, and on again once
nothing from before the call can become the baseline.

**Never sent,** and not in the catalog: ``V``, which calibrates the range at once, and ``L0``, which
stores that (pp. 4-12 to 4-14).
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
    TRIGGERS,
    Heard,
    KeithleyRow,
    KeithleyX,
    Trigger,
)
from beamfind.instruments.base import (
    NOT_REPORTED,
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
from beamfind.sim.keithley_x import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.workers import SequenceContext

# The letters of the status word's function digit, by Figure 4-1 (p. 4-7). 3 is none.
_FUNCTIONS = dict(zip("0124567", KINDS, strict=True))
# The ranges in the order of their codes, R0 to R5 (Table 4-4, p. 4-6). In current the
# buttons alone choose them, and the word has 1 to 6.
_VOLTS = ("auto", "200mV", "2V", "20V", "200V", "1000V")
# untested: keithley197-megohms
_OHMS = ("auto", "200ohm", "2kohm", "20kohm", "200kohm", "Mohm", "Mohm", "Mohm")
_AMPS = ("auto", "200uA", "2mA", "20mA", "200mA", "2A", "10A")

RANGE_IN_USE = "The one in use. The meter doesn't tell whether AUTO is on"
RANGE_STAYS = (
    "The meter stays in this range, whatever its range buttons show, until another one is set"
    " or it's switched off and on."
)
STILL_RANGING = (
    "With AUTO on, an overload can mean that the meter was still looking for its range. Measure"
    " once more."
)
OTHER_TRIGGER = (
    "The meter's trigger was {} before. Now it's continuous on talk, as from power-on."
)


Range = Literal[
    *("auto", "200mV", "2V", "20V", "200V", "1000V"),
    *("200ohm", "2kohm", "20kohm", "200kohm", "Mohm"),
]


def _ranges(function: str) -> tuple[str, ...]:
    if function in ("DCA", "ACA"):
        return _AMPS
    return _OHMS if function == "OHM" else _VOLTS


class MeasureArgs(ToolInput):
    range: Range | None = Field(
        default=None,
        description="Left out, it stays as it is. It has to go with the function at the"
        " panel. 1000V is 750 V in AC. Mohm is 2, 20 or 200 Mohm, as the meter chooses",
    )
    db: StrictBool | None = Field(
        default=None,
        description="Volts in dB. Left out, it stays as it is. Not in ohms",
    )
    rel: StrictBool | None = Field(
        default=None,
        description="Left out, REL stays as it is. true makes what is connected now the"
        " baseline, so this call reads about 0 and later ones the difference. false"
        " switches it off",
    )
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")


class MeasureResult(ReadResult):
    """Readings that Beamfind ordered."""

    function: str = Field(description="As it was chosen at the panel")
    range: str = Field(description=RANGE_IN_USE)
    relative: bool = Field(
        description="Whether REL was on, so that no value is the input's"
    )

    def summary(self) -> str:
        what = f"{self.function}, range {self.range}, REL {'on' if self.relative else 'off'}."
        return f"{what} {super().summary()}"[:SUMMARY_MAX]


class StatusResult(MeterResult):
    model: str | None
    function: str = Field(description="As it's chosen at the panel")
    range: str = Field(description=RANGE_IN_USE)
    relative: bool = Field(description="Whether REL is on")
    trigger: Trigger
    notice: str | None
    last_reading: Reading | None

    def summary(self) -> str:
        text = (
            f"Keithley {self.model}: {self.function}, range {self.range},"
            f" REL {'on' if self.relative else 'off'}, trigger {self.trigger}."
        )
        if self.last_reading is not None:
            text += _last_reading(self.last_reading)
        if self.notice and self.notice not in self.notes:
            text += f" {self.notice}"
        return self._summary(text)


def _row(model: str, digits: int, waits_s: float | None = None) -> KeithleyRow:
    return KeithleyRow(
        idn_maker=MAKER,
        idn_model=model,
        pid=None,
        name_seen=waits_s is not None,
        # The meter can't say which firmware it has, so this holds for each one, and for a 197
        # as for a 197A, which give the same word. Tried was all but AC amps (2026-12-27).
        bench_checked=frozenset(() if waits_s is None else {NOT_REPORTED}),
        # Its own, so that one's bench report doesn't count for the other.
        profile=f"keithley{model}",
        from_manual=True,
        digits=digits,
        waits_s=waits_s,
    )


class Keithley197(KeithleyX):
    model = "keithley197"
    # A 197A says 197 (bench 2026-12-27), and by its manual a 175A says 175.
    models = (_row("197", 6, waits_s=0.5), _row("175", 5))
    catalog_file = "keithley197.json"
    family_label = "Keithley 197/175"
    bench_sheet = "meter-keithley"
    checked_text = "one 197A, whose firmware is not reported"
    untested_sentence = (
        "Nobody has tried a 175. Compare its first readings with the meter's display."
    )
    identity_sequence = IdentitySequence(question="U0X")
    absent_next_step = (
        "check that the meter is on, on line power, since its interface doesn't work from the"
        " battery, and that its bus address is the one in the bench file's link: 20 from the"
        " factory for a 197 and 24 for a 175. If Beamfind says that it doesn't ask the address"
        " again by itself, ask it again with bench_identify_network, which the user approves"
    )
    rel_key = "REL"
    wait_s = 5.0
    if_silent = (
        "Have the user check that it's on, on line power, since its interface doesn't work from"
        " the battery, that its cable is in, and that its address is the one in the bench"
        " file's link. If another program left it waiting for a trigger, switching it off and"
        " on ends that"
    )
    # The function, the range, REL, how a reply ends, the trigger, the logger on a 197, two
    # masks for service requests and the last character of a reply (Figure 4-1, p. 4-7; 1753
    # p. 3-12).
    word_form = re.compile(
        r"(?:(197)|175)(?P<function>[0-24-7])(?P<range>[0-5]|(?<=[245])6|(?<=2)7)"
        r"(?P<relative>[01])[01](?P<trigger>[0-5])(?(1)[01])\d{4}[0-?]"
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
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    def _measure(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        before = self._word(ctx)
        now = _FUNCTIONS[before["function"]]
        self._check(args, now)
        settings, wanted = [], now
        if args.db not in (None, now.endswith("D")):  # it can change the range as well
            settings.append(f"D{args.db:d}")
            wanted = now[:2] + ("D" if args.db else "V")
        code = None  # any range fits but for a fixed one that was asked for
        if args.range is not None:
            index = _ranges(now).index(args.range)
            settings.append(f"R{index}")
            code = str(index) if index else None
        if args.rel is not None:
            settings.append("Z0")
        settings += ["G0"] if before["trigger"] == "0" else ["G0", "T0"]
        # Another function has a baseline of its own, or none.
        rel = args.rel
        if rel is None and wanted == now:
            rel = before["relative"] == "1"

        def chosen(word: re.Match[str]) -> bool:
            return (
                (code is None or args.range == _ranges(wanted)[int(word["range"])])
                and word["trigger"] == "0"
                and _FUNCTIONS[word["function"]] == wanted
            )

        def fits(after: re.Match[str], heard: list[Heard]) -> bool:
            on = after["relative"] == "1"
            return (
                rel in (None, on)
                and all(one.letters == wanted for one in heard)
                and all(one.relative is on for one in heard if one.value is not None)
            )

        taken, after = self._order(
            ctx,
            settings,
            args.count,
            wall,
            chosen,
            fits,
            baseline=bool(args.rel),
            range_code=int(code or 0) or None,
        )
        if args.range not in (None, "auto"):
            taken.notes.append(RANGE_STAYS)
        # untested: keithley-auto-overload
        if code is None and any(one.value is None for one in taken.readings):
            taken.notes.append(STILL_RANGING)
        if before["trigger"] != "0":
            had = TRIGGERS[int(before["trigger"])]
            taken.notes.append(OTHER_TRIGGER.format(had))
        return MeasureResult(
            **dict(self._explained(taken)),
            function=KINDS[wanted][0],
            range=_ranges(wanted)[int(after["range"])],
            relative=after["relative"] == "1",
        )

    def _check(self, args: MeasureArgs, now: str) -> None:
        """Refuse what the function at the panel can't do, before any setting goes out."""

        def refuse(what: str, step: str) -> None:
            raise ToolError(
                f"{what} No setting was sent.", unit=self.unit.name, next_step=step
            )

        if now in ("DCA", "ACA"):
            refuse(
                "The meter is in current, where Beamfind only listens.",
                f"use {self.unit.name}_read, or have the user choose volts or ohms at its panel",
            )
        kind = "ohms" if now == "OHM" else "volts"
        if args.range not in (None, *_ranges(now)):
            refuse(
                f"The meter is in {kind}, and {args.range} isn't a range of {kind}.",
                f"use {', '.join(dict.fromkeys(_ranges(now)))}, or have the user choose the"
                " function at the panel",
            )
        if args.db and now == "OHM":
            refuse(
                "The meter is in ohms, and dB works only in volts.",
                "leave db out, or have the user choose volts at the panel",
            )

    # The tools

    @tool(name="measure", title="Take a measurement", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Take one or more readings, with their unit, each measured after this call began.
        The function is a button on the meter's panel: DC or AC volts, or ohms. No message
        can choose it, so ask the user to press it. In current this is refused: use the read
        tool.
        Check the wiring first, and take the leads off a source before the user chooses ohms.
        The input takes 1000 V DC or peak and 750 V rms, but on the 200mV and 2V ranges more
        than 300 V rms for no longer than 10 s in a minute. In ohms it takes 350 V rms. A range
        is no permission. For ohms, switch the circuit off and discharge it first.
        The range, dB and REL that you set stay after the call, and the range buttons don't
        show it. Leave REL out unless the user asks: they may have set a baseline by hand, and
        both true and false lose it.
        Nobody should use the panel during the call. If a setting changed meanwhile, no
        reading is given. The meter's RMT sign stays on afterwards. The buttons for the
        function, AC/DC and the ranges still work then, but the REL and dB keys do nothing:
        use rel and db in their place.
        A call takes about 2 s, and 0.3 s more for each further reading. On a 175 that's up to
        3 s and 1 s. No new reading begins after 45 s. Check validity, partial, reason and
        notes before using a value."""
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, call.app.wall)
        )

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Ask the meter for its model, function, range in use, REL and trigger, and show the
        last reading that Beamfind took. This changes no setting, but the meter's RMT sign
        comes on and stays on. It can't tell whether AUTO is on, its input, REL's baseline or
        its firmware."""

        def ask(ctx: SequenceContext) -> StatusResult:
            word, identity = self._word(ctx), ctx.unit.identity
            function = _FUNCTIONS[word["function"]]
            return StatusResult(
                model=identity.row.idn_model if identity else None,
                function=KINDS[function][0],
                range=_ranges(function)[int(word["range"])],
                relative=word["relative"] == "1",
                trigger=TRIGGERS[int(word["trigger"])],
                notice=self.untested(identity) if identity else None,
                last_reading=self.last_sample[0] if self.last_sample else None,
            )

        return await self._passive(call, "status", ask)
