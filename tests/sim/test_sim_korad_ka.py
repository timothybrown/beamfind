"""The simulated Korad KA3005P, against what owners have reported and the guesses made
where nobody says (``SIM_ASSUMPTIONS``)."""

import re
from collections import Counter
from itertools import pairwise

import pytest
from conftest import FakeClock

from beamfind.sim.korad_ka import NOTHING, SHORT, BadLine, Load, Sides, SimKoradKA
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.serial import LineFraming, LineSettings

LINE = LineSettings(9600, 8, "none", 1, "none", LineFraming(b"", (), None))
NAME = b"KORAD KA3005P V5.8 SN:1234567\x01"
LOADS = {"nothing": NOTHING, "short": SHORT, "battery": Load(0.5, 12.0)}
LOADS |= {"2-ohms": Load(2), "10-ohms": Load(10)}


class Bench:
    def __init__(self, **kwargs):
        self.clock = FakeClock()
        self.sim = SimKoradKA(clock=self.clock.monotonic, **kwargs)
        self.reopen()

    def reopen(self):
        times = {"clock": self.clock.monotonic, "sleep": self.clock.sleep}
        self.port = SimSerialPort(self.sim, LINE, **times)

    def send(self, text, wait=0.6):
        """What comes until ``wait`` seconds after the command."""
        self.port.write(text.encode("ascii"))
        self.clock.sleep(wait)
        return self.port.read(self.port.in_waiting)

    def do(self, steps):
        """Commands, each with its wait if it isn't 0.6 s, as in "OUT1/0.1", and what a
        person does. What came after each command."""
        came = []
        for step in steps.split(" ") if steps else ():
            what, _, more = step.partition("/")
            match what:
                case "wait":
                    self.clock.sleep(float(more))
                case "key":
                    came.append(self.sim.panel_output())
                case "ocp" | "ovp":
                    came.append(self.sim.panel_protection(what))
                case "volts":
                    came.append(self.sim.panel_knob(what, float(more)))
                case "memory":
                    came.append(self.sim.panel_memory(int(more)))
                case "cable":
                    self.sim.gone = more == "out"
                case "there":
                    came.append(not self.sim.gone)
                case "mains":
                    self.sim.switch_off() if more == "off" else self.sim.switch_on()
                case "reopen":
                    self.reopen()
                case load if load in LOADS:
                    self.sim.connect(LOADS[load])
                case _:
                    came.append(self.send(what, *([float(more)] if more else [])))
        return came


ON = "VSET1:5.00 ISET1:1.000 OUT1"
TRIP = f"short {ON} OCP1 wait/21"
MEASURED = {"volts_while_off": "terminals"}
TAKEN = {"too_soon": "taken"}
GOES_OFF = {"set_while_on": "off"}
RESET = {"port_opened": "reset"}
NULS = {"tail": "numbers"}
STORED = {"set_into_memory": True}


