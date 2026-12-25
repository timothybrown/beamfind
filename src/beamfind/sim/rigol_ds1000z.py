"""Rigol DS1000Z oscilloscopes over USBTMC, simulated from Rigol's guide alone.

No DS1000Z has been on the bench. Each behaviour here is either what Rigol's
MSO1000Z/DS1000Z Programming Guide (May 2019, PGA19110-1110) says or a guess.
``SIM_ASSUMPTIONS`` is the list of them, each with its page, in
``tests/sim/assumptions/rigol_ds1000z.txt``. Where a guess decides what a driver may
believe, both answers can be played: ``Answers`` has one field for each question.

A scope can show wrong data that looks right. So every acquisition here has a number
and its whole history (``Acquisition``), for tests alone: nothing of it is ever sent.

``SimRigolDS1000Z`` is a DS1054Z, DS1074Z or DS1104Z, the last two also as a Plus. The
models with a generator, and the MSOs, answer ``*IDN?`` and nothing else.
"""

import errno
import hashlib
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from itertools import pairwise
from math import asin, ceil, inf, pi
from typing import Any, Literal

import numpy as np

from beamfind.sim._tek_mso2000_screen import png
from beamfind.sim.rigol_dp800 import _header, _Refused

# Each model, and whether more than its *IDN? is modelled.
MODELS = {
    "DS1054Z": True,
    "DS1074Z": True,
    "DS1104Z": True,
    "DS1074Z Plus": True,
    "DS1104Z Plus": True,
    "DS1074Z-S Plus": False,
    "DS1104Z-S Plus": False,
    "MSO1074Z": False,
    "MSO1104Z": False,
    "MSO1074Z-S": False,
    "MSO1104Z-S": False,
}
CHANNELS = ("CHAN1", "CHAN2", "CHAN3", "CHAN4")
DIVISIONS = 12  # across the screen, p. 2-5
LEVELS = 25  # codes a division, p. 2-228
SCREEN_POINTS = 1200
DEPTHS = (12_000, 120_000, 1_200_000, 12_000_000, 24_000_000)  # one channel on, p. 2-5
MOST_POINTS = {"BYTE": 250_000, "WORD": 125_000}  # a read, p. 2-224
FASTEST = 1e9  # samples a second with one channel on
SLOW_SWEEP = 0.2  # s/div, p. 2-161
AUTO_WAIT_S = 0.1  # then an AUTO sweep triggers by itself
REARM_S = 0.05  # between two acquisitions of a run
FOLLOW_LAG_S = 0.3  # Answers.position_follows, when it's late
REPLY_DELAY_S = 0.05
BYTES_PER_S = 1e6
ERROR_QUEUE_SIZE = 20
SETUP_BYTES = 2077  # the guide's example, p. 2-152
SCREEN = (800, 480)
OFF_CHANNEL_STEP = 7.76  # an owner's reading, not the guide's
# RAW's volts a code against the screen's, by the scale's first digit. 1 fits the
# example on p. 2-230, 5 an owner's reading, and 2 is made up.
RAW_RATIOS = {"1": 1.0332, "2": 1.04, "5": 1.046875}
PROBES = tuple(s * 10.0**p for p in range(-2, 3) for s in (1, 2, 5)) + (1000.0,)

# The first text is the guide's (p. 2-150). The others are SCPI's own.
ERRORS = {
    -113: "Undefined header; command cannot be found",
    -221: "Settings conflict",
    -222: "Data out of range",
    -224: "Illegal parameter value",
    -350: "Queue overflow",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
}

Origin = Literal["server", "panel", "scope", "power"]
Cause = Literal["trigger", "force key", "force command", "auto"]


