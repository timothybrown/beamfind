"""The simulated Siglent SPD3303X and SPD1000X, against their guides, what owners have reported
and the guesses made where nobody says (``SIM_ASSUMPTIONS``)."""

import pytest
from conftest import FakeClock

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.korad_ka import Load
from beamfind.sim.siglent_spd import Sides, SimSiglentSPD


class Bench:
    def __init__(self, sides=(), model="SPD3303X"):
        self.clock = FakeClock()
        self.times = {"clock": self.clock.monotonic, "sleep": self.clock.sleep}
        sides = Sides(**dict(sides))
        self.sim = SimSiglentSPD(model, sides=sides, clock=self.clock.monotonic)
        self.port = SimKernelPort(self.sim, **self.times)

    def ask(self, text):
        self.port.write(f"{text}\n".encode())
        return self.port.read(256).decode().removesuffix("\n")

    def do(self, steps):
        """Settings, each with 0.3 s behind it unless it ends in "!", and what a person
        does."""
        sim = self.sim
        for step in steps.split("/") if steps else ():
            what, *rest = step.split(" ")
            match what:
                case "wait":
                    self.clock.sleep(float(rest[0]))
                case "ask":
                    assert self.ask("SYSTem:STATus?")
                case "key":
                    sim.panel_output(rest[0])
                case "all":
                    sim.panel_all()
                case "lock":
                    sim.panel_lock()
                case "mode":
                    sim.panel_mode(rest[0])
                case "trip-at":
                    sim.panel_set("CH1", trips_at=float(rest[0]))
                case "sense":
                    sim.panel_sense()
                case "measures":
                    assert self.ask("MEASure:VOLTage? CH1") == rest[0]
                case "timer":
                    sim.panel_timer("CH1", (3, 1, 10), (4, 1, 10))
                case "load":
                    sim.connect("CH1", Load(*map(float, rest)))
                case "cable":
                    sim.gone = True
                    sim.gone = False
                    self.port = SimKernelPort(sim, **self.times)
                case "mains":
                    sim.mains(True)
                    self.port = SimKernelPort(sim, **self.times)
                case _:
                    self.port.write(f"{step.removesuffix('!')}\n".encode())
                    self.clock.sleep(0 if step.endswith("!") else 0.3)

    def seen(self):
        """What its status word is, which outputs give power, and CH1's volts."""
        live, volts = self.sim.live(), self.sim.meter("CH1")[0]
        return self.ask("SYSTem:STATus?"), " ".join(sorted(live)), round(volts, 2)


ON = "CH1:VOLTage 5/CH1:CURRent 1/OUTPut CH1,ON"
BOTH = f"{ON}/OUTPut CH2,ON"
TRIP = f"load 2/trip-at 0.5/{ON}"


