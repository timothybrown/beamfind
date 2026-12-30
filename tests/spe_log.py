"""What crosses a simulated OWON SPE's line, written down in the words of the supply check
(``supply_check``), which knows a DP800's. The rest is as for a Korad (``korad_log``)."""

import re
from typing import Any

from korad_log import STEPS, KoradLog

_FIXED = {
    "*IDN?": "*IDN?",
    "OUTPut?": ":OUTPut? CH1",
    "OUTPut ON": ":OUTPut CH1,ON",
    "OUTPut OFF": ":OUTPut CH1,OFF",
    "VOLTage?": ":SOURce1:VOLTage?",
    "CURRent?": ":SOURce1:CURRent?",
    "VOLTage:LIMit?": ":OUTPut:OVP:VALue? CH1",
    "CURRent:LIMit?": ":OUTPut:OCP:VALue? CH1",
}
# One answer has what it measures and its trips. The supply's own state says those.
_FIXED |= dict.fromkeys(
    ("MEASure:ALL:INFO?", "MEASure:VOLTage?", "MEASure:CURRent?"), ":MEASure:ALL? CH1"
)
_SETS = {"VOLTage": ":SOURce1:VOLTage ", "CURRent": ":SOURce1:CURRent "}
_SETS |= {
    "VOLTage:LIMit": ":OUTPut:OVP:VALue CH1,",
    "CURRent:LIMit": ":OUTPut:OCP:VALue CH1,",
}


def in_its_words(sent: str) -> str:
    if (found := re.fullmatch(r"(\S+) (\d+(?:\.\d+)?)", sent)) and found[1] in _SETS:
        return _SETS[found[1]] + found[2]
    return _FIXED.get(sent, sent)


def answer_in_its_words(sent: str, answer: bytes) -> str:
    text = answer.decode("latin-1").strip()
    if sent == "OUTPut?":
        return {"1": "ON", "0": "OFF"}.get(text, text)
    if sent == "*IDN?" and text.startswith(("OWON,", "KIPRIM,")):
        return f"RIGOL TECHNOLOGIES,{text.partition(',')[2]}"
    return text


class SPELog(KoradLog):
    in_words, answer_words = (
        staticmethod(in_its_words),
        staticmethod(answer_in_its_words),
    )

    def state(self) -> dict[str, Any]:
        """It counts as on if it gives power, or if it says that it's on, as it may after a
        trip."""
        sim = self.sim
        held = {"channel": "CH1", "output": sim._on or sim._switch, "steps": STEPS}
        held |= {name: getattr(sim, f"_{name}") for name in ("volts", "amps")}
        held |= {"ovp": sim._ovp, "ocp": sim._ocp, "ovp_on": True, "ocp_on": True}
        held |= dict.fromkeys(("track", "timer", "delayer"), False)
        held["tripped"] = frozenset({sim._tripped} & {"ovp", "ocp"})
        return {"channels": {"CH1": held}, "selected": 1, "sync": False, "lines": []}
