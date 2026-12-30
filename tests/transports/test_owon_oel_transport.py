"""Script the bytes at the far end of a simulated serial cable."""

import bisect
from unittest.mock import Mock

import pytest
from conftest import FakeClock

from beamfind.sim.serial_port import SimSerialPort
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
from beamfind.transports.owon_oel import (
    LINE_FRAMING,
    LoadRestarted,
    OwonOELTransport,
    SpoiledReply,
)
from beamfind.transports.serial import LineSettings

LINE = ReplyContract(ReplyKind.LINE, max_bytes=64, deadline_s=0.5)


class Script:
    gone = False

    def __init__(self, clock, answers):
        self.clock = clock
        self.answers = answers
        self.pending = []
        self.sent_at = []

    def arrive(self, data, after=0):
        bisect.insort(
            self.pending, (self.clock.now + after, data), key=lambda item: item[0]
        )

    def line_settings_match(self, settings):
        return True

    def receive_bytes(self, data, now):
        assert not self.pending or self.pending[0][0] > now
        self.sent_at.append(now)
        answer = self.answers.get(data, [])
        if isinstance(answer, bytes):
            self.arrive(answer)
        else:
            for delay, chunk in answer:
                self.arrive(chunk, delay)

    def output(self, now, settings):
        data = bytearray()
        while self.pending and self.pending[0][0] <= now:
            data += self.pending.pop(0)[1]
        return bytes(data)


def opened(answers):
    clock = FakeClock(start=0)
    script = Script(clock, answers)
    link, port = connect(script)
    return link, port, script, clock


def connect(script):
    clock = script.clock
    settings = LineSettings(115200, 8, "none", 1, "none", LINE_FRAMING)
    port = SimSerialPort(script, settings, clock=clock.monotonic, sleep=clock.sleep)
    link = OwonOELTransport(
        lambda: port, settings, clock=clock.monotonic, sleep=clock.sleep
    )
    link.open()
    assert port.writes == []
    return link, port


def query(link, text="INP?", contract=LINE):
    link.send(text, deadline=10)
    return link.receive(contract, deadline=10)


def test_a_reply_is_one_line():
    link, port, script, _ = opened(
        {
            b"INP?\n": [(0.01, b"OF"), (0.03, b"F\nON\n")],
            b"CURR?\n": b"0.100\n",
            b"QXZ?\n": b"ERR\n",
        }
    )
    assert query(link) == b"OFF"
    assert query(link, "CURR?") == b"0.100"
    assert link.take_unsolicited() == [("line", "ON")]
    with pytest.raises(InstrumentRefused, match="ERR") as refused:
        query(link, "QXZ?")
    assert refused.value.command == "QXZ?"
    assert not link.poisoned
    assert port.writes == [b"INP?\n", b"CURR?\n", b"QXZ?\n"]
    script.answers[b"INP?\n"] = b"X" * 80 + b"\n"
    with pytest.raises(ContractViolation):
        query(link)
    assert not link.poisoned
    assert query(link, "CURR?") == b"0.100"


def test_whole_lines_already_received_are_taken_without_waiting():
    link, port, script, clock = opened(
        {b"INP?\n": b"OFF\nON\nERR\nCH1 Output_", b"CURR?\n": b"0.100\n"}
    )
    assert query(link) == b"OFF"
    script.arrive(b"Fault_Code 8", after=0.03)
    start = clock.now
    assert link.take_unsolicited() == [("line", "ON"), ("refusal", "ERR")]
    assert clock.now == start and not link.poisoned

    # Each is counted once, and what has no line ending yet waits for the rest.
    assert link.take_unsolicited() == []
    assert query(link, "CURR?") == b"0.100"
    assert link.take_unsolicited() == [("tail", "CH1 Output_Fault_Code 8")]

    # A startup line taken this way still ends the connection at the next send.
    script.answers[b"INP?\n"] = b"OFF\nmain.c(1016): C\n"
    assert query(link) == b"OFF"
    assert link.take_unsolicited() == [("startup", "main.c(1016): C")]
    with pytest.raises(LoadRestarted):
        link.send("CURR?", deadline=10)
    assert link.restarted and port.writes[-1] == b"INP?\n"