@dataclass
class Answers:
    """How this scope answers what the guide leaves open, one field a question. The
    defaults are the harder ones for a driver, unless their entry says otherwise.

    What ``:TRIGger:POSition?`` gives:
    - ``waiting_position``: while no trigger has come, -2 (``none``) or still the
      position of the record in memory (``old``).
    - ``filling_position``: from the trigger to the record's end, the new position
      (``new``), or what it gave during the wait (``waiting``).
    - ``auto_position``: for a record that the AUTO sweep made without a trigger, -2
      (``none``) or a position like any other (``real``).
    - ``stopped_position``: after a Stop while a Single waits, where its trigger would
      have come (``planned``), the ``old`` record's position, or -2 (``none``).
    - ``position_follows``: on a stopped scope it's the record's own (``no``), or it
      follows the time settings of now, ``at once`` or ``late``.

    What the memory holds:
    - ``stopped_memory``: a Stop while a Single waits leaves the ``old`` record, one
      ``overwritten`` as far as the wait had filled it, or ``nothing``.
    - ``memory_late_s``: how long after a stop a RAW read still gives the record from
      before.
    - ``early_trigger``: a trigger or a force counts before the part before it is full.
      What's missing in front is older.
    - ``fill_restarts``: a channel, time or depth setting after the trigger starts the
      attempt again.
    - ``clear_empties``: ``:CLEar`` on a stopped scope empties the memory, too.

    What a stopped scope does:
    - ``stale_s``: how long the status still reads STOP after it starts.
    - ``late_stop_s``: how long the status keeps its last word after a stop.
    - ``slow_stop_s``: how long after a Stop a slow sweep takes no time setting.
    - ``stopped_depth``: a new depth ``waits`` for the next start, counts ``at once``
      or is ``ignored``.
    - ``sweep_starts``: a sweep of AUTO or NORMal starts it.

    What a read gives:
    - ``missing_points``: a RAW read of points that aren't there gets no reply
      (``silent``) or an ``empty`` block.
    - ``missing_channel``: a channel that the record doesn't have gets the same, the
      ``older`` record that has it, or ``noise``.
    - ``raw_numbers``: RAW has its ``own`` increment, origin and reference for volts, or
      the ``screen``'s.
    - ``raw_origin``: ``:WAVeform:XORigin?`` in RAW is ``zero``, the time at the
      ``screen``'s left edge or that of the ``record``'s first point.
    - ``numbers_follow``: in RAW, all these numbers go by the settings of ``today``, or
      by those of the ``record``.
    - ``keys_while_reading``: the panel works between two RAW reads.
    - ``line_feed``: a line feed follows a block, other than a picture's.
    - ``recovers_by``: what ends a wedge and drops an unread reply, as on the
      simulated DP800: a USBTMC ``clear``, a ``reopen`` as well, or ``nothing``.
    """

    waiting_position: Literal["none", "old"] = "none"
    filling_position: Literal["new", "waiting"] = "new"
    auto_position: Literal["none", "real"] = "none"
    stopped_position: Literal["planned", "old", "none"] = "planned"
    position_follows: Literal["no", "at once", "late"] = "no"
    stopped_memory: Literal["old", "overwritten", "nothing"] = "old"
    memory_late_s: float = 0.0
    early_trigger: bool = False
    fill_restarts: bool = False
    clear_empties: bool = False
    stale_s: float = 1.4
    late_stop_s: float = 0.0
    slow_stop_s: float = 0.5
    stopped_depth: Literal["waits", "at once", "ignored"] = "waits"
    sweep_starts: bool = True
    missing_points: Literal["silent", "empty"] = "silent"
    missing_channel: Literal["silent", "empty", "older", "noise"] = "silent"
    raw_numbers: Literal["own", "screen"] = "own"
    raw_origin: Literal["zero", "screen", "record"] = "zero"
    numbers_follow: Literal["today", "record"] = "today"
    keys_while_reading: bool = True
    line_feed: bool = True
    recovers_by: Literal["clear", "reopen", "nothing"] = "clear"


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log, in the order things happened.

    ``origin`` is who caused it: the ``server``, the ``panel``, the ``scope`` by
    itself or the ``power`` switch. Kinds: ``write`` and ``query`` (a command as
    received), ``refused`` (it did nothing, with the error's code), ``ignored`` (it
    did nothing and says so nowhere), ``error``, ``key``, ``clear``, ``power``,
    ``change`` (a setting, ``old`` and ``new``), ``start``, ``trigger``, ``stop`` (the
    acquisition's number in ``new``) and ``read`` (its ``Read`` in ``new``).
    """

    t: float
    origin: Origin
    kind: str
    detail: str
    old: Any = None
    new: Any = None


@dataclass(frozen=True)
class Signal:
    """What a test puts on an input, in volts at the probe's tip: a steady ``level``
    (``high``), one ``step`` from ``low`` to ``high`` at a time on the clock, a ``sine``
    between the two or a ``square`` that goes high at every whole cycle of the clock.
    ``noise`` is how many codes a sample can be off, either way."""

    kind: Literal["level", "step", "sine", "square"] = "level"
    high: float = 0.0
    low: float = 0.0
    hz: float = 0.0
    at: float = 0.0
    noise: int = 0

    def volts(self, t: np.ndarray) -> np.ndarray:
        if self.kind == "level":
            return np.full(t.shape, self.high)
        if self.kind == "sine":
            wave = np.sin(2 * pi * (t * self.hz % 1.0))
            return (self.high + self.low + (self.high - self.low) * wave) / 2
        up = t >= self.at if self.kind == "step" else t * self.hz % 1.0 < 0.5
        return np.where(up, self.high, self.low)

    def crosses(self, level: float, slope: str, after: float) -> float:
        """When it next passes ``level``, without its noise. Never is infinity."""
        low, high = sorted((self.low, self.high))
        if self.kind == "level" or not low < level <= high:
            return inf
        falls = self.high < self.low
        if self.kind == "step":
            wanted = slope in ("RFAL", "NEG" if falls else "POS")
            return self.at if wanted and self.at >= after else inf
        up, down = 0.0, 0.5
        if self.kind == "sine":
            up = asin((2 * level - low - high) / (self.high - self.low)) / (2 * pi)
            down = 0.5 - up
        if falls:
            up, down = down, up
        phases = {"POS": (up,), "NEG": (down,), "RFAL": (up, down)}[slope]
        return min((ceil(after * self.hz - p) + p) / self.hz for p in phases)


LINE = Signal("sine", 1.0, -1.0, hz=50.0)


@dataclass(frozen=True)
class Channel:
    on: bool = False
    scale: float = 1.0
    offset: float = 0.0
    probe: float = 10.0
    coupling: str = "DC"
    bandwidth: str = "OFF"
    invert: bool = False
    unit: str = "VOLT"
    vernier: bool = False

    @property
    def scales(self) -> tuple[float, float]:
        return 1e-3 * self.probe, 10 * self.probe

    @property
    def most_offset(self) -> float:
        return (100 if self.scale >= 0.5 * self.probe * (1 - 1e-9) else 2) * self.probe

    def numbers(self, own: bool) -> tuple[float, int, int]:
        """Volts a code, and the codes of the origin and the reference: the screen's, or
        RAW's ``own``."""
        if not own:
            step = self.scale / LEVELS
            return step, round(self.offset / step), 127
        ratio = RAW_RATIOS.get(f"{self.scale / self.probe:e}"[0], RAW_RATIOS["2"])
        step = self.scale / LEVELS * ratio
        return step, int(self.offset / step), int(127 / ratio)

    def sees(self, signal: Signal) -> Signal:
        low, high = signal.low, signal.high
        if signal.kind == "level":
            low = high
        middle = {"AC": (low + high) / 2}.get(self.coupling, 0.0)
        gain = 0 if self.coupling == "GND" else -1 if self.invert else 1
        return replace(signal, low=gain * (low - middle), high=gain * (high - middle))


@dataclass(frozen=True)
class Settings:
    channels: tuple[Channel, ...] = (Channel(on=True), Channel(), Channel(), Channel())
    time_scale: float = 1e-6
    time_offset: float = 0.0
    time_mode: str = "MAIN"
    zoom: bool = False  # the delayed sweep
    depth: int | None = None  # a row of DEPTHS, None for AUTO
    type: str = "NORM"
    averages: int = 2
    sweep: str = "AUTO"
    trigger_type: str = "EDGE"
    source: str = "CHAN1"
    slope: str = "POS"
    level: float = 0.0
    trigger_coupling: str = "DC"
    holdoff: float = 16e-9
    noise_reject: bool = False
    image_colour: str = "ON"
    image_invert: str = "OFF"

    @property
    def names(self) -> tuple[str, ...]:
        """The channels that are on."""
        return tuple(n for n, c in zip(CHANNELS, self.channels, strict=True) if c.on)

    @property
    def share(self) -> int:
        """Among how many the memory and the sampling are split."""
        return {0: 1, 1: 1, 2: 2}.get(len(self.names), 4)

    @property
    def rate(self) -> float:
        most = DEPTHS[-1 if self.depth is None else self.depth] / self.share
        return min(FASTEST / self.share, most / (DIVISIONS * self.time_scale))

    @property
    def points(self) -> int:
        if self.depth is None:
            return round(self.rate * DIVISIONS * self.time_scale)
        return DEPTHS[self.depth] // self.share

    @property
    def length_s(self) -> float:
        return self.points / self.rate

    @property
    def start_s(self) -> float:
        """The first point's time, counted from the trigger."""
        return self.time_offset - self.length_s / 2

    @property
    def position(self) -> int:
        """The point at the trigger, counted from 1. -1: outside the memory."""
        point = round(-self.start_s * self.rate) + 1
        return point if 1 <= point <= self.points else -1

    @property
    def time_offsets(self) -> tuple[float, float]:
        """The limits while it runs."""
        slow = self.time_scale >= SLOW_SWEEP
        return -self.length_s / 2, 10 * self.time_scale if slow else 1.0

    def channel(self, name: str) -> Channel:
        return self.channels[CHANNELS.index(name)]


# What the wait for a trigger takes at once, with no new start.
_TRIGGER_SETTINGS = {
    "sweep",
    "trigger_type",
    "source",
    "slope",
    "level",
    "trigger_coupling",
    "holdoff",
    "noise_reject",
}
_NOISE = np.random.default_rng(1).integers(0, 1 << 30, 10_007)


@dataclass(frozen=True)
class Piece:
    """Points ``first`` up to ``last`` of the memory, counted from 0, and whose they
    are. Point 0 would be ``source``'s sample ``sample``, taken at ``t``."""

    first: int
    last: int
    source: Acquisition
    t: float
    sample: int = 0


@dataclass
class Acquisition:
    """One attempt at a record, and the truth about it: its ``number`` (from 1), when
    it ``began``, ``triggered`` and ``ended`` on the clock, what triggered it (``by``,
    None for nothing), whether it was filled to its end (``whole``), and the settings
    in force. ``pieces`` is what the memory held at its end: its own samples, and
    what was there before behind them, if it was cut short. It's empty if the
    attempt never got into the memory."""

    number: int
    began: float
    settings: Settings
    own_numbers: bool  # Answers.raw_numbers
    signals: Mapping[str, Sequence[tuple[float, Signal]]]
    triggered: float | None = None
    by: Cause | None = None
    ended: float | None = None
    whole: bool = False
    pieces: tuple[Piece, ...] = ()

    @property
    def channels(self) -> tuple[str, ...]:
        return self.settings.names

    @property
    def filled(self) -> tuple[int, int]:
        """Its own points in the memory: the first, counted from 0, and the one after
        the last."""
        own = [p for p in self.pieces if p.source is self]
        return (own[0].first, own[-1].last) if own else (0, 0)

    @property
    def ready(self) -> float:
        """When the part before the trigger is full."""
        return self.began + max(0.0, -self.settings.start_s)

    def codes(self, name: str, first: int = 0, last: int | None = None) -> np.ndarray:
        """What the memory held for one channel. A point that nothing had filled
        is 0."""
        last = self.settings.points if last is None else last
        return self.at(name, np.arange(first, last))

    def at(self, name: str, points: np.ndarray) -> np.ndarray:
        codes = np.zeros(points.shape, np.uint8)
        for piece in self.pieces:
            if name in piece.source.channels:
                here = (points >= piece.first) & (points < piece.last)
                codes[here] = piece.source._sampled(name, piece, points[here])
        return codes

    def volts(self, name: str, codes: np.ndarray | None = None) -> np.ndarray:
        """The same, or some of these ``codes``, in volts by its own settings."""
        step, origin, reference = self.numbers(name)
        codes = self.codes(name) if codes is None else codes
        return (codes.astype(float) - origin - reference) * step

    def numbers(self, name: str) -> tuple[float, int, int]:
        return self.settings.channel(name).numbers(self.own_numbers)

    def _sampled(self, name: str, piece: Piece, points: np.ndarray) -> np.ndarray:
        channel = self.settings.channel(name)
        step, origin, reference = self.numbers(name)
        t = piece.t + points / self.settings.rate
        codes = np.empty(points.shape)
        history = [*self.signals[name], (inf, Signal())]
        draws = piece.sample + points + 1237 * self.number + 411 * CHANNELS.index(name)
        for (since, signal), (until, _) in pairwise(history):
            here = (t >= since) & (t < until)
            clean = np.rint(channel.sees(signal).volts(t[here]) / step)
            noise = _NOISE[draws[here] % len(_NOISE)] % (2 * signal.noise + 1)
            codes[here] = clean + noise - signal.noise
        codes += origin + reference
        return np.clip(codes, 0, 255).astype(np.uint8)


@dataclass(frozen=True, eq=False)
class Read:
    """One block of points as it was sent, for tests alone: when it was asked for, its
    channel and points (counted from 1), whether they're the ``screen``'s or the
    memory's, the acquisition that they came from (None for none) and the settings then.
    """

    t: float
    channel: str
    screen: bool
    first: int
    last: int
    record: Acquisition | None
    settings: Settings
    codes: np.ndarray


def _words(text: str) -> dict[str, str]:
    """Each word as the guide prints it, long and short, with what a query gives."""
    short = {word: re.sub("[a-z]", "", word) for word in text.split()}
    return {w.upper(): s for w, s in short.items()} | {s: s for s in short.values()}


_BOOL = {"ON": True, "1": True, "OFF": False, "0": False}
_SWITCH = {word: "ON" if on else "OFF" for word, on in _BOOL.items()}
_SOURCES = _words("CHANnel1 CHANnel2 CHANnel3 CHANnel4")
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)(E[+-]?\d{1,3})?")
_MODES = _words("NORMal MAXimum RAW")
_FORMATS = _words("BYTE WORD ASCii")
_REALS = {"scale", "offset", "probe", "time_scale", "time_offset", "level", "holdoff"}
_TYPES = "EDGE PULSe RUNT WIND NEDG SLOPe VIDeo PATTern DELay TIMeout DURation SHOLd"

