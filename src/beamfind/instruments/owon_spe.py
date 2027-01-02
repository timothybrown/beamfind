"""OWON's SPE supplies with one output, and Kiprim's DC310S, on their USB cable, which is a
serial line.

Nobody on the project owns one. The commands are from OWON's Single Channel DC Power Supply
Programming Manual (PM), and what holds at the panel from its SPE Series user manual V1.0.6
(UM). They go out in their short form, which is what owners have shown on real ones. How those
behave is what owners have reported.

**The DC310S is an SPE3103 under Kiprim's name.** Kiprim's own manual (KM) shows the same
panel (pp. 8 to 12) and no commands. Two owners found that OWON's work on it, and it answers
in forms that this driver takes (github.com/dreuter/kiprim-dc310s, on V3.3.0, and
github.com/maximweb/kiprim-dc310s).

**An output is off only if three answers say so:** ``OUTP?``, what it measures
(``MEAS:ALL:INFO?``), which is next to nothing then, and ``OUTP?`` again, since somebody can
press its key in between. It measures only about every 0.3 s, so that one is asked again while
it may still be an old one or the volts still fall.

**Its two shutoffs are always on,** and Beamfind can set their levels. That happens only while
the output is off: two owners report that writing the one for amps while current flows trips
it. No command clears a trip, so one that it still shows blocks a turn-on.

**What the panel can do and no command tells** (UM pp. 12 to 14, KM pp. 10 to 12): a list of
volts and times starts with the next "on", and the output can come on by itself at power-on.
The prompt says the first, and its page both."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, NamedTuple

from beamfind.catalog.model import Form
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    Identity,
    IdentitySequence,
    OutputState,
    ToolError,
)
from beamfind.sim.owon_spe import SimOwonSPE
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import SupplyWords
from beamfind.supply.limits import Rated, Shutoff, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity, Trip
from beamfind.transports.base import ContractViolation
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial
from beamfind.transports.serial import LineFraming
from beamfind.words import listed
from beamfind.workers import SequenceContext

LINE: Final = {  # UM p. 16
    "baud": 115200,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
}
STEPS: Final = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
_NUMBER = r"-?\d+(?:\.\d+)?"
_HELD = (
    r"\d{1,2}\.\d{3}"  # a setting or a level, so that a lost digit isn't another number
)
_WORDS: Final = {"1": True, "ON": True, "0": False, "OFF": False}
_SETTINGS: Final = {"volts": "source.voltage", "amps": "source.current"}
_LEVELS: Final = {"volts": "limit.voltage", "amps": "limit.current"}
_REFUSED = "ERR"  # what owners' supplies say to a command that they don't take

# untested: spe-off-witness
LIVE_VOLTS, LIVE_AMPS = 0.5, 0.02  # with this much an output isn't called off
# How long its volts may stay as they are before nobody waits for them any more, which is
# longer than it needs to measure again, and how long they may fall.
SETTLED_S, FALL_S = 0.7, 3.0
STILL_FALLING = 0.95

# untested: spe-off-witness
OFF_CAVEAT: Final = (
    'Nobody has compared this supply\'s "off" with a meter yet. After a turn-off, look at the'
    " light of its On/Off key or a meter."
)
BY_HAND: Final = (
    "Press its On/Off key if that's lit, and only then: it toggles. If you aren't sure, use"
    " its power button."
)
# UM p. 4
CHARGER: Final = (
    "The USB charging port on its front gives 5 V or more. Beamfind can't switch it, or tell"
    " if it's on."
)


class Said(NamedTuple):
    """What it measured, whether it has shut itself off by volts, by amps or by heat, and its
    state: 0 standby, 1 constant volts, 2 constant amps, 3 a failure (PM p. 7). None if it
    didn't say."""

    volts: float
    amps: float
    watts: float | None = None
    trips: tuple[bool, bool, bool] | None = None
    state: int | None = None

    @property
    def dead(self) -> bool:
        still = abs(self.volts) < LIVE_VOLTS and abs(self.amps) < LIVE_AMPS
        return still and self.state not in (1, 2)


