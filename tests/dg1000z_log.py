"""What a DG1000Z's driver may set, and what counts in its answers (``two_channel_log``)."""

import re

from two_channel_log import TwoChannelLog

_NAMED = re.compile(r"Rigol Technologies,DG10\d2Z,([^,]+),([^,]+)")
_LEVEL = "VOLTage(?::OFFSet|:HIGH|:LOW|:UNIT)?"
_PULSE = "PULSe:(?:WIDTh|DCYCle|TRANsition(?::TRAiling)?)"
_HERTZ = "FREQuency(?::STARt|:STOP)?"
_SET = rf"{_LEVEL}|{_PULSE}|FUNCtion(?::RAMP:SYMMetry)?|{_HERTZ}|PHASe"
_SWEPT = r"STATe (?:ON|OFF)|TIME \d+(?:\.\d+)?|SPACing (?:LINEAR|LOGARITHMIC)"
_SWEPT += r"|(?:HTIMe(?::STARt)?|RTIMe) 0|TRIGger(?::SOURce (?:INTERNAL|MANUAL))?"
_GIVEN = r" (?:ON|OFF)|:NCYCles \d+|:INTernal:PERiod \d+(?:\.\d+)?|:MODE TRIGGERED"
_GIVEN += r"|:IDLE (?:BOTTOM|CENTER|TOP)|:TDELay 0|:PHASe 0"
_GIVEN += r"|:TRIGger(?::SOURce (?:INTERNAL|MANUAL))?"
_VARIED = "MOD OFF|FM:STATe ON|FM:SOURce INTERNAL"
_VARIED += r"|FM(?::INTernal:FREQuency)? \d+(?:\.\d+)?"
_VARIED += "|FM:INTernal:FUNCtion (?:SINUSOID|SQUARE|TRIANGLE|N?RAMP)"


class DG1000ZLog(TwoChannelLog):
    off_only = frozenset(
        ("shape", "inverted", "load", "unit", "amplitude", "offset", "dc", "mode")
    )
    named = _NAMED
    question = re.compile(r"[*:][A-Za-z\d:]+\?")
    forms = (  # by Rigol's programming guide pp. 2-56 to 2-187
        (r":OUTPut([12]) (ON|OFF)", "OUTPut{0} {1}"),
        (r":OUTPut([12]):LOAD (INF|\d+)", "OUTPut{0}:IMPedance {1}"),
        (r":OUTPut([12]):POLarity (NORMAL|INVERTED)", "OUTPut{0}:POLarity {1}"),
        (rf":SOURce([12]):({_SET}) ([A-Z]+|-?\d+(?:\.\d+)?)", "SOURce{0}:OWN {1},{2}"),
        (rf":SOURce([12]):SWEep:({_SWEPT})", "SOURce{0}:SWEep {1}"),
        (rf":SOURce([12]):BURSt({_GIVEN})", "SOURce{0}:BURSt {1}"),
        (rf":SOURce([12]):({_VARIED})", "SOURce{0}:MODulation {1}"),
        (r":OUTPut([12])\?", "OUTPut{0}?"),
        (r":SOURce([12]):APPLy\?", "SOURce{0}:VOLTage?"),
    )

    def answer_in_its_words(self, sent: str, answer: str) -> str:
        """A switch that's off says nothing of an output that's gated."""
        if asked := re.fullmatch(r":OUTPut([12])\?", sent):
            gated = self.sim.channels[f"CH{asked[1]}"].gated
            return {"ON": "1", "OFF": answer if gated else "0"}.get(answer, answer)
        if sent == "*IDN?" and (found := self.named.fullmatch(answer)):
            return f"TEKTRONIX,AFG2021,{found[1]},{found[2]}"
        return answer

    @staticmethod
    def hides_more(state: dict, told: bool) -> bool:
        held = state["holds"]
        swept = held["mode"] == "SWE" and held["sweep_source"] != "EXT"
        on = [held[n] for n in ("harmonics", "summed", "held", "gated")]
        given = held["mode"] == "BURS" and held["burst_source"] != "EXT"
        given = given and held["burst_mode"] == "TRIG"
        varied = (held["mode"], held["mod_type"]) == ("MOD", "FM")
        varied = varied and held["fm_source"] != "EXT"
        on.append(held["mode"] and not (swept or given or varied))
        on.append(held["inverted"] and float(state["offset"]))
        return any(on) or held["shape"] in ("NOISE", "ARB")

    def check(self) -> list[str]:
        """And no ON brought the old signal."""
        old = [event.channel for event in self.sim.log if event.kind == "old"]
        return super().check() + [f"{name}: old signal at the ON" for name in old]
