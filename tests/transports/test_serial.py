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
    " (baud, data bits, parity, stop bits, flow control)"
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


def make(answers=None, *, framing=FRAMING, node=None, stream_line=None, **port_options):
    clock = FakeClock()
    port = ScriptedSerialPort(clock, answers, **port_options)
    t = SerialTransport(
        lambda: port,
        dataclasses.replace(SETTINGS, framing=framing),
        clock=clock.monotonic,
        sleep=clock.sleep,
        node=node,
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


# Opening, and the Ctrl-C that comes first


def test_open_sends_ctrl_c_first_and_needs_its_prompt():
    t, port, clock = make()
    t.open()
    assert port.writes == [b"\x03"]
    assert not t.poisoned

    t, port, clock = make(ctrl_c=None)
    start = clock.now
    with pytest.raises(TransportError) as caught:
        t.open()
    assert str(caught.value) == NO_ANSWER
    assert not isinstance(caught.value, AmbiguousIO)
    assert port.writes == [b"\x03"]
    assert port.closed
    assert clock.now == pytest.approx(start + 1.0)  # the open's clear waits 1 s
    assert t.opened_with is None
    assert not t.just_cleared


def test_open_drains_before_the_clear():
    stale = b"+1.0E-3 VDC\r\n=>\r\n"
    t, port, clock = make(waiting=stale)
    start = clock.now
    port.arrive(b"+1.1E-3 VDC\r\n", after=0.03)  # still coming: the drain waits
    t.open()
    assert reads_before_write(port.events, b"\x03") == stale + b"+1.1E-3 VDC\r\n"
    assert port.wrote_at[0] == pytest.approx(start + 0.03 + 0.05)  # 50 ms quiet
    assert t.opened_with == b"\x03"


def test_open_drain_stops_after_0_3_s_of_a_stream():
    t, port, clock = make()
    start = clock.now
    for i in range(50):  # a reading every 20 ms, as PRINT at rate F might send
        port.arrive(b"+1.0E-3 VDC\r\n", after=0.02 * i + 0.001)
    t.open()
    assert port.wrote_at[0] == pytest.approx(start + 0.3)
    assert t.opened_with == b"\x03"  # its => was found among the readings


def test_opened_with_and_just_cleared():
    t, _, clock = make({b"VDC\r\n": READY})
    assert (t.opened_with, t.just_cleared) == (None, False)
    t.open()
    assert t.opened_with == b"\x03"
    assert t.just_cleared
    transact(t, clock, "VDC")
    assert not t.just_cleared
    assert t.opened_with == b"\x03"  # it records how this connection opened
    t.clear(deadline=clock.now + 1)
    assert t.just_cleared


def test_send_ends_just_cleared_even_when_refused():
    # Kept True wrongly, a re-identification would skip a clear it needs.
    t, _, clock = opened()
    with pytest.raises(ValueError):
        t.send("VDC;AUTO", deadline=clock.now + 30)
    assert not t.just_cleared


def test_a_family_without_a_clear_byte_opens_without_writing():
    t, port, clock = make(framing=LineFraming(clear_byte=None))
    t.open()
    assert port.writes == []
    assert (t.opened_with, t.just_cleared, t.poisoned) == (None, False, False)
    with pytest.raises(TransportError, match="no clear byte"):
        t.clear(deadline=clock.now + 1)
    assert port.writes == []


def test_a_family_without_prompts_sends_its_clear_byte_unconfirmed():
    t, port, clock = opened(framing=LineFraming(prompts=()), ctrl_c=None)
    assert port.writes == [b"\x03"]
    assert (t.opened_with, t.just_cleared, t.poisoned) == (None, False, False)
    with pytest.raises(TransportError, match="no prompt"):
        t.clear(deadline=clock.now + 1)
    assert port.writes == [b"\x03"]


def test_open_twice_is_refused():
    t, port, _ = opened()
    with pytest.raises(TransportError, match="already open"):
        t.open()
    assert port.writes == [b"\x03"]


def test_lost_port_during_the_open_closes_it():
    t, port, _ = make()
    port.gone = True
    with pytest.raises(DeviceGone):
        t.open()
    assert port.closed


# One line, one prompt


def test_set_reads_its_prompt():
    t, port, clock = opened({b"VDC\r\n": READY, b"FUNC1?\r\n": b"VDC\r\n=>\r\n"})
    assert transact(t, clock, "VDC") == b""
    assert port.writes[-1] == b"VDC\r\n"
    assert port.pending() == 0  # its => was read, not left behind
    assert transact(t, clock, "FUNC1?") == b"VDC"
    # Nothing of the set was left over for the next send to drain.
    assert t.take_unsolicited() == []


def test_query_returns_reply_lines():
    t, _, clock = opened(
        {b"FUNC1?\r\n": b"VDC\r\n=>\r\n", b"TWO?\r\n": b"A\r\nB\r\n=>\r\n"}
    )
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert transact(t, clock, "TWO?") == b"A\nB"


def test_reply_split_across_reads_is_joined():
    reply = [(0.01, b"+1.23"), (0.02, b"4E-3\r"), (0.03, b"\n=>"), (0.04, b"\r\n")]
    t, _, clock = opened({b"VAL?\r\n": reply})
    assert transact(t, clock, "VAL?") == b"+1.234E-3"


def test_command_error_raises_instrument_refused_unpoisoned():
    t, _, clock = opened({b"FOO\r\n": b"?>\r\n", b"VDC\r\n": READY})
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, "FOO")
    refused = caught.value
    assert (refused.command, refused.prompt, refused.kind) == (
        "FOO",
        "?>",
        "command error",
    )
    assert refused.lines == ()
    assert not t.poisoned
    assert transact(t, clock, "VDC") == b""


