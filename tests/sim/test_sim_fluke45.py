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
from conftest import FakeClock, sim_assumptions
from hypothesis import example, given, settings
from hypothesis import strategies as st

from beamfind.sim.fluke45 import PanelLocked, SimDMM4020, SimEvent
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

SIM_ASSUMPTIONS = sim_assumptions("fluke45")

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
OTHER_SERIAL = "1234567"[::-1]  # A different meter on the same cable.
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

    def expect(self, *commands: str, prompt: str = "=>") -> None:
        """Each command should get just this prompt."""
        for command in commands:
            assert self.line(command) == [prompt], command

    def check(self, replies: dict[str, str]) -> None:
        for query, value in replies.items():
            assert self.ask(query) == value, query

    def check_time(self, query: str, seconds: float, *reply: str) -> None:
        answer, took = self.timed(query)
        assert answer == [*reply, "=>"], query
        assert took == pytest.approx(seconds, abs=0.02), query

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

    # A blocking read must still have a bound in a test.
    meter.port.timeout = None
    meter.port.write(b"SERIAL?\r\n")
    assert meter.port.read(len(b"1234567\r\n=>\r\n")) == b"1234567\r\n=>\r\n"
    start = meter.clock.now
    with pytest.raises(AssertionError, match="no timeout"):
        meter.port.read(1)
    assert meter.clock.now - start == pytest.approx(BLOCK_LIMIT_S, abs=0.02)

    # Even if sleep wakes 10 ms late, a 10 ms read leaves late bytes pending.
    def late_sleep(seconds: float) -> None:
        meter.clock.sleep(seconds + 0.01)

    for due_s, read in [(0.015, b""), (0.005, b"x")]:
        device = LateLine(meter.clock.now + due_s, b"x")
        port = SimSerialPort(
            device, SETTINGS, clock=meter.clock.monotonic, sleep=late_sleep
        )
        port.timeout = 0.01
        assert port.read(1) == read
        assert port.in_waiting == 1 - len(read)


def test_bytes_cross_only_at_matching_line_settings():
    meter = Meter()
    meter.write(b"\x03")
    meter.write(b"*IDN?\r\n\x03\x03")
    assert meter.port.clear_calls == 3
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
        assert meter.port.clear_calls == 0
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


@pytest.mark.parametrize("unplug", [False, True], ids=["muted", "unplugged"])
def test_link_loss_discards_only_bytes_due_while_disconnected(unplug):
    meter = Meter()
    sim, port = meter.sim, meter.port
    t = meter.transport()

    def disconnect(on):
        if unplug:
            sim.gone = on
        else:
            sim.mute(on)

    port.write(b"SERIAL?\r\n")
    disconnect(True)
    if unplug:
        for call in (
            lambda: port.write(b"*IDN?\r\n"),
            lambda: port.read(1),
            lambda: port.in_waiting,
            port.reset_input_buffer,
        ):
            with pytest.raises(OSError) as raised:
                call()
            assert raised.value.errno == errno.ENODEV
        with pytest.raises(DeviceGone):
            t.send("*IDN?", meter.clock.now + 5)
        port.close()
        disconnect(False)
        with pytest.raises(OSError) as raised:
            port.read(1)
        assert raised.value.errno == errno.EBADF
        meter.port = meter.open_port()
        assert meter.port.write(b"\x03") == 1
        assert meter.waiting().endswith(b"=>\r\n")
    else:
        assert lines(meter.waiting()) == ["1234567", "=>"]
        assert meter.write(b"VAC\r\n*IDN?\r\n\x03") == b""
        port.timeout = 1
        assert port.read(1) == b""
        disconnect(False)
        assert meter.write(b"\x03") == b"=>\r\n"
        assert meter.ask("FUNC1?") == "VDC"

    # A reset runs, but its delayed prompt and readings due during a cut are lost.
    meter.esr()
    meter.port.write(b"*RST\r\n")
    meter.clock.sleep(1.0)
    disconnect(True)
    meter.clock.sleep(5.0)
    disconnect(False)
    assert meter.waiting() == b""
    assert meter.esr() == POWER_ON
    meter.line("PRINT 1")
    meter.clock.sleep(1.0)
    disconnect(True)
    meter.clock.sleep(2.0)
    disconnect(False)
    assert meter.waiting() == b""
    meter.clock.sleep(0.5)
    assert lines(meter.waiting())


def test_extra_serial_digit_lasts_until_power_or_mode_changes():
    meter = Meter()
    assert meter.ask("*IDN?") == IDENTITY
    for digit in (0, 5):
        meter.sim.set_extra_serial_digit(digit)
        for _ in range(2):
            assert meter.ask("*IDN?") == f"TEKTRONIX, DMM4020, 1234567{digit}, 2.5 D2.0"
        assert meter.ask("SERIAL?") == "1234567"
    meter.sim.power_cycle()
    assert meter.ask("*IDN?") == IDENTITY
    meter.sim.set_extra_serial_digit(3)
    meter.sim.emulation_switch()
    assert meter.ask("*IDN?") == "FLUKE, 45, 1234567, 2.5 D2.0"
    meter.sim.emulation_switch()
    assert meter.ask("*IDN?") == IDENTITY