def test_an_empty_line_is_a_reply():
    link, port, script, clock = opened({b"INP?\n": b"\n"})
    assert query(link) == b""
    assert port.writes == [b"INP?\n"]
    assert not link.poisoned
    script.answers.clear()
    link.send("INP?", deadline=10)
    end = clock.now + 0.1
    with pytest.raises(AmbiguousIO):
        link.receive(LINE, deadline=end)
    assert link.poisoned
    assert clock.now == pytest.approx(end)


def test_err_after_a_set_is_set_aside_and_reported():
    link, port, _, _ = opened(
        {
            b"CURR -1\n": [(0.007, b"ERR\n")],
            b"CURR?\n": b"0.100\n",
        }
    )
    link.send("CURR -1", deadline=10)
    assert query(link, "CURR?") == b"0.100"
    assert link.take_unsolicited() == [("refusal", "ERR")]
    assert link.take_unsolicited() == []
    assert port.writes == [b"CURR -1\n", b"CURR?\n"]


def test_the_port_is_drained_before_every_send():
    link, port, script, _ = opened({b"INP?\n": b"ON\n"})
    script.arrive(b"old\n" * 20)
    link.send("SYST:REM", deadline=10)
    assert link.take_unsolicited() == [("line", "old")] * 20
    script.arrive(b"OFF\n", after=0.2)  # during the delay after the set
    assert query(link) == b"ON"
    assert link.take_unsolicited() == [("line", "OFF")]
    script.arrive(b"\n", after=0.01)  # during the delay after the reply
    assert query(link) == b"ON"
    assert link.take_unsolicited() == [("line", "")]
    port.read = Mock(side_effect=OSError("read failed"))
    with pytest.raises(AmbiguousIO, match="emptying the port before sending it"):
        link.send("INP 0", deadline=10)
    assert link.poisoned
    assert port.writes == [b"SYST:REM\n", b"INP?\n", b"INP?\n"]


def test_a_tail_without_a_line_ending_waits_for_quiet():
    link, port, script, clock = opened({b"INP?\n": b"OFF\n"})
    clock.sleep(0.250)  # start the drain after the opening gap
    start = clock.now
    script.arrive(b"CH1")
    script.arrive(b" Output_Fault_Code ", after=0.03)
    script.arrive(b"16", after=0.06)
    with pytest.raises(DeadlineExceeded):
        link.send("INP?", deadline=start + 0.04)
    assert port.writes == []
    assert query(link) == b"OFF"
    assert script.sent_at[0] >= start + 0.11
    assert link.take_unsolicited() == [("tail", "CH1 Output_Fault_Code 16")]


def test_a_fault_message_after_a_replys_lf_is_set_aside():
    link, _, script, _ = opened(
        {
            b"INP?\n": [(0, b"OFF\nCH1"), (0.03, b" Output_Fault_Code 8")],
            b"CURR?\n": b"0.100\n",
        }
    )
    assert query(link) == b"OFF"
    assert query(link, "CURR?") == b"0.100"
    assert script.sent_at[1] >= script.sent_at[0] + 0.08
    assert link.take_unsolicited() == [("tail", "CH1 Output_Fault_Code 8")]


