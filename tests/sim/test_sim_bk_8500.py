"""The simulated BK 8500 and ITECH IT8500+ loads, against the makers' manuals and the
guesses made where those say nothing (``SIM_ASSUMPTIONS``)."""

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.bk_8500 import SimBK8500
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import (
    AmbiguousIO,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
)
from beamfind.transports.bk_8500 import LINE_FRAMING, BK8500Transport, frame
from beamfind.transports.serial import LineSettings

FRAME = ReplyContract(ReplyKind.COUNT, 26, 1.0)
LINE = LineSettings(38400, 8, "none", 1, "none", LINE_FRAMING)
# In remote, at most 5.5 V, 0.11 A and 0.605 W, from a source of 5 V and 2 A.
LIMITS = "X20 1, X22 5500, X24 1100, X26 605"
ON = f"{LIMITS}, X2A 1000, X21 1"
# An ITECH with its own shutoff at 0.15 A and 2 s, and 0.2 A set.
ITECH = "model IT8512+, X20 1, X80 1500, X82 2, X84 1, X2A 2000"
STALE = bytes.fromhex("82 13 00 00 e8 03 00 00 f3 01 00 00 14").ljust(22, b"\0").hex()
NAME = (b"8512+\x03\x02" + b"1234567").ljust(22, b"\0").hex()


class Bench:
    def __init__(self):
        self.clock = FakeClock()
        self.sim = SimBK8500(baud=38400, clock=self.clock.monotonic)
        self.sim.set_source(5, 2)
        times = {"clock": self.clock.monotonic, "sleep": self.clock.sleep}
        port = lambda: SimSerialPort(self.sim, LINE, **times)
        self.link = BK8500Transport(port, LINE, **times)
        self.link.open()

    def ask(self, text):
        """The data of the answer, or None for a set, or how it went wrong."""
        end = self.clock.monotonic() + 9
        try:
            self.link.send(text, end)
            if text.endswith("?"):
                return bytes.fromhex(self.link.receive(FRAME, end).decode("ascii"))
        except InstrumentRefused as refused:
            return refused.prompt
        except AmbiguousIO:
            self.link.clear(end + 9)
            return "lost"

    def do(self, steps):
        """Commands, and what a person or a fault does, as in "volts 9" or "key on_off".
        How each command went that wasn't just done."""
        said = []
        for step in steps.split(", "):
            what, _, more = step.partition(" ")
            match what:
                case "volts":
                    self.sim.set_source(float(more), 2)
                case "wait":
                    self.clock.sleep(float(more))
                case "key":
                    getattr(self.sim, f"panel_{more}")()
                case "holds":
                    self.sim.amps_limit_holds = bool(int(more))
                case "steps":
                    self.sim.shutoff_steps = int(more)
                case "max_power":
                    self.sim.panel_max_power(float(more))
                case "watt_steps":
                    self.sim.max_power_steps = int(more)
                case "one_limit":
                    self.sim.one_power_limit = bool(int(more))
                case "shutoff":
                    self.sim.panel_shutoff(*map(float, more.split()))
                case "model":
                    self.sim.model = more
                case "trip" | "recall" | "shorted" | "address":
                    names = {"trip": "after_trip", "recall": "input_recall"}
                    value = more.replace("_", " ") if what == "trip" else int(more)
                    setattr(self.sim, names.get(what, what), value)
                case "spoil":
                    self.sim.spoil_next_reply(more)
                case "mains":
                    self.sim.switch_off() if more == "off" else self.sim.switch_on()
                case _ if (went := self.ask(step)) is not None:
                    said.append(went if isinstance(went, str) else went.hex())
        return " ".join(said)

    def state(self):
        """Whether it reads remote, on and over the volts, at its amps and at its watts,
        its mode's flag, and the volts, amps and watts, as 0x5F has them."""
        data = self.ask("X5F?")
        volts, amps, watts = (
            int.from_bytes(data[n : n + 4], "little") for n in (0, 4, 8)
        )
        flags = int.from_bytes(data[13:15], "little")
        words = "remote" * (data[12] >> 2 & 1), "on" * (data[12] >> 3 & 1)
        names = ("", "ov", "oc", "op", "", "", "CC", "CV", "CW", "CR")
        words += tuple(name for n, name in enumerate(names) if flags >> n & 1)
        return " ".join(filter(None, words)), volts / 1000, amps / 10000, watts / 1000


