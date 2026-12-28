"""Korad's KA supplies with one output, also sold as RND and Tenma, on a serial line.

Nobody on the project owns one. Every command is from the makers' command sheets, which
the catalog cites, and how these supplies behave is what their owners have reported.

A set gets no answer, a command that comes too soon is dropped without a sign, and "on" is
one bit of one bare byte. So an output is read by four questions (``judged``), a setting is
read back before the next one goes out, and an OFF goes out twice."""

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
from beamfind.instruments.base import (
    IDENTITY_NEXT_STEP,
    Identity,
    IdentitySequence,
    OutputState,
    ToolError,
)
from beamfind.sim.korad_ka import SimKoradKA
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.supply.hooks import Lacking, SupplyWords
from beamfind.supply.limits import Rated, SupplyModelRow
from beamfind.supply.types import Connected, Measured, Quantity
from beamfind.transports.base import ContractViolation
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial
from beamfind.transports.serial import LineFraming
from beamfind.words import listed
from beamfind.workers import SequenceContext

LINE: Final = {
    "baud": 9600,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
}
# Numbers have two places for volts and three for amps. NULs can stand behind them, and
# behind the amps that are set one more character, which belongs to an earlier *IDN?.
_VOLTS, _AMPS = r"(\d\d\.\d\d)\x00*", r"(\d\.\d{3})\x00*"
_NUMBERS: Final = {
    "source.voltage": _VOLTS,
    "source.current": rf"{_AMPS}[ -~]?",
    "measure.voltage": _VOLTS,
    "measure.current": _AMPS,
}
_SETTINGS: Final = {"volts": "source.voltage", "amps": "source.current"}
_NAME = re.compile(r"(KORAD|RND|TENMA) ?(\S+?) ?V(\d+\.\d+)(?: SN:([!-+\--~]{1,64}))?")

_ON, _MODES, _STEADY, _TRIPPED = 0x40, 0x0C, 0x01, 0xFF
# untested: korad-off-caveat
OFF_CAVEAT: Final = (
    'Nobody has compared this supply\'s "off" with a meter yet. After a turn-off, look at its'
    " OUT light or a meter."
)
# untested: korad-battery-unknown
LIVE_VOLTS, LIVE_AMPS = 0.5, 0.01  # with this much an output isn't called off


# untested: korad-dead-keys
BY_HAND: Final = (
    "Use its power button, which always works. Its other keys can be locked while Beamfind"
    " uses it."
)
# untested: korad-trip-unknown
CLEARED: Final = "Clearing a trip at its key may bring the power back."
# untested: korad-battery-unknown
HELD: Final = (
    "Take that off, or check that the OUT light on its front is out. Connect it only after"
    " a turn-on."
)


class Said(NamedTuple):
    """The four answers of one read, in the order they're asked for."""

    before: int
    volts: float
    amps: float
    after: int


def judged(said: Said) -> tuple[OutputState, tuple[str, str] | None]:
    """What the output is by these answers. If that's unknown, also why, and what a person
    does then. Only the two statuses can say off, and the volts and amps can only speak
    against it."""
    both = said.before, said.after
    codes = " and ".join(dict.fromkeys(f"0x{status:02X}" for status in both))
    # untested: korad-trip-unknown
    if _TRIPPED in both:
        why = (
            f"It answered {codes}, as one did after its OVP or OCP had tripped, and that"
            f" says nothing about its output. {CLEARED}"
        )
    elif any(status & _MODES == _MODES for status in both):
        why = f"It answered {codes}, which a supply with one output can't."
    elif all(status & _ON for status in both):
        return "on", None
    elif said.before != said.after or said.before & _ON or said.amps >= LIVE_AMPS:
        held = f"{said.volts:.2f} V, {said.amps:.3f} A"
        why = f"Its answers don't fit together: {codes}, with {held}."
    elif said.volts < LIVE_VOLTS:
        return "off", None
    else:
        why = (
            "It says that it's off, but something holds its terminals at"
            f" {said.volts:.2f} V, such as a battery, so Beamfind can't confirm it."
        )
        return "unknown", (why, HELD)
    return "unknown", (why, BY_HAND)


@dataclass(frozen=True)
class KoradRow(SupplyModelRow):
    profile: str
    volts: float
    amps: float