def test_execution_error_raises_instrument_refused_unpoisoned():
    t, _, clock = opened({b"RATE X\r\n": b"!>\r\n", b"VDC\r\n": READY})
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, "RATE X")
    refused = caught.value
    assert (refused.command, refused.prompt) == ("RATE X", "!>")
    assert refused.kind == "execution error"
    assert not t.poisoned
    assert transact(t, clock, "VDC") == b""


def test_refusal_keeps_the_lines_before_its_prompt():
    t, _, clock = opened({b"Q?\r\n": b"part\r\n!>\r\n"})
    with pytest.raises(InstrumentRefused) as caught:
        transact(t, clock, "Q?")
    assert caught.value.lines == ("part",)


def test_instrument_refused_never_poisons_and_is_a_transport_error():
    refused = InstrumentRefused("FOO", "?>")
    assert isinstance(refused, TransportError)
    assert not isinstance(refused, AmbiguousIO)
    assert refused.kind == "command error"
    assert InstrumentRefused("RATE X", "!>", ("x",)).kind == "execution error"


def test_receive_needs_a_prompt_contract():
    t, _, clock = opened()
    for kind in (ReplyKind.NONE, ReplyKind.LINE, ReplyKind.BLOCK, ReplyKind.BINARY):
        with pytest.raises(ValueError):
            t.receive(ReplyContract(kind), deadline=clock.now + 30)
    assert not t.poisoned

    t, _, clock = opened(framing=LineFraming(prompts=(), clear_byte=None))
    with pytest.raises(ValueError, match="prompt"):
        t.receive(PROMPT, deadline=clock.now + 30)


def test_framing_knows_only_the_three_prompts():
    with pytest.raises(ValueError):
        LineFraming(prompts=("OK>",))
    with pytest.raises(ValueError):
        LineFraming(prompts=("?>", "!>"))  # no => to end a good reply


def test_reply_over_its_cap_is_read_to_the_prompt():
    long = b"X" * 300
    t, port, clock = opened({b"BIG?\r\n": long + b"\r\n=>\r\n", b"VDC\r\n": READY})
    with pytest.raises(ContractViolation):
        transact(t, clock, "BIG?")
    assert not t.poisoned
    assert port.pending() == 0  # read through to its prompt
    assert transact(t, clock, "VDC") == b""  # so the next reply is its own


