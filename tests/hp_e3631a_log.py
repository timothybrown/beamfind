"""What goes to a simulated E3631A behind an adapter, written down in the words of the supply
check (``supply_check``), which knows a DP800's. So its rules judge this driver as they are.

It asks nothing of the driver. What was sent and answered comes from the link, which is watched
as the HP 66xx's is (``HPLog``), and what the supply held from the simulator. A command without
words of its own goes in as it was sent, which the check calls a finding.

- **The outputs:** P6V is CH1, P25V is CH2 and N25V is CH3, also in what a call asks for and
  says. N25V's volts go in without their minus sign. If the sign is wrong, the command or the
  answer goes in as it was.
- **One switch:** an ``OUTPut ON`` or ``OFF`` goes in as one for each output.
- **One reading of the switch is three questions,** ``OUTPut?``, ``SYSTem:VERSion?`` and
  ``OUTPut?``, and they go in as the questions for CH1, CH2 and CH3, in that order. The driver
  may say of an output only what its own question was answered. So it can't call all three off
  if it leaves one question out, or if one answer is odd. A version of the right form counts as
  what the switch was at that moment.
- **One ``APPLy?`` is two questions,** for the volts and for the amps. The second goes in once
  the answer has come, so an answer that's lost counts once.
- **An old answer** can come to ``*IDN?`` before the name. If Beamfind then listens on and hears
  the name, only that goes in as the answer. Else the old one does.
- **What else moves an output** is a trigger input to the check: D0 is tracking, which can't
  reach P6V alone. D1 is a stored trigger level, other than 0 V, that isn't what's set now.
  That one counts for an ON alone, since the driver doesn't look before other changes. A
  trigger that already waits with other levels can't be seen by anybody, so it isn't here.
- **What another program sends** isn't Beamfind's, so it isn't here either.

**Over RS-232** (``E3631ALineLog``) the check's own table for the line has two questions for the
switch, with another one in between, for each output. So there each ``OUTPut?`` goes in as the
question for all three outputs, and the version as another question about each of the three.

- **A first ``*IDN?`` that nobody answers** is asked once more by any call, after silence and,
  if somebody made it, ``SYSTem:REMote``. The check lets only a stop ask after a lost answer.
  So if one of the two follows at once, the first is noted as trouble with the link alone.
- **In local** the supply takes nothing but ``SYSTem:REMote``, which is no refusal (error 550).
- **A message that comes while the supply answers** is lost, as it is in the simulator. It goes
  in as sent, and the supply never took it.

A mistake in here could hide everything, so the rig checks the log too (``astray``).
"""

import re
import threading
from decimal import Decimal
from typing import Any

from hp66xx_log import HPLog, answer_in_its_words
from load_check import _Events
from supply_check import LATE_S, _Checker, _parsed

NAMES = {"P6V": "CH1", "P25V": "CH2", "N25V": "CH3"}
STEPS = {"P6V": ("0.0005", "0.0005")} | dict.fromkeys(
    ("P25V", "N25V"), ("0.0015", "0.0001")
)
_FIXED = {"*IDN?": "*IDN?", "SYSTem:ERRor?": ":SYSTem:ERRor?"}
_FIXED |= {"INSTrument?": ":INSTrument:NSELect?", "OUTPut:TRACk?": ":TRIGger:IN? D0"}
_OTHER = re.compile(
    r"SYSTem:VERSion\?|(VOLTage|CURRent):TRIGgered\?|MEASure:(VOLTage|CURRent)\? \w+"
    r"|STATus:QUEStionable:INSTrument:ISUMmary[123]:CONDition\?"
)


def named(said: Any) -> Any:
    """The same with the check's names for the outputs."""
    if isinstance(said, str):
        return re.sub("P6V|P25V|N25V", lambda found: NAMES[found[0]], said)
    if isinstance(said, dict):
        return {named(key): named(value) for key, value in said.items()}
    return [named(each) for each in said] if isinstance(said, list) else said


def _plain(number: str) -> str:
    return f"{Decimal(number).normalize():f}"


