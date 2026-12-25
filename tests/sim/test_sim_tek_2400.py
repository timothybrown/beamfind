"""The simulated 2465B, against what a real one did on 2026-12-25."""

from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.sim.tek_2400 import Signal, Sim2400
from tests.catalog.test_tek_2400_catalog import CATALOGS


class Scope:
    def __init__(self):
        self.clock = FakeClock()
        self.sim = Sim2400(self.clock.monotonic)
        self.sim.events.clear()  # it says that it was turned on

    def ask(self, text, wait_s=100):
        assert self.sim.hear(text.encode() + b"\n", True) == 0
        said = self.sim.say(1 << 16, wait_s)
        assert said is not None and said[2]
        self.clock.sleep(said[0])
        return said[1].decode("latin-1")


def test_it_says_what_the_bench_heard():
    s = Scope()
    for text, reply in (
        ("ID?", "ID TEK/2465B,V81.1,SYS:FV10,BB:FV02,CTT:FV01,GPIB:FV04;"),
        ("LONgform?", "LONG OFF;"),
        ("WARning?", "WARN ON;"),
        ("CH2?", "CH2 VOL:500.0E-3,VAR:0.0,POS:-1.069,COU:DC,INV:OFF;"),
        ("HORizontal?", "HOR ASE:50.0E-9,BSE:50.0E-9,MAG:OFF,POS:-0.881,TRACE:0.0;"),
        # A refused question gives one byte, and the reason waits
        ("FOO?", "\xff"),
        ("EVEnt?", "EVE 101;"),
        ("TDELta?", "\xff"),
        ("EVEnt?", "EVE 204;"),
        ("CTRdy?", "\xff"),
        ("EVEnt?", "EVE 254;"),
        ("EVEnt?", "EVE 0;"),
        # The next step up, with an event
        ("CH1 VOLts:0.03;CH1? VOLts", "CH1 VOL:50.0E-3;"),
        ("EVEnt?", "EVE 550;"),
        ("CH1 VOLts:1.0;CH1? VOLts", "CH1 VOL:1.0;"),
        ("CH1 POSition:1;CH1? POSition", "CH1 POS:0.999;"),
        ("CH1 POSition:-0.16;CH1? POSition", "CH1 POS:-0.16;"),
        ("HORizontal ASEcdiv:1E-3;HOR? ASE,BSE", "HOR ASE:1.0E-3,BSE:1.0E-3;"),
        ("HORizontal ASEcdiv:50.0E-9;HOR? BSE", "HOR BSE:50.0E-9;"),
        # The cursors' readings have no name and no unit
        ("DELTa MODe:CTIMe;DTIme REFerence:2,DELTa:4;TDELta?", "200.0E-9;"),
        ("DTIme DELTa:2.6993;DELTa MODe:CPERTime;TDELta?", "7.41E+6;"),
        ("DELTa?", "DELT MOD:PERT,TRACK:OFF;"),
        ("DELTa MODe:VOLts;DVOlts REFerence:-1,DELTa:3;VDELta?", "3.0;"),
        ("PATh OFF;CH1? VOLts", "1.0;"),
        ("PATh ON;EVEnt?", "EVE 0;"),
    ):
        assert s.ask(text) == reply, text
    # A knob out of its detent makes a reading a ratio, and only the readout says so.
    s.ask(
        "CH1 VOLts:0.1;HORizontal ASEcdiv:1E-6;DVOlts DELTa:3.7474;DTIme DELTa:2.6993"
    )
    s.sim.sweep_var = 3.0
    assert s.ask("DELTa MODe:CTIMe;TDELta?") == "54.0;" and "RATIO" in s.ask("MESsage?")
    assert s.ask("HOR? ASE") == "HOR ASE:3.0E-6;"
    s.sim.turn("CH1 VARiable", 6.502)
    assert s.ask("DELTa MODe:VOLts;VDELta?") == "74.9;" and "RATIO" in s.ask("MESsage?")
    # A new question throws an unread reply away.
    s.sim.hear(b"SETtings?\n", True)
    s.sim.say(100, 10)
    assert s.ask("ID?").startswith("ID TEK/")
    for entry in sim_assumptions("tek_2400"):
        assert not INTERNAL.search(entry), entry


