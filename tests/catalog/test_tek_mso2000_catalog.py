"""The Tek MSO2000 scope's catalog (Plan 2, Task 10): the forms its typed tools send,
the plain settings open to the direct-command tools, and the permanent refusals.

Every command the server sends to the scope is rendered from this catalog, and a
query, or a set form that answers, goes out only once the bench has answered its exact
text (``queries_require_verification``). So these tests pin each entry the driver uses,
each form's class and who may send it, and the refusals.

Three checks read the bench's own records in ``research/``, which is git-ignored and
lives only on the builder's machine (the ledger's ruling): each skips, saying so,
where it is absent.
"""

import itertools
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import ArgType, load_catalog, match_pattern
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import DIRECT_TOOLS, check_form, classify
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.instruments.base import ToolError
from beamfind.transports.base import ReplyKind

REPO = Path(__file__).resolve().parents[2]  # never the working directory
CATALOGS = REPO / "catalogs"
CATALOG = CATALOGS / "tek_mso2000.json"
INDEX = CATALOGS / "tek_mso2000.index.json"
LEARN_HEADERS = CATALOGS / "tek_mso2000.learn-headers.json"
RESEARCH = REPO / "research"
BENCH_RESULTS = RESEARCH / "bench-results"
MANUAL_TEXT = RESEARCH / "dl" / "fable" / "txt" / "mso-prog.txt"
NO_RESEARCH = (
    "research/ is git-ignored and absent here: run this on the builder's machine"
)

BENCH = "2026-12-13 fw v1.56"
DIGITAL_BENCH = "2026-12-21 fw v1.56"
DIGITAL_SETTINGS = {
    "digital.select": "SELECT:D{X}",
    "digital.threshold": "D{X}:THRESHOLD",
    "digital.label": "D{X}:LABEL",
    "trigger.digital_level": "TRIGGER:A:LEVEL:D{X}",
    "logic.class": "TRIGGER:A:LOGIC:CLASS",
    "logic.function": "TRIGGER:A:LOGIC:FUNCTION",
    "logic.digital": "TRIGGER:A:LOGIC:INPUT:D{X}",
    "logic.channel": "TRIGGER:A:LOGIC:INPUT:CH{X}",
    "logic.clock_source": "TRIGGER:A:LOGIC:INPUT:CLOCK:SOURCE",
    "logic.clock_edge": "TRIGGER:A:LOGIC:INPUT:CLOCK:EDGE",
    "logic.when": "TRIGGER:A:LOGIC:PATTERN:WHEN",
    "logic.deltatime": "TRIGGER:A:LOGIC:PATTERN:DELTATIME",
}
DIGITAL_HORIZONTAL = {
    "horizontal.digital_record": "HORIZONTAL:DIGITAL:RECORDLENGTH:MAIN?",
    "horizontal.digital_rate": "HORIZONTAL:DIGITAL:SAMPLERATE:MAIN?",
}
DIGITAL_QUERIES = {
    *DIGITAL_SETTINGS,
    *DIGITAL_HORIZONTAL,
    "data.resolution",
    "data.width",
}
LINES = [f"D{n}" for n in range(16)]

P, C, F = Effect.PASSIVE, Effect.CONFIGURE, Effect.FORBIDDEN

