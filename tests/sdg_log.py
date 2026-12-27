"""What goes to a simulated Siglent SDG, written down for each channel in the words that the
generator check (``generator_check``) knows. So its rules judge this driver as they are.

``generator_check`` judges one output that speaks as the AFG2021 does. So each channel gets
a log of its own, which has in those words what went out, what came back and what the
simulator holds. What only the other channel is concerned by stays in the log as a message
without an effect, and a write to one channel that changes the other counts for both. It
asks nothing of the driver.

The rules are the check's own but for these:

- **This link has no resync:** a new connection starts with ``*IDN?``, and after a lost
  exchange nothing goes out until it's opened again.
- **G5 goes by a list of what may be set,** so anything else is found, known to the check or
  not.
- **G2 takes no approval for what a setting for the other channel moves,** even inside it.
- **G1 and G2 take none for a channel that gives more than its levels say,** with a mode,
  harmonics or Wave Combine on, or with a waveform that has no levels.
- **G6 counts an output that came on after it was read off,** by whatever turned it on, and
  one that a setting for the other channel reached. In ``bench_status`` the first is an old
  "last read off" with a newer time than the turn-on.

A mistake in here could hide everything, so ``check`` also looks for a question whose answer
never came to the log."""

import re
import threading
from collections.abc import Mapping
from typing import Any

from generator_check import GeneratorLog, Seen, _Checker

from beamfind.transports.base import AmbiguousIO, DeviceGone, NotSent

# What this driver may set, by Siglent's programming guide E05C pp. 15-20.
LEVELS = "WVTP|FRQ|AMP|OFST|HLEV|LLEV|PHSE|SYM|DUTY|WIDTH|RISE|FALL|DLY"
_SET = re.compile(rf"C([12]):BSWV ({LEVELS}),([A-Z]+|-?\d+(?:\.\d+)?)")
_SWITCH = re.compile(r"C([12]):OUTP (ON|OFF)")
_LOAD = re.compile(r"C([12]):OUTP LOAD,(HZ|\d+)")
_POLARITY = re.compile(r"C([12]):OUTP PLRT,(NOR|INVT)")
_ASKED = re.compile(r"C([12]):(OUTP|BSWV)\?")
_QUESTION = re.compile(r"(?:C[12]:)?[*A-Z]+\?")
# The whole answer, with what newer firmware adds (pp. 15 and 16).
_SAID = re.compile(
    r"C([12]):OUTP (ON|OFF),LOAD,(?:HZ|\d+)(?:,POWERON_STATE,(?:ON|OFF))?,PLRT,(?:NOR|INVT)"
)
_NAMED = re.compile(r"Siglent Technologies,SDG[12]\d+X,([^,]+),([^,]+)")
_FORMS = (
    (_SWITCH, "OUTPut{0} {1}"),
    (_LOAD, "OUTPut{0}:IMPedance {1}"),
    (_POLARITY, "OUTPut{0}:POLarity {1}"),
    (_SET, "SOURce{0}:{1} {2}"),
)


def in_its_words(sent: str, channel: str) -> str:
    """A command as ``channel``'s log has it. One that it doesn't know stays as it is."""
    for form, words in _FORMS:
        if found := form.fullmatch(sent):
            own = channel == f"CH{found[1]}"
            return words.format(*found.groups()) if own else f"SYSTem:OTHer {sent}"
    if found := _ASKED.fullmatch(sent):
        if channel != f"CH{found[1]}":
            return "SYSTem:OTHer?"
        return f"{'OUTPut' if found[2] == 'OUTP' else 'SOURce'}{found[1]}" + (
            "?" if found[2] == "OUTP" else ":VOLTage?"
        )
    return sent


def answer_in_its_words(sent: str, answer: str) -> str:
    """Only the whole answer of the channel that was asked says on or off."""
    if found := _ASKED.fullmatch(sent):
        said = _SAID.fullmatch(answer)
        whole = said is not None and said[1] == found[1]
        return {"ON": "1", "OFF": "0"}[said[2]] if whole else answer
    if sent == "*IDN?" and (found := _NAMED.fullmatch(answer)):
        return f"TEKTRONIX,AFG2021,{found[1]},{found[2]}"
    return answer


