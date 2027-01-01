"""The VXI-11 transport against a pretend server that reads and writes the real bytes."""

import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import FakeClock

from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    DeviceGone,
    NothingHeard,
    NotSent,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.vxi11 import Vxi11Transport, tcp_connect

ADDRESS = "192.0.2.10"
LINE = ReplyContract(ReplyKind.LINE)
IDN = {b"*IDN?\n": b"ACME,DMM1,1234567,1.0\n"}


def make(devices=None, **server):
    """A transport to ``inst0`` of a pretend server, on fake time, not yet open."""
    clock = FakeClock()
    devices = devices or {"inst0": SimAnswerer(IDN)}
    gateway = SimGateway(devices, clock=clock.monotonic, sleep=clock.sleep, **server)
    transport = Vxi11Transport(
        ADDRESS, next(iter(devices)), connect=gateway.connect, clock=clock.monotonic
    )
    return transport, gateway, clock


def ask(transport, clock, command="*IDN?", contract=LINE):
    transport.send(command, clock.monotonic() + 2)
    return transport.receive(contract, clock.monotonic() + 2)


def test_a_question_goes_out_as_the_specification_has_it():
    """Every byte, since both ends here are ours and could agree on a mistake."""
    transport, gateway, clock = make()
    sent = []
    connect = gateway.connect

    def spy(*where):
        stream = connect(*where)
        send = stream.send
        stream.send = lambda data, timeout_s: (sent.append(data), send(data, timeout_s))
        return stream

    transport._connect = spy
    transport.open()
    assert ask(transport, clock) == b"ACME,DMM1,1234567,1.0"

    def call(message, program, version, procedure, arguments):
        xid = struct.unpack_from(">I", message, 4)[0]
        head = struct.pack(">6I", xid, 0, 2, program, version, procedure) + bytes(16)
        body = head + arguments
        return struct.pack(">I", 0x80000000 | len(body)) + body

    getport, create, write, read = sent
    assert getport == call(getport, 100000, 2, 3, struct.pack(">4I", 395183, 1, 6, 0))
    # clientId, lockDevice, lock_timeout, device<> (section B.6.1)
    assert create == call(
        create, 395183, 1, 10, struct.pack(">4I", 0, 1, 0, 5) + b"inst0\0\0\0"
    )
    # lid, io_timeout, lock_timeout, flags with END, data<> (B.6.3)
    assert write == call(
        write, 395183, 1, 11, struct.pack(">5I", 1, 1500, 0, 8, 6) + b"*IDN?\n\0\0"
    )
    # lid, requestSize, io_timeout, lock_timeout, flags, termChar (B.6.4)
    assert read == call(
        read, 395183, 1, 12, struct.pack(">6I", 1, 65537, 1500, 0, 0, 0)
    )


def test_long_messages_and_replies_go_in_pieces():
    long = b"DATA " + b"x" * 3066 + b"\n"  # which fills its last piece
    device = SimAnswerer({long: b"y" * 5000 + b"\n"})
    transport, gateway, clock = make({"inst0": device})
    gateway.fragment = 700
    transport.open()
    say = device.say
    device.say = lambda size, wait_s: say(min(size, 2000), wait_s)
    assert ask(transport, clock, long[:-1].decode()) == b"y" * 5000
    assert device.heard == [long]  # one message: only its last piece has END (B.6.14)
    assert [c.procedure for c in gateway.calls].count("device_write") == 3
    with pytest.raises(AmbiguousIO, match="over 100 bytes"):
        ask(transport, clock, long[:-1].decode(), ReplyContract(ReplyKind.LINE, 100))
    transport.close()
    transport.open()

    def second(answer):  # locked by another one between two pieces
        gateway.spoil = lambda answer: _results(answer, 11, 0)
        return answer

    gateway.spoil = second
    with pytest.raises(AmbiguousIO, match="after 1024 of 3072 bytes"):
        transport.send(long[:-1].decode(), clock.monotonic() + 2)


