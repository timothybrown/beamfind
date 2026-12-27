"""Tektronix's AFG3021B generator, from its manuals. Nobody on the project owns one.

PM is the AFG3000 Series Programmer Manual (077-0743-02), QS the Quick Start User Manual
(077-0957-02) and TR the Specifications and Performance Verification (077-0691-01).

The commands are the AFG2021's, so ``TekAFGFamily`` runs it. What it knows from the
AFG2021's bench is only assumed here: how a reply is rounded, which settings move with
another and the 10 mVpp steps from 10 Vpp up. Each setting is read back, so a wrong
assumption stops the change. PM p. 2-5 says that a value out of range is set to a default,
and p. 3-15 lists an error for one, so Beamfind checks the printed ranges itself before it
sends anything. Where two manuals disagree, it goes by the narrower one."""

import math
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from beamfind.config import UnitConfig
from beamfind.generator.levels import (
    GeneratorModelRow,
    Load,
    Setting,
    Settings,
    at_load,
    load_text,
)
from beamfind.instruments.base import SUPPORT_FORM, IdentitySequence
from beamfind.instruments.tek_afg import _SLOTS, TekAFGFamily, _AFGRow, _pulse_fits
from beamfind.sim.tek_afg3000 import SimAFG3021B
from beamfind.transports.open import Usbtmc, Vxi11

_STORED = ("edit", "file", *_SLOTS.values())  # the shapes of stored waveforms
_SLOW = ("ramp", "sinc", "gaussian", "lorentz", "haversine")
_SLOW += ("exponential_rise", "exponential_decay")


@dataclass(frozen=True)
class _ManualRow(_AFGRow):
    profile: str


@dataclass(frozen=True)
class _NamedRow(GeneratorModelRow):
    """A model that Beamfind only knows by name."""

    profile: str

    @property
    def supported(self) -> bool:
        return False


# No manual gives the USB ID. Several projects on GitHub use this one for an AFG3021B, and
# one for an AFG3102. PM has AFG3021 in its description of the reply and in its
# example (p. 2-28), so the name is inferred too. The levels are at TR pp. 8 and 9 and QS p. 23, the loads at PM p. 2-36, the
# frequencies at TR pp. 6 and 7 and the narrowest pulse at PM p. 2-70 and TR p. 12.
# untested: afg3000-name-and-id
AFG3021B = _ManualRow(
    idn_maker="TEKTRONIX",
    idn_model="AFG3021B",
    pid="0346",
    name_seen=False,
    bench_checked=frozenset(),
    channels=("CH1",),
    source_ohms=50,
    open_peak_v=10,
    load_range=(1, 10000),
    resolution_v=0.001,
    max_hz=25e6,
    shape_max_hz={
        **dict.fromkeys(("square", "pulse", *_STORED), 12.5e6),
        **dict.fromkeys(_SLOW, 250e3),
    },
    min_pulse_s=16e-9,
    profile="afg3021b",
    from_manual=True,
)

# How many channels each other model has (QS pp. 1 and 2). Their USB IDs aren't known. On
# two channels, a level, unit or limit set on one can change the other too (PM pp. 2-79
# to 2-83). Their figures, which nothing uses, are at PM p. 2-36, QS p. 23 and TR p. 9.
_CHANNELS = {
    **dict.fromkeys(("AFG3011", "AFG3101", "AFG3251"), 1),
    **dict.fromkeys(("AFG3011C", "AFG3021C", "AFG3051C", "AFG3101C", "AFG3251C"), 1),
    **dict.fromkeys(("AFG3022B", "AFG3102", "AFG3252"), 2),
    **dict.fromkeys(("AFG3022C", "AFG3052C", "AFG3102C", "AFG3252C"), 2),
}
_OTHERS = tuple(
    _NamedRow(
        idn_maker="TEKTRONIX",
        idn_model=name,
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        channels=("CH1", "CH2")[:count],
        source_ohms=50,
        open_peak_v={"AFG3011": 20, "AFG3251": 5, "AFG3252": 5}.get(name[:7], 10),
        load_range=(1, 10000),
        resolution_v=0.001,
        profile=name.lower(),
        from_manual=True,
    )
    for name, count in _CHANNELS.items()
)

