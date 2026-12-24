"""OWON OEL electronic loads over their own USB serial port.

Citations: OEL15/30/60 Programming Manual (P), OEL15/30/60 User Manual (U) and
OEL85 User Manual (H). An OEL1520 on firmware V1.5.0 was on the bench on 2026-12-21,
and it answers ON and OFF where the manual shows 1 and 0 (P p. 17).

In local the load answers every query but ``*IDN?`` with an empty line and ignores
settings without a word (the bench), so an empty ``INP?`` is how it shows that its
panel has control. It is never a reading.
"""

import re
import time
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Final

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand, quantize
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    Identity,
    IdentitySequence,
    OutputState,
    ToolError,
    ask_identity,
    untested_notice,
)
from beamfind.load.approval import high
from beamfind.load.driver import LoadDriver
from beamfind.load.limits import LoadModelRow
from beamfind.load.types import TRIPS, Measurements, Mode
from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.transports import discovery
from beamfind.transports.base import (
    ContractViolation,
    DeadlineExceeded,
    InstrumentRefused,
    Transport,
    TransportError,
)
from beamfind.transports.owon_oel import LINE_FRAMING, OwonOELTransport, SpoiledReply
from beamfind.transports.serial import LineSettings
from beamfind.workers import IDN_ENTRY, Refused, SequenceContext

COMPACT: Final = "compact"
OEL85: Final = "oel85"
_LINE: Final = {
    "baud": 115200,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
}
_PORT: Final = {"usb_vid": "1a86", "usb_pid": "7523"}  # the load's own USB port
_FUNCTIONS: dict[Mode, str] = {
    "cc": "current",
    "cv": "voltage",
    "cr": "resistance",
    "cp": "power",
}
_SETTERS = {
    "cc": ("CURR", "amps"),
    "cv": ("VOLT", "volts"),
    "cr": ("RES", "ohms"),
    "cp": ("POW", "watts"),
}
_LEVEL_SETS = ("VOLT:PROT", "CURR:PROT", "POW:PROT")
_PROTECTION = {
    "volts": "voltage.protection",
    "amps": "current.protection",
    "watts": "power.protection",
}
_PROGRAMS = {"0": "normal", "2": "ocp", "3": "opp", "4": "battery"}  # P pp. 15–16
_UNSUPPORTED = (
    "The OEL85 is not supported yet. Only identification is verified."
    " To help add support, send a bench report. Turn the input off at the panel"
    " and remove the load from the bench file by hand."
)

# The trip codes of the load's fault message (U p. 22 and the bench).
_TRIPS = {"2": "ovp", "8": "ocp", "16": "opp"}
_FAULT = re.compile(r"CH1 Output_Fault_Code (\d+)")

# U pp. 5 and 17: in remote, SHIFT then On/Off unlocks the panel. In local the same
# keys lock it, so the lock icon decides.
_COMPACT_STOP = (
    "If the lock icon shows, press SHIFT, then On/Off. Then press On/Off once if the"
    " screen shows ON. If unsure, disconnect the source."
)
_OEL85_STOP = (  # H p. 13
    "Hold LOCK until the panel unlocks. Then press On/Off once if the screen shows ON."
    " If unsure, disconnect the source."
)


def _number(
    reply: str | None, places: int = 3, *, signed: bool = False
) -> float | None:
    """None for a missing reply or anything outside the observed decimal format."""
    sign = "-?" if signed else ""
    if reply is None or not re.fullmatch(rf"{sign}[0-9]+[.][0-9]{{{places}}}", reply):
        return None
    return float(reply)


def _measurements(reply: str | None) -> Measurements | None:
    """P p. 55. None for an incomplete record or a field we can't read."""
    fields = (reply or "").split(",")
    if len(fields) != 6:
        return None
    return Measurements(
        *(_number(v, signed=True) for v in fields[:3]),
        trip_flags={
            k: {"ON": True, "OFF": False}.get(v)
            for k, v in zip(TRIPS, fields[3:], strict=True)
        },
    )


class OwonModelRow(LoadModelRow):
    @property
    def supported(self) -> bool:
        return self.profile != OEL85


