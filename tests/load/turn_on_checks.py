"""The load contract's checks for turning the input on, and for what may change after
it without asking. ``conformance`` runs them with its own.

A source of 5 V is wired to the load, and the usual call is 0.1 A in constant current
with the preview's envelope: 5.5 V and 0.11 A, so 0.605 W, or 0.6 W on a load with steps of
0.01 W.
"""

import asyncio
import time
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from typing import Any, NamedTuple
from unittest.mock import patch

import pytest

from beamfind.load.approval import Run
from beamfind.workers import Health, Refused, SequenceContext
from tests.test_server import text

SET_BEFORE = Run({}, {"volts": 5.5, "amps": 0.11, "watts": 0.605}, {}, {}, [])


def cases(**inputs):
    """Run a check once for each of these named inputs."""

    def mark(check):
        check.cases = inputs
        return check

    return mark


class Its(NamedTuple):
    """In place of a number that isn't the same on every load: what it's made of, from the
    adapter's ``numbers``."""

    of: Callable[[Any], float]


def fit(r, asked):
    """A case's arguments with this load's own numbers."""
    if isinstance(asked, Its):
        return asked.of(r.adapter.numbers)
    if isinstance(asked, dict):
        return {name: fit(r, value) for name, value in asked.items()}
    return tuple(fit(r, v) for v in asked) if type(asked) is tuple else asked


def said(r, says):
    """A sentence with this load's own numbers in the places that name them."""
    its = r.adapter.numbers
    _, few, more = its.few_amps
    return says.format(
        highest=under(r, 0.11),
        volts=f"{5 + its.volts_step:g}",
        ohms=f"{its.ohms[0]:g}",
        few=f"{few:g}",
        more=f"{more:g}",
        does="only holds" if holds(r, "amps") else "may shut off",
        watts=f"{WATTS.of(its):g}",
    )


def trips(r, says):
    """A sentence with what this load's trip replies report."""
    a = r.adapter
    return says.format(trip=a.trip[1], trips=a.trips, unread=a.unread)


async def restarted(r):
    """Switched off and on. Where nothing shows that, it's found in local, and the user
    gives it back."""
    r.adapter.restart(r.sim)
    if r.adapter.starts_unseen:
        await r.tool("load_status")
        await r.tool("bench_reclaim", instruments=["load"])


STEP = Its(lambda its: round(5 + its.volts_step, 3))


def _with_0_11_a(volts, step):
    """The watts at these volts and 0.11 A, rounded down to the load's step."""
    return float(
        Decimal(str(volts)) * Decimal("0.11") // Decimal(str(step)) * Decimal(str(step))
    )


WATTS = Its(lambda its: _with_0_11_a(5.5, its.watts_step))
STEP_WATTS = Its(lambda its: _with_0_11_a(STEP.of(its), its.watts_step))
LEAST_WATTS = Its(lambda its: its.watts_step)
MOST_OHMS = Its(lambda its: its.ohms[1])


def holds(r, quantity):
    """Whether the load holds at this shutoff setting and stays on, in place of turning
    its input off."""
    return quantity in r.driver.holds


def under(r, amps):
    """The highest cc setpoint that works under this current level."""
    return round(amps - r.driver.cc_margin_steps * 0.001, 3)


def changes(r):
    """The commands sent that change something, remote control apart."""
    a = r.adapter
    return [c for c in r.sent if not c.endswith("?") and c not in (a.remote, a.local)]


def _deadline_passes(r, seconds):
    # Keep the timer itself from turning the input off first.
    r.driver.timer.claim_due = list
    r.clock.sleep(seconds)


def _deadline_in_the_links_gap(r):
    """The next change reads the input, its last check, before the deadline, and the
    link's gap before its command ends after it."""
    clock = r.driver.timer.clock
    deadline = r.driver._cover_book().covers["INPUT"].deadline
    reads, last = r.adapter.reads_s
    _deadline_passes(r, deadline - clock() - reads)
    r.tap.after[r.adapter.measure] = lambda sim: r.clock.sleep(
        deadline - clock() - last
    )


def _deadline_in_the_gap_before_on(r):
    """As above, for a turn-on just committed with 10 s: its last reading comes in time."""
    clock = r.driver.timer.clock
    deadline = clock() + 10
    r.tap.after[r.adapter.levels["watts"]] = lambda sim: _deadline_passes(
        r, deadline - clock() - 0.015
    )


def never_committed(r):
    return not (changes(r) or r.sim.input_on or r.app.journal.operations())


GRANT = {"INPUT": {"volts": 6.0, "amps": 0.2}}


@cases(
    nothing={"asked": {"mode": "cc", "setpoint": 0.1}, "sets": {}},
    a_shutoff_in_amps={
        "asked": {"mode": "cr", "setpoint": 100, "max_amps": 1},
        "sets": {"amps": 1},
    },
    all_of_them={
        "asked": {
            "mode": "cv",
            "setpoint": 4,
            "max_volts": 6,
            "max_amps": 0.2,
            "max_watts": 1,
        },
        "sets": {"volts": 6, "amps": 0.2, "watts": 1},
    },
    the_bench_limits={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "limits": True,
        "sets": {"volts": 30, "amps": 2},
        "stay": True,
    },
    one_in_the_way={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "panel": ("CURR", 0.05),
        "sets": {"amps": None},  # to its rating
    },
    one_with_just_enough_room={
        "asked": {"mode": "cc", "setpoint": 0.9},
        "panel": ("CURR", 0.99),
        "sets": {},
    },
    one_close_by={
        "asked": {"mode": "cc", "setpoint": 0.9},
        "panel": ("CURR", 0.92),
        "sets": {"amps": None},  # but not where the load only holds there
    },
    a_sweep_down={
        "asked": {"mode": "cv", "setpoint": 10, "change_to": 4},
        "panel": ("VOLT", 7),
        "sets": {"volts": None},
    },
    a_slower_shutoff_of_the_panels={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "limits": True,
        "panel": ("CURR", 2),
        "delay_s": 3,
        "sets": {"volts": 30},
        "stay": True,
    },
    a_shutoff_that_is_off={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "limits": True,
        "off_at": 1,
        "sets": {"volts": 30, "amps": 2},
        "stay": True,
    },
    a_run_with_a_shutoff_that_was_off={
        "asked": {"mode": "cc", "setpoint": 0.1, "max_amps": 1},
        "limits": True,
        "off_at": 0.5,
        "sets": {"volts": 30, "amps": 1},
        "after": {"volts": 30, "amps": 2},
    },
    one_above_what_can_be_sent={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "most_sent": {"amps": 5},
        "sets": {},
    },
)
async def a_turn_on_sets_only_the_limits_that_were_asked_for(
    r,
    asked,
    sets,
    *,
    limits=False,
    panel=None,
    delay_s=1,
    off_at=None,
    most_sent=None,
    stay=False,
    after=None,
):
    """Or that the bench file has, or that the setting needs. The others stay as they are,
    and what's for one run goes back."""
    if panel == ("CURR", 0.92) and "amps" in r.driver.holds:
        sets = {}
    a = r.adapter
    if not limits:
        raised = await r.raise_limits(volts="none", amps="none")
        assert not raised.is_error, text(raised)
    if panel is not None:
        r.sim.panel_set_level(*panel)
        if panel[0] == "CURR" and hasattr(r.driver, "with_amps") and r.driver.with_amps:
            r.sim.panel_shutoff(True, panel[1], delay_s)
    if off_at is not None and r.driver.with_amps:
        r.sim.panel_shutoff(False, off_at, delay_s)
    if most_sent is not None:
        r.driver.most_sent = {**r.driver.most_sent, **most_sent}
    a.set_source(r.sim, 5, 0.2)
    was = r.log.own_by_quantity()
    preview = await r.preview(**asked)
    call = preview["arguments"]
    named = {name: value for name, value in call.items() if name != "notes"}
    assert named == asked | {"timer_s": "none"} and changes(r) == []
    result = await r.tool("load_input_on", **call)
    assert not result.is_error, text(result)
    now = r.log.own_by_quantity()
    sets = {q: v or getattr(r.driver.row, q) for q, v in sets.items()}
    assert now == was | sets
    assert delay_s == 1 or not r.driver.with_amps or r.sim.shutoff["delay_s"] == delay_s
    await r.tool("load_input_off")
    assert r.log.own_by_quantity() == (now if stay else was) | (after or {})
    if off_at is not None and r.driver.with_amps:
        assert (r.sim.shutoff["on"], r.sim.shutoff["amps"]) == (1, 2)


