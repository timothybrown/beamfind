"""What crosses a simulated Korad's line, written down in the words of the supply check
(``supply_check``), which knows a DP800's. So its rules judge a Korad's driver as they are.

It asks nothing of the driver. What was sent and answered comes from the port, and what the
supply held, before and after each command, from the simulator. A command without words of
its own goes in as it was sent, which the check calls a finding.

- **A command that the supply drops** never arrived, as one that the DP800's tests drop.
- **An answer is whole** once the link says so. Its bytes are those that the port gave since
  the question went out. One later than the link waits (``LATEST_S``) counts as lost.
- **A first ``*IDN?`` that nobody answers** is asked once more, after silence, by any call
  (``IdentitySequence.again_if_silent``). The check lets only a stop ask after a lost answer.
  So if the second follows at once, the first is noted as trouble with the link alone.
- **A trip isn't noted,** since a Korad says nothing of one that counts.

A mistake in here could hide everything, so the rig checks the log too (``astray``).
"""

import re
import threading
from decimal import Decimal
from typing import Any

from generator_check import Seen
from load_check import _Events
from supply_check import SupplyLog, _Checker, _parsed

from beamfind.transports.base import AmbiguousIO, DeviceGone

LATEST_S = 0.3
STEPS = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
_FIXED = {
    "*IDN?": "*IDN?",
    "STATUS?": ":OUTPut? CH1",
    "VOUT1?": ":MEASure:ALL? CH1",
    "IOUT1?": ":MEASure:ALL? CH1",
    "VSET1?": ":SOURce1:VOLTage?",
    "ISET1?": ":SOURce1:CURRent?",
    "OUT1": ":OUTPut CH1,ON",
    "OUT0": ":OUTPut CH1,OFF",
}
# What the worker does after a question that nobody answered.
_NEXT = "write", "end", "opening"
_SETTING = re.compile(r"([VI])SET1:(\d{1,2}\.\d{2,3})")
_NAME = re.compile(
    r"(KORAD|RND|TENMA) ?((?:320-)?K[AD]\d+P|72-\d{4}) ?(V\d\.\d)(?: SN:(\w+))?[^ -~]*"
)


def in_its_words(sent: str) -> str:
    """A command to the Korad as the check knows it."""
    if found := _SETTING.fullmatch(sent):
        return f":SOURce1:{'VOLTage' if found[1] == 'V' else 'CURRent'} {found[2]}"
    return _FIXED.get(sent, sent)


def answer_in_its_words(sent: str, answer: bytes) -> str:
    text = answer.decode("latin-1")
    if sent == "STATUS?":
        if len(answer) != 1 or answer == b"\xff" or answer[0] & 0x0C == 0x0C:
            return answer.hex()
        return "ON" if answer[0] & 0x40 else "OFF"
    if sent == "*IDN?" and (found := _NAME.fullmatch(text)):
        maker, model, version, serial = found.groups()
        serial = serial or f"{maker}/{model}/{version}"
        return f"RIGOL TECHNOLOGIES,{model},{serial},{version}"
    number = re.fullmatch(r"(\d\d\.\d\d|\d\.\d{3})\x00*[ -~]?", text)
    return number[1] if number and sent.endswith("1?") else text