def test_reply_at_its_cap_is_returned():
    contract = ReplyContract(ReplyKind.PROMPT, max_bytes=7, deadline_s=1.0)
    t, _, clock = opened({b"Q?\r\n": b"abc\r\ndef\r\n=>\r\n"})
    assert transact(t, clock, "Q?", contract) == b"abc\ndef"


def test_non_ascii_reply_is_a_contract_violation():
    t, _, clock = opened({b"Q?\r\n": b"\xff\xfe\r\n=>\r\n", b"VDC\r\n": READY})
    with pytest.raises(ContractViolation):
        transact(t, clock, "Q?")
    assert not t.poisoned
    assert transact(t, clock, "VDC") == b""


def test_stale_reply_waiting_before_a_send_is_not_its_reply():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"})
    port.arrive(b"+1.0E-3\r\n=>\r\n")
    assert transact(t, clock, "FUNC1?") == b"VDC"
    # Kept, for the family to see.
    assert t.take_unsolicited() == [("unexpected", "+1.0E-3"), ("unexpected", "=>")]


def test_line_partly_drained_before_a_send_is_not_part_of_its_reply():
    t, port, clock = opened({b"FUNC1?\r\n": [(0.05, b"VDC\r\n=>\r\n")]})
    port.arrive(b"+1.0E")  # half a line waiting at the send...
    port.arrive(b"-3\r\n", after=0.01)  # ...and the rest after it
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("unexpected", "+1.0E-3")]


def test_bytes_after_the_prompt_wait_for_the_next_send():
    t, _, clock = opened(
        {b"A?\r\n": b"1\r\n=>\r\nlate\r\n", b"B?\r\n": [(0.01, b"2\r\n=>\r\n")]}
    )
    assert transact(t, clock, "A?") == b"1"
    assert transact(t, clock, "B?") == b"2"
    assert t.take_unsolicited() == [("unexpected", "late")]


# Stream lines, echo and listening

IDENTITY = b"TEKTRONIX, DMM4020, 1234567, 2.5 D2.0"


def test_drained_lines_are_kept_not_replied():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"+1.0123E-3 VDC\r\n+1.0124E-3 VDC\r\n")
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [
        ("stream", "+1.0123E-3 VDC"),
        ("stream", "+1.0124E-3 VDC"),
    ]


def test_unexpected_drained_line_is_marked():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"+1.0E-3 VDC\r\nOHMS\r\n=>\r\n")  # a reading, then a late reply
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [
        ("stream", "+1.0E-3 VDC"),
        ("unexpected", "OHMS"),
        ("unexpected", "=>"),
    ]


def test_partly_drained_stream_line_is_marked_stream():
    t, port, clock = opened(
        {b"FUNC1?\r\n": [(0.05, b"VDC\r\n=>\r\n")]}, stream_line=is_reading
    )
    port.arrive(b"+1.0E-3 V")  # half a reading waiting at the send...
    port.arrive(b"DC\r\n", after=0.01)  # ...and the rest after it
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]


def test_stream_lines_within_a_reply_are_set_aside():
    answer = b"+1.0E-3 VDC\r\n" + IDENTITY + b"\r\n+1.1E-3 VDC\r\n=>\r\n"
    t, _, clock = opened({b"*IDN?\r\n": answer}, stream_line=is_reading)
    # What is set aside doesn't count toward the reply's cap.
    exact = ReplyContract(ReplyKind.PROMPT, max_bytes=len(IDENTITY), deadline_s=1.0)
    assert transact(t, clock, "*IDN?", exact) == IDENTITY
    assert t.take_unsolicited() == [
        ("stream", "+1.0E-3 VDC"),
        ("stream", "+1.1E-3 VDC"),
    ]