# The shapes that each mode takes (PM p. 2-60). For a sweep, FSK and PM their own pages have
# fewer than that table (PM pp. 2-53, 2-58 and 2-65). Any other shape ends the mode.
_FEW = ("sine", "square", "ramp", *_STORED)
_MODE_SHAPES = {
    **dict.fromkeys(("sweep", "fsk", "pm"), _FEW),
    **dict.fromkeys(("am", "fm"), (*_FEW, *_SLOW)),
    "pwm": ("pulse",),
    "burst": (*_FEW, *_SLOW, "pulse"),
}
_SWEEP_TIMES = ("sweep_time", "sweep_hold", "sweep_return")
_PULSE = {"pulse_period", "pulse_width", "pulse_duty", "pulse_leading"}
_PULSE |= {"pulse_trailing", "pulse_delay", "pwm_deviation", "pwm"}


class _Unread(Exception):
    pass


class _After(dict):
    """The settings as a change would leave them. One that wasn't read can't be used."""

    def __getitem__(self, name: str) -> Setting:
        value = super().__getitem__(name)
        if value is None:
            raise _Unread(name)
        return value

    def exact(self, name: str) -> Decimal:
        return Decimal(str(self[name]))


def _plain(value: float | Decimal) -> str:
    return f"{Decimal(str(value)).normalize():f}"


