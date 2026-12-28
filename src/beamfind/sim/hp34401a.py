"""HP's 34401A multimeter on a GPIB bus or a serial line, simulated from its manual alone.

The manual is the User's Guide (34401-90004, Edition 10). Nobody has checked any of this on a
bench. ``SIM_ASSUMPTIONS`` (``tests/sim/assumptions/hp34401a.txt``) says what is the
manual's and what's a guess. ``Sim34401A`` sits at a link of ``SimGateway``, behind a
pretend adapter, and ``SimLine34401A`` at the far end of a ``SimSerialPort``.

``touched`` is what a circuit in the amps jack would have noticed, as in the 34461A's."""

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal

from beamfind.sim.keysight34461a import OVERLOAD, _group, _Refused, _short, _shown
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.serial import LineSettings

IDENTITY = "HEWLETT-PACKARD,34401A,0,11-5-2"
_VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)
_AC_VOLTS = (*_VOLTS[:4], 750.0)
_OHMS = tuple(10.0**n for n in range(2, 9))
_SWITCH = (False, True)
_GATES = (0.01, 0.1, 1.0)
_FILTERS = {3.0: 7.0, 20.0: 1.0, 200.0: 0.6}  # what a reading waits for each (p. 81)
_REPLY_S = 0.01
_SETTING_S = 0.25  # after a setting, when a line that comes is lost
_BEEP_S = 0.275  # and after a reading that it beeps for

# Each setting by the short form of the manual's header: its value at power-on (p. 101), and
# what it takes: these values, or for a pair of numbers anything between them.
SETTINGS: dict[str, tuple[Any, tuple]] = {
    **_group("VOLT:DC", _VOLTS, 10.0, speed=True),
    **_group("VOLT:AC", _AC_VOLTS, 10.0, speed=False),
    **_group("RES", _OHMS, 1000.0, speed=True),
    **_group("FRES", _OHMS, 1000.0, speed=True),
    **_group("FREQ:VOLT", _AC_VOLTS, 10.0, speed=False),
    **_group("PER:VOLT", _AC_VOLTS, 10.0, speed=False),
    **_group("CURR:DC", (0.01, 0.1, 1.0, 3.0), 1.0, speed=True),
    **_group("CURR:AC", (1.0, 3.0), 1.0, speed=False),
    "FREQ:APER": (0.1, _GATES),
    "PER:APER": (0.1, _GATES),
    "DET:BAND": (20.0, tuple(_FILTERS)),
    "ZERO:AUTO": (True, _SWITCH),
    "INP:IMP:AUTO": (False, _SWITCH),
    "CALC:FUNC": ("NULL", ("NULL", "DB", "DBM", "AVER", "LIM")),
    "CALC:STAT": (False, _SWITCH),
    "CALC:NULL:OFFS": (0.0, (-1.2e8, 1.2e8)),
    "CALC:DB:REF": (0.0, (-200.0, 200.0)),
    "CALC:DBM:REF": (600.0, (50.0, 8000.0)),
    "CALC:LIM:LOW": (0.0, (-1.2e8, 1.2e8)),
    "CALC:LIM:UPP": (0.0, (-1.2e8, 1.2e8)),
    "TRIG:SOUR": ("IMM", ("IMM", "EXT", "BUS")),
    "TRIG:COUN": (1.0, (1.0, 50000.0)),
    "TRIG:DEL": (0.0, (0.0, 3600.0)),
    "TRIG:DEL:AUTO": (True, _SWITCH),
    "SAMP:COUN": (1, (1, 50000)),
}
# The functions by the short form of the names that FUNCtion takes (p. 121).
FUNCTIONS = ("VOLT:DC", "VOLT:DC:RAT", "VOLT:AC", "CURR:DC", "CURR:AC", "RES", "FRES")
FUNCTIONS += ("FREQ", "PER", "CONT", "DIOD")
_CLEARED = ("CALC:NULL:OFFS", "CALC:DB:REF", "CALC:LIM:LOW", "CALC:LIM:UPP")


def _header(text: str) -> str:
    """Each word's short form, without the one that can be left out."""
    if text.startswith("*"):
        return text.upper()
    words = [_short(word) for word in text.lstrip(":").split(":")]
    return ":".join(words[1:] if words[0] == "SENS" else words)