def test_filter_active_from_open_until_stopped_and_restartable():
    reply = b"+1.0E-3 VDC\r\n=>\r\n"
    t, port, clock = opened({b"VAL?\r\n": reply}, stream_line=is_reading)
    assert transact(t, clock, "VAL?") == b""  # on from the open: set aside
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]

    t.stop_stream_filter()
    assert transact(t, clock, "VAL?") == b"+1.0E-3 VDC"  # now it is the reply
    assert t.take_unsolicited() == []

    t.start_stream_filter()
    assert transact(t, clock, "VAL?") == b""
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]

    t.stop_stream_filter()
    reopen(t, port)  # a new connection starts with it on
    assert transact(t, clock, "VAL?") == b""
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]


def test_drained_reading_is_unexpected_while_the_filter_is_stopped():
    # Once stopped, the family sends reading queries, so a reading drained before a
    # send may be a late reply: it isn't reported as a stream.
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    t.stop_stream_filter()
    port.arrive(b"+1.0E-3 VDC\r\n")
    assert transact(t, clock, "FUNC1?") == b"VDC"  # still never the reply
    assert t.take_unsolicited() == [("unexpected", "+1.0E-3 VDC")]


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


def test_listen_finishing_a_partly_drained_line_leaves_the_reply_whole():
    t, port, clock = opened({b"FUNC1?\r\n": [(0.05, b"VDC\r\n=>\r\n")]})
    port.arrive(b"+1.0E")  # half a line waiting at the send...
    port.arrive(b"-3\r\n", after=0.01)  # ...ended within the listen
    t.send("FUNC1?", deadline=clock.now + 30)
    assert t.listen(0.02) == ["+1.0E-3"]
    assert t.receive(PROMPT, deadline=clock.now + 30) == b"VDC"
    assert t.take_unsolicited() == []


def test_listen_keeps_bytes_that_came_too_late_to_count():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"+1.0E-3 VDC\r\n", after=0.15)
    port.slow_setters["timeout"] = 0.2  # so the read returns after the listen ends
    assert t.listen(0.1) == []
    port.slow_setters.clear()
    assert transact(t, clock, "FUNC1?") == b"VDC"
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]  # whole


def test_listen_refuses_without_io_when_poisoned_or_closed():
    t, port, clock = opened()
    with pytest.raises(ValueError):
        t.listen(-1.0)
    with pytest.raises(ValueError):
        t.listen(float("nan"))
    poison(t, clock)
    port.arrive(b"+1.0E-3 VDC\r\n")
    events, polls = len(port.events), port.polls
    with pytest.raises(TransportError, match="needs recovery"):
        t.listen(0.5)
    assert (len(port.events), port.polls) == (events, polls)
    t.close()
    with pytest.raises(TransportError, match="not open"):
        t.listen(0.5)


def test_listen_read_error_is_ambiguous():
    t, port, _ = opened()
    port.read_error = OSError(errno.EIO, "Input/output error")
    port.arrive(b"+1.0E-3 VDC\r\n", after=0.1)
    with pytest.raises(AmbiguousIO, match="listening"):
        t.listen(0.5)
    assert t.poisoned


def test_take_unsolicited_clears():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"+1.0E-3 VDC\r\n")
    transact(t, clock, "FUNC1?")
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]
    assert t.take_unsolicited() == []
    port.arrive(b"+1.1E-3 VDC\r\n")
    transact(t, clock, "FUNC1?")
    assert t.take_unsolicited() == [("stream", "+1.1E-3 VDC")]  # only what's new


def test_lines_set_aside_are_bounded():
    # A stream left running can't grow the kept lines without limit: the newest 200
    # are kept, and the rest counted.
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"".join(b"+%d.0E-3 VDC\r\n" % i for i in range(250)))
    assert transact(t, clock, "FUNC1?") == b"VDC"
    kept = t.take_unsolicited()
    assert len(kept) == 200
    assert (kept[0], kept[-1]) == (
        ("stream", "+50.0E-3 VDC"),
        ("stream", "+249.0E-3 VDC"),
    )
    assert t.unsolicited_dropped == 50
    port.arrive(b"+1.0E-3 VDC\r\n")
    transact(t, clock, "FUNC1?")
    assert t.take_unsolicited() == [("stream", "+1.0E-3 VDC")]
    assert t.unsolicited_dropped == 50  # counted for the connection, not the take