def test_a_reply_that_starts_with_a_fault_message_is_spoiled_and_the_link_stays_usable():
    command = "MEAS:ALL:INFO?"
    wire = b"MEAS:ALL:INFO?\n"
    reading = b"4.991,0.000,0.000,OFF,ON,OFF"
    link, port, script, clock = opened(
        {
            wire: [
                (0, b"CH1 Output_"),
                (0.01, b"Fault_Code 8" + reading + b"\n"),
                (0.04, b"more\n"),
            ],
        }
    )
    with pytest.raises(SpoiledReply):
        query(link, command)
    assert clock.now >= script.sent_at[0] + 0.09
    assert link.take_unsolicited() == [
        ("spoiled", "CH1 Output_Fault_Code 8" + reading.decode()),
        ("line", "more"),
    ]
    assert not link.poisoned
    assert port.writes == [wire]
    script.answers[wire] = reading + b"\n"
    assert query(link, command) == reading

    # If the LF just beats the deadline, finish waiting before the next send.
    script.answers[wire] = b"CH1 Output_Fault_Code 8\n"
    link.send(command, deadline=10)
    sent = clock.now
    with pytest.raises(SpoiledReply):
        link.receive(LINE, deadline=sent + 0.01)
    assert not link.poisoned
    assert link.take_unsolicited() == [("spoiled", "CH1 Output_Fault_Code 8")]
    script.answers[wire] = reading + b"\n"
    assert query(link, command) == reading
    assert script.sent_at[-1] >= sent + 0.05


def test_writes_are_paced():
    link, port, script, clock = opened({b"INP?\n": [(0.03, b"OFF\n")]})
    link.send("SYST:REM", deadline=10)
    assert script.sent_at == [0.250]
    with pytest.raises(DeadlineExceeded):
        link.send("INP 0", deadline=clock.now + 0.1)
    assert port.writes == [b"SYST:REM\n"]
    link.send("INP 0", deadline=10)
    assert query(link) == b"OFF"
    received = clock.now
    link.send("SYST:LOC", deadline=10)
    assert script.sent_at[:3] == pytest.approx([0.250, 0.500, 0.750])
    assert script.sent_at[3] == pytest.approx(received + 0.020)

    # The load can have received the whole line before the write fails.
    write = port.write

    def interrupted(data):
        write(data)
        raise TimeoutError("write timed out")

    port.write = interrupted
    with pytest.raises(AmbiguousIO):
        link.send("SYST:REM", deadline=10)
    assert link.poisoned
    link.clear(deadline=10)
    port.write = write
    assert query(link) == b"OFF"
    assert script.sent_at[-1] >= script.sent_at[-2] + 0.250

    # A stop after quarantine opens a fresh transport and checks identity.
    port.write = interrupted
    with pytest.raises(AmbiguousIO):
        link.send("SYST:REM", deadline=10)
    assert link.poisoned
    failed_at = script.sent_at[-1]
    link.close()
    clock.sleep(0.010)
    fresh, new_port = connect(script)
    opened_at = clock.now
    fresh.clear(deadline=10)
    assert clock.now == pytest.approx(opened_at + 0.050)
    script.answers[b"*IDN?\n"] = b"OWON,OEL1520,1234567,FV:V1.5.0\n"
    assert query(fresh, "*IDN?") == b"OWON,OEL1520,1234567,FV:V1.5.0"
    assert new_port.writes == [b"*IDN?\n"]
    assert script.sent_at[-1] >= failed_at + 0.250
    assert script.sent_at[-1] == pytest.approx(opened_at + 0.250)


@pytest.mark.parametrize(("state", "gap"), [(b"OFF", 0.050), (b"ON", 0.250)])
def test_only_a_setting_with_the_input_off_waits_less(state, gap):
    """Behind another setting. A turn-on keeps the long gap to it, and what follows one too."""
    link, _, script, _ = opened({b"INP?\n": state + b"\n", b"CURR?\n": b"0.100\n"})
    query(link)
    link.send("FUNC CURR", deadline=10)
    link.send("CURR:PROT 1", deadline=10)
    query(link, "CURR?")
    for command in ("INP 1", "CURR 1", "CURR 2"):
        link.send(command, deadline=10)
    _, first, level, read, on, after_on, last = script.sent_at
    assert (level - first, read - level) == pytest.approx((gap, gap))
    assert on - level >= 0.250 - 1e-9
    assert (after_on - on, last - after_on) == pytest.approx((0.250, 0.250))