@pytest.mark.parametrize(
    ("model", "identity"),
    [
        ("DMM4020", "TEKTRONIX, DMM4020, {}, 2.5 D2.0"),  # run 1
        ("8808A", "FLUKE, 8808A, {}, 2.5 D2.0"),  # 8808A manual p. 4-6
        ("45", "FLUKE, 45, {}, 1.0 D1.0"),  # F45 p. C-3
    ],
)
def test_identity_and_reading_units_per_model(model, identity):
    for serial in ("1234567", OTHER_SERIAL):
        meter = Meter(model=model, serial=serial)
        t = meter.transport()
        assert meter.transact(t, "*IDN?") == identity.format(serial).encode()
        assert meter.transact(t, "SERIAL?") == serial.encode()

    if model == "DMM4020":
        with pytest.raises(ValueError, match="model"):
            SimDMM4020("8846A")
        meter = Meter()
        assert meter.ask("*IDN?") == IDENTITY
        assert meter.esr() == POWER_ON
        assert meter.esr() == 0
        meter.write(b"*ID")  # the first meter's partial line goes with it
        meter.sim.serial = OTHER_SERIAL
        assert meter.sim.serial == OTHER_SERIAL
        assert meter.esr() == POWER_ON
        assert meter.ask("*IDN?") == f"TEKTRONIX, DMM4020, {OTHER_SERIAL}, 2.5 D2.0"
        assert meter.ask("SERIAL?") == OTHER_SERIAL
        swaps = [e for e in meter.sim.log if e.kind == "set" and e.origin == "power"]
        assert {e.detail["field"] for e in swaps} == {"serial", "esr"}

    # Runs 1 and 3. The 8808A follows the DMM4020. F45 p. 5-28 gives
    # continuity in volts. See "Reading format guesses" for AC+DC current.
    meter = Meter(model=model)
    units = {"FREQ": "HZ", "CONT": "VDC" if model == "45" else "OHMS", "DIODE": "VDC"}
    for function in PRIMARIES:
        unit = units.get(function, function)
        meter.expect(function)
        number, _, shown = meter.ask("VAL?").partition(" ")
        assert shown == unit, function
        meter.line("FORMAT 1")
        assert meter.ask("VAL?") == number, function
        meter.line("FORMAT 2")


def test_each_complete_line_gets_one_prompt():
    # Runs 1 and 2. CR LF counts once even across writes.
    meter = Meter()
    for ending in (b"\r\n", b"\r", b"\n"):
        assert lines(meter.write(b"*IDN?" + ending)) == [IDENTITY, "=>"]
        assert meter.write(b"\r\n") == b"=>\r\n"
    assert lines(meter.write(b"SERIAL?\r")) == ["1234567", "=>"]
    assert meter.write(b"\n") == b""
    assert lines(meter.write(b"\r\r")) == ["=>", "=>"]
    assert lines(meter.write(b"VAC\r\n*IDN?\r\n")) == ["=>", IDENTITY, "=>"]
    assert meter.sim.state.function == "VAC"
    assert meter.ask("*idn?") == IDENTITY
    meter.expect("rate m")
    assert meter.ask("Rate?") == "M"

    # A partial line waits for its terminator unless Ctrl-C clears it.
    assert meter.write(b"*ID") == b""
    meter.clock.sleep(2.0)
    assert meter.waiting() == b""
    assert lines(meter.write(b"N?\r\n")) == [IDENTITY, "=>"]
    assert meter.esr() == POWER_ON  # nothing else: bit 7 from its power-up
    assert meter.write(b"*ID") == b""
    assert meter.write(b"\x03") == b"=>\r\n"
    assert meter.line("N?") == ["?>"]  # the *ID was dropped
    assert meter.ask("*IDN?") == IDENTITY
    # SIM_ASSUMPTIONS "Link guesses" covers settings surviving Ctrl-C.
    assert meter.ask("RATE?") == "M"
    assert meter.write(b"\x03\r\n") == b"=>\r\n=>\r\n"  # run 1, Ctrl-C then CR LF
    [clear] = [e for e in meter.sim.log if e.kind == "clear"][:1]
    assert clear.detail["partial"] == "*ID"

    # Run 1 sent 120 bytes of *IDN? and spaces; SIM_ASSUMPTIONS "Line length".
    meter = Meter()
    meter.esr()
    assert meter.line("*IDN?".ljust(120)) == [IDENTITY, "=>"]
    assert meter.line("RATE M".ljust(121)) == ["!>"]
    assert meter.esr() == DEVICE_ERROR
    assert meter.ask("RATE?") == "S"  # it didn't run
    assert meter.ask("*IDN?") == IDENTITY  # and the link is in step


def test_prompts_replies_and_status_bits():
    # Runs 1 and 2. Each error drops the rest of its line. Only queries
    # that ran count toward the limit (SIM_ASSUMPTIONS "Query count").
    # See SIM_ASSUMPTIONS "Parsing" for extra and missing arguments, and
    # "Link guesses" for a setting before an error on the same line.
    meter = Meter()
    assert meter.esr() == POWER_ON
    assert meter.esr() == 0
    for line in (
        "FOO",
        "FOO?",
        b"\xff",
        b"*ID\xffN?",
        "VDC 1",
        "*IDN? 1",
        "*IDN?,SERIAL?",
        "FOO;*IDN?",
    ):
        assert meter.line(line) == ["?>"], line
        assert meter.esr() == COMMAND_ERROR, line
    for line in ("RATE X", "RANGE 9", "*SRE 300", "RATE", "RATE X;VAC"):
        meter.expect(line, prompt="!>")
        assert meter.esr() == EXECUTION_ERROR, line
    assert meter.ask("FUNC1?") == "VDC"

    joined = f"{IDENTITY};1234567"
    for command, answer, bits in [
        ("*IDN?;SERIAL?", [joined, "=>"], 0),
        ("*IDN?;FOO", [IDENTITY, "?>"], COMMAND_ERROR),
        ("*IDN?;FOO;SERIAL?;*OPC?", [IDENTITY, "?>"], COMMAND_ERROR),
        ("*IDN?;SERIAL?;FUNC2?;*OPC?", [joined, "!>"], EXECUTION_ERROR),
        (";".join(["*IDN?"] * 9), ["0", "=>"], QUERY_ERROR),
        ("*IDN?;SERIAL?;*OPC?", ["0", "=>"], QUERY_ERROR),
        ("*IDN?;SERIAL?;*OPC?;FOO", ["0", "?>"], QUERY_ERROR | COMMAND_ERROR),
        ("VAC;*IDN?;SERIAL?;RATE M", [joined, "=>"], 0),
    ]:
        assert meter.line(command) == answer, command
        assert meter.esr() == bits, command
    assert meter.ask("FUNC1?") == "VAC"
    assert meter.line("VDC;*IDN?;SERIAL?;FUNC1?") == ["0", "=>"]
    assert meter.ask("FUNC1?") == "VDC"
    assert meter.esr() == QUERY_ERROR
    meter.expect("VAC;FOO", prompt="?>")
    assert meter.ask("FUNC1?") == "VAC"
    assert meter.esr() == COMMAND_ERROR
    meter.expect("VDC")
    assert meter.line("VAC;*OPC?") == ["1", "=>"]
    assert meter.sim.state.function == "VAC"

    meter.expect("FOO", prompt="?>")
    meter.expect("RATE X", prompt="!>")
    assert meter.line("*CLS") == ["=>"]  # p. 4-16
    assert meter.esr() == 0
    meter.line("*OPC")
    assert meter.esr() == 1
    assert meter.ask("*OPC?") == "1"  # at parse time (run 1)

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


