"""The simulated TDS 784C, against what a real one did on 2026-12-25."""

import re

import numpy as np
import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.tek_tds import Answers, Signal, SimTekTDS

LOOK = "ACQuire:STATE?;NUMACq?;:TRIGger:STATE?"
SINGLE = "ACQuire:STATE STOP;STOPAfter SEQuence;:TRIGger:MAIn:MODe NORMal"
RUN = f"ACQuire:STATE RUN;:{LOOK}"


class Scope:
    def __init__(self, **answers):
        self.clock = FakeClock()
        self.sim = SimTekTDS(clock=self.clock.monotonic, answers=Answers(**answers))
        self.sim.signals["CH1"] = Signal("sine", 0.5, 1000.0)
        self.clock.sleep(1)  # it runs from the start

    def raw(self, text):
        assert self.sim.hear(text.encode() + b"\n", True) == 0
        if (said := self.sim.say(1 << 21, 60)) is None:
            return None
        self.clock.sleep(said[0])
        return said[1]

    def ask(self, text):
        return self.raw(text).decode().removesuffix("\n")

    def send(self, *texts):
        for text in texts:
            self.sim.hear(text.encode() + b"\n", True)

    def fields(self):
        """WAVFrm?'s preamble by name, and its samples."""
        head, _, data = self.raw("WAVFrm?").partition(b";:CURVE #")
        named = [part.rsplit(":", 1)[-1] for part in head.decode().split(";")]
        fields = dict(part.split(" ", 1) for part in named if " " in part)
        digits = int(data[:1])
        size = int(data[1 : 1 + digits])
        kind = f">i{fields['BYT_NR']}"
        return fields, np.frombuffer(data[1 + digits :][:size], kind).astype(float)


def test_it_says_what_the_bench_heard():
    s = Scope()
    s.send(SINGLE, "CH1:POSition 0")
    for text, reply in (
        ("*IDN?", "TEKTRONIX,TDS 784C,0,CF:91.1CT FV:v5.0e"),
        ("*PUD?", "#10"),
        ("HEADer?;VERBose?;LOCk?", "0;1;NONE"),
        ("ALLEv?", '0,"No events to report - queue empty"'),
        (LOOK, "0;0;SAVE"),
        ("CH1:SCAle 100E-3;SCAle?;POSition?;COUPling?", "100.0E-3;0.0E+0;DC"),
        ("HORizontal:RECOrdlength 500000;RECOrdlength?", "250000"),
        ("ACQuire:MODe HIRes;:HORizontal:RECOrdlength?", "50000"),
        ("ACQuire:MODe SAMple;:HORizontal:RECOrdlength 500;RECOrdlength?", "500"),
        ("HORizontal:MAIn:SCAle 10E-9;SCAle?", "12.5E-9"),
        ("HORizontal:MAIn:SCAle 1E-3;SCAle?", "1.0E-3"),
        ("TRIGger:MAIn:LEVel 1.4;LEVel?;LEVel 0;LEVel?", "TTL;0.0E+0"),
    ):
        assert s.ask(text) == reply, text
    # A wrong word loses the rest of its message.
    assert s.raw("FOO 1;*IDN?") is None
    assert re.findall(r"\d{3}(?=,)", s.ask("ALLEv?")) == ["113", "420"]
    # A channel that's off: five fields, and no samples.
    s.send("SELect:CH2 OFF;:DATa:SOUrce CH2")
    assert s.ask("WFMPre?") == "1;8;BIN;RI;MSB"
    assert s.raw("CURVe?") is None and "2241" in s.ask("ALLEv?")
    s.send("HARDCopy:PORT GPIb;FORMat BMPCOLOR")
    began = s.clock.now
    picture = s.raw("HARDCopy STARt")
    assert picture[:2] == b"BM" and len(picture) == 308278 + 1
    assert s.clock.now - began > 6
    # SET? names everything, and all of it can be sent back.
    text = s.ask("SET?")
    assert text.startswith(":ACQUIRE:STOPAFTER SEQUENCE;MODE SAMPLE")
    s.send("CH1:SCAle 1;:TRIGger:MAIn:EDGE:SLOpe FALL", text)
    assert s.ask("SET?") == text and s.ask("ALLEv?").startswith("0,")
    for entry in sim_assumptions("tek_tds"):
        assert not INTERNAL.search(entry), entry