# Volts and amps from Korad's KA3000/6000 guide p. 17 and Tenma's guide p. 7.
_ROWS = tuple(
    KoradRow(
        maker,
        model,
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        channels=("CH1",),
        profile=maker.lower(),
        volts=volts,
        amps=amps,
        from_manual=True,
    )
    for maker, model, volts, amps in (
        ("KORAD", "KA3003P", 30, 3),
        ("KORAD", "KA3005P", 30, 5),
        ("KORAD", "KA6003P", 60, 3),
        ("RND", "320-KA3005P", 30, 5),
        ("TENMA", "72-2535", 30, 3),
        ("TENMA", "72-2540", 30, 5),
    )
)
_TEN_AMPS = "it gives 10 A or more, and its answers for the amps have another form"
_KD = "after a trip its knob brings the output back"
# Models known by name only, and why Beamfind doesn't drive them.
REFUSED: Final = {
    # untested: korad-other-models
    "72-2550": "nobody has shown yet that these commands work on it. Its owner can help"
    " with the short check that Beamfind has for these supplies",
    # untested: korad-other-models
    "KA6002P": "Korad's guide contradicts itself on it",
    "KA6005P": "Korad's guide contradicts itself on it",
    "KA3010P": _TEN_AMPS,
    "72-2930": _TEN_AMPS,
    "KA3005PS": "it wants a line end behind each command, and answers in another form",
    "KD3005P": _KD,
    "KD6005P": _KD,
    "320-KD3005P": _KD,
    "72-2705": _KD,
    "72-2710": _KD,
    "KA3305P": "it has several outputs",
    "KD3305P": "it has several outputs",
}


