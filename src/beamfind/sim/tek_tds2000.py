"""A Tektronix TDS1000B, TDS2000B, TDS1000C-EDU, TDS2000C, TBS1000 or TBS1000B over USB,
simulated from its manuals alone.

The programmer manual (077-0444-03, "PM") says what the commands do. Where it's silent, this
does what the bench's TDS 784C did, or the thing that's harder for a driver. ``SIM_ASSUMPTIONS``
(``tests/sim/assumptions/tek_tds2000.txt``) lists each, with its page.

``SimTDS2000`` is a ``SimTekTDS`` with other settings, records of 2,500 points and a USB plug.
"""

import errno
import math
import re
import struct
from collections.abc import Callable, Mapping
from typing import ClassVar

import numpy as np

from beamfind.sim._tek_mso2000_wire import Refused
from beamfind.sim.tek_mso2000 import Signal
from beamfind.sim.tek_tds import (
    ACTIONS,
    CHANNELS,
    CODES,
    EVENTS,
    SWITCH,
    Record,
    SimTekTDS,
    _Run,
)
from beamfind.sim.tek_tds import Setting as TDSSetting

FIRMWARE = "CF:91.1CT FV:v22.11"
POINTS = 2500
DIVISIONS = 10
SCALES = tuple(
    m * 10.0**p
    for p in range(-9, 2)
    for m in (1, 2.5, 5)
    if 2.4e-9 <= m * 10.0**p <= 50
)
SCAN_FROM_S = 0.1  # a division, in Auto
STILL_BUSY_S = 0.3  # BUSY? after a Single has stopped
MODE_NAMES = {"SAMPLE": "Sample", "AVERAGE": "Average", "PEAKDETECT": "Peak Detect"}


def _nr3(value: float) -> str:
    """A number as the manual's examples have it, such as 5.0E-4."""
    mantissa, _, power = f"{value:.8E}".partition("E")
    digits = mantissa.rstrip("0")
    return f"{digits}{'0' if digits.endswith('.') else ''}E{int(power)}"


class Setting(TDSSetting):
    def show(self, value: str | float) -> str:
        if self.words or self.whole:
            return super().show(value)
        return _nr3(float(value))


