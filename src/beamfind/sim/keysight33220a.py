"""Keysight's 33210A and 33220A generators, simulated from their user's guides alone. Nobody on
the project has one.

It has the DG1000Z's channel (``sim/rigol_dg1000z.py``) and none of its waits. What it's asked
for and can't do it cuts to the nearest limit, with -222 in its error list, and whatever else it
adjusts to a new setting comes with -221. ``SIM_ASSUMPTIONS`` is in
``tests/sim/assumptions/keysight33220a.txt``."""

from dataclasses import replace
from math import ceil, floor, inf
from typing import Any, ClassVar

from beamfind.sim.rigol_dg1000z import _WAVES, RigolChannel, SimRigolDG1000Z, _header
from beamfind.sim.siglent_sdg import Channel, SimSiglentSDG, _clip, _Model

# The highest sine, square, ramp and pulse, the shortest pulse and edge.
MODELS = {
    "33220A": _Model(20e6, 20e6, 200e3, 5e6, inf, 20e-9, 5e-9, False, "2.07-2.06-22-2"),
    "33210A": _Model(
        10e6, 10e6, 100e3, 5e6, inf, 40e-9, 20e-9, False, "1.04-1.04-22-2"
    ),
}
BURSTS = {"33220A": 6e6, "33210A": 3e6}
_VOLT = ":VOLTage"
_COMMANDS = {
    "identity": "*IDN",
    "register": "*ESR",
    "triggers": "*TRG",
    "error": ":SYSTem:ERRor",
    "power_on": ":MEMory:STATe:RECall:AUTO",
    "on": ":OUTPut",
    "load": ":OUTPut:LOAD",
    "inverted": ":OUTPut:POLarity",
    "shape": ":FUNCtion",
    "frequency": ":FREQuency",
    "AMP": _VOLT,
    "OFST": f"{_VOLT}:OFFSet",
    "HLEV": f"{_VOLT}:HIGH",
    "LLEV": f"{_VOLT}:LOW",
    "unit": f"{_VOLT}:UNIT",
    "held": f"{_VOLT}:RANGe:AUTO",
    "duty": ":FUNCtion:SQUare:DCYCle",
    "symmetry": ":FUNCtion:RAMP:SYMMetry",
    "width": ":FUNCtion:PULSe:WIDTh",
    "pulse_duty": ":FUNCtion:PULSe:DCYCle",
    "hold": ":FUNCtion:PULSe:HOLD",
    "rise": ":FUNCtion:PULSe:TRANsition",
    **{kind: f":{kind}:STATe" for kind in ("AM", "FM", "PM", "PWM")},
    "FSK": ":FSKey:STATe",
    "fm_source": ":FM:SOURce",
    "fm_shape": ":FM:INTernal:FUNCtion",
    "fm_frequency": ":FM:INTernal:FREQuency",
    "fm_deviation": ":FM:DEViation",
    "SWE": ":SWEep:STATe",
    "sweep_start": ":FREQuency:STARt",
    "sweep_stop": ":FREQuency:STOP",
    "sweep_time": ":SWEep:TIME",
    "sweep_spacing": ":SWEep:SPACing",
    "source": ":TRIGger:SOURce",
    "BURS": ":BURSt:STATe",
    "burst_mode": ":BURSt:MODE",
    "burst_cycles": ":BURSt:NCYCles",
    "burst_period": ":BURSt:INTernal:PERiod",
    "burst_phase": ":BURSt:PHASe",
}
_SOURCES = {"IMMEDIATE": "INT", "BUS": "MAN"}
# Its own words in an answer, for what the channel holds.
_SAYS = {"INT": "IMM", "MAN": "BUS", "DUTY": "DCYC", "NRAMP": "NRAM", "PULSE": "PULS"}
_SHORT = {w: s for s, w in _WAVES.items() if len(s) < 5} | {"PULSE": "PULS"}
# What has no such mode (A p. 179, B p. 191).
_LACKS = {
    "33220A": {"SWE": "PULSE DC NOISE", "BURS": "DC NOISE", "MOD": "PULSE DC NOISE"},
    "33210A": {
        "SWE": "PULSE DC NOISE ARB",
        "BURS": "PULSE DC NOISE ARB",
        "MOD": "RAMP PULSE DC NOISE ARB",
    },
}


