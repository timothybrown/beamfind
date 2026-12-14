"""SimDMM4020 and SimSerialPort: the simulated meter and the serial port it sits behind.

Each test cites where its behaviour comes from:
- "run 1", "run 2" or "run 3": the DMM4020 bench runs of 2026-12-13;
- "p. 4-22": the DMM4020 Users Manual (077-0364-02), whose chapter 4 and appendix A
  match the Fluke 8808A Users Manual's page for page;
- a SIM_ASSUMPTIONS entry, for what the bench hasn't settled.

The meter is reached as the server will reach it: through a SimSerialPort on a fake
clock, either with raw bytes or under the real SerialTransport.
"""

import copy
import dataclasses
import errno
import itertools
import re

import pytest
from conftest import FakeClock
from hypothesis import example, given, settings
from hypothesis import strategies as st

from beamfind.sim.fluke45 import SIM_ASSUMPTIONS, SimDMM4020, SimEvent
from beamfind.sim.serial_port import BLOCK_LIMIT_S, SimSerialPort
from beamfind.transports.base import (
    AmbiguousIO,
    DeviceGone,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.serial import (
    NO_ANSWER,
    LineFraming,
    LineSettings,
    SerialTransport,
)

SETTINGS = LineSettings(
    baud=9600,
    data_bits=8,
    parity="none",
    stop_bits=1,
    flow_control="none",
    framing=LineFraming(),
)
PROMPT = ReplyContract(ReplyKind.PROMPT, max_bytes=256, deadline_s=1.0)
IDENTITY = "TEKTRONIX, DMM4020, 1234567, 2.5 D2.0"  # run 1, with the placeholder
POWER_ON, COMMAND_ERROR, EXECUTION_ERROR, QUERY_ERROR = 128, 32, 16, 4
DEVICE_ERROR = 8

# The manual's table of the combinations the two displays allow (p. A-2): each
# secondary, and the primaries it can join. AC+DC takes none (p. 4-18); nor do
# continuity and diode, which the table leaves out.
PAIRS = {
    "VDC": {"VDC", "VAC", "ADC", "AAC"},
    "VAC": {"VDC", "VAC", "ADC", "AAC", "FREQ"},
    "ADC": {"VDC", "VAC", "ADC", "AAC"},
    "AAC": {"VDC", "VAC", "ADC", "AAC"},
    "FREQ": {"VAC", "FREQ"},
    "OHMS": {"OHMS"},
}
PRIMARIES = ("VDC", "VAC", "VACDC", "ADC", "AAC", "AACDC", "OHMS", "FREQ")
PRIMARIES += ("CONT", "DIODE")


def lines(raw: bytes) -> list[str]:
    """The lines in ``raw``, each of which must end in CR LF."""
    assert raw.endswith(b"\r\n") or not raw, raw
    return raw.decode("latin-1").split("\r\n")[:-1]


class Meter:
    """A SimDMM4020 on a fake clock, behind a SimSerialPort at ``settings``."""

    def __init__(self, settings: LineSettings = SETTINGS, **options) -> None:
        self.clock = FakeClock()
        self.settings = settings
        self.sim = SimDMM4020(clock=self.clock.monotonic, **options)
        self.port = self.open_port()

    def open_port(self) -> SimSerialPort:
        return SimSerialPort(
            self.sim, self.settings, clock=self.clock.monotonic, sleep=self.clock.sleep
        )

    def write(self, data: bytes) -> bytes:
        """Write ``data``; everything that has come back by now."""
        self.port.write(data)
        return self.waiting()

    def waiting(self) -> bytes:
        size = self.port.in_waiting
        return self.port.read(size) if size else b""

    def line(self, text: str | bytes) -> list[str]:
        """Send one line, ended CR LF; the lines that come back, the prompt last."""
        data = text if isinstance(text, bytes) else text.encode("latin-1")
        return lines(self.write(data + b"\r\n"))

    def ask(self, text: str) -> str:
        """The one reply to a query that succeeds."""
        *reply, prompt = self.line(text)
        assert prompt == "=>", (text, reply, prompt)
        [value] = reply
        return value

    def esr(self) -> int:
        return int(self.ask("*ESR?"))

    def transport(self, **options) -> SerialTransport:
        t = SerialTransport(
            self.open_port,
            SETTINGS,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            **options,
        )
        t.open()
        return t

    def transact(self, t: SerialTransport, command: str) -> bytes:
        t.send(command, self.clock.now + 5)
        return t.receive(PROMPT, self.clock.now + 5)


# --- The port -----------------------------------------------------------------------


def test_port_reads_as_pyserial_does():
    meter = Meter()
    port = meter.port
    assert port.timeout == 0 and port.write_timeout == 0  # as open_serial_port opens
    assert port.in_waiting == 0
    assert port.write(b"*IDN?\r\n") == 7
    assert port.writes == [b"*IDN?\r\n"]
    answer = f"{IDENTITY}\r\n=>\r\n".encode()
    assert port.in_waiting == len(answer)
    assert port.read(5) == answer[:5]
    port.timeout = 0.25
    start = meter.clock.now
    # Fewer bytes than asked for: what came, once the timeout has run out.
    assert port.read(500) == answer[5:]
    assert meter.clock.now == pytest.approx(start + 0.25)
    port.timeout = 0
    assert port.read(10) == b""
    assert meter.clock.now == pytest.approx(start + 0.25)  # timeout 0: at once
    port.write(b"SERIAL?\r\n")
    port.reset_input_buffer()
    assert port.in_waiting == 0


def test_port_read_with_no_timeout_waits_but_never_hangs():
    meter = Meter()
    meter.port.timeout = None
    meter.port.write(b"SERIAL?\r\n")
    assert meter.port.read(len(b"1234567\r\n=>\r\n")) == b"1234567\r\n=>\r\n"
    start = meter.clock.now
    with pytest.raises(AssertionError, match="no timeout"):
        meter.port.read(1)
    assert meter.clock.now - start == pytest.approx(BLOCK_LIMIT_S, abs=0.02)


class LateLine:
    """A SimLineDevice that sends ``data`` at ``due`` and hears nothing."""

    gone = False

    def __init__(self, due: float, data: bytes) -> None:
        self.due = due
        self.data = data

    def receive_bytes(self, data: bytes, now: float) -> None:
        pass

    def output(self, now: float) -> bytes:
        if now < self.due or not self.data:
            return b""
        data, self.data = self.data, b""
        return data

    def line_settings_match(self, settings: LineSettings) -> bool:
        return True


@pytest.mark.parametrize(("due_s", "read"), [(0.015, b""), (0.005, b"x")])
def test_port_read_takes_only_what_came_by_its_deadline(due_s, read):
    # A 10 ms read whose sleep wakes 10 ms late: a byte due after the deadline waits
    # for the next read; one due before it comes back.
    clock = FakeClock()

    def late_sleep(seconds: float) -> None:
        clock.sleep(seconds + 0.01)

    device = LateLine(clock.now + due_s, b"x")
    port = SimSerialPort(device, SETTINGS, clock=clock.monotonic, sleep=late_sleep)
    port.timeout = 0.01
    assert port.read(1) == read
    assert port.in_waiting == 1 - len(read)


def test_port_counts_the_ctrl_c_bytes_the_meter_sees():
    meter = Meter()
    meter.write(b"\x03")
    meter.write(b"*IDN?\r\n\x03\x03")
    assert meter.port.clear_calls == 3
    mismatched = Meter(dataclasses.replace(SETTINGS, baud=19200))
    mismatched.write(b"\x03")
    assert mismatched.port.clear_calls == 0  # the meter never heard it


def test_wrong_line_settings_deliver_nothing():
    # SIM_ASSUMPTIONS "Line settings": no byte crosses either way on a mismatch.
    for change in (
        {"baud": 19200},
        {"data_bits": 7},
        {"parity": "even"},
        {"stop_bits": 2},
        {"flow_control": "xonxoff"},
    ):
        meter = Meter(dataclasses.replace(SETTINGS, **change))
        assert meter.write(b"VAC\r\n*IDN?\r\n\x03") == b""
        meter.port.timeout = 0.5
        assert meter.port.read(1) == b""
        assert not [e for e in meter.sim.log if e.kind == "line"], change
        assert meter.sim.state.function == "VDC"
        with pytest.raises(TransportError, match=re.escape(NO_ANSWER)):
            meter.transport()
    # The same meter answers a port at its own settings.
    meter = Meter()
    assert meter.ask("*IDN?") == IDENTITY
    # A reply sent at 9600 baud is lost to a port reading at another speed.
    meter.port.write(b"*IDN?\r\n")
    other = SimSerialPort(
        meter.sim,
        dataclasses.replace(SETTINGS, baud=19200),
        clock=meter.clock.monotonic,
        sleep=meter.clock.sleep,
    )
    assert other.in_waiting == 0
    assert meter.port.in_waiting == 0


def test_unplugged_cable_raises_enodev_on_every_call_but_close():
    meter = Meter()
    meter.sim.gone = True
    port = meter.port
    for call in (
        lambda: port.write(b"*IDN?\r\n"),
        lambda: port.read(1),
        lambda: port.in_waiting,
        port.reset_input_buffer,
    ):
        with pytest.raises(OSError) as raised:
            call()
        assert raised.value.errno == errno.ENODEV
    port.close()
    meter.sim.gone = False
    assert meter.open_port().write(b"\x03") == 1


def test_unplugging_under_the_transport_is_device_gone():
    meter = Meter()
    t = meter.transport()
    meter.sim.gone = True
    with pytest.raises(DeviceGone):
        t.send("*IDN?", meter.clock.now + 5)


def test_closed_port_refuses():
    meter = Meter()
    meter.port.close()
    with pytest.raises(OSError) as raised:
        meter.port.read(1)
    assert raised.value.errno == errno.EBADF


def test_serial_transport_runs_over_the_sim():
    meter = Meter()
    t = meter.transport()  # its Ctrl-C got => (run 1)
    assert meter.transact(t, "*IDN?") == IDENTITY.encode()
    assert meter.transact(t, "VAC") == b""
    with pytest.raises(InstrumentRefused) as refused:
        meter.transact(t, "FOO")
    assert refused.value.prompt == "?>"
    t.clear(meter.clock.now + 5)
    assert meter.transact(t, "FUNC1?") == b"VAC"


# --- The link ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "identity"),
    [
        ("DMM4020", "TEKTRONIX, DMM4020, {}, 2.5 D2.0"),  # run 1
        ("8808A", "FLUKE, 8808A, {}, 2.5 D2.0"),  # 8808A manual p. 4-6
        ("45", "FLUKE, 45, {}, 1.0 D1.0"),  # the Fluke 45 manual's example
    ],
)
@pytest.mark.parametrize("serial", ["1234567", "7654321"])
def test_identity_per_model(model, identity, serial):
    meter = Meter(model=model, serial=serial)
    t = meter.transport()
    assert meter.transact(t, "*IDN?") == identity.format(serial).encode()
    assert meter.transact(t, "SERIAL?") == serial.encode()