def test_a_new_connection_starts_with_nothing_set_aside():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"}, stream_line=is_reading)
    port.arrive(b"".join(b"+%d.0E-3 VDC\r\n" % i for i in range(201)))
    transact(t, clock, "FUNC1?")
    assert t.unsolicited_dropped == 1
    reopen(t, port)
    assert t.take_unsolicited() == []
    assert t.unsolicited_dropped == 0


# Deadlines


def test_receive_times_out_at_the_forms_deadline():
    t, _, clock = opened()
    t.send("MEAS?", deadline=clock.now + 30)
    start = clock.now
    with pytest.raises(AmbiguousIO) as caught:
        t.receive(PROMPT, deadline=start + 30)
    assert clock.now == pytest.approx(start + 1.0)
    assert (caught.value.phase, caught.value.command) == ("read", "MEAS?")
    assert t.poisoned


def test_receive_ends_at_the_sequence_deadline_when_sooner():
    t, _, clock = opened()
    t.send("MEAS?", deadline=clock.now + 30)
    start = clock.now
    with pytest.raises(AmbiguousIO):
        t.receive(ReplyContract(ReplyKind.PROMPT, deadline_s=5.0), deadline=start + 0.4)
    assert clock.now == pytest.approx(start + 0.4)
    assert t.poisoned


def test_receive_after_its_deadline_is_ambiguous():
    t, _, clock = opened()
    t.send("MEAS?", deadline=clock.now + 30)
    with pytest.raises(AmbiguousIO):
        t.receive(PROMPT, deadline=clock.now)
    assert t.poisoned


def test_send_is_bounded_by_its_deadline():
    t, port, clock = opened()
    port.write_blocks = True
    deadline = clock.now + 0.5
    with pytest.raises(AmbiguousIO) as caught:
        t.send("VDC", deadline=deadline)
    assert (caught.value.phase, caught.value.command) == ("write", "VDC")
    assert port.write_timeout == pytest.approx(0.5)
    assert clock.now == pytest.approx(deadline)
    assert t.poisoned


def test_slow_reconfiguration_never_sends_after_the_deadline():
    t, port, clock = opened()
    port.slow_setters = {"write_timeout": 0.6}
    deadline = clock.now + 0.5
    with pytest.raises(DeadlineExceeded):
        t.send("VDC", deadline=deadline)
    assert clock.now > deadline
    assert port.writes == [b"\x03"]
    assert not t.poisoned  # nothing was written


def test_slow_reconfiguration_never_sends_the_clear_byte_late():
    t, port, clock = opened()
    poison(t, clock)
    port.slow_setters = {"write_timeout": 0.6}
    with pytest.raises(AmbiguousIO):
        t.clear(deadline=clock.now + 0.5)
    assert port.writes == [b"\x03", b"MEAS?\r\n"]
    assert t.poisoned


def test_prompt_completed_after_the_deadline_is_not_success():
    # The read's timeout is set before reconfiguring, so the read can return after
    # the deadline; the LF that completes => then comes too late to count.
    t, port, clock = opened({b"VDC\r\n": [(0.1, b"=>\r"), (1.2, b"\n")]})
    t.send("VDC", deadline=clock.now + 30)
    port.slow_setters = {"timeout": 0.3}
    start = clock.now
    with pytest.raises(AmbiguousIO):
        t.receive(PROMPT, deadline=start + 30)
    assert t.poisoned


def test_send_after_its_deadline_sends_nothing():
    t, port, clock = opened()
    with pytest.raises(DeadlineExceeded):
        t.send("VDC", deadline=clock.now)
    assert port.writes == [b"\x03"]
    assert not t.poisoned


# Refusals and faults


def test_poisoned_transport_refuses_without_io():
    t, port, clock = opened()
    poison(t, clock)
    port.arrive(b"+1.0E-3\r\n=>\r\n")  # the late reply, never read
    before = (list(port.events), port.polls)
    for call in (
        lambda: t.send("*IDN?", deadline=clock.now + 30),
        lambda: t.receive(PROMPT, deadline=clock.now + 30),
    ):
        with pytest.raises(TransportError, match="needs recovery") as caught:
            call()
        assert type(caught.value) is TransportError
    assert (port.events, port.polls) == before
    assert port.pending() == len(b"+1.0E-3\r\n=>\r\n")


