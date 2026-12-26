"""A Tektronix TDS 540C, 754C or 784C on a GPIB bus, simulated.

It answers as the bench's TDS 784C did on 2026-12-25 (firmware v5.0e), and as its programmer
manual says (070-9876-00) where nobody has looked. What is which, and what's a guess, is in
``SIM_ASSUMPTIONS`` (``tests/sim/assumptions/tek_tds.txt``).

An old record looks like a new one here, as on the real scope. So every acquisition has a
number and the settings that it was made with (``Record``), for tests alone.

It sits at a link of ``SimGateway`` (``hear`` and ``say``), behind a pretend adapter.
"""

import math
import re
import struct
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar

import numpy as np

from beamfind.sim._tek_mso2000_wire import Refused, match_nodes, pattern_nodes, split
from beamfind.sim.tek_mso2000 import LINE, Signal
from beamfind.sim.vxi11 import SimAnswerer, SimGateway

MODELS = ("TDS 540C", "TDS 754C", "TDS 784C")
MONOCHROME = "TDS 540C"
FIRMWARE = "CF:91.1CT FV:v5.0e"
CHANNELS = ("CH1", "CH2", "CH3", "CH4")
CODES = 25  # a division
POINTS = 50  # a division, whatever the record's length
LENGTHS = (500, 1000, 2500, 5000, 15000, 50000, 75000, 100000, 130000, 250000, 500000)
MOST = {"SAMPLE": 250_000}  # the record it can have, else 50,000 (500,000 isn't taken)
WITH_MORE_ON = 130_000  # with three or four channels
# 1-2-5, but for 12.5 and 25 ns.
SCALES = (200e-12, 500e-12, 1e-9, 2e-9, 5e-9, 12.5e-9, 25e-9, 50e-9) + tuple(
    m * 10.0**p for p in range(-7, 2) for m in (1, 2, 5) if m * 10.0**p <= 10
)
# From here on, with 1, 2, 3 and 4 channels shown, one acquisition fills a record.
REAL_TIME_FROM = {
    "TDS 540C": (25e-9, 50e-9, 100e-9, 100e-9),
    "TDS 754C": (25e-9, 25e-9, 50e-9, 50e-9),
    "TDS 784C": (12.5e-9, 25e-9, 50e-9, 50e-9),
}
FASTEST = {"TDS 540C": 500e-12, "TDS 754C": 500e-12, "TDS 784C": 200e-12}

# WAVFrm?'s names in their order, with the short form in capitals.
FIELDS = (
    *("BYT_Nr", "BIT_Nr", "ENCdg", "BN_Fmt", "BYT_Or", "WFId", "NR_Pt", "PT_Fmt"),
    *("XUNit", "XINcr", "XZEro", "PT_Off", "YUNit", "YMUlt", "YOFf", "YZEro"),
)
MODE_NAMES = {
    "SAMPLE": "Sample",
    "AVERAGE": "Average",
    "HIRES": "Hi Res",
    "ENVELOPE": "Envelope",
    "PEAKDETECT": "Pk Detect",
}

REPLY_S = 0.01
RUN_S = (0.0, 0.25)  # what passes between a RUN and the next command of its message
FIRST_S = 1.3  # the most that the first reply after a RUN took
SELECT_S = 5.3  # the most that a reply took after a channel was turned on or off
SETUP_S = 2.2
PICTURE_S = 6.2
BYTES_PER_S = 300e3
READ_S = 0.2  # before the first byte of a record
OLD_WORD_S = 0.12  # TRIGger:STATE? may still show the last word after a RUN
COUNT_S, STOPPED_S = 0.1, 0.2  # after SAVE: the count, then ACQuire:STATE 0
REARM_S = 0.01
AUTO_S = 0.1  # then AUTO triggers by itself

EVENTS = {
    113: "Undefined header",
    220: "Parameter error",
    221: "Settings conflict",
    222: "Data out of range",
    224: "Illegal parameter value",
    401: "Power on",
    410: "Query INTERRUPTED",
    420: "Query UNTERMINATED",
    531: "Curve data too long, Curve truncated",
    2241: "Waveform request is invalid",
    2244: "Source waveform is not active",
}


# --- The commands -----------------------------------------------------------------


def _prefixed(value: float) -> str:
    """As a record's description has it, such as ``200.0m`` for 0.2."""
    thousands = min(math.floor(math.log10(value * 1.000001) / 3), 0)
    number = value / 1000.0**thousands
    places = 3 - math.floor(math.log10(number * 1.000001))
    return f"{number:.{places}f}" + ("", *"munp")[-thousands]


