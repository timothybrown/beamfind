"""The meter's effect table (``beamfind.meter.effects``) and its marked tool.

The expected outcomes are written from the design's effect table, row by row,
never read from the table under test: "C" is CONFIGURE, "C+before" and
"C+after" CONFIGURE with a probe of the 10 A jack before or right after the step,
"E" ENERGIZE, "refused" refused on every route, "unread" a judgement that depends
on a display not read.
"""

from dataclasses import dataclass

import pytest
from meter.conformance import meter_unit

from beamfind.app import App
from beamfind.bench_tools import _armable
from beamfind.catalog.model import load_catalog
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.instruments.fluke45 import Fluke45Family
from beamfind.meter.effects import (
    OFF,
    Bench,
    Displays,
    Function,
    Neutral,
    RangeOp,
    Rate,
    Trigger,
    Wires,
    after,
    judge,
    judge_steps,
    reckon_path,
)

pytestmark = pytest.mark.anyio


@dataclass(frozen=True)
class Case:
    op: object
    primary: str | None
    secondary: str | None
    dmm4020: str
    fluke45: str
    jack: str = "10A"
    mismatch: bool = False


def rows(row: str, *cases: Case):
    return [pytest.param(case, id=f"{row}-{i}") for i, case in enumerate(cases)]


TABLE = [
    # Any non-current function or the wire mode, on either display, with no
    # current function before or after.
    *rows(
        "non-current",
        Case(Function("primary", "OHMS"), "VDC", OFF, "C", "C"),
        Case(Function("primary", "CONT"), "OHMS", OFF, "C", "C"),
        Case(Function("primary", "DIODE"), "CONT", OFF, "C", "C"),
        Case(Function("secondary", "VAC"), "VDC", OFF, "C", "C"),
        Case(Function("primary", "VDC"), "VAC", "FREQ", "C", "C"),
        Case(Wires(4), "OHMS", OFF, "C", "C"),
    ),
    # A range-affecting operation or a rate change with no current function.
    *rows(
        "range-no-current",
        Case(RangeOp("RANGE"), "VDC", OFF, "C", "C"),
        Case(RangeOp("DBCLR"), "VDC", "VAC", "C", "C"),
        Case(RangeOp("MNMX"), "OHMS", OFF, "C", "C"),
        Case(Rate("F"), "OHMS", OFF, "C", "C"),
    ),
    # Add, change or clear a non-current secondary while a current primary stays.
    *rows(
        "secondary-beside-current",
        Case(Function("secondary", "VDC"), "ADC", OFF, "C", "C"),
        Case(Function("secondary", "VAC"), "AAC", "VDC", "C", "C"),
        Case(Function("secondary", OFF), "ADC", "VDC", "C", "C"),
    ),
    # Enter DC or AC current on the primary: CONFIGURE on a declared 10 A jack with
    # no mismatch recorded, probed right after; ENERGIZE otherwise.
    *rows(
        "enter-primary",
        Case(Function("primary", "ADC"), "VDC", OFF, "C+after", "E"),
        Case(Function("primary", "AAC"), "OHMS", OFF, "C+after", "E"),
        Case(Function("primary", "ADC"), "VDC", OFF, "E", "E", jack="mA"),
        Case(Function("primary", "ADC"), "VDC", OFF, "E", "E", jack="none"),
        Case(Function("primary", "ADC"), "VDC", OFF, "E", "E", mismatch=True),
    ),
    # A range-affecting operation in a current function, in either jack.
    *rows(
        "range-in-current",
        Case(RangeOp("RANGE"), "ADC", OFF, "C", "E", jack="mA"),
        Case(RangeOp("AUTO"), "AAC", OFF, "C", "E"),
        Case(RangeOp("REL"), "ADC", OFF, "C", "E"),
        Case(RangeOp("DBCLR"), "ADC", OFF, "C", "E"),
        Case(RangeOp("FIXED"), "AACDC", OFF, "C", "E"),
        Case(RangeOp("MMCLR"), "ADC", "VDC", "C", "E"),
    ),
    # A range-affecting operation on a non-current display beside a current one.
    *rows(
        "range-beside-current",
        Case(RangeOp("RANGE"), "VDC", "ADC", "C", "E"),
        Case(RangeOp("RELCLR"), "VAC", "AAC", "C", "E"),
    ),
    # A rate change while either display is a current function.
    *rows(
        "rate-with-current",
        Case(Rate("F"), "ADC", OFF, "C", "E"),
        Case(Rate("S"), "VDC", "AAC", "C", "E"),
    ),
    # Leave DC or AC current (a primary change clearing a current secondary, and a
    # CLR2 that clears one, included): CONFIGURE with a probe before, made while
    # still in the function; ENERGIZE otherwise.
    *rows(
        "leave",
        Case(Function("primary", "VDC"), "ADC", OFF, "C+before", "E"),
        Case(Function("primary", "OHMS"), "AAC", OFF, "C+before", "E", jack="mA"),
        Case(Function("secondary", OFF), "ADC", "AAC", "C+before", "E"),
        Case(Function("secondary", "VAC"), "AAC", "ADC", "C+before", "E"),
        # No current primary to probe in: the prompt.
        Case(Function("primary", "VAC"), "VDC", "ADC", "E", "E"),
        Case(Function("secondary", OFF), "VDC", "ADC", "E", "E"),
    ),
    # Enter DC or AC current on the secondary: CONFIGURE on a declared 10 A jack, no
    # mismatch, a current primary and a probe before; ENERGIZE otherwise.
    *rows(
        "enter-secondary",
        Case(Function("secondary", "ADC"), "ADC", OFF, "C+before", "E"),
        Case(Function("secondary", "AAC"), "ADC", "VDC", "C+before", "E"),
        Case(Function("secondary", "ADC"), "VDC", OFF, "E", "E"),
        Case(Function("secondary", "AAC"), "ADC", OFF, "E", "E", jack="mA"),
        Case(Function("secondary", "AAC"), "ADC", OFF, "E", "E", mismatch=True),
    ),
    # Enter or leave AC+DC current.
    *rows(
        "ac-dc-current",
        Case(Function("primary", "AACDC"), "VDC", OFF, "E", "E"),
        Case(Function("primary", "VDC"), "AACDC", OFF, "E", "E"),
        Case(Function("primary", "AACDC"), "ADC", OFF, "E", "E"),
    ),
    # CLR2 of a non-current secondary.
    *rows(
        "clear-non-current",
        Case(Function("secondary", OFF), "VDC", "VAC", "C", "C"),
        Case(Function("secondary", OFF), "VDC", OFF, "C", "C"),
    ),
    # Trigger types 1-3, *TRG, the modifiers that don't affect the range: whatever
    # the displays read.
    *rows(
        "neutral",
        Case(Trigger(2), "ADC", OFF, "C", "C"),
        Case(Neutral("*TRG"), "AAC", "VDC", "C", "C"),
        Case(Neutral("HOLD"), "ADC", OFF, "C", "C"),
        Case(Neutral("COMPHI"), "VDC", OFF, "C", "C"),
        Case(Trigger(1), None, None, "C", "C"),
    ),
    # Trigger types 4 and 5: refused.
    *rows(
        "trigger-4-5",
        Case(Trigger(4), "VDC", OFF, "refused", "refused"),
        Case(Trigger(5), "ADC", OFF, "refused", "refused"),
    ),
    # Several rows: the strictest. DC to AC current is an entry and a leave.
    *rows(
        "strictest",
        Case(Function("primary", "AAC"), "ADC", OFF, "C+before+after", "E"),
        Case(Function("primary", "ADC"), "AAC", "VDC", "E", "E", jack="mA"),
    ),
    # No row: ENERGIZE (the wire mode in a current function).
    *rows("no-row", Case(Wires(4), "ADC", OFF, "E", "E")),
    # A display not read: unread, on either profile.
    *rows(
        "unread",
        Case(RangeOp("RANGE"), None, OFF, "unread", "unread"),
        Case(Function("primary", "OHMS"), "VDC", None, "unread", "unread"),
        Case(Rate("M"), "VDC", None, "unread", "unread"),
    ),
]


