"""What the drivers of Keithley's old GPIB meters share, such as the 197's: strings of codes
that ``X`` carries out, the status word, the form of a reading and the order of a measurement.

Each family has a catalog, a status word and a ``measure`` tool of its own. The pages here are
those of the 197's interface manual, 1973-901-01 Rev C.

**It says who it is with ``U0X``:** the next message is its status word, once, which begins
with the model number (p. 4-7). That changes no setting, but the meter goes to remote.

**A status word can come where a reading should,** if nobody read it. It has another form, so
``_hear`` drops it and listens again.

**A reading says what it is:** ``N``, ``O`` for an overflow or ``Z`` for one that's relative to a
baseline, then the function in three letters, which gives the unit, then the number (p. 4-10).
What stands after an ``O`` may look like a number, and is never shown.

**How old a reading is, the manuals don't say.** Being asked to talk is the trigger, but the
meter may first send one that was done before. So ``read``, which only listens, marks each as
one that may be old, and ``_order`` takes these steps:

1. the settings, with one measurement for each time that the meter is asked to talk (``T1``);
2. a wait until a measurement that was under way must be done, since T1 may not end it;
3. a reading, which is thrown away: it may be from before. Asking for it orders the next one.
   For a new baseline, REL goes on now, and the first reading with a ``Z`` is what was stored;
4. the readings that count;
5. the status word again: every reading has to fit it, and it has to fit what was sent. A
   string with one code that the meter doesn't know is ignored whole (p. 4-3), and only this
   shows it;
6. the trigger that it wakes up with, and one more reading, thrown away: by p. 4-6 only being
   asked to talk starts the measurements again, and with them the display.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal, NamedTuple

from pydantic import Field

from beamfind.effects import Effect
from beamfind.instruments.base import (
    NOT_REPORTED,
    CallContext,
    Identity,
    NotAName,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter.driver import MeterDriver
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
)
from beamfind.transports.base import (
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Vxi11
from beamfind.workers import IDN_ENTRY, Refused, SequenceContext

MAKER = "Keithley"
# Builder's numbers. How long to wait for one reading; how long one measurement can take, 1 s
# on a 175 in ohms (its specifications); and when an order begins no new one, so that there's
# time for its last steps.
WAIT_S = 5.0
ONE_S = 1.0
ORDER_S = 45.0

# What the three letters say (p. 4-10): our name for the function, and the unit.
KINDS = {
    "DCV": ("VDC", "V"),
    "ACV": ("VAC", "V"),
    "OHM": ("OHMS", "ohm"),
    "DCA": ("ADC", "A"),
    "ACA": ("AAC", "A"),
    "DCD": ("VDC_DB", "dB"),
    "ACD": ("VAC_DB", "dB"),
}
_READING = re.compile(r"([NZ])([A-Z]{3})([+-](?=[\d.]+E)\d*\.\d*E[+-]\d)")
# untested: keithley-overflow
_OVERFLOW = re.compile(r"O([A-Z]{3})[ -~]*")
# For what comes in place of the status word: any reading, a word without its model number, and
# any Keithley's.
_ANY_READING = re.compile(r"(?:\d{3},)?(?:[NOZ][A-Z]{3})?[+-][\d.]+E[+-]?\d+")
_NO_MODEL = re.compile(r"\d{9,10}[0-?]")
_ANY_WORD = re.compile(r"(\d{3}A?) ?\d{9,}.*", re.DOTALL)

BASELINE = (
    "It's relative: the meter subtracted a baseline that it doesn't tell, so the input itself"
    " can be at any voltage."
)
# untested: keithley-read-may-be-old
MAY_BE_OLD = (
    "The first of these readings may have waited in the meter for any time, so go by the last"
    " one. Nobody has checked yet how old that can be: compare it with the display, or use"
    " the measure tool."
)
DB_REFERENCE = (
    "dB is against 1 mW in a reference impedance: 600 ohms after power-on, but on a 197A"
    " somebody can choose another at the panel, and the meter doesn't tell which."
)
CHECK_IT = (
    "Have the user check that it's on, on line power, since its interface doesn't work from"
    " the battery, that its cable is in, and that its address is the one in the bench file's"
    " link. If another program left it waiting for a trigger, switching it off and on ends that"
)
REL_MAY_BE_ON = (
    "REL may still be on, and the next reading would become its baseline: have the user look"
    " for its sign, and switch it off."
)
STANDS_STILL = (
    "Beamfind couldn't make the meter measure by itself again, so its display may stand still at"
    " an old value. The next measure call tries again, or the user switches it off and on."
)


@dataclass(frozen=True, kw_only=True)
class KeithleyRow(MeterModelRow):
    """A model, with the digits in each of its readings."""

    digits: int


class Heard(NamedTuple):
    """One reading: its function in the meter's letters, and no value for an overflow."""

    letters: str
    relative: bool
    value: float | None


