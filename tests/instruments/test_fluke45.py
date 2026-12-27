"""The Fluke 45 dialect family: its model table and profiles, identity, notices and
catalog, and the meter class's conformance suite run against it.

The family runs as the server runs it, through the class's conformance rig
(``tests/meter/conformance.py``): a real InstrumentWorker over a SerialTransport
around a SimSerialPort and ``SimDMM4020`` on one fake clock.

The expected values come from the plan's effect table and the bench's lists of
verified queries (2026-12-13), not from the catalog: the catalog is what is
checked. Pages are the DMM4020 Users Manual's (077-0364-02) unless marked F45.
"""

import contextlib
import itertools
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_server as srv
from conftest import FakeClock
from mcp import Client
from meter.conformance import (
    CHECKS,
    MeterRig,
    Panel,
    meter_rig,
    meter_unit,
    run_conformance,
)
from meter_check import MeterLog, assert_meter_safe

from beamfind.app import App
from beamfind.catalog.index import load_index
from beamfind.catalog.index import search as search_index
from beamfind.catalog.model import ArgType, Form, load_catalog
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, parse, refusal, render
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError, untested_notice
from beamfind.instruments.fluke45 import (
    CHANGES_CURRENT_PATH,
    COMP,
    DB,
    DBPOWER,
    DISPLAYS_UNREAD,
    HOLD,
    HOLD_BEYOND_PROFILE,
    NEEDS_PROBE,
    NO_TOOL_ROUTE,
    ON_DMM4020,
    ON_FLUKE45,
    REL,
    Fluke45Family,
    stream_line,
)
from beamfind.instruments.loader import load_drivers
from beamfind.meter import mismatch as jack_record
from beamfind.server import build_server, current_session
from beamfind.sim import fluke45 as sim_module
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports import discovery
from beamfind.transports import open as opening
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    InstrumentRefused,
    TransportError,
)
from beamfind.transports.discovery import DeviceNode
from beamfind.workers import TAKEN_BACK, Health, Refused

pytestmark = pytest.mark.anyio

FAMILY = Fluke45Family
CATALOG = load_catalog(FAMILY.catalog_path())
IDN = {
    "DMM4020": "TEKTRONIX, DMM4020, 1234567, 2.5 D2.0",
    "8808A": "FLUKE, 8808A, 1234567, 2.5 D2.0",
    "45": "FLUKE, 45, 1234567, 1.0 D1.0",
}
DESIGN_SENTENCE = (
    "Check the first readings carefully. Resistance, continuity and diode tests"
    " pass current through the circuit. Current measurement can open or close it."
    " Report any refused command."
)


def make_sim(*, clock, serial, line_settings, **options):
    return SimDMM4020(
        clock=clock, serial=serial, line_settings=line_settings, **options
    )


def driver(**overrides) -> Fluke45Family:
    return FAMILY(meter_unit(FAMILY, **overrides))


def _line(sim, text: str) -> None:
    sim.receive_bytes(text.encode("ascii") + b"\r\n", sim._clock())


# The DMM4020's panel and power, as the bench showed them: in remote only S1 then
# SHIFT gives the panel back; a menu drops lines; the link cut is a meter off.
PANEL = Panel(
    enter_remote=lambda sim: _line(sim, "REMS"),
    in_remote=lambda sim: sim.state.remote != "local",
    take_back=lambda sim: (sim.press_s(1), sim.press_shift()),
    change=lambda sim: sim.turn("rate", "F"),
    power_cycle=lambda sim: sim.power_cycle(),
    open_menu=lambda sim: sim.open_menu(),
    close_menu=lambda sim: sim.close_menu(),
    drop_line=lambda sim: sim.next_line("ignore"),
    press_modifier=lambda sim: sim.turn("modifier", "HOLD"),
    switch_off=lambda sim: sim.mute(True),
    switch_on=lambda sim: sim.mute(False),
    setting="TRIGGER 1",
    other_setting="TRIGGER 2",
    query="FUNC1?",
    volts=lambda sim, value: sim.set_input("volts_dc", value),
    trigger=lambda sim, value: sim.turn("trigger", value),
    fix_range=lambda sim, code: sim.turn("range", code),
    move_lead=lambda sim, jack: sim.move_lead(jack),
    select=lambda sim, primary, secondary: (
        sim.turn("function", primary),
        secondary is not None and sim.turn("secondary", secondary),
    ),
)


# --- The class's conformance suite ----------------------------------------------------


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(FAMILY, make_sim, tmp_path=tmp_path, panel=PANEL, only=check)


# --- The model table, identity and notices ---------------------------------------------


@pytest.mark.parametrize("name", ["fluke45", "dmm4020", "fluke8808a"])
def test_models_map_to_profiles(name):
    assert load_drivers(None)[name] is FAMILY
    rows = {
        (row.idn_maker, row.idn_model): (row.profile, row.pid, row.bench_checked)
        for row in FAMILY.models
    }
    assert rows == {
        ("TEKTRONIX", "DMM4020"): ("dmm4020", None, frozenset({"2.5 D2.0"})),
        ("FLUKE", "8808A"): ("dmm4020", None, frozenset()),
        ("FLUKE", "45"): ("fluke45", None, frozenset()),
    }
    meter = driver(driver=name)
    assert meter.model == "fluke45"
    for model, reply in IDN.items():
        identity = meter.check_identity(reply)
        assert identity.row.idn_model == model
        assert identity.serial == "1234567"


@pytest.mark.parametrize("model", ["DMM4020", "8808A"])
def test_dmm4020_profile_compares_the_label_serial(model):
    meter = driver()
    for suffix in ("0", "5", "extra"):
        reply = IDN[model].replace("1234567", "1234567" + suffix)
        identity = meter.check_identity(f"*IDN?\n{reply}\n+1E+9")
        assert identity.serial == "1234567" and identity.firmware == "2.5 D2.0"
        [notice] = meter.connection_notes(identity)
        assert "*IDN?" in notice and "extra characters" in notice
        assert "first seven digits" in notice and "bench file" not in notice
        assert "power cycle" in notice and "unit" not in notice
        assert "1234567" + suffix not in notice
    assert meter.connection_notes(meter.check_identity(IDN[model])) == []


@pytest.mark.parametrize(
    ("bench", "field"),
    [("1234567", "12345605"), ("123456", "123456"), ("12345675", "12345675")],
)
def test_dmm4020_profile_refuses_a_wrong_label_serial(bench, field):
    for model in ("DMM4020", "8808A"):
        with pytest.raises(ToolError, match="seven digits.*label.*4-16"):
            driver(instrument_serial=bench).check_identity(
                IDN[model].replace("1234567", field)
            )


@pytest.mark.parametrize(
    "reply",
    [
        "FLUKE, 45, 12345675, 1.0 D1.0",
        "FLUKE, 45, 12345675, 2.5 D2.0",
        "FLUKE, DMM4020, 12345675, 2.5 D2.0",
        "TEKTRONIX, dmm4020, 12345675, 2.5 D2.0",
        "TEKTRONIX, DMM4020, 12345675, ",
        "TEKTRONIX, DMM4020, 12345675, 2.5, D2.0",
    ],
)
def test_extra_serial_digit_does_not_excuse_other_identity_failures(reply):
    with pytest.raises(ToolError):
        driver().check_identity(reply)


@pytest.mark.parametrize("at_start", [True, False])
async def test_extra_serial_digit_on_connection_and_after_bit_7(tmp_path, at_start):
    # The independent meter check expects the whole wire field to match.
    # Check the wire order here for the bench's longer field.
    rig = MeterRig(FAMILY, make_sim, tmp_path)
    rig.worker.start()
    try:
        if at_start:
            rig.sim.set_extra_serial_digit(0)
        await rig.initialize()
        first = await rig.status()
        assert first.serial == "1234567" and first.health is Health.OK
        assert rig.lines[:4] == ["*IDN?", "*ESR?", "*IDN?", "PRINT 0"]
        start = len(rig.lines)
        rig.sim.power_cycle()
        rig.sim.set_extra_serial_digit(5)
        again = await rig.status()
        assert rig.since(start)[:3] == ["*ESR?", "*IDN?", "PRINT 0"]
        assert again.serial == "1234567" and again.health is Health.OK
        for status, expected in ((first, at_start), (again, not at_start)):
            notices = [n for n in status.notes if "extra characters" in n]
            assert len(notices) == int(expected)
        assert not any("extra characters" in n for n in (await rig.status()).notes)
    finally:
        await rig.stop()


async def test_model_outside_table_refused_nothing_written(tmp_path):
    # Another make's Fluke 45 dialect meter, which the table doesn't list.
    with pytest.raises(ToolError, match="model '8846A' isn't one this driver lists"):
        driver().check_identity("FLUKE, 8846A, 1234567, 1.0")

    class Other(SimDMM4020):
        def _identity(self) -> str:
            return "FLUKE, 8846A, 1234567, 1.0"

    def other(**options):
        return Other(**options)

    async with meter_rig(FAMILY, other, tmp_path, initialize=False) as rig:
        rig.worker.initialize()
        with pytest.raises(Exception):  # noqa: B017 - the unit isn't usable
            await rig.run(lambda ctx: ctx.send("trigger", {"type": 1}), writes=True)
        assert rig.health is not Health.OK and rig.worker.state.identity is None
        reason = rig.worker.state.health_reason
        assert "meter: meter" in reason and "unit:" not in reason, reason
        # The opening clear and *IDN? alone: the setter never went out.
        assert rig.lines and set(rig.lines) == {"*IDN?"}, rig.lines


def test_unchecked_firmware_gets_the_standard_notice():
    meter = driver()
    checked = meter.check_identity(IDN["DMM4020"])
    assert FAMILY.untested(checked) is None
    for reply in (
        "TEKTRONIX, DMM4020, 1234567, 2.6 D2.0",  # a DMM4020 on other firmware
        IDN["8808A"],  # a model not checked on the bench
    ):
        identity = meter.check_identity(reply)
        assert FAMILY.untested(identity) == untested_notice(
            family="Fluke 45 dialect",
            checked="a DMM4020 on firmware 2.5 D2.0",
            identity=identity,
            sentence=DESIGN_SENTENCE,
            instrument="meter",
        )


def test_fluke45_profile_notice_names_the_range_table():
    meter = driver()
    for reply, firmware in (
        (IDN["45"], "1.0 D1.0"),  # a real Fluke 45 (F45 p. C-3)
        ("FLUKE, 45, 1234567, 2.5 D2.0", "2.5 D2.0"),  # a DMM4020 in its 45 mode
    ):
        notice = FAMILY.untested(meter.check_identity(reply))
        assert notice is not None
        assert f"this meter is model Fluke 45 on firmware {firmware}." in notice
        assert DESIGN_SENTENCE in notice
        assert "Range names come from the Fluke 45 manual's table" in notice
        assert (
            "a meter emulating a Fluke 45 may number its ranges its own way" in notice
        )


@pytest.mark.parametrize("repeats_ctrl_c", [True, False])
async def test_identity_sets_aside_stream_and_echo_lines(tmp_path, repeats_ctrl_c):
    meter = driver()
    # A meter with echo on repeats the line first; one streaming (PRINT) puts
    # readings anywhere, in format 1 or 2, one display or two, overload included.
    for reply in (
        f"*IDN?\n{IDN['DMM4020']}",
        f"+1.0123E-3 VDC\n{IDN['DMM4020']}\n+1E+9",
        f"*IDN?\n+1.0E+0 VDC,+2.5E-3 ADC\n{IDN['DMM4020']}\n+1 E-9",
    ):
        assert meter.check_identity(reply).row.idn_model == "DMM4020"
    for line in ("0", "1", "VDC", "FLUKE, 45, 1234567, 1.0 D1.0", "=>"):
        assert not stream_line(line), line
    # Two identities, or none, aren't one meter's.
    for reply in (f"{IDN['DMM4020']}\n{IDN['8808A']}", "*IDN?\n+1E+0"):
        with pytest.raises(ToolError, match="not one line naming maker"):
            meter.check_identity(reply)
    # Through the worker: echo on (a Fluke 45's factory setting, F45 p. 5-2) and readings
    # streaming at rate M, as PRINT 1 leaves them. The transport sets the readings
    # aside. The repeat of Ctrl-C shows it the echo, which it then drops from every
    # reply. If a meter doesn't repeat that, the family finds the echo of *IDN?.
    async with meter_rig(
        FAMILY,
        lambda **o: make_sim(echo=True, **o),
        tmp_path,
        initialize=False,
    ) as rig:
        if not repeats_ctrl_c:
            send = rig.sim._send
            rig.sim._send = lambda due, data: data == b"\x03" or send(due, data)
        rig.sim.turn("rate", "M")
        rig.sim.turn("print_rate", 1)
        rig.clock.sleep(10.0)  # readings have begun
        await rig.initialize()
        assert rig.health is Health.OK, rig.worker.state.health_reason
        assert (await rig.query("FUNC1?")).reply == "VDC"
        await rig.set("OHMS")  # no current function on: an ordinary setting
        assert rig.sim.state.function == "OHMS"


# --- The catalog ---------------------------------------------------------------------


@dataclass(frozen=True)
class Expected:
    effect: Effect
    status: str = "executable"  # or "internal" or "refused"
    refuse_when: frozenset[str] = frozenset()


def configure(*predicates: str | tuple[str, ...]) -> Expected:
    flat = [
        p
        for given in predicates
        for p in ((given,) if isinstance(given, str) else given)
    ]
    return Expected(Effect.CONFIGURE, refuse_when=frozenset(flat))


