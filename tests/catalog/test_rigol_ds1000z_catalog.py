"""The DS1000Z's catalog. Rigol's DS1000Z Programming Guide of May 2019 is the only
source of its commands, so each one that can be sent names its page there. The DS1000Z-E's
guide has the same commands on other pages."""

import itertools
import math
import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_ds1000z import Answers, SimRigolDS1000Z
from beamfind.transports.base import ReplyKind
from beamfind.transports.usbtmc import EOM

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
LINE = (ReplyKind.LINE, 256)

# What a direct command may ask, with its page. {n} is a channel.
OPEN = {
    "*IDN?": "2-80",
    ":SYSTem:LOCKed?": "2-151",
    ":ACQuire:MDEPth?": "2-5",
    ":ACQuire:TYPE?": "2-6",
    ":ACQuire:AVERages?": "2-4",
    ":ACQuire:SRATe?": "2-7",
    ":CHANnel{n}:DISPlay?": "2-10",
    ":CHANnel{n}:SCALe?": "2-14",
    ":CHANnel{n}:OFFSet?": "2-11",
    ":CHANnel{n}:COUPling?": "2-10",
    ":CHANnel{n}:PROBe?": "2-14",
    ":CHANnel{n}:BWLimit?": "2-9",
    ":CHANnel{n}:UNITs?": "2-15",
    ":CHANnel{n}:INVert?": "2-11",
    ":CHANnel{n}:VERNier?": "2-15",
    ":TIMebase:SCALe?": "2-162",
    ":TIMebase:OFFSet?": "2-161",
    ":TIMebase:MODE?": "2-162",
    ":TIMebase:DELay:ENABle?": "2-158",
    ":TRIGger:MODE?": "2-163",
    ":TRIGger:SWEep?": "2-164",
    ":TRIGger:HOLDoff?": "2-165",
    ":TRIGger:COUPling?": "2-164",
    ":TRIGger:NREJect?": "2-165",
    ":TRIGger:STATus?": "2-164",
    ":TRIGger:POSition?": "2-166",
    ":TRIGger:EDGe:SOURce?": "2-167",
    ":TRIGger:EDGe:SLOPe?": "2-167",
    ":TRIGger:EDGe:LEVel?": "2-168",
}
# What only the driver asks: the page, the kind of reply and how long it can be. A block
# of points has 11 bytes in front (p. 2-226) and may have a line feed at its end.
ASKED = {
    ":SYSTem:ERRor?": ("2-150", *LINE),
    ":OUTPut1?": ("2-136", *LINE),
    ":OUTPut2?": ("2-136", *LINE),
    ":SYSTem:SETup?": ("2-152", ReplyKind.BLOCK, 65536),
    ":DISPlay:DATA? ON,OFF,PNG": ("2-63", ReplyKind.BLOCK, 2000000),
    ":WAVeform:DATA?": ("2-224", ReplyKind.BLOCK, 11 + 250000 + 1),
    ":WAVeform:SOURce?": ("2-222", *LINE),
    ":WAVeform:MODE?": ("2-223", *LINE),
    ":WAVeform:FORMat?": ("2-223", *LINE),
    ":WAVeform:XINCrement?": ("2-227", *LINE),
    ":WAVeform:XORigin?": ("2-227", *LINE),
    ":WAVeform:XREFerence?": ("2-228", *LINE),
    ":WAVeform:YINCrement?": ("2-228", *LINE),
    ":WAVeform:YORigin?": ("2-228", *LINE),
    ":WAVeform:YREFerence?": ("2-229", *LINE),
    ":WAVeform:STARt?": ("2-229", *LINE),
    ":WAVeform:STOP?": ("2-229", *LINE),
    ":WAVeform:PREamble?": ("2-230", *LINE),
}
SOURCES = "CHANNEL1 CHANNEL2 CHANNEL3 CHANNEL4"
POINTS = "3000 6000 12000 30000 60000 120000 300000 600000 1200000 3000000 6000000"
# What only the driver sets: the page, the values that go out (for a number, its limits)
# and the next ones that don't.
SETS = {
    ":RUN": ("2-2", "", "1"),
    ":STOP": ("2-2", "", "1"),
    ":SINGle": ("2-3", "", "1"),
    ":TFORce": ("2-3", "", "1"),
    ":CLEar": ("2-2", "", "1"),
    ":SYSTem:LOCKed": ("2-151", "OFF", "ON 1"),
    ":OUTPut1": ("2-136", "OFF", "ON 1"),
    ":OUTPut2": ("2-136", "OFF", "ON 1"),
    ":ACQuire:MDEPth": ("2-5", f"AUTO {POINTS} 12000000 24000000", "1000 MAX"),
    ":ACQuire:TYPE": ("2-6", "NORMAL PEAK HRESOLUTION", "AVERAGES"),
    ":CHANnel{n}:DISPlay": ("2-10", "ON OFF", "2"),
    ":CHANnel{n}:SCALe": ("2-14", "0.00001 10000", "0.000009 10001 1V MAX"),
    ":CHANnel{n}:OFFSet": ("2-11", "-100000 100000", "-100001 100001"),
    ":CHANnel{n}:COUPling": ("2-10", "AC DC GND", "ON"),
    ":CHANnel{n}:PROBe": ("2-14", "0.01 1000", "0.009 1001"),
    ":CHANnel{n}:BWLimit": ("2-9", "20M OFF", "20 20MHZ ON"),
    ":CHANnel{n}:VERNier": ("2-15", "ON OFF", "2"),
    ":TIMebase:SCALe": ("2-162", "2.000000E-09 5.000000E+01", "1.9E-9 50.1"),
    ":TIMebase:OFFSet": ("2-161", "-6.000000E+02 5.000000E+02", "-601 501"),
    ":TIMebase:MODE": ("2-162", "MAIN", "XY ROLL"),
    ":TRIGger:MODE": ("2-163", "EDGE", "PULSE"),
    ":TRIGger:SWEep": ("2-164", "AUTO NORMAL", "SINGLE SING"),
    ":TRIGger:HOLDoff": ("2-165", "1.600000E-08 1.000000E+01", "1.5E-8 10.1"),
    ":TRIGger:EDGe:SOURce": ("2-167", f"{SOURCES} AC", "D0 CHAN5"),
    ":TRIGger:EDGe:SLOPe": ("2-167", "POSITIVE NEGATIVE RFALL", "RISE"),
    ":TRIGger:EDGe:LEVel": ("2-168", "-150000 150000", "-150001 150001"),
    ":WAVeform:SOURce": ("2-222", SOURCES, "D0 MATH"),
    ":WAVeform:MODE": ("2-223", "NORMAL RAW", "MAXIMUM"),
    ":WAVeform:FORMat": ("2-223", "BYTE", "WORD ASCII"),
    ":WAVeform:STARt": ("2-229", "1 24000000", "0 24000001"),
    ":WAVeform:STOP": ("2-229", "1 24000000", "0 24000001"),
}
SWITCH = "[:SOURce[<n>]]:OUTPut[<n>][:STATe]"  # the generator's
# Groups of the guide that are refused as a whole, and a part of the reason.
REFUSED_GROUPS = {
    "[:SOURce[<n>]] Commands": "generator, which lets power out",
    "[:TRACe[<n>]] Commands": "generator, which lets power out",
    ":FUNCtion Commands": "waveform recording",
    ":MASK Commands": "Trigger Out",
    ":CALibrate Commands": "every input disconnected",
}
REFUSED = {
    "*RST": "scope_configure",
    ":SYST:SET #15ABCDE": "scope_configure",
    ":AUT": "scope_configure",
    ":DISP:CLE": "looking at",
    ":SYST:AUT OFF": "AUTO key",
    ":SYST:OPT:INST ABC": "options",
    ":SYST:OPT:UNINST": "options",
    ":ACQ:AVER 16": "panel",
    ":CHAN1:UNIT AMP": "panel",
    ":CHAN1:INV ON": "panel",
    ":TIM:DEL:ENAB ON": "panel",
    ":TRIG:COUP AC": "panel",
    ":TRIG:NREJ ON": "panel",
}
# Whoever sends one of these is told what does the job.
INTERNAL = {
    ":SING": "scope_capture or scope_arm",
    ":TRIG:SWE SING": "scope_configure",
    ":RUN": "scope_configure",
    ":STOP": "scope_configure",
    ":TFOR": "scope_capture",
    ":CLE": "looking at",
    ":SYST:LOCK ON": "only to release the lock",
    ":SYST:ERR?": "scope_status",
    ":DISP:DATA?": "scope_screenshot",
    ":WAV:DATA?": "scope_capture",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "rigol_ds1000z.json")


