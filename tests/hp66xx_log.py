"""What goes to a simulated HP 66xx behind an adapter, written down in the words of the supply
check (``supply_check``), which knows a DP800's. So its rules judge this driver as they are.

It asks nothing of the driver. What was sent and answered comes from the link, and what the
supply held, before and after each command, from the simulator. A command without words of
its own goes in as it was sent, which the check calls a finding.

- **A message counts** once the supply takes it, or if the link can't say whether it did. One
  that the adapter refused (``NotSent``) was never sent, and counts as a try at the way.
- **The adapter's own ``*IDN?``** isn't the supply's, so it isn't here.
- **The switch** is as ``OUTP?`` means it: a trip leaves it on, or turns it off on a supply
  with ``trip_reads_on = False``. The trip itself is in ``tripped``.
- **Out of reach** is also a supply on a bus that somebody else has locked.
- **In the older language** it understands nothing, which is no refusal.
- **What else moves the output** is a trigger input to the check: an armed trigger, an
  inhibit input set to LIVE, swapped relays, and a shutdown that somebody can clear.
- **Both trips come in one answer,** which stands for the over-current one's question.

A mistake in here could hide everything, so the rig checks the log too (``astray``).
"""

import re
import threading
from decimal import Decimal
from typing import Any

from generator_check import Seen
from load_check import _Events
from supply_check import SupplyLog, _Checker, _parsed

from beamfind.transports.base import AmbiguousIO, DeviceGone, NotSent

STEPS = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
OTHER = ":MEASure:ALL? CH1"
_FIXED = {
    "*IDN?": "*IDN?",
    "*OPT?": "*OPT?",
    "SYSTem:ERRor?": ":SYSTem:ERRor?",
    "OUTPut:PON:STATe?": ":SYSTem:POWEron?",
    "OUTPut?": ":OUTPut? CH1",
    "OUTPut ON": ":OUTPut CH1,ON",
    "OUTPut OFF": ":OUTPut CH1,OFF",
    "VOLTage?": ":SOURce1:VOLTage?",
    "CURRent?": ":SOURce1:CURRent?",
    "VOLTage:PROTection?": ":OUTPut:OVP:VALue? CH1",
    "CURRent:PROTection:STATe?": ":OUTPut:OCP? CH1",
    "STATus:QUEStionable:CONDition?": ":OUTPut:OCP:QUES? CH1",
    "STATus:OPERation:CONDition?": OTHER,
    "MEASure:VOLTage?": OTHER,
    "MEASure:CURRent?": OTHER,
    "OUTPut:RI:MODE?": OTHER,
    "OUTPut:RELay:POLarity?": OTHER,
}
_SETTINGS = {
    "VOLTage": ":SOURce1:VOLTage ",
    "CURRent": ":SOURce1:CURRent ",
    "VOLTage:PROTection": ":OUTPut:OVP:VALue CH1,",
}
_SWITCHES = {"OUTPut?", "CURRent:PROTection:STATe?"}
_NUMBERS = {"VOLTage?", "CURRent?", "VOLTage:PROTection?"}
_TRIPS = {"OV": "OVP", "OC": "OCP"}
MAKERS = "HEWLETT-PACKARD", "Agilent Technologies", "AGILENT"


def in_its_words(sent: str) -> str:
    """A command to the HP as the check knows it."""
    header, _, value = sent.partition(" ")
    if header in _SETTINGS and value:
        return _SETTINGS[header] + value
    return _FIXED.get(sent, sent)


def answer_in_its_words(sent: str, answer: str) -> str:
    if sent in _SWITCHES:
        return {"1": "ON", "0": "OFF"}.get(answer, answer)
    if sent in _NUMBERS and re.fullmatch(r"\+\d\.\d{5}E[+-]\d+", answer):
        plain = f"{Decimal(answer):f}"
        return plain.rstrip("0").rstrip(".") if "." in plain else plain
    if sent == "*IDN?" and (fields := answer.split(","))[0] in MAKERS:
        return ",".join(["RIGOL TECHNOLOGIES", *fields[1:]])
    return answer


