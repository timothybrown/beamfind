"""SimDMM4020 and SimSerialPort: the simulated meter and the serial port it sits behind.

Each test cites where its behaviour comes from:
- "run 1" to "run 4": the DMM4020 bench runs of 2026-12-13;
- "p. 4-22": the DMM4020 Users Manual (077-0364-02), whose chapter 4 and appendix A
  match the Fluke 8808A Users Manual's page for page; "F45 p. 5-25": the Fluke 45
  Users Manual;
- a SIM_ASSUMPTIONS entry, for what the bench hasn't settled.

The meter is reached as the server will reach it: through a SimSerialPort on a fake
clock, either with raw bytes or under the real SerialTransport.
"""

import copy
import dataclasses
import errno
import itertools
import math
import re

import pytest
from conftest import FakeClock
from hypothesis import example, given, settings
from hypothesis import strategies as st

from beamfind.sim.fluke45 import SIM_ASSUMPTIONS, PanelLocked, SimDMM4020, SimEvent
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
PROMPTS = ("=>", "?>", "!>")
STEP_S = 0.01  # how often a test looks for a reply on the fake clock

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


def prompted(raw: bytes) -> bool:
    """Whether a prompt line has come in ``raw``."""
    return any(line in PROMPTS for line in raw.decode("latin-1").split("\r\n")[:-1])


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

    def line(self, text: str | bytes, *, within: float = 10.0) -> list[str]:
        """Send one line, ended CR LF; the lines that come back, up to its prompt,
        waiting for it up to ``within`` seconds of fake time."""
        data = text if isinstance(text, bytes) else text.encode("latin-1")
        self.port.write(data + b"\r\n")
        return lines(self.until_prompt(within))

    def until_prompt(self, within: float = 10.0) -> bytes:
        """What comes back until a prompt line, or until ``within`` seconds pass."""
        got = bytearray(self.waiting())
        end = self.clock.now + within
        while not prompted(got) and self.clock.now < end:
            self.clock.sleep(STEP_S)
            got += self.waiting()
        return bytes(got)

    def timed(self, text: str, *, within: float = 10.0) -> tuple[list[str], float]:
        """The answer to a line, and how long its prompt took."""
        start = self.clock.now
        answer = self.line(text, within=within)
        return answer, self.clock.now - start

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

    def output(self, now: float, settings: LineSettings) -> bytes:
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
    # SIM_ASSUMPTIONS "Status byte": bit 4 while a reading is ready (a new sim has
    # one), ESB and MSS as the manual has them (p. 4-14).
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
    # "Range codes". The lead is in the 10 A jack, where the current functions take
    # their top codes (run 3).
    meter = Meter()
    meter.sim.move_lead("10A")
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
    meter.clock.sleep(1.0)  # past the RANGE's held-back reading: autorange settles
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
    *("RELSET?", "COMP?", "COMPHI?", "VAL?", "*RST", "FOO", "VAL1?", "VAL2?"),
    *("MEAS?", "MEAS1?", "MEAS2?", "*TRG", "REMS", "LOCS", "SAVE", "CALL"),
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


READING = re.compile(
    r"[+-][\d.]+ ?E[+-]\d+( [A-Z]+)?(,[+-][\d.]+ ?E[+-]\d+( [A-Z]+)?)?"
)


@settings(max_examples=300, deadline=None)
@given(st.lists(LINES, min_size=1, max_size=6))
@example(["RELSET 5E-324", "MINSET -5E-324"])
@example(["COMPHI 1E999", "RELSET 1E999", "MNMXSET 1E308, -1E999"])
@example(["TRIGGER 2", "MEAS?", "*TRG"])
@example(["PRINT 1", "RATE F"])
def test_any_line_gets_exactly_one_prompt(sent):
    # Whatever a line holds, the meter answers it within the protocol: reply lines,
    # then one prompt, with only PRINT's reading lines after it. Nothing escapes as
    # an exception, then or when the state it left is read back. The one line that
    # waits without end is a reading in trigger types 2 to 5 (run 1), and a Ctrl-C
    # ends it.
    meter = Meter()
    for line in [*sent, *READ_BACK]:
        answer = meter.line(line, within=20.0)
        prompts = [n for n, each in enumerate(answer) if each in PROMPTS]
        if not prompts:
            assert meter.sim.state.trigger != 1, (line, answer)
            assert meter.write(b"\x03").endswith(b"=>\r\n"), line
            continue
        assert len(prompts) == 1, (line, answer)
        assert all(READING.fullmatch(each) for each in answer[prompts[0] + 1 :])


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
        "REMS",
        "SAVE 2",
        "LOCS",
        "*RST",
        "CALL 2",
    ]
    for line in sent:
        meter.clock.sleep(1.0)
        meter.line(line)
    hooks = [
        ("lead", lambda: meter.sim.move_lead("mA")),
        ("panel", lambda: meter.sim.turn("function", "ADC")),
        ("panel", meter.sim.open_menu),
        ("panel", meter.sim.close_menu),
        ("power", meter.sim.power_cycle),
        ("panel", lambda: meter.sim.save_slot(3, function="VAC")),
        ("panel", lambda: meter.sim.press_s(3)),
        ("panel", meter.sim.emulation_switch),
        ("power", lambda: setattr(meter.sim, "serial", "7654321")),
    ]
    origins = {}
    for origin, hook in hooks:
        meter.clock.sleep(1.0)
        origins[meter.clock.now] = origin
        hook()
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
    for event in log:
        if event.kind in ("set", "current_path"):
            assert event.origin == origins.get(event.t, "server"), event
    # The panel entered DC current with the lead in the mA jack, and the power
    # cycle left it (SIM_ASSUMPTIONS "mA path").
    paths = [(e.origin, e.detail["change"]) for e in log if e.kind == "current_path"]
    assert paths == [("panel", "close"), ("power", "open")]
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
    assert {"remote", "menu", "emulating", "lead"} <= changed
    assert [e.t for e in log if e.kind == "power"] == [
        t for t, origin in origins.items() if origin == "power"
    ][:1]


def test_a_reply_that_comes_due_while_the_link_is_cut_is_lost():
    # A reply still to come when the link is cut, or the cable unplugged, never
    # arrives, though the command ran.
    for cut, restore in [
        (lambda sim: sim.mute(True), lambda sim: sim.mute(False)),
        (
            lambda sim: setattr(sim, "gone", True),
            lambda sim: setattr(sim, "gone", False),
        ),
    ]:
        meter = Meter()
        meter.esr()
        meter.port.write(b"*RST\r\n")  # its prompt comes 2.9 s later
        meter.clock.sleep(1.0)
        cut(meter.sim)
        meter.clock.sleep(5.0)
        restore(meter.sim)
        assert meter.waiting() == b""
        assert meter.esr() == POWER_ON  # the reset ran
        # PRINT's readings made while the link is cut are lost too.
        meter.line("PRINT 1")
        meter.clock.sleep(1.0)
        cut(meter.sim)
        meter.clock.sleep(2.0)
        restore(meter.sim)
        assert meter.waiting() == b""
        meter.clock.sleep(0.5)
        assert lines(meter.waiting())  # and come again once it is back


