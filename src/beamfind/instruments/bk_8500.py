"""BK Precision's 8500 electronic loads, on a serial line that carries frames.

Nobody on the project has one. Every command is from BK's 8500 manual, version 032218,
which M cites here, and so is all that's said of what the load does.

One answer (0x5F, M pp. 68 and 69) has the input, the panel's lock, the readings and the
load's warnings. The input counts as off only if that answer says so and no current flows.
Above its volts the load turns its input off. At its amps or watts it only holds (M pp. 43
and 44), so those two bits aren't trips while the input is on.

``FramedLoad`` is for all loads that speak this protocol. A family on it adds its models and
the facts that differ (``BK8500``)."""

import time
from collections.abc import Callable, Mapping
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from beamfind.catalog.model import Form
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    IdentitySequence,
    OutputState,
    ToolError,
    ask_identity,
)
from beamfind.load.driver import LoadDriver
from beamfind.load.limits import LoadModelRow
from beamfind.load.types import QUANTITIES, Measurements, Mode
from beamfind.sim.bk_8500 import SimBK8500
from beamfind.transports.base import (
    ContractViolation,
    DeadlineExceeded,
    InstrumentRefused,
    Transport,
)
from beamfind.transports.bk_8500 import (
    BAUDS,
    FRAME_BYTES,
    LINE_FRAMING,
    BK8500Transport,
    TwoAnswers,
)
from beamfind.transports.open import Serial
from beamfind.words import listed
from beamfind.workers import IDN_ENTRY, Refused, SequenceContext

STATE: Final = "measure.all"
_LINE: Final = {
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
}
# Without USB IDs, since neither maker gives those of its adapter.
_PREVIEW: Final = {"baud": 9600, **_LINE}
# By the maker's numbers (M p. 56).
_MODES: tuple[Mode, ...] = ("cc", "cv", "cp", "cr")
# Each setting's entry, its argument, and how many of the maker's units make one.
_SETTINGS: Final = {
    "cc": ("current", "amps", 10_000),
    "cv": ("voltage", "volts", 1000),
    "cp": ("power", "watts", 1000),
    "cr": ("resistance", "ohms", 1000),
    "volts": ("voltage.protection", "volts", 1000),
    "amps": ("current.protection", "amps", 10_000),
    "watts": ("power.protection", "watts", 1000),
    # An ITECH's.
    "shutoff": ("current.shutoff", "amps", 10_000),
    "max_power": ("power.hardware", "watts", 1000),
}
_LEVEL_WIRES: Final = ("X02", "X22", "X24", "X26", "X80", "X82", "X84")
# The function that 0x5E gives (M p. 68). SHORT is asked about on its own.
_PROGRAMS: Final = ("normal", "normal", "transient", "list", "battery")
# The question for who it is (M p. 69), also ITECH's.
WHO: Final = IdentitySequence(
    question="X6A?",
    in_words="a message of 26 bytes that asks for model, firmware and serial number",
)
# untested: bk-off-needs-no-current
# Less than this isn't taken for current, or less than 0.2 % of the rating if that's more.
# With none, the reading may be off by 0.15 % of it, or by 45 mA on an 8502 (M pp. 16 and
# 17). An ITECH's may be off by 0.05 % (its manual, version 2.2, pp. 50 to 63).
STILL_A: Final = 0.05
# The readings are renewed at a rate that the manual doesn't give (M p. 13). So a stop that
# still reads a current looks once more after this long.
# untested: bk-off-needs-no-current
SECOND_LOOK_S: Final = 0.5


class State(NamedTuple):
    """What 0x5F says (M pp. 68 and 69)."""

    volts: float
    amps: float
    watts: float
    remote: bool
    on: bool
    warnings: int  # the low byte


REVERSED, OVER_VOLTS, AT_AMPS, AT_WATTS, TOO_HOT = 1, 2, 4, 8, 16


def _whole(data: bytes) -> int:
    """The lowest byte first. The manual gives no sign, and a small number under 0 would
    otherwise read as a huge current."""
    return int.from_bytes(data, "little", signed=True)


def state_in(reply: str) -> State:
    data = bytes.fromhex(reply)
    volts, amps, watts = (_whole(data[n : n + 4]) for n in (0, 4, 8))
    readings = volts / 1000, amps / 10_000, watts / 1000
    return State(*readings, bool(data[12] & 4), bool(data[12] & 8), data[13])


