"""Rigol DS1000Z oscilloscopes over USBTMC, simulated from Rigol's guide alone.

No DS1000Z has been on the bench. Each behaviour here is either what Rigol's
MSO1000Z/DS1000Z Programming Guide (May 2019, PGA19110-1110) says or a guess. That of the
DS1000Z-E is its DS1000Z-E Programming Guide (April 2020, PGA27101-1110).
``SIM_ASSUMPTIONS`` is the list of them, each with its page, in
``tests/sim/assumptions/rigol_ds1000z.txt``. Where a guess decides what a driver may
believe, both answers can be played: ``Answers`` has one field for each question.

What it shares with the other scopes that don't count their recordings, and what tests
can see of a recording, is in ``_scope_records.py``.

``SimRigolDS1000Z`` is a DS1054Z, DS1074Z or DS1104Z, the last two also as a Plus or an S
Plus, whose generator is in ``_rigol_generator.py``, or a DS1202Z-E or DS1102Z-E. The MSOs
answer ``*IDN?`` and nothing else.
"""

import hashlib
import struct
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import inf
from typing import Any, Literal

import numpy as np

from beamfind.sim._rigol_generator import DS1000Z_OUTPUT, GeneratorInside
from beamfind.sim._scope_records import (
    NOISE,
    Acquisition,
    Input,
    Piece,
    Read,
    RecordingScope,
    ScopeSettings,
    nearest_step,
    within,
    words,
)
from beamfind.sim._tek_mso2000_screen import png
from beamfind.sim.rigol_dp800 import _header, _Refused

