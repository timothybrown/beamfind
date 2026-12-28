"""The catalog of Rigol's DG1000Z, from its programming guide alone."""

from pathlib import Path

import pytest

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import classify
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z

CATALOG = Path(__file__).resolve().parents[2] / "catalogs/rigol_dg1000z.json"
# All that goes out, each with its page in chapter 2. What's set has values, and is a
# question too, but for what ends in "!". What starts with a letter stands behind :SOURce1:
# or :SOURce2:.
SENT = """22 :COUPling? | 30 *IDN? | 31 *OPC? | 57 :OUTPut{}:MODE? | 58 :OUTPut{} ON OFF
56 :OUTPut{}:LOAD 1 10000 INF | 58 :OUTPut{}:POLarity NORMAL INVERTED | 72 APPLy?
86 BURSt ON OFF | 83 BURSt:INTernal:PERiod 0.0000020166 500 | 84 BURSt:MODE TRIGGERED
85 BURSt:NCYCles 1 1000000 | 85 BURSt:PHASe 0 | 87 BURSt:TDELay 0 | 88 BURSt:TRIGger!
89 BURSt:TRIGger:SOURce INTERNAL MANUAL | 91 BURSt:IDLE BOTTOM CENTER TOP
97 FREQuency 0.000001 60000000 | 108 FUNCtion:RAMP:SYMMetry 0 100
109 FUNCtion SINUSOID SQUARE RAMP PULSE DC | 110 FUNCtion:SQUare:DCYCle 0.01 99.99
113 HARMonic? | 152 MOD OFF | 153 MOD:TYPe?
127 FM 0 60000000 | 128 FM:INTernal:FREQuency 0.002 1000000 | 130 FM:SOURce INTERNAL
129 FM:INTernal:FUNCtion SINUSOID SQUARE TRIANGLE RAMP NRAMP | 131 FM:STATe! ON
155 PHASe 0 360 | 156 PULSe:DCYCle 0.001 99.999
157 PULSe:HOLD?
157 PULSe:TRANsition 0.00000001 | 158 PULSe:TRANsition:TRAiling 0.00000001
159 PULSe:WIDTh 0.000000016 | 162 SUM? | 167 SWEep:STATe ON OFF | 180 TRACK?
99 FREQuency:STARt 0.000001 60000000 | 100 FREQuency:STOP 0.000001 60000000
163 SWEep:HTIMe:STARt 0 | 164 SWEep:HTIMe 0 | 165 SWEep:RTIMe 0 | 169 SWEep:TRIGger!
166 SWEep:SPACing LINEAR LOGARITHMIC | 169 SWEep:TIME 0.001 500
171 SWEep:TRIGger:SOURce INTERNAL MANUAL
182 VOLTage 0.001 20 | 183 VOLTage:HIGH -10 10 | 184 VOLTage:LOW -10 10
185 VOLTage:OFFSet -10 10 | 186 VOLTage:RANGe:AUTO? | 187 VOLTage:UNIT VPP
199 :SYSTem:ERRor? | 201 :SYSTem:POWeron?"""
EFFECTS = dict.fromkeys((":OUTPut{} ON", ":OUTPut{} OFF"), "ENERGIZE")
EFFECTS[":SYSTem:ERRor?"] = "CONFIGURE"
# Without a channel's number the generator would take CH1.
REFUSED = """:OUTP OFF|:OUTP3 OFF|:SOUR:VOLT 1|:FREQ?|:SOUR1:FUNC NOIS|:SOUR1:VOLT 20.1
:SOUR1:VOLT:UNIT VRMS|:OUTP1:LOAD 0|:SOUR1:APPL SIN|:SOUR1:MOD ON|:SOUR1:FM:STAT OFF|:SOUR1:FM:STAT?|:SOUR1:MOD:TYPE FM|:SOUR1:FM:SOUR EXT|:PA?|:COUP ON|*RST
*TRG|:TRIG1|:SOUR1:BURS:IDLE FPT|:SOUR1:BURS:MODE GAT|:SOUR1:BURS:TDEL 1|:SOUR1:SWE:TRIG:SOUR EXT|:SOUR1:SWE:SPAC STE|:SOUR1:SWE:RTIM 1"""


def test_only_questions_go_out_directly_and_each_command_has_its_page_and_channel():
    catalog, pages, cited = load_catalog(CATALOG), {}, {}
    for page, header, *values in map(str.split, SENT.replace("\n", "|").split("|")):
        header = header if header[0] in ":*" else f":SOURce{{}}:{header}"
        ask = header.removesuffix("?") + "?"
        alone, header = header[-1] == "!", header.removesuffix("!")
        ask = header if alone and not values else ask
        asks = [] if alone and values else [ask]
        for sent in [*asks, *(f"{header} {value}" for value in values)]:
            effect = EFFECTS.get(sent, "PASSIVE" if sent[-1] == "?" else "CONFIGURE")
            for text in {sent.format(1), sent.format(2)}:
                form = (got := parse(catalog, text)).form
                assert (render(form, got.args), form.effect.name) == (text, effect)
                status = classify(catalog, got.entry, got.kind, form, manual=True)[0]
                alone = effect == "PASSIVE" and ask != ":OUTPut{}?"  # not all of it
                assert (status == "executable") is alone, text
                pages[form.cited_as(text)] = f"DG1000Z PG p. 2-{page}"
                (sim := SimRigolDG1000Z()).handle(text.encode())
                assert sim.log[-1].kind != "unknown", text
    for entry in catalog.entries:
        for form in filter(None, (entry.set, entry.query)):
            cited |= form.manual_by_profile.get("dg1000z", {})
    assert pages == cited
    for text in REFUSED.replace("\n", "|").split("|"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)
