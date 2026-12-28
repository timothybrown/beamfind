"""Rigol's DP800 supplies: the DP832, DP822 and DP821, each with or without the A.

Nobody on the project owns one. Every command is from Rigol's DP800 Programming Guide,
PGH03109-1110 (DP800 PG), and what holds at the panel from its DP800 User's Guide,
UGH04109-1110 (DP800 UG)."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import render
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import SupplyWords
from beamfind.supply.limits import Rated, Shutoff, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity, Trip
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

FINE: Final = "DP8-ACCURACY"  # finer steps, DP800 PG p. 2-8
TRIGGER: Final = "DP8-TRIGGER"  # the trigger inputs and outputs, DP800 PG p. 2-142

# The forms of the replies.
_NUMBER = r"(-?\d+(?:\.\d+)?)"
_SWITCH = "ON|OFF"
_ERROR = r"([+-]?\d+)[\s,]+\D.*"


OPTIONS = frozenset(
    f"DP8-{name}"
    for name in ("ACCURACY", "ANALYZER", "MONITOR", "LAN", "RS232", "TRIGGER")
)


def fitted_options(reply: str) -> frozenset[str] | None:
    """What *OPT? names, with a 0 for each place that has nothing, or a single 0 (DP800 PG
    p. 2-25). The guide has six places. None if any other name is among them: a damaged one
    may be the trigger option's."""
    found = frozenset(place.strip() for place in reply.split(",")) - {"0"}
    return found if found <= OPTIONS else None


@dataclass(frozen=True)
class RigolRow(SupplyModelRow):
    """Per output: volts, amps, and the step of its amps and of its over-current level,
    each without and with the high-resolution option. ``tolerance`` is how far off its
    shutoffs may act (``Shutoff``). ``pair`` are the outputs that can track each other."""

    profile: str
    figures: tuple[tuple[float, float, tuple[str, str], tuple[str, str]], ...] = ()
    tolerance: tuple[Decimal, Decimal] | None = None
    pair: tuple[str, ...] = ()


# The rated values, not the slightly higher ones that can be set. DP800 UG pp. 5-1 and
# 5-2, and for the DP822, which that guide lacks, DP800 PG p. 2-8. No guide gives the
# DP822's steps: they're inferred from the decimals printed there. An over-current level's
# step is the lowest one that DP800 PG p. 2-52 gives, which is a guess. The models without
# any are refused by name: one has a negative output, and two have outputs with ranges.
# untested: dp800-steps
_MA, _TEN_MA, _FINER = ("0.001", "0.001"), ("0.01", "0.001"), ("0.01", "0.0001")
_FIGURES = {
    "DP832": ((30, 3, _MA, _MA), (30, 3, _MA, _MA), (5, 3, _MA, _MA)),
    "DP822": ((20, 5, _TEN_MA, _FINER), (5, 16, _TEN_MA, _TEN_MA)),
    "DP821": ((60, 1, ("0.001", "0.0001"), _FINER), (8, 10, _TEN_MA, _TEN_MA)),
    **dict.fromkeys(("DP831", "DP813", "DP811"), ()),
}
# Half a percent and 0.5 V or 0.5 A (DP800 UG p. 5-3). That guide lacks the DP822, and
# names the others without their A.
_TOLERANCE = (Decimal("0.005"), Decimal("0.5"))
_TRIPS = {"volts": "ovp", "amps": "ocp"}
_ROWS = tuple(
    RigolRow(
        "RIGOL TECHNOLOGIES",
        name + a,
        pid="0e11",  # DP800 PG p. 4-2
        name_seen=False,
        bench_checked=frozenset(),
        channels=tuple(f"CH{n}" for n in range(1, len(figures) + 1)),
        profile=name.lower(),
        figures=figures,
        tolerance=None if name == "DP822" else _TOLERANCE,
        pair=("CH1", "CH2") if name == "DP832" else (),
        from_manual=True,
    )
    for name, figures in _FIGURES.items()
    for a in ("", "A")
)