@pytest.mark.parametrize(
    "sides,steps,told,on,status,volts,amps,says",
    [
        # On and off
        ({}, "", None, False, 0x11, 0, 0, "00.00"),
        ({}, ON, True, True, 0x51, 5, 0, "05.00"),
        ({}, f"10-ohms {ON}", True, True, 0x51, 5, 0.5, "05.00"),
        ({}, f"2-ohms {ON}", True, True, 0x50, 2, 1, "02.00"),
        ({}, f"short {ON}", True, True, 0x50, 0, 1, "00.00"),
        ({}, f"{ON} OUT0", False, False, 0x11, 0, 0, "00.00"),
        ({"status_off": 0x12}, f"{ON} OUT0", False, False, 0x12, 0, 0, "00.00"),
        ({"status_off": 0x20}, f"{ON} OUT0", False, False, 0x20, 0, 0, "00.00"),
        ({}, f"{ON} OUT0/0.05", False, False, 0x11, 3.35, 0, None),
        ({}, f"10-ohms {ON} OUT0/0.05", False, False, 0x11, 0, 0, None),
        # A battery holds the terminals up
        ({}, f"battery {ON} OUT0", False, False, 0x11, 12, 0, "00.00"),
        (MEASURED, "battery", None, False, 0x11, 12, 0, "12.00"),
        ({}, f"battery {ON} VSET1:12.10", True, True, 0x51, 12.1, 0.2, "12.10"),
        # What it was told and what it does part
        ({}, f"{ON}/0.4 OUT0", False, True, 0x51, 5, 0, "05.00"),
        (TAKEN, f"{ON}/0.4 OUT0", False, False, 0x11, 0, 0, None),
        ({}, f"{ON} VSET1:6.00", True, True, 0x51, 6, 0, "06.00"),
        (GOES_OFF, f"{ON} VSET1:6.00", True, False, 0x11, 0, 0, "00.00"),
        ({}, "RCL1", None, True, 0x51, 12, 0, "12.00"),
        # The keys
        ({}, f"{ON} wait/19 key", True, True, 0x51, 5, 0, None),
        ({}, f"{ON} wait/20 key wait/1", True, False, 0x11, 0, 0, None),
        ({"keys": "work"}, f"{ON} key wait/1", True, False, 0x11, 0, 0, None),
        ({}, f"{ON} wait/20 volts/7.5", True, True, 0x51, 7.5, 0, None),
        ({}, f"{ON} wait/20 memory/2 wait/1", True, False, 0x11, 0, 0, None),
        # A trip, and what clears it
        ({}, TRIP, True, False, 0xFF, 0, 0, "00.00"),
        ({"status_after_trip": 0x30}, TRIP, True, False, 0x30, 0, 0, None),
        ({}, f"{TRIP} nothing OUT1", True, False, 0xFF, 0, 0, None),
        ({}, f"{TRIP} ocp", True, True, 0x50, 0, 1, None),
        ({}, f"{TRIP} OUT0 wait/20 ocp", False, True, 0x50, 0, 1, None),
        ({}, f"{TRIP} OCP0", True, True, 0x50, 0, 1, None),
        ({"trip_cleared": "off"}, f"{TRIP} ocp", True, False, 0x11, 0, 0, None),
        ({}, f"{ON} OVP1", True, False, 0xFF, 0, 0, None),
        ({}, "OVP1 OVP0", None, False, 0x11, 0, 0, None),
        ({}, f"{ON} wait/20 ovp", True, True, 0xD1, 5, 0, None),
        ({}, f"{ON} wait/20 ocp", True, True, 0x71, 5, 0, None),
        ({}, f"{ON} wait/20 ovp battery", True, False, 0xFF, 12, 0, None),
        # The cable, the port and the mains switch
        ({}, f"{ON} cable/out wait/60", True, True, 0x51, 5, 0, None),
        ({}, f"{ON} cable/out cable/in reopen", True, True, 0x51, 5, 0, "05.00"),
        ({}, f"{ON} reopen OUT0", False, False, 0x11, 0, 0, None),
        (RESET, f"wait/1 {ON} reopen OUT0", False, True, 0x51, 5, 0, None),
        ({}, f"{ON} mains/off wait/1", True, False, 0x11, 0, 0, None),
        ({}, f"{ON} mains/off mains/on wait/1", True, False, 0x11, 0, 0, "00.00"),
    ],
)
def test_told_does_answers_and_shows(sides, steps, told, on, status, volts, amps, says):
    """What it was told, whether it gives power, its status and what a meter shows can
    differ. ``says`` is what VOUT1? answers. The log has each change of the output."""
    bench = Bench(sides=Sides(**sides))
    sim = bench.sim
    bench.do(steps)
    assert (sim.told, sim.on, f"0x{sim.status:02X}") == (told, on, f"0x{status:02X}")
    assert sim.meter == pytest.approx((volts, amps), abs=0.08)
    if says is not None:
        assert bench.send("VOUT1?") == says.encode()
        assert bench.send("STATUS?") == bytes([status])
    changed = [e.new for e in sim.log if e.kind == "change" and e.detail == "on"]
    assert all(old is not new for old, new in pairwise([False, *changed]))
    assert ([False, *changed])[-1] is on
    if says is not None:  # it's up to date without a read of anything else
        bench.port.write(b"OUT0")
        bench.clock.sleep(1)
        assert "OUT0" in [e.detail for e in sim.log[-2:]]


