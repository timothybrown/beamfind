"""The Keithley 2230 driver: turning on, live changes and saving setups (Task 16).

These are the tools that put voltage on the bench (CH1 drives a 10 Ω load), so the
tests pin the commit gate: every check runs, under the worker's lock, before the
intent is journaled, and only then is OUTPUT ON sent (Design 9.2, Global
Constraints). They run as Task 15's do: a real InstrumentWorker over a
UsbtmcTransport reading blind, around a SimKernelPort and a Sim2230 with 10 Ω on CH1,
all on one fake clock. The rig is Task 15's; the calls here carry a ``prompt``
authority, as Claude Code's approval prompt gives them (Task 18).

A control's prefix with a trailing space ("OUTPUT:TIMER ") matches only the set form,
not its query, as Task 15's tests do: a query taken by ``ignore_next`` wedges the
supply instead of testing a refusal.
"""

import asyncio
import json
import math
import re
import time

import pytest
import test_keithley2230_base as base
from conftest import set_up, timed
from pydantic import ValidationError
from test_keithley2230_base import TOKEN, _no_progress, panel_on, wait_until

from beamfind.effects import Effect
from beamfind.instruments import keithley2230 as k2230
from beamfind.instruments.base import CallContext, ToolError
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded
from beamfind.workers import Authority, Health, Refused, SequenceContext

pytestmark = pytest.mark.anyio

make_rig = base.make_rig  # Task 15's rig fixture

PROMPT = Authority(TOKEN, "session A", "prompt")
ARMED = Authority(TOKEN, "session A", "arming", grant_id="grant-1")
TIMER_S = 3600
CH1_5V = {"CH1": {"volts": 5.0, "amps": 0.2}}
TWO = CH1_5V | {"CH2": {"volts": 3.0, "amps": 0.05}}
# What a refusal before the commit says of the master when it last read off.
READ_OFF = "the master read off when this call last read it"


async def call(rig, tool: str, arguments: dict | None = None, authority=PROMPT):
    spec = rig.specs[f"supply_{tool}"]
    args = spec.input_model.model_validate(arguments or {})
    context = CallContext(
        session=None, app=rig.app, authority=authority, report_progress=_no_progress
    )
    return await spec.handler(context, args)


def on_args(expect: dict, timer_s: int = TIMER_S, channels=None) -> dict:
    return timed(
        {
            "channels": list(expect) if channels is None else channels,
            "expect": expect,
            "timer_s": timer_s,
        }
    )


def expect_text(expect: dict) -> str:
    """The expect as the refusals print it: JSON, so Claude can resend it."""
    return json.dumps(expect)


def ops(rig) -> list[dict]:
    return rig.journal.operations()


def server_writes(rig, fields: tuple[str, ...]) -> list:
    return [
        t for t in rig.sim.transitions if t.origin == "server" and t.field in fields
    ]


async def ready(make_rig, **sim_options):
    """An initialized rig with CH1 at 5 V and 0.2 A, every channel off."""
    rig = make_rig(**sim_options)
    await rig.initialize()
    set_up(rig.sim).panel_set("CH1", volts=5, amps=0.2)
    return rig


async def ready_two(make_rig, **options):
    """``ready``, with CH2 at 3 V and 0.05 A too (TWO)."""
    rig = await ready(make_rig, **options)
    set_up(rig.sim, "CH2").panel_set("CH2", volts=3, amps=0.05)
    return rig


def notes_of(error: BaseException) -> str:
    return "\n".join(getattr(error, "__notes__", []))


def enables(rig) -> dict[str, bool]:
    return {ch: s.enabled for ch, s in rig.sim.channels.items()}


def assert_back_in_local(rig, selected: str = "CH1") -> None:
    assert rig.sim.remote is False
    assert rig.sim.selected == selected


# Declarations (brief: Interfaces; Global Constraints: marked tools)


def test_tools_and_marks(unit_config):
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    assert {name: s.effect for name, s in specs.items()} == {
        "supply_status": Effect.PASSIVE,
        "supply_configure": Effect.CONFIGURE,
        "supply_limits_lower": Effect.CONFIGURE,
        "supply_limits_raise": Effect.ENERGIZE,
        "supply_output_off": Effect.CONFIGURE,
        "supply_preview_output_on": Effect.PASSIVE,
        "supply_output_on": Effect.ENERGIZE,
        "supply_set_live": Effect.ENERGIZE,
        "supply_setup_save": Effect.DESTRUCTIVE,
    }
    marked = {name for name, s in specs.items() if s.marked}
    assert marked == {
        "supply_limits_raise",
        "supply_output_on",
        "supply_set_live",
        "supply_setup_save",
    }
    assert specs["supply_preview_output_on"].read_only
    assert "supply_setup_recall" not in specs  # *RCL is refused in this plan (O3)
    # Ruling R35: every framed sequence clears the status event registers.
    for name in marked | {"supply_preview_output_on"}:
        assert "*CLS" in specs[name].description, name


def test_tool_inputs_are_checked(unit_config):
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    preview = specs["supply_preview_output_on"].input_model
    output_on = specs["supply_output_on"].input_model
    set_live = specs["supply_set_live"].input_model
    setup_save = specs["supply_setup_save"].input_model
    for bad in ({}, {"channels": []}, {"channels": ["CH1", "CH1"]}, {"x": 1}):
        with pytest.raises(ValidationError):
            preview.model_validate(bad)
    good = on_args(CH1_5V)
    assert output_on.model_validate(good).timer_s == TIMER_S
    for bad in (
        good | {"channels": []},
        good | {"channels": ["CH1", "CH1"]},
        good | {"timer_s": 0},
        good | {"timer_s": 60001},
        good | {"timer_s": 3600.5},
        good | {"timer_s": "3600"},
        good | {"timer_s": True},
        good | {"expect": {"CH1": {"volts": 5.0}}},
        good | {"expect": {"CH1": {"volts": -1.0, "amps": 0.2}}},
        good | {"expect": {"CH1": {"volts": 5.0, "amps": 0.2, "ovp": 6}}},
        good | {"expect": {"CH4": {"volts": 5.0, "amps": 0.2}}},
        good | {"ovp": 6},
    ):
        with pytest.raises(ValidationError):
            output_on.model_validate(bad)
    live = {
        "channel": "CH1",
        "volts": 6.0,
        "expect_before": {"volts": 5.0, "amps": 0.2},
        "timer_s": TIMER_S,
    }
    assert set_live.model_validate(live).amps is None
    for bad in (
        {k: v for k, v in live.items() if k != "expect_before"},
        {k: v for k, v in live.items() if k != "volts"},  # at least one of volts, amps
        live | {"channel": "CH4"},
        live | {"amps": -0.1},
        live | {"extra": 1},
    ):
        with pytest.raises(ValidationError):
            set_live.model_validate(bad)
    assert setup_save.model_validate({"slot": 30}).slot == 30
    for bad in ({"slot": 0}, {"slot": 31}, {"slot": "1"}, {}):
        with pytest.raises(ValidationError):
            setup_save.model_validate(bad)


def test_output_on_without_timer_s_is_a_validation_error(unit_config):
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    args = on_args(CH1_5V)
    del args["timer_s"]
    with pytest.raises(ValidationError, match="timer_s"):
        specs["supply_output_on"].input_model.model_validate(args)


# Channels the model lacks (Task 6; the 2220/2230 design, §8)