def test_primary_changes_control_the_secondary_and_range():
    # All combinations from p. A-2, including those tried in runs 1 and 3.
    observed = {}
    for primary, secondary in itertools.product(PRIMARIES, PAIRS):
        meter = Meter()
        meter.expect(primary)
        meter.esr()
        answer = meter.line(f"{secondary}2")
        observed[primary, secondary] = answer
        if primary in PAIRS[secondary]:
            assert answer == ["=>"], (primary, secondary)
            assert meter.ask("FUNC2?") == secondary
            assert meter.esr() == 0
        else:
            assert answer == ["!>"], (primary, secondary)
            meter.expect("FUNC2?", prompt="!>")
            assert meter.esr() == EXECUTION_ERROR
    for pair in [("VDC", "VAC"), ("VAC", "FREQ"), ("FREQ", "VAC"), ("OHMS", "OHMS")]:
        assert observed[pair] == ["=>"], pair
    for pair in [("VDC", "FREQ"), ("OHMS", "VDC"), ("CONT", "VAC"), ("DIODE", "VDC")]:
        assert observed[pair] == ["!>"], pair

    # Run 1 and p. 3-6. No secondary, then different and matching functions.
    meter = Meter()
    meter.esr()
    meter.expect("FUNC2?", prompt="!>")
    assert meter.esr() == EXECUTION_ERROR
    meter.expect("RANGE2?", prompt="!>")
    meter.expect("VAC2")
    meter.check({"FUNC2?": "VAC", "RANGE2?": "5"})
    meter.expect("CLR2")
    meter.expect("FUNC2?", prompt="!>")
    meter.expect("CLR2", "VAC", "FREQ2")
    assert meter.ask("RANGE2?") == "4"
    meter.expect("RANGE 3", "VAC2")
    assert meter.ask("RANGE2?") == "3"

    # Run 3 and SIM_ASSUMPTIONS "Primary change guesses".
    for primary, secondary, then in [
        ("VDC", "ADC", "ADC"),
        ("VDC", "VAC", "ADC"),
        ("VDC", "VAC", "VAC"),
        ("VDC", "VAC", "VDC"),
        ("OHMS", "OHMS", "OHMS"),
    ]:
        meter.expect(primary, f"{secondary}2", then)
        meter.expect("FUNC2?", prompt="!>")

    # Primary changes keep the range where possible (run 2). They release
    # modifiers and the range they fixed (SIM_ASSUMPTIONS "Primary change guesses").
    meter = Meter()
    meter.expect("RANGE 5", "VAC")
    meter.check({"RANGE1?": "5", "AUTO?": "0"})
    meter.expect("OHMS", "RANGE 7", "FREQ")
    meter.check({"RANGE1?": "4", "AUTO?": "0"})
    meter.expect("AUTO", "VDC")
    assert meter.ask("AUTO?") == "1"
    meter = Meter()
    meter.expect("REL", "HOLD", "VAC")
    meter.check({"MOD?": "0", "AUTO?": "1"})


@pytest.mark.parametrize(
    ("function", "top"),
    [
        ("VDC", 5),
        ("VAC", 5),
        ("VACDC", 5),
        ("OHMS", 7),
        ("ADC", 6),
        ("AAC", 4),
        ("AACDC", 4),
        ("FREQ", 4),
        ("CONT", 1),
        ("DIODE", 1),
    ],
)
def test_range_and_rate_follow_the_function(function, top):
    # Run 3 and SIM_ASSUMPTIONS "Range codes" and "Continuity and diode guesses".
    meter = Meter()
    if function in ("CONT", "DIODE"):
        meter.expect("RATE M", function)
        meter.check({"FUNC1?": function, "RANGE1?": "1", "AUTO?": "0", "RATE?": "F"})
        meter.esr()
        for refused in ("AUTO", "RANGE 2", "VAC2", "VDC2"):
            meter.expect(refused, prompt="!>")
            assert meter.esr() == EXECUTION_ERROR
        meter.expect("RATE S", "FIXED", "REL", "HOLD", "COMP", prompt="!>")
        meter.expect("VDC")
        meter.check({"RATE?": "M", "AUTO?": "1"})
        return

    meter.sim.move_lead("10A")
    meter.expect(function, f"RANGE {top}")
    assert meter.ask("RANGE1?") == str(top)
    meter.expect(f"RANGE {top + 1}", "RANGE 0", prompt="!>")
    assert meter.ask("RANGE1?") == str(top)
    meter.expect("AUTO")
    assert meter.ask("AUTO?") == "1"
    meter.expect("FIXED")
    assert meter.ask("AUTO?") == "0"
    meter.expect("RANGE 1.0", prompt="!>")
    for rate in ("S", "M", "F", "s"):
        meter.expect(f"RATE {rate}")
        assert meter.ask("RATE?") == rate.upper()


