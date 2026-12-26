"""Tektronix's TDS 540C, 754C and 784C oscilloscopes, behind a network adapter.

They speak much as the MSO2000 does (``TekScope``). The commands come from the TDS Family
Oscilloscopes Programmer Manual (070-9876-00, "TDS PM"), and the limits also from the
Performance Verification and Specifications (070-9874-02, "TDS PV"). What the bench showed
was on one TDS 784C with firmware v5.0e (2026-12-25), which this driver was then confirmed
on. The 540C and 754C rest on the manual.

**A fast record can be over before the first look at the count.** So the count is set to 0
before RUN, by writing CH1's position as it was just read (``zero_count``). No scale,
timebase or trigger setting does that here, though the manual says so (TDS PM p. 2-50).

**One record isn't always one acquisition.** With Repetitive Signal on, which is the factory
setting, the scope builds a fast record from many. Beamfind refuses that before RUN
(``check_single``), as it does InstaVu, where a Single never ends, FastFrame, extended
acquisition length and the delayed time base.

**The recording says what it is.** ``WAVFrm?`` names the channel, the points and the mode of
the record that it sends, new or old, whatever the settings are now.

**The time of a point** is ``XZERO + XINCR x (n - PT_OFF)`` (bench, at three places of the
trigger). ``waveform_read`` works out the first point's, and keeps the scope's own two
numbers beside it.

**A setting that the scope can't have it changes without a word:** a record length, 10 ns a
division, a position between its steps. So each is read back.

**The 50-ohm input** is shown and never switched. It takes 5 V rms and no more, and an active
probe may need it.
"""

import math
import re
import struct
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.catalog.model import Catalog, load_catalog
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, parse
from beamfind.config import UnitConfig
from beamfind.instruments._tek_scope import (
    _ACQ_MODES,
    _REPLY_SPACE,
    _SLOPES,
    _TRIGGER_MODES,
    SENTINELS,
    TekScope,
    _clean_text,
    _count,
    _number,
    _read_setting,
    _reading_bounds,
    _setting_number,
    _switch,
    _unquoted,
    _upper,
    _word,
    calibration,
    read_block,
)
from beamfind.instruments.base import IdentitySequence, ToolError
from beamfind.scope.base import unchanged
from beamfind.scope.configure import check_models
from beamfind.scope.driver import (
    ScopeCapabilities,
    ScopeModelRow,
    ScopeStatus,
    TimedScreenImage,
)
from beamfind.scope.types import (
    PNG_SIGNATURE,
    HeldTrigger,
    LearnCheck,
    PlacedTimebase,
    RawWaveform,
    RecordPlace,
    SampleMeaning,
    TerminatedChannel,
    Timebase,
    TimebaseChange,
    TriggerSettings,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.sim.tek_tds import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Vxi11
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import SequenceContext

POINTS_PER_DIV = 50
# What a program can choose (TDS PM Table 2-32), with Options 1M and 2M.
RECORD_LENGTHS = (
    *(500, 1_000, 2_500, 5_000, 15_000, 50_000),
    *(75_000, 100_000, 130_000, 250_000, 500_000),
)
# The most samples a second with one, two, three and four channels on (TDS PV p. 2-10). From
# 50 of them a division one acquisition fills a record: 12.5, 25 and 50 ns on the bench's
# 784C.
_RATES = {
    "TDS 540C": (2e9, 1e9, 500e6, 500e6),
    "TDS 754C": (2e9, 2e9, 1e9, 1e9),
    "TDS 784C": (4e9, 2e9, 1e9, 1e9),
}


def _row(model: str, megahertz: int, fastest: float) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="TEKTRONIX",
        idn_model=model,
        pid=None,
        name_seen=model == "TDS 784C",
        # Each step of the bench sheet but Force Trig (2026-12-25)
        bench_checked=frozenset({"v5.0e"} if model == "TDS 784C" else ()),
        from_manual=True,
        # A profile of its own, so that its bench records don't count for the others
        profile="tds784c" if model == "TDS 784C" else "tds700c",
        analog_channels=4,
        bandwidth_hz=megahertz * 1e6,
        record_lengths=RECORD_LENGTHS,
        seconds_per_div=(fastest, 10.0),
    )