@cases(
    lowered={"to": 1, "then": 1},
    raised={"to": 3, "then": 3},
    removed={"to": "none", "then": None},  # to its rating
    removed_during_a_run={"to": "none", "then": None, "live": True},
    set_by_hand={"to": 3, "then": 1.2, "panel": 1.2},
    beside_an_old_record={"to": 1, "then": 1, "record": (30, 0.5)},
)
async def the_loads_own_shutoff_follows_a_bench_limit(
    r, to, then, *, live=False, panel=None, record=None
):
    """Which it is while the limit has a number. One set at the panel since stays."""
    await r.input_on(max_volts=30, max_amps=2, max_watts=60)
    await r.tool("load_input_off")
    if live:
        await r.input_on(max_volts=30, max_amps=1.5, max_watts=60)
    if panel is not None:
        await r.tool("bench_release", instruments=["load"])
        r.sim.panel_set_level("CURR", panel)
        if r.driver.with_amps:
            r.sim.panel_shutoff(True, panel, 1)
    if record is not None:  # which a restart of the service finds in the journal
        r.driver.changed.begin({"amps": record})
    if to == 1:
        changed = await r.tool("load_limits_lower", limits={"INPUT": {"amps": to}})
    else:
        changed = await r.raise_limits(amps=to)
    assert not changed.is_error, text(changed)
    assert "the load's own shutoffs" in text(changed)
    await r.tool("load_input_off")
    now = r.log.own_by_quantity()
    assert (now["volts"], now["amps"]) == (30, then or r.driver.row.amps)


@cases(
    cc={"asked": {"mode": "cc", "setpoint": 0.1}, "less": 0.05, "more": 0.101},
    cp={"asked": {"mode": "cp", "setpoint": 0.3}, "less": 0.2, "more": 0.31},
    cr={"asked": {"mode": "cr", "setpoint": 100}, "less": 200, "more": 99},
    cv={"asked": {"mode": "cv", "setpoint": 4}, "less": 4.5, "more": 3.9},
    cc_to={
        "asked": {"mode": "cc", "setpoint": 0.1, "change_to": 0.15},
        "less": 0.15,
        "more": 0.151,
    },
    cr_to={
        "asked": {"mode": "cr", "setpoint": 100, "change_to": 50},
        "less": 50,
        "more": 49,
    },
    cv_under_a_shutoff={
        "asked": {"mode": "cv", "setpoint": 4, "max_volts": 6},
        "less": 5,
        "more": 12,
        "says": "The load's own shutoffs allow up to",
    },
)
async def a_live_change_draws_no_more_than_was_approved(
    r, asked, less, more, says="The approval goes"
):
    preview = await r.preview(**asked)
    assert not (await r.tool("load_input_on", **preview["arguments"])).is_error
    changed = await r.tool("load_configure", setpoint=less)
    assert not changed.is_error, text(changed)
    r.mark()
    refused = await r.tool("load_configure", setpoint=more)
    assert refused.is_error and says in text(refused), text(refused)
    assert changes(r) == [] and r.sim.input_on


@cases(
    max_volts={"without": "max_volts"},
    max_amps={"without": "max_amps"},
    max_watts={"without": "max_watts"},
    timer_s={"without": "timer_s"},
)
async def an_armed_turn_on_needs_the_grants_bounds_and_a_timer(r, without):
    if not r.driver.identity or r.driver.identity.unconfirmed:
        return  # no grant covers it
    await r.arm(6.0, 0.20005)  # more digits than any load takes
    call = (await r.preview(mode="cc", setpoint=0.1))["arguments"]
    assert (call["max_volts"], call["max_watts"], call["change_to"]) == (6, 1.2, 0.199)
    less = call | {"timer_s": "none"}
    if without != "timer_s":
        less = {name: value for name, value in call.items() if name != without}
    for arguments in (less, call):
        done = await r.tool(
            "bench_armed_call", tool="load_input_on", arguments=arguments
        )
        assert done.is_error is (arguments is less), text(done)
        assert r.sim.input_on is (arguments is call)


@cases(
    cc={
        "asked": {"mode": "cc", "setpoint": 0.1, "max_amps": 0.109},
        "says": "its shutoff is at 0.109 A, less than 10% above the 0.1 A that this setting"
        " implies. At least 0.11 A leaves more room.",
    },
    cr={
        "asked": {"mode": "cr", "setpoint": 47, "max_amps": 0.117},
        "says": "the 0.106 A that this setting implies. At least 0.118 A",
    },
    cp={
        "asked": {"mode": "cp", "setpoint": 0.5, "max_amps": 0.101},
        "says": "the 0.1 A that this setting implies. At least 0.11 A",
    },
    cv={"asked": {"mode": "cv", "setpoint": 4, "max_amps": 0.01}},
    a_tenth={"asked": {"mode": "cc", "setpoint": 0.1, "max_amps": 0.11}},
    cc_a_step_over={
        "asked": {"mode": "cc", "setpoint": 0.019, "max_amps": 0.02},
        "says": "its shutoff is at 0.02 A, less than 10% above the 0.019 A that this setting"
        " implies. At least 0.021 A",
    },
    cr_at_its_current={
        "asked": {
            "mode": "cr",
            "setpoint": Its(lambda its: its.few_amps[0]),
            "max_amps": Its(lambda its: its.few_amps[1]),
        },
        "says": "the {few} A that this setting implies. At least {more} A",
    },
    just_under_a_tenth={
        "asked": {"mode": "cc", "setpoint": 0.105, "max_amps": 0.115},
        "says": "At least 0.116 A",
    },
    left_out={"asked": {"mode": "cc", "setpoint": 0.105}},
    left_out_at_the_least_cc={"asked": {"mode": "cc", "setpoint": 0.001}},
    left_out_at_the_least_cr={"asked": {"mode": "cr", "setpoint": MOST_OHMS}},
    left_out_at_the_least_cp={"asked": {"mode": "cp", "setpoint": LEAST_WATTS}},
    held_by_a_grant={
        "asked": {"mode": "cc", "setpoint": 0.19, "grant": GRANT},
        "says": "its shutoff is at 0.2 A, less than 10% above the 0.19 A",
    },
    held_by_the_bench_limit={
        "asked": {"mode": "cc", "setpoint": 1.9},
        "says": "its shutoff is at 2 A, less than 10% above the 1.9 A",
    },
)
async def preview_warns_if_max_amps_leaves_the_rising_current_under_a_tenth(
    r, asked, says=None
):
    preview = await r.preview(**fit(r, asked))
    notes = " ".join(preview["notes"])
    assert preview["arguments"] is not None  # a warning, and no refusal
    warns = says is not None and not holds(r, "amps")
    assert ("may shut itself off as it turns on" in notes) == warns, notes
    assert not warns or said(r, says) in notes, notes


