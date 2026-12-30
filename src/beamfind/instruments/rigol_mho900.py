"""Rigol's MHO900 oscilloscopes: the MHO934, 954 and 984, and the MHO98.

Nobody on the project owns one. Every command is from Rigol's MHO900 Programming Guide
PGA461012-1110 (MHO PG), and the MHO98's own guide has the same ones. What owners have
published is marked as theirs.

It's the DHO800's driver with other ranges, an input that can be at 50 ohms, which Beamfind
shows and never switches, and a generator with two outputs. That's an option but on the
MHO98. One owner's scope hung when it was asked for its options, so the user says whether
it has the generator, by the driver's name."""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType

from beamfind.config import UnitConfig
from beamfind.instruments._rigol_scope import SOURCES, WithBodePlot, out_by_hand
from beamfind.instruments.base import IdentitySequence, OptionPair
from beamfind.instruments.rigol_dho800 import AUX_OUT, PROBE_SIGNAL, RigolDHO800
from beamfind.scope.driver import ScopeModelRow
from beamfind.scope.types import RawWaveform, TriggerSettings
from beamfind.scope.uncounted import CAREFUL, ChannelDetails, ScopeDetails
from beamfind.scope.waveform import Waveform
from beamfind.workers import SequenceContext

# P. 18. The longer ones only with fewer channels on, and most of them by an option.
_DEPTHS = {1000: "1000", 10_000: "10000", 100_000: "100000", 1_000_000: "1M"}
_DEPTHS |= {n * 1_000_000: f"{n}M" for n in (10, 25, 50, 100, 125, 200, 250, 500)}
# An owner's overdriven input read 65495, and that owner's program warns outside of these.
# untested: mho900-clipped
NEAR_THE_ENDS = (500, 65_000)

# untested: mho900-no-generator-option
PAIR = OptionPair(
    without="rigol_mho900",
    with_it="rigol_mho900_s",
    ask=(
        "Does the scope have the built-in generator, which is its option AFG50, AFG100 or"
        " BND? It's in the scope's list of options (Utility > Options), and a trial"
        " counts. Don't let anybody switch GI or GII on to find out."
    ),
)
NOT_MANAGED = (
    "GI and GII, the outputs of the scope's own generator on the rear, if it has that"
    " option. Beamfind neither reads nor switches them, nor a Bode plot, with this driver."
    f" {PAIR.with_it} does."
)
STAYS_ON = {"Probe test signal": PROBE_SIGNAL, "AUX OUT": AUX_OUT}


def _row(model: str, megahertz: int) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        # untested: mho900-usb-id
        pid="0452",  # what an owner's MHO98 had
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile="mho98" if model == "MHO98" else "mho900",
        analog_channels=4,
        bandwidth_hz=megahertz * 1e6,
        record_lengths=tuple(_DEPTHS),
        seconds_per_div=(5e-10, 500.0),  # the data sheets
    )


_ROWS = (_row("MHO934", 350), _row("MHO954", 500), _row("MHO984", 800))
_MHO98 = _row("MHO98", 1000)


def _simulated(model: str) -> Callable[..., object]:
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.rigol_mho900 import SimRigolMHO900

        return SimRigolMHO900(model, serial=unit.instrument_serial, clock=clock)

    return simulator