@pytest.mark.parametrize(
    "command",
    ["A" * 51, "VDC;AUTO", "\x03", "VDC\r", "VDC\n", "VDC\x7f", "RANGE µ"],
)
def test_long_or_joined_line_refused_before_io(command):
    t, port, clock = opened()
    port.arrive(b"stale\r\n")
    before = (list(port.events), port.polls)
    with pytest.raises(ValueError):
        t.send(command, deadline=clock.now + 30)
    assert (port.events, port.polls) == before
    assert port.writes == [b"\x03"]
    assert not t.poisoned


def test_line_of_50_bytes_is_sent():
    t, port, clock = opened()
    t.send("A" * 50, deadline=clock.now + 30)
    assert port.writes[-1] == b"A" * 50 + b"\r\n"


def test_clear_discards_stale_output_and_unpoisons():
    t, port, clock = opened({b"FUNC1?\r\n": b"VDC\r\n=>\r\n"})
    poison(t, clock)
    stale = b"+1.0E-3\r\n=>\r\n"
    port.arrive(stale)  # the reply that came too late
    mark = len(port.events)
    t.clear(deadline=clock.now + 1)
    assert not t.poisoned
    assert t.just_cleared
    assert reads_before_write(port.events[mark:], b"\x03") == stale
    assert t.take_unsolicited() == []  # discarded, not kept
    assert transact(t, clock, "FUNC1?") == b"VDC"


def test_clear_needs_its_own_prompt():
    # A stale => waiting before the clear doesn't pass for the clear's answer.
    t, port, clock = opened()
    poison(t, clock)
    port.arrive(b"+1.0E-3\r\n=>\r\n")
    port.answers[b"\x03"] = None
    with pytest.raises(AmbiguousIO):
        t.clear(deadline=clock.now + 1)
    assert t.poisoned


def test_clear_without_prompt_stays_poisoned():
    t, port, clock = opened({b"VDC\r\n": READY})
    poison(t, clock)
    port.answers[b"\x03"] = None  # a cut link: Ctrl-C gets nothing back
    with pytest.raises(AmbiguousIO) as caught:
        t.clear(deadline=clock.now + 1)
    assert caught.value.phase == "read"
    assert t.poisoned
    assert not t.just_cleared
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("VDC", deadline=clock.now + 30)

    # A clear that fails leaves even a healthy transport poisoned.
    t, port, clock = opened()
    port.answers[b"\x03"] = None
    with pytest.raises(AmbiguousIO):
        t.clear(deadline=clock.now + 1)
    assert t.poisoned


def test_clear_broken_off_by_anything_leaves_it_poisoned():
    t, port, clock = opened()

    def broken(data):
        raise RuntimeError("not an OSError")

    port.write = broken
    with pytest.raises(RuntimeError):
        t.clear(deadline=clock.now + 1)
    assert t.poisoned
    assert not t.just_cleared


def test_clear_after_its_deadline_sends_nothing():
    t, port, clock = opened()
    poison(t, clock)
    with pytest.raises(DeadlineExceeded):
        t.clear(deadline=clock.now)
    assert port.writes == [b"\x03", b"MEAS?\r\n"]
    assert t.poisoned


def test_vanished_port_is_device_gone():
    t, port, clock = opened()
    port.gone = True
    with pytest.raises(DeviceGone):
        t.send("FUNC1?", deadline=clock.now + 30)
    assert t.poisoned

    t, port, clock = opened()
    t.send("MEAS?", deadline=clock.now + 30)
    port.gone = True
    with pytest.raises(DeviceGone):
        t.receive(PROMPT, deadline=clock.now + 30)
    assert t.poisoned

    t, port, clock = opened()
    poison(t, clock)
    port.gone = True
    with pytest.raises(DeviceGone):
        t.clear(deadline=clock.now + 1)
    assert t.poisoned