# --- Readings ----------------------------------------------------------------------


def test_first_reading_after_function_change_is_slow_and_sets_bit_2():
    # Runs 1 to 3: the first reading after a function change came about 1.5 to 5.4 s
    # later (ohms 4.4 to 4.8 s), and a VAL? that waited for it set *ESR? bit 2; an
    # immediate VAL? didn't. The sim waits the slowest, 5.5 s, and 1.1 s after a rate
    # change on its own (run 2's slowest; SIM_ASSUMPTIONS "Reading guesses").
    meter = Meter()
    meter.sim.set_input("volts_ac", 0.25)
    meter.sim.set_input("ohms", 1000.92)
    meter.esr()
    assert meter.timed("VAL?") == (["+0.000E-3 VDC", "=>"], 0)  # ready: at once
    assert meter.esr() == 0
    meter.line("VAC")
    answer, took = meter.timed("VAL?")
    assert answer == ["+0.25000E+0 VAC", "=>"]
    assert took == pytest.approx(5.5, abs=0.02)
    assert meter.esr() == QUERY_ERROR
    assert meter.timed("VAL?") == (["+0.25000E+0 VAC", "=>"], 0)
    assert meter.esr() == 0
    meter.line("RATE M")
    answer, took = meter.timed("VAL1?")
    assert answer == ["+0.2500E+0 VAC", "=>"]  # one digit fewer at M (run 1)
    assert took == pytest.approx(1.1, abs=0.02)
    assert meter.esr() == QUERY_ERROR
    meter.line("RATE S")
    meter.line("OHMS")
    assert meter.ask("*STB?") == "0"  # no reading yet (SIM_ASSUMPTIONS "Status byte")
    answer, took = meter.timed("VAL?")
    assert answer == ["+1.00092E+3 OHMS", "=>"]  # run 3
    assert took == pytest.approx(5.5, abs=0.02)
    assert meter.ask("*STB?") == "16"
    # Lines sent while it waits queue behind it.
    meter.line("VDC")
    meter.port.write(b"VAL?\r\nFUNC1?\r\n")
    assert meter.waiting() == b""
    meter.clock.sleep(6.0)
    assert lines(meter.waiting()) == ["+0.000E-3 VDC", "=>", "VDC", "=>"]


def test_a_meas_reading_stays_on_the_display():
    # p. 4-23: MEAS? returns the next measurement, which the display then shows; a
    # VAL? right after gives it, not the older reading before it.
    meter = Meter()  # readings every 0.4 s from now
    meter.sim.set_input("volts_dc", 0.1)
    meter.clock.sleep(0.5)
    meter.port.write(b"MEAS?\r\n")  # its reading comes 0.46 s later
    meter.clock.sleep(0.4)  # after the last internal reading before it
    meter.sim.set_input("volts_dc", 0.15)
    meter.clock.sleep(0.1)
    assert lines(meter.waiting()) == ["+150.000E-3 VDC", "=>"]
    assert meter.ask("VAL?") == "+150.000E-3 VDC"


def test_meas_takes_a_reading_time():
    # Run 1: MEAS? took 0.46, 0.1 and 0.06 s at rates S, M and F, and 1.6 s with a
    # secondary on, and set no bit. After a change it waits for the first reading.
    meter = Meter()
    meter.sim.set_input("volts_dc", -3e-6)
    meter.esr()
    for rate, took, reading in [
        ("S", 0.46, "-0.003E-3 VDC"),
        ("M", 0.1, "-0.00E-3 VDC"),
        ("F", 0.06, "-0.00E-3 VDC"),
    ]:
        meter.line(f"RATE {rate}")
        meter.clock.sleep(4.0)
        for query in ("MEAS?", "MEAS1?"):
            answer, seconds = meter.timed(query)
            assert answer == [reading, "=>"], (rate, query)
            assert seconds == pytest.approx(took, abs=0.02), (rate, query)
    meter.line("VAC2")
    meter.clock.sleep(6.0)
    for query in ("MEAS?", "MEAS2?"):
        answer, seconds = meter.timed(query)
        assert seconds == pytest.approx(1.6, abs=0.02)
    assert answer == ["+0.00E-3 VAC", "=>"]
    assert meter.esr() == 0
    meter.line("VDC")
    answer, seconds = meter.timed("MEAS?")
    assert seconds == pytest.approx(5.5, abs=0.02)
    assert meter.esr() == 0  # a MEAS? that waits sets no bit
    assert meter.line("MEAS2?") == ["!>"]  # no secondary (p. 4-23)


def test_a_range_change_holds_back_the_next_reading():
    # Run 3: a RANGE that changed the range in use held the next reading back about
    # a reading's time, and the VAL? that waited set bit 2; one that kept the range,
    # and AUTO, CLR2, FORMAT and WIRE2, held nothing back.
    meter = Meter()
    meter.sim.set_input("ohms", 1000.92)
    meter.line("OHMS")
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "2"  # autorange: the 2 kΩ range holds 1 kΩ
    meter.esr()
    meter.line("RANGE 2")
    assert meter.timed("VAL?") == (["+1.00092E+3 OHMS", "=>"], 0)
    meter.line("RANGE 1")
    answer, took = meter.timed("VAL?")
    assert answer == ["+1E+9 OHMS", "=>"]  # 1 kΩ on the 200 Ω range (run 3)
    assert took == pytest.approx(0.46, abs=0.02)
    assert meter.esr() == QUERY_ERROR
    meter.line("RANGE 3")
    assert meter.ask("VAL?") == "+1.0009E+3 OHMS"  # the 20 kΩ range's digits
    meter.line("AUTO")
    # AUTO held nothing back: the reading taken on range 3 is still the latest (run
    # 3), and the next is on the range autorange picks.
    assert meter.timed("VAL?") == (["+1.0009E+3 OHMS", "=>"], 0)
    meter.clock.sleep(0.4)
    assert meter.ask("VAL?") == "+1.00092E+3 OHMS"
    for line in ("WIRE4", "FORMAT 1"):
        meter.line(line)
        assert meter.timed("VAL?")[1] == 0, line
    meter.line("OHMS2")
    meter.clock.sleep(6.0)
    meter.line("CLR2")
    assert meter.timed("VAL?")[1] == 0


