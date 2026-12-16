"""A new Single on the simulated Tek, through MCP and the instrument worker."""

from conftest import FakeClock
from scope.conformance import SERIAL

from beamfind.sim.tek_mso2000 import SimMSO2000


def test_mode_change_does_not_show_armed_below_roll():
    clock = FakeClock()
    sim = SimMSO2000(clock=clock.monotonic, serial=SERIAL)
    sim.trigger_source = "CH4"
    sim.time_scale = 0.001
    sim.trigger_mode = "NORM"
    sim.press_single()
    clock.sleep(2)
    assert sim.trigger_state == "READY"
    sim.turn("TRIGger:A:MODe", "AUTO")
    clock.sleep(1.41)
    assert sim.trigger_state != "ARMED"
