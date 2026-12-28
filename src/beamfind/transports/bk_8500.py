"""The link to BK Precision's 8500 loads and ITECH's IT8500+: frames of 26 bytes.

M is BK's 8500 manual, version 032218. F is ITECH's frame guide, 8500-401 version 1.1.

Every message has 26 bytes, either way (M p. 47, F pp. 9 and 12): 0xAA, the load's
address, a command byte, 22 bytes of data and the sum of all these, modulo 256.

**Out**, a command is ``X`` and its command byte in two hex digits, as text:

- ``X24 1100`` is a set. Its value is one whole number in the maker's own unit, here 0.1
  mA, and goes into the first four bytes of the data, the lowest byte first. A value that
  has one byte in the manual fits too, since the bytes behind it are 0 there.
- ``X5F?`` is a question. All its data are 0.

One rule makes the frame. Which commands there are, what they take and what they do, only
the catalog says. A question looks just like a set of 0, so ``X21?`` would turn the input
off. The catalog has no such form.

**In**, a question's reply is its 22 bytes of data in hex, with a space between them. A
set is always answered by a status frame, 0x12 (M p. 47), so ``send`` reads that before it
returns. 0x80 is done. Any other known status means that the load took nothing
(``FrameRefused``), and a question can get one too. All else is a lost reply, never a
number: no answer, a wrong first byte, length or sum, another address, the answer to
another command, or a status that no manual has. It poisons the link as on any other. But
a whole, good answer to another command beside the right one only came late, so it's set
aside (``take_unsolicited``). So is a second answer to ``X6A?`` that's the same as the first,
since who it is doesn't change.

**The address** sent is 0, the factory's (M p. 49, F p. 7). M calls the address optional
(p. 47), and F says that nothing gets through with a wrong one (p. 7). So a load set to
another one stays silent, or answers with its own address, and that's a lost reply too.
"""

import re
from collections.abc import Callable
from typing import Any