# TDS PV pp. 2-1 and 2-10.
_ROWS = (
    _row("TDS 540C", 500, 0.5e-9),
    _row("TDS 754C", 500, 0.5e-9),
    _row("TDS 784C", 1000, 0.2e-9),
)

# The scope's words, short and long. TDS PM pp. 2-48 (modes), 2-70 (bandwidth), 2-72 (ohms),
# 2-321 (types), 2-284 (sources), 2-288 (levels) and 2-286 (who chooses the holdoff).
_MODES = _ACQ_MODES | {
    "HIR": "high_resolution",
    "HIRES": "high_resolution",
    "PEAK": "peak_detect",
    "PEAKDETECT": "peak_detect",
    "ENV": "envelope",
    "ENVELOPE": "envelope",
}
_BANDWIDTHS = {
    "TWE": "20mhz",
    "TWENTY": "20mhz",
    "TWO": "250mhz",
    "TWOFIFTY": "250mhz",
    "FUL": "full",
    "FULL": "full",
}
_OHMS = {"FIF": 50.0, "FIFTY": 50.0, "MEG": 1e6}
_TYPES = {
    "EDGE": "edge",
    "LOGI": "logic",
    "LOGIC": "logic",
    "PUL": "pulse",
    "PULSE": "pulse",
    "COMM": "communication",
    "COMMUNICATION": "communication",
    "VID": "video",
    "VIDEO": "video",
}
_SOURCES = {"LINE": "line", "AUX": "aux", "AUXILIARY": "aux"}
_LEVELS = {"TTL": 1.4, "ECL": -1.3}  # what it can say in place of a number
_HOLDOFFS = {"DEFA": "default", "DEFAULT": "default", "TIM": "time", "TIME": "time"}
# How a record names its mode in WFID (bench).
_WFID = re.compile(r"CH([1-4]), .*, ([0-9]+) POINTS, ([A-Z ]+) MODE")
_RECORD_MODES = {"SAMPLE": "sample", "AVERAGE": "average"}

# How often a restore sends what still differs, and how many settings its note names.
RESTORE_ROUNDS = 3
LEFT_SHOWN = 12
# Beamfind's own on every connection, and the run state, which a restore leaves stopped.
_NOT_COMPARED = (":HEADER", ":VERBOSE", ":ACQUIRE:STATE")

# Builder's numbers. A transfer behind an adapter: 100,000 bytes took 0.56 s on the bench, and
# an answer after a setting up to 2.8 s.
TRANSFER_START_S = 5.0
TRANSFER_BPS = 100e3

TRIGGER_STATE_NOTICE = (
    "trigger_state is what the scope says at that moment. Just after RUN it can still say"
    " triggered, for about 0.1 s."
)
OUTPUTS = [
    "PROBE COMPENSATION on the front: a 1 kHz square wave of 0.5 V, always on.",
    (
        "On the rear: MAIN TRIGGER OUTPUT and DELAYED TRIGGER OUTPUT, which follow the"
        " triggers, and SIGNAL OUTPUT, which carries channel 3's signal. No command that"
        " Beamfind sends switches them."
    ),
]


