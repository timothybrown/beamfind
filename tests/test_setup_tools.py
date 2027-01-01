"""Setup tools through the in-memory MCP client."""

import asyncio
import builtins
import copy
import grp
import io
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import benchfile, daemon, setup_tools
from beamfind.app import App
from beamfind.config import load_bench
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolError
from beamfind.setup_tools import EDIT_DEADLINE_S, BenchFileView
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports import serial as serial_transport
from beamfind.workers import Authority, SequenceContext
from tests.conftest import LIMITS_2220, WIRING_2220, FakeClock, FakeSysfs, timed
from tests.instruments.test_base import SERIAL_DROP_IN, SERIAL_UNIT, SERIAL_UNIT_TABLE
from tests.test_app_swap import EXAMPLE, from_file, write_bench
from tests.test_bench_tools import quarantine
from tests.test_benchfile_units import example_path
from tests.test_server import (
    WAIT_S,
    call_as,
    connected,
    new_session,
    running,
    settle,
    text,
    wait_for,
)
from tests.transports.test_discovery import FakeTtys

REASON = "the bench was rewired"
EDIT_WAITING = (
    "the bench file has an edit waiting for a restart: call bench_restart when the"
    " bench is idle, then try again"
)
LIMITS_REFUSAL = "change limits with supply_limits_lower or supply_limits_raise"
SERIALS_REFUSAL = (
    "to change an instrument's USB serial or driver, remove it and add it again"
)
IDENTIFIED = (
    "Beamfind may have controlled supply, so its serial number can't be changed: supply"
    " has passed its identity check since Beamfind started\nnext step: remove supply"
    " and add it again"
)
REMOVED = (
    "supply has been removed from the bench file. Until Beamfind restarts, you can"
    " still check its status and turn its outputs off."
)
SUPPLY2 = {
    "driver": "keithley2230",
    "usb_serial": "7654321",
    "instrument_serial": "7654321",
    "wiring_date": "2026-12-19",
    "limits": LIMITS_2220,
    "wiring": WIRING_2220,
}
OLD_CH1 = "10 Ω load through the DMM's A input; DMM V across the load"
ON_ARGS = timed(
    {
        "channels": ["CH1"],
        "expect": {"CH1": {"volts": 5.0, "amps": 0.2}},
        "timer_s": 600,
    }
)
NOT_ACTIVATED = (
    "this service wasn't started by systemd's socket, so nothing would start it"
    " again: run beamfind restart on the lab machine"
)
ARM = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 10,
    "label": "a grant for the tests",
}
RESERVE = {
    "instruments": ["supply"],
    "minutes": 60,
    "purpose": "a sweep",
    "label": "the tests' sweep",
}


@asynccontextmanager
async def served(path):
    app = from_file(path)
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        yield app, client


async def edit(client, unit, *, before=None, after=None, reason=REASON, **more):
    arguments = {"instrument": unit, "reason": reason, **more}
    if before is not None:
        arguments["before"] = before
    if after is not None:
        arguments["after"] = after
    return await client.call_tool("bench_file_edit", arguments)


def cancel_from_inside(scope) -> None:
    """Cancel the call that this is a thread of, and wait until the thread can see it."""
    anyio.from_thread.run_sync(scope.cancel)
    until = time.monotonic() + WAIT_S
    try:
        while time.monotonic() < until:
            anyio.from_thread.check_cancelled()
            time.sleep(0.01)
    except asyncio.CancelledError:
        return
    raise AssertionError("the cancellation never reached the call")


def edited(result) -> dict:
    assert not result.is_error, text(result)
    return result.structured_content


def ways(scan: dict) -> list[dict]:
    """Each driver's own row of what bench_scan supports, which it gives by link."""
    return [
        row | {"driver": driver, "models": [*models_in(makers)]}
        for row in scan["supported"]
        for driver, makers in row["models"].items()
    ]


def models_in(makers: dict[str, str]) -> Iterator[str]:
    for maker, models in makers.items():
        yield from (f"{maker} {model}" for model in models.split(", "))


def bench_edits(app) -> list[dict]:
    return [
        op
        for op in app.journal.operations()
        if op["detail"].get("kind") == "bench_edit"
    ]


async def table(client, unit: str) -> dict:
    result = await client.call_tool("bench_file_read")
    assert not result.is_error, text(result)
    return result.structured_content["units"][unit]


@asynccontextmanager
async def restartable(app, *sessions):
    """``app`` started with each session's connection open and settled, and
    ``app.restart`` bound as ``serve_until_stopped(restartable=True)`` binds it, to
    a stop event of its own, which it yields."""
    stop = anyio.Event()
    async with running(app, *sessions):
        app.restart = partial(
            daemon.restart_if_idle, app, stop, app.bench_file.path, app.drivers_dir
        )
        await settle(app)
        yield stop


def stays_up(app, stop) -> None:
    assert not app.draining
    assert not stop.is_set()


