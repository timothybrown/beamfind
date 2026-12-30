"""Rigol's DG1000Z generators, simulated from Rigol's guides and from what owners have
measured on a DG1022Z. Nobody on the project has one.

It's the Siglent's simulator (``sim/siglent_sdg.py``) with Rigol's commands and answers, and
with what makes this one hard to drive:

- **A new waveform keeps it busy for 0.35 s,** and so does a mode that's switched on or off.
  A question gets no answer then, and a setting is lost, as behind any other setting. An ON
  or OFF acts.
- **An ON within 0.5 s after a setting brings the old signal** until that time is over, while
  every answer already gives the new one.
- **A new range** drops the signal of an output that's on for 40 ms.

No answer tells what a channel really gives. ``at_socket`` does. The log has ``old`` for an
ON that brought the old signal, and ``unheard`` for a question right behind a new waveform.

``SIM_ASSUMPTIONS`` lists each behaviour with its page or its owner, in
``tests/sim/assumptions/rigol_dg1000z.txt``.
"""

import re
from dataclasses import dataclass, replace
from math import inf
from typing import Any, ClassVar, Literal

from beamfind.sim.rigol_dp800 import _header
from beamfind.sim.siglent_sdg import (
    _NUMBER,
    _SHAPES,
    Channel,
    Origin,
    SimEvent,
    SimSiglentSDG,
    _clip,
    _Model,
)

NEW_WAVE_S, SETTING_S = 0.35, 0.08
OLD_SIGNAL_S, NEW_RANGE_S = 0.5, 0.04
HIGH_Z = 9.9e37
NO_ERROR = '0,"No error"'
UNDEFINED = '-113,"Undefined header; keyword cannot be found"'
# The highest sine, square, ramp and pulse. The rest is the same for all.
MODELS = {
    name: _Model(*tops, inf, 16e-9, 10e-9, False, "03.01.12")
    for name, *tops in (
        ("DG1022Z", 25e6, 25e6, 500e3, 15e6),
        ("DG1032Z", 30e6, 25e6, 500e3, 15e6),
        ("DG1062Z", 60e6, 25e6, 1e6, 25e6),
    )
}
# Its short word for each waveform, and what a setting takes.
_SHORT = {"SINE": "SIN", "SQUARE": "SQU", "RAMP": "RAMP", "PULSE": "PULS", "DC": "DC"}
_SHORT |= {"NOISE": "NOIS", "ARB": "USER"}
_WAVES = {short: shape for shape, short in _SHORT.items()} | {"SINUSOID": "SINE"}
_WAVES |= {"SQUARE": "SQUARE", "PULSE": "PULSE"}
_LACKS = {"DC": ("frequency", "AMP", "phase"), "NOISE": ("frequency", "phase")}
_COUPLED = {"FREQ": "frequency", "PHASE": "phase", "AMPL": "amplitude"}
_NUMBERS = ("frequency", "phase", "duty", "symmetry", "width", "rise", "fall")
_NUMBERS += ("sweep_start", "sweep_stop", "sweep_time", "burst_cycles", "burst_period")
_WAITS = ("sweep_hold", "sweep_start_hold", "sweep_return")
_NUMBERS += (*_WAITS, "burst_delay", "burst_phase", "fm_deviation", "fm_frequency")
# Its short word for each word that a mode's part takes, however it's spelled.
_SOURCES = {w[:n]: w[:3] for w in ("INTERNAL", "EXTERNAL", "MANUAL") for n in (3, 99)}
_WORDS = {
    "sweep_spacing": {
        w[:n]: w[:3] for w in ("LINEAR", "LOGARITHMIC", "STEP") for n in (3, 99)
    },
    "sweep_source": _SOURCES,
    "burst_source": _SOURCES,
    "burst_mode": {"TRIG": "TRIG", "TRIGGERED": "TRIG"}
    | {w[:n]: w[:3] for w in ("INFINITY", "GATED") for n in (3, 99)},
    "burst_idle": {w: w for w in ("FPT", "TOP", "CENTER", "BOTTOM")},
    "fm_source": _SOURCES,
    "fm_shape": {"RAMP": "RAMP", "NRAM": "NRAMP", "NRAMP": "NRAMP", "NOIS": "NOIS"}
    | {"NOISE": "NOIS", "USER": "USER"}
    | {w[:n]: w[:3] for w in ("SINUSOID", "SQUARE", "TRIANGLE") for n in (3, 99)},
    "mod_type": {w: w for w in ("AM", "FM", "PM", "ASK", "FSK", "PSK", "PWM")},
}