class TekTDS(TekScope):
    model = "tek_tds"
    reached_by = (Vxi11(behind_adapter=True),)
    models = _ROWS
    vid = None
    catalog_file = "tek_tds.json"
    family_label = "Tek TDS 500C/700C"
    bench_sheet = "scope-tds"
    checked_text = "a TDS 784C on firmware v5.0e"
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    stb_mode = StbMode.NONE
    no_class_requests = None
    quarantine_exit = "safe"
    identity_sequence = IdentitySequence()
    trigger_state_notice = TRIGGER_STATE_NOTICE
    # At the input, 1 mV to 10 V a division (TDS PM Table 2-28). An attenuator that somebody
    # declared at the panel (p. 2-76) isn't in the probe's gain, so the scale can seem to be
    # a thousand times either.
    input_scales = (Fraction(1, 10**6), Fraction(10**4))
    gain_entry = "channel.probe"
    channel_settings = TerminatedChannel
    set_bandwidth: ClassVar[Mapping[str, str]] = {
        "20mhz": "TWEnty",
        "250mhz": "TWOfifty",
        "full": "FULl",
    }
    trigger_types = _TYPES
    acquisition_modes = _MODES
    capabilities: ClassVar[ScopeCapabilities] = ScopeCapabilities(
        header_mode="off_command",
        probe_convention="gain",
        sentinels=SENTINELS,
        # At 1x: 1 V to 99.5 mV a division, 10 V to 995 mV, and 100 V (TDS PM Table 2-28).
        offset_ranges=((0.0995, 1.0), (0.995, 10.0), (math.inf, 100.0)),
        average_counts=tuple(range(2, 10_001)),  # TDS PM p. 2-51
        bw_limits=("20mhz", "250mhz", "full"),
        record_divisions=10,
        trigger_place="percent",
        holdoff_s=(250e-9, 12.0),  # TDS PM p. 2-287
        setup_s=5.5,  # both as the bench had them at the most
        turn_on_s=5.3,
        run_s=2.0,  # 1.28 s, of 31 times
        scale_moves_level=True,  # bench
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway:
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    def _header_off(self, ctx: SequenceContext) -> None:
        """And every name spelled out, which ``WAVFrm?`` and ``SET?`` have anyway. Another
        program on the bus can have changed that since the last call."""
        super()._header_off(ctx)
        with ctx.framing():
            ctx.send("verbose", {"state": "ON"})

    # Channels

    def _channel_rest(self, ctx: SequenceContext, n: int) -> dict[str, Any]:
        return {
            "bandwidth_limit": _word(self._q(ctx, "channel.bandwidth", n), _BANDWIDTHS),
            "input_ohms": _word(self._q(ctx, "channel.impedance", n), _OHMS),
        }

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        return False

    def require_probe_ratio(self, ctx: SequenceContext, ch: str) -> None:
        raise ToolError(
            f"the scope takes {ch}'s probe ratio from the probe's own pin, and no command"
            f" sets it; {unchanged(ctx)}",
            unit=self.unit.name,
        )

    # Timebase

    def timebase_get(self, ctx: SequenceContext) -> PlacedTimebase:
        scale, bounds = _read_setting(ctx.query("horizontal.scale"))
        points = _count(ctx.query("horizontal.record"))
        percent = _setting_number(ctx.query("horizontal.trigger_position"))
        low, high = self._row(ctx).seconds_per_div
        points = points or None
        return PlacedTimebase(
            seconds_per_div=scale if scale and low <= scale <= high else None,
            scale_bounds=bounds,
            record_length_nominal=points,
            record_length_actual=points,
            trigger_percent=percent if percent is None or 0 <= percent <= 100 else None,
        )

    def timebase_set(
        self, ctx: SequenceContext, change: TimebaseChange
    ) -> PlacedTimebase:
        points, percent = change.record_length_nominal, change.trigger_percent
        if change.delay_s is not None or change.delay_on is not None:
            raise ToolError("this scope has no delay to set", unit=self.unit.name)
        check_models(
            self,
            self._row(ctx),
            seconds_per_div=change.seconds_per_div,
            record_length=points,
        )
        if change.seconds_per_div is not None:
            ctx.send("horizontal.scale", {"seconds_per_div": change.seconds_per_div})
        if points is not None:
            ctx.send("horizontal.record", {"points": str(points)})
        if percent is not None:
            ctx.send("horizontal.trigger_position", {"percent": round(percent)})
        return self.timebase_get(ctx)

    # Trigger

    def _source(self, ctx: SequenceContext, reply: str) -> str | None:
        text = _upper(reply)
        if self._row(ctx).source_number(text) is not None:
            return text
        return _SOURCES.get(text)

    def _level(self, ctx: SequenceContext, source: str) -> tuple[str, int | None]:
        """The main trigger has one level, whatever its source."""
        self._channel(ctx, source)
        return "trigger.level", None

    def _holdoff_set(self, ctx: SequenceContext, seconds: float) -> None:
        # The time doesn't count while the scope chooses (TDS PM p. 2-286).
        ctx.send("trigger.holdoff_by", {"by": "TIMe"})
        super()._holdoff_set(ctx, seconds)

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        kind = _word(ctx.query("trigger.type"), _TYPES)
        source = slope = level = bounds = None
        if kind == "edge":
            source = self._source(ctx, ctx.query("trigger.source"))
            slope = _word(ctx.query("trigger.slope"), _SLOPES)
            if source is not None and source != "line":
                reply = ctx.query("trigger.level")
                level, bounds = _read_setting(reply)
                if (named := _word(reply, _LEVELS)) is not None:
                    level, bounds = named, _reading_bounds(str(named))
        by = _word(ctx.query("trigger.holdoff_by"), _HOLDOFFS)
        seconds = _setting_number(ctx.query("trigger.holdoff"))
        low, high = self.capabilities.holdoff_s
        return HeldTrigger(
            type=kind,
            mode=_word(ctx.query("trigger.mode"), _TRIGGER_MODES),
            source=source,
            slope=slope,
            level_v=level,
            level_bounds=bounds,
            holdoff_s=seconds if seconds and low <= seconds <= high else None,
            holdoff_by=by,
        )

    # What a record needs

    # Whether RUN/STOP ran the scope continuously before Beamfind's Single.
    _ran_on = False

    def arm_single(self, ctx: SequenceContext) -> None:
        self._ran_on = self.stop_after(ctx) == "runstop"
        super().arm_single(ctx)

    def end_single(self, ctx: SequenceContext) -> None:
        """Here a Single stays in the Acquire menu, and the panel's RUN/STOP then takes one
        record and stops (user manual 070-9869-00, p. 3-36). This leaves the record and its
        count alone (bench)."""
        if self._ran_on:
            ctx.send("acquire.stopafter", {"mode": "RUNSTop"})
            self._ran_on = False

    def zero_count(self, ctx: SequenceContext) -> None:
        reply = self._q(ctx, "channel.position", 1)
        if (position := _setting_number(reply)) is None:
            raise ToolError(
                f"couldn't read CH1's position ({reply.strip(_REPLY_SPACE)!r}), and"
                " writing it again is what sets the acquisition count to 0",
                unit=self.unit.name,
                command="CH1:POSition?",
            )
        ctx.send("channel.position", {"x": 1, "divisions": position})

    def check_single(
        self, ctx: SequenceContext, base: Timebase, asked: Sequence[str]
    ) -> None:
        self._refuse_modes(ctx, _NOT_A_SINGLE + _NOT_A_RECORD)
        if _switch(ctx.query("acquire.repeat")) is False:
            return
        shown = [
            ch
            for ch in self._row(ctx).channel_names()
            if ch in asked or self.channel_on(ctx, ch)
        ]
        rate = _RATES[self._row(ctx).idn_model][max(len(shown), 1) - 1]
        scale, limit = base.seconds_per_div, POINTS_PER_DIV / rate
        if scale is None or scale < limit * 0.999:
            on = f"{len(shown)} channel{'s' if len(shown) != 1 else ''}"
            raise ToolError(
                f"with {on} on, the scope makes one record of many acquisitions below"
                f" {limit * 1e9:g} ns a division, since its Repetitive Signal is on;"
                f" {unchanged(ctx)}",
                unit=self.unit.name,
                next_step=(
                    "Send ACQuire:REPEt OFF with command_set. One acquisition is a record"
                    " then, and the scope works out the points between its samples. Or set"
                    f" at least {limit * 1e9:g} ns a division. Or let the scope run, stop"
                    ' it, and read what it shows with record="on_screen".'
                ),
            )

    def _refuse_modes(
        self, ctx: SequenceContext, modes: Sequence[tuple[str, str, str, str]]
    ) -> None:
        for entry, fine, what, how in modes:
            if (reply := _upper(ctx.query(entry))) not in fine.split():
                raise ToolError(
                    f"{what} (it reads {reply}); {unchanged(ctx)}",
                    unit=self.unit.name,
                    next_step=f"Send {how} with command_set, then take a new recording.",
                )

    def record_place(
        self, ctx: SequenceContext, base: Timebase, asked: Sequence[str]
    ) -> RecordPlace | None:
        assert isinstance(base, PlacedTimebase)
        if None in (
            base.seconds_per_div,
            base.record_length_actual,
            base.trigger_percent,
        ):
            raise ToolError(
                "couldn't read where the trigger lies in the record",
                unit=self.unit.name,
                command="HORizontal:TRIGger:POSition?",
            )
        whole = base.record_length_actual / POINTS_PER_DIV * base.seconds_per_div
        return RecordPlace(whole, base.trigger_percent / 100)

    # Waveform

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: Literal[1, 2]
    ) -> RawWaveform:
        unit = self.unit.name
        n = self._channel(ctx, ch)
        if width not in (1, 2) or isinstance(width, bool):
            raise ToolError(
                f"a waveform is read at 1 or 2 bytes a point, not {width!r}", unit=unit
            )
        if not self._selected(ctx, ch, n, "the transfer was set up"):
            raise ToolError(
                f"{ch} is off, so it has no record to read; nothing was transferred",
                unit=unit,
                command=f"SELect:CH{n}?",
                next_step=f"Turn {ch} on and acquire, then read it.",
            )
        self._refuse_modes(ctx, _NOT_A_RECORD)
        points = _count(ctx.query("horizontal.record"))
        if points not in RECORD_LENGTHS:
            raise ToolError(
                "couldn't read a record length that this model has; nothing was"
                " transferred",
                unit=unit,
                command="HORizontal:RECORDLength?",
            )
        for entry, args in (
            ("data.source", {"source": ch}),
            ("data.encoding", {"encoding": "RIBinary"}),
            ("data.width", {"bytes": str(width)}),
            ("data.start", {"point": 1}),
            ("data.stop", {"point": points}),
        ):
            ctx.send(entry, args)
        estimate = TRANSFER_START_S + points * width / TRANSFER_BPS
        with ctx.busy(3 * estimate, f"{ch} waveform transfer"):
            # An off channel gives no reply at all, so this goes last.
            self._still_on(ctx, ch, n, "the transfer")
            reply = ctx.query_bytes("waveform")
        try:
            fields, block = split_wavfrm(reply)
            codes = read_block(block)
            sent = _count(fields["NR_PT"])
            if sent is None or sent * width != len(codes):
                raise ValueError(
                    f"it says {fields['NR_PT']} points of {fields['BYT_NR']} bytes, and"
                    f" has {len(codes)} bytes"
                )
            preamble = _first_point(fields)
        except ValueError as error:
            ctx.poison(f"{ch}'s transfer wasn't in WAVFrm?'s form: {error}")
        mode = self._check_record(ch, fields, points=points, width=width)
        self._say_worked_out(ctx, ch, _number(fields["XINCR"]))
        return RawWaveform(ch, preamble, codes, width, None, mode=mode)

    def _say_worked_out(
        self, ctx: SequenceContext, ch: str, step: float | None
    ) -> None:
        """Say so if the points are closer than the samples of one acquisition can be. A
        record read from the screen may have been made with other channels on, and with
        Repetitive Signal the other way, so both ways are named."""
        rates = _RATES[self._row(ctx).idn_model]
        if step is None or step >= 0.999 / rates[-1]:
            return
        names = self._row(ctx).channel_names()
        rate = rates[max(sum(self.channel_on(ctx, name) for name in names), 1) - 1]
        if step >= 0.999 / rate:
            return
        ctx.note(
            f"{ch}'s points are {step:.3g} s apart, and with the channels that are on now the"
            f" scope samples every {1 / rate:.3g} s. If the record was made like that and"
            " with Repetitive Signal off, it worked out the points between its samples, so a"
            " detail there isn't real. With it on, they come from many acquisitions, and"
            " some may be missing."
        )

    def _check_record(
        self, ch: str, fields: Mapping[str, str], *, points: int, width: int
    ) -> str:
        """Refuse a transfer that isn't the whole record of ``ch`` as asked, and say in
        which mode it was recorded."""

        def refuse(why: str) -> ToolError:
            return ToolError(
                f"{ch}'s recording {why}. Nothing was kept",
                unit=self.unit.name,
                command="WAVFrm?",
            )

        asked = {"BYT_NR": str(width), "ENCDG": "BIN", "BN_FMT": "RI", "BYT_OR": "MSB"}
        for field, value in asked.items():
            if _upper(fields[field]) != value:
                raise refuse(f"came with {field} {fields[field]}, not {value}")
        about = _unquoted(fields["WFID"]) or ""
        said = _WFID.fullmatch(about.upper())
        if said is None or f"CH{said[1]}" != ch:
            raise refuse(f"says that it is {about!r}")
        if not int(said[2]) == _count(fields["NR_PT"]) == points:
            raise refuse(
                f"has {said[2]} points, and {fields['NR_PT']} of them came. The record"
                f" length is {points} now, so it was changed since"
            )
        mode = _RECORD_MODES.get(said[3])
        if mode is None or _upper(fields["PT_FMT"]) != "Y":
            raise refuse(
                f"was made in {said[3].capitalize()} mode, and Beamfind reads Sample and"
                " Average"
            )
        return mode

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        p = raw.preamble
        for field, value in {"XUNIT": '"s"', "YUNIT": '"Volts"'}.items():
            if p.get(field) != value:
                raise ToolError(
                    f"{raw.channel}'s preamble {field} isn't {value}: {p.get(field)!r}",
                    unit=self.unit.name,
                )
        try:
            numbers = calibration(p)
        except ValueError as error:
            raise ToolError(
                f"{raw.channel}'s preamble {error}", unit=self.unit.name
            ) from error
        codes = np.frombuffer(raw.codes, dtype=f">i{raw.width}")
        rails = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=numbers["XZERO"],
            dt=numbers["XINCR"],
            y_mult=numbers["YMULT"],
            y_off=numbers["YOFF"],
            y_zero=numbers["YZERO"],
            valid=validity(codes, rails=rails),
            provenance={
                "rails": list(rails),
                "width": raw.width,
                "bits": 8 if raw.mode == "sample" else 8 * raw.width,
                "filter_hz": None,
                "wfid": _unquoted(p["WFID"]),
                "record_length": codes.size,
                "preamble": dict(p),
            },
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """25 codes are a division (bench), so the screen ends at 125. Where a signal is cut
        off nobody has measured: the last code on each side is taken as cut."""
        most = 127 * (256 if raw.width == 2 else 1)
        return SampleMeaning((-most, most), "V", None)

    def may_be_placeholder(self, waveform: Waveform) -> bool:
        """A channel turned on after the recording gives the lowest code throughout (bench)."""
        codes = waveform.codes
        return bool((codes >> 8 * (codes.itemsize - 1) == -128).all())

    # Setups

    def setup_text(self, ctx: SequenceContext) -> str:
        """``SET?``, about 6.5 kB in 2 to 4 s (bench). A menu title may hold a line feed."""
        try:
            text = ctx.query("setup.read").strip(_REPLY_SPACE)
        except ContractViolation as error:
            ctx.poison(str(error))
        if not text.startswith(":") or not _clean_text(text):
            ctx.poison(f"SET? didn't give the scope's settings: {text[:60]!r}")
        return text

    def learn_check(self, text: str) -> LearnCheck:
        """The saved text is only compared with the scope's settings, and never sent."""
        try:
            saved = split_setup(text)
        except ValueError as error:
            return LearnCheck(False, str(error), None, None)
        if ":ACQUIRE:MODE" not in saved:
            return LearnCheck(False, "it holds no TDS settings", None, None)
        return LearnCheck(True, None, text, None)

    def setup_send(self, ctx: SequenceContext, body: str) -> None:
        """Each setting that differs, by its own command, until none does or three rounds are
        over (bench). What the catalog has no command for stays as it is, and
        ``_restore_warnings`` names it."""
        self.stop(ctx)
        saved = split_setup(body)
        catalog = load_catalog(self.catalog_path())
        for _ in range(RESTORE_ROUNDS):
            now = split_setup(self.setup_text(ctx))
            forms = [
                (parsed.entry.id, parsed.args)
                for path in sorted(_different(saved, now), key=_restore_order)
                if (parsed := _as_command(catalog, path, saved[path])) is not None
            ]
            if not forms:
                return
            for entry, args in forms:
                ctx.send(entry, args)

    def _restore_warnings(
        self, ctx: SequenceContext, check: LearnCheck, after: ScopeStatus
    ) -> list[str]:
        assert check.body is not None
        saved, now = split_setup(check.body), split_setup(self.setup_text(ctx))
        left = [
            f"{path[1:]} ({now[path]}, saved as {saved[path]})"
            for path in _different(saved, now)
        ]
        if not left:
            return []
        more = f" and {len(left) - LEFT_SHOWN} more" if len(left) > LEFT_SHOWN else ""
        note = (
            f"These settings still differ from the saved ones: {', '.join(left[:LEFT_SHOWN])}"
            f"{more}. Beamfind has no command for them, or the scope didn't take it. Set"
            " them at the scope."
        )
        return [note]

    # Screen

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """The scope has no PNG, so its bitmap becomes one. HARDCopy STARt takes 6 s,
        and a waiting Single goes on waiting (bench)."""

        color = self._row(ctx).idn_model not in _MONOCHROME
        wanted = _PICTURE | ({"palette": "CURRent"} if color else {"format": "BMP"})

        def settings() -> dict[str, str]:
            try:
                return {name: _upper(ctx.query(f"image.{name}")) for name in wanted}
            except ContractViolation as error:
                ctx.poison(str(error))

        before = settings()
        changed: dict[str, tuple[str, str]] = {}
        try:
            for name, value in wanted.items():
                if before[name] != value.upper():
                    ctx.send(f"image.{name}", {name: value})
                    changed[name] = (before[name], value.upper())
            if changed and settings() != {k: v.upper() for k, v in wanted.items()}:
                raise ToolError(
                    "couldn't confirm the picture's settings", unit=self.unit.name
                )
            running = self.poll_running(ctx)
            trigger = self.poll_trigger_state(ctx)
            taken = self.services.wall()
            try:
                png = png_of(ctx.request("image.capture", {"value": "STARt"}))
            except (ContractViolation, ValueError) as error:
                ctx.poison(f"the picture didn't come whole: {error}")
        finally:
            with ctx.cleanup():
                for name in changed:
                    ctx.send(f"image.{name}", {name: before[name]})
                put_back_ok = settings() == before
        return TimedScreenImage(png, changed, put_back_ok, running, trigger, taken)

    def outputs_inventory(self) -> list[str]:
        return list(OUTPUTS)