def test_a_lost_reply_poisons_and_a_clear_waits_for_quiet():
    link, port, script, clock = opened({b"INP?\n": b"OF"})
    with pytest.raises(AmbiguousIO) as error:
        query(link)
    assert (error.value.phase, error.value.command) == ("read", "INP?")
    assert link.poisoned
    assert clock.now == pytest.approx(script.sent_at[0] + LINE.deadline_s)
    with pytest.raises(TransportError, match="needs recovery"):
        link.send("INP 0", deadline=10)
    with pytest.raises(TransportError, match="needs recovery"):
        link.receive(LINE, deadline=10)
    with pytest.raises(TransportError):
        link.clear(deadline=clock.now + 0.01)
    assert link.poisoned
    script.arrive(b"F\n", after=0.03)
    start = clock.now
    link.clear(deadline=start + 1)
    assert clock.now >= start + 0.08
    assert not link.poisoned
    assert port.writes == [b"INP?\n"]
    assert link.take_unsolicited() == [("line", "OFF")]
    script.answers[b"INP?\n"] = b"ON\n"
    assert query(link) == b"ON"

    port.write = Mock(return_value=2)
    with pytest.raises(AmbiguousIO, match="short write"):
        link.send("INP 0", deadline=10)
    assert link.poisoned
    with pytest.raises(TransportError, match="needs recovery"):
        link.send("INP 0", deadline=10)
    port.write.assert_called_once()


def test_a_startup_line_reads_as_a_restart_in_a_reply_or_a_drain():
    assert issubclass(LoadRestarted, DeviceGone)  # the worker's reconnect path
    startup = [
        (0.00, b"main.c(1016): CPU,CLK=240000000Hz\n"),
        (0.18, b"main.c(1048): CPU,GET_CLK=240000000Hz\nmain.c(1052): x=0x5\n"),
        (1.03, b"enter rtos \nTask_machine(29): 0\nOS_init_task(43): OS_init_task\n"),
    ]

    # In place of a reply, whichever line comes first or after part of a reply.
    for first, line in enumerate(
        (
            *(data for _, data in startup),
            b"Task_machine(29): 0\n",
            b"OFmain.c(1016): C\n",
        )
    ):
        rest = startup[first + 1 :] if first < len(startup) else startup[2:]
        link, port, script, clock = opened({b"INP?\n": [(0, line), *rest]})
        with pytest.raises(LoadRestarted):
            query(link)
        assert link.restarted
        # The last line comes up to 1.03 s after the send. Then 1.5 s of quiet.
        assert clock.now >= script.sent_at[0] + (rest[-1][0] if rest else 0) + 1.5
        with pytest.raises(TransportError, match="needs recovery"):
            link.send("INP 0", deadline=10)
        assert port.writes == [b"INP?\n"]

    # Waiting before a send or a clear, even when the caller's time runs out.
    for wait in ("send", "clear"):
        link, port, script, clock = opened({b"INP?\n": b"OFF\n"})
        assert query(link) == b"OFF"
        for delay, data in startup:
            script.arrive(data, delay)
        start = clock.now
        with pytest.raises(LoadRestarted):
            if wait == "send":
                link.send("INP 0", deadline=start + 0.3)
            else:
                link.clear(deadline=start + 0.3)
        assert clock.now >= start + 1.03 + 1.5
        assert port.writes == [b"INP?\n"]

    # Nothing was sent on this connection, so the wait is enough.
    for clears in (False, True):
        link, port, script, clock = opened({b"*IDN?\n": b"OWON\n"})
        for delay, data in startup:
            script.arrive(data, delay)
        start = clock.now
        if clears:
            link.clear(deadline=start + 0.3)
        assert query(link, "*IDN?") == b"OWON"
        assert script.sent_at[0] >= start + 1.03 + 1.5
        assert port.writes == [b"*IDN?\n"]
        assert {kind for kind, _ in link.take_unsolicited()} == {"startup"}
        assert link.restarted and not link.poisoned

    # A load that never goes quiet is never sent anything.
    link, port, script, clock = opened({})
    for step in range(20):
        script.arrive(startup[0][1], step * 0.5)
    with pytest.raises(LoadRestarted):
        link.send("*IDN?", deadline=10)
    assert port.writes == []
