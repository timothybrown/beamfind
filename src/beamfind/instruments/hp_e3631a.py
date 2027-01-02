"""HP's and Agilent's E3631A triple supply, on a GPIB bus or a serial line.

Nobody on the project owns one. Everything is from its User's Guide, E3631-90002, edition
10, whose pages are cited here.

**One switch turns P6V, P25V and N25V on and off** (p. 96). The supply has no over-voltage
or over-current shutoff, only the current limits.

**Over GPIB an answer that nobody read comes before the next one** (pp. 128, 142), so a lone
``0`` may be an old one. The switch is asked for twice, with the SCPI version in between,
which nothing else looks like. If ``*IDN?`` gets an old answer, Beamfind listens on for the
name.

**Over RS-232 the supply wants ``SYSTem:REMote`` before any other command** (pp. 108, 143).
So each stop sends it in front of its OFF, and both once more after the pause, since what
comes while the supply answers can get lost (p. 74). Then Beamfind asks who's there. The
supply gives 0 for its serial number (p. 104), so it's known by its cable.

**N25V's volts are negative on the wire** (p. 91), and sizes everywhere else."""

import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import render
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    Identity,
    IdentitySequence,
    OutputState,
    ToolError,
)
from beamfind.sim.hp_e3631a import SimLineE3631A, sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import Lacking, SupplyWords
from beamfind.supply.limits import Rated, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity
from beamfind.transports.base import (
    ContractViolation,
    NothingHeard,
    ReplyContract,
    ReplyKind,
)
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Vxi11, kind_of
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.workers import SequenceContext

# Ratings (p. 91) and the steps that the settings go in (p. 187).
# untested: e3631a-read-back
_FINE = Decimal("0.0005"), Decimal("0.0005")
_COARSE = Decimal("0.0015"), Decimal("0.0001")
RATED: Final = {
    "P6V": Rated(6, 5, *_FINE, {}),
    "P25V": Rated(25, 1, *_COARSE, {}),
    "N25V": Rated(25, 1, *_COARSE, {}, negative=True),
}
OUTPUTS: Final = tuple(RATED)
# The guide has the first (p. 104). The others have sold it too.
MAKERS: Final = "HEWLETT-PACKARD", "Agilent Technologies", "Keysight Technologies"
_NUMBER = r"([+-]?\d+(?:\.\d*)?(?:E[+-]?\d+)?)"
_SETTINGS: Final = {"volts": "source.voltage", "amps": "source.current"}
_MODES: Final = {"0": "UR", "1": "CC", "2": "CV", "3": "UR"}  # pp. 114, 121
# Chosen here: how many old answers there may be, and how long to listen for one.
OLD_MAX = 5
_OLD = ReplyContract(ReplyKind.LINE, deadline_s=1.0)
# The serial line (pp. 67, 72), as delivered, and the frames and speeds that it can have. It
# has 300 and 600 baud too, but a call would run out of time.
LINE: Final = {"baud": 9600, "data_bits": 8, "parity": "none"}
LINE |= {"stop_bits": 2, "flow_control": "none"}
_BAUDS = (1200, 2400, 4800, 9600)
_FRAMES = ((8, "none"), (7, "even"), (7, "odd"))


@dataclass(frozen=True)
class E3631ARow(SupplyModelRow):
    profile: str = "e3631a"


