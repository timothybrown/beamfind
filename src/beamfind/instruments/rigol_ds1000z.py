"""Rigol's DS1000Z oscilloscopes: the DS1054Z, DS1104Z, DS1074Z Plus and DS1104Z Plus. The
DS1074Z-S Plus and DS1104Z-S Plus have a generator too, and a driver of their own.

Nobody on the project owns one. Every command is from Rigol's DS1000Z Programming Guide
of May 2019, PGA19110-1110 (DS1000Z PG)."""

import math
import re
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType

from beamfind.config import UnitConfig
from beamfind.instruments._rigol_scope import SOURCES, RigolScope
from beamfind.instruments.base import IdentitySequence
from beamfind.scope.driver import ScopeCapabilities, ScopeModelRow
from beamfind.scope.uncounted import NOTHING_TO_SEND
from beamfind.transports.open import Usbtmc

# P. 2-14.
PROBES = tuple(float(f"{s}e{p}") for p in range(-2, 3) for s in (1, 2, 5)) + (1000.0,)

# untested: ds1000z-no-answer
ABSENT_NEXT_STEP = (
    f"{NOTHING_TO_SEND} Otherwise check that the scope is on and connected, then call"
    " again: that opens a new connection. If it still doesn't answer, unplug its USB cable and plug it in again,"
    " and if that doesn't help, switch it off and on"
)
TRIGGER_OUT = (
    "The Trigger Out connector on the rear. Beamfind doesn't switch it. It can pulse if a"
    " pass/fail test was left running at the panel (DS1000Z PG p. 2-114)."
)
# untested: ds1000z-generator
GENERATOR = (
    "The scope's own generator, with two outputs. Beamfind doesn't read whether they're"
    " on, and doesn't switch them off: do that at the scope's panel."
)


def _row(model: str, megahertz: int) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        pid="04ce",  # p. 1-4
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile="ds1000z",
        analog_channels=4,
        bandwidth_hz=megahertz * 1e6,
        # With one channel on, p. 2-5. Two take half of each, and more a quarter.
        record_lengths=(12_000, 120_000, 1_200_000, 12_000_000, 24_000_000),
        seconds_per_div=(5e-9, 50.0),  # p. 2-162
    )


# P. II, and p. 1-4 for the DS1104Z.
_ROWS = (
    _row("DS1054Z", 50),
    _row("DS1104Z", 100),
    _row("DS1074Z Plus", 70),
    _row("DS1104Z Plus", 100),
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
    reached_by = (Usbtmc(),)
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
    sources = SOURCES | {"AC": "line"}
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

    def outputs_inventory(self) -> list[str]:
        return [TRIGGER_OUT]


class RigolDS1000ZS(RigolDS1000Z):
    """The models with a generator, which is only named: none of its commands goes out."""

    model = "rigol_ds1000z_s"
    models = _S_ROWS
    family_label = "Rigol DS1000Z-S Plus"
    identity_sequence = IdentitySequence()
    simulator = _simulated("DS1104Z-S Plus")
    elsewhere = MappingProxyType(
        {_plain(row.idn_model): "rigol_ds1000z" for row in _ROWS}
    )

    def outputs_inventory(self) -> list[str]:
        return [GENERATOR, *super().outputs_inventory()]

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Generator": GENERATOR}
