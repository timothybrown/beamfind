"""Siglent's SDG2000X and SDG1000X generators. Nobody on the project owns one.

Every command is from Siglent's SDG Series Programming Guide PG02_E05C (PG). What holds at
the panel is from the user manuals (UM), and the figures are from the data sheets (DS), the
SDG2000X's first and then the SDG1000X's where their pages differ.

It takes the nearest that it can do to what's asked, and says nothing. So Beamfind sends no
value outside the data sheet's ranges, sends one setting at a time and reads the channel
after each. A setting can also get lost behind one that still runs, and the question in
between prevents that.

Each answer starts with its question's header, and with that its channel. One that names
another channel, or hasn't the guide's form, counts for nothing."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import degrees, isclose, radians
from typing import Any, ClassVar, Final, NoReturn

from beamfind.catalog.model import Catalog, Form
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import (
    GeneratorModelRow,
    Load,
    Setting,
    Settings,
    at_load,
    load_text,
)
from beamfind.generator.types import InstrumentError
from beamfind.instruments.base import (
    IdentitySequence,
    ModelRow,
    OutputState,
    ToolError,
)
from beamfind.sim.siglent_sdg import SimSiglentSDG
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import Refused, SequenceContext

_NUMBER = r"([+-]?\d+(?:\.\d+)?(?:e[+-]\d+)?)"
# PG pp. 15 and 16. Newer firmware adds what the output does at power-on, which has nothing
# to do with what it does now.
_OUTPUT = r"(ON|OFF),LOAD,(HZ|\d+)(?:,POWERON_STATE,\w+)?,PLRT,(NOR|INVT)"
# What the answer to BSWV? has for each waveform (PG pp. 17 to 19).
_LEVELS = "FRQ AMP OFST HLEV LLEV"
_WAVES: Final = {
    "SINE": f"{_LEVELS} PHSE",
    "SQUARE": f"{_LEVELS} PHSE DUTY",
    "RAMP": f"{_LEVELS} PHSE SYM",
    "PULSE": f"{_LEVELS} DUTY WIDTH RISE FALL DLY",
    "DC": "OFST",
}
_NO_PEAKS: Final = ("NOISE", "ARB", "PRBS", "IQ")
# Each value's name for configure, and its unit in the answer.
_VALUES: Final = {
    "FRQ": ("frequency", "HZ"),
    "AMP": ("amplitude", "V"),
    "OFST": ("offset", "V"),
    "HLEV": ("high", "V"),
    "LLEV": ("low", "V"),
    "PHSE": ("phase", ""),
    "SYM": ("ramp_symmetry", ""),
    "DUTY": ("duty", ""),
    "WIDTH": ("pulse_width", ""),
    "RISE": ("pulse_leading", "S"),
    "FALL": ("pulse_trailing", "S"),
    "DLY": ("pulse_delay", ""),
}
# What the answer may have beside them.
_BESIDE: Final = {"WVTP", "PERI", "AMPVRMS", "AMPDBM", "MAX_OUTPUT_AMP"}
# With what on the levels that it shows aren't the signal's peaks, and why.
_NOT_PEAKS: Final = {
    "modulation": "modulation is on, and AM goes past the levels that are shown",
    "sweep": "a sweep is on, which Beamfind doesn't work out yet",
    "burst": "a burst is on, which Beamfind doesn't work out yet",
    "harmonics": "harmonics are on, and they come on top of the levels that are shown",
    "combined": "Wave Combine is on, and it adds the other channel's signal",
}
_COUPLED: Final = {
    "TRACE": "tracking",
    "FCOUP": "frequency coupling",
    "PCOUP": "phase coupling",
    "ACOUP": "amplitude coupling",
}
_SOURCES: Final = {"INT": "internal", "EXT": "external", "MAN": "manual"}
# Each setting's catalog entry, and its argument's name there.
_SETTINGS: Final = {
    "shape": ("wave.shape", "shape"),
    "polarity": ("output.polarity", "polarity"),
    "ramp_symmetry": ("wave.symmetry", "symmetry"),
    "pulse_width": ("wave.width", "width"),
    "pulse_duty": ("wave.duty", "duty"),
    "pulse_leading": ("wave.rise", "rise"),
    "pulse_trailing": ("wave.fall", "fall"),
    "pulse_delay": ("wave.delay", "delay"),
    **{
        name: (f"wave.{name}", name)
        for name in ("frequency", "amplitude", "offset", "high", "low", "phase")
    },
}
_ENDS: Final = {"high", "low"}
_SWING: Final = {"amplitude", "offset", *_ENDS}
# What else can read differently after a setting. A waveform has values of its own.
_MOVES: Final = {
    "shape": {"frequency", "phase", *_SWING},
    "frequency": {"pulse_width", "pulse_duty", "square_duty"},
    "amplitude": _ENDS,
    "offset": _ENDS,
    "high": _SWING,
    "low": _SWING,
    "pulse_width": {"pulse_duty"},
    "pulse_duty": {"pulse_width"},
}
_POLARITY: Final = {"normal": "NOR", "inverted": "INVT"}


@dataclass(frozen=True)
class SDGRow(GeneratorModelRow):
    """Above ``halves_hz`` it gives half the levels."""

    profile: str
    shape_max_hz: Mapping[str, float]
    halves_hz: float
    min_pulse_s: float
    min_edge_s: float
    may_change: ClassVar[str] = "levels, frequency, phase, symmetry and pulse settings"

    def minimum_amplitude(self, load: Load) -> float:
        """DS p. 9 halves the 2 mVpp at 50 ohms. An owner's SDG2042X showed no less than 2
        at any load, so its series keeps that."""
        # untested: sdg-2mv-at-50
        if self.profile == "sdg2000x":
            return 0.002
        return at_load(self, 0.002, "high_z", load)

    def load_problem(self, load: float) -> str | None:
        """An owner's SDG2042X cut the rest off."""
        return "load must be whole ohms" if load % 1 else None

    def readback_errors(
        self,
        signal: Mapping[str, Setting | None],
        instrument_limits: Mapping[str, float | None] | None = None,
    ) -> tuple[Decimal, Decimal]:
        """An owner's SDG2042X showed six digits, and at a load other than 50 ohms and High Z
        a level that was up to 0.3 mV off."""

        def error(volts: float) -> Decimal:
            shown = Decimal(str(volts))
            half_step = Decimal(5).scaleb(shown.adjusted() - 6) if shown else Decimal(0)
            # untested: sdg-load-rounding
            exact = signal["load"] in (50, "high_z")
            return half_step + (0 if exact else Decimal("0.0003"))

        return error(signal["amplitude"]), error(signal["offset"])


