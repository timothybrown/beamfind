"""Keysight's 34461A multimeter and its three sisters, simulated from their manual alone.

The manual is the Truevolt Series Operating and Service Guide (34460-90901, Edition 13).
Nobody has checked any of this on a bench. Where the manual is silent, the guess is the
one that's harder for a driver. ``SIM_ASSUMPTIONS`` is the list of them, in
``tests/sim/assumptions/keysight34461a.txt``.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any, ClassVar

MAKER = "Keysight Technologies"
OVERLOAD, NO_DATA = 9.9e37, 9.91e37
_VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)
_OHMS = tuple(10.0**n for n in range(2, 9))
_AMPS = (1e-4, 1e-3, 1e-2, 0.1, 1.0, 3.0)
_SPEEDS = (0.02, 0.2, 1.0, 10.0, 100.0)
_SWITCH = (False, True)


def _group(name: str, ranges: tuple[float, ...], start: float, *, speed: bool) -> dict:
    more = {f"{name}:NPLC": (10.0, _SPEEDS)} if speed else {}
    return {
        f"{name}:RANG": (start, ranges),
        f"{name}:RANG:AUTO": (True, _SWITCH),
    } | more


def _null(name: str) -> dict:
    return {
        f"{name}:NULL": (False, _SWITCH),
        f"{name}:NULL:VAL": (0.0, (-1e15, 1e15)),
        f"{name}:NULL:VAL:AUTO": (False, _SWITCH),
    }


# Each setting by its shortest header: the value it leaves the factory with, and what it
# takes: these values, or for a pair of numbers anything between them.
SETTINGS: dict[str, tuple[Any, tuple]] = {
    **_group("VOLT", _VOLTS, 1000.0, speed=True),
    **_group("VOLT:AC", _VOLTS, 10.0, speed=False),
    **_group("RES", _OHMS, 1000.0, speed=True),
    **_group("FREQ:VOLT", _VOLTS, 10.0, speed=False),
    **_group("CURR", _AMPS, 1.0, speed=True),
    **_group("CURR:AC", _AMPS, 1.0, speed=False),
    **{
        key: value
        for name in ("VOLT", "VOLT:AC", "RES", "FREQ", "PER", "TEMP", "CURR", "CURR:AC")
        for key, value in _null(name).items()
    },
    "CURR:TERM": (3, (3, 10, None)),
    "CURR:AC:TERM": (3, (3, 10, None)),
    "CURR:AC:BAND": (20.0, (3.0, 20.0, 200.0)),
    "VOLT:AC:BAND": (20.0, (3.0, 20.0, 200.0)),
    "VOLT:IMP:AUTO": (False, _SWITCH),
    "FREQ:APER": (0.1, (0.01, 0.1, 1.0)),
    "FREQ:RANG:LOW": (20.0, (3.0, 20.0, 200.0)),
    "UNIT:TEMP": ("C", ("C", "F", "K")),
    "CALC:SCAL": (False, _SWITCH),
    "CALC:SCAL:FUNC": ("DBM", ("DB", "DBM")),
    "CALC:SCAL:REF:AUTO": (True, _SWITCH),
    "CALC:SCAL:DB:REF": (0.0, (-200.0, 200.0)),
    "TRIG:SOUR": ("IMM", ("IMM", "EXT", "BUS")),
    "TRIG:COUN": (1.0, (1.0, 1e6)),
    "TRIG:DEL": (1.0, (0.0, 3600.0)),
    "TRIG:DEL:AUTO": (True, _SWITCH),
    "SAMP:COUN": (1, (1, 1000000)),
    "OUTP:TRIG:SLOP": ("NEG", ("NEG", "POS")),
}
# What 4-wire ohms and period share with 2-wire ohms and frequency.
_SHARED = {
    "FRES:": "RES:",
    "PER:VOLT:": "FREQ:VOLT:",
    "PER:APER": "FREQ:APER",
    "PER:RANG": "FREQ:RANG",
}
# Where each function keeps its range and speed, and its null.
_KEEPS = {
    "VOLT": ("VOLT", "VOLT"),
    "VOLT:AC": ("VOLT:AC", "VOLT:AC"),
    "VOLT:RAT": ("VOLT", None),
    "RES": ("RES", "RES"),
    "FRES": ("RES", "RES"),
    "FREQ": ("FREQ:VOLT", "FREQ"),
    "PER": ("FREQ:VOLT", "PER"),
    "TEMP": (None, "TEMP"),
    "CONT": (None, None),
    "DIOD": (None, None),
    "CURR": ("CURR", "CURR"),
    "CURR:AC": ("CURR:AC", "CURR:AC"),
}
# The automatic trigger delay in seconds at 0.02, at 0.2, and from 1 power line cycle on, by
# the highest range that it's for (pp. 454 and 455).
_DELAYS: dict[str, dict[float, tuple[float, float, float]]] = {
    "VOLT": {1e3: (100e-6, 130e-6, 160e-6)},
    "CURR": {3.0: (1e-3, 1e-3, 1.5e-3)},
    "RES": {
        1e2: (80e-6, 100e-6, 130e-6),
        1e3: (110e-6, 130e-6, 160e-6),
        1e4: (130e-6, 160e-6, 190e-6),
        1e5: (540e-6, 670e-6, 800e-6),
        1e6: (5e-3, 6e-3, 7.5e-3),
        1e9: (60e-3, 70e-3, 84e-3),
    },
    "FRES": {
        1e5: (1e-3, 1e-3, 1.5e-3),
        1e6: (10e-3, 10e-3, 15e-3),
        1e9: (100e-3, 100e-3, 100e-3),
    },
}
_AC_DELAYS = {3.0: 2.5, 20.0: 0.625, 200.0: 0.025}  # by the filter (p. 455)
UNITS = {
    "VOLT": "VDC",
    "VOLT:AC": "VAC",
    "RES": "OHM",
    "FRES": "OHM",
    "CONT": "OHM",
    "DIOD": "VDC",
    "FREQ": "HZ",
    "PER": "SEC",
    "CURR": "ADC",
    "CURR:AC": "AAC",
}


def _settings_of(model: str) -> dict[str, tuple[Any, tuple]]:
    """A 34460A has no 10 A jack to choose (p. 322). The two bigger ones have more ranges,
    one more speed, a shorter gate and two more kinds of scaling."""
    if model == "34460A":
        return {k: v for k, v in SETTINGS.items() if not k.endswith(":TERM")}
    if model == "34461A":
        return SETTINGS
    speeds = (10.0, (_SPEEDS[0], 0.06, *_SPEEDS[1:]))
    return SETTINGS | {
        **_null("CAP"),
        "CURR:RANG": (1.0, (1e-6, 1e-5, *_AMPS)),
        "RES:RANG": (1000.0, (*_OHMS, 1e9)),
        "FREQ:APER": (0.1, (0.001, 0.01, 0.1, 1.0)),
        "CALC:SCAL:FUNC": ("DBM", ("DB", "DBM", "PCT", "SCAL")),
        **{f"{name}:NPLC": speeds for name in ("VOLT", "RES", "CURR")},
    }


class _Refused(Exception):
    pass


def _short(word: str) -> str:
    """SCPI's short form: four letters, or three if the fourth is a vowel."""
    word = word.upper()
    if len(word) <= 4:
        return word
    return word[:3] if word[3] in "AEIOU" else word[:4]


