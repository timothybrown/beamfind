"""The DHO800's and DHO900's catalog. Rigol's DHO800/DHO900 Programming Guide,
PGA39106-1110, is the only source of its commands, so each one that can be sent names its
page there. The older edition has other pages."""

import itertools
import re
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
    "*IDN?": 126,
    ":ACQuire:AVERages?": 19,
    ":ACQuire:MDEPth?": 20,
    ":ACQuire:TYPE?": 21,
    ":ACQuire:SRATe?": 22,
    ":CHANnel{n}:BWLimit?": 71,
    ":CHANnel{n}:COUPling?": 72,
    ":CHANnel{n}:DISPlay?": 72,
    ":CHANnel{n}:INVert?": 73,
    ":CHANnel{n}:OFFSet?": 74,
    ":CHANnel{n}:SCALe?": 75,
    ":CHANnel{n}:PROBe?": 76,
    ":CHANnel{n}:UNITs?": 78,
    ":CHANnel{n}:VERNier?": 79,
    ":SYSTem:LOCKed?": 271,
    ":TIMebase:DELay:ENABle?": 289,
    ":TIMebase:MAIN:OFFSet?": 291,
    ":TIMebase:MAIN:SCALe?": 292,
    ":TIMebase:MODE?": 293,
    ":TIMebase:ROLL?": 296,
    ":TIMebase:XY:ENABle?": 297,
    ":TRIGger:MODE?": 300,
    ":TRIGger:COUPling?": 301,
    ":TRIGger:STATus?": 302,
    ":TRIGger:SWEep?": 302,
    ":TRIGger:HOLDoff?": 303,
    ":TRIGger:NREJect?": 304,
    ":TRIGger:POSition?": 304,
    ":TRIGger:EDGE:SOURce?": 305,
    ":TRIGger:EDGE:SLOPe?": 306,
    ":TRIGger:EDGE:LEVel?": 306,
}
LINE = (ReplyKind.LINE, 256)
# What only the driver asks: the page, the kind of reply and how long it can be. The
# points are the screen's 1000 at two bytes, with 11 bytes in front (p. 403) and a line
# feed behind. The memory has more, so there is no room for it. The screen has 1024 x 600
# points, which are 2.5 MB at four bytes each.
ASKED = {
    ":SYSTem:ERRor?": (268, *LINE),
    ":SOURce:OUTPut:STATe?": (275, *LINE),
    ":BODeplot:RUNStop?": (65, *LINE),
    ":DISPlay:DATA? PNG": (112, ReplyKind.BLOCK, 4000000),
    ":WAVeform:SOURce?": (404, *LINE),
    ":WAVeform:MODE?": (405, *LINE),
    ":WAVeform:FORMat?": (406, *LINE),
    ":WAVeform:POINts?": (406, *LINE),
    ":WAVeform:DATA?": (407, ReplyKind.BLOCK, 11 + 2 * 1000 + 1),
    ":WAVeform:XINCrement?": (408, *LINE),
    ":WAVeform:XORigin?": (408, *LINE),
    ":WAVeform:XREFerence?": (409, *LINE),
    ":WAVeform:YINCrement?": (410, *LINE),
    ":WAVeform:YORigin?": (410, *LINE),
    ":WAVeform:YREFerence?": (411, *LINE),
    ":WAVeform:STARt?": (411, *LINE),
    ":WAVeform:STOP?": (412, *LINE),
    ":WAVeform:PREamble?": (413, *LINE),
}
CHANNELS = "CHANNEL1 CHANNEL2 CHANNEL3 CHANNEL4"
# What only the driver sets: the page, the values that go out (for a number, its limits)
# and the next ones that don't.
SETS = {
    ":RUN": (11, "", "1"),
    ":STOP": (12, "", "1"),
    ":SINGle": (13, "", "1"),
    ":TFORce": (13, "", "1"),
    ":ACQuire:MDEPth": (20, "AUTO 1000 10000 100000 1M 5M 10M 25M 50M", "2M 100M"),
    ":ACQuire:TYPE": (21, "NORMAL PEAK", "AVERAGES ULTRA HRESOLUTION"),
    ":CHANnel{n}:BWLimit": (71, "20M OFF", "20 20MHZ ON"),
    ":CHANnel{n}:COUPling": (72, "AC DC GND", "ON"),
    ":CHANnel{n}:DISPlay": (72, "ON OFF", "2"),
    ":CHANnel{n}:OFFSet": (74, "-5.000000E+06 5.000000E+06", "-5000001 5000001"),
    ":CHANnel{n}:SCALe": (75, "2.000000E-07 5.000000E+05", "1.9E-7 500001 1V"),
    ":CHANnel{n}:PROBe": (76, "0.001 50000", "0.0009 50001"),
    ":CHANnel{n}:VERNier": (79, "ON OFF", "2"),
    ":SYSTem:LOCKed": (271, "OFF", "ON 1"),
    ":SOURce:OUTPut:STATe": (275, "OFF", "ON 1"),
    ":BODeplot:RUNStop": (65, "OFF", "ON 1"),
    ":TIMebase:MAIN:OFFSet": (291, "-2.000000E-04", "1S MAX"),
    ":TIMebase:MAIN:SCALe": (292, "5.000000E-09 5.000000E+02", "1S MAX"),
    ":TIMebase:MODE": (293, "MAIN", "XY ROLL"),
    ":TIMebase:ROLL": (296, "0 1", "OFF ON 2"),
    ":TRIGger:MODE": (300, "EDGE", "PULSE"),
    ":TRIGger:SWEep": (302, "AUTO NORMAL", "SINGLE SING"),
    ":TRIGger:HOLDoff": (303, "8.000000E-09 1.000000E+01", "7.9E-9 10.1"),
    ":TRIGger:EDGE:SOURce": (305, f"{CHANNELS} EXT", "D0 CHAN5 AC"),
    ":TRIGger:EDGE:SLOPe": (306, "POSITIVE NEGATIVE RFALL", "RISE"),
    ":TRIGger:EDGE:LEVel": (306, "-7.250000E+06 7.250000E+06", "-7250001 7250001"),
    ":WAVeform:SOURce": (404, CHANNELS, "D0 MATH1"),
    ":WAVeform:MODE": (405, "NORMAL", "RAW MAXIMUM"),
    ":WAVeform:FORMat": (406, "WORD", "BYTE ASCII"),
    ":WAVeform:POINts": (406, "1 1000", "0 1001"),
    ":WAVeform:STARt": (411, "1 1000", "0 1001"),
    ":WAVeform:STOP": (412, "1 1000", "0 1001"),
}
SWITCHES = (":SOURce:OUTPut:STATe", ":BODeplot:RUNStop")  # what drives the generator
# Groups of the guide that are refused as a whole, as sets and as questions, and a part of
# the reason.
REFUSED_GROUPS = {
    ":SOURce Commands": "generator, which lets power out",
    ":BODeplot Commands": "generator sweep, which lets power out",
    ":MEASure Commands": "stopped every answer",
    ":MASK Commands": "AUX OUT",
    ":RECord Commands": "waveform recording",
    ":NAVigate Commands": "looking at",
    ":SAVE Commands": "can overwrite|replaces the settings",
    ":LAN Commands": "off the network",
    ":AUToset Commands": "all at once|AUTO key",
}
REFUSED = {
    "*RST": "scope_configure",
    ":SYST:RES": "scope_configure",
    ":SYST:SET #15ABCDE": "scope_configure",
    ":SYST:SET?": "scope_status",
    ":SYST:AUT OFF": "AUTO key",
    ":SYST:AOUT PFA": "AUX OUT",
    ":SYST:PON LAT": "power comes back",
    ":SYST:PST OPEN": "power comes back",
    ":CLE": "looking at",
    ":DISP:CLE": "looking at",
    ":TIM:HOTK SING": "scope_capture or scope_arm",
    ":CHAN1:TCAL 1E-8": "in time",
    "*TST?": "self-test",
    "*OPC?": "always answers 0",
    "*SAV 1": "can overwrite",
    "*RCL": "stored ones",
    ":BUS1:EEXP C:/a.csv": "can overwrite",
    ":REF:SAVE 1": "overwrite",
    ":QUIC:OPER SWAV": "key",
    ":ACQ:AVER 16": "panel",
    ":CHAN1:UNIT AMP": "panel",
    ":CHAN1:INV ON": "panel",
    ":TIM:DEL:ENAB ON": "panel",
    ":TIM:XY:ENAB ON": "panel",
    ":TRIG:COUP AC": "panel",
    ":TRIG:NREJ ON": "panel",
}
# Whoever sends one of these is told what does the job.
INTERNAL = {
    ":SING": "scope_capture or scope_arm",
    ":TRIG:SWE SING": "scope_configure",
    ":RUN": "scope_configure",
    ":STOP": "scope_configure",
    ":TFOR": "if_no_trigger",
    ":SYST:LOCK ON": "only to release the lock",
    ":SYST:ERR?": "scope_status",
    ":DISP:DATA? PNG": "scope_screenshot",
    ":WAV:MODE RAW": "scope_capture",
    ":WAV:DATA?": "scope_capture",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "rigol_dho800.json")


