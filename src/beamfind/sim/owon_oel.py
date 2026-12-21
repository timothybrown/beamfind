"""Compact OWON OEL loads on the front USB serial link.

The bench showed these behaviours on an OEL1520 at V1.5.0 on 2026-12-21.
The simulator starts with the load already running, local and disconnected
from a source. Give the port and the load the same monotonic clock.
"""

import math
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from beamfind.transports.serial import LineSettings

SIM_ASSUMPTIONS: list[str] = [
    "Settled on the OEL1520 (V1.5.0, 2026-12-21) unless marked otherwise.",
    (
        "115200 8N1 without flow control. LF, CR LF and CR end commands. Lower case"
        " works. Replies end in LF, with no echo. Even a read two seconds late got"
        " the whole reply. Queries worked at 20 ms gaps."
    ),
    (
        "In local only *IDN? gives data (OWON,model,serial,FV:firmware). Other"
        " queries give an empty line and settings are silently ignored."
    ),
    (
        "SYST:REM and SYST:LOC are silent. Remote and the input survive a port"
        " close or USB unplug. Neither changing control nor a locked panel stops"
        " the load."
    ),
    (
        "FUNC? gives lower-case words. MODE? gives 0, switches give ON or OFF,"
        " settings and readings have three decimals except ohms with two."
    ),
    (
        "Valid sets are silent. Unknown commands, negative settings and values out"
        " of range give ERR without changing the setting. Malformed setpoints read"
        " as zero, so RES abc gets ERR."
    ),
    (
        "Each mode keeps its setpoint. An inactive mode silently drops a setpoint."
        " Switching modes while on puts the stored setpoint into use live."
    ),
    (
        "Setpoints round to 1 mA, 1 mV, 1 mW or 10 milliohms. Protection levels"
        " take the same steps. CURR:PROT accepts zero."
    ),
    (
        "CURR:LIM stores a value without limiting the draw in CR or CV. Range"
        " writes do nothing. VOLT:ON? gives an empty line, SYST:ERR? always gives"
        " 0x0000 and *OPC? gives V2.12.2B.1C.D."
    ),
    (
        "In remote CC with input off, CURR followed by CURR or CURR:PROT works"
        " from 20 ms. From local, INP? works 20 ms after SYST:REM and CURR at 250 ms."
    ),
    (
        "After 100 ms idle a partial line is lost. The rest through LF gets silence,"
        " then the next *IDN? works."
    ),
    (
        "Guess: other compact models share the protocol. Use rated setpoint bounds"
        " and the observed initial levels and CURR:LIM as ceilings on the OEL1520."
        " Elsewhere use ratings for those initial values and ceilings too."
    ),
    (
        "Guess: the observed rounding ties suggest rounding a binary32 value to"
        " nearest. Apply that and malformed numbers as zero to CURR:LIM and levels"
        " too. CURR:LIM does not constrain CC settings."
    ),
    "Guess: VOLT:PROT and POW:PROT accept zero too.",
    (
        "Guess: drop every other second write below 250 ms, even INP 0 after"
        " SYST:REM. Drop both tested pairs below 20 ms."
    ),
    (
        "Guess: join fragments below 100 ms. Ignore blank lines, reject unsupported"
        " forms in remote with ERR and take complete queries even at shorter gaps."
        " Use 10 ms for the observed 4 to 19 ms reply time."
    ),
    (
        "Guess: losing a reply does not wedge the load. This establishes no safe"
        " recovery procedure."
    ),
    (
        "Unmodelled: dynamic mode, test programs, remote sense on, reverse voltage,"
        " over-temperature and anything beyond identity on OEL85 or unknown models."
    ),
]

_MODES = {"CURR": "current", "VOLT": "voltage", "RES": "resistance", "POW": "power"}
_FIXED = {
    "MODE?": "0",
    "SYST:SENS?": "OFF",
    "CURR:RANG?": "1",
    "VOLT:RANG?": "1",
    "VOLT:ON?": "",
    "SYST:ERR?": "0x0000",
    "*OPC?": "V2.12.2B.1C.D",
}
# Compact ratings and resistance bounds, OWON OEL15/30/60 Series User
# Manual V1.0.5, pp. 3, 37–38. The bench showed finer power steps.
_RATINGS = {
    f"OEL{volts // 10}{amps}": (volts, amps, watts)
    for volts in (150, 300, 600)
    for amps, watts in ((15, 150), (20, 300), (30, 300))
}


@dataclass(frozen=True)
class SimEvent:
    """A timed server command, panel action or change at the load.

    Server writes keep their wire text. Only 'write' acted. 'dropped' and
    'refused' distinguish silence from ERR. 'partial' records a lost fragment.
    """

    t: float
    origin: str
    kind: str
    detail: str


def _switch(on: bool) -> str:
    return "ON" if on else "OFF"


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return 0.0


def _rounded(header: str, value: float) -> float:
    (single,) = struct.unpack("f", struct.pack("f", value))
    return round(single, 2 if header == "RES" else 3)