def test_a_reading_that_ends_at_its_line_feed_alone():
    """For an old instrument that gives no end signal: each line is one message, however
    many wait and in however many parts it comes. Any other reply is asked for as ever."""
    lines = [b"F   +1.0E+06\r\n", b"F   +2.0E+06\r\n"]
    ready = [
        (lines[0] + lines[1][:5], False),
        (lines[1][5:], False),
        (b"no feed", True),
    ]

    class Counter(SimAnswerer):
        def say(self, size, wait_s):
            return (0.0, *ready.pop(0)) if ready else None

    transport, gateway, clock = make({"inst0": Counter({})})
    transport.open()
    until_lf = ReplyContract(ReplyKind.LINE, until_lf=True)
    for expected in (lines[0][:-1], lines[1][:-1], b"no feed"):
        assert transport.listen(until_lf, clock.monotonic() + 2) == expected
    with pytest.raises(NothingHeard):
        transport.listen(until_lf, clock.monotonic() + 2)
    # The flag and the character (B.6.4), each time.
    reads = [c.arguments for c in gateway.calls if c.procedure == "device_read"]
    assert [asked[2:] for asked in reads] == [(10,)] * 5
    ready.append((lines[0], False))
    with pytest.raises(AmbiguousIO, match="in time"):
        transport.listen(LINE, clock.monotonic() + 2)


def _results(answer, *words, data=b""):
    """``answer`` with other results after its header."""
    body = answer[4:28] + struct.pack(f">{len(words)}I", *words) + data
    return struct.pack(">I", 0x80000000 | len(body)) + body


# What the server does to a call -> (the call, its answer, what the error says).
SPOILT = {
    "says nothing": ("read", lambda a: None, "timed out"),
    "answers another call": (
        "read",
        lambda a: a[:4] + b"\xff" * 4 + a[8:],
        "another call",
    ),
    "names a huge length": ("read", lambda a: b"\xff" * 4 + a[4:], "answer of over"),
    "never ends its parts": ("read", lambda a: bytes(4) * 5000, "parts"),
    "cuts it short": (
        "read",
        lambda a: struct.pack(">I", 1 << 31 | 8) + a[4:12],
        "cut",
    ),
    "doesn't run it": ("read", lambda a: a[:24] + b"\0\0\0\3" + a[28:], "RPC status 3"),
    "lies about the bytes": ("read", lambda a: _results(a, 0, 4, 99), "length"),
    "brings nothing, no end": ("read", lambda a: _results(a, 0, 0, 0), "empty"),
    "read runs out of time": ("read", lambda a: _results(a, 15, 0, 0), "in time"),
    "read fails, says it ended": ("read", lambda a: _results(a, 17, 4, 0), "I/O error"),
    "write says nothing": ("write", lambda a: None, "timed out"),
    "write fails": ("write", lambda a: _results(a, 17, 6), "I/O error"),
    "its link is gone": ("write", lambda a: _results(a, 4, 0), "after 0 of 6"),
    "writes a part": ("write", lambda a: _results(a, 0, 3), "3 of 6"),
    # A lock taken between the question and its answer, and one that came too late.
    "locked before the answer": ("read", lambda a: _results(a, 11, 0, 0), "locked"),
    "locked after a part": ("write", lambda a: _results(a, 11, 3), "3 of 6"),
    "a part, then out of time": (
        "read",
        lambda a: _results(a, 15, 0, 3, data=b"ACM\0"),
        "after 3 bytes",
    ),
}


@pytest.mark.parametrize("what", SPOILT)
def test_a_call_that_may_have_failed_ends_the_connection(what):
    """The error says why. Nothing is asked twice, and nothing more goes out until the
    transport is opened again."""
    phase, spoil, says = SPOILT[what]
    transport, gateway, clock = make()
    transport.open()
    if phase == "read":
        transport.send("*IDN?", clock.monotonic() + 2)
    gateway.spoil = spoil
    start, calls = clock.monotonic(), len(gateway.calls)
    with pytest.raises(AmbiguousIO, match=says) as caught:
        if phase == "read":
            transport.receive(LINE, start + 2)
        else:
            transport.send("*IDN?", start + 2)
    assert (caught.value.phase, caught.value.command) == (phase, "*IDN?")
    assert not caught.value.silent  # somebody is there
    assert clock.monotonic() <= start + 2
    # A reset drops what this side hasn't sent yet, so it can't arrive later. It comes
    # with the error: whoever is told of the failure may take their time.
    assert gateway.connections[-1].closed == "reset"
    for call in (transport.send, transport.receive):
        with pytest.raises(TransportError, match="needs recovery"):
            call(LINE if call == transport.receive else "*IDN?", start + 9)
    assert len(gateway.calls) == calls + 1
    transport.close()
    transport.open()
    assert ask(transport, clock) == b"ACME,DMM1,1234567,1.0"