@pytest.mark.parametrize(
    "sides,steps,came",
    [
        # A command too soon after a set or an answer
        ({}, "VSET1:5.00/0.4 VSET1?", [b"", b""]),
        ({}, "VSET1:5.00/0.55 VSET1?", [b"", b"05.00"]),
        ({"too_soon": "taken"}, "VSET1:5.00/0.05 VSET1?", [b"", b"05.00"]),
        ({}, "STATUS?/0.2 STATUS? STATUS?", [b"\x11", b"", b"\x11"]),
        ({}, "STATUS?/0.25 STATUS?", [b"\x11"] * 2),
        ({"too_soon": "taken"}, "*IDN?/0.02 VSET1?", [b"", NAME + b"12.00"]),
        ({}, "OUT1/0.005 STATUS? STATUS?", [b"", b"", b"\x11"]),  # one unknown command
        # The sixth byte
        ({}, "ISET1?/0.05 wait/0.5 ISET1?", [b"1.000", b"\x001.000\x00"]),
        ({}, "*IDN? ISET1?", [NAME, b"1.000 "]),
        ({"after_iset": "nul"}, "*IDN? ISET1?", [NAME, b"1.000\x00"]),
        ({"after_iset": "none"}, "*IDN? ISET1?", [NAME, b"1.000"]),
        # The name
        ({"name_once": True}, "*IDN? *IDN?", [NAME, b""]),
        (
            {"name_once": True},
            "*IDN? mains/off mains/on *IDN? wait/1 *IDN?",
            [NAME, b"", NAME],
        ),
        ({"name_in_parts": True}, "*IDN?/0.08 *IDN?", [NAME[:-3], NAME[-3:]]),
        # What stands behind an answer
        ({"tail": "none"}, "*IDN? VSET1? STATUS?", [NAME[:-1], b"12.00", b"\x11"]),
        (NULS, "*IDN? VSET1? STATUS?", [NAME[:-1], b"12.00\0\0", b"\x11"]),
        (NULS, "ISET1? VOUT1? IOUT1?", [b"1.000\0\0\0", b"00.00\0\0", b"0.000\0\0"]),
        ({}, "10-ohms VSET1:5.00 OUT1 IOUT1?", [b"", b"", b"0.500"]),
        # What it makes of a number
        ({}, "VSET1:05 VSET1?", [b"", b"05.00"]),
        ({}, "VSET1: VSET1?", [b"", b"00.00"]),
        ({"cut_command": "ignored"}, "VSET1:05 VSET1?", [b"", b"12.00"]),
        ({"cut_command": "ignored"}, "VSET1:05.50 VSET1?", [b"", b"05.50"]),
        ({}, "VSET1:31.00 VSET1? VSET1:31.01 VSET1?", [b"", b"31.00"] * 2),
        ({}, "ISET1:5.1 ISET1? ISET1:5.101 ISET1?", [b"", b"5.100\x00"] * 2),
        ({}, "OUT1\r\n vset1? VSET2? VOUT1?", [b"", b"", b"", b"00.00"]),
        # Switched off, and a port that's opened again
        ({}, "mains/off *IDN? mains/on wait/1 *IDN?", [b"", NAME]),
        ({}, "mains/off there", [True]),
        ({"mains_off": "port goes"}, "mains/off there mains/on there", [False, True]),
        ({}, "VSET1?/0 reopen wait/0.3 VSET1?", [b"", b"12.0012.00"]),
        ({"port_opened": "reset"}, "VSET1?/0 reopen wait/0.6 VSET1?", [b"", b"12.00"]),
        ({}, "VSET1?/0.015 cable/out cable/in reopen wait/1 VSET1?", [b"", b"12.00"]),
        # M1's setpoint is there at the next power-up
        ({}, "VSET1:7.00 mains/off mains/on wait/1 VSET1?", [b"", b"12.00"]),
        (STORED, "VSET1:7.00 mains/off mains/on wait/1 VSET1?", [b"", b"07.00"]),
        # What Beamfind never sends does what it says
        ({}, "SAV2 VSET1:7.00 wait/20 memory/2 VSET1?", [b"", b"", True, b"12.00"]),
        ({}, "VSET1:7.00 SAV2 wait/20 memory/2 VSET1?", [b"", b"", True, b"07.00"]),
        ({}, "BEEP0 STATUS?", [b"", b"\x01"]),
        # One bad thing at a time, by chance
        (BadLine(lost=0.3), None, {b"", b"\x11"}),
        (BadLine(dropped=0.3), None, {b"", b"\x11"}),
        (BadLine(late=0.3), None, {b"", b"\x11", b"\x11\x11"}),
        (BadLine(strays=0.2, burst=4), None, {b"\x11", b"\x11\x00", b"\x00\x11"}),
    ],
)
def test_the_line(sides, steps, came):
    if steps:
        assert Bench(sides=Sides(**sides)).do(steps) == came
        return
    for good in (True, False):
        bench = Bench(line=BadLine() if good else sides, seed=7)
        found = Counter(bench.send("STATUS?") for _ in range(400))
        if good:
            assert found.keys() == {b"\x11"}
        else:
            assert came <= found.keys() and 200 < found[b"\x11"] < 390
            assert re.fullmatch(rb"[\x00\x11]*", b"".join(found))