def _nr3(value: float) -> str:
    """A number as the scope prints it, such as 200.0E-3."""
    if value == 0:
        return "0.0E+0"
    power = math.floor(math.log10(abs(value)) / 3 + 1e-12) * 3
    digits = f"{value / 10.0**power:.4f}".rstrip("0")
    return f"{digits}{'0' if digits.endswith('.') else ''}E{power:+d}"


@dataclass(frozen=True)
class Setting:
    pattern: str
    default: str | float | int
    words: tuple[str, ...] = ()  # as the manual prints them
    low: float = -math.inf
    high: float = math.inf
    whole: bool = False

    def take(self, text: str) -> str | float | int:
        word = text.strip().upper()
        for printed in self.words:
            if word in (printed.upper(), re.sub("[a-z]", "", printed)):
                return printed.upper()
        if self.words == ("OFF", "ON"):
            return "ON" if self._number(word) else "OFF"
        if self.words:
            raise Refused(224, EVENTS[224])
        value = min(max(self._number(word), self.low), self.high)
        return round(value) if self.whole else value

    @staticmethod
    def _number(word: str) -> float:
        try:
            return float(word)
        except ValueError:
            raise Refused(224, EVENTS[224]) from None

    def show(self, value: str | float) -> str:
        if self.words == ("OFF", "ON"):
            return "1" if value == "ON" else "0"
        return (
            value
            if isinstance(value, str)
            else (str(value) if self.whole else _nr3(value))
        )


SWITCH = ("OFF", "ON")
_CHANNEL = {
    "SCAle": Setting("", 0.2, low=1e-3, high=10),
    "POSition": Setting("", 0.0, low=-5, high=5),
    "OFFSet": Setting("", 0.0, low=-100, high=100),
    "COUPling": Setting("", "DC", ("DC", "AC", "GND")),
    "IMPedance": Setting("", "MEG", ("MEG", "FIFty")),
    "BANdwidth": Setting("", "FULL", ("FULl", "TWOfifty", "TWEnty")),
}
# In the order in which SET? gives them.
SETTINGS: dict[str, Setting] = {
    s.pattern: s
    for s in (
        Setting("ACQuire:STOPAfter", "RUNSTOP", ("RUNSTop", "SEQuence", "LIMit")),
        Setting(
            "ACQuire:MODe",
            "SAMPLE",
            ("SAMple", "AVErage", "HIRes", "PEAKdetect", "ENVelope"),
        ),
        Setting("ACQuire:NUMEnv", 10, low=0, high=2000, whole=True),
        Setting("ACQuire:NUMAVg", 16, low=2, high=10000, whole=True),
        Setting("ACQuire:REPEt", "ON", SWITCH),
        Setting("HEADer", "OFF", SWITCH),
        Setting("VERBose", "ON", SWITCH),
        Setting("DISplay:MODe", "NORMAL", ("NORMal", "INStavu")),
        Setting("LOCk", "NONE", ("NONe", "ALL")),
        Setting(
            "HARDCopy:FORMat",
            "EPSCOLIMG",
            (
                *("BMP", "BMPCOLOR", "DESKJET", "DESKJETC", "DPU411", "DPU412"),
                *("EPSCOLImg", "EPSColor", "EPSImage", "EPSMono", "EPSOn", "HPGl"),
                *(
                    "INTERLeaf",
                    "LASERJet",
                    "PCX",
                    "PCXCOLOR",
                    "RLE",
                    "THInkjet",
                    "TIFf",
                ),
            ),
        ),
        Setting("HARDCopy:PORT", "RS232", ("GPIb", "RS232", "CENtronics", "FILE")),
        Setting("HARDCopy:LAYout", "LANDSCAPE", ("LANdscape", "PORTRait")),
        Setting("HARDCopy:PALEtte", "HARDCOPY", ("CURRent", "HARDCopy")),
        Setting(
            "DATa:ENCdg", "RIBINARY", ("RIBinary", "RPBinary", "ASCIi", "SRIbinary")
        ),
        Setting("DATa:SOUrce", "CH1", CHANNELS),
        Setting("DATa:STARt", 1, low=1, high=500000, whole=True),
        Setting("DATa:STOP", 500, low=1, high=500000, whole=True),
        Setting("DATa:WIDth", 1, low=1, high=2, whole=True),
        *(
            Setting(f"{ch}:{name}", s.default, s.words, s.low, s.high, s.whole)
            for ch in CHANNELS
            for name, s in _CHANNEL.items()
        ),
        Setting("HORizontal:MODe", "MAIN", ("MAIn", "INTENSIFied", "DELAYEd")),
        Setting("HORizontal:RECORDLength", 500, low=500, high=500000, whole=True),
        Setting("HORizontal:TRIGger:POSition", 50, low=0, high=100, whole=True),
        Setting("HORizontal:MAIn:SCAle", 1e-3, low=200e-12, high=10),
        Setting("HORizontal:FASTframe:STATE", "OFF", SWITCH),
        Setting("HORizontal:FITtoscreen", "OFF", SWITCH),
        Setting("HORizontal:EXTDACQ", "OFF", SWITCH),
        Setting("TRIGger:MAIn:MODe", "AUTO", ("AUTO", "NORMal")),
        Setting(
            "TRIGger:MAIn:TYPe",
            "EDGE",
            ("EDGE", "LOGIc", "PULse", "COMMunication", "VIDeo"),
        ),
        Setting("TRIGger:MAIn:LEVel", 0.0, low=-1000, high=1000),
        Setting("TRIGger:MAIn:HOLDOff:TIMe", 250e-9, low=250e-9, high=12),
        Setting("TRIGger:MAIn:HOLDOff:BY", "DEFAULT", ("DEFAult", "TIMe")),
        Setting("TRIGger:MAIn:EDGE:SOUrce", "CH1", (*CHANNELS, "AUXiliary", "LINE")),
        Setting(
            "TRIGger:MAIn:EDGE:COUPling",
            "DC",
            ("DC", "AC", "HFRej", "LFRej", "NOISErej"),
        ),
        Setting("TRIGger:MAIn:EDGE:SLOpe", "RISE", ("RISe", "FALL")),
        *(
            Setting(f"SELect:{ch}", "ON" if ch == "CH1" else "OFF", SWITCH)
            for ch in CHANNELS
        ),
    )
}
# These have a method each. A name in both keeps its setting for the query.
ACTIONS = {
    "*IDN": "_idn",
    "*OPT": "_opt",
    "*PUD": "_pud",
    "*ESR": "_esr",
    "ALLEv": "_allev",
    "UNLock": "_unlock",
    "ACQuire:STATE": "_state",
    "APPMenu:TITLe": "_title",
    "ACQuire:NUMACq": "_numacq",
    "TRIGger": "_force",
    "TRIGger:STATE": "_trigger_state",
    "TRIGger:MAIn:LEVel": "_level",
    "WFMPre": "_wfmpre",
    "CURVe": "_curve",
    "WAVFrm": "_wavfrm",
    "SET": "_set",
    "HARDCopy": "_hardcopy",
    "BUSY": "_busy",
    **{f"{ch}:PROBE": "_probe" for ch in CHANNELS},
}


