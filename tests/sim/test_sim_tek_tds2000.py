"""The simulated TDS2000B and its kin, against what the programmer manual says."""

import numpy as np
import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.tek_tds2000 import Signal, SimTDS2000


class Scope:
    def __init__(self, **which):
        self.clock = FakeClock()
        self.sim = SimTDS2000(clock=self.clock.monotonic, **which)
        self.sim.signals["CH1"] = Signal("sine", 2.0, 1000.0)
        self.clock.sleep(1)
        self.sim.hear(b"HEADer OFF\n", True)

    def ask(self, text):
        self.sim.hear(text.encode() + b"\n", True)
        if (said := self.sim.say(1 << 21, 60)) is None:
            return None
        self.clock.sleep(said[0])
        return said[1].decode("latin-1").removesuffix("\n")


def test_it_says_what_the_manual_says():
    for entry in sim_assumptions("tek_tds2000"):
        assert "Not yet settled on the bench" in entry and not INTERNAL.search(entry)
    s = Scope()
    for text, reply in (
        ("*IDN?", "TEKTRONIX,TDS 2024B,C012345,CF:91.1CT FV:v22.11"),
        ("HORizontal:RECOrdlength?", "2500"),
        ("HORizontal:MAIn:SCAle 9E-6;SCAle?", "1.0E-5"),
        ("HORizontal:MAIn:SCAle 5E-4;SCAle?", "5.0E-4"),
        ("CH1:PRObe?;SCAle?", "10;1.0E0"),
        ("CH1:PRObe 1;SCAle?", "1.0E-1"),  # the input's scale stays, a guess
        ("CH1:PRObe 10;POSition 1.32;POSition?", "1.32E0"),
        ("CH1:YUNit?", '"V"'),
        ("TRIGger:MAIn:EDGE:SOUrce ACLINE;:TRIGger:MAIn:LEVel?", "0.0E0"),
        ("TRIGger:MAIn:LEVel 1;:*ESR?", "16"),
        ("ALLEv?", '221,"Settings conflict; "'),
        ("DATa:SOUrce CH2;:CURVe?", None),
        ("*ESR?;:ALLEv?", None),
    ):
        said = s.ask(text)
        if text.startswith("*ESR"):
            assert "2244" in said
        else:
            assert said == reply, text


@pytest.mark.parametrize("delay", ["0", "1E-3"])
def test_the_count_and_a_record_as_the_manual_has_them(delay):
    s = Scope()
    s.ask(f"HORizontal:MAIn:POSition {delay};:TRIGger:MAIn:MODe NORMal")
    s.clock.sleep(1)
    assert int(s.ask("ACQuire:NUMACq?")) > 10
    s.ask("ACQuire:STATE STOP;STOPAfter SEQuence")
    s.ask("CH1:POSition 0")
    assert s.ask("ACQuire:NUMACq?") != "0"  # it was 0 already, so nothing's new
    s.ask("CH1:POSition 0.2;POSition 0")
    assert s.ask("ACQuire:NUMACq?") == "0"
    s.ask("ACQuire:STATE RUN")
    assert s.ask("BUSY?;:ACQuire:STATE?") == "1;1"
    s.clock.sleep(1)
    assert s.ask("BUSY?;:ACQuire:STATE?;NUMACq?") == "0;0;1"
    values = s.ask("WFMPre?").split(";")
    step, first, volts = (float(values[n]) for n in (8, 10, 12))
    data = np.frombuffer(s.ask("CURVe?").encode("latin-1")[6:], ">i1")
    times = first + step * np.arange(2500)
    assert times[1250] == pytest.approx(float(delay), abs=2 * step)
    wanted = 2 * np.sin(2 * np.pi * 1000 * times)
    assert np.abs(data * volts - wanted).max() < 0.04
    # Scan mode has no count.
    s.ask(
        "TRIGger:MAIn:MODe AUTO;:HORizontal:MAIn:SCAle 0.1;:ACQuire:STOPAfter RUNSTop"
    )
    s.ask("ACQuire:STATE RUN")
    s.clock.sleep(5)
    assert s.ask("TRIGger:STATE?;:ACQuire:NUMACq?") == "SCAN;0"