class HPE3631A(SeparateSwitchSupply):
    model = "hp_e3631a"
    reached_by = (Vxi11(behind_adapter=True), Serial(LineTransport))
    # untested: e3631a-maker
    display = "vfd alpha green"
    models = tuple(
        E3631ARow(
            maker,
            "E3631A",
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            channels=OUTPUTS,
            from_manual=True,
        )
        for maker in MAKERS
    )
    vid = None
    catalog_file = "hp_e3631a.json"
    family_label = "HP E3631A"
    bench_sheet = "hp-e3631a"
    checked_text = None
    untested_sentence = "Stay within reach of its power switch."
    # untested: e3631a-read-back
    unsure = "whether its settings read back just as they were sent"
    absent_next_step = (
        "check that the supply and the adapter are on and that the GPIB cable is in. Under"
        " its I/O Config key it has to be set to HPIB / 488, with the address in the bench"
        " file's link"
    )
    known_by_its_cable = True  # on a serial line alone
    allow_usb_port = True
    serial_preview_settings = LINE
    # untested: e3631a-line-pause
    line_framing = LineFraming(
        line_ending=b"\n",
        prompts=(),
        clear_byte=None,
        max_line_bytes=60,
        after_set_s=0.3,
    )
    # untested: e3631a-remote-first
    identity_sequence = IdentitySequence(again_if_silent=True, remote="system.remote")
    one_switch = True
    off_volts = 0.6  # up to that, the wrong way round, is normal while it's off (p. 96)
    words = SupplyWords(
        comes_on=(
            "After your Yes, power comes on at once. While it's off, up to 0.6 V the wrong"
            " way round can be on each output."
        ),
        follows="follows",  # they all come on at once
        raise_volts="see its own guide",  # it has no shutoff, so this is unused
        raise_any="see its own guide",
        stays_off="Somebody may have turned it off at the panel.",
        within_reach="power switch",
    )
    unreadable = Lacking(
        ("volts", "amps"),
        "it has none. Nothing but the current limit protects the circuit",
    )
    keys_return = "Its keys stay locked after Beamfind's last question to it, until you press Local."
    left_in = "unknown"

    _old = False  # whether the last answer to *IDN? was no name
    # The switch, and each output's volts and amps as set, as they were last read.
    _live = "unknown"
    _held = MappingProxyType({})

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._by_line = kind_of(unit, type(self)) == "serial"
        self.known_by_its_cable = self._by_line
        if not self._by_line:
            return
        if problem := self.line_problem(unit.model_dump()):
            raise ConfigError(f"instrument {unit.name}: {problem}")
        # untested: e3631a-line-pause
        later = "power comes on within about 8 seconds, or later below 9600 baud"
        comes_on = self.words.comes_on.replace("power comes on at once", later)
        self.words = self.words._replace(comes_on=comes_on)
        self.absent_next_step = (
            "check that the supply is on, and that the cable is a null modem that crosses DTR"
            " and DSR too: with three wires the supply hears and never answers. Under its I/O"
            " Config key it needs RS-232 and the baud rate and parity in the bench file"
        )

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        frame = fields["data_bits"], fields["parity"]
        if fields["baud"] in _BAUDS and frame in _FRAMES and fields["stop_bits"] == 2:
            return None
        return (
            "this supply needs 1200, 2400, 4800 or 9600 baud, 8 data bits with no parity or"
            " 7 with even or odd, and always 2 stop bits. Its I/O Config key shows the baud"
            " rate and the parity. 300 and 600 baud are too slow for Beamfind"
        )

    @classmethod
    def line_settings_for(cls, unit: UnitConfig) -> LineSettings:
        """The pause runs from when a message is handed to the port, so it's longer by the
        time that the longest one takes to go out."""
        settings = super().line_settings_for(unit)
        own = settings.framing
        pause = own.after_set_s + 11 * own.max_line_bytes / settings.baud
        return replace(settings, framing=replace(own, after_set_s=pause))

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> SimGateway | SimLineE3631A:
        if kind_of(unit, HPE3631A) == "serial":
            settings = HPE3631A.line_settings_for(unit)
            return SimLineE3631A(clock=clock, line_settings=settings)
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(unit.link, unit.gateway_serial, clock=clock, sleep=sleep)

    def rated(self, output: str) -> Rated:
        return RATED[output]

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """An OFF always passes, and an ON only for an approved turn-on."""
        off = form.wire == "OUTPut" and args.get("state") is False
        if form.effect is Effect.ENERGIZE and not (off or self.energizing):
            raise ToolError(f"Only {self.unit.name}_output_on sends {form.wire}.")

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """The serial number is always 0 (p. 104), so its name and firmware stand in."""
        fields = super().identity_fields(reply)
        if len(fields) == 4 and fields[2] == "0":
            fields[2] = "/".join((*fields[:2], fields[3])).replace(" ", "-")
        return fields

    # untested: e3631a-old-answer
    def identify(self, ctx: SequenceContext) -> Identity:
        """Over GPIB an answer that nobody read comes first, and then the name is still to
        come. So Beamfind listens on, and asks nothing again. A serial line sets such an
        answer aside."""
        self._old = False
        try:
            return super().identify(ctx)
        except ToolError as error:
            wrong = error
        with suppress(NothingHeard):
            for _ in range(OLD_MAX if self._old and not self._by_line else 0):
                with suppress(ToolError):
                    return self.check_identity(ctx.listen(_OLD).decode("latin-1"))
        raise wrong

    def check_identity(self, reply: str) -> Identity:
        self._old = len(self.identity_fields(reply)) != 4
        return super().check_identity(reply)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        """At setup there's no call before it whose answer could be left."""
        return super().found_identity(reply)

    # Replies

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, **args: Any
    ) -> re.Match[str] | None:
        """The reply, or None if it hasn't this form."""
        try:
            reply = ctx.query(entry, args)
        except ContractViolation as error:
            reply = str(error)
        found = re.fullmatch(form, reply.strip())
        if found is None:
            self.misread(render(ctx._form(entry, "query"), args), reply)
        return found

    def _number(self, ctx: SequenceContext, entry: str, **args: Any) -> float | None:
        found = self._ask(ctx, entry, _NUMBER, **args)
        return found and float(found[1])

    def _size(self, output: str, entry: str, volts: float | None) -> float | None:
        """A setpoint without its sign, or None if that's the wrong one."""
        if volts and (volts < 0) is not RATED[output].negative:
            self.misread(f"{entry} for {output}", f"{volts:g} V")
            return None
        return volts and abs(volts)

    def connected(self, ctx: SequenceContext) -> Connected:
        return Connected([], [])

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        """Off only if both answers say so and the version stands between them."""
        self._live = "unknown"
        # untested: e3631a-asked-twice
        first = self._ask(ctx, "output.state", "[01]")
        version = self._ask(ctx, "system.version", r"\d{4}\.\d")  # p. 104
        last = self._ask(ctx, "output.state", "[01]")
        if first and version and last:
            if first[0] == last[0]:
                self._live = "on" if last[0] == "1" else "off"
            else:
                self.misread("OUTPut?", f"{first[0]}, then {last[0]}")
        return self._live

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        found = self._ask(ctx, "apply", rf'"{_NUMBER},{_NUMBER}"', output=output)
        volts = found and self._size(output, "APPLy?", float(found[1]))
        now = volts, found and float(found[2])
        self._held = {**self._held, output: now}
        return now

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        volts = self._number(ctx, "measure.voltage", output=output)
        amps = self._number(ctx, "measure.current", output=output)
        watts = None if volts is None or amps is None else round(abs(volts * amps), 6)
        n = OUTPUTS.index(output) + 1
        found = self._ask(ctx, "status.output", r"\+?([0-3])", n=n) if on else None
        return Measured(volts, amps, watts, found and _MODES[found[1]])

    # What goes out

    def _take(self, ctx: SequenceContext) -> None:
        with ctx.framing():
            ctx.send("system.remote")

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """On a serial line at once, and again after the whole pause: one may get lost."""
        if not self._by_line:
            ctx.send("output.state", {"state": False})
            return
        ctx.transport.hurry()
        # untested: e3631a-remote-first
        for _ in range(2):
            self._take(ctx)
            ctx.send("output.state", {"state": False})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        ctx.send("output.state", {"state": True})

    def _select(self, ctx: SequenceContext, output: str) -> None:
        """A setting goes to the output that's selected, which the panel can change."""
        with ctx.framing():
            ctx.send("instrument.select", {"output": output})
            found = self._ask(ctx, "instrument.select", "P6V|P25V|N25V")
        if found is None or found[0] != output:
            raise ToolError(
                f"{self.unit.name} didn't say that {output} is selected, so nothing more was"
                " sent.",
                unit=self.unit.name,
                next_step="Try again, with nobody at its panel.",
            )

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        self._select(ctx, output)
        if quantity == "volts":
            value = RATED[output].signed(value)
        ctx.send(_SETTINGS[quantity], {quantity: value})

    # What can change an output by itself

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        """With tracking on, a change of one 25 V output goes to the other too (p. 96). This
        comes first in each write, and somebody may have pressed Local."""
        if self._by_line:
            self._take(ctx)
        if not {"P25V", "N25V"} & {*outputs}:
            return {}
        found = self._ask(ctx, "output.track", "[01]")
        state = {None: "unknown", "1": "on", "0": "off"}[found and found[0]]
        return {"Tracking of P25V and N25V (its Track key)": state}

    # untested: e3631a-trigger
    def refuses(
        self, ctx: SequenceContext, output: str, volts: float | None
    ) -> tuple[str, str] | None:
        """Before a turn-on: a trigger may wait for up to an hour, and nothing tells that one
        does. But the supply says where it would go (pp. 97, 98): to 0 V, which harms nothing,
        whatever the amps, and is what it says after each power-on (p. 105). Or to what's set
        now, give or take a step, since the two answers can be rounded in different ways. A
        live change doesn't look, since only another program can have stored one since."""
        if volts is None or self._live != "off":
            return None
        self._select(ctx, output)
        to = self._number(ctx, "source.voltage.triggered")
        to = self._size(output, "VOLTage:TRIGgered?", to)
        amps = self._number(ctx, "source.current.triggered")
        held, rated = self._held[output], RATED[output]
        stays = (
            None not in (to, amps, *held)
            and abs(to - held[0]) <= rated.volts_step
            and abs(amps - held[1]) <= rated.amps_step
        )
        if to == 0 or stays:
            return None
        where = "somewhere that couldn't be read"
        if None not in (to, amps):
            where = f"to {RATED[output].signed(to):g} V, {amps:g} A"
        why = f"A trigger may be waiting from another program. It would take {output} {where}."
        way = "Switch the supply off and on at its power switch, which ends that."
        return why, f"{way} Then set it again."

    def read_error(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "system.error", r"([+-]?\d+),.*")
        return None if found is None or int(found[1]) == 0 else found[0]

    # The panel

    def release_panel(self, ctx: SequenceContext) -> None:
        """No command does over GPIB (p. 143). Over RS-232 Beamfind sends none, since the
        supply may not answer in local."""

    def panel_stop(self) -> str:
        """Pp. 13, 50, 60."""
        return (
            "Unsure? Use its power switch. Otherwise look at the display: OFF means that all"
            " three outputs are off. If it's not there, press Local, then Output On/Off once,"
            " which toggles."
        )

    def fixed_outputs(self) -> Mapping[str, str]:
        return {}