class SimKeysight33220A(SimRigolDG1000Z):
    """``knows_hold`` is whether its firmware knows what a pulse keeps. Every kind of modulation
    is ``mod_type`` with the mode MOD."""

    models: ClassVar = MODELS
    spelt: ClassVar = [(_header(pattern), key) for key, pattern in _COMMANDS.items()]
    handle = SimSiglentSDG.handle
    _change = SimSiglentSDG._change
    _new: str | None = (
        None  # the setting that's going on, for what's an error of its own
    )

    def __init__(
        self, model: str = "33220A", maker: str = "Agilent", **how: Any
    ) -> None:
        self.maker, self.register, self.knows_hold = maker, 128, True
        super().__init__(model, **how)
        self.loses = False

    def _defaults(self) -> None:
        super()._defaults()
        fresh = RigolChannel(load=50, amplitude=0.2, hold="WIDT", width=1e-4, rise=2e-8)
        self.channels = {name: replace(fresh, fall=2e-8) for name in self.channels}
        self.marker = 500.0  # where a sweep's Sync signal goes low

    def _spelt(self, header: str) -> tuple[str | None, str]:
        key, name = super()._spelt(header)
        lacks = {"PM", "FSK"} if self.model == "33210A" else set()
        lacks |= set() if self.knows_hold else {"hold"}
        return (None if key in lacks else key), name

    def _reply(self, text: str) -> str | None:
        key = self._spelt(text.removesuffix("?"))[0]
        if key in (None, "triggers"):
            self.errors.append('-113,"Undefined header"')
            return None
        channel = self.channels["CH1"]
        part, half = self._part(channel), channel.amplitude / 2
        said = vars(channel) | {
            "identity": f"{self.maker} Technologies,{self.model},{self.serial},"
            + self.models[self.model].firmware,
            "register": f"+{self.register}",
            "error": self.errors[0] if self.errors else '+0,"No error"',
            "power_on": self.power_on == "LAST",
            "load": channel.load or 9.9e37,
            "inverted": "INV" if channel.inverted else "NORM",
            "held": not channel.held,
            "shape": _SHORT[channel.shape],
            "AMP": channel.amplitude * part * self._effective(channel),
            "OFST": channel.offset * part,
            "HLEV": (channel.offset + half) * part,
            "LLEV": (channel.offset - half) * part,
            "pulse_duty": 100 * channel.width * channel.frequency,
            "burst_cycles": channel.burst_cycles or 9.9e37,
            "source": _SAYS.get(channel.burst_source, "EXT"),
            **{mode: channel.mode == mode for mode in ("SWE", "BURS")},
        }
        for kind in ("AM", "FM", "PM", "FSK", "PWM"):
            said[kind] = (channel.mode, channel.mod_type) == ("MOD", kind)
        if key == "error":
            del self.errors[:1]
        if key == "register":
            self.register = 0
        value = said[key]
        if isinstance(value, bool):
            return str(int(value))
        if isinstance(value, int | float):
            return "9.9E+37" if value == 9.9e37 else f"{value + 0.0:+.13E}"
        return value if key == "fm_source" else _SAYS.get(value, value)

    def _put(self, channel: Channel, key: str | None, value: str) -> float | None:
        self._new = key
        if key == "triggers":
            mode = {"SWE": "sweeps", "BURS": "bursts"}.get(channel.mode)
            if mode is None or channel.burst_source != "MAN":
                self.errors.append('-211,"Trigger ignored"')
            elif channel.on:
                setattr(channel, mode, getattr(channel, mode) + 1)
            return 0.001
        if key == "source" and value in _SOURCES:
            channel.sweep_source = channel.burst_source = _SOURCES[value]
            self._fit(channel)
            return 0.001
        if key == "load" and value.startswith("INF") and channel.unit == "DBM":
            channel.unit = "VPP"
            self._conflict("amplitude units changed to Vpp due to high-Z load")
        if key == "load" and value[:1].isdigit():
            channel.load = self._cut(key, float(value), 1, 10000, "load")
            return 0.001
        lacks = _LACKS[self.model].get("MOD" if key == "FM" else key, "")
        if value in ("ON", "1") and channel.shape in lacks.split():
            self._conflict("not able to do this with this function")
            return 0.001
        return super()._put(channel, key, value)

    def _conflict(self, what: str) -> None:
        self.errors.append(f'-221,"Settings conflict; {what}"')

    def _cut(self, key: str, value: float, low: float, high: float, what: str) -> float:
        """``value`` inside its limits, with the error that belongs to it."""
        fits = _clip(value, low, high)
        if abs(fits - value) > 1e-9 * abs(value):
            if self._new == key:
                self.errors.append(f'-222,"Data out of range; {what}; value clipped"')
            else:
                self._conflict(what)
        return fits

    def _level(self, channel: Channel, key: str, volts: float) -> None:
        low = channel.offset - channel.amplitude / 2
        high = channel.offset + channel.amplitude / 2
        if key in ("AMP", "OFST"):
            setattr(channel, "amplitude" if key == "AMP" else "offset", volts)
            return
        low, high = (low, volts) if key == "HLEV" else (volts, high)
        if high <= low:
            self._conflict("one level changed due to the other")
            low, high = (high - 0.001, high) if key == "HLEV" else (low, low + 0.001)
        channel.amplitude, channel.offset = high - low, (high + low) / 2

    def _fit(self, channel: Channel) -> None:
        cut, model, mode = self._cut, self.models[self.model], channel.mode
        if channel.shape in _LACKS[self.model].get(mode, "").split():
            channel.mode = mode = None
            self._conflict("mode turned off")
        top = model.top(channel.shape)
        if mode == "BURS" and channel.burst_cycles:
            top = min(top, BURSTS[self.model])
        channel.frequency = cut("frequency", channel.frequency, 1e-6, top, "frequency")
        for end in ("sweep_start", "sweep_stop"):
            hz = cut(end, getattr(channel, end), 1e-6, model.top(channel.shape), end)
            setattr(channel, end, hz)
        ends = sorted((channel.sweep_start, channel.sweep_stop))
        if mode == "SWE" and self.marker != (near := _clip(self.marker, *ends)):
            self._conflict("marker forced into sweep span")
            self.marker = near
        if mode == "BURS" and channel.burst_source == "INT":
            if not channel.burst_cycles:
                channel.burst_cycles = 50000
                self._conflict("turned off infinite burst")
            least = channel.burst_cycles / channel.frequency + 200e-9
            channel.burst_period = cut(
                "burst_period", channel.burst_period, least, 500, "burst period"
            )
        highest = channel.frequency
        if mode == "MOD" and channel.mod_type == "FM":
            most = min(highest, model.top(channel.shape) + 1e5 - highest)
            up = cut("fm_deviation", channel.fm_deviation, 1e-6, most, "FM deviation")
            channel.fm_deviation, highest = up, highest + up
        if channel.shape == "SQUARE":
            wide = 40.0 if highest > model.sine / 2 else 20.0
            channel.duty = cut("duty", channel.duty, wide, 100 - wide, "duty cycle")
        if channel.shape == "PULSE":
            period, both = 1 / channel.frequency, channel.rise
            if both > (most := 0.625 * min(channel.width, period - channel.width)):
                both = cut("rise", both, model.edge, max(most, model.edge), "edge time")
            channel.rise = channel.fall = cut(
                "rise", both, model.edge, 1e-7, "edge time"
            )
            gap = max(model.width, both / 0.625)
            of = "pulse_duty" if self._new == "pulse_duty" else "width"
            least, most = ceil(gap * 1e8 - 1e-6), floor((period - gap) * 1e8 + 1e-6)
            width = round(channel.width, 8)  # in steps of 10 ns (A p. 346)
            channel.width = cut(of, width, least / 1e8, most / 1e8, "pulse width")
        self._fit_levels(channel)

    def _fit_levels(self, channel: Channel) -> None:
        """What was set stays, and the other one gives way (A pp. 182 and 184)."""
        channel.offset = self._cut("OFST", channel.offset, -10, 10, "offset")
        if channel.shape != "DC":
            new, half = self._new, channel.amplitude / 2
            room = 2 * (10 - abs(channel.offset)) if new == "OFST" else 20
            fits = self._cut(
                "AMP", channel.amplitude, 0.02, max(room, 0.02), "amplitude"
            )
            most, half = 10 - fits / 2, fits / 2
            offset = self._cut("OFST", channel.offset, -most, most, "offset")
            channel.amplitude, channel.offset = 2 * half, offset
        channel.dc = channel.offset  # one value for both

    def panel_set(self, name: str, **settings: Any) -> None:
        """Only a program's settings bring errors (A p. 180)."""
        self._new, errors = None, self.errors.copy()
        super().panel_set(name, **settings)
        self.errors = errors

    def mains(self, on: bool) -> None:
        super().mains(on)
        self.register = 128