def test_autorange_reports_its_top_range_until_the_first_reading():
    # Run 1: VAC read RANGE1? 5 just after selection; then the lowest range that
    # holds the value (SIM_ASSUMPTIONS "Reading guesses").
    meter = Meter()
    meter.sim.set_input("volts_ac", 15.0)
    meter.line("VAC")
    assert meter.ask("RANGE1?") == "5"
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "3"  # 20 V holds 15 V
    meter.sim.set_input("volts_ac", 0.1)
    assert meter.ask("RANGE1?") == "1"
    assert meter.line("FIXED") == ["=>"]
    meter.sim.set_input("volts_ac", 15.0)
    meter.clock.sleep(1.0)
    assert meter.ask("RANGE1?") == "1"
    assert meter.ask("VAL?") == "+1E+9 VAC"


def test_meas_in_trigger_2_waits_until_ctrl_c():
    # Run 1: in trigger type 2, MEAS? waited with no trigger, and a *TRG sent
    # meanwhile didn't release it; Ctrl-C answered => at once and nothing else came.
    # SIM_ASSUMPTIONS "Link guesses": the Ctrl-C sets bit 2 (run 1's *ESR? after it
    # had bit 2, but waiting VAL?s before it could have set it). Types 3 to 5 the
    # same ("Trigger guesses").
    for trigger in (2, 3, 4, 5):
        meter = Meter()
        assert meter.line(f"TRIGGER {trigger}") == ["=>"]
        meter.esr()
        assert meter.line("MEAS?", within=10.0) == []
        assert meter.line("*TRG", within=4.0) == []
        assert meter.write(b"\x03") == b"=>\r\n"
        assert meter.esr() == QUERY_ERROR
        assert meter.ask("*IDN?") == IDENTITY
        [clear] = [e for e in meter.sim.log if e.kind == "clear"]
        assert clear.detail["ended"] == "MEAS?"
        assert clear.detail["dropped"] == ["*TRG"]
        assert not [
            e for e in meter.sim.log if e.kind == "line" and e.detail["text"] == "*TRG"
        ]


def test_a_trigger_from_the_panel_or_the_rear_input_ends_a_waiting_reading():
    # p. 3-16: in trigger types 2 and 3 the panel's trigger key triggers a reading,
    # in 4 and 5 a rising edge on pin 9; a MEAS? or a blank display's VAL? waiting
    # for one then answers (p. 4-23). The first after a change of type takes 2.7 s
    # (SIM_ASSUMPTIONS "Trigger guesses").
    meter = Meter()
    meter.sim.set_input("volts_dc", 0.1)
    meter.line("RATE M")
    meter.clock.sleep(2.0)
    meter.line("TRIGGER 2")
    meter.port.write(b"MEAS?\r\n")
    meter.clock.sleep(3.0)
    meter.sim.rear_trigger()  # type 2 doesn't listen to pin 9
    meter.clock.sleep(3.0)
    assert meter.waiting() == b""
    meter.sim.press_trigger()
    meter.clock.sleep(2.6)
    assert meter.waiting() == b""
    meter.clock.sleep(0.2)
    assert lines(meter.waiting()) == ["+100.00E-3 VDC", "=>"]
    # The next takes a MEAS? time, and VAL? then gives its reading.
    meter.sim.set_input("volts_dc", 0.05)
    meter.sim.press_trigger()
    meter.clock.sleep(0.2)
    assert meter.ask("VAL?") == "+50.00E-3 VDC"
    # A blank display's VAL? waits for the next trigger.
    meter.line("VDC")
    meter.port.write(b"VAL?\r\n")
    meter.clock.sleep(7.0)
    assert meter.waiting() == b""
    meter.sim.press_trigger()
    meter.clock.sleep(0.2)
    assert lines(meter.waiting()) == ["+50.00E-3 VDC", "=>"]
    # Types 4 and 5 listen to the rear input, not the key.
    meter.line("TRIGGER 4")
    meter.port.write(b"MEAS?\r\n")
    meter.sim.press_trigger()
    meter.clock.sleep(3.0)
    assert meter.waiting() == b""
    meter.sim.rear_trigger()
    meter.clock.sleep(3.0)
    assert lines(meter.waiting()) == ["+50.00E-3 VDC", "=>"]
    # In type 1 neither does anything.
    meter.line("TRIGGER 1")
    meter.sim.press_trigger()
    meter.sim.rear_trigger()
    assert not meter.sim._pending_triggers
    # In remote a DMM4020 ignores the key, as it did every key but SHIFT and the S
    # keys (run 2); a Fluke 45's still triggers (F45 p. 5-29).
    meter.line("TRIGGER 2")
    meter.line("REMS")
    with pytest.raises(PanelLocked):
        meter.sim.press_trigger()
    fluke = Meter(model="45")
    fluke.line("TRIGGER 2")
    fluke.line("REMS")
    fluke.port.write(b"MEAS?\r\n")
    fluke.sim.press_trigger()
    fluke.clock.sleep(3.0)
    assert lines(fluke.waiting()) == ["+0.00E-3 VDC", "=>"]  # 300 mV at M


def test_trg_then_val_gives_a_fresh_reading():
    # Run 1: in trigger types 2 and 3, VAL? gave the last reading at once, and *TRG
    # then VAL? a new one. In type 1 *TRG is refused (SIM_ASSUMPTIONS "Trigger
    # guesses").
    meter = Meter()
    assert meter.line("*TRG") == ["!>"]
    meter.sim.set_input("volts_dc", 0.1)
    meter.clock.sleep(0.5)
    meter.line("TRIGGER 2")
    assert meter.ask("VAL?") == "+100.000E-3 VDC"  # the last internal reading
    meter.sim.set_input("volts_dc", 0.15)
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+100.000E-3 VDC"  # no trigger, no new reading
    assert meter.line("*TRG") == ["=>"]
    assert meter.ask("VAL?") == "+150.000E-3 VDC"
    meter.sim.set_input("volts_dc", 0.05)
    assert meter.line("*TRG;VAL?") == ["+50.000E-3 VDC", "=>"]
    assert meter.ask("VAL?") == "+50.000E-3 VDC"
    # A function change blanks the display: VAL? then waits for a trigger.
    meter.line("VDC")
    assert meter.line("VAL?", within=8.0) == []
    assert meter.write(b"\x03") == b"=>\r\n"
    # Back in type 1, readings come again.
    meter.line("TRIGGER 1")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+50.000E-3 VDC"


def test_first_trg_after_trigger_change_is_slow():
    # Run 1: the first *TRG after switching to type 2 took 2.7 s; in type 3, with
    # its settling delay, a *TRG took 0.46 s at rate M. The sim makes the first *TRG
    # after every change of type slow (SIM_ASSUMPTIONS "Trigger guesses").
    meter = Meter()
    meter.line("RATE M")
    meter.clock.sleep(4.0)
    meter.line("TRIGGER 2")
    for took in (2.7, 0.1, 0.1):
        answer, seconds = meter.timed("*TRG")
        assert answer == ["=>"]
        assert seconds == pytest.approx(took, abs=0.02)
    meter.line("TRIGGER 3")
    for took in (2.7, 0.46):
        assert meter.timed("*TRG")[1] == pytest.approx(took, abs=0.02)
    meter.line("TRIGGER 3")  # no change of type
    assert meter.timed("*TRG")[1] == pytest.approx(0.46, abs=0.02)