# The effect table's predicates: a display not read, a probe needed first (which a
# direct command never runs), a change to the current path.
CURRENT = (DISPLAYS_UNREAD, NEEDS_PROBE, CHANGES_CURRENT_PATH)
# A range-affecting operation meter_current_path can't send: on the Fluke 45
# profile, with current on, only the panel does it.
NO_ROUTE = (*CURRENT, NO_TOOL_ROUTE)
INTERNAL = Expected(Effect.CONFIGURE, "internal")
PASSIVE = Expected(Effect.PASSIVE)
FORBIDDEN = Expected(Effect.FORBIDDEN, "refused")

# Every form, by kind and wire, from the plan's effect table: a non-current function
# or a range-affecting operation (RANGE, AUTO, FIXED, REL, RELSET, RELCLR, MIN, MAX,
# MNMX, MNMXSET, MMCLR, DB, DBPOWER, DBCLR, MINSET, MAXSET) or a rate change is sent
# only where the effect table says CONFIGURE with no probe, for the displays read in
# the same sequence; the current mnemonics are
# CONFIGURE and internal; SAVE is DESTRUCTIVE and CALL ENERGIZE, both internal; *RST
# is internal and unused, ENERGIZE since it can leave a current function on; trigger
# types 1-3, *TRG and the modifiers that leave the range alone are plain CONFIGURE.
# A form a profile lacks refuses there (on_<profile>).
SETS = {
    "*CLS": INTERNAL,
    "*ESE": configure(),
    "*OPC": configure(),
    "*RST": Expected(Effect.ENERGIZE, "internal"),
    "*SRE": configure(),
    "*TRG": configure(),
    "AAC": INTERNAL,
    "AAC{d}": INTERNAL,
    "AACDC": INTERNAL,
    "ADC": INTERNAL,
    "ADC{d}": INTERNAL,
    "CLR{d}": configure(CURRENT),
    "CONT": configure(CURRENT),
    "DIODE": configure(CURRENT),
    "DIODE{d}": configure(CURRENT, ON_DMM4020),
    "FREQ": configure(CURRENT),
    "FREQ{d}": configure(CURRENT),
    "OHMS": configure(CURRENT),
    "OHMS{d}": configure(CURRENT),
    "WIRE{n}": configure(CURRENT, ON_FLUKE45),
    "VAC": configure(CURRENT),
    "VAC{d}": configure(CURRENT),
    "VACDC": configure(CURRENT),
    "VDC": configure(CURRENT),
    "VDC{d}": configure(CURRENT),
    "DB": configure(NO_ROUTE),
    "DBCLR": configure(CURRENT),
    "DBPOWER": configure(NO_ROUTE),
    "DBREF": configure(),
    "HOLD": configure(),
    "HOLDCLR": configure(),
    "HOLDTHRESH": configure(HOLD_BEYOND_PROFILE),
    "MAX": configure(NO_ROUTE),
    "MAXSET": configure(NO_ROUTE),
    "MIN": configure(NO_ROUTE),
    "MINSET": configure(NO_ROUTE),
    "MNMX": configure(NO_ROUTE, ON_FLUKE45),
    "MNMXSET": configure(NO_ROUTE, ON_FLUKE45),
    "MMCLR": configure(CURRENT),
    "REL": configure(NO_ROUTE),
    "RELCLR": configure(CURRENT),
    "RELSET": configure(NO_ROUTE),
    "AUTO": configure(CURRENT),
    "FIXED": configure(NO_ROUTE),
    "RANGE": configure(CURRENT),
    "RATE": configure(CURRENT),
    "COMP": configure(),
    "COMPCLR": configure(),
    "COMPHI": configure(),
    "COMPLO": configure(),
    "TRIGGER": configure(),
    "FORMAT": INTERNAL,
    "PRINT": Expected(Effect.CONFIGURE, "internal", frozenset({ON_FLUKE45})),
    "REMS": INTERNAL,
    "LOCS": INTERNAL,
    "RWLS": FORBIDDEN,
    "LWLS": FORBIDDEN,
    "SAVE": Expected(Effect.DESTRUCTIVE, "internal", frozenset({ON_FLUKE45})),
    "CALL": Expected(Effect.ENERGIZE, "internal", frozenset({ON_FLUKE45})),
}
QUERIES = {
    "*ESE?": PASSIVE,
    "*ESR?": INTERNAL,  # reading it clears it
    "*IDN?": PASSIVE,
    "*OPC?": PASSIVE,
    "*SRE?": PASSIVE,
    "*STB?": PASSIVE,
    "*TST?": FORBIDDEN,
    "FUNC{n}?": PASSIVE,
    "DBREF?": PASSIVE,
    "HOLDTHRESH?": PASSIVE,
    "MOD?": PASSIVE,
    "RELSET?": PASSIVE,
    "AUTO?": PASSIVE,
    "RANGE{n}?": PASSIVE,
    "RATE?": PASSIVE,
    "MEAS?": Expected(Effect.PASSIVE, "internal"),
    "MEAS{n}?": Expected(Effect.PASSIVE, "internal"),
    "VAL?": PASSIVE,
    "VAL{n}?": PASSIVE,
    "COMP?": PASSIVE,
    "TRIGGER?": PASSIVE,
    "FORMAT?": PASSIVE,
    "SERIAL?": PASSIVE,
}
# The set forms each profile lacks (F45 pp. 5-22 to 5-29). A Fluke 45 has
# MIN and MAX and a panel print mode (p. 5-3), but no MNMX or PRINT command.
# Only the Fluke 45 profile has the secondary diode test (p. 5-22).
ABSENT = {
    "dmm4020": {"DIODE{d}"},
    "fluke45": {"WIRE{n}", "MNMX", "MNMXSET", "PRINT", "SAVE", "CALL"},
}


def forms(kind: str) -> dict[str, Form]:
    return {
        form.wire: form
        for entry in CATALOG.entries
        if (form := getattr(entry, kind)) is not None
    }


def status(form: Form) -> str:
    if form.refused is not None:
        return "refused"
    return "internal" if form.internal is not None else "executable"


def test_classes():
    for kind, expected in (("set", SETS), ("query", QUERIES)):
        found = forms(kind)
        assert found.keys() == expected.keys(), kind
        for wire, form in found.items():
            assert (form.effect, status(form), frozenset(form.refuse_when)) == (
                expected[wire].effect,
                expected[wire].status,
                expected[wire].refuse_when,
            ), wire
    # On both profiles, with no current function on: a set form is sent there
    # unless the profile lacks it, and refused, naming why, if it does.
    for profile, absent in ABSENT.items():
        live = {
            **dict.fromkeys(NO_ROUTE, False),
            ON_FLUKE45: profile == "fluke45",
            ON_DMM4020: profile == "dmm4020",
            HOLD_BEYOND_PROFILE: False,
        }
        for wire, form in forms("set").items():
            parsed = ParsedCommand(None, "set", form, {}, wire)  # type: ignore[arg-type]
            reason = refusal(parsed, live)
            assert (reason is not None) is (wire in absent), (profile, wire, reason)
        # Any of the table's predicates true, or not established, refuses every
        # form that depends on it, on either profile.
        for value in (True, None):
            for predicate in NO_ROUTE:
                for wire, form in forms("set").items():
                    if predicate in form.refuse_when:
                        parsed = ParsedCommand(None, "set", form, {}, wire)  # type: ignore[arg-type]
                        reason = refusal(parsed, {**live, predicate: value})
                        assert reason is not None, (wire, predicate)


def test_forbidden_and_internal_forms_carry_their_reasons():
    for kind in ("set", "query"):
        for wire, form in forms(kind).items():
            if form.effect is Effect.FORBIDDEN:
                assert form.refused and form.refused.strip(), wire
            reasons = [form.internal] if form.internal else []
            reasons += [form.refuse_when[p] for p in NO_ROUTE if p in form.refuse_when]
            for reason in reasons:
                # A reason names what to use instead, by the unit's own name.
                assert "<unit>_" in reason or "bench_" in reason or "panel" in reason, (
                    wire,
                    reason,
                )
                assert "meter_" not in reason, (wire, reason)
    for wire in ("AAC", "AAC{d}", "AACDC", "ADC", "ADC{d}"):
        reason = forms("set")[wire].internal
        assert "<unit>_configure" in reason and "<unit>_current_path" in reason, wire
    for wire in ("MEAS?", "MEAS{n}?", "*ESR?"):
        assert "<unit>_" in forms("query")[wire].internal, wire
    # The direct tools refuse them, with that reason.
    for text in ("ADC", "AAC2", "*RST", "SAVE 1", "CALL 1", "PRINT 0", "REMS"):
        assert parse(CATALOG, text).form.internal, text
    refused = {
        form.wire: form.refused
        for kind in ("set", "query")
        for form in forms(kind).values()
    }
    for text in ("RWLS", "LWLS", "*TST?"):
        with pytest.raises(CommandRefused) as caught:
            parse(CATALOG, text)
        assert refused[text] and refused[text] in str(caught.value), text


def test_trigger_takes_one_to_three():
    for value in (1, 2, 3):
        parsed = parse(CATALOG, f"TRIGGER {value}")
        assert render(parsed.form, {"type": value}) == f"TRIGGER {value}"
    # Types 4 and 5 trigger from the rear input; none is outside the meter's own.
    for value in (0, 4, 5):
        with pytest.raises(CommandRefused):
            parse(CATALOG, f"TRIGGER {value}")


# The queries the bench answered on 2026-12-13, by profile, exactly; COMP? on
# neither (the bench only saw it refused, with compare off).
VERIFIED = {
    "dmm4020": {
        "*IDN?",
        "SERIAL?",
        "*ESR?",
        "*STB?",
        "*SRE?",
        "*ESE?",
        "*OPC?",
        "FUNC1?",
        "FUNC2?",
        "RANGE1?",
        "RANGE2?",
        "AUTO?",
        "RATE?",
        "TRIGGER?",
        "FORMAT?",
        "MOD?",
        "HOLDTHRESH?",
        "DBREF?",
        "RELSET?",
        "VAL?",
        "VAL1?",
        "VAL2?",
        "MEAS?",
        "MEAS1?",
        "MEAS2?",
    },
    "fluke45": {
        "*IDN?",
        "SERIAL?",
        "*ESR?",
        "*STB?",
        "*OPC?",
        "FUNC1?",
        "FUNC2?",
        "RANGE1?",
        "AUTO?",
        "RATE?",
        "TRIGGER?",
        "FORMAT?",
        "MOD?",
        "HOLDTHRESH?",
        "DBREF?",
        "VAL?",
        "VAL1?",
        "MEAS?",
        "MEAS1?",
    },
}


def query_texts() -> dict[str, Form]:
    """Every text a query form renders to, each infix at each of its values."""
    texts = {}
    for entry in CATALOG.entries:
        form = entry.query
        if form is None or form.refused is not None:
            continue
        names = sorted(entry.infixes)
        ranges = [
            range(low, high + 1) for low, high in (entry.infixes[n] for n in names)
        ]
        for values in itertools.product(*ranges):
            texts[render(form, dict(zip(names, values)))] = form
    return texts


def test_profile_verification_matches_the_bench_lists():
    texts = query_texts()
    assert "COMP?" in texts and "*TST?" not in texts  # refused, never sent
    for profile, verified in VERIFIED.items():
        sent = {
            text
            for text, form in texts.items()
            if CATALOG.unverified(form, text, profile) is None
        }
        assert sent == verified, (profile, sorted(sent ^ verified))
    # Only those profiles: a profile the table doesn't name verifies nothing.
    assert {row.profile for row in FAMILY.models} == VERIFIED.keys()
    for form in forms("query").values():
        assert form.verified_by_profile.keys() <= VERIFIED.keys()
        assert form.verified_on_bench is None


def _longest(arg) -> object:
    match arg.type:
        case ArgType.INT:
            return int(max(abs(arg.min), abs(arg.max)) * (1 if arg.min >= 0 else -1))
        case ArgType.NUMBER:
            return -1.2345678e-10
        case ArgType.ENUM:
            return max(arg.values, key=len)
    raise AssertionError(f"no longest value for {arg}")


def test_one_command_per_line_within_the_length_limit():
    limit = FAMILY.line_framing.max_line_bytes
    assert limit == 50
    for entry in CATALOG.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None or form.refused is not None:
                continue
            infixes = {name: high for name, (_, high) in entry.infixes.items()}
            args = {arg.name: _longest(arg) for arg in form.args}
            text = render(form, infixes | args)
            assert ";" not in text and len(text.encode("ascii")) <= limit, text
            # And it parses back to its own entry, one command.
            assert parse(CATALOG, text).entry is entry, text
    # Several commands on one line are refused before anything is sent.
    with pytest.raises(CommandRefused, match="one command per call"):
        parse(CATALOG, "VDC;*IDN?")


# --- Fixes from review ---------------------------------------------------------------


def fake_ctx(profile: str, replies: dict[str, object]):
    """A sequence context that answers ``ctx.query`` from ``replies`` (a reply, or
    an exception to raise), keyed by the text the query renders to."""

    def query(entry_id, args=None):
        text = render(CATALOG.entry(entry_id).query, args or {})
        reply = replies[text]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    return SimpleNamespace(unit=SimpleNamespace(profile=profile), query=query)