# DS pp. 7 to 9 for the ranges, and UM pp. 107 and 102 for the load. An owner read steps of 0.1 mV.
# Owners have seen all three USB IDs, two of them on an SDG2122X. Which model has which
# isn't known, so each stands for all (``rows_for_pid``).
# untested: sdg-usb-ids
_ROWS = tuple(
    SDGRow(
        idn_maker="Siglent Technologies",
        idn_model=model,
        pid=pid,
        name_seen=model in ("SDG2042X", "SDG2122X"),
        bench_checked=frozenset(),
        channels=("CH1", "CH2"),
        source_ohms=50,
        open_peak_v=10,
        load_range=(50, 100000),
        resolution_v=0.0001,
        profile=profile,
        from_manual=True,
        shape_max_hz={
            "sine": sine,
            "square": min(sine, square),
            "ramp": ramp,
            "pulse": pulse,
        },
        halves_hz=halves,
        min_pulse_s=width,
        min_edge_s=edge,
    )
    for profile, square, ramp, pulse, halves, width, edge, models in (
        (
            *("sdg2000x", 25e6, 1e6, 25e6, 20e6, 16.3e-9, 8.4e-9),
            {"SDG2042X": ("ee38", 40e6), "SDG2082X": ("ee38", 80e6)}
            | {"SDG2122X": ("1102", 120e6)},
        ),
        (
            *("sdg1000x", 60e6, 500e3, 12.5e6, 10e6, 32.6e-9, 16.8e-9),
            {"SDG1032X": ("1103", 30e6), "SDG1062X": ("1103", 60e6)},
        ),
    )
    for model, (pid, sine) in models.items()
)


