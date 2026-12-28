"""Siglent's SDG2000X and SDG1000X generators, simulated from Siglent's guide and from what
owners have measured. Nobody on the project has one.

**It loses a setting that arrives while the one before still runs**, a turn-off too, and
says nothing. A question waits for that one instead and is answered after it. With ``loses =
False`` it takes each setting in its turn.

It keeps each level in volts at the open output, and shows them at the load that's set. A
value past what it can do is clipped without a word, and what was clipped stays so.

``SIM_ASSUMPTIONS`` lists each behaviour with its page or its owner, in
``tests/sim/assumptions/siglent_sdg.txt``.
"""

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from math import fmod
from typing import Any, ClassVar, Literal

ANSWER_S = 0.005
WAVE_S, MODE_S, SWITCH_S, LOAD_S = 0.045, 0.110, 0.260, 0.005
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)")
_LEVELS = "FRQ AMP OFST HLEV LLEV"
# What each waveform takes, and how many volts it has effectively for 1 Vpp.
_SHAPES = {
    "SINE": (f"{_LEVELS} PHSE", 0.3535),
    "SQUARE": (f"{_LEVELS} PHSE DUTY", 0.5),
    "RAMP": (f"{_LEVELS} PHSE SYM", 1 / 3.464),
    "PULSE": (f"{_LEVELS} DUTY WIDTH RISE FALL DLY", 0.5),
    "ARB": (f"{_LEVELS} PHSE", 0),
    "NOISE": ("", 0),
    "DC": ("OFST", 0),
}
_NAMES = {"FRQ": "frequency", "PHSE": "phase", "SYM": "symmetry", "DUTY": "duty"}
_NAMES |= {"WIDTH": "width", "RISE": "rise", "FALL": "fall", "DLY": "delay"}

Origin = Literal["remote", "panel", "generator"]


@dataclass(frozen=True)
class _Model:
    """The highest sine, square, ramp and pulse, where the levels halve, the shortest pulse,
    the shortest edge, and whether the least amplitude stays 2 mVpp at a load."""

    sine: float
    square: float = 25e6
    ramp: float = 1e6
    pulse: float = 25e6
    halves: float = 20e6
    width: float = 16.3e-9
    edge: float = 8.4e-9
    least_stays: bool = True
    firmware: str = "2.01.01.38R4"

    def top(self, shape: str) -> float:
        return {"ARB": 20e6}.get(shape) or getattr(self, shape.lower(), self.sine)


_SMALL = (500e3, 12.5e6, 10e6, 32.6e-9, 16.8e-9, False, "1.01.01.33R1")
MODELS = {
    "SDG2042X": _Model(40e6),
    "SDG2082X": _Model(80e6),
    "SDG2122X": _Model(120e6),
    "SDG1032X": _Model(30e6, 30e6, *_SMALL),
    "SDG1062X": _Model(60e6, 60e6, *_SMALL),
}
# What the question for each kind of mode has behind STATE,ON.
AM = ("MDWV", "AM,MDSP,SINE,SRC,INT,FRQ,100HZ,DEPTH,120")
# These have settings that are the channel's own.
SWEEP, BURST, FM = ("SWWV", ""), ("BTWV", ""), ("MDWV", "FM")


