"""The simulated Siglent SDG, against the guide, the data sheets and what owners have
measured (``SIM_ASSUMPTIONS``)."""

import pytest
from conftest import FakeClock

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_sdg import AM, SimSiglentSDG

ON, GIVES = "SWWV STATE,ON", "BTWV STATE,ON"
VARY, FAR = "MDWV STATE,ON/MDWV FM", "BSWV FRQ,19000000/MDWV FM,DEVI,2000000"


class Bench:
    def __init__(self, model="SDG2042X", **how):
        self.clock = FakeClock()
        self.sim = SimSiglentSDG(model, clock=self.clock.monotonic, **how)
        times = {"clock": self.clock.monotonic, "sleep": self.clock.sleep}
        self.port = SimKernelPort(self.sim, **times)

    def tell(self, *settings):
        """Each right behind the one before."""
        for text in settings:
            self.port.write(text.encode())

    def ask(self, text):
        self.tell(text)
        return self.port.read(1024).decode().removesuffix("\n")

    def on(self):
        return [name for name, channel in self.sim.channels.items() if channel.on]


@pytest.mark.parametrize(
    "first,runs",
    [
        ("C1:BSWV FRQ,2000", 0.045),
        ("C1:BSWV WVTP,RAMP", 0.110),  # which ends its modulation
        ("C1:OUTP ON", 0.260),
        ("C2:OUTP OFF", 0.260),
        ("C1:OUTP LOAD,50", 0.005),
    ],
)
@pytest.mark.parametrize("between", ["nothing", "a question", "time"])
def test_a_setting_in_a_hurry_is_lost_a_turn_off_too(first, runs, between):
    for loses in (True, False):
        b = Bench()
        b.sim.loses = loses
        b.sim.panel_set("CH1", on=True, mode=AM)
        began = b.clock.now
        b.tell(first)
        if between == "a question":
            assert b.ask("*OPC?") == "1"
            assert runs <= b.clock.now - began <= runs + 0.02
        else:
            b.clock.sleep(runs - 0.001 if between == "nothing" else runs)
        b.tell("C1:OUTP OFF")
        lost = loses and between == "nothing"
        assert [e.detail for e in b.sim.log if e.kind == "lost"] == [
            "C1:OUTP OFF"
        ] * lost
        assert b.ask("C1:OUTP?").startswith(f"C1:OUTP {'ON' if lost else 'OFF'},")