ON_CH1 = {"CH1": {"volts": 5.0, "amps": 0.2}}
AS_IS = {"volts": 1.0, "amps": 0.1}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("configure", {"channels": {"CH3": {"volts": 1.0}}}),
        ("configure", {"channels": {"CH1": {"volts": 1.0}, "CH3": {"amps": 0.1}}}),
        ("preview_output_on", {"channels": ["CH1", "CH3"]}),
        ("output_on", on_args({"CH3": AS_IS})),
        # A channel counts as named wherever the arguments name it: an expect key
        # alone (Opus's plan review).
        ("output_on", on_args(ON_CH1 | {"CH3": AS_IS}, channels=["CH1"])),
        (
            "set_live",
            {
                "channel": "CH3",
                "volts": 1.0,
                "expect_before": AS_IS,
                "timer_s": TIMER_S,
            },
        ),
    ],
    ids=[
        "configure",
        "configure-with-CH1",
        "preview_output_on",
        "output_on",
        "output_on-expect-only",
        "set_live",
    ],
)
async def test_typed_tools_refuse_ch3_before_queueing(
    make_rig, unit_config, tool, arguments
):
    # Design §8: the tools' schemas name CH1 to CH3, the whole family's; a 2220
    # refuses CH3 at run time, before anything is queued. Calls that configure or
    # energize refuse the whole call, and so does the preview, which would otherwise
    # drop CH3 unseen; set_live would otherwise select it (Task 4's review).
    rig = make_rig(unit=base.unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    rig.sim.panel_set("CH1", volts=5, amps=0.2)
    mark = len(rig.sim.received)
    audit = len(rig.journal.recent_audit(1000))
    with pytest.raises(ToolError) as refused:
        await call(rig, tool, arguments)
    assert "the 2220 has only CH1 and CH2" in refused.value.what
    assert "nothing was sent" in refused.value.next_step
    assert "bench_safe" in refused.value.next_step
    assert rig.sim.received[mark:] == []  # the worker ran no item
    assert len(rig.journal.recent_audit(1000)) == audit
    assert ops(rig) == []
    assert rig.driver._local_sign is None
    assert enables(rig) == {"CH1": False, "CH2": False}


# A run's timer goes back once every output is off


def _sleeps(rig):
    rig.clock.sleep(700)  # the supply's own timer ends the run


def _restarts(rig):
    rig.driver.changed.begin({})
    rig.driver._at_commit = {}
    rig.driver.read_journal(rig.journal)


def _changes_it(rig):
    rig.sim.channels["CH1"].timer_delay = 700.0


def _takes_it_back(rig):
    rig.hold = "taken_back"


async def _is_stopped(rig):
    """A live change that a stop overtakes between its commit and the timer."""
    commit = rig.worker._commit

    def then_a_stop(*args):
        op_id = commit(*args)
        rig.worker.begin_safe()
        return op_id

    rig.worker._commit = then_a_stop
    with pytest.raises(Refused):
        await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    rig.worker._commit = commit


def _dies(rig):
    """As if the service had died behind the intent of a live change to 60 s."""
    op = rig.journal.operations()[-1]
    changes = {"CH1": [[True, 900], [True, 60]]}
    more = op | {"op_id": "later", "detail": op["detail"] | {"changes": changes}}
    more["status"] = "pending"
    rig.journal.operations = lambda unit=None: [op, more]
    _restarts(rig)


async def _loses_power(rig):
    """Right behind a live change: the supply comes back with the timer from before it,
    which isn't what Beamfind set last."""
    rig.clock.sleep(10)
    await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    rig.sim.power_cycle()
    _restarts(rig)
    await rig.call("status")  # one without an approval opens the new connection


async def _garbles_it(rig):
    rig.sim.garble_next("OUTPUT:TIMER?")
    await call(rig, "set_live", live_args(volts=4.0, timer_s=60))


def _forgets_what_was_there(rig):
    """As if the run was an older Beamfind's, whose intents don't say."""
    old = [op | {"detail": {"timer_s": 600}} for op in rig.journal.operations()]
    rig.journal.operations = lambda unit=None: old
    _restarts(rig)


@pytest.mark.parametrize(
    ("own", "timer_s", "then", "after"),
    [
        ((False, 60), 600, None, (False, 600)),
        ((True, 900), 600, None, (True, 900)),
        ((True, 900), "none", None, (True, 900)),
        ((True, 0.5), "none", None, (False, 0.5)),  # Beamfind never sets one so short
        ((False, 60), "none", {"timer_s": 60}, (False, 59)),
        ((True, 900), 600, {"timer_s": "none"}, (True, 900)),
        ((False, 60), 600, _sleeps, (False, 600)),
        ((True, 900), 600, _restarts, (True, 900)),
        ((True, 900), 600, _forgets_what_was_there, (False, 600)),
        ((False, 60), 600, _changes_it, (True, 700)),
        ((True, 900), "none", _changes_it, (False, 700)),
        ((True, 900), "none", _is_stopped, (True, 900)),
        ((True, 900), 600, _garbles_it, (True, 900)),
        ((True, 900), 600, _dies, (True, 900)),
        ((False, 60), 600, _loses_power, (True, 600)),
        ((False, 60), 600, _takes_it_back, (True, 600)),
    ],
)
async def test_a_runs_timer_goes_back_once_every_output_is_off(
    make_rig, own, timer_s, then, after
):
    rig = await ready(make_rig)
    ch1 = rig.sim.channels["CH1"]
    ch1.timer_on, ch1.timer_delay = own
    preview = await call(
        rig, "preview_output_on", {"channels": ["CH1"], "timer_s": timer_s}
    )
    asked = on_args(CH1_5V, timer_s) | {"notes": preview.approval_notes}
    with pytest.raises(ToolError, match="word for word"):
        await call(rig, "output_on", asked | {"notes": asked["notes"][:-1]})
    await call(rig, "output_on", asked)
    if isinstance(then, dict):
        await call(rig, "set_live", live_args(volts=4.0) | then)
    elif then and (done := then(rig)):
        await done
    await call(rig, "status")
    await rig.settle()
    if then is not _sleeps:  # not while it's on
        if then is not _is_stopped:
            assert ch1.timer_on is (ops(rig)[-1]["detail"]["timer_s"] != "none")
        await call(rig, "output_off")
    for _ in range(2):  # the second one waits for what follows the first
        await rig.settle()
    assert (ch1.timer_on, ch1.timer_delay) == after
    left = [notice for notice in rig.state.notices if "go back after" in notice]
    assert bool(left) is (then is _takes_it_back)
    if left:
        rig.hold = "free"
        for _ in range(2):
            await rig.settle()
        assert ch1.timer_on is False and left[0] not in rig.state.notices
    # It's done, so what somebody sets from here on is theirs, also after a restart.
    ch1.timer_on = theirs = not ch1.timer_on
    _restarts(rig)
    await call(rig, "status")
    for _ in range(2):
        await rig.settle()
    assert ch1.timer_on is theirs
    assert_back_in_local(rig)


# The preview (brief: preview_output_on)


async def test_the_owners_model_on_other_firmware_is_untested(make_rig):
    rig = make_rig(model="2230-30-1", firmware="1.16-1.04")
    await rig.initialize()
    worker_notice = rig.state.connection_notes[0]
    args = {"channels": ["CH1"]}
    first = await call(rig, "preview_output_on", args)
    notice = next(note for note in first.notes if note.startswith("Not yet checked"))
    assert "this instrument is model 2230-30-1 on firmware 1.16-1.04" in notice
    assert worker_notice is notice
    assert first.notes[0] is worker_notice
    assert first.notes[1] == k2230.OUTPUT_RECALL_NOTE
    assert first.notes.count(notice) == 1
    status = await call(rig, "status")
    assert (status.model, status.firmware) == ("2230-30-1", "1.16-1.04")
    assert [n for n in status.notices if n.startswith("Not yet checked")] == [notice]
    panel_on(rig.sim, "CH1")
    blocked = await call(rig, "preview_output_on", args)
    assert blocked.blocked
    assert blocked.notes.count(notice) == 1


async def test_preview_lists_every_channel_that_would_go_live(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_enable("CH3", True)
    # Above its 0 V limit: the panel turns off the cap the connect installed, which
    # had lowered CH3's setpoint to 0 V, and sets 1 V.
    rig.sim.panel_set_vlimit("CH3", 0, False)
    rig.sim.panel_set("CH3", volts=1)
    rig.sim.panel_select("CH2")
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    assert preview.will_go_live == ["CH1", "CH3"]
    assert preview.model_dump()["expect"] == {
        "CH1": {"volts": 5.0, "amps": 0.2},
        "CH3": {"volts": 1.0, "amps": 0.1},
    }
    assert preview.timer_s == "none"  # nobody asked for one
    assert any(
        "CH3" in reason and "only if they ask" in reason for reason in preview.blocked
    )
    assert any("CH3" in r and "limit" in r for r in preview.blocked)  # 1 V > 0 V
    assert_back_in_local(rig, "CH2")
    assert not server_writes(rig, ("enabled", "timer_on", "timer_delay", "master"))


async def test_preview_reports_master_on(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH2")
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    assert any(reason.startswith("the master is on") for reason in preview.blocked)


async def test_preview_with_nothing_in_the_way(make_rig):
    rig = await ready(make_rig)
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    assert preview.will_go_live == ["CH1"]
    assert preview.model_dump()["expect"] == CH1_5V
    assert preview.blocked == []


async def test_preview_names_what_it_could_not_read(make_rig):
    rig = await ready(make_rig)
    rig.sim.garble_next("VOLTAGE?")  # CH1's setpoint
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    assert preview.will_go_live == ["CH1"]
    assert preview.expect == {}
    assert preview.blocked == [
        "CH1's setpoints couldn't be read (VOLTAGE? unreadable V, CURRENT? 0.2 A)"
    ]


async def test_output_on_from_the_preview_succeeds(make_rig):
    # Task 26's armed_on_from_preview: the preview's own values must work.
    rig = await ready(make_rig)
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    result = await call(
        rig,
        "output_on",
        timed(
            {
                "channels": preview.will_go_live,
                "expect": preview.model_dump()["expect"],
                "timer_s": preview.timer_s,
            }
        ),
    )
    assert result.live["CH1"] == "on"


# Turning on (brief: output_on)


async def test_output_on_turns_on_and_reports(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_select("CH2")
    result = await call(rig, "output_on", on_args(CH1_5V), authority=PROMPT)
    assert rig.sim.live() == {"CH1"}
    assert result.live == {"CH1": "on", "CH2": "off", "CH3": "off"}
    # 5 V into 10 Ω wants 0.5 A; the 0.2 A limit holds it at 2 V.
    assert (result.measured["CH1"].volts, result.measured["CH1"].amps) == (2.0, 0.2)
    assert (result.timers["CH1"].on, result.timers["CH1"].delay_s) == (True, 3600.0)
    assert (result.timer_s, result.approved_via) == (TIMER_S, "prompt")
    [op] = ops(rig)
    assert op["op_id"] == result.op_id
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "prompt", "done")
    assert op["channels"] == ["CH1"]
    assert op["detail"] == {
        "channels": ["CH1"],
        "expect": CH1_5V,
        "timer_s": TIMER_S,
        "changes": {"CH1": [[False, 60.0], [True, TIMER_S]]},
        "serial": rig.unit.known_as,
    }
    assert rig.state.turned_on_by == {"CH1": result.op_id}
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "on"
    assert rig.busy() == ["CH1 on", *base.PAIR_REASONS]
    status = await call(rig, "status")
    assert status.channels["CH1"].found_on is False  # this service turned it on
    assert_back_in_local(rig, "CH2")
    # The dead-man timer turns it off after timer_s.
    rig.clock.now += TIMER_S
    assert rig.sim.live() == set()


async def test_output_on_reports_how_it_was_approved(make_rig):
    rig = await ready(make_rig)
    result = await call(rig, "output_on", on_args(CH1_5V), authority=ARMED)
    assert result.approved_via == "arming"
    assert ops(rig)[0]["grant_id"] == "grant-1"


async def test_output_on_refuses_when_master_on(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    rig.sim.transitions.clear()
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args({"CH2": {"volts": 1.0, "amps": 0.1}}))
    assert e.value.what == (
        "the master is on: output_on works only with every output off; turn them off"
        " with supply_output_off and no channels, then turn on every channel you want in"
        " one call"
    )
    fields = ("enabled", "timer_on", "timer_delay", "master", "vlimit", "vlimit_on")
    assert not server_writes(rig, fields)
    assert ops(rig) == []
    assert_back_in_local(rig)


async def test_output_on_refuses_when_enabled_set_differs(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_enable("CH3", True)
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args(CH1_5V))
    text = str(e.value)
    # CH3's 0 V cap, installed at connect, lowered its setpoint to 0 V.
    full = {"CH1": {"volts": 5.0, "amps": 0.2}, "CH3": {"volts": 0.0, "amps": 0.1}}
    assert expect_text(full) in text
    assert "disable it, or change its setpoints, only if they ask" in text
    enables = {ch: s.enabled for ch, s in rig.sim.channels.items()}
    assert enables == {"CH1": True, "CH2": False, "CH3": True}
    assert "OUTPUT:ENABLE 1" not in rig.sim.received
    assert ops(rig) == []
    # Naming CH3 too isn't enough while expect leaves it out.
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args(CH1_5V, channels=["CH1", "CH3"]))
    assert expect_text(full) in str(e.value)
    # One it names that is disabled: neither enabled nor left out without a word.
    two = full | {"CH2": {"volts": 1.0, "amps": 0.1}}
    with pytest.raises(ToolError, match="CH2 is disabled") as e:
        await call(rig, "output_on", on_args(two))
    assert "now holds channels" not in str(e.value)
    assert_back_in_local(rig)


async def test_output_on_wrong_expect_refused_with_correct_one(make_rig):
    rig = await ready(make_rig)
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args({"CH1": {"volts": 5.5, "amps": 0.2}}))
    assert expect_text(CH1_5V) in str(e.value)
    assert "5.5" in str(e.value)
    assert "OUTPUT:ENABLE 1" not in rig.sim.received
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []


@pytest.mark.usefixtures("set_live_enabled")
async def test_expect_tolerance_is_half_a_quantum(make_rig):
    rig = await ready(make_rig)
    for volts, amps in ((5.0006, 0.2), (4.9994, 0.2), (5.0, 0.2006), (5.0, 0.1994)):
        with pytest.raises(ToolError):
            await call(
                rig, "output_on", on_args({"CH1": {"volts": volts, "amps": amps}})
            )
    assert "OUTPUT ON" not in rig.sim.received
    for volts, amps in ((5.0004, 0.2), (4.9996, 0.2), (5.0, 0.2004), (5.0, 0.1996)):
        result = await call(
            rig, "output_on", on_args({"CH1": {"volts": volts, "amps": amps}})
        )
        assert result.live["CH1"] == "on"
        await call(rig, "output_off", {})
    # set_live's expect_before has the same tolerance.
    panel_on(rig.sim, "CH1")
    for before in ({"volts": 5.0006, "amps": 0.2}, {"volts": 5.0, "amps": 0.1994}):
        with pytest.raises(ToolError):
            await call(rig, "set_live", live_args(volts=4.0, expect_before=before))
    result = await call(
        rig,
        "set_live",
        live_args(volts=4.0, expect_before={"volts": 4.9996, "amps": 0.2004}),
    )
    assert result.after.volts_set == 4.0


async def test_commit_values_cover_expect_and_readback(make_rig):
    # The one gate's values: per field, the larger of what the call states and what
    # the 2230 holds (Global Constraints).
    rig = await ready(make_rig)
    for volts, committed in ((4.9996, 5.0), (5.0004, 5.0004)):
        await call(rig, "output_on", on_args({"CH1": {"volts": volts, "amps": 0.1996}}))
        await call(rig, "output_off", {})
        assert ops(rig)[-1]["values"] == {"CH1": {"volts": committed, "amps": 0.2}}


async def test_output_on_above_bench_limit_refused(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)
    rig.sim.panel_set("CH1", volts=12.5)
    with pytest.raises(ToolError, match=r"CH1: 12\.5 V is above its limit, 12\.0 V"):
        await call(rig, "output_on", on_args({"CH1": {"volts": 12.5, "amps": 0.2}}))
    # The quantum: 12.0004 is held as 12.0 but stated above the limit.
    rig.sim.panel_set("CH1", volts=12)
    with pytest.raises(ToolError, match="CH1"):
        await call(rig, "output_on", on_args({"CH1": {"volts": 12.0004, "amps": 0.2}}))
    rig.sim.panel_set("CH1", volts=5)
    rig.sim.panel_enable("CH1", False)
    set_up(rig.sim, "CH2").panel_set("CH2", volts=3, amps=0.5)  # CH2's limit is 0.1 A
    with pytest.raises(ToolError, match=r"CH2: 0\.5 A is above its limit, 0\.1 A"):
        await call(rig, "output_on", on_args({"CH2": {"volts": 3.0, "amps": 0.5}}))
    rig.sim.panel_enable("CH2", False)
    set_up(rig.sim).panel_set_vlimit("CH1", 4, True)  # a tighter cap on the 2230 rules
    with pytest.raises(
        ToolError, match=r"CH1: 5 V is above its cap on the 2230, 4\.0 V"
    ):
        await call(rig, "output_on", on_args(CH1_5V))
    assert "OUTPUT ON" not in rig.sim.received
    assert "OUTPUT:ENABLE 1" not in rig.sim.received
    assert ops(rig) == []


async def test_output_on_refuses_an_unknown_state_or_cap(make_rig):
    # Ruling R36(a): output_on refuses on any unknown channel state or unreadable cap.
    rig = await ready(make_rig)
    for garbled, reason in (
        (
            "OUTPUT:ENABLE?",
            "CH1's state couldn't be read (OUTPUT:ENABLE? unreadable, CHANNEL:OUTPUT? 0)",
        ),
        (
            "CHANNEL:OUTPUT?",
            "CH1's state couldn't be read (OUTPUT:ENABLE? 1, CHANNEL:OUTPUT? unreadable)",
        ),
        ("VOLTAGE:LIMIT?", "CH1's cap couldn't be read"),
        (
            "VOLTAGE?",
            "CH1's setpoints couldn't be read (VOLTAGE? unreadable V, CURRENT? 0.2 A)",
        ),
    ):
        rig.sim.garble_next(garbled)
        with pytest.raises(ToolError) as e:
            await call(rig, "output_on", on_args(CH1_5V))
        assert e.value.what == reason, garbled
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []
    assert rig.state.health is Health.OK


async def test_output_on_refused_in_a_combined_mode(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_combine("SERIES")
    # In series CH1 is V1+V2 (Plan 1.2 Task 4), judged by its own row.
    with pytest.raises(ToolError, match=r"CH1 \(V1\+V2, series\): .* above its limit"):
        await call(rig, "output_on", on_args(CH1_5V))
    assert "OUTPUT ON" not in rig.sim.received
    assert rig.sim.remote is False


@base.layouts
async def test_timers_set_and_verified_before_master_on(make_rig, unit_config, layout):
    # On each layout (mutant M5's groups).
    rig = await ready_two(make_rig, **base.rig_options(unit_config, layout))
    rig.sim.transitions.clear()
    mark = len(rig.sim.received)
    result = await call(rig, "output_on", on_args(TWO))
    server = [t for t in rig.sim.transitions if t.origin == "server"]
    master_on = next(
        i for i, t in enumerate(server) if t.channel is None and t.field == "master"
    )
    assert server[master_on].new is True
    for ch in ("CH1", "CH2"):
        timer_on = [
            i for i, t in enumerate(server) if t.channel == ch and t.field == "timer_on"
        ]
        delay = [
            i
            for i, t in enumerate(server)
            if t.channel == ch and t.field == "timer_delay" and t.new == TIMER_S
        ]
        enabled = rig.sim.channels[ch].enabled  # as the person set it
        assert timer_on and delay and enabled
        assert max(timer_on + delay) < master_on
        assert rig.sim.channels[ch].timer_deadline == pytest.approx(
            rig.clock.now + TIMER_S, abs=5
        )
        assert (result.timers[ch].on, result.timers[ch].delay_s) == (True, 3600.0)
    # Each is read back after it is written, before the master.
    sent = rig.sent_since(mark)
    on = sent.index("OUTPUT ON")
    timers = [i for i, m in enumerate(sent[:on]) if m == "OUTPUT:TIMER ON"]
    for timer, end in zip(timers, [*timers[1:], on], strict=True):
        between = sent[timer:end]
        assert "OUTPUT:TIMER?" in between and "OUTPUT:TIMER:DELAY?" in between
    assert not any(m.startswith("OUTPUT:ENABLE ") for m in sent)
    assert sent[:on].count("OUTPUT:TIMER ON") == 2
    assert sent[:on].count("OUTPUT:TIMER:DELAY 3600") == 2


async def test_output_on_installs_protections(make_rig):
    rig = await ready(make_rig)
    # The panel loosens two caps after connecting: output_on puts them back, as at
    # connect, before the master.
    rig.sim.panel_set_vlimit("CH1", 30, False)
    rig.sim.panel_set_vlimit("CH2", 20, True)
    rig.sim.panel_set_vlimit("CH3", 0, True)  # installed already: not written again
    mark = len(rig.sim.received)
    await call(rig, "output_on", on_args(CH1_5V))
    sent = rig.sent_since(mark)
    on = sent.index("OUTPUT ON")
    assert "VOLTAGE:LIMIT 12" in sent[:on]
    assert "VOLTAGE:LIMIT 6" in sent[:on]
    assert not any(m.startswith("VOLTAGE:LIMIT 0") for m in sent)
    caps = {ch: (s.vlimit, s.vlimit_on) for ch, s in rig.sim.channels.items()}
    assert caps == {"CH1": (12.0, True), "CH2": (6.0, True), "CH3": (0.0, True)}
    assert "CH1 cap 30.0 V (off) → 12.0 V (on)" in rig.state.notices
    assert "CH2 cap 20.0 V (on) → 6.0 V (on)" in rig.state.notices
    assert rig.sim.pon_received == []


@base.layouts
async def test_output_on_keeps_a_tighter_cap(make_rig, unit_config, layout):
    rig = await ready(make_rig, **base.rig_options(unit_config, layout))
    rig.sim.panel_set_vlimit("CH1", 8, True)
    mark = len(rig.sim.received)
    await call(rig, "output_on", on_args(CH1_5V))
    assert (rig.sim.channels["CH1"].vlimit, rig.sim.channels["CH1"].vlimit_on) == (
        8.0,
        True,
    )
    assert not any(m.startswith("VOLTAGE:LIMIT ") for m in rig.sent_since(mark))


async def test_output_on_floors_a_sub_millivolt_limits_cap(make_rig, unit_config):
    """Final review F20 (backlog 4): with CH1's limit at 5.0006 V, a 5.001 V cap the
    panel left on is above it, so output_on installs 5.000 V, never rounding up past
    the limit, before the master goes on."""
    rig = make_rig(unit=base.sub_millivolt_unit(unit_config))
    await rig.initialize()
    set_up(rig.sim).panel_set("CH1", volts=5, amps=0.2)
    rig.sim.panel_set_vlimit("CH1", 5.001, True)
    mark = len(rig.sim.received)
    await call(rig, "output_on", on_args(CH1_5V))
    sent = rig.sent_since(mark)
    assert "VOLTAGE:LIMIT 5" in sent[: sent.index("OUTPUT ON")]
    channel = rig.sim.channels["CH1"]
    assert (channel.vlimit, channel.vlimit_on) == (5.0, True)
    assert rig.sim.live() == {"CH1"}


async def test_output_on_installs_a_cap_connect_skipped(make_rig):
    # Ruling R36(a): a cap on_connect couldn't install waits for output_on.
    rig = make_rig()
    rig.sim.garble_next("VOLTAGE:LIMIT?")  # CH1's cap unreadable at connect
    await rig.initialize()
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert any(n.startswith("CH1's cap couldn't be read") for n in rig.state.notices)
    set_up(rig.sim).panel_set("CH1", volts=5, amps=0.2)
    await call(rig, "output_on", on_args(CH1_5V))
    assert (rig.sim.channels["CH1"].vlimit, rig.sim.channels["CH1"].vlimit_on) == (
        12.0,
        True,
    )
    assert not any(
        n.startswith("CH1's cap couldn't be read") for n in rig.state.notices
    )


async def test_front_panel_change_between_preview_and_output_on_refused(make_rig):
    # Review Focus 1.
    rig = await ready(make_rig)
    preview = await call(rig, "preview_output_on", {"channels": ["CH1"]})
    args = on_args(preview.model_dump()["expect"], preview.timer_s)
    rig.sim.panel_set("CH1", volts=8)
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", args)
    assert expect_text({"CH1": {"volts": 8.0, "amps": 0.2}}) in str(e.value)
    rig.sim.panel_set("CH1", volts=5)
    rig.sim.panel_press_output()
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", args)
    assert str(e.value).startswith("the master is on")
    rig.sim.panel_press_output()
    rig.sim.panel_enable("CH3", True)
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", args)
    full = CH1_5V | {"CH3": {"volts": 0.0, "amps": 0.1}}  # lowered by its cap
    assert expect_text(full) in str(e.value)
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []
    assert_back_in_local(rig)


async def test_wrong_selection_with_matching_values_refused(make_rig):
    # CH2 holds what CH1 is expected to hold, and the panel selects CH2: an ignored
    # selection of CH1 in step 3 would read CH2's matching values as CH1's.
    rig = await ready(make_rig)
    rig.sim.panel_set("CH2", volts=5, amps=0.2)
    rig.sim.panel_select("CH2")
    rig.sim.ignore_next("INSTRUMENT:SELECT CH1")
    with pytest.raises(ToolError, match="didn't take the channel selection"):
        await call(rig, "output_on", on_args(CH1_5V))
    assert "OUTPUT:ENABLE 1" not in rig.sim.received
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []
    assert_back_in_local(rig, "CH2")


@pytest.mark.parametrize(
    "prefix",
    ["OUTPUT:TIMER ", "OUTPUT:TIMER:DELAY ", "VOLTAGE:LIMIT "],
)
async def test_ignored_preparation_write_refuses(make_rig, prefix):
    rig = await ready(make_rig)
    # Initialization installed the caps: loosen CH1's so its write is due.
    rig.sim.panel_set_vlimit("CH1", 30, False)
    rig.sim.ignore_next(prefix)
    with pytest.raises(ToolError, match=READ_OFF):
        await call(rig, "output_on", on_args(CH1_5V))
    assert "OUTPUT ON" not in rig.sim.received
    assert rig.sim.master is False
    assert not server_writes(rig, ("enabled",))
    # A timer goes out only behind the commit.
    timed_out = prefix.startswith("OUTPUT:TIMER")
    assert [op["status"] for op in ops(rig)] == ["unknown"] * timed_out
    await rig.settle()
    assert rig.sim.channels["CH1"].timer_on is False
    assert rig.state.health is Health.OK
    assert_back_in_local(rig)


@pytest.mark.parametrize("prefix", ["OUTPUT:TIMER:DELAY ", "OUTPUT:TIMER ON"])
async def test_error_before_master_on_refuses(make_rig, prefix):
    # Global Constraints: the error queue is drained again before the master switch
    # is turned on; an error there refuses the call.
    rig = await ready(make_rig)
    rig.sim.error_on_next(prefix, -200, "Execution error")
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args(CH1_5V))
    assert '-200, "Execution error"' in str(e.value)
    assert READ_OFF in str(e.value)
    assert "OUTPUT ON" not in rig.sim.received
    assert [op["status"] for op in ops(rig)] == ["unknown"]
    assert not server_writes(rig, ("enabled",))


@pytest.mark.parametrize("change", ["setpoint", "enable"])
async def test_change_during_preparation_refused_at_the_recheck(make_rig, change):
    # The whole transition is checked again after the preparation.
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    release = rig.hold_next("VOLTAGE:LIMIT:STATE ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE:LIMIT:STATE ON"])
    now = {"CH1": {"volts": 5.0, "amps": 0.2}}
    if change == "setpoint":
        rig.sim.panel_set("CH1", volts=6)
        now["CH1"]["volts"] = 6.0
    else:
        set_up(rig.sim, "CH2")
        now["CH2"] = {"volts": 1.0, "amps": 0.1}
    release.set()
    with pytest.raises(ToolError) as e:
        await task
    assert expect_text(now) in str(e.value)
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []


async def test_output_on_quotes_the_combine_recheck(make_rig, monkeypatch):
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    mark = len(rig.sim.received)
    handle = rig.sim.handle

    def change_mode_for_recheck(message: bytes) -> None:
        if (
            message == b"INSTRUMENT:COMBINE?\n"
            and "VOLTAGE:LIMIT:STATE ON" in rig.sent_since(mark)
        ):
            rig.sim.panel_combine("SERIES")
            handle(message)
            # The panel goes back to independent so the channel reads can finish.
            rig.sim.panel_combine("NONE")
        else:
            handle(message)

    monkeypatch.setattr(rig.sim, "handle", change_mode_for_recheck)
    with pytest.raises(ToolError) as refused:
        await call(rig, "output_on", on_args(CH1_5V))
    # CH1 was mapped in NONE; in series it means V1+V2 (Plan 1.2 Task 4).
    assert refused.value.what.startswith(
        "INSTRUMENT:COMBINE? on the 2230 read 'Series': CH1 means V1+V2 there"
    )
    assert "OUTPUT ON" not in rig.sent_since(mark)
    assert ops(rig) == []


@pytest.mark.parametrize("master", ["off", "on", "unreadable"])
async def test_a_refusal_after_the_preparation_says_what_it_left(make_rig, master):
    # A stop before the commit leaves the caps it set, and says so. It changed no
    # enable. The next step says what the master last read.
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    if master == "off":
        rig.sim.error_on_next(
            "VOLTAGE:LIMIT:STATE ON", -200, "Execution error"
        )  # step 7
    release = rig.hold_next("VOLTAGE:LIMIT:STATE ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE:LIMIT:STATE ON"])
    if master == "on":
        rig.sim.panel_press_output()  # CH1 is now live by the panel's hand
    elif master == "unreadable":
        rig.sim.garble_next("OUTPUT?")  # step 8's
    release.set()
    with pytest.raises(ToolError) as e:
        await task
    text, notes = str(e.value), notes_of(e.value)
    assert "begun setting CH1's cap" in notes
    assert "every enabled channel came on and stays on" in notes
    if master == "off":
        assert READ_OFF in text
    elif master == "on":
        assert "the master is on" in text and "supply_output_off" in text
        assert rig.sim.live() == {"CH1"}  # the person's own press stands
    else:
        assert "the master couldn't be read" in text
        assert "turned on during this call" not in text
    assert not server_writes(rig, ("enabled",))
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []
    assert_back_in_local(rig)


