"""Siglent's SDS1000X-E and SDS1000X-U oscilloscopes, simulated from its older guide alone.

None of them has been on the bench. Each behaviour here is what the programming guide
EN02E says, what an owner has published, or a guess. ``SIM_ASSUMPTIONS`` is the list of
them, each with its page, in ``tests/sim/assumptions/siglent_sds1000xe.txt``. Where a guess
decides what a driver may believe, both answers can be played: ``Answers`` has one field
for each question.

What it shares with the other scopes that don't count their recordings, and what tests
can see of a recording, is in ``_scope_records.py``.
"""

import re
import struct
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.sim._scope_records import (
    Acquisition,
    Input,
    Read,
    RecordingScope,
    ScopeSettings,
    nearest_step,
)
from beamfind.sim.rigol_dp800 import _Refused

MODELS = {"SDS1202X-E": 2, "SDS1104X-E": 4, "SDS1204X-E": 4, "SDS1104X-U": 4}
CHANNELS = ("C1", "C2", "C3", "C4")
DIVISIONS = 14  # across the screen, p. 249
LEVELS = 25  # codes a division, p. 248
FASTEST = 1e9  # samples a second, with one channel of each pair on
# By how much it's divided: 1, 2, 4, 10, 20, 50 and so on.
DIVIDERS = [
    n * 10**p for p in range(9) for n in ((1, 2, 5) if p else (1, 2, 4))
]  # as owners' rates have it
DEPTHS = {"7K": 7_000, "70K": 70_000, "700K": 700_000, "7M": 7_000_000}
LONGER = {"14K": 14_000, "140K": 140_000, "1.4M": 1_400_000, "14M": 14_000_000}
QUARTERS = {"3.5K": 3_500, "35K": 35_000, "350K": 350_000, "3.5M": 3_500_000}
RATIOS = [n * 10**p / 10 for p in range(6) for n in (1, 2, 5)][:16]
SCREEN = (800, 480)


@dataclass
class Answers:
    """How this scope answers what the guide leaves open, one field a question. The
    defaults are the harder ones for a driver, unless their entry says otherwise.

    - ``header``: what stands in front of an answer, by ``CHDR``.
    - ``stopped_memory``: a Stop while a Single waits leaves ``nothing``, or the ``old``
      record.
    - ``nothing_there``: a read with no record gets the ``words`` in front of a block and
      no block, or a block of ``zero`` length.
    - ``stale_s``: how long the status still reads Stop after it starts.
    - ``stopped_says``: a stopped scope's trigger mode reads ``STOP``, or as it was.
    - ``delay_shows``: a ``TRDL`` above 0 shows what comes ``earlier`` than the trigger, as
      owners measured, or ``later``, as in the guide.
    - ``every_point``: how it says that it sends every point, 0 or, as an owner's did, 1.
    - ``deaf_s``: how long after a new time base every setting is lost.
    - ``recovers_by``: what ends a wedge and drops an unread reply, a USBTMC ``clear``, a
      ``reopen`` as well, or ``nothing``.
    """

    header: Literal["SHORT", "LONG", "OFF"] = "SHORT"
    stopped_memory: Literal["nothing", "old"] = "nothing"
    nothing_there: Literal["words", "zero"] = "words"
    stale_s: float = 0.3
    stopped_says: Literal["STOP", "as it was"] = "STOP"
    delay_shows: Literal["earlier", "later"] = "earlier"
    every_point: Literal[0, 1] = 0
    deaf_s: float = 0.5
    recovers_by: Literal["clear", "reopen", "nothing"] = "clear"
    # No questions here, and as on the DS1000Z.
    early_trigger: ClassVar[bool] = False
    fill_restarts: ClassVar[bool] = False
    sweep_starts: ClassVar[bool] = True


@dataclass(frozen=True)
class Channel(Input):
    on: bool = False
    scale: float = 1.0
    offset: float = 0.0
    probe: float = 1.0
    coupling: str = "DC"
    bandwidth: bool = False
    invert: bool = False
    unit: str = "V"

    @property
    def most_offset(self) -> float:  # the data sheet, p. 9
        volts = self.scale / self.probe * (1 - 1e-9)
        return (2 if volts < 0.12 else 20 if volts < 1.2 else 200) * self.probe

    def numbers(self, own: bool) -> tuple[float, float, int]:
        step = self.scale / LEVELS
        return step, self.offset / step, 0


