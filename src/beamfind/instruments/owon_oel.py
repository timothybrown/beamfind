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
from collections.abc import Callable
from typing import Final

from beamfind.config import UnitConfig
from beamfind.instruments.base import OutputState
from beamfind.load.driver import LoadDriver
from beamfind.load.limits import LoadModelRow
from beamfind.load.types import Measurements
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
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
# The trip codes of the load's fault message (U p. 22 and the bench).
_TRIPS = {"2": "overvoltage", "8": "overcurrent", "16": "overpower"}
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


def _row(
    model: str,
    volts: float,
    amps: float,
    watts: float,
    profile: str = COMPACT,
    checked: str | None = None,
) -> LoadModelRow:
    """One model. Only a model that was on the bench has had its name seen."""
    firmware = frozenset() if checked is None else frozenset({checked})
    return LoadModelRow(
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
    checked_text = "an OEL1520 on firmware V1.5.0"
    untested_sentence = (
        "Know how to stop the load at its panel, and watch it the first time its input"
        " turns on."
    )
    instructions_paragraph = (
        "The load's input keeps drawing if Beamfind or the link stops. Only its"
        " input_off tool, bench_safe or the panel stops it. Beamfind clears a latched"
        " trip only through the input_on prompt. Taking control returns the panel to"
        " its home screen and cancels an edit."
    )
    # The panel's own lock (SHIFT, then On/Off) is the same state as remote.
    local_key = "Lock"
    transport_kind = "serial"
    allow_usb_port = True  # the load's USB port reports no serial number
    line_framing = LINE_FRAMING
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

    def unit_problem(self, unit: UnitConfig) -> str | None:
        ids = {name: str(getattr(unit, name)).lower() for name in _PORT}
        if ids != _PORT:
            return (
                "the rear port isn't supported yet. Use the load's own USB port,"
                f" {_PORT['usb_vid']}:{_PORT['usb_pid']}"
            )
        wrong = [name for name, value in _LINE.items() if getattr(unit, name) != value]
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
        except ContractViolation, InstrumentRefused, DeadlineExceeded, Refused:
            return None

    def read_identity(self, ctx: SequenceContext) -> str:
        return self._query(ctx, IDN_ENTRY)

    def read_input(self, ctx: SequenceContext) -> str | None:
        return self._ask_for(ctx, "input")

    def reads_input(self, entry_id: str) -> bool:
        return entry_id == "input"

    def input_state(self, reply: str) -> OutputState:
        return {"ON": "on", "OFF": "off"}.get(reply, "unknown")

    def found_local(self, reply: str) -> bool:
        """Remote and the panel's own lock are one state, so a panel that was
        unlocked, used and locked again between two reads goes unseen."""
        return reply == ""

    def enter_remote(self, ctx: SequenceContext) -> None:
        ctx.send("system.remote")

    def leave_remote(self, ctx: SequenceContext) -> None:
        """This also takes off a lock that was set at the panel, which can't be told
        apart from Beamfind's."""
        ctx.send("system.local")

    def send_off(self, ctx: SequenceContext) -> None:
        ctx.send("input", {"state": 0})

    def read_measurements(self, ctx: SequenceContext) -> Measurements | None:
        reply = self._ask_for(ctx, "measure.all")
        numbers = (reply or "").split(",")[:3]
        if len(numbers) < 3 or not all(map(_NUMBER.fullmatch, numbers)):
            return None
        return Measurements(*map(float, numbers))

    def read_messages(self, ctx: SequenceContext) -> tuple[list[str], bool]:
        """The lines the transport set aside. A code is trusted only in a message
        that came on its own: one that ran into a reply can't be told from the
        reply's own digits. A whole line could be a reply, unless it is a refusal or
        only a fault message."""
        take = getattr(ctx.transport, "take_unsolicited", None)
        messages = []
        restarted = could_be_reply = False
        for kind, text in take() if take is not None else ():
            fault = _FAULT.fullmatch(text)
            if kind == "startup":
                restarted = True
            elif kind == "refusal":
                messages.append("The load refused a setting (ERR).")
            elif kind == "tail" and fault is not None and fault[1] in _TRIPS:
                messages.append(
                    f"The load reported an {_TRIPS[fault[1]]} trip (code {fault[1]})."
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
        return messages, could_be_reply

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