@pytest.mark.parametrize("at", ["before the cap's value", "after it"])
async def test_a_refused_cap_leaves_no_other_output_called_off(
    make_rig, monkeypatch, at
):
    # Both outputs are enabled. The panel turns the master on as the turn-on puts
    # CH1's cap in, so it is refused with both live: CH2's earlier off is over too.
    rig = await ready_two(make_rig)
    for name in TWO:
        rig.sim.panel_enable(name, True)
    rig.sim.panel_set_vlimit("CH1", 30, False)
    owner, step = (
        (rig.driver, "_prepare_cap")
        if at == "before the cap's value"
        else (SequenceContext, "send")
    )
    real = getattr(owner, step)

    def pressed(ctx, *args):
        if step == "_prepare_cap":
            rig.sim.panel_press_output()
            return real(ctx, *args)
        real(ctx, *args)
        if args[0] == "voltage.limit":
            rig.sim.panel_press_output()

    monkeypatch.setattr(owner, step, pressed)
    with pytest.raises(ToolError, match="the channel reads on"):
        await call(rig, "output_on", on_args(TWO))
    assert rig.sim.live() == {"CH1", "CH2"}
    read = rig.state.snapshot["channels"]
    assert (read["CH1"]["live"], read["CH2"]["live"]) == ("on", "unknown")
    assert ops(rig) == []


@pytest.mark.parametrize("stopped", ["preparing", "committed"])
async def test_a_stop_refuses_a_stale_output_on(make_rig, monkeypatch, stopped):
    # A stop overtakes an output_on that is still preparing, or that has committed
    # and not yet sent OUTPUT ON. It sends nothing more that writes.
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    commit = rig.worker._commit

    def commit_then_a_stop(*args):
        op_id = commit(*args)
        rig.worker.begin_safe()
        return op_id

    if stopped == "committed":
        monkeypatch.setattr(rig.worker, "_commit", commit_then_a_stop)
        on = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    else:
        release = rig.hold_next("VOLTAGE:LIMIT:STATE ON")
        on = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
        await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE:LIMIT:STATE ON"])
        rig.worker.begin_safe()
        release.set()
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await on
    assert not server_writes(rig, ("enabled",))
    assert "OUTPUT ON" not in rig.sim.received
    assert [op["status"] for op in ops(rig)] == (
        ["failed"] if stopped == "committed" else []
    )


async def test_a_stop_never_holds_up_a_configures_disable(make_rig):
    rig = await ready_two(make_rig)
    release = rig.hold_next("SYSTEM:REMOTE")  # before either of the disable's writes
    changes = {"channels": {"CH1": {"enabled": False}, "CH2": {"volts": 2}}}
    task = asyncio.create_task(call(rig, "configure", changes))
    await wait_until(lambda: rig.sim.received[-1:] == ["SYSTEM:REMOTE"])
    rig.worker.begin_safe()
    release.set()
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await task
    assert rig.sim.channels["CH1"].enabled is False
    assert rig.sim.channels["CH2"].volts == 3


async def test_a_stopped_turn_on_puts_the_timers_back(make_rig):
    """Both channels were enabled already, so a timer left off would let the panel light
    one for good."""
    rig = await ready(make_rig)
    for name in ("CH1", "CH2"):
        rig.sim.panel_enable(name, True)
        rig.sim.channels[name].timer_on = True
    release = rig.hold_next("OUTPUT:TIMER OFF")
    args = on_args(CH1_5V | {"CH2": {"volts": 1.0, "amps": 0.1}}, timer_s="none")
    own = {"CH1": (True, 60), "CH2": (True, 60)}
    on = asyncio.create_task(call(rig, "output_on", timed(args, **own)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:TIMER OFF"])
    rig.worker.begin_safe()
    release.set()
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await on
    await rig.settle()
    assert [rig.sim.channels[n].timer_on for n in ("CH1", "CH2")] == [True, True]


async def test_a_deadline_before_the_commit_leaves_a_note(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    release = rig.hold_next("VOLTAGE:LIMIT:STATE ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE:LIMIT:STATE ON"])
    rig.clock.now += k2230.SEQUENCE_S + 1
    release.set()
    with pytest.raises(DeadlineExceeded) as e:
        await task
    assert "begun setting CH1's cap" in notes_of(e.value)
    assert not server_writes(rig, ("enabled",))
    assert rig.sim.live() == set()
    assert "OUTPUT ON" not in rig.sim.received
    assert ops(rig) == []
    assert_back_in_local(rig)


@pytest.mark.parametrize(
    ("panel", "starts"),
    [("press", "the master is on"), ("garble", "the master couldn't be read")],
)
async def test_the_master_is_read_before_each_timer_write(
    make_rig, monkeypatch, panel, starts
):
    # The panel's Output key is pressed right behind the commit, before CH1's timer
    # writes: OUTPUT? is read just before them, so they never reach a live channel.
    rig = await ready(make_rig)
    rig.sim.panel_enable("CH1", True)
    commit = rig.worker._commit

    def then_the_panel(*args):
        op_id = commit(*args)
        if panel == "press":
            rig.sim.panel_press_output()  # CH1 is live by the panel's hand
        else:
            rig.sim.garble_next("OUTPUT?")
        return op_id

    monkeypatch.setattr(rig.worker, "_commit", then_the_panel)
    with pytest.raises(ToolError) as e:
        await call(rig, "output_on", on_args(CH1_5V))
    text = str(e.value)
    assert text.startswith(starts)
    assert "just before CH1's output timer was to be set" in text
    assert "its timer wasn't written" in text
    assert "CH1 is enabled, so it may be live" in text
    assert rig.state.snapshot["channels"]["CH1"]["live"] != "off"
    assert rig.state.snapshot["master"] is not False
    assert not server_writes(rig, ("timer_on", "timer_delay", "enabled"))
    assert "OUTPUT:TIMER:DELAY 3600" not in rig.sim.received
    assert "OUTPUT ON" not in rig.sim.received
    assert [op["status"] for op in ops(rig)] == ["unknown"]


@pytest.mark.parametrize("case", ["unknown, master on", "unknown, master unreadable"])
async def test_a_channel_not_read_on_after_the_commit_may_be_live(make_rig, case):
    # R39 (probe P7): after OUTPUT ON, a channel asked for that doesn't read on is
    # said to light when the master goes on only when the master read off; with it
    # read on or unreadable, the note says it may be live.
    rig = await ready(make_rig)
    release = rig.hold_next("OUTPUT ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT ON"])
    if case == "unknown, master on":
        rig.sim.garble_next("CHANNEL:OUTPUT?")  # CH1's
        master = "the master read on"
    else:
        # The reply that confirms OUTPUT ON (set_live's count), then the readback's.
        rig.sim.garble_next("OUTPUT?")
        rig.sim.garble_next("OUTPUT?")
        master = "the master couldn't be read"
    release.set()
    result = await task
    assert rig.sim.live() == {"CH1"}  # it is live
    assert result.live["CH1"] == "unknown"
    assert ops(rig)[0]["status"] == "unknown"
    notes = "\n".join(result.notes)
    assert "lights when the master goes on" not in notes
    assert "CH1 reads unknown" in notes and "so it may be live" in notes
    assert master in notes and "supply_output_off turns it off" in notes


async def test_a_failed_outcome_with_the_master_on(make_rig):
    # The panel disables CH2 while OUTPUT ON is held: CH1 comes on, CH2 reads off
    # (verified), the outcome is failed, and no note calls a channel unlit.
    rig = await ready_two(make_rig)
    release = rig.hold_next("OUTPUT ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(TWO)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT ON"])
    rig.sim.panel_enable("CH2", False)
    release.set()
    result = await task
    assert (result.live["CH1"], result.live["CH2"]) == ("on", "off")
    assert ops(rig)[0]["status"] == "failed"
    notes = "\n".join(result.notes)
    assert "not every channel asked for came on: CH1 on" in notes
    assert "lights when the master goes on" not in notes
    assert "may be live" not in notes
    assert rig.state.turned_on_by == {"CH1": result.op_id}