class Sim34401A:
    """``signal`` is what the terminals give in each function, by its name in
    ``FUNCTIONS``. ``running`` says whether the panel measures by itself while it's local.
    ``garbled`` replaces the reply to a header, and ``late`` delays the next one.

    What the manual leaves open has a setting each. ``unread`` is what becomes of a reply
    that nobody took when the next question comes: the whole of it comes first, it comes
    alone and the new one is lost, one stray character of it comes first, or it's gone.
    ``short`` says whether ``FUNC?`` leaves out DC, and ``top_ac`` is what the highest AC
    range reads back as."""

    by_bus = True  # so any message puts it in remote
    ends = "\n"
    settings, functions, errors_kept = SETTINGS, FUNCTIONS, 20

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.identity = IDENTITY
        self.values: dict[str, Any] = {
            k: start for k, (start, _) in self.settings.items()
        }
        self.function = "VOLT:DC"
        self.signal: dict[str, float] = dict.fromkeys(self.functions, 0.0)
        self.rear, self.running, self.remote = False, True, False
        self.unread: Literal["whole", "alone", "stray", "gone"] = "whole"
        self.short, self.top_ac = True, 750.0
        self.counted: list[float] = []  # by min-max
        self.errors: deque[str] = deque()
        self.received: list[str] = []
        self.touched: list[str] = []
        self.garbled: dict[str, str] = {}
        self.late: dict[str, float] = {}
        self._waits = False  # null or dB, for its first reading
        self._busy_until = 0.0
        self._message = b""
        self._out: deque[tuple[bytes, float]] = deque()
        self._lock = threading.RLock()

    # The panel

    @property
    def current(self) -> bool:
        return self.function.startswith("CURR")

    def local(self) -> None:
        """The LOCAL key."""
        self.remote = False

    def panel(self, **values: Any) -> None:
        """Somebody presses LOCAL, then changes settings: ``function``, or a header with
        ``_`` for each colon. ``CALC_STAT`` presses the key of ``CALC_FUNC``."""
        self.local()
        for name, value in values.items():
            header = name.replace("_", ":")
            if name == "function":
                self._select(value)
            else:
                self.values[header] = value
            if header == "CALC:STAT":
                self._waits, self.counted = value, []

    # The link

    def hear(self, data: bytes, end: bool) -> int:
        with self._lock:
            self._message += data
            if end:
                message, self._message = self._message, b""
                self._handle(message.decode("ascii").removesuffix("\n"))
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        with self._lock:
            if not self._out:  # asked to talk with nothing to say (p. 177)
                self._error(-420, "Query UNTERMINATED")
            delay = self._out[0][1] - self.clock() if self._out else math.inf
            if delay > wait_s:
                return None
            data, ready = self._out.popleft()
            if len(data) > size:
                self._out.appendleft((data[size:], ready))
            return max(delay, 0.0), data[:size], len(data) <= size

    def _now(self) -> float:
        """When the message that's being handled was whole."""
        return self.clock()

    def _handle(self, text: str) -> None:
        self.received.append(text)
        now = self._now()
        if not self.remote:
            self.remote = self.by_bus
            if self.running:  # the panel's own measurement ends first
                self._busy_until = max(self._busy_until, now + self._takes())
        if self._busy_until == math.inf:
            return  # it waits for a trigger, and only a clear would end that
        typed, _, argument = text.partition(" ")
        header, asks = _header(typed.removesuffix("?")), typed.endswith("?")
        try:
            if not asks:
                self._set(header, argument, text)
                return
            reply = self._answer(header, text)
        except _Refused:
            return
        ready = max(now, self._busy_until) + _REPLY_S + self.late.pop(header, 0.0)
        reply = f"{self.garbled.get(header, reply)}{self.ends}"
        if self._out:
            self._error(-410, "Query INTERRUPTED")
            if self.unread == "alone":
                return
            if self.unread == "stray":
                reply = self._out[0][0][:1].decode() + reply
            if self.unread != "whole":
                self._out.clear()
        if ready < math.inf:
            self._out.append((reply.encode(), ready))

    # The commands

    def _error(self, code: int, words: str) -> None:
        if len(self.errors) >= self.errors_kept:
            self.errors[-1] = '-350,"Too many errors"'
        else:
            self.errors.append(f'{code},"{words}"')

    def _refuse(self, code: int, words: str) -> _Refused:
        self._error(code, words)
        return _Refused()

    def _select(self, function: str) -> None:
        if function != self.function:
            self.function = function
            self.values |= {"CALC:STAT": False, **dict.fromkeys(_CLEARED, 0.0)}

    def _set(self, header: str, argument: str, text: str) -> None:
        name = _header(argument.strip("\"'"))
        if header.startswith("SYST:") and header[5:] in ("LOC", "REM", "RWL"):
            raise self._refuse(514, "Command allowed only with RS-232")
        if header != "FUNC" and header not in self.settings:
            raise self._refuse(-113, "Undefined header")
        if self.current or "CURR" in (header[:4], name[:4]):
            self.touched.append(text)
        if header != "FUNC":
            self._store(header, argument.strip().upper())
        elif name not in self.functions or argument[:1] not in ("'", '"'):
            raise self._refuse(-224, "Illegal parameter value")
        else:
            self._select(name)

    def _store(self, header: str, argument: str) -> None:
        takes, value = self.settings[header][1], None
        if takes == _SWITCH:
            words = {"ON": True, "1": True, "OFF": False, "0": False}
            if header == "ZERO:AUTO":
                words["ONCE"] = False
            value = words.get(argument)
        elif isinstance(takes[0], str):
            value = _short(argument) if _short(argument) in takes else None
        else:
            try:
                value = float(argument)
            except ValueError:
                raise self._refuse(-104, "Data type error") from None
            steps = takes if len(takes) > 2 else ()
            if not (0 if steps else takes[0]) <= value <= takes[-1]:
                raise self._refuse(-222, "Data out of range")
            value = next((step for step in steps if value <= step), value)
            value = type(takes[0])(value)
        if value is None:
            raise self._refuse(-224, "Illegal parameter value")
        self.values[header] = value
        if (
            f"{header}:AUTO" in self.settings
        ):  # a value of one's own ends the automatic one
            self.values[f"{header}:AUTO"] = False
        if header == "CALC:STAT" and not value:
            self.values["CALC:NULL:OFFS"], self._waits = 0.0, False

    def _answer(self, header: str, text: str) -> str:
        if header == "READ":
            return self._read(text)
        if header == "FUNC":
            shown = self.function.replace(":DC", "") if self.short else self.function
            return f'"{shown}"'
        if header.startswith("CALC:AVER:"):
            counted = self.counted or [0.0]
            mean = sum(counted) / len(counted)
            numbers = {"MIN": min(counted), "MAX": max(counted), "AVER": mean}
            return _shown(numbers.get(header[10:], float(len(self.counted))))
        fixed = {
            "*IDN": self.identity,
            "SYST:VERS": "1991.0",
            "ROUT:TERM": "REAR" if self.rear else "FRON",
            "DATA:POIN": "+0",
        }
        if header == "SYST:ERR":
            return self.errors.popleft() if self.errors else '+0,"No error"'
        if header in fixed:
            return fixed[header]
        if header not in SETTINGS:
            raise self._refuse(-113, "Undefined header")
        value = self.values[header]
        if header == "TRIG:DEL" and self.values["TRIG:DEL:AUTO"]:
            value = self._delay()
        return _shown(self.top_ac if value == 750 else value)

    # Measuring

    def _delay(self) -> float:
        """The automatic trigger delay in remote (p. 81)."""
        function, values = self.function, self.values
        if function in ("VOLT:AC", "CURR:AC"):
            return _FILTERS[values["DET:BAND"]]
        if function in ("FREQ", "PER"):
            return 1.0
        slow = self._cycles() >= 1
        limit = values.get(f"{function}:RANG", 0) if function.endswith("RES") else 0
        if limit >= 1e6:
            return 0.1 if limit > 1e6 else 0.015 if slow else 0.01
        return 0.0015 if slow else 0.001

    def _cycles(self) -> float:
        return self.values.get(f"{self.function.removesuffix(':RAT')}:NPLC", 10.0)

    def _takes(self) -> float:
        """The time of one measurement in remote (pp. 59, 81 and 217)."""
        function, values = self.function, self.values
        if function in ("VOLT:AC", "CURR:AC", "FREQ", "PER"):
            own = values.get(f"{function}:APER", 0.0)
        else:
            zeroed = values["ZERO:AUTO"] or function == "VOLT:DC:RAT"  # p. 59
            each = 4 if function == "FRES" else 2 if zeroed else 1
            own = each * self._cycles() / 50
        return own + (self._delay() if values["TRIG:DEL:AUTO"] else values["TRIG:DEL"])

    def _read(self, text: str) -> str:
        if self.current:
            self.touched.append(text)
        values = self.values
        if values["TRIG:SOUR"] == "BUS":
            raise self._refuse(-214, "Trigger deadlock")
        count = values["TRIG:COUN"] * values["SAMP:COUN"]
        ends = values["TRIG:SOUR"] == "IMM" and count < OVERLOAD
        start = max(self._now(), self._busy_until)
        self._busy_until = start + count * self._takes() if ends else math.inf
        readings = [self._measure() for _ in range(int(min(count, 1000)))]
        return ",".join(_shown(float(r)) for r in readings)

    def _measure(self) -> float:
        value, values = self.signal[self.function], self.values
        if (most := {"CONT": 1200, "DIOD": 1.2}.get(self.function)) is not None:
            return OVERLOAD if value > most else value
        if self.function not in ("FREQ", "PER"):
            group = self.function.removesuffix(":RAT")
            ranges = SETTINGS[f"{group}:RANG"][1]
            # 20% over the top, but not in the highest of volts and amps (pp. 217, 219).
            reach = {r: r * 1.2 for r in ranges}
            if not group.endswith("RES"):
                reach[ranges[-1]] = ranges[-1]
            if values[f"{group}:RANG:AUTO"]:
                fits = (r for r in ranges if abs(value) <= reach[r])
                values[f"{group}:RANG"] = next(fits, ranges[-1])
            if abs(value) > reach[values[f"{group}:RANG"]]:
                return OVERLOAD
        return self._math(value) if values["CALC:STAT"] else value

    def _math(self, value: float) -> float:
        kind, values = self.values["CALC:FUNC"], self.values
        if kind == "AVER":
            self.counted.append(value)
        if kind in ("AVER", "LIM"):
            return value
        if kind != "NULL":
            watts = max(value**2, 1e-30) / values["CALC:DBM:REF"]
            value = 10 * math.log10(watts / 1e-3)
        if kind == "DBM":
            return value
        register = "CALC:NULL:OFFS" if kind == "NULL" else "CALC:DB:REF"
        if self._waits and values[register] == 0:
            values[register] = value
        self._waits = False
        return value - values[register]