_CHANNEL = {
    "PRObe": Setting("", 10, low=1, high=1000, whole=True),
    "CURRENTPRObe": Setting("", 10.0, low=0.2, high=1000),
    "SCAle": Setting("", 1.0, low=2e-3, high=5e3),
    "POSition": Setting("", 0.0, low=-1000, high=1000),
    "COUPling": Setting("", "DC", ("AC", "DC", "GND")),
    "BANdwidth": Setting("", "OFF", ("ON", "OFF")),  # and so it answers with the word
    "INVert": Setting("", "OFF", ("ON", "OFF")),
    "YUNit": Setting("", '"V"', ('"V"', '"A"')),
}
# In the order of the manual's factory setup (PM p. B-1).
SETTINGS: dict[str, Setting] = {
    s.pattern: s
    for s in (
        Setting("HEADer", "ON", SWITCH),
        Setting("VERBose", "ON", SWITCH),
        Setting(
            "DATa:ENCdg",
            "RIBINARY",
            ("RIBinary", "RPBinary", "ASCIi", "SRIbinary", "SRPbinary"),
        ),
        Setting("DATa:SOUrce", "CH1", (*CHANNELS, "MATH")),
        Setting("DATa:STARt", 1, low=1, high=POINTS, whole=True),
        Setting("DATa:STOP", POINTS, low=1, high=POINTS, whole=True),
        Setting("DATa:WIDth", 1, low=1, high=2, whole=True),
        Setting("LOCk", "NONE", ("NONe", "ALL")),
        Setting("DISplay:FORMat", "YT", ("YT", "XY")),
        Setting("DISplay:STYle", "VECTORS", ("DOTs", "VECtors")),
        Setting("ACQuire:MODe", "SAMPLE", ("SAMple", "AVErage", "PEAKdetect")),
        Setting("ACQuire:NUMAVg", 16, low=4, high=128, whole=True),
        Setting("ACQuire:STOPAfter", "RUNSTOP", ("RUNSTop", "SEQuence")),
        *(
            Setting(f"{ch}:{name}", s.default, s.words, s.low, s.high, s.whole)
            for ch in CHANNELS
            for name, s in _CHANNEL.items()
        ),
        Setting("HORizontal:VIEW", "MAIN", ("MAIn", "WINDOW", "ZONE")),
        Setting("HORizontal:MAIn:SCAle", 5e-4, low=1e-9, high=50),
        Setting("HORizontal:MAIn:POSition", 0.0, low=-1e3, high=250),
        Setting("HORizontal:DELay:SCAle", 5e-5, low=1e-9, high=50),
        Setting("HORizontal:DELay:POSition", 0.0, low=-1e3, high=250),
        Setting("TRIGger:MAIn:MODe", "AUTO", ("AUTO", "NORMal")),
        Setting("TRIGger:MAIn:TYPe", "EDGE", ("EDGE", "VIDeo", "PULse")),
        Setting("TRIGger:MAIn:HOLDOff:VALue", 5e-7, low=5e-7, high=10),
        Setting(
            "TRIGger:MAIn:EDGE:SOUrce", "CH1", (*CHANNELS, "EXT", "EXT5", "ACLINE")
        ),
        Setting(
            "TRIGger:MAIn:EDGE:COUPling",
            "DC",
            ("AC", "DC", "HFRej", "LFRej", "NOISErej"),
        ),
        Setting("TRIGger:MAIn:EDGE:SLOpe", "RISE", ("FALL", "RISe")),
        Setting("TRIGger:MAIn:PULse:SOUrce", "CH1", (*CHANNELS, "EXT", "EXT5")),
        Setting(
            "TRIGger:MAIn:PULse:WIDth:POLarity", "POSITIVE", ("POSITIVe", "NEGAtive")
        ),
        Setting(
            "TRIGger:MAIn:PULse:WIDth:WHEN",
            "EQUAL",
            ("EQual", "NOTEqual", "INside", "OUTside"),
        ),
        Setting("TRIGger:MAIn:PULse:WIDth:WIDth", 1e-3, low=33e-9, high=10),
        Setting("TRIGger:MAIn:LEVel", 0.0, low=-1e5, high=1e5),
        *(
            Setting(f"SELect:{ch}", "ON" if ch == "CH1" else "OFF", SWITCH)
            for ch in (*CHANNELS, "MATH")
        ),
        Setting(
            "HARDCopy:FORMat",
            "JPEG",
            (
                *("BMP", "BUBBLEJet", "DESKJet", "DPU3445", "DPU411", "DPU412"),
                *("EPSC60", "EPSC80", "EPSIMAGE", "EPSOn", "INTERLEAF", "JPEG"),
                *("LASERJet", "PCX", "RLE", "THINkjet", "TIFF"),
            ),
        ),
        Setting("HARDCopy:PORT", "USB", ("USB",)),
        Setting("HARDCopy:LAYout", "LANDSCAPE", ("LANdscape", "PORTRait")),
    )
}
_NOT_HERE = ("*OPT", "*PUD", "APPMenu:TITLe")
_ACTIONS = {
    name: method
    for name, method in ACTIONS.items()
    if name not in _NOT_HERE and "PROBE" not in name
} | {"HORizontal:RECOrdlength": "_record_length"}


class _Recorded(Record):
    """A record of 2,500 points whose middle is ``HORizontal:MAIn:POSition`` after the
    trigger."""

    @property
    def scanned(self) -> bool:
        return (
            self.settings["TRIGger:MAIn:MODe"] == "AUTO"
            and float(self.settings["HORizontal:MAIn:SCAle"]) >= SCAN_FROM_S
        )

    @property
    def step_s(self) -> float:
        scale = self.settings["HORizontal:MAIn:SCAle"]
        assert isinstance(scale, float)
        return scale * DIVISIONS / POINTS

    def times(self) -> np.ndarray:
        middle = self.settings["HORizontal:MAIn:POSition"]
        assert isinstance(middle, int | float)
        first = middle - self.step_s * POINTS / 2
        return self.fine_s + first + self.step_s * np.arange(POINTS)