# The plan's table (Task 10): each entry the typed tools address, with its set and
# query wires in long form (the catalog spells them as the bench sent them, which
# Task 1 checks against the long form). The setup restore's raw form is keyed on
# *RST, the first header of every learn string (the ledger's note for Task 10).
DRIVER_TABLE: dict[str, tuple[str | None, str | None]] = {
    "common.idn": (None, "*IDN?"),
    "common.esr": (None, "*ESR?"),
    "events.all": (None, "ALLEV?"),
    "header": ("HEADER", "HEADER?"),
    "lock": ("LOCK", "LOCK?"),
    "unlock": ("UNLOCK", None),
    "acquire.state": ("ACQUIRE:STATE", "ACQUIRE:STATE?"),
    "acquire.stopafter": ("ACQUIRE:STOPAFTER", "ACQUIRE:STOPAFTER?"),
    "acquire.mode": ("ACQUIRE:MODE", "ACQUIRE:MODE?"),
    "acquire.numavg": ("ACQUIRE:NUMAVG", "ACQUIRE:NUMAVG?"),
    "acquire.numacq": (None, "ACQUIRE:NUMACQ?"),
    "trigger.state": (None, "TRIGGER:STATE?"),
    "trigger.force": ("TRIGGER", None),
    "trigger.type": ("TRIGGER:A:TYPE", "TRIGGER:A:TYPE?"),
    "trigger.mode": ("TRIGGER:A:MODE", "TRIGGER:A:MODE?"),
    "trigger.source": ("TRIGGER:A:EDGE:SOURCE", "TRIGGER:A:EDGE:SOURCE?"),
    "trigger.slope": ("TRIGGER:A:EDGE:SLOPE", "TRIGGER:A:EDGE:SLOPE?"),
    "trigger.level": ("TRIGGER:A:LEVEL:CH{X}", "TRIGGER:A:LEVEL:CH{X}?"),
    "trigger.holdoff": ("TRIGGER:A:HOLDOFF:TIME", "TRIGGER:A:HOLDOFF:TIME?"),
    "select": ("SELECT:CH{X}", "SELECT:CH{X}?"),
    "channel.scale": ("CH{X}:SCALE", "CH{X}:SCALE?"),
    "channel.offset": ("CH{X}:OFFSET", "CH{X}:OFFSET?"),
    "channel.position": ("CH{X}:POSITION", "CH{X}:POSITION?"),
    "channel.coupling": ("CH{X}:COUPLING", "CH{X}:COUPLING?"),
    "channel.gain": ("CH{X}:PROBE:GAIN", "CH{X}:PROBE:GAIN?"),
    "channel.probe_type": (None, "CH{X}:PROBE:ID:TYPE?"),
    "channel.bandwidth": ("CH{X}:BANDWIDTH", "CH{X}:BANDWIDTH?"),
    "channel.invert": ("CH{X}:INVERT", "CH{X}:INVERT?"),
    "channel.unit": ("CH{X}:YUNITS", "CH{X}:YUNITS?"),
    "horizontal.scale": ("HORIZONTAL:SCALE", "HORIZONTAL:SCALE?"),
    "horizontal.delay_mode": ("HORIZONTAL:DELAY:MODE", "HORIZONTAL:DELAY:MODE?"),
    "horizontal.delay": ("HORIZONTAL:DELAY:TIME", "HORIZONTAL:DELAY:TIME?"),
    "horizontal.record": ("HORIZONTAL:RECORDLENGTH", "HORIZONTAL:RECORDLENGTH?"),
    **{key: (wire, wire + "?") for key, wire in DIGITAL_SETTINGS.items()},
    **{key: (None, wire) for key, wire in DIGITAL_HORIZONTAL.items()},
    "data.source": ("DATA:SOURCE", "DATA:SOURCE?"),
    "data.composition": ("DATA:COMPOSITION", "DATA:COMPOSITION?"),
    "data.available": (None, "DATA:COMPOSITION:AVAILABLE?"),
    "data.resolution": ("DATA:RESOLUTION", "DATA:RESOLUTION?"),
    "data.encoding": ("DATA:ENCDG", "DATA:ENCDG?"),
    "data.width": ("DATA:WIDTH", "DATA:WIDTH?"),
    "data.start": ("DATA:START", None),
    "data.stop": ("DATA:STOP", None),
    "waveform": (None, "WAVFRM?"),
    "wfm.record": (None, "WFMOUTPRE:RECORDLENGTH?"),
    "wfm.filter": (None, "WFMOUTPRE:FILTERFREQ?"),
    "setup.read": (None, "SET?"),
    "setup.restore": ("*RST", None),
    "image.format": ("SAVE:IMAGE:FILEFORMAT", "SAVE:IMAGE:FILEFORMAT?"),
    "image.inksaver": ("HARDCOPY:INKSAVER", "HARDCOPY:INKSAVER?"),
    "image.capture": ("HARDCOPY", None),
}

# The table's enumerations, in long form, upper case (the catalog writes Tek's
# capitals, so a direct command may use the short form).
ENUMS: dict[str, list[str]] = {
    "header": ["ON", "OFF"],
    "lock": ["ALL", "NONE"],
    "unlock": ["ALL"],
    "acquire.state": ["RUN", "STOP"],
    "acquire.stopafter": ["RUNSTOP", "SEQUENCE"],
    "acquire.mode": ["SAMPLE", "AVERAGE"],
    "trigger.force": ["FORCE"],
    "trigger.type": ["EDGE", "LOGIC"],
    "trigger.mode": ["AUTO", "NORMAL"],
    "trigger.source": ["CH1", "CH2", "CH3", "CH4", "LINE", *LINES],
    "trigger.slope": ["RISE", "FALL"],
    "logic.class": ["LOGIC"],
    "logic.function": ["AND"],
    "logic.digital": ["HIGH", "LOW", "X"],
    "logic.channel": ["X"],
    "logic.clock_source": ["NONE", *LINES],
    "logic.clock_edge": ["RISE", "FALL"],
    "logic.when": ["TRUE", "MORETHAN", "LESSTHAN"],
    "select": ["ON", "OFF"],
    "digital.select": ["ON", "OFF"],
    "channel.coupling": ["AC", "DC", "GND"],
    "channel.bandwidth": ["TWENTY", "FULL"],
    "channel.invert": ["ON", "OFF"],
    "horizontal.delay_mode": ["ON", "OFF"],
    "horizontal.record": ["100000", "1000000"],
    "data.source": ["CH1", "CH2", "CH3", "CH4", "DIGITAL"],
    "data.composition": ["COMPOSITE_YT", "SINGULAR_YT"],
    "data.resolution": ["FULL"],
    "data.encoding": ["RIBINARY", "RPBINARY"],
    "data.width": ["1", "2"],
    "image.format": ["PNG", "BMP", "TIFF"],
    "image.inksaver": ["ON", "OFF"],
    "image.capture": ["START"],
}
# Numbers (unit, min, max); every one is NR3 (Task 1), and none bears on safety.
NUMBERS: dict[str, tuple[str | None, float | None, float | None]] = {
    "trigger.level": ("V", None, None),
    "trigger.digital_level": ("V", -20, 20),
    "digital.threshold": ("V", -20, 20),
    "logic.deltatime": ("s", 2e-9, 4.0),  # bench 2026-12-21
    "trigger.holdoff": ("s", 20e-9, 8.0),  # Prog 2-315
    "channel.scale": ("V", None, None),
    "channel.offset": ("V", None, None),
    "channel.position": (None, -4, 4),  # Prog 2-103
    "channel.gain": (None, None, None),
    "horizontal.scale": ("s", None, None),
    "horizontal.delay": ("s", None, None),
}
INTS: dict[str, tuple[int | None, int | None]] = {
    "acquire.numavg": (2, 512),  # Prog 2-61
    "data.start": (1, None),
    "data.stop": (1, None),
}
# Each form's reply: (kind, reply, max_bytes, deadline_s). Every other query is a
# line of at most 256 bytes within the default 2 s.
SPECIAL_REPLIES = {
    ("events.all", "query"): (ReplyKind.LINE, 65_536, 2.0),
    ("waveform", "query"): (ReplyKind.BINARY, 5_100_000, 30.0),
    ("setup.read", "query"): (ReplyKind.LINE, 65_536, 15.0),
    ("image.capture", "set"): (ReplyKind.BINARY, 1_048_576, 10.0),
}