class KoradKA(SeparateSwitchSupply):
    model = "korad_ka"
    reached_by = (Serial(LineTransport),)
    models = _ROWS
    vid = None
    catalog_file = "korad_ka.json"
    family_label = "Korad KA"
    checked_text = None
    untested_sentence = "Stay within reach of its power button."
    # untested: korad-off-caveat
    unsure = "whether its output is really off each time it says so"
    bench_sheet = "korad-ka3005p"
    known_by_its_cable = True
    fixed_line = True
    # untested: korad-off-caveat
    off_caveat = OFF_CAVEAT
    allow_usb_port = True  # the number that its USB port gives looks the same on all
    serial_preview_settings = {"usb_vid": "0416", "usb_pid": "5011"} | LINE
    # untested: korad-pauses
    line_framing = LineFraming(
        line_ending=b"",
        prompts=(),
        clear_byte=None,
        after_reply_s=0.25,
        after_set_s=0.6,
        quiet_s=0.1,
    )
    # untested: korad-name-twice
    identity_sequence = IdentitySequence(again_if_silent=True, twice=True)
    words = SupplyWords(
        # untested: korad-pauses
        comes_on=(
            "After your Yes, power comes on within about 4 seconds, and Beamfind needs 2 more"
            " to see it. At switch-on it can go above the set volts for a moment: with 3.3 V"
            " set, somebody measured 3.76 V. The current limit doesn't hold back what its own"
            " capacitor gives."
        ),
        follows="follows",  # it has one output
        raise_volts="raise the level at its front",  # which can't be read, so unused
        raise_any="see its own guide",
        # untested: korad-trip-unknown
        stays_off=(
            "It may have given power for a moment. After a trip of its OVP or OCP it can"
            f" read the same. {CLEARED}"
        ),
        within_reach="power button",
    )
    unreadable = Lacking(
        ("volts", "amps"),
        "there's no command for their levels, and its answers about them aren't reliable",
    )
    # untested: korad-dead-keys
    keys_return = (
        "Its keys may be dead until a while after Beamfind's last question to it. Its power"
        " button always works."
    )

    # What its last read said, None if one answer hadn't its form, and why the output came
    # out unknown, with the way out.
    _said = None
    _reason = None
    # The volts that it gave as it was last read on, until a stop has said them.
    _gave = None

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimKoradKA:
        """A KA3005P, an older one if the entry has a name in place of a number."""
        named = "/" in unit.instrument_serial
        serial = None if named else unit.instrument_serial
        return SimKoradKA(serial=serial, clock=clock)

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        if wrong := [name for name, value in LINE.items() if fields[name] != value]:
            return (
                "these supplies need 9600 baud, 8 data bits, no parity, 1 stop bit and no"
                f" flow control. Correct {listed(wrong)}"
            )
        return None

    # Who it is

    @classmethod
    def _identity_of(cls, reply: str, unit: str | None = None) -> Identity:
        """The model in a reply that has no commas and may end in stray bytes. Without a
        serial number its maker, model and firmware stand in for one."""
        step = None if unit is None else IDENTITY_NEXT_STEP
        found = _NAME.fullmatch(re.sub(r"[^ -~]+$", "", reply))
        if found is None:
            raise ToolError(
                f"*IDN? read {reply!r}, which isn't the name of a supply that this driver"
                " knows",
                unit=unit,
                command="*IDN?",
                next_step=step,
            )
        maker, model, version, serial = found.groups()
        row = next(
            (r for r in cls.models if (r.idn_maker, r.idn_model) == (maker, model)),
            None,
        )
        if row is None:
            why = REFUSED.get(model, "it isn't one that this driver lists")
            raise ToolError(
                f"Beamfind doesn't drive a {maker} {model}: {why}.",
                unit=unit,
                command="*IDN?",
                next_step=step,
            )
        firmware = f"V{version}"
        return Identity(row, serial or f"{maker}/{model}/{firmware}", firmware)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        return cls._identity_of(reply)

    def check_identity(self, reply: str) -> Identity:
        identity, wanted = (
            self._identity_of(reply, self.unit.name),
            self.unit.instrument_serial,
        )
        problem = self.row_problem(identity.row)
        if identity.serial != wanted:
            problem = f"expected {wanted!r}, found {identity.serial!r}"
        if problem is not None:
            raise ToolError(
                f"{self.unit.name} isn't the supply in the bench file: {problem}",
                unit=self.unit.name,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        return identity

    def identify(self, ctx: SequenceContext) -> Identity:
        """A stray byte in the name would cost a stop its OFF. So a name that isn't the
        right one is asked for once more, after silence, before it counts."""
        try:
            return super().identify(ctx)
        except ToolError:
            ctx.clear()
        return super().identify(ctx)

    def connected(self, ctx: SequenceContext) -> Connected:
        """Nothing to ask. One without a number is only known by its name."""
        serial = self.unit.instrument_serial
        if "/" in serial:
            text = (
                f"{self.unit.name} gives no serial number, so Beamfind knows it only as"
                f" {serial}, at its USB port. Another one like it there would pass for it."
            )
            ctx.edit_notices(lambda found: found if text in found else [*found, text])
        return Connected([], [])

    def rated(self, output: str) -> Rated:
        steps = Decimal("0.01"), Decimal("0.001")
        return Rated(self.row.volts, self.row.amps, *steps, {})

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """An OFF always passes, and an ON only for an approved turn-on."""
        off = form.wire == "OUT{state}" and args.get("state") == 0
        if form.effect is Effect.ENERGIZE and not (off or self.energizing):
            raise ToolError(f"Only {self.unit.name}_output_on turns the output on.")

    # Replies

    def _number(self, ctx: SequenceContext, entry: str) -> float | None:
        args = {"x": 1}
        try:
            reply = ctx.query(entry, args)
        except ContractViolation as error:
            reply = str(error)
        if found := re.fullmatch(_NUMBERS[entry], reply):
            return float(found[1])
        self.misread(render(ctx._form(entry, "query"), args), reply)
        return None

    def _status_byte(self, ctx: SequenceContext, entry: str) -> int | None:
        try:
            return ctx.query_bytes(entry)[0]
        except ContractViolation as error:
            self.misread("STATUS?", str(error))
            return None

    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        """If one answer hasn't its form, all four count for nothing. None is asked again
        to mend that, since a late answer could then pass for the new one."""
        self._said = self._reason = None
        answers: list[Any] = []
        for entry in ("status", "measure.voltage", "measure.current", "status"):
            ask = self._status_byte if entry == "status" else self._number
            if (answer := ask(ctx, entry)) is None:
                return "unknown"
            answers.append(answer)
        self._said = said = Said(*answers)
        live, self._reason = judged(said)
        if live == "on":
            self._gave = said.volts
        elif live == "off" and ctx.authority.route == "safe" and self._gave is not None:
            ctx.note(
                f"It gave {self._gave:.2f} V as last read on, and {said.volts:.2f} now."
            )
            self._gave = None
        return live

    def why_unknown(self, output: str) -> tuple[str, str] | None:
        return self._reason

    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        """From the read of the output right before this, so nothing is asked twice."""
        if self._said is None:
            return Measured()
        mode = "CV" if self._said.after & _STEADY else "CC"
        return Measured(self._said.volts, self._said.amps, None, mode if on else None)

    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        volts = self._number(ctx, "source.voltage")
        return volts, self._number(ctx, "source.current")

    # What goes out. The link keeps the pauses.

    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """At once, and again after the whole pause behind a set: one may be dropped."""
        # untested: korad-off-twice
        ctx.transport.hurry()
        for _ in range(2):
            ctx.send("output.state", {"state": 0})

    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        ctx.send("output.state", {"state": 1})

    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        """Read back before anything else goes out. Else a change of both could end with
        the old volts and the new amps, if the first one got lost."""
        # untested: korad-read-back-each
        ctx.send(_SETTINGS[quantity], {"x": 1, quantity: value})
        now = self._number(ctx, _SETTINGS[quantity])
        if now != value:
            now = "It can't be read" if now is None else f"It's {now:g} now"
            raise ToolError(
                f"{output}'s {quantity} setting didn't take {value:g}, so nothing more was"
                f" sent. {now}.",
                unit=self.unit.name,
                next_step=f"Check {self.unit.name}_status, then try again.",
            )

    # What it hasn't got

    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        return {}

    def read_error(self, ctx: SequenceContext) -> str | None:
        return None

    def release_panel(self, ctx: SequenceContext) -> None:
        """Nothing does. The keys come back by themselves (``keys_return``)."""

    def fixed_outputs(self) -> Mapping[str, str]:
        return {}

    def panel_stop(self) -> str:
        return BY_HAND
