"""The serial transport: one line, one prompt.

The fake port behaves as pyserial's does: ``read(size)`` returns as soon as ``size``
bytes have arrived, or with what has arrived when ``timeout`` runs out, and
``in_waiting`` counts the bytes already there. Time is a FakeClock, so waiting costs
nothing. No test here needs pyserial.
"""

import bisect
import dataclasses
import errno
import grp
import os
import re
import subprocess
import sys
import termios
import types
from pathlib import Path
from unittest.mock import DEFAULT, Mock

import pytest
from conftest import FakeClock

from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.serial import (
    LineFraming,
    LineSettings,
    SerialTransport,
    open_serial_port,
)

FRAMING = LineFraming()
SETTINGS = LineSettings(
    baud=9600,
    data_bits=8,
    parity="none",
    stop_bits=1,
    flow_control="none",
    framing=FRAMING,
)
PROMPT = ReplyContract(ReplyKind.PROMPT, max_bytes=256, deadline_s=1.0)
READY = b"=>\r\n"
NO_ANSWER = (
    "no answer to Ctrl-C: check the meter's RS-232 settings against the bench file"
    " (baud, data bits, parity, stop bits, flow control). After a reset at its panel"
    " it may be back at the factory's 9600 baud"
)


class ScriptedSerialPort:
    """A SerialPort whose meter answers each write from a script, on fake time.

    ``answers`` maps the exact bytes of a write to what comes back: bytes, all at
    once, or ``(delay_s, data)`` chunks. A write it doesn't name gets no answer, as a
    line an open panel menu drops gets none. Ctrl-C gets ``ctrl_c`` (None: nothing).
    ``arrive`` puts bytes on the line at a given time, as a late reply or a stream
    would; chunks arrive in time order and are never split by later ones.

    ``events`` records each write and each read, in order, and ``wrote_at`` the time
    of each write. ``polls`` counts ``in_waiting`` calls; ``pending()`` is the test's
    own look, and isn't counted.

    pyserial reconfigures the port each time ``timeout`` or ``write_timeout`` is
    set. Here that can take fake time (``slow_setters``, seconds by name) or fail
    (``broken_setters``, an exception by name).
    """

    def __init__(self, clock, answers=None, *, ctrl_c=READY, waiting=b""):
        self.clock = clock
        self.answers = {b"\x03": ctrl_c, **(answers or {})}
        self.slow_setters = {}
        self.broken_setters = {}
        self._timeout = None
        self._write_timeout = None
        self.events = []
        self.writes = []
        self.wrote_at = []
        self.polls = 0
        self.closed = False
        self.gone = False  # the cable was unplugged: every call raises ENODEV
        self.read_error = None  # what every read raises
        self.write_blocks = False  # a write waits out write_timeout, then times out
        self.short_write = None  # a write takes only this many bytes
        self._line = []  # (ready_at, seq, data), in time order
        self._seq = 0
        if waiting:
            self.arrive(waiting)

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        self._reconfigure("timeout", value)

    @property
    def write_timeout(self):
        return self._write_timeout

    @write_timeout.setter
    def write_timeout(self, value):
        self._reconfigure("write_timeout", value)

    def _reconfigure(self, name, value):
        self._check()
        self.clock.now += self.slow_setters.get(name, 0.0)
        if name in self.broken_setters:
            raise self.broken_setters[name]
        setattr(self, "_" + name, value)

    def arrive(self, data, after=0.0):
        self._seq += 1
        bisect.insort(self._line, (self.clock.now + after, self._seq, bytes(data)))

    def pending(self):
        return sum(len(data) for at, _, data in self._line if at <= self.clock.now)

    @property
    def in_waiting(self):
        self._check()
        self.polls += 1
        return self.pending()

    def read(self, size):
        self._check()
        if self.read_error is not None:
            raise self.read_error
        end = None if self.timeout is None else self.clock.now + self.timeout
        out = bytearray()
        while len(out) < size:
            if self._line and self._line[0][0] <= self.clock.now:
                at, seq, data = self._line.pop(0)
                taken = data[: size - len(out)]
                out += taken
                if len(taken) < len(data):
                    self._line.insert(0, (at, seq, data[len(taken) :]))
                continue
            if self.timeout == 0:
                break
            coming = self._line[0][0] if self._line else None
            assert end is not None or coming is not None, "a read that never returns"
            if coming is None or (end is not None and coming > end):
                self.clock.now = max(self.clock.now, end)
                break
            self.clock.now = coming
        self.events.append(("read", bytes(out)))
        return bytes(out)

    def write(self, data):
        self._check()
        data = bytes(data)
        if self.write_blocks:
            assert self.write_timeout is not None, "a write that never returns"
            self.clock.now += self.write_timeout
            raise TimeoutError("Write timeout")  # pyserial's is an OSError too
        taken = data if self.short_write is None else data[: self.short_write]
        self.writes.append(taken)
        self.wrote_at.append(self.clock.now)
        self.events.append(("write", taken))
        answer = self.answers.get(data) if taken == data else None
        if isinstance(answer, bytes):
            self.arrive(answer)
        elif answer is not None:
            for delay, chunk in answer:
                self.arrive(chunk, after=delay)
        return len(taken)

    def reset_input_buffer(self):
        self._check()
        self._line = [entry for entry in self._line if entry[0] > self.clock.now]

    def close(self):
        self.closed = True

    def _check(self):
        assert not self.closed, "the transport used a closed port"
        if self.gone:
            raise OSError(errno.ENODEV, "No such device")


