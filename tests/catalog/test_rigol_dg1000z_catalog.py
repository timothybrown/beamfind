"""The catalogs of generators from their guides alone: Rigol's DG1000Z and DG800, and Keysight's
33210A and 33220A."""

from pathlib import Path

import pytest

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import classify
from beamfind.sim.keysight33220a import SimKeysight33220A
from beamfind.sim.rigol_dg800 import SimRigolDG800
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# All that goes out, each with its page in chapter 2. What's set has values, and is a
# question too, but for what ends in "!". What starts with a letter stands behind :SOURce1:
# or :SOURce2:.
SENT = """22 :COUPling? | 30 *IDN? | 57 :OUTPut{}:MODE? | 58 :OUTPut{} ON OFF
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
DG800 = """17 :COUPling{}? | 18 :COUPling{}:TRIgger? | 23 *IDN? | 44 :OUTPut{} ON OFF
43 :OUTPut{}:LOAD 1 10000 INF | 44 :OUTPut{}:POLarity NORMAL INVERTED | 51 APPLy?
62 BURSt ON OFF | 59 BURSt:INTernal:PERiod 0.0000020166 500 | 60 BURSt:MODE TRIGGERED
61 BURSt:NCYCles 1 1000000 | 61 BURSt:PHASe 0 | 62 BURSt:TDELay 0 | 63 BURSt:TRIGger!
64 BURSt:TRIGger:SOURce INTERNAL MANUAL | 65 BURSt:IDLE BOTTOM CENTER TOP
70 FREQuency 0.000001 100000000 | 81 FUNCtion:RAMP:SYMMetry 0 100 | 86 FUNCtion:SEQuence?
87 FUNCtion SINUSOID SQUARE RAMP PULSE DC | 88 FUNCtion:SQUare:DCYCle 0.01 99.99
91 HARMonic? | 120 MOD OFF | 121 MOD:TYPe?
102 FM 0 100000000 | 103 FM:INTernal:FREQuency 0.002 1000000 | 104 FM:SOURce INTERNAL
104 FM:INTernal:FUNCtion SINUSOID SQUARE TRIANGLE RAMP NRAMP | 105 FM:STATe! ON
123 PHASe 0 360 | 124 PULSe:DCYCle 0.001 99.999
125 PULSe:TRANsition 0.000000008 | 125 PULSe:TRANsition:TRAiling 0.000000008
126 PULSe:WIDTh 0.000000016 | 128 SUM? | 132 SWEep:STATe ON OFF | 137 TRACK?
71 FREQuency:STARt 0.000001 100000000 | 72 FREQuency:STOP 0.000001 100000000
129 SWEep:HTIMe:STARt 0 | 130 SWEep:HTIMe 0 | 130 SWEep:RTIMe 0 | 134 SWEep:TRIGger!
131 SWEep:SPACing LINEAR LOGARITHMIC | 133 SWEep:TIME 0.001 500
135 SWEep:TRIGger:SOURce INTERNAL MANUAL
138 VOLTage 0.001 20 | 139 VOLTage:HIGH -10 10 | 139 VOLTage:LOW -10 10
140 VOLTage:OFFSet -10 10 | 141 VOLTage:UNIT VPP
144 :SYSTem:CHANnel:NUMber? | 150 :SYSTem:ERRor? | 152 :SYSTem:POWeron?"""
# These name no channel, and nothing stands before what starts with a letter.
KEYSIGHT = """250 *IDN? | 249 SYSTem:ERRor? | 272 *ESR? | 248 MEMory:STATe:RECall:AUTO?
188 OUTPut ON OFF | 189 OUTPut:LOAD 1 10000 INF | 190 OUTPut:POLarity NORMAL INVERTED
179 FUNCtion SINUSOID SQUARE RAMP PULSE DC | 181 FREQuency 0.000001 20000000
182 VOLTage 0.0001 20 | 184 VOLTage:OFFSet -10 10 | 185 VOLTage:HIGH -10 10
185 VOLTage:LOW -10 10 | 191 VOLTage:UNIT VPP | 186 VOLTage:RANGe:AUTO?
187 FUNCtion:SQUare:DCYCle 20 80 | 188 FUNCtion:RAMP:SYMMetry 0 100
193 FUNCtion:PULSe:HOLD? | 194 FUNCtion:PULSe:WIDTh 0.00000002 2000
195 FUNCtion:PULSe:DCYCle 0.000001 99.999999 | 196 FUNCtion:PULSe:TRANsition 0.000000005 0.0000001
199 AM:STATe? | 206 PM:STATe? | 209 FSKey:STATe? | 214 PWM:STATe? | 203 FM:STATe ON OFF
201 FM:SOURce INTERNAL | 201 FM:INTernal:FUNCtion SINUSOID SQUARE TRIANGLE RAMP NRAMP
202 FM:INTernal:FREQuency 0.002 20000 | 202 FM:DEViation 0.000001 10050000
219 SWEep:STATe ON OFF | 217 FREQuency:STARt 0.000001 20000000
217 FREQuency:STOP 0.000001 20000000 | 219 SWEep:TIME 0.001 500
219 SWEep:SPACing LINEAR LOGARITHMIC | 231 TRIGger:SOURce IMMEDIATE BUS | 232 *TRG!
228 BURSt:STATe ON OFF | 225 BURSt:MODE TRIGGERED | 226 BURSt:NCYCles 1 50000
227 BURSt:INTernal:PERiod 0.000001 500 | 227 BURSt:PHASe 0"""
EFFECTS = dict.fromkeys((":OUTPut{} ON", ":OUTPut{} OFF"), "ENERGIZE")
EFFECTS |= dict.fromkeys(("OUTPut ON", "OUTPut OFF"), "ENERGIZE")
EFFECTS |= dict.fromkeys((":SYSTem:ERRor?", "SYSTem:ERRor?", "*ESR?"), "CONFIGURE")
# Without a channel's number the generator would take CH1.
REFUSED = """:OUTP OFF|:OUTP3 OFF|:SOUR:VOLT 1|:FREQ?|:SOUR1:FUNC NOIS|:SOUR1:VOLT 20.1
:SOUR1:VOLT:UNIT VRMS|:OUTP1:LOAD 0|:SOUR1:APPL SIN|:SOUR1:MOD ON|:SOUR1:FM:STAT OFF|:SOUR1:FM:STAT?|:SOUR1:MOD:TYPE FM|:SOUR1:FM:SOUR EXT|:PA?|:COUP ON|*RST|*OPC?
*TRG|:TRIG1|:SOUR1:BURS:IDLE FPT|:SOUR1:BURS:MODE GAT|:SOUR1:BURS:TDEL 1|:SOUR1:SWE:TRIG:SOUR EXT|:SOUR1:SWE:SPAC STE|:SOUR1:SWE:RTIM 1"""


DG800_REFUSED = """:PA?|:OUTP1:MODE?|:OUTP1:VOLL ON|:SOUR1:APPL:SEQ|:SOUR1:FUNC:SEQ ON
:SOUR1:FUNC:PRBS:BRAT 3000|:COUP1:TRI ON|:SOUR1:FUNC:PULS:HOLD?|:SYST:PRES:REC USER1"""


KEYSIGHT_REFUSED = """APPL:SIN|APPL:DC DEF,DEF,1|APPL?|OUTP:SYNC OFF|OUTP:TRIG ON|MARK ON|*RCL 1|*RST
*OPC?|*OPC|*WAI|TRIG|TRIG:SOUR EXT|SYST:KLOC ON|SYST:RWL|SYST:COMM:RLST RWL|FUNC NOIS|FUNC:USER SINC
VOLT:UNIT DBM|VOLT:RANG:AUTO OFF|VOLT 20.1|BURS:NCYC INF|BURS:MODE GAT|BURS:PHAS 90|FM:SOUR EXT
AM:STAT ON|PWM:STAT ON|PHAS 0|PHAS?|OUTP:LOAD 0|SYST:SEC:IMM|FUNC:PULS:HOLD WIDT"""


@pytest.mark.parametrize(
    "name,simulator,given,refused",
    [
        ("dg1000z", SimRigolDG1000Z, SENT, REFUSED),
        ("dg800", SimRigolDG800, DG800, f"{REFUSED}|{DG800_REFUSED}"),
        ("k33220a", SimKeysight33220A, KEYSIGHT, KEYSIGHT_REFUSED),
    ],
)
def test_only_questions_go_out_directly_and_each_command_has_its_page_and_channel(
    name, simulator, given, refused
):
    rigol, file = (
        name != "k33220a",
        {"k33220a": "keysight33220a"}.get(name, f"rigol_{name}"),
    )
    catalog, pages, cited = load_catalog(CATALOGS / f"{file}.json"), {}, {}
    book = f"{name.upper()} PG p. 2-" if rigol else "33220A UG p. "
    for page, header, *values in map(str.split, given.replace("\n", "|").split("|")):
        header = header if header[0] in ":*" or not rigol else f":SOURce{{}}:{header}"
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
                gated = name == "dg1000z" and ask == ":OUTPut{}?"  # not all of it
                alone = effect == "PASSIVE" and not gated
                assert (status == "executable") is alone, text
                pages[form.cited_as(text)] = f"{book}{page}"
                (sim := simulator()).handle(text.encode())
                assert sim.log[-1].kind != "unknown", text
    for entry in catalog.entries:
        for form in filter(None, (entry.set, entry.query)):
            cited |= form.manual_by_profile.get(name, {})
    assert pages == cited
    for text in refused.replace("\n", "|").split("|"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)