class RigolMHO900(RigolDHO800):
    model = PAIR.without
    option_pair = PAIR
    models = _ROWS
    catalog_file = "rigol_mho900.json"
    family_label = "Rigol MHO900"
    bench_sheet = "scope-mho900"
    identity_sequence = IdentitySequence()
    any_ratio = True  # p. 88
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an MHO900 or MHO98, since an"
        " owner's DHO800, whose commands it has, lost its next answer after a clear"
    )
    capabilities = replace(
        RigolDHO800.capabilities,
        # At 1X and 1 megohm, p. 84.
        offset_ranges=((0.065, 1.0), (0.274, 10.0), (2.79, 20.0), (math.inf, 100.0)),
        bw_limits=("20mhz", "250mhz", "full"),
    )
    sets_50_ohms = False
    sources = SOURCES  # no external input, p. 334
    # Unlike the DHO800's, a setup/hold trigger has a holdoff, p. 333.
    holdoff_types = (*RigolDHO800.holdoff_types, "SET")
    trigger_types = ("VID", "TIM", "NEDG", "RS232", "IIC", "SPI", "CAN", "LIN")
    trigger_types += ("IIS", "FLEX", "M1553")
    acquisitions = MappingProxyType(
        {"NORM": "sample", "AVER": "average", "PEAK": "peak", "HRES": "high_resolution"}
    )
    sent_acquisitions = MappingProxyType(
        {"sample": "NORMal", "peak": "PEAK", "high_resolution": "HRESolution"}
    )
    depths = MappingProxyType(_DEPTHS)
    simulator = _simulated("MHO984")
    elsewhere = MappingProxyType({"MHO98": PAIR.with_it})
    _trigger = TriggerSettings()

    # untested: mho900-usb-id
    @classmethod
    def pids(cls) -> tuple[str, ...]:
        """The second is in another owner's text, and a DS1000Z-E's too."""
        return (*super().pids(), "0517")

    @classmethod
    def rows_for_pid(cls, pid: str) -> tuple[ScopeModelRow, ...]:
        return cls.models if pid.lower() in cls.pids() else ()

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Generator": NOT_MANAGED} | STAYS_ON

    def outputs_inventory(self) -> list[str]:
        return [*self.fixed_outputs().values()]

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        """P. 86."""
        inputs = {"OMEG": "1Mohm", "FIFT": "50ohm"}
        now = self._word(ctx, "channel.impedance", inputs, self._n(ctx, ch))
        return replace(super().channel_details(ctx, ch), impedance=now)

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        self._trigger = trigger
        return super().scope_details(ctx, trigger)

    # untested: mho900-mixed-channels
    def _doubt(
        self, ctx: SequenceContext, n: int, scale: float, preamble: list[float]
    ) -> str | None:
        """An owner's MHO98 gave each channel above one that was off and that it triggered on
        the samples of the one before it. That was its memory. Nobody says it of the
        screen's points. The source of another trigger than an edge isn't read."""
        edge = self._trigger.type == "edge"
        for m in range(1, n):
            listens = not edge or self._trigger.source == f"CH{m}"
            if listens and not self.channel_on(ctx, f"CH{m}"):
                self.doubt(
                    f"{CAREFUL} CH{n} may hold another channel's signal, since the scope"
                    f" {'triggers' if edge else 'may trigger'} on CH{m}, which is off. Turn"
                    f" CH{m} on, record again and compare."
                )
                break
        return super()._doubt(ctx, n, scale, preamble)

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        wave = super().to_waveform(raw)
        low, high = (end - 32768 for end in NEAR_THE_ENDS)
        cut = (wave.codes <= low) | (wave.codes >= high)
        if (cut & wave.valid).any():
            self.doubt(
                f"{raw.channel} comes near the ends of the range that its points have, so"
                " it may be cut off there. Take a larger scale to be sure."
            )
        return wave


class RigolMHO900S(WithBodePlot, RigolMHO900):
    """The same scopes with the generator option, and the MHO98, which always has it."""

    model = PAIR.with_it
    models = (*_ROWS, _MHO98)
    family_label = "Rigol MHO900 (AFG)"
    identity_sequence = IdentitySequence()
    simulator = _simulated("MHO98")
    elsewhere = MappingProxyType({})

    # untested: mho900-two-outputs
    switched = ("GEN1", "GEN2")
    generator_is = (
        "The scope's own generator, GI (GEN1) and GII (GEN2) on the rear, also while it"
        " makes a Bode plot:"
    )
    # untested: mho900-answers-in-time
    points_within_s, picture_within_s = 5.0, 10.0
    never_cleared = True  # as on the DHO900S

    def fixed_outputs(self) -> Mapping[str, str]:
        return STAYS_ON

    def panel_stop(self) -> str:
        return (
            "At the scope, end a Bode plot and switch GI and GII off. Their labels at the"
            " bottom of the screen are gray then. If unsure, use the scope's power switch."
            f" {out_by_hand('an MHO934, MHO954 or MHO984', PAIR.without)}."
        )
