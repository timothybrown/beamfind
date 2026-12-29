"""The simulated E3631A, against its guide and the guesses made where that is silent
(``SIM_ASSUMPTIONS``)."""

from dataclasses import replace

from conftest import FakeClock, sim_assumptions

from beamfind.sim.hp_e3631a import NAMES, SimE3631A, SimLineE3631A
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.serial import LineFraming, LineSettings
from tests.catalog.test_hp_e3631a_catalog import said

SIM_ASSUMPTIONS = sim_assumptions("hp_e3631a")
LINE = LineSettings(9600, 8, "none", 2, "none", LineFraming(b"\n", (), None))


def volts(sim):
    return [round(sim.measured(name)[0], 4) for name in NAMES]


def test_one_switch_is_for_all_three_and_n25v_goes_below_zero():
    sim = SimE3631A(clock=FakeClock().monotonic)
    sim.ohms["P6V"] = 2
    for text in ("VOLT 5", "CURR 1", "INST P25V", "VOLT 5", "INST N25V", "VOLT 12"):
        said(sim, text)
    assert said(sim, "SYST:ERR?") == '-222,"Data out of range"'
    assert said(sim, "VOLT?") == "+0.00000000E+00"
    said(sim, "VOLT -12")
    assert volts(sim) == [-0.1, -0.5, 0.5]
    sim.hear(b"OUTP?\n", True)  # and nobody reads the answer
    said(sim, "OUTP ON")
    # P6V's load takes all of its amps, and 5 V isn't a whole number of P25V's steps.
    assert volts(sim) == [2, 4.9995, -12]
    assert said(sim, "OUTP?") == "0" and sim.say(256, 5)[1] == b"1\n"
    register = "STAT:QUES:INST:ISUM{}:COND?"
    assert [said(sim, register.format(n)) for n in (1, 2, 3)] == ["+1", "+2", "+2"]
    said(sim, "OUTP:TRAC ON")
    assert volts(sim) == [2, 4.9995, -4.9995] and said(sim, "OUTP:TRAC?") == "1"
    said(sim, "VOLT -3")
    assert volts(sim) == [2, 3, -3]
    sim.output_key()
    assert said(sim, "OUTP?") == "0" and volts(sim) == [-0.1, -0.5, 0.5]


def test_a_trigger_waits_unseen_and_a_recall_turns_the_outputs_on():
    clock = FakeClock()
    sim = SimE3631A(clock=clock.monotonic)
    # As if 0 V were stored, whatever is set, until a level is, or on the other side none.
    said(sim, "VOLT 1")
    assert said(sim, "VOLT:TRIG?") == "+0.00000000E+00"
    sim.wakes_stored = False
    sim.power_cycle()
    said(sim, "VOLT 1")
    assert said(sim, "VOLT:TRIG?") == "+1.00000000E+00"
    # The first keeps its own levels and its time, whatever is stored and started after it.
    for text in ("VOLT:TRIG 5", "CURR:TRIG 0.2", "TRIG:DEL 60", "INIT", "*TRG"):
        sim.other(text)
    for text in ("VOLT:TRIG 3", "INIT", "TRIG:DEL 90", "*TRG"):
        sim.other(text)
    for text in ("VOLT 2", "OUTP ON"):
        said(sim, text)
    pending = said(sim, "VOLT:TRIG?"), said(sim, "CURR:TRIG?")
    assert pending == ("+3.00000000E+00", "+2.00000000E-01")
    said(sim, "INST P25V")
    for wait, p6v in ((59, 2), (5, 5), (30, 3)):
        clock.sleep(wait)
        assert volts(sim) == [p6v, 0, 0]
    [last] = sim.log[-1:]
    assert (last.origin, last.detail, last.channel) == ("supply", "volts", "P6V")
    assert (last.old, last.new, last.t) == (5, 3, clock.now - 4)
    sim.store(1)
    said(sim, "INST P6V")
    said(sim, "VOLT 0")
    said(sim, "OUTP OFF")
    sim.recall(1)
    assert volts(sim) == [3, 0, 0] and sim.now.selected == "P25V"
    sim.recall(2)
    assert not sim.now.output and sim.now.amps["P6V"] == 5
    sim.output_key()
    sim.power_cycle()
    assert said(sim, "OUTP?") == "0"


def test_a_serial_line_is_silent_in_local_and_an_answer_waits_for_dtr():
    clock = FakeClock()
    sim = SimLineE3631A(clock=clock.monotonic)
    port = SimSerialPort(sim, LINE, clock=clock.monotonic, sleep=clock.sleep)
    port.timeout = 1
    assert not sim.line_settings_match(replace(LINE, stop_bits=1))

    def asked(text, size=80):
        port.write(f"{text}\n".encode())
        return port.read(size)

    assert asked("*IDN?") == asked("OUTP ON") == b"" and not sim.now.output
    assert asked("SYST:REM") == b""
    assert asked("SYST:ERR?") == b'+550,"Command not allowed in local"\r\n'
    asked("OUTP ON")
    assert asked("OUTP?") == b"1\r\n"
    # Cut off in the middle. The rest comes with DTR, and an OFF counts only after it.
    assert asked("*IDN?", 7) == b"HEWLETT"
    sim.computer_ready(False)
    port.reset_input_buffer()
    assert port.read(80) == b""
    sim.computer_ready(True)
    assert port.read(80).endswith(b"-5.0-1.0\r\n")
    asked("OUTPut OFF")
    assert asked("OUTP?") == b"0\r\n" and not sim.now.output
    sim.local()
    assert asked("OUTP?") == b""
