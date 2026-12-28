"""The link in frames to BK's 8500 and ITECH's IT8500+ loads, on a simulated port with
scripted bytes at its far end. The frames were worked out by hand from the examples in BK's
manual, version 032218 (M), and ITECH's frame guide, 8500-401 (F)."""

import pytest

from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
)
from beamfind.transports.bk_8500 import LINE_FRAMING, BK8500Transport
from beamfind.transports.serial import LineSettings
from tests.conftest import FakeClock
from tests.transports.test_owon_oel_transport import Script

FRAME = ReplyContract(ReplyKind.COUNT, 26, 1.0)
DONE = bytes.fromhex("aa 00 12 80" + " 00" * 21 + " 3c")  # M p. 49
REMOTE = bytes.fromhex("aa 00 20 01" + " 00" * 21 + " cb")  # M p. 49
VOLTS = bytes.fromhex("aa 00 23 80 3e" + " 00" * 20 + " 8b")  # 16 V, F p. 13
ASK_VOLTS = bytes.fromhex("aa 00 23" + " 00" * 22 + " cd")


def opened(answers, baud=4800):
    clock = FakeClock(start=0)
    script = Script(clock, answers)
    settings = LineSettings(baud, 8, "none", 1, "none", LINE_FRAMING)
    how = {"clock": clock.monotonic, "sleep": clock.sleep}
    port = SimSerialPort(script, settings, **how)
    link = BK8500Transport(lambda: port, settings, **how)
    link.open()
    return link, port, script, clock


def test_a_command_goes_out_as_the_manuals_frame_and_nothing_else_does():
    sets = {
        "X20 1": REMOTE,
        "X22 16230": bytes.fromhex("aa 00 22 66 3f" + " 00" * 20 + " 71"),  # M p. 54
        "X24 31200": bytes.fromhex("aa 00 24 e0 79" + " 00" * 20 + " 27"),  # M p. 55
        "X26 213450": bytes.fromhex("aa 00 26 ca 41 03" + " 00" * 19 + " de"),
        "X30 200000": bytes.fromhex(
            "aa 00 30 40 0d 03" + " 00" * 19 + " 2a"
        ),  # F p. 16
        "X21 0": bytes.fromhex("aa 00 21" + " 00" * 22 + " cb"),
    }
    link, port, _, clock = opened(
        dict.fromkeys(sets.values(), DONE) | {ASK_VOLTS: VOLTS}
    )
    for text in sets:
        link.send(text, clock.now + 9)
    link.send("X23?", clock.now + 9)
    assert link.receive(FRAME, clock.now + 9) == b"80 3e" + b" 00" * 20
    assert port.writes == [*sets.values(), ASK_VOLTS]
    bad = (
        "X21",
        "x21 1",
        "X21 1 ",
        "X21 -1",
        "X21 1.0",
        "X21 01",
        "X2 1",
        "X211",
        "*IDN?",
    )
    for text in (*bad, "X21 1\n", "X21 ?", "X24 4294967296", "X21 1,1", "XAG?"):
        with pytest.raises(ValueError, match="isn't a command"):
            link.send(text, clock.now + 9)
    assert len(port.writes) == 7 and not link.poisoned


def summed(text):
    """A frame's first bytes, filled up and with the right sum."""
    body = bytes.fromhex(text).ljust(25, b"\0")
    return body + bytes([sum(body) % 256])


LOST = {
    "none": b"",
    "half": VOLTS[:13],
    "a byte more": VOLTS + b"\0",
    "a byte in front": b"\0" + VOLTS,
    "two": VOLTS * 2,
    "late": [(1.05, VOLTS)],
    "wrong start": summed("ab 00 23 80 3e"),
    "wrong sum": VOLTS[:-1] + b"\x8c",
    "another address": summed("aa 05 23 80 3e"),
    "another command": summed("aa 00 25 80 3e"),
    "unknown status": summed("aa 00 12 70"),
}


@pytest.mark.parametrize("answer", LOST)
@pytest.mark.parametrize("command", ["X23?", "X21 0"])
def test_a_damaged_or_strange_answer_is_lost_and_a_refusal_is_told_from_it(
    command, answer
):
    asks, asked = (
        command.endswith("?"),
        ASK_VOLTS if command == "X23?" else summed("aa 00 21"),
    )

    def ask(link, clock):
        if not asks:
            link.hurry()  # as a stop does
        link.send(command, clock.now + 9)
        return link.receive(FRAME, clock.now + 9) if asks else None

    data = LOST[answer]
    if not asks and isinstance(data, bytes):  # the same damage to a set's answer
        data = data.replace(VOLTS, DONE).replace(VOLTS[:13], DONE[:13])
        data = data.replace(VOLTS[:-1] + b"\x8c", DONE[:-1] + b"\x3d")
    link, port, script, clock = opened({asked: data})
    with pytest.raises(AmbiguousIO) as lost:
        ask(link, clock)
    assert (lost.value.phase, lost.value.command) == ("read", command)
    assert link.poisoned and port.writes == [asked]
    # Once it's quiet the link works again. The load may take 1 s, and a frame at 4800
    # baud can come in parts. A refusal is an answer: nothing has to be cleared.
    link.clear(clock.now + 9)
    for status in (0x90, 0xA0, 0xB0, 0xC0):
        script.answers[asked] = summed(f"aa 00 12 {status:02x}")
        with pytest.raises(InstrumentRefused, match=f"0x{status:02X}") as refused:
            ask(link, clock)
        assert refused.value.command == command and not link.poisoned
    whole = VOLTS if asks else DONE
    script.answers[asked] = [(0.06, whole[:20]), (0.9, whole[20:])]
    assert ask(link, clock) == (b"80 3e" + b" 00" * 20 if asks else None)
    # An old answer to another command beside it is set aside, however close it is.
    old = summed("aa 00 5f 01") if asks else VOLTS
    link.take_unsolicited()
    for came in (old + whole, whole + old, [(0.1, old), (0.5, whole)]):
        script.answers[asked] = came
        assert ask(link, clock) == (b"80 3e" + b" 00" * 20 if asks else None)
        assert link.take_unsolicited() == [("unexpected", old.hex(" "))]
    # A stop behind a lost "done" doesn't take that for its own: it waits for it.
    script.answers |= {REMOTE: [(0.13, DONE)], asked: b""}
    with pytest.raises(AmbiguousIO):
        link.send("X20 1", clock.now + 0.01)
    link.clear(clock.now + 9)
    with pytest.raises(AmbiguousIO):
        ask(link, clock)
    link.clear(clock.now + 9)
    # A done where numbers were asked for is no answer to it.
    if asks:
        script.answers[asked] = DONE
        with pytest.raises(AmbiguousIO):
            ask(link, clock)
        link.clear(clock.now + 9)
    # Who it is doesn't change, so the same answer twice is one. Two that differ are lost.
    who, other = summed("aa 00 6a 38"), summed("aa 00 6a 39")
    link.take_unsolicited()
    script.answers[summed("aa 00 6a")] = who * 2
    link.send("X6A?", clock.now + 9)
    assert link.receive(FRAME, clock.now + 9) == who[3:-1].hex(" ").encode()
    assert link.take_unsolicited() == [("unexpected", who.hex(" "))]
    script.answers[summed("aa 00 6a")] = who + other
    link.send("X6A?", clock.now + 9)
    with pytest.raises(AmbiguousIO, match="a second one"):
        link.receive(FRAME, clock.now + 9)
    link.clear(clock.now + 9)
    with pytest.raises(DeadlineExceeded):
        link.send(command, clock.now)
