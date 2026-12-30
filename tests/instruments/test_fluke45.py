"""The Fluke 45 dialect family: its model table and profiles, identity, notices and
catalog, and the meter class's conformance suite run against it.

The family runs as the server runs it, through the class's conformance rig
(``tests/meter/conformance.py``): a real InstrumentWorker over a SerialTransport
around a SimSerialPort and ``SimDMM4020`` on one fake clock.

The expected values are written out here, with the bench's lists of verified queries
(2026-12-13), and don't come from the catalog: the catalog is what is checked. Pages are the DMM4020 Users Manual's (077-0364-02) unless marked F45.
"""

import contextlib
import itertools
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from meter.conformance import (
    CHECKS,
    MeterRig,
    Panel,
    meter_rig,
    meter_unit,
    run_conformance,
)

from beamfind.catalog.index import load_index
from beamfind.catalog.index import search as search_index
from beamfind.catalog.model import ArgType, Form, load_catalog
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, parse, refusal, render
from beamfind.effects import Effect
from beamfind.instruments._fluke45_types import MeasureArgs
from beamfind.instruments.base import ToolError, untested_notice
from beamfind.instruments.fluke45 import (
    COMP,
    DB,
    DBPOWER,
    HOLD,
    HOLD_BEYOND_PROFILE,
    ON_DMM4020,
    ON_FLUKE45,
    REL,
    Fluke45Family,
    _ranges,
    stream_line,
)
from beamfind.instruments.loader import load_drivers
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


def configure(*predicates: str) -> Expected:
    return Expected(Effect.CONFIGURE, refuse_when=frozenset(predicates))


INTERNAL = Expected(Effect.CONFIGURE, "internal")
PASSIVE = Expected(Effect.PASSIVE)
FORBIDDEN = Expected(Effect.FORBIDDEN, "refused")