def test_default_model_and_serial():
    assert Meter().ask("*IDN?") == IDENTITY


def test_unknown_model_refused():
    with pytest.raises(ValueError, match="model"):
        SimDMM4020("8846A")


@pytest.mark.parametrize("ending", [b"\r\n", b"\r", b"\n"])
def test_each_terminator_ends_a_line_once(ending):
    # Run 1: CR, LF and CR LF all work, and CR LF is one terminator.
    meter = Meter()
    assert lines(meter.write(b"*IDN?" + ending)) == [IDENTITY, "=>"]
    assert meter.write(b"\r\n") == b"=>\r\n"  # an empty line gets => (run 1)


def test_cr_and_lf_split_across_writes_are_one_terminator():
    meter = Meter()
    assert lines(meter.write(b"SERIAL?\r")) == ["1234567", "=>"]
    assert meter.write(b"\n") == b""
    assert lines(meter.write(b"\r\r")) == ["=>", "=>"]


def test_lower_case_is_accepted():
    meter = Meter()
    assert meter.ask("*idn?") == IDENTITY  # run 1
    assert meter.line("rate m") == ["=>"]
    assert meter.ask("Rate?") == "M"


def test_lines_written_together_run_in_order():
    # Run 2's retests: VAC then *IDN? in one write; both ran, answered in order.
    meter = Meter()
    assert lines(meter.write(b"VAC\r\n*IDN?\r\n")) == ["=>", IDENTITY, "=>"]
    assert meter.sim.state.function == "VAC"


