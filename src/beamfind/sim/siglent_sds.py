"""Siglent's SDS800X HD, 1000X HD, 2000X HD and 2000X Plus oscilloscopes, simulated from
Siglent's guide alone.

None of them has been on the bench. Each behaviour here is what Siglent's SDS Series
Programming Guide EN11H says, what an owner has published, or a guess.
``SIM_ASSUMPTIONS`` is the list of them, each with its page, in
``tests/sim/assumptions/siglent_sds.txt``. Where a guess decides what a driver may
believe, both answers can be played: ``Answers`` has one field for each question.

What it shares with the other scopes that don't count their recordings, and what tests
can see of a recording, is in ``_scope_records.py``.
"""

import re
import struct
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from math import inf
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.sim._scope_records import (
    Acquisition,
    Input,
    Piece,
    Read,
    RecordingScope,
    ScopeSettings,
    nearest_step,
    words,
)
from beamfind.sim._tek_mso2000_screen import png
from beamfind.sim.rigol_dp800 import _header, _Refused

# Each model, with its analog channels, and the firmware that one of its series has.
MODELS = {f"SDS{n}X HD": n % 10 for n in (802, 804, 812, 814, 822, 824)}
MODELS |= {f"SDS{n}X HD": n % 10 for n in (1072, 1074, 1102, 1104, 1202, 1204)}
MODELS |= {f"SDS{n}X HD": n % 10 for n in (2104, 2204, 2354)}
MODELS |= {f"SDS{n}X Plus": n % 10 for n in (2102, 2104, 2204, 2354, 2504)}
FIRMWARE = {"SDS8": "4.8.12.1.1.6.5", "SDS1": "5.5.6.1.1.0.2", "SDS2": "5.4.1.3.9R6"}
CHANNELS = ("C1", "C2", "C3", "C4")
DIVISIONS = 10  # across the screen, p. 1037
LEVELS = 7680  # codes a division, as owners read it
CODE = 16  # between two codes: 12 bits, at the left end of 16
BYTE_LEVELS = 30  # and in one byte, which a 2000X Plus counts in
DEPTHS = {"10K": 10_000, "100K": 100_000, "1M": 1_000_000, "10M": 10_000_000}
DEPTHS |= {"25M": 25_000_000, "50M": 50_000_000, "100M": 100_000_000}
# A 2000X has these with one channel on, and half of each with more (pp. 47, 48).
DOUBLE_DEPTHS = {"20K": 20_000, "200K": 200_000, "2M": 2_000_000}
DOUBLE_DEPTHS |= {"20M": 20_000_000, "200M": 200_000_000}
FASTEST = 2e9  # samples a second with one channel on
SCREEN = (1024, 600)


