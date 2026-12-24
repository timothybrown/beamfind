"""Rigol's DP800 supplies over USBTMC: the DP832, DP822 and DP821, each with or without
the A.

Nobody on the project owns one. Every command is from Rigol's DP800 Programming Guide,
PGH03109-1110 (DP800 PG), and what holds at the panel from its DP800 User's Guide,
UGH04109-1110 (DP800 UG). The module's name keeps the loader from offering the driver,
which can't turn an output on yet."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from beamfind.catalog.model import Form
from beamfind.instruments.base import (
    Identity,
    IdentitySequence,
    OutputState,
    ToolError,
)
from beamfind.supply.driver import SupplyDriver
from beamfind.supply.limits import Rated, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity
from beamfind.transports.base import ContractViolation
from beamfind.words import listed
from beamfind.workers import SequenceContext

FINE: Final = "DP8-ACCURACY"  # finer steps, DP800 PG p. 2-8
TRIGGER: Final = "DP8-TRIGGER"  # the trigger inputs and outputs, DP800 PG p. 2-142
LINES: Final = ("D0", "D1", "D2", "D3")
ERRORS_MAX: Final = 25  # more than the simulated list holds; the guide gives no size

# The forms of the replies. *OPT? names what's fitted, with a 0 for each place that has
# nothing, or gives a single 0 (DP800 PG p. 2-25).
_NUMBER = r"(-?\d+(?:\.\d+)?)"
_SWITCH = "ON|OFF"
_OPTION = "(?:0|DP8-[A-Z0-9]+)"
_OPTIONS = f"0|{_OPTION}(?:,{_OPTION}){{5}}"
_ERROR = r"([+-]?\d+)\s*,\s*\D.*"


@dataclass(frozen=True)
class RigolRow(SupplyModelRow):
    """Per output: volts, amps, and the step of its amps without and with the
    high-resolution option. ``pair`` are the outputs that can track each other."""

    profile: str
    figures: tuple[tuple[float, float, str, str], ...] = ()
    pair: tuple[str, ...] = ()


# The rated values, not the slightly higher ones that can be set. DP800 UG pp. 5-1 and
# 5-2, and for the DP822, which that guide lacks, DP800 PG p. 2-8.
_FIGURES = {
    "DP832": (
        (30, 3, "0.001", "0.001"),
        (30, 3, "0.001", "0.001"),
        (5, 3, "0.001", "0.001"),
    ),
    "DP822": ((20, 5, "0.01", "0.001"), (5, 16, "0.01", "0.001")),
    "DP821": ((60, 1, "0.001", "0.0001"), (8, 10, "0.01", "0.001")),
    # Known by name and refused: a negative output, and outputs with two ranges.
    "DP831": (),
    "DP813": (),
    "DP811": (),
}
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
        pair=("CH1", "CH2") if name == "DP832" else (),
        from_manual=True,
    )
    for name, figures in _FIGURES.items()
    for a in ("", "A")
)


class RigolDP800(SupplyDriver):
    model = "rigol_dp800"
    models = _ROWS
    vid = "1ab1"
    catalog_file = "rigol_dp800.json"
    family_label = "Rigol DP800"
    checked_text = None
    untested_sentence = "It should work, but stay within reach of its panel."
    local_key = "Back"  # DP800 UG p. 1-7
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DP800 but a stop's last"
        " resort, since nobody has seen what one does there"
    )

    # What *OPT? named on this connection, or None if that wasn't read. (An annotation
    # here would count as overriding the class's own.)
    _options = None
    _connection = None

    def identify(self, ctx: SequenceContext) -> Identity:
        if ctx.unit.generation != self._connection:
            self._connection, self._options = ctx.unit.generation, None
        return super().identify(ctx)

    def rated(self, output: str) -> Rated:
        """The coarser steps until the options are read. They fit either way."""
        row = self.row
        volts, amps, *steps = row.figures[row.channels.index(output)]
        fine = FINE in (self._options or ())
        return Rated(
            volts, amps, Decimal("0.001" if fine else "0.01"), Decimal(steps[fine])
        )

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """What a set or a query names that this supply lacks. The catalog's pages
        can't say so for a set, nor for an option."""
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
        return re.fullmatch(form, reply)

    def _switch(
        self, ctx: SequenceContext, entry: str, args: dict[str, Any] | None = None
    ) -> OutputState:
        found = self._ask(ctx, entry, _SWITCH, args)
        return "unknown" if found is None else {"ON": "on", "OFF": "off"}[found[0]]

    def connected(self, ctx: SequenceContext) -> Connected:
        if self._options is None and (found := self._ask(ctx, "common.opt", _OPTIONS)):
            self._options = frozenset(found[0].split(",")) - {"0"}
        options = "The options couldn't be read."
        if self._options is not None:
            options = f"Options fitted: {listed(sorted(self._options)) or 'none'}."
        found = self._ask(ctx, "system.poweron", "DEFAULT|LAST")
        first = []
        if found is None:
            power_on = "The power-on setting couldn't be read."
        elif found[0] == "DEFAULT":
            power_on = "Switched on, it starts with the factory's settings (DEFAULT)."
        else:
            # DP800 PG p. 2-123. A delayer or a trigger input comes back with the rest.
            power_on = (
                "Switched on, it goes back to the settings it had before (LAST). Its"
                " guide says that the outputs stay off, which nobody has checked."
            )
            first.append(power_on)
        setup = [options, power_on]
        if self.row.profile == "dp821":  # DP800 UG p. 2-13
            setup.append("CH2's remote sense isn't read. Check it at the panel.")
        return Connected(setup, first)

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        return self._switch(ctx, "output.state", {"channel": output})

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        for output in outputs:
            ctx.send("output.state", {"channel": output, "state": False})

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        found = [
            self._ask(ctx, entry, _NUMBER, {"n": int(output[2:])})
            for entry in ("source.voltage", "source.current")
        ]
        volts, amps = (None if reply is None else float(reply[1]) for reply in found)
        return volts, amps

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

    # What can change an output by itself

    def movers(self, ctx: SequenceContext) -> list[str]:
        found = []
        for output in self.row.pair:
            at = {"channel": output}
            found += _said(
                f"{output}'s tracking", self._switch(ctx, "output.track", at)
            )
        if self.row.pair:
            found += _said("On/off sync", self._switch(ctx, "system.sync"))
        found += self._programs(ctx, "timer", "delayer")
        return found + self._trigger_inputs(ctx)

    def restarters(self, ctx: SequenceContext) -> list[str]:
        """A delayer runs on after an OFF, and an input can wait for a level that is
        still there (DP800 PG pp. 2-12, 2-149)."""
        return self._programs(ctx, "delayer") + self._trigger_inputs(ctx)

    def _programs(self, ctx: SequenceContext, *names: str) -> list[str]:
        """Each output's timer or delayer. They answer only for the selected output
        (DP800 PG pp. 2-16, 2-133), and somebody at the panel can select another. So the
        selection is read after them, and they count only if it is still this one."""
        found = []
        with ctx.framing():
            selected = self._ask(ctx, "instrument.nselect", "[1-3]")
            for output in self.row.channels:
                ctx.send("instrument.nselect", {"channel": int(output[2:])})
                states = {n: self._switch(ctx, f"{n}.state") for n in names}
                now = self._ask(ctx, "instrument.nselect", "[1-3]")
                stayed = now is not None and now[0] == output[2:]
                for name, state in states.items():
                    found += _said(f"{output}'s {name}", state if stayed else "unknown")
            if selected is not None:
                ctx.send("instrument.nselect", {"channel": int(selected[0])})
        return found

    def _trigger_inputs(self, ctx: SequenceContext) -> list[str]:
        if self._options is None:
            return ["The trigger inputs weren't read, since the options weren't"]
        if TRIGGER not in self._options:
            return []
        found = []
        for line in LINES:
            form = f"{line},({_SWITCH})"
            reply = self._ask(ctx, "trigger.in.state", form, {"line": line})
            state = "unknown" if reply is None else reply[1].lower()
            found += _said(f"Trigger input {line}", state)
        return found

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        found = []
        for _ in range(ERRORS_MAX):
            reply = self._ask(ctx, "system.error", _ERROR)
            if reply is None:
                return [*found, "The supply's error list couldn't be read."]
            if int(reply[1]) == 0:
                break
            found.append(reply[0])
        return found

    # The panel

    def release_panel(self, ctx: SequenceContext) -> None:
        ctx.send("system.local")

    def panel_stop(self) -> str:
        """The keys work in remote too (DP800 PG p. 2-121) but can be locked, which
        nothing here reads."""
        return (
            "Press the On/Off key of each output that's on. If one stays on, switch the"
            " supply off."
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


def _said(what: str, state: OutputState) -> list[str]:
    """Its line, unless it's off."""
    if state == "off":
        return []
    return [f"{what} is on" if state == "on" else f"{what} couldn't be read"]