def test_partial_line_completed_by_later_bytes_runs():
    # Run 1: *ID, then N? two seconds later, ran as *IDN?.
    meter = Meter()
    assert meter.write(b"*ID") == b""
    meter.clock.sleep(2.0)
    assert meter.waiting() == b""
    assert lines(meter.write(b"N?\r\n")) == [IDENTITY, "=>"]
    assert meter.esr() == POWER_ON  # nothing else: bit 7 from its power-up


def test_ctrl_c_clears_partial_line_and_answers_prompt():
    # Run 1: Ctrl-C answers => at once and clears a partial line. SIM_ASSUMPTIONS
    # "Link guesses": it changes no setting.
    meter = Meter()
    meter.line("RATE M")
    assert meter.write(b"*ID") == b""
    assert meter.write(b"\x03") == b"=>\r\n"
    assert meter.line("N?") == ["?>"]  # the *ID was dropped
    assert meter.ask("*IDN?") == IDENTITY
    assert meter.ask("RATE?") == "M"
    assert meter.write(b"\x03\r\n") == b"=>\r\n=>\r\n"  # run 1, Ctrl-C then CR LF
    [clear] = [e for e in meter.sim.log if e.kind == "clear"][:1]
    assert clear.detail["partial"] == "*ID"


def test_line_up_to_120_bytes_runs_and_a_longer_one_is_refused():
    # Run 1 sent 120 bytes of *IDN? and spaces; SIM_ASSUMPTIONS "Line length".
    meter = Meter()
    meter.esr()
    assert meter.line("*IDN?".ljust(120)) == [IDENTITY, "=>"]
    assert meter.line("RATE M".ljust(121)) == ["!>"]
    assert meter.esr() == DEVICE_ERROR
    assert meter.ask("RATE?") == "S"  # it didn't run
    assert meter.ask("*IDN?") == IDENTITY  # and the link is in step


def test_semicolon_runs_each_and_joins_replies():
    meter = Meter()
    assert meter.line("*IDN?;SERIAL?") == [f"{IDENTITY};1234567", "=>"]  # run 1
    assert meter.line("VAC;*OPC?") == ["1", "=>"]
    assert meter.sim.state.function == "VAC"
    assert meter.line("*IDN?,SERIAL?") == ["?>"]  # a comma is no separator (run 1)


def test_command_before_an_error_still_runs():
    # Run 1 for a query before an error; SIM_ASSUMPTIONS "Link guesses" for a set.
    meter = Meter()
    meter.esr()
    assert meter.line("VAC;FOO") == ["?>"]
    assert meter.ask("FUNC1?") == "VAC"
    assert meter.esr() == COMMAND_ERROR
    assert meter.line("*IDN?;FOO") == [IDENTITY, "?>"]  # run 1


def test_rest_of_line_dropped_after_an_error():
    meter = Meter()
    assert meter.line("FOO;*IDN?") == ["?>"]  # run 1
    assert meter.line("RATE X;VAC") == ["!>"]
    assert meter.ask("FUNC1?") == "VDC"


def test_many_queries_in_one_line_reply_zero():
    # Run 2's retests: nine *IDN? replied 0 with =>, and only bit 2 showed it.
    # SIM_ASSUMPTIONS "Query count": past two queries, the stricter guess.
    meter = Meter()
    meter.esr()
    assert meter.line(";".join(["*IDN?"] * 9)) == ["0", "=>"]
    assert meter.esr() == QUERY_ERROR
    assert meter.line("*IDN?;SERIAL?;*OPC?") == ["0", "=>"]
    assert meter.esr() == QUERY_ERROR
    assert meter.line("VAC;*IDN?;SERIAL?;RATE M") == [f"{IDENTITY};1234567", "=>"]
    assert meter.esr() == 0
    assert meter.line("VDC;*IDN?;SERIAL?;FUNC1?") == ["0", "=>"]
    assert meter.ask("FUNC1?") == "VDC"  # its commands still ran


def test_queries_after_an_error_do_not_count():
    # Run 1: the rest of a line is dropped after an error, so the queries after it
    # neither answer nor count toward the query limit.
    meter = Meter()
    meter.esr()
    assert meter.line("*IDN?;FOO;SERIAL?;*OPC?") == [IDENTITY, "?>"]
    assert meter.esr() == COMMAND_ERROR
    assert meter.line("*IDN?;SERIAL?;FUNC2?;*OPC?") == [f"{IDENTITY};1234567", "!>"]
    assert meter.esr() == EXECUTION_ERROR
    # Three that ran before the error still overflow (SIM_ASSUMPTIONS "Query count").
    assert meter.line("*IDN?;SERIAL?;*OPC?;FOO") == ["0", "?>"]
    assert meter.esr() == QUERY_ERROR | COMMAND_ERROR


