"""BK Precision's 8500 and ITECH's IT8500+ loads on a serial line, simulated from their
manuals.

Nobody on the project has one. ``SIM_ASSUMPTIONS`` is the list of what the manuals say and
of what is a guess, with the pages, in ``tests/sim/assumptions/bk_8500.txt``. M is BK's 8500
manual, version 032218, and F is ITECH's frame guide, 8500-401 version 1.1.

The load starts as one that has been on for a while: in local, with its input off and no
source. Give the port the same ``clock``. What tests ask and do has the names that
``SimOwonOEL`` uses, and so have its modes, its settings (in V, A, W and ohms) and its log.

These play what no manual says, or what goes wrong, and can be changed at any time:

- ``after_trip``: what the input does once the volts have tripped it. ``"off"``: it goes
  off. ``"stays on"``: it goes on reading on, without current. ``"comes back"``: it goes
  off, and on again by itself after ``COMES_BACK_S``.
- ``holds_in_cv``: whether its amps limit holds in constant voltage too.
- ``amps_limit_holds``: whether 0x24 holds. If not, only the hardware's own limit does.
- ``shutoff_steps``: how many of an ITECH's steps in 0x80 make one amp, 10000 or 1000.
  Its panel shows amps (``panel_shutoff``).
- ``max_power_steps``: how many of an ITECH's steps in 0x02 make one watt, 1000 or 100. Its
  panel shows watts (``panel_max_power``).
- ``one_power_limit``: whether an ITECH's 0x02 and 0x26 are one setting. If not, 0x26 only
  caps the power setting, and 0x02 is what holds.
- ``shorted``: a broken transistor. It draws all the source gives, whatever the input says.
- ``input_recall``: after a power cut the settings come back, and the input if it was on.
- ``spoil_next_reply``: the next answer is lost, damaged, late or an old one.
- ``address``: the one set at its panel. The link asks address 0.
"""

import math
import threading
import time
from collections.abc import Callable
from typing import Literal

from beamfind.sim.korad_ka import _up_to_now
from beamfind.sim.owon_oel import SimEvent, _Source
from beamfind.transports.serial import LineSettings

FRAME_BYTES = 26
THINK_S = 0.010  # from the end of a frame to the start of its answer
REST_S = 0.010  # after an answer, until it hears again
GAP_S = 0.100  # a frame that stops for this long is dropped
LATE_S = 2.0
READING_S = 0.100  # how far the readings lag behind
START_S = 2.0
TRIP_S = 0.1
COMES_BACK_S = 3.0
OVER = 1.05  # M p. 43
HARDWARE = 1.1  # of the rating, ITECH's IT8500+ user manual, version 2.2, p. 41

DONE, BAD_SUM, BAD_VALUE, NOT_NOW, INVALID = 0x80, 0x90, 0xA0, 0xB0, 0xC0
# Volts, amps, watts and the least and most ohms. M pp. 16 and 17, and ITECH's IT8500+ user
# manual, version 2.2, pp. 51 and 52.
RATINGS = {
    "8500": (120, 30, 300, 0.1, 4000),
    "IT8512+": (120, 30, 300, 0.05, 7500),
}
_MODES = ("CURR", "VOLT", "POW", "RES")  # by the maker's numbers
# The command that sets each, and how many of the maker's units make one. The next command
# reads it.
_SETTINGS = {
    0x22: ("VOLT:PROT", 1000),
    0x24: ("CURR:PROT", 10000),
    0x26: ("POW:PROT", 1000),
    0x2A: ("CURR", 10000),
    0x2C: ("VOLT", 1000),
    0x2E: ("POW", 1000),
    0x30: ("RES", 1000),
}
# An ITECH's hardware protection for power and its own shutoff for amps (F pp. 21 and 22).
# The next command reads each again.
_SHUTOFF = {0x02: "watts", 0x80: "amps", 0x82: "delay_s", 0x84: "on"}
_QUESTIONS = {0x29, 0x57, 0x5E, 0x5F, 0x6A}
_QUESTIONS |= {code + 1 for code in (*_SETTINGS, *_SHUTOFF)}

Fault = Literal["lost", "sum", "half", "late", "previous"]


def as_text(data: bytes) -> str:
    """A frame as the link's text for it, ``X24 1100`` or ``X5F?``, and any other bytes in
    hex. A question's frame is that of a set of 0, so this goes by the command."""
    if len(data) != FRAME_BYTES:
        return data.hex(" ")
    if data[2] in _QUESTIONS:
        return f"X{data[2]:02X}?"
    return f"X{data[2]:02X} {int.from_bytes(data[3:7], 'little')}"