def test_modifiers_fix_the_active_range_and_report_their_values():
    # The manual's modifier table (pp. 4-19 to 4-21, 4-24); SIM_ASSUMPTIONS
    # "Modifiers" and "RELCLR and MMCLR".
    meter = Meter()
    assert meter.line("REL") == ["=>"]
    assert meter.ask("MOD?") == "32" and meter.ask("AUTO?") == "0"
    meter.expect("AUTO", "RANGE 3", prompt="!>")  # p. 4-21 and "Range codes"
    assert meter.line("RELCLR") == ["=>"]
    assert meter.ask("MOD?") == "0" and meter.ask("AUTO?") == "1"
    assert meter.line("RELSET 1.5") == ["=>"]
    assert meter.ask("RELSET?") == "+1.5E+0"
    meter.expect("RELSET 2000", "RELSET X", prompt="!>")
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
    # DBCLR clears MIN/MAX too (p. 4-19). The return to autorange is the
    # guess in SIM_ASSUMPTIONS "DBCLR".
    meter.expect("DBCLR")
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

    # Each form fixes the range in use, even after switching back to AUTO
    # from a different fixed range (pp. 4-20, 4-21).
    for command in (
        "REL",
        "RELSET 0.1",
        "MIN",
        "MAX",
        "MNMX",
        "MINSET 0.1",
        "MAXSET 0.1",
        "MNMXSET 0.2, 0.1",
        "FIXED",
    ):
        meter = Meter()
        meter.expect("RANGE 5", "AUTO")
        meter.clock.sleep(1.0)
        in_use = meter.ask("RANGE1?")
        assert in_use != "5"
        meter.expect(command)
        meter.check({"AUTO?": "0", "RANGE1?": in_use})

    # A number too big for a float is refused like any out-of-range value, and a
    # tiny one is answered back in the meter's form.
    meter = Meter()
    meter.esr()
    for line in ("COMPHI 1E999", "COMPLO -1E999", "RELSET 1E999", "MNMXSET 1E999,0"):
        assert meter.line(line) == ["!>"], line
        assert meter.esr() == EXECUTION_ERROR
    assert meter.sim.state.compare_hi == 0.0 and meter.sim.state.modifiers == 0
    assert meter.line("RELSET 5E-324") == ["=>"]
    assert float(meter.ask("RELSET?")) == 5e-324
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


def test_compare_reports_the_latest_reading_only_while_enabled():
    # Run 1: COMP? !> with compare off; COMPHI? and COMPLO? aren't queries.
    meter = Meter()
    meter.esr()
    assert meter.line("COMP?") == ["!>"]
    assert meter.esr() == EXECUTION_ERROR
    for query in ("COMPHI?", "COMPLO?"):
        assert meter.line(query) == ["?>"]
        assert meter.esr() == COMMAND_ERROR
    # SIM_ASSUMPTIONS "Compare": on, it answers a dash until a reading completes.
    meter.expect("COMPHI 1.5", "COMPLO -1")
    assert (meter.sim.state.compare_hi, meter.sim.state.compare_lo) == (1.5, -1.0)
    assert meter.line("COMP") == ["=>"]
    assert meter.ask("MOD?") == "68"  # compare turns Touch Hold on (p. 4-24)
    assert meter.ask("COMP?") == "-"
    assert meter.line("COMPCLR") == ["=>"]
    assert meter.ask("MOD?") == "0"
    assert meter.line("COMP?") == ["!>"]

    meter.expect("COMPHI 0.1", "COMPLO -0.1", "COMP")
    assert meter.ask("COMP?") == "-"
    for volts, result in [(0, "PASS"), (0.15, "HI"), (-0.15, "LO")]:
        meter.sim.set_input("volts_dc", volts)
        meter.clock.sleep(0.5)
        assert meter.ask("COMP?") == result


@pytest.mark.parametrize("echo", [False, True])
def test_serial_transport_recovers_from_dropped_or_garbled_lines(echo):
    # Run 1 with echo off, and SIM_ASSUMPTIONS "Echo" for the other case.
    meter = Meter(echo=echo)
    if echo:
        assert meter.line("*idn?") == ["*idn?", IDENTITY, "=>"]
        assert meter.line("FOO") == ["FOO", "?>"]
        # Byte by byte, as on the bench: Ctrl-C too, and a line's own end.
        assert meter.write(b"\x03") == b"\x03=>\r\n"
        assert meter.write(b"FUNC1?\n") == b"FUNC1?\nVDC\r\n=>\r\n"
    t = meter.transport()
    t.echo = echo
    assert meter.transact(t, "SERIAL?") == b"1234567"
    assert meter.transact(t, "*IDN?") == IDENTITY.encode()
    assert meter.transact(t, "VAC") == b""
    with pytest.raises(InstrumentRefused) as refused:
        meter.transact(t, "FOO")
    assert refused.value.prompt == "?>"
    t.clear(meter.clock.now + 5)
    assert meter.transact(t, "FUNC1?") == b"VAC"

    if not echo:
        # Even an empty line consumes one queued fault.
        meter.expect("VDC")
        meter.sim.next_line("ignore")
        meter.sim.next_line("ignore")
        assert meter.write(b"\r\nVAC\r\n") == b""
        assert meter.ask("FUNC1?") == "VDC"
        with pytest.raises(ValueError):
            meter.sim.next_line("drop")  # type: ignore[arg-type]
        meter.sim.next_line("ignore")
        assert meter.line("VAC") == []
        assert meter.ask("FUNC1?") == "VDC"
        meter.sim.next_line("garble")
        raw = meter.write(b"VAC\r\n")
        assert raw and all(prompt.encode() not in raw for prompt in PROMPTS)
        assert meter.ask("FUNC1?") == "VAC"  # It ran despite the garbled answer.

    for action in ("ignore", "garble"):
        meter.sim.next_line(action)
        t.send("*IDN?", meter.clock.now + 5)
        with pytest.raises(AmbiguousIO):
            t.receive(PROMPT, meter.clock.now + 5)
        t.clear(meter.clock.now + 5)
        assert meter.transact(t, "*IDN?") == IDENTITY.encode()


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
        ("power", lambda: setattr(meter.sim, "serial", OTHER_SERIAL)),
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


