"""OEL1520 over front USB, as the bench showed on 2026-12-21 at V1.5.0."""

from conftest import FakeClock

from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.owon_oel import LINE_FRAMING
from beamfind.transports.serial import LineSettings

LINE_SETTINGS = LineSettings(115200, 8, "none", 1, "none", LINE_FRAMING)
IDN = b"OWON,OEL1520,1234567,FV:V1.5.0\n"


class Load:
    def __init__(self, **kwargs):
        self.clock = FakeClock()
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

    def send(self, *commands):
        for command in commands:
            assert self.exchange(command, 0.250) == b"", command


def test_identity_framing_and_reply_formats():
    load = Load()
    load.port.write(b"*idn?\r")
    assert load.read(0.020) == IDN
    load.send("syst:rem")
    load.port.write(b"inp?\r\n")
    assert load.read(0.020) == b"OFF\n"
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
    load.send("FUNC RES", "RES 12.345")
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
    load = Load()
    assert load.exchange("SYST:REM", 0.020) == b""
    assert load.exchange("INP?", 0.230) == b"OFF\n"
    load.send("CURR 0.05")
    assert load.exchange("CURR?") == b"0.050\n"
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
    load.port.write(b"*ID")
    load.clock.sleep(0.099)
    assert load.exchange("N?") == IDN