@pytest.mark.parametrize(
    ("held", "expect", "committed", "seen"),
    [
        # During step 3: first seen before any write, so nothing is written.
        ("OUTPUT:TIMER:DELAY?", CH1_5V, False, "before"),
        # During the preparations: first seen at the commit.
        ("VOLTAGE:LIMIT:STATE ON", CH1_5V, False, "commit"),
        # Just after the commit: the sequence runs on and its outcome is journaled.
        ("OUTPUT:TIMER ON", CH1_5V, True, "after"),
        ("OUTPUT ON", CH1_5V, True, "after"),
    ],
)
async def test_cancel_at_each_boundary(make_rig, held, expect, committed, seen):
    rig = await ready(make_rig)
    rig.sim.panel_set_vlimit("CH1", 30, False)  # a cap write is due
    start = len(rig.sim.received)
    release = rig.hold_next(held)
    task = asyncio.create_task(call(rig, "output_on", on_args(expect)))
    await wait_until(lambda: rig.sim.received[-1:] == [held])
    mark = len(rig.sim.received)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await rig.settle()
    after = rig.sent_since(mark)
    assert ("OUTPUT ON" in rig.sim.received) is committed
    journal = ops(rig)
    if committed:
        [op] = journal
        assert op["status"] == "done"
        assert rig.sim.live() == {"CH1"}
    else:
        assert journal == []
        assert rig.journal.incomplete() == []
        assert rig.sim.live() == set()
        assert not server_writes(rig, ("enabled",))
        # Where it was first seen: step 8 starts with INSTRUMENT:COMBINE?.
        assert ("INSTRUMENT:COMBINE?" in after) is (seen == "commit")
        if seen == "before":
            assert not any(
                m.startswith(
                    (
                        "VOLTAGE:LIMIT ",
                        "OUTPUT:TIMER ",
                        "OUTPUT:TIMER:DELAY ",
                        "OUTPUT:ENABLE ",
                    )
                )
                for m in rig.sent_since(start)
            )
    assert rig.sim.remote is False


async def test_lost_readback_after_on_recovers_without_replay(make_rig):
    rig = await ready(make_rig)
    release = rig.hold_next("OUTPUT ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT ON"])
    rig.sim.ignore_next("OUTPUT?")
    release.set()
    with pytest.raises(AmbiguousIO):
        await task
    [op] = ops(rig)
    assert op["status"] == "unknown"
    assert rig.state.health is Health.OK
    assert rig.sim.clear_log[-1][1] == {"CH1"}
    assert rig.sim.live() == {"CH1"}
    assert rig.sim.received.count("OUTPUT ON") == 1
    assert rig.busy() == ["CH1 on", *base.PAIR_REASONS]


@pytest.mark.usefixtures("set_live_enabled")
async def test_voltage_left_on_an_off_output_is_said_and_stops_nothing(make_rig):
    """CH2 reads off by its switches, so CH1's turn-on and live change go ahead.
    Each result says what is left on CH2, and nothing of CH1, which is on."""
    rig = await ready(make_rig)
    rig.sim.leave_voltage("CH1", 3.7)
    rig.sim.leave_voltage("CH2", 0.75)
    on = await call(rig, "output_on", on_args(CH1_5V))
    assert on.live == {"CH1": "on", "CH2": "off", "CH3": "off"}
    change = await call(rig, "set_live", live_args(volts=1.5, timer_s=600))
    assert change.after.live == "on"
    line = (
        "CH2 is off, but 0.75 V is still on its terminals: it may still be"
        " discharging, or something else may be driving it."
    )
    for result in (on, change):
        assert [note for note in result.notes if " is off" in note] == [line]


async def test_outcome_failed_when_the_master_stays_off(make_rig):
    rig = await ready(make_rig)
    rig.sim.ignore_next("OUTPUT ON")
    result = await call(rig, "output_on", on_args(CH1_5V))
    assert result.live == {"CH1": "off", "CH2": "off", "CH3": "off"}
    [op] = ops(rig)
    assert op["status"] == "failed"
    # After the commit nothing is put back: the note says what stays.
    assert any(
        "CH1 stays enabled" in note and "supply_configure" in note
        for note in result.notes
    )
    assert rig.sim.channels["CH1"].enabled is True
    assert rig.state.turned_on_by == {}
    await rig.settle()
    assert_back_in_local(rig)