@dataclass
class Answers:
    """How this scope answers what the guide leaves open, one field a question. The
    defaults are the harder ones for a driver, unless their entry says otherwise.

    - ``stopped_memory``: a Stop while a Single waits leaves ``nothing``, or the ``old``
      record.
    - ``nothing_there``: a read with no record gets the ``words`` in front of a block and
      no block, or a block of ``zero`` length.
    - ``stale_s``: how long the status still reads Stop after it starts.
    - ``after_force``: the mode then reads ``FTRIG`` and the scope stops, which its status
      may call ``FStop``, or it ``runs on`` in the mode from before the Single.
    - ``length_in``: the number in front of the points counts ``points`` or ``bytes``.
    - ``line_feeds``: how many follow a block.
    - ``deaf_s``: how long after a new time base every setting is lost.
    - ``locks``: a read of the points locks the panel.
    - ``lock_reads``: whether it's locked comes as ``words``, ON or OFF, or ``numbers``.
    - ``switches_on``: a read of a channel that's off switches it on.
    - ``delay_reads``: what the preamble gives as the delay, the time of the screen's
      ``middle`` or the ``first`` point's time.
    - ``delay_shows``: a ``:TIMebase:DELay`` above 0 shows what comes ``later`` or
      ``earlier`` than the trigger.
    - ``out_of_range``: a value that the scope doesn't have is ``ignored``, or becomes the
      ``nearest`` that it has.
    - ``cut_off``: a signal is cut off at the end of the ``codes``, or at the edge of the
      ``screen``.
    - ``numbers_follow``: the preamble goes by the settings of ``today`` or by those of
      the ``record``.
    - ``rate_of``: a stopped scope's rate is that of the ``next`` recording or of the
      ``record`` that it holds.
    - ``recovers_by``: what ends a wedge and drops an unread reply, a USBTMC ``clear``, a
      ``reopen`` as well, or ``nothing``.
    """

    stopped_memory: Literal["nothing", "old"] = "nothing"
    nothing_there: Literal["words", "zero"] = "words"
    stale_s: float = 1.4
    after_force: Literal["FTRIG", "FStop", "runs on"] = "FTRIG"
    length_in: Literal["points", "bytes"] = "points"
    line_feeds: int = 2
    deaf_s: float = 0.5
    locks: bool = True
    lock_reads: Literal["words", "numbers"] = "words"
    switches_on: bool = True
    delay_reads: Literal["middle", "first"] = "middle"
    delay_shows: Literal["later", "earlier"] = "later"
    out_of_range: Literal["ignored", "nearest"] = "ignored"
    cut_off: Literal["codes", "screen"] = "codes"
    numbers_follow: Literal["today", "record"] = "today"
    rate_of: Literal["next", "record"] = "record"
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
    bandwidth: str = "FULL"
    invert: bool = False
    unit: str = "V"
    impedance: str = "ONEMeg"

    @property
    def scales(self) -> tuple[float, float]:
        return 5e-4 * self.probe, (1 if self.impedance == "FIFTy" else 10) * self.probe

    @property
    def most_offset(self) -> float:
        volts = self.scale / self.probe * (1 - 1e-9)
        return (2 if volts < 0.1 else 20 if volts < 1 else 200) * self.probe

    def numbers(self, own: bool) -> tuple[float, float, int]:
        """Volts a code, and the codes of the offset and of the middle (p. 1036)."""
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
    zoom: bool = False
    history: bool = False
    sequence: bool = False
    depth: int = 10_000_000
    management: str = "AUTO"
    strategy: str = "DELay"
    reference: int = 50
    type: str = "NORMal"
    sweep: str = "AUTO"
    trigger_type: str = "EDGE"
    source: str = "C1"
    slope: str = "POS"
    level: float = 0.0
    trigger_coupling: str = "DC"
    holdoff_by: str = "OFF"
    holdoff: float = 8e-9
    noise_reject: bool = False
    resolution: str = "8Bits"  # which only a 2000X Plus has
    doubles: bool = False  # a 2000X, whose memory goes by one channel or more

    @property
    def most(self) -> int:
        """The depth that counts: fewer channels on allow more (p. 48)."""
        if self.doubles:
            return self.depth * (2 if self.share == 1 else 1)
        return min(self.depth, 100_000_000 // self.share)

    @property
    def points(self) -> int:
        share = min(self.share, 2) if self.doubles else self.share
        fastest = FASTEST / share * DIVISIONS * self.time_scale
        return min(self.most, round(fastest))

    @property
    def rate(self) -> float:
        return self.points / (DIVISIONS * self.time_scale)

    @property
    def time_offsets(self) -> tuple[float, float]:
        return -5 * self.time_scale, 5000 * self.time_scale


class Record(Acquisition):
    """One attempt at a record, in signed codes of 16 bits."""

    kind = np.int16
    ends = -32768, 32767
    code = CODE

    @classmethod
    def coded(cls, clean: np.ndarray, noise: np.ndarray, middle: float) -> np.ndarray:
        whole = np.rint((clean + middle) / cls.code) + noise
        return np.clip(
            whole * cls.code, cls.ends[0], cls.ends[1] // cls.code * cls.code
        )


class CutAtTheScreen(Record):
    ends = -4 * LEVELS, 4 * LEVELS


class EightBits(Record):
    code = 256


class TenBits(Record):
    code = 64


def _full(text: str) -> dict[str, str]:
    """Each word as the guide prints it, which is how the answers have it, too."""
    found = {re.sub("[a-z]", "", word): word for word in text.split()}
    return found | {word.upper(): word for word in text.split()}


_BOOL = {"ON": True, "OFF": False}
_REALS = {"scale", "offset", "probe", "time_scale", "level", "holdoff"}
_SOURCES = {name: name for name in CHANNELS}
_SLOPES = {"RISING": "POS", "RIS": "POS", "FALLING": "NEG", "FALL": "NEG"}
_SLOPES |= {"ALTERNATE": "RFAL", "ALT": "RFAL"}
# What an answer has for the simulator's own words.
_SAYS = {"POS": "RISing", "NEG": "FALLing", "RFAL": "ALTernate"}
_SAYS |= {"NORM": "NORMal", "SING": "SINGle"}
_TYPES = "EDGE PULSE SLOPe INTerval PATTern RUNT WINDow DROPout VIDeo QUALified NEDGe"

# Each header, the method for its set form and for its query, and what they also take.
_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, ("_q_idn",)),
        (":FORMat:DATA", ("_s_digits",), ("_q_digits",)),
        (":SYSTem:REMote", ("_s_remote",), ("_q_remote",)),
        (":PRINt", None, ("_q_screen",)),
        (":ACQuire:MDEPth", ("_s_depth",), ("_q_depth",)),
        (":ACQuire:RESolution", ("_s_bits",), ("_q_bits",)),
        (":CHANnel<n>:IMPedance", ("_s_ohms",), ("_q_ohms",)),
        (":ACQuire:SRATe", None, ("_q_rate",)),
        (":ACQuire:POINts", None, ("_q_points",)),
        (":CHANnel<n>:PROBe", ("_s_probe",), ("_q_setting", "probe")),
        (":TIMebase:DELay", ("_s_delay",), ("_q_delay",)),
        (":TRIGger:MODE", ("_s_mode",), ("_q_mode",)),
        (":TRIGger:RUN", ("_s_key", "_start_key"), None),
        (":TRIGger:STOP", ("_s_key", "_stop_key"), None),
        (":TRIGger:STATus", None, ("_q_status",)),
        (":WAVeform:PREamble", None, ("_q_preamble",)),
        (":WAVeform:DATA", None, ("_q_data",)),
        *(
            (pattern, ("_s_wave", name, names), ("_q_wave", name))
            for pattern, name, names in (
                (":WAVeform:SOURce", "source", _SOURCES),
                (":WAVeform:STARt", "start", None),
                (":WAVeform:INTerval", "interval", None),
                (":WAVeform:POINt", "points", None),
                (":WAVeform:WIDTh", "width", words("BYTE WORD")),
                (":WAVeform:BYTeorder", "order", words("LSB MSB")),
                (":WAVeform:ACCelerate", "cache", words("ON OFF")),
            )
        ),
        *(
            (pattern, ("_s_setting", name, names), ("_q_setting", name))
            for pattern, name, names in (
                (":CHANnel<n>:SWITch", "on", _BOOL),
                (":CHANnel<n>:SCALe", "scale", None),
                (":CHANnel<n>:OFFSet", "offset", None),
                (":CHANnel<n>:COUPling", "coupling", words("AC DC GND")),
                (":CHANnel<n>:BWLimit", "bandwidth", words("FULL 20M 200M")),
                (":CHANnel<n>:INVert", "invert", _BOOL),
                (":CHANnel<n>:UNIT", "unit", words("V A")),
                (":TIMebase:SCALe", "time_scale", None),
                (":TIMebase:WINDow", "zoom", _BOOL),
                (":TIMebase:REFerence", "strategy", _full("DELay POSition")),
                (":TIMebase:REFerence:POSition", "reference", None),
                (":ACQuire:MODE", "time_mode", words("YT XY ROLL")),
                (":ACQuire:MMANagement", "management", _full("AUTO FSRate FMDepth")),
                (":ACQuire:SEQuence", "sequence", _BOOL),
                (":ACQuire:TYPE", "type", _full("NORMal PEAK")),
                (":HISTORy", "history", _BOOL),
                (":TRIGger:TYPE", "trigger_type", _full(_TYPES)),
                (":TRIGger:EDGE:SOURce", "source", _SOURCES | {"LINE": "LINE"}),
                (":TRIGger:EDGE:SLOPe", "slope", _SLOPES),
                (":TRIGger:EDGE:LEVel", "level", None),
                (":TRIGger:EDGE:COUPling", "trigger_coupling", _full("DC AC LFREJect HFREJect")),
                (":TRIGger:EDGE:HOLDoff", "holdoff_by", _full("OFF EVENts TIME")),
                (":TRIGger:EDGE:HLDTime", "holdoff", None),
                (":TRIGger:EDGE:NREJect", "noise_reject", _BOOL),
            )
        ),
    )
)  # fmt: skip