class TekAFG3000(TekAFGFamily):
    model = "tek_afg3000"
    models = (AFG3021B, *_OTHERS)
    catalog_file = "tek_afg3000.json"
    family_label = "Tek AFG3000"
    checked_text = None
    # untested: afg3000-panel-lock
    unsure = "whether its panel locks while Beamfind uses it"
    # The instructions stay the AFG2021's word for word, so that they come once: a bench
    # with every family has no room for more (``beamfind.server``).

    # A plain link: nobody has seen the AFG2021's resync on one.
    # untested: afg3000-usb-link
    # untested: afg3000-links
    reached_by = (
        Usbtmc(),
        Vxi11(untried=True),
        Vxi11(behind_adapter=True, untried=True),
    )
    identity_sequence = IdentitySequence()
    # untested: afg3000-usb-link
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an AFG3021B but a stop's last"
        " resort, since nobody has seen what one does there"
    )

    # untested: afg3000-name-and-id
    unlisted_ids = (
        "It may be one of Tektronix's AFG3000 generators. The manuals don't give"
        " their USB IDs, and Beamfind knows only the AFG3021B's. bench_scan's"
        " support_request has this one: please add the model from the front panel."
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimAFG3021B:
        return SimAFG3021B(clock=clock, serial=unit.instrument_serial or "1234567")

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        # untested: afg3000-name-and-id
        if model != "AFG3021":
            return said
        fields = reply.split(",")
        fields[2] = "<serial>"
        return (
            f"{said}. That's probably just how an AFG3021B gives its name: the one reply"
            " that its manual prints says AFG3021 too, and nobody has reported a real one"
            " yet. To support it, Beamfind needs exactly this line, here with the serial"
            f" number left out: {','.join(fields)!r}. Please send it, with the model on"
            f" the front panel, at {SUPPORT_FORM}"
        )

    def panel_stop(self) -> str:
        """The key is lit while the output is on (QS p. 38). Cancel frees a locked panel
        (QS p. 25)."""
        return (
            "Press Cancel twice if locked. Press the channel's On key only if it's lit. If"
            " unsure, switch off the generator."
        )

    def _trigger_out(self) -> str:
        wiring = self.unit.wiring.get("TRIGGER_OUT")
        to = f" (to {wiring})" if wiring else ""
        return f"Trigger Out{to} may run with the main output off"

    # untested: afg3000-trigger-out
    def fixed_outputs(self) -> dict[str, str]:
        """TTL pulses (TR p. 16). The manuals give no highest voltage, and don't say that
        turning the output off stops them."""
        return {
            "TRIGGER_OUT": f"{self._trigger_out()}. It gives TTL pulses, so expect up to"
            " 5 V. Beamfind can't switch it."
        }

    def always_live(self) -> list[str]:
        return [self._trigger_out()]

    def _setting_command(self, name: str, value: Setting) -> tuple[str, dict]:
        if name == "phase" and 3.141592 < abs(value) <= math.pi:
            value = math.copysign(3.141592, value)  # as for the PM deviation
        return super()._setting_command(name, value)

    def _highest(self, shape: Setting) -> float:
        return self._afg.shape_max_hz.get(shape, self._afg.max_hz)

    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """Leave a mode before a frequency or shape that it doesn't take, shorten a sweep's
        times before the others grow, and lower first what is past the shape's highest
        frequency of a sweep's old ends."""

        def grows(name: str) -> bool:
            return current[name] is None or changes[name] >= current[name]

        order = super().setting_order(changes, current)
        times = iter(sorted((n for n in order if n in _SWEEP_TIMES), key=grows))
        order = [next(times) if name in _SWEEP_TIMES else name for name in order]
        ends = ("sweep_stop", "sweep_start")
        if changes.keys() >= set(ends):
            highest = self._highest(changes.get("shape", current["shape"]))
            past = [n for n in ends if current[n] is None or current[n] > highest]
            if past:
                first = iter(sorted(ends, key=lambda name: name != past[0]))
                order = [next(first) if name in ends else name for name in order]
            if len(past) == 2:  # the old shape takes the new ends, but not the reverse
                order.sort(key=lambda name: name not in ends)
        pulse = changes.get("shape", current["shape"]) == "pulse"
        ends = current["burst"] and self._ends_burst(changes.keys(), changes)
        if ends and not pulse:  # whose limit is the same in a burst
            order.sort(key=lambda name: name == "frequency")
        order.sort(key=lambda n: n not in _MODE_SHAPES or changes[n] is not False)
        return order

    # The printed ranges that depend on other settings

    # untested: afg3000-ranges
    def range_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        after, asked = _After(settings | changes), changes.keys()
        if "shape" in asked and "frequency" not in asked and settings["frequency"]:
            # A new shape brings the frequency down to its own highest (PM p. 2-53).
            highest = self._highest(changes["shape"])
            after["frequency"] = min(settings["frequency"], highest)
        try:
            for rule in (
                self._shape_problem,
                self._frequency_problem,
                self._sweep_problem,
                self._level_problem,
                self._pulse_problem,
            ):
                if (problem := rule(asked, after)) is not None:
                    return f"The generator's manual doesn't allow that: {problem}."
        except _Unread as unread:
            return (
                f"{unread} couldn't be read, so Beamfind can't tell whether the"
                " generator's manual allows that."
            )
        return None

    def _shape_problem(self, asked: AbstractSet[str], after: _After) -> str | None:
        """A mode has to take the shape. A mode that's on already ends by itself with a
        shape that no page gives it, but where the pages disagree nobody knows."""
        if not asked & {"shape", "phase", *_MODE_SHAPES}:
            return None
        shape = after["shape"]
        if "phase" in asked and shape in ("pulse", "noise", "dc"):
            return f"the shape {shape} has no phase"  # PM p. 2-61
        for mode, shapes in _MODE_SHAPES.items():
            # untested: afg3000-ranges
            unclear = "shape" in asked and shapes == _FEW and shape in _SLOW
            if (mode in asked or unclear) and shape not in shapes and after[mode]:
                off = "" if mode in asked else f". Turn {mode} off first"
                return f"{mode} doesn't go with the shape {shape}{off}"
        return None

    def _stays(self, asked: AbstractSet[str], after: _After, mode: str) -> bool:
        """Whether a mode is on after a change of the mode or of the shape."""
        if not asked & {mode, "shape"} or not after[mode]:
            return False
        return after["shape"] in _MODE_SHAPES[mode]

    @staticmethod
    def _ends_burst(asked: AbstractSet[str], after: Settings) -> bool:
        """Whether another mode is turned on, which ends a burst. Not a sweep: it has no use
        for the frequency, and may not take one."""
        others = asked & (_MODE_SHAPES.keys() - {"burst", "sweep"})
        return "burst" not in asked and any(after[mode] for mode in others)

    def _frequency_problem(self, asked: AbstractSet[str], after: _After) -> str | None:
        """TR pp. 6 to 8 and 15. No manual gives a range for the FSK hop, and TR says that
        a sweep's depends on the shape, so both get the shape's."""
        given = []
        if "frequency" in asked or ("burst" in asked and after["burst"]):
            given.append(("frequency", after.exact("frequency")))
        if "fsk_frequency" in asked or self._stays(asked, after, "fsk"):
            given.append(("fsk_frequency", after.exact("fsk_frequency")))
        ends = asked & {"sweep_start", "sweep_stop"}
        if asked & {"sweep_center", "sweep_span"}:
            center, half = after.exact("sweep_center"), after.exact("sweep_span") / 2
            given += [("sweep_start", center - half), ("sweep_stop", center + half)]
        elif ends or self._stays(asked, after, "sweep"):
            ends = {"sweep_start", "sweep_stop"}
        given += [(name, after.exact(name)) for name in sorted(ends)]
        for name, hz in given:
            shape = after["shape"]
            low = Decimal("0.001" if shape in ("pulse", *_STORED) else "0.000001")
            high = Decimal(str(self._highest(shape)))
            burst = name == "frequency" and after["burst"]
            burst = burst and not self._ends_burst(asked, after)
            if burst and shape in ("sine", *_STORED):
                high /= 2  # TR p. 8
            if not low <= hz <= high:
                return (
                    f"{name} would be {_plain(hz)} Hz, and for the shape {shape}"
                    f"{' in a burst' if burst else ''} it goes from {_plain(low)} to"
                    f" {_plain(high)} Hz"
                )
        return None

    def _sweep_problem(self, asked: AbstractSet[str], after: _After) -> str | None:
        """TR p. 16."""
        if asked & set(_SWEEP_TIMES):
            total = sum(after.exact(name) for name in _SWEEP_TIMES)
            if total > 300:
                return (
                    "a sweep's time, hold and return can come to 300 s together, not"
                    f" {_plain(total)} s"
                )
        return None

    def _level_problem(self, asked: AbstractSet[str], after: _After) -> str | None:
        """TR pp. 8 and 9. ``after`` is at the declared load and in Vpp."""
        if not asked & {"amplitude", "offset", "high", "low"}:
            return None
        if asked & {"high", "low"}:
            high, low = after.exact("high"), after.exact("low")
            swing, center = high - low, (high + low) / 2
        else:
            swing, center = after.exact("amplitude"), after.exact("offset")
        load: Load = after["load"]
        rated = at_load(self._afg, self._afg.open_peak_v, "high_z", load)
        peak = Decimal(str(rated))
        least = Decimal(str(self._afg.minimum_amplitude(load)))
        at = f"at {load_text(load)}"
        if asked != {"offset"} and not least <= swing <= 2 * peak:
            return (
                f"the amplitude goes from {_plain(least)} to {_plain(2 * peak)} Vpp {at},"
                f" not {_plain(swing)} Vpp"
            )
        half = 0 if after["shape"] == "dc" else swing / 2
        if abs(center) + half > peak:
            return (
                f"the signal's peaks can reach ±{_plain(peak)} V {at}, not"
                f" {_plain(abs(center) + half)} V"
            )
        return None

    def _pulse_problem(self, asked: AbstractSet[str], after: _After) -> str | None:
        """PM pp. 2-66 to 2-74 and TR pp. 8, 12 and 15. The pulse settings are kept beside
        another shape, and only a pulse's period follows the frequency."""
        moves = asked & {"frequency", "burst"}
        if asked == {"pwm"} and not after["pwm"]:
            return None
        if not (asked & _PULSE or (moves and after["shape"] == "pulse")):
            return None
        if "pulse_period" not in asked and after["shape"] == "pulse":
            period = 1 / after.exact("frequency")
        else:
            period = after.exact("pulse_period")
        held = after["pulse_hold"] == "width" and "pulse_duty" not in asked
        if held or "pulse_width" in asked:
            width = after.exact("pulse_width")
        else:
            width = period * after.exact("pulse_duty") / 100
        lead, trail = after.exact("pulse_leading"), after.exact("pulse_trailing")
        duty = after.exact("pulse_duty") if "pulse_duty" in asked else None
        gap = Decimal("0.8") * (lead + trail)
        with_period = f"with a period of {period:.6g} s"
        if max(lead, trail) > Decimal("0.625") * period:
            return f"an edge can take up to 0.625 of the period, {with_period}"
        if width > Decimal("999.99") or not _pulse_fits(
            self._afg, period, width, duty, lead + trail
        ):
            return f"a pulse {width:.6g} s wide doesn't fit {with_period} and its edges"
        room = period - width - gap if after["burst"] else period
        if after.exact("pulse_delay") > room:
            return f"the pulse's delay can be up to {room:.6g} s {with_period}"
        if "pwm_deviation" in asked or after["pwm"]:
            spare = min(width, period - width) - max(
                Decimal(str(self._afg.min_pulse_s)), gap
            )
            if period * after.exact("pwm_deviation") / 100 > spare:
                return f"that PWM deviation leaves the pulse no room, {with_period}"
        return None