# Modes that a recording is refused in: the question, what it may answer, what's wrong, and
# the command that ends it. In the first two a Single doesn't make one record of known length.
_NOT_A_SINGLE = (
    (
        "display.mode",
        "NORM NORMAL",
        "InstaVu is on, and in InstaVu a Single never ends",
        "DISplay:MODe NORMal",
    ),
    (
        "horizontal.fit",
        "0",
        "Fit to Screen is on, and how long a record is then hasn't been measured",
        "HORizontal:FITtoscreen OFF",
    ),
)
_NOT_A_RECORD = (
    (
        "horizontal.fastframe",
        "0",
        "FastFrame is on, and its frames aren't one record",
        "HORizontal:FASTframe:STATE OFF",
    ),
    (
        "horizontal.extended",
        "0",
        "extended acquisition length is on, and its record can't be read whole",
        "HORizontal:EXTDACQ OFF",
    ),
    (
        "horizontal.mode",
        "MAI MAIN INTENSIF INTENSIFIED",  # the last shows the main record too (p. 2-173)
        "the screen shows the delayed time base",
        "HORizontal:MODe MAIn",
    ),
)
# What a picture needs, by the catalog's names. The TDS 500C is monochrome: it has no palette
# to choose (TDS PM p. 2-151), and doesn't answer a question about one.
_PICTURE = {"port": "GPIb", "format": "BMPCOLOR", "layout": "PORTRait"}
_MONOCHROME = ("TDS 540C",)
_SETTING = re.compile(r'(?:"[^"]*"|[^";])+')
_PATH = re.compile(r"(?::[A-Z][A-Z0-9_]*)+")
_FIELD = re.compile(r'(?:CH[1-4]:)?([A-Z_]+) ("[^"]*"|[^";]*)(?:;|$)')
_FIELDS = (
    *("BYT_NR", "BIT_NR", "ENCDG", "BN_FMT", "BYT_OR", "WFID", "NR_PT", "PT_FMT"),
    *("XUNIT", "XINCR", "XZERO", "PT_OFF", "YUNIT", "YMULT", "YOFF", "YZERO"),
)