def test_command_and_execution_errors_set_esr_bits():
    meter = Meter()
    assert meter.esr() == POWER_ON  # run 1: still set from the power-up
    assert meter.esr() == 0  # *ESR? reads and clears
    for line, prompt, bit in [
        ("FOO", "?>", COMMAND_ERROR),  # run 1
        ("FOO?", "?>", COMMAND_ERROR),
        (b"\xff", "?>", COMMAND_ERROR),  # run 1, a byte it can't parse
        (b"*ID\xffN?", "?>", COMMAND_ERROR),
        ("RATE X", "!>", EXECUTION_ERROR),  # run 1
        ("RANGE 9", "!>", EXECUTION_ERROR),
        ("*SRE 300", "!>", EXECUTION_ERROR),
        ("RATE", "!>", EXECUTION_ERROR),  # SIM_ASSUMPTIONS "Parsing"
        ("VDC 1", "?>", COMMAND_ERROR),
        ("*IDN? 1", "?>", COMMAND_ERROR),
    ]:
        assert meter.line(line) == [prompt], line
        assert meter.esr() == bit, line
    meter.line("FOO")
    meter.line("RATE X")
    assert meter.line("*CLS") == ["=>"]  # p. 4-16
    assert meter.esr() == 0
    meter.line("*OPC")
    assert meter.esr() == 1
    assert meter.ask("*OPC?") == "1"  # at parse time (run 1)


def test_status_byte_and_its_enable_registers():
    # SIM_ASSUMPTIONS "Status byte": bit 4 while a reading is ready (always, until
    # readings are modelled), ESB and MSS as the manual has them (p. 4-14).
    meter = Meter()
    meter.esr()
    assert meter.ask("*ESE?") == "0" and meter.ask("*SRE?") == "0"  # run 1
    assert meter.ask("*STB?") == "16"
    assert meter.line("*ESE 32") == ["=>"]
    meter.line("FOO")
    assert meter.ask("*STB?") == str(16 | 32)
    assert meter.line("*SRE 255") == ["=>"]
    assert meter.ask("*SRE?") == "191"  # bit 6 dropped (p. 4-17)
    assert meter.ask("*STB?") == str(16 | 32 | 64)
    meter.esr()
    assert meter.ask("*STB?") == str(16 | 64)  # MAV alone is enabled
    assert meter.line("*ESE 256") == ["!>"]
    assert meter.ask("*ESE?") == "32"


def test_func2_without_secondary_is_execution_error():
    meter = Meter()
    meter.esr()
    assert meter.line("FUNC2?") == ["!>"]  # run 1
    assert meter.esr() == EXECUTION_ERROR
    assert meter.line("RANGE2?") == ["!>"]  # run 1
    assert meter.line("VAC2") == ["=>"]
    assert meter.ask("FUNC2?") == "VAC"
    assert meter.ask("RANGE2?") == "5"  # a VAC secondary started on 5 (run 1)
    assert meter.line("CLR2") == ["=>"]
    assert meter.line("FUNC2?") == ["!>"]
    assert meter.line("CLR2") == ["=>"]  # with none on, still => (run 1)


def test_secondary_range():
    # SIM_ASSUMPTIONS "Secondary range": the primary's range for the same function
    # (p. 3-6), otherwise the secondary's top range (run 1: VAC 5, FREQ 4).
    meter = Meter()
    meter.line("VAC")
    meter.line("FREQ2")
    assert meter.ask("RANGE2?") == "4"
    meter.line("RANGE 3")
    meter.line("VAC2")
    assert meter.ask("RANGE2?") == "3"


@pytest.mark.parametrize(
    ("primary", "secondary"), list(itertools.product(PRIMARIES, PAIRS))
)
def test_secondary_pairing_follows_the_table(primary, secondary):
    meter = Meter()
    assert meter.line(primary) == ["=>"]
    meter.esr()
    if primary in PAIRS[secondary]:
        assert meter.line(f"{secondary}2") == ["=>"]
        assert meter.ask("FUNC2?") == secondary
        assert meter.esr() == 0
    else:
        assert meter.line(f"{secondary}2") == ["!>"]
        assert meter.line("FUNC2?") == ["!>"]
        assert meter.esr() == EXECUTION_ERROR


def test_secondary_pairing_matches_the_bench():
    # Run 1 and run 3: the pairs the bench tried, through the sim.
    for primary, secondary, prompt in [
        ("VDC", "VAC", "=>"),
        ("VAC", "FREQ", "=>"),
        ("FREQ", "VAC", "=>"),
        ("OHMS", "OHMS", "=>"),
        ("VDC", "FREQ", "!>"),
        ("OHMS", "VDC", "!>"),
        ("CONT", "VAC", "!>"),
        ("DIODE", "VDC", "!>"),
    ]:
        meter = Meter()
        meter.line(primary)
        assert meter.line(f"{secondary}2") == [prompt], (primary, secondary)


def test_primary_change_turns_the_secondary_off():
    # Run 3: with DC volts and a DC current secondary, ADC as the primary left one
    # value in VAL?. SIM_ASSUMPTIONS "Primary change guesses" for the other cases,
    # a secondary the new primary pairs with and the same function included.
    for primary, secondary, then in [
        ("VDC", "ADC", "ADC"),
        ("VDC", "VAC", "ADC"),
        ("VDC", "VAC", "VAC"),
        ("VDC", "VAC", "VDC"),
        ("OHMS", "OHMS", "OHMS"),
    ]:
        meter = Meter()
        meter.line(primary)
        assert meter.line(f"{secondary}2") == ["=>"]
        assert meter.line(then) == ["=>"]
        assert meter.line("FUNC2?") == ["!>"], (primary, secondary, then)


