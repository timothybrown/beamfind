"""The OEL1520's adapter for the load class's checks."""

import pytest

from beamfind.instruments.owon_oel import OwonOELFamily
from beamfind.sim.owon_oel import SimOwonOEL
from tests.load.conformance import CHECKS, Adapter, run_conformance

# The adapter's bench file entry.
LOAD = """[units.load]
driver = "owon_oel"
usb_port = "1-2"
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21

[units.load.limits.INPUT]
volts = 30
amps = 2
watts = "none"

[units.load.wiring]
INPUT = "supply CH1"
"""

ADAPTER = Adapter(
    family=OwonOELFamily,
    make_sim=SimOwonOEL,
    bench=LOAD,
    identify="*IDN?",
    remote="SYST:REM",
    local="SYST:LOC",
    input="INP?",
    off="INP 0",
    measure="MEAS:ALL:INFO?",
    on_reply=b"ON\n",
    off_reply=b"OFF\n",
    local_reply=b"\n",
    not_off=(b"0\n", b"1\n", b"off\n", b"OFF OFF\n", b"ERR\n", b"\xff\n"),
    spoiled=b"CH1 Output_Fault_Code 8OFF\n",
    never_replies=(
        b"ERR\n",
        b"CH1 Output_Fault_Code 8",
        b"CH1 Output_Fault_Code 8\n",
    ),
    setting=("current", {"amps": 0.5}),
    setting_wire="CURR 0.5",
    query="FUNC?",
    on_off=lambda sim: sim.panel_on_off(),
    take_panel=lambda sim: sim.panel_shift_on_off(),
    restart=lambda sim: sim.power_cycle(),
    switch_off=lambda sim: sim.switch_off(),
    switch_on=lambda sim: sim.switch_on(),
    lose_reply=lambda sim: sim.lose_next_reply(),
    is_remote=lambda sim: sim.remote,
    panel_stop=(
        "If the lock icon shows, press SHIFT, then On/Off. Then press On/Off once if"
        " the screen shows ON. If unsure, disconnect the source."
    ),
    other_model=lambda sim: setattr(sim, "model", "OEL8512"),
    other_stop=(
        "Hold LOCK until the panel unlocks. Then press On/Off once if the screen shows"
        " ON. If unsure, disconnect the source."
    ),
    clear="a wait for quiet on the load's serial port",
)


def test_the_family_says_what_taking_control_does_to_its_panel():
    said = OwonOELFamily.instructions_paragraph
    assert "returns the panel to its home screen and cancels an edit" in said


@pytest.mark.anyio
@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path):
    await run_conformance(ADAPTER, tmp_path=tmp_path, only=check)
