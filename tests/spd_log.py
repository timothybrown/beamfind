"""What goes to a simulated Siglent SPD3303X or SPD1000X over USB, written down in the words of
the supply check (``supply_check``), which knows a DP800's. So its rules judge these drivers as
they are.

It asks nothing of the driver. What was sent and answered comes from the USB port, and what
the supply held, before and after each command, from the simulator. A command without words of
its own goes in as it was sent, which the check calls a finding.

**One status word answers several of a DP800's questions,** so it goes in as each of them
(``_told_apart``): the output, the mode, which is "tracking" there, and the timer.

- **One read of an output** is a word, that output's volts and amps, and a word again, and the
  last three once more for as long as they're asked for. Its last word says off only if the
  volts and amps before it are next to nothing: an owner's CH2 was on while the word said that
  it was off, and its volts told. Its first word says what the bit does. So a timer's turn-off
  counts as done, though a battery at the terminals keeps the driver from calling it off.
- **Any other word** is asked for what can move an output, and doesn't say whether one is on.
  So a driver that asks for CH2's volts, or for none, can't call CH1 off by it.
- One that was lost or garbled goes in once, so that it counts as one break.

**An SPD1000X has CH1 alone.** Its word has no mode, so it isn't asked for one, and bit 5 of it
is the 4-wire sense, which answers none of these questions.

**An output counts as on** if it gives power, or if the supply takes it for on, as it may after
an over-current trip. The trip itself isn't in the log, since no answer says it.

A mistake in here could hide everything, so the rig checks the log too (``astray``).
"""

import re
import threading
from typing import Any

import supply_check
from generator_check import Seen
from load_check import _Events
from supply_check import SupplyLog, _Checker

STATUS = "SYSTem:STATus?"
PAIR = "CH1", "CH2"
_SETTING = re.compile(r"CH([12]):(VOLTage|CURRent)(\?| \S+)")
NUMBER = re.compile(r"-?\d+\.\d+")
_MEASURED = re.compile(r"MEASure:(VOLTage|CURRent)\? (CH[12])")


def in_its_words(sent: str) -> str:
    """A command to the Siglent as the check knows it."""
    if found := _SETTING.fullmatch(sent):
        return f":SOURce{found[1]}:{found[2]}{found[3]}"
    if found := _MEASURED.fullmatch(sent):
        return f":MEASure:ALL? {found[2]}"
    return f":{sent}" if sent.startswith(("OUTPut CH", "SYSTem:ERRor?")) else sent


def answer_in_its_words(sent: str, answer: str) -> str:
    fields = [field.strip() for field in answer.split(",")]
    if sent == "*IDN?" and fields[0] == "Siglent Technologies":
        return ",".join(["RIGOL TECHNOLOGIES", *fields[1:]])
    return answer


def _alone(word: str, names: tuple[str, ...]) -> bool:
    return len(names) == 1 or int(word, 16) & 0x0C == 0x04


def _said(asked: str, answer: str, dead: bool) -> str:
    """What a status word (QS pp. 30, 31) answers to one of the DP800's questions. ``dead``
    is whether the volts and the amps of the same read speak for off."""
    if not re.fullmatch(r"0x[0-9a-f]{1,4}", answer):
        return answer
    word, nth = int(answer, 16), PAIR.index(asked[-3:])
    if "TRACk" in asked:
        return "OFF" if _alone(answer, PAIR) else "ON"
    if word & (0x40 if "TIMEr" in asked else 0x10) << nth:
        return "ON"
    return "OFF" if dead or "TIMEr" in asked else "off, but it gives something"


def _answer(exchange: list[Seen], sent: str) -> str | None:
    """What came back in this exchange, if this was sent in it."""
    if exchange[0].detail["sent"] != sent:
        return None
    said = [event.detail["data"] for event in exchange if event.kind == "read"]
    return said[0].strip() if said else ""


def _read_from(
    exchanges: list[list[Seen]], channel: str, names: tuple[str, ...]
) -> tuple[list[int], bool]:
    """Where the status words behind the first are that belong to one read of this output,
    each behind its volts and amps, and whether the last of those speak for off: no amps, and
    volts that are next to nothing or clearly below what it's set to, if that was asked."""
    words, at, dead, most = [], 1, False, 0.5
    questions = f"MEASure:VOLTage? {channel}", f"MEASure:CURRent? {channel}", STATUS
    while len(three := exchanges[at : at + 3]) == 3:
        volts, amps, word = map(_answer, three, questions)
        if None in (volts, amps, word):
            break
        words, at = [*words, at + 2], at + 3
        behind = exchanges[at : at + 1]
        if set_to := behind and _answer(behind[0], f"{channel}:VOLTage?"):
            at += 1
            sound = NUMBER.fullmatch(set_to) and word.startswith("0x")
            if sound and _alone(word, names):
                most = max(0.5, float(set_to) * 0.99 - 0.2)
        dead = all(map(NUMBER.fullmatch, (volts, amps))) and (
            float(volts) < most and abs(float(amps)) < 0.02
        )
    return words, dead