@cases(
    its_envelope={
        "asked": {"mode": "cv", "setpoint": 5.6, "max_volts": 5.5},
        "says": "The load's own shutoffs allow up to 5.5 V. Ask the user what they want:"
        " 5.5 V or less, a higher shutoff or none.",
    },
    a_grant={
        "asked": {"mode": "cv", "setpoint": 7, "grant": GRANT},
        "says": "The load's own shutoffs allow up to 6 V.",
    },
    the_bench_limits={
        "asked": {"mode": "cc", "setpoint": 2},
        "says": "The load's own shutoffs allow up to {highest} A. At 2 A the load {does}."
        " Ask the user what they want: {highest} A or less, a higher shutoff or none. A"
        " bench limit is a shutoff too, and load_limits_raise raises it.",
    },
    an_input_already_on={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "says": "load INPUT is already on. Nothing was changed. Check load_status for this"
        " session's approval before using load_configure",
        "on": True,
    },
    short_with_the_panel_free={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "says": "SHORT is on. Turn it off at the panel.",
        "short": True,
    },
    short_on_a_held_load_whose_input_is_unread={
        "asked": {"mode": "cc", "setpoint": 0.1},
        "says": "SHORT is on. Have the session that holds the load turn the input off with"
        " load_input_off and release it with bench_release, then turn SHORT off",
        "short": True,
        "unread": True,
    },
)
async def preview_names_what_stops_a_call_and_the_way_past_it(
    r, asked, says, on=False, short=False, unread=False
):
    if on:
        r.turn_on()
    if short:
        r.adapter.switch_short(r.sim)  # before a hold locks the panel
    if unread:
        await r.hold()
        r.tap.answers[r.adapter.input] = [r.adapter.not_off[0]]
    preview = await r.preview(**asked)
    assert preview["arguments"] is None
    said = " ".join(preview["blocked"])
    does = "only holds" if holds(r, "amps") else "may shut off"
    assert says.format(highest=under(r, 2), does=does) in said, said


@cases(
    left_out={
        "change": lambda notes: notes[1:],
        "names": "Turn on the load with a 0.1 A target.",
    },
    reworded={
        "change": lambda notes: [notes[0].replace("0.1", "0.01"), *notes[1:]],
        "names": "Turn on the load with a 0.1 A target.",
    },
    for_another_timer={"change": list, "names": "after 60 s", "timer_s": 60},
)
async def input_on_refuses_notes_that_differ_naming_the_right_lines(
    r, change, names, timer_s=600
):
    call = await r.arguments()
    changed = {"notes": change(call["notes"]), "timer_s": timer_s}
    refused = await r.tool("load_input_on", **call | changed)
    assert refused.is_error and names in text(refused)
    assert never_committed(r)


SWITCH = "Switch it off and on at its power switch, then try again."
AGAIN = (
    "To use it again, turn INPUT off with load_input_off, switch the load off and on at"
    " its power switch, then start again with load_preview_input_on."
)


@cases(
    current={
        "reply": "trip_reply",
        "says": f"The load shut itself off for {{trip}}. {SWITCH}",
    },
    voltage_and_power={
        "reply": "trips_reply",
        "says": f"The load shut itself off for {{trips}}. {SWITCH}",
    },
    unread={
        "reply": "unread_flag",
        "says": "{unread}",
    },
    current_under_a_grant={
        "reply": "trip_reply",
        "says": f"The load shut itself off for {{trip}}. {SWITCH}",
        "granted": True,
    },
)
async def a_turn_on_is_refused_while_a_trip_flag_is_set_or_unread(
    r, reply, says, granted=False
):
    says = trips(r, says)
    call = await r.arguments()  # from before the trip
    if granted:
        await r.arm(6.0, 0.2)
    r.tap.answers[r.adapter.measure] = [getattr(r.adapter, reply)]
    preview = await r.preview(mode="cc", setpoint=0.1)
    assert preview["arguments"] is None and preview["blocked"] == [says]
    refused = await r.tool("load_input_on", **call)
    assert refused.is_error and says in text(refused), text(refused)
    assert never_committed(r)


@cases(
    volts={"wrong": {"max_volts": 30.001}, "says": "bench limit of 30 V"},
    amps={"wrong": {"max_amps": 2.001}, "says": "bench limit of 2 A"},
    source_at_max_volts={"wrong": {"max_volts": 5}, "says": "at least {volts} V"},
    source_above_max_volts={"wrong": {"max_volts": 4.5}, "says": "at least {volts} V"},
    no_level_left={"wrong": {"max_amps": 0.0004}, "says": "may mean no protection"},
    cc_at_its_level={
        "wrong": {"setpoint": 0.11},
        "says": "No setting was sent. The load's own shutoffs allow up to {highest} A. At"
        " 0.11 A the load {does}.\nnext step: ask the user what they want: {highest} A or"
        " less, a higher shutoff",
    },
    cv={
        "wrong": {
            "mode": "cv",
            "change_to": None,
            "setpoint": Its(lambda its: round(5.5 + its.volts_step, 3)),
        },
        "says": "5.5 V or less, a higher shutoff or none",
    },
    cp={
        "wrong": {
            "mode": "cp",
            "change_to": None,
            "setpoint": Its(lambda its: round(WATTS.of(its) + its.watts_step, 3)),
        },
        "says": "The load's own shutoffs allow up to {watts} W",
    },
    cr={
        "wrong": {"mode": "cr", "setpoint": Its(lambda its: its.past_ohms[0])},
        "says": "allows a plain decimal from {ohms}",
    },
)
async def input_on_refuses_an_envelope_past_the_limits_or_a_setpoint_past_the_envelope(
    r, wrong, says
):
    refused = await r.tool("load_input_on", **await r.arguments() | fit(r, wrong))
    assert refused.is_error, text(refused)
    assert said(r, says) in text(refused)
    assert never_committed(r)