def test_a_refused_secondary_with_data_lines_is_unknown():
    meter = driver()
    meter._stream_stopped = True  # as the connect sequence leaves it
    clr2 = parse(CATALOG, "CLR2")
    # A bare !> is the bench's answer with no secondary on: nothing current, so
    # CLR2 goes.
    for lines in ((),):
        ctx = fake_ctx(
            "dmm4020",
            {"FUNC1?": "VDC", "FUNC2?": InstrumentRefused("FUNC2?", "!>", lines)},
        )
        live = meter.live_predicates(ctx, clr2)
        assert live[DISPLAYS_UNREAD] is False and refusal(clr2, live) is None, lines
    # Any line before the !> isn't that answer (with echo on, the transport has
    # already dropped the one echo): the secondary is unknown, so CLR2 (which may
    # leave a current function) is refused.
    for lines in (
        ("ADC",),
        ("FUNC2?", "ADC"),
        ("VDC",),
        ("FUNC2?",),
        ("+1.0E+0 VDC", "FUNC2?"),
    ):
        ctx = fake_ctx(
            "dmm4020",
            {"FUNC1?": "VDC", "FUNC2?": InstrumentRefused("FUNC2?", "!>", lines)},
        )
        live = meter.live_predicates(ctx, clr2)
        assert live[DISPLAYS_UNREAD] is True, lines
        assert refusal(clr2, live) == clr2.form.refuse_when[DISPLAYS_UNREAD], lines


async def test_a_trigger_waits_out_the_slowest_first_reading(tmp_path):
    # The first *TRG after a change to trigger type 2 takes about 2.7 s, and one
    # just after a function change waits for the first reading (5.5 s here).
    for setup in (
        lambda ctx: ctx.send("trigger", {"type": 2}),
        lambda ctx: (ctx.send("function.vdc"), ctx.send("trigger", {"type": 2})),
    ):
        async with meter_rig(FAMILY, make_sim, tmp_path) as rig:

            def triggered(ctx, setup=setup):
                setup(ctx)
                ctx.send("common.trg")

            await rig.run(triggered, writes=True)
            assert rig.health is Health.OK, rig.worker.state.health_reason
            # Then the worker's error read.
            assert rig.lines[-2:] == ["*TRG", "*ESR?"]


@pytest.mark.parametrize("model, profile", [("DMM4020", "dmm4020"), ("45", "fluke45")])
async def test_hold_threshold_four_only_on_the_dmm4020_profile(
    tmp_path, model, profile
):
    def judged(text):
        def sequence(ctx):
            parsed = parse(CATALOG, text)
            return refusal(parsed, rig.driver.live_predicates(ctx, parsed))

        return sequence

    async with meter_rig(
        FAMILY, lambda **o: make_sim(model=model, **o), tmp_path
    ) as rig:
        assert rig.worker.state.profile == profile
        for value in (1, 3):
            assert await rig.run(judged(f"HOLDTHRESH {value}")) is None
        four = await rig.run(judged("HOLDTHRESH 4"))
        if profile == "dmm4020":
            assert four is None
        else:
            assert four is not None and "1 to 3" in four, four


# Each numbered spelling the index folds into a <n> or <d> header, with the header
# of the entry it belongs to.
SPELLINGS = {
    "FUNC1?": "FUNC<n>?",
    "FUNC2?": "FUNC<n>?",
    "RANGE1?": "RANGE<n>?",
    "RANGE2?": "RANGE<n>?",
    "VAL1?": "VAL<n>?",
    "VAL2?": "VAL<n>?",
    "MEAS1?": "MEAS<n>?",
    "MEAS2?": "MEAS<n>?",
    "WIRE2": "WIRE<n>",
    "WIRE4": "WIRE<n>",
    "CLR2": "CLR2",
    "DIODE2": "DIODE2",
    "VDC2": "VDC2",
    "AAC2": "AAC2",
}


@pytest.mark.parametrize("spelling", list(SPELLINGS))
def test_command_search_finds_each_numbered_spelling(spelling):
    # As command_search searches: the index, with the catalog's descriptions.
    index = load_index(FAMILY.index_path())
    descriptions = {entry.header: entry.description for entry in CATALOG.entries}
    hits = search_index(index, spelling, 10, descriptions)
    assert hits and hits[0].header == SPELLINGS[spelling], [h.header for h in hits]


def test_a_missing_profile_is_named_before_the_current_guard():
    # On a profile without the form, the refusal says so, not which tools to use.
    for text, profile in (
        ("WIRE2", "fluke45"),
        ("MNMX", "fluke45"),
        ("MNMXSET 1,2", "fluke45"),
        ("DIODE2", "dmm4020"),
    ):
        parsed = parse(CATALOG, text)
        live = {
            **dict.fromkeys(NO_ROUTE, True),
            ON_FLUKE45: profile == "fluke45",
            ON_DMM4020: profile == "dmm4020",
        }
        named = ON_FLUKE45 if profile == "fluke45" else ON_DMM4020
        assert next(iter(parsed.form.refuse_when)) == named, text
        reason = refusal(parsed, live)
        assert reason == parsed.form.refuse_when[named], (text, reason)
        assert "<unit>_" not in reason, (text, reason)


def test_open_transport_finds_the_cable_and_passes_the_stream_test(monkeypatch):
    unit = meter_unit(FAMILY)
    found = []
    node = DeviceNode(Path("/dev/ttyUSB3"), "3-2.4", "0403", "6001", "A1B2C3D4")

    def find(vid, pid, usb_serial, **kwargs):
        found.append((vid, pid, usb_serial))
        return node

    opened = []
    monkeypatch.setattr(discovery, "find_serial", find)
    monkeypatch.setattr(
        opening,
        "open_serial_port",
        lambda node, settings: opened.append((node, settings)) or "port",
    )
    transport = FAMILY.open_transport(unit)
    assert found == [("0403", "6001", "A1B2C3D4")]
    settings = FAMILY.line_settings_for(unit)
    assert transport.settings == settings
    assert (transport.node, transport.usb_path) == ("/dev/ttyUSB3", "3-2.4")
    assert transport._stream_line is stream_line
    assert opened == []  # nothing is opened until the worker opens it
    assert transport._open_port() == "port"
    assert opened == [(node, settings)]
    # No cable with those IDs and serial: a TransportError, naming them.
    monkeypatch.setattr(discovery, "find_serial", lambda *a, **k: None)
    with pytest.raises(TransportError, match="0403:6001 with serial 'A1B2C3D4'"):
        FAMILY.open_transport(unit)


# --- The session: the stream, remote, the hand-back and FUNC2? --------------------------


def _setters(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.endswith("?")]


def _answer(rig, text: str) -> str:
    """Send ``text`` straight to the simulated meter, past the worker (idle), and
    return its prompt."""
    _line(rig.sim, text)
    rig.clock.sleep(0.5)
    return rig.sim.output(rig.clock.monotonic(), rig.settings).decode().split()[-1]


async def test_print_is_turned_off_at_connect_and_after_bit_7(tmp_path):
    # Streaming at connect: PRINT 0 after *ESR? and before LOCS, the first result
    # says so, and readings are plain replies from then on.
    async with meter_rig(FAMILY, make_sim, tmp_path, initialize=False) as rig:
        rig.sim.turn("rate", "M")
        rig.sim.turn("print_rate", 1)
        rig.clock.sleep(10.0)
        identity = rig.sim._identity

        def slow_identity():  # readings stream while *IDN? is answered
            rig.clock.sleep(1.0)
            return identity()

        rig.sim._identity = slow_identity
        await rig.initialize()
        rig.sim._identity = identity
        lines = rig.lines
        assert lines.index("*ESR?") < lines.index("PRINT 0") < lines.index("LOCS")
        assert rig.sim.state.print_rate == 0
        first = await rig.query("FUNC1?")
        assert any("sending readings unasked" in n for n in first.notes), first.notes
        assert stream_line((await rig.query("VAL?")).reply)
        assert (await rig.query("RELSET?")).reply == "+0.E+0"
        # Bit 7: the panel turned PRINT on, then the power switch.
        rig.sim.turn("print_rate", 1)
        rig.sim.power_cycle()
        count = len(rig.lines)
        await rig.query("FUNC1?")
        assert rig.since(count)[:3] == ["*ESR?", "*IDN?", "PRINT 0"]
        assert rig.sim.state.print_rate == 0
        assert stream_line((await rig.query("VAL?")).reply)
    # In any trigger type: with type 5 set at the panel, PRINT 0 still goes and is
    # taken, and the meter keeps PRINT's and FORMAT's limits there.
    async with meter_rig(FAMILY, make_sim, tmp_path, initialize=False) as rig:
        rig.sim.turn("trigger", 5)
        rig.sim.turn("print_rate", 2)
        await rig.initialize()
        assert "PRINT 0" in rig.lines and rig.sim.state.print_rate == 0
        assert [_answer(rig, t) for t in ("PRINT 3", "FORMAT 3", "FORMAT 0")] == [
            "!>"
        ] * 3
        assert [_answer(rig, t) for t in ("FORMAT 1", "FORMAT 2", "PRINT 0")] == [
            "=>"
        ] * 3
    # A stream that can't be stopped: readings are refused, with how to stop it,
    # and never sent; everything else still reads.
    async with meter_rig(FAMILY, make_sim, tmp_path, initialize=False) as rig:

        def refuse(args, t):
            raise sim_module._execution_error()

        rig.sim._settings["PRINT"] = refuse
        await rig.initialize()
        assert rig.health is Health.OK
        for text in ("VAL?", "RELSET?"):
            with pytest.raises(ToolError, match="print-only mode off"):
                await rig.query(text)
            assert text not in rig.lines
        result = await rig.query("FUNC1?")
        assert any("refused PRINT 0" in n for n in result.notes), result.notes
    # The Fluke 45 profile has no PRINT. Here the line is quiet so readings go.
    async with meter_rig(
        FAMILY, lambda **o: make_sim(model="45", **o), tmp_path
    ) as rig:
        assert "PRINT 0" not in rig.lines
        assert stream_line((await rig.query("VAL?")).reply)


async def test_trigger_4_or_5_sends_no_rems(tmp_path):
    for trigger in (4, 5):
        async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
            rig.sim.turn("trigger", trigger)
            count = len(rig.lines)
            await rig.set("RATE M")
            lines = rig.since(count)
            assert "RATE M" in lines, lines
            assert "REMS" not in lines and "LOCS" not in lines, lines
            assert rig.sim.state.rate == "M" and rig.sim.state.remote == "local"
    # Trigger type 1, for contrast: remote for the change, then local again.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        count = len(rig.lines)
        await rig.set("RATE M")
        lines = rig.since(count)
        assert lines.index("REMS") < lines.index("RATE M") < lines.index("LOCS")