@pytest.fixture(scope="module")
def index():
    return load_index(CATALOGS / "rigol_dho800.index.json")


def forms(catalog):
    return [
        (entry, kind, form)
        for entry in catalog.entries
        for kind in ("set", "query")
        if (form := getattr(entry, kind)) is not None
    ]


def channels(text: str) -> list[str]:
    """``text`` for each channel, if it names one."""
    return list(dict.fromkeys(text.format(n=n) for n in range(1, 5)))


def test_each_command_is_cited_on_its_page(catalog, index):
    printed = {e.header: (e.page, e.group) for e in index}
    cited, internal = {}, set()
    for entry, kind, form in forms(catalog):
        assert not form.verified_on_bench and not form.verified_by_profile
        sent = not (entry.refused or form.refused)
        assert form.manual_by_profile.keys() == ({"dho800"} if sent else set())
        for text, page in form.manual_by_profile.get("dho800", {}).items():
            assert page == f"DHO800 PG p. {entry.page}", text
            cited[text] = int(entry.page)
            if form.internal:
                internal.add(text)
        # Nothing here energizes: the generator's commands are refused. Reading an error
        # removes it.
        reads = kind == "query" and form.wire != ":SYSTem:ERRor?"
        assert form.effect is (Effect.PASSIVE if reads else Effect.CONFIGURE), form.wire
    for entry in catalog.entries:
        assert (entry.page, entry.group) == printed[entry.header]
    driver_only = {text: page for text, (page, *_) in ASKED.items()} | {
        t: page for text, (page, *_) in SETS.items() for t in channels(text)
    }
    assert internal == driver_only.keys()
    reads = {t: page for text, page in OPEN.items() for t in channels(text)}
    assert cited == reads | driver_only