@pytest.mark.parametrize(
    ("locks", "taken", "held", "asked"),
    [
        ("offered", False, True, [True]),
        (8, False, False, [True, False]),
        (11, False, False, [True, False]),  # an adapter without locks may say this
        ("offered", True, None, [True, False]),
    ],
)
def test_a_lock_is_taken_where_there_is_one(locks, taken, held, asked):
    transport, gateway, clock = make(locks=locks)
    if taken:
        gateway.locked_by_another.add("inst0")
    transport.open()
    links = [c.arguments[0] for c in gateway.calls if c.procedure == "create_link"]
    assert links == asked
    if held is None:  # somebody else has it, and says so at the first call
        for call, what in ((transport.send, "*IDN?"), (transport.listen, LINE)):
            with pytest.raises(TransportError, match="has it locked") as caught:
                call(what, clock.monotonic() + 2)
            assert not isinstance(caught.value, AmbiguousIO) and not transport.poisoned
        gateway.locked_by_another.clear()
    transport.send("*IDN?", clock.monotonic() + 2)
    assert transport.listen(LINE, clock.monotonic() + 2) == b"ACME,DMM1,1234567,1.0"
    assert transport.locked is bool(held)


@pytest.mark.parametrize(
    ("what", "contract_s", "deadline_s"),
    [
        ("send", 9, 1),  # a message has a deadline only
        ("receive", 1, 9),
        ("receive", 9, 1),
        ("receive", 9, 0),  # or this reply would answer the next question
        ("listen", 1, 9),
        ("listen", 9, 1),
    ],
)
def test_the_shorter_limit_ends_a_call_however_slowly_it_goes(
    what, contract_s, deadline_s
):
    """A server that brings a byte now and then can't hold up a stop that waits."""
    question = "x" * 5000
    device = SimAnswerer({question.encode() + b"\n": b"y" * 5000})
    transport, gateway, clock = make({"inst0": device})
    transport.open()
    if what != "send":
        transport.send(question, clock.monotonic() + 2)
        say = device.say
        device.say = lambda size, wait_s: say(min(size, 10), wait_s)
    gateway.trickle_s = 0.01
    start = clock.monotonic()
    with pytest.raises(AmbiguousIO, match="timed out|before the reply was read"):
        if what == "send":
            transport.send(question, start + deadline_s)
        else:
            contract = ReplyContract(ReplyKind.LINE, deadline_s=contract_s)
            getattr(transport, what)(contract, start + deadline_s)
    limit = min(contract_s, deadline_s)
    assert clock.monotonic() - start == pytest.approx(limit, abs=0.05)
    assert transport.poisoned


@pytest.mark.parametrize("late_s", [0, 45])
def test_an_instrument_that_holds_its_bus_is_waited_for(late_s):
    """The server gets the read's own time, and only its answer may come later."""
    transport, gateway, clock = make({"inst0": SimAnswerer(IDN, delay_s=99)})
    transport._late_s = late_s
    gateway.late_s["inst0"] = 41
    transport.open()
    start = clock.monotonic()
    said = "didn't finish in time" if late_s else "timed out"
    with pytest.raises(AmbiguousIO, match=said):
        ask(transport, clock)
    assert clock.monotonic() - start == pytest.approx(42.5 if late_s else 2, abs=0.1)
    assert gateway.calls[-1].arguments[1] == 1500


