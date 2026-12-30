"""Rigol's DHO800 and DHO900 oscilloscopes: the DHO802, 804, 812, 814, 824, 914 and 924. The
DHO914S and DHO924S have a generator too, and a driver of their own.

Nobody on the project owns one. Every command is from Rigol's DHO800/DHO900 Programming
Guide PGA39106-1110 (DHO PG), and what owners have published is marked as theirs. Only the
Chinese edition of April 2025 has the DHO824 (its pp. 2, 17 and 18). Each command here has
the same parameters and replies in it, on other pages.

It reads the 1000 points of the screen and never the scope's memory, which came under
another channel's name for one owner. No measurement of the scope's own is asked for:
one froze an owner's scope until it was switched off."""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType

from beamfind.config import UnitConfig
from beamfind.instruments._rigol_scope import (
    NUMBER,
    SOURCES,
    SWEEPS,
    SWITCH,
    SWITCHED,
    RigolScope,
)
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.scope.driver import ScopeCapabilities, ScopeModelRow
from beamfind.scope.types import TriggerSettings
from beamfind.scope.uncounted import NOTHING_TO_SEND, ScopeDetails
from beamfind.scope.with_generator import GeneratorScope
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

# P. 20. The scope takes the longer ones only with fewer channels on, and the last only a
# DHO824 or DHO900. An owner's refused 5000000 and took 5M.
_DEPTHS = {1000: "1000", 10_000: "10000", 100_000: "100000", 1_000_000: "1M"}
_DEPTHS |= {5_000_000: "5M", 10_000_000: "10M", 25_000_000: "25M", 50_000_000: "50M"}
ROLLS_FROM_S = 0.05  # a division, p. 297
LEVELS = 7500  # codes a division, p. 410
SCREEN_CODES = 4 * LEVELS  # from its middle to its edge
# An owner's scope began a Single again when it came less than this after a setting.
# untested: dho800-waits
SETTLES_S = 1.5
# Asked for more than 24,564 bytes at once, an owner's scope lost its USB link until it was
# plugged in again. The same owner's program asks for this many.
# untested: dho800-usb-reads
MOST_AT_ONCE = 16_384

# untested: dho800-normal-mode
SET_TO_NORMAL = (
    "The scope's trigger mode was auto, in which a single recording can end without a"
    " trigger. Beamfind set it to normal."
)
ABSENT_NEXT_STEP = (
    f"{NOTHING_TO_SEND} Otherwise check that the scope is on and connected, then call"
    " again: that opens a new connection. If it still doesn't answer, unplug its USB or"
    " network cable and plug it in again, and if that doesn't help, switch it off and on"
)
PROBE_SIGNAL = "The test signal for probes, on the front: a square wave. Beamfind can't switch it off."
AUX_OUT = (
    "The AUX OUT connector on the rear. Beamfind doesn't switch it. It can pulse at each"
    " trigger, or if a pass/fail test was left running at the panel (DHO800 PG p. 267)."
)


def _row(model: str, channels: int, megahertz: int) -> ScopeModelRow:
    lengths = tuple(_DEPTHS)
    return ScopeModelRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        # untested: dho800-dho900-usb-id
        pid="044d",  # owners' programs. The guide has none
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile="dho800",
        analog_channels=channels,
        bandwidth_hz=megahertz * 1e6,
        record_lengths=lengths if megahertz > 100 else lengths[:-1],
        # The DHO800's data sheet, which doesn't have the DHO824. The DHO900's isn't here.
        # untested: dho824
        seconds_per_div=(5e-9, 500.0),
    )


# P. 2.
_ROWS = (
    _row("DHO802", 2, 70),
    _row("DHO804", 4, 70),
    _row("DHO812", 2, 100),
    _row("DHO814", 4, 100),
    _row("DHO824", 4, 200),
    _row("DHO914", 4, 125),
    _row("DHO924", 4, 250),
)
_S_ROWS = (_row("DHO914S", 4, 125), _row("DHO924S", 4, 250))


def _simulated(model: str) -> Callable[..., object]:
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.rigol_dho800 import SimRigolDHO800

        return SimRigolDHO800(model, serial=unit.instrument_serial, clock=clock)

    return simulator