def test_val_waits_only_for_a_new_function_rate_or_range():
    # Runs 1 to 3. The sim rounds the longest waits up to 5.5 s after
    # a function change, 1.1 s for just the rate (run 2). A waiting VAL?
    # sets bit 2 even though the reading and prompt are good.
    meter = Meter()
    meter.expect("WIRE4", prompt="!>")
    meter.sim.set_input("volts_ac", 0.25)
    meter.sim.set_input("ohms", 1000.92)
    meter.esr()
    assert meter.timed("VAL?") == (["+0.000E-3 VDC", "=>"], 0)
    assert meter.esr() == 0
    meter.expect("VAC")
    meter.check_time("VAL?", 5.5, "+0.25000E+0 VAC")
    assert meter.esr() == QUERY_ERROR
    assert meter.timed("VAL?") == (["+0.25000E+0 VAC", "=>"], 0)
    assert meter.esr() == 0
    meter.expect("RATE M")
    meter.check_time("VAL1?", 1.1, "+0.2500E+0 VAC")
    assert meter.esr() == QUERY_ERROR
    meter.expect("RATE S", "OHMS")
    assert meter.ask("*STB?") == "0"
    meter.check_time("VAL?", 5.5, "+1.00092E+3 OHMS")
    assert meter.ask("*STB?") == "16"
    assert meter.ask("RANGE1?") == "2"
    meter.esr()

    # Run 3. Selecting the same range leaves the current reading available.
    meter.expect("RANGE 2")
    assert meter.timed("VAL?") == (["+1.00092E+3 OHMS", "=>"], 0)
    assert meter.esr() == 0
    meter.expect("RANGE 1")
    meter.check_time("VAL?", 0.46, "+1E+9 OHMS")
    assert meter.esr() == QUERY_ERROR
    meter.expect("RANGE 3")
    assert meter.ask("VAL?") == "+1.0009E+3 OHMS"
    meter.expect("AUTO")
    assert meter.timed("VAL?") == (["+1.0009E+3 OHMS", "=>"], 0)
    meter.clock.sleep(0.4)
    assert meter.ask("VAL?") == "+1.00092E+3 OHMS"
    meter.expect("WIRE4")
    assert meter.timed("VAL?")[1] == 0
    assert meter.ask("FUNC1?") == "OHMS"
    assert meter.sim.state.wires == 4
    meter.expect("FORMAT 1")
    assert meter.timed("VAL?")[1] == 0
    assert meter.ask("FORMAT?") == "1"
    meter.expect("FORMAT 3", prompt="!>")
    assert meter.ask("FORMAT?") == "1"
    meter.expect("WIRE2")
    assert meter.sim.state.wires == 2
    meter.expect("OHMS2")
    meter.clock.sleep(6.0)
    meter.expect("CLR2")
    assert meter.timed("VAL?")[1] == 0

    # A second line queues behind a waiting VAL?.
    meter.expect("FORMAT 2", "VDC")
    meter.port.write(b"VAL?\r\nFUNC1?\r\n")
    assert meter.waiting() == b""
    meter.clock.sleep(6.0)
    assert lines(meter.waiting()) == ["+0.000E-3 VDC", "=>", "VDC", "=>"]


def test_meas_waits_for_a_fresh_reading_on_both_displays():
    # Run 1. MEAS? waits at the selected rate without setting bit 2.
    meter = Meter()
    meter.sim.set_input("volts_dc", -3e-6)
    meter.esr()
    for rate, seconds, reading in [
        ("S", 0.46, "-0.003E-3 VDC"),
        ("M", 0.1, "-0.00E-3 VDC"),
        ("F", 0.06, "-0.00E-3 VDC"),
    ]:
        meter.expect(f"RATE {rate}")
        meter.clock.sleep(4.0)
        for query in ("MEAS?", "MEAS1?"):
            meter.check_time(query, seconds, reading)
    meter.expect("VAC2")
    meter.clock.sleep(6.0)
    meter.check_time("MEAS?", 1.6, "-0.00E-3 VDC,+0.00E-3 VAC")
    meter.check_time("MEAS2?", 1.6, "+0.00E-3 VAC")
    assert meter.esr() == 0
    meter.expect("VDC")
    meter.check_time("MEAS?", 5.5, "-0.00E-3 VDC")
    assert meter.esr() == 0
    meter.expect("MEAS2?", prompt="!>")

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


