"""The 2230's command catalog: a hand-written entry for every header in its index.

Its classes are the safety policy for direct commands (Design 9.1, 9.3), and every
command the server sends to the 2230 is rendered from it. So these tests pin each class
the plan states, and the outcome of the commands Claude is most likely to type.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog, pattern_nodes
from beamfind.catalog.scpi import CommandRefused, parse, refusal, render
from beamfind.effects import Effect
from beamfind.transports.base import ReplyKind

REPO = Path(__file__).resolve().parents[2]  # never the working directory
CATALOGS = REPO / "catalogs"
CATALOG = CATALOGS / "keithley2230.json"
INDEX = CATALOGS / "keithley2230.index.json"

# The plan's policy texts (Task 8), verbatim, but for the unit: a reason names a
# unit's tool as <unit>_..., which the direct-command tools show with the unit's own
# name (Task 13b's fix round).
OUTPUTS = "use <unit>_output_on, <unit>_output_off or <unit>_configure"
# <unit>_set_live changes a live channel (enabled again by the bench follow-up;
# rulings R76 and R78 routed around it while it was disabled).
SELECTED_LIVE = "the selected channel is on: use <unit>_set_live"
NAMED_LIVE = "that channel is on: use <unit>_set_live"
UP_DOWN = "use VOLTage or CURRent with a value"
TRIGGERS = (
    "triggered levels aren't available in this version: a trigger applies staged"
    " values that the approval prompt can't show"
)
# The PON and POSetup texts as the Output Recall task revised them: never sent on
# any model, with the bench's reason, and neither promises power-up off, which holds
# only while Output Recall is off (bench 2026-12-13).
PON = (
    "never sent on any model: on fw 1.15-1.03, OUTPUT:PON?, OUTP:PON? and"
    " SOURCE:OUTPUT:PON:STATE? went unanswered with error 170 (probe 2026-12-10);"
    " the supply powers up with its outputs off only while Output Recall is off,"
    " which Beamfind can't read"
)
POSETUP = "never sent on any model: SYSTem:POSetup is read and reported, never changed"
SAV = "use <unit>_setup_save"
RCL = (
    "recall restores saved setpoints, limits and timers that the approval prompt"
    " can't show; not available in this version"
)
RST = "resets protections"
TST = "starts a self-test"
PROTECTIONS = "the server manages the voltage limits and the dead-man timer"
COMBINE = "use <unit>_configure(combine=...)"
FORBIDDEN = "remote key presses and front-panel lockout are forbidden"
WORKER = "sent or read only by the worker"
# Ruling R47 (Task 20's review), with which channel VOLTage, CURRent and APPLy act
# on, which the supply's paragraph of the server's instructions said until Task 13b.
SELECTION = (
    "the server puts the panel's selection back after every sequence; VOLTage and"
    " CURRent act on the panel's selected channel, and APPLy, through command_set,"
    " names its channel"
)
# Task 13b's fix round: what holds for every direct command, which the paragraph
# said until Task 13b, in the catalog's notes (ruling R35 for *CLS).
NOTES = (
    "Direct commands, queries too, go out in remote mode, and the panel is handed"
    " back as it was, selection included. VOLTage and CURRent act on its selected"
    " channel; APPLy names one. Each clears the status registers and error queue"
    " (*CLS), so errors already queued are reported as found before the call."
)
NOT_CLASSIFIED = "not classified"

P, C, E, D, F = (
    Effect.PASSIVE,
    Effect.CONFIGURE,
    Effect.ENERGIZE,
    Effect.DESTRUCTIVE,
    Effect.FORBIDDEN,
)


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


# The file as a whole


def test_catalog_settings(cat):
    assert cat.model == "keithley2230"
    assert cat.queries_require_verification is True
    assert cat.predicates == ["selected_channel_live", "named_channel_live"]
    assert cat.notes == NOTES


def test_every_index_header_has_an_entry(cat):
    idx = {e.header for e in load_index(INDEX)}
    assert idx == {e.header for e in cat.entries}
    assert len(cat.entries) == len(idx)  # one entry per header, none twice


def test_entries_carry_the_index_page_and_group(cat):
    idx = {e.header: e for e in load_index(INDEX)}
    for entry in cat.entries:
        printed = idx[entry.header]
        assert (entry.page, entry.group) == (printed.page, printed.group), entry.id


def test_every_form_states_effect_and_wire():
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    for entry in data["entries"]:
        for kind in ("set", "query"):
            if kind in entry:
                assert {"effect", "wire"} <= entry[kind].keys(), (entry["id"], kind)


def spells_long_form(pattern: str, wire: str) -> bool:
    """Each word of ``wire``, in order, is the upper-case long form of a node of
    ``pattern`` (``{x}`` standing for an infix), and no required node is left out."""
    words = wire.removesuffix("?").split(":")
    i = 0
    for node in pattern_nodes(pattern):
        long = node.long + (f"{{{node.infix}}}" if node.infix else "")
        if i < len(words) and words[i] == long:
            i += 1
        elif not node.optional:
            return False
    return i == len(words)


def test_wire_forms_are_long_upper_case(cat):
    for entry, kind, form in forms(cat):
        assert spells_long_form(entry.pattern, form.wire), (entry.id, kind, form.wire)


# Task 10's bench probe (tools/probe_2230.py, run 2026-12-10).
BENCH = "2026-12-10 fw 1.15-1.03"
# The sets it wrote back with the value just read, and read back unchanged. It never
# wrote the channel enables, and wrote the master only OFF (ruling R24), so those sets
# stay unverified. The two display sets were sent on the bench on 2026-12-10 with the
# owner watching: DISPLAY:TEXT "<text>" and DISPLAY:TEXT:CLEAR were accepted in remote
# with no error, DISPLAY:TEXT? read the text back and then "No Text Data!", and the
# text replaced the whole display until cleared.
VERIFIED_SETS = {
    "instrument.select",
    "source.voltage",
    "source.current",
    "voltage.limit",
    "voltage.limit.state",
    "output.timer",
    "output.timer.delay",
    "display.text",
    "display.text.clear",
}


def test_bench_record(cat):
    # Every query the catalog doesn't refuse answered on every channel and infix it
    # was sent with; the refused ones (OUTPut:PON among them, R26) weren't verified.
    for entry, kind, form in forms(cat):
        if kind == "query":
            sendable = entry.refused is None and form.refused is None
            expected = BENCH if sendable else None
        else:
            expected = BENCH if entry.id in VERIFIED_SETS else None
        assert form.verified_on_bench == expected, (entry.id, kind)


def test_query_contracts(cat):
    for entry, kind, form in forms(cat):
        if kind == "query":
            assert (form.reply, form.max_bytes) == (ReplyKind.LINE, 256), entry.id


def test_infix_ranges(cat):
    infixed = [e for e in cat.entries if "<x>" in e.pattern]
    assert len(infixed) == 6
    for entry in infixed:
        assert entry.infixes == {"x": (1, 3)}, entry.id  # "<x> is 1, 2, or 3"


# The driver's entries (Tasks 15 and 16)

DRIVER_WIRES = {
    "common.idn": (None, "*IDN?"),
    # begin_write proves remote with *CLS, whose refusal shows in the error queue
    # (Task 15, ruling R33).
    "common.cls": ("*CLS", None),
    "system.error": (None, "SYSTEM:ERROR?"),
    "system.remote": ("SYSTEM:REMOTE", None),
    "system.local": ("SYSTEM:LOCAL", None),
    "instrument.select": ("INSTRUMENT:SELECT", "INSTRUMENT:SELECT?"),
    "instrument.combine": (None, "INSTRUMENT:COMBINE?"),
    "output.state": ("OUTPUT", "OUTPUT?"),
    "output.enable": ("OUTPUT:ENABLE", "OUTPUT:ENABLE?"),
    "channel.output": ("CHANNEL:OUTPUT", "CHANNEL:OUTPUT?"),
    "system.posetup": ("SYSTEM:POSETUP", "SYSTEM:POSETUP?"),
    "source.voltage": ("VOLTAGE", "VOLTAGE?"),
    "source.current": ("CURRENT", "CURRENT?"),
    "source.apply": ("APPLY", None),
    "voltage.limit": ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT?"),
    "voltage.limit.state": ("VOLTAGE:LIMIT:STATE", "VOLTAGE:LIMIT:STATE?"),
    "output.timer": ("OUTPUT:TIMER", "OUTPUT:TIMER?"),
    "output.timer.delay": ("OUTPUT:TIMER:DELAY", "OUTPUT:TIMER:DELAY?"),
    "measure.voltage": (None, "MEASURE:VOLTAGE?"),
    "measure.current": (None, "MEASURE:CURRENT?"),
    "common.sav": ("*SAV", None),
}


@pytest.mark.parametrize("entry_id,wires", DRIVER_WIRES.items())
def test_driver_entries(cat, entry_id, wires):
    entry = cat.entry(entry_id)
    assert (entry.set and entry.set.wire, entry.query and entry.query.wire) == wires
    # The driver renders and sends these; only POSetup's set is refused (Task 30).
    for kind in ("set", "query"):
        form = getattr(entry, kind)
        if form is not None and (entry_id, kind) != ("system.posetup", "set"):
            assert form.refused is None, (entry_id, kind)


def test_driver_queries_verified(cat):
    # The driver sends a 2230 query only once the bench probe has verified its exact
    # wire text (Global Constraints). OUTPut:PON isn't here: it never sends it (R26).
    for entry_id, (_, query_wire) in DRIVER_WIRES.items():
        if query_wire is not None:
            assert cat.entry(entry_id).query.verified_on_bench == BENCH, entry_id


@pytest.mark.parametrize(
    "text",
    [
        "OUTPUT:PON?",
        "OUTP:PON?",
        "SOURCE:OUTPUT:PON:STATE?",
        "OUTP:PON RST",
        "OUTP:PON RCL0",
    ],
)
def test_power_on_output_refused(cat, text):
    # R26: each of these queries got no reply and error 170 on the bench, which
    # wedges the 2230 until a USBTMC clear. Nobody sends any form of it.
    assert refused(cat, text).reason == PON


@pytest.mark.parametrize(
    "text,wire",
    [
        ("MEAS:VOLT? CH1", "MEASURE:VOLTAGE? CH1"),
        ("meas:curr? all", "MEASURE:CURRENT? ALL"),
        ("MEASURE:SCALAR:VOLTAGE:DC? ch3", "MEASURE:VOLTAGE? CH3"),
        ("MEAS? CH2", "MEASURE:VOLTAGE? CH2"),
        ("FETC:CURR? CH1", "FETCH:CURRENT? CH1"),
        ("FETC:POW? ALL", "FETCH:POWER? ALL"),
        ("MEAS:POW? CH3", "MEASURE:POWER? CH3"),
    ],
)
def test_measurements_name_a_channel(cat, text, wire):
    p = parse(cat, text)
    assert render(p.form, p.args) == wire


@pytest.mark.parametrize("text", ["MEAS:VOLT?", "FETC:CURR?", "MEAS:VOLT? CH4"])
def test_measurement_without_a_channel_refused(cat, text):
    # In local mode the selected channel isn't what it seems (bench run 1).
    refused(cat, text)


# Classes (Task 8): (entry ID, kind, effect, ("internal" | "refused", reason) or None)

POLICY = [
    # Outputs
    ("output.state", "set", E, ("internal", OUTPUTS)),
    ("channel.output", "set", E, ("internal", OUTPUTS)),
    ("output.enable", "set", E, ("internal", OUTPUTS)),
    ("output.state", "query", P, None),
    ("channel.output", "query", P, None),
    ("output.enable", "query", P, None),
    # Setpoints
    ("source.voltage", "set", C, None),
    ("source.current", "set", C, None),
    ("source.apply", "set", C, None),
    ("source.voltage.up", "set", E, ("refused", UP_DOWN)),
    ("source.voltage.down", "set", E, ("refused", UP_DOWN)),
    ("source.current.up", "set", E, ("refused", UP_DOWN)),
    ("source.current.down", "set", E, ("refused", UP_DOWN)),
    ("source.voltage.step", "set", C, None),
    ("source.current.step", "set", C, None),
    # The selection: the framing puts the panel's back (ruling R47)
    ("instrument.select", "set", C, ("internal", SELECTION)),
    ("instrument.select", "query", P, None),
    # Triggers
    ("source.voltage.triggered", "set", E, ("refused", TRIGGERS)),
    ("source.voltage.level.triggered", "set", E, ("refused", TRIGGERS)),
    ("source.current.triggered", "set", E, ("refused", TRIGGERS)),
    ("instrument.couple", "set", E, ("refused", TRIGGERS)),
    ("common.trg", "set", E, ("refused", TRIGGERS)),
    ("trigger.immediate", "set", E, ("refused", TRIGGERS)),
    ("source.voltage.level.triggered", "query", P, None),
    ("source.current.triggered", "query", P, None),
    ("instrument.couple", "query", P, None),
    # Power-on behaviour
    ("output.pon", "set", E, ("refused", PON)),
    ("system.posetup", "set", E, ("refused", POSETUP)),
    ("output.pon", "query", P, ("refused", PON)),
    ("system.posetup", "query", P, None),
    # Setups and resets
    ("common.sav", "set", D, ("internal", SAV)),
    ("common.rcl", "set", E, ("refused", RCL)),
    ("common.rst", "set", D, ("refused", RST)),
    ("common.tst", "query", D, ("refused", TST)),
    # Protections the server installs
    ("voltage.limit", "set", E, ("internal", PROTECTIONS)),
    ("voltage.limit.state", "set", E, ("internal", PROTECTIONS)),
    ("output.timer", "set", E, ("internal", PROTECTIONS)),
    ("output.timer.delay", "set", E, ("internal", PROTECTIONS)),
    ("voltage.limit", "query", P, None),
    ("voltage.limit.state", "query", P, None),
    ("output.timer", "query", P, None),
    ("output.timer.delay", "query", P, None),
    # Combining channels
    ("instrument.combine.off", "set", E, ("internal", COMBINE)),
    ("instrument.combine.parallel", "set", E, ("internal", COMBINE)),
    ("instrument.combine.series", "set", E, ("internal", COMBINE)),
    ("instrument.combine.track", "set", E, ("refused", COMBINE)),
    ("output.series", "set", E, ("refused", COMBINE)),
    ("output.parallel", "set", E, ("refused", COMBINE)),
    ("instrument.combine", "query", P, None),
    # Forbidden
    ("system.key", "set", F, ("refused", FORBIDDEN)),
    ("system.key", "query", F, ("refused", FORBIDDEN)),
    ("system.rwlock", "set", F, ("refused", FORBIDDEN)),
    # The worker's. Reads that clear what they return change the status the worker
    # relies on, so they aren't passive (Design 9.1).
    ("common.esr", "query", C, ("internal", WORKER)),
    ("system.error", "query", C, ("internal", WORKER)),
    ("common.cls", "set", C, ("internal", WORKER)),
    ("system.remote", "set", C, ("internal", WORKER)),
    ("system.local", "set", C, ("internal", WORKER)),
    ("status.operation.event", "query", C, ("internal", WORKER)),
    ("status.operation.instrument.event", "query", C, ("internal", WORKER)),
    ("status.operation.instrument.isummary.event", "query", C, ("internal", WORKER)),
    ("status.questionable.event", "query", C, ("internal", WORKER)),
    ("status.questionable.instrument.event", "query", C, ("internal", WORKER)),
    ("status.questionable.instrument.isummary.event", "query", C, ("internal", WORKER)),
    # Not classified by the plan
    ("common.opc", "set", C, ("refused", NOT_CLASSIFIED)),
    ("common.wai", "set", C, ("refused", NOT_CLASSIFIED)),
]


@pytest.mark.parametrize("entry_id,kind,effect,policy", POLICY)
def test_classes(cat, entry_id, kind, effect, policy):
    form = getattr(cat.entry(entry_id), kind)
    assert form.effect is effect
    match policy:
        case ("internal", reason):
            assert (form.internal, form.refused) == (reason, None)
        case ("refused", reason):
            assert (form.internal, form.refused) == (None, reason)
        case None:
            assert (form.internal, form.refused) == (None, None)


def test_other_forms_are_passive_queries_or_configure_sets(cat):
    pinned = {(entry_id, kind) for entry_id, kind, *_ in POLICY}
    for entry, kind, form in forms(cat):
        if (entry.id, kind) not in pinned:
            expected = Effect.PASSIVE if kind == "query" else Effect.CONFIGURE
            assert (form.effect, form.internal) == (expected, None), (entry.id, kind)


def test_marked_and_forbidden_forms_are_never_direct(cat):
    # Task 20: command_live refuses every 2230 command in this plan.
    for entry, kind, form in forms(cat):
        if form.effect >= Effect.ENERGIZE:
            assert form.internal or form.refused, (entry.id, kind)
        if form.effect is Effect.FORBIDDEN:
            assert form.refused and not form.internal, (entry.id, kind)


def test_event_queries_are_the_workers(cat):
    events = [e for e in cat.entries if e.pattern.endswith("[:EVENt]")]
    assert len(events) == 6
    for entry in events:
        assert entry.set is None and entry.query.internal == WORKER, entry.id


def test_reads_that_change_status_are_never_direct(cat):
    for entry, kind, form in forms(cat):
        if kind == "query" and form.effect is not Effect.PASSIVE:
            assert form.internal or form.refused, entry.id


# Direct commands


@pytest.mark.parametrize(
    "text,live,refused_naming",
    [
        ("VOLT 5", {"selected_channel_live": False}, None),
        ("VOLT 5", {"selected_channel_live": True}, SELECTED_LIVE),
        ("APPL CH1,5,0.1", {"named_channel_live": True}, NAMED_LIVE),
        ("APPL CH1,5,0.1", {"named_channel_live": False}, None),
        ("APPL CH1,5,0.1", {"selected_channel_live": False}, "state unknown"),
        ("CURR 0.1", {}, "state unknown"),
        ("CURR 0.1", {"selected_channel_live": True}, SELECTED_LIVE),
        ("VOLT:STEP 0.5", {}, None),
        ("INST:SEL CH2", {}, None),
    ],
)
def test_live_policy(cat, text, live, refused_naming):
    reason = refusal(parse(cat, text), live)
    if refused_naming is None:
        assert reason is None
    else:
        assert refused_naming in reason


@pytest.mark.parametrize(
    "text,reason",
    [
        ("SYST:KEY 22", FORBIDDEN),
        ("SYST:KEY?", FORBIDDEN),
        ("SYST:RWL", FORBIDDEN),
        ("VOLT:UP", UP_DOWN),
        ("CURR:DOWN", UP_DOWN),
        ("*RST", RST),
        ("*TST?", TST),
        ("*RCL 1", RCL),
        ("*TRG", TRIGGERS),
        ("TRIG", TRIGGERS),
        ("VOLT:TRIG 5", TRIGGERS),  # matches both voltage-trigger headings (Task 6)
        ("CURR:TRIG 0.1", TRIGGERS),
        ("INST:COUP CH1", TRIGGERS),
        ("SYST:POS RST", POSETUP),
        ("INST:COM:TRAC", COMBINE),
        ("OUTP:SER ON", COMBINE),
        ("OUTP:PAR 1", COMBINE),
        ("*OPC", NOT_CLASSIFIED),
        ("*WAI", NOT_CLASSIFIED),
    ],
)
def test_refused(cat, text, reason):
    # The catalog's policy text, never "not catalogued yet" or "ambiguous".
    assert refused(cat, text).reason == reason


def test_the_combine_forms_are_internal(cat):
    for wire in (
        "INST:COM:SER",
        "INSTRUMENT:COMBINE:SERIES",
        "INST:COM:PARA",
        "INST:COM:OFF",
    ):
        form = parse(cat, wire).form
        assert form.internal == COMBINE and form.effect is E
    for wire in ("INST:COM:TRAC", "OUTP:SER ON", "OUTP:PAR 1"):
        assert refused(cat, wire).reason == COMBINE
    assert parse(cat, "VOLT 60").args == {"volts": 60}


def test_display_text_form(cat):
    p = parse(cat, 'DISP:TEXT "Hello, bench"')
    assert p.entry.id == "display.text"
    assert (p.form.effect, p.form.internal, p.form.refused) == (C, None, None)
    assert render(p.form, p.args) == 'DISPLAY:TEXT "Hello, bench"'
    parse(cat, 'DISP:TEXT "' + "x" * 48 + '"')
    refused(cat, 'DISP:TEXT "' + "x" * 49 + '"')
    # Bench, 2026-12-10: the text replaced the whole display until cleared.
    assert (
        "The text replaces the whole display, readings included, until"
        " DISPLAY:TEXT:CLEAR"
    ) in p.entry.description


@pytest.mark.parametrize(
    "text,tool",
    [
        ("OUTP ON", "<unit>_output_on"),
        ("OUTPUT:STATE:ALL 1", "<unit>_output_on"),
        ("OUTP OFF", "<unit>_output_off"),
        ("CHAN:OUTP ON", "<unit>_output_on"),
        ("SOUR:CHAN:OUTP:STAT 1", "<unit>_output_on"),
        ("OUTP:ENAB 1", "<unit>_configure"),
        ("*SAV 3", "<unit>_setup_save"),
        ("VOLT:LIM:STAT OFF", "voltage limits"),
        ("VOLT:LIM 12", "voltage limits"),
        ("OUTP:TIM OFF", "dead-man timer"),
        ("OUTP:TIM:DEL 10", "dead-man timer"),
        ("INST:SEL CH2", "APPLy"),
        ("INSTRUMENT:SELECT CH3", "APPLy"),
    ],
)
def test_internal(cat, text, tool):
    internal = parse(cat, text).form.internal
    assert internal is not None and tool in internal


@pytest.mark.parametrize(
    "text",
    [
        "*ESR?",
        "SYST:ERR?",
        "SYST:REM",
        "SYST:LOC",
        "*CLS",
        "STAT:OPER:INST:EVEN?",
        "STAT:OPER?",
        "STAT:QUES:EVEN?",
        "STAT:QUES:INST?",
        "STAT:OPER:INST:ISUM1?",
        "STAT:QUES:INST:ISUM3:EVEN?",
    ],
)
def test_worker_forms_internal(cat, text):
    assert parse(cat, text).form.internal == WORKER


@pytest.mark.parametrize(
    "text",
    [
        "VOLT 60.001",
        "VOLT -1",
        "VOLT 5V",
        "CURR 5.001",
        "CURR MAX",
        "APPL CH1,30.5,1",
        "APPL CH1,5,5.5",
        "APPL CH1,MAX,1",
        "APPL CH4,1,0.1",
    ],
)
def test_setpoint_limits(cat, text):
    refused(cat, text)


def test_apply(cat):
    p = parse(cat, "APPL CH2,5,0.1")
    assert p.args == {"channel": "CH2", "volts": 5.0, "amps": 0.1}
    assert render(p.form, p.args) == "APPLY CH2,5,0.1"
    assert parse(cat, "sour:apply ch1,0,0").entry.id == "source.apply"
    # The second syntax line, a channel alone, isn't described (p. 2-25).
    assert "3 arguments" in refused(cat, "APPL CH1").reason
    # The manual's own capitals would make APP the short form; APPL is what worked.
    assert refused(cat, "APP CH1,1,0.1").reason.startswith("not catalogued yet")


def test_operation_instrument_enable(cat):
    # Printed STATus:OPERation:INSTrument[:ENABle]? (p. 2-38): the query with ENABle
    # spelled out is sendable; the bare header is ambiguous with [:EVENt]?; the set
    # form, which only Table 2-5 suggests, is refused.
    p = parse(cat, "STAT:OPER:INST:ENAB?")
    assert p.entry.id == "status.operation.instrument.enable"
    assert (p.form.effect, p.form.internal, p.form.refused) == (P, None, None)
    assert render(p.form, p.args) == "STATUS:OPERATION:INSTRUMENT:ENABLE?"
    assert "ambiguous" in refused(cat, "STAT:OPER:INST?").reason
    assert "Query Only" in refused(cat, "STAT:OPER:INST:ENAB 1").reason


def test_voltage_trigger_queries(cat):
    # Every spelling of VOLTage:TRIGgered? also spells VOLTage[:LEVel]:TRIGgered?.
    p = parse(cat, "VOLT:LEV:TRIG?")
    assert p.entry.id == "source.voltage.level.triggered"
    assert render(p.form, p.args) == "VOLTAGE:LEVEL:TRIGGERED?"
    assert "ambiguous" in refused(cat, "VOLT:TRIG?").reason
    query = cat.entry("source.voltage.triggered").query
    assert query.effect is P and "VOLT:LEV:TRIG?" in query.refused


@pytest.mark.parametrize(
    "text,wire",
    [
        (
            "STAT:OPER:INST:ISUM1:COND?",
            "STATUS:OPERATION:INSTRUMENT:ISUMMARY1:CONDITION?",
        ),
        (
            "STAT:QUES:INST:ISUM3:COND?",
            "STATUS:QUESTIONABLE:INSTRUMENT:ISUMMARY3:CONDITION?",
        ),
        (
            "STAT:OPER:INST:ISUM2:ENAB 2",
            "STATUS:OPERATION:INSTRUMENT:ISUMMARY2:ENABLE 2",
        ),
        (
            "STAT:QUES:INST:ISUM2:ENAB?",
            "STATUS:QUESTIONABLE:INSTRUMENT:ISUMMARY2:ENABLE?",
        ),
        ("*ESE 145", "*ESE 145"),
        ("*SRE?", "*SRE?"),
        ("STAT:QUES:ENAB 8", "STATUS:QUESTIONABLE:ENABLE 8"),
        ("DISP OFF", "DISPLAY OFF"),
        ("DISP:TEXT:CLE", "DISPLAY:TEXT:CLEAR"),
        ("INST:SEL CH3", "INSTRUMENT:SELECT CH3"),
        ("VOLT:STEP 0.1", "VOLTAGE:STEP 0.1"),
        ("*PSC 1", "*PSC 1"),
    ],
)
def test_other_forms_render(cat, text, wire):
    p = parse(cat, text)
    assert render(p.form, p.args) == wire


@pytest.mark.parametrize(
    "text",
    ["STAT:OPER:INST:ISUM4:COND?", "STAT:OPER:INST:ISUM0:COND?", "*ESE 256", "*SAV 31"],
)
def test_out_of_range(cat, text):
    refused(cat, text)


def test_no_argument_takes_nr3(cat):
    """NR3 is for the scope (Plan 2, Task 1): every 2230 number stays fixed decimal."""
    assert not [arg.name for _, _, form in forms(cat) for arg in form.args if arg.nr3]


@pytest.mark.parametrize(
    "entry_id,args,wire",
    [
        ("source.voltage.step", {"volts": 0.1}, "VOLTAGE:STEP 0.1"),
        ("source.voltage.step", {"volts": 30}, "VOLTAGE:STEP 30"),
        ("source.voltage.step", {"volts": 12.3456789}, "VOLTAGE:STEP 12.345679"),
        ("source.voltage.step", {"volts": 4e-7}, "VOLTAGE:STEP 0"),
        ("source.voltage.step", {"volts": 6e-7}, "VOLTAGE:STEP 0.000001"),
        ("source.current.step", {"amps": 0.0099999996}, "CURRENT:STEP 0.01"),
        ("source.current.step", {"amps": 0.123456789}, "CURRENT:STEP 0.123457"),
    ],
)
def test_2230_step_stays_fixed_decimal(cat, entry_id, args, wire):
    assert render(cat.entry(entry_id).set, args) == wire


@pytest.mark.parametrize("text", ["VOLT:STEP 1E-1", "CURR:STEP 1e-2", "VOLT:STEP MAX"])
def test_2230_step_still_refuses_exponents(cat, text):
    assert "plain decimal number" in refused(cat, text).reason


# The coverage matrix (tools/coverage.py)


def test_coverage_lists_every_entry_once(cat, capsys):
    from tools.coverage import main

    assert main([str(CATALOG)]) == 0
    rows = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("| `")
    ]
    assert sorted(row.split("`")[1] for row in rows) == sorted(
        e.header for e in cat.entries
    )


def test_coverage_states_each_form(cat, tmp_path):
    from tools.coverage import form_status

    def status(entry_id, kind):
        return form_status(cat, cat.entry(entry_id), kind)

    assert status("common.idn", "query") == "executable (PASSIVE)"
    assert status("common.idn", "set") == "-"
    assert status("source.voltage", "set") == "executable (CONFIGURE)"
    assert status("common.sav", "set") == f"internal: {SAV}"
    assert status("common.rst", "set") == f"refused: {RST}"
    assert status("system.error", "query") == f"internal: {WORKER}"
    assert status("output.pon", "query") == f"refused: {PON}"
    assert status("output.pon", "set") == f"refused: {PON}"
    # A set's bench record doesn't change its status (only queries need one).
    assert status("display.text", "set") == "executable (CONFIGURE)"
    assert status("display.text.clear", "set") == "executable (CONFIGURE)"
    # Every query the catalog doesn't refuse is verified now; one that isn't shows.
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    [idn] = [e for e in data["entries"] if e["id"] == "common.idn"]
    del idn["query"]["verified_on_bench"]
    path = tmp_path / "keithley2230.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = load_catalog(path)
    assert form_status(before, before.entry("common.idn"), "query") == "unverified"


def test_coverage_row(cat):
    from tools.coverage import coverage

    rows = coverage(cat).splitlines()
    assert rows[0] == "| Header | Page | Set | Query |"
    assert f"| `*SAV` | 2-24 | internal: {SAV} | - |" in rows


def test_coverage_cli(tmp_path):
    script = REPO / "tools" / "coverage.py"
    run = subprocess.run(
        [sys.executable, str(script), str(CATALOG)],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    assert "| `*IDN?` | 2-17 | - | executable (PASSIVE) |" in run.stdout.splitlines()
    usage = subprocess.run(
        [sys.executable, str(script)],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
    )
    assert usage.returncode == 2 and "usage" in usage.stderr