async def test_the_hand_back_sends_locs(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        assert rig.worker.state.remote == "held" and rig.sim.state.remote == "remote"
        count = len(rig.lines)
        rig.hold = "free"
        assert rig.worker.request_hand_back()
        await rig.settle()
        lines = rig.since(count)
        assert lines[0] == "*ESR?" and "LOCS" in lines, lines
        assert _setters(lines) == ["LOCS"], lines
        assert rig.worker.state.remote == "local" and rig.sim.state.remote == "local"
        assert rig.worker.takeovers() == 0
    # After a power cycle the meter is local already: nothing more after *ESR?.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        rig.sim.power_cycle()
        count = len(rig.lines)
        rig.hold = "free"
        assert rig.worker.request_hand_back()
        await rig.settle()
        # The hand-back read *ESR? alone; the settling call then identified the
        # meter again before anything else (and read its errors).
        assert rig.since(count) == ["*ESR?", "*IDN?", "*ESR?"]
        assert rig.worker.state.remote == "local"
        assert rig.worker.takeovers() == 1  # it was held: the power switch
        # The next sequence stops the stream before anything else.
        count = len(rig.lines)
        await rig.query("FUNC1?")
        assert rig.since(count)[:2] == ["*ESR?", "PRINT 0"]


async def test_status_explains_the_expected_func2_bit_without_hiding_errors(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        status = await rig.status()
        assert status.esr == 16
        [note] = [n for n in status.notes if "FUNC2?" in n]
        assert "16" in note and "expected" in note and "secondary display" in note

        def error_during_status(n):
            rig.sim.state.esr |= 32 if rig.sim.state.secondary is None else 16

        rig.after_reply("function.query", error_during_status)
        status = await rig.status()
        assert status.esr == 48 and any("bit 5" in n for n in status.notes)
        rig.sim.turn("secondary", "VAC")
        status = await rig.status()
        assert status.esr == 16 and any("execution error" in n for n in status.notes)
        assert not any("FUNC2?" in n for n in status.notes)


async def test_only_the_bench_refusal_of_func2_means_no_secondary(tmp_path):
    meter = driver()

    def answering(outcome):
        def query(entry, args=None, **_):
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return SimpleNamespace(query=query)

    # A bare !> is the bench's answer with no secondary (with echo on, the
    # transport has dropped the one echo of FUNC2? before it). Any line before it
    # (another echo, a blank or control line, a reading), a reply over its cap,
    # ?>, a lost prompt and a name the family doesn't know are unknown; so is a
    # bare !> while the stream filter may have set a line of the reply aside.
    meter._stream_stopped = True
    assert meter._function(answering(InstrumentRefused("FUNC2?", "!>")), 2) == "off"
    for outcome in (
        InstrumentRefused("FUNC2?", "!>", ("VAC",)),
        InstrumentRefused("FUNC2?", "!>", ("FUNC2?",)),
        InstrumentRefused("FUNC2?", "!>", ("",)),
        InstrumentRefused("FUNC2?", "!>", ("  ",)),
        InstrumentRefused("FUNC2?", "!>", ("\x00\x1b",)),
        InstrumentRefused("FUNC2?", "!>", ("+1E+0 ERROR",)),
        InstrumentRefused("FUNC2?", "!>", ("+1.234E-3 VDC",)),
        ContractViolation("reply of 81 bytes is over its 64-byte cap"),
        InstrumentRefused("FUNC2?", "?>"),
        "PERIOD",
    ):
        assert meter._function(answering(outcome), 2) is None, outcome
    meter._stream_stopped = False
    assert meter._function(answering(InstrumentRefused("FUNC2?", "!>")), 2) is None
    meter._stream_stopped = True
    # A reply that answers is known only as exactly one printable line naming a
    # function; any other shape is unknown, on either display.
    for display in (1, 2):
        assert meter._function(answering("VAC"), display) == "VAC"
        for reply in (
            "VAC\n",  # a blank line after it
            "VAC\n ",
            "VAC\n\x1b",  # a control line after it
            "VAC\nVDC",  # two lines
            "VAC\x0b",  # a control character on its line
            "\x1bVAC",
            "vac",  # not a mnemonic the meter sends
            "",
        ):
            assert meter._function(answering(reply), display) is None, reply
    with pytest.raises(AmbiguousIO):
        meter._function(answering(AmbiguousIO("read", "FUNC2?", "no prompt")), 2)
    # Through the worker, on the comparison's route: no secondary is "off", and
    # its !> isn't reported as an execution error; ?> leaves it unknown.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        result = await rig.query("FUNC1?")
        assert rig.driver.remembered.secondary.on is False
        assert not any("bit 4" in n for n in result.errors + result.notes), result

        def not_understood():
            raise sim_module._command_error()

        rig.sim._secondary = not_understood
        result = await rig.query("FUNC1?")
        # Read as unknown; the remembered "off" stands until it reads again.
        assert rig.driver._last_read.secondary.on is None
        assert rig.driver.remembered.secondary.on is False
        assert any("bit 5" in n for n in result.errors), result.errors
    # An execution error with no expected refusal before it is reported.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("secondary", "VAC")

        def refused_wire(ctx):
            with rig.driver.reading(ctx), pytest.raises(InstrumentRefused):
                ctx.send("function.wires", {"n": 4})  # not in DC volts
            return SimpleNamespace(notes=[])

        result = await rig.run(refused_wire)
        assert any("bit 4" in n for n in result.notes), result.notes


async def test_an_answer_missing_from_a_read_back_is_nobodys_change(tmp_path):
    # Held; RANGE1? gives nothing usable in the read-back of RANGE 3. The 3 that the
    # next change reads is Beamfind's own, not the user's.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("RANGE 2")
        queries = rig.sim._queries
        range_, format_ = queries["RANGE1?"], queries["FORMAT?"]
        replies = iter(["2", "?"])
        queries["RANGE1?"] = lambda t: next(replies, None) or range_(t)
        await rig.set("RANGE 3")
        assert next(replies, None) is None
        await rig.set("TRIGGER 2")
        assert rig.worker.takeovers() == 0

        # FORMAT? is refused in the read-back of RATE F, and then the user takes the
        # panel and turns the function. Nothing reads on and takes that for known.
        def refused(t):
            queries["FORMAT?"] = format_
            rig.after_reply("modifier.dbref", at_the_panel)
            raise sim_module._execution_error()

        def at_the_panel(_):
            if rig.sim.state.function != "OHMS":
                PANEL.take_back(rig.sim)
                rig.sim.turn("function", "OHMS")

        def rated(args, t, rate=rig.sim._settings["RATE"]):
            queries["FORMAT?"] = refused
            return rate(args, t)

        rig.sim._settings["RATE"] = rated
        await rig.set("RATE F")
        assert rig.sim.state.function == "OHMS"
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 1")
        assert rig.worker.takeovers() == 1
    # An answer that never can be used doesn't pass for a change during a reading.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim._queries["FORMAT?"] = lambda t: "?"
        await rig.set("TRIGGER 2")
        result = await rig.read()
        assert result.readings and not result.partial, result.reason


@pytest.mark.parametrize("goes_on", [False, True])
async def test_a_change_never_read_back_never_hides_a_takeover(tmp_path, goes_on):
    # Held; a change the meter refuses (!>): the baseline stands, read back after
    # it, so a panel change after it is a takeover and the next change sends no
    # setter.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")

        def refuse(args, t):
            raise sim_module._execution_error()

        rate = rig.sim._settings["RATE"]
        rig.sim._settings["RATE"] = refuse
        with pytest.raises(ToolError):
            await rig.set("RATE M")
        rig.sim._settings["RATE"] = rate  # the panel's own key works
        if goes_on:
            await rig.set("TRIGGER 1")  # nothing is owed: the next change goes
            assert rig.worker.takeovers() == 0
        PANEL.take_back(rig.sim)
        PANEL.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        await rig.settle()
        assert _setters(rig.since(count)) == ["LOCS"], rig.since(count)
        assert rig.worker.takeovers() == 1
    # Held; the meter goes silent as a change goes, so it is never read back: the
    # next comparison, on the link opened again, can't rule a panel change out.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        rate = rig.sim._settings["RATE"]

        def silent(args, t):
            rate(args, t)
            rig.sim.mute(True)

        rig.sim._settings["RATE"] = silent
        with pytest.raises(Exception):  # noqa: B017 - it went silent
            await rig.set("RATE M")
        assert rig.health is Health.ABSENT
        rig.sim._settings["RATE"] = rate
        rig.sim.mute(False)
        PANEL.take_back(rig.sim)
        rig.sim.turn("rate", "S")
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        assert "TRIGGER 2" not in rig.since(count), rig.since(count)
        assert rig.worker.takeovers() == 1
    # Held; Touch Hold set, and MOD? can't be read after it. The user then clears it
    # at the panel, so MOD? reads as it did before the change. Unread isn't unchanged.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        modifiers = rig.sim._queries["MOD?"]
        rig.sim._queries["MOD?"] = lambda t: "?"
        await rig.set("HOLD")
        rig.sim._queries["MOD?"] = modifiers
        PANEL.take_back(rig.sim)
        rig.sim.turn("modifier", "HOLDCLR")
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        assert "TRIGGER 2" not in rig.lines
        assert rig.worker.takeovers() == 1
    # Not held: a refused change goes on as before, with no takeover.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim._settings["RATE"] = refuse
        with pytest.raises(ToolError):
            await rig.set("RATE M")
        await rig.set("TRIGGER 2")
        assert rig.worker.takeovers() == 0


async def test_a_failed_recovery_while_held_is_a_takeover(tmp_path):
    # Held; the user takes the panel back and opens a menu; a read loses its
    # prompt, and recovery's *IDN? is dropped too (the menu still open). The menu
    # closed and a setting changed at the panel, the next change is refused as
    # taken back, with no setter sent.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        PANEL.take_back(rig.sim)
        rig.sim.open_menu()
        with pytest.raises(AmbiguousIO):
            await rig.query("FUNC1?")
        assert rig.health is Health.ABSENT
        assert rig.worker.takeovers() == 1
        rig.sim.close_menu()
        PANEL.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        lines = rig.since(count)
        assert set(_setters(lines)) <= {"LOCS"}, lines


async def test_a_setting_unread_after_a_lost_answer_ends_the_hold(tmp_path):
    # Held; the user takes the panel back and sets Touch Hold, a read loses its
    # answer, and the meter refuses MOD? when recovery compares the settings.
    # Unread isn't unchanged.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        modifiers = rig.sim._queries["MOD?"]

        def refuse(t):
            rig.sim._queries["MOD?"] = modifiers  # once
            raise sim_module._execution_error()

        def at_the_panel(count):
            if count == 1:
                PANEL.take_back(rig.sim)
                PANEL.press_modifier(rig.sim)
                rig.sim._queries["MOD?"] = refuse
                PANEL.drop_line(rig.sim)

        rig.after_reply("common.esr", at_the_panel)
        with pytest.raises(AmbiguousIO):
            await rig.query("FUNC1?")
        assert rig.worker.takeovers() == 1


async def test_a_reconnect_while_held_keeps_the_baseline(tmp_path):
    # Held; the cable unplugged (no recovery: the device went away), a setting
    # changed at the panel meanwhile: the link opened again compares with what
    # Beamfind last read, so the change is a takeover and no setter goes.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        rig.sim.gone = True
        with pytest.raises(Exception):  # noqa: B017 - it went away
            await rig.query("FUNC1?")
        assert rig.health is Health.ABSENT
        assert rig.worker.takeovers() == 0
        rig.sim.gone = False
        PANEL.take_back(rig.sim)
        PANEL.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        assert "TRIGGER 2" not in rig.since(count), rig.since(count)
        assert rig.worker.takeovers() == 1


async def test_a_reconnect_while_held_forgets_the_wire_mode_as_sent(tmp_path):
    # The baseline is kept across a held reconnect, but the wire mode as last sent
    # is unknown after any reconnect: the panel may have changed it meanwhile.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.configure(function="OHMS", wires=4)
        assert rig.driver.wire_mode_as_sent == 4
        rig.sim.gone = True
        with pytest.raises(Exception):  # noqa: B017 - it went away
            await rig.query("FUNC1?")
        assert rig.health is Health.ABSENT
        rig.sim.gone = False
        status = await rig.status()
        assert status.wire_mode_as_sent is None
        assert status.configuration.primary.function == "OHMS"
        assert rig.worker.takeovers() == 0  # nothing else changed: the hold stays


async def test_a_direct_trg_never_takes_remote(tmp_path):
    # *TRG changes no setting: in trigger type 2, local, it goes with no REMS or
    # LOCS around it, and no read-back of the comparison after it.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("trigger", 2)
        count = len(rig.lines)
        await rig.set("*TRG")
        lines = rig.since(count)
        assert "*TRG" in lines, lines
        assert "REMS" not in lines and "LOCS" not in lines, lines
        assert lines.count("FUNC1?") == 1, lines  # the comparison's read alone
        assert rig.sim.state.remote == "local"
        # Any other change in trigger type 2 still takes remote for itself.
        count = len(rig.lines)
        await rig.set("RATE M")
        lines = rig.since(count)
        assert lines.index("REMS") < lines.index("RATE M") < lines.index("LOCS")


async def test_a_recovery_stops_the_stream_again(tmp_path):
    # After a lost prompt and a recovery that answered, the next sequence sends
    # PRINT 0 again before anything else: the stream may have been turned on at
    # the panel meanwhile.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        PANEL.drop_line(rig.sim)
        with pytest.raises(AmbiguousIO):
            await rig.query("FUNC1?")
        assert rig.health is Health.OK
        count = len(rig.lines)
        await rig.query("FUNC1?")
        assert rig.since(count)[:2] == ["*ESR?", "PRINT 0"], rig.since(count)
        assert stream_line((await rig.query("VAL?")).reply)


@pytest.mark.parametrize("during_read", [False, True])
async def test_health_reason_after_power_on(tmp_path, during_read):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        assert (await rig.status()).health_reason == "identified at start-up"
        generation = rig.worker.state.generation
        if during_read:
            rig.after_reply(
                "measure.display", lambda n: rig.sim.power_cycle() if n == 1 else None
            )
            assert (await rig.read()).partial
            assert rig.worker.state.identity is None
        else:
            rig.sim.power_cycle()
        status = await rig.status()
        assert rig.worker.state.generation == generation and status.health is Health.OK
        assert "identified again" in status.health_reason
        assert "power-on" in status.health_reason


async def test_a_power_cycle_inside_a_change_ends_it_quietly(tmp_path):
    # The change went out; the meter was then switched off and on, and the
    # sequence's own error read found bit 7. The meter powers up local, so the
    # framing reads nothing back and sends no LOCS, and the call doesn't end in
    # an error saying its change wasn't sent.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:

        def change(ctx):
            with rig.driver.write_sequence(ctx):
                ctx.send("rate", {"speed": "M"})
                rig.sim.power_cycle()
                return rig.driver.collect_errors(ctx)

        count = len(rig.lines)
        await rig.run(change, writes=True)
        lines = rig.since(count)
        assert lines[lines.index("RATE M") + 1 :] == ["*ESR?"], lines
        assert rig.worker.state.identity is None


async def test_an_unreadable_field_keeps_its_last_known_value(tmp_path):
    # Held; one read finds RATE? unreadable. The rate stays as last read, so the
    # user taking the panel back and changing the rate is a takeover, and the next
    # change is refused with no setter sent.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set("TRIGGER 1")
        rate = rig.sim._queries["RATE?"]

        def unreadable(t):
            raise sim_module._command_error()

        rig.sim._queries["RATE?"] = unreadable
        await rig.query("FUNC1?")
        rig.sim._queries["RATE?"] = rate
        assert rig.driver.remembered.rate is not None
        assert rig.worker.takeovers() == 0
        PANEL.take_back(rig.sim)
        PANEL.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        assert "TRIGGER 2" not in rig.since(count), rig.since(count)
        assert rig.worker.takeovers() == 1


async def test_a_change_locks_the_panel_before_it_reads(tmp_path):
    # Local; a direct OHMS passes its function checks with volts on. Just after
    # the last read those checks use, the user tries to select DC current at the
    # panel: the panel is already locked, so OHMS never meets a current function.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        tried = []
        function = rig.driver._function
        calls = []

        def then_panel(ctx, display):
            found = function(ctx, display)
            calls.append(display)
            if display == 2 and calls.count(2) == 2:  # live_predicates' FUNC2?
                try:
                    rig.sim.turn("function", "ADC")
                    tried.append("turned")
                except sim_module.PanelLocked:
                    tried.append("locked")
            return found

        rig.driver._function = then_panel
        count = len(rig.lines)
        await rig.set("OHMS")
        lines = rig.since(count)
        assert tried == ["locked"], (tried, lines)
        assert rig.sim.state.function == "OHMS"
        # And REMS came before every read of the change but the start's *ESR?.
        rems = lines.index("REMS")
        assert [line for line in lines[:rems] if line.endswith("?")] == [
            "*ESR?",
            "TRIGGER?",
        ], lines
    # A direct *TRG still takes no remote (trigger type 2).
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("trigger", 2)
        count = len(rig.lines)
        await rig.set("*TRG")
        assert "REMS" not in rig.since(count), rig.since(count)


async def test_a_recovery_keeps_a_held_meter_s_baseline(tmp_path):
    # Local; a change takes remote, under a session's hold, and is read back.
    # The worker's error read after it loses its prompt, and recovery answers.
    # The rate changed at the panel after the user takes it back is a takeover,
    # and the next change is refused with no setter sent.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"

        def change(ctx):
            with rig.driver.write_sequence(ctx):
                rig.driver.snapshot(ctx)
                ctx.send("trigger", {"type": 1})
            rig.sim.next_line("ignore")  # the worker's error read is lost

        with contextlib.suppress(AmbiguousIO):
            await rig.run(change, writes=True)
        assert rig.health is Health.OK
        assert rig.worker.state.remote == "held"
        assert rig.worker.takeovers() == 0
        PANEL.take_back(rig.sim)
        PANEL.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set("TRIGGER 2")
        assert "TRIGGER 2" not in rig.since(count), rig.since(count)


async def test_a_refused_rems_never_records_the_meter_held(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"

        def refuse(t):
            raise sim_module._execution_error()

        rig.sim._actions["REMS"] = refuse
        with pytest.raises(Refused, match="refused 'REMS'"):
            await rig.set("TRIGGER 1")
        assert "TRIGGER 1" not in rig.lines
        assert rig.worker.state.remote != "held"


async def test_an_unreadable_trigger_type_refuses_the_change(tmp_path):
    # TRIGGER? unreadable once: the panel can't be locked for the change, so a
    # direct OHMS is refused before anything it is judged by is read, with no
    # setter sent. The next try goes.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        trigger = rig.sim._queries["TRIGGER?"]

        def unreadable(t):
            raise sim_module._command_error()

        rig.sim._queries["TRIGGER?"] = unreadable
        count = len(rig.lines)
        with pytest.raises(ToolError, match="trigger type couldn't be read"):
            await rig.set("OHMS")
        lines = rig.since(count)
        rig.sim._queries["TRIGGER?"] = trigger
        assert "OHMS" not in lines and "REMS" not in lines, lines
        assert lines[lines.index("TRIGGER?") + 1 :] == ["*ESR?"], lines
        await rig.set("OHMS")
        assert rig.sim.state.function == "OHMS"


async def test_a_refused_change_gives_the_panel_back_under_a_reservation(tmp_path):
    # Reserved, local, current on: a direct OHMS is refused by its function check
    # after REMS. No setter went, so the panel is given back at once (LOCS) and
    # the meter stays recorded local.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("function", "ADC")
        rig.hold = "held"
        count = len(rig.lines)
        with pytest.raises(ToolError, match="wasn't sent"):
            await rig.set("OHMS")
        lines = rig.since(count)
        assert "OHMS" not in lines and "REMS" in lines, lines
        assert lines.index("REMS") < lines.index("LOCS"), lines
        assert rig.worker.state.remote == "local"
        assert rig.sim.state.remote == "local"


# --- Readings ------------------------------------------------------------------------


async def test_the_first_reading_waits_out_a_function_change(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("function", "OHMS")
        rig.sim.set_input("ohms", 1000)
        start = rig.clock.monotonic()
        result = await rig.read(mode="latest")
        assert rig.clock.monotonic() - start >= 5.5
        assert result.readings[0].value == 1000
        assert not any("bit 2" in note for note in result.notes)
        rig.sim.turn("rate", "M")
        start = rig.clock.monotonic()
        assert (await rig.read()).readings[0].value == 1000
        assert rig.clock.monotonic() - start >= 1.1
        rig.sim.turn("trigger", 3)
        rig.sim.turn("function", "VDC")
        start = rig.clock.monotonic()
        result = await rig.read(mode="burst", count=3)
        assert rig.clock.monotonic() - start >= 5.5
        assert len(result.readings) == 3 and not result.partial
        assert rig.lines.count("*TRG") == 3
        assert not any("bit 4" in note for note in result.notes)
        # A VAL? may set bit 2 while returning a good reading. That must
        # not truncate the series or turn up as a failed query.
        original = rig.sim._queries["VAL?"]

        def waited(t):
            rig.sim.state.esr |= 4
            return original(t)

        rig.sim._queries["VAL?"] = waited
        result = await rig.read(mode="burst", count=4)
        assert result.samples == 4 and not result.partial
        assert not any("bit 2" in note for note in result.notes)


async def test_format_1_takes_the_unit_from_the_function(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("format", 1)
        rig.sim.turn("function", "DIODE")
        rig.sim.set_input("volts_dc", 0.2034)
        start = len(rig.lines)
        [reading] = (await rig.read()).readings
        assert "FUNC1?" in rig.since(start)
        assert (reading.function, reading.unit, reading.value) == (
            "DIODE",
            "VDC",
            0.2034,
        )
        rig.sim._queries["FUNC1?"] = lambda t: "unreadable"
        [unknown] = (await rig.read()).readings
        assert unknown.function is None and unknown.unit is None
        # A damaged sample poisons the link at the reading query. There
        # must be no follow-up range query before recovery.
        rig.sim._queries["MEAS1?"] = lambda t: "0"
        with pytest.raises(AmbiguousIO) as failure:
            await rig.read()
        assert failure.value.command == "MEAS1?"
        assert rig.lines[-2:] == ["MEAS1?", "*IDN?"]


async def test_dual_display_keeps_each_reading_with_its_function(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.set_input("volts_dc", 0.97)
        rig.sim.set_input("volts_ac", 0.005)
        rig.sim.turn("secondary", "VAC")
        # Both displays leave their initial top ranges during the first read.
        primary, secondary = (await rig.read()).readings
        assert primary.value == 0.97 and secondary.value == 0.005
        assert primary.range_code is secondary.range_code is None
        start = len(rig.lines)
        result = await rig.read(mode="burst", count=2)
        lines = rig.since(start)
        assert lines.count("MEAS?") == 2 and "MEAS1?" not in lines
        assert _setters(lines) == []
        assert [
            (r.display, r.function, r.unit, r.range_code, r.value)
            for r in result.readings
        ] == [
            ("primary", "VDC", "VDC", 2, 0.97),
            ("secondary", "VAC", "VAC", 1, 0.005),
        ] * 2
        assert result.statistics["primary"].mean == 0.97
        assert result.statistics["secondary"].mean == 0.005
        status = await rig.status()
        assert status.last_secondary == result.readings[-1]
        assert "Prefer bench_release" in status.local_key
        assert "S1 may recall setup 1" in status.local_key
        assert (
            "Before pressing S1, check that setup against the wiring"
            in status.local_key
        )
        assert "or make the circuit safe" in status.local_key
        assert status.configuration.secondary.range_code == 1
        start = rig.clock.monotonic()
        result = await rig.read(mode="burst", count=100)
        assert 55 <= rig.clock.monotonic() - start <= 60
        assert result.partial and "limit" in result.reason
        assert len(result.readings) == result.samples * 2
        assert result.statistics["secondary"].count == result.samples
        assert rig.health is Health.OK
        rig.after_reply("measure.both", lambda n: rig.sim.set_input("volts_ac", 0.5))
        primary, secondary = (await rig.read()).readings
        assert primary.range_code == 2 and primary.resolution == 1e-5
        assert secondary.value == 0.005
        assert secondary.range_code is None and secondary.resolution is None
        rig.sim._queries["MEAS?"] = lambda t: "+0.97E+0 VDC,"
        result = await rig.read()
        primary, secondary = result.readings
        assert primary.value == 0.97
        assert secondary.value is None and secondary.validity == "no_data"
        assert result.partial and "no reading" in result.reason.lower()
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        # A fresh trigger alone cannot establish that Touch Hold changed
        # the displayed sample (DMM4020 pp. 4-19, 4-21).
        await rig.set("HOLD")
        [reading] = (await rig.read()).readings
        assert reading.modifiers == 4 and reading.may_be_arbitrarily_old


@pytest.mark.parametrize(
    ("function", "rate", "counts"),
    [
        ("ADC", "S", [1e-7, 1e-6, 1e-5, 1e-4]),
        ("ADC", "M", [None] * 4),
        ("ADC", "F", [None] * 4),
        ("AAC", "S", [None] * 4),
        ("AAC", "M", [None] * 4),
        ("AAC", "F", [None] * 4),
    ],
)
async def test_emulation_current_resolution(tmp_path, function, rate, counts):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.emulation_switch()
        rig.sim.turn("function", function)
        rig.sim.turn("rate", rate)
        for code, count in enumerate(counts, 1):
            rig.sim.move_lead("mA" if code <= 2 else "10A")
            rig.sim.turn("range", code)
            [reading] = (await rig.read()).readings
            assert reading.range_code == code and reading.validity == "ok"
            assert reading.resolution == count


async def test_emulation_settled_uses_ten_microamps_on_range_three(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.emulation_switch()
        for code, count in ((2, 1e-5), (5, 0.01)):
            rig.sim.turn("range", code)
            [volts] = (await rig.read()).readings
            assert volts.function == "VDC" and volts.resolution == count
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        rig.sim.turn("range", 3)
        rig.sim.set_input("amps_dc", 0.1)

        def vary(n):
            if n == 2:
                rig.sim.set_input("amps_dc", 0.10004)
            if n == 3:
                rig.sim.set_input("amps_dc", 0.10001)

        rig.after_reply("common.esr", vary)
        result = await rig.read(mode="settled")
        # Four counts apart in the first window, exactly three in the next.
        assert result.settled and result.samples == 4
        assert result.tolerance == 3e-5
        rig.sim.turn("rate", "M")
        result = await rig.read(mode="settled", timeout_s=3)
        assert result.partial and result.settled is None and result.tolerance is None
        assert "resolution" in result.reason


async def test_physical_fluke45_keeps_its_current_resolution(tmp_path):
    # F45 pp. 3-6, 3-7 and 5-25.
    async with meter_rig(
        FAMILY, lambda **o: make_sim(model="45", **o), tmp_path
    ) as rig:
        rig.sim.move_lead("10A")
        for function in ("ADC", "AAC"):
            rig.sim.turn("function", function)
            rig.sim.turn("range", 3)
            for rate, count in (("S", 1e-4), ("M", 1e-3), ("F", 1e-2)):
                rig.sim.turn("rate", rate)
                [reading] = (await rig.read()).readings
                assert reading.range_code == 3 and reading.resolution == count


async def test_the_fluke45_underload_spelling(tmp_path):
    # The top ohms range below its lower limit (F45 pp. 3-7, A-7).
    async with meter_rig(
        FAMILY, lambda **o: make_sim(model="45", **o), tmp_path
    ) as rig:
        rig.sim.turn("function", "OHMS")
        rig.sim.turn("range", 7)
        rig.sim.set_input("ohms", 1000)
        [reading] = (await rig.read()).readings
        assert reading.validity == "underload" and reading.value is None
        assert reading.unit == "OHMS" and reading.range_code == 7
        rig.sim.turn("secondary", "OHMS")
        result = await rig.read()
        assert result.readings[1].range_code is None
        status = await rig.status()
        assert status.notice and "Fluke 45" in status.notice
        assert "SHIFT on a physical Fluke 45" in status.local_key
        assert "S1 may recall setup 1" in status.local_key
        assert status.configuration.secondary.range_code is None
        assert "RANGE2?" not in rig.lines


@pytest.mark.parametrize("trigger", [4, 5])
async def test_a_fresh_reading_in_trigger_4_or_5_is_refused_naming_latest(
    tmp_path, trigger
):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("trigger", trigger)
        start = len(rig.lines)
        with pytest.raises(ToolError) as caught:
            await rig.read()
        for word in ("latest", "meter_configure", "1", "2", "3", "panel"):
            assert word in str(caught.value)
        status = await rig.status()
        assert status.configuration.trigger == trigger and "2 or 3" in status.local_key
        [latest] = (await rig.read(mode="latest")).readings
        assert latest.may_be_arbitrarily_old
        lines = rig.since(start)
        assert lines.count("VAL?") == 1 and not _setters(lines)
        assert not any(line.startswith("MEAS") for line in lines)


# --- The current path -------------------------------------------------------------


@asynccontextmanager
async def meter_app(tmp_path: Path, *, model: str | None = None, **unit):
    """The App with one simulated DMM4020 (or ``model``) on a fake clock, started, a
    session's connection open: tools go through the server as Claude Code calls
    them (a marked tool's call approved in its prompt). Yields the App, its meter
    and a function that calls a tool, returning (failed, text)."""
    clock = FakeClock()
    meter_config = meter_unit(FAMILY, **unit)
    sim = make_sim(
        clock=clock.monotonic,
        serial=meter_config.instrument_serial,
        line_settings=FAMILY.line_settings_for(meter_config),
        **({} if model is None else {"model": model}),
    )
    app = App(
        BenchConfig(units={"meter": meter_config}, state_dir=tmp_path / "app-state"),
        simulate=True,
        sims={"meter": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    # The meter check's observation log, on the worker before its thread starts;
    # checked once the App has stopped after the test's body ran through.
    observed = MeterLog(sim, "meter")
    attach = app._attach_drivers

    def observe() -> None:
        attach()
        observed.watch(app.workers["meter"])

    app._attach_drivers = observe
    info = srv.new_session()
    reset = current_session.set(info)
    ran = False
    try:
        async with srv.running(app, info):
            await srv.settle(app)

            async def call(name: str, arguments: dict) -> tuple[bool, str]:
                async with Client(server=build_server(app), mode="legacy") as c:
                    result = await c.call_tool(name, arguments)
                return result.is_error, srv.text(result)

            yield app, sim, call
            ran = True
    finally:
        current_session.reset(reset)
    if ran:
        assert_meter_safe(
            observed,
            serial=meter_config.instrument_serial,
            jack=meter_config.current_jack,
        )


async def test_fluke45_profile_marks_every_range_affecting_current_operation(
    tmp_path,
):
    fluke45 = lambda **o: make_sim(model="45", **o)
    ranging = [
        "RANGE 1",
        "AUTO",
        "FIXED",
        "REL",
        "RELSET 0.1",
        "RELCLR",
        "MIN",
        "MAX",
        "MINSET 0.1",
        "MAXSET 0.1",
        "MMCLR",
        "DB",
        "DBPOWER",
        "DBCLR",
        "RATE F",
    ]
    for primary, secondary in (("ADC", None), ("VDC", "AAC")):
        async with meter_rig(
            FAMILY, fluke45, tmp_path, unit=meter_unit(FAMILY, current_jack="10A")
        ) as rig:
            assert rig.worker.state.profile == "fluke45"
            rig.sim.move_lead("10A")
            PANEL.select(rig.sim, primary, secondary)
            count = len(rig.lines)
            for text in ranging:
                with pytest.raises(ToolError, match="meter_current_path"):
                    await rig.set(text)
            for args in (
                {"range": 2},
                {"autorange": False},
                {"rate": "M"},
                {"rel": True},
                {"minmax": "max"},
                {"db": "off"},
            ):
                with pytest.raises(ToolError, match="meter_current_path"):
                    await rig.configure(**args)
            assert rig.requested(rig.since(count)) == [], rig.since(count)
            # The marked tool does it, and says where range names come from.
            result = await rig.current_path(
                expect={"primary": primary, "secondary": secondary or "off"},
                range=2,
                current_path="changes range",
                jack="10A",
                wiring_mismatch=False,
                profile="fluke45",
            )
            assert result.sent == ["RANGE 2"] and result.probe is None
            assert any(RANGE_TABLE in note for note in result.notes), result.notes
    # With no current function, the same operations are ordinary; and DBCLR gives
    # back what REL took (checked by behaviour): REL with the range fixed, then
    # DBCLR leaves no modifier and autorange back.
    async with meter_rig(FAMILY, fluke45, tmp_path) as rig:
        await rig.set("RANGE 2")
        await rig.set("REL")
        assert (await rig.query("MOD?")).reply.strip() == "32"
        assert (await rig.query("AUTO?")).reply.strip() == "0"
        await rig.set("DBCLR")
        assert (await rig.query("MOD?")).reply.strip() == "0"
        assert (await rig.query("AUTO?")).reply.strip() == "1"
        result = await rig.configure(rate="F", range=3)
        assert result.sent == ["RANGE 3", "RATE F"], result.sent


RANGE_TABLE = "Range names come from the Fluke 45 manual's table"


async def test_the_probe_restores_the_previous_range(tmp_path):
    def probe(rig):
        def framed(ctx):
            with rig.driver.write_sequence(ctx):
                return rig.driver._probe(ctx)

        return rig.run(framed, writes=True)

    for function, ranging, put_back in (
        ("ADC", lambda sim: sim.turn("autorange", True), ("1", None)),
        ("ADC", lambda sim: sim.turn("range", 6), ("0", "6")),
        ("AAC", lambda sim: sim.turn("range", 4), ("0", "4")),
        ("AAC", lambda sim: sim.turn("autorange", True), ("1", None)),
    ):
        async with meter_rig(
            FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack="10A")
        ) as rig:
            rig.sim.move_lead("10A")
            rig.sim.turn("function", function)
            ranging(rig.sim)
            count = len(rig.lines)
            found = await probe(rig)
            assert found.outcome == "10A", found
            code = {"ADC": 5, "AAC": 3}[function]
            sent = rig.requested(rig.since(count))
            restore = "AUTO" if put_back[1] is None else f"RANGE {put_back[1]}"
            assert sent == [f"RANGE {code}", restore], sent
            assert (await rig.query("AUTO?")).reply.strip() == put_back[0]
            if put_back[1] is not None:
                assert (await rig.query("RANGE1?")).reply.strip() == put_back[1]
            assert rig.driver.last_probe == found
    # A restore that fails leaves the probe inconclusive, saying so.
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack="10A")
    ) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        actions = rig.sim._actions
        original = actions["AUTO"]

        def refuse(t):
            raise sim_module._execution_error()

        actions["AUTO"] = refuse
        try:
            found = await probe(rig)
        finally:
            actions["AUTO"] = original
        assert found.outcome == "inconclusive" and "putting back" in found.detail


@pytest.mark.parametrize("jack", ["none", "mA"])
async def test_refused_probe_without_a_10a_declaration(tmp_path, jack):
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack=jack)
    ) as rig:
        rig.sim.move_lead(jack)
        rig.sim.turn("function", "ADC")
        start = len(rig.lines)
        with pytest.raises(ToolError, match="couldn't confirm the 10 A jack") as exc:
            await rig.configure(function="VDC")
        assert "mismatch" not in str(exc.value)
        assert rig.requested(rig.since(start)) == ["RANGE 5"]
        status = await rig.jack()
        assert status.last_probe.outcome == "10A range refused"
        assert status.mismatch.state == "none"
        assert not jack_record.path_for(rig.state_dir, "meter").exists()


async def test_a_mismatch_record_survives_a_restart_and_clears_on_a_corrected_bench_file(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    ten_amp = meter_unit(FAMILY, current_jack="10A")
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=ten_amp, state_dir=state
    ) as rig:
        rig.sim.move_lead("mA")
        result = await rig.configure(function="ADC")
        assert [p.outcome for p in result.probes] == ["mismatch"]
    # A restart: the record is read again, lazily, and holds.
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=ten_amp, state_dir=state
    ) as rig:
        assert rig.driver._mismatch is None  # not read as it attached
        assert (await rig.jack()).mismatch.state == "recorded"
        with pytest.raises(ToolError, match="no wiring mismatch is recorded"):
            await rig.configure(function="ADC")
    # Corrected in the bench file (a new wiring date, or another jack declared), or
    # another meter on the cable: the record doesn't apply.
    for corrected in (
        meter_unit(FAMILY, current_jack="10A", wiring_date=date(2027, 1, 2)),
        meter_unit(FAMILY, current_jack="mA"),
        meter_unit(FAMILY, current_jack="10A", instrument_serial="7654321"),
    ):
        async with meter_rig(
            FAMILY, make_sim, tmp_path, unit=corrected, state_dir=state
        ) as rig:
            assert (await rig.jack()).mismatch.state == "none", corrected
    async with meter_rig(
        FAMILY,
        make_sim,
        tmp_path,
        unit=meter_unit(FAMILY, current_jack="10A", wiring_date=date(2027, 1, 2)),
        state_dir=state,
    ) as rig:
        rig.sim.move_lead("10A")
        result = await rig.configure(function="ADC")
        assert [p.outcome for p in result.probes] == ["10A"]

    # A write that fails keeps the mismatch in memory, and says it wasn't saved.
    def full(path, value, **_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jack_record, "write_json_atomic", full)
    async with meter_rig(FAMILY, make_sim, tmp_path, unit=ten_amp) as rig:
        rig.sim.move_lead("mA")
        result = await rig.configure(function="ADC")
        assert any("wasn't saved" in note for note in result.notes), result.notes
        status = await rig.jack()
        assert status.mismatch.state == "recorded" and status.mismatch.saved is False
        assert not jack_record.path_for(rig.state_dir, "meter").exists()


async def test_an_unreadable_record_refuses_only_the_unmarked_entry(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    record = state / "meter.jack-mismatch.json"
    record.write_text("{not json")
    ten_amp = meter_unit(FAMILY, current_jack="10A")
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=ten_amp, state_dir=state
    ) as rig:
        rig.sim.move_lead("10A")
        # Ordinary settings go on.
        await rig.configure(function="OHMS")
        count = len(rig.lines)
        with pytest.raises(ToolError, match="meter_current_path"):
            await rig.configure(function="ADC")
        assert rig.requested(rig.since(count)) == []
        status = await rig.jack()
        assert status.mismatch.state == "unreadable", status
        assert "copied aside" in (status.mismatch.note or "")
        assert "treating it as a mismatch" in status.mismatch.note
        assert "bench_file_edit" in status.mismatch.note
        assert "current_jack or wiring_date" in status.mismatch.note
        assert "bench_restart" in status.mismatch.note
        assert [p.name for p in state.iterdir() if "unreadable" in p.name]
        assert json.loads(record.read_text())["current_jack"] == "10A"
        # Through the prompt, saying a mismatch is recorded: the entry goes.
        result = await rig.current_path(
            expect={"primary": "OHMS", "secondary": "off"},
            function="ADC",
            current_path="enters",
            jack="10A",
            wiring_mismatch=True,
            profile="dmm4020",
        )
        assert result.sent == ["ADC"] and result.probe.outcome == "10A"


async def test_an_unmarked_entry_with_a_mismatch_recorded_is_refused_end_to_end(
    tmp_path,
):
    # A mismatch on record (here an unreadable record, which counts as one):
    # meter_configure refuses the entry to DC current, and ADC is never sent.
    state = tmp_path / "app-state"
    state.mkdir()
    (state / "meter.jack-mismatch.json").write_text("{not json")
    async with meter_app(tmp_path, current_jack="10A") as (_, sim, call):
        sim.move_lead("10A")
        start = len(sim.log)
        failed, said = await call("meter_configure", {"function": "ADC"})
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert failed and "ADC" not in sent, (said, sent)


async def test_a_direct_set_that_changes_the_current_path_is_refused_naming_the_tool(
    tmp_path,
):
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack="10A")
    ) as rig:
        rig.sim.move_lead("10A")
        for (primary, secondary), text, why in (
            # A leave: it needs a probe first, which a direct command never runs.
            (("ADC", None), "VDC", "meter_configure, which runs the probe"),
            (("ADC", "AAC"), "CLR2", "meter_configure, which runs the probe"),
            (("AAC", "ADC"), "VAC2", "meter_configure, which runs the probe"),
            # A leave with no current primary to probe in, and AC+DC current.
            (("VDC", "ADC"), "OHMS", "meter_current_path, which asks the user"),
            (("VDC", "AAC"), "CLR2", "meter_current_path, which asks the user"),
            (("AACDC", None), "VDC", "meter_current_path, which asks the user"),
        ):
            PANEL.select(rig.sim, primary, secondary)
            count = len(rig.lines)
            with pytest.raises(ToolError, match=why):
                await rig.set(text)
            assert text not in rig.since(count), (text, rig.since(count))
        # The current mnemonics are internal, naming both tools.
        for text in ("ADC", "AAC2"):
            internal = parse(CATALOG, text).form.internal
            assert internal and "<unit>_current_path" in internal, text
    # End to end, through command_set on the App: refused, and never sent.
    async with meter_app(tmp_path, current_jack="10A") as (_app, sim, call):
        sim.move_lead("10A")
        sim.turn("function", "ADC")
        start = len(sim.log)
        failed, said = await call(
            "command_set", {"instrument": "meter", "command": "VDC"}
        )
        assert failed and "meter_configure, which runs the probe" in said, said
        assert "meter: meter" in said and "unit:" not in said
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert "VDC" not in sent and sim.state.function == "ADC", sent


async def test_a_direct_leave_with_no_current_primary_is_refused_end_to_end(tmp_path):
    # No probe can run with no current primary, so only the marked tool leaves the
    # current secondary: command_set refuses it, naming that tool, and sends none.
    async with meter_app(tmp_path, current_jack="10A") as (_app, sim, call):
        sim.move_lead("10A")
        sim.turn("function", "VDC")
        sim.turn("secondary", "ADC")
        start = len(sim.log)
        failed, said = await call(
            "command_set", {"instrument": "meter", "command": "OHMS"}
        )
        assert failed and "meter_current_path, which asks the user" in said, said
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert "OHMS" not in sent and sim.state.secondary == "ADC", sent


async def test_a_fluke45_range_change_in_current_is_refused_end_to_end(tmp_path):
    # On the Fluke 45 profile a range change in a current function is marked:
    # command_set refuses it and sends nothing of it (meter_current_path, which
    # asks the user, makes it).
    async with meter_app(tmp_path, model="45", current_jack="10A") as (_, sim, call):
        sim.move_lead("10A")
        sim.turn("function", "ADC")
        start = len(sim.log)
        failed, said = await call(
            "command_set", {"instrument": "meter", "command": "RANGE 2"}
        )
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert failed and "RANGE 2" not in sent, (said, sent)


async def test_ordinary_direct_sets_pass(tmp_path):
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack="mA")
    ) as rig:
        rig.sim.move_lead("mA")
        for (primary, secondary), text in (
            (("VDC", None), "OHMS"),  # resistance, with no current function
            (("ADC", None), "RANGE 1"),  # a mA range change on the DMM4020
            (("ADC", None), "VDC2"),  # a volts secondary beside a current primary
            (("VDC", "ADC"), "RANGE 2"),  # a volts range change, current secondary
            (("ADC", "VDC"), "CLR2"),  # a volts secondary cleared beside current
        ):
            PANEL.select(rig.sim, primary, secondary)
            count = len(rig.lines)
            await rig.set(text)
            assert text in rig.since(count), (text, rig.since(count))
    # End to end, through command_set on the App.
    async with meter_app(tmp_path, current_jack="10A") as (_app, sim, call):
        failed, said = await call(
            "command_set", {"instrument": "meter", "command": "OHMS"}
        )
        assert not failed, said
        assert sim.state.function == "OHMS"
        # And the marked tool through the server, approved in its prompt: the
        # entry, then the probe right after it.
        sim.move_lead("10A")
        start = len(sim.log)
        failed, said = await call(
            "meter_current_path",
            {
                "expect": {"primary": "OHMS", "secondary": "off"},
                "function": "ADC",
                "current_path": "enters",
                "jack": "10A",
                "wiring_mismatch": False,
                "profile": "dmm4020",
            },
        )
        assert not failed, said
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert sent.index("ADC") < sent.index("RANGE 5"), sent