def make(
    answers=None,
    *,
    framing=FRAMING,
    node=None,
    usb_path=None,
    stream_line=None,
    **port_options,
):
    clock = FakeClock()
    port = ScriptedSerialPort(clock, answers, **port_options)
    t = SerialTransport(
        lambda: port,
        dataclasses.replace(SETTINGS, framing=framing),
        clock=clock.monotonic,
        sleep=clock.sleep,
        node=node,
        usb_path=usb_path,
        stream_line=stream_line,
    )
    return t, port, clock


def opened(answers=None, **options):
    t, port, clock = make(answers, **options)
    t.open()
    return t, port, clock


def transact(t, clock, command, contract=PROMPT):
    t.send(command, deadline=clock.now + 30)
    return t.receive(contract, deadline=clock.now + 30)


def poison(t, clock):
    """Time out on a line the meter never answers, as an open menu drops it."""
    t.send("MEAS?", deadline=clock.now + 30)
    with pytest.raises(AmbiguousIO):
        t.receive(PROMPT, deadline=clock.now + 30)
    assert t.poisoned


def reads_before_write(events, data):
    """Everything read before the first write of ``data``."""
    at = events.index(("write", data))
    return b"".join(chunk for kind, chunk in events[:at] if kind == "read")


def reopen(t, port):
    """Close the transport and open it again, on the same meter and cable."""
    t.close()
    port.closed = False
    t.open()


# A PRINT reading line, as the bench showed them: a reading and its unit, such as
# "+1.0123E-3 VDC", or a bare number in format 1. The family gives the transport its
# own test; this one is the tests'.
_READING = re.compile(r"[+-][0-9.]+E[+-][0-9]+( \S+)?")


def is_reading(line):
    return _READING.fullmatch(line) is not None


@pytest.mark.parametrize("streaming", [False, True])
def test_open_drains_before_ctrl_c_and_tracks_the_connection(streaming):
    t, port, clock = make(
        {b"VDC\r\n": READY},
        node="/dev/ttyUSB0",
        usb_path="3-2.1",
        stream_line=is_reading,
    )
    assert (t.node, t.usb_path, t.poisoned) == ("/dev/ttyUSB0", "3-2.1", False)
    assert (t.opened_with, t.just_cleared) == (None, False)
    stale = b"+1.0E-3 VDC\r\n=>\r\n"
    port.arrive(stale)
    if streaming:
        for i in range(50):
            port.arrive(b"+1.0E-3 VDC\r\n", after=0.02 * i + 0.001)
    else:
        port.arrive(b"+1.1E-3 VDC\r\n", after=0.03)
    start = clock.now
    t.open()
    # Wait for 50 ms of quiet, at most 300 ms even with PRINT running.
    assert port.wrote_at == [pytest.approx(start + (0.3 if streaming else 0.08))]
    if not streaming:
        assert reads_before_write(port.events, b"\x03") == stale + b"+1.1E-3 VDC\r\n"
    assert (t.opened_with, t.just_cleared, t.poisoned) == (b"\x03", True, False)
    with pytest.raises(TransportError, match="already open"):
        t.open()
    with pytest.raises(TransportError, match="RS-232 has no status byte"):
        t.read_stb(deadline=clock.now + 30)
    assert port.writes == [b"\x03"]

    transact(t, clock, "VDC")
    assert not t.just_cleared
    assert t.opened_with == b"\x03"
    t.clear(deadline=clock.now + 1)
    assert t.just_cleared
    t.close()
    assert port.closed
    assert not t.just_cleared
    t.close()
    with pytest.raises(TransportError, match="not open"):
        t.send("VDC", deadline=clock.now + 30)
    with pytest.raises(TransportError, match="not open"):
        t.listen(0.5)