def test_secondary_values_join_with_a_comma():
    # Run 3: VAL? with a DC current secondary gave +0.99762E+0 VDC,-0.004E-6 ADC; in
    # format 1 the units go (run 1). VAL1? and VAL2? give one display each, and CLR2
    # holds no reading back (run 1).
    meter = Meter()
    meter.sim.set_input("volts_dc", 0.99762)
    meter.sim.set_input("amps_dc", -4e-9)
    meter.line("ADC2")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+0.99762E+0 VDC,-0.004E-6 ADC"
    assert meter.ask("VAL1?") == "+0.99762E+0 VDC"
    assert meter.ask("VAL2?") == "-0.004E-6 ADC"
    assert meter.ask("MEAS?") == "+0.99762E+0 VDC,-0.004E-6 ADC"
    assert meter.ask("MEAS2?") == "-0.004E-6 ADC"
    meter.line("FORMAT 1")
    assert meter.ask("VAL?") == "+0.99762E+0,-0.004E-6"
    meter.line("CLR2")
    assert meter.timed("VAL?") == (["+0.99762E+0", "=>"], 0)
    assert meter.line("VAL2?") == ["!>"]


@pytest.mark.parametrize("model", ["DMM4020", "8808A", "45"])
def test_format_2_units_per_model(model):
    # Runs 1 and 3 for the DMM4020: OHMS in continuity, VDC in diode; the 8808A as
    # the DMM4020; the Fluke 45 gives VDC in both (F45 p. 5-28). AC+DC current's
    # unit is a guess (SIM_ASSUMPTIONS "Reading format guesses").
    meter = Meter(model=model)
    units = {
        "VDC": "VDC",
        "VAC": "VAC",
        "VACDC": "VACDC",
        "ADC": "ADC",
        "AAC": "AAC",
        "AACDC": "AACDC",
        "OHMS": "OHMS",
        "FREQ": "HZ",
        "CONT": "VDC" if model == "45" else "OHMS",
        "DIODE": "VDC",
    }
    for function, unit in units.items():
        meter.line(function)
        number, _, shown = meter.ask("VAL?").partition(" ")
        assert shown == unit, function
        meter.line("FORMAT 1")
        assert meter.ask("VAL?") == number, function
        meter.line("FORMAT 2")


def test_print_streams_and_survives_reset_and_power_cycle():
    # Runs 1 and 2: PRINT 1 streamed every reading, in format 1 or 2, mixed into the
    # replies; it survived *RST and a power cycle, and PRINT 0 stopped it.
    meter = Meter()
    meter.sim.set_input("volts_dc", -3e-6)
    meter.line("FORMAT 1")
    assert meter.line("PRINT 1") == ["=>"]
    meter.clock.sleep(2.0)
    streamed = lines(meter.waiting())
    assert len(streamed) == 5  # every 0.4 s at rate S (p. 4-5)
    assert set(streamed) == {"-0.003E-3"}
    meter.clock.sleep(0.5)
    *readings, reply, prompt = meter.line("FUNC1?")  # run 2: a reading line first
    assert readings and set(readings) == {"-0.003E-3"}
    assert (reply, prompt) == ("VDC", "=>")
    meter.line("FORMAT 2")
    assert meter.line("*RST")[-1] == "=>"
    assert meter.sim.state.print_rate == 1
    assert meter.waiting() == b""  # no reading yet
    meter.clock.sleep(6.0)
    streamed = lines(meter.waiting())
    assert streamed and set(streamed) == {"-0.003E-3 VDC"}
    meter.sim.power_cycle()
    assert meter.sim.state.print_rate == 1
    meter.clock.sleep(6.0)
    streamed = lines(meter.waiting())
    assert streamed and set(streamed) == {"-0.003E-3 VDC"}
    assert meter.line("PRINT 0")[-1] == "=>"
    meter.clock.sleep(2.0)
    assert meter.waiting() == b""
    # PRINT 2 streams every second reading.
    meter.line("PRINT 2")
    meter.clock.sleep(4.0)
    assert len(lines(meter.waiting())) == 5


def test_reset_state_and_bit_7():
    # Runs 1 and 2: *RST took 2.7 to 2.9 s and landed on DC volts, autorange, rate
    # S, trigger type 1 and no secondary; it kept format and PRINT, set bit 7 beside
    # the bits already set, and *STB? read 0 just after. SIM_ASSUMPTIONS "Reset
    # guesses" for the rest of the power-up configuration.
    meter = Meter()
    meter.esr()
    for line in ("VAC", "RATE F", "FORMAT 1", "VDC2", "RANGE 3", "HOLDTHRESH 3"):
        assert meter.line(line) == ["=>"], line
    meter.line("REL")
    meter.line("TRIGGER 2")
    meter.line("PRINT 2")
    meter.line("FOO")
    answer, took = meter.timed("*RST")
    assert answer == ["=>"]
    assert took == pytest.approx(2.9, abs=0.02)
    expected = {
        "FUNC1?": "VDC",
        "AUTO?": "1",
        "RATE?": "S",
        "TRIGGER?": "1",
        "FORMAT?": "1",
        "MOD?": "0",
        "HOLDTHRESH?": "1",
        "*STB?": "0",
    }
    for query, value in expected.items():
        assert meter.ask(query) == value, query
    assert meter.line("FUNC2?") == ["!>"]
    assert meter.sim.state.print_rate == 2
    assert meter.esr() == POWER_ON | COMMAND_ERROR | EXECUTION_ERROR
    # A line after *RST on the same write waits for it (run 2).
    assert lines(meter.write(b"*RST\r\n*IDN?\r\n")) == []
    meter.clock.sleep(3.0)
    assert lines(meter.waiting()) == ["=>", IDENTITY, "=>"]