@cases(
    the_bench_limits={"asked": {"max_volts": 30, "max_amps": 2}, "held": (30, 2, 60)},
    a_step_over_the_source={
        "asked": {"max_volts": STEP},
        "held": (STEP, 0.11, STEP_WATTS),
    },
    # Drawing this near its level the load would shut itself off, so with no source.
    cc_under_its_level={
        "asked": {"setpoint": None, "max_volts": 5.5},
        "held": (5.5, 0.11, WATTS),
        "source": 0,
    },
    cv_at_max_volts={
        "asked": {"mode": "cv", "setpoint": 5.5, "max_amps": 0.11},
        "held": (5.5, 0.11, WATTS),
    },
    cp_at_volts_times_amps={
        "asked": {
            "mode": "cp",
            "setpoint": WATTS,
            "max_volts": 5.5,
            "max_amps": 0.11,
        },
        "held": (5.5, 0.11, WATTS),
        "source": 0,
    },
    # On the bench the load held 0.5 W at a 0.5 W cap for 5 s.
    cp_at_its_cap={
        "asked": {"mode": "cp", "setpoint": 0.5, "max_amps": 0.11, "max_watts": 0.5},
        "held": (5.5, 0.11, 0.5),
        "watts": 0.5,
    },
    cr_at_the_end_of_its_range={
        "asked": {"mode": "cr", "setpoint": MOST_OHMS, "max_amps": 0.11},
        "held": (5.5, 0.11, WATTS),
    },
    between_two_steps={
        "asked": {},
        "sent": {"max_volts": 5.5009, "max_amps": 0.1109},
        "held": (5.5, 0.11, WATTS),
    },
    the_shortest_timer={"asked": {"timer_s": 10}, "held": (5.5, 0.11, WATTS)},
)
async def input_on_accepts_values_exactly_at_the_bounds(
    r, asked, held, sent=None, source=5, watts=None
):
    r.adapter.set_source(r.sim, source, 0.2)
    if watts is not None:
        await r.tool("load_limits_lower", limits={"INPUT": {"watts": watts}})
    if asked.get("setpoint", 0) is None:
        asked = asked | {"setpoint": under(r, 0.11), "max_amps": 0.11}
    asked, held = fit(r, asked), fit(r, held)
    call = await r.arguments(**asked) | (sent or {})
    result = await r.tool("load_input_on", **call)
    assert not result.is_error, text(result)
    data = result.structured_content
    assert data["outputs"] == {"INPUT": "on"}
    assert tuple(data["levels"].values()) == held
    [op] = [o for o in r.app.journal.operations() if o["effect"] == "ENERGIZE"]
    assert op["values"] == {"INPUT": {"volts": held[0], "amps": held[1]}}
    r.clock.sleep(5)
    assert r.sim.input_on


@cases(
    short={
        "what": "short",
        "reply": "on_reply",
        "says": "SHORT is on. Have the session that holds the load release it with"
        " bench_release, then turn SHORT off at the panel.",
    },
    short_unread={"what": "short", "reply": "local_reply", "says": "SHORT couldn't"},
    sense={
        "what": "sense",
        "reply": "on_reply",
        "says": "Remote sense is on. Have the session that holds the load release it with"
        " bench_release, then turn remote sense off at the panel.",
    },
    program={
        "what": "program",
        "reply": "program_reply",
        "says": "Have the session that holds the load release it with bench_release, then"
        " select the normal mode at the panel.",
    },
    program_unread={
        "what": "program",
        "reply": "local_reply",
        "says": "test program couldn't be read",
    },
    readings_unread={
        "what": "measure",
        "reply": "local_reply",
        "says": "The source's voltage couldn't be read",
    },
)
async def input_on_refuses_while_short_remote_sense_or_a_test_program_reads_on(
    r, what, reply, says
):
    call = await r.arguments()
    r.tap.answers[getattr(r.adapter, what)] = [getattr(r.adapter, reply)]
    refused = await r.tool("load_input_on", **call)
    assert refused.is_error and says in text(refused), text(refused)
    assert never_committed(r)


async def input_on_commits_then_writes_mode_setpoint_and_levels_then_turns_on_once(r):
    a = r.adapter
    call = await r.arguments()
    r.mark()
    begin, sent_before = r.driver.timer.begin, []

    def committed(*args):
        sent_before.extend(r.sent)
        begin(*args)

    with patch.object(r.driver.timer, "begin", committed):
        result = await r.tool("load_input_on", **call)
    assert not result.is_error, text(result)
    assert all(c == a.remote or c.endswith("?") for c in sent_before)
    assert sent_before[-1] == a.input
    setting = [a.set_number["cc"].format("0.1"), a.setpoints["cc"]]
    levels = [
        a.set_number["volts"].format("5.5"),
        a.set_number["amps"].format("0.11"),
        a.set_number["watts"].format(f"{WATTS.of(a.numbers):g}"),
        *a.more_sets,
    ]
    order = [*setting, *levels]
    if r.driver.limits_first:  # it takes no setting above those it has
        order = [*levels, *setting]
    assert r.sent[len(sent_before) :] == [
        a.select["cc"],
        a.mode,
        *order,
        *a.asks_levels,
        *([a.input] if r.driver.looks_last else []),
        a.on,
        a.input,
        a.measure,
    ]
    assert r.sim.input_on and r.live == "on"


MODE = "mode cc"
SETPOINT = f"{MODE}, setting 0.1 A"
LIMITS = "shutoff 5.5 V, shutoff 0.11 A, shutoff {watts} W"
LEVELS = f"{SETPOINT}, {LIMITS}"
LEVELS_FIRST = f"{MODE}, {LIMITS}, setting 0.1 A"


def _use_the_panel(r):
    r.adapter.take_panel(r.sim)
    r.adapter.on_off(r.sim)


@cases(
    mode={"answers": lambda a: {a.mode: a.other_mode}, "sent": MODE},
    setpoint={"answers": lambda a: {a.setpoints["cc"]: a.low_level}, "sent": SETPOINT},
    volts={"answers": lambda a: {a.levels["volts"]: a.low_level}, "sent": LEVELS},
    amps={"answers": lambda a: {a.levels["amps"]: a.low_level}, "sent": LEVELS},
    watts={"answers": lambda a: {a.levels["watts"]: a.low_level}, "sent": LEVELS},
    zero={"answers": lambda a: {a.levels["amps"]: a.zero_level}, "sent": LEVELS},
    unread={"answers": lambda a: {a.levels["amps"]: a.local_reply}, "sent": LEVELS},
    refused={
        "answers": lambda a: {a.set_number["cc"].format("0.1"): a.refused},
        "sent": SETPOINT,
    },
    turned_on_at_the_panel={
        "answers": lambda a: {},
        "sent": LEVELS,
        "live": "unknown",
        "then": _use_the_panel,
        "now": " INPUT may be on. Use load_input_off.",
    },
    on_with_the_panel_locked_again={
        "answers": lambda a: {a.levels["volts"]: a.low_level},
        "sent": LEVELS,
        "live": "on",
        "then": lambda r: r.toggle(),
        "now": " INPUT now reads on. Turn it off with load_input_off.",
    },
)
async def a_readback_that_differs_stops_before_inp_1(
    r, answers, sent, live="off", then=None, now=""
):
    call = await r.arguments()
    if r.driver.limits_first and sent != MODE:
        sent = LEVELS_FIRST
    sent = said(r, sent)
    lies = {command: [reply] for command, reply in answers(r.adapter).items()}
    r.tap.after[r.adapter.select["cc"]] = lambda sim: r.tap.answers.update(lies)
    if then is not None:
        r.tap.after[r.adapter.setpoints["cc"]] = lambda sim: then(r)
    refused = await r.tool("load_input_on", **call)
    told = f"Earlier settings sent were {sent}.{now}\n"
    assert refused.is_error and told in text(refused), text(refused)
    assert r.adapter.on not in r.sent and r.live == live
    # Journaled as failed too: as unknown, a restart would bring its timer back.
    op = r.app.journal.operations()[-1]
    assert op["status"] == "failed" and op["outcome_detail"]["sent"] == sent.split(", ")
    assert r.driver.timer.pending_op("INPUT") is None