def split_setup(text: str) -> dict[str, str]:
    """``SET?``'s settings by full header. One without a leading colon goes on in the group of
    the one before it (TDS PM p. 2-6). ValueError for text in another form."""
    if text.count('"') % 2:
        raise ValueError("the setup leaves a quote open")
    found: dict[str, str] = {}
    group = ""
    for each in _SETTING.findall(text):
        header, _, value = each.strip(_REPLY_SPACE).partition(" ")
        path = header.upper() if header.startswith(":") else f"{group}:{header.upper()}"
        if not _PATH.fullmatch(path) or not value:
            raise ValueError(f"{each[:40]!r} isn't a setting")
        group = path.rpartition(":")[0]
        found[path] = value
    return found


def _numbers(value: str) -> list[float] | None:
    try:
        return [float(each) for each in value.split(",")]
    except ValueError:
        return None


def _different(saved: Mapping[str, str], now: Mapping[str, str]) -> list[str]:
    """The settings of both that aren't the same. After another record length the scope writes
    the same number in another form (bench), so numbers are compared as numbers."""
    return [
        path
        for path, value in saved.items()
        if path in now
        and path not in _NOT_COMPARED
        and value != now[path]
        and ((was := _numbers(value)) is None or was != _numbers(now[path]))
    ]