def simulated(model: str) -> Callable[..., SimBK8500]:
    """A driver's ``simulator``, of this model."""

    def build(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimBK8500:
        return SimBK8500(
            model, serial=unit.instrument_serial, baud=unit.baud, clock=clock
        )

    return build


class FramedLoad(LoadDriver):
    """What the loads that speak in these frames share."""

    vid = None
    catalog_file = "bk_8500.json"
    bench_sheet = "bk-8500"
    checked_text = None
    untested_sentence = (
        "Know how to stop the load at its panel, and watch it the first time its input"
        " turns on."
    )
    # untested: bk-after-a-trip
    unsure = (
        "how fast it shuts off above its volts, what its input reads after that, or whether"
        " it then comes on again by itself"
    )
    local_key = "Local"
    reached_by = (Serial(BK8500Transport),)
    allow_usb_port = True  # the load itself gives a serial number
    line_framing = LINE_FRAMING
    serial_preview_settings = _PREVIEW
    trips_at_level = frozenset()
    # untested: bk-after-a-trip
    off_lag_s = 1.5  # a guess
    cc_margin_steps = 1
    # untested: bk-limits-first
    # untested: bk-limit-under-setting
    limits_first = True  # its limits cap its settings (M pp. 13, 43 and 72)
    # untested: bk-link-times
    answers_late = True
    # untested: bk-refusals
    looks_last = True  # nobody says that it answers less in local
    # untested: bk-link-times
    call_s = 20.0  # a status has 16 questions, and each may take 0.8 s and more
    panel_way = ""  # how to turn the input off at the panel
    # The levels that are another setting than the one that caps a setpoint.
    level_settings = MappingProxyType({})

    # The sequence whose last set the load refused, and how it said so.
    _refused = None
    # Whether a stop's question got two answers, so that it doesn't know which is right.
    _two = False
    _helped = None  # the stop that went on after that

    def unit_problem(self, unit: UnitConfig) -> str | None:
        return self.line_problem(
            {name: getattr(unit, name) for name in ("baud", *_LINE)}
        )

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        wrong = [name for name, value in _LINE.items() if fields[name] != value]
        if fields["baud"] not in BAUDS:
            wrong.insert(0, "baud")
        if wrong:
            return (
                f"these loads need {listed([str(baud) for baud in BAUDS], 'or')} baud, 8"
                " data bits, no parity, 1 stop bit and no flow control. Correct"
                f" {listed(wrong)}"
            )
        return None

    # Who it is

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """M p. 69: 5 characters for the model, the firmware with its low byte first, and
        10 characters for the serial number. It names no maker, so that's the family's.
        Nobody says what fills the rest, so what's behind a NUL, a blank or an 0xFF at the
        end is left out."""
        data = bytes.fromhex(reply)
        name, serial = (
            # untested: bk-names
            part.split(b"\0")[0].rstrip(b" \xff").decode("ascii")
            for part in (data[:5], data[7:17])
        )
        if not (name + serial).isprintable():
            return []
        maker = cls.models[0].idn_maker
        return [maker, name, serial, f"{data[6]:x}.{data[5]:02x}"]

    def read_identity(self, ctx: SequenceContext) -> str:
        return ask_identity(self.identity_sequence, partial(ctx.query, IDN_ENTRY))

    # Its answers

    def _ask_for(self, ctx: SequenceContext, entry: str) -> str | None:
        """The answer, or None if none that counts came. Only a link that failed raises."""
        try:
            return ctx.query(entry)
        except InstrumentRefused as error:
            ctx.note(str(error))
            return None
        except ContractViolation, DeadlineExceeded, Refused:
            return None

    def _number(self, ctx: SequenceContext, setting: str) -> float | None:
        entry, _, scale = _SETTINGS[setting]
        reply = self._ask_for(ctx, f"{entry}.read")
        return None if reply is None else _whole(bytes.fromhex(reply)[:4]) / scale

    def _choice(self, ctx: SequenceContext, entry: str) -> int:
        """The answer's one byte, or one that is no choice anywhere."""
        reply = self._ask_for(ctx, entry)
        return 0xFF if reply is None else bytes.fromhex(reply)[0]

    def _stopping(self, ctx: SequenceContext) -> bool:
        return self._framing is ctx and self._purpose == "stop"

    def _settled(self, ctx: SequenceContext) -> bool:
        """After two answers to one command. A stop goes on, once, when the line is silent and
        the load has said who it is, as after any lost answer. Nothing else does."""
        if not self._stopping(ctx) or self._helped is ctx:
            return False
        self._helped = ctx
        ctx.clear()
        self.read_identity(ctx)
        return True

    def _state(self, ctx: SequenceContext) -> str | None:
        """The answer to 0x5F, for the input or for the readings. Without one the input is
        unknown, and no approval stands."""
        reply = None
        try:
            reply = self._ask_for(ctx, STATE)
        except TwoAnswers:
            if not self._settled(ctx):
                raise
            self._two = True
        finally:
            if reply is None:
                self._record(ctx, "unknown")
        return reply

    def read_input(self, ctx: SequenceContext) -> str | None:
        """Behind a stop's OFF a current gets a second look, since the reading can lag."""
        reply = self._state(ctx)
        # untested: bk-off-needs-no-current
        current = reply is not None and self._draws_while_off(state_in(reply))
        if current and self._stopping(ctx):
            self.sleep(SECOND_LOOK_S)
            reply = self._state(ctx)
        return reply

    def reads_input(self, entry_id: str) -> bool:
        return entry_id == STATE

    # untested: bk-off-needs-no-current
    def _draws_while_off(self, said: State) -> bool:
        flows = abs(said.amps) >= self._still_a()
        return said.remote and not said.on and flows

    def _still_a(self) -> float:
        return STILL_A if self.row is None else max(STILL_A, self.row.amps / 500)

    # untested: bk-holds
    def off_by(self, quantity: str, reads: float) -> float:
        """M pp. 16 and 17: up to 0.2 % of the amps and of the rating, and 1 % of the watts
        with 0.1 % of the rating."""
        rated = getattr(self.row, quantity)
        if quantity == "amps":
            return (reads + rated) / 500
        return reads / 100 + rated / 1000

    def input_state(self, reply: str) -> OutputState:
        """Unknown in local, where a key can change it at any time, and with a current that
        an input that's off shouldn't draw."""
        said = state_in(reply)
        if not said.remote:
            return "unknown"
        if said.on:
            return "on"
        return "unknown" if self._draws_while_off(said) else "off"

    def why_unknown(self, reply: str) -> str | None:
        said = state_in(reply)
        if not said.remote:
            return "The panel has control, so the input is unknown."
        if self._draws_while_off(said):
            return (
                f"It says that its input is off, but it still draws {said.amps:g} A."
                " Disconnect the source."
            )
        return None

    def found_local(self, reply: str) -> bool:
        return not state_in(reply).remote

    # untested: bk-holds
    def holds_now(self, said: State) -> frozenset[str]:
        """The quantities whose warning means that it holds, and hasn't tripped. Beside an
        input that's off it's a shutoff: a BK's manual says both (M pp. 13, 43 and 44)."""
        return self.holds if said.on else frozenset()

    def beside(self, ctx: SequenceContext, reply: str) -> Measurements | None:
        return self._sample(ctx, reply)

    def _sample(self, ctx: SequenceContext, reply: str) -> Measurements:
        """At a limit where it holds it hasn't tripped. Reversed volts are no reading of the
        source, and without one no turn-on goes out."""
        said = state_in(reply)
        holds = self.holds_now(said)
        at = [
            quantity
            for quantity, bit in (("amps", AT_AMPS), ("watts", AT_WATTS))
            if said.warnings & bit
        ]
        flags: dict[str, bool | None] = {
            # untested: bk-volts-flag-while-off
            "ovp": bool(said.warnings & OVER_VOLTS),
            "ocp": "amps" in at and "amps" not in holds,
            "opp": "watts" in at and "watts" not in holds,
            "otp": bool(said.warnings & TOO_HOT),
        }
        # untested: bk-after-a-trip
        self._notice(
            ctx,
            f"{self.unit.name} may turn its input on again by itself after a shutoff",
            f". Turn it off with {self.unit.name}_input_off and disconnect the source."
            if any(flags.values())
            else None,
        )
        volts = None if said.warnings & REVERSED else said.volts
        holding = tuple(quantity for quantity in at if quantity in holds)
        return Measurements(volts, said.amps, said.watts, flags, holding)

    def read_measurements(self, ctx: SequenceContext) -> Measurements | None:
        if (reply := self._state(ctx)) is None:
            return None
        if state_in(reply).warnings & REVERSED:
            ctx.note(
                "The load reports reversed voltage. Switch the source off and swap its"
                " leads at the load."
            )
        return self._sample(ctx, reply)

    def observe_protection(
        self, ctx: SequenceContext, entry_id: str, reply: str
    ) -> None:
        if entry_id == STATE:
            self._record_trips(ctx, self._sample(ctx, reply).trip_flags)
        for quantity, setting in self._level_settings():
            entry, _, scale = _SETTINGS[setting]
            if entry_id == f"{entry}.read":
                level = _whole(bytes.fromhex(reply)[:4]) / scale
                self._record_level(ctx, quantity, level)

    def read_mode(self, ctx: SequenceContext) -> Mode | None:
        number = self._choice(ctx, "function.read")
        return _MODES[number] if number < len(_MODES) else None

    def read_setpoint(self, ctx: SequenceContext, mode: Mode) -> float | None:
        return self._number(ctx, mode)

    def read_levels(self, ctx: SequenceContext) -> dict[str, float | None]:
        settings = self._level_settings()
        return {quantity: self._number(ctx, setting) for quantity, setting in settings}

    def _level_settings(self) -> list[tuple[str, str]]:
        """Each shutoff level with the setting that it's read from."""
        settings = {quantity: quantity for quantity in QUANTITIES}
        return list((settings | self.level_settings).items())

    def read_short(self, ctx: SequenceContext) -> OutputState:
        number = self._choice(ctx, "mode.read")
        off = "off" if number < len(_PROGRAMS) else "unknown"
        return "on" if number == 1 else off

    def read_test_program(self, ctx: SequenceContext) -> str | None:
        number = self._choice(ctx, "mode.read")
        return _PROGRAMS[number] if number < len(_PROGRAMS) else None

    def read_remote_sense(self, ctx: SequenceContext) -> OutputState:
        number = self._choice(ctx, "system.sense.read")
        return {0: "off", 1: "on"}.get(number, "unknown")

    def read_messages(self, ctx: SequenceContext) -> tuple[list[str], bool]:
        """Bytes that nobody asked for. A whole frame could be an answer that came late, and
        then the one that was read may be older than its question."""
        take = getattr(ctx.transport, "take_unsolicited", None)
        strays = [text for _, text in take()] if take is not None else []
        whole = any(len(bytes.fromhex(text)) >= FRAME_BYTES for text in strays)
        whole, self._two = whole or self._two, False
        return [f"The load sent {text} unasked." for text in strays], whole

    def restarted(self, transport: Transport) -> bool:
        """It says nothing as it starts."""
        return False

    # What goes out

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """Off is always let through. On and the shutoff settings go out only from an
        approved, committed turn-on. A command that only the other make's manual has
        never goes out."""
        cited = form.manual_by_profile
        if self.row is not None and cited and self.row.profile not in cited:
            raise ToolError(f"The {self.row.idn_model}'s manual has no {form.wire}.")
        if form.wire == "X21" and args.get("state") != 0 and self.energizing != "input":
            raise ToolError(f"Only {self.unit.name}_input_on turns the input on.")
        if form.wire in _LEVEL_WIRES:
            # An ITECH's delay and switch may be 0, as they were before a turn-on.
            if form.wire not in ("X82", "X84") and not args.get(form.args[0].name):
                raise ToolError(
                    f"{form.wire} wasn't sent. A shutoff setting of 0 may mean no"
                    " protection."
                )
            if self.energizing != "levels":
                raise ToolError(
                    f"Only {self.unit.name}_input_on sets the shutoff settings."
                )

    # untested: bk-refusals
    def _switch(self, ctx: SequenceContext, entry: str, state: int) -> None:
        """What it did is for the reading behind this to say. A refusal mustn't end a stop,
        with the input on or the panel locked."""
        try:
            try:
                ctx.send(entry, {"state": state})
            except TwoAnswers:
                if not self._settled(ctx):
                    raise
                ctx.send(entry, {"state": state})
        except InstrumentRefused as error:
            ctx.note(f"T{str(error)[1:]}.")

    def enter_remote(self, ctx: SequenceContext) -> None:
        self._switch(ctx, "system.remote", 1)

    def leave_remote(self, ctx: SequenceContext) -> None:
        self._switch(ctx, "system.remote", 0)

    def send_off(self, ctx: SequenceContext) -> None:
        self._switch(ctx, "input", 0)

    def send_on(self, ctx: SequenceContext) -> None:
        if ctx.op_id is None:
            raise Refused("The input is turned on only after the call's commit.")
        self._switch(ctx, "input", 1)

    def _set(self, ctx: SequenceContext, entry: str, name: str, value: int) -> None:
        """A refusal waits for ``check_set``, behind the read-back."""
        try:
            ctx.send(entry, {name: value})
        except InstrumentRefused as error:
            self._refused = ctx, str(error)

    def _set_number(self, ctx: SequenceContext, setting: str, value: float) -> None:
        """In the maker's whole units, never rounded up."""
        entry, name, scale = _SETTINGS[setting]
        self._set(ctx, entry, name, int(Decimal(str(value)) * scale))

    def set_mode(self, ctx: SequenceContext, mode: Mode) -> None:
        self._set(ctx, "function", "mode", _MODES.index(mode))

    def set_setpoint(self, ctx: SequenceContext, mode: Mode, value: float) -> None:
        self._set_number(ctx, mode, value)

    def set_level(self, ctx: SequenceContext, quantity: str, value: float) -> None:
        self._set_number(ctx, quantity, value)

    def check_set(self, ctx: SequenceContext, setting: str) -> None:
        refused, self._refused = self._refused, None
        if refused is not None and refused[0] is ctx:
            raise ToolError(
                f"The load returned an error after the {setting} change: {refused[1]}.",
                next_step=f"check what the load holds with {self.unit.name}_status",
            )

    def panel_stop(self) -> str:
        return self.panel_way


def load_row(
    model: str,
    volts: float,
    amps: float,
    watts: float,
    step: float,
    *,
    maker: str = "BK Precision",
    profile: str = "bk",
    ohms: tuple[float, float] = (0.1, 4000),
    watts_step: float = 0.001,
) -> LoadModelRow:
    """M pp. 16 to 18 for BK's. Each step is one that the load keeps over the whole range.
    Only ohms and watts get coarser there, a BK's from 10 ohms and 100 W."""
    return LoadModelRow(
        maker,
        model,
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        volts=volts,
        amps=amps,
        watts=watts,
        profile=profile,
        volts_step=0.01,
        amps_step=step,
        watts_step=watts_step,
        ohms_step=0.01,
        ohms_range=ohms,
        volts_low=0.1,
    )


class BK8500(FramedLoad):
    model = "bk_8500"
    simulator = simulated("8500")
    # untested: bk-names
    display = "vfd matrix green"
    models = (
        load_row("8500", 120, 30, 300, 0.001),
        load_row("8502", 500, 15, 300, 0.001),
        load_row("8510", 120, 120, 600, 0.01),
        load_row("8512", 500, 30, 600, 0.01),
        load_row("8514", 120, 240, 1200, 0.01),
        load_row("8518", 60, 240, 1200, 0.01),
        load_row("8520", 120, 240, 2400, 0.01),
        load_row("8522", 500, 120, 2400, 0.01),
        load_row("8524", 60, 240, 5000, 0.01),
        load_row("8526", 500, 120, 5000, 0.01),
    )
    family_label = "BK 8500"
    identity_sequence = WHO
    # untested: bk-holds
    # untested: bk-amps-in-cv
    # M pp. 43 and 44. Of the four modes, p. 43 leaves out constant voltage.
    holds = frozenset({"amps", "watts"})
    amps_hold_in = frozenset({"cc", "cr", "cp"})
    # untested: bk-trip-above-volts
    # M p. 43 has the 5 %, and nobody gives a time.
    trip_time = (
        "a time that its manual doesn't give, and the volts can go about 5% above their"
        " setting first"
    )
    # M pp. 9, 11 and 12.
    panel_way = (
        "Press Shift, then Local, to unlock the panel. Then press On/Off once if the"
        " display doesn't show OFF. If unsure, disconnect the source."
    )