@dataclass
class _Wave:
    """What ``:WAVeform`` commands have set."""

    source: str = "C1"
    start: int = 0
    interval: int = 1
    points: int = 0  # all of them
    width: str = "BYTE"
    order: str = "LSB"
    cache: str = "OFF"


class SimSiglentSDS(RecordingScope):
    """One of ``MODELS``. See ``RecordingScope`` for what tests can do with it. ``wave`` is
    what the ``:WAVeform`` commands have set, by whatever program."""

    family = "SDS800X HD"
    channel_word = "C"
    mains = "LINE"
    level_divisions = 4.1  # p. 743
    commands = _COMMANDS
    factory = Settings

    def __init__(
        self,
        model: str = "SDS824X HD",
        *,
        serial: str = "1234567",
        firmware: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        answers: Answers | None = None,
    ) -> None:
        self.channels = CHANNELS[: MODELS[model]]
        self.plus = model.endswith("Plus")
        self.factory = partial(Settings, doubles=model.startswith("SDS2"))
        firmware = firmware or FIRMWARE[model[:4]]
        super().__init__(model, serial, firmware, clock, answers or Answers())

    def _power_up(self) -> None:
        self.digits = 3
        self.wave = _Wave()
        self._forced = False  # and the mode says so
        self._back_to = "AUTO"
        self._older: Acquisition | None = None  # the record before the one in memory
        self._deaf_until = -inf
        super()._power_up()

    @property
    def acquisition(self) -> type[Acquisition]:
        if self.plus:
            return EightBits if self.settings.resolution == "8Bits" else TenBits
        return CutAtTheScreen if self.answers.cut_off == "screen" else Record

    # --- The acquisition --------------------------------------------------------

    def _end(self, run: Acquisition, why: str, own: tuple[Piece, ...] = ()) -> None:
        old = self._memory
        super()._end(run, why, own)
        if own:
            self._older = old

    def _single(self) -> None:
        self._forced = False
        if self.settings.sweep != "SING":
            self._back_to = self.settings.sweep
        super()._single()

    def _force(self) -> None:
        super()._force()
        run = self._run
        if run is None or run.by not in ("force command", "force key"):
            return
        if self.answers.after_force == "runs on":
            self._replace(sweep=self._back_to)
        else:
            self._forced = True

    def _record(self) -> Acquisition | None:
        """The one that a read gives. While a Single waits there's none."""
        if self._run is not None and self.settings.sweep == "SING":
            return None
        return self._older if self.wave.cache == "ON" else self._memory

    # --- Settings ---------------------------------------------------------------

    def _range(self, value: float, low: float, high: float) -> float:
        if low - abs(low) * 1e-9 <= value <= high + abs(high) * 1e-9:
            return value
        if self.answers.out_of_range == "ignored":
            raise _Refused(-222)
        return min(max(value, low), high)

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        now = self.settings
        if name in _REALS:
            value = float(value)
        if name == "sweep":
            if value == "SING":
                self._single()
                return
            self._forced = False
        elif name == "scale":
            probe = now.channel(channel).probe
            low, high = now.channel(channel).scales
            value = self._range(value, low, high) / probe
            value = nearest_step(value, low / probe, high / probe) * probe
        elif name == "impedance":
            wide = replace(now.channel(channel), impedance=value).scales[1]
            if now.channel(channel).scale > wide:  # it goes down by itself
                self._change("scale", wide, channel)
        elif name == "offset":
            most = now.channel(channel).most_offset
            value = self._range(value, -most, most)
        elif name == "probe":
            value = self._range(value, 1e-6, 1e6)
        elif name == "time_scale":
            value = nearest_step(self._range(value, 2e-10, 1000), 2e-10, 1000)
        elif name == "level" and now.source != self.mains:
            value = self._range(value, *self._levels(now))
        elif name == "holdoff":
            value = self._range(value, 8e-9, 30)
        elif name == "reference":
            value = int(self._range(value, 0, 100))
        delay = self._delay(now)
        self._change(name, value, channel)
        if name == "reference":  # which keeps the delay, and moves what's shown
            self._change("time_offset", self._middle(delay))
        if name == "time_scale" and self.settings.time_scale != now.time_scale:
            self._deaf_until = self._t + self.answers.deaf_s

    # --- Commands ---------------------------------------------------------------

    def _command(self, text: str) -> None:
        if "?" not in text and self._t < self._deaf_until:
            self._event("ignored", f"too soon after a new time base: {text}")
        else:
            super()._command(text)

    def _number(self, value: float) -> str:
        return f"{value + 0.0:.{self.digits - 1}E}"

    def _q_idn(self, args: list[str]) -> str:
        self._none(args)
        return f"Siglent Technologies,{self.model},{self.serial},{self.firmware}"

    def _s_digits(self, args: list[str]) -> None:
        kind = {"SINGLE": 7, "SING": 7, "DOUBLE": 14, "DOUB": 14}.get(args[0])
        if kind is None and (args[0] not in ("CUSTOM", "CUST") or len(args) != 2):
            raise _Refused(-224)
        self.digits = kind or int(self._range(int(args[1]), 1, 64))

    def _q_digits(self, args: list[str]) -> str:
        self._none(args)
        return f"CUSTom,{self.digits}"

    def _s_remote(self, args: list[str]) -> None:
        self.locked = self._one(args, _BOOL)

    def _q_remote(self, args: list[str]) -> str:
        self._none(args)
        words = self.answers.lock_reads == "words"
        return ("OFF", "ON")[self.locked] if words else str(int(self.locked))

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
        if isinstance(value, float):
            return self._number(value)
        return _SAYS.get(value, str(value))

    def _q_rate(self, args: list[str]) -> str:
        self._none(args)
        record = self._there()[0]
        held = self.answers.rate_of == "record" and not self.running and record
        return self._number((record.settings if held else self.settings).rate)

    def _q_points(self, args: list[str]) -> str:
        """Of the record on the screen, or of the next one while it runs (p. 50)."""
        self._none(args)
        shown = (
            self.settings if self._run or not self._memory else self._memory.settings
        )
        return self._number(shown.points)

    def _s_depth(self, args: list[str]) -> None:
        """Guess: a 2000X ignores one that it has only with another number of channels."""
        words, now = DEPTHS, self.settings
        if now.doubles:
            words = {word: points for word, points in DEPTHS.items() if word[0] == "1"}
            if now.share == 1:
                words = {word: points // 2 for word, points in DOUBLE_DEPTHS.items()}
        self._assign("depth", self._one(args, words))

    def _s_bits(self, args: list[str]) -> None:
        if not self.plus:
            raise _Refused(-113)
        self._assign("resolution", self._one(args, _full("8Bits 10Bits")))

    def _q_bits(self, args: list[str]) -> str:
        if not self.plus:
            raise _Refused(-113)
        return self._q_setting(args, "resolution")

    def _s_ohms(self, args: list[str], channel: str) -> None:
        self._has_ohms()
        self._assign("impedance", self._one(args, _full("ONEMeg FIFTy")), channel)

    def _q_ohms(self, args: list[str], channel: str) -> str:
        self._has_ohms()
        return self._q_setting(args, "impedance", channel)

    def _has_ohms(self) -> None:
        if self.model.startswith("SDS8"):
            raise _Refused(-113)

    def _q_depth(self, args: list[str]) -> str:
        self._none(args)
        words = {points: word for word, points in (DEPTHS | DOUBLE_DEPTHS).items()}
        return words[self.settings.most].replace("K", "k")

    def _s_probe(self, args: list[str], channel: str) -> None:
        if args[:1] not in (["VALUE"], ["VAL"]):
            raise _Refused(-224)
        self._assign("probe", self._one(args[1:], None), channel)

    def _s_delay(self, args: list[str]) -> None:
        div = self.settings.time_scale
        ends = -5 * div, 5000 * div  # p. 687 has them with the other sign
        if self.answers.delay_shows == "earlier":
            ends = -5000 * div, 5 * div
        self._change(
            "time_offset", self._middle(self._range(self._one(args, None), *ends))
        )

    def _middle(self, delay: float) -> float:
        """The time of the screen's middle, from that of the reference point."""
        now = self.settings
        later = delay if self.answers.delay_shows == "later" else -delay
        return later + (0.5 - now.reference / 100) * DIVISIONS * now.time_scale

    def _delay(self, now: Settings) -> float:
        later = (
            now.time_offset - (0.5 - now.reference / 100) * DIVISIONS * now.time_scale
        )
        return later if self.answers.delay_shows == "later" else -later

    def _q_delay(self, args: list[str]) -> str:
        self._none(args)
        return self._number(self._delay(self.settings))

    def _s_mode(self, args: list[str]) -> None:
        mode = self._one(args, words("SINGle NORMal AUTO FTRIG"))
        if mode == "FTRIG":
            self._force()
        else:
            self._assign("sweep", mode)

    def _q_mode(self, args: list[str]) -> str:
        return "FTRIG" if self._forced else self._q_setting(args, "sweep")

    def _q_status(self, args: list[str]) -> str:
        self._none(args)
        run = self._run
        if run is None or self._t < self._stale_until:
            forced = self._forced and self.answers.after_force == "FStop"
            return "FStop" if forced else "Stop"
        if self.settings.time_mode == "ROLL":
            return "Roll"
        if run.triggered is not None or self._t < run.began:
            return "Trig'd"
        if self._t < run.ready:
            return "Arm"
        return "Auto" if self.settings.sweep == "AUTO" else "Ready"

    def _q_screen(self, args: list[str]) -> bytes:
        if args != ["PNG"]:
            raise _Refused(-224)  # nothing else is modelled
        return png(*SCREEN, bytes(3 * SCREEN[0] * SCREEN[1])) + b"\n"

    # --- Reading a record -------------------------------------------------------

    def _s_wave(self, args: list[str], name: str, words: Mapping | None) -> None:
        value = self._one(args, words)
        if words is None:
            low = 1 if name == "interval" else 0
            value = int(self._range(value, low, self.settings.most))
        setattr(self.wave, name, value)

    def _q_wave(self, args: list[str], name: str) -> str:
        self._none(args)
        return str(getattr(self.wave, name))

    def _block(self, data: bytes, length: int) -> bytes:
        return b"#9%09d" % length + data + b"\n" * self.answers.line_feeds

    def _there(self) -> tuple[Acquisition | None, range]:
        """The record that a read is about, and which of its points."""
        wave, record = self.wave, self._record()
        if record is None or wave.source not in record.channels:
            return None, range(0)
        last = record.settings.points
        if wave.points:
            last = min(last, wave.start + wave.points * wave.interval)
        return record, range(wave.start, last, wave.interval)

    def _q_preamble(self, args: list[str]) -> bytes:
        """P. 1031 to 1033. With no record it's all zeros."""
        self._none(args)
        about = bytearray(346)
        wave, (record, points) = self.wave, self._there()
        if record is None:
            return self._block(bytes(about), len(about))
        now = self.settings
        if self.answers.numbers_follow == "record":
            now = record.settings
        channel = now.channel(wave.source)
        narrow = self.plus and wave.width == "BYTE"
        bits = {"8Bits": 8, "10Bits": 10}[now.resolution] if self.plus else 12
        size = 2 if wave.width == "WORD" else 1
        delay = {
            "middle": now.time_offset,
            "first": now.start_s,
        }[self.answers.delay_reads]
        coupling = ("DC", "AC", "GND").index(channel.coupling)
        for at, kind, value in (
            (0, "8s", b"WAVEDESC"),
            (16, "7s", b"WAVEACE"),
            (32, "h", size - 1),
            (34, "h", int(wave.order == "MSB")),
            (36, "i", len(about)),
            (60, "i", size * len(points)),
            (76, "11s", b"Siglent SDS"),
            (116, "i", len(points)),
            (132, "i", wave.start),
            (136, "i", wave.interval),
            (156, "f", channel.scale / channel.probe),
            (160, "f", channel.offset / channel.probe),
            (164, "f", BYTE_LEVELS if narrow else LEVELS),
            (172, "h", bits),
            (174, "h", 1),
            (176, "f", 1 / now.rate),
            (180, "d", delay),
            (324, "h", 0),  # the time per division, wrong here as an owner found it
            (326, "h", coupling),
            (328, "f", channel.probe),
            (344, "h", CHANNELS.index(wave.source)),
        ):
            struct.pack_into(f"<{kind}", about, at, value)
        return self._block(bytes(about), len(about))

    def _q_data(self, args: list[str]) -> bytes:
        self._none(args)
        wave, now = self.wave, self.settings
        if self.answers.locks:
            self.locked = True
        if not now.channel(wave.source).on and self.answers.switches_on:
            self._change("on", True, wave.source)
        record, points = self._there()
        if record is None or not points:
            if self.answers.nothing_there == "words":
                return b"C1:WF" + b"\n" * self.answers.line_feeds
            return self._block(b"", 0)
        codes = record.at(wave.source, np.array(points))
        where = wave.source, False, points[0] + 1, points[-1] + 1
        self.reads.append(Read(self._t, *where, record, now, codes))
        self._event("read", wave.source, new=self.reads[-1])
        # A code in one byte is 256 times too small for what the preamble says.
        order = ">" if wave.order == "MSB" else "<"
        # Guess: at 8 bits two bytes hold the small code, which would be as wrong.
        small = self.plus and record.settings.resolution == "8Bits"
        data = (codes >> 8 if small else codes).astype(f"{order}i2").tobytes()
        if wave.width == "BYTE":
            data = (codes >> 8).astype(np.int8).tobytes()
        length = len(data) if self.answers.length_in == "bytes" else len(codes)
        return self._block(data, length)