@cases(
    bench_safe={
        "happens": lambda r: r.worker.begin_safe(),
        "says": "A turn-off was waiting. No settings were sent.",
    },
    timer_loop={
        "happens": lambda r: r.driver.timer.stopped(),
        "says": "send the turn-on. The service timer stopped.",
    },
    deadline={
        "happens": lambda r: _deadline_passes(r, 10),
        "says": "send the turn-on. The timer's deadline passed.",
        "timer_s": 10,
    },
    deadline_in_the_links_gap={
        "happens": _deadline_in_the_gap_before_on,
        "says": "The timer's deadline passed.",
        "timer_s": 10,
    },
    between_levels={
        "happens": lambda r: setattr(
            r.worker,
            "_turn_off_waiting",
            lambda: r.adapter.set_number["volts"].format("5.5") in r.sent,
        ),
        "says": "Earlier settings sent were mode cc, {setting}shutoff 5.5 V.",
        "live": "unknown",
    },
    after_the_last_level={
        "happens": lambda r: setattr(
            r.worker, "_turn_off_waiting", lambda: len(r.driver._sent) == 5
        ),
        "says": "A turn-off was waiting. Earlier settings sent were mode cc",
        "live": "unknown",
        "unread": True,
    },
)
async def input_on_stops_before_inp_1_if_bench_safe_ran_or_the_timer_loop_stopped(
    r, happens, says, timer_s=600, live="off", unread=False
):
    call = await r.arguments(timer_s=timer_s)
    says = says.format(setting="" if r.driver.limits_first else "setting 0.1 A, ")
    commit = SequenceContext.commit

    def commit_then(ctx, *args, **options):
        op_id = commit(ctx, *args, **options)
        happens(r)
        return op_id

    with patch.object(SequenceContext, "commit", commit_then):
        refused = await r.tool("load_input_on", **call)
    vars(r.worker).pop("_turn_off_waiting", None)
    assert refused.is_error and says in text(refused), text(refused)
    assert r.adapter.on not in r.sent and r.live == live
    if unread:  # it doesn't hold the stop up with replies it no longer needs
        after = r.sent[r.sent.index(r.adapter.set_number["volts"].format("5.5")) :]
        assert not set(r.adapter.asks_levels) & set(after), r.sent
    assert r.app.journal.operations()[-1]["status"] == "failed"


@cases(
    done={"timer_s": 60, "live": "on", "status": "done", "pending": ["own"]},
    none={"timer_s": "none", "live": "on", "status": "done", "pending": []},
    none_after_an_older_timer={
        "timer_s": "none",
        "live": "on",
        "status": "done",
        "pending": [],
        "older": True,
    },
    unreadable={
        "timer_s": 60,
        "live": "unknown",
        "status": "unknown",
        "pending": ["own"],
        "replies": lambda a: {a.input: [a.not_off[0]]},
    },
    tripped_at_once={
        "timer_s": 60,
        "live": "off",
        "status": "unknown",
        "pending": ["own"],
        "replies": lambda a: {
            a.input: [a.on_reply, a.off_reply],
            a.measure: [a.trip_reply],
        },
        "says": "The load reported {trip} at turn-on.",
    },
    waiting_turn_off={
        "timer_s": "none",
        "live": "on",
        "status": "unknown",
        "pending": ["older"],
        "older": True,
        "waiting": True,
    },
    tripped_after_an_older_timer={
        "timer_s": 300,
        "live": "on",
        "status": "unknown",
        "pending": ["older", "own"],
        "older": True,
        "replies": lambda a: {a.input: [a.on_reply], a.measure: [a.trip_reply]},
    },
    tripped_with_none_after_one={
        "timer_s": "none",
        "live": "on",
        "status": "unknown",
        "pending": ["older"],
        "older": True,
        "replies": lambda a: {a.input: [a.on_reply], a.measure: [a.trip_reply]},
    },
)
async def input_on_journals_its_timer_and_settles_it_on_every_outcome(
    r,
    timer_s,
    live,
    status,
    pending,
    *,
    older=False,
    replies=None,
    says="",
    waiting=False,
):
    a = r.adapter
    ops = {}
    if older:
        ops["older"] = (await r.input_on())["op_id"]
        r.toggle()  # off at the panel, so its timer still stands
    call = await r.arguments(timer_s=timer_s)
    r.mark()
    if replies is not None:
        r.tap.after[a.on] = lambda sim: r.tap.answers.update(replies(a))
    with patch.object(
        r.worker, "_turn_off_waiting", lambda: waiting and a.on in r.sent
    ):
        data = (await r.tool("load_input_on", **call)).structured_content
    r.tap.answers.clear()
    op = r.app.journal.operations()[-1]
    assert data["outputs"] == {"INPUT": live} and op["status"] == status
    assert op["detail"]["service_timer"]["timer_s"] == timer_s
    ops["own"] = data["op_id"]
    standing = [owed.op_id for owed in r.driver.timer.obligations("INPUT")]
    assert standing == [ops[name] for name in pending]
    by = {} if live == "off" else {"INPUT": data["op_id"]}
    assert r.state.turned_on_by == by and trips(r, says) in " ".join(data["notes"])
    assert not any("didn't turn it on" in notice for notice in r.state.notices)


async def _shuts_off(r, change, reads, third_read=None):
    """Turn the input on, or change it live, on a load that shuts itself off at once:
    its warning reads set, and its input reads on until the last of ``reads``. With no
    ``reads`` the source rises, and the simulated load does it all by itself."""
    a = r.adapter
    if change:
        await r.input_on()
    name = "load_configure" if change else "load_input_on"
    call = {"setpoint": 0.05} if change else await r.arguments()
    third = {a.input: third_read} if third_read else {}

    def shut_off(sim):
        if reads is None:
            a.set_source(sim, 8, 0.2)
            return
        r.tap.answers.update({a.measure: [a.trip_reply], a.input: reads})
        second = lambda sim: r.tap.after.update(third)
        r.tap.after[a.input] = lambda sim: r.tap.after.update({a.input: second})

    r.tap.after[a.set_number["cc"].format("0.05") if change else a.on] = shut_off
    r.mark()
    result = await r.tool(name, **call)
    r.tap.answers.clear()
    if result.is_error:
        return "lost", text(result)
    data = result.structured_content
    live = data["input"] if change else data["outputs"]["INPUT"]
    return live, " ".join(data["notes"])