# Who may send each form (design 10): the plain settings and passive reads of them
# are open to command_query and command_set; every acquisition, trigger-state,
# transfer, header, lock, error and image form is internal; LOCk's set is refused.
OPEN = {
    ("common.idn", "query"),
    ("data.encoding", "query"),
    *((entry_id, "query") for entry_id in DIGITAL_HORIZONTAL),
    *(
        (entry_id, kind)
        for entry_id in (
            "acquire.mode",
            "acquire.numavg",
            "trigger.type",
            "trigger.mode",
            "trigger.source",
            "trigger.slope",
            "trigger.level",
            "trigger.holdoff",
            *DIGITAL_SETTINGS,
            "select",
            "channel.scale",
            "channel.offset",
            "channel.position",
            "channel.coupling",
            "channel.gain",
            "channel.invert",
            "channel.unit",
            "channel.bandwidth",
            "horizontal.scale",
            "horizontal.delay_mode",
            "horizontal.delay",
            "horizontal.record",
        )
        for kind in ("set", "query")
    ),
    ("channel.probe_type", "query"),
}
REFUSED_FORMS = {("lock", "set")}
# Reads that clear what they return change the status the worker relies on, so they
# aren't passive (Design 9.1). Front-panel lockout is forbidden.
CONFIGURE_QUERIES = {"common.esr", "events.all"}
FORBIDDEN_FORMS = {("lock", "set")}

# The permanent refusals (design 10, the plan's Task 10 and the ledger's note), as
# headers from the index, each refused as a whole with its reason.
PERMANENT = [
    "TEKSecure",
    "USBDevice:CONFigure",
    "CH<x>:PRObe:COMMAND",
    "AUXin:PRObe:COMMAND",
    "CH<x>:PRObe:DEGAUss",
    "CH<x>:PRObe:AUTOZero",
    "CH<x>:PRObe:SIGnal",
    "*OPC",
    "*WAI",
    "*CAL?",
    "CALibrate:FACtory",
    "CALibrate:FACtory:STATus?",
    "CALibrate:INTERNal",
    "CALibrate:INTERNal:STARt",
    "CALibrate:INTERNal:STATus?",
    "CALibrate:RESults?",
    "CALibrate:RESults:FACtory?",
    "CALibrate:RESults:SPC?",
    "CALibrate:TEMPerature?",
    "FILESystem:FORMat",
    "ALIas",
    "ALIas:CATalog?",
    "ALIas:DEFine",
    "ALIas:DELEte",
    "ALIas:DELEte:ALL",
    "ALIas:DELEte[:NAMe]",
    "ALIas[:STATE]",
    "*DDT",
    "FPAnel:PRESS",
    "FPAnel:TURN",
    "PASSWord",
    "FILESystem:READFile",
    "ETHERnet:DHCPbootp",
    "ETHERnet:DNS:IPADDress",
    "ETHERnet:DOMAINname",
    "ETHERnet:GATEWay:IPADDress",
    "ETHERnet:HTTPPort",
    "ETHERnet:IPADDress",
    "ETHERnet:NAME",
    "ETHERnet:PASSWord",
    "ETHERnet:PING",
    "ETHERnet:SUBNETMask",
    "*TST?",
]
# The learn string's values that a restore pins (design 8).
PINNED = {":LOCK": "NONE", ":ALIAS:STATE": "0", ":USBDEVICE:CONFIGURE": "USBTMC"}


@pytest.fixture(scope="module")
def cat():
    return load_catalog(CATALOG)


def forms(cat):
    for entry in cat.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is not None:
                yield entry, kind, form


def refused(cat, text) -> CommandRefused:
    with pytest.raises(CommandRefused) as e:
        parse(cat, text)
    return e.value


