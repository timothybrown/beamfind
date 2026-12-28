"""The simulated OWON SPE, against OWON's manuals, what owners have reported, and the guesses
made where nobody says (``SIM_ASSUMPTIONS``)."""

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.korad_ka import NOTHING, SHORT, Load
from beamfind.sim.owon_spe import Sides, SimOwonSPE
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.serial import LineFraming, LineSettings

LINE = LineSettings(115200, 8, "none", 1, "none", LineFraming(b"\n", (), None))
LOADS = {
    "nothing": NOTHING,
    "short": SHORT,
    "battery": Load(0.5, 12),
    "10-ohms": Load(10),
}
ON = "VOLT_5 CURR_1 OUTP_ON wait/3"
OFF_SIDE, DIGITS = {"after_trip": "off"}, {"switch_says": "digits", "between": " "}


def play(steps, **sides):
    """Commands, with _ for a space and /s for what follows in s seconds in place of 0.4, and
    what a person does. The supply, and what came after each command."""
    clock = FakeClock()
    sim = SimOwonSPE(clock=clock.monotonic, sides=Sides(**sides))
    port = SimSerialPort(sim, LINE, clock=clock.monotonic, sleep=clock.sleep)
    came = []
    for step in steps.split(" "):
        what, _, more = step.partition("/")
        if what in LOADS:
            sim.connect(LOADS[what])
        elif what == "wait":
            clock.sleep(float(more))
        elif what == "overheat":
            sim.shut_off("otp")
        elif what in ("ovp", "ocp", "volts"):
            sim.panel_set(**{what: float(more)})
        elif what in ("panel_output", "switch_off", "switch_on"):
            getattr(sim, what)()
        else:
            port.write(what.replace("_", " ").encode() + b"\n")
            clock.sleep(float(more or 0.4))
            came.append(port.read(port.in_waiting).decode())
    return sim, came


@pytest.mark.parametrize(
    "sides,steps,on,switch,tripped,volts,amps,last",
    [
        # On, off and what it measures
        ({}, f"{ON} OUTP?", True, True, None, 5, 0, "ON"),
        (DIGITS, f"{ON} OUTP?", True, True, None, 5, 0, "1"),
        ({}, f"10-ohms {ON} MEAS:ALL:INFO?", True, True, None, 5, 0.5,
         "5.000,0.500,2.500,OFF,OFF,OFF,1"),
        (DIGITS, f"short {ON} MEAS:ALL:INFO?", True, True, None, 0, 1,
         "0.000 1.000 0.000 0 0 0 2"),
        ({}, f"{ON} outp_0 wait/1 output?", False, False, None, 0, 0, "OFF"),
        ({}, f"battery {ON} OUTP_OFF MEAS:VOLT?", False, False, None, 12, 0, "12.000"),
        ({"info": False}, "MEAS:ALL:INFO?", False, False, None, 0, 0, "ERR"),
        ({}, f"{ON} panel_output wait/3 OUTP?", False, False, None, 0, 0, "OFF"),
        # A trip, what it says then, and what takes the sign away
        ({}, f"{ON} ovp/4 wait/3 OUTP?", False, True, "ovp", 0, 0, "ON"),
        (OFF_SIDE, f"{ON} ovp/4 wait/3 OUTP?", False, False, "ovp", 0, 0, "OFF"),
        (OFF_SIDE, f"10-ohms {ON} ocp/0.5 wait/1 MEAS:ALL:INFO?", False, False, "ocp", 0,
         0, "0.000,0.000,0.000,OFF,ON,OFF,3"),
        ({}, f"{ON} overheat OUTP_OFF OUTP?", False, False, "otp", None, 0, "OFF"),
        ({"trip_ends": "an off"}, f"{ON} overheat OUTP_OFF", False, False, None, None, 0, ""),
        ({}, f"{ON} overheat OUTP_ON", True, True, None, None, 0, ""),
        ({}, f"{ON} ovp/4 OUTP_ON", False, True, "ovp", None, 0, ""),  # at once again
        # A new level trips it while current flows, whatever it is
        ({}, f"10-ohms {ON} CURR:LIM_9", False, True, "ocp", None, 0, ""),
        ({"level_trips": False}, f"10-ohms {ON} CURR:LIM_9", True, True, None, 5, 0.5, ""),
        ({}, f"{ON} CURR:LIM_9 CURR:LIM?", True, True, None, 5, 0, "9.000"),
        # What it refuses, or doesn't hear
        ({}, "VOLT_61", False, False, None, 0, 0, "ERR"),
        ({}, "SYST:STAT?", False, False, None, 0, 0, "ERR"),
        ({}, "VOLT_5/0.2 OUTP_ON", False, False, None, 0, 0, "ERR"),  # too soon
        ({"too_soon": "taken"}, "VOLT_5/0.2 OUTP_ON", True, True, None, None, 0, ""),
        ({}, "switch_off switch_on *IDN?", False, False, None, 0, 0, ""),  # it starts up
        ({}, "switch_off switch_on wait/2 VOLT?", False, False, None, 0, 0, "5.000"),
    ],
)  # fmt: skip
def test_what_it_does_and_what_it_says(
    sides, steps, on, switch, tripped, volts, amps, last
):
    sim, came = play(steps, **sides)
    assert (sim.on, sim.switch, sim.tripped) == (on, switch, tripped)
    if volts is not None:
        assert sim.meter == pytest.approx((volts, amps), abs=0.05)
    assert came[-1].strip() == last and came[-1][-2:] == ("\r\n" if last else "")


def test_its_volts_take_time_and_it_measures_now_and_then():
    """So one answer right behind an OFF, or an ON, can still be the old one."""
    sim, came = play(
        "VOLT_16 OUTP_ON/0.35 MEAS:VOLT?/0.35 wait/3 MEAS:VOLT? OUTP_OFF/0.01"
    )
    assert 0 <= float(came[2]) < 5 and float(came[3]) == 16
    before = sim._measured(sim.clock())
    assert not sim.on and before[0] == 16 and sim.meter[0] < 16
    sim, _ = play("switch_off")
    assert sim.gone  # the port goes with the power
    assert not [
        entry for entry in sim_assumptions("owon_spe") if INTERNAL.search(entry)
    ]