def test_a_measurement_makes_it_deaf_and_moves_its_settings():
    s = Scope()
    s.sim.signals["CH1"] = Signal(999e3, 0.2465, 0.0)
    s.ask("CH1 VOLts:0.1,POSition:-0.16;HORizontal ASEcdiv:1E-6")
    before = s.ask("SETtings?")
    s.sim.hear(b"VALue? FREquency\n", True)
    assert s.sim.say(100, 1) is None and s.sim.hear(b"ID?\n", True) == 15
    s.clock.sleep(11)
    assert s.sim.say(100, 1)[1] == b"999.0E+3,1.001E-6;"
    after = s.ask("SETtings?")
    parts = (set(text.replace(";", ",").split(",")) for text in (before, after))
    moved = {part.split(":")[0] for part in set.symmetric_difference(*parts)}
    assert moved - {"LEV"} == {"CH1 VOL", "POS", "HOR ASE", "BSE", "INTE READO"}
    # What it said can be sent back, and then it's as before.
    s.ask("CH1 VOL:100.0E-3,POS:-0.16;HOR ASE:1.0E-6,BSE:1.0E-6,POS:-0.881")
    s.ask("INTE READO:141.0")
    for part in s.ask("CH1?;HOR?;INTE?").rstrip(";").split(";"):
        assert part in before
    assert s.ask("VALue? VOLts") == "493.0E-3,0.0,246.5E-3,-246.5E-3;"
    assert s.ask("VALue? WIDth") == "504.5E-9,50.4,496.5E-9,49.6;"
    assert s.ask("VALue? VOLts:PK2pk") == "493.0E-3;"
    s.ask("VALue? FALl")
    assert s.ask("ATR? SLO;BTR? SLO") == "ATR SLO:MINU;BTR SLO:MINU;"
    # Without a signal the average is still a real number, among three flags.
    s.sim.signals["CH1"] = None
    assert s.ask("VALue? FREquency") == "1.0E+99,1.0E+99;"
    assert s.ask("VALue? VOLts") == "1.0E+97,600.0E-6,1.0E+97,1.0E+97;"
    assert s.ask("EVEnt?") == "EVE 0;"


def test_it_takes_every_command_of_the_catalog():
    """The simulator's spellings are its own, so a misspelt wire shows here."""
    catalog = load_catalog(CATALOGS / "tek_2400.json")
    skipped = {"counter.reading"}  # it needs the counter
    for entry in catalog.entries:
        for form in (entry.set, entry.query):
            if form is None or form.refused or entry.refused or entry.id in skipped:
                continue
            for text in form.manual_by_profile["tek_2400b"]:
                wire = text
                if form is entry.set and form.args:
                    arg = form.args[0]
                    first = arg.values[0] if arg.values else "ON"
                    if arg.type in ("number", "int"):
                        first = "0.1" if arg.max is None else f"{arg.max:g}"
                    wire = f"{text}{'' if form.glued else ' '}{first}"
                    parsed = parse(catalog, wire)
                    wire = render(parsed.form, parsed.args)
                s = Scope()
                s.sim.settings |= {"CTT": "COUNt", "DELTa MODe": "TIMe"}
                if wire == "VDELta?":
                    s.sim.settings["DELTa MODe"] = "VOLts"
                began, said = s.clock.now, s.ask(wire)
                assert not set(s.sim.events) - {550, 205}, (wire, s.sim.events)
                if form is entry.query:
                    assert said != "\xff" and len(said) <= form.max_bytes, wire
                    assert s.clock.now - began < form.deadline_s, wire
