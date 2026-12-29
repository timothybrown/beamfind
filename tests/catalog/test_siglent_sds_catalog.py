"""The catalog of Siglent's SDS scopes. Siglent's SDS Series Programming Guide, EN11H, is the only
source of its commands, so each one that can be sent names its page there. Other editions
have other pages."""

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
    "*IDN?": 37,
    ":FORMat:DATA?": 41,
    ":ACQuire:MMANagement?": 45,
    ":ACQuire:MODE?": 46,
    ":ACQuire:MDEPth?": 47,
    ":ACQuire:POINts?": 50,
    ":ACQuire:RESolution?": 51,
    ":ACQuire:SEQuence?": 52,
    ":ACQuire:SRATe?": 54,
    ":ACQuire:TYPE?": 55,
    ":CHANnel{n}:BWLimit?": 85,
    ":CHANnel{n}:COUPling?": 86,
    ":CHANnel{n}:IMPedance?": 87,
    ":CHANnel{n}:INVert?": 88,
    ":CHANnel{n}:OFFSet?": 91,
    ":CHANnel{n}:PROBe?": 92,
    ":CHANnel{n}:SCALe?": 93,
    ":CHANnel{n}:SWITch?": 95,
    ":CHANnel{n}:UNIT?": 96,
    ":HISTORy?": 442,
    ":SYSTem:REMote?": 681,
    ":TIMebase:DELay?": 687,
    ":TIMebase:REFerence?": 688,
    ":TIMebase:REFerence:POSition?": 689,
    ":TIMebase:SCALe?": 690,
    ":TIMebase:WINDow?": 691,
    ":TRIGger:MODE?": 731,
    ":TRIGger:STATus?": 733,
    ":TRIGger:TYPE?": 734,
    ":TRIGger:EDGE:COUPling?": 736,
    ":TRIGger:EDGE:HLDTime?": 738,
    ":TRIGger:EDGE:HOLDoff?": 740,
    ":TRIGger:EDGE:LEVel?": 743,
    ":TRIGger:EDGE:NREJect?": 744,
    ":TRIGger:EDGE:SLOPe?": 745,
    ":TRIGger:EDGE:SOURce?": 746,
}
# The series, by their profiles, and the commands that only some of them have.
ALL = {"sds800xhd", "sds1000xhd", "sds2000xhd", "sds2000xplus"}
SOME = {
    "channel.impedance": ALL - {"sds800xhd"},
    "acquire.resolution": {"sds2000xplus"},
}
LINE = (ReplyKind.LINE, 65536)
# What only the driver asks: the page, the kind of reply and how long it can be. The
# points have up to 11 bytes in front and two line feeds behind (pp. 1034, 1035). The
# screen has 1024 x 600 points, which are 2.5 MB at four bytes each.
ASKED = {
    ":PRINt? PNG": (40, ReplyKind.BINARY, 4000000),
    ":WAVeform:BYTeorder?": (1024, *LINE),
    ":WAVeform:SOURce?": (1025, *LINE),
    ":WAVeform:STARt?": (1026, *LINE),
    ":WAVeform:INTerval?": (1027, *LINE),
    ":WAVeform:POINt?": (1028, *LINE),
    ":WAVeform:MAXPoint?": (1029, *LINE),
    ":WAVeform:WIDTh?": (1030, *LINE),
    ":WAVeform:PREamble?": (1031, ReplyKind.BINARY, 65536),
    ":WAVeform:DATA?": (1034, ReplyKind.BINARY, 11 + 2 * 1250000 + 2),
    ":WAVeform:SEQuence?": (1041, *LINE),
}
# What only the driver sets: the page, the values that go out (for a number, its limits)
# and the next ones that don't.
SETS = {
    ":FORMat:DATA": (41, "SINGLE DOUBLE CUSTOM,1 CUSTOM,64", "CUSTOM,0 CUSTOM,65"),
    ":ACQuire:MMANagement": (45, "AUTO FSRATE FMDEPTH", "MAX"),
    ":ACQuire:MODE": (46, "YT", "XY ROLL"),
    ":ACQuire:MDEPth": (47, "10K 20K 100K 1M 10M 25M 100M 200M", "5K 10000"),
    ":ACQuire:SEQuence": (52, "OFF", "ON"),
    ":ACQuire:SRATe": (54, "1.000000E+09", "1GSA MAX"),
    ":ACQuire:TYPE": (55, "NORMAL PEAK", "AVERAGE AVERAGE,16 ERES"),
    ":CHANnel{n}:BWLimit": (85, "FULL 20M 200M", "ON 20 20MHZ"),
    ":CHANnel{n}:COUPling": (86, "DC AC GND", "ON"),
    ":CHANnel{n}:IMPedance": (87, "ONEMEG FIFTY", "50 1M"),
    ":CHANnel{n}:INVert": (88, "ON OFF", "2"),
    ":CHANnel{n}:OFFSet": (91, "-3.800000E+00", "1V MAX"),
    ":CHANnel{n}:PROBe": (
        92,
        "VALUE,1.000000E-06 VALUE,1.000000E+06",
        "DEFAULT VALUE 10 VALUE,9E-7 VALUE,1.1E6",
    ),
    ":CHANnel{n}:SCALe": (93, "5.000000E-02", "1V MAX"),
    ":CHANnel{n}:SWITch": (95, "ON OFF", "2"),
    ":CHANnel{n}:UNIT": (96, "V A", "W"),
    ":HISTORy": (442, "OFF", "ON"),
    ":SYSTem:REMote": (681, "OFF", "ON 1"),
    ":TIMebase:DELay": (687, "-5.000000E+06 5.000000E+03", "-5000001 5001"),
    ":TIMebase:REFerence:POSition": (689, "0 100", "-1 101"),
    ":TIMebase:SCALe": (690, "2.000000E-10 1.000000E+03", "1.9E-10 1001"),
    ":TIMebase:WINDow": (691, "OFF", "ON"),
    ":TRIGger:MODE": (731, "SINGLE NORMAL AUTO FTRIG", "FORCE"),
    ":TRIGger:RUN": (732, "", "1"),
    ":TRIGger:STOP": (733, "", "1"),
    ":TRIGger:TYPE": (734, "EDGE", "PULSE"),
    ":TRIGger:EDGE:HLDTime": (738, "8.000000E-09 3.000000E+01", "7.9E-9 30.1"),
    ":TRIGger:EDGE:HOLDoff": (740, "OFF TIME", "EVENTS"),
    ":TRIGger:EDGE:LEVel": (743, "-5.000000E-01", "1V MAX"),
    ":TRIGger:EDGE:SLOPe": (745, "RISING FALLING ALTERNATE", "BOTH"),
    ":TRIGger:EDGE:SOURce": (746, "C1 C2 C3 C4 EX EX5 LINE", "C5 D0 F1"),
    ":WAVeform:ACCelerate": (1023, "OFF", "ON"),
    ":WAVeform:BYTeorder": (1024, "LSB MSB", "0"),
    ":WAVeform:SOURce": (1025, "C1 C2 C3 C4", "C5 D0 F1"),
    ":WAVeform:STARt": (1026, "0 99999999", "-1 100000000"),
    ":WAVeform:INTerval": (1027, "1", "0 2"),
    ":WAVeform:POINt": (1028, "0 1250000", "-1 1250001"),
    ":WAVeform:WIDTh": (1030, "BYTE WORD", "LONG"),
}
# Groups of the guide that are refused as a whole, as sets and as questions, and a part of
# the reason. The generator's own names are among REFUSED: they have a channel in front.
REFUSED_GROUPS = {
    "BODE Commands": "generator",
    "DECode Commands": "decoder without its licence",
    "CURSor Commands": "cursors are off",
    "MEMory Commands": "memory waveform is off",
    "MTEst Commands": "Auxiliary Out",
    "RECall Commands": "deletes the files|<unit>_configure",
    "SAVE Commands": "writes files",
}
REFUSED = {
    "C1:OUTP ON": "lets power out",
    "C1:OUTPUT ON": "lets power out",
    "C1:OUTP?": "lets power out",
    "OUTP ON": "lets power out",
    "C1:BSWV WVTP,DC": "lets power out",
    "C1:BSWV?": "lets power out",
    "C1:ARWV INDEX,2": "lets power out",
    "C1:ARBWAVE INDEX,2": "lets power out",
    "C1:SYNC ON": "lets power out",
    "STL?": "lets power out",
    "VOLTPRT OFF": "lets power out",
    ":TRIG:EDGE:IMP FIFT": "external trigger",
    ":TRIG:EDGE:IMP?": "external trigger",
    "*RST": "scope_configure",
    "*OPC?": "waits for a trigger",
    ":AUT": "scope_configure",
    ":TPPA:AUT": "scope_configure",
    ":DISP:CLE": "looking at",
    ":ACQ:CSW": "looking at",
    ":REFA:DATA SAVE,C1": "overwrite",
    ":REFD:DATA SAVE,C1": "overwrite",
    ":TRIG:ACT:OPER ON": "writes files",
    ":TRIG:ACT:SAVE:IMAG ON": "writes files",
    ":EYE:MTES:OPER ON": "Auxiliary Out",
    ":JITT:MTES:OPER ON": "Auxiliary Out",
    ":CHAN1:LAB:TEXT 'A'": "list of labels",
    ":SYST:SELFC": "at the scope",
    ":SYST:REB": "restarts",
    ":SYST:SHUT": "restarts",
    ":SYST:PON OFF": "power comes back",
    ":SYST:COMM:LAN:TYPE DHCP": "network",
    ":SYST:NST:CONN": "network",
    ":SYST:CLOC IN_ON": "10 MHz",
    ":SYST:DATE 20260101": "date and time",
    ":SYST:TIME 101010": "date and time",
    ":SYST:TOUC OFF": "touch screen",
    ":SYST:EDUM MEAS,OFF": "touch screen",
}
# Whoever sends one of these is told what does the job.
INTERNAL = {
    ":TRIG:MODE SING": "scope_capture or scope_arm",
    ":TRIG:MODE FTRIG": "if_no_trigger",
    ":CHAN1:IMP FIFT": "asks for the highest voltage",
    ":TRIG:RUN": "scope_configure",
    ":TRIG:STOP": "scope_configure",
    ":SYST:REM ON": "only to release the lock",
    ":PRIN? PNG": "scope_screenshot",
    ":WAV:DATA?": "scope_capture",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "siglent_sds.json")