@pytest.mark.parametrize("trigger", [2, 3, 4, 5])
def test_triggered_readings_wait_for_a_trigger_and_clear_drops_the_queue(trigger):
    # Run 1 for type 2. SIM_ASSUMPTIONS "Link guesses" and "Trigger guesses"
    # for bit 2 and the other trigger types.
    meter = Meter()
    meter.expect(f"TRIGGER {trigger}")
    assert meter.ask("TRIGGER?") == str(trigger)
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

    if trigger != 2:
        return

    # Run 1. The last reading stays until *TRG. Changing trigger type
    # delays the first *TRG. Repeating it leaves the usual delay in force.
    meter = Meter()
    meter.expect("TRIGGER 6", "TRIGGER 0", "*TRG", prompt="!>")
    meter.sim.set_input("volts_dc", 0.1)
    meter.clock.sleep(0.5)
    meter.expect(f"TRIGGER {trigger}")
    assert meter.ask("VAL?") == "+100.000E-3 VDC"
    meter.sim.set_input("volts_dc", 0.15)
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+100.000E-3 VDC"
    meter.expect("*TRG")
    assert meter.ask("VAL?") == "+150.000E-3 VDC"
    meter.sim.set_input("volts_dc", 0.05)
    assert meter.line("*TRG;VAL?") == ["+50.000E-3 VDC", "=>"]
    assert meter.ask("VAL?") == "+50.000E-3 VDC"
    meter.expect("VDC")
    assert meter.line("VAL?", within=8.0) == []
    # SIM_ASSUMPTIONS "Link guesses" extends Ctrl-C to a waiting VAL?.
    assert meter.write(b"\x03") == b"=>\r\n"
    meter.expect("TRIGGER 1")
    assert meter.ask("TRIGGER?") == "1"
    meter.clock.sleep(6.0)
    assert meter.ask("VAL?") == "+50.000E-3 VDC"
    meter.expect("RATE M")
    meter.clock.sleep(4.0)
    meter.expect("TRIGGER 2")
    for seconds in (2.7, 0.1, 0.1):
        meter.check_time("*TRG", seconds)
    meter.expect("TRIGGER 3")
    # SIM_ASSUMPTIONS "Trigger guesses" gives the first trigger after the
    # switch from type 2 the full 2.7 s. The bench saw 0.46 s here.
    meter.check_time("*TRG", 2.7)
    meter.check_time("*TRG", 0.46)
    meter.expect("TRIGGER 3")
    meter.check_time("*TRG", 0.46)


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


def test_print_streams_and_survives_reset_and_power_cycle():
    # Runs 1 and 2: PRINT 1 streamed every reading, in format 1 or 2, mixed into the
    # replies; it survived *RST and a power cycle, and PRINT 0 stopped it.
    meter = Meter()
    meter.expect("PRINT 50000")
    assert meter.sim.state.print_rate == 50000
    meter.expect("PRINT 3", prompt="!>")
    meter.expect("PRINT 0")
    assert meter.sim.state.print_rate == 0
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


@pytest.mark.parametrize("model", ["DMM4020", "45"])
def test_power_up_settings_and_bit_7(model):
    # DMM4020 runs 1 and 2. The Fluke 45 uses its stored setup and leaves
    # the status registers alone on *RST (F45 pp. 3-19, 3-20, 5-20).
    # See SIM_ASSUMPTIONS "Reset guesses" and "Power cycle guesses" for
    # the settings and registers the runs didn't check and the queued lines.
    meter = Meter(model=model)
    factory = {"FUNC1?": "VDC", "AUTO?": "1", "TRIGGER?": "1"}
    if model == "45":
        factory.update({"RATE?": "M", "HOLDTHRESH?": "2", "DBREF?": "16"})
        assert meter.esr() == POWER_ON
        meter.check(factory)
        meter.expect(
            "OHMS", "RATE S", "TRIGGER 3", "HOLDTHRESH 3", "DBREF 5", "FORMAT 1"
        )
        meter.expect("FOO", prompt="?>")
        meter.expect("*RST")
        meter.check({**factory, "FORMAT?": "1"})
        assert meter.esr() == COMMAND_ERROR

        meter.expect("VAC", "RATE F", "RANGE 2")
        meter.sim.store_power_up()
        meter.expect("VDC", "RATE S", "*RST")
        stored = {"FUNC1?": "VAC", "RATE?": "F", "RANGE1?": "2", "AUTO?": "0"}
        meter.check(stored)
        meter.expect("OHMS")
        meter.sim.power_cycle()
        meter.check(stored)
        assert meter.esr() == POWER_ON
        return

    factory.update({"RATE?": "S", "HOLDTHRESH?": "1", "MOD?": "0"})
    meter.check(factory)
    meter.check({"FORMAT?": "2", "DBREF?": "1", "RELSET?": "+0.E+0"})
    meter.check({"*SRE?": "0", "*ESE?": "0"})
    assert meter.esr() == POWER_ON
    assert meter.sim.state.print_rate == 0 and not meter.sim.state.echo

    meter.expect("VAC", "RATE F", "FORMAT 1", "VDC2", "RANGE 3", "HOLDTHRESH 3")
    meter.expect("REL", "TRIGGER 2", "PRINT 2")
    meter.expect("FOO", prompt="?>")
    meter.check_time("*RST", 2.9)
    meter.check({**factory, "FORMAT?": "1"})
    assert meter.ask("*STB?") == "0"
    meter.expect("FUNC2?", prompt="!>")
    assert meter.sim.state.print_rate == 2
    assert meter.esr() == POWER_ON | COMMAND_ERROR | EXECUTION_ERROR
    assert lines(meter.write(b"*RST\r\n*IDN?\r\n")) == []
    meter.clock.sleep(3.0)
    assert lines(meter.waiting()) == ["=>", IDENTITY, "=>"]
    with pytest.raises(ValueError, match="Fluke 45"):
        meter.sim.store_power_up()

    # A power cycle clears old errors and drops partial and queued lines.
    meter = Meter()
    meter.esr()
    meter.expect("FORMAT 1", "VAC", "RATE F", "TRIGGER 2", "HOLDTHRESH 3", "REL")
    meter.expect("*ESE 4", "DBREF 5")
    meter.expect("FOO", prompt="?>")
    meter.expect("REMS")
    meter.write(b"*ID")
    meter.sim.power_cycle()
    assert meter.esr() == POWER_ON
    meter.check({**factory, "FORMAT?": "1", "*ESE?": "0", "DBREF?": "5"})
    meter.expect("N?", prompt="?>")
    assert meter.sim.state.remote == "local"
    [power] = [e for e in meter.sim.log if e.kind == "power"]
    assert power.detail["partial"] == "*ID"
    meter.port.write(b"VAC\r\nVAL?\r\nSERIAL?\r\n")
    meter.clock.sleep(1.0)
    meter.sim.power_cycle()
    meter.clock.sleep(10.0)
    assert meter.waiting() == b"=>\r\n"  # Only VAC answered before power was lost.
    [_, power] = [e for e in meter.sim.log if e.kind == "power"]
    assert power.detail["ended"] == "VAL?" and power.detail["dropped"] == ["SERIAL?"]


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
    meter.expect("REMS", "LOCS")
    meter.sim.turn("rate", "F")
    assert meter.ask("RATE?") == "F"
    # A key turn the matching command would refuse changes nothing.
    with pytest.raises(ValueError):
        meter.sim.turn("range", 9)
    with pytest.raises(ValueError):
        meter.sim.turn("brightness", 3)

    # SIM_ASSUMPTIONS "Remote guesses": the stricter guess, untried on the bench.
    meter = Meter()
    for line in ("OHMS", "SAVE 2", "VDC", "REMS"):
        meter.line(line)
    meter.sim.press_s(2)
    assert meter.ask("FUNC1?") == "OHMS"
    assert meter.sim.state.remote == "key"
    with pytest.raises(ValueError, match="S keys"):
        Meter(model="45").sim.press_s(1)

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
        meter.sim.save_slot(4, serial=OTHER_SERIAL)
    with pytest.raises(ValueError):
        meter.sim.press_s(7)