@pytest.mark.parametrize(
    "model,settings,shown",
    [
        ("SDG2042X", "BSWV AMP,30", "FRQ,1000HZ AMP,20V OFST,0V HLEV,10V LLEV,-10V"),
        ("SDG2042X", "BSWV OFST,20", "AMP,4V OFST,8V HLEV,10V LLEV,6V"),
        ("SDG2042X", "BSWV HLEV,-5", "AMP,0.002V HLEV,-1.998V LLEV,-2V"),
        ("SDG2042X", "BSWV LLEV,-15", "AMP,12V OFST,-4V HLEV,2V LLEV,-10V"),
        ("SDG2042X", "BSWV FRQ,100000000", "FRQ,40000000HZ"),
        ("SDG2122X", "BSWV FRQ,100000000", "FRQ,100000000HZ"),
        # The amplitude halves above a frequency, and doesn't come back below it.
        ("SDG2042X", "BSWV AMP,20/BSWV FRQ,20000000", "AMP,20V"),
        ("SDG2042X", "BSWV AMP,20/BSWV FRQ,21000000/BSWV FRQ,1000", "AMP,10V"),
        ("SDG1032X", "BSWV AMP,20/BSWV FRQ,10000000", "AMP,20V"),
        ("SDG1032X", "BSWV AMP,20/BSWV FRQ,11000000", "FRQ,11000000HZ AMP,10V"),
        ("SDG2042X", "BSWV FRQ,5000000/BSWV WVTP,RAMP", "FRQ,1000000HZ SYM,50"),
        ("SDG1062X", "BSWV FRQ,5000000/BSWV WVTP,RAMP", "FRQ,500000HZ"),
        # At a load it shows what that load gets.
        ("SDG2042X", "OUTP LOAD,50", "AMP,2V OFST,0V HLEV,1V LLEV,-1V AMPDBM,0dBm"),
        ("SDG2042X", "OUTP LOAD,50/BSWV AMP,30/OUTP LOAD,HZ", "AMP,20V"),
        ("SDG2042X", "OUTP LOAD,0/BSWV AMP,30", "AMP,10V HLEV,5V"),
        ("SDG2042X", "BSWV WVTP,DC/BSWV OFST,12/OUTP LOAD,50", "WVTP,DC OFST,5V"),
        ("SDG2042X", "BSWV WVTP,PULSE/BSWV RISE,0.000000001", "RISE,8.4e-09S DLY,0"),
        ("SDG1032X", "BSWV WVTP,PULSE/BSWV WIDTH,0.00000001", "WIDTH,3.26e-08"),
        ("SDG2042X", "BSWV DUTY,20/BSWV WVTP,SQUARE", "DUTY,50"),  # not for a sine
        # A sweep's middle is the frequency, and its stop counts for the levels.
        ("SDG2042X", "SWWV STATE,ON/SWWV START,9000", "FRQ,1500HZ"),
        ("SDG2042X", "SWWV STATE,ON/SWWV STOP,9/BSWV FRQ,700", "FRQ,700HZ"),
        ("SDG2042X", "BSWV AMP,20/SWWV STATE,ON/SWWV STOP,30000000", "AMP,10V"),
        ("SDG2042X", "BSWV FRQ,2000/SWWV STOP,9000", "FRQ,2000HZ"),
        ("SDG2042X", "SWWV STOP,9000/SWWV STATE,ON", "FRQ,1000HZ"),
        ("SDG2042X", f"{ON}/SWWV STOP,9000/BSWV WVTP,RAMP/{ON}", "FRQ,4750HZ"),
        # A burst's timer always fits its cycles, and some parts do nothing beside others.
        ("SDG2042X", f"BTWV TIME,5/{GIVES}", "PRD,0.01S STPS,0 TRSR,INT TIME,1"),
        ("SDG2042X", f"{GIVES}/BTWV TIME,20", "PRD,0.02000099S TIME,20"),
        ("SDG2042X", f"{GIVES}/BSWV FRQ,50/BSWV FRQ,99", "PRD,0.02000099S"),
        ("SDG2042X", f"{GIVES}/BTWV TIME,INF/BTWV TRSR,INT", "TRSR,EXT TIME,INF"),
        ("SDG2042X", f"{GIVES}/BTWV TRSR,MAN/BTWV PRD,1/BTWV TRSR,INT", "PRD,0.01S"),
        ("SDG2042X", f"{GIVES}/BTWV TRSR,MAN/BTWV GATE_NCYC,GATE", "TRSR,INT PLRT,NEG"),
        ("SDG2042X", f"{GIVES}/BTWV STPS,90/BTWV STATE,OFF/{GIVES}", "STPS,90 PHSE,90"),
        # FM stays inside the waveform's frequencies, and what it goes up to halves the levels.
        ("SDG2042X", "MDWV FM,DEVI,5/MDWV STATE,ON", "AM DEPTH,120"),
        ("SDG2042X", f"{VARY}/MDWV FM,DEVI,5000", "FM FRQ,100HZ DEVI,1000HZ"),
        ("SDG2042X", f"{VARY}/MDWV FM,FRQ,9000/BSWV FRQ,50", "INT,FRQ,50HZ,DEVI,50HZ"),
        ("SDG2042X", f"BSWV AMP,20/{VARY}/{FAR}/MDWV FM,DEVI,5", "AMP,10V DEVI,5HZ"),
        ("SDG2042X", f"{VARY}/MDWV STATE,OFF/MDWV STATE,ON", "FM SRC,INT"),
        ("SDG2042X", f"{GIVES}/{ON}/BTWV TIME,2/{GIVES}/SWWV STATE,OFF", "STATE,OFF"),
    ],
)
def test_it_clips_without_a_word_and_what_was_clipped_stays(model, settings, shown):
    b = Bench(model)
    b.sim.loses = False
    b.tell(*(f"C1:{setting}" for setting in settings.split("/")))
    asked = [word for word in ("BTWV", "MDWV") if word in settings] or ["BSWV"]
    answer = b.ask(f"C1:{asked[0]}?")
    for part in shown.split():
        assert f",{part}," in f",{answer.partition(' ')[2]},", answer
    assert not {e.kind for e in b.sim.log} - {"set", "change", "ask", "ignored"}
    assert b.ask("C2:BSWV?").startswith(
        "C2:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,4V"
    )


def test_what_moves_an_output_or_a_setting_without_a_command_for_it():
    b = Bench()
    b.sim.panel_track()
    b.tell("C1:OUTP ON")
    assert b.on() == ["CH1", "CH2"] and b.ask("COUP?") == "COUP TRACE,ON"
    b.sim.panel_output("CH1")
    assert b.on() == []
    b.sim.panel_track(False)
    b.sim.panel_output("CH2")
    b.sim.coupled = frozenset({"frequency"})
    b.tell("C2:BSWV FRQ,2000")
    assert b.ask("C1:BSWV?").startswith("C1:BSWV WVTP,SINE,FRQ,2000HZ")
    assert b.on() == ["CH2"]
    b.sim.overload("CH2")
    assert b.on() == []
    b.sim.panel_set("CH1", on=True, combined=True)
    b.tell("C1:OUTP LOAD,50")
    assert b.ask("C2:OUTP?") == "C2:OUTP OFF,LOAD,50,PLRT,NOR"
    for power_on, load in (("LAST", "50"), ("DEFAULT", "HZ")):
        b.sim.power_on = power_on
        b.sim.panel_set("CH1", on=True)
        b.sim.mains(False)
        assert b.sim.gone and b.on() == []
        b.sim.mains(True)
        b.port = SimKernelPort(b.sim, clock=b.clock.monotonic, sleep=b.clock.sleep)
        assert b.ask("C1:OUTP?") == f"C1:OUTP OFF,LOAD,{load},PLRT,NOR"
    # What blocks the USB link, until it's opened again.
    b.sim.panel_set("CH1", shape="SQUARE")
    settings = "C1:BSWV FRQ,1e+06", "C1:BSWV FRQ,1000,AMP,2"
    for text in ("C1:HARM?", "SYST:ERR?", *settings):
        b.tell(text)
        assert b.sim.stalled is (text in settings)
        with pytest.raises(TimeoutError):
            b.port.read(1024)
        with pytest.raises(BrokenPipeError):
            b.tell("C1:OUTP OFF")
        b.port = SimKernelPort(b.sim, clock=b.clock.monotonic, sleep=b.clock.sleep)
        assert b.ask("*OPC?") == "1"