class E3631ALog(HPLog):
    def __init__(
        self, sim: Any, unit: str, *, server: Any, link: str, wall: Any
    ) -> None:
        self.server, self.link = server, link
        self.sim, self.unit, self.serial, self.wall = sim, unit, "0", wall
        self.seen, self.outputs = [], NAMES.keys()
        self._lock = threading.Lock()
        self._checker = _Checker(unit, self.serial)
        self.excused = self._checker.excused
        self._judged = self._stops = self._place = self._message = 0
        self._link, self._asked, self._noted = {}, "", False
        self._words: list[str] = []  # the questions of this message still to go in
        self._took: dict | None = None  # and what the supply did with it
        self._old = ""  # an answer to *IDN? that isn't a name
        run = sim._command

        def command(text: str) -> None:
            if sim._origin != "server":
                return run(text)
            self._noted, words, before = True, self._in_words(text), self.state(text)
            run(text)
            asks, last = "?" in text, sim._log[-1]
            refused = last.kind == "refused" and last.detail != "550"
            told = self._said() if asks and last.kind != "refused" else ""
            self._message += 1
            took = {"before": before, "after": self.state(text), "sent": text}
            took |= {"message": self._message, "told": told}
            self._took = took | {"refused": refused}
            self._words = words if asks else []
            for word in words[:1] if asks else words:
                self._goes_in(word)

        sim._command = command
        sim._log = _Events(sim._log, self._event)

    def _said(self) -> str:
        return self.sim._replies[-1][1].decode().strip()

    def _in_words(self, sent: str) -> list[str]:
        """A message to the supply as the check knows it."""
        middle = sent == "SYSTem:VERSion?" and self._place == 1
        last = sent == "OUTPut?" and self._place == 2
        self._place = 2 if middle else 3 if last else int(sent == "OUTPut?")
        if self._place:
            return [f":OUTPut? CH{self._place}"]
        header, _, value = sent.partition(" ")
        if value in ("ON", "OFF") and header == "OUTPut":
            return [f":OUTPut {channel},{value}" for channel in NAMES.values()]
        if value in NAMES and header in ("INSTrument", "APPLy?"):
            n = NAMES[value][-1]
            both = [f":SOURce{n}:VOLTage?", f":SOURce{n}:CURRent?"]
            return both if header == "APPLy?" else [f":INSTrument:NSELect {n}"]
        if header in ("VOLTage", "CURRent") and value:
            name = self.sim._now.selected
            if name == "N25V" and header == "VOLTage" and Decimal(value):
                if value[0] != "-":
                    return [sent]
                value = value[1:]
            return [f":SOURce{NAMES[name][-1]}:{header} {value}"]
        return [
            ":MEASure:ALL? CH1" if _OTHER.fullmatch(sent) else _FIXED.get(sent, sent)
        ]

    def _answer(self, word: str, answer: str) -> str:
        """What the supply answered to this question."""
        answer = answer_in_its_words("*IDN?", answer)
        if word == "*IDN?":  # the check drops an A at the end of a model
            return answer.replace(",E3631A,", ",E3631AA,")
        switch = {"1": "ON", "0": "OFF"}.get(answer, answer)
        if self._place == 2:  # whatever else came there, a 0 too, is no answer
            if not re.fullmatch(r"\d{4}\.\d", answer):
                return f"no version: {answer}"
            return "ON" if self._took["before"]["channels"]["CH2"]["output"] else "OFF"
        if word.startswith(":OUTPut?"):
            return switch
        if word == ":TRIGger:IN? D0":
            return f"D0,{switch}"
        pair = re.fullmatch(r'"(-?)(\d+\.\d+),(\d+\.\d+)"', answer)
        if pair and word.startswith(":SOURce"):
            if word.endswith("CURRent?"):
                return _plain(pair[3])
            if not Decimal(pair[2]) or bool(pair[1]) is (word[7] == "3"):
                return _plain(pair[2])
        return answer

    def _goes_in(self, word: str) -> None:
        super().note("write", text=f"{word}\n")
        super().note("wrote", late=False)
        if self._took is not None:
            reply = self._answer(word, self._took["told"]) if "?" in word else ""
            reply = None if self.sim.reply_delay_s >= LATE_S else reply
            super().note("took", command=_parsed(word), reply=reply, **self._took)

    def _wrote_down(self) -> None:
        """A message that may have got lost before the supply had it."""
        if not self._noted:
            self._noted, self._took, self._words = True, None, []
            words = self._in_words(self._asked)
            for word in words[:1] if "?" in self._asked else words:
                self._goes_in(word)

    def note(self, kind: str, **detail: Any) -> None:
        if kind == "wrote":  # ``_goes_in`` has done that, if the supply had it
            self._wrote_down()
            return
        if kind != "read":
            if old := self._old:
                self._old = ""
                super().note("read", data=old)
            super().note(kind, **{key: named(what) for key, what in detail.items()})
            return
        answer, words = detail["data"].removesuffix("\n"), self._words or [""]
        if words == ["*IDN?"] and answer.count(",") != 3:
            self._old = f"{answer}\n"
            return
        self._words, self._old = [], ""
        for word in words:
            if word != words[0]:
                self._goes_in(word)
            super().note("read", data=f"{self._answer(word, answer)}\n")

    def answered(self, session: str, tool: str, data: Any, text: str = "") -> None:
        super().answered(session, tool, named(data), named(text))

    def _watch_transport(self, transport: Any) -> None:
        super()._watch_transport(transport)
        listen = transport.listen

        def listen_(*args: Any) -> bytes:
            heard = listen(*args)
            self._words = ["*IDN?"] if self._old else []
            self.note("read", data=heard.decode("latin-1"))
            return heard

        transport.listen = listen_

    def _event(self, event: Any) -> None:
        if (event.origin, event.kind) != ("panel", "change"):
            return
        setting, channels = event.detail, [event.channel]
        if setting == "output":
            channels = [*NAMES]
        elif setting == "tracking":
            setting, channels = "line", ["D0"]
        for channel in channels:
            self.note("panel", setting=setting, channel=channel)

    def state(self, sent: str = "") -> dict[str, Any]:
        now, channels, stored = self.sim._now, {}, False
        never = dict.fromkeys(("track", "timer", "delayer"), False)
        for name, channel in NAMES.items():
            pair = now.volts[name], now.amps[name]
            steps = dict(zip(("volts", "amps"), map(Decimal, STEPS[name]), strict=True))
            held = {"channel": channel, "output": now.output, "steps": steps, **never}
            held |= {"volts": abs(pair[0]), "amps": pair[1], "tripped": frozenset()}
            channels[channel] = held
            # Where no level is stored, a trigger leaves what's set (pp. 97, 98).
            stores = self.sim.pending["volts"], self.sim.pending["amps"]
            to = tuple(s.get(name, now) for s, now in zip(stores, pair, strict=True))
            stored |= to[0] != 0 and to != pair
        reaches = sent == "OUTPut ON" or now.selected != "P6V"
        lines = ["D0"] * (now.tracking and reaches)
        lines += ["D1"] * (stored and sent == "OUTPut ON")
        chosen = NAMES[now.selected]
        return {"channels": channels, "selected": chosen, "sync": False, "lines": lines}