def sample_args(form) -> dict:
    """A valid value for each required argument: an enum's first value, a number's
    minimum (or 1)."""
    args = {}
    for arg in form.args:
        match arg.type:
            case ArgType.ENUM | ArgType.CHANNEL:
                args[arg.name] = arg.values[0]
            case ArgType.NUMBER:
                args[arg.name] = arg.min if arg.min is not None else 1.0
            case ArgType.INT:
                args[arg.name] = int(arg.min) if arg.min is not None else 1
            case _:
                args[arg.name] = "x"
    return args


def infix_values(entry, every: bool = False) -> list[dict[str, int]]:
    """Each infix's lowest and highest value, or every value."""
    names = sorted(entry.infixes)
    spans = [
        range(low, high + 1) if every else sorted({low, high})
        for low, high in (entry.infixes[n] for n in names)
    ]
    return [dict(zip(names, values)) for values in itertools.product(*spans)]


def sample_text(entry, form, infixes: dict[str, int]) -> str:
    """A direct command that names ``form``: its rendered wire, or, for the raw
    learn-string form, its header with one quoted argument (raw text isn't parsed)."""
    if form.raw:
        return f'{form.wire} "x"'
    return render(form, infixes | sample_args(form))


# The file as a whole


def test_catalog_loads_and_parses_every_wire(cat):
    assert (cat.model, cat.dialect) == ("tek_mso2000", "scpi")
    assert cat.queries_require_verification is True
    assert cat.predicates == []
    for entry, kind, form in forms(cat):
        if form.refused is not None:
            continue
        for infixes in infix_values(entry):
            text = sample_text(entry, form, infixes)
            parsed = parse(cat, text)
            assert (parsed.entry.id, parsed.kind) == (entry.id, kind), text
            assert parsed.form is form
            if not form.raw:
                assert render(parsed.form, parsed.args) == text


def test_entries_are_index_headers_with_their_page_and_group(cat):
    index = {e.header: e for e in load_index(INDEX)}
    headers = [entry.header for entry in cat.entries]
    assert len(headers) == len(set(headers)), "one entry per header"
    for entry in cat.entries:
        assert entry.header in index, entry.id
        printed = index[entry.header]
        assert (entry.page, entry.group) == (printed.page, printed.group), entry.id
        assert entry.pattern == entry.header.removesuffix("?"), entry.id


def test_the_catalog_holds_the_typed_tools_entries_and_the_refusals(cat):
    """Cover typed tools, direct commands and permanent refusals."""
    by_header = {entry.header: entry.id for entry in cat.entries}
    permanent = {by_header[header] for header in PERMANENT}
    assert {entry.id for entry in cat.entries} == set(DRIVER_TABLE) | permanent


@pytest.mark.parametrize("entry_id,wires", DRIVER_TABLE.items())
def test_every_id_the_driver_uses_exists(cat, entry_id, wires):
    entry = cat.entry(entry_id)
    assert entry.refused is None
    got = tuple(
        form.wire.upper() if form is not None else None
        for form in (entry.set, entry.query)
    )
    assert got == wires
    if any("D{X}" in w for w in wires if w):
        assert entry.infixes == {"x": (0, 15)}
    elif "{X}" in "".join(w for w in wires if w):
        assert entry.infixes == {"x": (1, 4)}  # CH1 to CH4
    else:
        assert entry.infixes == {}
    for kind, form in (("set", entry.set), ("query", entry.query)):
        if form is not None and (entry_id, kind) not in REFUSED_FORMS:
            assert form.refused is None, (entry_id, kind)


@pytest.mark.parametrize("entry_id", sorted(ENUMS))
def test_enumerations(cat, entry_id):
    [arg] = cat.entry(entry_id).set.args
    assert arg.type in (ArgType.ENUM, ArgType.CHANNEL)
    assert [value.upper() for value in arg.values] == ENUMS[entry_id]


@pytest.mark.parametrize("entry_id", sorted(NUMBERS))
def test_numbers_are_nr3(cat, entry_id):
    [arg] = cat.entry(entry_id).set.args
    assert (arg.type, arg.nr3, arg.safety) == (ArgType.NUMBER, True, False)
    assert (arg.unit, arg.min, arg.max) == NUMBERS[entry_id]


@pytest.mark.parametrize("entry_id", sorted(INTS))
def test_whole_numbers(cat, entry_id):
    [arg] = cat.entry(entry_id).set.args
    assert (arg.type, arg.min, arg.max, arg.safety) == (
        ArgType.INT,
        *INTS[entry_id],
        False,
    )


def test_every_argument_is_typed_above(cat):
    """No number escapes the NR3 rule, and no argument goes unchecked here."""
    pinned = set(ENUMS) | set(NUMBERS) | set(INTS) | {"setup.restore"}
    pinned |= {"digital.label", "channel.unit"}  # any text of a length
    for entry, kind, form in forms(cat):
        if form.args:
            assert kind == "set" and entry.id in pinned, (entry.id, kind)
        for arg in form.args:
            assert not arg.safety, entry.id
            if arg.type is ArgType.NUMBER:
                assert arg.nr3, entry.id


