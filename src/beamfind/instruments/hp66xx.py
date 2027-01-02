"""HP's and Agilent's supplies 6631B to 6634B, 66332A and 6611C to 6614C, on a GPIB bus.

Nobody on the project owns one. Every command is from the programming guide 5962-8198 (P),
and the ratings are from the user's guides 5962-8196 (U) and 5962-8194 (V).

``OUTP?`` alone says whether the output is off. After a trip it may still say on, and a
clear can bring the power back, so Beamfind sends none. An over-voltage trip shorts what's
at the terminals, so a level goes out only above what is measured there."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from typing import Any, Final

from beamfind.catalog.model import Form
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.sim.hp66xx import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import Lacking, SupplyWords
from beamfind.supply.limits import Rated, Shutoff, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity, Trip
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

STEPS: Final = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
_NUMBER = r"([+-]?\d+(?:\.\d*)?(?:E[+-]?\d+)?)"
_SETTINGS: Final = {"volts": "source.voltage", "amps": "source.current"}
_ARMED, _CV, _CC = 32, 256, 1024 | 2048  # P p. 61
# What shuts the output off, by its bit (P p. 33).
_SHUT: Final = {
    1: "its over-voltage shutoff",
    2: "its over-current shutoff",
    4: "a blown fuse",
    16: "too much heat",
    512: "its inhibit input",
}
_FUSE: Final = (  # U p. 38
    "Turn {output} off and disconnect it. The supply has to be opened for that fuse."
)
HELD: Final = 0.5  # with this many volts while it's off, something holds the terminals
RELAYS = "760"  # the option with relays at the output, P p. 57


@dataclass(frozen=True)
class HPRow(SupplyModelRow):
    profile: str
    volts: float
    amps: float
    ovp_off_by: Decimal  # and 2.4 % of the level


# Ratings from U p. 49 and V p. 49. The guide prints the maker in two ways (P p. 70), and an
# owner's 6632B gave a third.
_FIGURES = {
    "6631B": (8, 10, "0.1"),
    "6632B": (20, 5, "0.24"),
    "66332A": (20, 5, "0.24"),
    "6633B": (50, 2, "0.6"),
    "6634B": (100, 1, "1.2"),
    "6611C": (8, 5, "0.2"),
    "6612C": (20, 2, "0.24"),
    "6613C": (50, 1, "0.6"),
    "6614C": (100, 0.5, "1.2"),
}
_ROWS = tuple(
    HPRow(
        maker,
        model,
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        channels=("CH1",),
        profile="c" if model.endswith("C") else "b",
        volts=volts,
        amps=amps,
        ovp_off_by=Decimal(off_by),
        from_manual=True,
    )
    for maker in ("HEWLETT-PACKARD", "Agilent Technologies", "AGILENT")
    for model, (volts, amps, off_by) in _FIGURES.items()
)


class HP66xx(SeparateSwitchSupply):
    model = "hp66xx"
    reached_by = (Vxi11(behind_adapter=True),)
    display = "vfd alpha green"
    models = _ROWS
    vid = None
    catalog_file = "hp66xx.json"
    family_label = "HP 66xx"
    bench_sheet = "hp66xx"
    checked_text = None
    untested_sentence = "Stay within reach of its power switch."
    # untested: hp66xx-read-back
    unsure = "whether its settings read back just as they were sent"
    absent_next_step = (
        "check that the supply and the adapter are on and that the GPIB cable is in. Under"
        " its Address key, the address has to be the one in the bench file's link, and"
        " LANG has to say SCPI. Many of these were delivered with COMP there, and then"
        " they don't answer"
    )
    identity_sequence = IdentitySequence()
    words = SupplyWords(
        # untested: hp66xx-relays
        comes_on=(
            "After your Yes, power comes on at once. If something holds its terminals"
            " above the volts you set, such as a battery, the supply takes current from"
            " it. The amps you set don't limit that on a 6611C to 6614C. If its over-voltage"
            " shutoff trips, it shorts whatever is connected. With option 760 its relays"
            " can be open until then, and Beamfind can't see a battery behind them."
        ),
        follows="follows",  # it has one output
        raise_volts="press Local, then Shift, OV at the panel and raise its level",
        raise_any="press Local, then Shift, OV or Shift, OCP",
        stays_off=(
            "Something of its own may have shut it off since, such as too much heat or the"
            " inhibit input at the back. Its display says what."
        ),
        within_reach="power switch",
    )
    no_level = Lacking(
        ("amps",),
        "it shuts the output off when that reaches the amps you set, after a delay that's"
        " 0.08 s unless somebody changed it",
    )
    # untested: hp66xx-clear
    no_clear = (
        "Turn {output} off, disconnect the circuit and find the cause. Then press Local"
        " and Shift, Prot Clr at the supply. Power may come on by that, so turn {output}"
        " off once more before you connect anything."
    )
    # untested: hp66xx-trip-state
    trip_reads_on = True
    keys_return = "Its keys stay locked after Beamfind's last question to it, until you press Local."
    left_in = "unknown"

    # What *OPT? named last, or None if that couldn't be read.
    _options = None
    _bits_seen = 0  # what the last look said was wrong

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> SimGateway:
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(unit.link, unit.gateway_serial, clock=clock, sleep=sleep)

    def rated(self, output: str) -> Rated:
        off_by = Decimal("0.024"), self.row.ovp_off_by
        shutoffs = {"volts": Shutoff(STEPS["volts"], STEPS["volts"], off_by)}
        return Rated(self.row.volts, self.row.amps, *STEPS.values(), shutoffs)

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """An OFF always passes, and what else can energize only for an approved
        turn-on. The relays are asked for only if they're fitted."""
        off = form.wire == "OUTPut" and args.get("state") is False
        if form.effect is Effect.ENERGIZE and not (off or self.energizing):
            raise ToolError(f"Only {self.unit.name}_output_on sends {form.wire}.")
        if form.wire.startswith("OUTPut:RELay") and RELAYS not in (self._options or ""):
            raise ToolError(
                f"{form.wire} wasn't sent: {self.unit.name} doesn't say that option"
                f" {RELAYS} is fitted.",
                unit=self.unit.name,
            )
        for quantity in args.keys() & STEPS.keys():
            if Decimal(str(args[quantity])) % STEPS[quantity]:
                raise ToolError(f"The {quantity} go in steps of {STEPS[quantity]}.")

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

    def _number(self, ctx: SequenceContext, entry: str) -> float | None:
        found = self._ask(ctx, entry, _NUMBER)
        return found and float(found[1])

    def _switch(self, ctx: SequenceContext, entry: str) -> OutputState:
        found = self._ask(ctx, entry, r"\+?([01])")
        return "unknown" if found is None else {"1": "on", "0": "off"}[found[1]]

    def _bits(self, ctx: SequenceContext, entry: str) -> int | None:
        found = self._ask(ctx, entry, r"\+?(\d{1,5})")
        return found and int(found[1])

    def connected(self, ctx: SequenceContext) -> Connected:
        # By number, says P p. 71, so each has a digit, whatever else it has.
        option = r"[A-Za-z]*\d\w*"
        found = self._ask(ctx, "common.opt", rf"{option}(?:\s*,\s*{option})*")
        self._options = found and found[0]
        setup, first = [f"Options fitted: {self._options or 'unknown'}."], []
        found = self._ask(ctx, "output.poweron", "RST|RCL0")
        if found is None:
            setup.append("Whether it wakes up with its output off couldn't be read.")
        elif found[0] == "RCL0":  # P pp. 56, 71
            first.append(
                "It wakes up as saved in its place 0, which can be with the output on."
            )
        setup.append("Its sense wires aren't read. Check them at the back.")
        return Connected([*setup, *first], first)

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        return self._switch(ctx, "output.state")

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        volts = self._number(ctx, "source.voltage")
        return volts, self._number(ctx, "source.current")

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        """Now and then one says constant voltage and current at once, as owners saw."""
        volts = self._number(ctx, "measure.voltage")
        amps = self._number(ctx, "measure.current")
        watts = None if volts is None or amps is None else round(volts * amps, 6)
        bits = self._bits(ctx, "status.operation") if on else None
        cv, cc = ((bits or 0) & _CV, (bits or 0) & _CC)
        mode = "UR" if cv and cc else "CV" if cv else "CC" if cc else None
        return Measured(volts, amps, watts, mode)

    def read_trips(self, ctx: SequenceContext, output: str) -> dict[Quantity, Trip]:
        level = self._number(ctx, "output.ovp.level")
        on = self._switch(ctx, "output.ocp.state")
        self._bits_seen = bits = self._bits(ctx, "status.questionable")
        if found := self._shut(output, bits or 0, but=1 | 2):  # which are told as trips
            ctx.note(f"{found} The switch can read on all the same.")
        volts, amps = (None if bits is None else bool(bits & b) for b in (1, 2))
        return {"volts": Trip(level, "on", volts), "amps": Trip(None, on, amps)}

    # What goes out

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        ctx.send("output.state", {"state": False})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        if found := self._shut(outputs[0], self._bits_seen or 0):  # by the last look
            raise ToolError(found, unit=self.unit.name)
        ctx.send("output.state", {"state": True})

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        ctx.send(_SETTINGS[quantity], {quantity: value})

    def write_trip(
        self, ctx: SequenceContext, output: str, quantity: Quantity, level: float
    ) -> None:
        """``refuses`` has looked at the terminals in this call."""
        ctx.send("output.ovp.level", {quantity: level})

    def refuses(
        self, ctx: SequenceContext, output: str, volts: float | None
    ) -> tuple[str, str] | None:
        """After it has shut itself off, everything, since a clear brings back what's set.
        And volts that the over-voltage shutoff could act at, if they could short a battery
        by that (U p. 26). While the output is off, one can be measured. While it's on,
        nobody can tell it from a load, so it isn't raised that far."""
        bits = self._bits(ctx, "status.questionable")
        if bits is None:
            return (
                f"Whether {output} has shut itself off couldn't be read.",
                "Try again.",
            )
        if found := self._shut(output, bits):
            return found, (_FUSE if bits & 4 else self.no_clear).format(output=output)
        if volts is None:
            return None
        level = self._number(ctx, "output.ovp.level")
        live = self._switch(ctx, "output.state")
        entry = "measure.voltage" if live == "off" else "source.voltage"
        there = self._number(ctx, entry)
        if level is None or there is None or live == "unknown":
            return f"What {output} holds couldn't all be read.", "Try again."
        cap = self._cap(output, "volts", self.policy(output)) if live == "off" else None
        if cap is not None and level > cap:
            level = cap
            # untested: hp66xx-relays
            if self._options is None or RELAYS in self._options:
                return (
                    "Beamfind doesn't set the over-voltage shutoff of a supply that has"
                    f" option {RELAYS}, or may have it: the open relays can hide a"
                    " battery, which the shutoff would short."
                ), f"Set its level to {cap:g} V or less at the panel, then try again."
        share, off_by = self.rated(output).shutoffs["volts"].tolerance
        lowest = Decimal(str(level)) * (1 - share) - off_by
        acts = f"Its over-voltage shutoff at {level:g} V can act from {lowest:.2f} V"
        if live == "on":
            if volts <= there or Decimal(str(volts)) < lowest:
                return None
            return (
                f"{output} is on, so nobody can tell if a battery is connected. {acts}, and"
                " shorts one."
            ), f"Turn {output} off, set the volts then, and turn it on again."
        reaches = Decimal(str(max(volts, there)))
        if there < HELD or reaches < lowest:
            return None
        # A step of its level more, since the volts may be a little high too (U p. 49).
        enough = ((reaches + off_by) / (1 - share)).quantize(Decimal("0.1"), ROUND_UP)
        return (
            f"Something holds {output}'s terminals at {there:.2f} V. {acts}, and shorts a"
            " battery there."
        ), (
            "Take it off, or wait if it's only a capacitor that's still charged. Or raise"
            f" that level to {enough + Decimal('0.1')} V or more at the panel, and the"
            " limit too if it asks for the shutoff, or leave supply_volts_cap out."
        )

    def _shut(self, output: str, bits: int, but: int = 0) -> str | None:
        """What to say if it has shut itself off, for another reason than ``but``."""
        found = [what for bit, what in _SHUT.items() if bits & bit & ~but]
        return f"{output} has shut itself off, by {listed(found)}." if found else None

    # What can change the output by itself

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        """An armed trigger sets other volts and amps (P p. 21). An inhibit input that's
        LIVE switches the output (P p. 57). Swapped relays turn plus and minus round."""
        bits = self._bits(ctx, "status.operation")
        armed = "unknown" if bits is None else "on" if bits & _ARMED else "off"
        found = self._ask(ctx, "output.inhibit", "LATC|LIVE|OFF")
        live = "unknown" if found is None else "on" if found[0] == "LIVE" else "off"
        states = {"An armed trigger": armed, "The inhibit input at the back": live}
        if self._options is None:
            states["Relays at the output, if it has any,"] = "unknown"
        elif RELAYS in self._options:
            found = self._ask(ctx, "output.relay.polarity", "NORM|REV")
            swapped = {None: "unknown", "NORM": "off", "REV": "on"}[found and found[0]]
            states["The relays' swap of plus and minus"] = swapped
        return states

    # untested: hp66xx-clear
    def restarters(self, ctx: SequenceContext) -> dict[str, OutputState]:
        """A clear can, even after an OFF. So a stop says that there's something to clear."""
        bits = self._bits(ctx, "status.questionable")
        if bits is None:
            return {"A shutdown that somebody can clear": "unknown"}
        if found := self._shut("CH1", bits):
            way = (_FUSE if bits & 4 else self.no_clear).format(output="CH1")
            ctx.note(f"{found} {way}")
        return {}

    def read_error(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "system.error", r"([+-]?\d+),.*")
        return None if found is None or int(found[1]) == 0 else found[0]

    # The panel

    def release_panel(self, ctx: SequenceContext) -> None:
        """No command does over GPIB (P p. 70)."""

    def panel_stop(self) -> str:
        """U pp. 36, 38."""
        return (
            "Unsure? Use its power switch. Otherwise look at the display: Dis means the"
            " output is OFF. If it's not there, press Local, then Output On/Off once, which"
            " toggles."
        )

    def fixed_outputs(self) -> Mapping[str, str]:
        return {}
