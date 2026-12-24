"""The Rigol DP800 family on the supply class, over its simulated supply."""

from functools import partial

import pytest

from beamfind.instruments._rigol_dp import RigolDP800
from beamfind.sim.rigol_dp800 import SimRigolDP800
from tests.supply.conformance import CHECKS, Adapter, run_conformance

pytestmark = pytest.mark.anyio

BENCH = """
[units.psu]
driver = "rigol_dp800"
usb_serial = "A1"
instrument_serial = "1234567"
wiring_date = 2026-12-24
unconfirmed = true

[units.psu.limits]
CH1 = { volts = "none", amps = 2 }
CH2 = { volts = 12.005, amps = 2 }
CH3 = { volts = 5, amps = 3 }

[units.psu.wiring]
CH1 = "nothing"
"""

ADAPTER = Adapter(
    family=RigolDP800,
    make_sim=partial(SimRigolDP800, "DP832A"),
    another_model=partial(SimRigolDP800, "DP821"),
    not_supported=partial(SimRigolDP800, "DP831A"),
    bench=BENCH,
    identify="*IDN?",
    connected=("*OPT?", ":SYSTem:POWEron?"),
    state=":OUTPut? {ch}",
    off=":OUTPut {ch},OFF",
    volts=":SOURce{n}:VOLTage",
    amps=":SOURce{n}:CURRent",
    measure=":MEASure:ALL? {ch}",
    regulation=":OUTPut:CVCC? {ch}",
    errors=":SYSTem:ERRor?",
    local=":SYSTem:LOCal",
    key=SimRigolDP800.panel_output_key,
    is_remote=lambda sim: sim.remote,
)


@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path, monkeypatch):
    await run_conformance(
        ADAPTER, tmp_path=tmp_path, monkeypatch=monkeypatch, only=check
    )