def test_digital_label_length(cat):
    [arg] = cat.entry("digital.label").set.args
    assert (arg.type, arg.max_len) == (ArgType.STRING, 31)
    for label in ("", "a" * 31):
        text = f'D15:LABel "{label}"'
        parsed = parse(cat, text)
        assert render(parsed.form, parsed.args) == text
    too_long = "a" * 32
    assert "at most 31" in refused(cat, f'D0:LABel "{too_long}"').reason


def test_setup_restore_is_a_raw_learn_string(cat):
    form = cat.entry("setup.restore").set
    assert form.raw and form.effect is C and form.internal
    [arg] = form.args
    assert (arg.name, arg.type, arg.max_len) == ("text", ArgType.STRING, 65_536)
    assert render(form, {"text": "*RST;:ACQ:STATE 0"}) == "*RST;:ACQ:STATE 0"


def test_reply_contracts(cat):
    for entry, kind, form in forms(cat):
        if (entry.id, kind) in SPECIAL_REPLIES:
            assert (form.reply, form.max_bytes, form.deadline_s) == SPECIAL_REPLIES[
                (entry.id, kind)
            ], entry.id
        elif kind == "query":
            assert (form.reply, form.max_bytes, form.deadline_s) == (
                ReplyKind.LINE,
                256,
                2.0,
            ), entry.id
        else:
            assert form.reply is ReplyKind.NONE, entry.id


# Classes and who sends what


@pytest.mark.parametrize("entry_id", sorted(DRIVER_TABLE))
def test_classes(cat, entry_id):
    entry = cat.entry(entry_id)
    for kind in ("set", "query"):
        form = getattr(entry, kind)
        if form is None:
            continue
        if (entry_id, kind) in FORBIDDEN_FORMS:
            effect = F
        elif kind == "query":
            effect = C if entry_id in CONFIGURE_QUERIES else P
        else:
            effect = C
        assert form.effect is effect, (entry_id, kind)
        if (entry_id, kind) in REFUSED_FORMS:
            assert (form.internal, bool(form.refused)) == (None, True)
        elif (entry_id, kind) in OPEN:
            assert (form.internal, form.refused) == (None, None), (entry_id, kind)
        else:
            assert form.internal and form.refused is None, (entry_id, kind)


def test_no_form_is_marked(cat):
    """The scope has no ENERGIZE form (its probe-comp output is fixed), and no Plan 2
    tool asks the user (design 5)."""
    for entry, kind, form in forms(cat):
        assert form.effect not in MARKED_EFFECTS, (entry.id, kind)
        if form.effect is F:
            assert form.refused and not form.internal, (entry.id, kind)


def test_reads_that_change_state_are_never_direct(cat):
    for entry, kind, form in forms(cat):
        if kind == "query" and form.effect is not P:
            assert form.internal or form.refused, entry.id


def test_internal_forms_refused_by_direct_tools(cat):
    internal = [
        (entry, kind, form)
        for entry, kind, form in forms(cat)
        if form.internal is not None
    ]
    assert {(entry.id, kind) for entry, kind, _ in internal} == {
        (entry_id, kind)
        for entry_id, wires in DRIVER_TABLE.items()
        for kind, wire in zip(("set", "query"), wires)
        if wire is not None
    } - OPEN - REFUSED_FORMS
    for entry, kind, form in internal:
        assert form.internal.strip(), entry.id
        assert classify(cat, entry, kind, form) == ("internal", form.internal, None)
        for infixes in infix_values(entry):
            parsed = parse(cat, sample_text(entry, form, infixes))
            assert parsed.form is form
            for tool in DIRECT_TOOLS:
                with pytest.raises(ToolError, match=re.escape(form.internal)):
                    check_form(tool, cat, parsed)


def test_digital_transfer_forms_stay_internal(cat):
    reason = cat.entry("waveform").query.internal
    for text, wire in (
        ("DAT:SOU DIG", "DATa:SOUrce DIGITAL"),
        ("DAT:ENC RPB", "DATa:ENCdg RPBINARY"),
        ("DAT:RESO?", "DATa:RESOlution?"),
        ("DAT:WID?", "DATa:WIDth?"),
    ):
        parsed = parse(cat, text)
        assert render(parsed.form, parsed.args) == wire
        assert parsed.form.internal == reason
        if parsed.kind == "query":
            assert parsed.form.verified_on_bench == DIGITAL_BENCH
        with pytest.raises(ToolError, match=re.escape(reason)):
            check_form(f"command_{parsed.kind}", cat, parsed)

    source = cat.entry("data.source").set
    for line in LINES:
        refused(cat, f"DATa:SOUrce {line}")
        with pytest.raises(CommandRefused, match="isn't one of"):
            render(source, {"source": line})


def test_reset_alone_is_refused(cat):
    """*RST is the raw learn-string form's header, so a direct *RST is refused: on
    its own for its missing argument, and with one as internal."""
    refused(cat, "*RST")
    parsed = parse(cat, '*RST "x"')
    assert parsed.entry.id == "setup.restore"
    with pytest.raises(ToolError, match="<unit>_setup_restore"):
        check_form("command_set", cat, parsed)