async def test_a_direct_set_forgets_the_wire_mode_and_the_last_probe(tmp_path):
    async with meter_rig(
        FAMILY, make_sim, tmp_path, unit=meter_unit(FAMILY, current_jack="10A")
    ) as rig:
        rig.sim.move_lead("mA")
        await rig.configure(function="OHMS", wires=4)
        assert rig.driver.wire_mode_as_sent == 4  # as last sent
        await rig.configure(function="ADC")  # the probe records a mismatch
        assert rig.driver.last_probe is not None

        known = rig.driver.remembered
        await rig.run(
            lambda ctx: rig.driver.before_direct(ctx, parse(CATALOG, "RATE F")),
            writes=True,
        )
        assert rig.driver.wire_mode_as_sent is None and rig.driver.last_probe is None
        assert rig.driver.remembered == known  # what the comparison goes by
        # Never the mismatch record.
        assert (await rig.jack()).mismatch.state == "recorded"
        # Through a real direct set too.
        rig.driver.wire_mode_as_sent = 4
        await rig.set("RATE F")
        assert rig.driver.wire_mode_as_sent is None


async def test_the_current_path_tool_is_refused_after_a_power_cycle(tmp_path):
    # The real tool through the server, approved in its prompt: a power cycle
    # found as the call starts refuses it, with nothing it asked for sent.
    async with meter_app(tmp_path, current_jack="10A") as (_app, sim, call):
        sim.move_lead("10A")
        sim.power_cycle()
        start = len(sim.log)
        failed, said = await call(
            "meter_current_path",
            {
                "expect": {"primary": "VDC", "secondary": "off"},
                "function": "ADC",
                "current_path": "enters",
                "jack": "10A",
                "wiring_mismatch": False,
                "profile": "dmm4020",
            },
        )
        assert failed and "approved call never goes on" in said, said
        assert "meter: meter" in said and "unit:" not in said
        sent = [e.detail["text"] for e in sim.log[start:] if e.kind == "line"]
        assert "*IDN?" in sent and "ADC" not in sent, sent
        assert sim.state.function == "VDC"