class SimOwonOEL:
    """A SimLineDevice. The port supplies the arrival time of each command."""

    def __init__(
        self,
        model: str = "OEL1520",
        *,
        serial: str = "1234567",
        firmware: str = "V1.5.0",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.clock = clock
        self.model = model
        self.serial = serial
        self.firmware = firmware
        self.gone = False
        self.log: list[SimEvent] = []
        self.remote = self.input_on = self.short = False
        self.mode = "CURR"
        volts, amps, watts = _RATINGS.get(model, _RATINGS["OEL1520"])
        levels = {
            "VOLT:PROT": 155 if model == "OEL1520" else volts,
            "CURR:PROT": 22 if model == "OEL1520" else amps,
            "POW:PROT": 320 if model == "OEL1520" else watts,
            "CURR:LIM": 21 if model == "OEL1520" else amps,
        }
        self._maximum = dict(VOLT=volts, CURR=amps, POW=watts, RES=7500, **levels)
        self.settings = dict(CURR=0.0, VOLT=0.0, POW=0.0, RES=1000.0, **levels)
        self._last_write = -math.inf
        self._fast_pair = False
        self._partial = bytearray()
        self._expires = math.inf
        self._discard = False
        self._lose_reply = False
        self._sent: deque[tuple[float, bytes]] = deque()

    def line_settings_match(self, settings: LineSettings) -> bool:
        return (
            settings.baud == 115200
            and settings.data_bits == 8
            and settings.parity == settings.flow_control == "none"
            and settings.stop_bits == 1
        )

    def lose_next_reply(self) -> None:
        """Lose one reply on the way back, leaving the command in effect."""
        self._lose_reply = True

    def _advance(self, now: float) -> None:
        if self._expires <= now:
            self.log.append(
                SimEvent(
                    self._expires,
                    "server",
                    "partial",
                    self._partial.decode("ascii", "replace"),
                )
            )
            self._partial.clear()
            self._expires = math.inf
            self._discard = True

    def output(self, now: float, settings: LineSettings) -> bytes:
        self._advance(now)
        data = bytearray()
        while self._sent and self._sent[0][0] <= now:
            data.extend(self._sent.popleft()[1])
        return bytes(data) if self.line_settings_match(settings) else b""

    def receive_bytes(self, data: bytes, now: float) -> None:
        self._advance(now)
        for byte in data:
            if byte in (10, 13):
                self._discard = False
                self._expires = math.inf
                if self._partial:
                    self._line(self._partial.decode("ascii", "replace"), now)
                    self._partial.clear()
            elif not self._discard:
                self._partial.append(byte)
                self._expires = now + 0.100

    def _line(self, text: str, now: float) -> None:
        command = text.upper()
        reply = None
        if command.endswith("?"):
            kind = "query"
            if command == "*IDN?":
                reply = f"OWON,{self.model},{self.serial},FV:{self.firmware}"
            elif self.model in _RATINGS:
                reply = self._query(command) if self.remote else ""
        elif self.model not in _RATINGS:
            kind = "dropped"
        else:
            kind = self._write(command, now)
            if kind == "refused":
                reply = "ERR"
        self.log.append(SimEvent(now, "server", kind, text))
        if reply is not None:
            if self._lose_reply:
                self._lose_reply = False
                self.log.append(SimEvent(now, "server", "lost", text))
            else:
                self._sent.append((now + 0.010, (reply + "\n").encode("ascii")))

    def _query(self, command: str) -> str:
        if command in _FIXED:
            return _FIXED[command]
        if command == "FUNC?":
            return _MODES[self.mode]
        if command == "INP?":
            return _switch(self.input_on)
        if command == "INP:SHOR?":
            return _switch(self.short)
        if command == "MEAS:ALL:INFO?":
            return "0.000,0.000,0.000,OFF,OFF,OFF"
        header = command[:-1]
        if header in self.settings:
            return format(self.settings[header], ".2f" if header == "RES" else ".3f")
        return "ERR"

    def _write(self, command: str, now: float) -> str:
        header, _, value = command.partition(" ")
        fast = self._fast_pair and header in ("CURR", "CURR:PROT")
        too_soon = now < self._last_write + (0.020 if fast else 0.250)
        self._last_write = now
        self._fast_pair = False
        if too_soon:
            return "dropped"
        if command in ("SYST:REM", "SYSTEM:REMOTE"):
            self.remote = True
        elif not self.remote:
            return "dropped"
        elif command == "SYST:LOC":
            self.remote = False
        elif command in ("INP 0", "INP 1"):
            self.input_on = value == "1"
        elif header == "FUNC" and value in _MODES:
            self.mode = value
        elif header in ("CURR:RANG", "VOLT:RANG") and value:
            return "dropped"
        elif header in self.settings and value:
            if header in _MODES and header != self.mode:
                return "dropped"
            number = _number(value)
            low = 0.05 if header == "RES" else 0
            if not low <= number <= self._maximum[header]:
                return "refused"
            self.settings[header] = _rounded(header, number)
            self._fast_pair = header == "CURR" and not self.input_on
        else:
            return "refused"
        return "write"