class KoradLog(SupplyLog):
    """The log of one simulated Korad. ``serial`` is what the bench file has for it. Another
    supply on a serial line has its own words (``spe_log``)."""

    in_words, answer_words = (
        staticmethod(in_its_words),
        staticmethod(answer_in_its_words),
    )

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim, self.unit, self.serial, self.wall = sim, unit, serial, wall
        self.seen, self.outputs = [], {"CH1": None}.keys()
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial)
        self.excused = self._checker.excused
        self._judged = self._stops = self._inside = self._at = 0
        self._link, self._links, self._asked, self._came = {}, 1, "", b""
        # Whether a first *IDN? got no answer, which isn't noted yet, and a second went out.
        self._silent = self._again = False
        self._told: list[tuple] = []  # the supply's last answer, byte by byte
        self._own = sim.name  # another one at its port is no way to it either
        command, forget = sim._command, sim._forget

        def taken(data: bytes, began: float, at: float) -> None:
            before, sent, logged = self.state(), sim._count, len(sim._log)
            command(data, began, at)
            kinds = {event.kind for event in sim._log[logged:]}
            if "dropped" in kinds:
                return
            text, answer = data.decode("latin-1"), None
            self._told = told = sorted(byte for byte in sim._sent if byte[1] > sent)
            if told and told[-1][0] - at <= LATEST_S:
                answer = self.answer_words(text, b"".join(byte[2] for byte in told))
            found = {"command": _parsed(self.in_words(text)), "reply": answer}
            found |= {"before": before, "after": self.state()}
            self.note("took", refused=bool(kinds & {"refused", "unknown"}), **found)

        def forgotten() -> None:
            forget()
            self._links += 1

        sim._command, sim._forget = taken, forgotten
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:  # what somebody changed at the supply
        if (event.origin, event.kind) == ("panel", "change"):
            setting = {"on": "output"}.get(event.detail, event.detail)
            self.note("panel", setting=setting, channel="CH1")

    def state(self) -> dict[str, Any]:
        sim = self.sim
        never = dict.fromkeys(("track", "timer", "delayer", "ovp_on", "ocp_on"), False)
        held = {"channel": "CH1", "output": sim._on, "volts": sim._volts}
        held |= {"amps": sim._amps, "steps": STEPS, "tripped": frozenset(), **never}
        return {"channels": {"CH1": held}, "selected": 1, "sync": False, "lines": []}

    def note(self, kind: str, **detail: Any) -> None:
        """First what the supply has taken by now, which it does once somebody looks."""
        sim, _ = self.sim, self.sim.on
        if self._silent and kind in _NEXT:
            self._silent = False
            self.note("broke", what="AmbiguousIO")
        there = not sim._unplugged and sim._powered and sim.name == self._own
        link = {"reachable": there, "connection": self._links}
        if kind in ("read", "broke"):
            detail["unserved"] = any(byte in sim._sent for byte in self._told)
            detail["heard"] = bool(self._came)
        with self._lock:
            now = self.wall()
            if link != self._link:
                self._link = link
                self.seen.append(Seen("reach", now, link))
            at = len(self.seen)
            if kind == "write":
                self._at = at + 1
            elif kind == "took":  # right behind its write, as a DP800 takes it
                at = max(self._at, self._judged)
                now = self.seen[at - 1].t
            self.seen.insert(at, Seen(kind, now, detail))

    def _watch_transport(self, transport: Any) -> None:
        """The link is poisoned while it works, which is no fault."""
        open_port, poison = transport._open_port, transport.poison

        def opened() -> Any:
            port = open_port()
            self.note("open")
            self._watch_line(port)
            return port

        def watched(method: Any) -> Any:
            def call(*args: Any, **how: Any) -> Any:
                self._inside += 1
                try:
                    return method(*args, **how)
                except (AmbiguousIO, DeviceGone) as error:
                    first = self._asked == "*IDN?" and not self._again
                    self._silent = first and isinstance(error, AmbiguousIO)
                    if not self._silent:
                        self.note("broke", what=type(error).__name__)
                    raise
                finally:
                    self._inside -= 1

            return call

        def received(*args: Any, **how: Any) -> bytes:
            """Poisoned if there was no answer, not even one of the wrong length."""
            try:
                return receive(*args, **how)
            finally:
                if self._asked and not transport.poisoned:
                    text = self.answer_words(self._asked, self._came)
                    self.note("read", data=f"{text}\n")

        def poisoned(reason: str) -> None:
            if not self._inside:
                self.note("poison", reason=reason)
            poison(reason)

        transport._open_port, transport.poison = opened, poisoned
        transport.send, receive = watched(transport.send), watched(transport.receive)
        transport.clear, transport.receive = watched(transport.clear), received

    def _watch_line(self, port: Any) -> None:
        write, read = port.write, port.read

        def write_(data: bytes) -> int:
            sent = bytes(data).decode("latin-1").rstrip("\n")
            self._again = self._silent and sent == "*IDN?"
            if self._again:
                self._silent = False
                self.note("unclear", gone=False)
            self._asked, self._came = sent, b""
            self.note("write", text=f"{self.in_words(sent)}\n")
            size = write(data)
            self.note("wrote", late=False)
            return size

        def read_(size: int) -> bytes:
            data = read(size)
            self._came += data
            return data

        port.write, port.read = write_, read_
