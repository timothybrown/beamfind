"""Rigol's DS1000Z oscilloscopes: the DS1054Z, DS1104Z, DS1074Z Plus and DS1104Z Plus. The
DS1074Z-S Plus and DS1104Z-S Plus have a generator too, and a driver of their own. And the
DS1000Z-E ones, the DS1202Z-E and DS1102Z-E, with two channels and an external trigger input.

Nobody on the project owns one. Every command is from Rigol's DS1000Z Programming Guide
of May 2019, PGA19110-1110 (DS1000Z PG). The DS1000Z-E has a guide of its own, of April
2020, PGA27101-1110 (DS1000Z-E PG). What Beamfind sends has the same parameters and replies
there, but for the channels, EXT and the fastest time per division."""

import math
import re
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType

from beamfind.config import UnitConfig
from beamfind.instruments._rigol_scope import SOURCES, SWITCHED, RigolScope
from beamfind.instruments.base import IdentitySequence, OutputState
from beamfind.scope.driver import ScopeCapabilities, ScopeModelRow
from beamfind.scope.uncounted import NOTHING_TO_SEND
from beamfind.scope.with_generator import GeneratorScope
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

# P. 2-14.
PROBES = tuple(float(f"{s}e{p}") for p in range(-2, 3) for s in (1, 2, 5)) + (1000.0,)

# The scope sends USB packets of 64 bytes where the standard wants 512, by the reports of a
# DS1202Z-E's and a DS1054Z's owner. Linux's own driver takes the first one for the whole
# answer and drops the rest. Its header is 12 of those bytes, so an answer to a request for
# 48 fits into one packet, and nothing can get lost behind it.
# untested: ds1000z-usb-reads
MOST_AT_ONCE = 48

# untested: ds1000z-no-answer
# untested: ds1000z-network
ABSENT_NEXT_STEP = (
    f"{NOTHING_TO_SEND} Otherwise check that the scope is on and connected, on a network with"
    " no USB cable plugged in, then call again: that opens a new connection. If it still"
    " doesn't answer, unplug its USB or network cable and plug it in again, and if that"
    " doesn't help, switch it off and on"
)
TRIGGER_OUT = (
    "The Trigger Out connector on the rear. Beamfind doesn't switch it. It can pulse if a"
    " pass/fail test was left running at the panel (DS1000Z PG p. 2-114, DS1000Z-E PG"
    " p. 2-94)."
)


def _row(
    model: str,
    megahertz: int,
    channels: int = 4,
    fastest_s: float = 5e-9,  # p. 2-162
    profile: str = "ds1000z",
    pid: str = "04ce",  # p. 1-4
) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        pid=pid,
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile=profile,
        analog_channels=channels,
        bandwidth_hz=megahertz * 1e6,
        # With one channel on, p. 2-5. Two take half of each, and more a quarter.
        record_lengths=(12_000, 120_000, 1_200_000, 12_000_000, 24_000_000),
        seconds_per_div=(fastest_s, 50.0),
    )


def _e_row(model: str, megahertz: int) -> ScopeModelRow:
    """DS1000Z-E PG pp. II and 2-121. Its p. 1-4 has the DS1000Z's USB ID in an example.
    Nine owners' programs have this one."""
    # untested: ds1000z-e-usb-id
    return _row(model, megahertz, 2, 2e-9, "ds1000ze", "0517")


# P. II, and p. 1-4 for the DS1104Z.
_ROWS = (
    _row("DS1054Z", 50),
    _row("DS1104Z", 100),
    _row("DS1074Z Plus", 70),
    _row("DS1104Z Plus", 100),
    _e_row("DS1202Z-E", 200),
    _e_row("DS1102Z-E", 100),
)
_S_ROWS = (_row("DS1074Z-S Plus", 70), _row("DS1104Z-S Plus", 100))


def _plain(model: str) -> str:
    """The guide doesn't say how *IDN? writes "Plus"."""
    return re.sub("[ -]+", " ", model).upper()


def _simulated(model: str) -> Callable[..., object]:
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.rigol_ds1000z import SimRigolDS1000Z

        return SimRigolDS1000Z(model, serial=unit.instrument_serial, clock=clock)

    return simulator