def test_clear_and_receive_require_matching_framing():
    # The default framing needs a prompt even on the opening Ctrl-C.
    t, port, clock = make(ctrl_c=None)
    start = clock.now
    with pytest.raises(TransportError) as caught:
        t.open()
    assert str(caught.value) == NO_ANSWER
    assert not isinstance(caught.value, AmbiguousIO)
    assert port.writes == [b"\x03"]
    assert port.closed
    assert clock.now == pytest.approx(start + 1.0)
    assert (t.opened_with, t.just_cleared) == (None, False)

    t, port, _ = make()
    port.gone = True
    with pytest.raises(DeviceGone):
        t.open()
    assert port.closed

    for invalid in (("OK>",), ("?>", "!>")):
        with pytest.raises(ValueError):
            LineFraming(prompts=invalid)

    for framing, writes, missing in [
        (LineFraming(clear_byte=None), [], "no clear byte"),
        (LineFraming(prompts=()), [b"\x03"], "no prompt"),
        (LineFraming(prompts=(), clear_byte=None), [], "no clear byte"),
    ]:
        t, port, clock = opened(framing=framing, ctrl_c=None)
        assert port.writes == writes
        assert (t.opened_with, t.just_cleared, t.poisoned) == (None, False, False)
        with pytest.raises(TransportError, match=missing):
            t.clear(deadline=clock.now + 1)
        assert port.writes == writes
        if not framing.prompts:
            with pytest.raises(ValueError, match="prompt"):
                t.receive(PROMPT, deadline=clock.now + 30)

    t, _, clock = opened()
    for kind in (ReplyKind.NONE, ReplyKind.LINE, ReplyKind.BLOCK, ReplyKind.BINARY):
        with pytest.raises(ValueError):
            t.receive(ReplyContract(kind), deadline=clock.now + 30)
    assert not t.poisoned


@pytest.mark.parametrize(
    ("command", "answer", "expected"),
    [
        ("VDC", READY, b""),
        ("TWO?", b"A\r\nB\r\n=>\r\n", b"A\nB"),
        (
            "VAL?",
            [(0.01, b"+1.23"), (0.02, b"4E-3\r"), (0.03, b"\n=>"), (0.04, b"\r\n")],
            b"+1.234E-3",
        ),
        ("Q?", b"abc\r\ndef\r\n=>\r\n", b"abc\ndef"),
        ("BIG?", b"X" * 300 + b"\r\n=>\r\n", None),
        ("Q?", b"\xff\xfe\r\n=>\r\n", None),
    ],
)
def test_one_line_reads_through_one_prompt(command, answer, expected):
    wire = command.encode() + b"\r\n"
    t, port, clock = opened(
        {wire: answer, b"FUNC1?\r\n": b"VDC\r\n=>\r\n", b"VDC\r\n": READY}
    )
    if expected is None:
        with pytest.raises(ContractViolation):
            transact(t, clock, command)
    else:
        # The separating LF counts towards the cap.
        contract = dataclasses.replace(PROMPT, max_bytes=len(expected))
        assert transact(t, clock, command, contract) == expected
    assert port.writes == [b"\x03", wire]
    assert not t.poisoned
    assert port.pending() == 0
    if expected is None:
        assert transact(t, clock, "VDC") == b""
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == []


@pytest.mark.parametrize(
    ("command", "prompt", "kind", "lines"),
    [
        ("FOO", "?>", "command error", ()),
        ("RATE X", "!>", "execution error", ()),
        ("Q?", "!>", "execution error", ("part",)),
    ],
)
def test_refusal_keeps_the_link_usable(command, prompt, kind, lines):
    answer = "\r\n".join((*lines, prompt, "")).encode()
    t, _, clock = opened({command.encode() + b"\r\n": answer, b"VDC\r\n": READY})
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, command)
    refused = caught.value
    assert isinstance(refused, TransportError)
    assert not isinstance(refused, AmbiguousIO)
    assert (refused.command, refused.prompt, refused.kind) == (command, prompt, kind)
    assert InstrumentRefused(command, prompt).lines == ()
    assert refused.lines == lines
    assert not t.poisoned
    assert transact(t, clock, "VDC") == b""


