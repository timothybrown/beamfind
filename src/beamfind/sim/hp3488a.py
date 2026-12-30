"""A pretend HP 3488A behind a pretend network adapter: its relay cards, with relays that can
stick, and the commands that Beamfind sends.

The pages are those printed in its operating manual (03488-90003), and "SM p." those of its
service manual (03488-90012). What it assumes beyond them is in
``tests/sim/assumptions/hp3488a.txt``.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

NAMES = {
    "44470": "RELAY MUX",
    "44471": "GP RELAY",
    "44472": "VHF SW",
    "44473": "MATRIX SW",
    "44474": "DIGITAL IO",
}
TENS, GROUPS = range(10), (0, 1, 2, 3, 10, 11, 12, 13)
_RELAYS = {"44470": TENS, "44471": TENS, "44472": GROUPS}
SYNTAX, EXECUTION, LOGIC = 1, 2, 8  # the error register's values (p. 81)
# As one on the bench took, but for a relay's own time, which is what CLOSE added.
RELAY_S, CARD_S, TEXT_S, ANSWER_S = 0.013, 0.1, 0.12, 0.02


class _Failed(Exception):
    """A command that can't be done, with its value in the error register."""


@dataclass
class Sim3488A:
    """The switch at the end of its link. ``ordered`` are the channels that it was told to
    close, and ``contacts`` those whose contacts really are closed. ``sticks`` never open
    again once they're closed, and ``dead`` never close. ``joined`` is every pair of channels
    on one common that were closed at the same time. ``says`` has another answer for a
    command, or None for silence. Asked to talk with nothing to say, it sends a line feed."""

    clock: Callable[[], float]
    cards: dict[int, str] = field(
        default_factory=lambda: (
            dict(enumerate(["44472", "44471", "44470"], 1)) | {4: "44474", 5: "44474"}
        )
    )
    rom: str = "2330"
    off: bool = False
    ordered: set[int] = field(default_factory=set)
    contacts: set[int] = field(default_factory=set)
    sticks: set[int] = field(default_factory=set)
    dead: set[int] = field(default_factory=set)
    joined: set[tuple[int, int]] = field(default_factory=set)
    pairs: list[tuple[int, int]] = field(default_factory=list)
    says: dict[str, bytes | None] = field(default_factory=dict)
    received: list[str] = field(default_factory=list)
    before: Callable[[str], None] = lambda command: (
        None
    )  # somebody else, just before one
    errors: int = 0
    display: str | None = None  # a message, or None for what it shows by itself

    def __post_init__(self) -> None:
        self._message, self._ready_at = b"", 0.0
        self._reply: bytes | None = b""

    # What happens without Beamfind

    def panel(self, *closed: int) -> None:
        """Somebody closes these channels at the panel, or with another program."""
        for channel in closed:
            self._close(channel)

    def reset(self) -> None:
        """A device clear, the RESET key, or power-on: every relay opens (p. 88)."""
        self.pairs, self.errors, self.display = [], 0, None
        for slot in self.cards:
            self._reset_card(slot)

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        if self.off:
            return 15  # what the adapter says when nobody listens
        self._message += data
        if end:
            message, self._message = self._message.decode("latin-1"), b""
            self._ready_at = max(self._ready_at, self.clock())
            for command in re.split(r"[;\r\n]+", message):
                if command.strip():
                    self._carry_out(command.strip())
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        after = max(0.0, self._ready_at - self.clock())
        if self.off or self._reply is None or after > wait_s:
            return None
        if not self._reply:
            return after, b"\n", True
        part, self._reply = self._reply[:size], self._reply[size:]
        return after, part, not self._reply

    def _carry_out(self, command: str) -> None:
        self.before(command)
        self.received.append(command)
        self._ready_at += ANSWER_S
        try:
            said = self._command(*(command.split(" ", 1) + [""])[:2])
        except _Failed as failed:
            self.errors |= failed.args[0]
            self._reply = b""  # a refused question has no answer
            return
        if command in self.says:
            self._reply = self.says[command]
        elif said is not None:  # a new answer throws an unread one away (p. 49)
            self._reply = said.encode() + b"\r\n"

    def _command(self, word: str, values: str) -> str | None:
        if (
            word == "DISP"
        ):  # what would end the text has ended the command already (p. 83)
            self._ready_at += TEXT_S
            self.display = values.replace('"', "").upper()
            return None
        numbers = [round(float(v)) for v in values.split(",")] if values else []
        match word, numbers:
            case "ID?", []:
                return "HP3488A"
            case "REV", []:
                return f"+{int(self.rom):05d}"
            case "ERROR", []:
                errors, self.errors = self.errors, 0
                return f"+{errors:05d}"
            case "CPAIR", []:
                named = [*self.pairs, (0, 0), (0, 0)][:2]
                return ",".join(f"+{slot:05d}" for pair in named for slot in pair)
            case "CTYPE", [slot] if slot in range(1, 6):
                number = self.cards.get(slot, "00000")
                return f"{NAMES.get(number, 'NO CARD'):<10} {number}"
            case "DON", []:
                self.display = None
                return None
            case "CRESET", [slot] if slot in self.cards:
                self._reset_card(slot)
                return None
            case "VIEW", [channel]:
                self._check(channel)
                return "CLOSED 0" if channel in self.ordered else "OPEN   1"
            case (("CLOSE" | "OPEN"), [_, *_]):
                for channel in numbers:  # in this order, up to one that it hasn't
                    self._check(channel)
                    (self._close if word == "CLOSE" else self._open)(channel)
                return None
        known = word in ("ID?", "REV", "ERROR", "CPAIR", "CTYPE", "CRESET", "VIEW")
        raise _Failed(EXECUTION if known or word in ("CLOSE", "OPEN") else SYNTAX)

    # The relays

    def _check(self, channel: int) -> None:
        slot, number = divmod(channel, 100)
        if self.cards.get(slot) == "44474":
            raise AssertionError(f"{channel} is a digital line, which nobody may touch")
        if number not in _RELAYS.get(self.cards.get(slot, ""), ()):
            raise _Failed(EXECUTION)

    def _twins(self, channel: int) -> list[int]:
        """The channel, and the one that a paired card moves with it (p. 64)."""
        slot, number = divmod(channel, 100)
        slots = {slot, *(s for pair in self.pairs if slot in pair for s in pair)}
        return [100 * each + number for each in sorted(slots)]

    def common(self, channel: int) -> set[int]:
        """Every channel that shares a common with this one."""
        slot, number = divmod(channel, 100)
        card = self.cards[slot]
        if card == "44471":
            return {channel}
        within = GROUPS if card == "44472" else TENS
        return {
            100 * slot + n for n in within if card == "44470" or n // 10 == number // 10
        }

    def _close(self, channel: int) -> None:
        for each in self._twins(channel):
            if (
                self.cards[each // 100] == "44472"
            ):  # one closed in a group at most (p. 172)
                for other in self.common(each) - {each}:
                    self._move(other, closed=False)
            self._move(each, closed=True)
            if each not in self.contacts and self.cards[each // 100] != "44472":
                self.errors |= LOGIC  # checked after a close (SM p. 8-18)

    def _open(self, channel: int) -> None:
        for each in self._twins(channel):  # and nobody checks that it did (SM p. 8-18)
            self._move(each, closed=False)

    def _reset_card(self, slot: int) -> None:
        if self.cards[slot] == "44474":
            return
        mine = {100 * slot + n for n in _RELAYS[self.cards[slot]]}
        for channel in mine:
            self._move(channel, closed=False)
        self._ready_at += CARD_S
        if self.contacts & mine and self.cards[slot] != "44472":
            self.errors |= LOGIC

    def _move(self, channel: int, *, closed: bool) -> None:
        if closed != (channel in self.ordered):
            self._ready_at += RELAY_S
        if not closed:
            self.ordered.discard(channel)
            self.contacts -= {channel} - self.sticks
            return
        self.ordered.add(channel)
        self.contacts |= {channel} - self.dead
        if channel in self.contacts:
            others = self.contacts & self.common(channel) - {channel}
            self.joined |= {(min(o, channel), max(o, channel)) for o in others}


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the switch at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim3488A(clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