def test_primary_change_keeps_the_ranging_mode_and_range():
    # Run 2 (the Fluke 45 mode): VDC to VAC kept manual range 5.
    meter = Meter()
    meter.line("RANGE 5")
    meter.line("VAC")
    assert meter.ask("RANGE1?") == "5" and meter.ask("AUTO?") == "0"
    meter.line("OHMS")
    meter.line("RANGE 7")
    meter.line("FREQ")  # no code 7 there: its top range
    assert meter.ask("RANGE1?") == "4" and meter.ask("AUTO?") == "0"
    meter.line("AUTO")
    meter.line("VDC")
    assert meter.ask("AUTO?") == "1"


@pytest.mark.parametrize("function", ["CONT", "DIODE"])
def test_continuity_and_diode_are_fixed_range_fast(function):
    # Run 3: both read range 1, AUTO? 0 and rate F; continuity refused AUTO, RANGE 2
    # and a VAC secondary, and diode a VDC secondary. SIM_ASSUMPTIONS "Continuity
    # and diode guesses" for the rest: each refusal in both, and the rate, range
    # and ranging mode set before coming back on leaving.
    meter = Meter()
    meter.line("RATE M")
    assert meter.line(function) == ["=>"]
    assert meter.ask("FUNC1?") == function
    assert meter.ask("RANGE1?") == "1"
    assert meter.ask("AUTO?") == "0"
    assert meter.ask("RATE?") == "F"
    meter.esr()
    for refused in ("AUTO", "RANGE 2", "VAC2", "VDC2"):
        assert meter.line(refused) == ["!>"], refused
        assert meter.esr() == EXECUTION_ERROR
    for refused in ("RATE S", "FIXED", "REL", "HOLD", "COMP"):
        assert meter.line(refused) == ["!>"], refused
    meter.line("VDC")
    assert meter.ask("RATE?") == "M"
    assert meter.ask("AUTO?") == "1"


def test_range_rate_trigger_format_and_print():
    # The manual's codes and values (pp. 4-5, 4-22, 4-24, 4-25); SIM_ASSUMPTIONS
    # "Range codes".
    meter = Meter()
    for function, top in [
        ("VDC", 5),
        ("VAC", 5),
        ("VACDC", 5),
        ("OHMS", 7),
        ("ADC", 6),
        ("AAC", 4),
        ("AACDC", 4),
        ("FREQ", 4),
    ]:
        meter.line(function)
        assert meter.line(f"RANGE {top}") == ["=>"], function
        assert meter.ask("RANGE1?") == str(top)
        assert meter.line(f"RANGE {top + 1}") == ["!>"], function
        assert meter.line("RANGE 0") == ["!>"]
        assert meter.ask("RANGE1?") == str(top)  # a refused range changes nothing
    meter.line("VDC")
    meter.line("AUTO")
    assert meter.ask("AUTO?") == "1"
    assert meter.line("FIXED") == ["=>"]
    assert meter.ask("AUTO?") == "0"
    assert meter.line("RANGE 1.0") == ["!>"]  # whole numbers only
    for rate in ("S", "M", "F", "s"):
        assert meter.line(f"RATE {rate}") == ["=>"]
        assert meter.ask("RATE?") == rate.upper()
    for trigger in range(1, 6):
        assert meter.line(f"TRIGGER {trigger}") == ["=>"]
        assert meter.ask("TRIGGER?") == str(trigger)
    assert meter.line("TRIGGER 6") == ["!>"] and meter.line("TRIGGER 0") == ["!>"]
    assert meter.line("FORMAT 1") == ["=>"] and meter.ask("FORMAT?") == "1"
    assert meter.line("FORMAT 3") == ["!>"] and meter.ask("FORMAT?") == "1"
    assert meter.line("PRINT 50000") == ["=>"]
    assert meter.sim.state.print_rate == 50000
    assert meter.line("PRINT 3") == ["!>"]
    assert meter.line("PRINT 0") == ["=>"]
    assert meter.sim.state.print_rate == 0


def test_wire_mode_only_in_ohms():
    # Run 3: WIRE2 and WIRE4 in ohms, FUNC1? OHMS either way; SIM_ASSUMPTIONS
    # "Wire mode" for the rest.
    meter = Meter()
    assert meter.line("WIRE4") == ["!>"]
    meter.line("OHMS")
    assert meter.line("WIRE4") == ["=>"]
    assert meter.ask("FUNC1?") == "OHMS"
    assert meter.sim.state.wires == 4
    assert meter.line("WIRE2") == ["=>"]
    assert meter.sim.state.wires == 2


def test_a_new_sim_is_as_the_bench_found_the_meter():
    # Run 1's first read of the state; SIM_ASSUMPTIONS "A new sim".
    meter = Meter()
    expected = {
        "FUNC1?": "VDC",
        "AUTO?": "1",
        "RATE?": "S",
        "TRIGGER?": "1",
        "FORMAT?": "2",
        "MOD?": "0",
        "HOLDTHRESH?": "1",
        "DBREF?": "1",
        "RELSET?": "+0.E+0",
        "*SRE?": "0",
        "*ESE?": "0",
    }
    for query, value in expected.items():
        assert meter.ask(query) == value, query
    assert meter.esr() == POWER_ON
    assert meter.sim.state.print_rate == 0 and not meter.sim.state.echo