async def turn_on_ch1(client) -> None:
    configured = await client.call_tool(
        "supply_configure", {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
    )
    assert not configured.is_error, text(configured)
    on = await client.call_tool("supply_output_on", ON_ARGS)
    assert not on.is_error, text(on)


async def scan(path, sysfs, *, meter_model=None):
    clock = FakeClock()
    sims = {}
    if meter_model is not None:
        sims["meter"] = SimDMM4020(meter_model, serial="1234567", clock=clock.monotonic)
    app = App(
        load_bench(path),
        simulate=True,
        sims=sims,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    app.scan_root = sysfs.root
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        result = await client.call_tool("bench_scan")
        assert not result.is_error, text(result)
        return result.structured_content


@pytest.mark.anyio
async def test_bench_file_read_shows_the_file(tmp_path):
    path = example_path(tmp_path)
    app = from_file(path)
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:

        async def read():
            result = await client.call_tool("bench_file_read")
            assert not result.is_error, text(result)
            return BenchFileView.model_validate(result.structured_content)

        view = await read()
        assert view.path == str(path)
        assert view.waiting_for_restart == []
        assert view.units["supply"]["wiring_date"] == "2026-12-09"
        assert view.units["supply"]["limits"]["CH2"] == {
            "volts": "none",
            "amps": "none",
        }
        assert view.changed_on_disk is False
        path.write_text(
            path.read_text().replace("timer_default_s = 3600", "timer_default_s = 600")
        )
        changed = await read()
        assert changed.changed_on_disk is True
        assert changed.units == view.units


@pytest.mark.anyio
async def test_stalled_bench_file_read_allows_a_limits_lower(tmp_path, monkeypatch):
    app = from_file(example_path(tmp_path))
    session = new_session()
    held, release = threading.Event(), threading.Event()
    read = benchfile._read

    def stall_first_read(target):
        seen = read(target)
        if not held.is_set():
            held.set()
            if not release.wait(2 * WAIT_S):
                raise TimeoutError("bench file read was never released")
        return seen

    async with running(app, session), connected(app, "legacy", session) as client:
        monkeypatch.setattr(benchfile, "_read", stall_first_read)
        reading = asyncio.create_task(client.call_tool("bench_file_read"))
        try:
            await wait_for(held.is_set)
            lowering = asyncio.create_task(
                client.call_tool(
                    "supply_limits_lower", {"limits": {"CH1": {"volts": 5}}}
                )
            )
            done, _ = await asyncio.wait({lowering}, timeout=WAIT_S)
        finally:
            release.set()
            result = await reading
        lowered = await lowering
        assert lowering in done, "the stalled read blocked the limits lower"
        assert not lowered.is_error, text(lowered)
        assert not result.is_error, text(result)
        view = BenchFileView.model_validate(result.structured_content)
        assert view.changed_on_disk is False
        assert view.units["supply"]["limits"]["CH1"]["volts"] == 5


# bench_file_edit


@pytest.mark.anyio
async def test_only_the_drivers_limit_lines_go_in_shown(tmp_path):
    path = example_path(tmp_path)
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "onport.py").write_text(
        "from tests.test_behind_adapter import SupplyOnPort\n\n"
        'class OnPort(SupplyOnPort):\n    model = "onport"\n'
        "    identity_sequence = SupplyOnPort.identity_sequence\n"
    )
    async with served(path) as (app, client):
        read = await client.call_tool("bench_file_read")
        assert "shown" not in read.structured_content
        supply = {"driver": SUPPLY2["driver"], "limits": LIMITS_2220}
        two = {output: {"volts": 1, "amps": 1} for output in ("CH1", "CH2")}
        korad = {"driver": "korad_ka", "limits": {"CH1": {"volts": 1, "amps": 1}}}
        for proposed in (supply, {"driver": "onport", "limits": two}, korad):
            preview = await client.call_tool("bench_file_read", {"proposed": proposed})
            assert not preview.is_error, text(preview)
            assert preview.structured_content == read.structured_content
        args = {"instrument": "supply2", "after": SUPPLY2, "reason": REASON}
        refused = await client.call_tool(
            "bench_file_edit", {**args, "shown": ["CH1 −1 V to +1 V at High Z"]}
        )
        assert refused.is_error and "shown" in text(refused)
        assert not bench_edits(app)
        added = edited(await client.call_tool("bench_file_edit", args))
        assert 'limits.V1+V2: (absent) → {"volts": 0, "amps": 0}' in added["changes"]
        meter = {"driver": "fluke45", "limits": {}}
        refused = await client.call_tool("bench_file_read", {"proposed": meter})
        assert text(refused) == "The fluke45 driver takes no limits."


@pytest.mark.anyio
async def test_add_writes_the_file_and_waits_for_restart(tmp_path):
    path = example_path(tmp_path)
    async with served(path) as (app, client):
        result = edited(await edit(client, "supply2", after=SUPPLY2))
        assert result["action"] == "add"
        assert result["unit"] == "supply2"
        assert load_bench(path).units["supply2"].usb_serial == "7654321"
        assert "supply2" not in app.config.units
        assert "supply2" not in app.workers
        [op] = bench_edits(app)
        assert op["status"] == "done"
        assert op["unit"] == "supply2"
        assert op["tool"] == "bench_file_edit"
        assert (op["effect"], op["route"]) == ("ENERGIZE", "prompt")
        assert op["detail"]["action"] == "add"
        assert result["waiting_for_restart"] == app.waiting_for_restart
        assert len(app.waiting_for_restart) == 1
        status = await client.call_tool("bench_status")
        assert not status.is_error, text(status)
        notices = status.structured_content["notices"]
        assert any("supply2 added" in n and "bench_restart" in n for n in notices)
        assert result["allow_rules"][:2] == [
            "mcp__beamfind__bench_safe",
            "mcp__beamfind__supply2_output_off",
        ]
        assert "mcp__beamfind__supply2_status" in result["allow_rules"]
        assert "mcp__beamfind__supply2_output_on" not in result["allow_rules"]
        # Removed before any restart loaded it, it has no tools to offer.
        before = await table(client, "supply2")
        removed = edited(await edit(client, "supply2", before=before))
        assert (
            "never loaded" in removed["next"] and "outputs off" not in removed["next"]
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "timer_s, shown, line",
    [(600, "600", b"timer_default_s = 600\n"), (None, "(absent)", b"")],
)
async def test_change_names_old_and_new(tmp_path, timer_s, shown, line):
    path = example_path(tmp_path)
    original = path.read_bytes()
    old = {"timer_default_s": 3600, "wiring": {"CH1": OLD_CH1}}
    wiring = {"wiring": {"CH1": "nothing"}}
    async with served(path) as (app, client):
        # One that's left out isn't a null, and a null on both sides changes nothing.
        none = {"timer_default_s": None}
        for before, after, says in (
            (old, wiring, "must name the same fields"),
            (none, none, "nothing to change"),
        ):
            refused = await edit(client, "supply", before=before, after=after)
            assert refused.is_error and says in text(refused), text(refused)
        new = {"timer_default_s": timer_s, **wiring}
        result = edited(await edit(client, "supply", before=old, after=new))
        [op] = bench_edits(app)
        assert op["detail"]["after"] == new
    assert result["action"] == "change"
    assert sorted(result["changes"]) == [
        f"timer_default_s: 3600 → {shown}",
        f'wiring.CH1: "{OLD_CH1}" → "nothing"',
    ]
    assert path.read_bytes() == original.replace(
        b"timer_default_s = 3600\n", line, 1
    ).replace(f'CH1 = "{OLD_CH1}"'.encode(), b'CH1 = "nothing"')


@pytest.mark.anyio
async def test_before_compares_loaded_values(tmp_path):
    """``before`` is compared with the entry as it loads, on a change and on a
    removal. A hand-written entry that ``after`` would refuse still matches: spaces
    in a serial number, wiring over two lines."""
    body = example_path(tmp_path).read_text()
    for was, now in (
        ("CH1 = { volts = 5.5,", "CH1 = { volts = 5.0,"),
        ('usb_serial = "1234567"          #', 'usb_serial = " 1234567 "  #'),
        ('CH2 = "nothing"\nCH3 = "nothing"\n', 'CH2 = """two\nlines"""\n'),
    ):
        assert body.count(was) == 1, was
        body = body.replace(was, now)
    path = example_path(tmp_path)
    path.write_text(body)
    async with served(path) as (app, client):
        await settle(app)
        stale = {"timer_default_s": 1200}
        refused = await edit(
            client, "supply", before=stale, after={"timer_default_s": 1}
        )
        assert refused.is_error and "3600" in text(refused)
        whole = await table(client, "supply")
        wrong = copy.deepcopy(whole)
        wrong["limits"]["CH1"]["volts"] = 4.9
        refused = await edit(client, "supply", before=wrong)
        assert refused.is_error
        assert "limits.CH1.volts" in text(refused) and "5.0" in text(refused)
        assert path.read_text() == body
        assert bench_edits(app) == [] and app.waiting_for_restart == []

        result = edited(
            await edit(
                client,
                "supply",
                before={"wiring": {"CH2": "two\nlines", "CH3": None}},
                after={"wiring": {"CH2": "nothing", "CH3": "a 1 kΩ resistor"}},
            )
        )
        assert 'wiring.CH3: (absent) → "a 1 kΩ resistor"' in result["changes"]
        whole = await table(client, "supply")
        whole["limits"]["CH1"]["volts"] = 5
        result = edited(await edit(client, "supply", before=whole))
    assert result["action"] == "remove"
    assert "supply" not in load_bench(path).units


@pytest.mark.anyio
async def test_change_refuses_limits_serials_and_driver(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        # The whole table, as a change that could be written would give it.
        limits = (await table(client, "supply"))["limits"]
        lower, higher = (
            {**limits, "CH1": {**limits["CH1"], "volts": volts}} for volts in (5, 6)
        )
        assert limits["CH1"]["volts"] == 5.5
        cases = [
            ({"limits": limits}, {"limits": lower}, LIMITS_REFUSAL),
            ({"limits": limits}, {"limits": higher}, LIMITS_REFUSAL),
            ({"usb_serial": "1234567"}, {"usb_serial": "7654321"}, SERIALS_REFUSAL),
            (
                {"instrument_serial": "1234567"},
                {"instrument_serial": "7654321"},
                IDENTIFIED,
            ),
            ({"driver": "keithley2230"}, {"driver": "tek_mso2000"}, SERIALS_REFUSAL),
        ]
        # Each is refused beside a change that is allowed too.
        old, new = ({"wiring": {"CH1": ch1}} for ch1 in (OLD_CH1, "nothing"))
        cases += [(before | old, after | new, says) for before, after, says in cases]
        for before, after, refusal in cases:
            result = await edit(client, "supply", before=before, after=after)
            assert result.is_error and path.read_bytes() == original, after
            assert text(result) == refusal, after
        assert bench_edits(app) == []
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_add_refuses_a_taken_usb_serial(tmp_path):
    path = example_path(tmp_path)
    body = path.read_text()
    # The scope's USB serial, written with a space before it.
    assert body.count('usb_serial = "1234567"\n') == 1
    path.write_text(
        body.replace('usb_serial = "1234567"\n', 'usb_serial = " 7654321"\n')
    )
    original = path.read_bytes()
    async with served(path) as (app, client):
        for serial, named in (
            ("1234567", "supply"),
            ("7654321", "scope"),
            (" 1234567", "usb_serial"),
        ):
            result = await edit(
                client, "supply2", after={**SUPPLY2, "usb_serial": serial}
            )
            assert result.is_error, serial
            assert named in text(result), text(result)
        assert bench_edits(app) == []
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_add_that_fails_the_check(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    limits = {**LIMITS_2220, "CH1": {"volts": 31.0, "amps": 1.0}}
    async with served(path) as (app, client):
        result = await edit(client, "supply2", after={**SUPPLY2, "limits": limits})
        assert result.is_error
        assert "beamfindd --check" in text(result)
        assert "units.supply2.limits.CH1.volts" in text(result)
        assert bench_edits(app) == []
        assert app.waiting_for_restart == []
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_edit_needs_the_prompt_route(tmp_path):
    from beamfind.setup_tools import EditArgs

    path = example_path(tmp_path)
    original = path.read_bytes()
    arguments = {"instrument": "supply2", "after": SUPPLY2, "reason": REASON}
    app = from_file(path)
    session = new_session()

    async def no_progress(progress, total, message) -> None:
        pass

    async with running(app, session), connected(app, "legacy", session) as client:
        spec = app.registry.get("bench_file_edit")
        assert spec.marked
        assert spec.effect is Effect.ENERGIZE
        assert spec.unit is None
        for route in ("none", "arming"):
            call = CallContext(
                session=session,
                app=app,
                authority=Authority(session.token, session.label, route),
                report_progress=no_progress,
            )
            with pytest.raises(ToolError, match="an arming grant never covers it"):
                await spec.handler(call, EditArgs.model_validate(arguments))
                pytest.fail(f"it ran by the {route!r} route")
        armed = await client.call_tool(
            "bench_armed_call", {"tool": "bench_file_edit", "arguments": arguments}
        )
        assert armed.is_error
        assert "bench_file_edit cannot run under an arming grant" in text(armed)
        assert bench_edits(app) == []
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_remove_needs_outputs_read_off(tmp_path):
    path = write_bench(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        await turn_on_ch1(client)
        lit = await edit(client, "supply", before=whole)
        assert lit.is_error
        assert "CH1 reads on" in text(lit)
        off = await client.call_tool("supply_output_off")
        assert not off.is_error, text(off)
        await settle(app)  # its timer goes back behind the stop
        app.sims["supply"].garble_next("OUTPUT?")
        unreadable = await edit(client, "supply", before=whole)
        assert unreadable.is_error
        assert "CH1 reads unknown" in text(unreadable)
        assert bench_edits(app) == []
        assert app.retiring == set()
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_remove_reads_the_mode_and_master_again(tmp_path):
    """In series with the master off, CH2 has no state of its own. A panel change
    while the removal measures (out of series, master on, CH2 alone live below
    0.1 V) leaves it unknown, never off."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        sim = app.sims["supply"]
        sim.panel_set("CH1", volts=0.05)
        sim.panel_combine("SERIES")
        mark = len(sim.received)
        held = sim.hold_next("MEASURE:VOLTAGE? ALL")
        removing = asyncio.create_task(edit(client, "supply", before=whole))
        try:
            await wait_for(lambda: "MEASURE:VOLTAGE? ALL" in sim.received[mark:])
            sim.panel_combine("NONE")
            sim.panel_enable("CH1", False)
            sim.panel_enable("CH3", False)
            sim.panel_press_output()
            assert sim.live() == {"CH2"}
        finally:
            held.set()
        refused = await removing
        assert refused.is_error
        assert "CH2 reads unknown" in text(refused)
        assert bench_edits(app) == []
        assert app.retiring == set()
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_remove_needs_a_mode_it_recognizes(tmp_path):
    """Two identical garbled mode replies aren't the same mode. In TRACK with the
    master on and every channel disabled, leaving TRACK while the removal measures
    enables CH2 below 0.1 V; the removal is refused naming it."""
    path = write_bench(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        sim = app.sims["supply"]
        sim.panel_set("CH1", volts=0.05)
        sim.panel_combine("TRACK")
        for name in ("CH1", "CH2", "CH3"):
            sim.panel_enable(name, False)
        sim.panel_press_output()
        assert sim.master and sim.live() == set()
        sim.garble_next("INSTRUMENT:COMBINE?")
        sim.garble_next("INSTRUMENT:COMBINE?")
        mark = len(sim.received)
        held = sim.hold_next("MEASURE:VOLTAGE? ALL")
        removing = asyncio.create_task(edit(client, "supply", before=whole))
        try:
            await wait_for(lambda: "MEASURE:VOLTAGE? ALL" in sim.received[mark:])
            sim.panel_combine("NONE")
            assert sim.live() == {"CH2"}
        finally:
            held.set()
        refused = await removing
        assert refused.is_error
        assert "CH2 reads unknown" in text(refused)
        assert bench_edits(app) == []
        assert app.retiring == set()
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_an_interrupted_removal_leaves_no_output_off(tmp_path, monkeypatch):
    """The master goes on while the removal measures CH1 at 0.05 V; the
    confirmation reads it, then the sequence's deadline passes. The stored
    snapshot keeps none of the measurement's off verdicts."""
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        sim = app.sims["supply"]
        sim.panel_set("CH1", volts=0.05)
        mark = len(sim.received)
        query = SequenceContext.query
        late_once = []

        def late(ctx, entry, args=None, **options):
            reply = query(ctx, entry, args, **options)
            measured = "MEASURE:CURRENT? ALL" in sim.received[mark:]
            if entry == "output.state" and measured and not late_once:
                late_once.append(entry)
                app.sleep(EDIT_DEADLINE_S + 1)  # past the removal's deadline
            return reply

        monkeypatch.setattr(SequenceContext, "query", late)
        held = sim.hold_next("MEASURE:VOLTAGE? ALL")
        removing = asyncio.create_task(edit(client, "supply", before=whole))
        try:
            await wait_for(lambda: "MEASURE:VOLTAGE? ALL" in sim.received[mark:])
            sim.panel_enable("CH1", True)
            sim.panel_press_output()
            assert "CH1" in sim.live()
        finally:
            held.set()
        refused = await removing
        assert refused.is_error
        assert "deadline" in text(refused)
        assert bench_edits(app) == []
        monkeypatch.undo()
        stored = app.workers["supply"].state.snapshot["channels"]
        assert "off" not in {channel["live"] for channel in stored.values()}, stored
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)


OLD_DROP_IN = '''\
from beamfind.instruments.base import Driver
from beamfind.instruments.keithley2230 import Keithley2230


class Old2230(Keithley2230):
    """A drop-in written before outputs_not_off, so with the base's."""

    model = "old2230"
    outputs_not_off = Driver.outputs_not_off
'''


def old_drop_in_bench(tmp_path):
    path = write_bench(
        tmp_path,
        EXAMPLE.read_text().replace('driver = "keithley2230"', 'driver = "old2230"'),
    )
    folder = path.parent / "instruments"
    folder.mkdir()
    (folder / "old2230.py").write_text(OLD_DROP_IN)
    return path


@pytest.mark.anyio
async def test_one_whose_driver_cant_read_outputs_off_goes_with_the_words(tmp_path):
    path = old_drop_in_bench(tmp_path)
    async with served(path) as (app, client):
        await settle(app)
        assert type(app.drivers["supply"]).model == "old2230"
        whole = await table(client, "supply")
        refused = await edit(client, "supply", before=whole)
        assert refused.is_error
        assert "driver can't read its outputs off" in text(refused)
        assert bench_edits(app) == []
        words = text(refused).partition("word for word: ")[2]
        gone = {"without_reading_outputs": words}
        edited(await edit(client, "supply", before=whole, **gone))


@pytest.mark.anyio
async def test_removed_unit_only_reads_and_turns_off(tmp_path):
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        # Every switch reads off, so voltage left on an output doesn't stop it.
        app.sims["supply"].leave_voltage("CH1", 3.7)
        edited(await edit(client, "supply", before=whole))
        assert app.retiring == {"supply"}
        status = edited(await client.call_tool("bench_status"))
        assert status["units"] and "not_set_up" not in status  # it still runs
        configured = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
        )
        assert not configured.is_error, text(configured)
        on = await client.call_tool("supply_output_on", ON_ARGS)
        assert on.is_error
        assert REMOVED in text(on)
        assert app.sims["supply"].live() == set()
        for name in ("supply_output_off", "supply_status", "bench_safe"):
            result = await client.call_tool(name)
            assert not result.is_error, (name, text(result))


@pytest.mark.anyio
async def test_limits_tools_refuse_while_an_edit_waits(tmp_path):
    path = example_path(tmp_path)
    async with served(path) as (_app, client):
        edited(
            await edit(
                client,
                "supply",
                before={"timer_default_s": 3600},
                after={"timer_default_s": 600},
            )
        )
        written = path.read_bytes()
        lowered = await client.call_tool(
            "supply_limits_lower", {"limits": {"CH1": {"volts": 5}}}
        )
        assert lowered.is_error
        assert EDIT_WAITING in text(lowered)
    assert path.read_bytes() == written


@pytest.mark.anyio
async def test_two_edits_before_one_restart(tmp_path):
    path = example_path(tmp_path)
    async with served(path) as (app, client):
        first = edited(await edit(client, "supply2", after=SUPPLY2))
        second = edited(
            await edit(
                client,
                "supply2",
                before={"timer_default_s": None},
                after={"timer_default_s": 600},
            )
        )
        assert second["changes"] == ["timer_default_s: (absent) → 600"]
        assert app.waiting_for_restart == [
            f"supply2 added (op {first['op_id']})",
            f"supply2 changed (op {second['op_id']})",
        ]
        assert second["waiting_for_restart"] == app.waiting_for_restart
        assert [op["status"] for op in bench_edits(app)] == ["done", "done"]
    assert load_bench(path).units["supply2"].timer_default_s == 600


@pytest.mark.anyio
async def test_stalled_edit_never_holds_up_a_turn_off(tmp_path, monkeypatch):
    path = write_bench(tmp_path)
    app = from_file(path)
    session = new_session()
    held, release = threading.Event(), threading.Event()
    write_beside = benchfile._write_beside

    def stall_the_new_file(target, data, *, mode=None, sync=False):
        # Only the commit's write of the new bench file gives a mode.
        if mode is not None and not held.is_set():
            held.set()
            if not release.wait(2 * WAIT_S):
                raise TimeoutError("the edit's write was never released")
        return write_beside(target, data, mode=mode, sync=sync)

    async with running(app, session), connected(app, "legacy", session) as client:
        await turn_on_ch1(client)
        sim = app.sims["supply"]
        assert sim.live() == {"CH1"}
        worker = app.workers["supply"]
        monkeypatch.setattr(benchfile, "_write_beside", stall_the_new_file)
        adding = asyncio.create_task(edit(client, "supply2", after=SUPPLY2))
        try:
            await wait_for(held.is_set)
            lowering = asyncio.create_task(
                client.call_tool(
                    "supply_limits_lower", {"limits": {"CH1": {"volts": 6}}}
                )
            )
            await wait_for(
                lambda: lowering.done() or worker.state.busy == "supply_limits_lower"
            )
            safe = await asyncio.wait_for(client.call_tool("bench_safe"), WAIT_S)
            assert not safe.is_error, text(safe)
            assert sim.live() == set()
            assert not adding.done(), "the edit wasn't stalled while bench_safe ran"
        finally:
            release.set()
        added = await adding
        assert not added.is_error, text(added)
        lowered = await lowering
        assert lowered.is_error


def test_a_removal_never_takes_the_writer_from_a_change_inside(tmp_path):
    """A removal on a worker never waits, and never takes the writer from a change
    already inside bench_access on another worker, which would then wait on the
    writer's lock for the removal's disk work."""
    app = from_file(example_path(tmp_path))
    with (
        app.bench_access(),
        pytest.raises(ToolError, match="try again"),
        app.bench_edit(on_worker=True),
    ):
        pytest.fail("the removal took the writer from a change inside")
    with app.bench_edit(on_worker=True):
        pass


# bench_restart


@pytest.mark.anyio
async def test_restart_refused_when_not_activated(tmp_path):
    async with served(write_bench(tmp_path)) as (app, client):
        assert app.restart is None
        refused = await client.call_tool("bench_restart")
        assert refused.is_error
        assert text(refused) == NOT_ACTIVATED
        assert not app.draining


@pytest.mark.anyio
@pytest.mark.parametrize(
    "busy",
    ["lease", "its own lease", "grant", "its own grant", "output", "quarantined"],
)
async def test_restart_refused_while_busy(tmp_path, busy):
    app = from_file(write_bench(tmp_path))
    if busy == "output":
        sim = app.sims["supply"]
        sim.panel_enable("CH1", True)
        sim.panel_press_output()
    me, other = new_session(), new_session("session B")
    results: dict = {}
    async with (
        restartable(app, me, other) as stop,
        connected(app, "legacy", me) as client,
        connected(app, "legacy", other) as theirs,
    ):
        if busy == "lease":
            await call_as(other, theirs, "bench_reserve", RESERVE, results, "busy")
            reason = f"supply: held by {RESERVE['label']} ({other.public_id})"
        elif busy == "its own lease":
            await call_as(me, client, "bench_reserve", RESERVE, results, "busy")
            reason = f"supply: held by {RESERVE['label']} ({me.public_id})"
        elif busy == "grant":
            await call_as(other, theirs, "bench_arm", ARM, results, "busy")
            reason = f"for {ARM['label']} ({other.public_id})"
        elif busy == "its own grant":
            await call_as(me, client, "bench_arm", ARM, results, "busy")
            reason = f"for {ARM['label']} ({me.public_id})"
        elif busy == "quarantined":
            await quarantine(app, client)
            reason = "supply: health quarantined"
        else:
            app.workers["supply"].state.begin(["CH1"], time.time())
            reason = "supply: CH1 was on already when Beamfind changed it live at"
        if "busy" in results:
            assert not results["busy"].is_error, text(results["busy"])
        await call_as(me, client, "bench_restart", {}, results, "restart")
        refused = results["restart"]
        assert refused.is_error
        assert text(refused).startswith("Beamfind can't restart now: ")
        assert reason in text(refused)
        assert ("bench_release" in text(refused)) == busy.startswith("its own")
        assert ("end_approval" in text(refused)) == (busy == "its own grant")
        stays_up(app, stop)


@pytest.mark.anyio
async def test_restart_refused_after_a_hand_edit(tmp_path):
    path = write_bench(tmp_path)
    body = path.read_text()
    app = from_file(path)
    me = new_session()
    async with restartable(app, me) as stop, connected(app, "legacy", me) as client:
        path.write_text(body.replace("timer_default_s = 3600", "timer_default_s = 600"))
        refused = await client.call_tool("bench_restart")
        assert refused.is_error
        assert "changed on disk" in text(refused)
        assert "beamfind restart on the lab machine" in text(refused)
        assert "fails the check" not in text(refused)
        status = await client.call_tool("bench_status")
        assert not status.is_error, text(status)
        assert body.count("CH1 = { volts = 12.0,") == 1
        path.write_text(body.replace("CH1 = { volts = 12.0,", "CH1 = { volts = 31.0,"))
        refused = await client.call_tool("bench_restart")
        assert refused.is_error
        assert "beamfind restart on the lab machine" in text(refused)
        assert "fails the check" in text(refused)
        assert "units.supply.limits.CH1.volts" in text(refused)
        status = await client.call_tool("bench_status")
        assert not status.is_error, text(status)
        stays_up(app, stop)


@pytest.mark.anyio
async def test_a_removal_reads_no_file_before_every_output_reads_off(
    tmp_path, monkeypatch
):
    """With CH1 on and every read of the bench file stalled, a removal is refused
    at the off check without reading the file, so bench_safe turns CH1 off while a
    bench_file_read still waits on the disk."""
    path = write_bench(tmp_path)
    app = from_file(path)
    session = new_session()
    reads: list[str] = []
    release = threading.Event()
    read = benchfile._read

    def stall_every_read(target):
        reads.append(threading.current_thread().name)
        if not release.wait(2 * WAIT_S):
            raise TimeoutError("the bench file read was never released")
        return read(target)

    async with running(app, session), connected(app, "legacy", session) as client:
        await turn_on_ch1(client)
        sim = app.sims["supply"]
        assert sim.live() == {"CH1"}
        whole = await table(client, "supply")
        monkeypatch.setattr(benchfile, "_read", stall_every_read)
        reading = asyncio.create_task(client.call_tool("bench_file_read"))
        try:
            await wait_for(lambda: len(reads) == 1)
            removing = asyncio.create_task(edit(client, "supply", before=whole))
            await wait_for(lambda: removing.done() or len(reads) > 1)
            assert len(reads) == 1, "the removal read the bench file"
            refused = await removing
            assert refused.is_error
            assert "must confirm every switchable output is off" in text(refused)
            assert "CH1" in text(refused)
            safe = await asyncio.wait_for(client.call_tool("bench_safe"), WAIT_S)
            assert not safe.is_error, text(safe)
            assert sim.live() == set()
            assert not reading.done(), "the bench_file_read wasn't stalled"
        finally:
            release.set()
        assert not (await reading).is_error
        assert bench_edits(app) == []


@pytest.mark.anyio
async def test_an_emptied_limits_record_brings_back_no_old_limits(tmp_path):
    """Removing both instruments empties the limits record. Adding the supply back
    with CH1 at 6 V, then adding and removing the scope, brings back none of the
    old limits, so the next start on the edited file raises no notice."""
    path = example_path(tmp_path)
    first = from_file(path)
    session = new_session()
    async with running(first, session), connected(first, "legacy", session) as client:
        await settle(first)
        supply = await table(client, "supply")
        scope = await table(client, "scope")
        edited(await edit(client, "supply", before=supply))
        edited(await edit(client, "scope", before=scope))
        again = copy.deepcopy(supply)
        assert again["limits"]["CH1"]["volts"] == 5.5
        again["limits"]["CH1"]["volts"] = 6.0
        edited(await edit(client, "supply", after=again))
        scope2 = {
            **{name: value for name, value in scope.items() if value != {}},
            "usb_serial": "7654321",
        }
        edited(await edit(client, "scope", after=scope2))
        edited(await edit(client, "scope", before=await table(client, "scope")))
    second = from_file(path)
    async with running(second):
        assert second.hand_raised == {}


# Serial units: a meter on a USB-serial cable (tests/instruments/test_base.py's
# SerialMeter, as a drop-in driver)

CABLE_REFUSAL = "to change an instrument's USB-serial cable, remove it and add it again"
METER = {
    **{name: value for name, value in SERIAL_UNIT.items() if name != "name"},
    "wiring_date": "2026-12-20",
}
del METER["limits"]  # a unit without outputs has none


def drop_in_meter(path) -> None:
    """The serial driver as a drop-in beside the bench file ``path``."""
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir(exist_ok=True)
    (folder / "serialmeter.py").write_text(SERIAL_DROP_IN)


@pytest.mark.anyio
async def test_bench_scan_tells_instruments_apart(tmp_path, monkeypatch):
    """A configured supply under its own driver, a new one whose maker can't be
    read, a device no driver knows, and a meter that isn't the model its entry
    says."""
    path = old_drop_in_bench(tmp_path)
    meter = SERIAL_UNIT_TABLE.replace("serialmeter", "dmm4020")
    path.write_text(path.read_text() + meter)
    bus = FakeTtys(tmp_path / "sys")
    bus.add(0, "3-2.1", serial="1234567")
    bus.set_attribute("3-2.1", "manufacturer", "Keithley")
    bus.add(1, "3-2.2", serial="7654321")
    (bus.bus_devices / "3-2.2" / "manufacturer").write_bytes(b"\xff")
    bus.add(2, "3-2.3", vid="ffff", serial=None, product=None)
    bus.add_cable("ttyUSB0", "3-2.4")
    bus.set_attribute("3-2.4", "product", "FT232R USB UART")
    monkeypatch.setattr(setup_tools, "DEV_ROOT", bus.dev)

    result = await scan(path, bus, meter_model="8808A")
    ours, new, unknown = result["devices"]
    assert (ours["unit"], ours["driver"]) == ("supply", "old2230")
    assert (ours["node"], ours["usb_path"]) == ("/dev/usbtmc0", "3-2.1")
    assert ours["manufacturer"] == "Keithley" and "2230-30-1" in ours["models"]
    assert (new["unit"], new["usb_serial"], new["manufacturer"]) == (
        *(None, "7654321"),
        "",
    )
    assert "2230-30-1" in new["models"]
    assert any(new["node"] in n and "manufacturer" in n for n in result["notes"])
    assert (unknown["unit"], unknown["driver"], unknown["models"]) == (None, None, [])
    [cable] = result["serial_ports"]
    assert cable["unit"] == "meter"
    assert 'use driver = "fluke8808a"' in cable["notes"][0]
    assert (cable["manufacturer"], cable["product"]) == ("", "FT232R USB UART")
    supported = {row["driver"]: row for row in ways(result)}
    assert "old2230" in supported  # a drop-in counts
    assert supported["fluke45"]["connects_by"] == "serial cable"
    assert supported["fluke45"]["models"] == ["FLUKE 45"]
    assert supported["dmm4020"]["models"] == ["TEKTRONIX DMM4020"]  # as entries name it
    assert "Ctrl-C" in supported["dmm4020"]["sends"]
    assert "OWON OEL1520" in supported["owon_oel"]["models"]
    said = result["tried"]
    assert (said["keithley197"], said["tek_tds"]) == (
        {"Keithley": "197"},
        {"TEKTRONIX": "TDS 784C (on v5.0e)"},
    )
    assert "MSO2024B" in said["tek_mso2000"]["TEKTRONIX"] and "hp3457a" not in said
    assert not any("OEL85" in model for model in supported["owon_oel"]["models"])


@pytest.mark.anyio
async def test_the_whole_scan_fits_into_what_claude_sees_of_it(tmp_path):
    """Claude Code cuts an answer off after 50,000 characters, and with it the words that
    bench_identify_port and bench_identify_network need. The instruments come on top."""
    sysfs = FakeSysfs(tmp_path / "sys")
    result = await scan(write_bench(tmp_path, "[units]\n"), sysfs)
    assert len(json.dumps(result)) < 40_000


@pytest.mark.anyio
async def test_bench_scan_knows_a_new_users_first_instrument(tmp_path):
    bus = FakeSysfs(tmp_path / "sys")
    bus.add(0, "3-2.1")
    result = await scan(write_bench(tmp_path, "[units]\n"), bus)
    (device,) = result["devices"]
    assert device["driver"] == "keithley2230" and device["unit"] is None


@pytest.mark.anyio
async def test_bench_scan_with_only_a_cable_with_no_serial(tmp_path, monkeypatch):
    """A cable isn't a USB instrument, so the scan still says that none were found.
    It names the port to use and only the drivers that take one."""
    bus = FakeTtys(tmp_path / "sys")
    bus.add_cable("ttyUSB0", "1-6.6", "0403", "6001", serial=None)
    monkeypatch.setattr(setup_tools, "DEV_ROOT", bus.dev)
    result = await scan(write_bench(tmp_path), bus)
    assert result["devices"] == []
    assert "No USB instruments were found." in result["notes"][0]
    [port] = result["serial_ports"]
    assert (port["usb_path"], port["usb_serial"]) == ("1-6.6", None)
    notes = " ".join(port["notes"])
    assert (
        "`usb_port` with `bk_8500`, `fluke8846a`, `hp34401a`, `hp_e3631a`, `itech_it8500`,"
        " `keithley2000`, `korad_ka`, `owon_oel`, `owon_spe`"
        in notes
        and "fluke45" not in notes
    )
    assert "usually" not in notes  # an FTDI cable could go to anything
    assert "can't tell who may open it" in notes  # the port has no node here
    summary = setup_tools.ScanResult.model_validate(result).summary()
    assert summary.startswith("Found 0 USB instruments. Found 1 USB-serial port.")


@pytest.mark.anyio
async def test_bench_scan_never_opens_a_serial_port(tmp_path, monkeypatch):
    bus = FakeTtys(tmp_path / "sys")
    bus.add_cable("ttyUSB0", "3-2.4")  # the meter's cable
    bus.dev.mkdir()
    node = bus.dev / "ttyUSB0"
    node.touch()
    monkeypatch.setattr(setup_tools, "DEV_ROOT", bus.dev)
    path = write_bench(tmp_path, SERIAL_UNIT_TABLE)
    drop_in_meter(path)
    # Not with pyserial, not through the transport and not as a file.
    opened = []

    def watched(real):
        def watch(file, *args, **kwargs):
            opened.append(str(file))
            return real(file, *args, **kwargs)

        return watch

    monkeypatch.setattr(io, "open", watched(io.open))
    monkeypatch.setattr(builtins, "open", watched(builtins.open))
    monkeypatch.setattr(os, "open", watched(os.open))

    def refused(*args, **kwargs):
        raise AssertionError("bench_scan opened a serial port")

    monkeypatch.setattr(serial_transport, "open_serial_port", refused)

    result = await scan(path, bus)
    [cable] = result["serial_ports"]
    assert (cable["node"], cable["unit"]) == (str(node), "meter")
    assert (cable["usb_path"], cable["usb_serial"]) == ("3-2.4", "A1B2C3D4")
    assert cable["group"] == grp.getgrgid(os.stat(node).st_gid).gr_name
    assert "bench_scan sends it nothing" in cable["notes"][0]
    assert opened and not [name for name in opened if name.startswith(str(bus.dev))]


@pytest.mark.anyio
async def test_a_serial_instrument_is_added_changed_and_removed(tmp_path):
    """Another instrument can still be edited while the new one waits for a
    restart, and the rest of the file is kept byte for byte."""
    path = example_path(tmp_path)
    drop_in_meter(path)
    original = path.read_bytes()
    async with served(path) as (_, client):
        added = edited(await edit(client, "meter", after=METER))
        assert "baud: (absent) → 9600" in added["changes"]
        assert path.read_bytes().startswith(original)
        assert load_bench(path).units["meter"].usb_serial == "A1B2C3D4"

        old, new = "AFG output", "AFG CH1 output"
        for before, after in (
            ({"CH1": old}, {"CH1": new}),
            ({"CH1": new}, {"CH1": old}),
        ):
            edited(
                await edit(
                    client, "scope", before={"wiring": before}, after={"wiring": after}
                )
            )
        # Its cable changes only as serials do. Its line settings change in place.
        for key, was, now in (
            ("usb_vid", "0403", "10c4"),
            ("usb_pid", "6001", "6015"),
        ):
            refused = await edit(client, "meter", before={key: was}, after={key: now})
            assert refused.is_error and text(refused) == CABLE_REFUSAL, key
        changed = edited(
            await edit(client, "meter", before={"baud": 9600}, after={"baud": 19200})
        )
        assert changed["changes"] == ["baud: 9600 → 19200"]

        # Removing it compares every field it has, its line settings included.
        shown = await table(client, "meter")
        assert shown["baud"] == 19200
        partial = {name: value for name, value in shown.items() if name != "baud"}
        refused = await edit(client, "meter", before=partial)
        assert refused.is_error and "baud is missing" in text(refused)
        edited(await edit(client, "meter", before=shown))
    assert "meter" not in load_bench(path).units
    assert path.read_bytes().rstrip() == original.rstrip()