async def test_outcome_unknown_when_a_channel_reads_unknown(make_rig):
    rig = await ready(make_rig)
    release = rig.hold_next("OUTPUT ON")
    task = asyncio.create_task(call(rig, "output_on", on_args(CH1_5V)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT ON"])
    rig.sim.garble_next("CHANNEL:OUTPUT?")  # CH1's, after the master
    release.set()
    result = await task
    assert result.live["CH1"] == "unknown"
    assert ops(rig)[0]["status"] == "unknown"
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "unknown"


@pytest.mark.usefixtures("set_live_enabled")
async def test_no_tool_sends_pon(make_rig):
    # Ruling R26.
    rig = await ready(make_rig)
    await call(rig, "status")
    await call(rig, "configure", {"channels": {"CH2": {"volts": 2.0}}})
    await call(rig, "preview_output_on", {"channels": ["CH1"]})
    await call(rig, "output_on", on_args(CH1_5V))
    await call(rig, "set_live", live_args(volts=4.0))
    await call(rig, "setup_save", {"slot": 1})
    await call(rig, "output_off", {})
    assert rig.sim.pon_received == []
    assert not any("PON" in m for m in rig.sim.received)


# Live changes (brief: set_live). Ruling R76 (D1(b)) refused every set_live until the
# bench's timer-rearm run settled re-arming (2026-12-12); its switch still does.


def live_args(
    channel="CH1", volts=None, amps=None, expect_before=None, timer_s=TIMER_S
) -> dict:
    args = {
        "channel": channel,
        "expect_before": expect_before or {"volts": 5.0, "amps": 0.2},
        "timer_s": timer_s,
    }
    if volts is not None:
        args["volts"] = volts
    if amps is not None:
        args["amps"] = amps
    return args


def test_set_live_is_enabled_and_describes_its_timer(unit_config):
    """The bench follow-up (2026-12-12): set_live is enabled again, and says how its
    timer counts: from when the channel went live, so timer_s after the change at
    most, maybe sooner."""
    assert k2230.SET_LIVE_ENABLED is True
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    spec = specs["supply_set_live"]
    assert spec.effect is Effect.ENERGIZE
    text = " ".join(spec.description.split())
    assert text.startswith(
        "Raise or lower a live supply output's voltage, current limit or both,"
        " and set or disable its timer if the user asks for that."
    )
    assert "counts its output timer from when the channel went live" in text
    assert "may fire sooner" in text and "60000 s" in text
    assert "bench_reserve" in text  # keeps the 2230 in remote, so the count stays


@pytest.mark.usefixtures("set_live_disabled")
@pytest.mark.parametrize("authority", [PROMPT, ARMED])
async def test_set_live_is_refused_before_any_io(make_rig, authority):
    """Ruling R76 (D1(b)): with its switch off, every set_live is refused before
    anything is sent or journaled, and the refusal names the way to change a live
    channel."""
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V))
    journal = ops(rig)
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await call(rig, "set_live", live_args(volts=4.0, timer_s=60), authority)
    assert "disabled" in caught.value.what
    assert "timer" in caught.value.what
    # Ruling R78: every output off (no channel list), then configure, then on.
    route = caught.value.next_step
    steps = (
        "supply_output_off and no channel list",
        "supply_configure",
        "on again with supply_output_on",
    )
    assert [route.index(step) for step in steps] == sorted(
        route.index(step) for step in steps
    ), route
    assert "no channel can stay live" in route
    assert rig.sent_since(mark) == []
    assert ops(rig) == journal
    assert rig.sim.channels["CH1"].volts == 5.0
    assert rig.sim.live() == {"CH1"}


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_changes_a_live_channel(make_rig):
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V))
    rig.sim.panel_select("CH2")
    result = await call(rig, "set_live", live_args(volts=1.5, timer_s=600))
    assert (result.before.volts_set, result.after.volts_set) == (5.0, 1.5)
    assert result.after.amps_set == 0.2
    assert result.after.live == "on"
    # 1.5 V into 10 Ω: 0.15 A, under the 0.2 A limit.
    assert (result.measured.volts, result.measured.amps) == (1.5, 0.15)
    assert (result.timer.on, result.timer.delay_s) == (True, 600.0)
    assert result.approved_via == "prompt"
    # Its call ended in local, so the panel may have turned CH1 off and on since:
    # counted from set_live's own reading, it may fire sooner.
    assert any(
        "CH1 turns itself off by" in note and "may fire sooner" in note
        for note in result.notes
    )
    op = ops(rig)[-1]
    assert op["op_id"] == result.op_id
    assert (op["effect"], op["status"]) == ("ENERGIZE", "done")
    assert op["values"] == {"CH1": {"volts": 1.5, "amps": 0.2}}
    assert rig.state.snapshot["channels"]["CH1"]["volts_set"] == 1.5
    assert_back_in_local(rig, "CH2")


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_refuses_an_off_channel(make_rig):
    rig = await ready(make_rig)
    # From here: the connect's cap lowered CH3's setpoint to its 0 V cap.
    del rig.sim.transitions[:]
    with pytest.raises(ToolError, match="it's off: use supply_configure"):
        await call(rig, "set_live", live_args(volts=4.0))
    assert ops(rig) == []
    assert not server_writes(rig, ("volts", "amps", "timer_on", "timer_delay"))


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_refuses_an_unknown_channel(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next("CHANNEL:OUTPUT?")
    with pytest.raises(ToolError, match="CH1"):
        await call(rig, "set_live", live_args(volts=4.0))
    assert ops(rig) == []


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_selects_before_checking_expect_before(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    rig.sim.panel_select("CH2")  # CH2 holds 1 V and 0.1 A
    with pytest.raises(ToolError) as e:
        await call(
            rig,
            "set_live",
            live_args(volts=4.0, expect_before={"volts": 1.0, "amps": 0.1}),
        )
    assert '{"volts": 5.0, "amps": 0.2}' in str(e.value)
    result = await call(rig, "set_live", live_args(volts=4.0))
    assert result.after.volts_set == 4.0
    assert rig.sim.channels["CH2"].volts == 1.0
    assert_back_in_local(rig, "CH2")


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_partial_update_checks_the_retained_value(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    await call(rig, "set_live", live_args(volts=4.0))
    assert ops(rig)[-1]["values"] == {"CH1": {"volts": 4.0, "amps": 0.2}}
    # The retained current is checked too: the panel raises it above the 1.0 A limit.
    rig.sim.panel_set("CH1", amps=1.2)
    with pytest.raises(ToolError, match=r"CH1: 1\.2 A is above its limit, 1\.0 A"):
        await call(
            rig,
            "set_live",
            live_args(volts=3.0, expect_before={"volts": 4.0, "amps": 1.2}),
        )
    assert rig.sim.channels["CH1"].volts == 4.0
    assert len(ops(rig)) == 1


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_limits(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    with pytest.raises(ToolError, match=r"CH1: 12\.5 V is above its limit, 12\.0 V"):
        await call(rig, "set_live", live_args(volts=12.5))
    with pytest.raises(ToolError, match="CH1"):
        await call(rig, "set_live", live_args(volts=12.0004))
    with pytest.raises(ToolError, match=r"CH1: 1\.5 A is above its limit, 1\.0 A"):
        await call(rig, "set_live", live_args(amps=1.5))
    rig.sim.panel_set_vlimit("CH1", 6, True)
    with pytest.raises(ToolError, match=r"cap on the 2230, 6\.0 V"):
        await call(rig, "set_live", live_args(volts=7.0))
    rig.sim.garble_next("VOLTAGE:LIMIT?")
    with pytest.raises(ToolError, match="cap"):
        await call(rig, "set_live", live_args(volts=4.0))
    assert ops(rig) == []
    assert rig.sim.channels["CH1"].volts == 5.0


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_journals_before_its_timer_and_its_setpoints(make_rig):
    """The intent is on disk before the first write after the commit: the timer,
    which goes first, and is read back armed before any setpoint is written (the
    final review's F1: a fault after a setpoint write would leave the new setpoint
    live with whatever timer it had)."""
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    release = rig.hold_next("OUTPUT:TIMER:DELAY ")
    task = asyncio.create_task(call(rig, "set_live", live_args(amps=0.3)))
    # First seen with its timer off: timer_s less a second (fix round 1, item 6).
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:TIMER:DELAY 3599"])
    [op] = ops(rig)
    assert op["status"] == "pending"
    assert "CURRENT 0.3" not in rig.sent_since(mark)
    release.set()
    result = await task
    sent = rig.sent_since(mark)
    timer_on, current = sent.index("OUTPUT:TIMER ON"), sent.index("CURRENT 0.3")
    assert "OUTPUT:TIMER?" in sent[timer_on:current]
    assert "OUTPUT:TIMER:DELAY?" in sent[timer_on:current]
    assert ops(rig)[0]["status"] == "done"
    assert (result.timer.on, result.timer.delay_s) == (True, 3599.0)
    # Every write after the commit is audited with its op ID.
    audit = rig.journal.recent_audit(200)
    writes = [
        r
        for r in audit
        if r.get("command")
        in ("CURRENT 0.3", "OUTPUT:TIMER:DELAY 3599", "OUTPUT:TIMER ON")
    ]
    assert len(writes) == 3
    assert all(r["op_id"] == result.op_id for r in writes)


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_lowers_before_it_raises(make_rig):
    # The fields written in the order that never passes through both new highs: a
    # field being lowered goes first.
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    await call(rig, "set_live", live_args(volts=8.0, amps=0.1))
    sent = rig.sent_since(mark)
    assert sent.index("CURRENT 0.1") < sent.index("VOLTAGE 8")
    mark = len(rig.sim.received)
    await call(
        rig,
        "set_live",
        live_args(volts=2.0, amps=0.5, expect_before={"volts": 8.0, "amps": 0.1}),
    )
    sent = rig.sent_since(mark)
    assert sent.index("VOLTAGE 2") < sent.index("CURRENT 0.5")


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_outcome_failed_when_not_taken(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("VOLTAGE 4")
    result = await call(rig, "set_live", live_args(volts=4.0))
    assert result.after.volts_set == 5.0
    assert ops(rig)[0]["status"] == "failed"


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_lost_readback_is_unknown(make_rig):
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    release = rig.hold_next("OUTPUT:TIMER ON")
    task = asyncio.create_task(call(rig, "set_live", live_args(volts=4.0)))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:TIMER ON"])
    rig.sim.ignore_next("OUTPUT?")
    release.set()
    with pytest.raises(AmbiguousIO):
        await task
    assert ops(rig)[0]["status"] == "unknown"
    assert rig.state.health is Health.OK
    assert rig.sim.clear_log[-1][1] == {"CH1"}
    assert rig.sim.received.count("VOLTAGE 4") == 1
    assert rig.state.snapshot["channels"]["CH1"]["volts_set"] == 4.0


# timer_s "none" (the owner's, fix round 1; open question 13): no output timer, with
# the user's approval only.


async def test_output_on_with_no_timer_turns_its_timer_off(make_rig):
    """timer_s "none": each channel turned on has its timer turned off (read back off)
    before the master goes on, so it stays on until turned off, and the result and
    the journal say so."""
    rig = await ready(make_rig)
    rig.sim.channels["CH1"].timer_on = True  # left on by an earlier call, say
    result = await call(
        rig, "output_on", timed(on_args(CH1_5V, timer_s="none"), CH1=(True, 60))
    )
    assert result.live["CH1"] == "on" and result.timer_s == "none"
    assert result.timers["CH1"].on is False
    assert rig.sim.channels["CH1"].timer_deadline is None
    rig.clock.sleep(100000)
    assert rig.sim.live() == {"CH1"}
    op = ops(rig)[-1]
    assert (op["status"], op["detail"]["timer_s"]) == ("done", "none")
    assert any("no output timer" in note for note in result.notes)


async def test_output_on_turns_a_timer_off_only_after_its_commit(make_rig):
    """Fix round 2 (Sol 1): with timer_s "none", the timer is turned off only after
    the commit, with the master read off just before, and before OUTPUT ON. From a
    channel already enabled with its timer set (the master off), a reply lost right
    after OUTPUT:TIMER OFF leaves it enabled with the master off: the user approved
    "none", and its intent was on disk before the write. Its timer goes back on."""
    rig = await ready(make_rig)
    rig.sim.panel_enable("CH1", True)
    rig.sim.channels["CH1"].timer_on = True
    mark = len(rig.sim.received)
    release = rig.hold_next("OUTPUT:TIMER OFF")
    task = asyncio.create_task(
        call(rig, "output_on", timed(on_args(CH1_5V, timer_s="none"), CH1=(True, 60)))
    )
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:TIMER OFF"])
    op = ops(rig)[-1]
    assert (op["status"], op["detail"]["timer_s"]) == ("pending", "none")
    before = rig.sent_since(mark)[:-1]
    assert before[-1] == "OUTPUT?" and "OUTPUT ON" not in before
    rig.sim.ignore_next("OUTPUT:TIMER?")
    release.set()
    with pytest.raises(AmbiguousIO):
        await task
    assert ops(rig)[-1]["status"] == "unknown"
    assert "OUTPUT ON" not in rig.sent_since(mark)
    state = rig.sim.channels["CH1"]
    await rig.settle()
    assert (state.enabled, state.timer_on, rig.sim.master) == (True, True, False)


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_with_no_timer_turns_the_channels_timer_off(make_rig):
    """timer_s "none" on set_live: the live channel's timer is turned off once the new
    setpoints are in, and read back off; nothing is due."""
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V, timer_s=60))
    mark = len(rig.sim.received)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s="none"))
    sent = rig.sent_since(mark)
    assert sent.index("VOLTAGE 4") < sent.index("OUTPUT:TIMER OFF")
    assert not any(m.startswith("OUTPUT:TIMER:DELAY ") for m in sent)
    assert (result.after.volts_set, result.timer.on, result.due_by) == (
        4.0,
        False,
        None,
    )
    rig.clock.sleep(1000)
    assert rig.sim.live() == {"CH1"}
    op = ops(rig)[-1]
    assert (op["status"], op["detail"]["timer_s"]) == ("done", "none")
    assert any("output timer is off, as approved" in n for n in result.notes)


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("ignored", ["VOLTAGE 8", "CURRENT 0.1"])
async def test_a_setpoint_that_does_not_take_keeps_the_old_timer(make_rig, ignored):
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V, timer_s=60))
    rig.sim.ignore_next(ignored)
    change = live_args(volts=8.0, amps=0.1, timer_s="none")
    result = await call(rig, "set_live", change)
    assert rig.sim.channels["CH1"].timer_on and ops(rig)[-1]["status"] == "failed"
    assert any("its timer 60 s (on), not 8 V and 0.1 A" in n for n in result.notes)


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("sent", ["VOLTAGE 4", "CURRENT 0.3"])
async def test_a_stop_during_a_change_to_no_timer_leaves_the_old_timer_on(
    make_rig, sent
):
    """A stop of another channel comes between its writes: the channel stays on, so it
    keeps the timer that it had."""
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V, timer_s=60))
    due = rig.sim.channels["CH1"].timer_deadline
    release = rig.hold_next(sent)
    change = live_args(volts=4.0, amps=0.3, timer_s="none")
    changing = asyncio.create_task(call(rig, "set_live", change))
    await wait_until(lambda: rig.sim.received[-1:] == [sent])
    rig.worker.begin_safe()
    release.set()
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await changing
    ch1 = rig.sim.channels["CH1"]
    assert rig.sim.live() == {"CH1"}
    assert (ch1.timer_on, ch1.timer_deadline) == (True, due)
    assert ops(rig)[-1]["status"] == "unknown"  # some of it went out


def test_timer_s_takes_none_and_says_so(unit_config):
    """The input schema offers "none" plainly, beside 1 to 60000 s, so Claude Code's
    approval prompt shows it as given; a number out of range or any other word is
    refused."""
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    for tool in ("supply_output_on", "supply_set_live"):
        model = specs[tool].input_model
        schema = model.model_json_schema()["properties"]["timer_s"]
        assert "none" in json.dumps(schema) and "arming grant" in schema["description"]
        assert "none" in specs[tool].description
    on = specs["supply_output_on"].input_model
    assert on.model_validate(on_args(CH1_5V, timer_s="none")).timer_s == "none"
    for bad in ("None", "off", 0, 60001, None):
        with pytest.raises(ValidationError):
            on.model_validate(on_args(CH1_5V, timer_s=bad))


async def test_status_marks_a_live_channel_with_no_timer(make_rig):
    rig = await ready(make_rig)
    await call(rig, "output_on", on_args(CH1_5V, timer_s="none"))
    status = await rig.call("status")
    assert status.channels["CH1"].no_timer is True
    assert status.channels["CH2"].no_timer is False
    assert any(note.startswith("CH1 on, no timer") for note in status.notes)


def test_due_text_rounds_up_and_dates_another_day():
    """Fix round 1 (Sol 1): a time the notes show is rounded up to the whole second,
    so never earlier than the deadline it bounds, and dated unless it is today."""
    now = time.time()
    soon = math.floor(now) + 0.2
    shown = time.strftime("%H:%M:%S", time.localtime(math.ceil(soon)))
    if time.localtime(math.ceil(soon))[:3] == time.localtime()[:3]:
        assert k2230.due_text(soon) == shown
    later = now + 2 * 86400
    assert k2230.due_text(later) == time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(math.ceil(later))
    )


# set_live's timer (bench 2026-12-12, timer-rearm; the owner's decision of that day).
# The 2230 counts a live channel's output timer from when the channel went live, and a
# delay write moves the deadline, never the start, so set_live writes the time live so
# far plus timer_s, counted from the latest moment its count had surely started.