@dataclass(frozen=True)
class Settings(ScopeSettings):
    inputs = CHANNELS
    divisions = DIVISIONS
    channels: tuple[Channel, ...] = (Channel(on=True), Channel(), Channel(), Channel())
    time_scale: float = 1e-6
    time_offset: float = 0.0  # of the screen's middle, from the trigger
    time_mode: str = "YT"
    history: bool = False
    depth: int = 14_000_000  # with one channel of each pair on
    one_memory: bool = False  # as on an SDS1104X-U, for all its channels
    type: str = "SAMPLING"
    sweep: str = "AUTO"
    trigger_type: str = "EDGE"
    source: str = "C1"
    slope: str = "POS"
    level: float = 0.0
    trigger_coupling: str = "DC"
    holdoff: float = 0.0  # none

    @property
    def share(self) -> int:
        on = [channel.on for channel in self.channels]
        paired = all(on[:2]) or all(on[2:])
        return super().share if self.one_memory else 1 + paired

    @property
    def most(self) -> int:
        return self.depth // self.share

    @property
    def rate(self) -> float:
        """The slowest that still fills the memory, so a record can be longer."""
        wanted = self.most / (DIVISIONS * self.time_scale)
        fastest = FASTEST / self.share
        rates = [FASTEST / n for n in DIVIDERS if FASTEST / n <= fastest]
        return min((r for r in rates if r >= wanted * 0.999), default=fastest)

    @property
    def points(self) -> int:
        return round(self.rate * DIVISIONS * self.time_scale)

    @property
    def time_offsets(self) -> tuple[float, float]:
        return -7 * self.time_scale, 5000 * self.time_scale


class Record(Acquisition):
    kind = np.int8
    ends = -128, 127

    @classmethod
    def coded(cls, clean: np.ndarray, noise: np.ndarray, middle: float) -> np.ndarray:
        return np.clip(np.rint(clean + middle) + noise, *cls.ends)


def _bmp(wide: int, high: int) -> bytes:
    """A blue screen as an owner's scope sent one: 16 bits a point, with their masks."""
    size = 2 * wide * high
    about = struct.pack("<IiiHHIIIIII", 40, wide, high, 1, 16, 3, size, 0, 0, 0, 0)
    head = b"BM" + struct.pack("<IHHI", 66 + size, 0, 0, 66)
    masks = struct.pack("<III", 0xF800, 0x07E0, 0x001F)
    return head + about + masks + b"\x1f\x00" * (wide * high)


_SWITCH = {"ON": True, "OFF": False}
_COUPLINGS = {"D1M": "DC", "A1M": "AC", "GND": "GND"}
_SLOPES = {"POS": "POS", "NEG": "NEG", "WINDOW": "RFAL"}
_UNITS = {"scale": "V", "offset": "V", "level": "V", "time_scale": "S", "delay": "S"}
_NAMES = {"scale", "offset", "level", "time_scale", "delay"}
_LONG = {
    "VDIV": "VOLT_DIV", "OFST": "OFFSET", "CPL": "COUPLING", "ATTN": "ATTENUATION",
    "TRA": "TRACE", "INVS": "INVERTSET", "BWL": "BANDWIDTH_LIMIT", "TDIV": "TIME_DIV",
    "TRDL": "TRIG_DELAY", "TRSE": "TRIG_SELECT", "TRLV": "TRIG_LEVEL",
    "TRSL": "TRIG_SLOPE", "TRCP": "TRIG_COUPLING", "TRMD": "TRIG_MODE",
    "SAST": "SAMPLE_STATUS", "SARA": "SAMPLE_RATE", "MSIZ": "MEMORY_SIZE",
    "ACQW": "ACQUIRE_WAY", "XYDS": "XY_DISPLAY", "HSMD": "HISTORY_MODE",
    "WFSU": "WAVEFORM_SETUP", "CHDR": "COMM_HEADER", "AVGA": "AVERAGE_ACQUIRE",
}  # fmt: skip
# Each short header, the method for its set form and for its query, and what they also take.
_COMMANDS = tuple(
    (re.compile(header), on_set, on_query)
    for header, on_set, on_query in (
        (r"\*IDN", None, ("_q_idn",)),
        ("CHDR", None, ("_q_header",)),
        ("STOP", ("_s_key", "_stop_key"), None),
        ("TRMD", ("_s_mode",), ("_q_mode",)),
        ("SAST", None, ("_q_status",)),
        ("SARA", None, ("_q_rate",)),
        ("MSIZ", ("_s_depth",), ("_q_depth",)),
        ("AVGA", None, ("_q_averages",)),
        ("ACQW", ("_s_type",), ("_q_setting", "type")),
        ("BWL", ("_s_bandwidth",), ("_q_bandwidth",)),
        ("TRDL", ("_s_delay",), ("_q_delay",)),
        ("TRSE", ("_s_select",), ("_q_select",)),
        ("XYDS", None, ("_q_xy",)),
        ("HSMD", None, ("_q_setting", "history")),
        ("WFSU", ("_s_points",), ("_q_points",)),
        ("TDIV", ("_s_time",), ("_q_setting", "time_scale")),
        (r"C(\d):WF", None, ("_q_data",)),
        (r"C(\d):UNIT", None, ("_q_setting", "unit")),
        (r"C(\d):INVS", None, ("_q_setting", "invert")),
        (r"C(\d):TRLV", ("_s_level",), ("_q_level",)),
        (r"C(\d):TRSL", ("_s_slope",), ("_q_slope",)),
        (r"C(\d):TRCP", None, ("_q_trigger_coupling",)),
        *(
            (rf"C(\d):{header}", ("_s_setting", name, names), ("_q_setting", name))
            for header, name, names in (
                ("VDIV", "scale", None), ("OFST", "offset", None),
                ("ATTN", "probe", None), ("CPL", "coupling", _COUPLINGS),
                ("TRA", "on", _SWITCH),
            )
        ),
    )
)  # fmt: skip