# --- The probe's evidence, and what a call says when it stops -----------------------


def ten_amp_rig(tmp_path, **options):
    return meter_rig(
        FAMILY,
        lambda **o: make_sim(**options, **o),
        tmp_path,
        unit=meter_unit(FAMILY, current_jack="10A"),
    )


def during_probe(rig, entry: str, action, *, times: int = 1):
    """Run ``action`` once (or ``times`` times) when the probe next reads
    ``entry`` through ``_number``, just after the read."""
    driver = rig.driver
    number, probe = driver._number, driver._probe
    armed = {"on": False, "left": times}

    def watched(ctx, name, args=None):
        reply = number(ctx, name, args)
        if armed["on"] and name == entry and armed["left"] > 0:
            armed["left"] -= 1
            return action(ctx, name, reply)
        return reply

    def probing(ctx):
        armed["on"] = True
        try:
            return probe(ctx)
        finally:
            armed["on"] = False

    driver._number = watched
    driver._probe = probing


async def test_a_recall_during_the_probe_proves_nothing(tmp_path):
    # An S key recalls a VDC setup in remote after the probe read FUNC1?: VDC
    # takes range 5 too, so the probe must see the primary changed, prove
    # nothing, and the secondary entry it was for is never sent.
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("mA")
        rig.sim.turn("function", "ADC")
        rig.sim.save_slot(1, function="VDC")

        def recall(ctx, name, reply):
            rig.sim.press_s(1)
            return reply

        during_probe(rig, "range.auto", recall)
        with pytest.raises(ToolError, match="meter_current_path") as caught:
            await rig.configure(display="secondary", function="AAC")
        assert "changed" in str(caught.value), caught.value
        assert "didn't send AAC2" in str(caught.value)
        assert "Check the wiring" in str(caught.value)
        assert "AAC2" not in rig.lines
        assert rig.driver.last_probe.outcome == "inconclusive"
        assert (await rig.jack()).mismatch.state == "none"