@dataclass
class Channel:
    """``load`` is None for High Z, and ``burst_cycles`` for a burst without an end. ``mode``
    is one as above."""

    on: bool = False
    load: int | None = None
    inverted: bool = False
    shape: str = "SINE"
    frequency: float = 1000.0
    amplitude: float = 4.0
    offset: float = 0.0
    dc: float = 0.0
    phase: float = 0.0
    duty: float = 50.0
    symmetry: float = 50.0
    width: float = 200e-6
    rise: float = 0.0
    fall: float = 0.0
    delay: float = 0.0
    mode: tuple[str, str] | None = None
    harmonics: bool = False
    combined: bool = False
    sweep_start: float = 500.0
    sweep_stop: float = 1500.0
    sweep_time: float = 1.0
    sweep_spacing: str = "LINE"
    sweep_direction: str = "UP"
    sweep_source: str = "INT"
    sweeps: int = 0  # that a program started one by one
    burst_gated: bool = False
    burst_source: str = "INT"
    burst_cycles: int | None = 1
    burst_period: float = 0.01
    burst_count: int = 1  # for one trigger, and only shown above 1 or with ``newer``
    burst_delay: float = 6.04035e-07
    bursts: int = 0  # as ``sweeps``
    modulation: tuple[str, str] = AM  # the one that comes on
    fm_source: str = "INT"
    fm_shape: str = "SINE"
    fm_frequency: float = 100.0
    fm_deviation: float = 100.0

    @property
    def highest(self) -> float:
        up = self.fm_deviation if self.mode == FM else 0.0
        return self.sweep_stop if self.mode == SWEEP else self.frequency + up


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log. Kinds: ``set`` and ``ask`` (taken), ``lost`` (a setting that
    came too soon), ``ignored`` (of a mode that's off), ``unknown`` (it does nothing
    and gets no answer), ``stuck`` (it blocks the USB link), ``power`` and ``change``."""

    t: float
    origin: Origin
    kind: str
    detail: str
    channel: str | None = None
    old: Any = None
    new: Any = None


def _shown(value: float, unit: str = "", digits: int = 6) -> str:
    return f"{value + 0.0:.{digits}g}{unit}"


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class SimSiglentSDG:
    """A generator as the simulated USB port drives it (``beamfind.sim.kernel``), and the
    pretend network port too. Give the port the same ``clock``.

    ``newer`` answers with what newer firmware adds. The ``panel_`` methods are a person at
    the front, and ``overload`` is somebody's voltage on an output.
    """

    models: ClassVar = MODELS

    def __init__(
        self,
        model: str = "SDG2042X",
        *,
        serial: str = "1234567",
        newer: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model, self.serial, self.newer = model, serial, newer
        self.loses = True
        self.protected = True
        self.power_on: Literal["DEFAULT", "LAST"] = "DEFAULT"
        self.log: list[SimEvent] = []
        self.gone = self.stalled = False
        self.connection = 0
        self._runs_until = clock()
        self._answer: tuple[float, bytes] | None = None
        self._defaults()

    def _defaults(self) -> None:
        self.channels = {"CH1": Channel(), "CH2": Channel()}
        self.tracking = False
        self.coupled: frozenset[str] = frozenset()  # of frequency, phase and amplitude
        self.phase_locked = True
        self.triggers_both = False

    def _note(self, kind: str, detail: str, origin: Origin = "remote") -> None:
        self.log.append(SimEvent(self.clock(), origin, kind, detail))

    # The ports

    def handle(self, message: bytes) -> None:
        text = message.decode("latin-1").strip()
        with self._lock:
            now = self.clock()
            if "?" in text:
                reply = self._reply(text)
                self._note("unknown" if reply is None else "ask", text)
                if reply is not None:
                    at = max(now, self._runs_until) + ANSWER_S
                    self._answer = at, reply.encode() + b"\n"
            elif now < self._runs_until and self.loses:
                self._note("lost", text)
            else:
                self._runs_until = max(now, self._runs_until) + self._take(text)

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            if self._answer is None or self.reply_pending():
                return None
            at, data = self._answer
            self._answer = (at, data[max_len:]) if data[max_len:] else None
            return data[:max_len], self._answer is None

    def reply_pending(self) -> bool:
        answer = self._answer
        return answer is not None and answer[0] > self.clock()

    def on_unanswered_read(self) -> None:
        self.stalled = True

    def on_open(self) -> bool:
        self.stalled, self._answer = False, None
        return True

    def clear(self) -> bool:
        return False

    def stb(self) -> int:
        return 0

    # Questions

    def _reply(self, text: str) -> str | None:
        header = text.removesuffix("?")
        if header == "*IDN":
            firmware = self.models[self.model].firmware
            return f"Siglent Technologies,{self.model},{self.serial},{firmware}"
        whole = {
            "*OPC": "1",
            "COUP": f"COUP {self._coupling()}",
            "MODE": f"MODE {'PHASE-LOCKED' if self.phase_locked else 'INDEPENDENT'}",
            "SCFG": f"SCFG {self.power_on}",
            "VOLTPRT": f"VOLTPRT {'ON' if self.protected else 'OFF'}",
        }
        found = re.fullmatch(r"C([12]):(OUTP|BSWV|MDWV|SWWV|BTWV|HARM|CMBN)", header)
        if found is None:
            return whole.get(header)
        channel, what = self.channels[f"CH{found[1]}"], found[2]
        said = "STATE,OFF"
        if what == "OUTP":
            said = f"{'ON' if channel.on else 'OFF'},LOAD,{channel.load or 'HZ'}"
            said += ",POWERON_STATE,OFF" * self.newer
            said += f",PLRT,{'INVT' if channel.inverted else 'NOR'}"
        elif what == "BSWV":
            said = self._wave(channel)
        elif what == "CMBN":
            said = "ON" if channel.combined else "OFF"
        elif what == "HARM":
            if channel.shape != "SINE":
                return None
            said = "HARMSTATE,OFF"
            if channel.harmonics:
                said = "HARMSTATE,ON,HARMTYPE,EVEN,HARMORDER,2,HARMAMP,0.1V"
                said += ",HARMDBC,-20dBc,HARMPHASE,0"
            said = "," * self.newer + said
        elif channel.mode and channel.mode[0] == what:
            shows = {SWEEP: self._swept, BURST: self._bursts, FM: self._varies}
            shown = shows.get(channel.mode)
            own = shown(channel) if shown else channel.mode[1]
            said = f"STATE,ON,{own},CARR,{self._wave(channel)}"
        return f"{header} {said}"

    def _swept(self, channel: Channel) -> str:
        start, stop = channel.sweep_start, channel.sweep_stop
        said = f"TIME,{_shown(channel.sweep_time, 'S')}"
        said += f",STOP,{_shown(stop, 'HZ')},START,{_shown(start, 'HZ')}"
        if self.newer:
            said += f",CENTER,{_shown((start + stop) / 2, 'HZ')}"
            said += f",SPAN,{_shown(stop - start, 'HZ')}"
        said += f",TRSR,{channel.sweep_source}"
        said += ",TRMD,OFF" * (channel.sweep_source != "EXT")
        said += f",SWMD,{channel.sweep_spacing},DIR,{channel.sweep_direction}"
        said += ",EDGE,RISE" * (channel.sweep_source == "EXT")
        return said + ",SYM,8479648.0242402,IDLE_FREQ,START_FREQ" * self.newer

    def _varies(self, channel: Channel) -> str:
        said = f"FM,MDSP,{channel.fm_shape},SRC,{channel.fm_source}"
        if channel.fm_shape != "NOISE":
            said += f",FRQ,{_shown(channel.fm_frequency, 'HZ', 10)}"
        return f"{said},DEVI,{_shown(channel.fm_deviation, 'HZ')}"

    def _bursts(self, channel: Channel) -> str:
        if channel.shape == "NOISE":
            return "PLRT,POS"
        source, said = channel.burst_source, ""
        if source == "INT":
            said = f"PRD,{_shown(channel.burst_period, 'S', 10)},"
        if channel.shape != "PULSE":
            said += f"STPS,{_shown(channel.phase)},"
        said += f"TRSR,{source}"
        if channel.burst_gated:
            return f"{said},GATE_NCYC,GATE,PLRT,NEG"
        said += ",TRMD,OFF" * (source != "EXT")
        counts = source == "MAN" and (self.newer or channel.burst_count > 1)
        said += f",COUNTER,{channel.burst_count}" * counts
        said += f",TIME,{channel.burst_cycles or 'INF'}"
        return f"{said},DLAY,{_shown(channel.burst_delay, 'S')},GATE_NCYC,NCYC"

    def _coupling(self) -> str:
        if self.tracking:
            return "TRACE,ON"
        said, ratios = "TRACE,OFF", ""
        for name in ("frequency", "phase", "amplitude"):
            letter, on = name[0].upper(), name in self.coupled
            said += f",{letter}COUP,{'ON' if on else 'OFF'}"
            ratios += f",{letter}RAT,1" * on
        both = f",TRDUCH,{'ON' if self.triggers_both else 'OFF'}"
        return said + ratios + both * (self.newer or self.triggers_both)

    def _wave(self, channel: Channel) -> str:
        shape, part = channel.shape, self._part(channel)
        keys, effective = _SHAPES[shape]
        said, half = f"WVTP,{shape}", channel.amplitude / 2
        if shape == "DC":
            return f"{said},OFST,{_shown(channel.dc * part, 'V')}"
        if shape == "NOISE":
            deviation = _shown(channel.amplitude * 0.0575 * part, "V")
            mean = _shown(channel.offset * part, "V")
            return f"{said},STDEV,{deviation},MEAN,{mean},BANDSTATE,OFF"
        said += f",FRQ,{_shown(channel.frequency, 'HZ', 10)}"
        said += f",PERI,{_shown(1 / channel.frequency, 'S')}"
        said += f",AMP,{_shown(channel.amplitude * part, 'V')}"
        if effective:
            said += f",AMPVRMS,{_shown(channel.amplitude * part * effective, 'Vrms')}"
            said += ",AMPDBM,0dBm" * (self.newer or channel.load is not None)
        said += ",MAX_OUTPUT_AMP,20V" * self.newer
        said += f",OFST,{_shown(channel.offset * part, 'V')}"
        said += f",HLEV,{_shown((channel.offset + half) * part, 'V')}"
        said += f",LLEV,{_shown((channel.offset - half) * part, 'V')}"
        for key in keys.removeprefix(_LEVELS).split():
            value = getattr(channel, _NAMES[key])
            if key == "DUTY" and shape == "PULSE":
                value = 100 * channel.width * channel.frequency
            said += f",{key},{_shown(value, 'S' * (key in ('RISE', 'FALL')))}"
            said += ",DLY,0S" * (self.newer and key == "PHSE")
        return said

    @staticmethod
    def _part(channel: Channel) -> float:
        """What part of the open output's volts it shows."""
        return 1.0 if channel.load is None else channel.load / (channel.load + 50)

    # Settings

    def _take(self, text: str) -> float:
        """Carry a setting out, and say how long it runs."""
        form = r"C([12]):(OUTP|BSWV|SWWV|BTWV|MDWV) ((?:FM,)?\w+)(?:,([^,]+))?"
        found = re.fullmatch(form, text)
        exponent = re.search(r",[+-]?[\d.]+[eE]", text)
        if exponent or (found is None and text.count(",") > 1):
            self._note("stuck", text)
            self.stalled = True
            return 0.0
        name = f"CH{found[1]}" if found else ""
        after = replace(self.channels[name]) if found else None
        part = found and found[2] in ("SWWV", "BTWV", "MDWV") and found[3] != "STATE"
        if part and (after.mode is None or after.mode[0] != found[2]):
            self._note("ignored", text)
            return WAVE_S
        runs = after and self._set(after, *found.group(2, 3, 4))
        self._note("set" if runs else "unknown", text)
        if runs:
            self._change("remote", name, **vars(after))
            other = "CH2" if name == "CH1" else "CH1"
            also = replace(self.channels[other])
            if self.triggers_both and found[3] == "MTRIG" and also.mode:
                self._set(also, also.mode[0], "MTRIG", None)
                self._change("generator", other, **vars(also))
        return runs or 0.0

    def _set(self, channel: Channel, header: str, key: str, value: str) -> float | None:
        """Change ``channel``, clipped, and say how long that runs, or None if it isn't a
        setting. One that the waveform hasn't got does nothing."""
        number = float(value) if value and _NUMBER.fullmatch(value) else None
        if header == "OUTP":
            if key in ("ON", "OFF") and value is None:
                channel.on = key == "ON"
                return SWITCH_S
            if key == "LOAD" and (number is not None or value == "HZ"):
                ohms = None if number is None else int(_clip(number, 50, 100000))
                channel.load = ohms
                return LOAD_S
            if key == "PLRT" and value in ("NOR", "INVT"):
                channel.inverted = value == "INVT"
                return LOAD_S
            return None
        if header == "SWWV":
            return self._sweep(channel, key, value, number)
        if header == "BTWV":
            return self._burst(channel, key, value, number)
        if header == "MDWV":
            return self._modulate(channel, key, value, number)
        if key == "WVTP" and value in _SHAPES:
            ran, channel.mode, channel.shape = channel.mode, None, value
            self._fit(channel)
            return MODE_S if ran else WAVE_S
        if number is None or key not in {*_NAMES, *_LEVELS.split()}:
            return None
        if key in _SHAPES[channel.shape][0].split():
            if key == "DUTY" and channel.shape == "PULSE":
                channel.width = number / 100 / channel.frequency
            elif key == "FRQ" and channel.mode == SWEEP:  # which moves with it
                half = (channel.sweep_stop - channel.sweep_start) / 2
                half = min(half, number - 1e-6)
                channel.sweep_start, channel.sweep_stop = number - half, number + half
            elif key in _NAMES:
                setattr(channel, _NAMES[key], number)
            else:
                self._level(channel, key, number / self._part(channel))
            self._fit(channel)
        return WAVE_S

    def _sweep(
        self, channel: Channel, key: str, value: str | None, number: float | None
    ) -> float | None:
        """A part of one that's on, or its switch, which leaves the rest as it was."""
        top, words = self.models[self.model].top(channel.shape), {"SWMD": "LINE LOG"}
        words |= {"DIR": "UP DOWN", "TRSR": "INT EXT MAN", "STATE": "ON OFF"}
        if key in words and value in words[key].split():
            if key == "STATE":
                swept = value == "ON" and channel.shape in ("SINE", "SQUARE", "RAMP")
                channel.mode = SWEEP if swept else None
            name = {"SWMD": "spacing", "DIR": "direction", "TRSR": "source"}.get(key)
            if name is not None:
                setattr(channel, f"sweep_{name}", value)
        elif key == "START" and number is not None:
            channel.sweep_start = _clip(number, 1e-6, channel.sweep_stop)
        elif key == "STOP" and number is not None:
            channel.sweep_stop = _clip(number, channel.sweep_start, top)
        elif key == "TIME" and number is not None:
            channel.sweep_time = _clip(number, 0.001, 500)
        elif key == "MTRIG" and value is None:
            channel.sweeps += channel.sweep_source == "MAN"
        else:
            return None
        self._fit(channel)
        return MODE_S if key == "STATE" else WAVE_S

    def _burst(
        self, channel: Channel, key: str, value: str | None, number: float | None
    ) -> float | None:
        """As ``_sweep``. Some parts do nothing beside others."""
        gated, cycles = channel.burst_gated, channel.burst_cycles
        words = {"STATE": "ON OFF", "TRSR": "INT EXT MAN", "GATE_NCYC": "GATE NCYC"}
        if key in words and value in words[key].split():
            if key == "STATE":
                gives = value == "ON" and channel.shape not in ("DC", "NOISE")
                channel.mode = BURST if gives else None
            elif key == "GATE_NCYC":
                channel.burst_gated = value == "GATE"
                if value == "GATE" and channel.burst_source == "MAN":
                    channel.burst_source = "INT"
            elif not (gated if value == "MAN" else value == "INT" and cycles is None):
                channel.burst_source = value
        elif key == "TIME" and (value == "INF" or number is not None):
            if value == "INF" and not gated:
                channel.burst_cycles, channel.burst_source = None, "EXT"
            elif not gated:
                channel.burst_cycles = int(_clip(number, 1, 1e6))
        elif key == "PRD" and number is not None:
            if channel.burst_source == "INT":
                channel.burst_period = _clip(number, 1e-6, 1000)
        elif key == "COUNT" and number is not None:
            channel.burst_count = int(number)
        elif key == "DLAY" and number is not None:
            if not gated:
                channel.burst_delay = _clip(number, 6.78035e-07, 100)
        elif key == "STPS" and number is not None:
            if channel.shape != "PULSE":
                channel.phase = number
        elif key == "MTRIG" and value is None:
            channel.bursts += channel.burst_count * (channel.burst_source == "MAN")
        else:
            return None
        self._fit(channel)
        return MODE_S if key == "STATE" else WAVE_S

    def _modulate(
        self, channel: Channel, key: str, value: str | None, number: float | None
    ) -> float | None:
        """As ``_sweep``. A part of FM chooses it too."""
        shapes = ("SINE", "SQUARE", "TRIANGLE", "UPRAMP", "DNRAMP", "NOISE", "ARB")
        if key == "STATE" and value in ("ON", "OFF"):
            takes = value == "ON" and channel.shape not in ("DC", "NOISE")
            channel.mode = channel.modulation if takes else None
        elif key == "FM" and value is None:
            channel.mode = channel.modulation = FM
        elif key == "FM,SRC" and value in ("INT", "EXT"):
            channel.mode, channel.fm_source = FM, value
        elif key == "FM,MDSP" and value in shapes:
            channel.mode, channel.fm_shape = FM, value
        elif key in ("FM,FRQ", "FM,DEVI") and number is not None:
            name = {"FM,FRQ": "fm_frequency", "FM,DEVI": "fm_deviation"}[key]
            channel.mode = FM
            setattr(channel, name, number)
        else:
            return None
        channel.modulation = channel.mode or channel.modulation
        self._fit(channel)
        return MODE_S if key == "STATE" else WAVE_S

    def _peak(self, channel: Channel) -> float:
        return 5.0 if channel.highest > self.models[self.model].halves else 10.0

    def _level(self, channel: Channel, key: str, volts: float) -> None:
        peak, half = self._peak(channel), channel.amplitude / 2
        least = 0.002
        if self.models[self.model].least_stays:
            least /= self._part(channel)
        low, high = channel.offset - half, channel.offset + half
        if channel.shape == "DC":
            channel.dc = _clip(volts, -10, 10)
        elif key == "AMP":
            channel.amplitude = max(volts, least)
        elif key == "OFST":
            channel.offset = _clip(volts, half - peak, peak - half)
        else:
            if key == "HLEV":
                high = _clip(volts, low + least, peak)
            else:
                low = _clip(volts, -peak, high - least)
            channel.amplitude, channel.offset = high - low, (high + low) / 2

    def _fit(self, channel: Channel) -> None:
        """Clip what it can't do, or no longer can with a new waveform or frequency."""
        model = self.models[self.model]
        top = model.top(channel.shape)
        channel.sweep_stop = min(channel.sweep_stop, top)
        channel.sweep_start = min(channel.sweep_start, channel.sweep_stop)
        if channel.mode == SWEEP:
            channel.frequency = (channel.sweep_start + channel.sweep_stop) / 2
        channel.frequency = _clip(channel.frequency, 1e-6, top)
        if channel.mode == FM:
            most = min(channel.frequency, top - channel.frequency)
            channel.fm_deviation = _clip(channel.fm_deviation, 0, most)
            channel.fm_frequency = _clip(channel.fm_frequency, 1e-3, channel.frequency)
        period, peak = 1 / channel.frequency, self._peak(channel)
        if channel.mode == BURST and channel.burst_source == "INT":
            least = (2 if channel.burst_gated else channel.burst_cycles or 1) * period
            channel.burst_period = max(channel.burst_period, least + 0.99e-6)
        channel.offset = _clip(channel.offset, -peak, peak)
        most = 2 * (peak - abs(channel.offset))
        channel.amplitude = min(channel.amplitude, max(most, 0.002))
        channel.symmetry = _clip(channel.symmetry, 0, 100)
        if abs(channel.phase) > 360:
            channel.phase = fmod(channel.phase, 360)
        if channel.shape == "SQUARE":
            least = min(50.0, 100 * model.width / period)
            channel.duty = _clip(channel.duty, least, 100 - least)
        if channel.shape == "PULSE":
            channel.width = _clip(channel.width, model.width, period - model.width)
            channel.rise = _clip(channel.rise, model.edge, 22.4)
            channel.fall = _clip(channel.fall, model.edge, 22.4)
            channel.delay = _clip(channel.delay, -period, period)

    def _change(self, origin: Origin, name: str, **new: Any) -> None:
        """Set these on a channel, and on the other one what follows them there."""
        channel, other = self.channels[name], "CH2" if name == "CH1" else "CH1"
        follows = {}
        for key, value in new.items():
            old = getattr(channel, key)
            if old == value:
                continue
            setattr(channel, key, value)
            now = self.clock()
            self.log.append(SimEvent(now, origin, "change", key, name, old, value))
            both = channel.combined or self.channels[other].combined
            if key in self.coupled or (key == "load" and both):
                follows[key] = value
        if self.tracking and name == "CH1":
            follows = self._tracked()
        if follows:
            self._change("generator", other, **follows)

    def _tracked(self) -> dict[str, Any]:
        """What tracking copies from CH1 to CH2."""
        return dict(vars(self.channels["CH1"]))

    # A person at the front, and what else happens to it

    def panel_output(self, name: str) -> None:
        """The channel's Output key."""
        with self._lock:
            self._change("panel", name, on=not self.channels[name].on)

    def panel_set(self, name: str, **settings: Any) -> None:
        """Any of a ``Channel``'s settings."""
        with self._lock:
            self._change("panel", name, **settings)
            self._fit(self.channels[name])

    def panel_track(self, on: bool = True) -> None:
        with self._lock:
            self.tracking = on
            self._change("panel", "CH2", **self._tracked() if on else {})

    def overload(self, name: str) -> None:
        """A voltage from outside, too high for its protection."""
        with self._lock:
            if self.protected:
                self._change("generator", name, on=False)

    def mains(self, on: bool) -> None:
        with self._lock:
            self._note("power", "on" if on else "off", "panel")
            for name in self.channels:
                self._change("panel", name, on=False)
            self.gone, self._answer = not on, None
            self.connection += on
            if on and self.power_on == "DEFAULT":
                self._defaults()