class SimSiglentSDS1000XE(RecordingScope):
    """One of ``MODELS``. See ``RecordingScope`` for what tests can do with it. ``part`` is
    what ``WFSU`` has set, by whatever program: every how many points, how many and from
    which on."""

    family = "SDS1000X-E"
    channel_word = "C"
    mains = "LINE"
    level_divisions = 4.5  # p. 185
    commands = _COMMANDS
    factory = Settings
    acquisition = Record

    def __init__(
        self,
        model: str = "SDS1104X-E",
        *,
        serial: str = "1234567",
        firmware: str = "8.2.6.1.37R9",
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
    ) -> None:
        self.channels = CHANNELS[: MODELS[model]]
        self.factory = partial(Settings, one_memory=model == "SDS1104X-U")
        super().__init__(model, serial, firmware, clock, answers or Answers())

    def _power_up(self) -> None:
        self.part = (0, 0, 0)  # p. 255
        self._forces = False  # whether the next trigger in auto is the server's doing
        self._silent = False  # after a Single that ended a wait
        self._deaf_until = -np.inf
        super()._power_up()

    # --- Settings ---------------------------------------------------------------

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        now = self.settings
        if name == "sweep":
            if value != "SING":
                self._silent = False
                waits = self.running and now.sweep == "SING"
                self._forces = waits and value == "AUTO" and self._origin == "server"
            elif self.running and now.sweep == "SING":
                self._stop_key()  # as an owner found
                self._silent = True
                return
            else:
                self._single()
                return
        elif name in ("depth", "type") and self._run is None:
            self._event("ignored", f"{name} on a stopped scope")
            return
        elif name == "scale":
            old = now.channel(channel)
            most = 10 * old.probe
            value = min(max(value, 5e-4 * old.probe), most)
            value = nearest_step(value / old.probe, 5e-4, 10) * old.probe
            # It takes the offset with it.
            self._change("offset", old.offset * value / old.scale, channel)
        elif name == "offset":
            most = now.channel(channel).most_offset
            value = min(max(float(value), -most), most)
        elif name == "probe" and not np.isclose(value, RATIOS).any():
            raise _Refused(0)
        elif name == "time_scale":
            if not np.isclose(value, nearest_step(value, 1e-9, 100)):
                raise _Refused(0)
            value = nearest_step(value, 1e-9, 100)
        elif name == "level" and now.source != self.mains:
            low, high = self._levels(now)
            value = min(max(value, low), high)
        self._change(name, value, channel)
        if name == "time_scale" and self.settings.time_scale != now.time_scale:
            self._deaf_until = self._t + self.answers.deaf_s

    def _trigger(self, run: Acquisition, by: Any) -> None:
        if by == "auto" and self._forces:
            by = "force command"
        self._forces = False
        super()._trigger(run, by)

    # --- Commands ---------------------------------------------------------------

    def _command(self, text: str) -> None:
        if "?" not in text and self._t < self._deaf_until:
            self._event("ignored", f"too soon after a new time base: {text}")
        elif text.upper() == "SCDP":  # the one question without a mark, p. 143
            super()._command("SCDP?")
        else:
            super()._command(text)

    def _run_command(self, header: str, query: bool, rest: str) -> str | bytes | None:
        if header == "SCDP" and query:
            return _bmp(*SCREEN) + b"\n"
        said = super()._run_command(header, query, rest)
        if isinstance(said, str) and header != "*IDN":
            form = self.answers.header
            source, _, name = header.rpartition(":")
            if form == "OFF":  # with no units either, p. 24
                return re.sub(
                    r"(E[+-]\d\d)(V|A|SA/S|S)\b", r"\1", said, flags=re.IGNORECASE
                )
            name = _LONG.get(name, name) if form == "LONG" else name
            return f"{source}{':' * bool(source)}{name} {said}"
        return said

    @staticmethod
    def _number(value: float, unit: str) -> str:
        return f"{value + 0.0:.2E}{unit}"

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        return f"Siglent Technologies,{self.model},{self.serial},{self.firmware}"

    def _q_header(self, args: list[str]) -> str:
        self._none(args)
        return self.answers.header

    def _s_setting(
        self, args: list[str], name: str, words: Mapping | None, channel=None
    ) -> None:
        self._assign(name, self._one(args, words), channel)

    def _q_setting(self, args: list[str], name: str, channel=None) -> str:
        self._none(args)
        source = self.settings if channel is None else self.settings.channel(channel)
        value = getattr(source, name)
        if isinstance(value, bool):
            return "ON" if value else "OFF"
        if name in _NAMES:
            return self._number(value, _UNITS[name])
        if name == "coupling":
            return {word: said for said, word in _COUPLINGS.items()}[value]
        return f"{value:g}" if isinstance(value, float) else str(value)

    def _s_mode(self, args: list[str]) -> None:
        words = {"AUTO": "AUTO", "NORM": "NORM", "SINGLE": "SING"}
        self._assign("sweep", self._one(args, words))

    def _q_mode(self, args: list[str]) -> str:
        self._none(args)
        if self._run is None and self.answers.stopped_says == "STOP":
            return "STOP"
        return self.settings.sweep.replace("SING", "SINGLE")

    def _q_status(self, args: list[str]) -> str:
        self._none(args)
        run = self._run
        if self._silent:
            raise _Refused(0)
        if run is None or self._t < self._stale_until:
            return "Stop"
        if run.triggered is not None:
            return "Trig'd"
        if self._t < run.ready:
            return "Arm"
        return "Auto" if self.settings.sweep == "AUTO" else "Ready"

    def _q_rate(self, args: list[str]) -> str:
        """A stopped scope's is that of its record."""
        self._none(args)
        held = self._memory if self._run is None else None
        return self._number((held.settings if held else self.settings).rate, "Sa/s")

    def _s_depth(self, args: list[str]) -> None:
        """Only those that it has with the channels that are on (p. 33)."""
        share = self.settings.share
        words = {1: LONGER, 2: DEPTHS, 4: QUARTERS}[share]
        self._assign("depth", share * self._one(args, words))

    def _q_depth(self, args: list[str]) -> str:
        self._none(args)
        words = QUARTERS | DEPTHS | LONGER
        return {n: word for word, n in words.items()}[self.settings.most]

    def _s_type(self, args: list[str]) -> None:
        names = ("SAMPLING", "PEAK_DETECT", "HIGH_RES")
        self._assign("type", self._one(args, dict(zip(names, names, strict=True))))

    def _q_averages(self, args: list[str]) -> str:
        self._none(args)
        return "16"  # which nothing here changes

    def _s_bandwidth(self, args: list[str]) -> None:
        if len(args) != 2 or args[0] not in self.channels:
            raise _Refused(0)
        self._assign("bandwidth", self._one(args[1:], _SWITCH), args[0])

    def _q_bandwidth(self, args: list[str]) -> str:
        self._none(args)
        each = zip(self.channels, self.settings.channels, strict=False)
        return ",".join(f"{n},{'ON' if c.bandwidth else 'OFF'}" for n, c in each)

    def _seconds(self, args: list[str]) -> float:
        """With its unit, as the guide has it (pp. 173 and 174). Guess: without one it does
        nothing."""
        if not args or not args[0].endswith("S"):
            raise _Refused(0)
        return self._one([args[0].removesuffix("S"), *args[1:]], None)

    def _s_time(self, args: list[str]) -> None:
        self._assign("time_scale", self._seconds(args))

    def _s_delay(self, args: list[str]) -> None:
        middle = self._seconds(args)
        if self.answers.delay_shows == "earlier":
            middle = -middle
        low, high = self.settings.time_offsets
        self._change("time_offset", min(max(middle, low), high))

    def _q_delay(self, args: list[str]) -> str:
        self._none(args)
        middle = self.settings.time_offset
        shows = self.answers.delay_shows
        return self._number(-middle if shows == "earlier" else middle, "S")

    def _s_select(self, args: list[str]) -> None:
        """Pairs, of which only those named change (p. 190)."""
        kind, *rest = args
        pairs = dict(zip(rest[::2], rest[1::2], strict=True))
        source = pairs.get("SR")
        known = (
            *self.channels,
            "LINE",
            *(("EX", "EX5") if len(self.channels) < 4 else ()),
        )
        if kind != "EDGE" or source not in known:
            raise _Refused(0)
        self._assign("trigger_type", kind)
        self._assign("source", source)
        if pairs.get("HT") == "OFF":
            self._assign("holdoff", 0.0)
        elif "HV" in pairs:
            seconds = self._one([pairs["HV"]], None)
            self._assign("holdoff", min(max(seconds, 8e-8), 1.5))

    def _q_select(self, args: list[str]) -> str:
        self._none(args)
        now = self.settings
        held = "HT,OFF"
        if now.trigger_type != "EDGE":
            held = "HT,PS,HV,1.00E-06S"
        elif now.holdoff:
            held = f"HT,TI,HV,{self._number(now.holdoff, 'S')}"
        return f"{now.trigger_type},SR,{now.source},{held}"

    def _of_source(self, channel: str) -> None:
        """Guess: only the source's own can be asked for or set."""
        if channel != self.settings.source:
            raise _Refused(0)

    def _s_level(self, args: list[str], channel: str) -> None:
        self._of_source(channel)
        self._assign("level", self._one(args, None))

    def _q_level(self, args: list[str], channel: str) -> str:
        self._of_source(channel)
        return self._q_setting(args, "level")

    def _s_slope(self, args: list[str], channel: str) -> None:
        self._of_source(channel)
        self._assign("slope", self._one(args, _SLOPES))

    def _q_slope(self, args: list[str], channel: str) -> str:
        self._of_source(channel)
        said = self._q_setting(args, "slope")
        return "WINDOW" if said == "RFAL" else said

    def _q_trigger_coupling(self, args: list[str], channel: str) -> str:
        self._of_source(channel)
        return self._q_setting(args, "trigger_coupling")

    def _q_xy(self, args: list[str]) -> str:
        self._none(args)
        return "ON" if self.settings.time_mode == "XY" else "OFF"

    # --- Reading a record -------------------------------------------------------

    def _s_points(self, args: list[str]) -> None:
        if args[::2] != ["SP", "NP", "FP"] or not all(
            a.isdecimal() for a in args[1::2]
        ):
            raise _Refused(0)
        self.part = tuple(int(a) for a in args[1::2])

    def _q_points(self, args: list[str]) -> str:
        self._none(args)
        every, points, first = self.part
        return f"SP,{every or self.answers.every_point},NP,{points},FP,{first}"

    def _q_data(self, args: list[str], channel: str) -> bytes:
        """P. 248. While a Single waits there's no record."""
        if args != ["DAT2"]:
            raise _Refused(0)
        front = {
            "SHORT": f"{channel}:WF DAT2,",
            "LONG": f"{channel}:WAVEFORM DAT2,",
            "OFF": "DAT2,",
        }[self.answers.header].encode()
        waits = self._run is not None and self.settings.sweep == "SING"
        record = None if waits else self._memory
        if record is None or channel not in record.channels:
            if self.answers.nothing_there == "words":
                return front + b"\n\n"
            return front + b"#9000000000\n\n"
        every, count, first = self.part
        points = np.arange(first, record.settings.points, max(1, every))
        points = points[: count or None]
        codes = record.at(channel, points)
        where = channel, False, int(points[0]) + 1, int(points[-1]) + 1
        self.reads.append(Read(self._t, *where, record, self.settings, codes))
        self._event("read", channel, new=self.reads[-1])
        data = codes.astype(np.int8).tobytes()
        return front + b"#9%09d" % len(data) + data + b"\n\n"