class SimBK8500:
    """A load as the simulated serial port drives it (``SimLineDevice``)."""

    def __init__(
        self,
        model: str = "8500",
        *,
        serial: str = "1234567",
        firmware: str = "2.03",
        baud: int = 9600,
        address: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model, self.serial, self.firmware = model, serial, firmware
        self.baud, self.address = baud, address
        self.after_trip: Literal["off", "stays on", "comes back"] = "off"
        self.holds_in_cv = True
        self.amps_limit_holds = True
        self.shutoff_steps = 10000
        # Its user manual, version 2.2, p. 25, shows these amps and seconds.
        self.shutoff: dict[str, float] = {"amps": 30.0, "delay_s": 3, "on": 0}
        self.shutoff["watts"] = RATINGS.get(model, RATINGS["8500"])[2]
        self.max_power_steps = 1000
        self.one_power_limit = False
        self.input_recall = False
        self.sense = False
        self._log: list[SimEvent] = []
        self._gone = self._shorted = self._was_on = False
        self.source = _Source()
        self.powered, self._ready_at = True, -math.inf
        self._forget()
        self._reset()
        self._before = self._now = self._drawn()
        self._changed_at = -math.inf

    def _forget(self) -> None:
        """What was under way on the line is lost."""
        self._partial = b""
        self._expires = math.inf
        self._sent: list[tuple[float, int]] = []
        self._previous = b""
        self._deaf_until = self._line_free = -math.inf
        self._fault: Fault | None = None

    def _reset(self) -> None:
        """The settings that it starts with."""
        volts, amps, watts, _, ohms = RATINGS.get(self.model, RATINGS["8500"])
        self.settings: dict[str, float] = {
            "VOLT:PROT": volts,
            "CURR:PROT": amps,
            "POW:PROT": watts,
            "CURR": 0.0,
            "VOLT": volts,
            "POW": 0.0,
            "RES": ohms,
        }
        self.mode = "CURR"
        self._wake(False)

    def _wake(self, on: bool) -> None:
        self.remote = self.short = False
        self.program = 0
        self._input_on = on
        self._flags: set[str] = set()  # the trip that stands
        self._trip_at = self._back_at = self._shutoff_at = math.inf

    # --- What tests ask ---------------------------------------------------------

    @property
    @_up_to_now
    def log(self) -> list[SimEvent]:
        return self._log

    @property
    @_up_to_now
    def input_on(self) -> bool:
        """What the input's bit says."""
        return self._input_on

    @property
    @_up_to_now
    def trip(self) -> str | None:
        return next(iter(self._flags), None)

    @property
    @_up_to_now
    def amps(self) -> float:
        """What it really draws now."""
        return self._now[1]

    @property
    def itech(self) -> bool:
        return self.model.startswith("IT")

    @property
    def _most_amps(self) -> float:
        return RATINGS.get(self.model, RATINGS["8500"])[1]

    # --- The cable, the mains and the source ------------------------------------

    @property
    def gone(self) -> bool:
        return self._gone

    @gone.setter
    @_up_to_now
    def gone(self, value: bool) -> None:
        self._gone = value
        self._forget()

    @_up_to_now
    def port_opened(self, now: float) -> None:
        """What it sent while no port was open is lost."""
        self._sent = [byte for byte in self._sent if byte[0] > now]

    @_up_to_now
    def spoil_next_reply(self, how: Fault) -> None:
        """Lose the next answer, break its sum, cut it in half, send it ``LATE_S`` late,
        or give the last one again in its place. The command still counts."""
        self._fault = how

    def lose_next_reply(self) -> None:
        self.spoil_next_reply("lost")

    @_up_to_now
    def switch_off(self) -> None:
        """At its mains switch. The port is the cable's, and stays."""
        if self.powered:
            now = self.clock()
            self._log.append(SimEvent(now, "power", "off", ""))
            if self._input_on:
                self._log.append(SimEvent(now, "power", "input", "OFF"))
            self._was_on = self._input_on
            self.powered = False
            self._ready_at = math.inf
            self._forget()
            self._wake(False)
            self._changed(now)

    @_up_to_now
    def switch_on(self) -> None:
        if not self.powered:
            now = self.clock()
            self._log.append(SimEvent(now, "power", "on", ""))
            self.powered, self._ready_at = True, now + START_S
            if not self.input_recall:
                self._reset()
            elif self._was_on:
                self._wake(True)
                self._log.append(SimEvent(now, "power", "input", "ON"))
            self._changed(now)

    def power_cycle(self) -> None:
        self.switch_off()
        self.switch_on()

    @_up_to_now
    def set_source(
        self, volts: float, current_limit: float, lead_ohms: float = 0.06
    ) -> None:
        now = self.clock()
        self.source = _Source(volts, current_limit, lead_ohms)
        self._log.append(SimEvent(now, "source", "change", str(self.source)))
        self._changed(now)

    @property
    def shorted(self) -> bool:
        return self._shorted

    @shorted.setter
    @_up_to_now
    def shorted(self, value: bool) -> None:
        self._shorted = value
        self._changed(self.clock())

    # --- Its panel. In remote only Local works (M p. 12) ------------------------

    def _key(self, key: str, detail: str = "") -> bool:
        """Whether the key does what it's for. The first one after a trip only clears it."""
        now = self.clock()
        starting = not self.powered or now < self._ready_at
        if starting or self.remote != (key == "local"):
            self._log.append(SimEvent(now, "panel", "ignored", key))
            return False
        self._log.append(SimEvent(now, "panel", key, detail))
        if not self._flags or key == "local":
            return True
        self._flags.clear()
        self._back_at = math.inf
        self._changed(now)
        return False

    @_up_to_now
    def panel_local(self) -> None:
        if self._key("local"):
            self.remote = False

    @_up_to_now
    def panel_on_off(self) -> None:
        if self._key("on_off"):
            self._switch(not self._input_on, "panel", self.clock())

    @_up_to_now
    def panel_short(self) -> None:
        if self._key("short"):
            self.short = not self.short
            self._changed(self.clock())

    @_up_to_now
    def panel_program(self, number: int) -> None:
        """2 is transient, 3 a list, 4 the battery test and 0 none of them. Only its
        number is played, not what it draws."""
        if self._key("program", str(number)):
            self.program = number

    @_up_to_now
    def panel_set_mode(self, mode: str) -> None:
        if self._key("mode", mode):
            if mode != self.mode:  # which turns the input off (M p. 30)
                self._switch(False, "panel", self.clock())
            self.mode = _MODES[_MODES.index(mode)]
            self._changed(self.clock())

    @_up_to_now
    def panel_commit_setpoint(self, value: float) -> None:
        if self._key("setpoint", f"{self.mode} {value}"):
            self._store(self.mode, value)

    @_up_to_now
    def panel_set_level(self, quantity: str, value: float) -> None:
        if self._key("level", f"{quantity}:PROT {value}"):
            self._store(f"{quantity}:PROT", value)

    @_up_to_now
    def panel_shutoff(self, on: bool, amps: float, delay_s: int) -> None:
        """The menu's A-LIMIT, which only an ITECH has."""
        if self._key("shutoff", f"{on} {amps} {delay_s}"):
            self.shutoff.update(amps=amps, delay_s=delay_s, on=on)
            self._changed(self.clock())

    @_up_to_now
    def panel_max_power(self, watts: float) -> None:
        """The menu's Max-P, which only an ITECH has."""
        if self._key("max_power", f"{watts}"):
            self._hold_power(watts)

    def _hold_power(self, watts: float) -> None:
        self.shutoff["watts"] = watts
        if self.one_power_limit:
            self.settings["POW:PROT"] = watts
        self._changed(self.clock())

    # --- What it draws ----------------------------------------------------------

    def _drawn(self) -> tuple[float, float, str | None]:
        """Volts at its terminals, amps, and which of its limits holds it."""
        source, its = self.source, self.settings
        if self._shorted:
            return *source.terminal("VOLT", 0), None
        if not self._input_on or self._flags:
            return source.volts, 0.0, None
        mode, setting = ("VOLT", 0.0) if self.short else (self.mode, its[self.mode])
        volts, amps = source.terminal(mode, setting)
        holds = None
        for name in ("CURR", "POW"):
            level = its[f"{name}:PROT"]
            if name == "POW" and self.itech:
                level = self.shutoff["watts"]
            if name == "CURR" and mode == "VOLT" and not self.holds_in_cv:
                continue
            if name == "CURR" and not self.amps_limit_holds:
                level = self._most_amps * HARDWARE
            if (amps if name == "CURR" else volts * amps) > level + 1e-9:
                (volts, amps), holds = source.terminal(name, level), name
        return volts, amps, holds

    def _changed(self, now: float) -> None:
        if now >= self._changed_at + READING_S:
            self._before = self._now
        self._now, self._changed_at = self._drawn(), now
        over = self._now[0] > self.settings["VOLT:PROT"] * OVER
        if not (over and self._input_on) or self._flags:
            self._trip_at = math.inf
        elif self._trip_at == math.inf:
            self._trip_at = now + TRIP_S
        above = self._now[1] > self.shutoff["amps"] + 1e-9
        counts = self.itech and self.shutoff["on"] and self._input_on
        if not (above and counts) or self._flags:
            self._shutoff_at = math.inf
        elif self._shutoff_at == math.inf:
            self._shutoff_at = now + self.shutoff["delay_s"]

    def _switch(self, on: bool, origin: str, now: float) -> None:
        if on and self._flags:
            return  # tripped, so it does nothing, and doesn't say so
        if not on:
            self._back_at = math.inf
        if on != self._input_on:
            self._input_on = on
            self._log.append(SimEvent(now, origin, "input", "ON" if on else "OFF"))
            self._changed(now)

    def _store(self, name: str, value: float) -> None:
        """A setpoint above the load's own limit becomes that limit (M p. 43)."""
        self.settings[name] = min(value, self.settings.get(f"{name}:PROT", value))
        if name == "POW:PROT" and self.one_power_limit:
            self.shutoff["watts"] = value
        self._changed(self.clock())

    def _advance(self, now: float) -> None:
        while (
            at := min(self._trip_at, self._back_at, self._expires, self._shutoff_at)
        ) <= now:
            if at == self._expires:
                self._log.append(SimEvent(at, "server", "partial", self._partial.hex()))
                self._partial, self._expires = b"", math.inf
            elif at == self._shutoff_at:
                self._flags.add("CURR")
                self._log.append(SimEvent(at, "load", "trip", "CURR"))
                self._switch(False, "load", at)
            elif at == self._trip_at:
                self._flags.add("VOLT")
                self._log.append(SimEvent(at, "load", "trip", "VOLT"))
                if self.after_trip != "stays on":
                    self._switch(False, "load", at)
                if self.after_trip == "comes back":
                    self._back_at = at + COMES_BACK_S
                self._changed(at)
            elif self.source.volts > self.settings["VOLT:PROT"] * OVER:
                self._back_at = at + COMES_BACK_S
            else:
                self._back_at = math.inf
                self._flags.clear()
                self._switch(True, "load", at)

    # --- The line ---------------------------------------------------------------

    def line_settings_match(self, settings: LineSettings) -> bool:
        its = (settings.baud, settings.data_bits, settings.parity, settings.stop_bits)
        return its == (self.baud, 8, "none", 1) and settings.flow_control == "none"

    @_up_to_now
    def output(self, now: float, settings: LineSettings) -> bytes:
        due = bytes(byte for at, byte in self._sent if at <= now)
        self._sent = [byte for byte in self._sent if byte[0] > now]
        return due if self.line_settings_match(settings) else b""

    @_up_to_now
    def receive_bytes(self, data: bytes, now: float) -> None:
        if not self.powered or now < self._ready_at:
            self._log.append(SimEvent(now, "server", "dropped", as_text(data)))
            return
        self._partial += data
        self._expires = now + GAP_S
        while len(self._partial) >= FRAME_BYTES:
            data, self._partial = (
                self._partial[:FRAME_BYTES],
                self._partial[FRAME_BYTES:],
            )
            self._take(data, now)
        if not self._partial:
            self._expires = math.inf

    def _take(self, data: bytes, now: float) -> None:
        start, address, code = data[:3]
        text = as_text(data)
        if (
            start != 0xAA
            or address not in (self.address, 0xFF)
            or now < self._deaf_until
        ):
            self._log.append(SimEvent(now, "server", "dropped", text))
            return
        answer = b""
        status = BAD_SUM
        if sum(data[:-1]) % 256 == data[-1]:
            if code in _QUESTIONS and (self.itech or code - 1 not in _SHUTOFF):
                answer = self._answer(code, now)
            else:
                status = self._write(code, int.from_bytes(data[3:7], "little"))
        kind = "query" if answer else "write" if status == DONE else "refused"
        self._log.append(SimEvent(now, "server", kind, text))
        if kind == "write" and code == 0x21:
            self._switch(bool(data[3]), "server", now)
        self._say(code if answer else 0x12, answer or bytes((status,)), text, now)

    def _write(self, code: int, value: int) -> int:
        """Do what a set asks for, all but the input, and give its status."""
        if code == 0x20 and value <= 1:
            self.remote = bool(value)
        elif code not in (0x20, 0x21, 0x28, *_SETTINGS) and not (
            self.itech and code in _SHUTOFF
        ):
            return INVALID
        elif code != 0x20 and not self.remote:
            return NOT_NOW
        elif code == 0x28 and value < len(_MODES):
            self.mode = _MODES[value]
            self._changed(self.clock())
        elif code in _SETTINGS:
            name, scale = _SETTINGS[code]
            volts, amps, watts, low, high = RATINGS.get(self.model, RATINGS["8500"])
            tops = {"VOLT": volts, "CURR": amps, "POW": watts, "RES": high}
            least = low if name == "RES" else 0
            if not least <= value / scale <= tops[name.removesuffix(":PROT")]:
                return BAD_VALUE
            self._store(name, value / scale)
        elif code in _SHUTOFF:
            _, amps, watts, *_ = RATINGS.get(self.model, RATINGS["8500"])
            scale = self._steps(code)
            most = {0x02: watts, 0x80: amps, 0x82: 255}.get(code, 1)
            if value > most * scale:
                return BAD_VALUE
            if code == 0x02:
                self._hold_power(value / scale)
            else:
                self.shutoff[_SHUTOFF[code]] = value / scale
                self._changed(self.clock())
        elif code != 0x21 or value > 1:
            return BAD_VALUE
        return DONE

    def _steps(self, code: int) -> int:
        """How many steps make one amp, watt or second, or its "on"."""
        return {0x02: self.max_power_steps, 0x80: self.shutoff_steps}.get(code, 1)

    def _answer(self, code: int, now: float) -> bytes:
        if code == 0x6A:  # M p. 69
            name = self.model.removeprefix("IT").encode("ascii")[:5].ljust(5, b"\0")
            high, _, low = self.firmware.partition(".")
            serial = self.serial.encode("ascii")[:10].ljust(10, b"\0")
            return name + bytes.fromhex(low + high.zfill(2)) + serial
        if code == 0x5F:
            return self._state(now)
        if code - 1 in _SETTINGS:
            name, scale = _SETTINGS[code - 1]
            return round(self.settings[name] * scale).to_bytes(4, "little")
        if code - 1 in _SHUTOFF:
            scale = self._steps(code - 1)
            return round(self.shutoff[_SHUTOFF[code - 1]] * scale).to_bytes(4, "little")
        states = {0x29: _MODES.index(self.mode), 0x57: self.sense}
        return bytes((states.get(code, 1 if self.short else self.program),))

    def _state(self, now: float) -> bytes:
        """M pp. 68 and 69: the readings, one byte of states and two of flags."""
        volts, amps, _ = (
            self._before if now < self._changed_at + READING_S else self._now
        )
        holds = self._now[2]
        readings = (volts * 1000, amps * 10000, volts * amps * 1000)
        states = self.remote << 2 | self._input_on << 3 | 1 << 4 | self.sense << 5
        at_amps = holds == "CURR" or "CURR" in self._flags
        flags = ("VOLT" in self._flags) << 1 | at_amps << 2 | (holds == "POW") << 3
        if self._input_on:
            flags |= 1 << 6 + _MODES.index(holds or self.mode)
        numbers = b"".join(round(each).to_bytes(4, "little") for each in readings)
        return numbers + bytes((states,)) + flags.to_bytes(2, "little")

    def _say(self, code: int, data: bytes, text: str, now: float) -> None:
        body = bytes((0xAA, self.address, code)) + data.ljust(22, b"\0")
        whole = body + bytes((sum(body) % 256,))
        fault, self._fault = self._fault, None
        byte_s = 10 / self.baud
        frame_s = FRAME_BYTES * byte_s
        # It answers one thing after the other.
        start = max(now + frame_s + THINK_S, self._line_free)
        self._deaf_until = start + frame_s + REST_S
        sent = whole
        match fault:
            case "lost":
                sent = b""
            case "sum":
                sent = body + bytes((whole[-1] ^ 1,))
            case "half":
                sent = whole[: FRAME_BYTES // 2]
            case "late":
                start += LATE_S
            case "previous":
                sent = self._previous
        if fault is not None:
            self._log.append(SimEvent(now, "server", fault, text))
        self._previous, self._line_free = whole, start + frame_s
        self._sent += [(start + n * byte_s, byte) for n, byte in enumerate(sent, 1)]