@pytest.mark.parametrize(
    "steps,word,live,volts",
    [
        ("", "0x4", "", 0),
        (ON, "0x14", "CH1", 5),
        (f"load 2/{ON}", "0x15", "CH1", 2),  # its current limit holds it
        (f"{BOTH}/OUTPut CH1,OFF/OUTPut CH2,OFF", "0x4", "", 0.45),
        (f"{ON}/OUTPut CH1,OFF!", "0x4", "", 5),  # the volts fall slowly
        (f"{ON}/OUTPut CH1,OFF/wait 1", "0x4", "", 0.03),
        (f"load 10/{ON}/OUTPut CH1,OFF", "0x4", "", 0),
        (f"load 1 12/{ON}/OUTPut CH1,OFF", "0x4", "", 12),  # a battery
        # Nothing says whether CH3 is on.
        ("OUTPut CH3,ON", "0x4", "CH3", 0),
        ("OUTPut CH3,ON/OUTPut CH3,OFF", "0x4", "", 0),
        # An OUTPut too soon behind a setting or an answer
        (f"{BOTH}/OUTPut CH1,OFF!/wait 0.29/OUTPut CH2,OFF", "0x4", "CH2", 0.47),
        (f"{BOTH}/OUTPut CH1,OFF!/OUTPut CH2,OFF/OUTPut CH2,OFF", "0x4", "CH2", 0.45),
        ("CH1:VOLTage 5!/OUTPut CH1,ON", "0x14", "", 0),
        (f"{ON}/ask/OUTPut CH1,OFF", "0x4", "CH1", 5),
        (f"{ON}/ask/wait 0.1/OUTPut CH1,OFF", "0x4", "", 1.51),
        (f"{ON}!/ask/wait 0.1/OUTPut CH1,OFF", "0x4", "CH1", 5),  # the ON counts too
        # A setting past the highest does nothing
        (f"{ON}/CH1:VOLTage 32.001", "0x14", "CH1", 5),
        # An over-current trip, which nothing says, and what ends it
        (TRIP, "0x14", "", 0),
        (f"{TRIP}/OUTPut CH1,ON", "0x14", "", 0),
        (f"{TRIP}/load 100/OUTPut CH1,OFF/OUTPut CH1,ON", "0x14", "CH1", 5),
        # The keys
        (f"{BOTH}/key CH1/key CH3/wait 2", "0x24", "CH2 CH3", 0),
        (f"{BOTH}/OUTPut CH1,OFF!/OUTPut CH2,OFF/key CH2/wait 2", "0x4", "", 0),
        (f"{ON}/all/wait 2/lock/all", "0x4", "", 0),
        (f"{ON}/lock/OUTPut CH1,OFF/wait 2", "0x4", "", 0),
        # CH1 drives both, and CH2's own commands do nothing
        (f"{ON}/mode parallel/OUTPut CH2,OFF", "0x38", "CH1 CH2", 5),
        (f"{ON}/mode series/CH2:VOLTage 9", "0x3c", "CH1 CH2", 5),
        (f"{ON}/mode series/OUTPut CH1,OFF/wait 2", "0xc", "", 0),
        (f"{ON}/mode series/mode independent", "0x34", "CH1 CH2", 5),
        # A timer, which waits while its output is off
        (f"timer/{ON}/wait 9", "0x54", "CH1", 3),
        (f"timer/{ON}/wait 10", "0x54", "CH1", 4),
        (f"timer/{ON}/OUTPut CH1,OFF/wait 99", "0x44", "", 0),
        (f"timer/{ON}/OUTPut CH1,OFF/wait 99/OUTPut CH1,ON/wait 9.5", "0x54", "CH1", 4),
        (f"timer/{ON}/wait 20", "0x14", "CH1", 4),
        (f"timer/{ON}/mode parallel/wait 99", "0x38", "CH1 CH2", 3),
        # The cable and the power switch
        (f"{ON}/cable", "0x14", "CH1", 5),
        (f"{BOTH}/OUTPut CH3,ON/mode series/lock/mains", "0x4", "", 0),
        # One with one output: no mode, and bit 5 is the 4-wire sense
        ("SPD1305X", "0x0", "", 0),
        (f"SPD1305X/{BOTH}/OUTPut CH3,OFF", "0x10", "CH1", 5),
        (f"SPD1305X/sense/{ON}/OUTPut CH1,OFF/wait 2", "0x20", "", 0),
        (f"SPD1305X/timer/{ON}/wait 9", "0x50", "CH1", 3),
        # What it says it measures is up to 0.34 s old
        (f"SPD1305X/{ON}/wait 1/OUTPut CH1,OFF!/measures 5.000", "0x0", "", 4.6),
    ],
)
def test_what_it_says_and_what_it_does_when_told(steps, word, live, volts):
    model, _, rest = steps.partition("/")
    one = model.startswith("SPD")
    bench = Bench(model=model if one else "SPD3303X")
    bench.do(rest if one else steps)
    assert bench.seen() == (word, live, pytest.approx(volts, abs=0.011))


@pytest.mark.parametrize(
    "side,steps,usual,other",
    [
        ({"too_soon": "taken"}, f"{ON}!/OUTPut CH1,OFF", "0x4 CH1", "0x4 "),
        ({"line_feed": "ignored"}, ON, "0x14 CH1", "0x4 "),
        (
            {"same_again": "acts"},
            f"{ON}!/OUTPut CH1,OFF/OUTPut CH1,OFF",
            "0x4 CH1",
            "0x4 ",
        ),
        ({"series": 0x00}, "mode series", "0xc ", "0x0 "),
        ({"after_trip": "off"}, TRIP, "0x14 ", "0x4 "),
        ({"digits": 4}, ON, "0x14 CH1", "0x0014 CH1"),
        ({"lock": "remote too"}, f"{ON}/lock/OUTPut CH1,OFF", "0x4 ", "0x14 CH1"),
    ],
)
def test_the_other_side_of_each_open_question(side, steps, usual, other):
    for sides, expected in (({}, usual), (side, other)):
        bench = Bench(sides)
        bench.do(steps)
        assert " ".join(bench.seen()[:2]) == expected
    # One that never measures CH1 leaves the link stuck until it's opened again, and so
    # does a question that it doesn't know. The two models have other steps.
    for deaf, text, taken in (
        (True, "MEASure:VOLTage? CH1", "0.010"),
        (False, "OUTPut? CH1", "0.007"),
    ):
        bench = Bench({"measures_ch1": not deaf}, "SPD3303X-E" if deaf else "SPD3303X")
        bench.do("CH2:VOLTage 0.007")
        assert bench.ask("CH2:VOLTage?") == taken
        with pytest.raises(TimeoutError):
            bench.ask(text)
        with pytest.raises(BrokenPipeError):
            bench.port.write(b"OUTPut CH1,OFF\n")
        bench.port = SimKernelPort(bench.sim, **bench.times)
        errors = [bench.ask("SYSTem:ERRor?") for _ in range(2)]
        assert (errors[0] == errors[1] == "0 No Error") is deaf
        assert errors[1] == "0 No Error"