@cases(
    turn_on={"ends": "INPUT reads off after the turn-on. The approval has ended."},
    change={
        "change": True,
        "ends": "INPUT reads off after the change. The approval has ended.",
    },
    turn_on_never_off={
        "live": "on",
        "ends": "INPUT still reads on after the turn-on. The approval has ended.",
    },
    change_never_off={
        "live": "on",
        "change": True,
        "ends": "INPUT still reads on after the change. The approval has ended.",
    },
    turn_on_link_lost={"live": "lost"},
    change_link_lost={"live": "lost", "change": True},
    turn_on_simulated={"real": True},
    change_simulated={"real": True, "change": True},
)
async def a_shutoff_is_named_once_the_input_reads_off_or_its_lag_is_over(
    r, live="off", change=False, real=False, ends=""
):
    a = r.adapter
    last = {"off": [a.off_reply], "on": [], "lost": [b""]}[live]
    reads = None if real else [a.on_reply] * 3 + last
    found, said = await _shuts_off(r, change, reads)
    what = "high voltage" if real else a.trip[1]
    what += "" if change else " at turn-on"
    assert found == live and f"The load reported {what}. {AGAIN}" in said, said
    assert "get a new approval" not in said and ends in said, said
    if real or live == "lost":
        return
    assert r.live == live
    warned = max(i for i, sent in enumerate(r.sent) if sent == a.measure)
    waited = r.tap.times[-1] - r.tap.times[warned]
    assert live == "off" or 0 <= waited - r.driver.off_lag_s < 0.2, waited
    # About five reads a second, each of which a stop could have to wait for.
    assert r.sent[warned:].count(a.input) <= 1 + waited / 0.2 + 1
    # The simulated input stayed on, so only the want of an approval refuses this.
    r.mark()
    again = await r.tool("load_configure", setpoint=0.04)
    assert again.is_error and "no approval in force" in text(again), text(again)
    assert changes(r) == []


@cases(
    turn_on={},
    change={"change": True},
    turn_on_between_reads={"between": True},
    change_between_reads={"change": True, "between": True},
)
async def a_turn_off_goes_out_at_once_while_a_shutoff_is_waited_out(
    r, change=False, between=False
):
    a, loop, stops = r.adapter, asyncio.get_running_loop(), []
    sleep = r.driver.sleep

    def stop(sim=None):
        # On the worker's thread, with a read or a sleep of the wait under way.
        r.tap.answers.clear()
        came.extend([len(r.sent), r.clock.monotonic()])
        stops.append(asyncio.run_coroutine_threadsafe(r.tool("load_input_off"), loop))
        until = time.monotonic() + 10
        while not r.worker._turn_off_waiting() and time.monotonic() < until:
            time.sleep(0.001)

    def stop_then_sleep(seconds):
        r.driver.sleep = sleep
        stop()
        sleep(seconds)

    came = []
    if between:
        r.driver.sleep = stop_then_sleep
    third = None if between else stop
    found, said = await _shuts_off(r, change, [a.on_reply], third_read=third)
    stopped = await asyncio.wrap_future(stops[0])
    assert found == "on" and AGAIN in said, said
    assert stopped.structured_content["outputs"] == {"INPUT": "off"}
    sent, at = came
    assert r.sent[sent : sent + 4] == [a.input, a.off, a.input, a.measure]
    assert r.tap.times[sent + 1] - at < a.at_once_s and not r.sim.input_on


@cases(
    absent={"identity": b"", "health": Health.ABSENT},
    set_aside={"identity": None, "health": Health.QUARANTINED},
)
async def a_turn_on_the_load_never_confirms_is_unknown_and_names_a_way_that_works(
    r, identity, health
):
    a = r.adapter
    call = await r.arguments()
    lost = {a.input: [b"", None], a.identify: [identity, None]}
    r.tap.after[a.on] = lambda sim: r.tap.answers.update(lost)
    failed = await r.tool("load_input_on", **call)
    assert failed.is_error and "turn it off with load_input_off" in text(failed)
    assert "INPUT may be on. The link failed during turn-on" in text(failed)
    assert r.state.health is health and r.sim.input_on
    assert r.sent.count(a.on) == 1 and a.off not in r.sent
    assert r.driver.timer.pending_op("INPUT") is not None
    stopped = await r.tool("load_input_off")
    assert not stopped.is_error and not r.sim.input_on, text(stopped)


@cases(
    on={
        "replies": ["on_reply"],
        "names": ("load_status", "load_configure", "load_input_off"),
    },
    turned_on_meanwhile={
        "replies": ["off_reply", "on_reply"],
        "names": ("load_status", "load_configure", "load_input_off"),
    },
    unknown={"replies": ["zero_level"], "names": ("load_status",)},
)
async def input_on_refuses_an_input_already_on_or_unknown_naming_the_way(
    r, replies, names
):
    call = await r.arguments()
    r.tap.answers[r.adapter.input] = [getattr(r.adapter, reply) for reply in replies]
    refused = await r.tool("load_input_on", **call)
    assert refused.is_error and all(name in text(refused) for name in names)
    assert never_committed(r)


@cases(
    turn_on={"sends": lambda driver, ctx: driver._send_on(ctx)},
    familys_turn_on={"sends": lambda driver, ctx: driver.send_on(ctx)},
    levels={"sends": lambda driver, ctx: driver._send_run(ctx, SET_BEFORE)},
)
async def nothing_energizing_goes_out_before_a_commit(r, sends):
    def sequence(ctx):
        with r.driver._sequence(ctx, "change"):
            sends(r.driver, ctx)

    with pytest.raises(Refused, match="commit"):
        await r.submit(sequence, writes=True)
    assert changes(r) == []


async def _trips(r):
    r.adapter.set_source(r.sim, 6, 0.2)  # past the approved 5.5 V
    r.clock.sleep(2)
    return await r.tool("bench_status")  # which doesn't read the load


@cases(
    at_once={},
    after_a_status={"between": lambda r: r.tool("load_status")},
    after_a_direct_reading={"between": lambda r: r.direct(r.adapter.input)},
    after_a_direct_identity={"between": lambda r: r.direct(r.adapter.identify)},
    after_the_panel_was_handed_back={
        "between": lambda r: r.tool("bench_release", instruments=["load"])
    },
    after_a_limits_raise={"between": lambda r: r.raise_amps(3)},
    after_a_refused_setpoint={
        "between": lambda r: r.tool("load_configure", setpoint=2, info=r.session),
        "refused": True,
    },
    after_a_trip={"between": _trips, "live": "off"},
)
async def a_live_setpoint_change_inside_the_cover_needs_no_prompt(
    r, between=None, refused=False, live="on"
):
    await r.input_on()
    if between is not None:
        assert (await between(r)).is_error == refused
    r.mark()
    result = await r.tool("load_configure", setpoint=0.05)
    if live == "off" and r.adapter.warns_beside:
        assert result.is_error and SWITCH in text(result), text(result)
        assert changes(r) == []
        return
    assert not result.is_error, text(result)
    data = result.structured_content
    assert (data["mode"], data["setpoint"], data["input"]) == ("cc", 0.05, live)
    assert ("INPUT was off when the setting changed" in " ".join(data["notes"])) == (
        live == "off"
    )
    assert changes(r) == [r.adapter.set_number["cc"].format("0.05")]
    assert r.sim.input_on == (live == "on")


async def _lower_the_limits(r):
    # The protection is lower at the panel for just long enough to lower the limits.
    r.tap.answers[r.adapter.levels["amps"]] = [r.adapter.low_level]
    lowered = await r.tool("load_limits_lower", limits={"INPUT": {"amps": 1}})
    assert not lowered.is_error, text(lowered)
    r.tap.answers.clear()