def _row(
    model: str,
    volts: float,
    amps: float,
    watts: float,
    profile: str = COMPACT,
    checked: str | None = None,
) -> OwonModelRow:
    """One model. Only a model that was on the bench has had its name seen."""
    firmware = frozenset() if checked is None else frozenset({checked})
    return OwonModelRow(
        "OWON",
        model,
        pid=None,
        name_seen=checked is not None,
        bench_checked=firmware,
        volts=volts,
        amps=amps,
        watts=watts,
        profile=profile,
        # U pp. 37–38. The bench showed the OEL1520 takes finer power steps.
        volts_step=0.001 if profile == COMPACT else None,
        amps_step=0.001 if profile == COMPACT else None,
        watts_step=0.001 if profile == COMPACT else None,
        ohms_step=0.01 if profile == COMPACT else None,
        ohms_range=(0.05, 7500) if profile == COMPACT else None,
    )


# Ratings: U p. 3, and H pp. 3 and 47-54.
_MODELS: Final = (
    _row("OEL1515", 150, 15, 150),
    _row("OEL1520", 150, 20, 300, checked="V1.5.0"),
    _row("OEL1530", 150, 30, 300),
    _row("OEL3015", 300, 15, 150),
    _row("OEL3020", 300, 20, 300),
    _row("OEL3030", 300, 30, 300),
    _row("OEL6015", 600, 15, 150),
    _row("OEL6020", 600, 20, 300),
    _row("OEL6030", 600, 30, 300),
    _row("OEL8511", 150, 20, 200, OEL85),
    _row("OEL8511B", 300, 20, 200, OEL85),
    _row("OEL8511C", 600, 20, 200, OEL85),
    _row("OEL8512", 150, 40, 400, OEL85),
    _row("OEL8512B", 300, 40, 400, OEL85),
    _row("OEL8512C", 600, 40, 400, OEL85),
    _row("OEL8513", 150, 40, 500, OEL85),
    _row("OEL8513B", 300, 40, 500, OEL85),
    _row("OEL8513C", 600, 40, 500, OEL85),
    _row("OEL8514", 150, 80, 1000, OEL85),
    _row("OEL8514B", 300, 80, 1000, OEL85),
    _row("OEL8514C", 600, 80, 1000, OEL85),
)