@pytest.fixture(scope="module")
def index():
    return load_index(CATALOGS / "rigol_ds1000z.index.json")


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


def spellings(header: str) -> set[str]:
    """What a heading of the guide allows: long and short words and both mixed, each
    optional part in or out, and with either number of a generator, one that none has,
    or no number."""
    part = re.search(r"\[([^\[\]]*)\]", header)
    if part is None:
        words = [(word, re.sub("[a-z]", "", word)) for word in header.split(":")]
        return {
            ":".join(both[pick(i)] for i, both in enumerate(words))
            for pick in (lambda i: 0, lambda i: 1, lambda i: i % 2, lambda i: 1 - i % 2)
        }
    choices = ("", "1", "2", "9") if part[1] == "<n>" else ("", part[1])
    return {
        text
        for choice in choices
        for text in spellings(header[: part.start()] + choice + header[part.end() :])
    }


def test_each_command_is_cited_on_its_page(catalog, index):
    printed = {e.header: (e.page, e.group) for e in index}
    cited, internal = {}, set()
    for entry, kind, form in forms(catalog):
        assert not form.verified_on_bench and not form.verified_by_profile
        sent = not (entry.refused or form.refused)
        assert form.manual_by_profile.keys() - {"ds1000ze"} == (
            {"ds1000z"} if sent else set()
        )
        for text, page in form.manual_by_profile.get("ds1000z", {}).items():
            assert page == f"DS1000Z PG p. {entry.page}", text
            cited[text] = entry.page
            if form.internal:
                internal.add(text)
    for entry in catalog.entries:
        assert (entry.page, entry.group) == printed[entry.header]
    reads = {t: page for text, page in OPEN.items() for t in channels(text)}
    driver_only = {text: page for text, (page, *_) in ASKED.items()} | {
        t: page for text, (page, *_) in SETS.items() for t in channels(text)
    }
    assert cited == reads | driver_only
    assert internal == driver_only.keys()
    # Its two channels, no generator, and no question for its errors.
    also = {
        text: page
        for _, _, form in forms(catalog)
        for text, page in form.manual_by_profile.get("ds1000ze", {}).items()
    }
    lacks = r":CHANnel[34]:.*|:OUTPut.*|:SYSTem:(ERRor|SETup)\?"
    assert also.keys() == {text for text in cited if not re.fullmatch(lacks, text)}
    page = r"DS1000Z-E PG p\. 2-\d+"
    assert all(re.fullmatch(page, cite) for cite in also.values())