def test_a_single_its_count_and_what_zeroes_it():
    s = Scope()
    s.sim.reply_s = 0.0
    s.send("HORizontal:MAIn:SCAle 20E-3", SINGLE, "CH1:POSition 0")
    s.sim.signals["CH1"] = Signal()
    old = len(s.sim.records)
    assert s.ask(RUN) == "1;0;ARMED"
    s.clock.sleep(5)
    assert s.ask(LOOK) == "1;0;READY"  # for good
    assert s.fields()[1].size == 500 and len(s.sim.records) == old  # the old record
    s.send("TRIGger FORCe")
    s.clock.sleep(0.101)  # SAVE first, then the count, then the state
    assert s.ask(LOOK) == "1;0;SAVE"
    s.clock.sleep(0.11)
    assert s.ask(LOOK) == "1;1;SAVE"
    s.clock.sleep(0.1)
    assert s.ask(LOOK) == "0;1;SAVE" and len(s.sim.records) == old + 1
    for text in ("CH1:SCAle 0.5", "HORizontal:MAIn:SCAle 1E-3", "SELect:CH2 ON"):
        assert s.ask(f"{text};:ACQuire:NUMACq?") == "1", text
    assert s.ask("CH3:POSition 0;:ACQuire:NUMACq?") == "0"
    # The old word can still show for a moment, and AUTO doesn't wait.
    s.send("TRIGger:MAIn:MODe AUTO;:ACQuire:STATE RUN")
    s.clock.sleep(1)
    assert s.ask(LOOK) == "0;1;SAVE"
    # Several acquisitions make a fast record, by the channels shown, or with REPEt off one.
    s.sim.signals["CH1"] = Signal("sine", 0.5, 1e5)
    s.send("HORizontal:MAIn:SCAle 20E-9;:TRIGger:MAIn:MODe NORMal")
    counts = []
    for text in ("SELect:CH2 OFF", "SELect:CH2 ON", "ACQuire:REPEt OFF"):
        s.send(text, "ACQuire:STATE RUN")
        s.clock.sleep(3)
        counts.append(int(s.ask(LOOK).split(";")[1]))
    assert counts[0] == counts[2] == 1 and counts[1] > 1
    # InstaVu ignores a Single.
    s.send("DISplay:MODe INStavu;:ACQuire:STATE RUN")
    s.clock.sleep(3)
    assert re.fullmatch(r"1;\d{2,};INSTAVU", s.ask(LOOK))


@pytest.mark.parametrize("percent", [20, 50, 80])
@pytest.mark.parametrize("mode", ["SAMple", "AVErage"])
def test_a_record_gives_the_signal_back(percent, mode):
    s = Scope()
    s.send(SINGLE, f"HORizontal:TRIGger:POSition {percent};MAIn:SCAle 100E-6")
    s.send("CH1:OFFSet 0.1;POSition 1", f"ACQuire:MODe {mode};NUMAVg 4;STATE RUN")
    s.send(f"DATa:WIDth {1 if mode == 'SAMple' else 2}")
    s.clock.sleep(3)
    fields, codes = s.fields()
    number = {k: float(v) for k, v in fields.items() if v[:1] in "-.0123456789"}
    seconds = number["XZERO"] + number["XINCR"] * (np.arange(500) - number["PT_OFF"])
    volts = number["YZERO"] + number["YMULT"] * (codes - number["YOFF"])
    # It triggers as the signal rises through 0 V.
    wanted = 0.5 * np.sin(2 * np.pi * 1000 * seconds)
    assert np.abs(volts - wanted).max() < 0.2 / 25
    assert s.ask("ACQuire:NUMACq?") == ("1" if mode == "SAMple" else "4")


def test_both_answers_to_what_nobody_has_looked_at():
    def stopped(s):
        s.send(SINGLE, "ACQuire:STATE RUN")
        s.clock.sleep(1)

    def scale(s):
        stopped(s)
        s.send("CH1:SCAle 1")
        return s.fields()[0]["YMULT"][:3]

    def late(s):
        s.send("SELect:CH2 ON")
        s.clock.sleep(1)
        s.send("SELect:CH2 OFF")
        stopped(s)
        s.send("SELect:CH2 ON;:DATa:SOUrce CH2")
        return s.raw("CURVe?") is not None

    def cut(s):
        s.send(SINGLE, "HORizontal:MAIn:SCAle 1", "ACQuire:STATE RUN")
        s.clock.sleep(6)
        s.send("ACQuire:STATE STOP")
        return s.ask("ACQuire:NUMACq?")

    def changed(s):
        s.send(SINGLE, "HORizontal:MAIn:SCAle 1", "ACQuire:STATE RUN")
        s.clock.sleep(6)
        s.send("CH1:SCAle 1")
        s.clock.sleep(5)
        return s.ask("ACQuire:NUMACq?")

    for ask, first, change, second in (
        (scale, "4.0", {"scale_follows": False}, "8.0"),
        (late, True, {"late_channel": "nothing"}, False),
        (cut, "0", {"cut_counts": True}, "1"),
        (changed, "1", {"setting_restarts": True}, "0"),
    ):
        assert ask(Scope()) == first, ask.__name__
        assert ask(Scope(**change)) == second, ask.__name__
