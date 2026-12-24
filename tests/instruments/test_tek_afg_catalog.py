"""AFG2021 Programmer Manual 077-0587-01, pp. 2-17 to 2-97, and the bench check."""

import math
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import ArgType, for_unit, load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, refusal, render
from beamfind.command_tools import SearchArgs, _command_search, check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.transports.base import ReplyKind

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"

# Exact messages answered by firmware 1.1.9 on 2026-12-13 that render unchanged.
# The review record lists the argument spellings the renderer would uppercase.
VERIFIED = set(
    """\
*IDN?
*ESE?
*ESR?
*OPC?
*OPT?
*PSC?
*SRE?
*STB?
DISPlay:BRIGhtness?
DISPlay:SAVer?
MEMory:STATe:LOCK? 1
MEMory:STATe:LOCK? 2
MEMory:STATe:LOCK? 3
MEMory:STATe:LOCK? 4
MEMory:STATe:RECall:AUTo?
MEMory:STATe:VALid? 1
MEMory:STATe:VALid? 2
MEMory:STATe:VALid? 3
MEMory:STATe:VALid? 4
OUTPut1?
OUTPut1:IMPedance?
OUTPut1:POLarity?
OUTPut:TRIGger:MODE?
SOURce1:AM:DEPTh?
SOURce1:AM:INTernal:FREQuency?
SOURce1:AM:INTernal:FUNCtion?
SOURce1:AM:SOURce?
SOURce1:AM:STATe?
SOURce1:BURSt:MODE?
SOURce1:BURSt:NCYCles?
SOURce1:BURSt:STATe?
SOURce1:BURSt:TDELay?
SOURce1:COMBine:FEED?
SOURce1:FM:DEViation?
SOURce1:FM:INTernal:FREQuency?
SOURce1:FM:INTernal:FUNCtion?
SOURce1:FM:SOURce?
SOURce1:FM:STATe?
SOURce1:FREQuency?
SOURce1:FREQuency:CENTer?
SOURce1:FREQuency:MODE?
SOURce1:FREQuency:SPAN?
SOURce1:FREQuency:STARt?
SOURce1:FREQuency:STOP?
SOURce1:FSKey:FREQuency?
SOURce1:FSKey:INTernal:RATE?
SOURce1:FSKey:SOURce?
SOURce1:FSKey:STATe?
SOURce1:FUNCtion?
SOURce1:FUNCtion:EFILe?
SOURce1:FUNCtion:RAMP:SYMMetry?
SOURce1:PHASe?
SOURce1:PM:DEViation?
SOURce1:PM:INTernal:FREQuency?
SOURce1:PM:INTernal:FUNCtion?
SOURce1:PM:SOURce?
SOURce1:PM:STATe?
SOURce3:POWer?
SOURce1:PULSe:DCYCle?
SOURce1:PULSe:DELay?
SOURce1:PULSe:HOLD?
SOURce1:PULSe:PERiod?
SOURce1:PULSe:TRANsition?
SOURce1:PULSe:TRANsition:TRAiling?
SOURce1:PULSe:WIDTh?
SOURce1:PWM:DEViation:DCYCle?
SOURce1:PWM:INTernal:FREQuency?
SOURce1:PWM:INTernal:FUNCtion?
SOURce1:PWM:SOURce?
SOURce1:PWM:STATe?
SOURce:ROSCillator:SOURce?
SOURce1:SWEep:HTIMe?
SOURce1:SWEep:MODE?
SOURce1:SWEep:RTIMe?
SOURce1:SWEep:SPACing?
SOURce1:SWEep:TIME?
SOURce1:VOLTage?
SOURce1:VOLTage:HIGH?
SOURce1:VOLTage:LOW?
SOURce1:VOLTage:OFFSet?
SOURce1:VOLTage:LIMit:HIGH?
SOURce1:VOLTage:LIMit:LOW?
SOURce1:VOLTage:UNIT?
STATus:OPERation:CONDition?
STATus:OPERation:ENABle?
STATus:QUEStionable:CONDition?
STATus:QUEStionable:ENABle?
SYSTem:BEEPer:STATe?
SYSTem:ERRor?
SYSTem:KCLick?
SYSTem:KLOCk?
SYSTem:ULANguage?
SYSTem:VERSion?
TRACe:CATalog?
TRACe:LOCK? USER1
TRACe:LOCK? USER2
TRACe:LOCK? USER3
TRACe:LOCK? USER4
TRIGger:SEQuence:SLOPe?
TRIGger:SEQuence:SOURce?
TRIGger:SEQuence:TIMer?
""".splitlines()
)

