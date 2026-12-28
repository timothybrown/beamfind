"""What a DG1000Z's driver may set, and what counts in its answers (``two_channel_log``)."""

import re

from two_channel_log import TwoChannelLog

_NAMED = re.compile(r"Rigol Technologies,DG10\d2Z,([^,]+),([^,]+)")
_LEVEL = "VOLTage(?::OFFSet|:HIGH|:LOW|:UNIT)?"
_PULSE = "PULSe:(?:WIDTh|DCYCle|TRANsition(?::TRAiling)?)"
_SET = rf"{_LEVEL}|{_PULSE}|FUNCtion(?::RAMP:SYMMetry)?|FREQuency|PHASe"
# What no program may change while the output is on.
_OFF_ONLY = {"shape", "inverted", "load", "unit", "amplitude", "offset", "dc"}


class DG1000ZLog(TwoChannelLog):
    question = re.compile(r"[*:][A-Za-z\d:]+\?")
    forms = (  # by Rigol's programming guide pp. 2-56 to 2-187
        (r":OUTPut([12]) (ON|OFF)", "OUTPut{0} {1}"),
        (r":OUTPut([12]):LOAD (INF|\d+)", "OUTPut{0}:IMPedance {1}"),
        (r":OUTPut([12]):POLarity (NORMAL|INVERTED)", "OUTPut{0}:POLarity {1}"),
        (rf":SOURce([12]):({_SET}) ([A-Z]+|-?\d+(?:\.\d+)?)", "SOURce{0}:OWN {1},{2}"),
        (r":OUTPut([12])\?", "OUTPut{0}?"),
        (r":SOURce([12]):APPLy\?", "SOURce{0}:VOLTage?"),
    )

    def answer_in_its_words(self, sent: str, answer: str) -> str:
        """A switch that's off says nothing of an output that's gated."""
        if asked := re.fullmatch(r":OUTPut([12])\?", sent):
            gated = self.sim.channels[f"CH{asked[1]}"].gated
            return {"ON": "1", "OFF": answer if gated else "0"}.get(answer, answer)
        if sent == "*IDN?" and (found := _NAMED.fullmatch(answer)):
            return f"TEKTRONIX,AFG2021,{found[1]},{found[2]}"
        return answer

    @staticmethod
    def hides_more(state: dict, told: bool) -> bool:
        held = state["holds"]
        on = [held[n] for n in ("mode", "harmonics", "summed", "held", "gated")]
        on.append(held["inverted"] and float(state["offset"]))
        return any(on) or held["shape"] in ("NOISE", "ARB")

    def check(self) -> list[str]:
        """And no ON brought the old signal, and nothing that can jump was set live."""
        found, on = super().check(), dict.fromkeys(self.sim.channels, False)
        for event in self.sim.log:
            if event.detail == "on" and event.kind == "change":
                on[event.channel] = event.new
            live = event.origin == "remote" and on.get(event.channel)
            if event.kind == "old" or (live and event.detail in _OFF_ONLY):
                found.append(f"{event.channel}: {event.kind} {event.detail} while on")
        return found