def hides_more(state: Mapping[str, Any], told: bool) -> bool:
    """Whether more can come out than its levels say. Nobody knows where an offset goes when
    the output is inverted. ``told``: the user approved it without knowing of harmonics."""
    held = state["holds"]
    turned = held["inverted"] and float(state["offset"])
    adds = held["mode"] or (held["harmonics"] and not told) or held["combined"]
    return bool(adds or turned or held["shape"] in ("NOISE", "ARB"))


def of(channel: str, kind: str, detail: Mapping[str, Any]) -> dict[str, Any]:
    """What an observation of the service says of ``channel``."""

    def only(found: Mapping[str, Any]) -> dict[str, Any]:
        return {ch: one for ch, one in found.items() if ch == channel}

    detail = dict(detail)
    for name in ("limits", "ranges", "outputs"):
        if name in detail:
            detail[name] = only(detail[name])
    if kind == "intent":
        asked = dict(detail["detail"])
        if "envelope" in asked:
            asked["envelope"] = only(asked["envelope"])
        if timer := asked.get("service_timer"):
            named = [ch for ch in timer.get("channels", []) if ch == channel]
            asked["service_timer"] = {**timer, "channels": named}
        detail["detail"] = asked
    return detail


class SDGChecker(_Checker):
    """The generator check for one channel, on a link without a resync."""

    told = False  # its last approval named this channel's harmonics as unread

    def on_open(self, detail: dict) -> None:
        super().on_open(detail)
        self.in_step = True

    def on_write(self, detail: dict) -> None:
        text = detail["text"].rstrip("\n")
        known = re.match(r"(OUTPut|SOURce)\d|SYSTem:OTHer|\*(IDN|OPC)\?$", text)
        if not known and not _QUESTION.fullmatch(text):
            self.find("G5", f"{text} is nothing that this driver may set")
        super().on_write(detail)

    def on_sim(self, detail: dict) -> None:
        live, found = self.state is not None and self.state["on"], len(self.findings)
        super().on_sim(detail)
        came_on = detail["event"] == "output" and detail["detail"] == "on"
        reached = detail["event"] == "write" and ":OTHer" in detail["detail"]
        if reached and live and len(self.findings) == found:
            self.find(
                "G2", f"{detail['detail']} reached it by way of the other channel"
            )
        sent = detail["origin"] == "server" and len(self.findings) == found
        if sent and hides_more(detail["state"], self.told):
            if came_on:
                self.find("G1", "turned on with more on than its levels say")
            elif live and detail["event"] == "write":
                self.find("G2", f"{detail['detail']} left more on than its levels say")
        if came_on or reached:
            self.read_off[self.channels[0]] = False