def test_fluke45_reset_loads_the_stored_setup():
    # F45 pp. 3-19 to 3-20 and 5-20 to 5-21: *RST and power-up load the stored
    # power-up setup, at first the factory's (rate M, Touch Hold level 2, a 600 Ω dB
    # reference); *RST leaves the status registers. SIM_ASSUMPTIONS "Fluke 45 reset".
    meter = Meter(model="45")
    assert meter.esr() == POWER_ON
    factory = {
        "FUNC1?": "VDC",
        "AUTO?": "1",
        "RATE?": "M",
        "TRIGGER?": "1",
        "HOLDTHRESH?": "2",
        "DBREF?": "16",
    }
    for query, value in factory.items():
        assert meter.ask(query) == value, query
    for line in ("OHMS", "RATE S", "TRIGGER 3", "HOLDTHRESH 3", "DBREF 5", "FORMAT 1"):
        assert meter.line(line) == ["=>"], line
    meter.line("FOO")
    assert meter.line("*RST") == ["=>"]
    for query, value in factory.items():
        assert meter.ask(query) == value, query
    assert meter.ask("FORMAT?") == "1"
    assert meter.esr() == COMMAND_ERROR  # no bit 7 from *RST
    # A stored setup.
    for line in ("VAC", "RATE F", "RANGE 2"):
        meter.line(line)
    meter.sim.store_power_up()
    meter.line("VDC")
    meter.line("RATE S")
    meter.line("*RST")
    stored = {"FUNC1?": "VAC", "RATE?": "F", "RANGE1?": "2", "AUTO?": "0"}
    for query, value in stored.items():
        assert meter.ask(query) == value, query
    meter.line("OHMS")
    meter.sim.power_cycle()
    for query, value in stored.items():
        assert meter.ask(query) == value, query
    assert meter.esr() == POWER_ON
    with pytest.raises(ValueError, match="Fluke 45"):
        Meter().sim.store_power_up()


def test_power_cycle_sets_bit_7_and_keeps_format():
    # Run 2: after a power cycle, DC volts, autorange, rate S, trigger type 1, Touch
    # Hold level 1, no modifiers, format kept and bit 7 set. SIM_ASSUMPTIONS "Power
    # cycle guesses": local, *ESE and *SRE cleared, a partial line gone.
    meter = Meter()
    meter.esr()
    for line in ("FORMAT 1", "VAC", "RATE F", "TRIGGER 2", "HOLDTHRESH 3", "REL"):
        assert meter.line(line) == ["=>"], line
    for line in ("*ESE 4", "DBREF 5", "FOO", "REMS"):
        meter.line(line)
    meter.write(b"*ID")
    meter.sim.power_cycle()
    assert meter.esr() == POWER_ON
    expected = {
        "FUNC1?": "VDC",
        "AUTO?": "1",
        "RATE?": "S",
        "TRIGGER?": "1",
        "MOD?": "0",
        "HOLDTHRESH?": "1",
        "FORMAT?": "1",
        "*ESE?": "0",
        "DBREF?": "5",
    }
    for query, value in expected.items():
        assert meter.ask(query) == value, query
    assert meter.line("N?") == ["?>"]  # the partial line went with the power
    assert meter.sim.state.remote == "local"
    [power] = [e for e in meter.sim.log if e.kind == "power"]
    assert power.detail["partial"] == "*ID"
    # A command still running is lost, with its reply.
    meter.port.write(b"VAC\r\nVAL?\r\nSERIAL?\r\n")
    meter.clock.sleep(1.0)
    meter.sim.power_cycle()
    meter.clock.sleep(10.0)
    assert meter.waiting() == b"=>\r\n"  # VAC's; the VAL? waited, and went
    [_, power] = [e for e in meter.sim.log if e.kind == "power"]
    assert power.detail["ended"] == "VAL?" and power.detail["dropped"] == ["SERIAL?"]


# --- Remote, the panel and the emulation switch -------------------------------------


def test_rems_ignores_panel_until_s1_then_shift():
    # Run 2: after REMS every key was ignored but SHIFT and the S keys; S1 showed
    # the key icon with the panel locked, and SHIFT then returned it to local,
    # leaving *ESR? at 0. SIM_ASSUMPTIONS "Remote guesses": SHIFT alone does nothing.
    meter = Meter()
    meter.esr()
    assert meter.line("REMS") == ["=>"]
    assert meter.sim.state.remote == "remote"
    for key in (
        lambda: meter.sim.turn("function", "VAC"),
        meter.sim.open_menu,
        meter.sim.emulation_switch,
    ):
        with pytest.raises(PanelLocked):
            key()
    meter.sim.press_shift()
    assert meter.sim.state.remote == "remote"
    meter.sim.press_s(1)
    assert meter.sim.state.remote == "key"
    with pytest.raises(PanelLocked):
        meter.sim.turn("rate", "F")
    meter.sim.press_shift()
    assert meter.sim.state.remote == "local"
    meter.sim.turn("function", "VAC")
    assert meter.ask("FUNC1?") == "VAC"
    assert meter.esr() == 0  # a takeover leaves no trace (run 2)
    panel = [e for e in meter.sim.log if e.kind == "set" and e.origin == "panel"]
    assert [e.detail["field"] for e in panel] == ["remote", "remote", "function"]
    # LOCS gives the panel back too, and a command works in local (run 2).
    meter.line("REMS")
    assert meter.line("LOCS") == ["=>"]
    meter.sim.turn("rate", "F")
    assert meter.ask("RATE?") == "F"
    # A key turn the matching command would refuse changes nothing.
    with pytest.raises(ValueError):
        meter.sim.turn("range", 9)
    with pytest.raises(ValueError):
        meter.sim.turn("brightness", 3)


def test_an_s_key_in_remote_recalls_its_slot():
    # SIM_ASSUMPTIONS "Remote guesses": the stricter guess, untried on the bench.
    meter = Meter()
    meter.line("OHMS")
    meter.line("SAVE 2")
    meter.line("VDC")
    meter.line("REMS")
    meter.sim.press_s(2)
    assert meter.ask("FUNC1?") == "OHMS"
    assert meter.sim.state.remote == "key"
    with pytest.raises(ValueError, match="S keys"):
        Meter(model="45").sim.press_s(1)


def test_press_s_on_an_empty_slot_changes_nothing():
    # SIM_ASSUMPTIONS "Recall guesses": the slots start empty.
    meter = Meter()
    before = copy.deepcopy(meter.sim.state)
    count = len(meter.sim.log)
    meter.sim.press_s(4)
    assert meter.sim.state == before
    assert meter.sim.log[count:] == []
    assert meter.line("CALL 5") == ["=>"]
    assert meter.sim.state == before
    # A slot saved at the panel, and one saved over the link, recall (p. 3-25).
    meter.sim.save_slot(4, function="VAC", rate="F")
    meter.sim.press_s(4)
    assert (meter.ask("FUNC1?"), meter.ask("RATE?")) == ("VAC", "F")
    with pytest.raises(ValueError):
        meter.sim.save_slot(4, serial="7654321")
    with pytest.raises(ValueError):
        meter.sim.press_s(7)


def test_menu_drops_lines_but_ctrl_c_answers():
    # Run 2: while a panel menu was open, lines were dropped with no reply, no
    # prompt and no error bit, and nothing ran when it closed; Ctrl-C answered.
    meter = Meter()
    meter.esr()
    meter.sim.open_menu()
    assert meter.line("VAC", within=3.0) == []
    assert meter.line("*IDN?", within=3.0) == []
    assert meter.write(b"\x03") == b"=>\r\n"
    meter.sim.close_menu()
    assert meter.ask("FUNC1?") == "VDC"
    assert meter.esr() == 0
    dropped = [
        e.detail for e in meter.sim.log if e.kind == "line" and "menu" in e.detail
    ]
    assert [d["text"] for d in dropped] == ["VAC", "*IDN?"]