FORBIDDEN_SETS = {
    "*RST",
    "*RCL",
    "*SAV",
    "CALibration",
    "DIAGnostic",
    "MEMory:STATe:DELete",
    "MEMory:STATe:LOCK",
    "MEMory:STATe:RECall:AUTo",
    "MMEMory:CDIRectory",
    "MMEMory:DELete",
    "MMEMory:LOAD:STATe",
    "MMEMory:LOAD:TRACe",
    "MMEMory:LOCK",
    "MMEMory:MDIRectory",
    "MMEMory:STORe:STATe",
    "MMEMory:STORe:TRACe",
    "SOURce1:VOLTage:LIMit:HIGH",
    "SOURce1:VOLTage:LIMit:LOW",
    "SYSTem:PASSword:CDISable",
    "SYSTem:PASSword",
    "SYSTem:PASSword:NEW",
    "SYSTem:SECurity:IMMediate",
    "TRACe:DELete",
}
REFUSED_QUERIES = {
    "*CAL?",
    "CALibration?",
    "DIAGnostic?",
    "MMEMory:CDIRectory?",
    "SOURce1:PM:DEViation:DCYCle?",
    "SYSTem:PASSword:STATe?",
    "*TST?",
}
INTERNAL = {
    "OUTPut1": ("output_on", "output_off"),
    "OUTPut1:IMPedance": ("configure",),
    "OUTPut:IMPedance": ("configure",),
    "TRACe:COPY": ("arb_save",),
    "TRACe:DATA": ("arb_load",),
    "TRACe:DEFine": ("arb_load",),
    "*ESR?": ("status",),
    "SYSTem:ERRor?": ("status",),
}


@pytest.fixture
def catalog():
    return load_catalog(CATALOGS / "tek_afg.json")


def header(entry, form):
    # Each suffixed command addresses one fixed source on this model.
    assert entry.infixes in ({}, {"x": (1, 1)}, {"x": (3, 3)})
    return form.wire.format(**{key: lo for key, (lo, _) in entry.infixes.items()})


