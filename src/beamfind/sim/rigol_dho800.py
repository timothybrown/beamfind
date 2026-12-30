"""Rigol DHO800 and DHO900 oscilloscopes over USBTMC, simulated from Rigol's guide and
from what owners have published.

None has been on the bench. Each behaviour here is what Rigol's DHO800/DHO900 Programming
Guide PGA39106-1110 says, what an owner found, or a guess. ``SIM_ASSUMPTIONS`` is the list
of them, each with its page, in ``tests/sim/assumptions/rigol_dho800.txt``. Where a guess
decides what a driver may believe, both answers can be played: ``Answers`` has one field
for each question.

What it shares with the other scopes that don't count their recordings, and what tests
can see of a recording, is in ``_scope_records.py``.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import inf
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.sim._rigol_generator import DHO800_BODE, DHO800_OUTPUT, GeneratorInside
from beamfind.sim._scope_records import (
    Acquisition,
    Cause,
    Input,
    Read,
    RecordingScope,
    ScopeSettings,
    nearest_step,
    within,
    words,
)
from beamfind.sim._tek_mso2000_screen import png
from beamfind.sim.rigol_dp800 import _header, _Refused

# Each model, with its analog channels.
MODELS = {f"DHO{name}": 2 if name in (802, 812) else 4 for name in (802, 804, 812, 814)}
MODELS |= {"DHO824": 4, "DHO914": 4, "DHO924": 4}
MODELS |= {"DHO914S": 4, "DHO924S": 4}
CHANNELS = ("CHAN1", "CHAN2", "CHAN3", "CHAN4")
DIVISIONS = 10  # across the screen, p. 408
LEVELS = 7500  # codes a division, p. 410
CODE = 16  # between two codes: 12 bits, at the left end of 16
SCREEN_POINTS = 1000
DEPTHS = {"1000": 1000, "10000": 10_000, "100000": 100_000, "1M": 1_000_000}
DEPTHS |= {"5M": 5_000_000, "10M": 10_000_000, "25M": 25_000_000, "50M": 50_000_000}
LONGEST = {1: 25_000_000, 2: 10_000_000, 4: 5_000_000}  # by the channels on, p. 20
FASTEST = 1.25e9  # samples a second with one channel on
ROLLS_FROM_S = 0.05  # a division, p. 297
SLOW_S = 0.5  # a recording that takes this long shows a STOP in its middle
SCREEN = (1024, 600)
PROBES = tuple(float(f"{s}e{p}") for p in range(-3, 5) for s in (1, 2, 5))
ERROR_QUEUE_SIZE = 20

# The first text is the guide's (p. 268), and the second an owner's. The others are SCPI's.
ERRORS = {
    -113: "Undefined header; command cannot be found",
    -200: "Command execute failed",
    -222: "Data out of range",
    -224: "Illegal parameter value",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
}


@dataclass
class Answers:
    """How this scope answers what the guide leaves open, one field a question. The
    defaults are the harder ones for a driver, unless their entry says otherwise.

    - ``stale_s``: how long the status still reads STOP after it starts.
    - ``false_stop_s``: how long it reads STOP in the middle of a slow recording.
    - ``settles_s``: a Single that comes sooner after a setting begins again this long after it.
    - ``stopped_memory``: a Stop while a Single waits leaves ``nothing``, the ``old``
      recording, or one ``overwritten`` as far as the wait had filled it.
    - ``nothing_there``: a read with no recording gets no reply (``silent``) or an
      ``empty`` block.
    - ``sweep_returns``: after a Single the sweep is what it was before.
    - ``auto_single``: a Single that comes in AUTO ends without an edge.
    - ``deep_depth``: a depth that's too long for the channels is ``cut`` without an
      error, or ``refused``.
    - ``off_source``: a channel that's off is ``refused`` as the source of the points,
      with the old one left chosen, or ``taken``.
    - ``line_feed_apart``: the line feed after a block is a transfer of its own.
    - ``breaks_over``: a USB request for more bytes ends the link until it's plugged in again.
    - ``clear_loses``: a USBTMC clear loses the next answer.
    - ``stopped_time``: a stopped scope's time per division goes no lower than a 250th of
      its recording's (``kept``), or is ``free``.
    - ``slow_stop``: the last point to read of a slow recording that isn't done is ``cut``
      to those so far, or stays ``whole``.
    - ``recovers_by``: what ends a wedge and drops an unread reply, a ``clear`` or also a
      ``reopen``.
    """

    stale_s: float = 1.4
    false_stop_s: float = 0.3
    settles_s: float = 1.4
    stopped_memory: Literal["nothing", "old", "overwritten"] = "nothing"
    nothing_there: Literal["silent", "empty"] = "silent"
    sweep_returns: bool = True
    auto_single: bool = True
    deep_depth: Literal["cut", "refused"] = "cut"
    off_source: Literal["refused", "taken"] = "refused"
    line_feed_apart: bool = True
    breaks_over: float = 24_564
    clear_loses: bool = True
    stopped_time: Literal["kept", "free"] = "kept"
    slow_stop: Literal["cut", "whole"] = "cut"
    recovers_by: Literal["clear", "reopen"] = "clear"
    # No questions here, and as on the DS1000Z.
    early_trigger: ClassVar[bool] = False
    fill_restarts: ClassVar[bool] = False
    sweep_starts: ClassVar[bool] = True


@dataclass(frozen=True)
class Channel(Input):
    """``middle`` is the reference of the points, which the guide doesn't give. No command
    sets it."""

    on: bool = False
    scale: float = 0.05
    offset: float = 0.0
    probe: float = 1.0
    coupling: str = "DC"
    bandwidth: str = "OFF"
    invert: bool = False
    unit: str = "VOLT"
    vernier: bool = False
    middle: int = 32768

    @property
    def scales(self) -> tuple[float, float]:
        return 5e-4 * self.probe, 10 * self.probe

    @property
    def most_offset(self) -> float:
        """P. 74."""
        volts = self.scale / self.probe
        ranges = ((4.999e-4, 0.5), (0.065, 1), (0.26, 8), (2.65, 20), (inf, 100))
        return next(most for up_to, most in ranges if volts <= up_to) * self.probe

    def numbers(self, own: bool) -> tuple[float, int, int]:
        """Volts a code, and the codes of the origin and the reference (p. 410)."""
        step = self.scale / LEVELS
        return step, round(self.offset / step), self.middle


@dataclass(frozen=True)
class Settings(ScopeSettings):
    fastest: ClassVar[float] = FASTEST
    longest: ClassVar[Mapping[int, int]] = LONGEST
    inputs = CHANNELS
    divisions = DIVISIONS
    channels: tuple[Channel, ...] = (Channel(on=True), Channel(), Channel(), Channel())
    time_scale: float = 1e-6
    time_offset: float = 0.0
    time_mode: str = "MAIN"
    xy: bool = False
    roll: bool = True  # allowed, p. 297
    zoom: bool = False
    depth: int | None = 10_000  # None for AUTO
    type: str = "NORM"
    averages: int = 2
    sweep: str = "AUTO"
    trigger_type: str = "EDGE"
    source: str = "CHAN1"
    slope: str = "POS"
    level: float = 0.0
    trigger_coupling: str = "DC"
    holdoff: float = 8e-9
    noise_reject: bool = False

    @property
    def rolls(self) -> bool:
        by_itself = self.roll and self.time_scale >= ROLLS_FROM_S * (1 - 1e-9)
        return self.time_mode == "ROLL" or (by_itself and not self.xy)

    @property
    def most(self) -> int:
        return min(self.depth or inf, self.longest[self.share])

    @property
    def points(self) -> int:
        fastest = self.fastest / self.share * DIVISIONS * self.time_scale
        return min(self.most, round(fastest))

    @property
    def rate(self) -> float:
        return self.points / (DIVISIONS * self.time_scale)

    @property
    def time_offsets(self) -> tuple[float, float]:
        """The limits while it runs (p. 292)."""
        div = self.time_scale
        ends = ((0.01, 1.0), (9.999, 100 * div), (199.99, 1000.0), (inf, 5 * div))
        return -5 * div, next(most for up_to, most in ends if div <= up_to)


class Record(Acquisition):
    """One attempt at a record, in codes of 16 bits without a sign."""

    kind = np.uint16
    ends = 0, 65536 - CODE

    @classmethod
    def coded(cls, clean: np.ndarray, noise: np.ndarray, middle: float) -> np.ndarray:
        whole = np.rint((clean + middle) / CODE) + noise
        return np.clip(whole * CODE, *cls.ends)


_BOOL = {"ON": True, "1": True, "OFF": False, "0": False}
_SOURCES = words("CHANnel1 CHANnel2 CHANnel3 CHANnel4")
_REALS = {"scale", "offset", "probe", "time_scale", "time_offset", "level", "holdoff"}
_TYPES = "EDGE PULSe SLOPe VIDeo PATTern DURation TIMeout RUNT WINDow DELay SETup NEDGe"
_COUNTS = {str(2**n): 2**n for n in range(1, 17)}

# Each header, the method for its set form and for its query, and what they also take.
_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, ("_q_idn",)),
        ("*OPC", None, ("_q_opc",)),
        (":SYSTem:ERRor[:NEXT]", None, ("_q_error",)),
        (":SYSTem:LOCKed", ("_s_locked",), ("_q_locked",)),
        (":RUN", ("_s_key", "_start_key"), None),
        (":STOP", ("_s_key", "_stop_key"), None),
        (":SINGle", ("_s_key", "_single"), None),
        (":TFORce", ("_s_key", "_force"), None),
        (":DISPlay:DATA", None, ("_q_screen",)),
        (":ACQuire:SRATe", None, ("_q_rate",)),
        (":ACQuire:MDEPth", ("_s_setting", "depth", DEPTHS | {"AUTO": None}), ("_q_depth",)),
        (":TRIGger:STATus", None, ("_q_status",)),
        (":TRIGger:POSition", None, ("_q_position",)),
        (":WAVeform:PREamble", None, ("_q_preamble",)),
        (":WAVeform:DATA", None, ("_q_data",)),
        *(
            (pattern, ("_s_wave", name, names), ("_q_wave", name))
            for pattern, name, names in (
                (":WAVeform:SOURce", "source", _SOURCES),
                (":WAVeform:MODE", "mode", words("NORMal MAXimum RAW")),
                (":WAVeform:FORMat", "format", words("BYTE WORD ASCii")),
                (":WAVeform:POINts", "points", None),
                (":WAVeform:STARt", "start", None),
                (":WAVeform:STOP", "stop", None),
            )
        ),
        *(
            (pattern, ("_s_setting", name, names), ("_q_setting", name))
            for pattern, name, names in (
                (":CHANnel<n>:DISPlay", "on", _BOOL),
                (":CHANnel<n>:SCALe", "scale", None),
                (":CHANnel<n>:OFFSet", "offset", None),
                (":CHANnel<n>:PROBe", "probe", None),
                (":CHANnel<n>:COUPling", "coupling", words("AC DC GND")),
                (":CHANnel<n>:BWLimit", "bandwidth", words("20M OFF")),
                (":CHANnel<n>:INVert", "invert", _BOOL),
                (":CHANnel<n>:UNITs", "unit", words("VOLTage WATT AMPere UNKNown")),
                (":CHANnel<n>:VERNier", "vernier", _BOOL),
                (":TIMebase[:MAIN]:SCALe", "time_scale", None),
                (":TIMebase[:MAIN]:OFFSet", "time_offset", None),
                (":TIMebase:MODE", "time_mode", words("MAIN ROLL")),
                (":TIMebase:XY:ENABle", "xy", _BOOL),
                (":TIMebase:ROLL", "roll", {"0": False, "1": True}),
                (":TIMebase:DELay:ENABle", "zoom", _BOOL),
                (":ACQuire:TYPE", "type", words("NORMal PEAK AVERages ULTRa")),
                (":ACQuire:AVERages", "averages", _COUNTS),
                (":TRIGger:SWEep", "sweep", words("AUTO NORMal SINGle")),
                (":TRIGger:MODE", "trigger_type", words(_TYPES + " RS232 IIC SPI CAN")),
                (":TRIGger:EDGE:SOURce", "source", _SOURCES | {"EXT": "EXT"}),
                (":TRIGger:EDGE:SLOPe", "slope", words("POSitive NEGative RFALl")),
                (":TRIGger:EDGE:LEVel", "level", None),
                (":TRIGger:COUPling", "trigger_coupling", words("AC DC LFReject HFReject")),
                (":TRIGger:HOLDoff", "holdoff", None),
                (":TRIGger:NREJect", "noise_reject", _BOOL),
            )
        ),
    )
)  # fmt: skip


@dataclass
class _Wave:
    """What ``:WAVeform`` commands have set."""

    source: str = "CHAN1"
    mode: str = "NORM"
    format: str = "BYTE"
    points: int = SCREEN_POINTS
    start: int = 1
    stop: int = SCREEN_POINTS


class SimRigolDHO800(GeneratorInside, RecordingScope):
    """A DHO800 or DHO900. See ``RecordingScope`` for what tests can do with it."""

    family = "DHO800"
    channel_word = "CHAN"
    mains = "EXT"  # which has a sine of 50 Hz on it here
    level_divisions = 4.5  # p. 306
    commands = _COMMANDS
    models = MODELS
    probes = PROBES
    points_as = "WORD"
    fastest_s, slowest_s = 5e-9, 500
    generator_command, bode_command = DHO800_OUTPUT, DHO800_BODE
    factory = Settings
    acquisition = Record

    def __init__(
        self,
        model: str = "DHO804",
        *,
        serial: str = "1234567",
        firmware: str = "00.01.05",
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
    ) -> None:
        self.channels = CHANNELS[: self.models[model]]
        self._broken = False  # the USB link, until it's plugged in again
        super().__init__(model, serial, firmware, clock, answers or Answers())

    def _power_up(self) -> None:
        self.errors: list[int] = []
        self._wave = _Wave()
        self._back_to = "AUTO"  # the sweep from before a Single
        self._set_at = -inf
        self._lost = False  # the next answer
        self._in_block = False  # the answer on its way is a block
        super()._power_up()

    # --- The acquisition --------------------------------------------------------

    def _single(self) -> None:
        if self.settings.rolls:
            self._event("ignored", "no Single while it rolls")
            return
        if self.settings.sweep != "SING":
            self._back_to = self.settings.sweep
        super()._single()
        settled = self._set_at + self.answers.settles_s
        if settled > self._t:
            self._begin(settled)

    def _next_trigger(self, run: Acquisition) -> tuple[float, Cause]:
        due, by = super()._next_trigger(run)
        after = max(self._scan_from, run.ready) + 0.1
        single = self.settings.sweep == "SING" and self._back_to == "AUTO"
        if single and self.answers.auto_single and due > after:
            return after, "auto"
        return due, by

    def _complete(self, run: Acquisition) -> None:
        super()._complete(run)
        if self.settings.sweep == "SING" and self.answers.sweep_returns:
            self._replace(sweep=self._back_to)

    # --- Settings ---------------------------------------------------------------

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        """One setting, by a command or at the panel."""
        now = self.settings
        if name in _REALS:
            value = float(value)
        if name == "sweep" and value == "SING":
            self._single()
            return
        if name == "scale":
            probe = now.channel(channel).probe
            value = within(value, *now.channel(channel).scales)
            if not now.channel(channel).vernier:
                ends = (end / probe for end in now.channel(channel).scales)
                value = nearest_step(value / probe, *ends) * probe
        elif name == "offset":
            most = now.channel(channel).most_offset
            within(value, -most, most)
        elif name == "probe" and value not in self.probes:
            raise _Refused(-224)
        elif name == "time_scale":
            ends = self.fastest_s, self.slowest_s
            value = nearest_step(within(value, *ends), *ends)
            held = None if self.running else self._memory
            if held and self.answers.stopped_time == "kept":
                value = max(value, held.settings.time_scale / 250)
        elif name == "time_offset":
            within(value, *now.time_offsets)
        elif name == "level" and now.source != self.mains:
            within(value, *self._levels(now))
        elif name == "holdoff":
            within(value, 8e-9, 10)
        elif name == "depth" and (value or 0) > now.longest[now.share]:
            if self.answers.deep_depth == "refused":
                raise _Refused(-222)
            value = now.longest[now.share]
        elif name == "source" and value not in (*self.channels, self.mains):
            raise _Refused(-224)
        self._set_at = self._t
        self._change(name, value, channel)

    # --- The link (SimDevice) ---------------------------------------------------

    def _recover(self) -> None:
        if not self._broken:
            super()._recover()

    def _disconnect(self) -> None:
        self._broken = False
        super()._disconnect()

    def on_read_request(self, size: int) -> None:
        with self._lock:
            if size > self.answers.breaks_over:
                self._replies.clear()
                self._broken = self.stalled = True

    def clear(self) -> bool:
        self._lost = self.answers.clear_loses
        return super().clear()

    def _queue(self, code: int) -> None:
        self.errors = [*self.errors, code][-ERROR_QUEUE_SIZE:]

    def _command(self, text: str) -> None:
        waiting = len(self._replies)
        super()._command(text)
        if len(self._replies) > waiting:
            self._in_block = self._replies[-1][1][:1] == b"#"
            if self._lost:
                self._replies.pop()
                self._lost = False

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            left = len(self._replies[0][1]) if self._replies else 0
            if left > 1 and self._in_block and self.answers.line_feed_apart:
                max_len = min(max_len, left - 1)
            return super().next_transfer(max_len)

    # --- Commands ---------------------------------------------------------------

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        return f"RIGOL TECHNOLOGIES,{self.model},{self.serial},{self.firmware}"

    def _q_opc(self, args: list[str]) -> str:
        self._none(args)
        return "0"

    def _q_error(self, args: list[str]) -> str:
        self._none(args)
        code = self.errors.pop(0) if self.errors else 0
        return f'{code},"{ERRORS.get(code, "No error")}"'

    def _s_locked(self, args: list[str]) -> None:
        self.locked = self._one(args, _BOOL)

    def _q_locked(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.locked))

    def _s_setting(
        self, args: list[str], name: str, words: Mapping | None, channel=None
    ) -> None:
        self._assign(name, self._one(args, words), channel)

    def _q_setting(self, args: list[str], name: str, channel=None) -> str:
        self._none(args)
        source = self.settings if channel is None else self.settings.channel(channel)
        value = getattr(source, name)
        if name == "probe":
            return f"{value:g}"
        if isinstance(value, float):
            return f"{value:.6E}"
        return str(int(value) if isinstance(value, bool) else value)

    def _q_depth(self, args: list[str]) -> str:
        self._none(args)
        return f"{self.settings.most:.3E}"

    def _q_rate(self, args: list[str]) -> str:
        self._none(args)
        return f"{self.settings.rate:.6E}"

    def _q_position(self, args: list[str]) -> str:
        """The guide's example (p. 305). What it means isn't said."""
        self._none(args)
        return "0.000E+00"

    def _q_status(self, args: list[str]) -> str:
        self._none(args)
        run, now = self._run, self.settings
        if run is None or self._t < self._stale_until:
            return "STOP"
        if now.rolls or (self._t < run.ready and run.triggered is None):
            return "RUN"
        if run.triggered is None:
            return "AUTO" if now.sweep == "AUTO" else "WAIT"
        slow = now.sweep == "SING" and run.settings.length_s >= SLOW_S
        early = self._t < run.triggered + self.answers.false_stop_s
        return "TD" if not slow else "STOP" if early else "WAIT"

    def _q_screen(self, args: list[str]) -> bytes:
        if args != ["PNG"]:
            raise _Refused(-224)  # nothing else is modelled
        noise = np.random.default_rng(2).bytes(3 * SCREEN[0] * SCREEN[1] // 16)
        return self._block(png(*SCREEN, noise + bytes(15 * len(noise))))

    # --- The points of the screen -----------------------------------------------

    @staticmethod
    def _block(data: bytes) -> bytes:
        return b"#9%09d" % len(data) + data + b"\n"

    def _s_wave(self, args: list[str], name: str, words: Mapping | None) -> None:
        value = self._one(args, words)
        if words is None:
            value = int(within(value, 1, SCREEN_POINTS))
            run, length_s = self._run, DIVISIONS * self.settings.time_scale
            slow = run is not None and length_s >= SLOW_S
            if name == "stop" and slow and self.answers.slow_stop == "cut":
                so_far = int((self._t - run.began) / length_s * SCREEN_POINTS)
                value = min(value, max(1, so_far))
        elif name == "source" and not (
            self.settings.channel(value).on or self.answers.off_source == "taken"
        ):
            raise _Refused(-200)
        setattr(self._wave, name, value)

    def _q_wave(self, args: list[str], name: str) -> str:
        self._none(args)
        return str(getattr(self._wave, name))

    def _q_preamble(self, args: list[str]) -> str:
        """P. 413, and an increment of p. 408."""
        self._none(args)
        wave, now = self._wave, self.settings
        volts, origin, reference = now.channel(wave.source).numbers(own=False)
        values = (
            ("BYTE", "WORD", "ASC").index(wave.format),
            ("NORM", "MAX", "RAW").index(wave.mode),
            min(wave.points, wave.stop - wave.start + 1),
            now.averages if now.type == "AVER" else 1,
            f"{now.time_scale / 100:.6E}",
            f"{now.time_offset - DIVISIONS / 2 * now.time_scale:.6E}",
            "0.000000E+00",
            f"{volts:.6E}",
            origin,
            reference,
        )
        return ",".join(map(str, values))

    def _q_data(self, args: list[str]) -> bytes:
        self._none(args)
        wave, record = self._wave, self._memory
        if (wave.mode, wave.format) != ("NORM", self.points_as):
            raise _Refused(-200)  # nothing else is modelled
        last = min(wave.stop, wave.start - 1 + wave.points)
        if record is None or wave.source not in record.channels or wave.start > last:
            if self.answers.nothing_there == "silent":
                raise _Refused(-200)
            return self._block(b"")
        codes = self._shown(record, wave.source, np.arange(wave.start - 1, last))
        where = wave.source, True, wave.start, last
        self.reads.append(Read(self._t, *where, record, self.settings, codes))
        self._event("read", wave.source, new=self.reads[-1])
        return self._block(
            codes.astype("<u2" if self.points_as == "WORD" else "u1").tobytes()
        )
