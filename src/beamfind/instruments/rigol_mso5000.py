"""Rigol's MSO5000 oscilloscopes: the MSO5072, 5074, 5102, 5104, 5204 and 5354.

Nobody on the project owns one. Every command is from Rigol's MSO5000 Programming Guide
PGA25105-1110 (MSO PG), and what owners have published is marked as theirs. UG is the
MSO5000 User Guide, UGA25103-1110.

It reads the 1000 points of the screen, at one byte each. The generator with two outputs is
an option, and so are channels 3 and 4 of a two-channel model. An owner's scope of another
Rigol family hung when it was asked for its options, so the user says whether it has a
generator, by the driver's name."""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType

from beamfind.config import UnitConfig
from beamfind.instruments._rigol_scope import (
    ABSENT_NEXT_STEP,
    SOURCES,
    RigolScope,
    WithBodePlot,
)
from beamfind.instruments.base import Identity, IdentitySequence, OptionPair
from beamfind.scope.bitmap import png_of
from beamfind.scope.driver import ScopeCapabilities, ScopeModelRow
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

# P. 2-4. The longer ones only with fewer channels on, and the last by an option.
_DEPTHS = {1000: "1K", 10_000: "10K", 100_000: "100K", 1_000_000: "1M"}
_DEPTHS |= {10_000_000: "10M", 25_000_000: "25M", 50_000_000: "50M"}
_DEPTHS |= {100_000_000: "100M", 200_000_000: "200M"}
MIDDLE = 128  # the points' reference, p. 2-249
# An owner's program reads that much at once from an MSO5000 through Linux's own driver, and
# warns that the scope can crash at another size.
# untested: mso5000-usb-reads
MOST_AT_ONCE = 4096

# untested: mso5000-no-generator-option
PAIR = OptionPair(
    without="rigol_mso5000",
    with_it="rigol_mso5000_s",
    ask=(
        "Does the scope have the built-in generator, which is its option AWG or BND? It's"
        " in the scope's Option list (Utility > System > Help), and a trial counts. Don't"
        " let anybody press GI or GII to find out: that switches an output on."
    ),
)
NOT_MANAGED = (
    "GI and GII, the outputs of the scope's own generator, if it has that option. Beamfind"
    f" neither reads nor switches them, nor a Bode plot, with this driver. {PAIR.with_it}"
    " does."
)
TRIG_OUT = (
    "The TRIG OUT connector on the rear. Beamfind doesn't switch it. It can pulse at each"
    " trigger, or if a pass/fail test was left running at the panel (MSO5000 PG p. 2-163)."
)
PROBE_SIGNAL = "The test signal for probes, on the front: a square wave. Beamfind can't switch it off."
STAYS_ON = {"Probe test signal": PROBE_SIGNAL, "TRIG OUT": TRIG_OUT}


def _row(model: str, megahertz: int, fastest_s: float = 5e-9) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        # untested: mso5000-usb-id
        pid="0515",  # owners' programs. The guides' examples have 0514 and 3514
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile="mso5000",
        analog_channels=int(model[-1]),
        bandwidth_hz=megahertz * 1e6,
        record_lengths=tuple(_DEPTHS),
        seconds_per_div=(fastest_s, 1000.0),  # p. 2-173
    )


def _simulated(model: str) -> Callable[..., object]:
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.rigol_mso5000 import SimRigolMSO5000

        return SimRigolMSO5000(model, serial=unit.instrument_serial, clock=clock)

    return simulator