# Each header, the method for its set form and for its query, and what they also take.
_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, ("_q_idn",)),
        ("*CLS", ("_s_clear_errors",), None),
        (":SYSTem:ERRor[:NEXT]", None, ("_q_error",)),
        (":SYSTem:LOCKed", ("_s_locked",), ("_q_locked",)),
        (":SYSTem:SETup", None, ("_q_setup",)),
        (":RUN", ("_s_key", "_start_key"), None),
        (":STOP", ("_s_key", "_stop_key"), None),
        (":SINGle", ("_s_key", "_single"), None),
        (":TFORce", ("_s_key", "_force"), None),
        (":CLEar", ("_s_key", "_clear"), None),
        (":FUNCtion:WRECord:ENABle", None, ("_q_recording",)),
        (":DISPlay:DATA", None, ("_q_screen",)),
        (":ACQuire:SRATe", None, ("_q_rate",)),
        (":ACQuire:MDEPth", ("_s_depth",), ("_q_depth",)),
        (":WAVeform:STARt", ("_s_point", "start"), ("_q_wave", "start")),
        (":WAVeform:STOP", ("_s_point", "stop"), ("_q_wave", "stop")),
        (":WAVeform:SOURce", ("_s_wave", "source", _SOURCES), ("_q_wave", "source")),
        (":WAVeform:MODE", ("_s_wave", "mode", _MODES), ("_q_wave", "mode")),
        (":WAVeform:FORMat", ("_s_wave", "format", _FORMATS), ("_q_wave", "format")),
        (":WAVeform:PREamble", None, ("_q_preamble",)),
        (":WAVeform:XINCrement", None, ("_q_preamble", 4)),
        (":WAVeform:XORigin", None, ("_q_preamble", 5)),
        (":WAVeform:XREFerence", None, ("_q_preamble", 6)),
        (":WAVeform:YINCrement", None, ("_q_preamble", 7)),
        (":WAVeform:YORigin", None, ("_q_preamble", 8)),
        (":WAVeform:YREFerence", None, ("_q_preamble", 9)),
        (":WAVeform:DATA", None, ("_q_data",)),
        (":TIMebase:DELay:ENABle", None, ("_q_setting", "zoom")),
        (":TRIGger:STATus", None, ("_q_status",)),
        (":TRIGger:POSition", None, ("_q_position",)),
        *(
            (pattern, ("_s_setting", name, words), ("_q_setting", name))
            for pattern, name, words in (
                (":CHANnel<n>:DISPlay", "on", _BOOL),
                (":CHANnel<n>:SCALe", "scale", None),
                (":CHANnel<n>:OFFSet", "offset", None),
                (":CHANnel<n>:PROBe", "probe", None),
                (":CHANnel<n>:COUPling", "coupling", _words("AC DC GND")),
                (":CHANnel<n>:BWLimit", "bandwidth", _words("20M OFF")),
                (":CHANnel<n>:INVert", "invert", _BOOL),
                (":CHANnel<n>:UNITs", "unit", _words("VOLTage WATT AMPere UNKNown")),
                (":CHANnel<n>:VERNier", "vernier", _BOOL),
                (":TIMebase[:MAIN]:SCALe", "time_scale", None),
                (":TIMebase[:MAIN]:OFFSet", "time_offset", None),
                (":TIMebase:MODE", "time_mode", _words("MAIN XY ROLL")),
                (":ACQuire:TYPE", "type", _words("NORMal AVERages PEAK HRESolution")),
                (":ACQuire:AVERages", "averages", {str(2**n): 2**n for n in range(1, 11)}),
                (":TRIGger:SWEep", "sweep", _words("AUTO NORMal SINGle")),
                (":TRIGger:MODE", "trigger_type", _words(_TYPES + " RS232 IIC SPI")),
                (":TRIGger:EDGe:SOURce", "source", _SOURCES | {"AC": "AC"}),
                (":TRIGger:EDGe:SLOPe", "slope", _words("POSitive NEGative RFALl")),
                (":TRIGger:EDGe:LEVel", "level", None),
                (":TRIGger:COUPling", "trigger_coupling", _words("AC DC LFReject HFReject")),
                (":TRIGger:HOLDoff", "holdoff", None),
                (":TRIGger:NREJect", "noise_reject", _BOOL),
                (":STORage:IMAGe:COLor", "image_colour", _words("ON OFF")),
                (":STORage:IMAGe:INVERT", "image_invert", _SWITCH),
            )
        ),
    )
)  # fmt: skip


