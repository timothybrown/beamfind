"""The simulated HP 66xx supply, against its guides and the guesses made where they're
silent (``SIM_ASSUMPTIONS``)."""

import pytest
from conftest import FakeClock, sim_assumptions

from beamfind.sim.hp66xx import SimHP66xx
from tests.catalog.test_hp66xx_catalog import said

SIM_ASSUMPTIONS = sim_assumptions("hp66xx")
STATE = "OUTP?", "STAT:OPER:COND?", "STAT:QUES:COND?"


def state(sim):
    """The switch, how it regulates and what's wrong, as the supply says."""
    return " ".join(said(sim, text) for text in STATE)


@pytest.mark.parametrize(
    ("sides", "tripped", "off", "cleared"),
    [
        ({}, "1 +0 +2", "0 +0 +2", "1 +1024 +0"),
        ({"clear_restores": False}, "1 +0 +2", "0 +0 +2", "0 +0 +0"),
        ({"trip_reads_on": False}, "0 +0 +2", "0 +0 +2", "1 +1024 +0"),
    ],
)
def test_a_trip_takes_the_power_and_a_clear_can_give_it_back(
    sides, tripped, off, cleared
):
    sim = SimHP66xx(clock=FakeClock().monotonic)
    vars(sim).update(sides)
    sim.connect(ohms=2)
    for text in ("VOLT 5", "CURR 1", "OUTP ON"):
        said(sim, text)
    assert state(sim) == "1 +1024 +0" and said(sim, "MEAS:VOLT?") == "+2.00000E+0"
    said(sim, "CURR:PROT:STAT ON")
    assert state(sim) == tripped and sim.measured() == (0.0, 0.0, 0)
    said(sim, "OUTP OFF")
    assert state(sim) == off
    said(sim, "CURR:PROT:STAT OFF")
    sim.panel_clear()
    assert state(sim) == cleared


def test_a_battery_is_drained_and_shorted_and_the_older_language_wakes_up_on():
    sim = SimHP66xx(clock=FakeClock().monotonic)
    sim.connect(held=12)
    for text in ("VOLT 5", "CURR 1"):
        said(sim, text)
    assert state(sim) == "0 +0 +0" and said(sim, "MEAS:VOLT?") == "+1.20000E+1"
    said(sim, "OUTP ON")
    assert state(sim) == "1 +2048 +0" and said(sim, "MEAS:CURR?") == "-1.00000E+0"
    said(sim, "OUTP OFF")
    assert not sim.harmed
    said(sim, "VOLT:PROT 10")
    assert sim.harmed and state(sim) == "0 +0 +1"
    # What it wakes up as.
    sim.power_cycle()
    assert state(sim) == "0 +0 +0" and said(sim, "VOLT:PROT?") == "+2.20000E+1"
    sim.poweron, sim.saved.output = "RCL0", True
    sim.power_cycle()
    assert sim.now.live
    sim.language = "COMP"
    sim.power_cycle()
    said(sim, "OUTP OFF")
    assert sim.now.live and said(sim, "*IDN?") is None