def test_only_the_guides_values_go_out_and_each_reply_has_room(catalog):
    def sent(text):
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == text
        assert catalog.unverified(parsed.form, text, "dho800", manual=True) is None
        return parsed.form

    replies = {t: (0, *LINE) for text in OPEN for t in channels(text)} | ASKED
    for text, (_, reply, size) in replies.items():
        form = sent(text)
        assert (form.reply, form.max_bytes) == (reply, size), text
        assert form.deadline_s >= (2 if reply is ReplyKind.LINE else 10), text
    for wire, (_, values, wrong) in SETS.items():
        for header in channels(wire):
            for value in values.split() or [""]:
                sent(f"{header} {value}".rstrip())
            for value in wrong.split():
                with pytest.raises(CommandRefused):
                    parse(catalog, f"{header} {value}")
    for text, n in itertools.product((*OPEN, *SETS), (0, 5)):
        if "{n}" in text:
            with pytest.raises(CommandRefused, match="use 1 to 4"):
                parse(catalog, text.format(n=n))


# The MSO5000's (PGA25105-1110), whose catalog is made from this one.
MSO5000 = {
    "[:SOURce[<n>]] Commands": "generator, which lets power out",
    "[:TRACe[<n>]] Command": "generator, which lets power out",
    ":BODeplot Commands": "generator sweep, which lets power out",
    ":MEASure Commands": "no answer",
    ":MASK Commands": "TRIG OUT",
    ":RECord Commands": "waveform recording",
    ":LAN Commands": "off the network",
    ":LA Commands": "switched off and on",
}
MSO5000_REFUSED = {
    text: REFUSED[text]
    for text in ("*RST", ":SYST:SET?", ":CLE", "*TST?", "*RCL", ":CHAN1:INV ON")
} | {
    ":SYST:KEY:PRES GI": "generator's output",
    ":SYST:OPT:UNIN": "the user's affair",
    ":BUS1:DATA?": "stopped answering",
    ":WAV:FORM WORD": "scope_capture",
    ":DISP:DATA?": "scope_screenshot",
    ":SYST:LOCK ON": "only to release the lock",
}
MSO5000_SWITCHES = (":SOURce1:OUTPut", ":SOURce2:OUTPut:STATe", ":BODeplot:ENABle")


