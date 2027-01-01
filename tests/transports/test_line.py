"""The plain serial link, on a simulated port with scripted bytes at its far end."""

from dataclasses import replace

import pytest

from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.line import LineTransport
from beamfind.transports.serial import LineFraming, LineSettings
from tests.conftest import FakeClock
from tests.transports.test_owon_oel_transport import Script

FRAMING = LineFraming(
    line_ending=b"",
    prompts=(),
    clear_byte=None,
    after_reply_s=0.1,
    after_set_s=0.6,
    quiet_s=0.1,
    flow_controls=frozenset({"none", "xonxoff"}),
)


def opened(answers, flow="none", framing=FRAMING):
    clock = FakeClock(start=0)
    script = Script(clock, answers)
    settings = LineSettings(9600, 8, "none", 1, flow, framing)
    port = SimSerialPort(script, settings, clock=clock.monotonic, sleep=clock.sleep)
    link = LineTransport(
        lambda: port, settings, clock=clock.monotonic, sleep=clock.sleep
    )
    link.open()
    return link, port, script, clock


def contract(kind, most):
    return ReplyContract(kind, max_bytes=most, deadline_s=0.5)


COUNT, QUIET, LINE = ReplyKind.COUNT, ReplyKind.QUIET, ReplyKind.LINE


@pytest.mark.parametrize(
    ("kind", "most", "answer", "expected"),
    [
        (COUNT, 1, b"\x11", b"\x11"),  # XON, if the port took it for one
        (COUNT, 5, [(0.02, b"12."), (0.3, b"34")], b"12.34"),
        (COUNT, 5, b"12.34K", ContractViolation),
        (COUNT, 5, [(0.02, b"12.34"), (0.11, b"K")], ContractViolation),  # late
        (COUNT, 5, b"12.3", AmbiguousIO),
        (COUNT, 5, [(0.02, b"12.3"), (0.6, b"4")], AmbiguousIO),
        (QUIET, 32, [(0.02, b"KORAD"), (0.065, b"KA3005P V5.8")], b"KORADKA3005P V5.8"),
        (QUIET, 8, b"KORADKA3005P", ContractViolation),
        (QUIET, 32, [(n / 20, b"x") for n in range(20)], AmbiguousIO),  # never quiet
        (QUIET, 32, b"", AmbiguousIO),
        (LINE, 8, b"5.000\n", b"5.000"),
        (LINE, 5, b"5.000\r\n", b"5.000"),  # the CR isn't counted either
        (LINE, 8, b"5.000", AmbiguousIO),
    ],
)
def test_a_reply_ends_as_its_contract_says_or_is_none(kind, most, answer, expected):
    link, _, script, clock = opened({b"Q?": answer, b"R?": b"7"})
    link.send("Q?", clock.now + 9)
    if isinstance(expected, bytes):
        assert link.receive(contract(kind, most), clock.now + 9) == expected
    else:
        with pytest.raises(expected) as lost:
            link.receive(contract(kind, most), clock.now + 9)
        # Only silence looks like an instrument that's switched off.
        assert getattr(lost.value, "nobody", False) is (answer == b"")
        assert lost.value.silent is (answer == b"")
    # One that wasn't read to its end leaves nothing for the next question.
    assert link.poisoned is (expected is AmbiguousIO)
    if link.poisoned:
        with pytest.raises(TransportError, match="needs recovery"):
            link.send("R?", clock.now + 9)
        script.arrive(b"x", 0.05)
        link.clear(clock.now + 9)
        assert script.pending == []  # it waited until nothing more came
    link.send("R?", clock.now + 9)
    assert link.receive(contract(COUNT, 1), clock.now + 9) == b"7"