@pytest.fixture(scope="module")
def index():
    return load_index(CATALOGS / "siglent_sds.index.json")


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
        series = SOME.get(entry.id, ALL) if sent else set()
        assert form.manual_by_profile.keys() == series
        for text, page in form.manual_by_profile.get("sds2000xplus", {}).items():
            assert page == f"SDS PG EN11H p. {entry.page}", text
            cited[text] = int(entry.page)
            if form.internal:
                internal.add(text)
        # Nothing here energizes: the generator's commands are refused.
        effect = Effect.PASSIVE if kind == "query" else Effect.CONFIGURE
        assert form.effect is effect, form.wire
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
        assert (
            catalog.unverified(parsed.form, text, "sds2000xplus", manual=True) is None
        )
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


def test_no_direct_command_changes_the_scope(catalog, index):
    for group, why in REFUSED_GROUPS.items():
        headers = [e.header for e in index if e.group == group]
        assert headers, group
        for header, end in itertools.product(headers, ("", "?")):
            long = re.sub("<[a-z]>", "1", header)
            for text in (long, re.sub("[a-z]", "", long)):
                with pytest.raises(CommandRefused, match=why) as refused:
                    parse(catalog, text + end)
                assert refused.value.catalog, text
    for text, why in (REFUSED | INTERNAL).items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
    for _, kind, form in forms(catalog):
        assert kind == "query" or form.internal or form.refused, form.wire