@pytest.mark.parametrize("prompt", ["!>", "?>"])
def test_an_overflowed_refusal_is_never_a_bare_one(prompt):
    # A line over the cap is read through but not kept: the refusal after it would
    # otherwise look as if nothing came before the prompt.
    answer = b"X" * 80 + b"\r\n" + prompt.encode() + b"\r\n"
    t, port, clock = opened({b"FUNC2?\r\n": answer, b"FUNC1?\r\n": b"VDC\r\n=>\r\n"})
    with pytest.raises(ContractViolation, match="over its 64-byte cap"):
        transact(t, clock, "FUNC2?", dataclasses.replace(PROMPT, max_bytes=64))
    assert not t.poisoned and port.pending() == 0
    assert transact(t, clock, "FUNC1?") == b"VDC"


@pytest.mark.parametrize(
    ("answer", "lines"),
    [
        (b"!>\r\n", ()),
        (b"FUNC2?\r\n!>\r\n", ()),  # the one echo is dropped
        (b"FUNC2?\r\nFUNC2?\r\n!>\r\n", ("FUNC2?",)),  # a second one isn't
        (b"\r\n!>\r\n", ("",)),
        (b"\x1b\r\n!>\r\n", ("\x1b",)),
    ],
)
def test_a_refusal_keeps_every_line_but_the_one_echo(answer, lines):
    t, _, clock = opened({b"FUNC2?\r\n": answer})
    t.echo = True
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, "FUNC2?")
    assert (caught.value.prompt, caught.value.lines) == ("!>", lines)


@pytest.mark.parametrize(
    "command",
    ["A" * 51, "VDC;AUTO", "\x03", "VDC\r", "VDC\n", "VDC\x7f", "RANGE µ"],
)
def test_send_accepts_at_most_50_printable_ascii_bytes_on_one_line(command):
    t, port, clock = opened()
    port.arrive(b"stale\r\n")
    before = (list(port.events), port.polls)
    with pytest.raises(ValueError):
        t.send(command, deadline=clock.now + 30)
    assert (port.events, port.polls) == before
    assert port.writes == [b"\x03"]
    assert not t.poisoned
    assert not t.just_cleared
    t.send("A" * 50, deadline=clock.now + 30)
    assert port.writes[-1] == b"A" * 50 + b"\r\n"


@pytest.mark.parametrize(
    ("waiting", "tail", "filtering", "expected"),
    [
        (
            b"+1.0E-3\r\n=>\r\n",
            b"",
            None,
            [("unexpected", "+1.0E-3"), ("unexpected", "=>")],
        ),
        (b"+1.0E", b"-3\r\n", None, [("unexpected", "+1.0E-3")]),
        (b"+1.0E-3 V", b"DC\r\n", True, [("stream", "+1.0E-3 VDC")]),
        (b"+1.0E-3 VDC\r\n", b"", False, [("unexpected", "+1.0E-3 VDC")]),
        (
            b"+1.0123E-3 VDC\r\n+1.0124E-3 VDC\r\n",
            b"",
            True,
            [("stream", "+1.0123E-3 VDC"), ("stream", "+1.0124E-3 VDC")],
        ),
        (
            b"+1.0E-3 VDC\r\nOHMS\r\n=>\r\n",
            b"",
            True,
            [("stream", "+1.0E-3 VDC"), ("unexpected", "OHMS"), ("unexpected", "=>")],
        ),
    ],
)
def test_send_drains_even_a_partial_line_before_each_command(
    waiting, tail, filtering, expected
):
    t, port, clock = opened(
        {
            b"FUNC1?\r\n": [(0.05, b"VDC\r\n=>\r\nlate\r\n")],
            b"B?\r\n": [(0.01, b"2\r\n=>\r\n")],
        },
        stream_line=is_reading if filtering is not None else None,
    )
    if filtering is False:
        t.stop_stream_filter()
    port.arrive(waiting)
    if tail:
        port.arrive(tail, after=0.01)
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == expected
    # A line after the prompt waits for the next send.
    assert transact(t, clock, "B?") == b"2"
    assert t.take_unsolicited() == [("unexpected", "late")]


IDENTITY = b"TEKTRONIX, DMM4020, 1234567, 2.5 D2.0"