_OUT, _SOUR = ":OUTPut[<n>]", "[:SOURce[<n>]]"
_VOLT = f"{_SOUR}:VOLTage[:LEVel][:IMMediate]"
_COMMANDS = {
    "identity": "*IDN",
    "done": "*OPC",
    "error": ":SYSTem:ERRor",
    "power_on": ":SYSTem:POWeron",
    "coupled": ":COUPling[:STATe]",
    "amplifier": ":PA[:STATe]",
    "on": f"{_OUT}[:STATe]",
    "load": f"{_OUT}:LOAD",
    "inverted": f"{_OUT}:POLarity",
    "gated": f"{_OUT}:MODE",
    "applied": f"{_SOUR}:APPLy",
    "shape": f"{_SOUR}:FUNCtion[:SHAPe]",
    "frequency": f"{_SOUR}:FREQuency[:FIXed]",
    "AMP": f"{_VOLT}[:AMPLitude]",
    "OFST": f"{_VOLT}:OFFSet",
    "HLEV": f"{_VOLT}:HIGH",
    "LLEV": f"{_VOLT}:LOW",
    "unit": f"{_SOUR}:VOLTage:UNIT",
    "held": f"{_SOUR}:VOLTage:RANGe:AUTO",
    "phase": f"{_SOUR}:PHASe[:ADJust]",
    "duty": f"{_SOUR}:FUNCtion:SQUare:DCYCle",
    "symmetry": f"{_SOUR}:FUNCtion:RAMP:SYMMetry",
    "width": f"{_SOUR}:PULSe:WIDTh",
    "pulse_duty": f"{_SOUR}:PULSe:DCYCle",
    "hold": f"{_SOUR}:PULSe:HOLD",
    "rise": f"{_SOUR}:PULSe:TRANsition[:LEADing]",
    "fall": f"{_SOUR}:PULSe:TRANsition:TRAiling",
    "track": f"{_SOUR}:TRACK",
    "summed": f"{_SOUR}:SUM[:STATe]",
    "MOD": f"{_SOUR}:MOD[:STATe]",
    "SWE": f"{_SOUR}:SWEep:STATe",
    "sweep_start": f"{_SOUR}:FREQuency:STARt",
    "sweep_stop": f"{_SOUR}:FREQuency:STOP",
    "sweep_time": f"{_SOUR}:SWEep:TIME",
    "sweep_spacing": f"{_SOUR}:SWEep:SPACing",
    "sweep_source": f"{_SOUR}:SWEep:TRIGger:SOURce",
    "sweep_hold": f"{_SOUR}:SWEep:HTIMe[:STOP]",
    "sweep_start_hold": f"{_SOUR}:SWEep:HTIMe:STARt",
    "sweep_return": f"{_SOUR}:SWEep:RTIMe",
    "sweeps": f"{_SOUR}:SWEep:TRIGger[:IMMediate]",
    "burst_mode": f"{_SOUR}:BURSt:MODE",
    "burst_cycles": f"{_SOUR}:BURSt:NCYCles",
    "burst_source": f"{_SOUR}:BURSt:TRIGger:SOURce",
    "burst_period": f"{_SOUR}:BURSt:INTernal:PERiod",
    "burst_delay": f"{_SOUR}:BURSt:TDELay",
    "burst_phase": f"{_SOUR}:BURSt:PHASe",
    "burst_idle": f"{_SOUR}:BURSt:IDLE",
    "bursts": f"{_SOUR}:BURSt:TRIGger[:IMMediate]",
    "mod_type": f"{_SOUR}:MOD:TYPe",
    "FM": f"{_SOUR}[:MOD]:FM:STATe",
    "fm_source": f"{_SOUR}[:MOD]:FM:SOURce",
    "fm_shape": f"{_SOUR}[:MOD]:FM:INTernal:FUNCtion",
    "fm_frequency": f"{_SOUR}[:MOD]:FM:INTernal:FREQuency",
    "fm_deviation": f"{_SOUR}[:MOD]:FM[:DEViation]",
    "BURS": f"{_SOUR}:BURSt[:STATe]",
    "harmonics": f"{_SOUR}:HARMonic[:STATe]",
}
_SPELT = [(_header(pattern), key) for key, pattern in _COMMANDS.items()]