class RigolDS1000Z(RigolScope):
    model = "rigol_ds1000z"
    # untested: ds1000z-usb-reads
    # untested: ds1000z-network
    reached_by = (Usbtmc(max_request=MOST_AT_ONCE), Vxi11(untried=True))
    models = _ROWS
    vid = "1ab1"  # p. 1-4
    catalog_file = "rigol_ds1000z.json"
    family_label = "Rigol DS1000Z"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: ds1000z-new-recording
    unsure = "how it shows that a recording is new"
    bench_sheet = "scope-ds1000z"
    identity_sequence = IdentitySequence()
    probe_ratios = PROBES
    codes_per_div = levels = 25  # p. 2-228
    sources = SOURCES | {"AC": "line", "EXT": "external"}  # DS1000Z-E PG p. 2-126
    line_source = "AC"
    trigger_types = ("NEDG", "VID", "TIM", "SHOL", "RS232", "IIC", "SPI")  # p. 2-163
    acquisitions = MappingProxyType(
        {"NORM": "sample", "AVER": "average", "PEAK": "peak", "HRES": "high_resolution"}
    )
    sent_acquisitions = MappingProxyType(
        {"sample": "NORMal", "peak": "PEAK", "high_resolution": "HRESolution"}
    )
    # untested: ds1000z-screen-only
    screen_points = 1200
    rails = (
        0 - 128,
        255 - 128,
    )  # the bottom of the screen's range and its top, p. 2-229
    point_format = ("BYTE", 0)
    # In colour, not inverted (p. 2-63).
    picture = MappingProxyType({"colour": True, "inverted": False, "format": "PNG"})
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DS1000Z, since nobody has seen"
        " what one does there"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        # At 1X, p. 2-11. From 500 mV a division up it's 100 V.
        offset_ranges=((math.nextafter(0.5, 0), 2.0), (math.inf, 100.0)),
        average_counts=tuple(2**n for n in range(1, 11)),
        bw_limits=("20mhz", "full"),
        record_divisions=12,
    )

    simulator = _simulated("DS1054Z")

    # Who it is

    elsewhere = MappingProxyType(
        {_plain(row.idn_model): "rigol_ds1000z_s" for row in _S_ROWS}
    )
    name_of = staticmethod(_plain)

    @classmethod
    def row_for(cls, maker: str, model: str) -> ScopeModelRow | None:
        for row in cls.models:
            if _plain(row.idn_model) == _plain(model):
                return super().row_for(maker, row.idn_model)
        return None

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        if _plain(model) == "DS1074Z":
            return f"{said}: Rigol's programming guide has it only as a DS1074Z Plus"
        if _plain(model).startswith("MSO1"):
            return (
                f"{said}: Rigol's programming guide for the DS1000Z doesn't name it, and"
                " this driver knows no digital channels"
            )
        return said

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """An owner's DS1202Z-E gave this question no answer once it had ignored a setting,
        and a lost answer costs the connection. What was set is read back anyway."""
        # untested: ds1000z-e-errors
        assert ctx.unit.identity is not None
        if ctx.unit.identity.row.profile == "ds1000ze":
            return []
        return super().read_errors(ctx)

    def outputs_inventory(self) -> list[str]:
        return [TRIGGER_OUT]


class RigolDS1000ZS(GeneratorScope, RigolDS1000Z):
    """The models with a generator, which has two outputs (DS1000Z PG p. 2-135)."""

    model = "rigol_ds1000z_s"
    models = _S_ROWS
    family_label = "Rigol DS1000Z-S Plus"
    identity_sequence = IdentitySequence()
    simulator = _simulated("DS1104Z-S Plus")
    elsewhere = MappingProxyType(
        {_plain(row.idn_model): "rigol_ds1000z" for row in _ROWS}
    )

    switched = ("GEN1", "GEN2")
    generator_is = "The scope's own generator, with two outputs:"
    # untested: ds1000z-answers-in-time
    points_within_s, picture_within_s = 5.0, 10.0
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DS1000Z but a stop's last resort,"
        " since nobody has seen what one does there"
    )

    # untested: ds1000z-generator
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """P. 2-136."""
        return (
            self._word(ctx, "generator.output", SWITCHED, int(channel[3:])) or "unknown"
        )

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("generator.output", {"n": int(channel[3:]), "state": "OFF"})

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Trigger Out": TRIGGER_OUT}

    def panel_stop(self) -> str:
        return (
            "At the scope, switch both outputs of its generator off. If unsure, use the"
            " scope's power switch."
        )