def test_what_fails_before_anything_is_sent_says_so():
    """Unreachable, no such instrument, a connection that ended while idle, a deadline
    that has passed: each leaves the instrument's state as it was."""
    transport, gateway, clock = make()
    gateway.reachable = False
    start = clock.monotonic()
    with pytest.raises(TransportError, match=ADDRESS):
        transport.open()
    assert clock.monotonic() - start <= 5
    gateway.reachable = True
    device = gateway.devices.pop("inst0")
    with pytest.raises(TransportError, match="inst0"):
        transport.open()
    gateway.devices["inst0"] = device
    transport.open()
    calls = len(gateway.calls)
    attempts = ((transport.send, "*IDN?"), (transport.listen, LINE))
    for call, what in attempts:
        with pytest.raises(DeadlineExceeded):
            call(what, clock.monotonic())
    # A meter in Hold sends nothing. That is no fault of the connection.
    with pytest.raises(TransportError, match="nothing to say") as caught:
        transport.listen(LINE, clock.monotonic() + 2)
    assert not isinstance(caught.value, AmbiguousIO)
    calls += 1
    gateway.hang_up()
    for call, what in attempts:
        with pytest.raises(DeviceGone):
            call(what, clock.monotonic() + 2)
    assert len(gateway.calls) == calls and not transport.poisoned
    for refused in (transport.clear, transport.read_stb):
        with pytest.raises(TransportError, match="doesn't send"):
            refused(clock.monotonic() + 2)
    # A message for an instrument behind an adapter, before it has been listened to.
    behind = Vxi11Transport(
        ADDRESS,
        "gpib0,1",
        adapter="inst0",
        connect=gateway.connect,
        clock=clock.monotonic,
    )
    behind.open()
    with pytest.raises(NotSent, match="link isn't open"):
        behind.send("T1", clock.monotonic() + 2)
    assert {c.link for c in gateway.calls} == {"inst0"}
    assert {c.procedure for c in gateway.calls} == {"create_link", "device_read"}
    # One that ends its connection as the instrument's link is closed.
    gateway.devices["gpib0,1"] = SimAnswerer(IDN)
    with pytest.raises(NothingHeard):
        behind.listen(LINE, clock.monotonic() + 2)
    behind.let_go(clock.monotonic() + 1)
    behind.send("T1", clock.monotonic() + 2)  # it opens the link again by itself
    for answer in (None, _results):  # silence, or an error
        gateway.spoil = lambda a, how=answer: how and how(a, 17)
        behind.let_go(clock.monotonic() + 1)
        with pytest.raises(DeviceGone):
            behind.send("T1", clock.monotonic() + 2)
        behind.close()
        behind.open()
        with pytest.raises(NothingHeard):
            behind.listen(LINE, clock.monotonic() + 2)


def test_ours_take_turns_at_a_portmapper_that_takes_few():
    """It cuts off a connection too many. While another program is there, one of ours tries
    once more, and no more."""
    _, gateway, clock = make()
    gateway.portmapper_takes = 1

    def slowly(*to):
        stream = gateway.connect(*to)
        time.sleep(0.005)
        return stream

    at = {"connect": slowly, "clock": clock.monotonic}
    four = [Vxi11Transport(ADDRESS, "inst0", **at) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(Vxi11Transport.open, four))
        list(pool.map(Vxi11Transport.close, four))
    assert not any(stream.cut for stream in gateway.connections)
    gateway.portmapper_takes = 0
    with pytest.raises(TransportError, match="reset"):
        Vxi11Transport(ADDRESS, "inst0", sleep=clock.sleep, **at).open()
    assert [stream.cut for stream in gateway.connections[-3:]] == [False, True, True]
    go = lambda _: setattr(gateway, "portmapper_takes", 99)
    late = Vxi11Transport(ADDRESS, "inst0", sleep=go, **at)
    late.open()
    late.close()


def test_over_a_real_socket():
    """The real connection: bytes in both directions, and a reset where one is asked
    for. The server is this test's own, on this machine's loopback address."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        seen = []

        def serve():
            for _ in range(3):
                with listener.accept()[0] as peer:
                    peer.sendall(b"hello")
                    if len(seen) > 2:
                        return
                    try:
                        seen.append(peer.recv(10))
                        seen.append(peer.recv(10))
                    except ConnectionResetError:
                        seen.append("reset")

        server = threading.Thread(target=serve)
        server.start()
        for reset in (False, True):
            stream = tcp_connect("127.0.0.1", port, 2)
            assert stream.receive(5, 2) == b"hello"
            assert stream.quiet()
            with pytest.raises(TimeoutError):
                stream.receive(1, 0.01)
            stream.send(b"bye", 2)
            stream.close(reset=reset)
        # One that the other end has closed isn't quiet, so nothing more is sent on it.
        stream = tcp_connect("127.0.0.1", port, 2)
        assert stream._socket.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        assert stream.receive(5, 2) == b"hello"
        assert stream.receive(1, 2) == b"" and not stream.quiet()
        stream.close(reset=False)
        server.join(5)
    assert seen in ([b"bye", b"", b"bye", "reset"], [b"bye", b"", "reset"])