def _told_apart(events: list[Seen], names: tuple[str, ...]) -> list[Seen]:
    """These, with each status word as the questions that it's asked for."""
    starts = [at for at, event in enumerate(events) if event.kind == "write"]
    ends = [*starts[1:], len(events)]
    exchanges = [events[at:end] for at, end in zip(starts, ends, strict=True)]
    found = events[: starts[0]] if starts else [*events]
    moves, about = (":OUTPut:TRACk?", ":TIMEr?") if names == PAIR else (":TIMEr?",), {}
    for nth, exchange in enumerate(exchanges):
        if exchange[0].detail["sent"] != STATUS:
            found += exchange
            continue
        for channel in names if nth not in about else ():
            words, dead = _read_from(exchanges[nth:], channel, names)
            for word in [0, *words] if words else ():
                whole = (":OUTPut?", *moves) if word in (0, words[-1]) else moves
                asks = [f"{ask} {channel}" for ask in whole]
                about[nth + word] = asks, dead or not word
        both = [f"{ask} {channel}" for ask in moves for channel in names], False
        asks, dead = about.get(nth, both)
        one = {event.kind: event.detail for event in reversed(exchange)}
        whole = {"took", "read"} <= one.keys()
        if not whole or one["read"]["data"].strip() != one["took"]["reply"]:
            asks = asks[:1]
        its_own = [e for e in exchange if e.kind in ("write", "wrote", "took", "read")]
        for ask in asks[1:]:
            found += [_as_asked(event, ask, dead) for event in its_own]
        found += [_as_asked(event, asks[0], dead) for event in exchange]
    return found


def _as_asked(event: Seen, ask: str, dead: bool) -> Seen:
    detail = dict(event.detail)
    if event.kind == "write":
        detail["text"] = f"{ask}\n"
    elif event.kind == "read":
        detail["data"] = f"{_said(ask, detail['data'].strip(), dead)}\n"
    elif event.kind == "took":
        reply = detail["reply"]
        detail |= {
            "command": supply_check._parsed(ask),
            "reply": reply and _said(ask, reply, dead),
        }
        detail["before"] = detail["before"] | {"selected": ask[-3:]}
    return Seen(event.kind, event.t, detail)


class SPDLog(SupplyLog):
    """The log of one simulated SPD3303X or SPD1000X."""

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim, self.unit, self.serial, self.wall = sim, unit, serial, wall
        self.names = tuple(name for name in sim.names if name != "CH3")
        self.seen, self.outputs = [], dict.fromkeys(self.names).keys()
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial)
        self.excused = self._checker.excused
        self._judged = self._stops = 0
        self._link, handle, clear = {}, sim.handle, sim.clear

        def handled(message: bytes) -> None:
            assert sim.status is not None  # which brings its own timers up to now
            before, waiting, logged = self.state(), sim._answer, len(sim._log)
            handle(message)
            text, told = message.decode("latin-1").strip(), sim._answer
            reply = None
            if told is not None and told is not waiting:
                reply = answer_in_its_words(text, told[1].decode().strip())
            found = {
                "command": supply_check._parsed(in_its_words(text)),
                "reply": reply,
            }
            found |= {"before": before, "after": self.state()}
            unknown = any(event.kind == "unknown" for event in sim._log[logged:])
            self.note("took", refused=unknown, **found)

        def cleared() -> bool:
            if not (done := clear()):
                self.note("unclear", gone=False)
            return done

        sim.handle, sim.clear = handled, cleared
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:
        if (event.origin, event.kind) != ("panel", "change"):
            return
        setting = {"on": "output", "mode": "track"}.get(event.detail, event.detail)
        for channel in self.names if event.channel is None else (event.channel,):
            self.note("panel", setting=setting, channel=channel)

    def state(self) -> dict[str, Any]:
        sim, channels = self.sim, {}
        steps = dict.fromkeys(("volts", "amps"), sim.step)
        never = dict.fromkeys(("delayer", "ovp_on", "ocp_on"), False)
        for name, held in sim._outputs.items():
            alone = name == "CH3" or sim.mode == "independent"
            on = held.on or held.says  # a trip leaves it on, as far as the supply knows
            channels[name] = {"channel": name, "output": on, "volts": held.volts}
            channels[name] |= {"amps": held.amps, "steps": steps, "track": not alone}
            channels[name] |= {"timer": held.timer, "tripped": frozenset(), **never}
        return {"channels": channels, "selected": "CH1", "sync": False, "lines": []}

    def note(self, kind: str, **detail: Any) -> None:
        there = not self.sim.gone and self.sim.serial == self.serial
        link = {"reachable": there, "connection": self.sim.connection}
        if kind in ("read", "broke"):
            detail["unserved"] = self.sim._answer is not None
        if kind == "write":
            self._sent = detail["sent"] = detail["text"].strip()
            detail["text"] = f"{in_its_words(self._sent)}\n"
        elif kind == "read" and self._sent == "*IDN?":
            detail["data"] = f"{answer_in_its_words('*IDN?', detail['data'].strip())}\n"
        with self._lock:
            now = self.wall()
            if link != self._link:
                self._link = link
                self.seen.append(Seen("reach", now, link))
            self.seen.append(Seen(kind, now, detail))

    def answered(self, session: str, tool: str, data: Any, text: str = "") -> None:
        """A refusal names what an output read before it. If the link broke after that, as the
        call read the errors, the sentence is still true and the reading gone."""
        call = next(at for at, e in enumerate(reversed(self.seen)) if e.kind == "asked")
        broke = any(event.kind == "broke" for event in self.seen[-1 - call :])
        super().answered(session, tool, data, text if data or not broke else "")

    def check(self) -> list[str]:
        with self._lock:
            new = self.seen[self._judged :]
            self.seen[self._judged :] = _told_apart(new, self.names)
        return super().check()