def _header(text: str, shared: Mapping[str, str] = _SHARED) -> str:
    """The shortest spelling of a header, with each optional node left out."""
    if text.startswith("*"):
        return text.upper()
    words = [_short(word) for word in text.lstrip(":").split(":")]
    if words[0] == "SENS":
        words = words[1:]
    if words[-1] in ("STAT", "ON", "NEXT") and len(words) > 1:
        words.pop()
    if words[0] in ("VOLT", "CURR") and "DC" in words:
        words.remove("DC")
    header = ":".join(words)
    for other, name in shared.items():
        if header.startswith(other):
            return header.replace(other, name, 1)
    return header


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int):
        return f"{value:+d}"
    return f"{value:+.8E}" if isinstance(value, float) else value


class Sim34461A:
    """``signal`` is what the terminals give in each function, by its name in
    ``FUNC?``. ``rear`` is the Front/Rear switch, and ``running`` says whether the
    panel measures by itself while it's local. ``garbled`` replaces the reply to a
    header, and ``lost`` is a header whose next reply never comes."""

    # What a meter that took over its commands has otherwise.
    settings: Mapping[str, tuple[Any, tuple]] = SETTINGS
    keeps: Mapping[str, tuple[str | None, str | None]] = _KEEPS
    shared: ClassVar[Mapping[str, str]] = _SHARED
    units: Mapping[str, str] = UNITS

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        serial: str = "1234567",
        *,
        model: str = "34461A",
    ) -> None:
        self.clock = clock
        self.identity = f"{MAKER},{model},{serial},A.03.03-03.15-03.03-00.52-04-01"
        if model != "34461A":
            self.settings = _settings_of(model)
        if model in ("34465A", "34470A"):
            self.keeps = _KEEPS | {"CAP": (None, "CAP")}
            self.units = UNITS | {"CAP": "F"}
        self.values: dict[str, Any] = {
            k: start for k, (start, _) in self.settings.items()
        }
        self.function = "VOLT"
        self.signal: dict[str, float] = dict.fromkeys(self.keeps, 0.0)
        self.rear, self.running = False, True
        self.lead = 3  # the amps jack that a current comes in by, at the side in use
        self.remote = False
        self.last: float | None = None
        self.errors: deque[str] = deque()
        self.received: list[str] = []
        self.pulses = 0  # on the VM Comp connector
        self.garbled: dict[str, str] = {}
        self.lost: str | None = None
        self.stalled = False
        self.connection = 0
        self._gone = False
        self._out: deque[tuple[bytes, float]] = deque()
        self._lock = threading.RLock()

    # The panel and the power switch

    def local(self) -> None:
        """The Local key. Going back to local clears the stored readings."""
        if self.remote:
            self.remote, self.last = False, None

    def panel(self, **values: Any) -> None:
        """Somebody presses Local, then changes settings: ``function``, or a header
        with ``_`` for each colon."""
        self.local()
        for name, value in values.items():
            if name == "function":
                self._select(value)
            else:
                self.values[name.replace("_", ":")] = value

    def power_cycle(self) -> None:
        """From the factory it comes back with the settings it had."""
        self.connection += 1
        self.remote, self.last = False, None
        self.errors.clear()
        self._out.clear()

    # The link, as ``SimDevice`` declares it

    @property
    def gone(self) -> bool:
        return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        if value and not self._gone:
            self.connection += 1
            self._out.clear()
        self._gone = value

    def handle(self, message: bytes) -> None:
        with self._lock:
            text = message.decode("ascii").removesuffix("\n")
            self.received.append(text)
            if not self.remote:
                self.remote = True
                if self.running:
                    self.last = self._measure()
            if self._out:
                self._out.clear()
                self._error(-410, "Query INTERRUPTED")
            typed, _, argument = text.partition(" ")
            header = _header(typed.removesuffix("?"), self.shared)
            asks = typed.endswith("?")
            try:
                if not asks:
                    self._set(header, argument, text)
                    return
                reply, wait = self._answer(header, text)
            except _Refused:
                return
            if self.lost == header:
                self.lost = None
            elif wait < math.inf:
                reply = self.garbled.get(header, reply)
                self._out.append((f"{reply}\n".encode(), self.clock() + wait))

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            if not self._out or self._out[0][1] > self.clock():
                return None
            data, ready = self._out.popleft()
            if len(data) > max_len:
                self._out.appendleft((data[max_len:], ready))
            return data[:max_len], len(data) <= max_len

    def reply_pending(self) -> bool:
        with self._lock:
            return bool(self._out) and self._out[0][1] > self.clock()

    def on_unanswered_read(self) -> None:
        pass

    def clear(self) -> None:
        with self._lock:
            self._out.clear()

    def stb(self) -> int:
        with self._lock:
            return 16 if self._out and not self.reply_pending() else 0

    # The commands

    def _error(self, code: int, words: str) -> None:
        if len(self.errors) >= 20:
            self.errors[-1] = '-350,"Queue overflow"'
        else:
            self.errors.append(f'{code},"{words}"')

    def _refuse(self, code: int, words: str) -> _Refused:
        self._error(code, words)
        return _Refused()

    def _select(self, function: str) -> None:
        if function != self.function:
            self.values |= {"CALC:SCAL": False, "CALC:SCAL:REF:AUTO": True}
            self.function, self.last = function, None

    def _set(self, header: str, argument: str, text: str) -> None:
        if header == "SYST:LOC":
            self.local()
        elif header == "FUNC":
            name = _header(argument.strip("\"'"), self.shared)
            if name not in self.keeps or argument[:1] not in ("'", '"'):
                raise self._refuse(-224, "Illegal parameter value")
            self._select(name)
        elif header not in self.settings:
            raise self._refuse(-113, "Undefined header")
        else:
            self._store(header, argument.strip())

    def _store(self, header: str, argument: str) -> None:
        takes = self.settings[header][1]
        if header == "TRIG:COUN" and _short(argument) == "INF":
            value: Any = OVERLOAD
        elif takes == _SWITCH:
            words = {"ON": True, "1": True, "OFF": False, "0": False}
            value = words.get(argument.upper())
        elif isinstance(takes[0], str):
            value = _short(argument) if _short(argument) in takes else None
        else:
            value = self._number(argument, takes)
        if value is None:
            raise self._refuse(-224, "Illegal parameter value")
        self.values[header] = value
        # A value of one's own ends the automatic choice, and null begins with one.
        if f"{header}:AUTO" in self.settings:
            self.values[f"{header}:AUTO"] = False
        if header.endswith(":NULL") and value:
            self.values[f"{header}:VAL:AUTO"] = True
        if header == "CALC:SCAL" and value:
            self.values["CALC:SCAL:REF:AUTO"] = True
        self.last = None

    def _number(self, argument: str, takes: tuple) -> float | None:
        try:
            value = float(argument)
        except ValueError:
            return None
        if len(takes) == 2:
            low, high = takes
            if not low <= value <= high:
                raise self._refuse(-222, "Data out of range")
            return type(low)(value)
        steps = [step for step in takes if step is not None]
        if value > steps[-1] * 1.2:
            raise self._refuse(-222, "Data out of range")
        return next((s for s in steps if value <= s * (1 + 1e-9)), steps[-1])

    def _answer(self, header: str, text: str) -> tuple[str, float]:
        """The reply, and how long it takes. Without end is never."""
        if header == "READ":
            return self._read(text)
        if header == "*IDN":
            return self.identity, 0
        if header == "FUNC":
            return f'"{self.function}"', 0
        if header == "ROUT:TERM":
            return "REAR" if self.rear else "FRON", 0
        if header == "SYST:ERR":
            return self.errors.popleft() if self.errors else '+0,"No error"', 0
        if header == "SYST:LFR":
            return "+50", 0
        if header == "DATA:POIN":
            return f"{int(self.last is not None):+d}", 0
        if header == "DATA:LAST":
            units = self.units | {"TEMP": self.values["UNIT:TEMP"]}
            unit = units.get(self.function, "")
            value = NO_DATA if self.last is None else self.last
            return f"{_shown(float(value))} {unit}".strip(), 0
        if header not in self.settings:
            raise self._refuse(-113, "Undefined header")
        if header == "TRIG:DEL" and self.values["TRIG:DEL:AUTO"]:
            return _shown(self._delay()), 0
        return _shown(self.values[header]), 0

    def _delay(self) -> float:
        """The automatic trigger delay (pp. 454 to 456)."""
        if self.function == "VOLT:AC":
            return _AC_DELAYS[self.values["VOLT:AC:BAND"]]
        name = "VOLT" if self.function == "VOLT:RAT" else self.function
        if name not in _DELAYS:  # AC current has a filter of its own, 20 Hz here
            return {"FREQ": 1.0, "PER": 1.0, "CURR:AC": 0.25}.get(name, 0.0)
        group = self.keeps[name][0]
        limit, cycles = self.values[f"{group}:RANG"], self.values[f"{group}:NPLC"]
        column = 2 if cycles >= 1 else 1 if cycles >= 0.06 else 0
        return next(d[column] for top, d in _DELAYS[name].items() if limit <= top)

    # Measuring

    def _measure(self) -> float:
        """One reading, with the range, null and scaling it's given with."""
        value = self.signal[self.function]
        group, null = self.keeps[self.function]
        self.pulses += 1
        if self.function == "DIOD":
            return OVERLOAD if value > 5.05 else value
        if self.values.get(f"{group}:TERM", self.lead) != self.lead:
            value = 0.0
        if self.values.get(f"{group}:TERM") == 10:
            if abs(value) > 12:
                return OVERLOAD
        elif group is not None and self.function not in ("FREQ", "PER"):
            ranges = self.settings[f"{group}:RANG"][1]
            if self.values[f"{group}:RANG:AUTO"]:
                fits = (r for r in ranges if abs(value) <= 1.2 * r)
                self.values[f"{group}:RANG"] = next(fits, ranges[-1])
            if abs(value) > 1.2 * self.values[f"{group}:RANG"]:
                return OVERLOAD
        if null is not None and self.values[f"{null}:NULL"]:
            if self.values[f"{null}:NULL:VAL:AUTO"]:
                self.values |= {
                    f"{null}:NULL:VAL": value,
                    f"{null}:NULL:VAL:AUTO": False,
                }
            value -= self.values[f"{null}:NULL:VAL"]
        if self.values["CALC:SCAL"]:
            return self._scaled(value)
        return value

    def _scaled(self, value: float) -> float:
        if value == 0:
            return -OVERLOAD
        level = 10 * math.log10(value**2 / 600 / 1e-3)
        if self.values["CALC:SCAL:FUNC"] == "DBM":
            return level
        if self.values["CALC:SCAL:REF:AUTO"]:
            self.values |= {"CALC:SCAL:DB:REF": level, "CALC:SCAL:REF:AUTO": False}
        return level - self.values["CALC:SCAL:DB:REF"]

    def _read(self, text: str) -> tuple[str, float]:
        self.last = None
        values = self.values
        if values["TRIG:SOUR"] != "IMM" or values["TRIG:COUN"] == OVERLOAD:
            return "", math.inf
        count = int(values["TRIG:COUN"]) * values["SAMP:COUN"]
        group = self.keeps[self.function][0]
        cycles = values.get(f"{group}:NPLC", 0.0)
        each = 2 * cycles / 50 + (0 if values["TRIG:DEL:AUTO"] else values["TRIG:DEL"])
        readings = [self._measure() for _ in range(min(count, 1000))]
        self.last = readings[-1]
        return ",".join(_shown(float(r)) for r in readings), count * each