class RigolDHO800(RigolScope):
    model = "rigol_dho800"
    # untested: dho800-usb-reads
    # untested: dho800-network
    reached_by = (Usbtmc(max_request=MOST_AT_ONCE), Vxi11(untried=True))
    models = _ROWS
    vid = "1ab1"
    catalog_file = "rigol_dho800.json"
    family_label = "Rigol DHO800/DHO900"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: dho800-new-recording
    # untested: dho800-usb-reads
    unsure = "whether a recording that it calls new always is, and how well it holds up over USB"
    bench_sheet = "scope-dho800"
    identity_sequence = IdentitySequence()
    # P. 76.
    probe_ratios = (
        *(float(f"{s}e{p}") for p in range(-3, 4) for s in (1, 2, 5)),
        1e4, 2e4, 5e4,
    )  # fmt: skip
    # How near a setting has to read back. The scope's own grid isn't known.
    # untested: dho800-read-back
    codes_per_div = 50
    # untested: dho800-read-back
    # untested: dho800-stopped-time
    rolls_by_itself = auto_reads_as_a_number = stopped_keeps_its_time = True
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DHO800 or DHO900, since an"
        " owner's lost its next answer after a clear"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        # At 1X, p. 74.
        offset_ranges=(
            (math.nextafter(5e-4, 0), 0.5),
            (0.065, 1.0),
            (0.26, 8.0),
            (2.65, 20.0),
            (math.inf, 100.0),
        ),
        average_counts=tuple(2**n for n in range(1, 17)),
        bw_limits=("20mhz", "full"),
        record_divisions=10,
        holdoff_s=(8e-9, 10.0),
    )

    # What RigolScope asks for
    sources = SOURCES | {"EXT": "external"}
    trigger_types = ("VID", "TIM", "SET", "NEDG", "RS232", "IIC", "SPI", "CAN", "LIN")
    acquisitions = MappingProxyType(
        {"NORM": "sample", "AVER": "average", "PEAK": "peak", "ULTR": "ultra"}
    )
    sent_acquisitions = MappingProxyType({"sample": "NORMal", "peak": "PEAK"})
    bytes_a_point = 2
    # untested: dho800-screen-only
    screen_points = 1000
    levels = LEVELS
    # An owner found that what's cut off reads as the first or the last code. The scope's
    # 12 bits may be at the left end of 16, and then the last one is 15 lower.
    # untested: dho800-clipped
    rails = (-32768, 32767 - 15)
    point_format = ("WORD", 1)
    counts_apart = True
    picture = MappingProxyType({"format": "PNG"})

    simulator = _simulated("DHO804")
    elsewhere = MappingProxyType({row.idn_model: "rigol_dho800_s" for row in _S_ROWS})

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        if maker.upper().startswith("NK"):
            return f"{said}: this firmware isn't Rigol's own, and may answer otherwise"
        return said

    # Time

    def _time_mode(self, ctx: SequenceContext) -> str | None:
        """In XY the mode still reads MAIN (p. 293). It may read so while the scope rolls,
        too, which it does by itself from some time per division on, if that's allowed
        (p. 297)."""
        mode = super()._time_mode(ctx)
        if mode != "yt":
            return mode
        # untested: dho800-roll
        xy = self._word(ctx, "timebase.xy", SWITCH)
        may_roll = self._word(ctx, "timebase.roll", SWITCH)
        scale_s = self._above_0(ctx, "timebase.scale")
        if None in (xy, may_roll, scale_s):
            return None
        rolls = may_roll and scale_s >= ROLLS_FROM_S * (1 - 1e-6)
        return "xy" if xy else "roll" if rolls else "yt"

    def _points_in(self, reply: str) -> int | None:
        """The depth comes as 1.000E+6 (p. 21)."""
        points = float(reply) if NUMBER.fullmatch(reply) else 0.0
        return int(points) if points >= 1 and points.is_integer() else None

    def _depth_word(self, length: int | str) -> str:
        if length != "auto" and length not in _DEPTHS:
            raise ToolError(
                f"the scope has no record_length {length}. It has"
                f" {', '.join(map(str, _DEPTHS))}, the longest with fewer channels on",
                unit=self.unit.name,
            )
        return _DEPTHS.get(length, "AUTO")

    # Trigger and acquisition

    def _has_level(self, source: str | None) -> bool:
        """The external input and the digital lines have one, too (p. 307)."""
        return source not in (None, "line")

    def _position(self, ctx: SequenceContext) -> None:
        """Not asked for: the guide doesn't say what it means (p. 304)."""

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        found = super().scope_details(ctx, trigger)
        kind = self._word(ctx, "acquire.type", self.acquisitions)
        if kind != "ultra":
            return found
        other = "its UltraAcquire mode is on, which splits the memory"
        return replace(found, other_mode=other)

    def single(self, ctx: SequenceContext) -> None:
        """An owner's scope ended a Single in AUTO without a trigger. Another's began it
        again when a setting had just been sent."""
        # untested: dho800-normal-mode
        mode = self._word(ctx, "trigger.sweep", SWEEPS)
        if mode != "normal":  # after a Single it may be back at what it was before
            ctx.send("trigger.sweep", {"sweep": "NORMal"})
        if mode == "auto":
            ctx.note(SET_TO_NORMAL)
        # untested: dho800-waits
        self.sleep(SETTLES_S)
        if mode != "normal" and self._word(ctx, "trigger.sweep", SWEEPS) != "normal":
            raise ToolError(
                "the scope didn't take the normal trigger mode, and in another one a single"
                " recording can end without a trigger",
                unit=self.unit.name,
                next_step="set the trigger mode to normal at the scope, then try again",
            )
        super().single(ctx)

    # The screen's points

    def _doubt(
        self, ctx: SequenceContext, n: int, scale: float, preamble: list[float]
    ) -> str | None:
        """The guide says neither which byte comes first nor what the reference is. Owners
        found the low one, and 32768. With another order or a sign it would be elsewhere."""
        step, origin, reference = preamble[7:]
        # untested: dho800-byte-order
        if not SCREEN_CODES <= reference <= 65535 - SCREEN_CODES:
            return (
                f"its reference, {reference:g}, isn't that of two bytes with the low one"
                " first, so its volts would be a guess"
            )
        # A second shift, which the panel has too (p. 79), may be in the origin.
        offset = self._real(ctx, "channel.offset", n)
        near = offset is not None and abs(origin * step - offset) <= 0.01 * (
            abs(offset) + scale
        )
        return None if near else f"its numbers don't fit its offset ({origin:g} steps)"

    def outputs_inventory(self) -> list[str]:
        return [PROBE_SIGNAL, AUX_OUT]