def test_menu_drops_lines_but_ctrl_c_answers():
    # Run 2: while a panel menu was open, lines were dropped with no reply, no
    # prompt and no error bit, and nothing ran when it closed; Ctrl-C answered.
    # See SIM_ASSUMPTIONS "Link guesses" for Ctrl-C leaving settings alone.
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


@pytest.mark.parametrize(("jack", "offered"), [("mA", (1, 2)), ("10A", (3, 4))])
def test_emulation_dc_current_ranges_at_s(jack, offered):
    meter = Meter()
    meter.sim.emulation_switch()
    meter.sim.move_lead(jack)
    meter.expect("ADC", "RATE S")
    readings = ("+0.0000E-3", "+0.000E-3", "+0.00000E+0", "+0.0000E+0")
    for code in range(1, 7):
        if code in offered:
            meter.expect(f"RANGE {code}")
            assert meter.ask("RANGE1?") == str(code)
            assert meter.ask("MEAS1?") == f"{readings[code - 1]} ADC"
        else:
            meter.expect(f"RANGE {code}", prompt="!>")
    meter.expect("AUTO")
    meter.clock.sleep(6.0)
    assert int(meter.ask("RANGE1?")) in offered


def test_emulation_switch_and_fluke45_range_codes():
    # Run 2. The emulated identity keeps its own firmware. Both directions
    # select manual range 5. A subsequent *RST restores autorange.
    meter = Meter()
    meter.esr()
    meter.expect("VAC", "RATE F")
    for identity in ("FLUKE, 45, 1234567, 2.5 D2.0", IDENTITY):
        meter.sim.emulation_switch()
        assert meter.ask("*IDN?") == identity
        meter.check({"FUNC1?": "VDC", "RANGE1?": "5", "AUTO?": "0", "RATE?": "S"})
        assert meter.esr() == POWER_ON
        meter.expect("*RST")
        assert meter.ask("AUTO?") == "1"
        meter.esr()
    switched = [
        e for e in meter.sim.log if e.kind == "set" and e.detail["field"] == "emulating"
    ]
    assert [e.origin for e in switched] == ["panel", "panel"]
    with pytest.raises(ValueError):
        Meter(model="45").sim.emulation_switch()

    # Some codes differ at S and current uses codes 1 to 3 (F45 p. 5-25).
    # HOLDTHRESH takes 1 to 3 (p. 5-23). See the command tables (pp. 5-22 to
    # 5-29) and SIM_ASSUMPTIONS "Fluke 45 tables" for the missing commands.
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
    meter.expect("WIRE4", "WIRE2", "PRINT 0", "SAVE 1", "CALL 1", prompt="?>")
    meter.expect("MNMX", "MNMXSET 1,0", prompt="?>")
    meter.expect("HOLDTHRESH 4", prompt="!>")
    meter.expect("HOLDTHRESH 3")
    with pytest.raises(ValueError):
        meter.sim.save_slot(1)


