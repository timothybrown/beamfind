"""What a Siglent SDG's driver may set, and what counts in its answers (``two_channel_log``)."""

import re

from two_channel_log import TwoChannelLog

from beamfind.sim.siglent_sdg import BURST, FM, SWEEP

SWEPT = r"STATE,(?:ON|OFF)|(?:START|STOP|TIME),\d+(?:\.\d+)?|SWMD,(?:LINE|LOG)|DIR,UP"
SWEPT += "|TRSR,(?:INT|MAN)|MTRIG"
GIVEN = r"STATE,(?:ON|OFF)|TIME,\d+|PRD,\d+(?:\.\d+)?|TRSR,(?:INT|MAN)|GATE_NCYC,NCYC"
GIVEN += "|STPS,0|COUNT,1|DLAY,0|MTRIG"
VARIED = r"STATE,(?:ON|OFF)|FM|FM,(?:FRQ|DEVI),\d+(?:\.\d+)?|FM,SRC,INT"
VARIED += "|FM,MDSP,(?:SINE|SQUARE|TRIANGLE|UPRAMP|DNRAMP)"
LEVELS = "WVTP|FRQ|AMP|OFST|HLEV|LLEV|PHSE|SYM|DUTY|WIDTH|RISE|FALL|DLY"
_ASKED = r"C([12]):OUTP\?"
# The whole answer, with what newer firmware adds (pp. 15 and 16).
_SAID = re.compile(
    r"C([12]):OUTP (ON|OFF),LOAD,(?:HZ|\d+)(?:,POWERON_STATE,(?:ON|OFF))?,PLRT,(?:NOR|INVT)"
)
_NAMED = re.compile(r"Siglent Technologies,SDG[12]\d+X,([^,]+),([^,]+)")


class SDGLog(TwoChannelLog):
    off_only = frozenset(("mode",))
    question = re.compile(r"(?:C[12]:)?[*A-Z]+\?")
    forms = (  # by Siglent's programming guide E05C pp. 15-22, 25, 26 and 47
        (r"C([12]):OUTP (ON|OFF)", "OUTPut{0} {1}"),
        (r"C([12]):OUTP LOAD,(HZ|\d+)", "OUTPut{0}:IMPedance {1}"),
        (r"C([12]):OUTP PLRT,(NOR|INVT)", "OUTPut{0}:POLarity {1}"),
        (rf"C([12]):BSWV ({LEVELS}),([A-Z]+|-?\d+(?:\.\d+)?)", "SOURce{0}:{1} {2}"),
        (rf"C([12]):SWWV ({SWEPT})", "SOURce{0}:SWWV {1}"),
        (rf"C([12]):BTWV ({GIVEN})", "SOURce{0}:BTWV {1}"),
        (rf"C([12]):MDWV ({VARIED})", "SOURce{0}:MDWV {1}"),
        (_ASKED, "OUTPut{0}?"),
        (r"C([12]):BSWV\?", "SOURce{0}:VOLTage?"),
    )

    @staticmethod
    def answer_in_its_words(sent: str, answer: str) -> str:
        """Only the whole answer of the channel that was asked says on or off."""
        asked, said = re.fullmatch(_ASKED, sent), _SAID.fullmatch(answer)
        if asked and said and said[1] == asked[1]:
            return {"ON": "1", "OFF": "0"}[said[2]]
        if sent == "*IDN?" and (found := _NAMED.fullmatch(answer)):
            return f"TEKTRONIX,AFG2021,{found[1]},{found[2]}"
        return answer

    @staticmethod
    def hides_more(state: dict, told: bool) -> bool:
        """Nobody knows where an offset goes when the output is inverted. ``told``: the user
        approved it without knowing of harmonics."""
        held = state["holds"]
        turned = held["inverted"] and float(state["offset"])
        swept = held["mode"] == SWEEP and held["sweep_source"] != "EXT"
        given = held["mode"] == BURST and held["burst_source"] != "EXT"
        given = given and held["burst_cycles"] and not held["burst_gated"]
        plain = swept or given or (held["mode"] == FM and held["fm_source"] == "INT")
        adds = held["combined"] or (held["mode"] and not plain)
        adds = adds or (held["harmonics"] and not told)
        return bool(adds or turned or held["shape"] in ("NOISE", "ARB"))
