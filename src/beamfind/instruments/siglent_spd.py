"""Siglent's SPD3303X and SPD3303X-E supplies over USB, from Siglent's quick start (QS), which
the catalog cites, and from what owners have reported. Nobody on the project has one.

**The supply's word for "off" isn't enough.** An owner sent two turn-offs in quick succession,
and CH2 stayed on while the status said that it was off. So the link leaves a pause behind each
command, nothing shortens that for a stop, and an output is off only if two status words say so
and it gives next to nothing in between (``judged``).

**CH3 can be switched and not read.** A stop of both others sends it an OFF as well, last.
Nothing else is ever sent to it, and no result calls it off (``CH3``)."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, NamedTuple

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import render
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.sim.siglent_spd import SimSiglentSPD
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import Lacking, SupplyWords
from beamfind.supply.limits import Rated, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc
from beamfind.workers import SequenceContext

_WORD, _NUMBER = r"0[xX]([0-9a-fA-F]{1,4})", r"-?\d{1,2}\.\d{1,3}"
_ERROR = r"([+-]?\d+)[ ,].*"
# The mode bits of the status word (QS p. 31). They're 01 while each output is on its own.
_MODE, _ALONE, _SERIES, _PARALLEL = 0x0C, 0x04, 0x0C, 0x08
_SETTINGS: Final = {"volts": "source.voltage", "amps": "source.current"}
OUTPUTS: Final = ("CH1", "CH2")

# untested: spd-volts-witness
# Under both an output that says off is off. An SPD3303X-E's amps go in steps of 0.01. With
# more volts it's off if they're further than this below what it's set to.
LIVE_VOLTS, LIVE_AMPS = 0.5, 0.02
BELOW_VOLTS, BELOW_SHARE = 0.2, 0.01
# untested: spd-volts-fall
FALL_ROUNDS = 8  # about 3 s, as each takes 0.36 s with the link's pauses
STILL_FALLING = 0.95  # of the volts of the round before, at most

# untested: spd-ch3-off
CH3: Final = (
    "CH3, with 2.5, 3.3 or 5 V by its switch: the supply can't say whether it's on. A stop of"
    " the whole supply sends it an OFF, and Beamfind never turns it on. Look at its key."
)
# The outputs that can be switched and not read, each with what a result says of it.
UNREAD: Final = {"CH3": CH3}
# untested: spd-off-caveat
OFF_CAVEAT: Final = (
    'Nobody has compared this supply\'s "off" with a meter yet. After a turn-off, look at the'
    " lights of its output keys or a meter."
)
# untested: spd-keys
BY_HAND: Final = (
    "Press the On/Off key of each output whose light is on, and only of those: it toggles. If"
    " its keys are locked or you aren't sure, use its power switch."
)


class Said(NamedTuple):
    """The four answers of one read, in the order they're asked for."""

    before: int
    volts: float
    amps: float
    after: int


class Bits(NamedTuple):
    """An output's places in the status word."""

    limit: int  # its current limit holds it
    on: int
    timer: int


@dataclass(frozen=True)
class SiglentRow(SupplyModelRow):
    """``word`` has each output's places in this model's status word, and ``modes`` says whether
    series and parallel are in it. Neither has a default: what is CH2's switch on one model says
    something else on another."""

    profile: str
    volts: float
    amps: float
    step: Decimal  # of both
    word: Mapping[str, Bits]
    modes: bool

    def __post_init__(self) -> None:
        if (*self.word,) != self.channels:
            raise ValueError(f"{self.idn_model}'s status word isn't for its outputs")

    def alone(self, word: int) -> bool:
        """Whether each output is on its own."""
        return not self.modes or word & _MODE == _ALONE


def _switch(row: SiglentRow, word: int, output: str) -> OutputState:
    """What a status word says of an output. In series and in parallel CH1 drives both (QS pp.
    14, 15), so there one is off only if the other is too."""
    if word & row.word[output].on:
        return "on"
    any_on = any(word & bits.on for bits in row.word.values())
    return "off" if row.alone(word) or not any_on else "unknown"