def test_modifiers_set_their_bits_and_fix_the_range():
    # The manual's modifier table (pp. 4-19 to 4-21, 4-24); SIM_ASSUMPTIONS
    # "Modifiers" and "RELCLR and MMCLR".
    meter = Meter()
    assert meter.line("REL") == ["=>"]
    assert meter.ask("MOD?") == "32" and meter.ask("AUTO?") == "0"
    assert meter.line("AUTO") == ["!>"]  # p. 4-21
    assert meter.line("RANGE 3") == ["!>"]
    assert meter.line("RELCLR") == ["=>"]
    assert meter.ask("MOD?") == "0" and meter.ask("AUTO?") == "1"
    assert meter.line("RELSET 1.5") == ["=>"]
    assert meter.ask("RELSET?") == "+1.5E+0"
    assert meter.line("RELSET 2000") == ["!>"]  # beyond 1000 V
    assert meter.line("RELSET X") == ["!>"]
    meter.line("RELCLR")
    assert meter.ask("RELSET?") == "+1.5E+0"  # answered with REL off (run 1)
    for command, bits in [("MIN", 1), ("MAX", 2), ("MNMX", 3)]:
        assert meter.line(command) == ["=>"]
        assert meter.ask("MOD?") == str(bits)
    assert meter.line("MMCLR") == ["=>"]
    assert meter.ask("MOD?") == "0" and meter.ask("AUTO?") == "1"
    assert meter.line("MNMXSET 2, -1") == ["=>"]
    assert (meter.sim.state.maximum, meter.sim.state.minimum) == (2.0, -1.0)
    assert meter.ask("MOD?") == "3"
    assert meter.line("DB") == ["=>"]
    assert meter.ask("MOD?") == "11"
    assert meter.line("DBPOWER") == ["=>"]  # reference 1: 2 ohms
    assert meter.line("DBCLR") == ["=>"]  # also clears REL and MIN MAX
    assert meter.ask("MOD?") == "0" and meter.ask("AUTO?") == "1"
    assert meter.line("DBREF 5") == ["=>"]
    assert meter.line("DBPOWER") == ["!>"]  # 50 ohms: no audio power
    assert meter.line("DBREF 22") == ["!>"] and meter.ask("DBREF?") == "5"
    assert meter.line("HOLDTHRESH 4") == ["=>"]
    assert meter.line("HOLDTHRESH 5") == ["!>"] and meter.ask("HOLDTHRESH?") == "4"
    assert meter.line("HOLD") == ["=>"] and meter.ask("MOD?") == "4"
    assert meter.line("HOLDCLR") == ["=>"] and meter.ask("MOD?") == "0"
    meter.line("OHMS")
    assert meter.line("DB") == ["!>"]  # dB only in a volts function


@pytest.mark.parametrize(
    "command",
    ["REL", "RELSET 0.1", "MIN", "MAX", "MNMX", "MINSET 0.1", "MAXSET 0.1"]
    + ["MNMXSET 0.2, 0.1", "FIXED"],
)
def test_rel_and_min_max_fix_the_range_in_use(command):
    # They fix the range autorange has in use (p. 4-20, 4-21), not the one fixed
    # before autorange came back on.
    meter = Meter()
    meter.line("RANGE 5")
    meter.line("AUTO")
    in_use = meter.ask("RANGE1?")
    assert in_use != "5"
    assert meter.line(command) == ["=>"]
    assert meter.ask("AUTO?") == "0"
    assert meter.ask("RANGE1?") == in_use


def test_primary_change_clears_the_modifiers():
    # SIM_ASSUMPTIONS "Primary change guesses" and "RELCLR and MMCLR".
    meter = Meter()
    meter.line("REL")
    meter.line("HOLD")
    meter.line("VAC")
    assert meter.ask("MOD?") == "0" and meter.ask("AUTO?") == "1"


def test_number_arguments_stay_within_the_protocol():
    # A number too big for a float is refused like any out-of-range value, and a
    # tiny one is answered back in the meter's form.
    meter = Meter()
    meter.esr()
    for line in ("COMPHI 1E999", "COMPLO -1E999", "RELSET 1E999", "MNMXSET 1E999,0"):
        assert meter.line(line) == ["!>"], line
        assert meter.esr() == EXECUTION_ERROR
    assert meter.sim.state.compare_hi == 0.0 and meter.sim.state.modifiers == 0
    assert meter.line("RELSET 5E-324") == ["=>"]
    assert float(meter.ask("RELSET?")) == pytest.approx(5e-324)
    assert meter.line("RELSET -0.05") == ["=>"]
    assert meter.ask("RELSET?") == "-50.E-3"
    assert meter.line("RELSET 1E-999") == ["=>"]
    assert meter.ask("RELSET?") == "+0.E+0"


# Every header the meter knows, a few it doesn't, and arguments of every shape:
# whole numbers, floats (inf, nan and the smallest included), wild exponents, junk.
HEADERS = [
    *PRIMARIES,
    *(f"{secondary}2" for secondary in PAIRS),
    *("CLR2", "AUTO", "FIXED", "RANGE", "RATE", "TRIGGER", "FORMAT", "PRINT"),
    *("WIRE2", "WIRE4", "*ESE", "*SRE", "*CLS", "*OPC", "REL", "RELSET", "RELCLR"),
    *("MIN", "MAX", "MNMX", "MINSET", "MAXSET", "MNMXSET", "MMCLR", "HOLD"),
    *("HOLDCLR", "HOLDTHRESH", "DB", "DBPOWER", "DBCLR", "DBREF", "COMP"),
    *("COMPCLR", "COMPHI", "COMPLO", "*IDN?", "SERIAL?", "*ESR?", "*ESE?"),
    *("*SRE?", "*STB?", "*OPC?", "FUNC1?", "FUNC2?", "RANGE1?", "RANGE2?"),
    *("AUTO?", "RATE?", "TRIGGER?", "FORMAT?", "MOD?", "HOLDTHRESH?", "DBREF?"),
    *("RELSET?", "COMP?", "COMPHI?", "VAL?", "*RST", "FOO"),
]
ARGUMENTS = st.one_of(
    st.just(""),
    st.integers(-(10**30), 10**30).map(str),
    st.floats().map(lambda value: repr(value).upper()),
    st.builds("{}E{}".format, st.integers(-999, 999), st.integers(-999, 999)),
    st.sampled_from(["5E-324", "-5E-324", "1E-320", "1E308", "1E999", "-1E999"]),
    st.text(alphabet="0123456789+-.,E XSMF?", max_size=10),
)
COMMANDS = st.builds(
    lambda header, args: f"{header} {args}" if args else header,
    st.sampled_from(HEADERS),
    ARGUMENTS,
)
READ_BACK = [header for header in HEADERS if header.endswith("?")]
LINES = st.one_of(
    st.lists(COMMANDS, min_size=1, max_size=4).map(";".join),
    st.binary(max_size=30).map(lambda raw: raw.translate(None, b"\x03\r\n")),
)


