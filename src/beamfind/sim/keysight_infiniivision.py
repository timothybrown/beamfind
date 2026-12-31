"""Keysight's InfiniiVision 2000 X, 3000 X and 3000T oscilloscopes, simulated from their
programmer's guides alone.

None of them has been on the bench. Each behaviour here is what a guide says, what an owner
has published, or a guess. ``SIM_ASSUMPTIONS`` is the list of them, each with its page, in
``tests/sim/assumptions/keysight_infiniivision.txt``. ``Answers`` has a field for each
question where a guess decides what a driver may believe.

What it shares with the other scopes that don't count their recordings, and what tests
can see of a recording, is in ``_scope_records.py``.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.sim._rigol_generator import GeneratorInside
from beamfind.sim._scope_records import (
    Acquisition,
    Cause,
    Input,
    Read,
    RecordingScope,
    ScopeSettings,
    nearest_step,
    words,
)
from beamfind.sim._tek_mso2000_screen import png
from beamfind.sim.rigol_dp800 import _header, _Refused

CHANNELS = ("CHAN1", "CHAN2", "CHAN3", "CHAN4")
DIVISIONS = 10  # across the screen, p. 645
# Codes a division, where p. 744 has 32, and the screen's middle.
LEVELS, MIDDLE = 25, 128
CONDENSED = 62_500  # points of the measurement record at most, p. 742
FASTEST = 2e9  # samples a second with one channel on
SCREEN = (800, 480)
RUNS, WAITS, KEY, POWER_ON = 8, 32, 64, 128  # bits, pp. 145 and 185


@dataclass
class Answers:
    """How this scope answers what the guides leave open, one field a question. The
    defaults are the harder ones for a driver.

    - ``forced_mark``: a forced trigger sets the trigger's mark, too.
    - ``single_in_auto``: a single in AUTO ``waits`` for its trigger, or ``ends`` by itself.
    - ``single_clears``: a single empties the memory, not only the screen.
    - ``stale_s``: how long the condition still reads stopped after a start.
    - ``short_preamble``: how many of the next preambles are only +0.
    - ``mode_by_points``: asking for all points sets the points' mode to MAXimum.
    - ``pairs_as_points``: in peak mode a pair counts as one point, and both of its values
      come.
    - ``without_a_record``: a read of points that aren't there gets no answer (``silent``)
      or an ``empty`` block.
    - ``recovers_by``: what ends a wedge and drops an unread reply, a USBTMC ``clear``, a
      ``reopen`` as well, or ``nothing``.
    """

    forced_mark: bool = False
    single_in_auto: Literal["waits", "ends"] = "waits"
    single_clears: bool = True
    stale_s: float = 1.4
    short_preamble: int = 1
    mode_by_points: bool = True
    pairs_as_points: bool = True
    without_a_record: Literal["silent", "empty"] = "silent"
    recovers_by: Literal["clear", "reopen", "nothing"] = "clear"
    # No questions here, and as on the DS1000Z.
    early_trigger: ClassVar[bool] = False
    fill_restarts: ClassVar[bool] = False
    sweep_starts: ClassVar[bool] = False
    stopped_memory: ClassVar[str] = "old"


@dataclass(frozen=True)
class Channel(Input):
    on: bool = False
    scale: float = 5.0
    offset: float = 0.0  # what the screen's middle stands for, p. 247
    probe: float = 10.0
    coupling: str = "DC"
    limit: bool = False
    invert: bool = False
    unit: str = "VOLT"
    fine: bool = False
    impedance: str = "ONEM"
    protection: str = "NORM"

    @property
    def most_offset(self) -> float:
        return 25 * self.scale

    def numbers(self, own: bool) -> tuple[float, float, int]:
        """Volts a code, and the codes of the offset and of the middle."""
        step = self.scale / LEVELS
        return step, -self.offset / step, MIDDLE


@dataclass(frozen=True)
class Settings(ScopeSettings):
    """As after a reset (p. 627). In ``sweep`` SING stands for a single."""

    inputs = CHANNELS
    divisions = DIVISIONS
    channels: tuple[Channel, ...] = (Channel(on=True), Channel(), Channel(), Channel())
    time_scale: float = 1e-4
    time_offset: float = 0.0  # of the screen's middle, from the trigger
    reference: str = "CENT"
    time_mode: str = "MAIN"
    type: str = "NORM"
    memory: str = "RTIM"
    averages: int = 8
    sweep: str = "AUTO"
    trigger_type: str = "EDGE"
    source: str = "CHAN1"
    slope: str = "POS"
    level: float = 0.0
    trigger_coupling: str = "DC"
    holdoff: float = 4e-8
    noise_reject: bool = False
    most: int = 1_000_000

    @property
    def points(self) -> int:
        """Two channels share a memory and a converter (UG p. 178: a run has half)."""
        shared = 1 if len(self.names) < 2 else 2
        most = self.most // (1 if self.sweep == "SING" else 2)
        fastest = FASTEST / shared * DIVISIONS * self.time_scale
        return min(most, round(fastest))

    @property
    def rate(self) -> float:
        return self.points / (DIVISIONS * self.time_scale)

    @property
    def time_offsets(self) -> tuple[float, float]:
        return -5 * self.time_scale, 5000 * self.time_scale


class Record(Acquisition):
    """0 is a point that's missing, 1 and 255 are cut off (p. 737)."""

    ends = 1, 255

    @staticmethod
    def coded(clean: np.ndarray, noise: np.ndarray, middle: float) -> np.ndarray:
        return np.clip(np.rint(clean + middle) + noise, 1, 255)