@pytest.mark.parametrize(("command", "reply"), [("*IDN?", IDENTITY), ("*ESR?", b"0")])
def test_stream_filter_preserves_the_reply_and_its_byte_budget(command, reply):
    answer = b"+1.0E-3 VDC\r\n" + reply + b"\r\n+1.1E-3 VDC\r\n=>\r\n"
    t, port, clock = opened(
        {command.encode() + b"\r\n": answer, b"VAL?\r\n": b"+1.0E-3 VDC\r\n=>\r\n"},
        stream_line=is_reading,
    )
    exact = dataclasses.replace(PROMPT, max_bytes=len(reply))
    assert transact(t, clock, command, exact) == reply
    assert t.take_unsolicited() == [
        ("stream", "+1.0E-3 VDC"),
        ("stream", "+1.1E-3 VDC"),
    ]
    assert transact(t, clock, "VAL?") == b""
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]
    t.stop_stream_filter()
    assert transact(t, clock, "VAL?") == b"+1.0E-3 VDC"
    assert t.take_unsolicited() == []
    t.start_stream_filter()
    assert transact(t, clock, "VAL?") == b""
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]
    t.stop_stream_filter()
    reopen(t, port)
    assert transact(t, clock, "VAL?") == b""
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]


def test_echo_is_stripped():
    t, port, clock = opened(
        {
            b"FUNC1?\r\n": b"FUNC1?\r\nVDC\r\n=>\r\n",
            b"VDC\r\n": b"VDC\r\n=>\r\n",
            b"FOO\r\n": b"FOO\r\n?>\r\n",
            b"X?\r\n": b"X?\r\nX?\r\n=>\r\n",
            b"Y?\r\n": b"A\r\nY?\r\n=>\r\n",
        },
        stream_line=is_reading,
    )
    assert t.echo is False
    assert transact(t, clock, "FUNC1?") == b"FUNC1?\nVDC"  # off: not stripped

    t.echo = True
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert transact(t, clock, "VDC") == b""
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, "FOO")
    assert caught.value.lines == ()
    assert transact(t, clock, "X?") == b"X?"  # only the first line can be the echo
    assert transact(t, clock, "Y?") == b"A\nY?"

    # A reading before the echo is set aside, and the echo is still stripped.
    port.answers[b"FUNC1?\r\n"] = b"+1.0E-3 VDC\r\nFUNC1?\r\nVDC\r\n=>\r\n"
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]

    reopen(t, port)  # a new connection starts with it off, for the family to detect
    assert t.echo is False


def test_an_echoed_ctrl_c_before_its_prompt_shows_that_echo_is_on():
    # As the bench's DMM4020 sends it with echo on: the byte, then => on one line.
    echoed = b"\x03" + READY
    t, port, clock = opened({b"FUNC1?\r\n": b"FUNC1?\r\nVDC\r\n=>\r\n"}, ctrl_c=echoed)
    assert t.echo is True and transact(t, clock, "FUNC1?") == b"VDC"
    poison(t, clock)
    t.clear(clock.now + 5)
    assert t.echo is True and transact(t, clock, "FUNC1?") == b"VDC"
    # A plain => doesn't show that echo is off, and a line that isn't repeated is read
    # as well.
    port.answers |= {b"\x03": READY, b"X?\r\n": b"VDC\r\n=>\r\n"}
    t.clear(clock.now + 5)
    assert t.echo is True
    assert transact(t, clock, "FUNC1?") == transact(t, clock, "X?") == b"VDC"
    # Nothing else passes for the prompt.
    for line in ("\x03\x03=>", " \x03=>", "\x03 =>", "\x04=>", "\x03?>", "=>\x03"):
        port.answers[b"\x03"] = line.encode() + b"\r\n"
        with pytest.raises(AmbiguousIO):
            t.clear(clock.now + 5)


def test_listen_returns_lines_without_sending():
    t, port, clock = opened({b"FUNC1?\r\n": [(0.05, b"VDC\r\n=>\r\n")]})
    start = clock.now
    port.arrive(b"+1.0E-3 VDC\r\n", after=0.1)
    port.arrive(b"+1.1E-3 VDC\r\n", after=0.3)
    port.arrive(b"+1.2E-3 V", after=0.45)  # a line begun within the listen...
    port.arrive(b"DC\r\n", after=0.55)  # ...and ended after it
    assert t.listen(0.5) == ["+1.0E-3 VDC", "+1.1E-3 VDC"]
    assert clock.now == pytest.approx(start + 0.5)
    assert port.writes == [b"\x03"]
    assert t.just_cleared  # it sent nothing, so the open's clear is still the last
    assert t.take_unsolicited() == []  # returned, not set aside
    assert t.listen(0.04) == []  # the line's end hasn't come yet

    # The line it ran out of time for is whole at the next send, and not the reply.
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("unexpected", "+1.2E-3 VDC")]

    # A listen can finish a line that send began draining.
    port.arrive(b"+1.0E")
    port.arrive(b"-3\r\n", after=0.01)
    t.send("FUNC1?", deadline=clock.now + 30)
    assert t.listen(0.02) == ["+1.0E-3"]
    assert t.receive(PROMPT, deadline=clock.now + 30) == b"VDC"
    assert t.take_unsolicited() == []

    # The timeout setter delays this read past the deadline. Keep the whole line.
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"+1.0E-3 VDC\r\n", after=0.15)
    port.slow_setters["timeout"] = 0.2
    assert t.listen(0.1) == []
    port.slow_setters.clear()
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]

    for invalid in (-1.0, float("nan")):
        with pytest.raises(ValueError):
            t.listen(invalid)
    port.read_error = OSError(errno.EIO, "Input/output error")
    port.arrive(b"+1.0E-3 VDC\r\n", after=0.1)
    with pytest.raises(AmbiguousIO, match="listening"):
        t.listen(0.5)
    assert t.poisoned