def test_bare_error_on_a_vanished_node_is_device_gone(tmp_path):
    # pyserial reports an unplugged cable without an errno; the node's absence says.
    node = tmp_path / "ttyUSB0"
    node.touch()
    bare = OSError("device reports readiness to read but returned no data")
    t, port, clock = opened(node=str(node))
    t.send("MEAS?", deadline=clock.now + 30)
    port.read_error = bare
    with pytest.raises(AmbiguousIO):  # the node is still there
        t.receive(PROMPT, deadline=clock.now + 30)

    t, port, clock = opened(node=str(node))
    t.send("MEAS?", deadline=clock.now + 30)
    port.read_error = bare
    node.unlink()
    with pytest.raises(DeviceGone):
        t.receive(PROMPT, deadline=clock.now + 30)
    assert t.poisoned


def test_failed_drain_before_a_send_says_nothing_was_sent():
    t, port, clock = opened()
    port.arrive(b"stale\r\n")
    port.read_error = OSError(errno.EIO, "Input/output error")
    with pytest.raises(AmbiguousIO) as caught:
        t.send("VDC", deadline=clock.now + 30)
    assert caught.value.detail.startswith("emptying the port before sending it: ")
    assert port.writes == [b"\x03"]
    assert t.poisoned


def test_termios_error_while_reading_is_ambiguous():
    # pyserial's reconfiguration can raise termios.error, which isn't an OSError.
    t, port, clock = opened({b"VDC\r\n": READY})
    t.send("MEAS?", deadline=clock.now + 30)
    port.broken_setters = {"timeout": termios.error(errno.EIO, "Input/output error")}
    with pytest.raises(AmbiguousIO) as caught:
        t.receive(PROMPT, deadline=clock.now + 30)
    assert (caught.value.phase, caught.value.command) == ("read", "MEAS?")
    assert t.poisoned
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("VDC", deadline=clock.now + 30)
    assert port.writes == [b"\x03", b"MEAS?\r\n"]


def test_termios_error_while_writing_is_ambiguous():
    t, port, clock = opened()
    port.broken_setters = {
        "write_timeout": termios.error(errno.EIO, "Input/output error")
    }
    with pytest.raises(AmbiguousIO) as caught:
        t.send("VDC", deadline=clock.now + 30)
    assert caught.value.phase == "write"
    assert t.poisoned


def test_anything_breaking_off_a_reply_leaves_it_poisoned():
    t, port, clock = opened({b"FUNC1?\r\n": [(0.01, b"VD"), (0.02, b"C\r\n=>\r\n")]})
    t.send("FUNC1?", deadline=clock.now + 30)

    calls = []

    def broken(size):  # the first read gets part of the reply; the next fails
        calls.append(size)
        if len(calls) == 2:
            raise RuntimeError("not an OSError")
        return ScriptedSerialPort.read(port, size)

    port.read = broken
    with pytest.raises(RuntimeError):
        t.receive(PROMPT, deadline=clock.now + 30)
    assert t.poisoned
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("FUNC1?", deadline=clock.now + 30)
    assert port.writes == [b"\x03", b"FUNC1?\r\n"]


def test_anything_breaking_off_a_send_leaves_it_poisoned():
    t, port, clock = opened()

    def broken_write(data):
        raise RuntimeError("not an OSError")

    port.write = broken_write
    with pytest.raises(RuntimeError):
        t.send("VDC", deadline=clock.now + 30)
    assert t.poisoned

    # Broken off while emptying the port first.
    t, port, clock = opened()
    port.arrive(b"stale\r\n")
    port.read_error = RuntimeError("not an OSError")
    with pytest.raises(RuntimeError):
        t.send("VDC", deadline=clock.now + 30)
    assert t.poisoned
    assert port.writes == [b"\x03"]


def test_short_write_is_ambiguous():
    t, port, clock = opened()
    port.short_write = 2
    with pytest.raises(AmbiguousIO, match="short write: 2 of 5 bytes") as caught:
        t.send("VDC", deadline=clock.now + 30)
    assert caught.value.phase == "write"
    assert t.poisoned