@cases(
    mode={"answers": lambda a: {a.mode: [a.other_mode]}},
    volts={"answers": lambda a: {a.levels["volts"]: [a.low_level]}},
    amps={"answers": lambda a: {a.levels["amps"]: [a.low_level]}},
    watts={"answers": lambda a: {a.levels["watts"]: [a.low_level]}},
    zero_level={
        "answers": lambda a: {a.levels["amps"]: [a.zero_level]},
        "notice": "load's current shutoff last read 0 A",
    },
    unread_level={"answers": lambda a: {a.levels["amps"]: [a.local_reply]}},
    short={
        "answers": lambda a: {a.short: [a.on_reply]},
        "says": "SHORT is on. Have the session that holds the load turn the input off with"
        " load_input_off and release it with bench_release, then turn SHORT off at the"
        " panel.",
    },
    sense={"answers": lambda a: {a.sense: [a.on_reply]}},
    program={"answers": lambda a: {a.program: [a.program_reply]}},
    tripped={
        "answers": lambda a: {a.measure: [a.trip_reply]},
        "notice": "load last reported {trip} ({flag}).",
        "says": "next step: turn INPUT off with load_input_off, switch the load off and on",
    },
    input_off_by_now={
        "answers": lambda a: {a.input: [a.on_reply, a.off_reply, a.on_reply]}
    },
    limits_lowered_since={"answers": lambda a: {}, "before": _lower_the_limits},
)
async def a_live_change_ends_the_cover_if_the_mode_a_level_short_or_remote_sense_moved(
    r, answers, before=None, notice="", says=""
):
    await r.input_on(max_amps=1.5)
    if before is not None:
        await before(r)
    r.mark()
    r.tap.answers.update(answers(r.adapter))
    refused = await r.tool("load_configure", setpoint=0.05)
    assert refused.is_error and "the approval has ended" in text(refused)
    assert "load_input_off" in text(refused) and says in text(refused)
    flag, trip = r.adapter.trip
    notice = notice.format(trip=trip, flag=flag.upper())
    assert notice in " ".join(r.state.notices)
    r.tap.answers.clear()
    again = await r.tool("load_configure", setpoint=0.05)
    assert again.is_error and "no approval in force" in text(again)
    assert changes(r) == [] and r.sim.input_on


@cases(
    on_at_the_panel={"says": "no approval in force", "at_the_panel": True},
    another_session={"says": "belongs to another session", "other": True},
    another_mode={"says": "mode can't change", "change": {"mode": "cv"}},
    past_the_envelope={
        "says": "The approval goes up to {highest} A",
        "change": {"setpoint": 0.11},
    },
)
async def a_live_change_without_a_cover_or_to_another_mode_is_refused_naming_the_way(
    r, says, change=None, at_the_panel=False, other=False
):
    if at_the_panel:
        r.toggle()
    else:
        await r.input_on()
        await r.tool("bench_release", instruments=["load"])
    r.mark()
    session = r.other if other else r.session
    arguments = change or {"setpoint": 0.05}
    refused = await r.tool("load_configure", session, **arguments)
    assert refused.is_error, text(refused)
    assert says.format(highest=under(r, 0.11)) in text(refused), text(refused)
    assert "load_input_off" in text(refused) and "load_input_on" in text(refused)
    assert changes(r) == [] and r.sim.input_on


async def _read_off(r):
    r.toggle()
    await r.tool("load_status")
    r.toggle()


async def _with_replies(r, replies, call):
    r.tap.answers.update(replies(r.adapter))
    await call(r)
    r.tap.answers.clear()


async def _turned_off(r, name):
    await r.tool(name)
    r.toggle()


async def _identity_fails(r):
    r.sim.serial = "7654321"
    await r.direct(r.adapter.identify)
    r.sim.serial = "1234567"


async def _taken_back(r):
    r.adapter.take_panel(r.sim)
    await r.tool("load_status")
    await r.tool("bench_reclaim", instruments=["load"])


async def _changed(r, amps, live, says):
    result = await r.tool("load_configure", setpoint=amps)
    assert not result.is_error, text(result)
    data = result.structured_content
    assert (data["setpoint"], data["input"], r.live) == (amps, live, live)
    assert says in " ".join(data["notes"]), data["notes"]


async def _shut_off_by_a_change(r):
    await r.tool("load_input_off")
    await r.tool("load_limits_lower", limits={"INPUT": {"watts": 0.3}})
    await r.input_on(setpoint=0.05, max_amps=0.11, max_watts=0.3)
    what = "power"
    if holds(r, "watts"):  # so the source has to rise as the change arrives
        what, change = "voltage", r.adapter.set_number["cc"].format("0.1")
        r.tap.after[change] = lambda sim: r.adapter.set_source(sim, 8, 0.2)
    await _changed(r, 0.1, "off", f"The load reported high {what}. {AGAIN}")
    # Ended by that alone. What follows only lets the input come on again.
    assert not r.driver._cover_book().covers
    await restarted(r)
    r.clock.sleep(3)
    r.adapter.set_source(r.sim, 0, 0.2)
    r.toggle()


async def _overtaken_by_a_turn_off(r):
    change = r.adapter.set_number["cc"].format("0.05")
    r.worker._turn_off_waiting = lambda: change in r.sent
    says = "A turn-off is waiting, so the input wasn't read after the change."
    await _changed(r, 0.05, "unknown", says)
    assert r.sent[-1] == r.adapter.setpoints["cc"]


async def _status_reads_off(r):
    assert (await r.tool("load_status")).structured_content["input"] == "off"


async def _shown_tripped(r, tool):
    r.tap.answers[r.adapter.measure] = [r.adapter.trip_reply]
    assert not (await r.tool(tool)).is_error and r.live == "on"
    r.tap.answers.clear()


async def _taken_back_during_a_status(r):
    r.tap.answers[r.adapter.measure] = [r.adapter.trip_reply]
    r.tap.after[r.adapter.measure] = r.adapter.take_panel
    data = (await r.tool("load_status")).structured_content
    r.tap.answers.clear()
    assert data["input"] == "unknown"
    assert "The panel has control" in data["input_reason"]
    assert r.worker.takeovers() == 1
    await r.tool("bench_reclaim", instruments=["load"])


@cases(
    read_off={"ends": _read_off},
    failed_read={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.input: [a.not_off[0]]},
            call=lambda r: r.tool("load_status"),
        )
    },
    doubtful_read={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.input: [a.on_reply * 2]},
            call=lambda r: r.tool("load_status"),
        )
    },
    failed_direct_read={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.input: [None, a.refused]},
            call=lambda r: r.direct(r.adapter.input),
        )
    },
    ignored_turn_off={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.off: [b""]},
            call=lambda r: r.tool("load_input_off"),
        )
    },
    input_off={"ends": partial(_turned_off, name="load_input_off")},
    bench_safe={"ends": partial(_turned_off, name="bench_safe")},
    deadline={"ends": partial(_deadline_passes, seconds=600)},
    deadline_in_the_links_gap={"ends": _deadline_in_the_links_gap},
    reconnect={"ends": lambda r: r.unplug()},
    failed_identity={"ends": _identity_fails},
    takeover={"ends": _taken_back},
    shut_off_by_a_change={"ends": _shut_off_by_a_change},
    unreadable_after_a_change={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.input: [a.on_reply, a.on_reply, a.not_off[0]]},
            call=partial(
                _changed,
                amps=0.05,
                live="unknown",
                says="INPUT is unknown after the change and may be on. Turn it off with"
                " load_input_off",
            ),
        )
    },
    warning_with_the_input_still_on={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.measure: [a.clear_reply, a.trip_reply]},
            call=partial(
                _changed,
                amps=0.05,
                live="on",
                says="INPUT still reads on after the change. The approval has ended.",
            ),
        )
    },
    turn_off_waiting_after_a_change={"ends": _overtaken_by_a_turn_off},
    trip_shown_by_a_status={"ends": partial(_shown_tripped, tool="load_status")},
    trip_shown_by_a_preview={
        "ends": partial(_shown_tripped, tool="load_preview_input_on")
    },
    trip_shown_by_a_direct_query={
        "ends": partial(
            _with_replies,
            replies=lambda a: {a.measure: [a.trip_reply]},
            call=lambda r: r.direct(r.adapter.measure),
        )
    },
    shut_off_during_a_status={
        "ends": partial(
            _with_replies,
            replies=lambda a: {
                a.input: [a.on_reply, a.off_reply],
                a.measure: [a.trip_reply],
            },
            call=_status_reads_off,
        )
    },
    taken_back_during_a_status={"ends": _taken_back_during_a_status},
)
async def the_cover_ends_at_off_bench_safe_deadline_reconnect_or_takeover(r, ends):
    await r.input_on()
    if (ending := ends(r)) is not None:
        await ending
    assert r.sim.input_on
    r.mark()
    refused = await r.tool("load_configure", setpoint=0.05)
    # Only the refusal for want of a cover names the way to a new one. A load set aside
    # after a lost answer takes nothing but a stop.
    way = "load_preview_input_on"
    if r.adapter.framed and r.state.health is Health.QUARANTINED:
        way = "load is quarantined"
    assert refused.is_error and way in text(refused), text(refused)
    assert changes(r) == []