class HPLog(SupplyLog):
    """The log of one simulated supply. Another one in its place is no way to it."""

    def __init__(
        self, sim: Any, unit: str, *, server: Any, link: str, wall: Any
    ) -> None:
        self.server, self.link = server, link
        self.sim, self.unit, self.serial, self.wall = sim, unit, sim.serial, wall
        self.seen, self.outputs = [], {"CH1": None}.keys()
        self._lock = threading.Lock()
        self._checker = _Checker(unit, sim.serial)
        self.excused = self._checker.excused
        self._judged = self._stops = 0
        self._link, self._asked, self._noted = {}, "", False
        run = sim._command

        def command(text: str) -> None:
            self._wrote_down()
            before = self.state()
            run(text)
            found = {"command": _parsed(in_its_words(text)), "before": before}
            found["after"] = self.state()
            told = sim._replies[-1][1].decode("latin-1").strip() if sim._replies else ""
            reply = answer_in_its_words(text, told) if text.endswith("?") else ""
            refused = sim._log[-1].kind == "refused" and sim.language == "SCPI"
            self.note("took", refused=refused, reply=reply, **found)

        sim._command = command
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:
        if (event.origin, event.kind) == ("panel", "change"):
            self.note("panel", setting=event.detail, channel="CH1")

    def state(self) -> dict[str, Any]:
        now = self.sim.now
        never = dict.fromkeys(("track", "timer", "delayer"), False)
        tripped = frozenset(_TRIPS[each] for each in now.faults & _TRIPS.keys())
        on = now.output if self.sim.trip_reads_on else now.live
        held = {"channel": "CH1", "output": on, "volts": now.volts}
        held |= {"amps": now.amps, "steps": STEPS, "tripped": tripped, **never}
        held |= {"ovp": now.ovp, "ovp_on": True, "ocp_on": now.ocp_on}
        moves = self.sim.armed, self.sim.inhibit == "LIVE", self.sim.reversed
        moves += (bool(now.faults - _TRIPS.keys()),)
        lines = [f"D{n}" for n, on in enumerate(moves) if on]
        return {"channels": {"CH1": held}, "selected": 1, "sync": False, "lines": lines}

    def note(self, kind: str, **detail: Any) -> None:
        there = not self.sim.gone and self.link not in self.server.locked_by_another
        ended = sum(stream.ended for stream in self.server.connections)
        link = {"reachable": there, "connection": self.sim.connection + ended}
        if kind in ("read", "broke"):
            detail["unserved"] = bool(self.sim._replies)
        with self._lock:
            now = self.wall()
            if link != self._link:
                self._link = link
                self.seen.append(Seen("reach", now, link))
            self.seen.append(Seen(kind, now, detail))

    def _wrote_down(self) -> None:
        """The message that's on its way, once."""
        if not self._noted:
            self._noted = True
            self.note("write", text=f"{in_its_words(self._asked)}\n")

    def _watch_transport(self, transport: Any) -> None:
        """The link is poisoned while it works, and that's told by the error it raises."""
        opened, send = transport.open, transport.send
        receive, poison = transport.receive, transport.poison
        ask_adapter, inside = transport.ask_adapter, []

        def open_() -> None:
            opened()
            self.note("open")

        def broke(error: Exception) -> None:
            self.note("broke", what=type(error).__name__)

        def ask_adapter_(*args: Any) -> bytes:
            inside.append("the adapter")
            try:
                return ask_adapter(*args)
            finally:
                inside.pop()

        def send_(command: str, deadline: float) -> None:
            self._asked, self._noted = command, False
            inside.append("a send")
            try:
                send(command, deadline)
            except NotSent:
                self.note("opening")
                raise
            except (AmbiguousIO, DeviceGone) as error:
                if isinstance(error, AmbiguousIO):
                    self._wrote_down()
                    self.note("wrote", late=False)
                broke(error)
                raise
            finally:
                inside.pop()
            self.note("wrote", late=False)

        def receive_(*args: Any) -> bytes:
            if inside:  # the adapter's own name
                return receive(*args)
            inside.append("a read")
            try:
                data = receive(*args)
            except (AmbiguousIO, DeviceGone) as error:
                broke(error)
                raise
            finally:
                inside.pop()
            text = data.decode("latin-1").removesuffix("\n")
            self.note("read", data=f"{answer_in_its_words(self._asked, text)}\n")
            return data

        def poisoned(reason: str) -> None:
            if not inside:
                self.note("poison", reason=reason)
            poison(reason)

        transport.open, transport.poison = open_, poisoned
        transport.send, transport.receive = send_, receive_
        transport.ask_adapter = ask_adapter_