def shown(judged) -> str:
    if judged.unread:
        return "unread"
    if judged.effect is Effect.FORBIDDEN:
        return "refused"
    if judged.effect is Effect.ENERGIZE:
        return "E"
    return "+".join(["C", *(w for w in ("before", "after") if w in judged.probe)])


@pytest.mark.parametrize("case", TABLE)
def test_effect_table(case: Case):
    before = Displays(case.primary, case.secondary)
    for profile, expected in (("dmm4020", case.dmm4020), ("fluke45", case.fluke45)):
        bench = Bench(profile, case.jack, case.mismatch)
        assert shown(judge(case.op, before, bench)) == expected, profile
    # With no profile identified, nothing is ordinary.
    unknown = judge(case.op, before, Bench(None, case.jack, case.mismatch))
    assert unknown.effect is Effect.ENERGIZE


def test_effect_table_catalog_rows():
    # The rows the catalog alone decides: *RST internal and unused, SAVE
    # DESTRUCTIVE and CALL ENERGIZE with no tool to send them, RWLS, LWLS and *TST?
    # FORBIDDEN, and the current mnemonics CONFIGURE and internal (the table, not
    # the form, decides their route).
    catalog = load_catalog(Fluke45Family.catalog_path())
    forms = {
        form.wire: form
        for entry in catalog.entries
        for form in (entry.set, entry.query)
        if form is not None
    }
    assert forms["*RST"].internal and forms["SAVE"].internal and forms["CALL"].internal
    assert forms["SAVE"].effect is Effect.DESTRUCTIVE
    assert forms["CALL"].effect is Effect.ENERGIZE
    for wire in ("RWLS", "LWLS", "*TST?"):
        assert forms[wire].effect is Effect.FORBIDDEN and forms[wire].refused, wire
    for wire in ("ADC", "AAC", "AACDC", "ADC{d}", "AAC{d}"):
        assert forms[wire].effect is Effect.CONFIGURE and forms[wire].internal, wire