async def the_trip_notice_and_the_refusal_stand_until_the_load_is_power_cycled(r):
    await r.input_on(mode="cv", setpoint=4, max_amps=0.15)
    flag, high = "ocp", "high current (OCP)"
    if holds(r, "amps"):
        flag, high = "ovp", "high voltage (OVP)"
        r.adapter.set_source(r.sim, 8, 0.2)
    r.clock.sleep(2)  # the source gives up to 0.2 A, so the load trips
    status = (await r.tool("load_status")).structured_content
    assert status["input"] == "off" and status["trip_flags"][flag]
    assert (await r.tool("load_input_off")).structured_content["outputs"] == {
        "INPUT": "off"
    }
    notice = (
        f"load last reported {high}. Switch the load off and on at its power switch before"
        " you turn its input on again."
    )
    assert notice in status["notices"] and notice in r.state.notices
    assert (await r.preview(mode="cc", setpoint=0.1))["arguments"] is None

    await restarted(r)
    assert not (await r.tool("load_status")).is_error
    assert not any(high in n for n in r.state.notices)
    await r.input_on(max_volts=9)


@cases(
    taken_back={},
    changed_at_the_panel={"changed": True},
    shut_off={"tripped": True},
)
async def its_own_shutoffs_wait_for_the_panel_and_for_a_shutoffs_end(
    r, changed=False, tripped=False
):
    """And one that somebody has changed since is theirs."""
    a, theirs = r.adapter, set()
    await r.raise_limits(amps="none")  # or an ITECH's own shutoff stays on for it
    if changed and "X84" in r.log.own():
        r.sim.shutoff["on"] = 0
    was = r.log.own()
    await r.input_on()
    ours = r.log.own()
    if tripped:
        a.set_source(r.sim, 8, 0.2)
        r.clock.sleep(2)
        await r.tool("load_input_off")
    else:
        a.take_panel(r.sim)
        a.on_off(r.sim)
        if changed:
            r.sim.panel_set_level("VOLT", 25)
            theirs = {next(iter(ours))}
            if "X84" in ours:  # an ITECH's own shutoff, on already, with another level
                r.sim.panel_shutoff(True, 3, 5)
                theirs |= {"X80", "X82", "X84"}
            ours = r.log.own()
    await r.tool("load_status")
    assert r.log.own() == ours
    assert "own shutoffs go back to" in " ".join(r.state.notices)
    if tripped:
        await restarted(r)
    else:
        await r.tool("bench_reclaim", instruments=["load"])
    await r.tool("load_status")
    now = r.log.own()
    assert "own shutoffs go back" not in " ".join(r.state.notices)
    kept = {name for name in ours if now[name] == ours[name] != was[name]}
    assert kept == theirs, (ours, now)


async def status_shows_the_timer_and_only_the_callers_cover(r):
    result = await r.input_on(timer_s=60)
    r.clock.sleep(20)
    mine = (await r.tool("load_status")).structured_content
    assert mine["timer"]["operation"] == result["op_id"]
    assert mine["timer"]["deadline"] == result["deadline"]
    assert 30 < mine["timer"]["seconds_left"] < 40 and not mine["timer"]["overdue"]
    levels = {"volts": 5.5, "amps": 0.11, "watts": WATTS.of(r.adapter.numbers)}
    assert mine["cover"] == {"mode": "cc", "change_to": 0.109, "levels": levels}
    theirs = (await r.tool("load_status", r.other)).structured_content
    assert theirs["cover"] is None and theirs["timer"] is not None


CHECKS = {}
for _check in (
    preview_names_what_stops_a_call_and_the_way_past_it,
    preview_warns_if_max_amps_leaves_the_rising_current_under_a_tenth,
    input_on_refuses_notes_that_differ_naming_the_right_lines,
    a_turn_on_is_refused_while_a_trip_flag_is_set_or_unread,
    input_on_refuses_an_envelope_past_the_limits_or_a_setpoint_past_the_envelope,
    input_on_accepts_values_exactly_at_the_bounds,
    input_on_refuses_while_short_remote_sense_or_a_test_program_reads_on,
    input_on_commits_then_writes_mode_setpoint_and_levels_then_turns_on_once,
    a_readback_that_differs_stops_before_inp_1,
    input_on_stops_before_inp_1_if_bench_safe_ran_or_the_timer_loop_stopped,
    input_on_journals_its_timer_and_settles_it_on_every_outcome,
    a_shutoff_is_named_once_the_input_reads_off_or_its_lag_is_over,
    a_turn_off_goes_out_at_once_while_a_shutoff_is_waited_out,
    a_turn_on_the_load_never_confirms_is_unknown_and_names_a_way_that_works,
    input_on_refuses_an_input_already_on_or_unknown_naming_the_way,
    nothing_energizing_goes_out_before_a_commit,
    a_live_setpoint_change_inside_the_cover_needs_no_prompt,
    a_live_change_ends_the_cover_if_the_mode_a_level_short_or_remote_sense_moved,
    a_live_change_without_a_cover_or_to_another_mode_is_refused_naming_the_way,
    the_cover_ends_at_off_bench_safe_deadline_reconnect_or_takeover,
    the_trip_notice_and_the_refusal_stand_until_the_load_is_power_cycled,
    its_own_shutoffs_wait_for_the_panel_and_for_a_shutoffs_end,
    a_turn_on_sets_only_the_limits_that_were_asked_for,
    the_loads_own_shutoff_follows_a_bench_limit,
    a_live_change_draws_no_more_than_was_approved,
    an_armed_turn_on_needs_the_grants_bounds_and_a_timer,
    status_shows_the_timer_and_only_the_callers_cover,
):
    for _case, _inputs in getattr(_check, "cases", {"": {}}).items():
        _name = f"{_check.__name__}[{_case}]" if _case else _check.__name__
        CHECKS[_name] = partial(_check, **_inputs)