@dataclass
class RigolChannel(Channel):
    """``load`` is None for High Z, and ``mode`` is MOD, SWE or BURS. ``hold`` is DUTY or WIDT,
    which a pulse keeps as its frequency changes. While it's ``gated``,
    only ``gate`` decides whether the signal gets out, which is the level at the back. With
    a ``negative`` gate it does while that's low, so also with nothing connected there."""

    amplitude: float = 5.0
    width: float = 500e-6
    rise: float = 20e-9
    fall: float = 20e-9
    hold: str = "DUTY"
    unit: str = "VPP"
    held: bool = False
    gated: bool = False
    gate: bool = False
    negative: bool = False
    summed: bool = False
    sweep_start: float = 100.0
    sweep_stop: float = 1000.0
    sweep_spacing: str = "LIN"
    sweep_hold: float = 0.0
    sweep_start_hold: float = 0.0
    sweep_return: float = 0.0
    burst_mode: str = "TRIG"
    burst_delay: float = 0.0
    burst_phase: float = 0.0
    burst_idle: str = "FPT"
    mod_type: str = "AM"  # the kind that comes on
    fm_shape: str = "SIN"
    fm_deviation: float = 1000.0

    @property
    def highest(self) -> float:
        if self.mode == "SWE":
            return max(self.sweep_start, self.sweep_stop)
        varies = (self.mode, self.mod_type) == ("MOD", "FM")
        return self.frequency + self.fm_deviation * varies


def _shown(value: str | float | bool | None) -> str:
    """As an answer has it. None is what the waveform hasn't got."""
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if isinstance(value, int | float):
        return f"{value + 0.0:.6E}"
    return "DEF" if value is None else value