# Every form, by kind and wire. A function, current too, a range, a rate and a modifier are
# ordinary settings. SAVE is DESTRUCTIVE, and *RST and CALL, which load a stored setup, are
# ENERGIZE: all three are internal. A form a profile lacks refuses there (on_<profile>).
SETS = {
    "*CLS": INTERNAL,
    "*ESE": configure(),
    "*OPC": configure(),
    "*RST": Expected(Effect.ENERGIZE, "internal"),
    "*SRE": configure(),
    "*TRG": configure(),
    "AAC": configure(),
    "AAC{d}": configure(),
    "AACDC": configure(),
    "ADC": configure(),
    "ADC{d}": configure(),
    "CLR{d}": configure(),
    "CONT": configure(),
    "DIODE": configure(),
    "DIODE{d}": configure(ON_DMM4020),
    "FREQ": configure(),
    "FREQ{d}": configure(),
    "OHMS": configure(),
    "OHMS{d}": configure(),
    "WIRE{n}": configure(ON_FLUKE45),
    "VAC": configure(),
    "VAC{d}": configure(),
    "VACDC": configure(),
    "VDC": configure(),
    "VDC{d}": configure(),
    "DB": configure(),
    "DBCLR": configure(),
    "DBPOWER": configure(),
    "DBREF": configure(),
    "HOLD": configure(),
    "HOLDCLR": configure(),
    "HOLDTHRESH": configure(HOLD_BEYOND_PROFILE),
    "MAX": configure(),
    "MAXSET": configure(),
    "MIN": configure(),
    "MINSET": configure(),
    "MNMX": configure(ON_FLUKE45),
    "MNMXSET": configure(ON_FLUKE45),
    "MMCLR": configure(),
    "REL": configure(),
    "RELCLR": configure(),
    "RELSET": configure(),
    "AUTO": configure(),
    "FIXED": configure(),
    "RANGE": configure(),
    "RATE": configure(),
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
    # On both profiles a set form is sent unless the profile lacks it, and refused,
    # naming why, if it does. With no profile known, it's refused too.
    for profile, absent in ABSENT.items():
        live = {
            ON_FLUKE45: profile == "fluke45",
            ON_DMM4020: profile == "dmm4020",
            HOLD_BEYOND_PROFILE: False,
        }
        for wire, form in forms("set").items():
            parsed = ParsedCommand(None, "set", form, {}, wire)  # type: ignore[arg-type]
            reason = refusal(parsed, live)
            assert (reason is not None) is (wire in absent), (profile, wire, reason)
            assert bool(refusal(parsed, {})) is bool(form.refuse_when), wire


def test_forbidden_and_internal_forms_carry_their_reasons():
    for kind in ("set", "query"):
        for wire, form in forms(kind).items():
            if form.effect is Effect.FORBIDDEN:
                assert form.refused and form.refused.strip(), wire
            reasons = [form.internal] if form.internal else []
            for reason in reasons:
                # A reason names what to use instead, by the unit's own name.
                assert "<unit>_" in reason or "bench_" in reason or "panel" in reason, (
                    wire,
                    reason,
                )
                assert "meter_" not in reason, (wire, reason)
    # These load a stored setup, and say so.
    for form in (forms("set")["*RST"], forms("set")["CALL"], forms("query")["*TST?"]):
        assert "stored setup" in (form.internal or form.refused), form.wire
    for wire in ("MEAS?", "MEAS{n}?", "*ESR?"):
        assert "<unit>_" in forms("query")[wire].internal, wire
    # The direct tools refuse them, with that reason.
    for text in ("*RST", "SAVE 1", "CALL 1", "PRINT 0", "REMS"):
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


@pytest.mark.parametrize("ended", ["the hold", "the connection"])
async def test_the_wire_mode_as_sent_is_forgotten_once_the_panel_was_free(
    tmp_path, ended
):
    # The baseline is kept across a held reconnect, but the wire mode as last sent
    # is unknown after any reconnect: the panel may have changed it meanwhile. So it is
    # after a release, also for the hold after that.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.configure(function="ohms_4w")
        assert rig.driver.wire_mode_as_sent == 4
        assert (await rig.read()).readings[0].function == "ohms_4w"
        if ended == "the hold":
            rig.hold = "free"
            rig.worker.request_hand_back()
            await rig.settle()
            rig.sim.turn("wires", 2)
            rig.hold = "held"
            await rig.configure(rate="M")
        else:
            rig.sim.gone = True
            with pytest.raises(Exception):  # noqa: B017 - it went away
                await rig.query("FUNC1?")
            assert rig.health is Health.ABSENT
            rig.sim.gone = False
        status = await rig.status()
        assert status.wire_mode_as_sent is None
        assert status.configuration.primary.function == "OHMS"
        assert (await rig.read()).readings[0].function == "ohms"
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
    # Local; right after the functions were read for a direct OHMS, the user tries to
    # select another one at the panel: it's already locked, so OHMS and what the result
    # says of the state before it fit together.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        tried = []
        function = rig.driver._function

        def then_panel(ctx, display):
            found = function(ctx, display)
            if display == 2 and not tried:  # the comparison's FUNC2?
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
    # Reserved, local: a direct DIODE2, which a DMM4020 lacks, is refused after REMS. No
    # setter went, so the panel is given back at once (LOCS) and the meter stays recorded
    # local.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.hold = "held"
        count = len(rig.lines)
        with pytest.raises(ToolError, match="wasn't sent"):
            await rig.set("DIODE2")
        lines = rig.since(count)
        assert "DIODE2" not in lines and "REMS" in lines, lines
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
            "diode",
            "V",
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
        both = await rig.configure(display="secondary", function="ac_volts", rate="S")
        assert both.sent == ["VAC2", "RATE S"]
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
            (r.display, r.function, r.unit, r.range, r.value) for r in result.readings
        ] == [
            ("primary", "dc_volts", "V", 2, 0.97),
            ("secondary", "ac_volts", "V", 0.2, 0.005),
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


async def test_a_reading_larger_than_its_range_comes_without_the_range(tmp_path):
    """Autorange went up for one reading and was back before anybody asked."""
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        volts = partial(rig.sim.set_input, "volts_dc")
        volts(0.1)
        await rig.read()
        rig.after_reply("trigger", lambda n: n == 2 and volts(12))
        rig.after_reply("measure.display", lambda n: n == 1 and volts(0.1))
        [reading] = (await rig.read()).readings
        assert (reading.value, reading.range, reading.resolution) == (12, None, None)
        volts(1050)  # the highest shows 10 % more than its name says
        await rig.read()
        [reading] = (await rig.read()).readings
        assert (reading.value, reading.range) == (1050, 1000)
        # With REL on, the number isn't what the range had to hold.
        volts(-12)
        await rig.read()
        await rig.configure(rel_base=12.0)
        rig.sim._queries["MEAS1?"] = lambda t: "-24.0000E+0"
        [reading] = (await rig.read()).readings
        assert (reading.value, reading.range) == (-24, 20)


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
            known = (0.02, 0.2, 2, 10)[code - 1] if count else None
            assert reading.range == known
            assert reading.resolution == count


async def test_emulation_settled_uses_ten_microamps_on_range_three(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.emulation_switch()
        for code, count in ((2, 1e-5), (5, 0.01)):
            rig.sim.turn("range", code)
            [volts] = (await rig.read()).readings
            assert volts.function == "dc_volts" and volts.resolution == count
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
            # Here autorange looks at both inputs, so it doesn't tell where the lead is.
            assert (await rig.read()).jack == "not checked"
            rig.sim.turn("range", 3)
            for rate, count in (("S", 1e-4), ("M", 1e-3), ("F", 1e-2)):
                rig.sim.turn("rate", rate)
                [reading] = (await rig.read()).readings
                assert reading.range_code == 3 and reading.resolution == count


@pytest.mark.parametrize(
    ("model", "function", "rate", "asked", "code", "says"),
    [
        ("DMM4020", "dc_volts", "S", 0.2, 1, None),
        ("DMM4020", "ac_dc_volts", "F", 750, 5, None),
        ("DMM4020", "dc_current", "M", 10, 6, None),
        ("8808A", "ac_current", "S", 0.02, 1, None),
        ("8808A", "ohms_2w", "M", 1e8, 7, None),
        # Here one code is another range at another rate, so the rate goes first.
        ("45", "dc_volts", "S", 10, 3, None),
        ("45", "dc_volts", "F", 30, 3, None),
        ("45", "ohms_2w", "M", 3e8, 7, None),
        ("45", "dc_current", "M", 0.03, 1, None),
        ("45", "dc_volts", "F", 10, None, "use 0.3, 3, 30, 300, 1000, or auto"),
        ("emulated", "dc_current", "S", 2, 3, None),
        ("emulated", "dc_current", "M", 2, None, "use auto"),
        ("emulated", "dc_volts", "S", 1, None, "use auto"),
        ("DMM4020", "ac_volts", "S", 1000, None, "use 0.2, 2, 20, 200, 750, or auto"),
        ("DMM4020", "frequency", "S", 2e3, None, "use auto"),
        ("DMM4020", "continuity", "S", 200, None, "leave range out"),
    ],
)
async def test_a_range_is_the_one_asked_for_at_the_rate_of_the_same_call(
    tmp_path, model, function, rate, asked, code, says
):
    def sim(**options):
        return make_sim(model="DMM4020" if model == "emulated" else model, **options)

    async with meter_rig(FAMILY, sim, tmp_path) as rig:
        rig.sim.move_lead("mA" if asked < 1 else "10A")
        if model == "emulated":
            rig.sim.emulation_switch()
            await rig.status()
        rig.sim.turn("rate", "S" if rate != "S" else "F")
        await rig.status()
        count = len(rig.lines)
        call = rig.configure(function=function, range=asked, rate=rate)
        if code is None:
            with pytest.raises(ToolError, match="No requested setting") as refused:
                await call
            assert says in refused.value.next_step
            assert rig.requested(rig.since(count)) == []
            return
        result = await call
        assert result.stopped is None and f"RANGE {code}" in result.sent, result
        assert result.after.primary.range == asked
        [reading] = (await rig.read()).readings
        # A Fluke 45 has two wires. On a DMM4020 the panel, which is back, has them.
        word = function if model == "45" else function.replace("ohms_2w", "ohms")
        assert (reading.function, reading.range) == (word, asked)
        spans = rig.sim._spans_of(rig.sim.state.function)
        assert spans[code - 1].full_scale == asked
        for name in ("VDC", "VAC", "VACDC", "ADC", "AAC", "AACDC", "OHMS"):
            known = _ranges(rig.worker.state.identity, rate, name)
            tops = tuple(span.full_scale for span in rig.sim._spans_of(name))
            assert known == tops or model == "emulated", name
        if (model, function, rate) == ("45", "dc_volts", "S"):
            # Diode tests run at F, and the meter's own rate is back only after them.
            await rig.configure(function="diode")
            result = await rig.configure(function="dc_volts", range=30)
            assert "the range reads 10, not 30, at rate S" in result.stopped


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
        assert reading.unit == "ohm" and reading.range == 3e8  # at rate M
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


# --- Current ---------------------------------------------------------------------------


IN_10A = "is in the 10 A jack, and the bench file says otherwise"
NOT_IN_10A = "isn't in the 10 A jack, where the bench file has it"
NOWHERE = "so this may measure nothing"


@pytest.mark.parametrize(
    ("declared", "lead", "said"),
    [
        ("10A", "10A", None),
        ("10A", "mA", NOT_IN_10A),
        ("10A", "none", NOT_IN_10A),
        ("mA", "10A", IN_10A),
        ("mA", "none", None),  # it can't be told from the mA jack
        ("none", "10A", IN_10A),
        ("none", "none", NOWHERE),
    ],
)
async def test_a_reading_in_current_says_if_the_lead_is_elsewhere(
    tmp_path, declared, lead, said
):
    unit = meter_unit(FAMILY, current_jack=declared)
    shown = "10A" if lead == "10A" else "mA or no lead"
    for display, function in (
        ("primary", "dc_current"),
        ("primary", "ac_current"),
        ("primary", "ac_dc_current"),
        ("secondary", "dc_current"),
    ):
        async with meter_rig(FAMILY, make_sim, tmp_path, unit=unit) as rig:
            rig.sim.move_lead(lead)
            assert (await rig.status()).jack.seen_at is None
            changed = await rig.configure(display=display, function=function)
            assert changed.stopped is None and "lead" not in " ".join(changed.notes)
            count = len(rig.lines)
            burst = await rig.read(mode="burst", count=2)
            assert not _setters(rig.since(count))  # it's told by the range alone
            told = [note for note in burst.notes if " lead " in note]
            assert burst.jack == shown and len(told) == bool(said), told
            assert not said or said in told[0], told
            jack = (await rig.status()).jack
            assert (jack.declared, jack.seen) == (declared, shown)
            assert jack.seen_at == burst.readings[-1].read_at
            # A fixed range is the primary's alone. In one the lead can have moved since.
            await rig.set("FIXED")
            fixed = await rig.read()
            if display == "secondary":
                assert fixed.jack == shown
                # Both would have that range if the primary showed current too.
                rig.sim._queries["FUNC1?"] = lambda t: "?"
                assert (await rig.read()).jack == "not checked"
                continue
            assert fixed.jack == "not checked" and " lead " not in " ".join(fixed.notes)
            assert (await rig.status()).jack == jack  # as last seen, and when


MAY_OPEN = (
    "This may have opened the circuit in the amps jack, for a moment or for good."
)


@pytest.mark.parametrize(
    ("displays", "text", "args", "said"),
    [
        (("VDC", None), "ADC", {"function": "dc_current"}, True),
        (("ADC", None), "VDC", {"function": "dc_volts"}, True),
        (("ADC", None), "RANGE 1", {"range": 2e-4}, True),
        (("VDC", "ADC"), "CLR2", {"clear_secondary": True}, True),
        (("VDC", "ADC"), "OHMS", {"function": "ohms"}, True),  # clears it too
        (("ADC", None), "VDC2", {"display": "secondary", "function": "dc_volts"}, True),
        (("ADC", None), "TRIGGER 2", {"trigger": 2}, False),
        (("VDC", None), "OHMS", {"function": "ohms"}, False),
    ],
)
async def test_a_change_in_current_says_that_the_circuit_may_be_open(
    tmp_path, displays, text, args, said
):
    # Nothing is lost, or the answer to the command itself, or to the line after it.
    for way, lost in itertools.product(("set", "configure"), (None, 0, 1)):
        async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
            rig.sim.move_lead("mA")
            rig.sim.turn("function", displays[0])
            rig.sim.turn("secondary", displays[1])
            send = rig.sim._send

            def answer(due, data, rig=rig, send=send, lost=lost):
                since = rig.lines[rig.lines.index(text) :] if text in rig.lines else []
                if lost is None or len(since) != lost + 1:
                    return send(due, data)
                if b">" in data:  # its prompt, once
                    rig.sim._send = send

            rig.sim._send = answer
            call = rig.set(text) if way == "set" else rig.configure(**args)
            if lost is None:
                notes = (await call).notes
            else:
                with pytest.raises(AmbiguousIO) as caught:
                    await call
                notes = caught.value.__notes__
            assert text in rig.lines and notes.count(MAY_OPEN) == said, (way, lost)


@pytest.mark.parametrize(
    ("model", "text", "args"),
    [
        ("45", "WIRE4", {"function": "ohms_4w"}),
        ("45", "MNMX", {"rate": "F", "minmax": "both"}),
        ("DMM4020", "DIODE2", {"display": "secondary", "function": "diode"}),
    ],
)
async def test_a_command_that_the_meter_lacks_is_never_sent(
    tmp_path, model, text, args
):
    def sim(**options):
        return make_sim(model=model, **options)

    async with meter_rig(FAMILY, sim, tmp_path) as rig:
        for call in (rig.set(text), rig.configure(**args)):
            with pytest.raises(ToolError, match="wasn't sent: .*commands"):
                await call
        assert rig.requested(rig.lines) in ([], ["PRINT 0"]), rig.lines


async def test_a_refused_setting_changed_nothing(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        rig.sim.turn("secondary", "AAC")
        result = await rig.configure(display="secondary", function="frequency")
        assert result.stopped and "refused FREQ2" in result.stopped
        assert result.sent == [] and MAY_OPEN not in result.notes
        assert result.summary().startswith(
            "Beamfind stopped changing the meter. Requested settings accepted: none."
        )


async def test_a_direct_set_forgets_the_wire_mode(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        await rig.configure(function="ohms_4w")
        assert rig.driver.wire_mode_as_sent == 4  # as last sent
        known = rig.driver.remembered
        await rig.run(
            lambda ctx: rig.driver.before_direct(ctx, parse(CATALOG, "RATE F")),
            writes=True,
        )
        assert rig.driver.wire_mode_as_sent is None
        assert rig.driver.remembered == known  # what the comparison goes by


# --- Settings, and what a call says when it stops ------------------------------------


async def test_a_step_read_back_checks_the_displays_it_rests_on(tmp_path):
    # A recall during an ordinary step's read-back: the rate reads back right,
    # but the primary isn't what the next step was judged for, so it stops.
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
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
        ({"minmax": "min"}, 1, "V", "the lowest reading so far"),
        ({"minmax": "max"}, 1, "V", "the highest reading so far"),
        ({"hold": True}, 1, "V", "the last held reading"),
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
        assert reading.range is None or unit == "V"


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
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        await rig.configure(db="db")
        await rig.configure(rel=True)
        result = await rig.configure(range=2, db="power", rel=False)
        assert result.stopped is None, result.stopped
        assert result.sent[0] == "DBCLR", result.sent
        assert result.after.primary.autorange is False, result.after
        assert result.after.primary.range == 2, result.after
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
        result = await rig.configure(range="auto", rel=True)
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


def emulating(rig) -> None:
    rig.sim.emulation_switch()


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
    ("args", "arrange", "sent", "said"),
    [
        (
            {"rate": "F"},
            not_taken("RATE F"),
            ["RATE F"],
            "RATE F isn't in effect: RATE? read S, not F",
        ),
        (
            {"rate": "F"},
            recalled,
            ["RATE F"],
            "after RATE F, the displays read primary OHMS",
        ),
        (
            {"hold": True},
            unreadable("MOD?"),
            ["HOLD"],
            "HOLD couldn't be verified: MOD? read unknown",
        ),
        # Not the last step: the next one doesn't go.
        (
            {"function": "ac_current", "range": 10, "trigger": 2},
            not_taken("RANGE 4"),
            ["AAC", "RANGE 4"],
            "RANGE 4 isn't in effect: AUTO? read 1, not 0",
        ),
    ],
    ids=["not taken", "recalled", "unread", "not the last"],
)
async def test_a_step_not_in_effect_is_named(tmp_path, args, arrange, sent, said):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:
        rig.sim.move_lead("10A")
        rig.sim.turn("function", "ADC")
        arrange(rig)
        result = await rig.configure(**args)
        assert result.sent == sent
        assert result.stopped and said in result.stopped, result.stopped


@pytest.mark.parametrize(
    ("args", "arrange", "sent", "said"),
    [
        ({"function": "ohms_4w", "range": 2e3}, None, ["OHMS", "WIRE4", "RANGE 2"], ""),
        ({"function": "ohms_2w", "count": 3}, None, ["OHMS", "WIRE2"], ""),
        ({"rate": "F", "count": 0}, None, ["RATE F"], ""),
        ({}, None, [], ""),
        ({"function": "dc_current"}, None, ["ADC"], NOWHERE),
        # No setting goes out if no reading can come, and no reading if one didn't take.
        ({"rate": "F"}, ("trigger", 4), None, "unavailable with trigger type 4"),
        ({"rate": "F"}, ("modifier", "HOLD"), None, "Touch Hold is on"),
        ({"rate": "F"}, not_taken("RATE F"), ["RATE F"], "RATE? read S, not F"),
        ({"function": "ohms_2w"}, emulating, None, "in its Fluke 45 mode"),
        ({"function": "ohms_4w"}, emulating, None, "in its Fluke 45 mode"),
    ],
)
async def test_measure_sets_the_meter_and_then_reads_it_in_one_call(
    tmp_path, args, arrange, sent, said
):
    unit = meter_unit(FAMILY, current_jack="none")
    async with meter_rig(FAMILY, make_sim, tmp_path, unit=unit) as rig:
        rig.sim.set_input("ohms", 1500)
        await rig.read()
        if isinstance(arrange, tuple):
            rig.sim.turn(*arrange)
        elif arrange:
            arrange(rig)
        count = len(rig.lines)
        call = rig.driver.measure(rig.call, MeasureArgs(**args))
        if sent is None:
            with pytest.raises(ToolError, match=said):
                await call
            assert rig.requested(rig.since(count)) == []
            return
        result = await call
        lines, wanted = rig.since(count), args.get("count", 1)
        assert result.sent == sent and lines.count("REMS") == lines.count("LOCS") == 1
        if arrange:
            wanted = 0
            assert said in result.stopped and said in result.summary()
            assert result.partial and not result.readings
        else:
            assert result.stopped is None and not result.partial
            assert said in " ".join(result.notes)
        assert lines.count("MEAS1?") == wanted == len(result.readings)
        if "ohms" in args.get("function", ""):
            assert {(r.unit, r.value) for r in result.readings} == {("ohm", 1500)}
        rate = "S" if arrange else args.get("rate", "S")
        assert result.after.rate == rate


async def test_a_lost_read_back_still_says_what_was_sent(tmp_path):
    async with meter_rig(FAMILY, make_sim, tmp_path) as rig:

        def lose(ctx):
            raise AmbiguousIO("read", "FUNC1?", "the answer was lost")

        rig.driver._read_back = lose
        with pytest.raises(AmbiguousIO) as caught:
            await rig.configure(rate="F")
        notes = getattr(caught.value, "__notes__", [])
        assert "Settings sent before the failure: RATE F" in notes, notes