class SimTDS2000(SimTekTDS):
    """The scope, and the simulated kernel driver's device."""

    table: ClassVar[Mapping[str, Setting]] = SETTINGS
    actions: ClassVar[Mapping[str, str]] = _ACTIONS
    record = _Recorded

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        model: str = "TDS 2024B",
        serial: str = "C012345",
        firmware: str = FIRMWARE,
    ) -> None:
        self.connection = 0
        self.stalled = False
        # Whether a new position sets a stopped scope's count to 0 (PM p. 2-41), and
        # whether the same one written again does too.
        self.zeroes_by: str = "change"
        self._unplugged = False
        self._busy_until = 0.0
        self.busy_s = STILL_BUSY_S
        self.unscaled = (
            False  # YMULT 0: a record whose volts it doesn't know (PM p. 2-218)
        )
        self.bare_setup = False  # SET? without a colon at its start (PM p. 2-173)
        super().__init__(clock=clock, model=model, firmware=firmware)
        self.identity = f"TEKTRONIX,{model},{serial},{firmware}"
        self.first_s, self.select_s = 0.0, 0.5
        self.inputs = CHANNELS[: 4 if model[7] == "4" else 2]
        self.signals = {ch: Signal() for ch in CHANNELS} | {
            "ACLINE": Signal("sine", 1.0, 60.0)
        }
        self._start()

    # The USB plug

    @property
    def gone(self) -> bool:
        return self._unplugged

    @gone.setter
    def gone(self, value: bool) -> None:
        with self._lock:
            if value and not self._unplugged:
                self.connection += 1
                self._reply = None
            self._unplugged = value

    def handle(self, message: bytes) -> None:
        if not self._unplugged:
            self.hear(message, True)

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        said = None if self.reply_pending() else self.say(max_len, 0)
        return None if said is None else said[1:]

    def reply_pending(self) -> bool:
        with self._lock:
            return self._reply is not None and self._ready_at > self._clock()

    def on_unanswered_read(self) -> None:
        with self._lock:
            self.events.append(420)

    def clear(self) -> bool:
        with self._lock:
            self._reply, self._message = None, b""
        return True

    def stb(self) -> int:
        raise OSError(errno.EIO, "nobody has tried READ_STB on one")

    # Acquiring

    def _number(self, name: str) -> float:
        value = self.settings[name]
        assert isinstance(value, int | float)
        return value

    @property
    def scans(self) -> bool:
        return (
            self.settings["TRIGger:MAIn:MODe"] == "AUTO"
            and self._number("HORizontal:MAIn:SCAle") >= SCAN_FROM_S
        )

    def _spans(self) -> tuple[float, float]:
        half = self._number("HORizontal:MAIn:SCAle") * DIVISIONS / 2
        middle = self._number("HORizontal:MAIn:POSition")
        return max(0.0, half - middle), max(0.0, half + middle)

    def _points(self) -> int:
        return POINTS

    def _needs(self) -> int:
        if self.settings["ACQuire:MODe"] == "AVERAGE":
            return int(self._number("ACQuire:NUMAVg"))
        return 1

    def _acquired(self, run: _Run) -> None:
        super()._acquired(run)
        if self.records[-1].scanned:
            self._count, self._late = 0, []
        if run.phase == "SAVE":
            self._busy_until = run.until + self.busy_s

    def _change(self, name: str, value: str | float) -> None:
        ch = name[:3]
        before = self.settings[name]
        if ch in CHANNELS and ch not in self.inputs:
            raise Refused(221, EVENTS[221])
        if name == "TRIGger:MAIn:LEVel" and self._source_is_line:
            raise Refused(221, EVENTS[221])
        if name in ("HORizontal:MAIn:SCAle", "HORizontal:DELay:SCAle"):
            assert isinstance(value, float)
            value = min(SCALES, key=lambda s: abs(math.log(s / value)))
        elif name == "HORizontal:MAIn:POSition":
            scale = self._number("HORizontal:MAIn:SCAle")
            most = 20e-3 if scale <= 10e-9 else 50e-3 if scale <= 1e-4 else 50.0
            value = min(max(float(value), -4 * scale), most)
            value = round(value / (scale / 25)) * (scale / 25)
        elif name.endswith("PRObe") and "CURRENT" not in name:
            # The input's scale stays, and the volts at the tip go along.
            times = float(value) / float(before)
            self.settings[f"{ch}:SCAle"] = self._number(f"{ch}:SCAle") * times
            if self.settings["TRIGger:MAIn:EDGE:SOUrce"] == ch:
                level = self._number("TRIGger:MAIn:LEVel")
                self.settings["TRIGger:MAIn:LEVel"] = level * times
        elif ch in CHANNELS and name.endswith("SCAle"):
            probe = self._number(f"{ch}:PRObe")
            value = min(max(float(value), 2e-3 * probe), 5 * probe)
        elif ch in CHANNELS and name.endswith("POSition"):
            at_input = self._number(f"{ch}:SCAle") / self._number(f"{ch}:PRObe")
            most = (2 if at_input <= 0.2 else 50) / at_input
            value = round(min(max(float(value), -most), most) * CODES) / CODES
        elif name.startswith("SELect"):
            self._slow_until = self._now() + self.select_s
        elif name == "ACQuire:NUMAVg":
            value = min((4, 16, 64, 128), key=lambda n: abs(n - float(value)))
        self.settings[name] = value
        if not name.startswith((*CHANNELS, "HORizontal", "ACQuire:", "TRIGger")):
            return
        slow = self._number("HORizontal:MAIn:SCAle") >= 10e-3
        auto = self.settings["TRIGger:MAIn:MODe"] == "AUTO"
        if ch in CHANNELS and name.endswith("POSition") and slow and auto:
            return
        average = self.settings["ACQuire:MODe"] == "AVERAGE"
        if name.endswith("STOPAfter") or (
            name.endswith(("LEVel", "HOLDOff:VALue")) and not average
        ):
            return
        if self._run is not None:
            self._start()
        elif self.zeroes_by == "write" or (
            self.zeroes_by == "change" and value != before
        ):
            self._count, self._late = 0, []

    @property
    def _source_is_line(self) -> bool:
        return self.settings["TRIGger:MAIn:EDGE:SOUrce"] == "ACLINE"

    # Answers

    def _unit(self, words: list[str], value: str, *, query: bool) -> bytes | None:
        # A TBS1000B has no window (PM pp. 2-110 to 2-114).
        if self.model.startswith("TBS") and self.model[8:9] == "B":
            head = ":".join(words)
            if head.startswith(("HOR:DEL", "HORIZONTAL:DEL")) or head.endswith("VIEW"):
                raise Refused(113, EVENTS[113])
        return super()._unit(words, value, query=query)

    def _set(self, *_: object) -> str:
        """A probe's ratio reads like 1.0E1 here (PM p. B-1)."""
        text = re.sub(
            r"\bPROBE (\d+)", lambda m: f"PROBE {_nr3(float(m[1]))}", super()._set()
        )
        return text.removeprefix(":") if self.bare_setup else text

    def _record_length(self, *_: object) -> str:
        return str(POINTS)

    def _busy(self, *_: object) -> str:
        waits = self._run is not None and self._run.single
        return "1" if waits or self._now() < self._busy_until else "0"

    def _numacq(self, *_: object) -> str:
        return "0" if self.scans and self._run is not None else str(self._count)

    def _trigger_state(self, *_: object) -> str:
        if self.scans and self._run is not None:
            return "SCAN"
        return super()._trigger_state()

    def _level(self, *_: object) -> str:
        return _nr3(0.0 if self._source_is_line else self._number("TRIGger:MAIn:LEVel"))

    def _preamble(self) -> list[tuple[str, str]]:
        width = int(self._number("DATa:WIDth"))
        fields = [
            ("BYT_NR", str(width)),
            ("BIT_NR", str(8 * width)),
            ("ENCDG", "BIN"),
            ("BN_FMT", "RI"),
            ("BYT_OR", "LSB" if self._swapped else "MSB"),
        ]
        if (found := self._source()) is None:
            self.events.append(2244)
            return fields
        ch, record = found
        made = record.settings
        scale, position = float(made[f"{ch}:SCAle"]), float(made[f"{ch}:POSition"])
        finer = 256 if width == 2 else 1
        first, last = self._part(record)
        peak = made["ACQuire:MODe"] == "PEAKDETECT"
        about = (
            f"{ch.capitalize()}, {made[f'{ch}:COUPling']} coupling, {_nr3(scale)} V/div,"
            f" {_nr3(float(made['HORizontal:MAIn:SCAle']))} s/div, {POINTS} points,"
            f" {MODE_NAMES[str(made['ACQuire:MODe'])]} mode"
        )
        volts = made[f"{ch}:YUNit"] == '"V"'
        return [
            *fields,
            ("NR_PT", str(last - first + 1)),
            ("WFID", f'"{about}"'),
            ("PT_FMT", "ENV" if peak else "Y"),
            ("XINCR", _nr3(record.step_s)),
            ("PT_OFF", "0"),
            ("XZERO", _nr3(float(record.times()[0]))),
            ("XUNIT", '"s"'),
            ("YMULT", _nr3(0.0 if self.unscaled else scale / CODES / finer)),
            ("YZERO", _nr3(0.0)),
            ("YOFF", _nr3(position * CODES * finer)),
            ("YUNIT", '"Volts"' if volts else '"A"'),
        ]

    def _source(self) -> tuple[str, Record] | None:
        """While BUSY? is 1, the record before is still what a transfer sends."""
        found = super()._source()
        if found and self._run is None and self._busy() == "1":
            return found[0], self.records[-2:][0]
        return found

    def _curve(self, name: str, value: str, query: bool) -> bytes | None:
        if query and self._source() is None:
            self.events += [2244, 420]
            return None
        return super()._curve(name, value, query)

    @staticmethod
    def codes(record: Record, ch: str) -> np.ndarray:
        """A channel's samples as 16-bit codes, whose low byte is always 0. A channel that
        was off in the record has the lowest code, as on the bench's TDS 784C."""
        if ch not in record.channels:
            return np.full(record.points, -32768, dtype=np.int32)
        made, signal = record.settings, record.signals[ch]
        volts = np.zeros(record.points)
        if signal.kind == "sine":
            at = record.at + record.times()
            volts = signal.amplitude_v * np.sin(2 * math.pi * signal.freq_hz * at)
        elif signal.kind == "dc":
            volts = np.full(record.points, signal.amplitude_v)
        if made[f"{ch}:INVert"] == "ON":
            volts = -volts
        divisions = volts / float(made[f"{ch}:SCAle"]) + float(made[f"{ch}:POSition"])
        codes = np.rint(divisions * CODES)
        if record.scanned:  # a division of it isn't valid
            codes[1000:1250] = 0
        return (np.clip(codes, -128, 127) * 256).astype(np.int32)

    def _hardcopy(self, _name: str, value: str, query: bool) -> bytes:
        if query or value.upper() not in ("START", "STAR"):
            raise Refused(224, EVENTS[224])
        if self.settings["HARDCopy:FORMat"] != "BMP":
            return b"\xff\xd8\xff\xe1 Exif"
        self._takes = 3.0
        wide, high = 320, 240
        size = 54 + 1024 + wide * high
        head = struct.pack("<2sIHHI", b"BM", size, 0, 0, 54 + 1024)
        head += struct.pack("<IiiHHIIiiII", 40, wide, high, 1, 8, 0, 0, 0, 0, 0, 0)
        colors = b"".join(bytes((n, n // 2, 255 - n, 0)) for n in range(256))
        return head + colors + bytes(n % 256 for n in range(wide)) * high
