"""Rigol's DG1022Z, DG1032Z and DG1062Z generators. Nobody on the project owns one, and
nobody can choose this driver yet. So far Beamfind reads them and turns them off.

Every command is from Rigol's DG1000Z Programming Guide, PGB09106-1110 (PG). What holds at
the panel, and the figures, are from the DG1000Z User's Guide (UG).

Nothing in an answer names its channel, so each one counts only for the question that it
follows, and only if it has the guide's whole form.

An output's mode can be Gated. Then a signal at the back lets the output's signal out or
stops it (PG p. 2-57), and with a negative gate that's so with nothing connected (PG p.
2-55). The guide doesn't say whether the switch wins. So the mode is asked with the switch,
and only an output that isn't gated reads off."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import radians
from typing import Any, Final, NoReturn

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import GeneratorModelRow, Settings
from beamfind.generator.types import InstrumentError
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

# Seven digits and an exponent, on every page with a number.
_NUMBER = r"[+-]?\d\.\d{6}E[+-]\d{2}"
_HIGH_Z = 9.9e37  # PG p. 2-56
_SWITCH: Final = {"ON": True, "OFF": False}
# PG p. 2-72: the waveform, then its frequency, amplitude, offset and phase. An owner's
# program takes DC with the phase left out, so that one may have four fields.
_ALL = rf'"(\w+),({_NUMBER}|DEF),({_NUMBER}|DEF),({_NUMBER})(?:,({_NUMBER}|DEF))?"'
_SHAPES: Final = {
    "SIN": "sine",
    "SQU": "square",
    "RAMP": "ramp",
    "PULSE": "pulse",
    "DC": "dc",
    "NOISE": "noise",
    "USER": "arb",
}
_NO_PEAKS: Final = ("noise", "arb")
# What else a waveform has, each with its catalog entry.
_OWN: Final = {
    "square": {"square_duty": "source.square.duty"},
    "ramp": {"ramp_symmetry": "source.ramp.symmetry"},
    "pulse": {
        "pulse_width": "source.pulse.width",
        "pulse_duty": "source.pulse.duty",
        "pulse_leading": "source.pulse.rise",
        "pulse_trailing": "source.pulse.fall",
    },
}
# With what on the levels that it shows aren't the signal's peaks, by its catalog entry's
# second word.
_OUTPUT_SET = "Utility > Channel Set > Output Set"
_NOT_PEAKS: Final = {
    "modulation": "modulation is on, and AM goes past the levels that are shown. Turn it"
    " off with the generator's Mod key.",
    "sweep": "a sweep is on, which Beamfind doesn't work out yet. Turn it off with the"
    " generator's Sweep key.",
    "burst": "a burst is on, which Beamfind doesn't work out yet. Turn it off with the"
    " generator's Burst key.",
    "harmonics": "harmonics are on, and they come on top of the levels that are shown."
    " Turn them off under Sine > Harm at the generator.",
    "sum": "another waveform is added on top of this one. Turn that off under Utility >"
    " Channel Set > Sum Wforms at the generator.",
    "range": "the range is on hold, and an owner's generator then went to -13 V for a"
    f" moment. Set it to Auto under {_OUTPUT_SET} at the generator.",
}
_COUPLED: Final = ("frequency coupling", "phase coupling", "amplitude coupling")
_MOST_ERRORS = 64  # the guide doesn't say how long the list is
_GATED = (
    "Its output mode is Gated, so a signal at the rear panel, or none, may let its signal"
    f" out while its switch is off. Set the mode to Normal under {_OUTPUT_SET}, then read"
    " it again."
)


@dataclass(frozen=True)
class DG1000ZRow(GeneratorModelRow):
    profile: str

    def load_problem(self, load: float) -> str | None:
        """PG p. 2-56, and p. 1-5 on a decimal for a whole number."""
        return "load must be whole ohms" if load % 1 else None


# UG pp. 5-3 and 2-19 for the levels and PG p. 2-56 for the load. Owners have seen the USB ID
# on a DG1022Z, and the guide has it for a DG1062Z (PG p. 2-197).
_ROWS = tuple(
    DG1000ZRow(
        idn_maker="Rigol Technologies",
        idn_model=model,
        pid="0642",
        name_seen=model == "DG1022Z",
        bench_checked=frozenset(),
        channels=("CH1", "CH2"),
        source_ohms=50,
        open_peak_v=10,
        load_range=(1, 10000),
        resolution_v=0.0001,
        profile="dg1000z",
        from_manual=True,
    )
    for model in ("DG1022Z", "DG1032Z", "DG1062Z")
)


class RigolDG1000Z(GeneratorDriver):
    model = "rigol_dg1000z"
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = _ROWS
    vid = "1ab1"
    catalog_file = "rigol_dg1000z.json"
    family_label = "Rigol DG1000Z"
    checked_text = None
    untested_sentence = "Stay within reach of its Output keys."
    unsure = (
        "whether it takes a turn-off right behind a new waveform, and whether one stops an"
        " output that's gated"
    )
    locks_panel = False  # its lock is refused in the catalog
    # untested: dg1000z-off-gap
    off_gap_s = 0.3
    # untested: dg1000z-pause-before-on
    settle_s = 0.5
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DG1000Z but a stop's last resort,"
        " since the one that an owner has seen was for a generator that had got stuck"
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._gated: set[str] = set()  # the channels that last read so, switched off

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimRigolDG1000Z:
        return SimRigolDG1000Z(serial=unit.instrument_serial, clock=clock)

    # Answers

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, channel: str | None = None
    ) -> re.Match[str] | None:
        """The answer, or None if it hasn't this form."""
        args = {} if channel is None else {"n": int(channel[2:])}
        reply = ctx.query(entry, args)
        if (found := re.fullmatch(form, reply)) is None:
            asked = render(ctx._form(entry, "query"), args)
            ctx.note(
                f"{self.unit.name} answered {asked} with {reply!r}. Rigol's guide has no"
                " such answer, so nothing in it counts."
            )
        return found

    def _word[T](
        self,
        ctx: SequenceContext,
        entry: str,
        words: Mapping[str, T],
        channel: str | None = None,
    ) -> T | None:
        found = self._ask(ctx, entry, "|".join(words), channel)
        return None if found is None else words[found[0]]

    def _number(self, ctx: SequenceContext, entry: str, channel: str) -> float | None:
        found = self._ask(ctx, entry, _NUMBER, channel)
        return None if found is None else float(found[0])

    # untested: dg1000z-gated-unknown
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """On if the switch says so. Off only if the mode, asked after it, is Normal."""
        self._gated.discard(channel)
        if (on := self._word(ctx, "output.state", _SWITCH, channel)) is None:
            return "unknown"
        if on:
            return "on"
        gated = self._gate(ctx, channel)
        if gated:
            self._gated.add(channel)
        if gated is not False:
            return "unknown"
        self._record(ctx, {channel: "off"})  # the class kept what the switch alone says
        return "off"

    def _gate(self, ctx: SequenceContext, channel: str) -> bool | None:
        words = {"NORMAL": False, "GATED": True}
        return self._word(ctx, "output.mode", words, channel)

    def unknown_because(self, channel: str) -> str | None:
        return _GATED if channel in self._gated else None

    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        return f"CH{args['n']}" if entry_id == "output.state" else None

    def output_state(self, reply: str, channel: str) -> OutputState:
        """By the switch alone, which isn't enough for off."""
        return "on" if reply == "ON" else "unknown"

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        ohms = self._number(ctx, "output.load", channel)
        load = "high_z" if ohms == _HIGH_Z else ohms and int(ohms)
        units = {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}
        polarities = {"NORMAL": "normal", "INVERTED": "inverted"}
        settings: Settings = {
            "load": load,
            "unit": self._word(ctx, "source.unit", units, channel),
            "polarity": self._word(ctx, "output.polarity", polarities, channel),
        }
        settings |= self._wave(ctx, channel)
        for name in _NOT_PEAKS:
            settings[name] = self._word(ctx, f"source.{name}", _SWITCH, channel)
        auto = settings.pop("range")
        settings["range_hold"] = None if auto is None else not auto
        return settings | {"gated": self._gate(ctx, channel)}

    def _wave(self, ctx: SequenceContext, channel: str) -> Settings:
        """A waveform with all of its values, or nothing of it. The amplitude is in the
        channel's unit, and high and low are always in volts (PG p. 2-183)."""
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        found = self._ask(ctx, "source.apply", _ALL, channel)
        shape = None if found is None else _SHAPES.get(found[1])
        if found is None or shape is None:
            return nothing
        if shape in _NO_PEAKS:
            return nothing | {"shape": shape}
        if shape == "dc":  # it has no swing
            return {"shape": shape, "amplitude": 0.0, "offset": float(found[4])}
        if None in found.groups() or "DEF" in found.groups():
            ctx.note(f"{found[0]} isn't all of {channel}'s {shape}, so nothing counts.")
            return nothing
        frequency, amplitude, offset, phase = map(float, found.groups()[1:])
        settings: Settings = {
            "shape": shape,
            "frequency": frequency,
            "amplitude": amplitude,
            "offset": offset,
            "high": self._number(ctx, "source.high", channel),
            "low": self._number(ctx, "source.low", channel),
            "phase": round(radians(phase), 6),
        }
        for name, entry in _OWN.get(shape, {}).items():
            settings[name] = self._number(ctx, entry, channel)
        return settings

    def external_inputs(self, settings: Settings) -> dict[str, bool | None]:
        """Where a mode's source is isn't asked, so with one on that's unknown."""
        modes = ("modulation", "sweep", "burst")
        return {mode: False if settings[mode] is False else None for mode in modes}

    def peaks_unknown(self, settings: Settings) -> str | None:
        for name, why in _NOT_PEAKS.items():
            state = settings["range_hold" if name == "range" else name]
            if state is None:
                return f"The peaks aren't known, since the {name} couldn't be read."
            if state:
                return f"The peaks aren't known: {why}"
        if settings["shape"] in _NO_PEAKS:
            return (
                f"The peaks aren't known: no answer says how high {settings['shape']} goes."
                " Choose another waveform at the generator."
            )
        return None

    def coupling(self, ctx: SequenceContext) -> str | None:
        """PG pp. 2-22 and 2-180."""
        name, way = self.unit.name, "Utility > Coupling Set, where Track is too"
        said = self._ask(ctx, "coupling", "FREQ:(ON|OFF),PHASE:(ON|OFF),AMPL:(ON|OFF)")
        states = dict(zip(_COUPLED, said.groups() if said else (None,) * 3))
        words = {"ON": "ON", "INVERTED": "ON", "OFF": "OFF"}
        tracks = [self._word(ctx, "source.track", words, ch) for ch in self.unit.limits]
        states["tracking"] = next((one for one in tracks if one != "OFF"), "OFF")
        if on := [what for what, state in states.items() if state == "ON"]:
            return (
                f"{name}'s channels depend on each other ({listed(on)}): what's done to one"
                f" can change the other, until that's off under {way}."
            )
        if set(states.values()) != {"OFF"}:
            return (
                f"Beamfind couldn't read whether {name}'s channels depend on each other, so"
                f" what's done to one may change the other: check {way}."
            )
        return None

    def power_on(self, ctx: SequenceContext) -> str | None:
        words = {"DEFAULT": "default", "LAST": "last"}
        return self._word(ctx, "system.power_on", words)

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """PG p. 2-199. SCPI's -500 only says that it was switched on."""
        errors = []
        for _ in range(_MOST_ERRORS):
            reply = ctx.query("system.error")
            found = re.fullmatch(r'([+-]?\d+),"(.*)"', reply)
            if found is None:
                said = f"{self.unit.name} answered with {reply!r} in place of an error"
                return [*errors, InstrumentError("fault", said)]
            if (code := int(found[1])) == 0:
                return errors
            if code != -500:
                kind = "refusal" if -300 < code < -99 else "fault"
                errors.append(InstrumentError(kind, reply))
        said = f"{self.unit.name}'s list of errors didn't end"
        return [*errors, InstrumentError("fault", said)]

    # What it hasn't got

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        return None

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        return {}

    # What goes out

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        """No command ends the remote mode, only the Help key (UG p. 1-9)."""
        ctx.record_remote("unknown")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("unknown")

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("output.state", {"n": int(channel[2:]), "state": False})

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """The catalog has a form only for what Beamfind may send."""

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.check_wire(parsed.form, parsed.args)

    def _not_yet(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise ToolError("Beamfind can't set this generator yet. Set it at its panel.")

    send_on = set_load = set_vpp = check_setting = write_setting = _not_yet
    setting_order = setting_matches = send_trigger = release_panel = _not_yet
    live_predicates = check_limits = _not_yet

    # The front and the rear panel

    def panel_stop(self) -> str:
        """UG pp. 1-6 and 1-9. Held down, Help locks the keys."""
        return (
            "If the keys do nothing, press Help briefly, which gives the panel back. Then"
            " press a channel's Output key only if it's lit: it toggles. If unsure, switch"
            " off the generator."
        )

    # untested: dg1000z-rear-sockets
    def _rear(self) -> dict[str, str]:
        """UG pp. 1-11 and 1-12. By UG a Sync signal comes while its channel's output is on.
        It doesn't say that it stops with it."""
        found = {}
        for key, name, what in (
            ("SYNC1", "CH1's Sync/Ext Mod/Trig/FSK", "a Sync or trigger signal"),
            ("SYNC2", "CH2's Sync/Ext Mod/Trig/FSK", "a Sync or trigger signal"),
            ("CLOCK_OUT", "10MHz In/Out", "the 10 MHz clock"),
        ):
            wiring = self.unit.wiring.get(key)
            to = f" (to {wiring})" if wiring else ""
            found[key] = (
                f"{name} on the rear panel{to} may give {what} with both outputs off"
            )
        return found

    def fixed_outputs(self) -> dict[str, str]:
        """UG p. 5-6, which calls the Sync signal TTL-compatible and gives no volts."""
        pulses = "logic pulses, so expect up to 5 V"
        volts = {"SYNC1": pulses, "SYNC2": pulses, "CLOCK_OUT": "up to 3.3 Vpp"}
        return {
            key: f"{text}: {volts[key]}. Beamfind can't switch it."
            for key, text in self._rear().items()
        }

    def always_live(self) -> list[str]:
        return list(self._rear().values())