_BOOL = {"ON": True, "OFF": False, "1": True, "0": False}
_REALS = {"scale", "offset", "probe", "time_scale", "level", "holdoff"}
_PLACES = {"LEFT": -4, "CENT": 0, "RIGH": 4}
_SOURCES = words("CHANnel1 CHANnel2 CHANnel3 CHANnel4 EXTernal LINE WGEN")
_SLOPES = {"POSITIVE": "POS", "POS": "POS", "NEGATIVE": "NEG", "NEG": "NEG"}
_SLOPES |= {"EITHER": "RFAL", "EITH": "RFAL"}

# Each header, the method for its set form and for its query, and what they also take.
_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, ("_q_idn",)),
        ("*ESR", None, ("_q_mark", "esr")),
        ("*OPT", None, ("_q_options",)),
        (":TER", None, ("_q_mark", "triggered")),
        (":AER", None, ("_q_mark", "armed")),
        (":OPERegister:EVENt", None, ("_q_mark", "events")),
        (":OPERegister:CONDition", None, ("_q_condition",)),
        (":RUN", ("_s_key", "_run_again"), None),
        (":STOP", ("_s_key", "_stop_key"), None),
        (":SINGle", ("_s_key", "_single"), None),
        (":TRIGger:FORCe", ("_s_key", "_force"), None),
        (":SYSTem:ERRor", None, ("_q_error",)),
        (":SYSTem:LOCK", ("_s_locked",), ("_q_locked",)),
        (":DISPlay:DATA", None, ("_q_screen",)),
        (":HARDcopy:INKSaver", None, ("_q_ink",)),
        (":ACQuire:POINts", None, ("_q_next", "points")),
        (":ACQuire:SRATe", None, ("_q_next", "rate")),
        (":TIMebase:POSition", ("_s_position",), ("_q_position",)),
        (":TRIGger:SWEep", ("_s_sweep",), ("_q_sweep",)),
        (":WAVeform:POINts", ("_s_points",), ("_q_points",)),
        (":WAVeform:PREamble", None, ("_q_preamble",)),
        (":WAVeform:DATA", None, ("_q_data",)),
        *(
            (pattern, ("_s_wave", name, names), ("_q_wave", name))
            for pattern, name, names in (
                (":WAVeform:SOURce", "source", {k: v for k, v in _SOURCES.items() if v in CHANNELS}),
                (":WAVeform:POINts:MODE", "mode", words("NORMal MAXimum RAW")),
                (":WAVeform:FORMat", "format", words("BYTE WORD ASCii")),
                (":WAVeform:UNSigned", "unsigned", _BOOL),
            )
        ),
        *(
            (pattern, ("_s_setting", name, names), ("_q_setting", name))
            for pattern, name, names in (
                (":CHANnel<n>:DISPlay", "on", _BOOL),
                (":CHANnel<n>:SCALe", "scale", None),
                (":CHANnel<n>:OFFSet", "offset", None),
                (":CHANnel<n>:PROBe", "probe", None),
                (":CHANnel<n>:COUPling", "coupling", words("AC DC")),
                (":CHANnel<n>:BWLimit", "limit", _BOOL),
                (":CHANnel<n>:INVert", "invert", _BOOL),
                (":CHANnel<n>:UNITs", "unit", words("VOLT AMPere")),
                (":CHANnel<n>:VERNier", "fine", _BOOL),
                (":CHANnel<n>:IMPedance", "impedance", words("ONEMeg FIFTy")),
                (":CHANnel<n>:PROTection", "protection", {}),
                (":TIMebase:SCALe", "time_scale", None),
                (":TIMebase:MODE", "time_mode", words("MAIN WINDow XY ROLL")),
                (":TIMebase:REFerence", "reference", words("LEFT CENTer RIGHt")),
                (":ACQuire:TYPE", "type", words("NORMal AVERage HRESolution PEAK")),
                (":ACQuire:MODE", "memory", words("RTIMe SEGMented")),
                (":ACQuire:COUNt", "averages", {}),
                (":TRIGger:MODE", "trigger_type", words("EDGE GLITch PATTern TV")),
                (":TRIGger:HOLDoff", "holdoff", None),
                (":TRIGger:NREJect", "noise_reject", _BOOL),
                (":TRIGger:EDGE:SOURce", "source", _SOURCES),
                (":TRIGger:EDGE:SLOPe", "slope", _SLOPES),
                (":TRIGger:EDGE:LEVel", "level", None),
                (":TRIGger:EDGE:COUPling", "trigger_coupling", words("AC DC LFReject")),
            )
        ),
    )
)  # fmt: skip


