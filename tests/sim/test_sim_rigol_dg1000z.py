"""The simulated Rigol DG1000Z, against Rigol's guides and what owners have measured."""

from conftest import FakeClock

from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z

# What happens to CH1 of a DG1062Z, then a question right behind it, its answer, and the
# frequency at the socket then. A number is seconds, and a word is set at the panel.
STORIES = """:SOUR1:FREQ 2000 ; 0.1 ; :OUTP1 ON | SOUR1:FREQ? | 2.000000E+03 | 1000.0
:SOUR1:FREQ 2000 ; 0.4 ; :OUTP1 ON ; 0.1 | :OUTP1? | ON | 2000.0
on ; :SOUR1:FUNC SQU ; :OUTP1 OFF | :OUTP1? | None | None
on ; :SOUR1:FUNC SQU ; 0.3 ; :SOUR1:FREQ 9 ; 0.1 | :FREQ? | 1.000000E+03 | 1000.0
on ; :SOUR1:FREQ 2000 ; :OUTP1 OFF | :OUTP1? | ON | 2000.0
on ; :SOUR1:VOLT:OFFS 2.1 | :SOUR1:VOLT:OFFS? | 2.100000E+00 | None
on held ; :SOUR1:VOLT:OFFS 2.1 | :SOUR1:VOLT:RANG:AUTO? | OFF | 1000.0
gated gate ; :OUTP1 OFF | :OUTP1:MODE? | GATED | 1000.0
gated negative | :OUTP1? | OFF | 1000.0
:VOLT:OFFS -30 ; 1 ; :VOLT 10 | :VOLT:OFFS? | 5.000000E+00 | None
:VOLT 30 ; 1 ; :FREQ 30000000 ; 1 ; :OUTP1:LOAD 50 | :VOLT:HIGH? | 2.500000E+00 | None
:VOLT 30 ; 1 ; :FREQ 30000001 ; 1 ; :FREQ 1 | :VOLT? | 5.000000E+00 | None
on ; :SWE:STAT ON | :SWE:STAT? | None | 1000.0
on ; :SWE:STAT ON ; 0.4 ; :FUNC SQU ; 0.4 | :SWE:STAT? | ON | 1000.0
on ; :SWE:STAT ON ; 0.4 ; :SWE:TRIG:SOUR EXT ; 0.1 | :SWE:TRIG:SOUR? | EXT | 1000.0
:BURS ON ; 0.4 ; :BURS:NCYC 100 | :BURS:INT:PER? | 1.000020E-01 | None
on ; :MOD ON ; 0.4 | :MOD:TYPE? | AM | 1000.0
on ; :FM:STAT ON ; 0.4 | :MOD:TYPE? | FM | 1000.0
:FREQ 60000000 ; 1 ; :FM 500 ; 1 ; :FM:STAT ON ; 1 | :VOLT? | 2.000000E+00 | None
:BURS:NCYC 900000 | :BURS:NCYC? | 5.000000E+05 | None
:FREQ:STAR 5000 ; 0.1 | :FREQ:STOP? | 1.000000E+03 | None
:VOLT 30 ; 1 ; :FREQ:STAR 20000000 ; 1 ; :SWE:STAT ON ; 1 | :VOLT? | 1.000000E+01 | None"""


def test_what_an_output_gives_and_what_it_answers():
    for story in STORIES.splitlines():
        steps, asked, said, frequency = story.split(" | ")
        clock = FakeClock()
        sim = SimRigolDG1000Z("DG1062Z", clock=clock.monotonic)
        for step in [*steps.split(" ; "), asked]:
            if ":" in step:
                sim.handle(step.encode())
            elif step[0].isdigit():
                clock.sleep(float(step))
            else:
                sim.panel_set("CH1", **dict.fromkeys(step.split(), True))
        assert str((now := sim.at_socket("CH1")) and now.frequency) == frequency, story
        clock.sleep(1)
        answer = sim.next_transfer(999)
        assert str(answer and answer[0].decode().strip()) == said, story
