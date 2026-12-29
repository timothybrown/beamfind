"""What the drivers of Keithley's old GPIB meters share, the 197's and the 195A's: strings of codes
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
meter may first send one that was done before. A 197A does that in ``T0``, and replaces it
about three times a second (bench 2026-12-27), so there ``read`` gives one that's half a second
old at most. In another trigger mode it can wait for any time, and of the other models nobody
knows. So ``read`` goes by the last status word on the connection, and otherwise marks each as
one that may be old. ``_order`` takes these steps:

1. the settings. The meter stays in ``T0``, in which it measures by itself, and ``T0`` goes out
   only if its trigger is another one. ``T1``, one measurement for each time that it's asked to
   talk, isn't in the catalogs: after an overload in ``T1``, the ``T0`` that ended it froze a real
   197A 3 times out of 7 (bench 2026-12-27), until it was switched off and on;
2. a wait until a measurement that was under way must be done, since no code may end it;
3. a reading, which is thrown away: it may be from before. The next one began after the
   settings. For a new baseline, REL goes on now, and the first reading with a ``Z`` is what was
   stored, or a later one;
4. the readings that count;
5. the status word again: every reading has to fit it, and it has to fit what was sent. A
   string with one code that the meter doesn't know is ignored whole (p. 4-3), and only this
   shows it.

**A digit of the status word that no manual has** refuses nothing by itself, since a real 197A gave
one. It's said as it is, and only an unknown function lets no setting go out.

``look_first`` runs right before each string, so that a family can ask for the function there.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, NamedTuple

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
from beamfind.meter.driver import Multimeter
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    FunctionWord,
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
    UnitWord,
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
# Builder's numbers. How long one measurement can take, 1 s on a 175 in ohms (its
# specifications); and what's left of a call when no new reading begins, for its last steps.
ONE_S = 1.0
LAST_S = 15.0

# What the three letters say (p. 4-10): our name for the function, and the unit. The leads
# decide between two and four wires for ohms.
KINDS: dict[str, tuple[FunctionWord, UnitWord]] = {
    "DCV": ("dc_volts", "V"),
    "ACV": ("ac_volts", "V"),
    "OHM": ("ohms", "ohm"),
    "DCA": ("dc_current", "A"),
    "ACA": ("ac_current", "A"),
    "DCD": ("dc_volts", "dB"),
    "ACD": ("ac_volts", "dB"),
    "DEGC": ("temperature", "°C"),  # a 195A's (its manual, p. 4-24)
    "DEGF": ("temperature", "°F"),
}
_READING = re.compile(r"([NZ])([A-Z]{3,4})([+-](?=[\d.]+E)\d*\.\d*E[+-]\d)")
# untested: keithley-overflow
_OVERFLOW = re.compile(r"O(DEG[CF]|[A-Z]{3})[ -~]*")
# For what comes in place of the status word: any reading, a word without its model number, and
# any Keithley's.
_ANY_READING = re.compile(r"(?:\d{3},)?(?:[NOZ][A-Z]{3,4})?[+-][\d.]+E[+-]?\d+")
_NO_MODEL = re.compile(r"\d{9,10}[0-?]")
_ANY_WORD = re.compile(r"(\d{3}A?) ?.{10,}", re.DOTALL)

BASELINE = (
    "It's relative: the meter subtracted a baseline that it doesn't tell, so the input itself"
    " can {}."
)
HIDDEN = {  # and else a voltage
    "ohm": "have any resistance",
    "A": "carry any current",
    "°C": "be at any temperature",
    "°F": "be at any temperature",
}
# untested: keithley-read-may-be-old
MAY_BE_OLD = (
    "The first of these readings may have waited in the meter for any time, so go by the last"
    " one. Nobody has checked yet how old that can be: compare it with the display, or use"
    " the measure tool."
)
WAITED = "The first of these readings may be up to {:g} s old, so after a change go by the last one."
UNKNOWN_FUNCTION = "a function that Beamfind doesn't know"
OTHER_TRIGGER = "The meter's trigger was {} before. Now it's continuous on talk."
DB_REFERENCE = (
    "dB is against 1 mW in a reference impedance: 600 ohms after power-on, but on a 197A"
    " somebody can choose another at the panel, and the meter doesn't tell which."
)
MAY_BE_ON = (
    " may still be on, and the next reading would become its baseline: have the user look"
    " for its sign, and switch it off."
)


@dataclass(frozen=True, kw_only=True)
class KeithleyRow(MeterModelRow):
    """A model, with the digits in each of its readings, and how long one can wait in the
    meter in T0, if a bench has shown it."""

    digits: int
    waits_s: float | None = None


TRIGGERS = (  # by the number after T (p. 4-6)
    "continuous on talk",
    "one-shot on talk",
    "continuous on GET",
    "one-shot on GET",
    "continuous on X",
    "one-shot on X",
    "continuous on the external trigger",
    "one-shot on the external trigger",
)


def named(names: Sequence[Any], digit: str, other: Any = None) -> Any:
    """What this digit of a status word stands for, or ``other``, or that it's unknown."""
    if digit.isdecimal() and int(digit) < len(names):
        return names[int(digit)]
    return f"unknown ({digit})" if other is None else other


