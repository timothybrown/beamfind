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


def test_firmware_comes_from_fv():
    parse = OwonOELFamily.parse_firmware
    assert parse("FV:V1.5.0") == "V1.5.0"
    for bad in ("V1.5.0", "FV:", "FV: V1.5.0", "fv:V1.5.0"):
        assert parse(bad) is None


def test_the_rows_and_their_ratings():
    # Compact user manual pp. 3, 37–38 and OEL85 user manual pp. 3, 47–54.
    rows = {row.idn_model: row for row in OwonOELFamily.models}
    assert len(rows) == 21
    for volts in (150, 300, 600):
        for amps in (15, 20, 30):
            row = rows[f"OEL{volts // 10}{amps}"]
            assert (row.volts, row.amps, row.watts) == (
                volts,
                amps,
                150 if amps == 15 else 300,
            )
            assert row.profile == "compact"
            assert row.ohms_range == (0.05, 7500)
            assert row.amps_step == row.volts_step == row.watts_step == 0.001
            assert row.ohms_step == 0.01
    for i, (amps, watts) in enumerate(((20, 200), (40, 400), (40, 500), (80, 1000)), 1):
        for suffix, volts in (("", 150), ("B", 300), ("C", 600)):
            row = rows[f"OEL851{i}{suffix}"]
            assert (row.volts, row.amps, row.watts) == (volts, amps, watts)
            assert row.profile == "oel85" and row.ohms_range is None
            assert (
                row.amps_step
                is row.volts_step
                is row.watts_step
                is row.ohms_step
                is None
            )
    assert [row.idn_model for row in rows.values() if row.name_seen] == ["OEL1520"]