class SimRigolDG1000Z(SimSiglentSDG):
    """The ``panel_`` methods, ``coupled`` and ``loses`` are the Siglent's.

    ``panel_track("INVERTED")`` is the third way to track. ``amplifier`` is a PA1011 that's
    connected, "ON" or "OFF". Without one ``:PA?`` gets no answer. ``knows_idle`` is whether
    its firmware knows where a burst waits.
    """

    models: ClassVar = MODELS
    spelt: ClassVar = _SPELT
    steps: ClassVar = ((10e6, 10.0), (30e6, 5.0))  # above each, the most Vpp
    amplifier: Literal["ON", "OFF"] | None = None

    def __init__(self, model: str = "DG1022Z", **how: Any) -> None:
        super().__init__(model, **how)

    def _defaults(self) -> None:
        super()._defaults()
        self.channels = {name: RigolChannel() for name in self.channels}
        self.errors: list[str] = []
        self.knows_idle = True
        self._busy_until = 0.0
        # For each channel, until when, and the signal from before.
        self._settling: dict[str, tuple[float, Channel]] = {}
        self._old: dict[str, tuple[float, Channel]] = {}
        self._dropped: dict[str, float] = {}

    def at_socket(self, name: str) -> Channel | None:
        """The signal that a channel gives now, or None for none, whatever it answers."""
        with self._lock:
            now, channel = self.clock(), self.channels[name]
            opened = channel.gate != channel.negative
            out = opened if channel.gated else channel.on
            if not out or now < self._dropped.get(name, 0.0):
                return None
            until, old = self._old.get(name, (0.0, channel))
            return replace(old if now < until else channel, on=channel.on)

    # The ports

    def handle(self, message: bytes) -> None:
        text = message.decode("latin-1").strip()
        with self._lock:
            busy = self.clock() < self._busy_until
            if busy and "?" in text:
                self._note("unheard", text)
            elif busy and self._spelt(text.partition(" ")[0])[0] == "on":
                self._take(text)
            else:
                super().handle(message)

    # An owner's came back with a USBTMC clear.
    clear = SimSiglentSDG.on_open

    def _spelt(self, header: str) -> tuple[str | None, str]:
        """What a header is for, and of which channel. Without a number that's CH1."""
        header = header.upper() if header[:1] in "*:" else f":{header.upper()}"
        for pattern, key in self.spelt:
            if (found := pattern.fullmatch(header)) is not None:
                number = "".join(filter(None, found.groups())) or "1"
                if number in ("1", "2"):
                    return key, f"CH{number}"
        return None, "CH1"

    # Questions

    def _reply(self, text: str) -> str | None:
        key, name = self._spelt(text.removesuffix("?"))
        if key == "burst_idle" and not self.knows_idle:
            key = None
        if key in (None, "sweeps", "bursts"):
            self.errors.append(UNDEFINED)
            return None
        if key == "error":
            return self.errors.pop(0) if self.errors else NO_ERROR
        channel, part = self.channels[name], self._part(self.channels[name])
        shape, dc = channel.shape, channel.shape == "DC"
        middle = (channel.dc if dc else channel.offset) * part
        half = 0.0 if dc else channel.amplitude * part / 2
        firmware = self.models[self.model].firmware
        coupled = [f"{w}:{_shown(v in self.coupled)}" for w, v in _COUPLED.items()]
        said = vars(channel) | {
            "identity": f"Rigol Technologies,{self.model},{self.serial},{firmware}",
            "done": "1",
            "power_on": self.power_on,
            "coupled": ",".join(coupled),
            "track": self.tracking,
            "amplifier": self.amplifier,
            "load": channel.load or HIGH_Z,
            "inverted": "INVERTED" if channel.inverted else "NORMAL",
            "gated": "GATED" if channel.gated else "NORMAL",
            "held": not channel.held,
            "shape": _SHORT[shape],
            "AMP": channel.amplitude * part * self._effective(channel),
            "OFST": middle,
            "HLEV": middle + half,
            "LLEV": middle - half,
            "pulse_duty": 100 * channel.width * channel.frequency,
        }
        said |= {word: channel.mode == word for word in ("MOD", "SWE", "BURS")}
        said["FM"] = said["MOD"] and channel.mod_type == "FM"
        if key != "applied":
            return None if said[key] is None else _shown(said[key])
        word = shape if shape in ("PULSE", "NOISE") else said["shape"]
        parts, lacks = ("frequency", "AMP", "OFST", "phase"), _LACKS.get(shape, ())
        parts = [None if part in lacks else said[part] for part in parts]
        return f'"{",".join(map(_shown, [word, *parts]))}"'

    @staticmethod
    def _effective(channel: Channel) -> float:
        """What 1 Vpp is in the unit that's set."""
        return _SHAPES[channel.shape][1] or 0.5 if channel.unit == "VRMS" else 1.0

    # Settings

    def _take(self, text: str) -> float:
        header, _, value = text.partition(" ")
        key, name = self._spelt(header)
        if key == "burst_idle" and not self.knows_idle:
            key = None
        after = replace(self.channels[name])
        runs = self._put(after, key, value.strip().upper())
        self._note("set" if runs else "unknown", text)
        if not runs:
            self.errors.append(UNDEFINED)
            return 0.0
        if key in ("shape", "SWE", "BURS", "MOD", "FM"):
            self._busy_until = self.clock() + runs
        self._change("remote", name, **vars(after))
        return runs

    def _put(self, channel: Channel, key: str | None, value: str) -> float | None:
        """Change ``channel``, clipped, and say how long that runs, or None if it isn't a
        setting."""
        number = float(value) if _NUMBER.fullmatch(value) else None
        if key == "on" and value in ("ON", "1", "OFF", "0"):
            channel.on = value in ("ON", "1")
        elif key == "load" and re.fullmatch(r"\d+|INF(INITY)?", value):
            channel.load = None if number is None else int(_clip(number, 1, 10000))
        elif key == "inverted" and re.fullmatch("NORM(AL)?|INV(ERTED)?", value):
            channel.inverted = value.startswith("INV")
        elif key == "unit" and value in ("VPP", "VRMS"):
            channel.unit = value
        elif key == "shape" and value in _WAVES:
            channel.shape = _WAVES[value]
        elif key in ("SWE", "BURS", "MOD", "FM") and value in ("ON", "1", "OFF", "0"):
            lacks = ("DC", "NOISE") if key == "BURS" else ("PULSE", "DC", "NOISE")
            gives = channel.shape not in lacks and not channel.harmonics
            mode = "MOD" if key == "FM" else key
            another = key == "FM" and channel.mod_type != "FM"
            if value in ("ON", "1") and gives:
                channel.mode = mode
                channel.mod_type = "FM" if key == "FM" else channel.mod_type
            elif value in ("OFF", "0") and channel.mode == mode and not another:
                channel.mode = None
        elif value in _WORDS.get(key, ()):
            setattr(channel, key, _WORDS[key][value])
        elif key == "sweeps" and not value:
            waits = channel.mode == "SWE" and channel.sweep_source == "MAN"
            channel.sweeps += channel.on and waits
        elif key == "bursts" and not value:
            waits = channel.mode == "BURS" and channel.burst_source == "MAN"
            channel.bursts += channel.on and waits
        elif number is None:
            return None
        elif key in _NUMBERS:
            if key == "frequency" and channel.hold == "DUTY":
                top = self.models[self.model].top(channel.shape)
                channel.width *= channel.frequency / _clip(number, 1e-6, top)
            setattr(channel, key, number)
        elif key == "pulse_duty":
            channel.width = number / 100 / channel.frequency
        elif key in ("AMP", "OFST", "HLEV", "LLEV"):
            if key == "AMP":  # in steps of 0.1 mVpp or four digits
                number = float(f"{round(number, 4):.4g}") / self._effective(channel)
            if channel.shape != "DC" or key == "OFST":
                self._level(channel, key, number / self._part(channel))
        else:
            return None
        self._fit(channel)
        slow = key in ("shape", "SWE", "BURS", "MOD", "FM")
        return NEW_WAVE_S if slow else SETTING_S

    def _fit(self, channel: Channel) -> None:
        amplitude, offset = channel.amplitude, channel.offset
        channel.phase = _clip(channel.phase, 0, 360)
        ends = channel.sweep_start, channel.sweep_stop
        super()._fit(channel)
        # A sweep may go down here.
        most = self.models[self.model].top(channel.shape)
        channel.sweep_start, channel.sweep_stop = (_clip(hz, 1e-6, most) for hz in ends)
        channel.sweep_time = _clip(channel.sweep_time, 0.001, 500)
        for name in _WAITS:
            setattr(channel, name, _clip(getattr(channel, name), 0, 500))
        timed = channel.burst_source == "INT"
        channel.burst_cycles = int(_clip(channel.burst_cycles, 1, 1e6 - 5e5 * timed))
        channel.burst_delay = _clip(channel.burst_delay, 0, 100)
        least = 2.0166e-6
        if channel.mode == "BURS" and timed:  # one that's too short gets longer
            least = max(least, channel.burst_cycles / channel.frequency + 2e-6)
        channel.burst_period = _clip(channel.burst_period, least, max(500, least))
        # Up to 1 kHz past its highest a sine still has FM, but only 2 Vpp.
        channel.fm_frequency = _clip(channel.fm_frequency, 0.002, 1e6)
        if channel.highest > channel.frequency:
            room = min(channel.frequency, most + 1e3 - channel.frequency)
            channel.fm_deviation = _clip(channel.fm_deviation, 0, room)
            if channel.highest > most and channel.shape == "SINE":
                amplitude = min(amplitude, 2.0)
        # Here the amplitude goes first. An offset that no longer fits goes to the upper
        # limit, one below zero too.
        above = [vpp for hz, vpp in self.steps if channel.highest > hz]
        top = min(above, default=20.0)
        channel.amplitude = min(amplitude, top)
        most = self._peak(channel) - channel.amplitude / 2
        channel.offset = offset if abs(offset) <= most + 1e-9 else most
        channel.duty = _clip(channel.duty, 0.01, 99.99)
        if channel.shape == "PULSE":
            most = max(16e-9, 1 / channel.frequency - 32e-9)
            channel.width = min(channel.width, most)
            channel.rise = min(channel.rise, 0.625 * channel.width)
            channel.fall = min(channel.fall, 0.625 * channel.width)

    def _range(self, channel: Channel) -> tuple[bool, bool]:
        """Which range its levels take."""
        if channel.shape == "DC":
            return abs(channel.dc) > 2, False
        return abs(channel.offset) > 2, channel.amplitude > 0.1

    def _change(self, origin: Origin, name: str, **new: Any) -> None:
        now, channel = self.clock(), self.channels[name]
        before = replace(channel)
        until, old = self._settling.get(name, (0.0, before))
        super()._change(origin, name, **new)
        if channel.on and not before.on and now < until:
            self._old[name] = until, old
            self.log.append(SimEvent(now, "generator", "old", "signal", name, old))
        elif origin != "panel" and replace(before, on=channel.on) != channel:
            self._settling[name] = now + OLD_SIGNAL_S, old if now < until else before
        moved = self._range(channel) != self._range(before)
        if moved and channel.on and before.on and not channel.held:
            self._dropped[name] = now + NEW_RANGE_S

    def _tracked(self) -> dict[str, Any]:
        return {k: v for k, v in super()._tracked().items() if k not in ("on", "gate")}

    def mains(self, on: bool) -> None:
        with self._lock:
            super().mains(on)
            self.errors.clear()
