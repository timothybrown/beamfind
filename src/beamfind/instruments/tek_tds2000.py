"""Tektronix's small TDS and TBS oscilloscopes over USB: the TDS1000B and 2000B, the
TDS1000C-EDU and 2000C, the TBS1000 and the TBS1000B.

They speak much as the TDS 784C does (``TekTDSScope``). Nobody on the project has one, so
everything comes from Tektronix's manuals: the programmer manual 077-0444-03 ("PM"), and the
user manuals 071-1817-02 ("UM B"), 071-2722-03 ("UM C"), 077-0760-01 ("UM TBS") and
077-0886-00 ("UM TBS B").

**A new record.** RUN sets the count to 0 (PM p. 2-42), and a Single stops after one trigger, or
after its average (p. 2-43). A fast record can be over before the first look at the count, so
it's set to 0 before RUN too. A new vertical position does that (p. 2-41), and it goes back
right after (``zero_count``). If a scope doesn't work like that, the class starts nothing.

**In scan mode there's no count** and part of a record is invalid (pp. 2-41 and 2-68). The
class records in Normal, where there's no scan mode, and a screen from it isn't read.

**The older TDS1000 and TDS2000, without a letter,** have no USB. They, the TDS200 and the
TPS2000 aren't in the table.
"""

import dataclasses
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments._tek_scope import (
    _ACQ_MODES,
    _COUPLINGS,
    _SLOPES,
    _TRIGGER_MODES,
    _TRIGGER_STATES,
    SENTINELS,
    _number,
    _positive,
    _read_setting,
    _setting_number,
    _switch,
    _unquoted,
    _upper,
    _word,
)
from beamfind.instruments._tek_tds import TekTDSScope, split_values
from beamfind.instruments.base import IdentitySequence, ToolError
from beamfind.scope.base import unchanged
from beamfind.scope.captures import SIGN_UNKNOWN
from beamfind.scope.configure import check_models
from beamfind.scope.driver import ScopeCapabilities, ScopeModelRow
from beamfind.scope.types import (
    ChannelChange,
    ChannelSettings,
    PlainChannel,
    RawWaveform,
    SampleMeaning,
    Timebase,
    TimebaseChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.sim.tek_tds2000 import SimTDS2000
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import SequenceContext

POINTS = 2500  # PM p. 2-113
SCAN_FROM_S = 0.1  # a division, in Auto (PM p. 2-197)


@dataclass(frozen=True)
class _Row(ScopeModelRow):
    """``samples_per_s`` is the most the model takes. A TBS1000B hasn't the window time base
    that the others have (PM p. 2-114)."""

    samples_per_s: float = field(kw_only=True)

    @property
    def has_window(self) -> bool:
        return self.profile != "tbs1000b"


def _rows(
    names: str,
    channels: int,
    megahertz: int,
    samples: float,
    pid: str | None = None,
    fastest: float = 5e-9,
) -> tuple[_Row, ...]:
    return tuple(
        _Row(
            idn_maker="TEKTRONIX",
            idn_model=name,
            pid=pid,
            name_seen=False,
            bench_checked=frozenset(),
            from_manual=True,
            profile="tbs1000b" if name[:3] == "TBS" and name[8:9] == "B" else "tds2000",
            analog_channels=channels,
            bandwidth_hz=megahertz * 1e6,
            record_lengths=(POINTS,),
            seconds_per_div=(fastest, 50.0),
            samples_per_s=samples,
        )
        for name in names.split(", ")
    )


# UM B p. 1 and p. 110, UM C and UM TBS likewise, UM TBS B p. 109. The manuals have no
# product numbers. These are from programs that people have published, each beside the
# model's name, but for 0369, which only stands beside "TDS2000". A TBS 1032B was seen with
# 0368, the TDS 2014B's. Any model is found by any of them, and *IDN? says which it is.
# untested: tds2000-usb-ids
_ROWS = (
    *_rows("TDS 1001B", 2, 40, 500e6, "0362"),
    *_rows("TDS 1002B", 2, 60, 1e9, "0363"),
    *_rows("TDS 2002B", 2, 60, 1e9),
    *_rows("TDS 2004B", 4, 60, 1e9, "0365"),
    *_rows("TDS 1012B, TDS 2012B", 2, 100, 1e9),
    *_rows("TDS 2014B", 4, 100, 1e9, "0368"),
    *_rows("TDS 2022B", 2, 200, 2e9, "0369", 2.5e-9),
    *_rows("TDS 2024B", 4, 200, 2e9, "036A", 2.5e-9),
    *_rows("TDS 1001C-EDU", 2, 40, 500e6, "03AA"),
    *_rows("TDS 1002C-EDU", 2, 60, 1e9),
    *_rows("TDS 1012C-EDU", 2, 100, 1e9),
    *_rows("TDS 2001C", 2, 50, 500e6),
    *_rows("TDS 2002C", 2, 70, 1e9),
    *_rows("TDS 2004C", 4, 70, 1e9),
    *_rows("TDS 2012C", 2, 100, 2e9),
    *_rows("TDS 2014C", 4, 100, 2e9),
    *_rows("TDS 2022C", 2, 200, 2e9),
    *_rows("TDS 2024C", 4, 200, 2e9, "03A6"),
    *_rows("TBS 1022", 2, 25, 500e6),
    *_rows("TBS 1042", 2, 40, 500e6),
    *_rows("TBS 1062", 2, 60, 1e9),
    *_rows("TBS 1064", 4, 60, 1e9),
    *_rows("TBS 1102", 2, 100, 1e9),
    *_rows("TBS 1104", 4, 100, 1e9),
    *_rows("TBS 1152", 2, 150, 1e9),
    *_rows("TBS 1154", 4, 150, 1e9),
    *_rows("TBS 1052B, TBS 1052B-EDU", 2, 50, 1e9, "0368"),
    *_rows("TBS 1072B, TBS 1072B-EDU", 2, 70, 1e9, "0368"),
    *_rows("TBS 1102B, TBS 1102B-EDU", 2, 100, 2e9, "0368"),
    *_rows("TBS 1152B, TBS 1152B-EDU", 2, 150, 2e9, "0368"),
    *_rows("TBS 1202B, TBS 1202B-EDU", 2, 200, 2e9, "0368"),
)

# PM pp. 2-40, 2-201 and 2-195.
_MODES = _ACQ_MODES | {"PEAK": "peak_detect", "PEAKDETECT": "peak_detect"}
_TYPES = {
    "EDGE": "edge",
    "PUL": "pulse",
    "PULSE": "pulse",
    "VID": "video",
    "VIDEO": "video",
}
_SOURCES = {
    "EXT": "ext",
    "EXT5": "ext5",
    # The syntax has a space in it, and the list of the scope's words (p. C-1) hasn't.
    "ACLINE": "line",
    "AC LINE": "line",
    "LINE": "line",
}
# WFMPre?'s fields in their order (PM p. 2-208).
_FIELDS = (
    *("BYT_NR", "BIT_NR", "ENCDG", "BN_FMT", "BYT_OR", "NR_PT", "WFID", "PT_FMT"),
    *("XINCR", "PT_OFF", "XZERO", "XUNIT", "YMULT", "YZERO", "YOFF", "YUNIT"),
)
_NO_WAVEFORM = 5  # as many come for one that isn't there (PM p. 2-208)
# Modes that a record is refused in: the question, what it may answer, what's wrong, and
# the command that ends it.
_NOT_OVER_TIME = (
    (
        "display.format",
        "YT",
        "the screen shows XY, and a record's times then aren't its own",
        "DISplay:FORMat YT",
    ),
)
_IN_A_WINDOW = (
    (
        "horizontal.view",
        "MAI MAIN ZONE",
        "the screen shows a window of the record, with another time base",
        "HORizontal:VIEW MAIn",
    ),
)
_CURRENT_PROBES = (0.2, 1, 2, 5, 10, 50, 100, 1000)  # PM p. 2-53
# untested: tds2000-count
_STEP_DIV = 0.2  # how far a position goes, and back, to set the count to 0
BUSY_S, BUSY_POLL_S = (
    3.0,
    0.05,
)  # builder's numbers: how long a stopped scope may still work
TRANSFER_S = 5.0

TRIGGER_STATE_NOTICE = (
    "trigger_state is what the scope says at that moment, and its manual says that it can be"
    " late. scan means that it draws the signal as it comes, with no trigger."
)
CURRENT_PROBE = (
    "{ch} is set for a current probe, so its scale, probe ratio and trigger level are left"
    " out."
)
OUTPUTS = [
    "PROBE COMP on the front: a 1 kHz square wave of about 5 V, always on.",
]


def _on_off(reply: str) -> bool | None:
    """The manual has a switch as a word in some answers (PM pp. 2-5 and 2-55)."""
    return {"ON": True, "OFF": False}.get(_upper(reply), _switch(reply))


class TekTDS2000(TekTDSScope):
    model = "tek_tds2000"
    reached_by = (Usbtmc(),)
    models = _ROWS
    vid = "0699"
    catalog_file = "tek_tds2000.json"
    transfer_command = "WFMPre?"
    finer_average = False  # PM p. 2-40
    family_label = "Tek TDS1000B to TBS1000B"
    instrument_label = "scope"
    bench_sheet = "scope-tds2000"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: tds2000-count
    unsure = "whether its count of recordings goes back to 0 when it should"
    absent_next_step = (
        "check that the scope is switched on and its rear USB port is connected. An early"
        " TDS1000B or TDS2000B may need newer firmware for USB. The next call opens the"
        " link again"
    )
    stb_mode = StbMode.NONE
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to these scopes, since nobody has"
        " seen what one does there"
    )
    identity_sequence = IdentitySequence()
    trigger_state_notice = TRIGGER_STATE_NOTICE
    channel_settings = PlainChannel
    set_bandwidth: ClassVar[Mapping[str, str]] = {"20mhz": "ON", "full": "OFF"}
    set_line = "ACLINE"
    trigger_types = _TYPES
    acquisition_modes = _MODES
    capabilities: ClassVar[ScopeCapabilities] = ScopeCapabilities(
        header_mode="off_command",
        probe_convention="attenuation",
        sentinels=SENTINELS,
        offset_ranges=(),
        average_counts=(4, 16, 64, 128),  # PM p. 2-42
        bw_limits=("20mhz", "full"),
        record_divisions=10,
        holdoff_s=(500e-9, 10.0),  # PM p. 2-196
        # Builder's numbers, near what a TDS 784C takes
        setup_s=5.0,
        turn_on_s=3.0,
        run_s=2.0,
        scale_moves_level=True,
        probe_ratios=(1, 10, 20, 50, 100, 500, 1000),  # PM p. 2-56
        position_div=1000,  # at 2 mV a division, and less at others (PM p. 2-55)
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimTDS2000:
        assert unit.instrument_serial is not None
        return SimTDS2000(clock=clock, serial=unit.instrument_serial)

    # Channels

    def channel_get(self, ctx: SequenceContext, ch: str) -> PlainChannel:
        n = self._channel(ctx, ch)
        unit = self._unit(ctx, n)
        scale = bounds = ratio = None
        if unit != "A":
            scale, bounds = _read_setting(self._q(ctx, "channel.scale", n))
            ratio = _positive(_setting_number(self._q(ctx, "channel.probe", n)))
        limit = _on_off(self._q(ctx, "channel.bandwidth", n))
        return PlainChannel(
            enabled=_switch(self._q(ctx, "select", n)),
            volts_per_div=_positive(scale),
            scale_bounds=bounds if _positive(scale) else None,
            position_div=_setting_number(self._q(ctx, "channel.position", n)),
            coupling=_word(self._q(ctx, "channel.coupling", n), _COUPLINGS),
            probe_ratio=ratio,
            bandwidth_limit=None if limit is None else ("full", "20mhz")[limit],
            inverted=_on_off(self._q(ctx, "channel.invert", n)),
            unit=unit,
        )

    def _unit(self, ctx: SequenceContext, n: int) -> str | None:
        """With "A" the channel shows amps (PM p. 2-57). Its scale and trigger level would
        pass for volts, and the probe's ratio is a voltage probe's, so they're left out."""
        unit = _unquoted(self._q(ctx, "channel.unit", n))
        if unit == "A":
            ctx.note(CURRENT_PROBE.format(ch=f"CH{n}"), once=True)
        return unit if unit in ("V", "A") else None

    def _channel_rest(self, ctx: SequenceContext, n: int) -> dict[str, Any]:
        raise AssertionError("channel_get reads them all")

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        return True

    def require_probe_ratio(self, ctx: SequenceContext, ch: str) -> None:
        """Somebody sets it, whatever probe there is."""

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        read = super().channel_set(ctx, ch, change)
        alone = change.probe_ratio is not None and change.volts_per_div is None
        if alone and getattr(read, "unit", None) != "A":
            scale = read.volts_per_div
            shown = (
                "couldn't be read" if scale is None else f"is {scale:g} V a division"
            )
            ctx.note(f"With its new probe ratio, {ch}'s scale {shown}.")
        return read

    def _probe_set(self, ctx: SequenceContext, n: int, ratio: float) -> None:
        ctx.send("channel.probe", {"x": n, "ratio": f"{ratio:g}"})

    # Timebase

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        scale, bounds = _read_setting(ctx.query("horizontal.scale"))
        low, high = self._row(ctx).seconds_per_div
        points = _number(ctx.query("horizontal.record"))
        length = POINTS if points == POINTS else None
        return Timebase(
            seconds_per_div=scale if scale and low <= scale <= high else None,
            scale_bounds=bounds,
            delay_s=_setting_number(ctx.query("horizontal.delay")),
            delay_on=True,  # it's a position, which is always there
            record_length_nominal=length,
            record_length_actual=length,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        check_models(
            self,
            self._row(ctx),
            seconds_per_div=change.seconds_per_div,
            record_length=change.record_length_nominal,
        )
        if change.seconds_per_div is not None:
            ctx.send("horizontal.scale", {"seconds_per_div": change.seconds_per_div})
        if change.delay_s is not None:
            ctx.send("horizontal.delay", {"seconds": change.delay_s})
        return self.timebase_get(ctx)

    # Trigger

    def trigger_state(self, ctx: SequenceContext) -> TriggerState:
        text = _upper(ctx.query("trigger.state"))
        return "scan" if text == "SCAN" else _TRIGGER_STATES.get(text, "unknown")

    def _source(self, ctx: SequenceContext, reply: str) -> str | None:
        text = _upper(reply)
        if self._row(ctx).source_number(text) is not None:
            return text
        return _SOURCES.get(text)

    def _level(self, ctx: SequenceContext, source: str) -> tuple[str, int | None]:
        """There's one level, whatever the source."""
        self._channel(ctx, source)
        return "trigger.level", None

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        kind = _word(ctx.query("trigger.type"), _TYPES)
        source = slope = level = bounds = None
        if kind == "edge":
            source = self._source(ctx, ctx.query("trigger.source"))
            slope = _word(ctx.query("trigger.slope"), _SLOPES)
            n = self._row(ctx).source_number(source or "")
            amps = n is not None and self._unit(ctx, n) == "A"
            if source not in (None, "line") and not amps:
                level, bounds = _read_setting(ctx.query("trigger.level"))
        seconds = _setting_number(ctx.query("trigger.holdoff"))
        low, high = self.capabilities.holdoff_s
        return TriggerSettings(
            type=kind,
            mode=_word(ctx.query("trigger.mode"), _TRIGGER_MODES),
            source=source,
            slope=slope,
            level_v=level,
            level_bounds=bounds,
            holdoff_s=seconds if seconds and low <= seconds <= high else None,
        )

    # What a record needs

    def zero_count(self, ctx: SequenceContext) -> None:
        """The manual speaks of a new position, so the first channel that's on goes a little
        way off and back. Its old record is about to be replaced."""
        # untested: tds2000-count
        names = self._row(ctx).channel_names()
        ch = next((name for name in names if self.channel_on(ctx, name)), names[0])
        n = self._channel(ctx, ch)
        reply = self._q(ctx, "channel.position", n)
        if (position := _setting_number(reply)) is None:
            raise ToolError(
                f"couldn't read {ch}'s position ({_upper(reply)!r}), and moving it a"
                " little and back is what sets the acquisition count to 0",
                unit=self.unit.name,
                command=f"{ch}:POSition?",
            )
        off = position - math.copysign(_STEP_DIV, position)  # never past a limit
        for divisions in (off, position):
            ctx.send("channel.position", {"x": n, "divisions": divisions})

    def _refuse_views(self, ctx: SequenceContext) -> None:
        views = _IN_A_WINDOW if self._row(ctx).has_window else ()
        self._refuse_modes(ctx, _NOT_OVER_TIME + views)

    def check_single(
        self, ctx: SequenceContext, base: Timebase, asked: Sequence[str]
    ) -> None:
        self._refuse_views(ctx)
        for ch in asked:  # before a new record takes the old one's place
            unit = _unquoted(self._q(ctx, "channel.unit", self._channel(ctx, ch)))
            if unit == "A":
                raise ToolError(
                    f"{ch} is set to amps, and Beamfind records volts alone;"
                    f" {unchanged(ctx)}",
                    unit=self.unit.name,
                    next_step=f'Send {ch}:YUNit "V" with command_set, then record.',
                )

    # Waveform

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: Literal[1, 2]
    ) -> RawWaveform:
        n = self._channel(ctx, ch)
        if width not in (1, 2) or isinstance(width, bool):
            raise ToolError(
                f"a waveform is read at 1 or 2 bytes a point, not {width!r}",
                unit=self.unit.name,
            )
        if not self._selected(ctx, ch, n, "the transfer was set up"):
            raise ToolError(
                f"{ch} is off, so it has no record to read; nothing was transferred",
                unit=self.unit.name,
                command=f"SELect:CH{n}?",
                next_step=f"Turn {ch} on and acquire, then read it.",
            )
        self._refuse_views(ctx)
        self._wait_until_done(ctx)
        inverted = _on_off(self._q(ctx, "channel.invert", n))
        for entry, args in (
            ("data.source", {"source": ch}),
            ("data.encoding", {"encoding": "RIBinary"}),
            ("data.width", {"bytes": str(width)}),
            ("data.start", {"point": 1}),
            ("data.stop", {"point": POINTS}),
        ):
            ctx.send(entry, args)
        with ctx.busy(3 * TRANSFER_S, f"{ch} waveform transfer"):
            # An off channel gives no points and no reply, so this goes last.
            self._still_on(ctx, ch, n, "the transfer")
            try:
                values = split_values(ctx.query("waveform.preamble"))
                if len(values) == _NO_WAVEFORM:
                    raise ToolError(
                        f"the scope has no recording of {ch}; nothing was transferred",
                        unit=self.unit.name,
                        command="WFMPre?",
                        next_step="Take a new recording.",
                    )
                fields = dict(zip(_FIELDS, values, strict=True))
                codes = ctx.query_bytes("waveform")
            except (ContractViolation, ValueError) as error:
                ctx.poison(f"{ch}'s transfer wasn't in the manual's form: {error}")
        if len(codes) != POINTS * width:
            ctx.poison(f"{ch}'s transfer has {len(codes)} bytes, not {POINTS * width}")
        mode = self._check_record(ch, fields, points=POINTS, width=width)
        if _upper(ctx.query("data.source")) != ch:
            raise ToolError(
                f"another program asked the scope for another waveform while {ch}'s points"
                " came. Nothing was kept",
                unit=self.unit.name,
                command="DATa:SOUrce?",
            )
        step = _number(fields["XINCR"])
        self._refuse_scan(ctx, step)
        if _upper(fields["YUNIT"]) != '"VOLTS"':
            raise ToolError(
                f"{ch}'s record is in {fields['YUNIT']}, and Beamfind reads volts alone."
                " Nothing was kept",
                unit=self.unit.name,
                command="WFMPre?",
                next_step=f'Send CH{n}:YUNit "V" with command_set, and take a new record.',
            )
        if getattr(ctx, "reads_screen", False):
            inverted = None  # as it is now, which needn't be the record's
        if inverted is None:
            ctx.note(f"{ch}'s recording {SIGN_UNKNOWN}")
        elif inverted:
            ctx.note(
                f"{ch} is inverted at the scope: its volts have the signal's opposite sign."
            )
        self._say_worked_out(ctx, ch, step)
        fields["INVERTED"] = {True: "1", False: "0"}.get(inverted, "?")
        return RawWaveform(ch, fields, codes, width, None, mode=mode)

    def _refuse_scan(self, ctx: SequenceContext, step: float | None) -> None:
        """In scan mode the count stays 0, so a slow record with a count may be taken. With
        none, it may be from scan mode, or a setting was changed since."""
        slow = step is None or step * POINTS / 10 >= SCAN_FROM_S * 0.999
        if slow and self.acquisition_counter(ctx) in (0, None):
            raise ToolError(
                "this record may be from scan mode, which is auto at 100 ms a division or"
                " slower. About a division of it isn't valid then, and the scope doesn't say"
                " which. Nothing was kept",
                unit=self.unit.name,
                next_step=(
                    "Take a new recording, which Beamfind does in normal mode. Or press"
                    " Single in normal mode, and read the screen before any setting is"
                    " changed."
                ),
            )

    def _wait_until_done(self, ctx: SequenceContext) -> None:
        """The manual doesn't take ACQuire:STATE for the end of a Single (PM p. 2-42), but
        BUSY?, which is 0 once all of it is done (p. 3-7)."""
        until = ctx.clock() + BUSY_S
        while (reply := _switch(ctx.query("busy"))) is not False:
            ctx.check_cancelled()
            if reply is None or ctx.clock() >= until:
                raise ToolError(
                    "the scope has stopped, but doesn't say that its record is done;"
                    " nothing was transferred",
                    unit=self.unit.name,
                    command="BUSY?",
                )
            self.sleep(BUSY_POLL_S)

    def _say_worked_out(
        self, ctx: SequenceContext, ch: str, step: float | None
    ) -> None:
        row = self._row(ctx)
        assert isinstance(row, _Row)
        if step is not None and step < 0.999 / row.samples_per_s:
            ctx.note(
                f"{ch}'s points are {step:.3g} s apart, and this scope takes a sample every"
                f" {1 / row.samples_per_s:.3g} s at the fastest. It worked out the points"
                " between its samples, so a detail there isn't real."
            )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """The codes end a division above and below the screen (PM p. 2-71)."""
        inverted = {"1": True, "0": False}.get(raw.preamble.get("INVERTED", ""))
        return dataclasses.replace(super().sample_meaning(raw), inverted=inverted)

    # Direct commands

    def check_parsed(self, parsed: ParsedCommand) -> None:
        super().check_parsed(parsed)
        entry, args = parsed.entry.id, parsed.args
        if parsed.kind != "set":
            return
        if entry == "channel.unit" and args["unit"].upper() not in ("V", "A"):
            raise ToolError('a channel\'s unit is "V" or "A"', unit=self.unit.name)
        if entry == "channel.current_probe" and args["ratio"] not in _CURRENT_PROBES:
            choices = ", ".join(f"{ratio:g}" for ratio in _CURRENT_PROBES)
            raise ToolError(
                f"a current probe's scale is one of {choices}", unit=self.unit.name
            )

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self._direct_channels(ctx, parsed)

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """It comes first of all with a set, so a channel that this model hasn't is refused
        before anything is sent."""
        self._direct_channels(ctx, parsed)
        return super().direct_snapshot(ctx, parsed)

    def _direct_channels(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        if "x" in parsed.args:
            self._channel(ctx, f"CH{parsed.args['x']}")
        source = str(parsed.args.get("source", "")).upper()
        if source.startswith("CH"):
            self._channel(ctx, source)

    # Screen

    def _picture(self, ctx: SequenceContext) -> dict[str, str]:
        # untested: tds2000-picture
        return {"port": "USB", "format": "BMP", "layout": "PORTRait"}

    def outputs_inventory(self) -> list[str]:
        return list(OUTPUTS)