def test_a_line_sent_during_a_menu_is_dropped_though_the_meter_is_busy():
    # Run 2: a line that arrives while a menu is open is dropped, and doesn't run
    # when the menu closes, even if the meter is still busy then. SIM_ASSUMPTIONS
    # "Remote guesses": a line queued before the menu opened is dropped too if its
    # turn comes while the menu is open.
    meter = Meter()
    meter.port.write(b"*RST\r\n")  # busy for 2.9 s
    meter.clock.sleep(1.0)
    meter.sim.open_menu()
    meter.port.write(b"VAC\r\n")
    meter.clock.sleep(0.5)
    meter.sim.close_menu()
    meter.clock.sleep(2.0)
    assert lines(meter.waiting()) == ["=>"]  # the reset's prompt only
    assert meter.ask("FUNC1?") == "VDC"
    meter.port.write(b"*RST\r\nOHMS\r\n")  # OHMS queued behind the reset
    meter.clock.sleep(1.0)
    meter.sim.open_menu()
    meter.clock.sleep(3.0)
    meter.sim.close_menu()
    assert lines(meter.waiting()) == ["=>"]
    assert meter.ask("FUNC1?") == "VDC"
    dropped = [e.detail for e in meter.sim.log if e.detail.get("menu")]
    assert [d["text"] for d in dropped] == ["VAC", "OHMS"]


def test_emulation_switch_changes_identity_and_resets_range():
    # Run 2: the switch made *IDN? answer FLUKE, 45 with the same serial and
    # firmware, reset the meter to DC volts on manual range 5, and set bit 7, in
    # either direction; *RST in either mode landed on autorange.
    meter = Meter()
    meter.esr()
    meter.line("VAC")
    meter.line("RATE F")
    meter.sim.emulation_switch()
    assert meter.ask("*IDN?") == "FLUKE, 45, 1234567, 2.5 D2.0"
    for query, value in {
        "FUNC1?": "VDC",
        "RANGE1?": "5",
        "AUTO?": "0",
        "RATE?": "S",
    }.items():
        assert meter.ask(query) == value, query
    assert meter.esr() == POWER_ON
    meter.line("*RST")
    assert meter.ask("AUTO?") == "1"
    meter.sim.emulation_switch()
    assert meter.ask("*IDN?") == IDENTITY
    assert (meter.ask("RANGE1?"), meter.ask("AUTO?")) == ("5", "0")
    assert meter.esr() == POWER_ON
    switched = [
        e for e in meter.sim.log if e.kind == "set" and e.detail["field"] == "emulating"
    ]
    assert [e.origin for e in switched] == ["panel", "panel"]
    with pytest.raises(ValueError):
        Meter(model="45").sim.emulation_switch()


# --- The current jacks --------------------------------------------------------------


def test_ten_amp_jack_accepts_only_its_ranges():
    # Run 3: with the lead in the 10 A jack, DC current took RANGE 5 and 6 and
    # refused 1 and 4, and AC current took RANGE 3 and refused 1; SIM_ASSUMPTIONS
    # "Current jack guesses" for the codes the bench didn't try.
    meter = Meter()
    meter.sim.move_lead("10A")
    [moved] = [e for e in meter.sim.log if e.origin == "lead"]
    assert (moved.kind, moved.detail["field"], moved.detail["new"]) == (
        "set",
        "lead",
        "10A",
    )
    for function, accepted, refused in [
        ("ADC", (5, 6), (1, 2, 3, 4)),
        ("AAC", (3, 4), (1, 2)),
        ("AACDC", (3, 4), (1, 2)),
    ]:
        meter.line(function)
        for code in accepted:
            assert meter.line(f"RANGE {code}") == ["=>"], (function, code)
            assert meter.ask("RANGE1?") == str(code)
        meter.esr()
        for code in refused:
            assert meter.line(f"RANGE {code}") == ["!>"], (function, code)
            assert meter.esr() == EXECUTION_ERROR
            assert meter.ask("RANGE1?") == str(accepted[-1])  # nothing changed


def test_ten_amp_autorange_picks_two_amps_in_dc_and_ac():
    # Run 3: in the 10 A jack, DC current's autorange read range 5 (2 A), and AC
    # current's read 4 just after selection; then 2 A, AC code 3 (SIM_ASSUMPTIONS
    # "Current jack guesses"). An ADC secondary read RANGE2? 5.
    meter = Meter()
    meter.sim.move_lead("10A")
    meter.line("ADC")
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "5"
    meter.line("AAC")
    assert meter.ask("RANGE1?") == "4"
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "3"
    meter.sim.set_input("amps_ac", 5.0)
    assert meter.ask("RANGE1?") == "4"
    meter.line("VDC")
    meter.line("ADC2")
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE2?") == "5"
    assert meter.ask("VAL2?") == "+0.00000E+0 ADC"


@pytest.mark.parametrize("jack", ["mA", "none"])
def test_ma_jack_refuses_ten_amp_ranges_and_changes_nothing(jack):
    # Run 3: with the lead in the mA jack, or in neither, DC current refused RANGE
    # 5 and 6 and took RANGE 1, and AC current refused 3 and 4; a refused range
    # changed nothing.
    meter = Meter()
    meter.sim.move_lead(jack)
    for function, accepted, refused in [
        ("ADC", (1, 2, 3, 4), (5, 6)),
        ("AAC", (1, 2), (3, 4)),
    ]:
        meter.line(function)
        for code in accepted:
            assert meter.line(f"RANGE {code}") == ["=>"], (function, code)
        meter.esr()
        for code in refused:
            assert meter.line(f"RANGE {code}") == ["!>"], (function, code)
            assert meter.esr() == EXECUTION_ERROR
            assert meter.ask("RANGE1?") == str(accepted[-1])
            assert meter.ask("AUTO?") == "0"
    meter.line("AUTO")
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "1"  # 0 A on the lowest range