def _restore_order(path: str) -> int:
    """InstaVu switches other settings off, an offset's limit goes by the scale, and a scale
    moves the trigger's level (bench)."""
    if path == ":DISPLAY:MODE":
        return 0
    if path.endswith((":OFFSET", ":POSITION")):
        return 2
    return 3 if path.endswith(":LEVEL") else 1


def _as_command(catalog: Catalog, path: str, value: str) -> ParsedCommand | None:
    """The setting as a command of the catalog, or None if that has none for it."""
    level = _LEVELS.get(value.upper())
    said = value if level is None else str(level)
    for text in (said, {"0": "OFF", "1": "ON"}.get(said, said)):
        try:
            return parse(catalog, f"{path} {text}")
        except CommandRefused:
            continue
    return None


def split_wavfrm(reply: bytes) -> tuple[dict[str, str], bytes]:
    """The preamble's fields by name, and the block. ValueError for any other form."""
    head, found, block = reply.partition(b";:CURVE ")
    text = head.decode("latin-1")
    if not found or not text.startswith(":WFMPRE:"):
        raise ValueError(f"it starts {reply[:40]!r}")
    text = text.removeprefix(":WFMPRE:")
    fields: dict[str, str] = {}
    at = 0
    while at < len(text):
        field = _FIELD.match(text, at)
        if field is None or field[1] in fields:
            raise ValueError(f"no field at {text[at : at + 40]!r}")
        fields[field[1]] = field[2]
        at = field.end()
    if tuple(fields) != _FIELDS:
        raise ValueError(f"its fields are {', '.join(fields)}")
    return fields, block