def test_unsolicited_lines_are_bounded_and_counted_per_connection():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"".join(b"+%d.0E-3 VDC\r\n" % i for i in range(250)))
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [
        ("stream", f"+{i}.0E-3 VDC") for i in range(50, 250)
    ]
    assert t.unsolicited_dropped == 50
    assert t.take_unsolicited() == []
    for reading in ("+1.0E-3 VDC", "+1.1E-3 VDC"):
        port.arrive(reading.encode() + b"\r\n")
        transact(t, clock, "FUNC1?")
        assert t.take_unsolicited() == [("stream", reading)]
        assert t.unsolicited_dropped == 50
    reopen(t, port)
    port.arrive(b"".join(b"+%d.0E-3 VDC\r\n" % i for i in range(201)))
    transact(t, clock, "FUNC1?")
    assert t.unsolicited_dropped == 1
    reopen(t, port)
    assert t.take_unsolicited() == []
    assert t.unsolicited_dropped == 0


def assert_poisoned(t, port, clock):
    assert t.poisoned
    late = b"+1.0E-3\r\n=>\r\n"
    port.arrive(late)
    before = (list(port.events), port.polls, port.pending(), list(port.writes))
    for call in (
        lambda: t.send("VDC", deadline=clock.now + 30),
        lambda: t.send("FUNC1?", deadline=clock.now + 30),
        lambda: t.send("*IDN?", deadline=clock.now + 30),
        lambda: t.receive(PROMPT, deadline=clock.now + 30),
        lambda: t.listen(0.5),
    ):
        with pytest.raises(TransportError, match="needs recovery") as caught:
            call()
        assert type(caught.value) is TransportError
    assert (port.events, port.polls, port.pending(), port.writes) == before


@pytest.mark.parametrize(
    ("sequence_s", "form_s", "late_lf"),
    [(30, 1, False), (0.4, 5, False), (0, 1, False), (30, 1, True)],
    ids=["form", "sequence", "expired", "late LF"],
)
def test_missing_prompt_by_the_read_deadline_poisons_the_link(
    sequence_s, form_s, late_lf
):
    t, port, clock = opened()
    command = "MEAS?"
    if late_lf:
        # Setting the timeout takes time too. The LF completes => too late.
        command = "VDC"
        port.answers[b"VDC\r\n"] = [(0.1, b"=>\r"), (1.2, b"\n")]
        port.slow_setters["timeout"] = 0.3
    t.send(command, deadline=clock.now + 30)
    start = clock.now
    contract = dataclasses.replace(PROMPT, deadline_s=form_s)
    with pytest.raises(AmbiguousIO) as caught:
        t.receive(contract, deadline=start + sequence_s)
    assert clock.now == pytest.approx(
        start + (1.2 if late_lf else min(sequence_s, form_s))
    )
    assert (caught.value.phase, caught.value.command) == ("read", command)
    assert_poisoned(t, port, clock)


@pytest.mark.parametrize("clear", [False, True], ids=["send", "clear"])
@pytest.mark.parametrize("slow", [False, True], ids=["expired", "reconfiguring"])
def test_no_write_past_the_deadline(clear, slow):
    t, port, clock = opened()
    if clear:
        poison(t, clock)
    if slow:
        port.slow_setters["write_timeout"] = 0.6
    deadline = clock.now + (0.5 if slow else 0)
    with pytest.raises(AmbiguousIO if clear and slow else DeadlineExceeded):
        if clear:
            t.clear(deadline)
        else:
            t.send("VDC", deadline)
    if slow:
        assert clock.now > deadline
    assert port.writes == ([b"\x03", b"MEAS?\r\n"] if clear else [b"\x03"])
    assert t.poisoned is clear