def test_each_message_waits_for_the_one_before_and_a_stop_less():
    link, port, script, clock = opened({b"Q?": [(0.05, b"7")]})

    def sent(command, hurried=False):
        if hurried:
            link.hurry()
        link.send(command, clock.now + 9)
        if command == "Q?":
            link.receive(contract(COUNT, 1), clock.now + 9)

    for command, hurried in (
        ("SET1", False),
        ("Q?", False),
        ("Q?", False),
        ("SET2", False),
        ("OUT0", True),
        ("Q?", False),
    ):
        sent(command, hurried)
        if hurried:  # a stop that finds no time doesn't hurry what's next
            link.hurry()
            with pytest.raises(DeadlineExceeded):
                link.send("OUT0", clock.now)
    # 0.6 s after the opening and each set, 0.1 s after a reply, also before a stop.
    assert script.sent_at == pytest.approx([0.6, 1.2, 1.35, 1.5, 1.6, 2.2])
    assert port.writes == [b"SET1", b"Q?", b"Q?", b"SET2", b"OUT0", b"Q?"]


def test_nothing_goes_out_while_strays_keep_coming_but_a_stop():
    link, port, script, clock = opened({})
    for n in range(100):
        script.arrive(b"x", 0.6 + n * 0.05)
    with pytest.raises(DeadlineExceeded):
        link.send("Q?", clock.now + 1)
    with pytest.raises(AmbiguousIO):  # at the end of its time, still not quiet
        link.poison("a lost reply")
        link.clear(clock.now + 9)
    assert link.poisoned and port.writes == []
    link.poisoned = False
    clock.sleep(0.07)  # so that one waits in the port
    link.hurry()
    began = clock.now
    link.send("OUT0", clock.now + 9)
    assert port.writes == [b"OUT0"] and clock.now - began <= 0.1
    link.hurry(asks=True)  # but a question before a stop has a reply to spoil
    for _ in range(2):  # and what comes after a stop waits as ever
        clock.sleep(0.07)
        with pytest.raises(DeadlineExceeded):
            link.send("Q?", clock.now + 1)


def test_the_last_look_for_a_stop_comes_after_every_wait():
    link, port, script, clock = opened({})
    script.arrive(b"x", 0.55)  # it waits for silence too, after its pause
    looks = []

    def look(stop=True):
        looks.append(clock.now)
        if stop:
            raise RuntimeError("a stop")

    link.last_look = lambda: look(stop=len(looks) == 1)
    with pytest.raises(RuntimeError):
        link.send("OUT1", clock.now + 9)
    # Right after the pause, and after the silence.
    assert looks[0] == pytest.approx(0.6) and looks[1] > 0.65
    assert port.writes == [] and not link.poisoned
    link.send("OUT0", clock.now + 9)  # it was for the one message
    assert port.writes == [b"OUT0"] and len(looks) == 2


def test_a_link_is_blocked_also_without_a_poison_of_its_own():
    class Bare(Transport):
        poisoned = False

    link = Bare()
    link.poison("the worker lost track")
    assert link.poisoned


def test_what_comes_unasked_is_no_part_of_a_reply():
    link, port, script, clock = opened({b"Q?": b"7"})
    script.arrive(b"\x00", 0.3)
    script.arrive(b"\x41", 0.65)  # still coming as the next message is due
    link.send("Q?", clock.now + 9)
    assert script.sent_at == pytest.approx([0.75])
    assert link.receive(contract(COUNT, 1), clock.now + 9) == b"7"
    assert link.take_unsolicited() == [("unexpected", "00 41")]
    assert link.take_unsolicited() == []
    link.poison("the worker lost track")
    for refused in (
        lambda: link.send("OUT0", clock.now + 9),
        lambda: link.receive(contract(COUNT, 1), clock.now + 9),
    ):
        with pytest.raises(TransportError, match="the worker lost track"):
            refused()
    link.clear(clock.now + 9)
    port.write = lambda data: 1  # a cut message may have been acted on
    with pytest.raises(AmbiguousIO, match="short write"):
        link.send("OUT0", clock.now + 9)
    assert link.poisoned


def test_the_pretend_port_takes_xon_for_itself_only_with_flow_control():
    ended = replace(FRAMING, line_ending=b"\n")  # which goes out too, if there's one
    link, port, _, clock = opened({b"Q?\n": b"\x11"}, flow="xonxoff", framing=ended)
    link.send("Q?", clock.now + 9)
    with pytest.raises(AmbiguousIO):
        link.receive(contract(COUNT, 1), clock.now + 9)
    assert port.writes == [b"Q?\n"]