def parse_reading(text: str, digits: int) -> Heard | None:
    """The reading that ``text`` is, whole and with this many digits, or None."""
    if (over := _OVERFLOW.fullmatch(text)) and over[1] in KINDS:
        return Heard(over[1], False, None)
    found = _READING.fullmatch(text)
    if found is None or found[2] not in KINDS:
        return None
    if sum(c.isdigit() for c in found[3].partition("E")[0]) != digits:
        return None
    return Heard(found[2], found[1] == "Z", float(found[3]))


class KeithleyReadArgs(ToolInput):
    count: int = Field(
        default=2,
        strict=True,
        ge=1,
        description="Readings to take. The first may be an old one, so go by the last",
    )


class KeithleyX(MeterDriver):
    """The base of these meters. A family sets ``word_form``, its status word, and
    ``wakes_with``, the trigger that it has from power-on."""

    word_form: ClassVar[re.Pattern[str]]
    wakes_with: ClassVar[str] = "T0"

    vid = None
    reached_by = (Vxi11(behind_adapter=True),)
    checked_text = None
    suggested_name = "dmm"
    wiring_keys = frozenset({"input"})

    # Who it is

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """The model number that begins the status word, also another Keithley's."""
        text = reply.strip()
        found = _ANY_WORD.fullmatch(text)
        if found is None:
            return []
        ours = cls.row_for(MAKER, found[1]) is not None
        if ours and not cls.word_form.fullmatch(text):
            return []
        return [MAKER, found[1], "none", NOT_REPORTED]

    @classmethod
    def _check_form(cls, reply: str, unit: str | None = None) -> None:
        text, asked = reply.strip(), cls.identity_question()
        if _ANY_READING.fullmatch(text):
            raise NotAName(
                f"its answer to {asked} was a reading and not its status word",
                unit=unit,
                command=asked,
                next_step="call this again. If that goes on, have the user switch the meter"
                " off and on, and check that the adapter puts it in remote: its RMT sign"
                " comes on",
            )
        if _NO_MODEL.fullmatch(text):
            raise ToolError(
                f"its answer to {asked} came without its model number, as another program"
                " can have set it",
                unit=unit,
                command=asked,
                next_step="have the user switch the meter off and on, which ends that, then"
                " call this again",
            )

    def check_identity(self, reply: str) -> Identity:
        self._check_form(reply, self.unit.name)
        return super().check_identity(reply)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        cls._check_form(reply)
        return super().found_identity(reply)

    # Codes, the status word and readings

    # untested: keithley-lf-after-x
    def _send(self, ctx: SequenceContext, *codes: str) -> None:
        """One string of codes, which X carries out. A line feed follows it."""
        ctx.send_codes([f"code.{code.lower()}" for code in (*codes, "X")])

    def _word(self, ctx: SequenceContext) -> re.Match[str]:
        """The status word, which is checked as an identity each time."""
        found = self.word_form.fullmatch(ctx.query(IDN_ENTRY).strip())
        assert found is not None  # or its identity had been refused
        return found

    def _listen(self, ctx: SequenceContext) -> str:
        try:
            heard = ctx.listen(ReplyContract(ReplyKind.LINE, 256, WAIT_S))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {WAIT_S:g} s. {CHECK_IT}."
            ) from silent
        return heard.decode("latin-1").strip()

    def _hear(self, ctx: SequenceContext) -> Heard:
        """The meter's next reading. Nothing else is ever taken, or shown, for one."""
        text = self._listen(ctx)
        if self.word_form.fullmatch(text):
            text = self._listen(ctx)
        identity = ctx.unit.identity
        assert identity is not None and isinstance(identity.row, KeithleyRow)
        heard = parse_reading(text, identity.row.digits)
        if heard is None:
            raise ToolError(
                f"What {self.unit.link} sent isn't one reading of a {self.family_label}.",
                unit=self.unit.name,
                next_step="have the user check the meter's address and the bench file's link."
                " If another program changed what it sends, such as to its data logger's"
                " readings, switching it off and on puts that back. bench_log has the reply",
            )
        return heard

    def _reading(
        self,
        heard: Heard,
        index: int,
        now: float,
        *,
        old: bool,
        range_code: int | None = None,
    ) -> Reading:
        function, unit = KINDS[heard.letters]
        return Reading(
            display="primary",
            function=function,
            unit=unit,
            range_code=range_code,
            value=heard.value,
            validity="overload" if heard.value is None else "ok",
            read_at=now,
            acquisition="latest" if old else "fresh",
            may_be_arbitrarily_old=old,
            sample_index=index,
            not_the_input=BASELINE if heard.relative else None,
        )

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        # untested: keithley-read-may-be-old
        return [self._reading(self._hear(ctx), index, wall(), old=True)], before

    # Readings that Beamfind orders (see the module docstring)

    def _order(
        self,
        ctx: SequenceContext,
        settings: list[str],
        count: int,
        wall: Callable[[], float],
        fits: Callable[[re.Match[str], list[Heard]], bool],
        *,
        baseline: bool = False,
        range_code: int | None = None,
    ) -> tuple[ReadResult, re.Match[str]]:
        """``count`` readings in these settings, and the status word after them. ``fits``
        says whether that is what was asked for and each reading fits it. With
        ``baseline``, what the input has now becomes the baseline first."""
        heard: list[Heard] = []

        def sample(
            ctx: SequenceContext,
            before: MeterConfiguration,
            latest: bool,
            index: int,
            wall: Callable[[], float],
        ) -> tuple[list[Reading], MeterConfiguration]:
            heard.append(one := self._hear(ctx))
            return [
                self._reading(one, index, wall(), old=False, range_code=range_code)
            ], before

        try:
            self._send(ctx, *settings, "G0", "T1")
            # untested: keithley-first-after-t1
            self.sleep(ONE_S)
            self._hear(ctx)
            if baseline:
                self._store_baseline(ctx)
            ctx.check_cancelled()
            args = ReadArgs(mode="burst", count=count, timeout_s=ORDER_S)
            taken = take_readings(self, ctx, args, wall, sample)
            after = self._word(ctx)
            if not fits(after, heard):
                raise ToolError(
                    f"{self.unit.name}'s settings weren't the ones that were asked for all"
                    " the time, so its readings aren't given.",
                    unit=self.unit.name,
                    next_step="have the user leave its panel alone during the call, then call"
                    " again. If that goes on, it doesn't take one of the codes, which"
                    " bench_log has",
                )
            return taken, after
        except BaseException:
            self.last_sample = []  # nobody may be shown what wasn't given
            raise
        finally:
            self._run_again(ctx)

    # untested: keithley-rel-baseline
    def _store_baseline(self, ctx: SequenceContext) -> None:
        """REL on, with what the input has now as its baseline: the next reading is stored,
        and comes with a Z. One that was done before Z1 came can stand before it. If none
        can be stored, REL goes off again, or a later input would become the baseline."""
        stored = off = False
        try:
            self._send(ctx, "Z1")
            for _ in range(2):
                one = self._hear(ctx)
                stored = one.relative
                if stored or one.value is None:
                    break
        finally:
            if not stored:
                try:
                    with ctx.cleanup():
                        self._send(ctx, "Z0")
                        off = self._word(ctx)["relative"] == "0"
                except TransportError, Refused, ToolError:
                    pass
                ctx.note("REL is off again." if off else REL_MAY_BE_ON)
        if not stored:
            raise ToolError(
                "What's connected can't be the baseline: the meter gave an overload, or no"
                " reading that it had stored. No reading is given.",
                unit=self.unit.name,
                next_step="choose a range that fits what's connected, then call again",
            )

    # untested: keithley-display-runs
    def _run_again(self, ctx: SequenceContext) -> None:
        """Let the meter measure by itself again, and its display with it."""
        if not ctx.wrote:  # nothing reached it, so nothing changed
            return
        again = False
        try:
            with ctx.cleanup():
                self._send(ctx, self.wakes_with)
                ctx.listen(ReplyContract(ReplyKind.LINE, 256, WAIT_S))
                again = True
        except TransportError, Refused:  # the worker reports a fault
            pass
        if not again:
            ctx.note(STANDS_STILL)

    # The tool that all of them have alike

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: KeithleyReadArgs) -> ReadResult:
        """Take readings of whatever the meter is set to, current included, with their unit.
        No setting is sent, so all of them stay as they are. On a new connection the meter
        is asked who it is first, which puts its RMT sign on.
        The first reading may have waited in the meter for any time, so take two or more
        after a change and go by the last. For one that surely began after the call, use
        the measure tool. A reading that's relative to a baseline says so, and the meter
        doesn't tell the baseline.
        If the meter waits for a trigger that another program chose, no reading comes: the
        call ends after 5 s and says what to check. No new reading begins after 45 s. Check
        validity, partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    def _read(
        self, ctx: SequenceContext, args: KeithleyReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        how = ReadArgs(mode="burst", count=args.count, timeout_s=ORDER_S)
        taken = take_readings(self, ctx, how, wall)
        taken.statistics.clear()  # an old one among them would spoil the mean
        taken.notes.append(MAY_BE_OLD)
        return self._explained(taken)

    def _explained(self, taken: ReadResult) -> ReadResult:
        if any(reading.unit == "dB" for reading in taken.readings):
            taken.notes.append(DB_REFERENCE)
        return taken


Trigger = Literal[
    "continuous on talk",
    "one-shot on talk",
    "continuous on GET",
    "one-shot on GET",
    "continuous on X",
    "one-shot on X",
]
TRIGGERS: tuple[Trigger, ...] = Trigger.__args__  # by the number after T (p. 4-6)
