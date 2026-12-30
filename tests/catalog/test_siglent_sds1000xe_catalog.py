"""The catalog of Siglent's SDS1000X-E scopes. Siglent's older programming guide, EN02E, is the
only source of its commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.transports.base import ReplyKind

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# What a direct command may ask, with its page. {n} is a channel.
OPEN = {
    "*IDN?": 21, "CHDR?": 24, "ACQW?": 30, "AVGA?": 32, "MSIZ?": 33, "SAST?": 34,
    "SARA?": 35, "XYDS?": 38, "C{n}:ATTN?": 42, "BWL?": 43, "C{n}:CPL?": 44,
    "C{n}:OFST?": 45, "C{n}:TRA?": 47, "C{n}:UNIT?": 48, "C{n}:VDIV?": 49,
    "C{n}:INVS?": 50, "HSMD?": 90, "TDIV?": 173, "TRDL?": 174, "C{n}:TRCP?": 184,
    "C{n}:TRLV?": 185, "TRMD?": 187, "TRSE?": 190, "C{n}:TRSL?": 194,
}  # fmt: skip
# What only the driver asks: the page, the reply and the most that it can be. A recording has
# up to 1,250,000 points with some words around them, and the screen 800 x 480 points.
ASKED = {
    "C{n}:WF? DAT2": (247, ReplyKind.BINARY, 1_250_000 + 100),
    "WFSU?": (255, ReplyKind.LINE, 65536),
    "SCDP": (143, ReplyKind.BINARY, 2_000_000),
}
# What only the driver sets: the page, what goes out and what doesn't.
SETS = {
    "STOP": (29, "", "1"),
    "ACQW": (30, "SAMPLING PEAK_DETECT HIGH_RES", "AVERAGE AVERAGE,16"),
    "MSIZ": (33, "3.5K 35K 350K 3.5M 7K 70K 700K 7M 14K 140K 1.4M 14M", "10K 14000"),
    "C{n}:ATTN": (42, "0.1 10 10000", "0.09 10001"),
    "BWL": (43, "C1,ON C4,OFF", "C5,ON ON"),
    "C{n}:CPL": (44, "D1M A1M GND", "D50 A50"),  # they have no 50 ohms
    "C{n}:OFST": (45, "-3.800000E+00", "1V"),
    "C{n}:TRA": (47, "ON OFF", "2"),
    "C{n}:VDIV": (49, "5.000000E-04", "50mV"),
    "TDIV": (173, "1.000000E-09S 1.000000E+02S", "1E-3 9E-10S 101S 1US"),
    "TRDL": (174, "-4.800000E-06S", "1E-6 1US"),
    "C{n}:TRLV": (185, "5.200000E-02", "52mV"),
    "TRMD": (187, "AUTO NORM SINGLE", "STOP"),
    "TRSE": (
        190,
        "EDGE,SR,C1 EDGE,SR,LINE,HT,OFF EDGE,SR,C4,HT,TI,HV,8.000000E-08",
        "GLIT,SR,C1 EDGE,SR,C1,HT,TI,HV,1.43US EDGE,SR,C1,HT,TI,HV,7E-8",
    ),
    "C{n}:TRSL": (194, "POS NEG WINDOW", "RISING"),
    "WFSU": (255, "SP,0,NP,0,FP,0", "SP,0,NP,-1,FP,0"),
}
# Who sends one of these is told why not, or what does the job.
CLOSED = {
    "C1:OUTP ON": "lets power out", "C1:OUTPUT ON": "lets power out",
    "C1:OUTP?": "lets power out", "C1:BSWV WVTP,DC": "lets power out",
    "C1:ARWV INDEX,2": "lets power out", "VOLTPRT OFF": "lets power out",
    "WGEN OUTP,ON": "lets power out", "PFEN ON": "pulses the connector",
    "PFOP ON": "pulses the connector", "*RST": "scope_configure",
    "ASET": "scope_configure", "ARM": "scope_arm", "*OPC?": "holds the link",
    "SANU?": "doesn't answer it", "PNSU?": "spoiled", "*SAV 1": "writes or loads",
    "*RCL 1": "writes or loads", "CONET 10,0,0,1": "network", "CHDR OFF": "it stays",
    "HSMD ON": "stops the scope", "*CAL?": "calibration",
    "TRMD SINGLE": "scope_capture or scope_arm", "STOP": "scope_configure",
    "SCDP": "scope_screenshot", "C1:WF? DAT2": "scope_capture",
}  # fmt: skip


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "siglent_sds1000xe.json")


def channels(text: str) -> list[str]:
    return list(dict.fromkeys(text.format(n=n) for n in range(1, 5)))


def test_each_command_is_cited_on_its_page_and_only_queries_are_open(catalog):
    index = load_index(CATALOGS / "siglent_sds1000xe.index.json")
    printed = {e.header: (e.page, e.group) for e in index}
    cited, internal = {}, set()
    for entry in catalog.entries:
        assert (entry.page, entry.group) == printed[entry.header]
        for kind in ("set", "query"):
            if (form := getattr(entry, kind)) is None:
                continue
            closed = form.internal or form.refused or entry.refused
            assert closed or kind == "query", form.wire
            # Nothing here energizes: the generator's commands are refused.
            passive = Effect.PASSIVE if kind == "query" else Effect.CONFIGURE
            assert form.effect is passive and not form.verified_on_bench
            for text, page in form.manual_by_profile.get("sds1000xe", {}).items():
                assert page == f"SDS PG EN02E p. {entry.page}", text
                cited[text] = int(entry.page)
                internal |= {text} if form.internal else set()
    closed = {t: p for text, (p, *_) in (ASKED | SETS).items() for t in channels(text)}
    assert internal == closed.keys()
    assert cited == closed | {t: p for text, p in OPEN.items() for t in channels(text)}


def test_only_the_guides_values_go_out_and_the_rest_says_why_not(catalog):
    def sent(text):
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == text
        assert catalog.unverified(parsed.form, text, "sds1000xe", manual=True) is None
        return parsed.form

    for text, (_, reply, size) in ASKED.items():
        for each in channels(text):
            form = sent(each)
            assert (form.reply, form.max_bytes) == (reply, size), each
            assert form.deadline_s >= (2 if reply is ReplyKind.LINE else 10), each
    for wire, (_, values, wrong) in SETS.items():
        for header in channels(wire):
            for value in values.split() or [""]:
                sent(f"{header} {value}".rstrip())
            for value in wrong.split():
                with pytest.raises(CommandRefused):
                    parse(catalog, f"{header} {value}")
    for text, why in CLOSED.items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