def test_classes(catalog):
    assert catalog.model == "tek_afg"
    assert catalog.entry("common.idn").query.wire == "*IDN?"
    index = {e.header: e for e in load_index(CATALOGS / "tek_afg.index.json")}
    # Every non-query heading has a set, including the binary upload. Load and
    # burst count each have numeric and INFinity forms (pp. 2-7, 2-33, 2-41–42).
    expected = Counter(h for h in index if not h.endswith("?"))
    expected["OUTPut[1]:IMPedance"] += 1
    expected["[SOURce[1]]:BURSt:NCYCles"] += 1
    assert Counter(e.header for e in catalog.entries if e.set) == expected
    for entry in catalog.entries:
        printed = index[entry.header]
        assert (entry.group, entry.page) == (printed.group, printed.page)
        if form := entry.set:
            wire = header(entry, form)
            assert form.block_arg is (wire == "TRACe:DATA")
            assert not form.raw and form.reply is ReplyKind.NONE
            if wire in FORBIDDEN_SETS:
                assert form.effect is Effect.FORBIDDEN
            elif wire == "OUTPut1":
                assert form.effect is Effect.ENERGIZE and form.internal
                assert render(form, {"x": 1, "state": True}) == "OUTPut1 ON"
                assert render(form, {"x": 1, "state": False}) == "OUTPut1 OFF"
            elif wire == "TRACe:COPY":
                assert form.effect is Effect.DESTRUCTIVE
            else:
                assert form.effect is Effect.CONFIGURE
                if wire not in INTERNAL:
                    assert "<unit>_configure" in form.refuse_when["output_live"]
            if wire in {
                "SOURce1:VOLTage",
                "SOURce1:VOLTage:HIGH",
                "SOURce1:VOLTage:LOW",
                "SOURce1:VOLTage:OFFSet",
            }:
                [level] = form.args
                assert level.safety and level.type is ArgType.NUMBER
        if form := entry.query:
            clears = header(entry, form) in {"*ESR?", "SYSTem:ERRor?"}
            assert form.effect is (Effect.CONFIGURE if clears else Effect.PASSIVE)

    for text, wire in [
        ("OUTP1:IMP 1000", "OUTPut1:IMPedance 1000"),
        ("OUTP:IMP INF", "OUTPut:IMPedance INFINITY"),
        ("SOUR1:PHAS 1.5708", "SOURce1:PHASe 1.5708"),
        ("SOUR1:VOLT 0.5", "SOURce1:VOLTage 0.5"),
    ]:
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == wire
    assert parse(catalog, "SOUR1:PHAS 0").form.args[0].unit == "rad"
    for text in ("OUTP1:IMP 0", "OUTP1:IMP 10001", "SOUR1:PHAS 90DEG", "SOUR1:VOLT 5V"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)


def test_pm_maximum_round_trips(catalog):
    # The physical limit is pi radians (p. 2-57). Use the last six-place
    # decimal inside it, since the renderer rounds before checking bounds.
    form = catalog.entry("pm.deviation").set
    maximum = form.args[0].max
    wire = render(form, {"x": 1, "deviation": maximum})
    assert wire == "SOURce1:PM:DEViation 3.141592"
    assert parse(catalog, wire).args["deviation"] == maximum
    assert maximum <= math.pi < maximum + 0.000001
    with pytest.raises(CommandRefused, match="above the maximum, 3.141592 rad"):
        parse(catalog, "SOUR1:PM:DEV 3.141593")


def test_trigger_timer_preserves_fractional_microseconds(catalog):
    parsed = parse(catalog, "TRIG:TIM 0.00000125")
    wire = render(parsed.form, parsed.args)
    assert float(wire.split()[1]) == 1.25e-6
    assert parse(catalog, wire).args == {"seconds": 1.25e-6}


def test_infinite_burst_uses_the_default_channel(catalog):
    for value in ("INF", "INFINITY"):
        parsed = parse(catalog, f"SOUR:BURS:NCYC {value}")
        assert render(parsed.form, parsed.args) == "SOURce:BURSt:NCYCles INFINITY"
        assert parsed.form.effect is Effect.CONFIGURE
        check_form("command_set", catalog, parsed)
        assert refusal(parsed, {"output_live": False}) is None
        assert refusal(parsed, {"output_live": True})
        assert refusal(parsed, {"output_live": None})

    for count in (1, 1000000):
        parsed = parse(catalog, f"SOUR1:BURS:NCYC {count}")
        assert render(parsed.form, parsed.args) == f"SOURce1:BURSt:NCYCles {count}"
    for text in ("SOUR1:BURS:NCYC 0", "SOUR1:BURS:NCYC 1000001", "SOUR:BURS:NCYC?"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)