class OwonOELFamily(LoadDriver):
    """The OEL loads. No query but ``*IDN?`` is verified on an OEL85, so its input
    always reads unknown, and a stop still sends the turn-off."""

    model = "owon_oel"
    models = _MODELS
    vid = None
    catalog_file = "owon_oel.json"
    family_label = "OWON OEL"
    bench_sheet = "load"
    checked_text = "an OEL1520 on firmware V1.5.0"
    # On the bench (2026-12-21, an OEL1520 on V1.5.0, one try each), current and
    # voltage tripped at their level, in up to half a second. Power held at its level
    # for 5 s in constant current, and in constant power the next day, so a constant
    # power setpoint may sit at its cap.
    trip_time = "about half a second"
    trips_at_level = frozenset({"volts", "amps"})
    # On the bench (2026-12-22, an OEL1520 on V1.5.0) the current was 0 and the flag
    # set within 0.3 s of a trip, but INP? went on answering ON for 0.5 to 1.2 s.
    off_lag_s = 1.5
    # A turn-on this close can trip: with 0.100 A set, a level of 0.101 A did as the
    # current rose, and 0.110 A didn't in six tries (OEL1520, V1.5.0, 2026-12-22). The
    # preview warns under a tenth, and refuses only under this.
    cc_margin_steps = 1
    untested_sentence = (
        "Know how to stop the load at its panel, and watch it the first time its input"
        " turns on."
    )
    instructions_paragraph = (
        "The load can keep drawing past its timer if Beamfind or the link stops. Stop it"
        " with input_off, bench_safe or the panel. If it shut itself off, the user"
        " switches it off and on at its power switch before input_on. Taking control"
        " returns the panel to its home screen and cancels an edit."
    )
    # The panel's own lock (SHIFT, then On/Off) is the same state as remote.
    local_key = "Lock"
    transport_kind = "serial"
    allow_usb_port = True  # the load's USB port reports no serial number
    line_framing = LINE_FRAMING
    identity_sequence = IdentitySequence(again_after=(SpoiledReply,))
    sim_transport = OwonOELTransport
    serial_preview_settings = _PORT | _LINE

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimOwonOEL:
        return SimOwonOEL(serial=unit.instrument_serial, clock=clock)

    @classmethod
    def open_transport(cls, unit: UnitConfig) -> Transport:
        """The load's port, looked up on every open: a load plugged in again gets a
        new node. Opening it sends nothing."""
        assert unit.usb_vid is not None and unit.usb_pid is not None
        node = discovery.find_serial(
            unit.usb_vid, unit.usb_pid, unit.usb_serial, usb_port=unit.usb_port
        )
        if node is None:
            raise TransportError(
                f"no USB serial port {unit.usb_vid}:{unit.usb_pid} with serial"
                f" {unit.usb_serial!r} is plugged in"
            )
        return OwonOELTransport.for_node(node, cls.line_settings_for(unit))

    @classmethod
    def transport_to(
        cls,
        node: discovery.DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> Transport:
        assert settings is not None
        return OwonOELTransport.for_node(node, settings, check)

    def unit_problem(self, unit: UnitConfig) -> str | None:
        return self.line_problem({name: getattr(unit, name) for name in _PORT | _LINE})

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        """None for the front port with the verified line settings."""
        ids = {name: str(fields[name]).lower() for name in _PORT}
        if ids != _PORT:
            return (
                "the rear port isn't supported yet. Use the load's own USB port,"
                f" {_PORT['usb_vid']}:{_PORT['usb_pid']}"
            )
        wrong = [name for name, value in _LINE.items() if fields[name] != value]
        if wrong:
            return (
                f"the load's USB port needs {_LINE['baud']} baud, 8 data bits, no"
                f" parity, 1 stop bit and no flow control. Correct {', '.join(wrong)}"
            )
        return None

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        """None means the field lacks a version immediately after FV:."""
        version = field.removeprefix("FV:")
        return (
            version
            if version and version != field and version.strip() == version
            else None
        )

    @classmethod
    def untested(cls, identity: Identity) -> str | None:
        """None only for checked firmware. An OEL85 can't be tried yet."""
        if identity.row.profile == OEL85:
            return untested_notice(
                family=cls.family_label,
                checked=cls.checked_text,
                identity=identity,
                sentence=_UNSUPPORTED,
                instrument=cls.instrument_label,
            )
        return super().untested(identity)

    def read_problem(self) -> str | None:
        """None for compact loads. No OEL85 setting or reading is verified."""
        return (
            _UNSUPPORTED if self.row is not None and self.row.profile == OEL85 else None
        )

    def _query(self, ctx: SequenceContext, entry: str) -> str:
        """The reply, asked for again once if a fault message ran into it."""
        try:
            return ctx.query(entry)
        except SpoiledReply:
            return ctx.query(entry)

    def _ask_for(self, ctx: SequenceContext, entry: str) -> str | None:
        """``_query``, or None if no reply that counts came. Only a link that failed
        raises."""
        try:
            return self._query(ctx, entry)
        except InstrumentRefused as error:
            ctx.note(str(error))
            return None
        except ContractViolation, DeadlineExceeded, Refused:
            return None

    def read_identity(self, ctx: SequenceContext) -> str:
        return ask_identity(self.identity_sequence, partial(ctx.query, IDN_ENTRY))

    def read_input(self, ctx: SequenceContext) -> str | None:
        """None when the query failed. Keep a local reply for the takeover check."""
        return self._ask_for(ctx, "input")

    def reads_input(self, entry_id: str) -> bool:
        return entry_id == "input"

    def input_state(self, reply: str) -> OutputState:
        """Anything but the two observed words is unknown, including a local reply."""
        return {"ON": "on", "OFF": "off"}.get(reply, "unknown")

    def found_local(self, reply: str) -> bool:
        """Remote and the panel's own lock are one state, so a panel that was
        unlocked, used and locked again between two reads goes unseen."""
        return reply == ""

    def _check_value(self, form: Form, args: Mapping[str, Any]) -> None:
        """Refuse unsupported programs and a level the renderer would send as zero."""
        if form.wire == "MODE":
            raise ToolError("Selecting a test program is not supported yet.")
        if form.wire == "FUNC" and str(args.get("mode")).upper() not in {
            word for word, _ in _SETTERS.values()
        }:
            raise ToolError("Changing to dynamic mode is not supported yet.")
        if form.wire in _LEVEL_SETS:
            value = args.get(form.args[0].name)
            if isinstance(value, int | float) and quantize(value) == 0:
                raise ToolError(
                    f"{form.wire} wasn't sent. A shutoff setting of 0 may mean no protection."
                )

    def check_parsed(self, parsed: ParsedCommand) -> None:
        """Explain forbidden values before a direct command can be queued."""
        self._check_value(parsed.form, parsed.args)

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """Check every sender. Off is always let through. On and the trip levels go
        out only from an approved, committed turn-on."""
        self._check_value(form, args)
        if form.wire == "INP" and args.get("state") != 0 and self.energizing != "input":
            raise ToolError(f"Only {self.unit.name}_input_on turns the input on.")
        if form.wire in _LEVEL_SETS and self.energizing != "levels":
            raise ToolError(
                f"Only {self.unit.name}_input_on sets the shutoff settings."
            )
        if form.wire in ("FUNC", "VOLT", "CURR", "RES", "POW") and (
            why := self.read_problem()
        ):
            raise ToolError(why)

    def check_query_reply(
        self, entry_id: str, reply: str, checked: OutputState | None
    ) -> None:
        """An empty reply can be genuine in remote. None or unknown from the
        takeover check gives no such assurance. Only INP? can show a takeover."""
        if reply == "" and (self.reads_input(entry_id) or checked not in ("on", "off")):
            raise ToolError(
                "The load answered as it does in local. A direct query doesn't take control.",
                next_step=f"use {self.unit.name}_status to read the load",
            )

    def enter_remote(self, ctx: SequenceContext) -> None:
        ctx.send("system.remote")

    def leave_remote(self, ctx: SequenceContext) -> None:
        """This also takes off a lock that was set at the panel, which can't be told
        apart from Beamfind's."""
        ctx.send("system.local")

    def send_off(self, ctx: SequenceContext) -> None:
        ctx.send("input", {"state": 0})

    def send_on(self, ctx: SequenceContext) -> None:
        """A load that shut itself off seldom takes this (the bench), so the class
        refuses to send it then."""
        if ctx.op_id is None:
            raise Refused("The input is turned on only after the call's commit.")
        ctx.send("input", {"state": 1})

    def set_level(self, ctx: SequenceContext, quantity: str, value: float) -> None:
        ctx.send(_PROTECTION[quantity], {quantity: value})

    def read_mode(self, ctx: SequenceContext) -> Mode | None:
        """None for a missing reply or anything but a constant mode (P p. 15).
        FUNC? never answers empty in remote. Only INP? decides a takeover."""
        reply = self._ask_for(ctx, "function")
        if reply == "":
            self._record(
                ctx,
                "unknown",
                reason="The mode reply was empty. The panel has control, so the input is unknown.",
            )
        return next((mode for mode, word in _FUNCTIONS.items() if word == reply), None)

    def read_setpoint(self, ctx: SequenceContext, mode: Mode) -> float | None:
        """None for a missing or malformed setting. Only resistance has two places."""
        return _number(self._ask_for(ctx, _FUNCTIONS[mode]), 2 if mode == "cr" else 3)

    def set_mode(self, ctx: SequenceContext, mode: Mode) -> None:
        """Send a constant mode (P p. 15). A silent load may have ignored it."""
        ctx.send("function", {"mode": _SETTERS[mode][0]})

    def set_setpoint(self, ctx: SequenceContext, mode: Mode, value: float) -> None:
        """Send one setting. The bench showed only the active mode accepts it."""
        ctx.send(_FUNCTIONS[mode], {_SETTERS[mode][1]: value})

    def read_levels(self, ctx: SequenceContext) -> dict[str, float | None]:
        """None per unreadable level. Keep zero and readings above the rating."""
        return {
            q: _number(self._ask_for(ctx, entry)) for q, entry in _PROTECTION.items()
        }

    def read_short(self, ctx: SequenceContext) -> OutputState:
        """Unknown unless the load answers ON or OFF (bench, unlike P pp. 17–18)."""
        return self.input_state(self._ask_for(ctx, "input.short") or "")

    def read_remote_sense(self, ctx: SequenceContext) -> OutputState:
        """Unknown unless the load answers ON or OFF (bench, unlike P pp. 10–11)."""
        return self.input_state(self._ask_for(ctx, "system.sense") or "")

    def read_test_program(self, ctx: SequenceContext) -> str | None:
        """None unless the reply identifies normal operation or a known test."""
        return _PROGRAMS.get(self._ask_for(ctx, "mode") or "")

    def read_measurements(self, ctx: SequenceContext) -> Measurements | None:
        """None for an unreadable record or field, including a malformed flag."""
        return _measurements(self._ask_for(ctx, "measure.all"))

    def observe_protection(
        self, ctx: SequenceContext, entry_id: str, reply: str
    ) -> None:
        """Keep notices current on stops and direct queries. Ignore unreadable fields."""
        if entry_id == "measure.all" and (sample := _measurements(reply)):
            self._record_trips(ctx, sample.trip_flags)
        for quantity, entry in _PROTECTION.items():
            if entry_id == entry:
                self._record_level(ctx, quantity, _number(reply))

    def check_set(self, ctx: SequenceContext, setting: str) -> None:
        """A drained ERR refuses the setting even if its old value matched."""
        messages, extra, refused = self._messages(ctx, checking_set=True)
        for message in messages:
            ctx.note(message)
        if extra:
            self._record(ctx, "unknown")
        if refused or extra:
            raise ToolError(
                f"The load returned ERR after the {setting} change."
                if refused
                else "An unexpected reply made the setting uncertain.",
                next_step=f"check what the load holds with {self.unit.name}_status",
            )

    def read_messages(self, ctx: SequenceContext) -> tuple[list[str], bool]:
        """Report unasked messages and whether any could be a late reply."""
        messages, extra, _ = self._messages(ctx)
        return messages, extra

    def _messages(
        self, ctx: SequenceContext, *, checking_set: bool = False
    ) -> tuple[list[str], bool, bool]:
        """The lines the transport set aside. A code is trusted only in a message
        that came on its own: one that ran into a reply can't be told from the
        reply's own digits. A whole line could be a reply, unless it is a refusal or
        only a fault message, or came before the identity on this connection."""
        take = getattr(ctx.transport, "take_unsolicited", None)
        messages = []
        restarted = could_be_reply = refused = False
        for kind, text in take() if take is not None else ():
            fault = _FAULT.fullmatch(text)
            if kind == "startup":
                restarted = True
            elif kind == "refusal":
                refused = True
                if not checking_set:
                    messages.append("The load refused a setting (ERR).")
            elif kind == "tail" and fault is not None and fault[1] not in _TRIPS:
                messages.append(f"The load reported fault code {fault[1]}.")
            elif kind == "tail" and fault is not None:
                messages.append(
                    f"The load reported {high([_TRIPS[fault[1]]])} (code {fault[1]})."
                )
            elif kind == "spoiled":
                messages.append(
                    "The load sent a fault message in the middle of a reply."
                )
            else:
                messages.append(f"The load sent {text!r} unasked.")
                could_be_reply |= kind == "line" and fault is None
        if restarted:
            messages.append("The load restarted: it sent its startup lines.")
        return messages, could_be_reply, refused

    def restarted(self, transport: Transport) -> bool:
        """The load powers up in local. Each restart counts once: one already dealt with
        must not explain a load found in local later."""
        restarted = getattr(transport, "restarted", False)
        if restarted:
            transport.restarted = False
        return restarted

    def panel_stop(self) -> str:
        if self.row is None:
            return (
                f"On an OEL15, OEL30 or OEL60: {_COMPACT_STOP} On an OEL85:"
                f" {_OEL85_STOP}"
            )
        return _OEL85_STOP if self.row.profile == OEL85 else _COMPACT_STOP
