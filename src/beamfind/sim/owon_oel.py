"""Compact OWON OEL loads on the front USB serial link.

The bench showed these behaviours on an OEL1520 at V1.5.0 on 2026-12-21 and 22.
The simulator starts with the load already running, local and disconnected
from a source. Give the port and the load the same monotonic clock.
"""

import math
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from beamfind.transports.serial import LineSettings

_SETTLED = " Settled on the bench (OEL1520, V1.5.0, 2026-12-21)."
_OPEN = " Not yet settled on the bench (OEL1520, V1.5.0, 2026-12-21)."
# What a second day at the bench showed, and what it left open.
_SETTLED_LATER = " Settled on the bench (OEL1520, V1.5.0, 2026-12-22)."
_OPEN_LATER = " Not yet settled on the bench (OEL1520, V1.5.0, 2026-12-22)."

SIM_ASSUMPTIONS: list[str] = [
    (
        "115200 8N1 without flow control. LF, CR LF and CR end commands. Lower case"
        " works. Replies end in LF, with no echo. Even a read two seconds late got"
        " the whole reply. Queries worked at 20 ms gaps." + _SETTLED
    ),
    (
        "In local only *IDN? gives data (OWON,model,serial,FV:firmware). Other"
        " queries give an empty line and settings are silently ignored." + _SETTLED
    ),
    (
        "SYST:REM and SYST:LOC are silent. Remote and the input survive a port"
        " close or USB unplug. Neither changing control nor a locked panel stops the"
        " load." + _SETTLED
    ),
    (
        "Unplugging cuts power to the USB serial chip. Drop pending replies and"
        " anything sent while unplugged. Assume a closed port loses output too,"
        " even with USB power." + _OPEN
    ),
    (
        "FUNC? gives lower-case words. MODE? gives 0, switches give ON or OFF,"
        " settings and readings have three decimals except ohms with two." + _SETTLED
    ),
    (
        "Valid sets are silent. Unknown commands, negative settings and values out"
        " of range give ERR without changing the setting. Malformed setpoints read"
        " as zero, so RES abc gets ERR." + _SETTLED
    ),
    (
        "Each mode keeps its setpoint. An inactive mode silently drops a setpoint."
        " Switching modes while on puts the stored setpoint into use live." + _SETTLED
    ),
    (
        "Setpoints round to 1 mA, 1 mV, 1 mW or 10 milliohms. Protection levels"
        " take the same steps. CURR:PROT accepts zero. The bench showed finer power"
        " steps than the compact user manual (V1.0.5, pp. 37–38)." + _SETTLED
    ),
    (
        "CURR:LIM stores a value without limiting the draw in CR or CV. Range"
        " writes do nothing. VOLT:ON? gives an empty line, SYST:ERR? always gives"
        " 0x0000 and *OPC? gives V2.12.2B.1C.D." + _SETTLED
    ),
    (
        "In remote CC with input off, CURR followed by CURR or CURR:PROT works from"
        " 20 ms. From local, INP? works 20 ms after SYST:REM and CURR at 250 ms."
        + _SETTLED
    ),
    (
        "After 100 ms idle a partial line is lost. The rest through LF gets"
        " silence, then the next *IDN? works." + _SETTLED
    ),
    (
        "The input stays on when the source goes away and draws again when it"
        " returns. Over the link only INP 0 or a trip turns it off." + _SETTLED
    ),
    (
        "Readings update about every 100 ms. A CC step settled within about 250 ms,"
        " turn-on in 320 to 450 ms and turn-off in about 220 ms." + _SETTLED
    ),
    (
        "Lowering a level below the reading trips the input off and latches the"
        " flag. Restoring the level leaves the flag set, as does INP 0."
        " MEAS:ALL:INFO? gives V, I, P, OVP, OCP, OPP." + _SETTLED
    ),
    (
        "In nine of ten tries INP 1 didn't clear a trip. The load came back tripped:"
        " 0 A, the flag set, the fault message sent again and INP? ON for 0.5 to"
        " 0.8 s, then OFF. That held at levels from 0.101 to 5 A, and after a mode"
        " change, INP 0, SYST:LOC or ENTER at the panel." + _SETTLED_LATER
    ),
    (
        "One INP 1 did clear a trip, as some did on 2026-12-21 and a press of the"
        " panel's On/Off that day. Why is unknown. Assume that only a power cycle ever"
        " does, for all three trips." + _OPEN_LATER
    ),
    (
        "After a trip the current is 0 and the flag set within 0.3 s, but INP? goes"
        " on answering ON for 0.5 to 1.2 s." + _SETTLED_LATER
    ),
    (
        "Use the longest time that INP? went on answering ON after a trip, and after"
        " an INP 1 that came back tripped. Assume that INP 0 doesn't cut it short."
        + _OPEN_LATER
    ),
    (
        "Setting up another trip while still tripped crashed the firmware once, and"
        " it restarted with the flag set. The simulator leaves that out." + _OPEN_LATER
    ),
    (
        "CH1 Output_Fault_Code followed by a space and 2 (OVP), 8 (OCP) or 16 (OPP)"
        " has no terminator. It arrived 600 to 850 ms after the flag, sometimes"
        " right after a reply's LF. Two reads ended with LF and CH1, with the"
        " remaining text arriving separately." + _SETTLED
    ),
    (
        "In six OCP tries the fault message arrived 0.76 to 1.04 s after the"
        " write that caused the trip. Four came just after a reply's LF in the"
        " same read and two came alone between exchanges. With no line ending,"
        " the message runs into the front of the next reply." + _SETTLED
    ),
    (
        "In local, On/Off turns the input off. In remote it is locked. SHIFT then"
        " On/Off toggles remote without changing the input. SYST:LOC releases either"
        " lock. Even a brief SYST:REM leaves menus and cancels a setpoint edit."
        + _SETTLED
    ),
    ("In local, On/Off turns the input on." + _SETTLED),
    (
        "The Short key toggles short without turning the input on. INP:SHOR? reads"
        " ON or OFF. FUNC leaves short on and a mode change is silently ignored"
        " while short is on." + _SETTLED
    ),
    (
        "Mains off leaves the USB port up but silent. At power-up nine LF lines"
        " arrive unasked in three bursts about 180 and 850 ms apart." + _SETTLED
    ),
    (
        "A port that was closed over a power cycle and opened again gave a line of"
        " just z, then startup lines. Later replies were clean. The bench showed this"
        " once." + _SETTLED_LATER
    ),
    (
        "That z looks like the end of a startup line that the opening cut short."
        " Assume a port opened while the load starts always gets one." + _OPEN_LATER
    ),
    (
        "After a power cycle the load is local with the input off. It keeps the"
        " changed mode, all four setpoints (including inactive ones), protection"
        " levels and CURR:LIM." + _SETTLED
    ),
    ("A power cycle cleared a latched OCP trip every time." + _SETTLED_LATER),
    (
        "The power switch stops the draw. At 5 V, 0.0998 A fell to 0.0001 A."
        + _SETTLED_LATER
    ),
    ("Assume a power cycle also clears OVP and OPP." + _OPEN),
    (
        "Lose ordinary key presses during a remote grab. Locking by key preserves"
        " menus and edits. Panel levels work like serial levels." + _OPEN
    ),
    (
        "Panel mode changes and committed setpoints affect the draw just like"
        " serial writes. Short blocks both at the panel." + _OPEN
    ),
    (
        "The compact user manual (V1.0.5, p. 21) gives two ways to clear a trip, the"
        " power button and ENTER. ENTER didn't clear one." + _SETTLED_LATER
    ),
    (
        "Short also blocks setpoint writes, survives a power cycle and draws all"
        " available current with the input on. No protection acts during short." + _OPEN
    ),
    (
        "Ignore commands and keys until 250 ms past the last startup line."
        " Switching off discards partial commands and unsent bytes." + _OPEN
    ),
    (
        "Use an ideal source with current limiting and resistive leads. In CP take"
        " the stable high-voltage solution. Model CC and CP overload as zero"
        " terminal volts. Omit noise." + _OPEN
    ),
    (
        "Sample readings and check protection on a fixed 100 ms grid starting at"
        " power-up. Use elapsed time from each command. Hold falls until the"
        " recorded time and include rises due before the next sample. Scale the"
        " fastest observed CC, CR and CP rises to the target. Use CC timing for"
        " short, CC steps for other live changes outside CV and the stop curve"
        " for trips. Source changes show at the next tick." + _OPEN
    ),
    (
        "At 4 V in CV from 5 V limited to 0.2 A, two starts showed 0.046 A at"
        " 166 ms and 0.025 A at 204 ms. The second read 0.129 A at 496 ms,"
        " then 0.203 A at 788 ms and 0.200 A at 898 ms." + _SETTLED
    ),
    (
        "The cause of the CV ramp is unknown. Choose between the two observed"
        " rises by sample phase. Use the earlier trace if the second sample"
        " falls within 166 ms. Reproduce the overshoot only for the observed"
        " 5 V to 4 V case at 0.2 A. Continue longer rises and live increases"
        " at about 0.5 A/s. Use CC timing for decreases." + _OPEN
    ),
    (
        "Current and voltage trip at the displayed level. The bench showed this"
        " once each at 0.099 A and 4.992 V." + _SETTLED
    ),
    (
        "In CC, power at its displayed level of 0.496 W did not trip in 5 s."
        " Three of 19 readings reached 0.497 W." + _SETTLED
    ),
    (
        "In CP at 0.50 W, power at its level did not trip in 5 s, at 0.500 to"
        " 0.501 W." + _SETTLED_LATER
    ),
    (
        "A current level below the draw at turn-on trips the input off. With"
        " CC at 0.100 A and CURR:PROT at 0.050 A, OCP was clear about 147 ms"
        " after INP 1 and set at 183 ms, ahead of the displayed current." + _SETTLED
    ),
    (
        "During CC turn-on, count the target current towards OCP if it exceeds"
        " the level. At equality wait for the displayed current." + _OPEN
    ),
    (
        "In CC at 0.100 A a level of 0.101 A trips while the current rises. The load"
        " ran six times of six at 0.110 A and once at 0.150 A." + _SETTLED_LATER
    ),
    (
        "Assume that every turn-on but one in CV trips at a level under a tenth above"
        " its current, which is read to the milliamp. Count that from when current first"
        " shows until 0.5 s after the turn-on." + _OPEN_LATER
    ),
    (
        "Assume a zero level gives no protection. Outside short, check voltage"
        " first, then current and power. Require one qualifying voltage sample or"
        " two consecutive qualifying current or power samples." + _OPEN
    ),
    (
        "Check every level, voltage included, only while the input is on. For voltage"
        " this is a guess and not the stricter one, which is that a source above the"
        " level also trips the load with its input off." + _OPEN_LATER
    ),
    (
        "Send the fault with the first reply 600 to 850 ms after the trip or"
        " alone at 850 ms. After a reply, send the rest 20 ms after CH1." + _OPEN
    ),
    (
        "Keep fault_position='before' to allow a fault message between a query"
        " and its reply. The bench never showed this in six tries." + _OPEN
    ),
    (
        "Extend the OEL1520 protocol to other compact models and firmware. Use"
        " rated setpoint bounds and the observed initial levels and CURR:LIM as"
        " ceilings on the OEL1520. Elsewhere use ratings for those initial values"
        " and ceilings too." + _OPEN
    ),
    (
        "The observed rounding ties suggest rounding a binary32 value to nearest."
        " Use this for setpoints, levels and CURR:LIM. Require digits, optionally"
        " preceded by a sign and followed by a point and more digits. Other text"
        " becomes zero. CURR:LIM does not constrain CC settings." + _OPEN
    ),
    ("VOLT:PROT and POW:PROT accept zero too." + _OPEN),
    (
        "Drop the second write under 20 ms for the two tested pairs and under 250"
        " ms otherwise, even INP 0 after SYST:REM. Count dropped and refused writes"
        " for pacing, including a write discarded after a partial line. A panel"
        " action between writes ends the 20 ms exception." + _OPEN
    ),
    (
        "Join fragments below 100 ms. Discard through the next terminator on"
        " expiry, even for a complete write. Ignore blank lines, reject unsupported"
        " forms in remote with ERR. Use 10 ms for the observed 4 to 19 ms reply time."
        + _OPEN
    ),
    (
        "At 20 ms MEAS:CURR? worked after INP 0, INP 1, CURR and CURR:LIM."
        " MEAS:ALL:INFO? worked after INP 1, CURR:LIM and lowering a level"
        " below the live reading. INP? worked 50 ms after restoring the level"
        " that tripped the input and 250 ms after INP 0." + _SETTLED
    ),
    (
        "Lose and log queries before the observed first poll or 20 ms after"
        " a reply. Allow 250 ms for untested write and query pairs. A reply to"
        " an older command cannot shorten the gap. Reserve fast protection polls"
        " for lowering a nonzero level across the live reading and restoring that"
        " exact level after a trip. Allow one floating-point step at an absolute"
        " query deadline, capped at 1 ms." + _OPEN
    ),
    (
        "Losing a reply does not wedge the load. This establishes no safe recovery"
        " procedure." + _OPEN
    ),
    (
        "The simulator omits dynamic mode, test programs, remote sense on, setting"
        " short over serial, reverse voltage and over-temperature. OEL85 and unknown"
        " models answer only *IDN? and have no panel, source or trips." + _OPEN
    ),
]