@pytest.mark.parametrize(
    ("recovering", "stale", "answer"),
    [
        (True, True, READY),
        (True, True, None),
        (True, False, None),
        (False, False, None),
    ],
)
def test_clear_needs_a_fresh_ctrl_c_prompt(recovering, stale, answer):
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"})
    if recovering:
        poison(t, clock)
    waiting = b"+1.0E-3\r\n=>\r\n" if stale else b""
    if waiting:
        port.arrive(waiting)
    mark = len(port.events)
    port.answers[b"\x03"] = answer
    if answer:
        t.clear(deadline=clock.now + 1)
        assert not t.poisoned
        assert t.just_cleared
        assert t.take_unsolicited() == []
        assert transact(t, clock, "FUNC1?") == b"VDC"
    else:
        with pytest.raises(AmbiguousIO) as caught:
            t.clear(deadline=clock.now + 1)
        assert caught.value.phase == "read"
        assert not t.just_cleared
        assert_poisoned(t, port, clock)
    assert reads_before_write(port.events[mark:], b"\x03") == waiting


@pytest.mark.parametrize(
    ("fault", "failure", "error"),
    [
        ("unplug", None, DeviceGone),
        ("unplug before clear", None, DeviceGone),
        ("short", None, AmbiguousIO),
        ("blocked", None, AmbiguousIO),
        ("configure", termios.error(errno.EIO, "I/O error"), AmbiguousIO),
        ("write", OSError(errno.EIO, "I/O error"), AmbiguousIO),
        ("drain", OSError(errno.EIO, "I/O error"), AmbiguousIO),
        ("drain", RuntimeError(), RuntimeError),
        ("write", RuntimeError(), RuntimeError),
        ("clear", RuntimeError(), RuntimeError),
    ],
)
def test_interrupted_write_or_drain_poisons_the_link(fault, failure, error):
    t, port, clock = opened()
    if fault == "unplug before clear":
        poison(t, clock)
    before = list(port.writes)
    match fault:
        case "unplug" | "unplug before clear":
            port.gone = True
        case "short":
            port.short_write = 2
        case "blocked":
            port.write_blocks = True
        case "configure":
            port.broken_setters["write_timeout"] = failure
        case "drain":
            port.arrive(b"stale\r\n")
            port.read_error = failure
        case "write" | "clear":
            port.write = Mock(side_effect=failure)

    deadline = clock.now + 0.5
    with pytest.raises(error) as caught:
        if fault in ("clear", "unplug before clear"):
            t.clear(deadline)
        else:
            t.send("VDC", deadline)
    if error is AmbiguousIO:
        expected = "read" if fault == "drain" else "write"
        assert (caught.value.phase, caught.value.command) == (expected, "VDC")
        if fault == "drain":
            assert caught.value.detail.startswith(
                "emptying the port before sending it: "
            )
    if fault == "short":
        assert "short write: 2 of 5 bytes" in str(caught.value)
        assert port.writes == [b"\x03", b"VD"]
    else:
        assert port.writes == before
    if fault == "blocked":
        assert port.write_timeout == pytest.approx(0.5)
        assert clock.now == pytest.approx(deadline)
    assert not t.just_cleared
    assert_poisoned(t, port, clock)


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("receive", DeviceGone),
        ("bare error", AmbiguousIO),
        ("missing node", DeviceGone),
        ("configure", AmbiguousIO),
        ("partial reply", RuntimeError),
    ],
)
def test_port_loss_and_read_errors(tmp_path, fault, error):
    node = tmp_path / "ttyUSB0"
    node.touch()
    t, port, clock = opened(node=str(node))
    command = "FUNC1?" if fault == "partial reply" else "MEAS?"
    t.send(command, deadline=clock.now + 30)
    if fault in ("bare error", "missing node"):
        # pyserial can report an unplug without an errno.
        port.read_error = OSError(
            "device reports readiness to read but returned no data"
        )
        if fault == "missing node":
            node.unlink()
    elif fault == "configure":
        port.broken_setters["timeout"] = termios.error(errno.EIO, "I/O error")
    elif fault == "partial reply":
        port.arrive(b"VD", after=0.01)
        port.arrive(b"C\r\n=>\r\n", after=0.02)
        port.read = Mock(wraps=port.read, side_effect=[DEFAULT, RuntimeError()])
    else:
        port.gone = True

    with pytest.raises(error) as caught:
        t.receive(PROMPT, deadline=clock.now + 30)
    assert port.writes == [b"\x03", command.encode() + b"\r\n"]
    if error is AmbiguousIO:
        assert (caught.value.phase, caught.value.command) == ("read", "MEAS?")
    assert_poisoned(t, port, clock)


