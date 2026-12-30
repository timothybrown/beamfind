"""What a 33210A's or 33220A's driver may set, and what counts in its answers
(``two_channel_log``)."""

import re

from two_channel_log import TwoChannelLog

_NAMED = re.compile(r"\w+ Technologies,332[12]0A,([^,]+),([^,]+)")
_NUMBER = r"-?\d+(?:\.\d+)?"
_SET = "VOLTage(?::OFFSet|:HIGH|:LOW|:UNIT)?|FREQuency(?::STARt|:STOP)?|SWEep:TIME"
_SET += "|FUNCtion(?::RAMP:SYMMetry|:PULSe:(?:WIDTh|DCYCle|TRANsition))?"
_SET += "|FM:(?:DEViation|INTernal:FREQuency)|BURSt:(?:NCYCles|INTernal:PERiod)"
_WORD = r"(?:SWEep|BURSt|FM):STATe (?:ON|OFF)|SWEep:SPACing (?:LINEAR|LOGARITHMIC)"
_WORD += r"|TRIGger:SOURce (?:IMMEDIATE|BUS)|\*TRG|BURSt:MODE TRIGGERED|BURSt:PHASe 0"
_WORD += "|FM:SOURce INTERNAL|FM:INTernal:FUNCtion (?:SINUSOID|SQUARE|TRIANGLE|N?RAMP)"


class KeysightLog(TwoChannelLog):
    off_only = frozenset(("shape", "inverted", "mode"))
    question = re.compile(r"[*A-Z][A-Za-z:]*\?")
    forms = (  # by the 33220A's guide pp. 179 to 232
        (r"OUTPut (ON|OFF)", "OUTPut1 {0}"),
        (r"OUTPut:LOAD (INF|\d+(?:\.\d+)?)", "OUTPut1:IMPedance {0}"),
        (r"OUTPut:POLarity (NORMAL|INVERTED)", "OUTPut1:POLarity {0}"),
        (rf"({_SET}) ([A-Z]+|{_NUMBER})", "SOURce1:OWN {0},{1}"),
        (rf"({_WORD})", "SOURce1:WORD {0}"),
        (r"OUTPut\?", "OUTPut1?"),
        (r"VOLTage\?", "SOURce1:VOLTage?"),
    )

    def in_its_words(self, sent: str, channel: str) -> str:
        """There's no second channel, so its log has the first one's as another one's."""
        for form, words in self.forms:
            if found := re.fullmatch(form, sent):
                if channel == "CH1":
                    return words.format(*found.groups())
                return "SYSTem:OTHer?" if sent[-1] == "?" else f"SYSTem:OTHer {sent}"
        return sent

    def answer_in_its_words(self, sent: str, answer: str) -> str:
        if sent == "*IDN?" and (found := _NAMED.fullmatch(answer)):
            return f"TEKTRONIX,AFG2021,{found[1]},{found[2]}"
        return answer

    @staticmethod
    def hides_more(state: dict, told: bool) -> bool:
        held, rear = state["holds"], "EXT"
        plain = {
            "SWE": held["sweep_source"] != rear,
            "BURS": held["burst_source"] != rear
            and held["burst_cycles"]
            and held["burst_mode"] == "TRIG",
            "MOD": held["mod_type"] == "FM" and held["fm_source"] != rear,
            None: True,
        }
        turned = held["inverted"] and float(state["offset"])
        odd = held["held"] or not plain[held["mode"]]
        return bool(odd or turned or held["shape"] in ("NOISE", "ARB"))