# --- Records ----------------------------------------------------------------------


@dataclass
class Record:
    """One acquisition, or an average of ``count`` of them, with what it was made with.
    ``at`` is the clock at its (last) trigger. ``whole`` is False for one cut short."""

    number: int
    at: float
    settings: dict[str, str | float | int]
    channels: tuple[str, ...]
    points: int
    count: int = 1
    whole: bool = True
    signals: dict[str, Signal] = field(default_factory=dict)
    fine_s: float = 0.0  # from the trigger to the sample after it

    @property
    def step_s(self) -> float:
        scale = self.settings["HORizontal:MAIn:SCAle"]
        assert isinstance(scale, float)
        return scale / POINTS

    @property
    def before(self) -> int:
        """The samples before the trigger: PT_OFF."""
        percent = self.settings["HORizontal:TRIGger:POSition"]
        assert isinstance(percent, int)
        return self.points * percent // 100

    def times(self) -> np.ndarray:
        return self.fine_s + self.step_s * (np.arange(self.points) - self.before)


@dataclass
class _Run:
    """What the scope is doing since its last start."""

    started: float
    single: bool
    phase: str  # ARMED, READY, TRIGGER or SAVE
    until: float  # when the phase ends, or inf
    done: int = 0
    triggered_at: float = 0.0
    forced: bool = False


