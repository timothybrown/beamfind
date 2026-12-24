"""Tektronix AFG2021. The catalog owns wire text and argument ranges.

Page references are to the AFG2021 Programmer Manual (077-0587-01) and
Quick Start User Manual (071-2926-00). Readbacks were checked on 1.1.9.
"""

import math
import re
import struct
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from functools import partial
from itertools import permutations
from pathlib import Path
from typing import Any

from beamfind.catalog.model import Catalog, Form
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.hooks import WaveformHooks
from beamfind.generator.levels import (
    GeneratorModelRow,
    Load,
    Setting,
    Settings,
    at_load,
)
from beamfind.generator.types import InstrumentError
from beamfind.instruments.base import (
    ErrorsRemain,
    IdentitySequence,
    OutputState,
    ToolError,
)
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.transports.discovery import DeviceNode, open_usbtmc
from beamfind.transports.serial import LineSettings
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.workers import Refused, SequenceContext


def _step(value: float | Decimal, digits: int, places: int) -> Decimal:
    """Use the coarser of the significant digits and decimal places."""
    exponent = Decimal(str(value)).adjusted() - digits + 1 if value else -places
    return Decimal(1).scaleb(max(-places, exponent))


@dataclass(frozen=True)
class _AFGRow(GeneratorModelRow):
    """``max_hz`` is the highest frequency of a sine and of a sweep. ``shape_max_hz`` has
    each shape known to stop lower, by configure's name for it, with "pulse" and "ramp"
    among them. ``min_pulse_s`` is the narrowest pulse."""

    max_hz: float
    shape_max_hz: Mapping[str, float] = field(hash=False)
    min_pulse_s: float

    def minimum_amplitude(self, load: Load) -> float:
        # Run 1 saw a minimum swing of 10 mVpp into 50 ohms.
        return at_load(self, 0.020, "high_z", load)

    def displayed_levels(self, settings: Settings) -> Settings:
        # Run 1 showed the endpoints derived from the displayed pair.
        # As in the simulator, assume half-up ties in engineering notation.
        def shown(value: float | Decimal, places: int) -> Decimal:
            if abs(value) < 1e-12:
                return Decimal(0)
            exact = Decimal(f"{float(value):.12g}")
            scale = Decimal(1).scaleb(3 * (exact.adjusted() // 3))
            return exact.quantize(min(scale, _step(exact, 4, places)), ROUND_HALF_UP)

        amplitude = shown(settings["amplitude"], 4)
        offset = shown(settings["offset"], 3)
        return settings | {
            "amplitude": float(amplitude),
            "offset": float(offset),
            "high": float(shown(offset + amplitude / 2, 3)),
            "low": float(shown(offset - amplitude / 2, 3)),
        }

    def load_problem(self, load: float) -> str | None:
        # Programmer p. 2-33. Assume the coarser of whole ohms and three
        # significant digits. Only 50 Ω, 1 kΩ and High Z were kept on the bench.
        if load % (10 if load >= 1000 else 1):
            return "load must be whole ohms with at most three significant digits"
        return None

    def readback_errors(
        self,
        signal: Mapping[str, Setting | None],
        instrument_limits: Mapping[str, float | None] | None = None,
    ) -> tuple[Decimal, Decimal] | None:
        # Run 1 showed four significant digits, down to 0.1 mVpp and 1 mV.
        amplitude, offset = signal["amplitude"], signal["offset"]
        amp_error = _step(amplitude, *_PRECISION["amplitude"]) / 2
        offset_error = _step(offset, *_PRECISION["offset"]) / 2
        # Run 1 showed 1.905 Vpp as ±0.953 V. Both endpoints come from
        # the same displayed pair. Allow their final rounding only. Giving
        # each end its own amplitude error could hide a shifted midpoint.
        half, center = Decimal(str(amplitude)) / 2, Decimal(str(offset))
        for key, nominal in (("high", center + half), ("low", center - half)):
            endpoint = signal.get(key)
            if endpoint is not None:
                error = _step(nominal, 4, 3) / 2
                if abs(Decimal(str(endpoint)) - nominal) > error:
                    return None
        # Run 1 saw a minimum swing of 10 mVpp into 50 ohms. Test the
        # smallest possible swing against the widest possible limit pair,
        # allowing one common offset. Never use a limit to narrow the peaks.
        load = signal.get("load")
        if load is None:
            return None
        minimum = Decimal(str(self.minimum_amplitude(load)))
        if 2 * half + amp_error < minimum:
            return None
        if instrument_limits:
            rating = Decimal(str(at_load(self, self.open_peak_v, "high_z", load)))
            low, high = -rating, rating
            for key in ("high", "low"):
                value = instrument_limits.get(key)
                if value is None:
                    continue
                limit = Decimal(str(value))
                error = _step(limit, 4, 3) / 2
                if abs(limit) > rating + error:
                    return None
                if key == "high":
                    high = min(high, limit + error)
                else:
                    low = max(low, limit - error)
            smallest_half = max(minimum, 2 * half - amp_error) / 2
            if max(low + smallest_half, center - offset_error) > min(
                high - smallest_half, center + offset_error
            ):
                return None
        return amp_error, offset_error


# Quick Start pp. 1, 21 and 59 give the channel, swing and fixed source.
# Programmer p. 2-33 gives the display loads. Compare levels in millivolts
# as shown on Quick Start p. 12 and in the bench limit and offset replies. In run 1,
# switching a 20 MHz sine to ramp read 200 kHz, and pulse took 10 MHz and refused 20 MHz.
# Shapes the bench hasn't settled are left to the generator's own refusal.
AFG2021 = _AFGRow(
    idn_maker="TEKTRONIX",
    idn_model="AFG2021",
    pid="0349",
    name_seen=True,
    bench_checked=frozenset({"1.1.9"}),
    channels=("CH1",),
    source_ohms=50,
    open_peak_v=10,
    load_range=(1, 10000),
    resolution_v=0.001,
    max_hz=20e6,
    shape_max_hz={"ramp": 200_000.0, "pulse": 10e6},
    min_pulse_s=30e-9,
)

_SPACE = " \t\r\n"
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_SWITCH = {"0": False, "1": True}
_SOURCE = {"INT": "internal", "EXT": "external"}
_MODULATION = ("am", "fm", "pm", "fsk", "pwm")
_MODES = {*_MODULATION, "burst", "sweep"}
# Programmer pp. 2-39, 2-45, 2-55, 2-58 and 2-66. The panel can also
# select a file. Report that selection, but do not offer file operations.
_SLOTS = {f"USER{i}": f"user{i}" for i in range(1, 5)}
_SHARED = {
    "SIN": "sine",
    "SQU": "square",
    "PRN": "noise",
    "RAMP": "ramp",
    "EMEM": "edit",
    "EMEM1": "edit",  # AFG3000 Programmer p. 2-60
    **_SLOTS,
}
_SHAPES = {
    **_SHARED,
    "PULS": "pulse",
    "DC": "dc",
    "SINC": "sinc",
    "GAUS": "gaussian",
    "LOR": "lorentz",
    "ERIS": "exponential_rise",
    "EDEC": "exponential_decay",
    "HAV": "haversine",
    "HARV": "haversine",  # as both manuals print it
}
_INTERNAL = {**_SHARED, "TRI": "triangle", "NRAM": "negative_ramp"}


def _number(reply: str) -> float | None:
    if not _NUMBER.fullmatch(reply):
        return None
    value = float(reply)
    return value if math.isfinite(value) else None


def _volts(reply: str, row: _AFGRow) -> float | None:
    value = _number(reply)
    return value if value is not None and abs(value) <= row.open_peak_v else None


@dataclass(frozen=True)
class _Field:
    """One readback and its setter. A keyword table maps replies to class values."""

    entry: str
    argument: str
    words: dict[str, Setting] | None = None
    source: int | None = 1

    def args(self) -> dict:
        return {} if self.source is None else {"x": self.source}

    def read(self, ctx: SequenceContext, row: _AFGRow) -> Setting | None:
        reply = ctx.query(self.entry, self.args()).strip(_SPACE).upper()
        if self.words is not None:
            if self.argument == "shape" and reply == "EFIL":
                return "file"
            if self.argument == "feed" and reply in ('"EXT"', '"BOTH"'):
                return "external"
            return self.words.get(reply)
        if self.argument == "volts":
            return _volts(reply, row)
        value = _number(reply)
        if value is None:
            return None
        if self.entry == "output.impedance":
            if value == 9.9e37:
                return "high_z"
            low, high = row.load_range
            return (
                value if low <= value <= high and not row.load_problem(value) else None
            )
        if self.entry == "burst.cycles":
            if value == 9.9e37:
                return "infinite"
            return (
                int(value) if value.is_integer() and 1 <= value <= 1_000_000 else None
            )
        if abs(value) >= 9.9e37:
            return None
        return value

    def encode(self, value: Setting) -> Setting:
        if self.words is None or self.words is _SWITCH:
            return value
        for word, normalized in self.words.items():
            if value == normalized:
                return word.strip('"')
        raise ToolError(
            f"The generator does not support {value!r} for this setting."
            f" Choose one of {', '.join(dict.fromkeys(map(str, self.words.values())))}."
        )


# Programmer pp. 2-33 to 2-35, 2-37 to 2-77 and 2-94 to 2-95.
# Noise level is addressed to source 3, separate from the output (p. 2-60).
_FIELDS = {
    "load": _Field("output.impedance", "ohms"),
    "unit": _Field(
        "voltage.unit", "unit", {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}
    ),
    "shape": _Field("source.function", "shape", _SHAPES),
    "frequency": _Field("source.frequency", "frequency"),
    "amplitude": _Field("source.voltage", "amplitude"),
    "offset": _Field("voltage.offset", "volts"),
    "high": _Field("voltage.high", "volts"),
    "low": _Field("voltage.low", "volts"),
    "phase": _Field("source.phase", "phase"),
    "polarity": _Field(
        "output.polarity", "polarity", {"NORM": "normal", "INV": "inverted"}
    ),
    "ramp_symmetry": _Field("function.symmetry", "percent"),
    "pulse_hold": _Field("pulse.hold", "hold", {"WIDT": "width", "DUTY": "duty"}),
    "pulse_duty": _Field("pulse.duty", "percent"),
    **{
        f"pulse_{key}": _Field(f"pulse.{key}", "seconds")
        for key in ("delay", "leading", "trailing", "period", "width")
    },
    "am_depth": _Field("am.depth", "percent"),
    "fm_deviation": _Field("fm.deviation", "frequency"),
    "pm_deviation": _Field("pm.deviation", "deviation"),
    "pwm_deviation": _Field("pwm.deviation", "percent"),
    "fsk_rate": _Field("fsk.rate", "frequency"),
    **{
        f"{mode}_source": _Field(f"{mode}.source", "source", _SOURCE)
        for mode in _MODULATION
    },
    **{
        f"{mode}_frequency": _Field(f"{mode}.frequency", "frequency")
        for mode in _MODULATION
    },
    **{
        f"{mode}_shape": _Field(f"{mode}.function", "shape", _INTERNAL)
        for mode in _MODULATION
        if mode != "fsk"
    },
    **{
        mode: _Field(f"{mode}.state", "state", _SWITCH)
        for mode in (*_MODULATION, "burst")
    },
    # Both manuals print FIXed and SWEep. The AFG2021 answers with the short form.
    "sweep": _Field(
        "frequency.mode",
        "mode",
        {"CW": False, "FIX": False, "SWE": True, "FIXED": False, "SWEEP": True},
    ),
    **{
        f"sweep_{key}": _Field(f"frequency.{key}", "frequency")
        for key in ("start", "stop", "center", "span")
    },
    **{
        f"sweep_{key}": _Field(f"sweep.{key}", "seconds")
        for key in ("time", "return", "hold")
    },
    "sweep_mode": _Field("sweep.mode", "mode", {"AUTO": "auto", "MAN": "manual"}),
    "sweep_spacing": _Field(
        "sweep.spacing", "spacing", {"LIN": "linear", "LOG": "logarithmic"}
    ),
    "burst_mode": _Field("burst.mode", "mode", {"TRIG": "triggered", "GAT": "gated"}),
    "burst_cycles": _Field("burst.cycles", "cycles"),
    "burst_delay": _Field("burst.delay", "seconds"),
    "noise_add": _Field(
        "combine.feed", "feed", {'""': False, '"NOIS"': True, '"NOISE"': True}
    ),
    "noise_level": _Field("noise.power", "percent", source=3),
    "trigger_source": _Field(
        "trigger.source", "source", {"TIM": "timer", "EXT": "external"}, None
    ),
    "trigger_slope": _Field(
        "trigger.slope", "slope", {"POS": "positive", "NEG": "negative"}, None
    ),
    "trigger_timer": _Field("trigger.timer", "seconds", source=None),
    "trigger_output": _Field(
        "output.trigger.mode", "mode", {"TRIG": "trigger", "SYNC": "sync"}, None
    ),
}


def _by_name(parsed: ParsedCommand) -> dict[str, Setting]:
    """The setting that a direct set changes, by configure's name for it, if it has one."""
    for name, setting in _FIELDS.items():
        value = parsed.args.get(setting.argument)
        if setting.entry != parsed.entry.id or value is None:
            continue
        if setting.words is None or setting.words is _SWITCH:
            return {name: value}
        words = [word for word in setting.words if value.upper().startswith(word)]
        return {name: setting.words[max(words, key=len)]} if words else {}
    return {}


# Reply precision from the run 1 setup, with the simulator's assumptions
# beyond those readings. Each pair gives significant digits and decimal places.
_PRECISION = {
    "amplitude": (4, 4),
    "offset": (4, 3),
    "frequency": (12, 6),
    **{f"sweep_{k}": (9, 6) for k in ("start", "stop", "center", "span")},
    **{f"sweep_{k}": (4, 3) for k in ("time", "hold", "return")},
    "pulse_period": (12, 11),
    "pulse_width": (5, 12),
    "pulse_leading": (4, 12),
    "pulse_trailing": (4, 12),
    "pulse_delay": (5, 12),
    "burst_delay": (5, 12),
    "trigger_timer": (4, 12),
    "fm_deviation": (7, 2),
    "fsk_frequency": (7, 2),
    "fsk_rate": (4, 12),
    **{f"{mode}_frequency": (4, 12) for mode in ("am", "fm", "pm", "pwm")},
}
_FIXED_PLACES = {
    "phase": 5,
    "pm_deviation": 5,
    "pulse_duty": 3,
    "ramp_symmetry": 1,
    "am_depth": 1,
    "pwm_deviation": 1,
    "noise_level": 0,
}

# The bench saw a shape change reduce the frequency or drop a mode,
# and enabling a mode drop the previous one, all without an error. An
# endpoint write keeps the other end, but that end is shown again from the
# new rounded pair, so it can read a little away (display_error).
_MOVES = {
    "shape": {"frequency", "unit", *_MODES},
    **{name: _MODES - {name} for name in _MODES},
    "high": {"amplitude", "offset", "low"},
    "low": {"amplitude", "offset", "high"},
    "amplitude": {"high", "low"},
    "offset": {"high", "low"},
    "pulse_width": {"pulse_duty"},
    "pulse_duty": {"pulse_width"},
    **{
        f"sweep_{name}": {
            f"sweep_{other}"
            for other in ("start", "stop", "span", "center")
            if other != name
        }
        for name in ("start", "stop", "span", "center")
    },
}


def _pulse_fits(
    row: _AFGRow,
    period: Decimal,
    width: Decimal,
    duty: Decimal | None,
    edges: Decimal,
) -> bool:
    """Round the feasible width inward, and likewise for a direct duty write."""
    # Programmer pp. 2-61 to 2-65. Assume the same precision as the replies.
    low = max(Decimal(str(row.min_pulse_s)), Decimal("0.625") * edges, period / 100_000)
    high = min(period - Decimal("0.8") * edges, period * Decimal("0.99999"))
    low = low.quantize(_step(low, *_PRECISION["pulse_width"]), ROUND_CEILING)
    high = high.quantize(_step(high, *_PRECISION["pulse_width"]), ROUND_FLOOR)
    if duty is None:
        return low <= width <= high
    step = Decimal(1).scaleb(-_FIXED_PLACES["pulse_duty"])
    low = (100 * low / period).quantize(step, ROUND_CEILING)
    high = (100 * high / period).quantize(step, ROUND_FLOOR)
    return low <= duty <= high


def _resyncing(found: UsbtmcTransport) -> TekAFGTransport:
    """The device found, on a link that resyncs as it opens, before any query."""
    return TekAFGTransport(
        found._open_port,
        found.stb_mode,
        usb_path=found.usb_path,
        node=found.node,
        device=found.device,
    )


def _taken_out(ask: Callable[[], str], interrupted: bool) -> Iterator[InstrumentError]:
    """Read the error list until it's empty, one entry for each ``ask``. ErrorsRemain if
    it can't be. ``interrupted`` allows for the one unread identity reply a resync
    leaves. Never ignore a later interruption."""
    for _ in range(65):
        reply = ask()
        match = re.fullmatch(r'([+-]?[0-9]+),\s*"(.+)"', reply.strip(_SPACE))
        if not match:
            raise ErrorsRemain(f"Unreadable generator error {reply!r}")
        code, message = int(match[1]), match[2]
        if code == 0:
            return
        if code == -500 and message == "Power on":
            continue
        if code == -410 and interrupted:
            interrupted = False
            continue
        kind = "refusal" if code in (-221, -222) else "fault"
        yield InstrumentError(kind, reply)
    raise ErrorsRemain("The generator error queue did not empty.")


def _errors_after_resync(ask: Callable[[], str]) -> Iterator[str]:
    return (error.text for error in _taken_out(ask, interrupted=True))


class TekAFGFamily(GeneratorDriver, WaveformHooks):
    model = "tek_afg"
    sim_transport = TekAFGTransport
    models = (AFG2021,)
    vid = "0699"
    idn_padding = _SPACE
    catalog_file = "tek_afg.json"
    family_label = "Tek AFG"
    bench_sheet = "generator"
    checked_text = "an AFG2021 on firmware 1.1.9"
    untested_sentence = (
        "Watch the first outputs you turn on and report any refused command."
    )
    predicates = frozenset({"output_live"})
    # The query after the resync interrupts its last, unread reply (-410). Reading the
    # list here means the next connection finds only its own.
    identity_sequence = IdentitySequence(
        opening=TekAFGTransport.clear_text,
        error_list="system.error",
        read_errors=_errors_after_resync,
    )
    # Waveform slots, length and codes, Programmer pp. 2-89 to 2-92 and 4-2 to 4-4.
    waveform_codes = (0, 16382)
    waveform_length = (2, 131072)
    instructions_paragraph = (
        "Check generator wiring and load with the user. bench_safe lists Trigger "
        "Out in cannot_switch. It can still drive 3.5 V with CH1 off. Read "
        "_status. Configure while off. Copy _preview_output_on or "
        "_preview_set_live arguments to the matching call. Live _configure "
        "changes and _trigger need this session's approved range. Empty "
        "_configure() restores the load and Vpp display without that range. "
        "Recheck settings. The timer needs Beamfind running, the computer awake "
        "and USB connected. Use _output_off. Verify off. _arb_load takes 2–131072 "
        "integers (0–16382). _arb_save replaces a user1–user4 slot."
    )

    @classmethod
    def open_transport(cls, unit: UnitConfig) -> TekAFGTransport:
        return _resyncing(
            open_usbtmc(cls.vid, cls.pids(), unit.usb_serial, cls.stb_mode)
        )

    @classmethod
    def transport_to(
        cls,
        node: DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> TekAFGTransport:
        return _resyncing(super().transport_to(node, settings, check))

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimTekAFG:
        return SimTekAFG(clock=clock, serial=unit.instrument_serial)

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        if not field.isascii() or not field.replace("\t", " ").isprintable():
            return None
        versions = [s[3:] for s in field.split() if s.startswith("FV:")]
        return versions[0] if len(versions) == 1 and versions[0] else None

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        # The panel stays local throughout USB control on the bench.
        ctx.record_remote("local")
        return _SWITCH.get(ctx.query("system.lock").strip(_SPACE))

    def release_panel(self, ctx: SequenceContext) -> None:
        ctx.send("system.lock", {"state": False})

    def power_on(self, ctx: SequenceContext) -> str | None:
        return {"0": "default", "1": "last"}.get(
            ctx.query("memory.recall.auto").strip(_SPACE)
        )

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        ctx.record_remote("local")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("local")

    def panel_stop(self) -> str:
        # Quick Start pp. 23 and 33. Channel On/Off toggles.
        return (
            "Press Cancel twice if locked. Press Channel On/Off only if it shows on. "
            "If unsure, switch off the generator."
        )

    def fixed_outputs(self) -> dict[str, str]:
        wiring = self.unit.wiring.get("TRIGGER_OUT")
        to = f" (to {wiring})" if wiring else ""
        return {
            "TRIGGER_OUT": f"Trigger Out{to} is always live, 0 to 3.5 V even with the main output off. Pulses stop in DC mode."
        }

    def always_live(self) -> list[str]:
        wiring = self.unit.wiring.get("TRIGGER_OUT")
        to = f" (to {wiring})" if wiring else ""
        return [f"Trigger Out{to} is always live"]

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        errors = []
        try:
            for error in _taken_out(partial(ctx.query, "system.error"), connecting):
                errors.append(error)  # noqa: PERF402 - kept if the next one fails
        except ErrorsRemain as e:
            errors.append(InstrumentError("fault", str(e)))
        return errors

    @property
    def _afg(self) -> _AFGRow:
        """The model's row, known from the bench file before it's identified."""
        return self._configured_row(self.unit)

    def _check_channel(self, channel: str) -> None:
        if channel not in self._afg.channels:
            raise ToolError(f"{self.unit.name} has no channel {channel}.")

    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        self._check_channel(channel)
        return self.output_state(ctx.query("output.state", {"x": 1}))

    def output_entry(self, entry_id: str) -> str | None:
        return "CH1" if entry_id == "output.state" else None

    def output_state(self, reply: str) -> OutputState:
        # Programmer p. 2-34. On the bench 0 meant off, also in DC.
        return {"0": "off", "1": "on"}.get(reply.strip(_SPACE), "unknown")

    def selected_waveforms(self, ctx: SequenceContext, channel: str) -> set[str] | None:
        self._check_channel(channel)
        row = self._afg
        shape = _FIELDS["shape"].read(ctx, row)
        if not isinstance(shape, str):
            return None
        selected = {shape}
        # Internal modulation can play a second waveform (Programmer pp.
        # 2-39, 2-45, 2-58 and 2-66). FSK selects a frequency instead.
        for mode in ("am", "fm", "pm", "pwm"):
            enabled = _FIELDS[mode].read(ctx, row)
            if enabled is None:
                return None
            if not enabled:
                continue
            source = _FIELDS[f"{mode}_source"].read(ctx, row)
            if source is None:
                return None
            if source == "internal":
                shape = _FIELDS[f"{mode}_shape"].read(ctx, row)
                if not isinstance(shape, str):
                    return None
                selected.add(shape)
        return selected

    def encode_waveform(self, points: list[int]) -> bytes:
        # Programmer pp. 2-89 to 2-92 and 4-2 to 4-4. Run 4 used both endpoints.
        if not 2 <= len(points) <= 131072:
            raise ToolError("Give 2 to 131072 waveform points.")
        if any(type(code) is not int or not 0 <= code <= 16382 for code in points):
            raise ToolError("Each waveform point must be an integer from 0 to 16382.")
        return struct.pack(f">{len(points)}H", *points)

    def prepare_waveform(self, ctx: SequenceContext, count: int) -> None:
        ctx.send("trace.define", {"memory": "EMEMory", "points": count})

    def upload_waveform(self, ctx: SequenceContext, data: bytes) -> None:
        ctx.send_block("trace.data", data, {"memory": "EMEMory"})
        if ctx.query("common.opc").strip(_SPACE) != "1":
            raise ToolError(
                "The generator did not confirm the waveform upload. Edit memory"
                " may have changed. Keep any channel that uses it off and load"
                " the waveform again."
            )

    def slot_locked(self, ctx: SequenceContext, slot: str) -> bool | None:
        # Programmer pp. 2-89 and 2-92. Only a user slot can be the destination.
        if slot not in _SLOTS.values():
            raise ToolError(f"Choose a user slot from {', '.join(_SLOTS.values())}.")
        return _SWITCH.get(ctx.query("trace.lock", {"slot": slot}).strip(_SPACE))

    def save_waveform(self, ctx: SequenceContext, slot: str) -> None:
        ctx.send("trace.copy", {"slot": slot, "memory": "EMEMory"})
        if ctx.query("common.opc").strip(_SPACE) != "1":
            raise ToolError(
                "The generator did not confirm the waveform copy."
                f" Check {slot} before using it or approving another overwrite."
            )

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        self._check_channel(channel)
        ctx.send("output.state", {"x": 1, "state": False})

    def send_on(self, ctx: SequenceContext, channel: str) -> None:
        self._check_channel(channel)
        if ctx.op_id is None:
            raise Refused("The output is turned on only after the call's commit.")
        ctx.send("output.state", {"x": 1, "state": True})

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        # Programmer p. 2-95: one trigger event for a burst or sweep.
        self._check_channel(channel)
        ctx.send("trigger.immediate", {})

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        self._check_channel(channel)
        row = self._afg
        settings = {name: field.read(ctx, row) for name, field in _FIELDS.items()}
        # The amplitude reply follows the display unit. A dBm reading can
        # be negative. A peak-to-peak reading cannot exceed the full swing.
        amplitude = settings["amplitude"]
        if (
            settings["unit"] == "Vpp"
            and amplitude is not None
            and not 0 < amplitude <= 2 * row.open_peak_v
        ):
            settings["amplitude"] = None
        return settings

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        self._check_channel(channel)
        return {
            key: _volts(
                ctx.query(f"voltage.limit.{key}", {"x": 1}).strip(_SPACE), self._afg
            )
            for key in ("high", "low")
        }

    def set_load(self, ctx: SequenceContext, channel: str, load: Load) -> None:
        self._check_channel(channel)
        if load == "high_z":
            ctx.send("output.high_z", {"load": "INFinity"})
        else:
            ctx.send("output.impedance", {"x": 1, "ohms": load})

    def set_vpp(self, ctx: SequenceContext, channel: str) -> None:
        self._check_channel(channel)
        ctx.send("voltage.unit", {"x": 1, "unit": "VPP"})

    def external_inputs(self, settings: Settings) -> dict[str, bool | None]:
        sources = {}
        for mode in _MODULATION:
            value = settings.get(f"{mode}_source")
            sources[mode] = None if value is None else value == "external"
        feed = settings.get("noise_add")
        sources["add"] = None if feed is None else feed == "external"
        return sources

    def _setting_command(self, name: str, value: Setting) -> tuple[str, dict]:
        if name not in _FIELDS or name in ("unit", "load"):
            raise ToolError(f"Unknown signal setting {name!r}.")
        field = _FIELDS[name]
        if (field.words is _SOURCE or name == "noise_add") and value == "external":
            raise ToolError(
                "Beamfind supports internal modulation only. Choose internal"
                " sources and leave the external add input off."
            )
        if name == "burst_cycles" and value == "infinite":
            # The catalog addresses the default source for this spelling.
            return "burst.infinite", {"cycles": "INFinity"}
        if name == "pm_deviation" and 3.141592 < value <= math.pi:
            # Programmer p. 2-57. Rounding pi up would exceed the physical limit.
            value = 3.141592
        return field.entry, {**field.args(), field.argument: field.encode(value)}

    def check_setting(self, catalog: Catalog, name: str, value: Setting) -> Setting:
        entry, args = self._setting_command(name, value)
        form = catalog.entry(entry).set
        assert form is not None
        self.check_wire(form, args)
        try:
            text = render(form, args)
        except CommandRefused as error:
            raise Refused(error.reason) from error
        # Numeric setters take one argument. Compare against the exact value
        # the renderer sends, including its choice of decimal precision.
        return float(text.split()[-1]) if type(value) is float else value

    def _pulse_order(self, changes: dict[str, Setting], current: Settings) -> list[str]:
        """Choose an order for the requested timing controls without trial writes."""
        pulse = changes.get("shape", current["shape"]) == "pulse"
        cycles = ["pulse_period"]
        if pulse:
            cycles = ["shape", "frequency", *cycles]
        controls = ["pulse_hold", *cycles, "pulse_width", "pulse_duty"]
        requested = [key for key in controls if key in changes]
        if len(requested) < 2 or changes.keys().isdisjoint(cycles):
            return []
        timing = (
            "pulse_period",
            "pulse_width",
            "pulse_duty",
            "pulse_leading",
            "pulse_trailing",
        )
        if current["pulse_hold"] is None or any(
            current[k] is None or current[k] <= 0 for k in (*timing, "frequency")
        ):
            return []

        # Programmer pp. 2-61 to 2-65. Shorter edges have already gone
        # first. Longer ones wait until the new pulse fits.
        initial = {k: Decimal(str(current[k])) for k in timing}
        values = {
            k: Decimal(str(v))
            for k, v in changes.items()
            if k in timing or k == "frequency"
        }
        edges = sum(
            min(initial[k], values.get(k, initial[k]))
            for k in ("pulse_leading", "pulse_trailing")
        )
        gap = Decimal("0.8") * edges
        # Run 1 measured the pulse and ramp caps. Assume the other
        # standard shapes share the ramp cap.
        row = self._afg
        fast = {*_SHARED.values(), "dc"} - {"ramp"}
        pulse_max = Decimal(str(row.shape_max_hz["pulse"]))

        def fits(order: tuple[str, ...]) -> bool:
            period = initial["pulse_period"]
            width, duty = initial["pulse_width"], initial["pulse_duty"]
            held = current["pulse_hold"]
            active = current["shape"] == "pulse"
            frequency = Decimal(str(current["frequency"]))
            for name in order:
                if name == "pulse_hold":
                    held = changes[name]
                    continue
                if name == "frequency":
                    frequency = values[name]
                    if frequency > pulse_max:
                        return False
                    if not active:
                        slow = current["shape"] not in fast
                        if slow and frequency > row.shape_max_hz["ramp"]:
                            return False
                        continue
                    period = 1 / frequency
                elif name == "shape":
                    active = True
                    # Run 1 saw the carrier capped on entry to pulse.
                    frequency = min(frequency, pulse_max)
                    period = 1 / frequency
                elif name == "pulse_period":
                    period = values[name]
                    # A direct period write must fit the previous width too.
                    if period < width + gap:
                        return False
                    if active:
                        frequency = 1 / period
                if name == "pulse_width":
                    width, duty = values[name], 100 * values[name] / period
                elif name == "pulse_duty":
                    duty, width = values[name], period * values[name] / 100
                elif held == "width":
                    duty = 100 * width / period
                else:
                    width = period * duty / 100
                if not _pulse_fits(
                    row, period, width, duty if name == "pulse_duty" else None, edges
                ):
                    return False
            # Do not lose an explicit setting to a later change of period.
            return all(
                key not in values or value == values[key]
                for key, value in (
                    ("pulse_width", width),
                    ("pulse_duty", duty),
                    ("pulse_period", period),
                )
            )

        # At most six controls. If no order fits the readings, leave the
        # instrument to decide and report its own refusal.
        return next(
            (list(order) for order in permutations(requested) if fits(order)), []
        )

    def _span_first(self, changes: dict[str, Setting], current: Settings) -> bool:
        """Narrow at the old centre, widen at the new one, in either direction."""
        span, center = current["sweep_span"], current["sweep_center"]
        if span is None or "sweep_center" not in changes or "sweep_span" not in changes:
            return False
        delta = Decimal(str(changes["sweep_span"])) - Decimal(str(abs(span)))
        if center is None or abs(delta) > _step(span, *_PRECISION["sweep_span"]) / 2:
            return delta < 0

        # The span reply can hide which is wider. Use the centre with more
        # room for both endpoints (Programmer pp. 2-47 and 2-50).
        def room(hz: float) -> float:
            return min(hz - 0.001, self._afg.max_hz - hz)

        return room(center) >= room(changes["sweep_center"])

    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        def shrinking(key: str) -> bool:
            return (
                key in changes
                and current[key] is not None
                and changes[key] < current[key]
            )

        first = []
        # A live change can need a smaller swing before leaving DC. These
        # leading levels are independent of the timing controls below.
        for name in changes:
            if name not in ("amplitude", "offset", "high", "low"):
                break
            first.append(name)
        if self._span_first(changes, current):
            first.append("sweep_span")
        # Programmer pp. 2-61 to 2-65. Entering pulse or changing frequency
        # can shorten the period. Free up room and select what to hold first.
        for edge in ("pulse_leading", "pulse_trailing"):
            if shrinking(edge):
                first.append(edge)
        timing = self._pulse_order(changes, current)
        # Leave pulse before changing its stored period independently.
        if timing and "shape" in changes and changes["shape"] != "pulse":
            first.append("shape")
        first.extend(timing)
        return first + [name for name in changes if name not in first]

    def frequency_ceiling(self, shape: Setting) -> float | None:
        ceilings = self._afg.shape_max_hz
        return ceilings.get(shape) if isinstance(shape, str) else None

    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        actual = after[name]
        if actual == value:
            return True
        if type(value) is not float or type(actual) is not float:
            return False
        if name in _FIXED_PLACES:
            return actual == round(value, _FIXED_PLACES[name])
        if name in ("high", "low"):
            # Run 1 saw the endpoint round again after rounding the amplitude
            # and offset. Check both readings against their combined precision.
            amplitude, offset = after["amplitude"], after["offset"]
            if amplitude is None or offset is None:
                return False
            errors = self._afg.readback_errors(after)
            if errors is None:
                return False
            amp_error, offset_error = errors
            half = Decimal(str(amplitude)) / 2
            nominal = Decimal(str(offset)) + (half if name == "high" else -half)
            error = offset_error + amp_error / 2
            target = Decimal(str(value))
            return (
                abs(nominal - target) <= error
                and abs(Decimal(str(actual)) - target)
                <= error + _step(actual, 4, 3) / 2
            )
        if name in _PRECISION:
            step = _step(value, *_PRECISION[name])
            return Decimal(str(actual)) == Decimal(str(value)).quantize(
                step, ROUND_HALF_UP
            )
        return False

    def display_error(self, name: str, settings: Settings) -> Decimal | None:
        # Run 1 showed high and low derived from the displayed offset and Vpp,
        # each end then shown to four significant digits, down to 1 mV, as in
        # displayed_levels. A shown end lies from the level held by at most half
        # the offset's step, half of half the Vpp's step, and half its own step.
        if name not in ("high", "low"):
            return None
        amplitude, offset, end = (
            settings.get(k) for k in ("amplitude", "offset", name)
        )
        if not all(type(v) in (int, float) for v in (amplitude, offset, end)):
            return None
        return (
            _step(offset, *_PRECISION["offset"]) / 2
            + _step(amplitude, *_PRECISION["amplitude"]) / 4
            + _step(end, 4, 3) / 2
        )

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        self._check_channel(channel)
        ctx.send(*self._setting_command(name, value))
        expected = set(_MOVES.get(name, ()))
        if name == "frequency" or (name == "shape" and value == "pulse"):
            expected.add("pulse_period")
        if name == "pulse_period" and current["shape"] == "pulse":
            expected.add("frequency")
        if "pulse_period" in expected or name == "pulse_period":
            if current["pulse_hold"] == "width":
                expected.add("pulse_duty")
            elif current["pulse_hold"] == "duty":
                expected.add("pulse_width")
        return expected

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        # Check at the common send point too, including abbreviated enum values.
        wire = form.wire.upper()
        if wire == "SYSTEM:KLOCK" and args.get("state") is not False:
            raise ToolError("A panel lock would block the output key.")
        if (
            wire.startswith("SOURCE{X}:")
            and wire.endswith(":SOURCE")
            and str(args.get("source")).upper() not in ("INT", "INTERNAL")
        ):
            raise ToolError(
                "Beamfind does not support external modulation. Choose an internal source."
            )
        if wire == "SOURCE{X}:COMBINE:FEED" and str(args.get("feed")).upper() not in (
            "",
            "NOIS",
            "NOISE",
        ):
            raise ToolError(
                "Beamfind does not support the external add input. Leave it off."
            )

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.check_wire(parsed.form, parsed.args)

    def live_predicates(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> dict[str, bool]:
        for channel in self.unit.limits:
            self.require_off(channel, self.output_now(ctx, channel))
        return {"output_live": False}

    def check_limits(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self.check_parsed(parsed)
        # Off channels may be set outside the bench window. An enable
        # still needs an internal source, even after correcting the display.
        mode = parsed.entry.id.removesuffix(".state")
        enable = parsed.args.get("state") is True and mode in _MODULATION
        for channel in self.unit.limits:
            current = self.prepare_off(
                ctx,
                channel,
                self._channel(ctx, channel),
                {mode: True} if enable else {},
            )
            self.require_off(channel, current.output)
            self.require_basis(current)
            self.require_range(_by_name(parsed), current)
            if enable:
                self.require_internal(current, mode)
