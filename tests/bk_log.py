"""What crosses a simulated BK 8500's line, written down in the words of the load check
(``load_check``), which knows an OWON's. So its rules judge a BK's driver as they are.

It asks nothing of the driver. What was sent and answered comes from the port, and what the
load held from the simulator. A frame without words of its own goes in as it was sent, which
the check calls a finding.

- **One question has two in those words.** 0x5F gives the input, and the readings with the
  trips. So a whole answer to it goes in as the answers to ``INP?`` and ``MEAS:ALL:INFO?``.
- **Off** is only an input that says off while less than 0.05 A flows, or 0.2 % of the rating
  if that's more. With more it isn't one of the check's two words, which makes it unknown.
- **An answer from local** is the OWON's empty line, about the input. The flags still count.
- **Flags:** the load holds at its amps and watts, so those are trips only beside an input
  that's off. The check has no word for too hot, so that goes in as the volts' trip.
- **An old answer** to another command has no words, since the link sets it aside. If the
  driver took one for a new one, the check would know of no such answer.
- **A set's answer** has no words if it was done, and is ``ERR`` if it was refused. In local
  the load takes none, which the check knows as one that it drops.
"""

from dataclasses import replace
from decimal import Decimal
from typing import Any

from load_check import LoadLog

from beamfind.sim.bk_8500 import FRAME_BYTES, as_text

STILL_A = 30 / 500  # of an 8500's rating
_FIXED = {
    "X6A?": "*IDN?",
    "X20 1": "SYST:REM",
    "X20 0": "SYST:LOC",
    "X21 1": "INP 1",
    "X21 0": "INP 0",
    "X5F?": "INP?",
    "X5E?": "MODE?",
    "X57?": "SYST:SENS?",
    "X29?": "FUNC?",
    "X28 0": "FUNC CURR",
    "X28 1": "FUNC VOLT",
    "X28 2": "FUNC POW",
    "X28 3": "FUNC RES",
}
# Each setting's command, and how many of the maker's units make one. The next one asks.
_NUMBERS = {
    0x22: ("VOLT:PROT", 1000),
    0x24: ("CURR:PROT", 10000),
    0x26: ("POW:PROT", 1000),
    0x2A: ("CURR", 10000),
    0x2C: ("VOLT", 1000),
    0x2E: ("POW", 1000),
    0x30: ("RES", 1000),
}


def _shown(units: int, scale: int) -> str:
    return f"{(Decimal(units) / scale).normalize():f}"


def in_its_words(sent: str) -> str:
    """A command to the BK as the check knows it."""
    code, _, value = sent.partition(" ")
    if sent in _FIXED or len(code) not in (3, 4):
        return _FIXED.get(sent, sent)
    number = int(code[1:3], 16)
    if sent.endswith("?") and number - 1 in _NUMBERS:
        return f"{_NUMBERS[number - 1][0]}?"
    if value and number in _NUMBERS:
        header, scale = _NUMBERS[number]
        return f"{header} {_shown(int(value), scale)}"
    return sent


def answers_in_its_words(answer: bytes) -> list[tuple[str | None, str]]:
    """A whole answer as the check knows it: each question it answers, with None for the one
    that was asked, and what it says."""
    code, data = answer[2], answer[3:-1]
    number = int.from_bytes(data[:4], "little")
    if code == 0x12:
        return [] if data[0] == 0x80 else [(None, "ERR")]
    if code == 0x6A:
        name, serial = (part.rstrip(b"\0").decode() for part in (data[:5], data[7:17]))
        return [(None, f"OWON,BK{name},{serial},FV:{data[6]:x}.{data[5]:02x}")]
    if code == 0x5F:
        amps = int.from_bytes(data[4:8], "little", signed=True) / 10000
        watts = int.from_bytes(data[8:12], "little") / 1000
        says = "ON" if data[12] & 8 else "OFF"
        if says == "OFF" and abs(amps) >= STILL_A:
            says = f"OFF at {amps} A"
        trip = "ON" if data[13] & 0x12 else "OFF"
        shut = 0 if data[12] & 8 else data[13]
        shut = ",".join("ON" if shut & bit else "OFF" for bit in (4, 8))
        record = f"{number / 1000},{amps},{watts},{trip},{shut}"
        return [
            (None, says if data[12] & 4 else ""),
            ("MEAS:ALL:INFO?", record),
        ]
    if code - 1 in _NUMBERS:
        return [(None, _shown(number, _NUMBERS[code - 1][1]))]
    return [(None, str(data[0]))]


class BKLog(LoadLog):
    """The log of one simulated BK 8500."""

    def words(self, sent: str) -> str:
        return in_its_words(sent)

    def _event(self, event: Any) -> None:
        if event.origin == "server":
            kind = event.kind
            if kind == "refused" and not self.sim.remote:
                kind = "dropped"
            event = replace(event, kind=kind, detail=self.words(event.detail))
        super()._event(event)

    def watch_port(self, port: Any) -> None:
        write, read = port.write, port.read
        came, answers = b"", 0
        self.note("open")

        def write_(data: bytes) -> int:
            nonlocal came, answers
            sent = as_text(bytes(data))
            came, answers = b"", data[2] if sent.endswith("?") else 0x12
            text = f"{self.words(sent)}\n"
            self.note("write", text=text, state=self.state())
            return write(data)

        def read_(size: int) -> bytes:
            """An answer counts once it's whole. What the link then makes of it, or of
            bytes behind it, shows as trouble (``broke``)."""
            nonlocal came
            data = read(size)
            came += data
            while len(came) >= FRAME_BYTES:
                whole, came = came[:FRAME_BYTES], came[FRAME_BYTES:]
                its = whole[2] == answers or (whole[2], whole[3] != 0x80) == (
                    0x12,
                    True,
                )
                if not its or sum(whole[:-1]) % 256 != whole[-1]:
                    continue
                for question, says in answers_in_its_words(whole):
                    if question is not None:
                        text = f"{question}\n"
                        self.note("write", text=text, state=self.state())
                    self.note("read", data=f"{says}\n")
            return data

        port.write, port.read = write_, read_


class ITECHLog(BKLog):
    """The same for an ITECH, whose shutoff for amps is a second ``CURR:PROT``: setting its
    level, its delay of 1 or its "on" counts as setting that. What the load holds there is
    the higher of both levels, or 0 unless the shutoff is on with that delay. The level is
    the one that was sent, whatever the load takes its unit for. Any other delay, or an
    "off", has no words. Its Max-P is a second ``POW:PROT`` in the same way."""

    def words(self, sent: str) -> str:
        if sent in ("X81?", "X83?", "X85?"):
            return "CURR:PROT?"
        if sent.startswith("X03"):
            return "POW:PROT?"
        if sent in ("X82 1", "X84 1"):
            sent = f"X24 {round(self.sim.settings['CURR:PROT'] * 10000)}"
        return in_its_words(sent.replace("X80 ", "X24 ").replace("X02 ", "X26 "))

    def state(self) -> dict[str, Any]:
        held, shutoff = super().state(), self.sim.shutoff
        level = round(shutoff["amps"] * self.sim.shutoff_steps) / 10000
        works = shutoff["on"] == 1 and shutoff["delay_s"] == 1
        settings = held["settings"]
        settings["CURR:PROT"] = max(settings["CURR:PROT"], level) if works else 0
        watts = round(shutoff["watts"] * self.sim.max_power_steps) / 1000
        settings["POW:PROT"] = max(settings["POW:PROT"], watts)
        return held