class SiglentSDG(GeneratorDriver):
    model = "siglent_sdg"
    # untested: sdg-network-first
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = _ROWS
    vid = "f4ec"
    catalog_file = "siglent_sdg.json"
    family_label = "Siglent SDG"
    checked_text = None
    untested_sentence = "Stay within reach of its Output keys."
    # untested: sdg-network-first
    # untested: sdg-off-gap
    unsure = (
        "whether its USB connection holds up, and whether it takes every command that comes"
        " close behind another"
    )
    bench_sheet = "siglent-sdg"
    # untested: sdg-harmonics-unread
    # Who didn't answer the question for harmonics, and how often that one had been away.
    _silent = None
    _answers = None  # the last one that did answer it, whose later silence is a fault
    locks_panel = False  # PG p. 59 has the only such command for another series
    # untested: sdg-off-gap
    # An owner's SDG2042X took up to 0.26 s for its switch, which has a relay.
    off_gap_s = 0.3
    waveform_first = True
    # UM p. 126
    approval_caveat = (
        "Only Beamfind limits the levels. If the generator's own protection turns the"
        " output off, Beamfind sees that it's off, but not why."
    )
    identity_sequence = IdentitySequence()
    # untested: sdg-network-first
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an SDG but a stop's last resort,"
        " since an owner's refused the clear"
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimSiglentSDG:
        return SimSiglentSDG(serial=unit.instrument_serial, clock=clock)

    # untested: sdg-usb-ids
    @classmethod
    def rows_for_pid(cls, pid: str) -> tuple[ModelRow, ...]:
        return cls.models if pid.lower() in cls.pids() else ()

    @property
    def _sdg(self) -> SDGRow:
        row = self._configured_row(self.unit)
        assert isinstance(row, SDGRow)
        return row

    # Answers

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, channel: str | None = None
    ) -> re.Match[str] | None:
        """What stands behind the question's own header, or None if that hasn't this form."""
        args = {} if channel is None else {"n": int(channel[2:])}
        reply = ctx.query(entry, args)
        asked = render(ctx._form(entry, "query"), args)
        found = re.fullmatch(f"{re.escape(asked.removesuffix('?'))} {form}", reply)
        if found is None:
            self._odd(ctx, asked, reply)
        return found

    def _odd(self, ctx: SequenceContext, asked: str, reply: str) -> None:
        ctx.note(
            f"{self.unit.name} answered {asked} with {reply!r}. Siglent's guide has no such"
            " answer, so nothing in it counts."
        )

    @staticmethod
    def _pairs(found: re.Match[str] | None) -> dict[str, str]:
        """The names and values in an answer, or nothing if they aren't in pairs."""
        parts = found[1].split(",") if found else []
        pairs = dict(zip(parts[::2], parts[1::2], strict=False))
        return pairs if 2 * len(pairs) == len(parts) else {}

    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        reply = ctx.query("output.state", {"n": int(channel[2:])})
        return self.output_state(reply, channel)

    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        return f"CH{args['n']}" if entry_id == "output.state" else None

    def output_state(self, reply: str, channel: str) -> OutputState:
        found = re.fullmatch(f"C{channel[2:]}:OUTP {_OUTPUT}", reply)
        return {"ON": "on", "OFF": "off"}[found[1]] if found else "unknown"

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        output = self._ask(ctx, "output.state", _OUTPUT, channel)
        load = polarity = None
        if output is not None:
            load = "high_z" if output[2] == "HZ" else int(output[2])
            polarity = {"NOR": "normal", "INVT": "inverted"}[output[3]]
        settings = {"load": load, "unit": "Vpp", "polarity": polarity}
        found = self._ask(ctx, "wave", "(.+)", channel)
        settings |= self._wave(self._pairs(found))
        if found and settings["shape"] is None:
            self._odd(ctx, f"C{channel[2:]}:BSWV?", found.string)
        if settings["shape"] == "sine":  # with another one no answer may come
            settings["harmonics"] = self._harmonics(ctx, channel)
        for mode in ("modulation", "sweep", "burst"):
            settings |= self._mode(ctx, mode, channel)
        found = self._ask(ctx, "combine", "(ON|OFF)", channel)
        settings["combined"] = found and found[1] == "ON"
        found = self._ask(ctx, "phase.mode", "(PHASE-?LOCKED|INDEPENDENT)")
        settings["phase_mode"] = found and found[1].replace("-", "_").lower()
        return settings

    def _harmonics(self, ctx: SequenceContext, channel: str) -> bool | None:
        """An owner's SDG2042X gave no answer to this one. That costs the connection, so it
        isn't asked again of the same one until that has been away."""
        # untested: sdg-harmonics-unread
        now = ctx.unit.identity, ctx.unit.away
        if self._silent == now:
            return None
        self._silent = None
        name = self.unit.name
        try:
            found = self._ask(ctx, "harmonics", ",?HARMSTATE,(ON|OFF)(?:,.+)?", channel)
        except AmbiguousIO as error:
            if error.phase == "read" and self._answers != ctx.unit.identity:
                self._silent = now
                error.add_note(
                    f"{name} may not know that question. After {name}_output_off, Beamfind"
                    " goes on without it."
                )
            raise
        if found is not None:
            self._answers = ctx.unit.identity
        return found and found[1] == "ON"

    # untested: sdg-harmonics-unread
    def unseen(self, channel: str, settings: Settings) -> str | None:
        if self._silent is None or settings["shape"] != "sine":
            return None
        return (
            f"Beamfind can't read whether {channel}'s harmonics are on, which would go past"
            " these levels. Check the generator's screen first: Waveforms > Sine > Harmonic."
        )

    @staticmethod
    def _wave(pairs: Mapping[str, str]) -> Settings:
        """All of a waveform's values, or none if one is missing or hasn't its unit."""
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        shape = pairs.get("WVTP", "")
        if shape in _NO_PEAKS:
            return nothing | {"shape": shape.lower()}
        if shape not in _WAVES or pairs.keys() - _VALUES.keys() - _BESIDE:
            return nothing
        settings: Settings = {"shape": shape.lower()}
        for key in _WAVES[shape].split():
            name, unit = _VALUES[key]
            found = re.fullmatch(_NUMBER + unit, pairs.get(key, ""))
            if found is None:
                return nothing
            settings[name] = float(found[1])
            if unit == "V":  # an owner's had leftovers such as 2.22045e-16
                settings[name] = round(settings[name], 9) + 0.0
        if shape == "DC":  # it has no swing
            return settings | {"amplitude": 0.0}
        if "phase" in settings:
            settings["phase"] = round(radians(settings["phase"]), 6)
        if "duty" in settings:
            settings[f"{settings['shape']}_duty"] = settings.pop("duty")
        return settings

    def _mode(self, ctx: SequenceContext, mode: str, channel: str) -> Settings:
        """Whether it's on, and then its source. A modulation says its kind, which stands
        before STATE in the guide (PG p. 24) and after it by what owners read."""
        form = r"(?:STATE,OFF|(?:(\w+),)?STATE,ON,((\w+),.+))"
        found = self._ask(ctx, mode, form, channel)
        if found is None:
            return {mode: None}
        if found[2] is None:
            return {mode: False}
        kind = (found[1] or found[3]).lower() if mode == "modulation" else True
        source = re.search(r",(?:SRC|TRSR),(\w+)", found[2])
        said = source and _SOURCES.get(source[1], source[1])
        return {mode: kind, f"{mode}_source": said}

    def external_inputs(self, settings: Settings) -> dict[str, bool | None]:
        """Another channel's signal counts as external."""
        found = {}
        for mode in ("modulation", "sweep", "burst"):
            source = settings.get(f"{mode}_source")
            unread = settings.get(mode) is None or (settings[mode] and source is None)
            found[mode] = None if unread else source not in (None, "internal", "manual")
        return found

    def peaks_unknown(self, settings: Settings) -> str | None:
        for name, what in _NOT_PEAKS.items():
            state = settings.get(name, False)
            # untested: sdg-harmonics-unread
            if state is None and (name != "harmonics" or not self._silent):
                return f"The peaks aren't known, since {name} couldn't be read."
            if state:
                return (
                    f"The peaks aren't known: {what}. Turn that off at the generator."
                )
        if str(settings["shape"]).upper() in _NO_PEAKS:
            return (
                f"The peaks aren't known: no answer says how high {settings['shape']} goes."
                " Choose another waveform at the generator."
            )
        # untested: sdg-inverted-offset
        if settings["polarity"] == "inverted" and settings["offset"]:
            return (
                "The peaks aren't known while the output is inverted with an offset. By"
                " the user manual the offset stays, and an owner measured that it turns"
                " over too. Set the polarity to normal at the generator."
            )
        return None

    def coupling(self, ctx: SequenceContext) -> str | None:
        """PG pp. 60, 84, 85 and 131. With tracking on, some firmware says no more."""
        name = self.unit.name
        pairs = self._pairs(self._ask(ctx, "coupling", "(.+)"))
        asked = ["TRACE"] if pairs.get("TRACE") == "ON" else list(_COUPLED)
        states = {_COUPLED[key]: pairs.get(key) for key in asked}
        for channel in self.unit.limits:
            found = self._ask(ctx, "combine", "(ON|OFF)", channel)
            states[f"{channel}'s Wave Combine"] = found and found[1]
        # untested: sdg-coupled-refused
        if on := [what for what, state in states.items() if state == "ON"]:
            return (
                f"{name}'s channels depend on each other ({listed(on)}): what's done to"
                " one can change the other, and maybe switch it, until that's off under"
                " Utility > CH Copy Coupling or Utility > Output Setup."
            )
        if set(states.values()) != {"OFF"}:
            return (
                f"Beamfind couldn't read whether {name}'s channels depend on each other, so"
                " what's done to one may change the other: check Utility > CH Copy"
                " Coupling and Utility > Output Setup."
            )
        return None

    def power_on(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "power_on", "(DEFAULT|LAST|USER)")
        return found and found[1].lower()

    # What it hasn't got

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        return None

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        return {}

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """The guide has no command for them."""
        return []

    # What goes out

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        """Commands work in the local state too (PG p. 8), and none here ends it."""
        ctx.record_remote("local")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("local")

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("output.state", {"n": int(channel[2:]), "state": False})

    def send_on(self, ctx: SequenceContext, channel: str) -> None:
        if ctx.op_id is None:
            raise Refused("The output is turned on only after the call's commit.")
        ctx.send("output.state", {"n": int(channel[2:]), "state": True})

    def set_load(self, ctx: SequenceContext, channel: str, load: Load) -> None:
        ohms = "HZ" if load == "high_z" else load
        ctx.send("output.load", {"n": int(channel[2:]), "load": ohms})

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """The catalog has a form only for what Beamfind may send."""

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.check_wire(parsed.form, parsed.args)

    def _never(self, *args: Any, **kwargs: Any) -> NoReturn:
        """What nothing calls here: its levels are always in Vpp, its panel is never locked,
        and the catalog has no setting for a direct command."""
        raise ToolError("Beamfind has no such command for this generator.")

    set_vpp = release_panel = live_predicates = check_limits = _never

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        raise ToolError(
            "Beamfind can't trigger this generator, since it uses no sweep or burst on it."
            " Trigger it at its panel."
        )

    # Settings

    @staticmethod
    def _argument(name: str, value: Setting) -> tuple[str, dict[str, Setting]]:
        if name not in _SETTINGS:
            instead = {
                "pulse_period": "Give the frequency.",
                "pulse_hold": "A pulse keeps its width when the frequency changes.",
            }.get(
                name,
                "It leaves modulation, sweep, burst and noise to the panel. Set that there,"
                " and turn the output on there too.",
            )
            raise ToolError(f"Beamfind can't set {name} on this generator. {instead}")
        entry, argument = _SETTINGS[name]
        if name == "shape":
            if str(value).upper() not in _WAVES:
                raise ToolError(
                    f"Beamfind can't set the shape {value} on this generator, only"
                    f" {listed([wave.lower() for wave in _WAVES])}. Choose one of these, or"
                    " set it at the panel and turn the output on there too. A triangle is a"
                    " ramp with a ramp_symmetry of 50."
                )
            value = str(value).upper()
        elif name == "polarity":
            value = _POLARITY[str(value)]
        elif name == "phase":  # PG p. 18: 0 to 360 degrees
            value = round(degrees(float(value)), 4) % 360
        return entry, {argument: value}

    def check_setting(self, catalog: Catalog, name: str, value: Setting) -> Setting:
        entry, args = self._argument(name, value)
        form = catalog.entry(entry).set
        assert form is not None
        try:
            sent = render(form, {"n": 1, **args}).rpartition(",")[2]
        except CommandRefused as error:
            raise Refused(error.reason) from error
        if name == "shape":
            return sent.lower()  # as it reads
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
        return _MOVES.get(name, set()) - {name}

    def display_error(self, name: str, settings: Settings) -> Decimal | None:
        """High and low are shown with six digits too, from the amplitude and offset."""
        amplitude, offset = self._sdg.readback_errors(settings)
        own = {"amplitude": amplitude, "offset": offset}
        end = {"load": 50, "amplitude": settings.get(name) or 0.0, "offset": 0.0}
        ends = offset + amplitude / 2 + self._sdg.readback_errors(end)[0]
        return own.get(name, ends if name in _ENDS else None)

    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        """An owner read back what was sent, to six digits, or ten for the frequency."""
        actual = after[name]
        if not isinstance(value, float) or not isinstance(actual, float):
            return actual == value
        if (error := self.display_error(name, after)) is not None:
            return abs(actual - value) <= float(error) * 1.001
        if name == "phase":  # sent with four decimals of a degree
            return abs(actual - value) < 2e-5
        return isclose(
            actual, value, rel_tol=1e-9 if name == "frequency" else 6e-6, abs_tol=1e-12
        )

    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """No step may be clipped on the way: above the frequency where the levels halve
        they go first, and a pulse has to fit its period throughout."""

        def grows(name: str) -> bool:
            old = current.get(name)
            return old is None or changes[name] >= old

        above = (
            changes.get("frequency", current.get("frequency") or 0)
            > self._sdg.halves_hz
        )
        up = "frequency" in changes and grows("frequency")

        def place(name: str) -> int:
            if name in ("shape", "polarity"):
                return 0 if name == "shape" or changes[name] == "normal" else 9
            if name in ("pulse_leading", "pulse_trailing", "pulse_delay"):
                return 8 if grows(name) else 1
            before = above if name in _SWING else name == "pulse_width" and up
            return 2 if before else 3 if name == "frequency" else 4

        return sorted(changes, key=place)

    def live_problem(
        self, channel: str, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """A new waveform or polarity can jump: DC has an offset of its own, a pulse a delay,
        and where an offset goes when the output is inverted isn't known. A pulse keeps its
        width when the frequency goes up, until its duty cycle is set."""
        # untested: sdg-shape-off-only
        # untested: sdg-polarity-off-only
        if found := [name for name in ("shape", "polarity") if name in changes]:
            return (
                f"Turn {channel} off to change its {listed(found)}, or leave that out to"
                " change the rest."
            )
        up = changes.get("frequency", 0.0) > (settings.get("frequency") or 0.0)
        if up and "pulse_duty" in changes:
            return (
                "In between, the pulse could be high almost all the time. Give pulse_width"
                f" in place of pulse_duty, or turn {channel} off first."
            )
        return None

    # The ranges, since it says nothing about a value that's outside them

    def frequency_ceiling(self, shape: Setting) -> float | None:
        return self._sdg.shape_max_hz.get(str(shape))

    def range_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """With a new waveform, what depends on its own values waits until they're read."""
        after, shape = settings | changes, str(changes.get("shape", settings["shape"]))
        takes = {_VALUES[key][0] for key in _WAVES[shape.upper()].split()}
        takes = takes - {"duty"} | {"shape", "polarity"}
        if shape == "pulse":
            takes.add("pulse_duty")
        elif shape == "square" and "pulse_duty" in changes:
            top = self._sdg.shape_max_hz["pulse"] / 1e6
            return (
                "Beamfind can't set a square's duty cycle. Use shape=\"pulse\" with pulse_duty,"
                f" which goes up to {top:g} MHz."
            )
        if other := sorted(changes.keys() - takes):
            return f"The shape {shape} has no {listed(other)}. It has {listed(sorted(takes))}."
        if "phase" in changes and settings["phase_mode"] == "independent":  # UM p. 125
            return (
                "The generator takes no phase in its independent mode. Choose Phase-locked"
                " there under Utility > Mode."
            )
        return self._level_problem(changes, settings, shape) or (
            self._pulse_problem(changes, after) if shape == "pulse" else None
        )

    def _level_problem(
        self, changes: dict[str, Setting], settings: Settings, shape: str
    ) -> str | None:
        """DS p. 9, and an owner's SDG2042X kept every level inside 5 V where the amplitude
        halves. Only the user's own load counts."""
        asked, row = changes.keys(), self._sdg
        own_dc = "shape" in asked and "dc" in (shape, settings["shape"])
        after = settings | (dict.fromkeys(_SWING) if own_dc else {}) | changes
        if asked & _ENDS:
            swing = center = None
            if None not in (after["high"], after["low"]):
                swing = after["high"] - after["low"]
                center = (after["high"] + after["low"]) / 2
        else:
            swing, center = after["amplitude"], after["offset"]
        if shape == "dc":
            swing = 0.0
        # untested: sdg-inverted-offset
        inverted = after["polarity"] == "inverted"
        if (inverted and (center or asked & _ENDS)) or (
            own_dc and settings["polarity"] == "inverted"
        ):
            return (
                "An inverted output can't have an offset here, since the user manual and an"
                " owner disagree on where it goes. Set the polarity to normal first, or"
                " give an amplitude with an offset of 0."
            )
        old = settings.get("frequency") or 0.0
        hz = min(changes.get("frequency", old), row.shape_max_hz.get(shape, 0.0))
        above = hz > row.halves_hz
        if not (asked & _SWING or (above and old <= row.halves_hz)):
            return None
        load = settings["load"]
        # untested: sdg-5v-above-step
        peak = at_load(row, row.open_peak_v / (1 + above), "high_z", load)
        shown = {"load": load, "amplitude": swing or 0.0, "offset": center or 0.0}
        amplitude, offset = map(float, row.readback_errors(shown))
        at = f"at {load_text(load)}"
        if above:
            at += f" above {row.halves_hz / 1e6:g} MHz"
        least = row.minimum_amplitude(load)
        fits = least - amplitude <= (swing or least) <= 2 * peak + amplitude
        if shape != "dc" and (swing == 0 or not fits):
            return (
                f"The amplitude goes from {least:g} to {2 * peak:.6g} Vpp {at}, not"
                f" {swing:.6g} Vpp."
            )
        most = abs(center or 0.0) + (swing or 0.0) / 2
        if most > peak + offset + amplitude / 2:
            return f"The signal's peaks can reach ±{peak:.6g} V {at}, not {most:.6g} V."
        return None

    def _pulse_problem(
        self, changes: dict[str, Setting], after: Settings
    ) -> str | None:
        """DS pp. 7 and 8 for the shortest pulse and edge. An owner's SDG2042X kept the gap
        behind a pulse as long as half of both whole edges, and a delay inside one period.
        The pulse itself gets the gap's limit here."""
        asked, row = changes.keys(), self._sdg
        if {"pulse_width", "pulse_duty"} <= asked:
            return (
                "The width and the duty cycle are one setting. Give only one of them."
            )
        edges = [after.get(name) for name in ("pulse_leading", "pulse_trailing")]
        hz, width = after.get("frequency"), after.get("pulse_width")
        if not asked - _SWING - {"shape", "polarity"} or None in (*edges, hz, width):
            return None
        if min(edges) < row.min_edge_s * (1 - 1e-6):
            return f"An edge takes at least {row.min_edge_s:g} s, not {min(edges):g} s."
        period = 1 / hz
        if "pulse_duty" in asked:
            width = period * after["pulse_duty"] / 100
        # untested: sdg-pulse-gap
        least = max(row.min_pulse_s, 0.625 * sum(edges)) * (1 - 1e-6)
        if not least <= width <= period - least:
            return (
                f"A pulse {width:.6g} s wide doesn't fit a period of {period:.6g} s: with"
                f" these edges it and the gap behind it take at least {least:.6g} s each."
                " Give a pulse_width that fits."
            )
        # untested: sdg-pulse-gap
        if abs(after.get("pulse_delay") or 0.0) > period * (1 + 1e-6):
            return f"The pulse's delay can be up to one period, {period:.6g} s."
        return None

    # The front and the rear panel

    def panel_stop(self) -> str:
        """UM p. 14. Held for two seconds, the key changes the load."""
        return (
            "Press a channel's Output key briefly, and only if it's lit: it toggles, and dark"
            " means OFF. If unsure, switch off the generator."
        )

    # untested: sdg-rear-sockets
    def _rear(self) -> dict[str, str]:
        """UM pp. 121 to 123 and 116 to 118. The manuals don't say that turning an output off
        stops any of them."""
        found = {}
        for key, name, what in (
            ("AUX_OUT", "Aux In/Out", "may give a Sync or trigger signal"),
            ("CLOCK_OUT", "10 MHz In/Out", "may give the 10 MHz clock"),
        ):
            wiring = self.unit.wiring.get(key)
            to = f" (to {wiring})" if wiring else ""
            found[key] = f"{name} on the rear panel{to} {what} with both outputs off"
        return found

    def fixed_outputs(self) -> dict[str, str]:
        """DS p. 12, which has only the lowest that a pulse can be, 3.8 V."""
        # untested: sdg-rear-sockets
        volts = {
            "AUX_OUT": "logic pulses, so expect up to 5 V",
            "CLOCK_OUT": "up to 3.3 Vpp",
        }
        return {
            key: f"{text}: {volts[key]}. Beamfind can't switch it."
            for key, text in self._rear().items()
        }

    # untested: sdg-rear-sockets
    def always_live(self) -> list[str]:
        return list(self._rear().values())