def _nearest_step(value: float, low: float, high: float) -> float:
    """The nearest of 1, 2, 5, 10 and so on from ``low`` to ``high``."""
    steps = [float(f"{s}e{p}") for p in range(-9, 2) for s in (1, 2, 5)]
    near = [s for s in steps if low * 0.999 <= s <= high * 1.001]
    return min(near, key=lambda step: abs(step - value))


def _within(value: float, low: float, high: float) -> float:
    if not low - abs(low) * 1e-9 <= value <= high + abs(high) * 1e-9:
        raise _Refused(-222)
    return value


@dataclass
class _Wave:
    """What ``:WAVeform`` commands have set."""

    source: str = "CHAN1"
    mode: str = "NORM"
    format: str = "BYTE"
    start: int = 1
    stop: int = SCREEN_POINTS


class SimRigolDS1000Z:
    """A DS1000Z as the simulated kernel port drives it (``beamfind.sim.kernel``).

    Give the port the same ``clock``. ``answers`` picks how it behaves where the guide
    is silent, and may be changed at any time.

    For tests: ``acquisitions`` is every attempt at a record since the start,
    ``memory`` the one in the memory (or None), ``reads`` every block of points that was
    sent, ``running`` whether it acquires, and ``log`` what happened. ``put`` changes the signal on an input. The ``panel_``
    methods are a person at the front. They raise ValueError for a value or a setting
    that the scope doesn't have, and do nothing while its keys are locked.
    """

    def __init__(
        self,
        model: str = "DS1054Z",
        *,
        serial: str = "1234567",
        firmware: str = "00.04.03.SP2",
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model = model
        self.serial = serial
        self.firmware = firmware
        self.answers = answers or Answers()
        self.modelled = MODELS[model]
        self.reply_delay_s = REPLY_DELAY_S
        self.bytes_per_s = BYTES_PER_S
        self.keeps_settings = True  # through a power cycle, p. 2-151
        self.signals = {name: [(-inf, Signal())] for name in CHANNELS}
        self._powered = True
        self._unplugged = False
        self.stalled = False
        self.connection = 0
        self._replies: deque[tuple[float, bytes]] = deque()
        self._log: list[SimEvent] = []
        self._acquisitions: list[Acquisition] = []
        self.reads: list[Read] = []
        self.settings = Settings()
        self._origin: Origin = "power"
        self._t = clock()
        self._power_up()

    def _power_up(self) -> None:
        self.errors: list[int] = []
        self.locked = False
        self.recording = False
        self._wave = _Wave()
        self._reading = False  # between two RAW reads
        self._depth_due: tuple[int | None] | None = None
        self._memory: Acquisition | None = None
        self._screen_clear = False
        self._before: tuple[float, Acquisition | None] = (-inf, None)
        self._position = -2  # the record's in memory
        self._places: list[tuple[float, int]] = []  # by the settings, since the stop
        self._last_word = (-inf, "STOP")
        self._stopping_until = -inf
        self._stale_until = -inf
        self._run: Acquisition | None = None
        self._scan_from = -inf
        self._begin(self._t)

    # --- What tests read --------------------------------------------------------

    @property
    def log(self) -> list[SimEvent]:
        with self._lock:
            self._advance()
            return self._log

    @property
    def acquisitions(self) -> list[Acquisition]:
        with self._lock:
            self._advance()
            return self._acquisitions

    @property
    def memory(self) -> Acquisition | None:
        with self._lock:
            self._advance()
            return self._memory

    @property
    def running(self) -> bool:
        with self._lock:
            self._advance()
            return self._run is not None

    def put(self, name: str, signal: Signal) -> None:
        """Change what is on an input from now on. The jump itself isn't an edge that
        a trigger sees: use a ``step`` for one."""
        with self._acting("panel"):
            self._event("change", f"signal on {name}", new=signal)
            self.signals[name].append((self._t, signal))
            self._scan_from = max(self._scan_from, self._t)

    # --- Time, and who acts -----------------------------------------------------

    @contextmanager
    def _acting(self, origin: Origin, t: float | None = None) -> Iterator[None]:
        with self._lock:
            if t is None:
                self._advance()
                t = self.clock()
            self._origin, self._t = origin, t
            yield

    def _event(self, kind: str, detail: str = "", old: Any = None, new: Any = None):
        self._log.append(SimEvent(self._t, self._origin, kind, detail, old, new))

    def _advance(self) -> None:
        """Let triggers come and records fill, each at its own time."""
        now = self.clock()
        while self._powered and (run := self._run) is not None:
            if run.triggered is None:
                due, by = self._next_trigger(run)
                if due > now:
                    return
                with self._acting("scope", due):
                    self._trigger(run, by)
            full = run.triggered + run.settings.start_s + run.settings.length_s
            if full > now:
                return
            with self._acting("scope", full):
                self._complete(run)

    # --- The acquisition --------------------------------------------------------

    def _begin(self, t: float) -> None:
        """Start one attempt. An unfinished one is given up."""
        if self._run is not None:
            self._run.ended = self._t
        due, self._depth_due = self._depth_due, None
        self._replace(running=True, **({} if due is None else {"depth": due[0]}))
        number = len(self._acquisitions) + 1
        own = self.answers.raw_numbers == "own"
        self._run = Acquisition(number, t, self.settings, own, self.signals)
        self._acquisitions.append(self._run)
        self._scan_from = t
        self._event("start", new=number)

    def _next_trigger(self, run: Acquisition) -> tuple[float, Cause]:
        now, due = self.settings, inf
        after = max(self._scan_from, self._ready(run))
        if now.trigger_type == "EDGE" and now.source == "AC":
            due = LINE.crosses(0.0, now.slope, after)
        elif now.trigger_type == "EDGE":
            signal = now.channel(now.source).sees(self.signals[now.source][-1][1])
            due = signal.crosses(now.level, now.slope, after)
        if now.sweep == "AUTO" and due > after + AUTO_WAIT_S:
            return after + AUTO_WAIT_S, "auto"
        return due, "trigger"

    def _ready(self, run: Acquisition) -> float:
        """From when a trigger counts."""
        return run.began if self.answers.early_trigger else run.ready

    def _trigger(self, run: Acquisition, by: Cause) -> None:
        run.triggered, run.by = self._t, by
        self._event("trigger", by, new=run.number)

    def _position_of(self, run: Acquisition) -> int:
        if run.by == "auto" and self.answers.auto_position == "none":
            return -2
        return run.settings.position

    def _own(self, run: Acquisition, last: int) -> Piece:
        lack = round(max(0.0, run.ready - run.triggered) * run.settings.rate)
        return Piece(min(lack, last), last, run, run.triggered + run.settings.start_s)

    def _complete(self, run: Acquisition) -> None:
        own = self._own(run, run.settings.points)
        run.whole = own.first == 0
        self._end(run, "the record is full", (own,))
        if self.settings.sweep != "SING":
            self._begin(self._t + REARM_S)

    def _end(self, run: Acquisition, why: str, own: tuple[Piece, ...] = ()) -> None:
        """End an attempt. With pieces of its own it becomes the record in memory,
        with what they don't cover left as it was."""
        self._last_word = (self._t + self.answers.late_stop_s, self._status())
        self._run, run.ended = None, self._t
        self._event("stop", why, new=run.number)
        self._places = [(self._t, self.settings.position)]
        if own:
            points, old = run.settings.points, self._memory
            first, last = own[0].first, own[-1].last
            behind = old.pieces if old else ()
            front = [replace(p, last=min(p.last, first)) for p in behind]
            rest = [
                replace(p, first=max(p.first, last), last=min(p.last, points))
                for p in behind
            ]
            pieces = (*front, *own, *rest)
            run.pieces = tuple(p for p in pieces if p.first < p.last)
            self._before = (self._t + self.answers.memory_late_s, old)
            self._memory, self._screen_clear = run, False
            if run.triggered is not None:
                self._position = self._position_of(run)

    def _halt(self) -> None:
        """Stop before the record is full."""
        run, points = self._run, self._run.settings.points
        if self._slow():
            self._stopping_until = self._t + self.answers.slow_stop_s
        since = self._t - run.began
        if run.triggered is not None:
            since = self._t - run.triggered - run.settings.start_s
        done = max(0, int(since * run.settings.rate + 1e-6))
        if run.triggered is not None:
            self._end(run, "cut short", (self._own(run, min(done, points)),))
            return
        if self.settings.sweep != "SING":  # the last whole record stays
            self._end(run, "cut short")
            return
        kept, own = self.answers.stopped_memory, ()
        if kept == "overwritten" and done:
            # Round and round until a trigger: the newest lap, then the one before.
            laps, last = divmod(done, points)
            lap_s = run.settings.length_s
            own = (Piece(0, last, run, run.began + laps * lap_s, laps * points),)
            if laps:
                t, sample = run.began + (laps - 1) * lap_s, (laps - 1) * points
                own += (Piece(last, points, run, t, sample),)
        self._end(run, "cut short", own)
        if kept == "nothing":
            self._memory = None
        if self.answers.stopped_position == "planned":
            self._position = run.settings.position
        elif self.answers.stopped_position == "none" or self._memory is None:
            self._position = -2

    def _start(self) -> None:
        if self._run is None:
            self._stale_until = self._t + self.answers.stale_s
        self._begin(self._t)

    def _invalid(self) -> bool:
        """Waveform recording takes run, stop and Single out of action."""
        if self.recording:
            self._event("ignored", "waveform recording is on")
        return self.recording

    def _start_key(self) -> None:
        if not self._invalid() and self._run is None:
            self._start()

    def _stop_key(self) -> None:
        if not self._invalid() and self._run is not None:
            self._halt()

    def _single(self) -> None:
        if not self._invalid():
            self._replace(sweep="SING")
            self._start()

    def _force(self) -> None:
        run = self._run
        waits = run is not None and run.triggered is None
        if waits and self._t >= self._ready(run) and self.settings.sweep != "AUTO":
            server = self._origin == "server"
            self._trigger(run, "force command" if server else "force key")
        else:
            self._event("ignored", "there's no wait to end")

    def _clear(self) -> None:
        if self._run is None:
            self._screen_clear = True
            if self.answers.clear_empties:
                self._memory, self._position = None, -2

    # --- Settings ---------------------------------------------------------------

    def _replace(
        self, channel: str | None = None, running: bool | None = None, **changes: Any
    ) -> bool:
        """Change settings, with whatever has to follow. True if any did."""
        old = self.settings
        if channel is None:
            new = replace(old, **changes)
        else:
            new = self._with_channel(old, channel, **changes)
        new = self._fitted(new, self._run is not None if running is None else running)
        for each in fields(Settings):
            before, after = getattr(old, each.name), getattr(new, each.name)
            if before != after:
                self._event("change", each.name, before, after)
        self.settings = new
        if new.position != old.position:
            self._places.append((self._t, new.position))
        return new != old

    @staticmethod
    def _with_channel(settings: Settings, name: str, **changes: Any) -> Settings:
        old = settings.channel(name)
        new = replace(old, **changes)
        if new.probe != old.probe:
            gain = new.probe / old.probe
            new = replace(new, scale=old.scale * gain, offset=old.offset * gain)
            if settings.source == name:
                settings = replace(settings, level=settings.level * gain)
        most = new.most_offset
        new = replace(new, offset=min(max(new.offset, -most), most))
        at = CHANNELS.index(name)
        channels = (*settings.channels[:at], new, *settings.channels[at + 1 :])
        return replace(settings, channels=channels)

    def _fitted(self, new: Settings, running: bool) -> Settings:
        low, high = new.time_offsets
        if running and not low <= new.time_offset <= high:
            new = replace(new, time_offset=min(max(new.time_offset, low), high))
        if new.source != "AC":
            low, high = self._levels(new)
            new = replace(new, level=min(max(new.level, low), high))
        return new

    @staticmethod
    def _levels(settings: Settings) -> tuple[float, float]:
        channel = settings.channel(settings.source)
        return tuple(edge * channel.scale - channel.offset for edge in (-5, 5))

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        """One setting, by a command or at the panel."""
        now, run = self.settings, self._run
        if name in _REALS:
            value = float(value)
        if name == "sweep" and value == "SING":
            self._single()
            return
        if name == "depth" and run is None and self.answers.stopped_depth != "at once":
            if self.answers.stopped_depth == "ignored":
                self._event("ignored", "a depth on a stopped scope")
            else:
                self._depth_due = (value,)
            return
        if name in ("time_scale", "time_offset") and self._stopping():
            self._event("ignored", "a slow sweep is coming to its stop")
            return
        if name == "scale":
            probe = now.channel(channel).probe
            value = _within(value, *now.channel(channel).scales)
            if not now.channel(channel).vernier:
                value = _nearest_step(value / probe, 1e-3, 10) * probe
        elif name == "offset":
            most = now.channel(channel).most_offset
            _within(value, -most, most)
        elif name == "probe" and value not in PROBES:
            raise _Refused(-224)
        elif name == "time_scale":
            value = _nearest_step(_within(value, 5e-9, 50), 5e-9, 50)
        elif name == "time_offset":
            stopped = -now.length_s, 1 + now.length_s / 2
            _within(value, *(now.time_offsets if run else stopped))
        elif name == "level":
            if now.source == "AC":
                raise _Refused(-221)
            _within(value, *self._levels(now))
        elif name == "holdoff":
            _within(value, 16e-9, 10)
        changed = self._replace(channel, **{name: value})
        if run is None:
            if name == "sweep" and self.answers.sweep_starts:
                self._start_key()
        elif changed and name in _TRIGGER_SETTINGS:
            if run.triggered is None:
                run.settings = self.settings
                self._scan_from = max(self._scan_from, self._t)
        elif changed and (run.triggered is None or self.answers.fill_restarts):
            self._begin(self._t)

    def _slow(self) -> bool:
        now = self.settings
        return now.time_mode == "MAIN" and now.time_scale >= SLOW_SWEEP * (1 - 1e-9)

    def _stopping(self) -> bool:
        """A slow sweep on its way to the stop: a Single's record fills, or a Stop has
        just come."""
        run = self._run
        if run is None:
            return self._t < self._stopping_until
        fills = run.triggered is not None and self.settings.sweep == "SING"
        return fills and self._slow()

    # --- The link (SimDevice) ---------------------------------------------------

    @property
    def gone(self) -> bool:
        with self._lock:
            return self._unplugged or not self._powered

    @gone.setter
    def gone(self, value: bool) -> None:
        """Pull the USB cable, or plug it in again. Everything else goes on."""
        with self._lock:
            if value and not self._unplugged and self._powered:
                self._disconnect()
            self._unplugged = value

    def _disconnect(self) -> None:
        self.connection += 1
        self._recover()

    def _recover(self) -> None:
        self.stalled = False
        self._replies.clear()

    def on_open(self) -> bool:
        """A new descriptor. Returns whether it dropped what was unread."""
        with self._lock:
            if self.answers.recovers_by != "reopen":
                return False
            self._recover()
            return True

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            if not self._replies or self._replies[0][0] > self.clock():
                return None
            ready_at, data = self._replies.popleft()
            if len(data) > max_len:
                self._replies.appendleft((ready_at, data[max_len:]))
            return data[:max_len], len(data) <= max_len

    def reply_pending(self) -> bool:
        with self._lock:
            return bool(self._replies) and self._replies[0][0] > self.clock()

    def on_unanswered_read(self) -> None:
        with self._acting("server"):
            self.stalled = True
            self._link_error(-420)

    def clear(self) -> bool:
        """Returns False if it did nothing, so that a late reply stays late."""
        with self._acting("server"):
            self._event("clear")
            if self.answers.recovers_by == "nothing":
                return False
            self._recover()
            return True

    def stb(self) -> int:
        raise OSError(errno.EIO, "READ_STB isn't known to work on a DS1000Z")

    def handle(self, message: bytes) -> None:
        with self._lock:
            if self.gone or self.stalled:
                return
            for line in message.decode("latin-1").removesuffix("\n").split("\n"):
                if line:
                    with self._acting("server"):
                        if self._replies:
                            self._link_error(-410)
                        self._command(line)

    def _link_error(self, code: int) -> None:
        self._queue(code)
        self._event("error", str(code))

    def _queue(self, code: int) -> None:
        if len(self.errors) < ERROR_QUEUE_SIZE:
            self.errors.append(code)
        else:
            self.errors[-1] = -350

    def _command(self, text: str) -> None:
        header, _, rest = text.upper().partition(" ")
        query = header.endswith("?")
        self._event("query" if query else "write", text)
        if not header.startswith(":WAV"):
            self._reading = False
        try:
            reply = self._run_command(header.removesuffix("?"), query, rest)
        except _Refused as refused:
            self._queue(refused.args[0])
            self._event("refused", str(refused.args[0]))
        else:
            if reply is not None:
                data = reply if isinstance(reply, bytes) else f"{reply}\n".encode()
                takes = self.reply_delay_s + len(data) / self.bytes_per_s
                self._replies.append((self.clock() + takes, data))

    def _run_command(self, header: str, query: bool, rest: str) -> str | bytes | None:
        if ";" not in rest and (self.modelled or header == "*IDN"):
            for pattern, *forms in _COMMANDS:
                found = pattern.fullmatch(header)
                if found and (form := forms[query]):
                    method, *fixed = form
                    args = rest.split(",") if rest else []
                    if not pattern.groups:
                        return getattr(self, method)(args, *fixed)
                    if (name := f"CHAN{found[1]}") in CHANNELS:
                        return getattr(self, method)(args, *fixed, channel=name)
        raise _Refused(-113)

    # --- Commands ---------------------------------------------------------------

    @staticmethod
    def _one(args: list[str], words: Mapping[str, Any] | None) -> Any:
        """The only argument, as one of ``words`` or as a number with no unit."""
        if len(args) == 1:
            if words is None and _NUMBER.fullmatch(args[0]):
                return float(args[0])
            if words is not None and args[0] in words:
                return words[args[0]]
        raise _Refused(-224)

    @staticmethod
    def _none(args: list[str]) -> None:
        if args:
            raise _Refused(-224)

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        return f"RIGOL TECHNOLOGIES,{self.model},{self.serial},{self.firmware}"

    def _s_clear_errors(self, args: list[str]) -> None:
        self._none(args)
        self.errors.clear()

    def _q_error(self, args: list[str]) -> str:
        self._none(args)
        if not self.errors:
            return '0,"No error"'
        code = self.errors.pop()
        return f'{code},"{ERRORS[code]}"'

    def _s_locked(self, args: list[str]) -> None:
        self.locked = self._one(args, _BOOL)

    def _q_locked(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.locked))

    def _q_recording(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.recording))

    def _s_key(self, args: list[str], method: str) -> None:
        """A command that does what a key does."""
        self._none(args)
        getattr(self, method)()

    def _s_setting(
        self, args: list[str], name: str, words: Mapping | None, channel=None
    ) -> None:
        self._assign(name, self._one(args, words), channel)

    def _q_setting(self, args: list[str], name: str, channel=None) -> str:
        self._none(args)
        source = self.settings if channel is None else self.settings.channel(channel)
        value = getattr(source, name)
        if isinstance(value, float):
            return f"{value:.{7 if name.startswith('time') else 6}e}"
        return str(int(value) if isinstance(value, bool) else value)

    def _s_depth(self, args: list[str]) -> None:
        share = self.settings.share
        rows = {str(depth // share): row for row, depth in enumerate(DEPTHS)}
        self._assign("depth", self._one(args, rows | {"AUTO": None}))

    def _q_depth(self, args: list[str]) -> str:
        self._none(args)
        return "AUTO" if self.settings.depth is None else str(self.settings.points)

    def _q_rate(self, args: list[str]) -> str:
        self._none(args)
        return f"{self.settings.rate:.6e}"

    def _q_status(self, args: list[str]) -> str:
        self._none(args)
        return self._status()

    def _status(self) -> str:
        run, (until, word) = self._run, self._last_word
        if run is None:
            return word if self._t < until else "STOP"
        if self._t < self._stale_until:
            return "STOP"
        if run.triggered is not None or self._t < run.began:
            return "TD"
        if self._t < run.ready:
            return "RUN"
        return "AUTO" if self.settings.sweep == "AUTO" else "WAIT"

    def _q_position(self, args: list[str]) -> str:
        self._none(args)
        run, answers = self._run, self.answers
        if run is None:
            place, lag = self._position, FOLLOW_LAG_S
            if answers.position_follows != "no" and place != -2:
                lag *= answers.position_follows == "late"
                due = [place for t, place in self._places if t + lag <= self._t]
                place = due[-1] if due else place
            return str(place)
        if run.triggered is not None and answers.filling_position == "new":
            return str(self._position_of(run))
        return str(self._position if answers.waiting_position == "old" else -2)

    # --- Reading a record -------------------------------------------------------

    def _block(self, data: bytes, digits: int = 9, end: bytes | None = None) -> bytes:
        head = b"#%d%0*d" % (digits, digits, len(data))
        return head + data + (b"\n" * self.answers.line_feed if end is None else end)

    def _short_block(self, data: bytes, end: bytes | None = None) -> bytes:
        """With no more digits for the length than it needs."""
        return self._block(data, len(str(len(data))), end)

    def _q_setup(self, args: list[str]) -> bytes:
        self._none(args)
        settings = repr(self.settings).encode()
        return self._short_block(hashlib.shake_256(settings).digest(SETUP_BYTES))

    def _q_screen(self, args: list[str]) -> bytes:
        now = self.settings
        args = args or [now.image_colour, now.image_invert, "BMP24"]
        if len(args) != 3 or args[0] not in ("ON", "OFF") or args[1] not in _BOOL:
            raise _Refused(-224)
        kind = args[2]
        size = 3 * SCREEN[0] * SCREEN[1]
        if kind == "PNG":
            return self._short_block(png(*SCREEN, bytes(size)), b"\n")
        if kind != "BMP24":
            raise _Refused(-224)
        head = struct.pack("<2sIII", b"BM", size + 54, 0, 54)
        info = struct.pack("<IiiHHIIiiII", 40, *SCREEN, 1, 24, 0, size, 0, 0, 0, 0)
        return self._short_block(head + info + bytes(size), b"\n")

    def _s_wave(self, args: list[str], name: str, words: Mapping) -> None:
        setattr(self._wave, name, self._one(args, words))

    def _q_wave(self, args: list[str], name: str) -> str:
        self._none(args)
        return str(getattr(self._wave, name))

    def _s_point(self, args: list[str], name: str) -> None:
        if len(args) != 1 or not args[0].isdecimal():
            raise _Refused(-224)
        most = self.settings.points if self._raw() else SCREEN_POINTS
        setattr(self._wave, name, int(_within(int(args[0]), 1, most)))

    def _raw(self) -> bool:
        mode = self._wave.mode
        return mode == "RAW" or (mode == "MAX" and self._run is None)

    def _q_preamble(self, args: list[str], only: int | None = None) -> str:
        self._none(args)
        wave, now, raw = self._wave, self.settings, self._raw()
        if raw and self._memory and self.answers.numbers_follow == "record":
            now = self._memory.settings
        volts, origin, reference = now.channel(wave.source).numbers(
            raw and self.answers.raw_numbers == "own"
        )
        if self.answers.missing_channel == "noise" and not self._has(wave.source):
            volts = OFF_CHANNEL_STEP
        step, start = now.time_scale / 100, now.time_offset - 6 * now.time_scale
        if raw:
            starts = {"zero": 0.0, "screen": start, "record": now.start_s}
            step, start = 1 / now.rate, starts[self.answers.raw_origin]
        values = (
            ("BYTE", "WORD", "ASC").index(wave.format),
            ("NORM", "MAX", "RAW").index(wave.mode),
            now.points if raw else SCREEN_POINTS,
            now.averages if now.type == "AVER" else 1,
            f"{step:.6e}",
            f"{start:.6e}",
            0,
            f"{volts:.6e}",
            origin,
            reference,
        )
        return ",".join(map(str, values)) if only is None else str(values[only])

    def _has(self, name: str) -> bool:
        """Whether the record in memory has this channel, or a next one will."""
        return name in (self._memory.channels if self._memory else self.settings.names)

    def _q_data(self, args: list[str]) -> bytes:
        self._none(args)
        wave, raw = self._wave, self._raw()
        first, last, name = wave.start - 1, wave.stop, wave.source
        if wave.format not in MOST_POINTS:
            raise _Refused(-221)  # voltages as text aren't modelled
        self._reading = raw
        until, before = self._before
        record = before if raw and self._t < until else self._memory
        fits = first < last and last - first <= MOST_POINTS[wave.format]
        if record and name not in record.channels:
            answer = self.answers.missing_channel
            if answer == "noise" and fits:
                noise = _NOISE[np.arange(first, last) % len(_NOISE)] % 256
                return self._sent(None, noise.astype(np.uint8))
            if not raw or answer != "older":
                return self._missing(answer)
            has = [a for a in self._acquisitions if a.whole and name in a.channels]
            record = has[-1] if has else None
        total = SCREEN_POINTS if not raw else record.settings.points if record else 0
        shown = self._run is None if raw else not self._screen_clear
        if record is None or not shown or not fits or last > total:
            return self._missing(self.answers.missing_points)
        points = np.arange(first, last)
        codes = record.at(name, points) if raw else self._shown(record, name, points)
        return self._sent(record, codes)

    def _sent(self, record: Acquisition | None, codes: np.ndarray) -> bytes:
        wave, now = self._wave, self.settings
        where = wave.source, not self._raw(), wave.start, wave.stop
        self.reads.append(Read(self._t, *where, record, now, codes))
        self._event("read", wave.source, new=self.reads[-1])
        if wave.format == "WORD":
            codes = codes.astype("<u2")
        return self._block(codes.tobytes())

    def _missing(self, answer: str) -> bytes:
        if answer != "empty":
            raise _Refused(-221)
        return self._block(b"")

    def _shown(self, record: Acquisition, name: str, points: np.ndarray) -> np.ndarray:
        """The record as the screen draws it, by the settings of now."""
        now, then = self.settings, record.settings
        t = now.time_offset + (points / 100 - DIVISIONS / 2) * now.time_scale
        at = np.rint((t - then.start_s) * then.rate).astype(int)
        inside = (at >= 0) & (at < then.points)
        step, origin, reference = now.channel(name).numbers(own=False)
        kept = record.at(name, at)
        volts = record.volts(name, kept)
        codes = np.clip(np.rint(volts / step) + origin + reference, 0, 255)
        if then.channel(name).numbers(own=False) == (step, origin, reference):
            codes = np.where((kept == 0) | (kept == 255), kept, codes)  # cut off
        return np.where(inside, codes, 0).astype(np.uint8)

    # --- The panel and the power switch -------------------------------------------

    def _press(self, key: str) -> bool:
        """Whether the key does anything."""
        if not self._powered:
            raise ValueError("the scope has no power")
        self._event("key", key)
        dead = self._reading and not self.answers.keys_while_reading
        if self.locked or dead:
            self._event("ignored", "the keys are locked")
            return False
        return True

    def _panel_key(self, key: str, action: Callable[[], None]) -> None:
        with self._acting("panel"):
            if self._press(key):
                action()

    def panel_run_stop(self) -> None:
        key = self._start_key if not self.running else self._stop_key
        self._panel_key("Run/Stop", key)

    def panel_single(self) -> None:
        self._panel_key("Single", self._single)

    def panel_force(self) -> None:
        self._panel_key("Force", self._force)

    def panel_clear(self) -> None:
        self._panel_key("Clear", self._clear)

    def panel_set(self, channel: str | None = None, **settings: Any) -> None:
        """Turn a knob or pick from a menu: the fields of ``Settings``, or with a
        channel those of ``Channel``. ``depth`` is a row of ``DEPTHS`` or None."""
        for name, value in settings.items():
            with self._acting("panel"):
                if self._press(f"{channel or ''} {name} {value}".strip()):
                    try:
                        self._assign(name, value, channel)
                    except _Refused:
                        raise ValueError(f"the scope has no {name} {value}") from None

    def panel_record(self, on: bool) -> None:
        """Waveform recording, which only a sweep faster than 200 ms/div has."""
        with self._acting("panel"):
            now = self.settings
            if on and (now.time_mode != "MAIN" or now.time_scale >= SLOW_SWEEP):
                raise ValueError("no waveform recording at this time setting")
            if self._press(f"waveform recording {'on' if on else 'off'}"):
                self.recording = on

    def switch_off(self) -> None:
        with self._acting("power"):
            if self._powered:
                self._event("power", "off")
                if self._run is not None:
                    self._end(self._run, "no power")
                if not self._unplugged:
                    self._disconnect()
                self._powered = False

    def switch_on(self) -> None:
        with self._acting("power"):
            if not self._powered:
                self._powered = True
                self._event("power", "on")
                if not self.keeps_settings:
                    self.settings = Settings()
                self._power_up()

    def power_cycle(self) -> None:
        self.switch_off()
        self.switch_on()