def test_only_the_guides_values_go_out_and_each_reply_has_room(catalog):
    clock = FakeClock()
    whole = Answers(cut_after=math.inf)  # the driver's link has the limit
    sim = SimRigolDS1000Z("DS1104Z-S Plus", clock=clock.monotonic, answers=whole)
    port = SimKernelPort(sim, clock.monotonic, clock.sleep)
    for setting in ("ACQ:MDEP 12000", "TRIG:SWE NORM", "TFOR"):
        port.write(f":{setting}\n".encode())  # a record to read
        clock.sleep(1)
    port.write(b":STOP\n")

    def sent(text):
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == text
        assert catalog.unverified(parsed.form, text, "ds1000z", manual=True) is None
        # The simulated scope knows it, though not every value fits its other settings.
        port.write(b":WAV:SOUR CHAN1\n:TRIG:EDG:SOUR CHAN1\n")
        sim.errors.clear()
        port.write(text.encode() + b"\n")
        unfit = -224 if "MDEPth" in text else -222
        assert sim.errors in ([], [unfit]), text
        if "?" in text:
            reply = port.read(parsed.form.max_bytes)
            assert port.transfer_attributes() == EOM, text
            block = parsed.form.reply is ReplyKind.BLOCK
            assert reply.startswith(b"#") if block else reply.endswith(b"\n"), text
        return parsed.form

    replies = {t: ("", *LINE) for text in OPEN for t in channels(text)} | ASKED
    for text, (_, reply, size) in replies.items():
        form = sent(text)
        assert (form.reply, form.max_bytes) == (reply, size), text
        # The guide asks for a longer timeout for a large reply (p. 2-63).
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
    # Only the picture that Beamfind asks for has its page.
    parsed = parse(catalog, ":DISP:DATA? OFF,OFF,PNG")
    text = render(parsed.form, parsed.args)
    assert catalog.unverified(parsed.form, text, "ds1000z", manual=True)


def test_no_direct_command_changes_the_scope(catalog, index):
    # The generator first: on a model that has one, it lets power out.
    for group, why in REFUSED_GROUPS.items():
        headers = [e.header for e in index if e.group == group]
        assert headers, group
        texts = {t for header in headers for t in spellings(header.rstrip("?"))}
        switch = spellings(SWITCH) & texts
        for text, end in itertools.product(texts - switch, ("", "?")):
            with pytest.raises(CommandRefused, match=why) as refused:
                parse(catalog, text + end)
            assert refused.value.catalog, text
        for text, end in itertools.product(switch, (" ON", " 1", " OFF", "", "?")):
            tool = "command_query" if end == "?" else "command_set"
            with pytest.raises(
                ToolError
            ):  # the driver alone asks it, and sends its OFF
                _prepared(tool, catalog, "scope", text + end, None)
    for text, why in (REFUSED | INTERNAL).items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
    for entry, kind, form in forms(catalog):
        # Reading an error removes it.
        reads = kind == "query" and form.wire != ":SYSTem:ERRor?"
        assert form.effect is (Effect.PASSIVE if reads else Effect.CONFIGURE), form.wire
        if kind == "set":
            assert form.internal or form.refused, form.wire
        elif form.wire.startswith(":WAVeform"):
            assert "scope_capture" in form.internal.replace("<unit>", "scope")