def judged(
    row: SiglentRow, said: Said, output: str, volts_set: float | None = None
) -> tuple[OutputState, str | None]:
    """What an output is by these answers, and if that's unknown, why. Only both status words
    together can say on or off, and the volts and amps can only speak against off.

    One that's on all the same holds the volts it's set to, or gives amps. Something else that
    lifts it, such as the other rail of a board, mostly gives less than ``volts_set``. In series
    and in parallel CH2's own setting says nothing, so that counts only outside of them."""
    says = _switch(row, said.before, output)
    codes = f"0x{said.before:x} and 0x{said.after:x}"
    held = f"{said.volts:.3f} V and {said.amps:.3f} A"
    if says != _switch(row, said.after, output):
        return "unknown", f"Its status said {codes}, which don't agree on {output}."
    if says == "unknown":
        return says, (
            f"Its status calls only the other output on. {output} counts as on with it, since"
            " in series and in parallel mode CH1 drives both."
        )
    least = LIVE_VOLTS
    if volts_set is not None and row.alone(said.after):
        least = max(least, volts_set * (1 - BELOW_SHARE) - BELOW_VOLTS)
    if says == "on" or (said.volts < least and abs(said.amps) < LIVE_AMPS):
        return says, None
    return "unknown", (
        f"Its status calls {output} off, but it measures {held} there. Either it's on all the"
        " same, or something connected holds it up, such as a battery."
    )


def _moving(row: SiglentRow, word: int | None) -> dict[str, OutputState]:
    """What can change an output by itself, by a status word."""
    # untested: spd-independent-only
    modes = {_ALONE: "off", _SERIES: "on", _PARALLEL: "on"}
    mode = "unknown" if word is None else modes.get(word & _MODE, "unknown")
    found = {"Series or parallel mode": mode} if row.modes else {}
    if word is None:
        return found | {"A timer": "unknown"}
    for name, bits in row.word.items():
        found[f"{name}'s timer"] = "on" if word & bits.timer else "off"
    return found


# untested: spd-steps
# QS p. 12 has the ratings. The steps are from Siglent's data sheet.
_ROWS = tuple(
    SiglentRow(
        "Siglent Technologies",
        model,
        pid="1430",
        name_seen=False,
        bench_checked=frozenset(),
        channels=OUTPUTS,
        profile=profile,
        volts=32,
        amps=3.2,
        step=Decimal(step),
        word={"CH1": Bits(0x01, 0x10, 0x40), "CH2": Bits(0x02, 0x20, 0x80)},  # QS p. 31
        modes=True,
        from_manual=True,
    )
    for model, profile, step in (
        ("SPD3303X", "spd3303x", "0.001"),
        ("SPD3303X-E", "spd3303xe", "0.01"),
    )
)
_TWIN = "it looks like Siglent's SPD3303X, and nobody has compared the two yet"
# Models known by name only, and why Beamfind doesn't drive them.
REFUSED: Final = {
    "SPD3303C": "its status has another form, by a quick start of its own",
    "RSPD3303X": _TWIN,
    "RSPD3303X-E": _TWIN,
    "T3PS3000": _TWIN,
}