@pytest.mark.parametrize(
    ("model", "jack"),
    [("DMM4020", "10A"), ("DMM4020", "mA"), ("DMM4020", "none"), ("45", "10A")],
)
def test_current_ranges_follow_the_lead(model, jack):
    if model == "45":
        # F45 p. 2-5: in a current function, autorange takes the 10 A input while the
        # signal is there, and otherwise stays on the 100 mA input; it accepts every
        # range in either jack.
        meter = Meter(model=model)
        meter.sim.set_input("amps_dc", 0.05)
        meter.line("ADC")
        meter.clock.sleep(6.0)
        assert meter.ask("RANGE1?") == "2"  # 100 mA holds 50 mA
        meter.sim.move_lead(jack)
        assert meter.ask("RANGE1?") == "3"
        meter.sim.set_input("amps_dc", 0.0)
        assert meter.ask("RANGE1?") == "1"
        for code in (1, 2, 3):
            assert meter.line(f"RANGE {code}") == ["=>"]
        return

    # Run 3. See "Current jack guesses" for untried ranges and AC+DC.
    meter = Meter()
    meter.sim.move_lead(jack)
    if jack == "10A":
        [moved] = [e for e in meter.sim.log if e.origin == "lead"]
        assert (moved.kind, moved.detail["field"], moved.detail["new"]) == (
            "set",
            "lead",
            "10A",
        )
    for function, small, large in [
        ("ADC", (1, 2, 3, 4), (5, 6)),
        ("AAC", (1, 2), (3, 4)),
        ("AACDC", (1, 2), (3, 4)),
    ]:
        accepted, refused = (large, small) if jack == "10A" else (small, large)
        meter.expect(function)
        for code in accepted:
            meter.expect(f"RANGE {code}")
            assert meter.ask("RANGE1?") == str(code)
        meter.esr()
        for code in refused:
            meter.expect(f"RANGE {code}", prompt="!>")
            assert meter.esr() == EXECUTION_ERROR
            meter.check({"RANGE1?": str(accepted[-1]), "AUTO?": "0"})
    if jack != "10A":
        meter.expect("AAC", "AUTO")
        meter.clock.sleep(6.0)
        assert meter.ask("RANGE1?") == "1"
    else:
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


@pytest.mark.parametrize("model", ["DMM4020", "45"])
def test_ma_relay_crossing_logs_a_break(model):
    # SIM_ASSUMPTIONS "mA relay" and "mA path": with the lead in the mA jack, a
    # change between the 200 µA and 2 mA ranges and the 20 mA and 200 mA ones (p.
    # 1-18) is a break; leaving the last current function opens the path and
    # entering one closes it. Nothing is logged in the 10 A jack or with no lead.
    meter = Meter(model=model)
    meter.sim.move_lead("mA")
    meter.expect("ADC")
    if model == "45":
        # With no signal the hunt for an input can interrupt the circuit
        # (SIM_ASSUMPTIONS "Fluke 45 tables").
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
        return
    meter.clock.sleep(6.0)
    meter.expect("RANGE 1", "RANGE 2", "RANGE 3", "RANGE 4", "RANGE 2")
    meter.expect("AAC", "VDC", "ADC2", "CLR2")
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
    for jack, code in [("10A", 6), ("none", 1)]:
        meter = Meter()
        meter.sim.move_lead(jack)
        for line in ("ADC", f"RANGE {code}", "RANGE 3", "VDC"):
            meter.line(line)
        assert not [e for e in meter.sim.log if e.kind == "current_path"], jack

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
    meter.expect("FIXED")
    meter.sim.set_input("amps_dc", 0.05)
    meter.clock.sleep(1.0)
    assert meter.ask("RANGE1?") == "1"
    assert len([e for e in meter.sim.log if e.kind == "current_path"]) == 4


def test_call_restores_the_setup_including_line_settings_and_wire_mode():
    # Run 3: SAVE 6, then CALL 6 after a change to AC volts, rate F and format 1,
    # put back DC volts, rate S, autorange and format 2. SIM_ASSUMPTIONS "Recall
    # guesses": a slot holds the line settings and echo too, so one saved at other
    # settings cuts the link.
    meter = Meter()
    assert meter.line("SAVE 6") == ["=>"]
    for line in ("RATE F", "FORMAT 1", "VAC"):
        meter.line(line)
    assert meter.line("CALL 6") == ["=>"]
    meter.check({"FUNC1?": "VDC", "RATE?": "S", "AUTO?": "1", "FORMAT?": "2"})
    meter.expect("SAVE 7", "CALL 0", prompt="!>")
    faster = dataclasses.replace(SETTINGS, baud=19200)
    meter.sim.save_slot(3, line_settings=faster, echo=True, function="OHMS")
    assert meter.line("CALL 3", within=2.0) == []  # its prompt is lost
    assert meter.sim.state.line_settings == faster and meter.sim.state.echo
    port = SimSerialPort(
        meter.sim, faster, clock=meter.clock.monotonic, sleep=meter.clock.sleep
    )
    port.write(b"FUNC1?\r\n")
    assert lines(port.read(port.in_waiting)) == ["FUNC1?", "OHMS", "=>"]

    # A slot holds the whole setup, the wire mode too (SIM_ASSUMPTIONS "Recall
    # guesses").
    meter = Meter()
    meter.expect("OHMS", "WIRE4", "SAVE 1", "WIRE2", "CALL 1")
    assert meter.sim.state.wires == 4


def test_readings_follow_the_input_and_signal_overload():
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

    # Run 1: VAC read RANGE1? 5 just after selection; then the lowest range that
    # holds the value (SIM_ASSUMPTIONS "Reading guesses").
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
    "Extra serial digit:": "2026-12-20",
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
    "DBCLR:": None,
    "RELCLR and MMCLR:": None,
    "Relative base:": None,
    "Compare:": None,
    "Echo:": "2026-12-24",
    "Echo with a menu open:": None,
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
    "Emulated DC current at S:": "2026-12-20",
    "Emulation guesses:": None,
    "Current jacks:": "2026-12-13 run 3 and 2026-12-29",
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
        if keys[0] == "Negative overload:":
            assert "-1E+9" in assumption and "stricter guess" in assumption
        if keys[0] == "DBCLR:":
            for term in ("REL", "MIN/MAX", "autorange", "stricter guess"):
                assert term in assumption
    assert found == SETTLED_BY

    [entry] = [a for a in SIM_ASSUMPTIONS if a.startswith("Query count:")]
    assert "nine *IDN?" in entry and "Not yet settled" in entry