@dataclass(frozen=True)
class OwonRow(SupplyModelRow):
    volts: float
    amps: float
    profile: str = "spe"


# From the table on OWON's product page for the series, 150 to 300 W (2026-12-27), since neither
# of its manuals has one, and from KM p. 15.
_ROWS = tuple(
    OwonRow(
        maker,
        model,
        pid=None,
        name_seen=model in ("SPE6053", "SPE6103", "DC310S"),
        bench_checked=frozenset(),
        channels=("CH1",),
        volts=volts,
        amps=amps,
        from_manual=True,
    )
    for maker, model, volts, amps in (
        ("OWON", "SPE3051", 30, 5),
        ("OWON", "SPE3102", 30, 10),
        ("OWON", "SPE3103", 30, 10),
        ("OWON", "SPE6053", 60, 5),
        ("OWON", "SPE6102", 60, 10),
        ("OWON", "SPE6103", 60, 10),
        ("KIPRIM", "DC310S", 30, 10),
    )
)


class OwonSPE(SeparateSwitchSupply):
    watch_takes_panel = False  # its keys go on working
    model = "owon_spe"
    reached_by = (Serial(LineTransport),)
    models = _ROWS
    vid = None
    catalog_file = "owon_spe.json"
    family_label = "OWON SPE"
    checked_text = None
    untested_sentence = "Stay within reach of its power button."
    # untested: spe-off-witness
    # untested: spe-trip-state
    unsure = (
        "whether its output is really off each time it says so, and what it says after a"
        " shutoff has tripped"
    )
    bench_sheet = "owon-spe"
    fixed_line = True
    off_caveat = OFF_CAVEAT
    allow_usb_port = True  # its USB chip gives no number
    serial_preview_settings = {"usb_vid": "1a86", "usb_pid": "7523"} | LINE
    # untested: spe-pauses
    line_framing = LineFraming(
        line_ending=b"\n",
        prompts=(),
        clear_byte=None,
        after_reply_s=0.1,
        after_set_s=0.3,
        quiet_s=0.1,
    )
    # untested: spe-pauses
    identity_sequence = IdentitySequence(again_if_silent=True)
    words = SupplyWords(
        # untested: spe-comes-on
        # untested: spe-list
        comes_on=(
            "After your Yes, power comes on within about 3 seconds. Its volts then take 2 to 5"
            " more to come up. Leave the panel alone until then. If its display shows List at"
            " the top, it runs the list that somebody has set there, with other volts and amps"
            " than these."
        ),
        follows="follows",  # it has one output
        raise_volts="press OVP at its front and raise its level",
        raise_any="press OVP or OCP at its front",
        # untested: spe-trip-state
        stays_off="It may have given power for a moment.",
        within_reach="power button",
    )
    # untested: spe-trip-state
    no_clear = (
        "Turn {output} off, take away what tripped it, and try again. If it still says that it"
        " tripped, switch the supply off and on at its power button."
    )
    trip_reads_on = True
    keys_return = "Its keys go on working while Beamfind uses it."

    # What its last read said, None if an answer hadn't its form, and why the output came out
    # unknown, with the way out.
    _said = None
    _reason = None
    _volts_set = None  # as last read

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimOwonSPE:
        return SimOwonSPE(serial=unit.instrument_serial, clock=clock)

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        if wrong := [name for name, value in LINE.items() if fields[name] != value]:
            return (
                "these supplies need 115200 baud, 8 data bits, no parity, 1 stop bit and no"
                f" flow control. Correct {listed(wrong)}"
            )
        return None

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        return field.removeprefix("FV:").strip() or None

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        # untested: spe-other-models
        if maker.upper() == "KIPRIM":
            return (
                f"Beamfind doesn't drive a Kiprim {model}. Of Kiprim's supplies it drives only"
                " the DC310S. Nobody has yet compared what the others answer with what Beamfind"
                " needs"
            )
        return super().unlisted(maker, model, reply)

    def identify(self, ctx: SequenceContext) -> Identity:
        """A stray byte in the name would cost a stop its OFF. So a name that isn't the right
        one is asked for once more, after silence, before it counts."""
        try:
            return super().identify(ctx)
        except ToolError, ContractViolation:
            ctx.clear()
        return super().identify(ctx)

    def connected(self, ctx: SequenceContext) -> Connected:
        """Nothing to ask."""
        return Connected([], [])

    def rated(self, output: str) -> Rated:
        shutoffs = {name: Shutoff(step, step, None) for name, step in STEPS.items()}
        return Rated(self.row.volts, self.row.amps, *STEPS.values(), shutoffs)

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """An OFF always passes, and an ON or a shutoff's level only for an approved
        turn-on."""
        off = form.wire == "OUTP" and args.get("state") is False
        if form.effect is Effect.ENERGIZE and not (off or self.energizing):
            raise ToolError(f"Only {self.unit.name}_output_on sends {form.wire}.")

    # Replies

    def _ask(self, ctx: SequenceContext, entry: str, form: str) -> re.Match[str] | None:
        """The reply, or None if it hasn't this form."""
        try:
            reply = ctx.query(entry)
        except ContractViolation as error:
            reply = str(error)
        found = re.fullmatch(form, reply.strip())
        if found is None:
            self.misread(ctx._form(entry, "query").wire, reply)
        return found

    def _number(
        self, ctx: SequenceContext, entry: str, form: str = _HELD
    ) -> float | None:
        found = self._ask(ctx, entry, form)
        return found and float(found[0])

    def _switch(self, ctx: SequenceContext) -> OutputState:
        found = self._ask(ctx, "output.state", "|".join(_WORDS))
        return "unknown" if found is None else "on" if _WORDS[found[0]] else "off"

    def _look(self, ctx: SequenceContext) -> Said | None:
        """What it measures. One that refuses the question for everything at once says the
        volts and the amps, and nothing about a trip."""
        self._said = None
        word = "|".join(_WORDS)
        values = [f"({_NUMBER})"] * 3 + [f"({word})"] * 3
        # untested: spe-answers
        form = rf"{_REFUSED}|{r'[ ,]+'.join(values)}(?:[ ,]+([0-3]))?"
        if (found := self._ask(ctx, "measure.info", form)) is None:
            return None
        if found[0] != _REFUSED:
            trips = tuple(_WORDS[flag] for flag in found.groups()[3:6])
            state = found[7] and int(found[7])
            self._said = Said(*map(float, found.groups()[:3]), trips, state)
            return self._said
        # untested: spe-answers
        volts = self._number(ctx, "measure.voltage", _NUMBER)
        amps = self._number(ctx, "measure.current", _NUMBER)
        if volts is not None and amps is not None:
            self._said = Said(volts, amps)
        return self._said

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        """Its word for "on" is enough. Its "off" has to fit what it measures, which is asked
        again until that has settled, unless a stop waits behind this one."""
        self._reason = None
        switch = self._switch(ctx)
        if (said := self._look(ctx)) is None or switch == "unknown":
            self._said = None
            return "unknown"
        if switch == "on":
            return "on"
        began = fell = ctx.clock()
        last = said.volts
        while not said.dead and not ctx.turn_off_waiting:
            now = ctx.clock()
            if now - fell > SETTLED_S or now - began > FALL_S:
                break
            if (said := self._look(ctx)) is None:
                return "unknown"
            if said.volts < STILL_FALLING * last:
                fell, last = now, said.volts
        if said.dead:
            return self._switch(ctx)
        held = f"{said.volts:.2f} V and {said.amps:.3f} A"
        # untested: spe-off-witness
        self._reason = (
            (
                f"It says that it's off, but it measures {held}. Either it's on all the same, or"
                " something connected holds it up, such as a battery."
            ),
            (
                "If its On/Off key is lit, press it once, or use the power button. If it's dark,"
                " take away what holds it up."
            ),
        )
        return "unknown"

    def why_unknown(self, output: str) -> tuple[str, str] | None:
        return self._reason

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        """From the read of the output right before this, so nothing is asked twice."""
        if (said := self._said) is None:
            return Measured()
        mode = {1: "CV", 2: "CC"}.get(said.state) if on else None
        # untested: spe-comes-on
        if mode == "CV" and said.volts < 0.95 * (self._volts_set or 0):
            ctx.note(
                f"{output} is at {said.volts:.2f} V of {self._volts_set:g} V and still coming"
                f" up, so a shutoff can still trip: read {self.unit.name}_status again in a few"
                " seconds."
            )
        return Measured(said.volts, said.amps, said.watts, mode)

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        volts = self._volts_set = self._number(ctx, "source.voltage")
        return volts, self._number(ctx, "source.current")

    def read_trips(self, ctx: SequenceContext, output: str) -> dict[Quantity, Trip]:
        """The levels, and what the read of the output right before this said."""
        if hot := self._hot(output):
            ctx.note(hot)
        said = self._said and self._said.trips
        if self._said and said is None:
            # untested: spe-answers
            ctx.note(
                "This supply doesn't tell Beamfind whether a shutoff has tripped, so Beamfind"
                f" can turn {output} off and not on."
            )
        tripped = {"volts": said and said[0], "amps": said and said[1]}
        return {
            quantity: Trip(self._number(ctx, entry), "on", tripped[quantity])
            for quantity, entry in _LEVELS.items()
        }

    def _hot(self, output: str) -> str | None:
        """What to say if it has shut itself off for another reason than volts or amps."""
        if self._said is None or self._said.trips is None:
            return None
        volts, amps, heat = self._said.trips
        if heat:
            return f"{output} has shut itself off, since the supply is too hot."
        failed = self._said.state == 3 and not (volts or amps)
        return f"{output} has shut itself off, and doesn't say why." if failed else None

    def refuses(
        self, ctx: SequenceContext, output: str, volts: float | None
    ) -> tuple[str, str] | None:
        """No turn-on while it's too hot. The class refuses the two other trips."""
        if volts is None or not (hot := self._hot(output)):
            return None
        return hot, (
            "Let it cool down with its vents free. If it still says so, switch it off and on"
            " at its power button."
        )

    # What goes out. The link keeps the pauses.

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """An OFF may take the sign of a trip away, so a stop says it if the last read had one."""
        said, self._said = self._said, None
        for name, tripped in zip(
            ("over-voltage", "over-current"), said and said.trips or ()
        ):
            if tripped:
                ctx.note(f"{outputs[0]}'s {name} shutoff had tripped before this OFF.")
        ctx.send("output.state", {"state": False})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        if hot := self._hot(outputs[0]):  # by the last look
            raise ToolError(hot, unit=self.unit.name)
        ctx.send("output.state", {"state": True})

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        """Read back before anything else goes out: if the volts got lost, new amps would go
        with the old ones."""
        ctx.send(_SETTINGS[quantity], {quantity: value})
        now = self._number(ctx, _SETTINGS[quantity])
        if now != value:
            now = "It can't be read" if now is None else f"It's {now:g} now"
            raise ToolError(
                f"{output}'s {quantity} setting didn't take {value:g}, so nothing more was"
                f" sent. {now}.",
                unit=self.unit.name,
                next_step=f"Check {self.unit.name}_status, then try again.",
            )

    def write_trip(
        self, ctx: SequenceContext, output: str, quantity: Quantity, level: float
    ) -> None:
        """Only on an output that reads off, which every turn-on has just made sure of."""
        # untested: spe-level-trips
        ctx.send(_LEVELS[quantity], {quantity: level})

    # What it hasn't got

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        """None that a command could tell of."""
        return {}

    def read_error(self, ctx: SequenceContext) -> str | None:
        return None

    def release_panel(self, ctx: SequenceContext) -> None:
        """Nothing takes it (``keys_return``)."""

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"USB": CHARGER}

    def panel_stop(self) -> str:
        return BY_HAND