# Earliest observed first poll after a silent write, in seconds.
_FIRST_POLL = {
    "SYST:REM": {"INP?": 0.020},
    "INP 0": {"MEAS:CURR?": 0.020},
    "INP 1": {"MEAS:CURR?": 0.020, "MEAS:ALL:INFO?": 0.020},
    "CURR": {"MEAS:CURR?": 0.020},
    "CURR:LIM": {"MEAS:CURR?": 0.020, "MEAS:ALL:INFO?": 0.020},
}

# The longest that INP? went on answering ON after a trip, and after an INP 1 that
# came back tripped, in seconds.
_ON_AFTER_TRIP_S = 1.2
_ON_AFTER_RETRY_S = 0.8
# How long after a turn-on its current, once there is any, counts as a tenth higher.
_SURGE_S = 0.5

_INPUT = {"INP 0": False, "INP 1": True}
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
    Each 'input' records the new switch state with the origin that changed it.
    """

    t: float
    origin: str
    kind: str
    detail: str


def _switch(on: bool) -> str:
    return "ON" if on else "OFF"


def _number(text: str) -> float:
    return float(text) if re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", text) else 0.0


def _rounded(header: str, value: float) -> float:
    (single,) = struct.unpack("f", struct.pack("f", value))
    return round(single, 2 if header == "RES" else 3)


_STARTUP = (
    (0.0, b"main.c(1016): CPU,CLK=240000000Hz\n"),
    (
        0.180,
        (
            b"main.c(1048): CPU,GET_CLK=240000000Hz\n"
            b"main.c(1049): Normal startup,Table=440,TXT=1024\n"
            b"main.c(1050): Date of build:(Jun  3 2026) Time: (20:31:34)\n"
            b"main.c(1051): LCD ID=0x4858552,MADCTL=0x0\n"
            b"main.c(1052): specialNum=0x55aa1357\n"
        ),
    ),
    (1.030, b"enter rtos \nTask_machine(29): 0\nOS_init_task(43): OS_init_task\n"),
)


# Elapsed milliseconds and fraction of the change completed. For several
# starts in one mode, keep the highest observed draw at each time.
_TURN_ON = {
    "CURR": ((166, 0.08), (240, 0.49), (275, 0.68), (348, 1.0)),
    "RES": ((153, 0.05), (185, 0.11), (251, 0.59), (283, 0.74), (350, 1.0)),
    "POW": ((120, 0.03), (219, 0.50), (317, 1.0)),
}
_TURN_OFF = ((120, 0.65), (218, 1.0))
_STEP_DOWN = ((153, 0.78), (251, 1.0))
_STEP_UP = ((118, 0.82), (217, 1.0))

# CV starts at 4 V from a 5 V source limited to 0.2 A. Values here are
# measured amps, including the brief excursion above the source limit.
_CV_EARLY = ((166, 0.046), (386, 0.095), (496, 0.145), (679, 0.194), (788, 0.200))
_CV_LATE = (
    (204, 0.025),
    (313, 0.080),
    (496, 0.129),
    (606, 0.179),
    (788, 0.203),
    (898, 0.200),
)


def _sampled(
    points: tuple[tuple[int, float], ...], ms: float, *, rising: bool
) -> float:
    """Hold decreases until observed. Include increases due before the next tick."""
    for offset, value in reversed(points):
        if (rising and offset < ms + 100) or (not rising and offset <= ms):
            return value
    return 0.0


_CODES = {"VOLT": 2, "CURR": 8, "POW": 16}


@dataclass(frozen=True)
class _Source:
    volts: float = 0
    current_limit: float = 0.2
    lead_ohms: float = 0.06

    def terminal(self, mode: str, setting: float) -> tuple[float, float]:
        """Return terminal volts and amps at equilibrium."""
        v, limit, r = self.volts, self.current_limit, self.lead_ohms
        if not v:
            return 0, 0
        if mode == "RES":
            amps = min(limit, v / (setting + r))
            return amps * setting, amps
        if mode == "VOLT":
            if setting >= v:
                return v, 0
            return setting, min(limit, (v - setting) / r) if r else limit
        amps = setting
        if mode == "POW":
            # Solve P = I (V - IR) on the branch nearest open circuit.
            discriminant = v * v - 4 * r * setting
            if discriminant < 0:
                return 0, min(limit, v / r)
            amps = 2 * setting / (v + math.sqrt(discriminant))
        if amps > limit or amps * r > v:
            return 0, min(limit, v / r) if r else limit
        return v - amps * r, amps


class SimOwonOEL:
    """A SimLineDevice. The port supplies the arrival time of each command.

    Set fault_position to "before" or "after" for a reply arriving 600 to
    850 ms after a trip. With "after", CH1 follows LF and the rest comes
    20 ms later. Outside that window the fault goes out on its own.
    Use lose_next_reply() for a lost line and gone for an unplug. A new port
    inherits the settings and lock but no old bytes.
    """

    def __init__(
        self,
        model: str = "OEL1520",
        *,
        serial: str = "1234567",
        firmware: str = "V1.5.0",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model = model
        self.serial = serial
        self.firmware = firmware
        self._gone = False
        self.powered = True
        self._ready_at = -math.inf
        self.menu_open = False
        self.editing: float | None = None
        self._log: list[SimEvent] = []
        self.remote = self._input_on = self.short = False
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
        self._first_poll: dict[str, float] | None = None
        self._reply_at = -math.inf
        self._partial = bytearray()
        self._expires = math.inf
        self._discard = False
        self._lose_reply = False
        self.source = _Source()
        self._trip: str | None = None
        self._restore: tuple[str, float] | None = None
        self._flags: set[str] = set()
        self._reads_on_until = -math.inf  # whatever the input is, after a trip
        self.fault_position: Literal["before", "after"] = "after"
        self._tail: tuple[float, bytes] | None = None
        self._faults: deque[tuple[float, str]] = deque()
        self._reading = self._target = (0.0, 0.0)
        self._over: str | None = None
        self._epoch = clock()
        self._changed_at = self._epoch
        self._initial = self._reading
        self._change = "source"
        self._cv_start = _CV_EARLY
        self._sample_at = math.inf
        self._pending: deque[tuple[float, bytes]] = deque()
        self._sent: deque[tuple[float, bytes]] = deque()

    def port_opened(self, now: float) -> None:
        """Discard output through the open time, including time spent closed. While
        the load starts, the end of a line cut short is left."""
        with self._lock:
            self._advance(now)
            while self._sent and self._sent[0][0] <= now:
                self._sent.popleft()
            if self.powered and now < self._ready_at and self._pending:
                self._sent.append((now, b"z\n"))

    @property
    def gone(self) -> bool:
        with self._lock:
            return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        with self._lock:
            now = self.clock()
            self._advance(now)
            self._gone = value
            if value:
                self._sent.clear()
                self._tail = None
                # During startup the queue holds future bursts from the load.
                if now >= self._ready_at:
                    self._pending.clear()

    @property
    def log(self) -> list[SimEvent]:
        """Include events due even if nobody has read from the port."""
        with self._lock:
            self._advance(self.clock())
            return self._log

    @property
    def input_on(self) -> bool:
        with self._lock:
            self._advance(self.clock())
            return self._input_on

    @property
    def trip(self) -> str | None:
        with self._lock:
            self._advance(self.clock())
            return self._trip

    def line_settings_match(self, settings: LineSettings) -> bool:
        with self._lock:
            return (
                settings.baud == 115200
                and settings.data_bits == 8
                and settings.parity == settings.flow_control == "none"
                and settings.stop_bits == 1
            )

    def lose_next_reply(self) -> None:
        """Lose one reply on the way back, leaving the command in effect."""
        with self._lock:
            self._lose_reply = True

    def switch_off(self) -> None:
        """Cut mains power. The USB serial chip stays powered."""
        with self._lock:
            if not self.powered:
                return
            now = self.clock()
            self._advance(now)
            self._log.append(SimEvent(now, "power", "off", ""))
            if self._input_on:
                self._log.append(SimEvent(now, "power", "input", "OFF"))
            self.powered = self._input_on = self.remote = self.menu_open = False
            self.editing = self._trip = self._over = None
            self._restore = None
            self._flags.clear()
            self._reads_on_until = -math.inf
            self._ready_at = self._sample_at = math.inf
            self._last_write = -math.inf
            self._fast_pair = False
            self._reply_at = -math.inf
            self._tail = None
            self._faults.clear()
            self._pending.clear()
            if self._partial:
                self._drop_partial(now)
            self._discard = False

    def switch_on(self) -> None:
        with self._lock:
            if self.powered:
                return
            now = self.clock()
            self._log.append(SimEvent(now, "power", "on", ""))
            self.powered = True
            self._ready_at = now + _STARTUP[-1][0] + 0.250
            self._reading = self._target = self.source.volts, 0.0
            self._epoch = now
            self._initial = self._reading
            self._changed_at = now
            self._change = "source"
            if self.model in _RATINGS:
                self._pending.extend((now + delay, data) for delay, data in _STARTUP)
                self._advance(now)

    def power_cycle(self) -> None:
        with self._lock:
            self.switch_off()
            self.switch_on()

    def _take_remote(self) -> None:
        self.remote = True
        self.menu_open = False
        self.editing = None

    def _key(self, key: str, detail: str = "") -> float | None:
        if self.model not in _RATINGS:
            return None
        now = self.clock()
        self._advance(now)
        if (
            now < self._ready_at
            or (self.remote and key != "shift_on_off")
            or (self.short and key in ("mode", "setpoint"))
        ):
            self._log.append(SimEvent(now, "panel", "ignored", key))
            return None
        # An intervening panel action can make the second write live.
        self._fast_pair = False
        self._log.append(SimEvent(now, "panel", key, detail))
        return now

    def panel_on_off(self) -> None:
        with self._lock:
            if (now := self._key("on_off")) is not None:
                self._input(not self._input_on, now, "panel")

    def panel_shift_on_off(self) -> None:
        with self._lock:
            if self._key("shift_on_off") is not None:
                self.remote = not self.remote

    def panel_short(self) -> None:
        with self._lock:
            if (now := self._key("short")) is not None:
                self.short = not self.short
                if self._input_on:
                    self._settle(now)

    def panel_open_menu(self) -> None:
        with self._lock:
            if self._key("menu") is not None:
                self.menu_open = True
                self.editing = None

    def panel_set_mode(self, mode: str) -> None:
        """Select CURR, VOLT, RES or POW at the panel."""
        with self._lock:
            if self.model not in _RATINGS:
                return
            if mode not in _MODES:
                raise ValueError("invalid load mode")
            if (now := self._key("mode", mode)) is not None:
                self._set_mode(mode, now)

    def panel_edit_setpoint(self, value: float) -> None:
        """Leave an uncommitted edit on the home screen."""
        with self._lock:
            if self._key("edit", str(value)) is not None:
                self.menu_open = False
                self.editing = value

    def panel_commit_setpoint(self, value: float) -> None:
        """Commit a setpoint for the active mode at the panel."""
        with self._lock:
            if self.model not in _RATINGS:
                return
            if not self._in_range(self.mode, value):
                raise ValueError("invalid setpoint")
            if (now := self._key("setpoint", f"{self.mode} {value}")) is not None:
                self.menu_open = False
                self.editing = None
                self._set_number(self.mode, value, now)

    def panel_set_level(self, quantity: str, value: float) -> None:
        """Change a VOLT, CURR or POW protection level at the panel."""
        with self._lock:
            if self.model not in _RATINGS:
                return
            header = quantity + ":PROT"
            if quantity not in _CODES or not 0 <= value <= self._maximum[header]:
                raise ValueError("invalid protection level")
            if (now := self._key("level", f"{header} {value}")) is not None:
                self._set_number(header, value, now)

    def set_source(
        self, volts: float, current_limit: float, lead_ohms: float = 0.06
    ) -> None:
        """Change the source at the far end of the leads. Zero volts removes it."""
        with self._lock:
            if self.model not in _RATINGS:
                return
            if not all(
                math.isfinite(x) and x >= 0 for x in (volts, current_limit, lead_ohms)
            ):
                raise ValueError("source settings must be finite and nonnegative")
            now = self.clock()
            self._advance(now)
            self.source = _Source(volts, current_limit, lead_ohms)
            self._log.append(SimEvent(now, "source", "change", str(self.source)))
            if self.powered:
                self._settle(now, "source")

    def _shut_off(self, at: float, name: str, reads_on_s: float) -> None:
        """Trip, or come back tripped. Only a power cycle clears it."""
        self._trip = name
        self._flags.add(name)
        self._log.append(SimEvent(at, "load", "trip", name))
        self._reads_on_until = at + reads_on_s
        self._faults.append((at, f"CH1 Output_Fault_Code {_CODES[name]}"))

    def _input(self, on: bool, now: float, origin: str) -> None:
        if on and self._trip is not None:
            self._shut_off(now, self._trip, _ON_AFTER_RETRY_S)
            return
        if on:
            self._restore = None
        if self._input_on != on:
            self._over = None
            self._input_on = on
            self._log.append(SimEvent(now, origin, "input", _switch(on)))
            self._settle(now, "start" if on else "stop")

    def _settle(
        self, now: float, change: Literal["start", "stop", "step", "source"] = "step"
    ) -> None:
        self._changed_at = now
        self._initial = self._reading
        self._change = change
        if self._input_on and self.short:
            self._target = self.source.terminal("VOLT", 0)
        elif self._input_on:
            self._target = self.source.terminal(self.mode, self.settings[self.mode])
        else:
            self._target = self.source.volts, 0.0
        self._wake_samples(now)
        if change == "start" and self.mode == "VOLT":
            self._cv_start = _CV_EARLY if self._sample_at <= now + 0.066 else _CV_LATE

    def _wake_samples(self, now: float) -> None:
        """Skip idle ticks but keep the 100 ms grid fixed from power-up."""
        if self._sample_at == math.inf:
            tick = round((now - self._epoch) * 10)
            if self._epoch + tick / 10 <= now:
                tick += 1
            self._sample_at = self._epoch + tick / 10

    def _transient(self, at: float) -> tuple[float, float] | None:
        """Read the change at the sample time. None means the target has settled."""
        ms = round((at - self._changed_at) * 1000, 6)
        v, i = self._initial
        volts, amps = self._target
        if self._change == "source":
            # A moving source must be visible at the next tick.
            if ms >= 100:
                return None
            fraction = 0.8 if self._input_on else 0.65
        elif self._change == "stop":
            fraction = _sampled(_TURN_OFF, ms, rising=False)
        elif self.mode == "VOLT" and not self.short and amps > i:
            if self._change == "start":
                current = _sampled(self._cv_start, ms, rising=True)
                if (
                    current == 0.203
                    and amps == 0.2
                    and self.source.volts == 5
                    and volts == 4
                ):
                    return 4.324, current
                current = max(i, current) + max(0, ms - 788) * 0.0005
            else:
                current = i + ms * 0.0005
            if current >= amps:
                return None
            return self.source.volts - current * self.source.lead_ohms, current
        elif self._change == "start" and amps > i:
            points = _TURN_ON["CURR" if self.short else self.mode]
            fraction = _sampled(points, ms, rising=True)
        elif amps < i:
            fraction = _sampled(_STEP_DOWN, ms, rising=False)
        else:
            fraction = _sampled(_STEP_UP, ms, rising=True)
        if fraction == 1:
            return None
        return v + fraction * (volts - v), i + fraction * (amps - i)

    def _measurements(self) -> dict[str, float]:
        volts, amps = self._reading
        return {
            "VOLT": round(volts, 3),
            "CURR": round(amps, 3),
            "POW": round(volts * amps, 3),
        }

    def _surges(self, at: float, level: float) -> bool:
        """Whether a turn-on's rising current passes a level under a tenth above it."""
        if (
            self._change != "start"
            or self.mode == "VOLT"
            or at - self._changed_at > _SURGE_S
            or not self._reading[1]
        ):
            return False
        return level < round(round(self._target[1], 3) * 1.1, 6)

    def _sample(self, at: float) -> None:
        reading = self._transient(at)
        self._reading = self._target if reading is None else reading
        self._sample_at = math.inf
        if reading is not None:
            self._wake_samples(at)
        if not self._input_on or self.short:
            self._over = None
            return
        for name, value in self._measurements().items():
            level = self.settings[name + ":PROT"]
            # OCP can precede the displayed rise during CC turn-on.
            if self._change == "start" and self.mode == name == "CURR":
                target = round(self._target[1], 3)
                if target > level:
                    value = target
            if name == "CURR" and self._surges(at, level):
                value = max(value, level)
            if level > 0 and (value >= level if name != "POW" else value > level):
                if name != "VOLT" and self._over != name:
                    self._over = name
                    self._wake_samples(at)
                    return
                self._shut_off(at, name, _ON_AFTER_TRIP_S)
                self._input(False, at, "load")
                break
        self._over = None

    def _advance(self, now: float) -> None:
        """Run timed events even when the port has been idle since a write."""
        while True:
            reply = self._pending[0][0] if self._pending else math.inf
            fault = self._faults[0][0] + 0.850 if self._faults else math.inf
            tail = self._tail[0] if self._tail else math.inf
            at = min(self._expires, self._sample_at, reply, fault, tail)
            if at > now:
                return
            if at == self._expires:
                self._drop_partial(at)
            elif self._tail and at == tail:
                if not self._gone:
                    self._sent.append(self._tail)
                self._tail = None
            elif at == self._sample_at:
                self._sample(at)
            else:
                data = self._pending.popleft()[1] if at == reply else b""
                if at < self._ready_at:
                    self._log.append(
                        SimEvent(at, "power", "startup", data.decode("ascii"))
                    )
                if self._faults and at >= self._faults[0][0] + 0.600:
                    _, text = self._faults.popleft()
                    self._log.append(SimEvent(at, "load", "fault", text))
                    message = text.encode("ascii")
                    if data and self.fault_position == "after":
                        data += message[:3]
                        self._tail = at + 0.020, message[3:]
                    else:
                        data = message + data
                if not self._gone:
                    self._sent.append((at, data))

    def _drop_partial(self, at: float) -> None:
        text = self._partial.decode("ascii", "replace")
        self._log.append(SimEvent(at, "server", "partial", text))
        self._partial.clear()
        self._expires = math.inf
        self._discard = True

    def output(self, now: float, settings: LineSettings) -> bytes:
        with self._lock:
            self._advance(now)
            data = bytearray()
            while self._sent and self._sent[0][0] <= now:
                data.extend(self._sent.popleft()[1])
            return bytes(data) if self.line_settings_match(settings) else b""

    def receive_bytes(self, data: bytes, now: float) -> None:
        with self._lock:
            self._advance(now)
            if now < self._ready_at:
                for line in data.splitlines(keepends=True):
                    kind = "dropped" if line.endswith((b"\n", b"\r")) else "partial"
                    self._log.append(
                        SimEvent(
                            now,
                            "server",
                            kind,
                            line.rstrip(b"\r\n").decode("ascii", "replace"),
                        )
                    )
                return
            for byte in data:
                if byte in (10, 13):
                    self._expires = math.inf
                    text = self._partial.decode("ascii", "replace")
                    self._partial.clear()
                    if self._discard:
                        if text and not text.endswith("?"):
                            self._start_write(now)
                        self._log.append(SimEvent(now, "server", "dropped", text))
                        self._discard = False
                    elif text:
                        self._line(text, now)
                else:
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
                reply = self._query(command, now) if self.remote else ""
        elif self.model not in _RATINGS:
            kind = "dropped"
        else:
            kind = self._write(command, now)
            if kind == "refused":
                reply = "ERR"
        self._log.append(SimEvent(now, "server", kind, text))
        if kind == "write":
            key = command if command in _INPUT else command.partition(" ")[0]
            if key in _FIRST_POLL:
                self._first_poll = _FIRST_POLL[key]
            if command in _INPUT:
                self._input(_INPUT[command], now, "server")
        if reply is not None:
            if self._lose_reply or (kind == "query" and self._early(command, now)):
                self._lose_reply = False
                self._log.append(SimEvent(now, "server", "lost", text))
            else:
                self._first_poll = None
                self._reply_at = now + 0.010
                self._pending.append((self._reply_at, (reply + "\n").encode("ascii")))

    def _early(self, command: str, now: float) -> bool:
        deadline = self._reply_at + 0.020
        if self._first_poll is not None:
            gap = self._first_poll.get(command, 0.250)
            deadline = max(deadline, self._last_write + gap)
        # Adding the same waits in different orders can move the last bit.
        tolerance = min(0.001, math.ulp(deadline))
        return now < deadline - tolerance

    def _query(self, command: str, now: float) -> str:
        if command in _FIXED:
            return _FIXED[command]
        if command == "FUNC?":
            return _MODES[self.mode]
        if command == "INP?":
            return _switch(self._input_on or now < self._reads_on_until)
        if command == "INP:SHOR?":
            return _switch(self.short)
        if command.startswith("MEAS:"):
            readings = self._measurements()
            if command == "MEAS:ALL:INFO?":
                values = [f"{readings[name]:.3f}" for name in _CODES]
                flags = [_switch(name in self._flags) for name in _CODES]
                return ",".join(values + flags)
            if command[5:-1] in readings:
                return f"{readings[command[5:-1]]:.3f}"
        header = command[:-1]
        if header in self.settings:
            return format(self.settings[header], ".2f" if header == "RES" else ".3f")
        return "ERR"

    def _start_write(self, now: float) -> None:
        self._first_poll = {}
        self._last_write = now
        self._fast_pair = False

    def _write(self, command: str, now: float) -> str:
        header, _, value = command.partition(" ")
        fast = self._fast_pair and header in ("CURR", "CURR:PROT")
        too_soon = now < self._last_write + (0.020 if fast else 0.250)
        self._start_write(now)
        if too_soon:
            return "dropped"
        if command in ("SYST:REM", "SYSTEM:REMOTE"):
            self._take_remote()
        elif not self.remote:
            return "dropped"
        elif command == "SYST:LOC":
            self.remote = False
        elif command in _INPUT:
            return "write"
        elif header == "FUNC" and value in _MODES:
            if self.short:
                return "dropped"
            self._set_mode(value, now)
        elif header in ("CURR:RANG", "VOLT:RANG") and value:
            return "dropped"
        elif header in self.settings and value:
            if header in _MODES and (self.short or header != self.mode):
                return "dropped"
            number = _number(value)
            if not self._in_range(header, number):
                return "refused"
            old = self.settings[header]
            restore = self._restore
            self._set_number(header, number, now)
            if header.endswith(":PROT"):
                quantity = header.removesuffix(":PROT")
                level = self.settings[header]
                if (
                    self._input_on
                    and not self.short
                    and 0 < level < self._measurements()[quantity] <= old
                ):
                    self._restore = header, old
                    self._first_poll = {"MEAS:ALL:INFO?": 0.020}
                elif (
                    not self._input_on
                    and self._trip == quantity
                    and restore == (header, level)
                ):
                    self._first_poll = {"INP?": 0.050}
            self._fast_pair = header == "CURR" and not self._input_on
        else:
            return "refused"
        return "write"

    def _set_mode(self, mode: str, now: float) -> None:
        self.mode = mode
        if self._input_on:
            self._settle(now)

    def _in_range(self, header: str, number: float) -> bool:
        low = 0.05 if header == "RES" else 0
        return low <= number <= self._maximum[header]

    def _set_number(self, header: str, number: float, now: float) -> None:
        self.settings[header] = _rounded(header, number)
        if self._input_on and header == self.mode:
            self._settle(now)
        elif header.endswith(":PROT"):
            self._restore = None
            self._wake_samples(now)