def flag(digit: str) -> bool | None:
    return {"0": False, "1": True}.get(digit)


def on_off(state: bool | None) -> str:
    return {True: "on", False: "off"}.get(state, "unknown")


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
        description="Readings to take. The first may be from before, so go by the last",
    )


class KeithleyX(Multimeter):
    """The base of these meters. A family sets ``word_form``, its status word, ``rel_key``,
    the name of the key for a baseline, ``wait_s``, how long to wait for one reading, and
    what the user can do ``if_silent``."""

    word_form: ClassVar[re.Pattern[str]]
    rel_key: ClassVar[str]
    wait_s: ClassVar[float]
    if_silent: ClassVar[str]

    vid = None
    reached_by = (Vxi11(behind_adapter=True),)
    checked_text = None
    suggested_name = "dmm"
    wiring_keys = frozenset({"input"})

    # The connection on which the meter is in T0, as its last status word said.
    _in_t0: int | None = None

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
                " off and on, and check that the adapter puts it in remote: its RMT or"
                " REMOTE sign comes on",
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

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        if entry_id == IDN_ENTRY and (word := self.word_form.fullmatch(reply.strip())):
            self._in_t0 = ctx.unit.generation if word["trigger"] == "0" else None

    # Codes, the status word and readings

    def look_first(self, ctx: SequenceContext) -> None:
        """What a family checks right before each string of settings. ToolError if none may
        go."""

    def _send(self, ctx: SequenceContext, *codes: str) -> None:
        """One string of codes, which X carries out, if it may go now."""
        self.look_first(ctx)
        self._string(ctx, *codes)

    # untested: keithley-lf-after-x
    def _string(self, ctx: SequenceContext, *codes: str) -> None:
        ctx.send_codes([f"code.{code.lower()}" for code in (*codes, "X")])

    def _word(self, ctx: SequenceContext) -> re.Match[str]:
        """The status word, which is checked as an identity each time."""
        found = self.word_form.fullmatch(ctx.query(IDN_ENTRY).strip())
        assert found is not None  # or its identity had been refused
        return found

    def _listen(self, ctx: SequenceContext) -> str:
        try:
            heard = ctx.listen(ReplyContract(ReplyKind.LINE, 256, self.wait_s))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {self.wait_s:g} s."
                f" {self.if_silent}."
            ) from silent
        return heard.decode("latin-1").strip()

    def _model(self, ctx: SequenceContext) -> KeithleyRow:
        identity = ctx.unit.identity
        assert identity is not None and isinstance(identity.row, KeithleyRow)
        return identity.row

    def _waits_s(self, ctx: SequenceContext) -> float | None:
        """How long a finished reading can wait in the meter now, or None for any time."""
        in_t0 = self._in_t0 == ctx.unit.generation
        return self._model(ctx).waits_s if in_t0 else None

    def _hear(self, ctx: SequenceContext) -> Heard:
        """The meter's next reading. Nothing else is ever taken, or shown, for one."""
        text = self._listen(ctx)
        if self.word_form.fullmatch(text):
            text = self._listen(ctx)
        heard = parse_reading(text, self._model(ctx).digits)
        if heard is None:
            raise ToolError(
                f"What {self.unit.link} sent isn't one reading of a {self.family_label}.",
                unit=self.unit.name,
                next_step="have the user check the meter's address and the bench file's link."
                " If another program changed what it sends, such as to stored"
                " readings, switching it off and on puts that back. bench_log has the reply",
            )
        return heard

    def _reading(
        self,
        heard: Heard,
        index: int,
        now: float,
        *,
        ordered: bool,
        old: bool = False,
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
            acquisition="fresh" if ordered else "latest",
            may_be_arbitrarily_old=old,
            sample_index=index,
            not_the_input=BASELINE.format(HIDDEN.get(unit, "be at any voltage"))
            if heard.relative
            else None,
        )

    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        # untested: keithley-read-may-be-old
        old = self._waits_s(ctx) is None
        heard = self._hear(ctx)
        return [self._reading(heard, index, wall(), ordered=False, old=old)]

    # Readings that Beamfind orders (see the module docstring)

    def _order(
        self,
        ctx: SequenceContext,
        before: re.Match[str],
        settings: list[str],
        count: int,
        wall: Callable[[], float],
        chosen: Callable[[re.Match[str]], bool],
        letters: str,
        rel: bool | None,
        *,
        baseline: bool = False,
        range_code: int | None = None,
        settles_s: float = ONE_S,
        hint: str = "",
        opens: bool = False,
        drops: int = 1,
    ) -> tuple[ReadResult, re.Match[str]]:
        """``count`` readings in these settings, and the status word after them. ``before`` is
        the word before them, and ``chosen`` says whether one has what was asked for. Each
        reading has these ``letters``, and is relative if the word says so, which has to be
        ``rel`` unless that's None. ``hint`` is what else may be wrong if not. With
        ``baseline``, what the input has now becomes the baseline first. ``opens`` says
        whether the settings can open the circuit in the amps jack, and ``drops`` how many
        readings may have begun before the meter had settled."""
        if before["trigger"] != "0":
            settings = [*settings, "T0"]

        def check(word: re.Match[str], heard: list[Heard]) -> None:
            on = flag(word["relative"])
            fits = all(one.letters == letters for one in heard) and (
                None in (on, rel) or on is rel or not heard
            )
            if on is not None:
                fits &= all(
                    one.relative is on for one in heard if one.value is not None
                )
            if not (fits and chosen(word) and word["trigger"] == "0"):
                raise ToolError(
                    f"{self.unit.name}'s settings weren't the ones that were asked for all"
                    " the time, so its readings aren't given.",
                    unit=self.unit.name,
                    next_step="have the user leave its panel alone during the call, then call"
                    " again. If that goes on, it doesn't take one of the codes, which"
                    f" bench_log has{hint}",
                )

        heard: list[Heard] = []

        def sample(
            ctx: SequenceContext,
            latest: bool,
            index: int,
            wall: Callable[[], float],
        ) -> list[Reading]:
            heard.append(one := self._hear(ctx))
            return [
                self._reading(one, index, wall(), ordered=True, range_code=range_code)
            ]

        try:
            self.look_first(ctx)
            with self.noting_current(ctx, opens):
                self._string(ctx, *settings)
            # untested: keithley-first-after-t1
            self.sleep(settles_s)
            for _ in range(drops):
                self._hear(ctx)
            if baseline:  # and not in another function, whose own would be lost
                check(self._word(ctx), [])
                self._store_baseline(ctx)
            ctx.check_cancelled()
            taken = take_readings(self, ctx, self._burst(ctx, count), wall, sample)
            after = self._word(ctx)
            check(after, heard)
            if before["trigger"] != "0":
                was = named(TRIGGERS, before["trigger"])
                taken.notes.append(OTHER_TRIGGER.format(was))
            return taken, after
        except BaseException:
            self.last_sample = []  # nobody may be shown what wasn't given
            raise

    def _burst(self, ctx: SequenceContext, count: int) -> ReadArgs:
        left = max(0.1, ctx.remaining_s() - LAST_S)
        return ReadArgs(mode="burst", count=count, timeout_s=min(60.0, left))

    # untested: keithley-rel-baseline
    def _store_baseline(self, ctx: SequenceContext) -> None:
        """REL on, with what the input has now as its baseline: the next reading is stored,
        and comes with a Z. One that was done before Z1 came can stand before it. If none
        can be stored, REL goes off again, or a later input would become the baseline.
        The word right before it has shown a function that may be set."""
        stored = off = False
        try:
            self._string(ctx, "Z1")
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
                ctx.note(self.rel_key + (" is off again." if off else MAY_BE_ON))
        if not stored:
            raise ToolError(
                "What's connected can't be the baseline: the meter gave an overload, or no"
                " reading that it had stored. No reading is given.",
                unit=self.unit.name,
                next_step="choose a range that fits what's connected, then call again",
            )

    # The tool that all of them have alike

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: KeithleyReadArgs) -> ReadResult:
        """Take readings of whatever the meter is set to, current included, with their unit.
        No setting is sent, so all of them stay as they are. On a new connection the meter
        is asked who it is first, which puts it in remote.
        The first reading may be from before the call: up to half a second on a 197 that
        measures by itself, and otherwise nobody knows how long. So take two or more after a
        change and go by the last. For one that surely began after the call, use the measure
        tool. A reading that's relative to a baseline says so, and the meter doesn't tell the
        baseline.
        If the meter waits for a trigger, no reading comes: the call ends within 10 s and
        says what to check. No new reading begins after 45 s. Check validity, partial, reason
        and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    def _read(
        self, ctx: SequenceContext, args: KeithleyReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        taken = take_readings(self, ctx, self._burst(ctx, args.count), wall)
        taken.statistics.clear()  # an old one among them would spoil the mean
        waits_s = self._waits_s(ctx)
        taken.notes.append(MAY_BE_OLD if waits_s is None else WAITED.format(waits_s))
        return self._explained(taken)

    def _explained(self, taken: ReadResult) -> ReadResult:
        if any(reading.unit == "dB" for reading in taken.readings):
            taken.notes.append(DB_REFERENCE)
        return taken