class SiglentSPD(SeparateSwitchSupply):
    """What differs on a sister of these two is in its rows and in the attributes here."""

    watch_takes_panel = False  # its keys go on working
    model = "siglent_spd"
    unread = UNREAD
    refused = REFUSED
    # Which driver has which of its sisters. Their status words have other places.
    others = ("siglent_spd1000x", ("SPD1168X", "SPD1305X"))
    # untested: spd-usb-only
    # untested: spd-pauses
    reached_by = (Usbtmc(after_reply_s=0.1, after_set_s=0.3),)
    models = _ROWS
    # untested: spd-usb-ids
    vid = "f4ec"  # with the rows' product ID, from owners' programs
    other_ids = ("0483:7540",)  # from an example on Siglent's website
    catalog_file = "siglent_spd.json"
    family_label = "Siglent SPD3303X"
    checked_text = None
    untested_sentence = "Stay within reach of its power switch."
    # untested: spd-off-caveat
    # untested: spd-ch3-off
    unsure = (
        "whether an output is really off each time it says so, and whether CH3 goes off at"
        " all"
    )
    # untested: spd-off-caveat
    off_caveat = OFF_CAVEAT
    bench_sheet = "siglent-spd3303x"
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an SPD3303X but a stop's last"
        " resort, since nobody has seen what one does there"
    )
    words = SupplyWords(
        # untested: spd-pauses
        comes_on=(
            "After your Yes, power comes on within about 5 seconds, and Beamfind needs 2 more"
            " to see it. Leave the panel alone until then."
        ),
        follows="follows within a second",
        raise_volts="raise the level at its front",  # it has none, so unused
        raise_any="see its own guide",
        # untested: spd-trip-unknown
        stays_off=(
            "It may have given power for a moment. Its over-current shutoff may have tripped,"
            " which only its panel can show."
        ),
        within_reach="power switch",
    )
    # QS p. 12 has the one for the amps, and no page has one for the volts.
    unreadable = Lacking(
        ("volts", "amps"),
        "it has none for volts, and the one for amps is only set and shown at its panel",
    )
    # untested: spd-keys
    keys_return = (
        "Its keys go on working while Beamfind uses it, unless somebody has locked them. Then"
        " hold the lock key until the lock is gone from the screen."
    )

    def __init__(self, *args: Any, **how: Any) -> None:
        super().__init__(*args, **how)
        self._word: int | None = None  # the last status word, if it could be read
        # By output: what its last read said, and why it came out unknown, with the way out.
        self._said: dict[str, Said] = {}
        self._reasons: dict[str, tuple[str, str]] = {}
        # The volts setting that the last read asked for, and when that was (``_moment``).
        self._asked: tuple[tuple[Any, ...], float] | None = None
        self._sets = 0  # how many went out

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimSiglentSPD:
        return SimSiglentSPD(serial=unit.instrument_serial, clock=clock)

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """Five fields (QS p. 27). Some software is for one hardware alone, so both are the
        firmware here."""
        fields = super().identity_fields(reply)
        if len(fields) == 5:
            fields[3:] = ["-".join(filter(None, fields[3:]))]
        return fields

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        driver, models = cls.others
        if model in models:
            return f"The {model} has a driver of its own, {driver}"
        if model in cls.refused:
            return f"Beamfind doesn't drive the {model}, since {cls.refused[model]}"
        return super().unlisted(maker, model, reply)

    def connected(self, ctx: SequenceContext) -> Connected:
        """Nothing to ask."""
        return Connected([*self.unread.values()], [])

    def rated(self, output: str) -> Rated:
        row = self.row
        return Rated(row.volts, row.amps, row.step, row.step, {})

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """An OFF always passes, an ON only for an approved turn-on, and CH3's never."""
        if form.effect is not Effect.ENERGIZE or args.get("state") is False:
            return
        if args.get("channel") not in OUTPUTS or not self.energizing:
            raise ToolError(
                f"Only {self.unit.name}_output_on turns an output on, and nothing here turns"
                " on one that can't be read."
            )

    # Replies

    def _ask(
        self,
        ctx: SequenceContext,
        entry: str,
        form: str,
        args: dict[str, Any] | None = None,
    ) -> re.Match[str] | None:
        """The reply, or None if it hasn't this form."""
        try:
            reply = ctx.query(entry, args)
        except ContractViolation as error:
            reply = str(error)
        found = re.fullmatch(form, reply.strip())
        if found is None:
            self.misread(render(ctx._form(entry, "query"), args or {}), reply)
        return found

    def _read_word(self, ctx: SequenceContext) -> int | None:
        self._word = None
        if found := self._ask(ctx, "status", _WORD):
            self._word = int(found[1], 16)
        return self._word

    def _number(
        self, ctx: SequenceContext, entry: str, args: dict[str, Any]
    ) -> float | None:
        found = self._ask(ctx, entry, _NUMBER, args)
        return None if found is None else float(found[0])

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        """Asked again while it says off and its volts still fall, unless another stop waits
        behind this one. If one answer hasn't its form, none counts. After a lost answer a
        stop asks no more than it must, so what the output is set to doesn't count then."""
        self._said.pop(output, None)
        self._reasons.pop(output, None)
        self._asked = None
        row, at = self.row, {"channel": output}
        before, last, volts_set = self._read_word(ctx), None, None
        for _ in range(FALL_ROUNDS):
            # Always by its name: without one it's whichever is selected at the panel.
            volts = self._number(ctx, "measure.voltage", at)
            amps = self._number(ctx, "measure.current", at)
            after = self._read_word(ctx)
            if None in (before, volts, amps, after):
                return "unknown"
            said = Said(before, volts, amps, after)
            live, why = judged(row, said, output, volts_set)
            says = {_switch(row, word, output) for word in (before, after)}
            held = says == {"off"} and live != "off"
            if held and volts_set is None and not ctx.set_aside:
                volts_set = self._number(ctx, "source.voltage", {"n": int(output[2:])})
                if volts_set is None:
                    return "unknown"
                self._asked = self._moment(ctx, output), volts_set
                live, why = judged(row, said, output, volts_set)
            falls = last is None or abs(volts) <= STILL_FALLING * last
            again = live == "unknown" and _switch(row, after, output) == "off" and falls
            if not again or ctx.turn_off_waiting:
                break
            before, last = after, abs(volts)
        self._said[output] = said
        if why is not None:
            way = (
                f"If {output}'s light is on, press its On/Off key once, or use the power"
                " switch. If it's off, take away what holds it up."
            )
            self._reasons[output] = why, way if held else self.panel_stop()
        return live

    def why_unknown(self, output: str) -> tuple[str, str] | None:
        return self._reasons.get(output)

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        """From the read of this output right before this, so nothing is asked twice."""
        if (said := self._said.get(output)) is None:
            return Measured()
        bits = self.row.word[output]
        if on and (self._word or 0) & bits.timer:
            ctx.note(
                f"{output}'s own timer is on: the supply changes its volts and amps by"
                " itself, whatever Beamfind set. Switch that timer off at the panel, or call"
                f" {self.unit.name}_output_off."
            )
        adds = {_SERIES: ("series", "volts"), _PARALLEL: ("parallel", "amps")}
        if self.row.modes and (found := adds.get((self._word or 0) & _MODE)):
            ctx.note(
                f"The supply is in {found[0]} mode: CH1 drives both outputs, and their"
                f" {found[1]} add up. Beamfind only turns them off until somebody ends that"
                " at the panel.",
                once=True,
            )
        mode = "CC" if said.after & bits.limit else "CV"
        return Measured(said.volts, said.amps, None, mode if on else None)

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        """The volts from the read right before this, if it asked for them. An approval may
        show them, so they serve once, and only while nothing of ``_moment`` changed."""
        at, asked, self._asked = {"n": int(output[2:])}, self._asked, None
        if asked and asked[0] == self._moment(ctx, output):
            volts = asked[1]
        else:
            volts = self._number(ctx, "source.voltage", at)
        return volts, self._number(ctx, "source.current", at)

    def _moment(self, ctx: SequenceContext, output: str) -> tuple[Any, ...]:
        """The call, the connection, the output and the sets so far."""
        return ctx, ctx.unit.generation, output, self._sets

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        return _moving(self.row, self._read_word(ctx))

    def read_error(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "system.error", _ERROR)
        return None if found is None or int(found[1]) == 0 else found[0]

    # What goes out. The link keeps the pauses.

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """Never in a hurry: one that comes too soon may only change what the supply says."""
        # untested: spd-pauses
        last = self.unread if {*outputs} == {*self.unit.limits} else ()
        for output in [*outputs, *last]:
            ctx.send("output.state", {"channel": output, "state": False})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        for output in outputs:
            self._require_alone(output)
            ctx.send("output.state", {"channel": output, "state": True})

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        """On an output that's on, it's read back before the next one goes out: the class
        sends what goes down first, and if that got lost, what goes up would meet the old one."""
        live = self._word is not None and _switch(self.row, self._word, output) != "off"
        if live:
            self._read_again(ctx)
        self._require_alone(output)
        at, entry = {"n": int(output[2:])}, _SETTINGS[quantity]
        self._sets += 1
        ctx.send(entry, {**at, quantity: value})
        if not live:
            return  # the class reads both back
        if (now := self._number(ctx, entry, at)) != value:
            now = "It can't be read" if now is None else f"It's {now:g} now"
            raise ToolError(
                f"{output}'s {quantity} setting didn't take {value:g}, so nothing more was"
                f" sent. {now}.",
                unit=self.unit.name,
            )

    def _read_again(self, ctx: SequenceContext) -> None:
        """The status word right before a command, as somebody may just have started a timer.
        It isn't counted with what the call has sent."""
        with ctx.optional_io([]):
            self._read_word(ctx)

    def _require_alone(self, output: str) -> None:
        """Somebody may have pressed Ser or Para since the ``movers`` were read. The last
        status word is right before this."""
        moving = _moving(self.row, self._word)
        if found := [what for what, how in moving.items() if how != "off"]:
            raise ToolError(
                f"{output} was left as it is, since {found[0]} isn't off any more.",
                unit=self.unit.name,
                next_step="Turn that off at the panel.",
            )

    # What it hasn't got

    def release_panel(self, ctx: SequenceContext) -> None:
        """Nothing takes it (``keys_return``)."""

    def fixed_outputs(self) -> Mapping[str, str]:
        return self.unread

    def panel_stop(self) -> str:
        return BY_HAND