def timer_writes(rig) -> list[tuple[float, str]]:
    """Each OUTPUT:TIMER:DELAY setting the sim takes from now on, with the fake time
    it arrived."""
    seen: list[tuple[float, str]] = []
    handle = rig.sim.handle

    def recording(message: bytes) -> None:
        text = message.decode("latin-1").strip()
        if text.startswith("OUTPUT:TIMER:DELAY "):
            seen.append((rig.clock.now, text))
        handle(message)

    rig.sim.handle = recording
    return seen


def notes_text(result) -> str:
    return "\n".join(result.notes)


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_gives_a_channel_it_turned_on_timer_s_from_the_change(make_rig):
    """A channel this service turned on went live no later than the reply that
    confirmed the master on: the delay is the time since then plus timer_s, rounded
    down to a whole second (the bench verified whole-second delays only), so it is
    due timer_s after the change, less under a second. A session holds the 2230, so
    it stays in remote between the calls."""
    rig = await ready(make_rig)
    rig.hold = "held"
    await call(rig, "output_on", on_args(CH1_5V))
    went_live = rig.sim.channels["CH1"].live_since
    rig.clock.sleep(100.123)
    writes = timer_writes(rig)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    [(written_at, text)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert written_at + 60 - 1 < deadline <= written_at + 60
    delay = deadline - went_live
    assert delay == int(delay) and text == f"OUTPUT:TIMER:DELAY {delay:g}"
    assert (result.timer.on, result.timer.delay_s) == (True, delay)
    assert result.after.live == "on" and result.after.volts_set == 4.0
    assert ops(rig)[-1]["status"] == "done"
    assert ops(rig)[-1]["detail"]["delay_s"] == delay
    notes = notes_text(result)
    assert "CH1 turns itself off by" in notes and "60 s after this change" in notes
    assert "sooner" not in notes
    left = deadline - rig.clock.now
    assert result.due_by == pytest.approx(time.time() + left, abs=5)
    # The time shown is due_by rounded up, never earlier (Sol 1, fix round 1).
    assert f"off by {k2230.due_text(result.due_by)}," in notes


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize(
    "lit_by", ["output_on", "the panel", "the panel, timed later", None]
)
async def test_set_live_that_names_no_timer_leaves_the_channels_own(make_rig, lit_by):
    """None: there's none to leave, since output_on had none."""
    rig = await ready(make_rig)
    rig.hold = "held"
    channel = rig.sim.channels["CH1"]
    if lit_by in ("output_on", None):
        timer_s = 600 if lit_by else "none"
        await call(rig, "output_on", on_args(CH1_5V, timer_s=timer_s))
    else:
        channel.timer_on, channel.timer_delay = lit_by == "the panel", 600.0
        panel_on(rig.sim, "CH1")
        await call(rig, "configure", {"channels": {"CH2": {"volts": 2.0}}})
        channel.timer_on = True
        rig.sim._retime("CH1")
    rig.clock.sleep(100.123)
    stood = channel.timer_deadline
    asked = live_args(volts=4.0)
    del asked["timer_s"]
    result = await call(rig, "set_live", asked)
    assert ops(rig)[-1]["status"] == "done" and result.after.volts_set == 4.0
    assert channel.timer_deadline == stood and channel.timer_on is (lit_by is not None)
    with pytest.raises(ToolError, match="under an arming grant"):
        await call(rig, "set_live", asked, ARMED)


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_counts_a_panel_lit_channel_from_when_it_first_saw_it(make_rig):
    """The owner's decision (2026-12-12): a channel turned on at the panel, first
    seen live with its timer on, is counted from that first sighting: never past
    timer_s, but sooner by however long it was live before, and the result says
    so."""
    rig = await ready(make_rig)
    rig.hold = "held"
    rig.sim.channels["CH1"].timer_on = True  # set at the panel's menu, say
    rig.sim.channels["CH1"].timer_delay = 3600.0
    panel_on(rig.sim, "CH1")
    rig.clock.sleep(50)
    await call(rig, "configure", {"channels": {"CH2": {"volts": 2.0}}})  # sees CH1
    rig.clock.sleep(100)
    writes = timer_writes(rig)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    [(written_at, _)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert deadline <= written_at + 60
    assert written_at + 60 - 50 - 1 < deadline <= written_at + 60 - 50
    assert result.after.live == "on"
    notes = notes_text(result)
    assert "CH1 turns itself off by" in notes and "may fire sooner" in notes
    # What the sighting shows: the count had started by then (Sol 1).
    assert "its count had started by " in notes
    assert "when this service first saw it live, its timer on" in notes


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
@base.layouts
async def test_set_live_writes_timer_s_for_a_channel_first_seen_with_its_timer_off(
    make_rig, unit_config, layout, from_timer_on
):
    """First seen live with its timer off, a channel's count may run from when it went
    live (the sim's default) or start at set_live's TIMER ON (its flag, the bench's
    untested case): a second under timer_s is due before timer_s after the change
    either way, the second covering the time from the commit to the TIMER ON.
    Counting from the sighting would be late on the flag's branch. On each layout
    (mutant D's groups)."""
    timer_s = 600
    rig = await ready(
        make_rig,
        timer_on_starts_count=from_timer_on,
        **base.rig_options(unit_config, layout),
    )
    rig.hold = "held"
    panel_on(rig.sim, "CH1")  # its timer off, as a new sim's is
    went_live = rig.clock.now
    rig.clock.sleep(20)
    await call(rig, "configure", {"channels": {"CH2": {"volts": 2.0}}})  # sees CH1
    rig.clock.sleep(100)
    writes = timer_writes(rig)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=timer_s))
    [(written_at, text)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert deadline <= written_at + timer_s
    assert text == f"OUTPUT:TIMER:DELAY {timer_s - 1}"
    assert deadline == (written_at if from_timer_on else went_live) + timer_s - 1
    assert result.after.live == "on"
    notes = notes_text(result)
    assert "may fire sooner" in notes and "its output timer was off" in notes


@pytest.mark.usefixtures("set_live_enabled")
async def test_a_second_set_live_counts_from_the_first_ones_timer(make_rig):
    """Once set_live has read back the timer it armed, the count has surely started,
    whichever way the 2230 counts: a later set_live counts from then."""
    rig = await ready(make_rig)
    rig.hold = "held"
    panel_on(rig.sim, "CH1")  # its timer off
    rig.clock.sleep(20)
    first = timer_writes(rig)
    await call(rig, "set_live", live_args(volts=4.0, timer_s=600))
    [(first_at, _)] = first
    rig.clock.sleep(100)
    writes = timer_writes(rig)
    result = await call(
        rig,
        "set_live",
        live_args(volts=3.0, expect_before={"volts": 4.0, "amps": 0.2}, timer_s=600),
    )
    [(written_at, text)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert deadline <= written_at + 600
    assert (
        text == f"OUTPUT:TIMER:DELAY {k2230.timer_delay(written_at - first_at + 600):g}"
    )
    assert "may fire sooner" in notes_text(result)


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_refuses_a_delay_past_the_2230s_longest(make_rig):
    """Live 50000 s, a timer_s of 20000 would need a 70000 s delay: refused before
    anything is written or journaled, naming the most timer_s that fits now."""
    rig = await ready(make_rig)
    rig.hold = "held"
    await call(rig, "output_on", on_args(CH1_5V, timer_s=60000))
    went_live = rig.sim.channels["CH1"].live_since
    rig.clock.sleep(50000)
    journal, mark = ops(rig), len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await call(rig, "set_live", live_args(volts=4.0, timer_s=20000))
    most = math.floor(60000 - (rig.clock.now - went_live))
    assert "60000 s" in caught.value.what
    assert f"timer_s {most}" in caught.value.what
    assert ops(rig) == journal
    settings = [m for m in rig.sent_since(mark) if "?" not in m]
    assert not [m for m in settings if m.startswith(("VOLT", "CURR", "OUTPUT:TIMER"))]
    assert rig.sim.channels["CH1"].volts == 5.0
    assert rig.sim.live() == {"CH1"}


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("timer_on", [False, True], ids=["timer-off", "timer-on"])
async def test_set_live_on_a_channel_live_past_timer_s_before_it_was_seen(
    make_rig, timer_on
):
    """Lit at the panel 100 s before set_live first sees it, with a timer_s of 60:
    whichever way it is counted, its deadline has passed, so the 2230 turns it off.
    The result says it reads off after the write, plainly, and gives no deadline:
    nothing is due (Sol 1, fix round 1)."""
    rig = await ready(make_rig)
    if timer_on:
        rig.sim.channels["CH1"].timer_on = True
        rig.sim.channels["CH1"].timer_delay = 3600.0
    panel_on(rig.sim, "CH1")
    rig.clock.sleep(100)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    assert rig.sim.live() == set()
    assert result.after.live == "off"
    assert result.after.volts_set == 4.0
    notes = notes_text(result)
    assert "CH1 reads off after the write" in notes
    assert "at once" not in notes and "turns itself off by" not in notes
    assert result.due_by is None
    assert ops(rig)[-1]["status"] == "done"


@pytest.mark.usefixtures("set_live_enabled")
@base.layouts
async def test_set_live_counts_afresh_once_the_panel_was_the_users(
    make_rig, unit_config, layout
):
    """While the 2230 was in local mode its panel could turn CH1 off and on again
    unseen, restarting its count. So once a call has ended in local, set_live no
    longer counts from the turn-on it confirmed, but from its own reading. (A
    timer_s longer than CH1 has been on since that turn-on: shorter, it would be
    refused, the turn-on being only a hint now.) On each layout (mutant F's
    groups)."""
    timer_s = 600
    # Nobody holds it: every call ends in local.
    rig = await ready(make_rig, **base.rig_options(unit_config, layout))
    await call(rig, "output_on", on_args(CH1_5V))
    rig.clock.sleep(100)
    rig.sim.panel_press_output()
    rig.sim.panel_press_output()  # off and on again, at the panel
    relit = rig.clock.now
    rig.clock.sleep(30)
    writes = timer_writes(rig)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=timer_s))
    [(written_at, _)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert deadline <= written_at + timer_s
    assert relit + timer_s - 1 < deadline <= relit + timer_s
    notes = notes_text(result)
    assert "may fire sooner" in notes and "local mode" in notes


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_refuses_what_would_switch_the_channel_off_at_once(make_rig):
    """The owner's decision (fix round 1, option B): CH1, turned on by this service,
    has been on for 100 s, but the 2230 was back in local mode since, so set_live
    can't count from that turn-on. If CH1 stayed on, its count runs from then, and
    timer_s 60 would switch it off at once: refused, with nothing written or
    journaled, saying why and the ways forward. The approval takes the user's time,
    so the timer_s it suggests is the shortest that works now plus two minutes,
    rounded up to a whole minute; asked for after a minute more, it keeps CH1 on,
    due by about that turn-on plus it."""
    rig = await ready(make_rig)  # nobody holds it: every call ends in local
    await call(rig, "output_on", on_args(CH1_5V))
    went_live = rig.sim.channels["CH1"].live_since
    rig.clock.sleep(100)
    journal, mark = ops(rig), len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    need = math.floor(rig.clock.now - went_live) + 1
    suggested = math.ceil((need + 120) / 60) * 60
    what = " ".join(caught.value.what.split())
    assert "back in local mode" in what and "can't confirm CH1 stayed on" in what
    assert "would switch it off at once" in what and "nothing was written" in what
    route = " ".join(caught.value.next_step.split())
    assert f"timer_s {suggested} or more" in route
    assert (
        "a suggestion" in route and f"shortest that keeps it on now is {need}" in route
    )
    assert 'timer_s "none"' in route and "supply_output_on" in route
    assert "bench_reserve" in route
    assert ops(rig) == journal
    assert not [
        m
        for m in rig.sent_since(mark)
        if "?" not in m and "SEL" not in m and not m.startswith(("SYSTEM", "*CLS"))
    ]
    assert rig.sim.live() == {"CH1"} and rig.sim.channels["CH1"].volts == 5.0
    assert "a second more for each second" in route
    # The approval takes a minute: the suggestion still keeps CH1 on.
    rig.clock.sleep(60)
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=suggested))
    assert result.after.live == "on" and rig.sim.live() == {"CH1"}
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert rig.clock.now < deadline <= went_live + suggested + 1
    notes = notes_text(result)
    assert "local mode" in notes and "if it stayed on" in notes