def test_open_forms_go_to_their_tool(cat):
    for entry, kind, form in forms(cat):
        if (entry.id, kind) in OPEN:
            tool = "command_query" if kind == "query" else "command_set"
            assert classify(cat, entry, kind, form) == ("executable", None, tool)
            for infixes in infix_values(entry):
                check_form(tool, cat, parse(cat, sample_text(entry, form, infixes)))


@pytest.mark.parametrize(
    "text,wire",
    [
        ("ch2:sca 0.5", "CH2:SCAle 5.000000E-01"),
        ("CH1:SCALE 2e-3", "CH1:SCAle 2.000000E-03"),
        ("HOR:SCA 4E-9", "HORizontal:SCAle 4.000000E-09"),
        ("HOR:SCA?", "HORizontal:SCAle?"),
        ("hor:reco 1000000", "HORizontal:RECOrdlength 1000000"),
        ("TRIG:A:MOD NORM", "TRIGger:A:MODe NORMAL"),
        ("TRIG:A:EDGE:SOU line", "TRIGger:A:EDGE:SOUrce LINE"),
        ("TRIG:A:EDGE:SLO RIS", "TRIGger:A:EDGE:SLOpe RISE"),
        ("TRIG:A:LEV:CH3 1.44", "TRIGger:A:LEVel:CH3 1.440000E+00"),
        ("TRIG:A:HOLD:TIM 20E-9", "TRIGger:A:HOLDoff:TIMe 2.000000E-08"),
        ("SEL:CH4 ON", "SELect:CH4 ON"),
        ("sel:d0?", "SELect:D0?"),
        ("sel:d15 on", "SELect:D15 ON"),
        ("d0:thre -20", "D0:THREshold -2.000000E+01"),
        ("TRIG:A:LEV:D15 20", "TRIGger:A:LEVel:D15 2.000000E+01"),
        ("TRIG:A:TYP LOG", "TRIGger:A:TYPe LOGIC"),
        ("TRIG:A:EDGE:SOU d0", "TRIGger:A:EDGE:SOUrce D0"),
        ("TRIG:A:EDGE:SOU D15", "TRIGger:A:EDGE:SOUrce D15"),
        ("TRIG:A:LOGI:INP:D15 X", "TRIGger:A:LOGIc:INPut:D15 X"),
        ("TRIG:A:LOGI:INP:CLOC:SOU NON", "TRIGger:A:LOGIc:INPut:CLOCk:SOUrce NONE"),
        ("TRIG:A:LOGI:PAT:DELT 4", "TRIGger:A:LOGIc:PATtern:DELTatime 4.000000E+00"),
        ("CH1:BAN TWE", "CH1:BANdwidth TWENTY"),
        ("CH2:COUP GND", "CH2:COUPling GND"),
        ("CH3:PRO:GAIN 0.1", "CH3:PRObe:GAIN 1.000000E-01"),
        ("ACQ:MOD AVE", "ACQuire:MODe AVERAGE"),
        ("ACQ:NUMAV 16", "ACQuire:NUMAVg 16"),
        ("CH1:PRO:ID:TYPE?", "CH1:PRObe:ID:TYPE?"),
        ("*idn?", "*IDN?"),
    ],
)
def test_direct_commands_render(cat, text, wire):
    p = parse(cat, text)
    assert render(p.form, p.args) == wire


@pytest.mark.parametrize(
    "text",
    [
        "CH5:SCA 1",  # CH1 to CH4
        "CH0:SCA?",
        "TRIG:A:HOLD:TIM 9",  # 20 ns to 8 s, Prog 2-315
        "TRIG:A:HOLD:TIM 1E-8",
        "ACQ:NUMAV 1024",  # 2 to 512, Prog 2-61
        "ACQ:NUMAV 1",
        "CH1:SCA MAX",
        "HOR:RECO 125000",  # the set takes the nominal length only
        "TRIG:A:TYP PULS",
        "TRIG:A:LEV:CH1 TTL",
        "SEL:D16?",
        "D16:LABel?",
        "D0:THRE TTL",
        "D15:THRE ECL",
        "D8:THRE -20.1",
        "TRIG:A:LEV:D0 20.1",
        "TRIG:A:LEV:D15 TTL",
        "TRIG:A:EDGE:SOU D16",
        "TRIG:A:LOGI:INP:CH1 HIGH",
        "TRIG:A:LOGI:INP:CLOC:SOU CH1",
        "TRIG:A:LOGI:PAT:DELT 1e-9",
        "TRIG:A:LOGI:PAT:DELT 4.1",
        "TRIGger:A:LOGIc:PATtern:INPut:D8?",
    ],
)
def test_direct_commands_refused(cat, text):
    refused(cat, text)


def test_trigger_source_refuses_aux(cat):
    """AUX isn't a trigger source in Plan 2: no bench scope has an AUX input, so its
    level query can't be verified (Claude's call, a change to design 5.2)."""
    assert "isn't one of" in refused(cat, "TRIG:A:EDGE:SOU AUX").reason
    refused(cat, "TRIG:A:EDGE:SOU EXT")
    description = cat.entry("trigger.source").description
    assert "AUX" in description and "verified" in description


# Refusals