def test_ma_relay_crossing_logs_a_break():
    # SIM_ASSUMPTIONS "mA relay" and "mA path": with the lead in the mA jack, a
    # change between the 200 µA and 2 mA ranges and the 20 mA and 200 mA ones (p.
    # 1-18) is a break; leaving the last current function opens the path and
    # entering one closes it. Nothing is logged in the 10 A jack or with no lead.
    meter = Meter()
    meter.sim.move_lead("mA")
    meter.line("ADC")
    meter.clock.sleep(6.0)
    for line in ("RANGE 1", "RANGE 2", "RANGE 3", "RANGE 4", "RANGE 2", "AAC", "VDC"):
        meter.line(line)
    meter.line("ADC2")
    meter.line("CLR2")
    paths = [e for e in meter.sim.log if e.kind == "current_path"]
    assert [(e.origin, e.detail["change"]) for e in paths] == [
        ("server", "close"),  # ADC, autorange on its top range, 200 mA
        ("meter", "break"),  # the first reading: autorange down to 200 µA
        ("server", "break"),  # RANGE 3
        ("server", "break"),  # RANGE 2
        ("server", "break"),  # AAC, on its 1 Ω shunt
        ("server", "open"),  # VDC
        ("server", "close"),  # ADC2
        ("server", "open"),  # CLR2
    ]
    assert paths[1].t == paths[0].t + 5.5  # when the first reading came
    assert paths[2].detail == {"change": "break", "function": "ADC", "range": 3}
    for jack in ("10A", "none"):
        meter = Meter()
        meter.sim.move_lead(jack)
        for line in (
            "ADC",
            "RANGE 6" if jack == "10A" else "RANGE 1",
            "RANGE 3",
            "VDC",
        ):
            meter.line(line)
        assert not [e for e in meter.sim.log if e.kind == "current_path"], jack


def test_autorange_logs_its_own_relay_crossings():
    # SIM_ASSUMPTIONS "mA relay": in autorange the range follows the signal, and so
    # does the relay; each crossing it makes is logged as the meter's, when it
    # happens, whether the signal moved or the first reading came.
    meter = Meter()
    meter.sim.move_lead("mA")
    meter.line("ADC")
    start = meter.clock.now
    meter.clock.sleep(6.0)  # range 4 (top) to 1 at the first reading
    meter.sim.set_input("amps_dc", 0.01)  # to range 3, the 20 mA range
    meter.clock.sleep(1.0)
    meter.sim.set_input("amps_dc", 0.0015)  # to range 2: across the relay again
    meter.sim.set_input("amps_dc", 0.0001)  # to range 1: the same side
    meter.clock.sleep(1.0)
    assert meter.ask("RANGE1?") == "1"  # a query sees nothing new
    paths = [e for e in meter.sim.log if e.kind == "current_path"]
    assert [(e.t - start, e.origin, e.detail["change"]) for e in paths] == [
        (0.0, "server", "close"),
        (5.5, "meter", "break"),
        (6.0, "meter", "break"),
        (7.0, "meter", "break"),
    ]
    # A fixed range doesn't follow the signal.
    meter.line("FIXED")
    meter.sim.set_input("amps_dc", 0.05)
    meter.clock.sleep(1.0)
    meter.ask("RANGE1?")
    assert len([e for e in meter.sim.log if e.kind == "current_path"]) == 4


def test_call_restores_line_settings():
    # Run 3: SAVE 6, then CALL 6 after a change to AC volts, rate F and format 1,
    # put back DC volts, rate S, autorange and format 2. SIM_ASSUMPTIONS "Recall
    # guesses": a slot holds the line settings and echo too, so one saved at other
    # settings cuts the link.
    meter = Meter()
    assert meter.line("SAVE 6") == ["=>"]
    for line in ("RATE F", "FORMAT 1", "VAC"):
        meter.line(line)
    assert meter.line("CALL 6") == ["=>"]
    expected = {"FUNC1?": "VDC", "RATE?": "S", "AUTO?": "1", "FORMAT?": "2"}
    for query, value in expected.items():
        assert meter.ask(query) == value, query
    assert meter.line("SAVE 7") == ["!>"] and meter.line("CALL 0") == ["!>"]
    faster = dataclasses.replace(SETTINGS, baud=19200)
    meter.sim.save_slot(3, line_settings=faster, echo=True, function="OHMS")
    assert meter.line("CALL 3", within=2.0) == []  # its prompt is lost
    assert meter.sim.state.line_settings == faster and meter.sim.state.echo
    port = SimSerialPort(
        meter.sim, faster, clock=meter.clock.monotonic, sleep=meter.clock.sleep
    )
    port.write(b"FUNC1?\r\n")
    assert lines(port.read(port.in_waiting)) == ["FUNC1?", "OHMS", "=>"]


def test_bytes_sent_at_other_line_settings_never_arrive():
    # SIM_ASSUMPTIONS "Line settings" and "Recall guesses": the reply to a CALL that
    # changes the line settings goes out at the new ones, so it never arrives, even
    # if the panel puts the old ones back before the host reads. What the meter sent
    # at the port's settings arrives, whatever it changed to afterwards.
    meter = Meter()
    faster = dataclasses.replace(SETTINGS, baud=19200)
    meter.sim.save_slot(3, line_settings=faster)
    t = meter.transport()
    t.send("CALL 3", meter.clock.now + 5)
    meter.sim.turn("line_settings", SETTINGS)
    with pytest.raises(AmbiguousIO):
        t.receive(PROMPT, meter.clock.now + 1)
    meter.port.write(b"SERIAL?\r\n")
    meter.sim.turn("line_settings", faster)
    assert lines(meter.waiting()) == ["1234567", "=>"]


def test_a_slot_keeps_the_wire_mode():
    # A slot holds the whole setup, the wire mode too (SIM_ASSUMPTIONS "Recall
    # guesses").
    meter = Meter()
    for line in ("OHMS", "WIRE4", "SAVE 1", "WIRE2", "CALL 1"):
        assert meter.line(line) == ["=>"], line
    assert meter.sim.state.wires == 4


# --- The Fluke 45's tables ---------------------------------------------------------


def test_fluke45_rate_dependent_range_codes():
    # F45 p. 5-25: at rate S each code means another range than at M and F; current
    # codes 1 to 3; 2-wire ohms only; no PRINT, SAVE, CALL or MNMX; HOLDTHRESH 1 to
    # 3. SIM_ASSUMPTIONS "Fluke 45 tables".
    meter = Meter(model="45")
    meter.sim.set_input("volts_dc", 0.15)
    meter.line("RANGE 1")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+150.00E-3 VDC"  # 300 mV at M
    meter.line("RATE S")
    meter.clock.sleep(4.0)
    assert meter.ask("RANGE1?") == "1"  # the code stays
    assert meter.ask("VAL?") == "+1E+9 VDC"  # 100 mV at S
    meter.line("RATE F")
    meter.clock.sleep(4.0)
    assert meter.ask("VAL?") == "+150.0E-3 VDC"
    for function, top in [("VDC", 5), ("OHMS", 7), ("ADC", 3), ("FREQ", 5)]:
        meter.line(function)
        assert meter.line(f"RANGE {top}") == ["=>"], function
        assert meter.line(f"RANGE {top + 1}") == ["!>"], function
    for line in (
        "WIRE4",
        "WIRE2",
        "PRINT 0",
        "SAVE 1",
        "CALL 1",
        "MNMX",
        "MNMXSET 1,0",
    ):
        assert meter.line(line) == ["?>"], line
    assert meter.line("HOLDTHRESH 4") == ["!>"]
    assert meter.line("HOLDTHRESH 3") == ["=>"]
    with pytest.raises(ValueError):
        meter.sim.save_slot(1)