# Fix round 2 (Sol 2, Opus I1 and m1): after a stretch with its timer off, a
# channel's count may have paused (the bench's toggle had it off ~4 ms), so set_live
# credits no time live (a second under timer_s, as for one first seen with its timer
# off), and refuses, as option B does, whatever the bench's model (a count from when
# the channel went live, by the earliest sighting) puts in the past.


def refusal(caught) -> tuple[str, str]:
    return " ".join(caught.value.what.split()), " ".join(caught.value.next_step.split())


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("held", [False, True], ids=["local", "held, then lapsed"])
@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
async def test_set_live_after_none_and_a_lapse_is_refused(
    make_rig, from_timer_on, held
):
    """Sol 2's first sequence (and Grok's, held until the lapse): CH1 on with 3600
    s, then set_live "none", then the hold lapses, then set_live with 60 s. Its
    timer reads off, so the delay credits nothing (59 s); counted from the turn-on
    that would be past, so it is refused, with nothing written, and the suggestion
    counts from the same turn-on."""
    rig = await ready(make_rig, timer_on_starts_count=from_timer_on)
    if held:
        rig.hold = "held"
    await call(rig, "output_on", on_args(CH1_5V, timer_s=3600))
    went_live = rig.sim.channels["CH1"].live_since
    await call(rig, "set_live", live_args(amps=0.3, timer_s="none"))
    if held:  # the hold lapses: the next call hands the panel back
        rig.hold = "free"
        await rig.call("status")
        assert rig.sim.remote is False
    rig.clock.sleep(100)
    journal, mark = ops(rig), len(rig.sim.received)
    before = {"volts": 5.0, "amps": 0.3}
    with pytest.raises(ToolError) as caught:
        await call(
            rig, "set_live", live_args(volts=4.0, expect_before=before, timer_s=60)
        )
    what, route = refusal(caught)
    assert "would switch it off at once" in what and "nothing was written" in what
    need = math.floor(rig.clock.now - went_live) + 2  # counting no time: t - 1 s
    assert f"the shortest that keeps it on now is {need}" in route
    assert ops(rig) == journal
    assert not [
        m
        for m in rig.sent_since(mark)
        if m.startswith(("VOLT", "OUTPUT:TIM")) and "?" not in m
    ]
    assert rig.sim.live() == {"CH1"}


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
async def test_set_live_after_a_none_turn_on_then_a_timer_is_refused(
    make_rig, from_timer_on
):
    """Sol 2's second sequence (and Opus m1): CH1 on with "none"; the hold lapses;
    set_live with 3600 s arms it (counted from the turn-on, not yet past); the hold
    lapses again; set_live with 60 s. Its timer now reads on, but the turn-on is
    still the earliest sighting: by it, 60 s is past, so it is refused."""
    rig = await ready(make_rig, timer_on_starts_count=from_timer_on)
    await call(rig, "output_on", on_args(CH1_5V, timer_s="none"))
    rig.clock.sleep(100)
    armed = await call(rig, "set_live", live_args(amps=0.3, timer_s=3600))
    assert armed.after.live == "on" and armed.timer.delay_s == 3599.0
    rig.clock.sleep(100)
    journal = ops(rig)
    before = {"volts": 5.0, "amps": 0.3}
    with pytest.raises(ToolError) as caught:
        await call(
            rig, "set_live", live_args(volts=4.0, expect_before=before, timer_s=60)
        )
    assert "would switch it off at once" in refusal(caught)[0]
    assert ops(rig) == journal
    assert rig.sim.live() == {"CH1"}


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_credits_no_time_across_a_timer_off_stretch(make_rig):
    """Opus I1's probe, held throughout: CH1 on with 60 s, set_live "none" 13.7 s
    later, 7200 s on, then set_live with 600 s. It used to write 7813 s, crediting
    the whole stretch with the timer off. Now it credits none: by the turn-on, 599
    s is past, so it is refused; the suggestion it names then writes itself less a
    second, due before the commit plus timer_s."""
    rig = await ready(make_rig)
    rig.hold = "held"
    await call(rig, "output_on", on_args(CH1_5V, timer_s=60))
    rig.clock.sleep(13.7)
    await call(rig, "set_live", live_args(amps=0.3, timer_s="none"))
    rig.clock.sleep(7200)
    before = {"volts": 5.0, "amps": 0.3}
    with pytest.raises(ToolError) as caught:
        await call(
            rig, "set_live", live_args(volts=4.0, expect_before=before, timer_s=600)
        )
    route = refusal(caught)[1]
    suggested = int(re.search(r"timer_s (\d+) or more", route)[1])
    writes = timer_writes(rig)
    result = await call(
        rig, "set_live", live_args(volts=4.0, expect_before=before, timer_s=suggested)
    )
    [(written_at, text)] = writes
    assert text == f"OUTPUT:TIMER:DELAY {suggested - 1}"
    assert result.after.live == "on"
    assert rig.sim.channels["CH1"].timer_deadline <= written_at + suggested


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_drops_a_turn_on_its_timer_has_outlived(make_rig):
    """Held in remote, CH1's 10 s timer ran out and the panel turned it on again (the
    sim's worst case: the real 2230 ignores its keys in remote mode). CH1 reads live
    with its timer on at 10 s, 25 s after the turn-on set_live knew of, so its count
    must have started later: set_live counts from its own reading instead."""
    rig = await ready(make_rig)
    rig.hold = "held"
    await call(rig, "output_on", on_args(CH1_5V, timer_s=10))
    rig.clock.sleep(20)
    assert rig.sim.live() == set() and not rig.sim.master
    rig.sim.panel_press_output()
    relit = rig.clock.now
    rig.clock.sleep(5)
    writes = timer_writes(rig)
    await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    [(written_at, _)] = writes
    deadline = rig.sim.channels["CH1"].timer_deadline
    assert deadline <= written_at + 60
    assert relit + 60 - 1 < deadline <= relit + 60


@pytest.mark.usefixtures("set_live_enabled")
async def test_set_live_writes_no_setpoint_unless_its_timer_reads_back_armed(make_rig):
    """The timer goes first and must read back as written before any setpoint is
    written: here OUTPUT:TIMER ON doesn't take, so CH1 keeps its setpoints, and the
    outcome is failed."""
    rig = await ready(make_rig)
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT:TIMER ON")
    result = await call(rig, "set_live", live_args(volts=4.0, timer_s=60))
    assert "VOLTAGE 4" not in rig.sim.received
    assert rig.sim.channels["CH1"].volts == 5.0
    assert result.after.volts_set == 5.0
    assert ops(rig)[-1]["status"] == "failed"
    assert "no setpoint was written" in notes_text(result)


# Saving setups (brief: setup_save)


async def test_setup_save(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_enable("CH2", True)
    rig.sim.panel_select("CH3")
    result = await call(rig, "setup_save", {"slot": 7})
    assert result.slot == 7
    assert rig.sim.setups[7]["CH1"]["volts"] == 5.0
    assert result.saved["CH1"].volts_set == 5.0
    assert result.saved["CH2"].enabled is True
    [op] = ops(rig)
    assert op["op_id"] == result.op_id
    assert (op["effect"], op["status"], op["values"]) == ("DESTRUCTIVE", "done", {})
    detail = op["detail"]
    assert (detail["slot"], detail["instrument_serial"]) == (7, "1234567")
    assert detail["generation"] == rig.state.generation == 1
    assert detail["snapshot"]["channels"]["CH1"]["volts_set"] == 5.0
    assert detail["snapshot"]["channels"]["CH2"]["enabled"] is True
    # The intent is journaled before *SAV is sent.
    audit = rig.journal.recent_audit(50)
    [sav] = [r for r in audit if r.get("command") == "*SAV 7"]
    assert sav["op_id"] == result.op_id
    assert_back_in_local(rig, "CH3")


async def test_setup_save_reports_an_error_after_sav(make_rig):
    rig = await ready(make_rig)
    rig.sim.error_on_next("*SAV", -221, "Settings conflict")
    result = await call(rig, "setup_save", {"slot": 2})
    assert ops(rig)[0]["status"] == "unknown"
    assert any("-221" in note for note in result.notes)


async def test_setup_save_refused_before_the_commit_saves_nothing(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_combine("PARALLEL")
    with pytest.raises(
        ToolError, match=r"INSTRUMENT:COMBINE\? on the 2230 read 'Parallel'"
    ):
        await call(rig, "setup_save", {"slot": 3})
    assert "*SAV 3" not in rig.sim.received
    assert ops(rig) == []


@base.layouts
@pytest.mark.usefixtures("set_live_enabled")
async def test_every_energizing_tool_journals_an_intent(make_rig, unit_config, layout):
    rig = await ready(make_rig, **base.rig_options(unit_config, layout))
    on = await call(rig, "output_on", on_args(CH1_5V))
    live = await call(rig, "set_live", live_args(volts=4.0))
    saved = await call(rig, "setup_save", {"slot": 1})
    journal = ops(rig)
    assert [op["op_id"] for op in journal] == [on.op_id, live.op_id, saved.op_id]
    assert [op["effect"] for op in journal] == ["ENERGIZE", "ENERGIZE", "DESTRUCTIVE"]
    assert [op["status"] for op in journal] == ["done", "done", "done"]
    assert rig.journal.incomplete() == []


@pytest.mark.usefixtures("set_live_enabled")
async def test_every_path_returns_to_local(make_rig):
    rig = await ready(make_rig)
    rig.sim.panel_select("CH2")
    attempts = [
        ("preview_output_on", {"channels": ["CH1"]}),
        ("output_on", on_args({"CH1": {"volts": 9.0, "amps": 0.2}})),  # refused
        ("set_live", live_args(volts=4.0)),  # refused: off
        ("output_on", on_args(CH1_5V)),
        ("set_live", live_args(volts=4.0)),
        ("setup_save", {"slot": 4}),
        ("output_on", on_args(CH1_5V)),  # refused: the master is on
    ]
    for tool, arguments in attempts:
        try:
            await call(rig, tool, arguments)
        except ToolError:
            pass
        assert_back_in_local(rig, "CH2")


def test_module_constants():
    assert Keithley2230.QUANTUM == k2230.QUANTUM == 0.001
    assert k2230.TIMER_QUANTUM == 0.01  # OUTPut:TIMer:DELay's resolution (p. 2-31)