class SimTekTDS:
    """The scope. ``signals`` is what's on its inputs. ``records`` has every record it made, the newest last."""

    table: ClassVar[Mapping[str, Setting]] = SETTINGS
    actions: ClassVar[Mapping[str, str]] = ACTIONS
    record: ClassVar[type[Record]] = Record

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        model: str = "TDS 784C",
        firmware: str = FIRMWARE,
    ) -> None:
        self.model = model
        self.identity = f"TEKTRONIX,{model},0,{firmware}"
        self.settings = {name: s.default for name, s in self.table.items()}
        self._nodes = {p: pattern_nodes(p) for p in (*self.actions, *self.table)}
        self.settings["ACQuire:STOPAfter"] = "RUNSTOP"
        self.signals = {ch: Signal() for ch in CHANNELS} | {"LINE": LINE}
        self.probes = dict.fromkeys(CHANNELS, 1.0)
        self.records: list[Record] = []
        self.received: list[str] = []
        # What has happened, and what ALLEv? gives since the last *ESR?.
        self.events: list[int] = []
        self.told: list[int] = []
        self.title = '"Application\nMenu"'
        self.run_s = RUN_S
        self.select_s = SELECT_S
        self.first_s = FIRST_S
        self.off = False
        self.reply_s = REPLY_S
        self._clock = clock
        self._time = clock()  # the scope's own, which a RUN can put ahead
        self._runs = 0
        self._slow_until = 0.0
        self._lock = threading.RLock()
        self._count = 0
        self._late: list[tuple[float, int]] = []  # counts still to come
        self._run: _Run | None = None
        self._message = b""
        self._reply: bytes | None = None
        self._ready_at = 0.0
        self._start()

    def _now(self) -> float:
        self._time = max(self._time, self._clock())
        return self._time

    # The panel

    def turn(self, header: str, value: str) -> None:
        """A knob or a menu: what the command would set, by hand."""
        with self._lock:
            self._advance()
            self._unit(header.upper().split(":"), value, query=False)

    def press_run_stop(self) -> None:
        with self._lock:
            self._advance()
            if self._run is None:
                self.settings["ACQuire:STOPAfter"] = "RUNSTOP"
                self._start()
            else:
                self._stop()

    def press_single(self) -> None:
        with self._lock:
            self._advance()
            self.settings["ACQuire:STOPAfter"] = "SEQUENCE"
            self._start()

    @property
    def running(self) -> bool:
        with self._lock:
            self._advance()
            return self._run is not None

    @property
    def count(self) -> int:
        with self._lock:
            self._advance()
            return self._count

    # Acquiring

    @property
    def _shown(self) -> tuple[str, ...]:
        return tuple(ch for ch in CHANNELS if self.settings[f"SELect:{ch}"] == "ON")

    def _spans(self) -> tuple[float, float]:
        """How long the record takes before and after its trigger."""
        points, scale = self._points(), self.settings["HORizontal:MAIn:SCAle"]
        percent = self.settings["HORizontal:TRIGger:POSition"]
        assert isinstance(scale, float) and isinstance(percent, int)
        whole = points / POINTS * scale
        return whole * percent / 100, whole * (100 - percent) / 100

    def _points(self) -> int:
        if self.settings.get("DISplay:MODe") == "INSTAVU":
            return 500
        length = self.settings["HORizontal:RECORDLength"]
        assert isinstance(length, int)
        return length

    def _needs(self) -> int:
        """How many acquisitions a Single takes."""
        mode, scale = (
            self.settings["ACQuire:MODe"],
            self.settings["HORizontal:MAIn:SCAle"],
        )
        if mode == "AVERAGE":
            number = self.settings["ACQuire:NUMAVg"]
            assert isinstance(number, int)
            return number
        if mode == "ENVELOPE":
            number = self.settings["ACQuire:NUMEnv"]
            assert isinstance(number, int)
            return number or 2001
        if self.settings.get("HORizontal:FASTframe:STATE") == "ON":
            return 5
        assert isinstance(scale, float)
        limit = REAL_TIME_FROM[self.model][max(len(self._shown), 1) - 1]
        if self.settings["ACQuire:REPEt"] == "OFF" or scale >= limit:
            return 1
        return math.ceil(8 * limit / scale)

    def _start(self) -> None:
        now = self._now()
        before, _ = self._spans()
        single = self.settings["ACQuire:STOPAfter"] == "SEQUENCE"
        self._run = _Run(now, single, "ARMED", now + before)
        self._count, self._late = 0, []

    def _stop(self) -> None:
        run = self._run
        if run is None:
            return
        now = self._now()
        if run.done and run.single:  # an Average or the like, cut short
            self._keep(run, whole=False)
        self._late = [(min(at, now), n) for at, n in self._late]
        self._run = None

    def _edge_after(self, at: float) -> float:
        """When the trigger's source next crosses the level, or inf."""
        source = self.settings["TRIGger:MAIn:EDGE:SOUrce"]
        signal = self.signals.get(str(source), Signal())
        level = (
            0.0 if str(source).endswith("LINE") else self.settings["TRIGger:MAIn:LEVel"]
        )
        assert isinstance(level, int | float)
        if signal.kind != "sine" or abs(level) >= signal.amplitude_v:
            return math.inf
        phase = math.asin(level / signal.amplitude_v)
        if self.settings["TRIGger:MAIn:EDGE:SLOpe"] == "FALL":
            phase = math.pi - phase
        turns = phase / (2 * math.pi)
        cycle = math.ceil(at * signal.freq_hz - turns - 1e-9)
        return (cycle + turns) / signal.freq_hz

    def _advance(self) -> None:
        """Let everything happen that is due by now."""
        now = self._now()
        while (run := self._run) is not None:
            if run.phase == "READY":
                edge = self._edge_after(run.until)
                if self.settings["TRIGger:MAIn:MODe"] == "AUTO":
                    edge = min(edge, run.until + AUTO_S)
                if run.forced:
                    edge = run.until
                if edge > now:
                    break
                run.phase, run.triggered_at, run.forced = "TRIGGER", edge, False
                run.until = edge + self._spans()[1]
            if run.until > now:
                break
            if run.phase == "ARMED":
                run.phase = "READY"
            elif run.phase == "TRIGGER":
                self._acquired(run)
            elif run.phase == "SAVE":
                self._run = None
        due = [(at, n) for at, n in self._late if at <= now]
        if due:
            self._count = due[-1][1]
            self._late = [each for each in self._late if each[0] > now]

    def _acquired(self, run: _Run) -> None:
        run.done += 1
        instavu = self.settings.get("DISplay:MODe") == "INSTAVU"
        last = run.single and not instavu and run.done >= self._needs()
        self._late.append((run.until + (COUNT_S if last else 0), run.done))
        self._keep(run, whole=not run.single or last)
        if last:
            run.phase, run.until = "SAVE", run.until + STOPPED_S
            return
        before, _ = self._spans()
        run.phase, run.until = "ARMED", run.until + max(before, REARM_S)

    def _keep(self, run: _Run, *, whole: bool) -> None:
        average = self.settings["ACQuire:MODe"] == "AVERAGE"
        number = len(self.records) + 1
        record = self.record(
            number,
            run.triggered_at,
            dict(self.settings),
            self._shown,
            self._points(),
            run.done if average else 1,
            whole,
            dict(self.signals),
        )
        record.fine_s = (number * 0.37 % 1) * record.step_s
        self.records.append(record)

    def _scale(self) -> float:
        scale = self.settings["HORizontal:MAIn:SCAle"]
        assert isinstance(scale, float)
        return scale

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        if self.off:
            return 15  # what the adapter says when nobody listens
        with self._lock:
            self._message += data
            if end:
                message, self._message = self._message, b""
                self._advance()
                if self._reply is not None:
                    self._reply = None
                    self.events.append(410)
                self._carry_out(message.decode("latin-1").strip())
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        with self._lock:
            if self.off or self._reply is None:
                if not self.off and wait_s and 420 not in self.events[-1:]:
                    self.events.append(420)
                return None
            after = max(0.0, self._ready_at - self._clock())
            if after > wait_s:
                return None
            part, rest = self._reply[:size], self._reply[size:]
            self._reply = rest or None
            return after, part, not rest

    def _carry_out(self, message: str) -> None:
        self.received.append(message)
        replies: list[bytes] = []
        self._takes = self.reply_s
        path: list[str] = []
        for unit in split(message, ";"):
            text = unit.strip()
            if not text:
                continue
            head, _, value = text.partition(" ")
            query = head.endswith("?")
            words = head.rstrip("?").upper()
            if words.startswith("*"):
                full = [words]
            elif words.startswith(":"):
                full = words[1:].split(":")
            else:
                full = [*path, *words.split(":")]
            try:
                reply = self._unit(full, value.strip(), query=query)
            except Refused as refused:
                self.events.append(refused.code)
                if refused.code == 113:
                    break  # and with it the rest of the message
                continue
            if not words.startswith("*"):
                path = full[:-1]
            if reply is not None:
                replies.append(reply)
        if replies:
            self._reply = b";".join(replies) + b"\n"
            ready = self._now() + self._takes + len(self._reply) / BYTES_PER_S
            self._ready_at = max(ready, self._slow_until)

    def _unit(self, words: list[str], value: str, *, query: bool) -> bytes | None:
        for pattern, nodes in self._nodes.items():
            if match_nodes(nodes, words) is None:
                continue
            if pattern == "HARDCopy:PALEtte" and self.model == MONOCHROME:
                break
            name = self.table.get(pattern)
            if (action := self.actions.get(pattern)) and (query or name is None):
                reply = getattr(self, action)(pattern, value, query)
            elif name is None:
                raise Refused(113, EVENTS[113])
            elif query:
                reply = name.show(self.settings[pattern])
            else:
                self._change(pattern, name.take(value))
                return None
            if reply is None:
                return None
            raw = reply if isinstance(reply, bytes) else reply.encode("latin-1")
            names_itself = pattern.startswith("*") or pattern in ("WAVFrm", "SET")
            if self.settings["HEADer"] == "ON" and not names_itself:
                return f":{pattern.upper()} ".encode() + raw
            return raw
        raise Refused(113, EVENTS[113])

    def _change(self, name: str, value: str | float) -> None:
        if name[:2] == "CH" and name.endswith("SCAle"):
            at_50 = self.settings[f"{name[:3]}:IMPedance"] == "FIFTY"
            most = 1.0 * self.probes[name[:3]]
            value = min(float(value), most) if at_50 else value
        if name == "HORizontal:MAIn:SCAle":
            assert isinstance(value, float)
            value = min(SCALES, key=lambda s: abs(math.log(s / value)))
            value = max(value, FASTEST[self.model])
        elif name in ("HORizontal:RECORDLength", "ACQuire:MODe"):
            mode = value if name.startswith("ACQ") else self.settings["ACQuire:MODe"]
            most = MOST.get(str(mode), 50_000)
            most = min(most, WITH_MORE_ON) if len(self._shown) > 2 else most
            wanted = self.settings["HORizontal:RECORDLength"]
            wanted = value if name.startswith("HOR") else wanted
            assert isinstance(wanted, int)
            length = min((n for n in LENGTHS if n >= wanted), default=LENGTHS[-1])
            self.settings["HORizontal:RECORDLength"] = min(length, most)
            if name.startswith("HOR"):
                value = min(length, most)
        elif name.endswith("IMPedance") and value == "FIFTY":
            # 50 ohms end at 1 V a division (user manual p. 3-7).
            scale = self.settings[f"{name[:3]}:SCAle"]
            assert isinstance(scale, float)
            self.settings[f"{name[:3]}:SCAle"] = min(scale, 1.0 * self.probes[name[:3]])
        elif name.endswith("OFFSet") and name[:2] == "CH":
            scale = self.settings[f"{name[:3]}:SCAle"]
            assert isinstance(scale, float) and isinstance(value, float)
            most = 1 if scale < 0.1 else 10 if scale < 1 else 100
            value = min(max(value, -most), most)
        elif name.endswith("POSition") and name[:2] == "CH":
            assert isinstance(value, float)
            value = round(value * 50) / 50
        elif (
            name.endswith("SCAle")
            and name[:3] == self.settings["TRIGger:MAIn:EDGE:SOUrce"]
        ):
            # The level goes a little way with its channel's scale.
            level = self.settings["TRIGger:MAIn:LEVel"]
            assert isinstance(level, int | float) and isinstance(value, float)
            if level and value != self.settings[name]:
                self.settings["TRIGger:MAIn:LEVel"] = round(level * 0.96, 6)
        elif name.startswith("SELect"):
            others = sum(ch not in name and ch in self._shown for ch in CHANNELS)
            if value == "ON" and others >= 2:
                length = self.settings["HORizontal:RECORDLength"]
                assert isinstance(length, int)
                self.settings["HORizontal:RECORDLength"] = min(length, WITH_MORE_ON)
            self._slow_until = self._now() + self.select_s
        self.settings[name] = value
        if self._run is None:
            if name[:2] == "CH" and name.endswith(("POSition", "OFFSet")):
                self._count, self._late = 0, []
        elif name[:2] == "CH" and name.endswith(("SCAle", "POSition", "OFFSet")):
            self._start()

    # What has a method of its own. Each takes the pattern, the value and whether it's asked.

    def _idn(self, *_: object) -> str:
        return self.identity

    def _opt(self, *_: object) -> str:
        return (
            "13:Rs232/cent,1M:extended record length,0,2F:math pack,0,"
            "FD:1.44MB floppy drive,0,CD:color display,0,0,0,0"
        )

    def _pud(self, _name: str, _value: str, query: bool) -> str:
        if not query:
            raise Refused(220, EVENTS[220])  # it wants the password first
        return "#10"

    def _esr(self, *_: object) -> str:
        """The kinds of event since the last time, which ALLEv? then gives."""
        self.told, self.events = self.events, []
        kinds = {32 if n < 200 else 16 if n < 300 or n > 500 else 4 for n in self.told}
        return str(sum(kinds))

    def _allev(self, *_: object) -> str:
        told, self.told = self.told, []
        if told:
            return ",".join(f'{code},"{EVENTS[code]}; "' for code in told)
        if self.events:
            return '1,"No events to report - new events pending *ESR?"'
        return '0,"No events to report - queue empty"'

    def _title(self, _name: str, value: str, query: bool) -> str | None:
        if query:
            return self.title
        self.title = value
        return None

    def _busy(self, *_: object) -> str:
        return "1" if self._run is not None and self._run.single else "0"

    def _unlock(self, *_: object) -> None:
        self.settings["LOCk"] = "NONE"

    def _state(self, _name: str, value: str, query: bool) -> str | None:
        if query:
            return "0" if self._run is None else "1"
        word = value.upper()
        if word in ("RUN", "ON") or word.isdigit() and int(word):
            self._start()
            self._slow_until = max(self._slow_until, self._now() + self.first_s)
            self._time += self.run_s[self._runs % len(self.run_s)]
            self._runs += 1
            self._advance()
        elif word in ("STOP", "OFF", "0"):
            self._stop()
        else:
            raise Refused(224, EVENTS[224])
        return None

    def _numacq(self, *_: object) -> str:
        return str(self._count)

    def _trigger_state(self, *_: object) -> str:
        run = self._run
        if self.settings.get("DISplay:MODe") == "INSTAVU" and run is not None:
            return "INSTAVU"
        if run is None:
            return "SAVE"
        if self.settings.get("HORizontal:FASTframe:STATE") == "ON":
            return "FASTFRAME"
        if self._now() < run.started + OLD_WORD_S:
            return "TRIGGER"
        return run.phase

    def _force(self, _name: str, value: str, query: bool) -> None:
        if query or value.upper() not in ("FORCE", "FORC"):
            raise Refused(224, EVENTS[224])
        if self._run is not None and self._run.phase in ("ARMED", "READY"):
            if self._run.phase == "READY":
                self._run.until = self._now()
            self._run.forced = True
            self._advance()

    def _level(self, *_: object) -> str:
        level = self.settings["TRIGger:MAIn:LEVel"]
        assert isinstance(level, int | float)
        return {1.4: "TTL", -1.3: "ECL"}.get(level) or _nr3(level)

    def _probe(self, name: str, *_: object) -> str:
        return f"{1 / self.probes[name[:3]]:.4E}".replace("E+00", "E+0").replace(
            "E-0", "E-"
        )

    @property
    def _swapped(self) -> bool:
        return str(self.settings["DATa:ENCdg"]).startswith("SR")

    def _source(self) -> tuple[str, Record] | None:
        """The channel to transfer and the last record, or None if it's off. If it was off
        in the record too, its samples say so (``codes``)."""
        ch = str(self.settings["DATa:SOUrce"])
        if ch not in self._shown or not self.records:
            return None
        return ch, self.records[-1]

    def _preamble(self) -> list[tuple[str, str]]:
        width = self.settings["DATa:WIDth"]
        fields = [
            ("BYT_NR", str(width)),
            ("BIT_NR", "8" if width == 1 else "16"),
            ("ENCDG", "BIN"),
            ("BN_FMT", "RI"),
            ("BYT_OR", "LSB" if self._swapped else "MSB"),
        ]
        if (found := self._source()) is None:
            return fields
        ch, record = found
        made = record.settings
        scale, position = made[f"{ch}:SCAle"], made[f"{ch}:POSition"]
        offset = made[f"{ch}:OFFSet"]
        assert isinstance(scale, float) and isinstance(offset, int | float)
        assert isinstance(position, int | float) and isinstance(width, int)
        finer = 256 if width == 2 else 1
        first, last = self._part(record)
        mode = MODE_NAMES[str(made["ACQuire:MODe"])]
        about = (
            f"{ch.capitalize()}, {made[f'{ch}:COUPling']} coupling,"
            f" {_prefixed(scale)}Volts/div, {_prefixed(record.step_s * POINTS)}s/div,"
            f" {record.points} points, {mode} mode"
        )
        return [
            *fields,
            ("WFID", f'"{about}"'),
            ("NR_PT", str(last - first + 1)),
            ("PT_FMT", "ENV" if made["ACQuire:MODe"] == "ENVELOPE" else "Y"),
            ("XUNIT", '"s"'),
            ("XINCR", _nr3(record.step_s)),
            ("XZERO", _nr3(record.fine_s)),
            ("PT_OFF", str(record.before - (first - 1))),
            ("YUNIT", '"Volts"'),
            ("YMULT", f"{scale / CODES / finer:.10E}"),
            ("YOFF", _nr3(position * CODES * finer)),
            ("YZERO", _nr3(offset)),
        ]

    def _wfmpre(self, _name: str, _value: str, query: bool) -> str:
        if not query:
            raise Refused(224, EVENTS[224])
        return ";".join(value for _, value in self._preamble())

    def _part(self, record: Record) -> tuple[int, int]:
        """The first and the last point of a transfer, from 1."""
        first, last = self.settings["DATa:STARt"], self.settings["DATa:STOP"]
        assert isinstance(first, int) and isinstance(last, int)
        return first, min(last, record.points)

    def _curve(self, _name: str, _value: str, query: bool) -> bytes:
        found = self._source()
        if not query or found is None:
            raise Refused(2241, EVENTS[2241])
        ch, record = found
        first, last = self._part(record)
        if self.settings["DATa:STOP"] != last:
            self.events.append(531)
        codes = self.codes(record, ch)[first - 1 : last]
        if self.settings["DATa:WIDth"] == 1:
            data = (codes >> 8).astype(">i1").tobytes()
        else:
            data = codes.astype("<i2" if self._swapped else ">i2").tobytes()
        self._takes += READ_S
        size = str(len(data))
        return f"#{len(size)}{size}".encode() + data

    def _wavfrm(self, name: str, value: str, query: bool) -> bytes:
        """With every field's name, whatever HEADer says. VERBose OFF shortens them."""
        curve = self._curve(name, value, query)
        fields = zip(FIELDS, self._preamble(), strict=True)
        named = [f"{self._name(field)} {value}" for field, (_, value) in fields]
        named[5] = f"{self.settings['DATa:SOUrce']}:{named[5]}"
        head = f":{self._name('WFMPre')}:{';'.join(named)};:{self._name('CURVe')} "
        return head.encode("latin-1") + curve

    def _name(self, name: str) -> str:
        if self.settings["VERBose"] == "ON":
            return name.upper()
        return "".join(c for c in name if not c.islower())

    @staticmethod
    def codes(record: Record, ch: str) -> np.ndarray:
        """A channel's samples as 16-bit codes. Sample leaves the low byte 0."""
        if ch not in record.channels:
            return np.full(record.points, -32768, dtype=np.int32)
        made, signal = record.settings, record.signals[ch]
        scale, position = made[f"{ch}:SCAle"], made[f"{ch}:POSition"]
        offset = made[f"{ch}:OFFSet"]
        assert isinstance(scale, float) and isinstance(position, int | float)
        assert isinstance(offset, int | float)
        volts = np.zeros(record.points)
        if signal.kind == "sine":
            at = record.at + record.times()
            volts = signal.amplitude_v * np.sin(2 * math.pi * signal.freq_hz * at)
        elif signal.kind == "dc":
            volts = np.full(record.points, signal.amplitude_v)
        codes = ((volts - offset) / scale + position) * CODES
        whole = made["ACQuire:MODe"] in ("AVERAGE", "HIRES")
        wide = np.rint(codes * 256) if whole else np.rint(codes) * 256
        return np.clip(wide, -32768, 32512 if not whole else 32767).astype(np.int32)

    def _set(self, *_: object) -> str:
        """Every setting, with its header, and those of one group behind each other."""
        self._takes = SETUP_S
        parts, group = [], None
        for name, setting in self.table.items():
            head, _, last = name.rpartition(":")
            value = setting.show(self.settings[name])
            value = self._level() if name == "TRIGger:MAIn:LEVel" else value
            text = f"{self._name(last)} {value}"
            path = f":{self._name(head)}:" if head else ":"
            parts.append(text if head == group and head else path + text)
            if name == "ACQuire:STOPAfter":
                parts.append(f"STATE {'0' if self._run is None else '1'}")
            if name == "ACQuire:REPEt":
                parts.append(f":{self._name('APPMenu:TITLe')} {self.title}")
                head = "APPMenu"
            group = head
        return ";".join(parts)

    def _hardcopy(self, _name: str, value: str, query: bool) -> bytes | None:
        if query or value.upper() not in ("START", "STAR"):
            raise Refused(224, EVENTS[224])
        if self.settings["HARDCopy:PORT"] != "GPIB":
            return None  # it goes to a printer
        color = self.model != MONOCHROME
        if self.settings["HARDCopy:FORMat"] != ("BMPCOLOR" if color else "BMP"):
            return b"%!PS-Adobe-2.0 EPSF-1.2"
        self._takes = PICTURE_S
        wide, high = 640, 480
        if not color:
            head = struct.pack("<2sIHHI", b"BM", 62 + 80 * high, 0, 0, 62)
            head += struct.pack("<IiiHHIIiiII", 40, wide, high, 1, 1, *(0,) * 6)
            return head + bytes((0, 0, 0, 0, 255, 255, 255, 0)) + b"\xf0" * 80 * high
        start = 54 + 1024
        size = start + wide * high
        head = struct.pack("<2sIHHI", b"BM", size, 0, 0, start)
        head += struct.pack(
            "<IiiHHIIiiII", 40, wide, high, 1, 8, 0, wide * high, 0, 0, 0, 0
        )
        colours = b"".join(bytes((n, n // 2, 255 - n, 0)) for n in range(256))
        return head + colours + bytes(n % 256 for n in range(wide)) * high


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the scope at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: SimTekTDS(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