class Cable:
    """What the log asks of an adapter, for a serial cable: its link is ``locked_by_another``
    while another supply is plugged in to it, and each time that the port hung up is one of
    its ``connections`` that ended."""

    def __init__(self) -> None:
        self.locked_by_another: set[str] = set()
        self.connections: list[Any] = []


class E3631ALineLog(E3631ALog):
    def __init__(self, sim: Any, unit: str, *, wall: Any) -> None:
        super().__init__(sim, unit, server=Cable(), link="the cable", wall=wall)
        # Whether *IDN? is still to be asked in this call, and got no answer just now.
        self._first, self._silent = True, False

    def _said(self) -> str:
        return self.sim._going.decode().strip()

    def _in_words(self, sent: str) -> list[str]:
        self._place = 0
        if sent == "SYSTem:REMote":
            return [f":{sent}"]
        three = {"OUTPut?": ":OUTPut?", "SYSTem:VERSion?": ":MEASure:ALL?"}
        if sent in three:
            return [f"{three[sent]} {channel}" for channel in NAMES.values()]
        return super()._in_words(sent)

    def _answer(self, word: str, answer: str) -> str:
        if word == "*IDN?" and ",E3631A," not in answer:
            return answer  # another supply's, or none
        return super()._answer(word, answer)

    def _goes_in(self, word: str) -> None:
        self._end_silence(word)
        super()._goes_in(word)

    def _end_silence(self, word: str = "") -> None:
        if self._silent:
            self._silent = False
            if word in ("*IDN?", ":SYSTem:REMote"):
                HPLog.note(self, "unclear", gone=False)
            else:
                HPLog.note(self, "broke", what="AmbiguousIO")

    def note(self, kind: str, **detail: Any) -> None:
        if kind == "call":
            self._first = True
        elif (kind, detail.get("what")) == ("broke", "AmbiguousIO") and self._first:
            if self._asked == "*IDN?":
                self._first, self._silent = False, True
                return
        elif kind in ("end", "opening"):
            self._end_silence()
        super().note(kind, **detail)

    def _watch_transport(self, transport: Any) -> None:
        """A serial line has no adapter to ask, and its clear waits for silence."""
        clear, poison = transport.clear, transport.poison
        transport.ask_adapter = None
        HPLog._watch_transport(self, transport)
        del transport.ask_adapter
        noted = transport.poison

        def clear_(deadline: float) -> None:
            transport.poison = poison  # it does that while it waits
            try:
                clear(deadline)
            except Exception as error:
                self.note("broke", what=type(error).__name__)
                raise
            finally:
                transport.poison = noted

        transport.clear = clear_