from beamfind.transports.base import (
    AmbiguousIO,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.line import LineTransport
from beamfind.transports.serial import (
    _PORT_ERRORS,
    LineFraming,
    LineSettings,
    SerialPort,
)

FRAME_BYTES = 26
START = 0xAA
# untested: bk-address-0
ADDRESS = 0
STATUS = 0x12
DONE = 0x80
# M pp. 47 and 53. F says the same of the first two, that 0xB0 is a command that isn't
# carried out, and that 0xC0 is an invalid one (p. 31).
# untested: bk-refusals
REFUSALS = {
    0x90: "a wrong checksum",
    0xA0: "a wrong parameter",
    0xB0: "a command that it doesn't know or can't carry out now",
    0xC0: "an invalid command",
}
BAUDS = (4800, 9600, 19200, 38400)  # M p. 46, F p. 7
# Opening the port raises DTR and RTS, which the load's cable needs (M p. 46). Neither
# manual gives a pause between frames, so these are guesses. After a lost reply the pause
# is as long as a question at 4800 baud with its answer (108 ms) and twice that, so that
# the answer has come and half a frame that the load may hold is forgotten.
# untested: bk-link-times
LINE_FRAMING = LineFraming(
    line_ending=b"",
    prompts=(),
    clear_byte=None,
    after_reply_s=0.020,
    after_set_s=0.250,
    quiet_s=0.050,
)
# How long a set's answer may take. At 4800 baud a frame alone takes 55 ms each way, and a
# question's own time is in the catalog.
# untested: bk-link-times
ANSWER = ReplyContract(ReplyKind.COUNT, FRAME_BYTES, deadline_s=1.0)
WHO = "X6A?"
# How long a stop waits for a late answer before it asks who it is once more. A guess. The
# load answers one thing after the other, so what's late holds up all that follows.
# untested: bk-link-times
LATE_S = 2.0

_COMMAND = re.compile(r"X([0-9A-F]{2})(?:\?| (0|[1-9][0-9]{0,9}))")


class FrameRefused(InstrumentRefused):
    """The load answered with a status that means it took nothing. The link is in step."""

    def __init__(self, command: str, status: int):
        self.command = command
        self.prompt = f"0x{status:02X}"
        self.kind = REFUSALS[status]
        self.lines = ()
        TransportError.__init__(
            self, f"the load refused {command!r} with {self.prompt}, {self.kind}"
        )


class TwoAnswers(AmbiguousIO):
    """Two whole, good answers to one command, one of them an old one. A lost reply too."""


def frame(command: str) -> bytes:
    """The frame for a command's text, or ValueError for any other text."""
    found = _COMMAND.fullmatch(command)
    value = int(found[2] or 0) if found else 0
    if found is None or value >= 1 << 32:
        raise ValueError(
            f"{command!r} isn't a command for this load: write X24 1100 or X5F?"
        )
    head = bytes((START, ADDRESS, int(found[1], 16))) + value.to_bytes(4, "little")
    body = head.ljust(FRAME_BYTES - 1, b"\0")
    return body + bytes((sum(body) % 256,))


class BK8500Transport(LineTransport):
    """A ``LineTransport`` that puts each command into its frame and reads one back."""

    def __init__(
        self, open_port: Callable[[], SerialPort], settings: LineSettings, **how: Any
    ) -> None:
        its_own = LineSettings(settings.baud, 8, "none", 1, "none", LINE_FRAMING)
        if settings != its_own or settings.baud not in BAUDS:
            raise TransportError(
                f"the load needs one of {', '.join(map(str, BAUDS))} baud, 8N1 and no"
                " flow control"
            )
        super().__init__(open_port, settings, **how)

    def hurry(self, *, asks: bool = False) -> None:
        """Nothing: a stop waits as long as any message. All that's sent is answered, so
        an OFF that went out too soon could take the "done" of a lost command for its own.
        After a whole reply the pause is short anyway."""

    clear_for_stop_text = LineTransport.clear_text

    # untested: bk-link-times
    def clear_for_stop(self, deadline: float) -> None:
        """For a stop whose question who it is got no answer that counts. That can be a
        late one, so this waits for it first. The worker then asks once more. It sends
        nothing, as any clear here."""
        port, end = self._port, min(deadline, self._clock() + LATE_S)
        try:
            while port is not None and not port.in_waiting and self._clock() < end:
                self._sleep(self._framing.quiet_s)
        except _PORT_ERRORS as error:
            raise self._failed("read", error, "") from error
        self.clear(deadline)

    def send(self, command: str, deadline: float) -> None:
        """Send one command. For a set, read its status too: FrameRefused if the load
        didn't take it, and AmbiguousIO if it may have."""
        super().send(command, deadline)
        if (
            not command.endswith("?")
            and (status := self._data(ANSWER, deadline)[0]) != DONE
        ):
            raise self._broken(f"its status is 0x{status:02X}, which no manual has")

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        """The data of the answer to a question, in hex."""
        if (contract.kind, contract.max_bytes) != (ReplyKind.COUNT, FRAME_BYTES):
            raise ValueError(f"the load answers with {FRAME_BYTES} bytes: {contract}")
        return self._data(contract, deadline).hex(" ").encode("ascii")

    def _message(self, command: str) -> bytes:
        return frame(command)

    def _data(self, contract: ReplyContract, deadline: float) -> bytes:
        """The data of the one whole frame that answers the last command. Silence ends it.
        Whole, good answers to other commands around it are old ones."""
        port = self._usable()
        end = min(deadline, self._clock() + contract.deadline_s)
        self.poison(f"reading the reply to {self._command!r} broke off")
        expected = int(self._command[1:3], 16) if self._command[-1] == "?" else STATUS
        answer = got = b""
        while True:
            while not answer and len(got) < FRAME_BYTES:
                got += self._until(port, end, len(got))
            while len(got) < FRAME_BYTES and (more := self._read(port, self._quiet())):
                got += more
                if self._clock() > end:
                    raise self._broken("it went on for too long")
            if not got:
                break
            whole, got = got[:FRAME_BYTES], got[FRAME_BYTES:]
            start, address, answers = whole[:3].ljust(3, b"\0")
            if start != START:
                raise self._broken(f"it begins with 0x{start:02X}")
            if len(whole) < FRAME_BYTES or sum(whole[:-1]) % 256 != whole[-1]:
                raise self._broken("its checksum is wrong")
            if address != ADDRESS:
                raise self._broken(f"it's from address {address}")
            # untested: bk-link-times
            again = bool(answer) and (answer, self._command) == (whole, WHO)
            refused = answers == STATUS and whole[3] in REFUSALS
            if again or (answers != expected and not refused):
                self._keep(whole)
            elif answer:
                raise self._broken("a second one came", TwoAnswers)
            else:
                answer = whole
        self._next_send = self._last_byte + self._framing.after_reply_s
        self.poisoned = False
        if answer[2] == STATUS and answer[3] in REFUSALS:
            raise FrameRefused(self._command, answer[3])
        return answer[3:-1]

    def _quiet(self) -> float:
        """Until when no byte may come for it to be silence."""
        return self._clock() + self._framing.quiet_s

    def _broken(
        self, detail: str, kind: type[AmbiguousIO] = AmbiguousIO
    ) -> AmbiguousIO:
        """A frame that can't be this command's answer: a lost reply."""
        self.poison(f"the reply to {self._command!r} was no answer: {detail}")
        return kind("read", self._command, detail)