# Opening the port with pyserial (a stand-in here: the tests never import it)

NODE = DeviceNode(
    path=Path("/dev/ttyUSB0"),
    usb_path="3-2.1",
    vid="0403",
    pid="6001",
    usb_serial="1234567",
)


class SerialException(OSError):
    """pyserial's, which subclasses OSError (IOError)."""


@pytest.fixture
def pyserial(monkeypatch):
    """A stand-in ``serial`` module that records how Serial was called."""
    fake = types.ModuleType("serial")
    fake.calls = []
    fake.error = None
    fake.port = object()

    def serial_class(**kwargs):
        fake.calls.append(kwargs)
        if fake.error is not None:
            raise fake.error
        return fake.port

    fake.Serial = serial_class
    monkeypatch.setitem(sys.modules, "serial", fake)
    return fake


def test_pyserial_is_loaded_only_for_an_exclusive_open(pyserial):
    code = (
        "import sys; import beamfind.transports.serial; print('serial' in sys.modules)"
    )
    run = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert run.stdout.strip() == "False"

    assert open_serial_port(NODE, SETTINGS) is pyserial.port
    (call,) = pyserial.calls
    assert call["port"] == "/dev/ttyUSB0"
    assert call["exclusive"] is True
    assert (call["baudrate"], call["bytesize"], call["parity"], call["stopbits"]) == (
        9600,
        8,
        "N",
        1,
    )
    assert (call["xonxoff"], call["rtscts"], call["dsrdtr"]) == (False, False, False)

    other = LineSettings(
        baud=1200,
        data_bits=7,
        parity="even",
        stop_bits=2,
        flow_control="rtscts",
        framing=FRAMING,
    )
    open_serial_port(NODE, other)
    call = pyserial.calls[-1]
    assert (call["baudrate"], call["bytesize"], call["parity"], call["stopbits"]) == (
        1200,
        7,
        "E",
        2,
    )
    assert (call["xonxoff"], call["rtscts"], call["dsrdtr"]) == (False, True, False)
    for flow, flag in (("xonxoff", "xonxoff"), ("dsrdtr", "dsrdtr")):
        open_serial_port(NODE, dataclasses.replace(other, flow_control=flow))
        call = pyserial.calls[-1]
        assert [name for name in ("xonxoff", "rtscts", "dsrdtr") if call[name]] == [
            flag
        ]
    odd = dataclasses.replace(other, parity="odd")
    open_serial_port(NODE, odd)
    assert pyserial.calls[-1]["parity"] == "O"


IN_USE = "the serial port is in use by another program"


@pytest.mark.parametrize(
    ("code", "detail", "error", "message"),
    [
        (
            errno.EAGAIN,
            "Could not exclusively lock port /dev/ttyUSB0: [Errno 11] try again",
            TransportError,
            IN_USE,
        ),
        (errno.EBUSY, "could not open port /dev/ttyUSB0: busy", TransportError, IN_USE),
        (None, "Could not exclusively lock port /dev/ttyUSB0", TransportError, IN_USE),
        (errno.ENOENT, "could not open port /dev/ttyUSB0", DeviceGone, "/dev/ttyUSB0"),
        (errno.ENODEV, "could not open port /dev/ttyUSB0", DeviceGone, "/dev/ttyUSB0"),
        (errno.EIO, "could not open port: I/O error", TransportError, "/dev/ttyUSB0"),
        (errno.EACCES, "could not open port: denied", TransportError, "systemd"),
    ],
)
def test_open_serial_port_names_the_failure(
    pyserial, tmp_path, code, detail, error, message
):
    pyserial.error = (
        SerialException(detail) if code is None else SerialException(code, detail)
    )
    node = NODE
    if code == errno.EACCES:
        node = dataclasses.replace(NODE, path=tmp_path / "ttyUSB0")
        node.path.touch()
    with pytest.raises(error, match=message) as caught:
        open_serial_port(node, SETTINGS)
    if message == IN_USE:
        assert str(caught.value) == IN_USE
    if code == errno.EACCES:
        group = grp.getgrgid(os.stat(node.path).st_gid).gr_name
        assert f"no access to {node.path}" in str(caught.value)
        assert f"group {group}" in str(caught.value)
        # No metadata available to look up the group.
        with pytest.raises(TransportError) as caught:
            open_serial_port(
                dataclasses.replace(NODE, path=tmp_path / "gone"), SETTINGS
            )
        assert "uucp" in str(caught.value)
        assert "dialout" in str(caught.value)
