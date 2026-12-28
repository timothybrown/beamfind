"""What Siglent's and Rigol's generators with two channels have in common.

They take the nearest that they can do to what's asked, and say nothing. So no value goes out
that's outside the data sheet's ranges, or that another setting would still cut off.

A family's row and these attributes say what differs: ``settings`` (each one's catalog entry
and argument), ``words`` for a shape or polarity, ``high_z``, ``takes`` (what each waveform
has), ``off_only`` (what waits until the output is off), ``not_peaks`` (its modes that go past
the levels shown, and why), ``no_peaks`` (its waveforms without any), ``leaves`` (what's left
to the panel) and ``menus`` (where its channels are coupled). With a ``pulse_hold`` of "duty" in its settings, a pulse keeps its duty
cycle as the frequency changes, else its width."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import degrees, isclose, radians
from typing import Any, ClassVar, NoReturn

from beamfind.catalog.model import Catalog, Form
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, render
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import (
    GeneratorModelRow,
    Load,
    Setting,
    Settings,
    at_load,
    load_text,
)
from beamfind.instruments.base import ToolError
from beamfind.words import listed
from beamfind.workers import Refused, SequenceContext

ENDS = {"high", "low"}
FREQUENCIES = {"frequency", "sweep_start", "sweep_stop"}
SWING = {"amplitude", "offset", *ENDS}
_FIRST = {"sweep", "burst", "burst_mode", "fm", "fm_source", "fm_shape"}
# What else can read differently after a setting. A waveform has values of its own.
MOVES = {
    "shape": {"frequency", "phase", *SWING},
    "frequency": {"pulse_width", "pulse_duty", "square_duty"},
    "amplitude": ENDS,
    "offset": ENDS,
    "high": SWING,
    "low": SWING,
    "pulse_width": {"pulse_duty"},
    "pulse_duty": {"pulse_width"},
}
_POLARITY_UNREAD = "The peaks aren't known, since the polarity couldn't be read."
_INSTEAD = {
    "pulse_period": "Give the frequency.",
    "pulse_hold": "A pulse keeps its width when the frequency changes.",
}


@dataclass(frozen=True)
class TwoChannelRow(GeneratorModelRow):
    """Above the frequency of each of ``steps`` it gives at most that many Vpp at the open
    output. ``shortest_pulse`` says how long a pulse with these edges, and the gap behind it,
    are at least."""

    shape_max_hz: Mapping[str, float]
    steps: tuple[tuple[float, float], ...]
    min_pulse_s: float
    min_edge_s: float
    digits: ClassVar[int] = 6  # of a level that it shows
    hz_near: ClassVar[float] = 1e-9  # as what part of itself a frequency reads back
    # By how much one can be off at another load than 50 ohms and High Z
    odd_load_v: ClassVar[str] = "0"
    steps_halve_peak: ClassVar[bool]  # or else the highest peak stays

    def step(self, hz: float) -> tuple[float, float]:
        """The last one that ``hz`` is above, or 0 Hz with the most that it gives."""
        below = (0.0, 2 * self.open_peak_v)
        return next((one for one in reversed(self.steps) if hz > one[0]), below)

    def shortest_gap(self, edges: list[float], period: float) -> float:
        return self.shortest_pulse(edges)

    def readback_errors(
        self,
        signal: Mapping[str, Setting | None],
        instrument_limits: Mapping[str, float | None] | None = None,
    ) -> tuple[Decimal, Decimal]:
        more = Decimal(self.odd_load_v if signal["load"] not in (50, "high_z") else 0)

        def error(volts: float) -> Decimal:
            shown = Decimal(str(volts))
            step = Decimal(5).scaleb(shown.adjusted() - self.digits)
            return more + (step if shown else 0)

        return error(signal["amplitude"]), error(signal["offset"])


class TwoChannelGenerator(GeneratorDriver):
    moves = MOVES
    instead = _INSTEAD  # what to do about a setting that it hasn't got
    turn_off = ". Turn that off at the generator."  # after each of ``not_peaks``
    leaves = "modulation, sweep, burst and noise"  # to the panel
    # Where an inverted output's offset goes isn't known: why, for its two refusals. A family
    # that knows it has None.
    inverted_offset = None

    @property
    def _row(self) -> TwoChannelRow:
        row = self._configured_row(self.unit)
        assert isinstance(row, TwoChannelRow)
        return row

    def peaks_unknown(self, settings: Settings) -> str | None:
        for name, what in self.not_peaks.items():
            state = settings.get(name, False)
            if state is None:
                said = name.replace("_", " ")
                return f"The peaks aren't known, since {said} couldn't be read."
            if state:
                return f"The peaks aren't known: {what}{self.turn_off}"
        if settings["shape"] in self.no_peaks:
            return (
                f"The peaks aren't known: no answer says how high {settings['shape']} goes."
                " Choose another waveform at the generator."
            )
        if self.inverted_offset and settings["offset"] and settings["polarity"] is None:
            return _POLARITY_UNREAD
        turned = settings["polarity"] == "inverted" and settings["offset"]
        if turned and self.inverted_offset:
            return (
                "The peaks aren't known while the output is inverted with an offset."
                f" {self.inverted_offset[0]} Set the polarity to normal at the generator."
            )
        return None

    def depend(self, states: Mapping[str, str | None]) -> str | None:
        """``coupling``, by whether each thing that couples the channels reads ON or OFF."""
        name = self.unit.name
        # untested: sdg-coupled-refused
        if on := [what for what, state in states.items() if state == "ON"]:
            return (
                f"{name}'s channels depend on each other ({listed(on)}): what's done to"
                " one can change the other, and maybe switch it, until that's off under"
                f" {' or '.join(self.menus)}."
            )
        if set(states.values()) != {"OFF"}:
            return (
                f"Beamfind couldn't read whether {name}'s channels depend on each other, so"
                f" what's done to one may change the other: check {' and '.join(self.menus)}."
            )
        return None

    # What goes out

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("output.state", {"n": int(channel[2:]), "state": False})

    def send_on(self, ctx: SequenceContext, channel: str) -> None:
        if ctx.op_id is None:
            raise Refused("The output is turned on only after the call's commit.")
        ctx.send("output.state", {"n": int(channel[2:]), "state": True})

    def set_load(self, ctx: SequenceContext, channel: str, load: Load) -> None:
        ohms = self.high_z if load == "high_z" else load
        ctx.send("output.load", {"n": int(channel[2:]), "load": ohms})

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """The catalog has a form only for what Beamfind may send."""

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.check_wire(parsed.form, parsed.args)

    def _never(self, *args: Any, **kwargs: Any) -> NoReturn:
        """What nothing calls here, since the catalog has no setting for a direct command."""
        raise ToolError("Beamfind has no such command for this generator.")

    live_predicates = check_limits = _never

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        raise ToolError(
            "Beamfind can't trigger this generator, since it uses no sweep or burst on it."
            " Trigger it at its panel."
        )

    # Settings

    def _argument(self, name: str, value: Setting) -> tuple[str, dict[str, Setting]]:
        if name not in self.settings:
            instead = self.instead.get(
                name,
                f"It leaves {self.leaves} to the panel. Set that there, and turn the output"
                " on there too.",
            )
            raise ToolError(f"Beamfind can't set {name} on this generator. {instead}")
        entry, argument = self.settings[name]
        words = self.words.get(name, {str(value).lower()} - {"infinite"})
        if name != "shape" and str(value).lower() not in words:
            only = listed(list(words)) or "a number"
            raise ToolError(
                f"Beamfind can't set {name}={value} on this generator, only {only}."
            )
        if name == "shape" and str(value).lower() not in self.words[name]:
            raise ToolError(
                f"Beamfind can't set the shape {value} on this generator, only"
                f" {listed(list(self.words[name]))}. Choose one of these, or set it at the"
                " panel and turn the output on there too. A triangle is a ramp with a"
                " ramp_symmetry of 50."
            )
        if name in self.words:
            value = self.words[name][str(value).lower()]
        elif name == "phase":  # 0 to 360 degrees
            value = round(degrees(float(value)), 4) % 360
        return entry, {argument: value}

    def check_setting(self, catalog: Catalog, name: str, value: Setting) -> Setting:
        entry, args = self._argument(name, value)
        form = catalog.entry(entry).set
        assert form is not None
        try:
            sent = re.split("[ ,]", render(form, {"n": 1, **args}))[-1]
        except CommandRefused as error:
            raise Refused(error.reason) from error
        if name in self.words:
            return str(value).lower()  # as it reads
        if name == "phase":
            return round(radians(float(sent)), 6)
        return float(sent) if isinstance(value, float) else value

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        entry, args = self._argument(name, value)
        ctx.send(entry, {"n": int(channel[2:]), **args})
        return self.moves.get(name, set()) - {name}

    def display_error(self, name: str, settings: Settings) -> Decimal | None:
        """High and low have a last digit of their own, beside what the amplitude and the
        offset that they come from are off."""
        amplitude, offset = self._row.readback_errors(settings)
        own = {"amplitude": amplitude, "offset": offset}
        end = {"load": 50, "amplitude": settings.get(name) or 0.0, "offset": 0.0}
        ends = offset + amplitude / 2 + self._row.readback_errors(end)[0]
        return own.get(name, ends if name in ENDS else None)

    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        actual = after[name]
        if not isinstance(value, float) or not isinstance(actual, float):
            return actual == value
        if (error := self.display_error(name, after)) is not None:
            return abs(actual - value) <= float(error) * 1.001
        if name == "phase":  # sent with four decimals of a degree
            return abs(actual - value) < 2e-5
        row = self._row
        near = row.hz_near if name == "frequency" else 6 * 10**-row.digits
        return isclose(actual, value, rel_tol=near, abs_tol=1e-12)

    def highest(self, settings: Settings) -> float:
        """The highest frequency that the signal reaches, or 0 if it isn't known."""
        return settings.get("frequency") or 0.0

    def moved_since(self, sent: dict[str, Setting], settings: Settings) -> list[str]:
        units = dict.fromkeys(SWING, " V") | {"amplitude": " Vpp"}
        return [
            f"{name} reads {settings[name]:.7g}{units.get(name, '')} now, not"
            f" {value:.7g}{units.get(name, '')}: a later setting moved it."
            for name, value in sent.items()
            if isinstance(settings.get(name), int | float)
            and not self.setting_matches(name, value, settings)
        ]

    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """No step may be clipped on the way: the levels go ahead of a frequency that allows
        less, a pulse has to fit its period throughout, and a burst its timer."""

        def grows(name: str) -> bool:
            old = current.get(name)
            return old is None or changes[name] >= old

        old = self._row.step(self.highest(current))[1]
        most = self._row.step(self.highest(current | changes))[1]
        less = most < self._row.step(0)[1] and most <= old
        up = "frequency" in changes and grows("frequency")
        held = "duty" if current.get("pulse_hold") == "duty" else "width"

        def place(name: str) -> int:
            if name in ("shape", "polarity"):
                return 0 if name == "shape" or changes[name] == "normal" else 9
            if name in _FIRST:
                return 1
            if name == "trigger_source":  # nothing has to fit an unchosen timer
                return 5 if changes[name] == "timer" else 1
            if name == "trigger_timer":  # one that isn't known yet may be longer
                return 1 if current.get(name) and grows(name) else 6
            if name in ("burst_cycles", "fm_deviation", "fm_frequency"):
                return 4 if grows(name) else 2
            if name in ("pulse_leading", "pulse_trailing", "pulse_delay"):
                return 8 if grows(name) else 1
            before = less if name in SWING else name == f"pulse_{held}" and up
            return 2 if before else 3 if name in FREQUENCIES else 4

        return sorted(changes, key=place)

    def live_problem(
        self, channel: str, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """A width that's kept while the frequency goes up could fill the period, and a duty
        cycle that's kept could leave next to nothing."""
        if found := [name for name in self.off_only if name in changes]:
            return (
                f"Turn {channel} off to change its {listed(found)}, or leave that out to"
                " change the rest."
            )
        up = changes.get("frequency", 0.0) > (settings.get("frequency") or 0.0)
        kept = settings.get("pulse_hold") == "duty"
        if up and not kept and "pulse_duty" in changes:
            return (
                "In between, the pulse could be high almost all the time. Give pulse_width"
                f" in place of pulse_duty, or turn {channel} off first."
            )
        if up and kept and "pulse_width" in changes:
            return (
                "In between, the pulse could be too short. Give pulse_duty in place of"
                f" pulse_width, or turn {channel} off first."
            )
        return None

    def frequency_ceiling(self, shape: Setting) -> float | None:
        return self._row.shape_max_hz.get(str(shape))

    def range_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """With a new waveform, what depends on its own values waits until they're read."""
        shape = str(changes.get("shape", settings["shape"]))
        if shape == "square" and "pulse_duty" in changes:
            top = self._row.shape_max_hz["pulse"] / 1e6
            return (
                "Beamfind can't set a square's duty cycle. Use shape=\"pulse\" with pulse_duty,"
                f" which goes up to {top:g} MHz."
            )
        takes = self.takes[shape] | {"shape", "polarity"}
        if other := sorted(changes.keys() - takes):
            return f"The shape {shape} has no {listed(other)}. It has {listed(sorted(takes))}."
        return self.level_problem(changes, settings, shape) or (
            self._pulse_problem(changes, settings) if shape == "pulse" else None
        )

    @staticmethod
    def swing(
        changes: dict[str, Setting], settings: Settings, shape: str
    ) -> tuple[float | None, float | None]:
        """The amplitude and offset then. DC has an offset of its own, unknown until read."""
        own = "shape" in changes and "dc" in (shape, settings["shape"])
        after = settings | (dict.fromkeys(SWING) if own else {}) | changes
        swing, center = after["amplitude"], after["offset"]
        if changes.keys() & ENDS:
            swing = center = None
            if None not in (after["high"], after["low"]):
                swing = after["high"] - after["low"]
                center = (after["high"] + after["low"]) / 2
        return 0.0 if shape == "dc" else swing, center

    def level_problem(
        self, changes: dict[str, Setting], settings: Settings, shape: str
    ) -> str | None:
        """Only the user's own load counts."""
        row, load = self._row, settings["load"]
        swing, center = self.swing(changes, settings, shape)
        # One that couldn't be read may be inverted.
        turned = changes.get("polarity", settings["polarity"]) != "normal"
        own_dc = "shape" in changes and "dc" in (shape, settings["shape"])
        if self.inverted_offset and (
            (turned and (center or changes.keys() & ENDS))
            or (own_dc and settings["polarity"] != "normal")
        ):
            if settings["polarity"] is None and changes.get("polarity") != "inverted":
                return _POLARITY_UNREAD
            return (
                "An inverted output can't have an offset here, since"
                f" {self.inverted_offset[1]}. Set the polarity to normal first, or"
                " give an amplitude with an offset of 0."
            )
        old = self.highest(settings)
        hz = min(self.highest(settings | changes), row.shape_max_hz.get(shape, 0.0))
        above, vpp = row.step(hz)
        if not (changes.keys() & SWING or vpp < row.step(old)[1]):
            return None
        most = at_load(row, vpp, "high_z", load)
        top = vpp / 2 if row.steps_halve_peak else row.open_peak_v
        peak = at_load(row, top, "high_z", load)
        shown = {"load": load, "amplitude": swing or 0.0, "offset": center or 0.0}
        amplitude, offset = map(float, row.readback_errors(shown))
        at = f"at {load_text(load)}" + f" above {above / 1e6:g} MHz" * bool(above)
        least = row.minimum_amplitude(load)
        fits = least - amplitude <= (swing or least) <= most + amplitude
        if shape != "dc" and (swing == 0 or not fits):
            return (
                f"The amplitude goes from {least:g} to {most:.6g} Vpp {at}, not"
                f" {swing:.6g} Vpp."
            )
        most = abs(center or 0.0) + (swing or 0.0) / 2
        if most > peak + offset + amplitude / 2:
            return f"The signal's peaks can reach ±{peak:.6g} V {at}, not {most:.6g} V."
        return None

    def _pulse_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        asked, row, after = changes.keys(), self._row, settings | changes
        if {"pulse_width", "pulse_duty"} <= asked:
            return (
                "The width and the duty cycle are one setting. Give only one of them."
            )
        edges = [after.get(name) for name in ("pulse_leading", "pulse_trailing")]
        hz, width = after.get("frequency"), after.get("pulse_width")
        kept = after.get("pulse_hold") == "duty" and "pulse_width" not in asked
        by_duty = "pulse_duty" in asked or ("frequency" in asked and kept)
        needs = ["pulse_duty" if by_duty else "pulse_width"]
        needs += ["pulse_leading", "pulse_trailing"]
        unread = [name for name in needs if after.get(name) is None]
        moves = asked & {"frequency", "pulse_duty", *needs}
        if unread and moves and settings["shape"] == "pulse":
            return (
                f"Beamfind couldn't read {listed(unread)}, so it can't tell whether the pulse"
                " would still fit. Make this change at the generator."
            )
        if not asked - SWING - {"shape", "polarity"} or unread or hz is None:
            return None
        if min(edges) < row.min_edge_s * (1 - 1e-6):
            return f"An edge takes at least {row.min_edge_s:g} s, not {min(edges):g} s."
        period = 1 / hz
        if by_duty:
            width = period * after["pulse_duty"] / 100
        least = row.shortest_pulse(edges) * (1 - 1e-6)
        gap = row.shortest_gap(edges, period) * (1 - 1e-6)
        if not least <= width <= period - gap:
            needs = (
                f"it takes at least {least:.6g} s, and the gap behind it {gap:.6g} s"
            )
            if gap == least:
                needs = f"it and the gap behind it take at least {least:.6g} s each"
            return (
                f"A pulse {width:.6g} s wide doesn't fit a period of {period:.6g} s: with"
                f" these edges {needs}. Give a"
                f" {'pulse_duty' if by_duty and kept else 'pulse_width'} that fits."
            )
        # untested: sdg-pulse-gap
        if abs(after.get("pulse_delay") or 0.0) > period * (1 + 1e-6):
            return f"The pulse's delay can be up to one period, {period:.6g} s."
        return None