async def test_a_step_read_back_checks_the_displays_it_rests_on(tmp_path):
    # A recall during an ordinary step's read-back: the rate reads back right,
    # but the primary isn't what the next step was judged for, so it stops.
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.save_slot(1, function="OHMS")
        reply = rig.driver._reply

        def recalling(ctx, entry, args=None):
            if entry == "rate" and "RATE F" in rig.lines:
                rig.sim.press_s(1)
            return reply(ctx, entry, args)

        rig.driver._reply = recalling
        result = await rig.configure(rate="F", trigger=2)
        assert result.sent == ["RATE F"], result.sent
        assert result.stopped and "OHMS" in result.stopped, result.stopped
        assert "TRIGGER 2" not in rig.lines


async def test_a_refused_setting_reports_the_probe_separately(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        rig.sim.turn("secondary", "AAC")
        start = len(rig.lines)
        result = await rig.configure(display="secondary", function="FREQ")
        assert rig.requested(rig.since(start)) == ["RANGE 5", "AUTO", "FREQ2"]
        assert result.stopped and "refused FREQ2" in result.stopped
        assert result.sent == []
        assert result.summary().startswith(
            "Beamfind stopped changing the meter. Requested settings accepted: none."
            " Jack probe: 10A"
        )


async def test_an_accepted_entry_is_probed_even_when_its_read_back_differs(tmp_path):
    for tool in ("configure", "current_path"):
        async with ten_amp_rig(tmp_path) as rig:
            rig.sim.move_lead("mA")
            secondary = rig.sim._secondary
            rig.sim._secondary = lambda rig=rig, secondary=secondary: (
                "PERIOD" if rig.sim.state.function == "ADC" else secondary()
            )
            if tool == "configure":
                result = await rig.configure(function="ADC", rate="F")
                probe = result.probes[-1]
            else:
                result = await rig.current_path(
                    expect={"primary": "VDC", "secondary": "off"},
                    function="ADC",
                    rate="F",
                    current_path="enters",
                    jack="10A",
                    wiring_mismatch=False,
                    profile="dmm4020",
                )
                probe = result.probe
            assert result.stopped, tool
            assert "The meter accepted ADC" in result.stopped
            assert "The circuit may already be closed" in result.stopped
            assert "No further settings were sent" in result.stopped
            assert "meter_status" in result.stopped
            assert result.summary().startswith(
                "Beamfind stopped changing the meter. Requested settings accepted: ADC."
            )
            assert probe is not None and probe.outcome == "mismatch", (tool, probe)
            assert "RANGE 5" in rig.lines and "RATE F" not in rig.lines, tool
            assert (await rig.jack()).mismatch.state == "recorded", tool


async def test_a_probe_that_raises_leaves_no_older_proof_standing(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        await rig.configure(function="ADC")
        assert rig.driver.last_probe.outcome == "10A"

        def lose(ctx, name, reply):
            raise AmbiguousIO("read", "RANGE1?", "the answer was lost")

        during_probe(rig, "range.query", lose)
        with pytest.raises(AmbiguousIO) as caught:
            await rig.configure(function="VDC")
        assert rig.driver.last_probe.outcome == "inconclusive"
        assert "Settings sent before the failure: RANGE 5" in "\n".join(
            getattr(caught.value, "__notes__", [])
        ), caught.value
        assert rig.sim.state.function == "ADC"  # the leave was never sent


async def test_a_reply_out_of_contract_in_the_probe_still_restores_the_range(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")

        def garble(ctx, name, reply):
            raise ContractViolation("RANGE1? answered more than 64 bytes")

        during_probe(rig, "range.query", garble)
        # Before a leave: refused, naming the marked tool, autorange put back.
        with pytest.raises(ToolError, match="meter_current_path"):
            await rig.configure(function="VDC")
        assert rig.driver.last_probe.outcome == "inconclusive"
        assert rig.sim.state.function == "ADC"
        assert (await rig.query("AUTO?")).reply.strip() == "1"
    # After an entry: the call stops, naming the marked tool.
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        during_probe(rig, "range.query", garble)
        result = await rig.configure(function="ADC", rate="F")
        assert result.probes[-1].outcome == "inconclusive"
        assert result.stopped and "meter_current_path" in result.stopped
        assert "RATE F" not in rig.lines
        assert (await rig.query("AUTO?")).reply.strip() == "1"


async def test_compare_and_touch_hold_end_as_asked(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        result = await rig.configure(hold=True, compare=False)
        assert result.stopped is None, result.stopped
        assert result.after.modifiers & (HOLD | COMP) == HOLD
        result = await rig.configure(hold=False, compare=True)
        assert result.stopped is None, result.stopped
        assert result.after.modifiers & (HOLD | COMP) == COMP
        # A later step that undoes an earlier one: the final read-back catches it.
        actions = rig.sim._actions
        holdclr = actions["HOLDCLR"]
        actions["HOLDCLR"] = lambda t: rig.sim._leave(COMP | HOLD, t)
        try:
            result = await rig.configure(compare=True, hold=False)
        finally:
            actions["HOLDCLR"] = holdclr
        assert result.stopped and "MOD?" in result.stopped, result.stopped


async def test_a_declared_mismatch_confirmed_by_the_probe_carries_on(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("mA")
        await rig.configure(function="ADC")  # records the mismatch
        rig.sim.turn("function", "VDC")
        result = await rig.current_path(
            expect={"primary": "VDC", "secondary": "off"},
            function="ADC",
            rate="F",
            current_path="enters",
            jack="10A",
            wiring_mismatch=True,
            profile="dmm4020",
        )
        assert result.stopped is None, result.stopped
        assert result.probe.outcome == "mismatch"
        assert result.sent == ["ADC", "RATE F"], result.sent
        assert any("mismatch" in note for note in result.notes), result.notes
        assert (await rig.jack()).mismatch.state == "recorded"


async def test_fluke45_current_refusals_say_where_range_names_come_from(tmp_path):
    fluke45 = lambda **o: make_sim(model="45", **o)
    async with meter_rig(FAMILY, fluke45, tmp_path) as rig:
        rig.sim.turn("function", "ADC")
        # One the marked tool can do: it names the tool, and the range table.
        with pytest.raises(ToolError) as caught:
            await rig.configure(range=2)
        assert "meter_current_path" in str(caught.value)
        assert RANGE_TABLE in str(caught.value)
        # One no tool does with current on: the panel, or leaving current first.
        for args in ({"rel": True}, {"minmax": "max"}, {"autorange": False}):
            with pytest.raises(ToolError) as caught:
                await rig.configure(**args)
            said = str(caught.value)
            assert "panel" in said and "meter_current_path, which asks" not in said
            assert RANGE_TABLE in said, args
        # A refusal while building the steps carries it too.
        with pytest.raises(ToolError) as caught:
            await rig.current_path(
                expect={"primary": "ADC", "secondary": "off"},
                display="secondary",
                function="DIODE",
                current_path="changes function",
                jack=rig.unit.current_jack,
                wiring_mismatch=False,
                profile="fluke45",
            )
        assert RANGE_TABLE in str(caught.value), caught.value


def test_a_record_out_of_its_domain_counts_as_unreadable(tmp_path):
    ten_amp = meter_unit(FAMILY, current_jack="10A")
    good = jack_record.Record.against(ten_amp, 1.0).as_json()
    path = jack_record.path_for(tmp_path, "meter")
    for broken in (
        {"wiring_date": "2026-13-20"},
        {"wiring_date": "yesterday"},
        {"current_jack": "10a"},
        {"current_jack": "5A"},  # no jack the bench file takes
        {"unit": "other"},
        {"instrument_serial": ""},
        {"recorded_at": -1.0},
        {"instrument_serial": "1234567 "},  # not a serial the bench file takes
        {"instrument_serial": "12,34567"},
        {"wiring_date": "20261209"},  # a date, but not as the bench file writes it
    ):
        path.write_text(json.dumps(good | broken))
        found = jack_record.load(tmp_path, ten_amp, lambda: 2.0, FAMILY.current_jacks)
        assert found.unreadable is not None, broken
        assert found.recorded(ten_amp), broken
    # Another meter's serial is a record that doesn't apply, not a broken one.
    path.write_text(json.dumps(good | {"instrument_serial": "7654321"}))
    found = jack_record.load(tmp_path, ten_amp, lambda: 2.0, FAMILY.current_jacks)
    assert found.unreadable is None and not found.recorded(ten_amp)


def test_an_unreadable_record_stays_in_place_when_its_replacement_fails(
    tmp_path, monkeypatch
):
    ten_amp = meter_unit(FAMILY, current_jack="10A")
    path = jack_record.path_for(tmp_path, "meter")
    path.write_text("{not json")

    def full(path, value, **_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jack_record, "write_json_atomic", full)
    found = jack_record.load(tmp_path, ten_amp, lambda: 2.0)
    assert found.recorded(ten_amp) and found.saved is False
    assert "left in place" in found.notes[0]
    assert "bench_restart" not in found.notes[0]
    assert path.read_text() == "{not json"  # still there for the next load
    assert [p for p in tmp_path.iterdir() if "unreadable" in p.name]


async def test_a_current_secondary_beside_current_is_an_entry_then_a_leave(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        common = {"jack": "10A", "wiring_mismatch": False, "profile": "dmm4020"}
        result = await rig.current_path(
            expect={"primary": "ADC", "secondary": "off"},
            display="secondary",
            function="AAC",
            current_path="enters",
            **common,
        )
        assert result.sent == ["AAC2"], result.sent
        result = await rig.current_path(
            expect={"primary": "ADC", "secondary": "AAC"},
            clear="secondary",
            current_path="leaves",
            **common,
        )
        assert result.sent == ["CLR2"], result.sent


def test_a_replaced_record_always_loads_again(tmp_path):
    # Repaired while mA (or no jack) is declared: the replacement holds that
    # declaration, loads as a record, and clears once 10 A is declared.
    for jack in ("mA", "none", "10A"):
        declared = meter_unit(FAMILY, current_jack=jack)
        path = jack_record.path_for(tmp_path, "meter")
        path.write_text("{not json")
        first = jack_record.load(tmp_path, declared, lambda: 2.0, FAMILY.current_jacks)
        assert first.unreadable is not None and first.recorded(declared)
        again = jack_record.load(tmp_path, declared, lambda: 3.0, FAMILY.current_jacks)
        assert again.unreadable is None and again.recorded(declared), jack
        if jack != "10A":
            ten_amp = meter_unit(FAMILY, current_jack="10A")
            corrected = jack_record.load(
                tmp_path, ten_amp, lambda: 4.0, FAMILY.current_jacks
            )
            assert corrected.unreadable is None and not corrected.recorded(ten_amp)


async def test_a_rate_goes_beside_a_secondary_current_entry(tmp_path):
    async with ten_amp_rig(tmp_path) as rig:
        result = await rig.current_path(
            expect={"primary": "VDC", "secondary": "off"},
            display="secondary",
            function="ADC",
            rate="F",
            current_path="enters",
            jack="10A",
            wiring_mismatch=False,
            profile="dmm4020",
        )
        assert result.sent == ["ADC2", "RATE F"], result.sent
        assert result.probe is None
        assert result.stopped is None


@pytest.mark.parametrize("connected", [False, True])
async def test_rel_is_said_on_every_reading_and_in_the_status(tmp_path, connected):
    """REL pressed at the panel, before the service starts or after: with 24 V as its
    base the meter shows 0 at 24 V, which mustn't look like a dead circuit."""
    async with meter_rig(FAMILY, make_sim, tmp_path, initialize=connected) as rig:
        rig.sim.set_input("volts_dc", 24.0)
        rig.clock.sleep(10)
        rig.sim.turn("modifier", "REL")
        if not connected:
            await rig.initialize()
        said = "REL is on: the meter takes {} off each reading".format
        for _ in range(2):
            assert said("a stored value") in (await rig.read()).summary()
        assert said("24") in " ".join((await rig.status()).notes)
        # Changed at the panel right after a sample was taken: that one isn't given.
        for turned in ("RELCLR", "REL"):
            rig.after_reply(
                "measure.display",
                lambda n, t=turned: n == 3 and rig.sim.turn("modifier", t),
            )
            burst = await rig.read(mode="burst", count=5)
            assert burst.partial and "modifiers" in burst.reason, burst
            assert [bool(r.not_the_input) for r in burst.readings] == (
                [turned == "RELCLR"] * 2
            )


@pytest.mark.parametrize(
    ("asked", "form", "unit", "said"),
    [
        ({"db": "db"}, 1, "dBm", "in dBm, not in volts."),
        ({"db": "power", "db_ref": 3}, 1, "W", "in W, not in volts."),
        ({"db": "db"}, 2, "dBm", "The unit isn't sure: the meter's reply said VDC."),
        ({"minmax": "min"}, 1, "VDC", "the lowest reading so far"),
        ({"minmax": "max"}, 1, "VDC", "the highest reading so far"),
        ({"hold": True}, 1, "VDC", "the last held reading"),
        ({}, 1, None, "couldn't be read"),
    ],
)
async def test_a_modified_reading_names_its_modifier(tmp_path, asked, form, unit, said):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.turn("format", form)
        if asked:
            await rig.configure(**asked)
        else:
            rig.sim._queries["MOD?"] = lambda t: "?"
        [reading] = (await rig.read()).readings
        assert (reading.unit, said in (reading.not_the_input or "")) == (unit, True)


async def test_switching_between_db_and_db_power_ends_as_asked(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        await rig.configure(db="db")
        result = await rig.configure(db="power")
        assert result.stopped is None, result.stopped
        assert result.sent == ["DBCLR", "DBPOWER"], result.sent
        assert result.after.modifiers & (DB | DBPOWER) == DBPOWER
        result = await rig.configure(db="db")
        assert result.sent == ["DBCLR", "DB"], result.sent
        assert result.after.modifiers & (DB | DBPOWER) == DB
        # DBCLR also clears REL (p. 4-19): with REL on, the switch is refused
        # with nothing sent, unless the call sets REL again itself.
        await rig.configure(rel=True)
        count = len(rig.lines)
        with pytest.raises(ToolError, match="REL"):
            await rig.configure(db="power")
        assert rig.requested(rig.since(count)) == [], rig.since(count)
        result = await rig.configure(db="power", rel=True)
        assert result.stopped is None, result.stopped
        assert result.after.modifiers & (DB | DBPOWER | REL) == DBPOWER | REL


async def test_the_db_switch_clears_before_any_range_step(tmp_path):
    # DBCLR also clears REL, which gives autorange back (p. 4-19): it goes before
    # the range step, so the range the call asks for is the one it ends with.
    for ranging, fixed in (({"autorange": False}, None), ({"range": 2}, 2)):
        async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
            await rig.configure(db="db")
            await rig.configure(rel=True)
            result = await rig.configure(**ranging, db="power", rel=False)
            assert result.stopped is None, result.stopped
            assert result.sent[0] == "DBCLR", result.sent
            assert result.after.primary.autorange is False, result.after
            if fixed is not None:
                assert result.after.primary.range_code == fixed, result.after
            assert result.after.modifiers & (DB | DBPOWER | REL) == DBPOWER


async def test_db_power_is_refused_unsent_on_a_reference_that_refuses_it(tmp_path):
    # dB power needs a reference of 2, 4, 8 or 16 ohms, codes 1 to 4 (p. 4-19):
    # on any other (16, 600 ohms, is the Fluke 45's default) it is refused with
    # nothing sent, DBCLR included, unless the same call sets such a reference.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        await rig.configure(db_ref=16)
        for start in ("off", "db"):
            await rig.configure(db=start)
            count = len(rig.lines)
            with pytest.raises(ToolError, match="reference"):
                await rig.configure(db="power")
            assert rig.requested(rig.since(count)) == [], rig.since(count)
        result = await rig.configure(db_ref=2, db="power")
        assert result.stopped is None, result.stopped
        assert result.sent == ["DBCLR", "DBREF 2", "DBPOWER"], result.sent


async def test_the_db_switch_is_refused_unsent_when_mod_is_unreadable(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        await rig.configure(db="db")
        rig.sim._queries["MOD?"] = lambda t: "?"
        count = len(rig.lines)
        with pytest.raises(ToolError, match="MOD"):
            await rig.configure(db="power")
        assert rig.requested(rig.since(count)) == [], rig.since(count)


async def test_the_final_read_back_compares_every_setting_asked_for(tmp_path):
    # REL fixes the range, so autorange asked for in the same call isn't what the
    # meter ends with: the call says so, by the step that asked, and names no
    # step that is in effect.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        result = await rig.configure(autorange=True, rel=True)
        assert result.sent == ["AUTO", "REL"], result.sent
        assert result.stopped == "AUTO isn't in effect: AUTO? read 0, not 1"


def not_taken(command: str):
    """The meter answers ``=>`` to ``command`` and changes nothing."""
    header, _, args = command.partition(" ")

    def arrange(rig) -> None:
        take = rig.sim._settings[header]
        rig.sim._settings[header] = lambda given, t: (
            None if given.strip() == args else take(given, t)
        )

    return arrange


def unreadable(query: str):
    def arrange(rig) -> None:
        rig.sim._queries[query] = lambda t: "?"

    return arrange


def recalled(rig) -> None:
    """An S key recalls a setup right after the step went."""
    rig.sim.save_slot(1, function="OHMS")
    run_step = rig.driver._run_step

    def then_press(*args, **kwargs):
        stopped = run_step(*args, **kwargs)
        rig.sim.press_s(1)
        return stopped

    rig.driver._run_step = then_press


@pytest.mark.parametrize(
    ("tool", "args", "arrange", "sent", "said"),
    [
        (
            "configure",
            {"rate": "F"},
            not_taken("RATE F"),
            ["RATE F"],
            "RATE F isn't in effect: RATE? read S, not F",
        ),
        (
            "configure",
            {"rate": "F"},
            recalled,
            ["RATE F"],
            "after RATE F, the displays read primary OHMS",
        ),
        (
            "configure",
            {"hold": True},
            unreadable("MOD?"),
            ["HOLD"],
            "HOLD couldn't be verified: MOD? read unknown",
        ),
        (
            "current_path",
            {"rate": "F", "current_path": "changes rate"},
            unreadable("RATE?"),
            ["RATE F"],
            "RATE F couldn't be verified: RATE? read unknown, not F",
        ),
        # Not the last step of a marked call: the next one doesn't go.
        (
            "current_path",
            {"function": "AAC", "range": 4, "rate": "F"}
            | {"current_path": "changes function"},
            not_taken("RANGE 4"),
            ["AAC", "RANGE 4"],
            "RANGE 4 isn't in effect: AUTO? read 1, not 0",
        ),
    ],
    ids=["not taken", "recalled", "unread", "marked, unread", "marked, not the last"],
)
async def test_a_step_not_in_effect_is_named(tmp_path, tool, args, arrange, sent, said):
    async with ten_amp_rig(tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        arrange(rig)
        if tool == "current_path":
            args = args | {
                "expect": {"primary": "ADC", "secondary": "off"},
                "jack": "10A",
                "wiring_mismatch": False,
                "profile": "dmm4020",
            }
        result = await getattr(rig, tool)(**args)
        assert result.sent == sent
        assert result.stopped and said in result.stopped, result.stopped


async def test_a_lost_read_back_still_says_what_was_sent(tmp_path):
    for tool in ("configure", "current_path"):
        async with ten_amp_rig(tmp_path) as rig:

            def lose(ctx):
                raise AmbiguousIO("read", "FUNC1?", "the answer was lost")

            rig.driver._read_back = lose
            with pytest.raises(AmbiguousIO) as caught:
                if tool == "configure":
                    await rig.configure(rate="F")
                else:
                    rig.sim.turn("function", "ADC")
                    await rig.current_path(
                        expect={"primary": "ADC", "secondary": "off"},
                        rate="F",
                        current_path="changes rate",
                        jack="10A",
                        wiring_mismatch=False,
                        profile="dmm4020",
                    )
            notes = getattr(caught.value, "__notes__", [])
            assert "Settings sent before the failure: RATE F" in notes, (tool, notes)


async def test_fluke45_refusals_with_no_tool_route_point_to_the_panel(tmp_path):
    fluke45 = lambda **o: make_sim(model="45", **o)
    async with meter_rig(FAMILY, fluke45, tmp_path) as rig:
        rig.sim.turn("function", "ADC")
        for text in ("REL", "FIXED", "MAX", "DB"):
            with pytest.raises(ToolError) as caught:
                await rig.set(text)
            said = str(caught.value)
            assert "panel" in said, (text, said)
            assert "while either display measures current" in said
            assert "meter_current_path" in said
            assert "meter_current_path, which asks" not in said, (text, said)
        with pytest.raises(ToolError, match="meter_current_path, which asks"):
            await rig.set("RANGE 2")
        # An unread display, and a refusal at the call's start, carry the sentence.
        rig.sim.turn("function", "VDC")
        secondary = rig.sim._secondary
        rig.sim._secondary = lambda: "PERIOD"
        with pytest.raises(ToolError) as caught:
            await rig.configure(function="OHMS")
        assert RANGE_TABLE in str(caught.value), caught.value
        assert "No requested settings were sent" in str(caught.value)
        assert "primary VDC, secondary unknown" in str(caught.value)
        assert "meter_status" in str(caught.value)
        rig.sim._secondary = secondary
        rig.sim.power_cycle()
        with pytest.raises(ToolError, match="approved call never goes on") as caught:
            await rig.current_path(
                expect={"primary": "VDC", "secondary": "off"},
                function="ADC",
                current_path="enters",
                jack=rig.unit.current_jack,
                wiring_mismatch=False,
                profile="fluke45",
            )
        assert RANGE_TABLE in str(caught.value), caught.value
