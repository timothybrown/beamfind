"""Siglent's SDG2000X and SDG1000X generators. Nobody on the project owns one.

Every command is from Siglent's SDG Series Programming Guide PG02_E05C (PG). What holds at
the panel is from the user manuals (UM), and the figures are from the data sheets (DS), the
SDG2000X's first and then the SDG1000X's where their pages differ.

Beamfind only reads one so far, and turns its outputs off.

Each answer starts with its question's header, and with that its channel. One that names
another channel, or hasn't the guide's form, counts for nothing."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import radians
from typing import Any, Final, NoReturn

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import GeneratorModelRow, Setting, Settings
from beamfind.generator.types import InstrumentError
from beamfind.instruments.base import IdentitySequence, ModelRow, OutputState, ToolError
from beamfind.sim.siglent_sdg import SimSiglentSDG
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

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


@dataclass(frozen=True)
class SDGRow(GeneratorModelRow):
    profile: str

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
            exact = signal["load"] in (50, "high_z")
            return half_step + (0 if exact else Decimal("0.0003"))

        return error(signal["amplitude"]), error(signal["offset"])


# DS p. 9 for the levels, and UM pp. 107 and 102 for the load. An owner read steps of 0.1 mV.
# Owners have seen all three USB IDs, two of them on an SDG2122X. Which model has which
# isn't known, so each stands for all (``rows_for_pid``).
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
    )
    for profile, pid, models in (
        ("sdg2000x", "ee38", ("SDG2042X", "SDG2082X")),
        ("sdg2000x", "1102", ("SDG2122X",)),
        ("sdg1000x", "1103", ("SDG1032X", "SDG1062X")),
    )
    for model in models
)


class SiglentSDG(GeneratorDriver):
    model = "siglent_sdg"
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = _ROWS
    vid = "f4ec"
    catalog_file = "siglent_sdg.json"
    family_label = "Siglent SDG"
    checked_text = None
    untested_sentence = (
        "Nobody has tried it on a real one, so stay within reach of its Output keys."
    )
    locks_panel = False  # PG p. 59 has the only such command for another series
    # An owner's SDG2042X took up to 0.26 s for its switch, which has a relay.
    off_gap_s = 0.3
    identity_sequence = IdentitySequence()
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

    @classmethod
    def rows_for_pid(cls, pid: str) -> tuple[ModelRow, ...]:
        return cls.models if pid.lower() in cls.pids() else ()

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
            found = self._ask(ctx, "harmonics", ",?HARMSTATE,(ON|OFF)(?:,.+)?", channel)
            settings["harmonics"] = found and found[1] == "ON"
        for mode in ("modulation", "sweep", "burst"):
            settings |= self._mode(ctx, mode, channel)
        found = self._ask(ctx, "combine", "(ON|OFF)", channel)
        settings["combined"] = found and found[1] == "ON"
        found = self._ask(ctx, "phase.mode", "(PHASE-?LOCKED|INDEPENDENT)")
        settings["phase_mode"] = found and found[1].replace("-", "_").lower()
        return settings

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
            if state is None:
                return f"The peaks aren't known, since {name} couldn't be read."
            if state:
                return f"The peaks aren't known: {what}. Turn it off at the generator."
        if str(settings["shape"]).upper() in _NO_PEAKS:
            return f"The peaks aren't known: no answer says how high {settings['shape']} goes."
        if settings["polarity"] == "inverted" and settings["offset"]:
            return (
                "The peaks aren't known while the output is inverted with an offset. By"
                " the user manual the offset stays, and an owner measured that it turns"
                " over too."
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

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """Questions, and a turn-off."""
        off = form.wire == "C{n}:OUTP" and args.get("state") is False
        if form.effect is not Effect.PASSIVE and not off:
            self._not_yet()

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.check_wire(parsed.form, parsed.args)

    def _not_yet(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise ToolError("Beamfind can't set this generator yet.", unit=self.unit.name)

    check_setting = setting_order = setting_matches = write_setting = _not_yet
    set_load = set_vpp = release_panel = send_on = _not_yet
    live_predicates = check_limits = _not_yet

    # The front and the rear panel

    def panel_stop(self) -> str:
        """UM p. 14. Held for two seconds, the key changes the load."""
        return (
            "Press a channel's Output key briefly, and only if it's lit: it toggles, and dark"
            " means OFF. If unsure, switch off the generator."
        )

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
        volts = {
            "AUX_OUT": "logic pulses, so expect up to 5 V",
            "CLOCK_OUT": "up to 3.3 Vpp",
        }
        return {
            key: f"{text}: {volts[key]}. Beamfind can't switch it."
            for key, text in self._rear().items()
        }

    def always_live(self) -> list[str]:
        return list(self._rear().values())