def _first_point(fields: Mapping[str, str]) -> dict[str, str]:
    """The preamble with the first point's time in XZERO, as the stored one has it. The
    scope's own numbers stay beside it."""
    step, fine, place = (_number(fields[name]) for name in ("XINCR", "XZERO", "PT_OFF"))
    if None in (step, fine, place):
        raise ValueError("it doesn't say when its first point was")
    return dict(fields) | {
        "XZERO": repr(fine - step * place),
        "PT_OFF": "0",
        "SCOPE_XZERO": fields["XZERO"],
        "SCOPE_PT_OFF": fields["PT_OFF"],
    }


def png_of(bitmap: bytes) -> bytes:
    """A PNG of a bitmap with a table of colors, such as BMPCOLOR's 256. ValueError for any
    other, or one that isn't whole."""
    if len(bitmap) < 54 or bitmap[:2] != b"BM":
        raise ValueError("it isn't a bitmap")
    start, _, wide, high, _, bits, packed = struct.unpack_from("<IIiiHHI", bitmap, 10)
    if bits not in (1, 4, 8) or packed or not (0 < wide <= 4096 and 0 < high <= 4096):
        raise ValueError(f"it has {bits} bits a point and is {wide} by {high}")
    table = 4 << bits
    if start < 54 + table:
        raise ValueError(f"its points start at {start}, too early for its colors")
    # Both formats pack a row alike, but here each ends at a multiple of four bytes.
    used = (wide * bits + 7) // 8
    row = (used + 3) // 4 * 4
    colors = np.frombuffer(bitmap, np.uint8, table, start - table).reshape(-1, 4)
    points = np.frombuffer(bitmap, np.uint8, row * high, start).reshape(high, row)
    lines = np.zeros((high, used + 1), np.uint8)  # each begins with its filter, none
    lines[:, 1:] = points[::-1, :used]
    parts = (
        (b"IHDR", struct.pack(">IIBBBBB", wide, high, bits, 3, 0, 0, 0)),
        (b"PLTE", colors[:, 2::-1].tobytes()),
        (b"IDAT", zlib.compress(lines.tobytes())),
        (b"IEND", b""),
    )
    return PNG_SIGNATURE + b"".join(
        len(data).to_bytes(4) + kind + data + zlib.crc32(kind + data).to_bytes(4)
        for kind, data in parts
    )