@settings(max_examples=300, deadline=None)
@given(st.lists(LINES, min_size=1, max_size=6))
@example(["RELSET 5E-324", "MINSET -5E-324"])
@example(["COMPHI 1E999", "RELSET 1E999", "MNMXSET 1E308, -1E999"])
def test_any_line_gets_exactly_one_prompt(sent):
    # Whatever a line holds, the meter answers it within the protocol: reply lines,
    # then one prompt. Nothing escapes as an exception, then or when the state it
    # left is read back.
    meter = Meter()
    for line in [*sent, *READ_BACK]:
        answer = meter.line(line)
        assert answer and answer[-1] in ("=>", "?>", "!>"), (line, answer)
        assert sum(each in ("=>", "?>", "!>") for each in answer) == 1, (line, answer)


def test_comp_query_refused_with_compare_off():
    # Run 1: COMP? !> with compare off; COMPHI? and COMPLO? aren't queries.
    meter = Meter()
    meter.esr()
    assert meter.line("COMP?") == ["!>"]
    assert meter.esr() == EXECUTION_ERROR
    for query in ("COMPHI?", "COMPLO?"):
        assert meter.line(query) == ["?>"]
        assert meter.esr() == COMMAND_ERROR
    # SIM_ASSUMPTIONS "Compare": on, it answers a dash until a reading completes.
    assert meter.line("COMPHI 1.5") == ["=>"] and meter.line("COMPLO -1") == ["=>"]
    assert (meter.sim.state.compare_hi, meter.sim.state.compare_lo) == (1.5, -1.0)
    assert meter.line("COMP") == ["=>"]
    assert meter.ask("MOD?") == "68"  # compare turns Touch Hold on (p. 4-24)
    assert meter.ask("COMP?") == "-"
    assert meter.line("COMPCLR") == ["=>"]
    assert meter.ask("MOD?") == "0"
    assert meter.line("COMP?") == ["!>"]


def test_echo_repeats_each_line():
    # SIM_ASSUMPTIONS "Echo".
    meter = Meter(echo=True)
    assert meter.line("*idn?") == ["*idn?", IDENTITY, "=>"]
    assert meter.line("FOO") == ["FOO", "?>"]
    assert meter.write(b"\x03") == b"=>\r\n"  # a Ctrl-C isn't echoed
    t = meter.transport()
    t.echo = True
    assert meter.transact(t, "SERIAL?") == b"1234567"


def test_next_line_ignore_and_garble():
    meter = Meter()
    meter.sim.next_line("ignore")
    assert meter.line("VAC") == []  # dropped: no reply, no prompt, didn't run
    assert meter.ask("FUNC1?") == "VDC"
    meter.sim.next_line("garble")
    raw = meter.write(b"VAC\r\n")
    assert raw and b"=>" not in raw and b"?>" not in raw and b"!>" not in raw
    assert meter.ask("FUNC1?") == "VAC"  # it ran; the answer was garbled
    # Through the transport, both are ambiguous, and a clear recovers.
    t = meter.transport()
    for action in ("ignore", "garble"):
        meter.sim.next_line(action)
        t.send("*IDN?", meter.clock.now + 5)
        with pytest.raises(AmbiguousIO):
            t.receive(PROMPT, meter.clock.now + 5)
        t.clear(meter.clock.now + 5)
        assert meter.transact(t, "*IDN?") == IDENTITY.encode()


def test_next_line_takes_any_line_and_queues():
    meter = Meter()
    meter.sim.next_line("ignore")
    meter.sim.next_line("ignore")
    assert meter.write(b"\r\nVAC\r\n") == b""
    assert meter.ask("FUNC1?") == "VDC"
    with pytest.raises(ValueError):
        meter.sim.next_line("drop")  # type: ignore[arg-type]


def test_mute_answers_nothing_not_even_ctrl_c():
    meter = Meter()
    meter.sim.mute(True)
    assert meter.write(b"VAC\r\n*IDN?\r\n\x03") == b""
    meter.port.timeout = 1.0
    assert meter.port.read(1) == b""
    meter.sim.mute(False)
    assert meter.write(b"\x03") == b"=>\r\n"
    assert meter.ask("FUNC1?") == "VDC"  # the cut link carried nothing


def test_mute_keeps_what_was_already_sent():
    meter = Meter()
    meter.port.write(b"SERIAL?\r\n")
    meter.sim.mute(True)
    assert lines(meter.waiting()) == ["1234567", "=>"]


def test_serial_swap_sets_bit_7():
    meter = Meter()
    assert meter.esr() == POWER_ON
    assert meter.esr() == 0
    meter.write(b"*ID")  # the first meter's partial line goes with it
    meter.sim.serial = "7654321"
    assert meter.sim.serial == "7654321"
    assert meter.esr() == POWER_ON
    assert meter.ask("*IDN?") == "TEKTRONIX, DMM4020, 7654321, 2.5 D2.0"
    assert meter.ask("SERIAL?") == "7654321"
    swaps = [e for e in meter.sim.log if e.kind == "set" and e.origin == "power"]
    assert {e.detail["field"] for e in swaps} == {"serial", "esr"}