@dataclass
class _Wave:
    """What ``:WAVeform`` commands have set (p. 734)."""

    source: str = "CHAN1"
    mode: str = "NORM"
    format: str = "BYTE"
    most: int | None = None  # points, None for all
    unsigned: bool = True


class SimInfiniiVision(GeneratorInside, RecordingScope):
    """See ``RecordingScope`` for what tests can do with it. ``wave`` is what the
    ``:WAVeform`` commands have set, by whatever program."""

    family = "InfiniiVision"
    channel_word = "CHAN"
    mains = "LINE"
    level_divisions = 6.0  # p. 679
    commands = _COMMANDS
    acquisition = Record
    has_generator = False

    def __init__(
        self,
        model: str = "DSO-X 2024A",
        *,
        serial: str = "MY1234567",
        firmware: str = "02.66.2023",
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
        generator: bool = False,
    ) -> None:
        self.channels = CHANNELS[: int(model[-2])]
        self.newest = model.endswith("T")
        self.has_generator = generator
        self.generator_command = _header(
            ":WGEN1:OUTPut" if self.newest else ":WGEN:OUTPut"
        )
        self.small = model[6] == "2"
        self.factory = partial(Settings, most=1_000_000 if self.small else 4_000_000)
        super().__init__(model, serial, firmware, clock, answers or Answers())

    def _power_up(self) -> None:
        self.wave = _Wave()
        self.errors: list[int] = []
        self.ink_saver = True
        self.marks = {"triggered": 0, "armed": 0, "events": 0, "esr": POWER_ON}
        self._armed_for = 0  # the last attempt whose readiness was marked
        self._back_to = "AUTO"  # after a single
        super()._power_up()
        self.marks["events"] |= RUNS

    # --- The marks and the acquisition ------------------------------------------

    def _start(self) -> None:
        if self._run is None:
            self.marks["events"] |= RUNS
        super()._start()

    def _trigger(self, run: Acquisition, by: Cause) -> None:
        self._arm(run)
        if self.answers.forced_mark or not by.startswith("force"):
            self.marks["triggered"] = 1
        super()._trigger(run, by)

    def _arm(self, run: Acquisition) -> None:
        if run.number > self._armed_for:
            self._armed_for = run.number
            self.marks["armed"] = 1
            self.marks["events"] |= WAITS

    def _press(self, key: str) -> bool:
        self.marks["esr"] |= KEY
        return super()._press(key)

    def _single(self) -> None:
        now = self.settings.sweep
        if now != "SING":
            self._back_to = now
        if self.answers.single_clears:
            self._memory = None
        super()._single()
        if self._back_to == "AUTO" and self.answers.single_in_auto == "ends":
            self._replace(sweep="AUTO")

    def _complete(self, run: Acquisition) -> None:
        alone = run.settings.sweep == "SING"
        self._replace(sweep="SING" if alone else self.settings.sweep)
        super()._complete(run)

    def _run_again(self) -> None:
        """Run, which goes on in the mode from before a single."""
        if self.settings.sweep == "SING":
            self._replace(sweep=self._back_to)
        if self._run is None:
            self._start()

    _start_key = _run_again

    def panel_run(self) -> None:
        self._panel_key("Run", self._run_again)

    def panel_menu(self) -> None:
        self._panel_key("Help", lambda: None)

    # --- Settings ---------------------------------------------------------------

    def _levels(self, settings: Settings) -> tuple[float, float]:
        channel = settings.channel(settings.source)
        most = self.level_divisions * channel.scale
        return channel.offset - most, channel.offset + most

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        now = self.settings
        if name in _REALS:
            value = float(value)
        if name == "scale":
            probe = now.channel(channel).probe
            if not 1e-3 * probe * 0.999 <= value <= 5 * probe * 1.001:
                raise _Refused(-222)
            if not now.channel(channel).fine:
                value = nearest_step(value / probe, 1e-3, 5) * probe
        elif name == "offset":  # the nearest that fits, p. 247
            most = now.channel(channel).most_offset
            value = min(max(value, -most), most)
        elif name == "probe":
            if not (0.1 if self.newest else 0.001) <= value <= 10000:
                raise _Refused(-222)
        elif name == "time_scale":
            if not 2e-9 <= value <= 50:
                raise _Refused(-222)
            value = nearest_step(value, 2e-9, 50)
        elif name == "holdoff" and not 4e-8 <= value <= 10:
            raise _Refused(-222)
        elif name == "impedance" and self.small and value != "ONEM":
            raise _Refused(-224)
        position = self._position()
        self._change(name, value, channel)
        if name in ("time_scale", "reference"):  # which keep the position
            self._move(position)

    def _position(self) -> float:
        """The time of the reference point (p. 644)."""
        now = self.settings
        return now.time_offset + _PLACES[now.reference] * now.time_scale

    def _move(self, position: float) -> None:
        now = self.settings
        middle = position - _PLACES[now.reference] * now.time_scale
        self._change("time_offset", middle)

    # --- Commands ---------------------------------------------------------------

    def _queue(self, code: int) -> None:
        if len(self.errors) < 30:
            self.errors.append(code)

    @staticmethod
    def _number(value: float) -> str:
        return f"{value + 0.0:+.2E}"

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        maker = "KEYSIGHT" if self.newest else "AGILENT"
        return f"{maker} TECHNOLOGIES,{self.model},{self.serial},{self.firmware}"

    def _q_options(self, args: list[str]) -> str:
        self._none(args)
        places = ["0"] * 45
        places[4] = "MSO" if self.model.startswith("MSO") else "0"
        places[23] = "WAVEGEN(d)" if self.has_generator else "0"  # as an owner has it
        return ",".join(places)

    def _q_mark(self, args: list[str], name: str) -> str:
        """Reading clears it."""
        self._none(args)
        run = self._run
        if run is not None and self._t >= run.ready:
            self._arm(run)
        value, self.marks[name] = self.marks[name], 0
        return f"+{value}"

    def _q_condition(self, args: list[str]) -> str:
        self._none(args)
        run = self._run
        if run is None or self._t < self._stale_until:
            return "+0"
        waits = run.triggered is None and self._t >= run.ready
        return f"+{RUNS + (WAITS if waits else 0)}"

    def _q_error(self, args: list[str]) -> str:
        self._none(args)
        code = self.errors.pop(0) if self.errors else 0
        return f'{code:+d},"{"An error" if code else "No error"}"'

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
        value, now = getattr(source, name), self.settings
        if name == "noise_reject" and now.trigger_type == "TV":  # p. 663
            raise _Refused(-221)
        if name in ("time_scale", "reference") and now.time_mode == "XY":  # p. 643
            raise _Refused(-221)
        if isinstance(value, bool):
            return str(int(value))
        if name == "trigger_type" and now.time_mode in ("ROLL", "XY"):
            return "NONE"  # p. 662
        if isinstance(value, float):
            return self._number(value)
        return {"RFAL": "EITH"}.get(value, str(value))

    def _q_next(self, args: list[str], name: str) -> str:
        self._none(args)
        return self._number(getattr(self.settings, name))

    def _s_position(self, args: list[str]) -> None:
        self._move(self._one(args, None))

    def _q_position(self, args: list[str]) -> str:
        self._none(args)
        if self.settings.time_mode == "XY":
            raise _Refused(-221)
        return self._number(self._position())

    def _s_sweep(self, args: list[str]) -> None:
        mode = self._one(args, words("AUTO NORMal"))
        if self.settings.sweep == "SING":
            self._back_to = mode
        else:
            self._assign("sweep", mode)

    def _q_sweep(self, args: list[str]) -> str:
        self._none(args)
        now = self.settings.sweep
        return self._back_to if now == "SING" else now

    def _q_ink(self, args: list[str]) -> str:
        self._none(args)
        return str(int(self.ink_saver))

    def _q_screen(self, args: list[str]) -> bytes:
        if args != ["PNG", "COLOR"]:
            raise _Refused(-224)  # nothing else is modelled
        return self._block(png(*SCREEN, bytes(3 * SCREEN[0] * SCREEN[1])))

    # --- Reading a record -------------------------------------------------------

    @staticmethod
    def _block(data: bytes) -> bytes:
        return b"#8%08d" % len(data) + data + b"\n"  # p. 732

    def _s_wave(self, args: list[str], name: str, words: Mapping) -> None:
        setattr(self.wave, name, self._one(args, words))

    def _q_wave(self, args: list[str], name: str) -> str:
        self._none(args)
        value = getattr(self.wave, name)
        return str(int(value)) if isinstance(value, bool) else value

    def _s_points(self, args: list[str]) -> None:
        most = self._one(args, words("MAXimum") | {"500000": 500_000})
        self.wave.most = most if isinstance(most, int) else None
        if self.wave.most is None and self.answers.mode_by_points:
            self.wave.mode = "MAX"

    def _there(self) -> tuple[Acquisition | None, np.ndarray]:
        """The record that a read is about, and which of its points (p. 742)."""
        wave, record, now = self.wave, self._memory, self.settings
        if record is None or wave.source not in record.channels:
            return None, np.arange(0)
        points = np.arange(record.settings.points)
        own = self._run is None and now.time_mode == "MAIN"
        own &= now.type in ("NORM", "HRES", *(("AVER",) if self.newest else ()))
        if wave.mode == "NORM" or (wave.mode == "MAX" and not own):
            points = points[:: -(-len(points) // CONDENSED)]
        elif not own:
            return None, np.arange(0)
        if wave.most and len(points) > wave.most:
            points = points[:: -(-len(points) // wave.most)]
        return record, points

    def _counted(self) -> int:
        pairs = self.settings.type == "PEAK" and self.answers.pairs_as_points
        return len(self._there()[1]) // (2 if pairs else 1)

    def _q_points(self, args: list[str]) -> str:
        self._none(args)
        return f"+{self._counted()}"

    def _q_preamble(self, args: list[str]) -> str:
        self._none(args)
        if self.answers.short_preamble:
            self.answers.short_preamble -= 1
            return "+0"
        wave, (record, points) = self.wave, self._there()
        now = record.settings if record else self.settings
        step, origin, middle = now.channel(wave.source).numbers(own=True)
        between = (points[1] - points[0]) / now.rate if len(points) > 1 else 1.0
        return ",".join((
            f"+{('BYTE', 'WORD', '', '', 'ASC').index(wave.format)}",
            f"+{('NORM', 'PEAK', 'AVER', 'HRES').index(now.type)}",
            f"+{self._counted()}",
            f"+{now.averages if now.type == 'AVER' else 1}",
            f"{between:+.8E}",
            f"{now.start_s:+.8E}",
            "+0",
            f"{step:+.6E}",
            f"{-origin * step + 0.0:+.6E}",
            f"+{middle}",
        ))  # fmt: skip

    def _q_data(self, args: list[str]) -> bytes:
        self._none(args)
        wave, (record, points) = self.wave, self._there()
        if not self.settings.channel(wave.source).on or wave.format != "BYTE":
            raise _Refused(-221)  # p. 729, and other forms aren't modelled
        if record is None:
            if self.answers.without_a_record == "silent":
                raise _Refused(-230)
            return self._block(b"")
        codes = record.at(wave.source, points)
        where = wave.source, False, int(points[0]) + 1, int(points[-1]) + 1
        self.reads.append(Read(self._t, *where, record, self.settings, codes))
        self._event("read", wave.source, new=self.reads[-1])
        return self._block(codes.tobytes())