# Each model, and whether more than its *IDN? is modelled.
MODELS = {
    "DS1054Z": True,
    "DS1074Z": True,
    "DS1104Z": True,
    "DS1074Z Plus": True,
    "DS1104Z Plus": True,
    "DS1074Z-S Plus": True,
    "DS1104Z-S Plus": True,
    "DS1202Z-E": True,
    "DS1102Z-E": True,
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
FOLLOW_LAG_S = 0.3  # Answers.position_follows, when it's late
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
    - ``cut_after``: over USB, an answer to a request for more bytes than this ends after
      them, and the rest is lost.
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
    cut_after: float = 52
    recovers_by: Literal["clear", "reopen", "nothing"] = "clear"


@dataclass(frozen=True)
class Channel(Input):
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


@dataclass(frozen=True)
class Settings(ScopeSettings):
    inputs = CHANNELS
    divisions = DIVISIONS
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
    def rate(self) -> float:
        most = DEPTHS[-1 if self.depth is None else self.depth] / self.share
        return min(FASTEST / self.share, most / (DIVISIONS * self.time_scale))

    @property
    def points(self) -> int:
        if self.depth is None:
            return round(self.rate * DIVISIONS * self.time_scale)
        return DEPTHS[self.depth] // self.share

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


_BOOL = {"ON": True, "1": True, "OFF": False, "0": False}
_SWITCH = {word: "ON" if on else "OFF" for word, on in _BOOL.items()}
_SOURCES = words("CHANnel1 CHANnel2 CHANnel3 CHANnel4")
_MODES = words("NORMal MAXimum RAW")
_FORMATS = words("BYTE WORD ASCii")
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
                (":CHANnel<n>:COUPling", "coupling", words("AC DC GND")),
                (":CHANnel<n>:BWLimit", "bandwidth", words("20M OFF")),
                (":CHANnel<n>:INVert", "invert", _BOOL),
                (":CHANnel<n>:UNITs", "unit", words("VOLTage WATT AMPere UNKNown")),
                (":CHANnel<n>:VERNier", "vernier", _BOOL),
                (":TIMebase[:MAIN]:SCALe", "time_scale", None),
                (":TIMebase[:MAIN]:OFFSet", "time_offset", None),
                (":TIMebase:MODE", "time_mode", words("MAIN XY ROLL")),
                (":ACQuire:TYPE", "type", words("NORMal AVERages PEAK HRESolution")),
                (":ACQuire:AVERages", "averages", {str(2**n): 2**n for n in range(1, 11)}),
                (":TRIGger:SWEep", "sweep", words("AUTO NORMal SINGle")),
                (":TRIGger:MODE", "trigger_type", words(_TYPES + " RS232 IIC SPI")),
                (":TRIGger:EDGe:SOURce", "source", _SOURCES | {"AC": "AC", "EXT": "EXT"}),
                (":TRIGger:EDGe:SLOPe", "slope", words("POSitive NEGative RFALl")),
                (":TRIGger:EDGe:LEVel", "level", None),
                (":TRIGger:COUPling", "trigger_coupling", words("AC DC LFReject HFReject")),
                (":TRIGger:HOLDoff", "holdoff", None),
                (":TRIGger:NREJect", "noise_reject", _BOOL),
                (":STORage:IMAGe:COLor", "image_colour", words("ON OFF")),
                (":STORage:IMAGe:INVERT", "image_invert", _SWITCH),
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
    start: int = 1
    stop: int = SCREEN_POINTS


class SimRigolDS1000Z(GeneratorInside, RecordingScope):
    """A DS1000Z. See ``RecordingScope`` for what tests can do with it."""

    family = "DS1000Z"
    channels = CHANNELS
    channel_word = "CHAN"
    mains = "AC"
    level_divisions = 5
    commands = _COMMANDS
    generator_command, generator_says = DS1000Z_OUTPUT, ("OFF", "ON")
    factory = Settings

    def __init__(
        self,
        model: str = "DS1054Z",
        *,
        serial: str = "1234567",
        firmware: str = "00.04.03.SP2",
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
    ) -> None:
        answers = answers or Answers()
        self.two = model.endswith("-E")
        self.channels = CHANNELS[:2] if self.two else CHANNELS
        super().__init__(model, serial, firmware, clock, answers, MODELS[model])

    def _power_up(self) -> None:
        self.errors: list[int] = []
        self.recording = False
        self._wave = _Wave()
        self._reading = False  # between two RAW reads
        self._depth_due: tuple[int | None] | None = None
        self._screen_clear = False
        self._before: tuple[float, Acquisition | None] = (-inf, None)
        self._position = -2  # the record's in memory
        self._places: list[tuple[float, int]] = []  # by the settings, since the stop
        self._last_word = (-inf, "STOP")
        self._stopping_until = -inf
        super()._power_up()

    def on_read_request(self, size: int) -> None:
        """Only USB asks this way."""
        with self._lock:
            if self._replies and size > self.answers.cut_after:
                ready_at, data = self._replies[0]
                self._replies[0] = ready_at, data[: int(self.answers.cut_after)]

    @property
    def own_numbers(self) -> bool:
        return self.answers.raw_numbers == "own"

    # --- The acquisition --------------------------------------------------------

    def _due(self) -> dict[str, Any]:
        due, self._depth_due = self._depth_due, None
        return {} if due is None else {"depth": due[0]}

    def _position_of(self, run: Acquisition) -> int:
        if run.by == "auto" and self.answers.auto_position == "none":
            return -2
        return run.settings.position

    def _end(self, run: Acquisition, why: str, own: tuple[Piece, ...] = ()) -> None:
        self._last_word = (self._t + self.answers.late_stop_s, self._status())
        old = self._memory
        super()._end(run, why, own)
        self._places = [(self._t, self.settings.position)]
        if own:
            self._before = (self._t + self.answers.memory_late_s, old)
            self._screen_clear = False
            if run.triggered is not None:
                self._position = self._position_of(run)

    def _halt(self) -> bool:
        run = self._run
        if self._slow():
            self._stopping_until = self._t + self.answers.slow_stop_s
        waited = super()._halt()
        if waited and self.answers.stopped_position == "planned":
            self._position = run.settings.position
        elif waited and (
            self.answers.stopped_position == "none" or self._memory is None
        ):
            self._position = -2
        return waited

    def _invalid(self) -> bool:
        """Waveform recording takes run, stop and Single out of action."""
        if self.recording:
            self._event("ignored", "waveform recording is on")
        return self.recording

    def _start_key(self) -> None:
        if not self._invalid():
            super()._start_key()

    def _stop_key(self) -> None:
        if not self._invalid():
            super()._stop_key()

    def _single(self) -> None:
        if not self._invalid():
            super()._single()

    def _clear(self) -> None:
        if self._run is None:
            self._screen_clear = True
            if self.answers.clear_empties:
                self._memory, self._position = None, -2

    # --- Settings ---------------------------------------------------------------

    def _replace(
        self, channel: str | None = None, running: bool | None = None, **changes: Any
    ) -> bool:
        old = self.settings
        changed = super()._replace(channel, running, **changes)
        if self.settings.position != old.position:
            self._places.append((self._t, self.settings.position))
        return changed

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
            value = within(value, *now.channel(channel).scales)
            if not now.channel(channel).vernier:
                value = nearest_step(value / probe, 1e-3, 10) * probe
        elif name == "offset":
            most = now.channel(channel).most_offset
            within(value, -most, most)
        elif name == "probe" and value not in PROBES:
            raise _Refused(-224)
        elif name == "time_scale":
            fastest = 2e-9 if self.two else 5e-9
            value = nearest_step(within(value, fastest, 50), fastest, 50)
        elif name == "time_offset":
            stopped = -now.length_s, 1 + now.length_s / 2
            within(value, *(now.time_offsets if run else stopped))
        elif name == "level":
            if now.source not in now.inputs:
                raise _Refused(-221)
            within(value, *self._levels(now))
        elif name == "holdoff":
            within(value, 16e-9, 10)
        self._change(name, value, channel)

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

    def _queue(self, code: int) -> None:
        if len(self.errors) < ERROR_QUEUE_SIZE:
            self.errors.append(code)
        else:
            self.errors[-1] = -350

    def _command(self, text: str) -> None:
        if not text.upper().startswith(":WAV"):
            self._reading = False
        super()._command(text)

    # --- Commands ---------------------------------------------------------------

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        return f"RIGOL TECHNOLOGIES,{self.model},{self.serial},{self.firmware}"

    def _s_clear_errors(self, args: list[str]) -> None:
        self._none(args)
        self.errors.clear()

    def _q_error(self, args: list[str]) -> str | None:
        self._none(args)
        if not self.errors:
            return '0,"No error"'
        code = self.errors.pop()
        return None if self.two else f'{code},"{ERRORS[code]}"'

    def _s_locked(self, args: list[str]) -> None:
        self.locked = self._one(args, _BOOL)

    def _q_locked(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.locked))

    def _q_recording(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.recording))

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
        setattr(self._wave, name, int(within(int(args[0]), 1, most)))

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
                noise = NOISE[np.arange(first, last) % len(NOISE)] % 256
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

    # --- The panel and the power switch -------------------------------------------

    def _keys_dead(self) -> bool:
        return self.locked or (self._reading and not self.answers.keys_while_reading)

    def panel_clear(self) -> None:
        self._panel_key("Clear", self._clear)

    def panel_record(self, on: bool) -> None:
        """Waveform recording, which only a sweep faster than 200 ms/div has."""
        with self._acting("panel"):
            now = self.settings
            if on and (now.time_mode != "MAIN" or now.time_scale >= SLOW_SWEEP):
                raise ValueError("no waveform recording at this time setting")
            if self._press(f"waveform recording {'on' if on else 'off'}"):
                self.recording = on
