"""OEL1520 over front USB, as the bench showed on 2026-12-21 at V1.5.0."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from conftest import FakeClock

from beamfind.sim.owon_oel import SIM_ASSUMPTIONS, SimEvent, SimOwonOEL
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.owon_oel import LINE_FRAMING
from beamfind.transports.serial import LineSettings

LINE_SETTINGS = LineSettings(115200, 8, "none", 1, "none", LINE_FRAMING)
IDN = b"OWON,OEL1520,1234567,FV:V1.5.0\n"


class Load:
    def __init__(self, start=1000.0, **kwargs):
        self.clock = FakeClock(start=start)
        self.sim = SimOwonOEL(clock=self.clock.monotonic, **kwargs)
        self.reopen()

    def reopen(self):
        self.port = SimSerialPort(
            self.sim, LINE_SETTINGS, clock=self.clock.monotonic, sleep=self.clock.sleep
        )

    def read(self, after):
        self.clock.sleep(after)
        return self.port.read(1024)

    def exchange(self, text, wait=0.030):
        self.port.write(text.encode("ascii") + b"\n")
        return self.read(wait)

    def change(self, command, phase_ms):
        """Start a change at a chosen offset into the 100 ms sample period."""
        self.clock.sleep((phase_ms / 1000 - self.clock.now) % 0.100)
        self.changed_at = self.clock.now
        self.port.write(command.encode("ascii") + b"\n")

    def query_at(self, delay_ms, command):
        self.clock.sleep(self.changed_at + delay_ms / 1000 - self.clock.now)
        return self.exchange(command)

    def amps_at(self, delay_ms):
        return float(self.query_at(delay_ms, "MEAS:CURR?"))

    def send(self, *commands):
        for command in commands:
            assert self.exchange(command, 0.250) == b"", command


def test_identity_framing_and_reply_formats():
    load = Load()
    load.port.write(b"*idn?\r")
    assert load.read(0.020) == IDN
    load.send("syst:rem")
    load.port.write(b"inp?\r\n")
    assert load.read(0.030) == b"OFF\n"
    assert load.exchange("*IDN?") == IDN
    assert load.exchange("FUNC?") == b"current\n"
    assert load.exchange("MODE?") == b"0\n"
    assert load.exchange("SYST:SENS?") == b"OFF\n"
    assert load.exchange("INP:SHOR?") == b"OFF\n"
    assert load.exchange("CURR?") == b"0.000\n"
    assert load.exchange("RES?") == b"1000.00\n"
    assert load.exchange("VOLT:PROT?") == b"155.000\n"
    assert load.exchange("CURR:PROT?") == b"22.000\n"
    assert load.exchange("POW:PROT?") == b"320.000\n"
    assert load.exchange("CURR:LIM?") == b"21.000\n"
    assert load.exchange("VOLT:ON?") == b"\n"
    assert load.exchange("*OPC?") == b"V2.12.2B.1C.D\n"
    assert load.exchange("MEAS:ALL:INFO?", 2) == b"0.000,0.000,0.000,OFF,OFF,OFF\n"
    assert load.exchange("*IDN?") == IDN

    other = Load(model="OEL8512B", firmware="V9")
    assert other.exchange("*IDN?") == b"OWON,OEL8512B,1234567,FV:V9\n"
    other.send("SYST:REM")
    assert other.exchange("INP?") == b""
    other.sim.set_source(5, 0.2)
    other.sim.panel_set_level("VOLT", 4)
    other.sim.panel_on_off()
    other.sim.panel_shift_on_off()
    assert other.read(2) == b""
    assert not other.sim.remote and not other.sim.input_on
    assert other.sim.trip is None
    assert all(e.origin == "server" for e in other.sim.log)


def test_local_answers_only_idn_and_ignores_sets():
    load = Load()
    assert load.exchange("*IDN?") == IDN
    assert load.exchange("INP?") == b"\n"
    assert load.exchange("MEAS:ALL:INFO?") == b"\n"
    load.send("INP 1", "CURR 0.4", "SYST:REM")
    assert load.exchange("CURR?") == b"0.000\n"
    assert load.exchange("INP?") == b"OFF\n"
    load.sim.lose_next_reply()
    assert load.exchange("INP?", 2) == b""
    assert load.exchange("INP?") == b"OFF\n"
    load.send("SYST:LOC")
    assert load.exchange("FUNC?") == b"\n"
    assert load.exchange("*IDN?") == IDN


def test_sets_are_silent_and_bad_values_get_err_or_zero():
    load = Load()
    load.send("SYST:REM", "CURR 0.1235")
    assert load.exchange("CURR?") == b"0.123\n"
    assert load.exchange("CURR -1", 0.250) == b"ERR\n"
    assert load.exchange("CURR 25", 0.250) == b"ERR\n"
    assert load.exchange("CURR?") == b"0.123\n"
    assert load.exchange("QXZ?") == b"ERR\n"
    assert load.exchange("SYST:ERR?") == b"0x0000\n"
    load.send("CURR abc")
    assert load.exchange("CURR?") == b"0.000\n"
    load.send("FUNC VOLT", "VOLT +4.0", "VOLT 1_0")
    assert load.exchange("VOLT?") == b"0.000\n"
    load.send("VOLT:PROT 1e1", "CURR:PROT nan", "POW:PROT inf", "CURR:LIM 1 2")
    assert load.exchange("VOLT:PROT?") == b"0.000\n"
    assert load.exchange("CURR:PROT?") == b"0.000\n"
    assert load.exchange("POW:PROT?") == b"0.000\n"
    assert load.exchange("CURR:LIM?") == b"0.000\n"
    load.send("FUNC RES", "RES +12.345")
    assert load.exchange("RES 1e2", 0.250) == b"ERR\n"
    assert load.exchange("RES abc", 0.250) == b"ERR\n"
    assert load.exchange("RES?") == b"12.35\n"

    load.send("CURR:PROT 0.1235", "VOLT:PROT 1.2345", "POW:PROT 0.1234")
    assert load.exchange("CURR:PROT 50", 0.250) == b"ERR\n"
    assert load.exchange("CURR:PROT?") == b"0.123\n"
    assert load.exchange("VOLT:PROT?") == b"1.235\n"
    assert load.exchange("POW:PROT?") == b"0.123\n"
    load.send("CURR:PROT 0", "CURR:RANG 2", "VOLT:RANG 15")
    assert load.exchange("CURR:PROT?") == b"0.000\n"
    assert load.exchange("CURR:RANG?") == b"1\n"
    assert load.exchange("VOLT:RANG?") == b"1\n"


def test_a_write_too_soon_after_a_write_is_dropped():
    # Match the transport's absolute deadlines after a write and a reply.
    late = Load(start=100_000_000)
    assert late.exchange("SYST:REM", 0.020) == b""
    assert late.exchange("INP?", 0.010) == b"OFF\n"
    late.clock.sleep(0.020)
    assert late.exchange("MEAS:ALL:INFO?") == b"0.000,0.000,0.000,OFF,OFF,OFF\n"

    load = Load()
    load.port.write(b"SYST:REM\nINP?\n")
    assert load.read(0.020) == b""
    assert load.sim.log[-1].kind == "lost"
    assert load.exchange("INP?", 0.029) == b"OFF\n"
    assert load.exchange("FUNC?", 0.201) == b""
    assert load.exchange("INP 1", 0.020) == b""
    assert load.exchange("MEAS:CURR?") == b"0.000\n"
    assert load.exchange("INP?", 0.200) == b"ON\n"
    load.port.write(b"INP 0\nINP?\n")
    assert load.read(0.020) == b""
    assert load.sim.log[-1].kind == "lost"
    assert load.exchange("MEAS:CURR?", 0.230) == b"0.000\n"
    assert load.exchange("INP?") == b"OFF\n"
    # A pending reply to an earlier query cannot shorten the stop's gap.
    load.send("INP 1")
    load.port.write(b"INP?\nINP 0\n")
    assert load.read(0.030) == b"ON\n"
    assert load.exchange("INP?", 0.220) == b""
    assert load.exchange("INP 0", 0.249) == b""
    assert load.exchange("INP?") == b""
    load.send("SYST:LOC")
    assert load.exchange("SYST:REM", 0.020) == b""
    assert load.exchange("INP?", 0.230) == b"OFF\n"
    load.send("CURR 0.05")
    assert load.exchange("CURR?") == b"0.050\n"
    assert load.exchange("CURR:PROT 0.5", 0.050) == b""
    assert load.exchange("INP?", 0.200) == b""
    assert load.exchange("CURR:PROT 1", 0.020) == b""
    assert load.exchange("MEAS:ALL:INFO?", 0.230) == b""
    assert load.exchange("CURR 0.055", 0.020) == b""
    load.send("CURR 0.06")
    assert load.exchange("CURR?") == b"0.060\n"
    assert load.exchange("CURR 0.07", 0.020) == b""
    load.send("CURR:PROT 0.5")
    assert load.exchange("CURR?") == b"0.070\n"
    assert load.exchange("CURR:PROT?") == b"0.500\n"

    assert load.exchange("CURR 0.08", 0.019) == b""
    load.send("CURR 0.09")
    assert load.exchange("CURR?") == b"0.080\n"
    assert load.exchange("CURR 0.1", 0.249) == b""
    load.send("FUNC RES")
    assert load.exchange("FUNC?") == b"current\n"
    load.send("INP 1", "SYST:LOC")
    assert load.exchange("SYST:REM", 0.249) == b""
    load.send("INP 0")
    assert load.exchange("INP?") == b"ON\n"
    assert [e.detail for e in load.sim.log if e.kind == "dropped"] == [
        "CURR 0.09",
        "FUNC RES",
        "INP 0",
    ]

    load.port.write(b"*ID")
    load.clock.sleep(0.100)
    assert load.exchange("N?") == b""
    assert load.exchange("*IDN?") == IDN
    assert [e.detail for e in load.sim.log if e.kind == "partial"] == ["*ID"]
    # A complete stop arriving where the tail would go must be visible too.
    load.port.write(b"CURR ")
    load.clock.sleep(0.100)
    load.send("INP 0")
    assert load.sim.log[-1].kind == "dropped"
    assert load.sim.log[-1].detail == "INP 0"
    assert load.exchange("INP?") == b"ON\n"
    load.port.write(b"*ID")
    load.clock.sleep(0.099)
    assert load.exchange("N?") == IDN

    load.send("INP 0", "CURR 1")
    load.port.write(b"*ID")
    load.clock.sleep(0.100)
    assert load.exchange("CURR 0.05", 0.010) == b""
    assert load.exchange("INP 1", 0.240) == b""
    load.send("INP 1")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("CURR?") == b"1.000\n"

    # Even a pair that started in CC with the input off can end up live.
    load.send("INP 0")
    assert load.exchange("CURR 0.1", 0.100) == b""
    load.sim.panel_shift_on_off()
    load.sim.panel_on_off()
    load.sim.panel_shift_on_off()
    load.send("CURR 0.2")
    assert load.exchange("INP?") == b"ON\n"
    assert load.exchange("CURR?") == b"0.100\n"


def test_the_source_model_in_each_mode():
    def check_steps(phase_ms):
        cc = Load()
        cc.sim.set_source(5, 0.2)
        cc.send("SYST:REM", "CURR 0.1")
        cc.change("INP 1", phase_ms)
        assert cc.amps_at(20) == 0
        assert cc.amps_at(251) >= 0.026
        assert cc.amps_at(350) >= 0.094
        assert cc.amps_at(450) == 0.100

        cc.change("CURR 0.15", phase_ms)
        assert cc.amps_at(119) >= 0.134
        assert cc.amps_at(217) == 0.150
        cc.clock.sleep(0.010)
        cc.change("CURR 0.1", phase_ms)
        assert cc.amps_at(21) == 0.150
        assert cc.amps_at(153) >= 0.111
        assert cc.amps_at(251) == 0.111
        assert cc.amps_at(351) == 0.100

    load = Load()
    load.sim.set_source(volts=5, current_limit=0.2, lead_ohms=0.06)
    load.send("SYST:REM", "CURR 0.05", "INP 1")
    assert 0 < float(load.exchange("MEAS:CURR?")) < 0.05
    load.clock.sleep(0.170)
    assert load.exchange("MEAS:ALL:INFO?") == b"4.997,0.050,0.250,OFF,OFF,OFF\n"
    load.change("CURR 0.1", 90)
    assert load.amps_at(20) == 0.050
    assert load.amps_at(118) >= 0.091
    assert load.amps_at(217) == 0.100
    assert load.amps_at(250) == 0.100
    assert load.exchange("MEAS:VOLT?") == b"4.994\n"
    load.change("INP 0", 90)
    # The latest tick at this phase is 210 ms after the stop.
    assert load.amps_at(250) == 0.035
    assert load.amps_at(318) == 0
    load.send("CURR:LIM 0.08", "FUNC RES", "RES 50", "INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("CURR:LIM?") == b"0.080\n"
    assert load.exchange("MEAS:CURR?") == b"0.100\n"
    load.send("INP 0", "FUNC POW", "POW 0.5", "INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("MEAS:POW?") == b"0.500\n"
    assert load.exchange("MEAS:CURR?") == b"0.100\n"
    load.send("INP 0", "FUNC VOLT", "VOLT 4")
    # The two CV starts on the bench reached their first nonzero readings
    # at different times. Exercise both phases of the simulated sample clock.
    load.change("INP 1", 50)
    assert load.query_at(166, "MEAS:ALL:INFO?").split(b",")[1] == b"0.046"
    assert load.amps_at(386) == 0.095
    assert load.amps_at(496) == 0.145
    assert load.amps_at(679) == 0.194
    assert load.amps_at(788) == 0.200
    assert load.query_at(971, "MEAS:ALL:INFO?") == b"4.000,0.200,0.800,OFF,OFF,OFF\n"

    load.send("INP 0")
    load.change("INP 1", 0)
    assert load.query_at(204, "MEAS:ALL:INFO?").split(b",")[1] == b"0.025"
    assert load.amps_at(313) == 0.080
    assert load.amps_at(496) == 0.129
    assert load.amps_at(606) == 0.179
    assert load.query_at(788, "MEAS:ALL:INFO?").startswith(b"4.324,0.203,")
    assert load.amps_at(898) == 0.200

    # CV need not draw when the source is below the setpoint.
    load.send("INP 0")
    load.clock.sleep(0.100)
    load.sim.set_source(3, 0.2)
    load.clock.sleep(0.250)
    load.send("INP 1")
    assert load.exchange("MEAS:CURR?") == b"0.000\n"

    check_steps(0)
    check_steps(90)


def test_only_inp_0_or_a_trip_turns_the_input_off():
    def check_stop(phase_ms):
        cc = Load()
        cc.sim.set_source(5, 0.2)
        cc.send("SYST:REM", "CURR 0.1", "INP 1")
        cc.clock.sleep(0.250)
        cc.change("INP 0", phase_ms)
        assert cc.amps_at(21) == 0.100
        assert cc.amps_at(120) == 0.100
        assert cc.amps_at(218) == 0.035
        assert cc.amps_at(318) == 0

    check_stop(90)
    check_stop(0)

    load = Load()
    load.sim.set_source(5, 0.2)
    load.send("SYST:REM", "CURR 0.1", "INP 1", "SYST:LOC")
    load.send("INP 0", "SYST:REM")
    assert load.exchange("INP?") == b"ON\n"
    load.port.close()
    load.reopen()
    assert load.exchange("INP?") == b"ON\n"
    load.port.hung_up = True
    assert load.port.in_waiting and load.port.read(1) == b""
    load.reopen()
    assert load.exchange("INP?") == b"ON\n"
    load.sim.set_source(0, 0.2)
    load.clock.sleep(0.350)
    assert load.exchange("MEAS:ALL:INFO?") == b"0.000,0.000,0.000,OFF,OFF,OFF\n"
    assert load.exchange("INP?") == b"ON\n"
    load.sim.set_source(5, 0.2)
    load.clock.sleep(0.350)
    assert load.exchange("MEAS:CURR?") == b"0.100\n"
    load.send("INP 0")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("MEAS:VOLT?") == b"5.000\n"

    load.send("VOLT:PROT 6", "INP 1")
    load.clock.sleep(0.250)
    start = load.clock.now
    # Keep changing the source faster than the 100 ms sampling interval.
    for step in range(8):
        load.sim.set_source(7 + 0.1 * (step % 2), 0.2)
        load.clock.sleep(0.050)
    assert float(load.exchange("MEAS:VOLT?")) > 6
    assert load.exchange("INP?") == b"OFF\n"
    trip = next(e for e in load.sim.log if e.kind == "trip")
    assert 0 < trip.t - start <= 0.101
    assert trip.t == round(trip.t, 1)
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",ON,OFF,OFF\n")

    # At long host uptimes, rounding must not put two samples on one tick.
    load = Load(start=10_000_000)
    load.send("SYST:REM")
    load.clock.sleep(0.400)
    load.sim.set_source(5, 0.2)
    load.clock.sleep(0.080)
    assert 0 < float(load.exchange("MEAS:VOLT?")) < 5
    load.clock.sleep(0.050)
    assert load.exchange("MEAS:VOLT?") == b"5.000\n"


def test_a_reader_sees_the_whole_input_change_during_an_exchange(monkeypatch):
    load = Load()
    load.send("SYST:REM")
    sim = load.sim
    writing, read = Event(), Event()
    change_input = sim._input

    def pause_before_switching(*args):
        # The write is logged, but its effect is still to come.
        writing.set()
        read.wait(0.050)
        change_input(*args)

    def observe():
        assert writing.wait(0.250)
        state = sim.input_on, sim.trip, sim.log[-1].kind
        read.set()
        return state

    monkeypatch.setattr(sim, "_input", pause_before_switching)
    with ThreadPoolExecutor(max_workers=1) as reader:
        state = reader.submit(observe)
        load.send("INP 1")
        assert state.result() == (True, None, "input")
    assert load.exchange("INP?") == b"ON\n"


def test_output_is_lost_with_the_cable_out_or_the_port_closed():
    load = Load()
    sim = load.sim
    sim.set_source(5, 0.2)
    load.send("SYST:REM", "CURR 0.1", "INP 1")
    load.port.write(b"INP?\n")
    load.clock.sleep(0.030)
    sim.gone = True
    sim.gone = False
    assert load.read(0) == b""
    load.port.write(b"INP?\n")
    sim.gone = True
    sim.gone = False
    assert load.read(0.030) == b""
    assert load.exchange("INP?") == b"ON\n"

    load.port.write(b"VOLT:PROT 4\n")
    sim.gone = True
    load.clock.sleep(2)
    sim.gone = False
    assert sim.trip == "VOLT" and not sim.input_on
    assert load.exchange("INP?") == b"OFF\n"

    sim.gone = True
    sim.power_cycle()
    load.clock.sleep(2)
    sim.gone = False
    assert load.exchange("INP?") == b"\n"

    sim.switch_off()
    load.port.close()
    sim.switch_on()
    load.clock.sleep(2)
    load.reopen()
    assert load.read(0) == b""

    load.port.write(b"*IDN?\n")
    load.port.close()
    load.clock.sleep(0.005)
    load.reopen()
    assert load.read(0) == b""
    assert load.read(0.010) == IDN

    load.port.close()
    sim.power_cycle()
    load.clock.sleep(0.5)
    load.reopen()
    assert load.read(0) == b"z\n"
    assert load.read(1).startswith(b"enter rtos \n")
    assert load.exchange("*IDN?") == IDN


@pytest.mark.parametrize(
    "setting, protection, flags",
    [
        ("CURR 0.100", "CURR:PROT 0.100", b"OFF,ON,OFF"),
        ("CURR 0.100", "VOLT:PROT 4.992", b"ON,OFF,OFF"),
        ("CURR 0.100", "POW:PROT 0.499", None),
        ("POW 0.499", "POW:PROT 0.499", None),
    ],
)
def test_protection_at_the_displayed_level(setting, protection, flags):
    load = Load()
    # The terminal voltage rounds up to the displayed level.
    load.sim.set_source(5, 0.2, lead_ohms=0.084)
    load.send("SYST:REM", "FUNC " + setting.split()[0], setting, "INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("MEAS:ALL:INFO?") == b"4.992,0.100,0.499,OFF,OFF,OFF\n"
    load.change(protection, 50)
    load.clock.sleep(0.100)
    assert load.sim.input_on == protection.startswith(("CURR", "POW"))
    if flags is None:
        # Only CC was tried on the bench. CP keeps the same assumption.
        load.clock.sleep(4.900)
        assert load.exchange("INP?") == b"ON\n"
        assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    else:
        load.clock.sleep(0.150)
        assert load.exchange("INP?") == b"OFF\n"
        assert load.exchange("MEAS:ALL:INFO?").endswith(b"," + flags + b"\n")


def test_ocp_below_the_draw_at_turn_on():
    load = Load()
    load.sim.set_source(5, 0.2)
    load.send("SYST:REM", "CURR:PROT 0.05", "CURR 0.100")
    load.change("INP 1", 50)
    assert load.query_at(147, "MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    assert load.query_at(183, "MEAS:ALL:INFO?").endswith(b",OFF,ON,OFF\n")
    assert not load.sim.input_on


def test_a_trip_survives_inp_0_and_clears_on_panel_or_remote_turn_on():
    load = Load()
    load.sim.set_source(5, 0.2, lead_ohms=0)
    load.send("SYST:REM", "CURR 0.1", "CURR:PROT 0", "VOLT:PROT 0")
    load.send("POW:PROT 0", "INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("MEAS:ALL:INFO?") == b"5.000,0.100,0.500,OFF,OFF,OFF\n"
    assert load.exchange("CURR:PROT 1", 0.020) == b""
    assert load.exchange("MEAS:ALL:INFO?", 0.230) == b""
    # Lowering a level without crossing the live reading was not probed.
    assert load.exchange("CURR:PROT 0.5", 0.020) == b""
    assert load.exchange("MEAS:ALL:INFO?", 0.230) == b""
    assert load.exchange("CURR:PROT 0.05", 0.020) == b""
    assert load.exchange("MEAS:ALL:INFO?", 0.230).startswith(b"5.000,0.100,")
    assert load.exchange("INP?") == b"OFF\n"
    load.clock.sleep(0.200)
    assert load.exchange("MEAS:ALL:INFO?") == b"5.000,0.000,0.000,OFF,ON,OFF\n"
    assert load.exchange("SYST:ERR?") == b"0x0000\n"
    load.clock.sleep(0.6)
    # The event belongs to the trip, even with no reader on the port.
    assert load.sim.log[-1].kind == "fault"
    assert load.read(0) == b"CH1 Output_Fault_Code 8"
    trip = next(e for e in load.sim.log if e.kind == "trip")
    fault = next(e for e in load.sim.log if e.kind == "fault")
    assert 0.6 <= fault.t - trip.t <= 0.851
    assert load.exchange("CURR:PROT 0.5", 0.050) == b""
    assert load.exchange("INP?", 0.200) == b"OFF\n"
    assert not any(
        e.kind == "input" and e.detail == "ON" and e.t >= trip.t for e in load.sim.log
    )
    load.send("INP 0")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,ON,OFF\n")
    load.send("SYST:LOC")
    load.sim.panel_on_off()
    assert load.sim.input_on
    assert load.sim.trip is None
    load.sim.panel_shift_on_off()
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    load.sim.panel_shift_on_off()
    load.sim.panel_on_off()
    load.sim.panel_shift_on_off()
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    load.send("INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("INP?") == b"ON\n"
    assert load.exchange("MEAS:ALL:INFO?") == b"5.000,0.100,0.500,OFF,OFF,OFF\n"

    load.send("INP 0", "VOLT:PROT 4")
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    load.port.write(b"INP 1\n")
    load.clock.sleep(0.250)
    assert not load.sim.input_on
    assert load.sim.trip == "VOLT"
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",ON,OFF,OFF\n")

    # A fresh trip after local turn-on shows only the new flag.
    assert load.read(1) == b"CH1 Output_Fault_Code 2"
    load.send("SYST:LOC")
    load.sim.panel_set_level("VOLT", 6)
    load.sim.panel_set_level("CURR", 0.05)
    load.sim.panel_on_off()
    load.clock.sleep(0.500)
    load.sim.panel_shift_on_off()
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,ON,OFF\n")
    assert load.read(1) == b"CH1 Output_Fault_Code 8"
    load.send("CURR:PROT 1", "INP 1")
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")


def test_the_fault_message_has_no_line_ending_and_can_land_either_side_of_a_reply():
    # A message already waiting between exchanges runs into the next voltage.
    load = Load()
    load.sim.set_source(4.996, 0.2, lead_ohms=0)
    load.send("SYST:REM", "CURR 0.1", "INP 1")
    load.clock.sleep(0.250)
    load.change("CURR:PROT 0.05", 50)
    assert load.query_at(250, "INP?") == b"OFF\n"
    load.clock.sleep(0.750)
    assert load.port.in_waiting == len(b"CH1 Output_Fault_Code 8")
    fault = next(e for e in load.sim.log if e.kind == "fault")
    assert 0.76 <= fault.t - load.changed_at <= 1.04
    assert load.exchange("MEAS:ALL:INFO?") == (
        b"CH1 Output_Fault_Code 84.996,0.000,0.000,OFF,ON,OFF\n"
    )

    load = Load()
    load.sim.set_source(5, 0.2, lead_ohms=0)
    load.send("SYST:REM", "CURR 0.1", "INP 1")
    load.clock.sleep(0.250)
    load.sim.fault_position = "after"
    load.send("POW:PROT 0.3")
    load.clock.sleep(0.600)
    assert load.port.in_waiting == 0
    assert load.exchange("MEAS:ALL:INFO?", 0.010) == (
        b"5.000,0.000,0.000,OFF,OFF,ON\nCH1"
    )
    assert load.read(0.010) == b""
    assert load.read(0.011) == b" Output_Fault_Code 16"
    load.send("POW:PROT 1", "INP 1")
    load.clock.sleep(0.250)
    load.sim.fault_position = "before"
    assert any(
        "fault_position" in row and "before" in row and "Not yet settled" in row
        for row in SIM_ASSUMPTIONS
    )
    load.send("VOLT:PROT 4")
    load.clock.sleep(0.550)
    assert load.port.in_waiting == 0
    assert load.exchange("MEAS:ALL:INFO?") == (
        b"CH1 Output_Fault_Code 25.000,0.000,0.000,ON,OFF,OFF\n"
    )
    assert load.exchange("INP?") == b"OFF\n"


def test_each_mode_keeps_its_setpoint_and_drops_one_for_another_mode():
    load = Load()
    load.send("SYST:REM", "CURR 0.1", "FUNC VOLT", "VOLT 1.2345", "CURR 0.7")
    assert load.exchange("FUNC?") == b"voltage\n"
    assert load.exchange("CURR?") == b"0.100\n"
    load.send("FUNC POW", "POW 0.5", "FUNC CURR", "VOLT 7")
    assert load.exchange("VOLT?") == b"1.235\n"
    assert load.exchange("POW?") == b"0.500\n"
    load.send("SYST:LOC")
    load.sim.panel_short()
    load.send("SYST:REM", "FUNC CURR", "FUNC RES", "CURR 0.2")
    assert load.exchange("INP:SHOR?") == b"ON\n"
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("FUNC?") == b"current\n"
    assert load.exchange("CURR?") == b"0.100\n"
    load.sim.set_source(5, 0.2)
    load.send("CURR:PROT 0.1", "INP 1")
    load.clock.sleep(0.250)
    assert load.exchange("MEAS:CURR?") == b"0.200\n"
    assert load.exchange("INP?") == b"ON\n"
    load.send("INP 0", "SYST:LOC")
    load.sim.panel_short()

    # Press Short during draw with the available current above the OCP level.
    load.send("SYST:REM", "CURR 0.05", "INP 1", "SYST:LOC")
    assert load.sim.input_on
    load.sim.panel_shift_on_off()
    assert load.exchange("MEAS:CURR?") == b"0.050\n"
    assert load.exchange("CURR:PROT?") == b"0.100\n"
    load.sim.panel_shift_on_off()
    load.sim.panel_short()
    load.clock.sleep(0.5)
    load.sim.panel_shift_on_off()
    assert load.exchange("INP:SHOR?") == b"ON\n"
    assert load.exchange("INP?") == b"ON\n"
    assert load.exchange("MEAS:ALL:INFO?") == b"0.000,0.200,0.000,OFF,OFF,OFF\n"
    assert not any(e.kind == "trip" for e in load.sim.log)
    load.send("INP 0", "SYST:LOC")
    load.sim.panel_short()
    load.send("SYST:REM", "CURR:PROT 1", "FUNC RES", "RES 100", "INP 1")
    assert load.exchange("FUNC?") == b"resistance\n"
    load.send("FUNC POW")
    assert load.exchange("FUNC?") == b"power\n"
    assert load.exchange("INP?") == b"ON\n"
    assert load.exchange("MEAS:CURR?") == b"0.100\n"
    assert load.exchange("RES?") == b"100.00\n"


def test_local_on_off_distinguishes_bench_and_manual():
    rows = [row for row in SIM_ASSUMPTIONS if "On/Off" in row]
    assert any("turns the input off" in row and "Settled on" in row for row in rows)
    assert any("turns the input on" in row and "Settled on" in row for row in rows)
    assert any("p. 21" in row and "Not yet settled" in row for row in SIM_ASSUMPTIONS)


def test_panel_actions_are_logged_apart_from_server_writes():
    load = Load()
    sim = load.sim
    start = load.clock.now
    sim.panel_set_level("CURR", 0.5)
    sim.panel_shift_on_off()
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("FUNC?") == b"current\n"
    assert load.exchange("CURR:PROT?") == b"0.500\n"
    written = load.clock.now
    load.send("CURR:PROT 1", "SYST:LOC")
    assert load.exchange("INP?") == b"\n"
    sim.panel_on_off()
    sim.panel_shift_on_off()
    sim.panel_on_off()
    assert load.exchange("INP?") == b"ON\n"
    sim.panel_shift_on_off()
    sim.panel_on_off()
    sim.panel_open_menu()
    assert sim.menu_open
    load.send("SYST:REM")
    assert not sim.menu_open
    assert load.exchange("INP?") == b"OFF\n"
    load.send("SYST:LOC")
    sim.panel_edit_setpoint(0.2)
    assert sim.editing == 0.2
    sim.panel_shift_on_off()
    assert sim.remote and sim.editing == 0.2
    sim.panel_shift_on_off()
    assert not sim.remote and sim.editing == 0.2
    load.send("SYST:REM")
    sim.panel_on_off()
    assert sim.editing is None
    assert load.exchange("CURR?") == b"0.000\n"
    load.send("SYST:LOC")
    assert not sim.input_on
    assert SimEvent(start, "panel", "level", "CURR:PROT 0.5") in sim.log
    assert SimEvent(written, "server", "write", "CURR:PROT 1") in sim.log
    assert [e.detail for e in sim.log if e.origin == "panel" and e.kind == "input"] == [
        "ON",
        "OFF",
    ]


def test_panel_mode_and_setpoint_change_the_draw_and_trip_clear_leaves_it_off():
    load = Load()
    sim = load.sim
    sim.set_source(5, 0.2, lead_ohms=0)
    sim.panel_short()
    sim.panel_set_mode("RES")
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "ignored", "mode")
    assert sim.mode == "CURR" and sim.short
    sim.panel_commit_setpoint(0.2)
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "ignored", "setpoint")
    sim.panel_short()
    load.send("SYST:REM", "FUNC RES", "RES 100", "FUNC CURR", "CURR 0.1", "INP 1")
    sim.panel_set_mode("RES")
    sim.panel_commit_setpoint(0.2)
    assert load.exchange("FUNC?") == b"current\n"
    assert load.exchange("CURR?") == b"0.100\n"
    load.clock.sleep(0.250)
    assert load.exchange("MEAS:CURR?") == b"0.100\n"
    load.send("SYST:LOC")

    sim.panel_set_mode("RES")
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "mode", "RES")
    load.clock.sleep(0.5)
    sim.panel_shift_on_off()
    assert load.exchange("MEAS:CURR?") == b"0.050\n"
    sim.panel_shift_on_off()
    sim.panel_edit_setpoint(50.004)
    sim.panel_commit_setpoint(50.004)
    assert sim.editing is None
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "setpoint", "RES 50.004")
    load.clock.sleep(0.5)
    sim.panel_shift_on_off()
    assert load.exchange("RES?") == b"50.00\n"
    assert load.exchange("MEAS:CURR?") == b"0.100\n"

    load.send("VOLT:PROT 4")
    assert sim.trip == "VOLT" and not sim.input_on
    sim.panel_clear_trip()
    assert sim.trip == "VOLT"
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "ignored", "clear_trip")
    sim.panel_shift_on_off()
    sim.panel_clear_trip()
    assert sim.log[-1] == SimEvent(load.clock.now, "panel", "clear_trip", "")
    assert sim.trip is None and not sim.input_on
    sim.panel_shift_on_off()
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    assert load.exchange("INP?") == b"OFF\n"


def test_a_power_cycle_prints_startup_lines_and_comes_back_local_with_the_input_off():
    load = Load()
    load.send("SYST:REM", "CURR 0.05", "CURR:LIM 10", "CURR:PROT 0.5")
    load.send("VOLT:PROT 100", "POW:PROT 100", "FUNC RES", "RES 50", "INP 1")
    assert load.exchange("INP?") == b"ON\n"
    load.sim.switch_off()
    assert load.exchange("*IDN?", 2) == b""
    assert load.exchange("INP?", 2) == b""
    load.sim.switch_on()
    assert load.read(0) == b"main.c(1016): CPU,CLK=240000000Hz\n"
    assert load.exchange("*IDN?") == b""
    assert load.read(0.160) == (
        b"main.c(1048): CPU,GET_CLK=240000000Hz\n"
        b"main.c(1049): Normal startup,Table=440,TXT=1024\n"
        b"main.c(1050): Date of build:(Jun  3 2026) Time: (20:31:34)\n"
        b"main.c(1051): LCD ID=0x4858552,MADCTL=0x0\n"
        b"main.c(1052): specialNum=0x55aa1357\n"
    )
    assert load.read(0.80) == b""
    assert load.read(0.050) == (
        b"enter rtos \nTask_machine(29): 0\nOS_init_task(43): OS_init_task\n"
    )
    assert load.exchange("SYST:REM", 1) == b""
    assert load.exchange("*IDN?") == IDN
    assert load.exchange("INP?") == b"\n"
    load.send("SYST:REM")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("FUNC?") == b"resistance\n"
    assert load.exchange("RES?") == b"50.00\n"
    assert load.exchange("CURR?") == b"0.050\n"
    assert load.exchange("CURR:LIM?") == b"10.000\n"
    assert load.exchange("CURR:PROT?") == b"0.500\n"
    assert load.exchange("VOLT:PROT?") == b"100.000\n"
    assert load.exchange("POW:PROT?") == b"100.000\n"
    assert load.exchange("MEAS:ALL:INFO?") == b"0.000,0.000,0.000,OFF,OFF,OFF\n"
    assert len([e for e in load.sim.log if e.kind == "startup"]) == 3

    load.send("FUNC VOLT", "VOLT 4", "FUNC POW", "POW 0.5", "FUNC RES")
    load.sim.set_source(5, 0.2, lead_ohms=0)
    load.send("VOLT:PROT 4", "INP 1")
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",ON,OFF,OFF\n")
    load.sim.power_cycle()
    assert load.read(2).endswith(b"OS_init_task(43): OS_init_task\n")
    assert load.exchange("INP?") == b"\n"
    load.send("SYST:REM")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("FUNC?") == b"resistance\n"
    assert load.exchange("CURR?") == b"0.050\n"
    assert load.exchange("VOLT?") == b"4.000\n"
    assert load.exchange("POW?") == b"0.500\n"
    assert load.exchange("VOLT:PROT?") == b"4.000\n"
    assert load.exchange("MEAS:ALL:INFO?") == b"5.000,0.000,0.000,OFF,OFF,OFF\n"

    load.send("VOLT:PROT 155", "FUNC CURR", "CURR 0.100", "INP 1")
    load.clock.sleep(0.250)
    load.send("CURR:PROT 0.05")
    assert load.read(1) == b"CH1 Output_Fault_Code 8"
    load.send("CURR:PROT 22", "INP 0", "FUNC VOLT", "VOLT 3", "FUNC POW", "POW 0.2")
    load.send("FUNC RES", "RES 50", "CURR:LIM 20")
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,ON,OFF\n")
    load.sim.power_cycle()
    assert load.read(2).endswith(b"OS_init_task(43): OS_init_task\n")
    assert not load.sim.remote and load.sim.trip is None
    load.send("SYST:REM")
    assert load.exchange("INP?") == b"OFF\n"
    assert load.exchange("MEAS:ALL:INFO?").endswith(b",OFF,OFF,OFF\n")
    assert load.exchange("FUNC?") == b"resistance\n"
    assert load.exchange("CURR?") == b"0.100\n"
    assert load.exchange("VOLT?") == b"3.000\n"
    assert load.exchange("POW?") == b"0.200\n"
    assert load.exchange("RES?") == b"50.00\n"
    assert load.exchange("CURR:LIM?") == b"20.000\n"
    assert any(
        "power cycle" in row and "OCP" in row and "Settled on" in row
        for row in SIM_ASSUMPTIONS
    )