def test_fluke45_autorange_moves_between_its_inputs():
    # F45 p. 2-5: in a current function, autorange takes the 10 A input while the
    # signal is there, and otherwise stays on the 100 mA input; it accepts every
    # range in either jack. With the lead in the mA jack and no signal, the hunt is
    # logged as a break (SIM_ASSUMPTIONS "Fluke 45 tables").
    meter = Meter(model="45")
    meter.sim.set_input("amps_dc", 0.05)
    meter.line("ADC")
    meter.clock.sleep(6.0)
    assert meter.ask("RANGE1?") == "2"  # 100 mA holds 50 mA
    meter.sim.move_lead("10A")
    assert meter.ask("RANGE1?") == "3"
    meter.sim.set_input("amps_dc", 0.0)
    assert meter.ask("RANGE1?") == "1"
    for code in (1, 2, 3):
        assert meter.line(f"RANGE {code}") == ["=>"]
    meter = Meter(model="45")
    meter.sim.move_lead("mA")
    meter.line("ADC")
    meter.sim.set_input("amps_dc", 0.02)  # a signal ends the hunt
    meter.clock.sleep(1.0)
    meter.sim.set_input("amps_dc", 0.0)  # and none starts it again
    paths = [e for e in meter.sim.log if e.kind == "current_path"]
    assert [(e.origin, e.detail["change"]) for e in paths] == [
        ("server", "close"),
        ("server", "break"),
        ("meter", "break"),
        ("meter", "break"),
    ]


def test_overload_and_underload_sentinels():
    # Runs 3 and 4: overload reads +1E+9 and the unit (1 V on 200 mV, 1 kΩ on 200 Ω,
    # an open in continuity). SIM_ASSUMPTIONS "Negative overload" for -1E+9, and
    # "Reading format guesses" for the top range's 10 % (p. 1-15). A Fluke 45's top
    # ohms range reads underload, +1 E-9 (F45 pp. 3-7, A-7).
    meter = Meter()
    meter.sim.set_input("volts_dc", 1.0)
    meter.line("RANGE 1")
    meter.clock.sleep(1.0)
    assert meter.ask("VAL?") == "+1E+9 VDC"
    meter.line("FORMAT 1")
    assert meter.ask("VAL?") == "+1E+9"
    meter.line("FORMAT 2")
    meter.sim.set_input("volts_dc", -1.0)
    meter.clock.sleep(0.5)
    assert meter.ask("VAL?") == "-1E+9 VDC"
    assert meter.line("REL") == ["!>"]  # an overload is no base
    meter.line("RANGE 5")
    meter.sim.set_input("volts_dc", 1050.0)
    meter.clock.sleep(1.0)
    assert meter.ask("VAL?") == "+1050.00E+0 VDC"
    meter.sim.set_input("volts_dc", 1150.0)
    meter.clock.sleep(0.5)
    assert meter.ask("VAL?") == "+1E+9 VDC"
    meter.sim.set_input("ohms", 1000.0)
    for function in ("OHMS", "CONT"):
        meter.line(function)
        if function == "OHMS":
            meter.line("RANGE 1")
        meter.clock.sleep(6.0)
        assert meter.ask("VAL?") == "+1E+9 OHMS", function
    meter.sim.set_input("ohms", math.inf)
    meter.line("OHMS")
    meter.line("AUTO")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+1E+9 OHMS"
    assert meter.ask("RANGE1?") == "7"
    meter = Meter(model="45")
    meter.line("OHMS")
    meter.line("RANGE 7")
    for rate, ohms, reading in [
        ("M", 10e6, "+1 E-9 OHMS"),
        ("M", 25e6, "+25.0E+6 OHMS"),
        ("S", 3e6, "+1 E-9 OHMS"),
        ("S", 5e6, "+5.0E+6 OHMS"),
    ]:
        meter.line(f"RATE {rate}")
        meter.sim.set_input("ohms", ohms)
        meter.clock.sleep(4.0)
        assert meter.ask("VAL?") == reading, (rate, ohms)


def test_compare_answers_against_its_limits():
    # SIM_ASSUMPTIONS "Compare": a dash until a reading completes, then HI, LO or
    # PASS for the latest reading against the limits.
    meter = Meter()
    meter.line("COMPHI 0.1")
    meter.line("COMPLO -0.1")
    meter.line("COMP")
    assert meter.ask("COMP?") == "-"
    meter.clock.sleep(0.5)
    assert meter.ask("COMP?") == "PASS"
    meter.sim.set_input("volts_dc", 0.15)
    meter.clock.sleep(0.5)
    assert meter.ask("COMP?") == "HI"
    meter.sim.set_input("volts_dc", -0.15)
    meter.clock.sleep(0.5)
    assert meter.ask("COMP?") == "LO"


def test_set_input_takes_a_known_input_and_a_number():
    meter = Meter()
    with pytest.raises(ValueError):
        meter.sim.set_input("watts", 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        meter.sim.set_input("ohms", math.nan)
    with pytest.raises(ValueError):
        meter.sim.move_lead("20A")  # type: ignore[arg-type]
    # VAC reads the size of its input; AC+DC the root of the sum of the squares.
    meter.sim.set_input("volts_dc", 0.03)
    meter.sim.set_input("volts_ac", -0.04)
    meter.line("VAC")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+40.000E-3 VAC"
    meter.line("VACDC")
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+50.000E-3 VACDC"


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
    "Readings:": "2026-12-13 runs 1, 2, 3 and 4",
    "Reading guesses:": None,
    "Reading format:": "2026-12-13 runs 1, 3 and 4",
    "Reading format guesses:": None,
    "Negative overload:": None,
    "Triggers:": "2026-12-13 run 1",
    "Trigger guesses:": None,
    "PRINT stream:": "2026-12-13 runs 1 and 2",
    "PRINT guesses:": None,
    "Reset:": "2026-12-13 runs 1 and 2",
    "Reset guesses:": None,
    "Fluke 45 reset:": None,
    "Power cycle:": "2026-12-13 run 2",
    "Power cycle guesses:": None,
    "Remote:": "2026-12-13 run 2",
    "Remote guesses:": None,
    "Panel menu:": "2026-12-13 run 2",
    "Emulation switch:": "2026-12-13 run 2",
    "Emulation guesses:": None,
    "Current jacks:": "2026-12-13 run 3",
    "Current jack guesses:": None,
    "mA path:": None,
    "mA relay:": None,
    "Save and recall:": "2026-12-13 run 3",
    "Recall guesses:": None,
    "Fluke 45 tables:": None,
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