class RigolDP800(SeparateSwitchSupply):
    model = "rigol_dp800"
    # untested: dp800-network
    reached_by = (Usbtmc(), Vxi11(untried=True))
    models = _ROWS
    vid = "1ab1"
    catalog_file = "rigol_dp800.json"
    family_label = "Rigol DP800"
    checked_text = None
    untested_sentence = "Stay within reach of its panel."
    # untested: dp800-trip-state
    unsure = "what it says of an output after a shutoff has tripped"
    local_key = "Back"  # DP800 UG p. 1-7
    words = SupplyWords(
        # untested: dp800-answer-time
        comes_on=(
            "After your Yes, power can take 15 seconds to come on. Leave the panel alone"
            " until then."
        ),
        follows="follows at once",
        raise_volts="press Back, select {output}, press OVP and raise its level",
        raise_any="press Back, select the output, press OVP or OCP",
        # A clear may take only the label away (DP800 PG pp. 2-55, 2-86).
        # untested: dp800-blocked-after-trip
        stays_off=(
            "An earlier trip may still block it, and switching the supply off and on may"
            " clear that."
        ),
        within_reach="keys",
    )
    # Owners report it, and that the panel can freeze with the port.
    own_port = (
        "Its network port is known to hang. Then only its power switch turns it off."
    )
    bench_sheet = "rigol-dp800"
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DP800 but a stop's last"
        " resort, since nobody has seen what one does there"
    )

    # What *OPT? named last, or None if that couldn't be read. A stop goes by it on a new
    # connection too, where nothing has asked yet.
    _options = None

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimRigolDP800:
        """A DP832 if the bench file gives three outputs, else a DP821."""
        model = "DP832" if "CH3" in unit.limits else "DP821"
        return SimRigolDP800(model, serial=unit.instrument_serial, clock=clock)

    def rated(self, output: str) -> Rated:
        """The coarser steps until the options are read. They fit either way."""
        row = self.row
        volts, amps, steps, trip_steps = row.figures[row.channels.index(output)]
        fine = FINE in (self._options or ())
        volts_step = Decimal("0.001" if fine else "0.01")
        amps_level = Decimal(trip_steps[fine])  # its step, and the lowest one
        shutoffs = {
            "volts": Shutoff(volts_step, volts_step, row.tolerance),
            "amps": Shutoff(amps_level, amps_level, row.tolerance),
        }
        return Rated(volts, amps, volts_step, Decimal(steps[fine]), shutoffs)

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """What a set or a query names that this supply lacks. The catalog's pages
        can't say so for a set, nor for an option. An OFF always passes, and nothing else
        that can energize does but for an approved turn-on."""
        off = form.wire == ":OUTPut" and args.get("state") is False
        if form.effect is Effect.ENERGIZE and not (off or self.energizing):
            raise ToolError(f"Only {self.unit.name}_output_on sends {form.wire}.")
        if self.row is None:
            return  # only *IDN? goes out
        problem = None
        given = args.get("channel", args.get("n"))
        channel = f"CH{given}" if isinstance(given, int) else given
        if channel is not None and channel not in self.row.channels:
            problem = f"it has only {listed(self.row.channels)}"
        elif form.wire.startswith(":TRIGger") and TRIGGER not in (self._options or ()):
            problem = "its trigger option isn't fitted, or couldn't be read"
        elif form.wire.startswith(":SOURce"):
            for quantity in args.keys() & {"volts", "amps"}:
                step = getattr(self.rated(channel), f"{quantity}_step")
                if Decimal(str(args[quantity])) % step:
                    problem = f"{channel}'s {quantity} go in steps of {step}"
        if problem is not None:
            raise ToolError(
                f"{form.wire} wasn't sent to {self.unit.name}, a {self.row.idn_model}:"
                f" {problem}.",
                unit=self.unit.name,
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

    def _switch(
        self, ctx: SequenceContext, entry: str, args: dict[str, Any] | None = None
    ) -> OutputState:
        found = self._ask(ctx, entry, _SWITCH, args)
        return "unknown" if found is None else {"ON": "on", "OFF": "off"}[found[0]]

    def connected(self, ctx: SequenceContext) -> Connected:
        reply = ctx.query("common.opt")
        self._options = fitted_options(reply)
        if self._options is not None:
            fitted = listed(sorted(self._options)) or "none"
        else:
            self.misread("*OPT?", reply)
            fitted = f"unknown, since the supply answered {reply!r}"
        found = self._ask(ctx, "system.poweron", "DEFAULT|LAST")
        power_on = f"Power-on setting: {found[0] if found else "couldn't be read"}."
        first = []
        if found and found[0] == "LAST":  # DP800 PG p. 2-123
            # untested: dp800-power-on-last
            power_on += (
                " The settings from before come back when it's switched on. Rigol says"
                " that the outputs stay off, but a delayer or a trigger input that was set"
                " up may turn one on. Nobody has checked."
            )
            first.append(power_on)
        setup = [f"Options fitted: {fitted}.", power_on]
        if self.row.profile in ("dp821", "dp822"):  # DP800 PG p. 2-63
            setup.append("CH2's remote sense isn't read. Check it at the panel.")
        return Connected(setup, first)

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        return self._switch(ctx, "output.state", {"channel": output})

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        for output in outputs:
            ctx.send("output.state", {"channel": output, "state": False})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        for output in outputs:
            ctx.send("output.state", {"channel": output, "state": True})

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        at = {"n": int(output[2:])}
        volts = self._ask(ctx, "source.voltage", _NUMBER, at)
        amps = self._ask(ctx, "source.current", _NUMBER, at)
        return volts and float(volts[1]), amps and float(amps[1])

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        entry = {"volts": "source.voltage", "amps": "source.current"}[quantity]
        ctx.send(entry, {"n": int(output[2:]), quantity: value})

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        at = {"channel": output}
        found = self._ask(ctx, "measure.all", ",".join([_NUMBER] * 3), at)
        values = (None, None, None) if found is None else map(float, found.groups())
        mode = self._ask(ctx, "output.regulation", "CV|CC|UR", at) if on else None
        return Measured(*values, None if mode is None else mode[0])

    def read_trips(self, ctx: SequenceContext, output: str) -> dict[Quantity, Trip]:
        at, found = {"channel": output}, {}
        for quantity, name in _TRIPS.items():
            level = self._ask(ctx, f"output.{name}.level", _NUMBER, at)
            on = self._switch(ctx, f"output.{name}.state", at)
            tripped = self._ask(ctx, f"output.{name}.tripped", "YES|NO", at)
            found[quantity] = Trip(
                level and float(level[1]), on, tripped and tripped[0] == "YES"
            )
        return found

    def write_trip(
        self, ctx: SequenceContext, output: str, quantity: Quantity, level: float
    ) -> None:
        entry = f"output.{_TRIPS[quantity]}"
        ctx.send(f"{entry}.level", {"channel": output, quantity: level})
        ctx.send(f"{entry}.state", {"channel": output, "state": True})

    def clear_trip(self, ctx: SequenceContext, output: str, quantity: Quantity) -> None:
        """Never the ``:SOURce`` spelling, which also turns the output on. This one may
        leave the output blocked (DP800 PG pp. 2-55, 2-59, 2-86, 2-93)."""
        # untested: dp800-blocked-after-trip
        ctx.send(f"output.{_TRIPS[quantity]}.clear", {"channel": output})

    # What can change an output by itself

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        """Tracking last, as late as can be before a write that it would copy. It and
        the sync reach only the pair (DP800 UG pp. 2-10, 2-12)."""
        found = self._programs(ctx, "timer", "delayer") | self._trigger_inputs(ctx)
        pair = self.row.pair if set(self.row.pair) & set(outputs) else ()
        if pair:
            found["On/off sync"] = self._switch(ctx, "system.sync")
        for output in pair:
            state = self._switch(ctx, "output.track", {"channel": output})
            found[f"{output}'s tracking"] = state
        return found

    def restarters(self, ctx: SequenceContext) -> dict[str, OutputState]:
        """A delayer runs on after an OFF, and an input can wait for a level that is
        still there (DP800 PG pp. 2-12, 2-149)."""
        # untested: dp800-on-after-off
        return self._programs(ctx, "delayer") | self._trigger_inputs(ctx)

    def _programs(self, ctx: SequenceContext, *names: str) -> dict[str, OutputState]:
        """Each output's timer or delayer. They answer only for the selected output
        (DP800 PG pp. 2-16, 2-133), and somebody can select another at the panel, so they
        count only if this one is still selected after them. The one found is put back,
        unless it couldn't be read or a stop cut in."""
        found = {}
        with ctx.framing():
            selected = self._ask(ctx, "instrument.nselect", "[1-3]")
            for output in self.row.channels:
                ctx.send("instrument.nselect", {"channel": int(output[2:])})
                states = {
                    f"{output}'s {n}": self._switch(ctx, f"{n}.state") for n in names
                }
                now = self._ask(ctx, "instrument.nselect", "[1-3]")
                stayed = now is not None and now[0] == output[2:]
                found |= states if stayed else dict.fromkeys(states, "unknown")
            if selected and f"CH{selected[0]}" in self.row.channels:
                ctx.send("instrument.nselect", {"channel": int(selected[0])})
        return found

    def _trigger_inputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        if self._options is None:
            return {"A trigger input, if it has any,": "unknown"}
        if TRIGGER not in self._options:
            return {}
        found = {}
        for line in ("D0", "D1", "D2", "D3"):
            form = f"{line},({_SWITCH})"
            reply = self._ask(ctx, "trigger.in.state", form, {"line": line})
            state = "unknown" if reply is None else reply[1].lower()
            found[f"Trigger input {line}"] = state
        return found

    def read_error(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "system.error", _ERROR)
        return None if found is None or int(found[1]) == 0 else found[0]

    # The panel

    def release_panel(self, ctx: SequenceContext) -> None:
        # untested: dp800-panel-back
        ctx.send("system.local")

    def panel_stop(self) -> str:
        """The keys work in remote (DP800 PG p. 2-121), but they can be locked."""
        if self.on_own_port:
            return "Use the power switch. If the network port hangs, the keys may too."
        return (
            "Use the power switch if you aren't sure what's on. Otherwise press the On/Off"
            " key of each output that's on, and only of those: it toggles."
        )

    def fixed_outputs(self) -> Mapping[str, str]:
        """DP800 PG pp. 2-151 to 2-156, and DP800 UG p. 2-40 for the volts."""
        if self._options is not None and TRIGGER not in self._options:
            return {}
        return {
            "trigger outputs": (
                "The trigger outputs D0 to D3 on the rear panel: one that somebody has"
                " set up goes on giving up to 3.5 V. Beamfind doesn't switch them."
            )
        }