class RigolDHO800S(GeneratorScope, RigolDHO800):
    """The models with a generator. A Bode plot sweeps it too, with a switch of its own (DHO
    PG pp. 64 and 65). The guide doesn't say whether the output's OFF ends that, nor what
    the output's switch reads meanwhile. So each stop ends both, and off means that both
    read off."""

    model = "rigol_dho800_s"
    models = _S_ROWS
    family_label = "Rigol DHO900S"
    identity_sequence = IdentitySequence()
    simulator = _simulated("DHO924S")
    elsewhere = MappingProxyType({row.idn_model: "rigol_dho800" for row in _ROWS})

    switched = ("GEN1",)
    generator_is = (
        "The scope's own generator, on the AFG OUT connector on the rear, also while it"
        " makes a Bode plot:"
    )
    # untested: dho800-answers-in-time
    points_within_s, picture_within_s = 5.0, 10.0
    never_cleared = True  # an owner's lost its next answer after a clear
    _sweep_unread = False

    # untested: dho800-generator
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """Pp. 65 and 275. The Bode plot first: one that ends between the two questions may
        have put the output on again."""
        entries = ("bode.run", "generator.output")
        both = {self._word(ctx, entry, SWITCHED) for entry in entries}
        self._sweep_unread = None in both
        if "on" in both:
            return "on"
        return "off" if both == {"off"} else "unknown"

    def unknown_because(self, channel: str) -> str | None:
        if not self._sweep_unread:
            return None
        return (
            "The scope gave no clear answer about its generator's output or its Bode plot,"
            " which uses it too. Look at both at the scope."
        )

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        """The output's comes last, in case the end of a Bode plot puts back what was
        before it."""
        ctx.send("bode.run", {"state": "OFF"})
        ctx.send("generator.output", {"state": "OFF"})

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Probe test signal": PROBE_SIGNAL, "AUX OUT": AUX_OUT}

    def panel_stop(self) -> str:
        return (
            "At the scope, end a Bode plot and switch its generator's output off. If"
            " unsure, use the scope's power switch."
        )