def test_write_error_is_ambiguous():
    t, port, clock = opened()

    def broken(data):
        raise OSError(errno.EIO, "Input/output error")

    port.write = broken
    with pytest.raises(AmbiguousIO) as caught:
        t.send("VDC", deadline=clock.now + 30)
    assert caught.value.phase == "write"
    assert t.poisoned


def test_read_stb_has_no_status_byte():
    t, port, clock = opened()
    with pytest.raises(TransportError, match="RS-232 has no status byte"):
        t.read_stb(deadline=clock.now + 30)
    assert port.writes == [b"\x03"]


def test_identifies_its_node_and_usb_path():
    clock = FakeClock()
    port = ScriptedSerialPort(clock)
    t = SerialTransport(
        lambda: port,
        SETTINGS,
        clock=clock.monotonic,
        sleep=clock.sleep,
        node="/dev/ttyUSB0",
        usb_path="3-2.1",
        stream_line=lambda line: False,
    )
    assert (t.node, t.usb_path, t.poisoned) == ("/dev/ttyUSB0", "3-2.1", False)


def test_close_closes_the_port():
    t, port, clock = opened()
    t.close()
    assert port.closed
    assert not t.just_cleared
    t.close()  # closing twice is harmless
    with pytest.raises(TransportError, match="not open"):
        t.send("VDC", deadline=clock.now + 30)


# Opening the port with pyserial (a stand-in here: the tests never import it)

NODE = DeviceNode(
    path=Path("/dev/ttyUSB0"),
    usb_path="3-2.1",
    vid="0403",
    pid="6001",
    usb_serial="A1B2C3D4",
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


def test_open_serial_port_uses_the_line_settings_and_locks(pyserial):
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


@pytest.mark.parametrize(
    "error",
    [
        SerialException(
            errno.EAGAIN,
            "Could not exclusively lock port /dev/ttyUSB0: [Errno 11] try again",
        ),
        SerialException(errno.EBUSY, "could not open port /dev/ttyUSB0: busy"),
        SerialException("Could not exclusively lock port /dev/ttyUSB0"),
    ],
)
def test_port_in_use_is_named(pyserial, error):
    pyserial.error = error
    with pytest.raises(TransportError) as caught:
        open_serial_port(NODE, SETTINGS)
    assert str(caught.value) == "the serial port is in use by another program"


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENODEV])
def test_open_serial_port_missing_node_is_device_gone(pyserial, code):
    pyserial.error = SerialException(code, "could not open port /dev/ttyUSB0")
    with pytest.raises(DeviceGone, match="/dev/ttyUSB0"):
        open_serial_port(NODE, SETTINGS)


def test_open_serial_port_without_access_names_the_ports_group(pyserial, tmp_path):
    path = tmp_path / "ttyUSB0"
    path.touch()
    group = grp.getgrgid(os.stat(path).st_gid).gr_name
    pyserial.error = SerialException(errno.EACCES, "could not open port: denied")
    with pytest.raises(TransportError) as caught:
        open_serial_port(dataclasses.replace(NODE, path=path), SETTINGS)
    message = str(caught.value)
    assert f"no access to {path}" in message
    assert f"group {group}" in message
    assert "systemd" in message

    # With no metadata to read, it names the usual groups instead.
    with pytest.raises(TransportError) as caught:
        open_serial_port(dataclasses.replace(NODE, path=tmp_path / "gone"), SETTINGS)
    assert "uucp" in str(caught.value)
    assert "dialout" in str(caught.value)


def test_open_serial_port_other_failure_is_a_transport_error(pyserial):
    pyserial.error = SerialException(errno.EIO, "could not open port: I/O error")
    with pytest.raises(TransportError, match="/dev/ttyUSB0"):
        open_serial_port(NODE, SETTINGS)


def test_pyserial_is_imported_only_to_open_a_port():
    code = (
        "import sys; import beamfind.transports.serial; print('serial' in sys.modules)"
    )
    run = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert run.stdout.strip() == "False"