class RigolMSO5000(RigolScope):
    model = PAIR.without
    option_pair = PAIR
    # untested: mso5000-usb-reads
    # untested: mso5000-network
    reached_by = (Usbtmc(max_request=MOST_AT_ONCE), Vxi11(untried=True))
    models = (
        _row("MSO5072", 70),
        _row("MSO5074", 70),
        _row("MSO5102", 100),
        _row("MSO5104", 100),
        _row("MSO5204", 200, 2e-9),
        _row("MSO5354", 350, 1e-9),
    )
    vid = "1ab1"
    catalog_file = "rigol_mso5000.json"
    family_label = "Rigol MSO5000"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: mso5000-new-recording
    unsure = "whether a recording that it calls new always is"
    bench_sheet = "scope-mso5000"
    identity_sequence = IdentitySequence()
    probe_ratios = (*(float(f"{s}e{p}") for p in range(-4, 5) for s in (1, 2, 5)),)
    codes_per_div = levels = 25  # p. 2-248
    # An owner's ignored a record length and an acquisition mode while it was stopped, and
    # another's the scale and offset of a channel that was off, all without an error.
    # untested: mso5000-stopped-settings
    # untested: mso5000-hidden-channel
    runs_for_settings = shows_first = True
    # It can go into roll by itself (UG p. 4-4), and an owner's gave a number in AUTO.
    rolls_by_itself = auto_reads_as_a_number = True
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an MSO5000 but a stop's last"
        " resort, since nobody has seen what one does there"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        # At 1X, p. 2-48.
        offset_ranges=((0.0505, 1.0), (0.2625, 30.0), (math.inf, 100.0)),
        average_counts=tuple(2**n for n in range(1, 17)),
        bw_limits=("20mhz", "100mhz", "200mhz", "full"),
        record_divisions=10,
        holdoff_s=(8e-9, 10.0),
    )

    # What RigolScope asks for
    # untested: mso5000-roll
    sources = SOURCES | {"ACL": "line"}
    line_source = "ACLine"
    trigger_types = (
        *("VID", "TIM", "SET", "NEDG", "RS232", "IIC", "SPI", "CAN", "CANF"),
        *("FLEX", "LIN", "IIS", "M1553"),
    )
    acquisitions = MappingProxyType(
        {"NORM": "sample", "AVER": "average", "PEAK": "peak", "HRES": "high_resolution"}
    )
    sent_acquisitions = MappingProxyType(
        {"sample": "NORMal", "peak": "PEAK", "high_resolution": "HRESolution"}
    )
    depths = MappingProxyType(_DEPTHS)
    screen_points = 1000
    rails = (0 - MIDDLE, 255 - MIDDLE)
    point_format = ("BYTE", 0)
    counts_apart = True
    picture = MappingProxyType({})

    simulator = _simulated("MSO5074")

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Generator": NOT_MANAGED} | STAYS_ON

    def outputs_inventory(self) -> list[str]:
        return [*self.fixed_outputs().values()]

    # An MSO5072 or MSO5102 can have got two more channels (p. 2-168).
    # untested: mso5000-four-channels
    channels_known = _has_four = False

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        identity = ctx.unit.identity
        assert identity is not None
        if identity.row.idn_model.endswith("2"):
            self._has_four = self._whole(ctx, "system.channels") == 4
            ctx.unit.identity = self._with_channels(identity)
        self.channels_known = True

    def check_identity(self, reply: str) -> Identity:
        return self._with_channels(super().check_identity(reply))

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        """Setup takes the channels that the name stands for."""
        return super().found_identity(reply)

    def _with_channels(self, identity: Identity) -> Identity:
        n = 4 if self._has_four else int(identity.row.idn_model[-1])
        return replace(identity, row=replace(identity.row, analog_channels=n))

    def _position(self, ctx: SequenceContext) -> None:
        """The guide has no question for it."""

    def single(self, ctx: SequenceContext) -> None:
        self.single_in_normal(ctx)

    # The screen's points

    # untested: mso5000-step
    def _step_fits(self, step: float, by_scale: float, ch: str) -> bool:
        """The scope goes by the scale that it really has, not by the one it shows
        (p. 2-248), and no guide says how far apart they can be."""
        if step > 0 and not math.isclose(step, by_scale, rel_tol=0.15):
            self.doubt(
                f"{ch}'s points come in steps of {step:g}, and its scale would give"
                f" {by_scale:g}. Compare its volts with the scope's screen."
            )
        return step > 0

    def _doubt(
        self, ctx: SequenceContext, n: int, scale: float, preamble: list[float]
    ) -> str | None:
        if preamble[9] != MIDDLE:
            return f"its reference is {preamble[9]:g}, not the guide's {MIDDLE}"
        return None

    # untested: mso5000-picture
    def _as_png(self, picture: bytes) -> bytes:
        """It has only a BMP (p. 2-72)."""
        try:
            return png_of(picture)
        except ValueError:
            return b""  # which reads as broken


class RigolMSO5000S(WithBodePlot, RigolMSO5000):
    """The same scopes with the generator option (p. 2-148). A Bode plot sweeps its first
    output (pp. 2-7 and 2-8)."""

    model = PAIR.with_it
    family_label = "Rigol MSO5000 (AWG)"
    identity_sequence = IdentitySequence()

    # untested: mso5000-bode
    switched = ("GEN1", "GEN2")
    generator_is = (
        "The scope's own generator, GI (GEN1) and GII (GEN2) on the front, also while it"
        " makes a Bode plot:"
    )
    # untested: mso5000-answers-in-time
    points_within_s, picture_within_s = 5.0, 10.0

    def fixed_outputs(self) -> Mapping[str, str]:
        return STAYS_ON

    def panel_stop(self) -> str:
        return (
            "At the scope, end a Bode plot and switch GI and GII off. Each key turns its"
            " output on or off, so look at their labels at the bottom of the screen. If"
            " unsure, use the scope's power switch. If this scope has no generator option,"
            " it may never answer this driver's questions: change its entry to"
            f" {PAIR.without}."
        )