@pytest.mark.parametrize(
    ("steps", "said", "reads", "volts", "amps"),
    [
        # It holds at its amps and watts, stays on, and its flag goes by itself.
        (ON, "", "remote on CC", 4.994, 0.1),
        (f"{ON}, X24 500", "", "remote on oc CC", 4.997, 0.05),
        (f"{ON}, X24 500, X24 1100", "", "remote on CC", 4.994, 0.1),
        (f"{ON}, X26 250", "", "remote on op CW", 4.997, 0.05),
        (f"{LIMITS}, X28 1, X2C 4000, X21 1", "", "remote on oc CC", 4.993, 0.11),
        (f"{LIMITS}, X28 2, X2E 500, X21 1", "", "remote on CW", 4.994, 0.1001),
        (f"{LIMITS}, X28 3, X30 49940, X21 1", "", "remote on CR", 4.994, 0.1),
        (f"{LIMITS}, X28 3, X30 1000, X21 1", "", "remote on oc CC", 4.993, 0.11),
        # A setpoint above its limit is cut to it, and one above the rating refused.
        (
            f"{LIMITS}, X2A 20000, X21 1, X2B?",
            "4c04" + "00" * 20,
            "remote on CC",
            4.993,
            0.11,
        ),
        (
            "X20 1, X24 300001, X30 99, X28 4, X21 2, X20 2",
            "0xA0 " * 4 + "0xA0",
            "remote",
            5,
            0,
        ),
        # In local it takes nothing but remote, and in remote only one key works.
        ("X21 1, X2A 1000, X33 0", "0xB0 0xB0 0xC0", "", 5, 0),
        (f"{ON}, key on_off, key local, X21 0", "0xB0", "on CC", 4.994, 0.1),
        (f"{ON}, key local, key on_off", "", "", 5, 0),
        (f"{ON}, X21 0", "", "remote", 5, 0),
        # Right after that the amps are still the old ones.
        (f"{ON}, wait 1, X21 0, X5F?", STALE, "remote", 5, 0),
        # Up to 5 % over its volts it goes on. Above that it trips, in one of three ways.
        (f"{ON}, volts 5.7, wait 5", "", "remote on CC", 5.694, 0.1),
        (f"{ON}, volts 6, wait 1", "", "remote ov", 6, 0),
        (f"{ON}, volts 6, wait 1, volts 5, X21 1", "", "remote ov", 5, 0),
        (f"trip stays_on, {ON}, volts 6, wait 1", "", "remote on ov CC", 6, 0),
        (f"trip stays_on, {ON}, volts 6, wait 1, X21 0", "", "remote ov", 6, 0),
        (f"trip comes_back, {ON}, volts 6, wait 1, volts 5", "", "remote ov", 5, 0),
        (
            f"trip comes_back, {ON}, volts 6, wait 1, volts 5, wait 3",
            "",
            "remote on CC",
            4.994,
            0.1,
        ),
        (
            f"trip comes_back, {ON}, volts 6, wait 1, X21 0, volts 5, wait 9",
            "",
            "remote ov",
            5,
            0,
        ),
        # An off that isn't one.
        (f"{ON}, shorted 1, X21 0", "", "remote", 0, 2),
        # The next answer is spoiled, and the command counts all the same.
        *(
            (f"{ON}, spoil {how}, X21 0", "lost", "remote", 5, 0)
            for how in ("lost", "sum", "half")
        ),
        (f"{ON}, spoil late, X21 0, wait 2", "lost", "remote", 5, 0),
        ("X20 1, spoil previous, X29?, X29?", "lost " + "00" * 22, "remote", 5, 0),
        ("address 5, X20 1, address 0", "lost", "", 5, 0),
        # After a power cut it's in local and off, or on if it was set so.
        (f"{ON}, mains off, X6A?, mains on, wait 2.1", "lost", "", 5, 0),
        (f"recall 1, {ON}, mains off, mains on, wait 2.1", "", "on CC", 4.994, 0.1),
        ("key short, X20 1, X5E?", "01" + "00" * 21, "remote", 5, 0),
        # An ITECH's own shutoff for amps acts after its delay, and its flag stays until a
        # key that isn't Local. Less current in between starts the delay again.
        (f"{ITECH}, X21 1, wait 1.5", "", "remote on CC", 4.988, 0.2),
        (f"{ITECH}, X21 1, wait 2.1, X21 1", "", "remote oc", 5, 0),
        (f"{ITECH}, X21 1, wait 2.1, key local, key on_off", "", "", 5, 0),
        (
            f"{ITECH}, X21 1, wait 1.5, X2A 1000, X2A 2000, wait 1.5",
            "",
            "remote on CC",
            4.988,
            0.2,
        ),
        (f"{ITECH}, X84 0, X21 1, wait 9", "", "remote on CC", 4.988, 0.2),
        # Its steps may be 1 mA, and its panel may have left it on.
        (f"steps 1000, {ITECH}, X21 1, wait 9", "", "remote on CC", 4.988, 0.2),
        (f"model IT8512+, shutoff 1 0.05 1, {ON}, wait 1.1", "", "remote oc", 5, 0),
        (
            "model IT8512+, X20 1, X80 300001, X82 256, X84 2",
            "0xA0 0xA0 0xA0",
            "remote",
            5,
            0,
        ),
        ("X20 1, X84 1, X85?", "0xC0 0xC0", "remote", 5, 0),
        ("X20 1, X02 9, X03?", "0xC0 0xC0", "remote", 5, 0),
        # An ITECH holds the power at its Max-P, and 0x26 only caps the setting.
        (f"model IT8512+, {ON}, X26 250", "", "remote on CC", 4.994, 0.1),
        (f"model IT8512+, {ON}, X02 250", "", "remote on op CW", 4.997, 0.05),
        (f"model IT8512+, max_power 0.25, {ON}", "", "remote on op CW", 4.997, 0.05),
        (
            f"model IT8512+, watt_steps 100, {ON}, X02 25",
            "",
            "remote on op CW",
            4.997,
            0.05,
        ),
        (
            f"model IT8512+, one_limit 1, {ON}, X26 250",
            "",
            "remote on op CW",
            4.997,
            0.05,
        ),
        ("model IT8512+, X20 1, X02 300001", "0xA0", "remote", 5, 0),
        # Its amps limit may not hold, and then only the hardware's does.
        (f"holds 0, {ON}, X24 500", "", "remote on CC", 4.994, 0.1),
        ("model IT8512+, X6A?, X20 1, X30 99", NAME, "remote", 5, 0),
    ],
)
def test_the_load_does_what_the_manuals_and_the_list_say(
    steps, said, reads, volts, amps
):
    bench = Bench()
    assert bench.do(steps) == said
    bench.do("wait 0.2")
    flags, *numbers = bench.state()
    assert flags == reads and numbers[:2] == pytest.approx([volts, amps], abs=0.0006)
    assert numbers[2] == pytest.approx(volts * amps, abs=0.003)
    assert bench.sim.input_on is ("on" in flags.split())
    assert bench.sim.amps == pytest.approx(amps, abs=0.0006)
    assert not [entry for entry in sim_assumptions("bk_8500") if INTERNAL.search(entry)]


def test_it_answers_one_thing_after_the_other():
    bench = Bench()
    now = bench.clock.monotonic() + 9
    bench.sim.spoil_next_reply("late")
    bench.sim.receive_bytes(frame("X29?"), now)
    bench.sim.receive_bytes(frame("X5E?"), now + 1)
    assert bench.sim.output(now + 1.9, LINE) == b""
    came = bench.sim.output(now + 2.1, LINE)
    assert (len(came), came[2], came[28]) == (52, 0x29, 0x5E)