# The MHO900's (PGA461012-1110), which is made from this one, too.
MHO900 = {
    "Function/Arbitrary Waveform Generator Commands": "generator, which lets power out",
    ":BODeplot Commands": "generator sweep, which lets power out",
} | {name: REFUSED_GROUPS[name] for name in (":MASK Commands", ":LAN Commands")}
MHO900_REFUSED = REFUSED | {
    "*RCL": "not catalogued",
    "*SAV 1": "not catalogued",
    ":CHAN1:IMP FIFT": "at the scope's panel",
    ":SYST:OPT:STAT? AFG100": "hung",
}
MHO900_SWITCHES = (":SOURce1:OUTPut:STATe", ":BODeplot:RUNStop")


def plain(header: str) -> str:
    """A printed header with its numbers and without what may be left out."""
    header = header.replace(" ", "").replace("[:SOURce[<n>]]", ":SOURce1")
    header = header.replace("[:TRACe[<n>]]", ":TRACe1").replace("[<n>]", "")
    return re.sub(r"\[:\w+\]", "", header).replace("<n>", "1")


@pytest.mark.parametrize(
    "name,groups,texts,switches",
    [
        ("rigol_dho800", REFUSED_GROUPS, REFUSED | INTERNAL, SWITCHES),
        ("rigol_mho900", MHO900, MHO900_REFUSED, MHO900_SWITCHES),
        ("rigol_mso5000", MSO5000, MSO5000_REFUSED, MSO5000_SWITCHES),
    ],
)
def test_no_direct_command_changes_the_scope(name, groups, texts, switches):
    catalog = load_catalog(CATALOGS / f"{name}.json")
    index = load_index(CATALOGS / f"{name}.index.json")
    for group, why in groups.items():
        headers = [plain(e.header) for e in index if e.group == group]
        assert headers, group
        for header, end in itertools.product(headers, ("", "?")):
            long = header.rstrip("?")
            for text in (long, re.sub("[a-z]", "", long)):
                if long in switches:  # the driver alone asks these, and sends their OFF
                    for value in (" ON", " 1", " OFF", "", "?"):
                        tool = "command_query" if value == "?" else "command_set"
                        with pytest.raises(ToolError):
                            _prepared(tool, catalog, "scope", text + value, None)
                    continue
                with pytest.raises(CommandRefused, match=why) as refused:
                    parse(catalog, text + end)
                assert refused.value.catalog, text
    for text, why in texts.items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
    for _, kind, form in forms(catalog):
        assert kind == "query" or form.internal or form.refused, form.wire