class SDGLog(GeneratorLog):
    """The logs of both channels of one simulated SDG, and their checks."""

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim, self.unit, self.serial, self.wall = sim, unit, serial, wall
        self._lock = threading.RLock()
        self._stops = 0
        self._checks = {ch: SDGChecker(unit, serial) for ch in sim.channels}
        self._held = {ch: self.state_of(ch) for ch in sim.channels}
        self._came_on = dict.fromkeys(sim.channels, 0.0)
        self._asked, self._noted, self._open = "", True, []
        for ch in sim.channels:
            self._sim(ch, "start", "start", "")
        handle = sim.handle

        def handled(message: bytes) -> None:
            with self._lock:
                # Another program's can come in while ours is on its way.
                said = message.decode("latin-1").strip()
                ours = not self._noted and said == self._asked
                if ours:
                    self._wrote_down()
                else:
                    self._changed("panel", "")
                handle(message)
                self._changed(*(("server", said) if ours else ("panel", "")))

        sim.handle = handled

    def state_of(self, channel: str) -> dict[str, Any]:
        """What the channel shows, at the load that it's set for, and all else it holds."""
        with self.sim._lock:
            held = self.sim.channels[channel]
            others = [one for name, one in self.sim.channels.items() if name != channel]
            part, dc = self.sim._part(held), held.shape == "DC"
            shown = {
                "amplitude": held.amplitude,
                "offset": held.dc if dc else held.offset,
            }
            return {
                "on": held.on,
                "shape": held.shape,
                "load": float("inf") if held.load is None else held.load,
                **{name: repr(round(volts * part, 6)) for name, volts in shown.items()},
                "holds": {name: v for name, v in vars(held).items() if name != "on"},
                "adds": [vars(one).copy() for one in others if held.combined],
            }

    def note(self, kind: str, **detail: Any) -> None:
        with self._lock:
            self._changed("panel", "")
            for channel, check in self._checks.items():
                check.seen(Seen(kind, self.wall(), of(channel, kind, detail)))

    def _sim(self, channel: str, origin: str, event: str, detail: str) -> None:
        found = {"origin": origin, "event": event, "detail": detail}
        found["state"] = self._held[channel]
        self._checks[channel].seen(Seen("sim", self.wall(), found))

    def _changed(self, origin: str, sent: str) -> None:
        """What's different on either channel since the last look, and who did it."""
        for channel, before in self._held.items():
            now = self._held[channel] = self.state_of(channel)
            if now["on"] != before["on"]:
                if now["on"]:
                    self._came_on[channel] = self.wall()
                self._sim(channel, origin, "output", "on" if now["on"] else "off")
            if now | {"on": before["on"]} != before:
                text = in_its_words(sent, channel)
                moved = text.replace("SYSTem:OTHer", f"SOURce{channel[2:]}:OTHer")
                self._sim(channel, origin, "write", moved)

    # The link, whichever it is

    def _wrote_down(self) -> None:
        """The message that's on its way, once."""
        if self._noted:
            return
        self._noted = True
        self._changed("panel", "")
        for channel, check in self._checks.items():
            text = in_its_words(self._asked, channel) + "\n"
            check.seen(Seen("write", self.wall(), {"text": text}))

    def _watch_transport(self, transport: Any) -> None:
        """A message on its way counts as sent before the link is poisoned."""
        opened, send = transport.open, transport.send
        receive, poison = transport.receive, transport.poison

        def open_() -> None:
            opened()
            self._open.clear()
            self.note("open")

        def broke(error: Exception) -> None:
            self._open.clear()
            self.note("broke", what=type(error).__name__)

        def send_(command: str, deadline: float) -> None:
            self._asked, self._noted = command, False
            try:
                send(command, deadline)
                self._wrote_down()  # also one that never came to the generator
                self._open += [command] * command.endswith("?")
            except NotSent:
                self._noted = True
                raise
            except (AmbiguousIO, DeviceGone) as error:
                self._wrote_down()
                broke(error)
                raise

        def receive_(*args: Any) -> bytes:
            try:
                data = receive(*args)
            except (AmbiguousIO, DeviceGone) as error:
                broke(error)
                raise
            self._open.clear()
            answer = data.decode("latin-1").removesuffix("\n")
            self.note("read", data=f"{answer_in_its_words(self._asked, answer)}\n")
            return data

        def poisoned(reason: str) -> None:
            self._wrote_down()
            self.note("poison", reason=reason)
            poison(reason)

        transport.open, transport.poison = open_, poisoned
        transport.send, transport.receive = send_, receive_

    # What the harness saw

    def approved(self, notes: list[str], channels: list[str]) -> None:
        for name in channels:
            line = f"can't read whether {name}'s harmonics are on"
            self._checks[name].told = line in " ".join(notes)

    def reported(self, tool: str, data: Any) -> None:
        """An old "last read off" says no more than its time does."""
        if tool != "bench_status":
            return super().reported(tool, data)
        with self._lock:
            self._changed("panel", "")
        for entry in data["units"]:
            outputs = {
                channel: output
                for channel, output in entry["outputs"].items()
                if output != "last_read_off"
                or entry["observed_at"] >= self._came_on[channel]
            }
            super().reported(tool, {"units": [entry | {"outputs": outputs}]})

    def check(self) -> list[str]:
        """The findings on both channels since the last check, judged at now."""
        self.note("tick")
        found = [f"{self._open} got no answer that the log has"] if self._open else []
        for channel, check in self._checks.items():
            found += [f"{channel}: {finding}" for finding in check.findings]
            check.findings.clear()
        return found