async def search(catalog, query):
    driver = SimpleNamespace(index_path=lambda: CATALOGS / "tek_afg.index.json")
    state = SimpleNamespace(profile=None)
    app = SimpleNamespace(
        config=SimpleNamespace(units={"gen"}),
        workers={"gen": SimpleNamespace(state=state, unconfirmed=False)},
        catalogs={"gen": catalog},
        drivers={"gen": driver},
        disk_read_limiter=None,
    )
    args = SearchArgs(instrument="gen", query=query)
    return await _command_search(SimpleNamespace(app=app), args)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query,primary,alternate",
    [
        ("impedance", "output.impedance", ("OUTPut:IMPedance INFinity", "internal")),
        (
            "pm deviation",
            "pm.deviation",
            ("SOURce1:PM:DEViation:DCYCle?", "never sent"),
        ),
        (
            "burst cycles",
            "burst.cycles",
            ("SOURce:BURSt:NCYCles INFinity", "output off"),
        ),
    ],
)
async def test_search_shows_alternate_spellings(catalog, query, primary, alternate):
    # Search joins one catalog entry to each printed heading. Keep the
    # verified query visible and explain the other spelling in the same hit.
    result = await search(catalog, query)
    entry = catalog.entry(primary)
    [hit] = [hit for hit in result.hits if hit.header == entry.header]
    assert hit.pattern == entry.pattern
    assert {entry.set.wire, entry.query.wire} <= {form.wire for form in hit.forms}
    for detail in alternate:
        assert detail in hit.description


@pytest.mark.anyio
async def test_refused_and_internal_forms_carry_their_reasons(catalog):
    internal = {}
    refused = set()
    for entry in catalog.entries:
        for form in (entry.set, entry.query):
            if form is None:
                continue
            wire = header(entry, form)
            if form.internal:
                internal[wire] = for_unit(form.internal, "afg")
            if form.refused or entry.refused:
                refused.add(wire)
    assert refused == FORBIDDEN_SETS
    for text in FORBIDDEN_SETS | REFUSED_QUERIES:
        with pytest.raises(CommandRefused, match="never sent") as exc:
            parse(catalog, text)
        assert exc.value.catalog
    assert internal.keys() == INTERNAL.keys()
    for wire, tools in INTERNAL.items():
        for tool in tools:
            assert f"afg_{tool}" in internal[wire]
    for state in ("ON", "OFF"):
        with pytest.raises(ToolError, match="afg_output_on.*afg_output_off"):
            check_form("command_set", catalog, parse(catalog, f"OUTP1 {state}"), "afg")
    result = await search(catalog, "trace data")
    [hit] = [hit for hit in result.hits if hit.header == "TRACe|DATA[:DATA]"]
    [upload] = hit.forms
    assert (upload.wire, upload.status, upload.tool) == ("TRACe:DATA", "internal", None)
    assert "gen_arb_load" in upload.reason
    with pytest.raises(ToolError, match="gen_arb_load"):
        check_form("command_set", catalog, parse(catalog, "TRAC:DATA EMEM"), "gen")


def test_verified_queries_match_the_bench_list(catalog):
    assert catalog.queries_require_verification
    rendered = set()
    for entry in catalog.entries:
        form = entry.query
        if not form:
            continue
        assert form.reply is ReplyKind.LINE
        assert form.verified_on_bench == "2026-12-13 fw 1.1.9"
        wire = header(entry, form)
        inputs = [{key: lo for key, (lo, _) in entry.infixes.items()}]
        if form.args:
            [arg] = form.args
            assert not arg.optional
            if wire == "TRACe:LOCK?":
                assert arg.type is ArgType.ENUM
                values = arg.values
            else:
                assert wire in {"MEMory:STATe:LOCK?", "MEMory:STATe:VALid?"}
                assert arg.type is ArgType.INT and (arg.min, arg.max) == (1, 4)
                values = range(1, 5)
            inputs = [inputs[0] | {arg.name: value} for value in values]
        for args in inputs:
            text = render(form, args)
            parsed = parse(catalog, text)
            assert parsed.form is form and render(form, parsed.args) == text
            rendered.add(text)
    assert rendered == VERIFIED


def test_notes_fit_and_use_the_unit_placeholder(catalog):
    assert 0 < len(catalog.notes) <= 300
    assert "<unit>_configure" in catalog.notes
    assert "Trigger Out" in catalog.notes and "3.5 V" in catalog.notes
    assert "afg_" not in (CATALOGS / "tek_afg.json").read_text()