def test_every_state_change_is_logged_with_its_origin():
    meter = Meter()
    start = copy.deepcopy(meter.sim.state)
    sent = [
        "VAC",
        "VDC2",
        "RANGE 3",
        "RATE M",
        "TRIGGER 2",
        "FORMAT 1",
        "PRINT 10",
        "RELSET 0.5",
        "HOLDTHRESH 2",
        "DBREF 5",
        "COMPHI 2",
        "COMPLO 1",
        "FOO",
        "*ESR?",
        "*ESE 4",
        "*SRE 32",
        "RATE X",
        "OHMS",
        "WIRE4",
        "RANGE 2",
        "AUTO",
        "MNMXSET 3,1",
        "CLR2",
        "*OPC",
        "*CLS",
    ]
    for line in sent:
        meter.clock.sleep(1.0)
        meter.line(line)
    meter.clock.sleep(1.0)
    meter.sim.serial = "7654321"
    log = meter.sim.log
    assert all(isinstance(event, SimEvent) for event in log)
    assert [event.t for event in log] == sorted(event.t for event in log)
    # Replaying the changes onto the start gives the state now, so none was missed.
    replay = copy.deepcopy(start)
    for event in log:
        if event.kind == "set":
            field, old, new = (event.detail[key] for key in ("field", "old", "new"))
            assert old != new, event
            assert getattr(replay, field) == old, event
            setattr(replay, field, new)
    assert replay == meter.sim.state
    assert replay != start
    swap_at = meter.clock.now
    for event in log:
        if event.kind == "set":
            assert event.origin == ("power" if event.t == swap_at else "server")
    # Each line received and each prompt sent.
    received = [e for e in log if e.kind == "line"]
    assert [e.detail["text"] for e in received] == sent
    assert all(e.origin == "server" for e in received)
    prompts = [e.detail["prompt"] for e in log if e.kind == "prompt"]
    assert len(prompts) == len(sent)
    assert prompts.count("?>") == 1 and prompts.count("!>") == 1
    changed = {e.detail["field"] for e in log if e.kind == "set"}
    assert {"function", "secondary", "range_code", "autorange", "rate"} <= changed
    assert {"trigger", "format", "print_rate", "modifiers", "rel_base"} <= changed
    assert {"hold_threshold", "db_ref", "compare_hi", "compare_lo"} <= changed
    assert {"esr", "ese", "sre", "wires", "minimum", "maximum", "serial"} <= changed


# --- SIM_ASSUMPTIONS ---------------------------------------------------------------

# Each SIM_ASSUMPTIONS entry, by its opening words, and the bench runs that settled it,
# as its "Settled on the bench (...)" names them (None: not yet settled).
SETTLED_BY = {
    "Line framing:": "2026-12-13 runs 1 and 2",
    "Parsing:": None,
    "Line length:": None,
    "Ctrl-C:": "2026-12-13 run 1",
    "Joined commands:": "2026-12-13 run 1",
    "Link guesses:": None,
    "Query count:": None,
    "Prompts:": "2026-12-13 runs 1 and 3",
    "Status byte:": None,
    "Power-on bit:": "2026-12-13 runs 1 and 2",
    "DMM4020 identity:": "2026-12-13 run 1",
    "Other identities:": None,
    "A new sim:": "2026-12-13 run 1",
    "Secondary pairs:": None,
    "Secondary range:": None,
    "Primary change:": "2026-12-13 run 3",
    "Primary change guesses:": None,
    "Continuity and diode:": "2026-12-13 run 3",
    "Continuity and diode guesses:": None,
    "Range codes:": None,
    "Wire mode:": None,
    "Modifiers:": None,
    "RELCLR and MMCLR:": None,
    "Relative base:": None,
    "Compare:": None,
    "Echo:": None,
    "Line settings:": None,
}
# What a public entry can't name: a plan, task, ruling, design section, review finding
# or backlog item, the brief, or the owner. The same pattern as test_sim2230's
# INTERNAL, copied: it moves to conftest.py with the scope's simulator, and this
# copy goes then.
INTERNAL = re.compile(
    r"\bTask \d|[Rr]uling|\bR\d{2,3}\b|[Pp]lan \d|the brief|Design \d|[Bb]acklog"
    r"|\bF\d{1,2}\b|\bL\d{3}\b|fix round|[Tt]he owner"
)


def test_sim_assumptions_name_what_settles_them():
    # Each entry is public text, so it names nothing INTERNAL. It says once whether
    # the bench has settled it, and a settled one names the dated bench runs that
    # did, as SETTLED_BY has them.
    found = {}
    for assumption in SIM_ASSUMPTIONS:
        keys = [key for key in SETTLED_BY if assumption.startswith(key)]
        assert len(keys) == 1, assumption
        settled = re.findall(r"Settled on the bench \(([^)]*)\)\.", assumption)
        assert assumption.count("Settled on the bench") == len(settled), assumption
        unsettled = assumption.count("Not yet settled")
        assert len(settled) + unsettled == 1, assumption
        assert not INTERNAL.search(assumption), assumption
        assert keys[0] not in found, assumption  # each opening once
        found[keys[0]] = settled[0] if settled else None
    assert found == SETTLED_BY


def test_query_count_threshold_is_an_open_assumption():
    [entry] = [a for a in SIM_ASSUMPTIONS if a.startswith("Query count:")]
    assert "nine *IDN?" in entry and "Not yet settled" in entry