@pytest.mark.parametrize("header", PERMANENT)
def test_permanent_refusals_have_reasons(cat, header):
    [entry] = [e for e in cat.entries if e.header == header]
    assert entry.refused and len(entry.refused.strip()) >= 20, entry.id
    assert entry.set is None and entry.query is None  # nothing to send
    word = header.removesuffix("?").replace("<x>", "1")
    word = re.sub(r"\[:?([A-Za-z]+)\]", r":\1", word)  # spell out optional nodes
    for text in (word, word + "?", word + " ALL"):
        reason = refused(cat, text).reason
        assert entry.refused in reason, text
        assert not reason.startswith(("not recognized", "not catalogued yet")), text


@pytest.mark.parametrize("text", ["LOCK ALL", "LOC NON", "lock none"])
def test_locking_the_panel_is_refused(cat, text):
    reason = refused(cat, text).reason
    assert reason == cat.entry("lock").set.refused
    assert "2-172" in reason


def test_self_test_is_refused_and_not_passive(cat):
    """A query that changes the scope's state is never a plain PASSIVE query: *TST?
    is refused as a whole and has no form to send (the ledger's note)."""
    entry = next(e for e in cat.entries if e.header == "*TST?")
    assert entry.query is None and "self-test" in entry.refused
    assert refused(cat, "*TST?").reason == entry.refused


def test_headers_not_in_the_catalog_are_refused(cat):
    """The refusal itself gives the uncatalogued header's index page (design 10)."""
    catalogued = {entry.header for entry in cat.entries}
    simple = re.compile(r"\*?[A-Za-z]+(<x>)?(:[A-Za-z]+(<x>)?)*\??")
    checked = 0
    for indexed in load_index(INDEX):
        if indexed.header in catalogued or not simple.fullmatch(indexed.header):
            continue
        word = indexed.header.removesuffix("?").replace("<x>", "1")
        for text in (word, word + "?"):
            reason = refused(cat, text).reason
            assert reason.startswith("not catalogued yet"), (indexed.header, reason)
            assert f"p. {indexed.page}" in reason, (indexed.header, reason)
        checked += 1
    assert checked > 400


@pytest.mark.parametrize(
    "text,page",
    [
        (":ch2:desk?", "2-100"),
        ("CH<x>:DESKew", "2-100"),
        ("DIAG:SEL:TEST?", "2-138"),
        ("MATH1:DEF?", "2-179"),
        ("MEASU:IMM:SOU1?", "2-189"),
        ("TRIG:A:RISEF:SOU?", "2-340"),
        ("WFMO:BIT_NR?", "2-364"),
    ],
)
def test_index_page_for_uncatalogued_spellings(cat, text, page):
    reason = refused(cat, text).reason
    assert reason.startswith("not catalogued yet")
    assert f"p. {page}" in reason


# The bench's records


def answered_exchanges(pattern: str) -> set[str]:
    """Exact command texts with a successful read in these bench reports."""
    return {
        exchange["cmd"]
        for path in BENCH_RESULTS.glob(pattern)
        for exchange in json.loads(path.read_text(encoding="utf-8"))["exchanges"]
        if exchange.get("kind") == "read" and "error" not in exchange
    }