class SimLine34401A(Sim34401A):
    """The same on RS-232. ``noise`` is what each opening of the port leaves in the error
    list, and ``deaf`` how many of the next lines it doesn't hear."""

    by_bus = False
    ends = "\r\n"  # p. 159
    hears_at, after_setting_s = b"\n", _SETTING_S

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        line_settings: LineSettings | None = None,
    ) -> None:
        super().__init__(clock)
        self.line_settings = line_settings  # None takes any
        self.gone = False
        self.noise: list[tuple[int, str]] = []
        self.deaf = 0
        self._sent = b""
        self._line_free = self._deaf_until = 0.0

    def port_opened(self, now: float) -> None:
        for code, words in self.noise:
            self._error(code, words)

    def line_settings_match(self, settings: LineSettings) -> bool:
        return self.line_settings in (None, settings)

    def output(self, now: float, settings: LineSettings) -> bytes:
        while self._out and self._out[0][1] <= now:
            self._sent += self._out.popleft()[0]
        sent, self._sent = self._sent, b""
        return sent

    def receive_bytes(self, data: bytes, now: float) -> None:
        if self._out and self._out[0][1] <= now:  # it's out already
            self._sent += self._out.popleft()[0]
        baud = self.line_settings.baud if self.line_settings else 9600
        starts = max(self._line_free, now)
        self._line_free = starts + 11 * len(data) / baud
        self._message += data
        while self.hears_at in self._message:
            line, _, self._message = self._message.partition(self.hears_at)
            text = line.decode("latin-1").removesuffix("\r")
            if self.deaf or starts < self._deaf_until:
                self.received.append(text)  # and lost
                if self.deaf:
                    self.deaf -= 1
                else:
                    self._error(-410, "Query INTERRUPTED")
            else:
                self._handle(text)
                if not text.partition(" ")[0].endswith("?"):
                    self._deaf_until = self._line_free + self.after_setting_s

    def _now(self) -> float:
        return self._line_free

    def _handle(self, text: str) -> None:
        header = _header(text.partition(" ")[0].removesuffix("?"))
        if self.remote or header in ("*IDN", "SYST:REM", "SYST:LOC"):
            super()._handle(text)
            return
        self.received.append(text)
        if header == "READ":
            self._error(550, "Command not allowed in local")

    def _read(self, text: str) -> str:
        readings = super()._read(text)
        value, math = self.signal[self.function], self.values["CALC:FUNC"]
        beeps = {"CONT": value < 10, "DIOD": 0.3 <= value <= 0.8}.get(
            self.function, self.values["CALC:STAT"] and math in ("AVER", "LIM")
        )
        if beeps:
            self._deaf_until = self._busy_until + _BEEP_S
        return readings

    def _set(self, header: str, argument: str, text: str) -> None:
        if header not in ("SYST:LOC", "SYST:REM"):
            super()._set(header, argument, text)
            return
        was, self.remote = self.remote, header == "SYST:REM"
        if self.current and was and not self.remote:  # the panel measures again
            self.touched.append(text)


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the meter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim34401A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