def test_each_step_is_judged_in_the_state_it_runs_in():
    ten_amp = Bench("dmm4020", "10A", False)
    # From DC current: resistance, then 4-wire. The wire mode runs in resistance,
    # where it is ordinary; judged in the state before the call (DC current), it
    # would match no row.
    from_current = Displays("ADC", OFF)
    judged = judge_steps([Function("primary", "OHMS"), Wires(4)], from_current, ten_amp)
    assert [shown(j) for j in judged] == ["C+before", "C"]
    assert shown(judge(Wires(4), from_current, ten_amp)) == "E"
    # The other way: from DC volts into DC current, then 4-wire, which then runs in
    # DC current: no row covers it there, though it would pass in DC volts.
    from_volts = Displays("VDC", OFF)
    judged = judge_steps([Function("primary", "ADC"), Wires(4)], from_volts, ten_amp)
    assert [shown(j) for j in judged] == ["C+after", "E"]
    assert shown(judge(Wires(4), from_volts, ten_amp)) == "C"
    # On the Fluke 45 profile, leaving current for DC volts and then a rate change:
    # the leave needs the prompt, and the rate change, run in DC volts, doesn't.
    fluke45 = Bench("fluke45", "10A", False)
    judged = judge_steps([Function("primary", "VDC"), Rate("F")], from_current, fluke45)
    assert [shown(j) for j in judged] == ["E", "C"]
    assert shown(judge(Rate("F"), from_current, fluke45)) == "E"
    # A current secondary cleared, then a range change, which runs with no current
    # function on either display.
    beside = Displays("VDC", "AAC")
    judged = judge_steps(
        [Function("secondary", OFF), RangeOp("RANGE")], beside, fluke45
    )
    assert [shown(j) for j in judged] == ["E", "C"]


async def test_the_current_path_tool_is_marked_and_never_armable(tmp_path):
    app = App(
        BenchConfig(units={"meter": meter_unit(Fluke45Family)}, state_dir=tmp_path)
    )
    specs = {spec.name: spec for spec in app.registry.specs()}
    spec = specs["meter_current_path"]
    assert spec.effect is Effect.ENERGIZE and spec.marked
    assert spec.armable is False
    # No arming grant covers it: bench_armed_call runs only armable tools on an
    # output-bearing unit, and a meter has no outputs.
    assert not _armable(app, spec)
    # Every other meter tool is unmarked.
    for name in ("meter_status", "meter_read", "meter_configure"):
        assert not specs[name].marked, name
        assert not _armable(app, specs[name]), name


@pytest.mark.parametrize(
    ("primary", "secondary", "op", "expected"),
    [
        # A current function entered with none left: an entry, even beside another.
        ("VDC", OFF, Function("primary", "ADC"), "enters"),
        ("ADC", OFF, Function("secondary", "AAC"), "enters"),
        ("ADC", "VDC", Function("secondary", "AAC"), "enters"),
        # One left with none entered: a leave, even with another still on.
        ("ADC", OFF, Function("primary", "VDC"), "leaves"),
        ("ADC", "AAC", Function("secondary", OFF), "leaves"),
        ("ADC", "AAC", Function("secondary", "VDC"), "leaves"),
        ("VDC", "ADC", Function("primary", "OHMS"), "leaves"),
        # One left for another: a change of function.
        ("ADC", OFF, Function("primary", "AAC"), "changes function"),
        ("VDC", "ADC", Function("primary", "AAC"), "changes function"),
        ("ADC", "AAC", Function("secondary", "ADC"), "changes function"),
        # Neither: the range or rate in current, or untouched.
        ("ADC", OFF, RangeOp("RANGE"), "changes range"),
        ("VDC", "AAC", Rate("F"), "changes rate"),
        ("ADC", OFF, Function("secondary", "VDC"), None),
        ("VDC", OFF, Function("primary", "OHMS"), None),
    ],
)
def test_the_current_path_is_reckoned_from_what_is_entered_and_left(
    primary, secondary, op, expected
):
    before = Displays(primary, secondary)
    assert reckon_path(before, after(op, before), [op]) == expected