def answered_before_digital() -> set[str]:
    """Every text answered in the December 13 runs and December 19 probe."""
    answered = set()
    for path in BENCH_RESULTS.glob("probe-mso2000-2026*12*19*.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["complete"]:
            answered.update(q["query"] for q in report["queries"] if q["reply"])
    answered.update(answered_exchanges("scope-bench-*.json"))
    return answered


def test_every_query_and_request_is_verified(cat):
    """The bench answered every query and request the typed tools send; a plain set
    form needs no record (only queries and forms that answer do)."""
    for entry, kind, form in forms(cat):
        if kind == "query" or form.reply is not ReplyKind.NONE:
            if entry.id in DIGITAL_QUERIES:
                date = DIGITAL_BENCH
            elif entry.id in {"data.encoding", "channel.position"}:
                date = "2026-12-19 fw v1.56"
            elif entry.id in {"channel.invert", "channel.unit"}:
                date = "2026-12-29 fw v1.56"
            else:
                date = BENCH
            assert form.verified_on_bench == date, (entry.id, kind)
            assert cat.unverified(form) is None
        else:
            assert form.verified_on_bench is None, (entry.id, kind)


def test_verified_forms_appear_in_the_bench_reports(cat):
    if not BENCH_RESULTS.is_dir():
        pytest.skip(NO_RESEARCH)
    earlier = answered_before_digital()
    digital = answered_exchanges("scope-digital-2026-12-21*.json")
    assert earlier, "no scope bench report found"
    assert digital, "no digital scope bench report found"
    checked = 0
    digital_checked = 0
    for entry, kind, form in forms(cat):
        if form.verified_on_bench is None:
            continue
        values = [arg.values for arg in form.args]
        names = [arg.name for arg in form.args]
        for infixes in infix_values(entry, every=True):
            for chosen in itertools.product(*values):
                text = render(form, infixes | dict(zip(names, chosen)))
                if form.verified_on_bench == DIGITAL_BENCH:
                    assert text in digital, (entry.id, kind, text)
                    digital_checked += 1
                else:
                    assert text in earlier, (entry.id, kind, text)
                    checked += 1
    assert checked > 50
    # Five queries per line, one per analog channel and ten fixed queries.
    assert digital_checked == 5 * 16 + 4 + 10


def load_learn_headers() -> dict:
    return json.loads(LEARN_HEADERS.read_text(encoding="utf-8"))


def test_learn_headers_file(cat):
    data = load_learn_headers()
    assert data.keys() == {"about", "firmware", "headers", "pinned"}
    assert data["firmware"] == "v1.56"
    headers = data["headers"]
    assert headers == sorted(set(headers))
    assert headers[0] == "*RST"  # a common command, with no path
    for header in headers[1:]:
        assert re.fullmatch(r"(:[A-Z][A-Z0-9_]*)+", header), header
    assert {":ACQ:STATE", ":HEAD", ":LOC", ":VERB", ":ALI"} <= set(headers)
    assert data["pinned"] == PINNED


def test_learn_headers_that_name_refused_commands_are_pinned(cat):
    """A learn string carries :LOC and :ALI, whose commands are refused; a restore
    sends them only with the values pinned here (design 8)."""

    def entries(path: str) -> set[str]:
        words = path.removeprefix(":").split(":")
        return {
            e.id for e in cat.entries if match_pattern(e.pattern, words) is not None
        }

    pinned_entries = set().union(*(entries(path) for path in PINNED))
    for header in load_learn_headers()["headers"][1:]:
        hits = [cat.entry(entry_id) for entry_id in entries(header)]
        if any(e.refused or (e.set and e.set.refused) for e in hits):
            assert {e.id for e in hits} & pinned_entries, header


def test_learn_headers_cover_both_reads():
    if not BENCH_RESULTS.is_dir():
        pytest.skip(NO_RESEARCH)
    [report] = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in BENCH_RESULTS.glob("scope-bench-*.json")
        if "learn_string"
        in json.loads(path.read_text(encoding="utf-8")).get("experiments", ())
    ]
    learned = report["experiments"]["learn_string"]
    assert report["meta"]["idn_model_fw"][1].endswith("FV:v1.56")
    # The bench script wrote *RST's path with a leading colon; it has none.
    stopped = sorted(
        "*RST" if path == ":*RST" else path
        for path in learned["read_stopped"]["headers"]
    )
    assert load_learn_headers()["headers"] == stopped
    assert learned["read_running"]["headers_beyond_stopped"] == []
    # The whole replies saved at the start of each run, read running and stopped,
    # carry the same headers.
    saved = sorted(BENCH_RESULTS.glob("scope-bench-*-setup-start.txt"))
    assert saved
    for path in saved:
        assert learn_paths(path.read_text(encoding="ascii")) == set(stopped), path


def learn_paths(text: str) -> set[str]:
    """Every full header path in a learn string: a header without a leading colon
    continues the previous header's path (Prog 2-288's reply, as the bench read it)."""
    units, current, quoted = [], [], False
    for char in text.strip():
        if char == '"':
            quoted = not quoted
        if char == ";" and not quoted:
            units.append("".join(current))
            current = []
        else:
            current.append(char)
    units.append("".join(current))
    paths, group = set(), ""
    for unit in units:
        head = unit.strip().partition(" ")[0].upper()
        if not head:
            continue
        if head.startswith("*"):
            paths.add(head)
            continue
        path = head if head.startswith(":") else f"{group}:{head}"
        group = path.rsplit(":", 1)[0]
        paths.add(path)
    return paths


# Our own words


def texts(cat) -> list[tuple[str, str]]:
    """Every description and reason in the catalog, with where it is."""
    found = []
    for entry in cat.entries:
        found.append((f"{entry.id} description", entry.description))
        if entry.refused:
            found.append((f"{entry.id} refused", entry.refused))
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            for field in ("refused", "internal"):
                if form is not None and getattr(form, field):
                    found.append((f"{entry.id} {kind} {field}", getattr(form, field)))
    return found


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def test_no_manual_prose(cat):
    for entry in cat.entries:
        assert len(entry.description) < 160, entry.id
    if not MANUAL_TEXT.is_file():
        pytest.skip(NO_RESEARCH)
    manual = MANUAL_TEXT.read_text(encoding="utf-8")
    flat = " ".join(manual.split())
    sentences = {
        " ".join(words(s))
        for s in re.split(r"(?<=[.:;])\s", flat)
        if len(words(s)) >= 6
    }
    manual_words = " " + " ".join(words(manual)) + " "
    run = 7  # words in a row shared with the manual
    for where, text in texts(cat):
        # The scope's own strings, quoted, may appear as they are (CLAUDE.md).
        mine = words(re.sub(r'"[^"]*"', " ", text))
        joined = " ".join(mine)
        assert not [s for s in sentences if s in joined], where
        for i in range(len(mine) - run + 1):
            window = " " + " ".join(mine[i : i + run]) + " "
            assert window not in manual_words, (where, window)


# The coverage matrix (tools/coverage.py)


def test_coverage_cli(tmp_path):
    run = subprocess.run(
        [sys.executable, str(REPO / "tools" / "coverage.py"), str(CATALOG)],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    assert "| `*IDN?` | 2-172 | - | executable (PASSIVE) |" in run.stdout.splitlines()
