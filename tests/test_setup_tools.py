"""Setup tools through the in-memory MCP client."""

import asyncio
import builtins
import copy
import grp
import io
import os
import threading
from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import benchfile, daemon, setup_tools
from beamfind.app import App
from beamfind.config import OPTIONAL_FIELDS, load_bench
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolError
from beamfind.setup_tools import EDIT_DEADLINE_S, BenchFileView
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports import serial as serial_transport
from beamfind.workers import Authority, Health, SequenceContext
from tests.conftest import LIMITS_2220, WIRING_2220, FakeClock, FakeSysfs
from tests.instruments.test_base import SERIAL_DROP_IN, SERIAL_UNIT, SERIAL_UNIT_TABLE
from tests.test_app_swap import EXAMPLE, from_file, write_bench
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
    "to change an instrument's serials or driver, remove it and add it again"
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
ON_ARGS = {
    "channels": ["CH1"],
    "expect": {"CH1": {"volts": 5.0, "amps": 0.2}},
    "timer_s": 600,
}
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


async def edit(client, unit, *, before=None, after=None, reason=REASON):
    arguments = {"instrument": unit, "reason": reason}
    if before is not None:
        arguments["before"] = before
    if after is not None:
        arguments["after"] = after
    return await client.call_tool("bench_file_edit", arguments)


def edited(result) -> dict:
    assert not result.is_error, text(result)
    return result.structured_content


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
async def test_bench_scan_lists_usbtmc_devices(tmp_path):
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1", serial="1234567")
    sysfs.set_attribute("3-2.1", "manufacturer", "Keithley")
    sysfs.add(1, "3-2.2", serial="7654321")
    sysfs.add(2, "3-2.3", vid="ffff", serial=None, product=None)

    result = await scan(write_bench(tmp_path), sysfs)
    first, second, third = result["devices"]
    assert first["unit"] == "supply"
    assert first["node"] == "/dev/usbtmc0" and first["usb_path"] == "3-2.1"
    assert (first["vid"], first["pid"], first["usb_serial"]) == (
        "05e6",
        "2230",
        "1234567",
    )
    assert first["manufacturer"] == "Keithley" and first["product"] == "2230-30-1"
    assert first["models"] == ["2230-30-1", "2230G-30-1", "2230J-30-1", "2230GJ-30-1"]
    assert second["driver"] == "keithley2230" and second["unit"] is None
    assert second["usb_serial"] == "7654321"
    assert third["driver"] is None and third["models"] == []
    assert third["usb_serial"] == third["product"] == ""


@pytest.mark.anyio
async def test_bench_scan_keeps_both_instruments_when_a_manufacturer_is_unreadable(
    tmp_path,
):
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1", serial="1234567")
    (sysfs.bus_devices / "3-2.1" / "manufacturer").write_bytes(b"\xff")
    sysfs.add(1, "3-2.2", serial="7654321")
    sysfs.set_attribute("3-2.2", "manufacturer", "Keithley")

    result = await scan(write_bench(tmp_path), sysfs)
    first, second = result["devices"]
    assert first["manufacturer"] == ""
    assert second["manufacturer"] == "Keithley"
    assert any(
        first["node"] in note and "manufacturer" in note for note in result["notes"]
    )


@pytest.mark.anyio
async def test_bench_scan_with_no_units(tmp_path):
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1")
    result = await scan(write_bench(tmp_path, "[units]\n"), sysfs)
    (device,) = result["devices"]
    assert device["driver"] == "keithley2230" and device["unit"] is None


NO_USBTMC = (
    "No USB instruments were found. Check that each instrument is on and plugged in"
    " by USB. If one is still missing, the lab machine's USB instrument driver"
    " (usbtmc) may not be loaded."
)


@pytest.mark.anyio
async def test_bench_scan_on_an_empty_bus(tmp_path, monkeypatch):
    result = await scan(write_bench(tmp_path), FakeSysfs(tmp_path / "sys"))
    assert result["devices"] == []
    assert result["notes"] == [NO_USBTMC]
    # A USB-serial cable alone says nothing about usbtmc: the note and the count of
    # USB instruments stay.
    sysfs = FakeTtys(tmp_path / "cable" / "sys")
    sysfs.add_cable("ttyUSB0", "3-2.4", serial="A1B2C3D4")
    monkeypatch.setattr(setup_tools, "DEV_ROOT", tmp_path / "dev")  # never /dev
    result = await scan(write_bench(tmp_path), sysfs)
    assert (result["devices"], len(result["serial_ports"])) == ([], 1)
    note = result["serial_ports"][0]["notes"][0]
    assert "`dmm4020` for a DMM4020" in note
    assert "`fluke8808a` for an 8808A" in note
    assert "If the meter reports `FLUKE, 45`, use `fluke45`" in note
    assert result["notes"] == [NO_USBTMC]
    summary = setup_tools.ScanResult.model_validate(result).summary()
    assert summary.startswith("Found 0 USB instruments. Found 1 USB-serial port.")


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
    async with served(path) as (app, client):
        read = await client.call_tool("bench_file_read")
        assert "shown" not in read.structured_content
        supply = {"driver": SUPPLY2["driver"], "limits": LIMITS_2220}
        preview = await client.call_tool("bench_file_read", {"proposed": supply})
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
        assert "mcp__beamfind__supply2_status" in result["allow_rules"]
        assert "mcp__beamfind__supply2_output_on" not in result["allow_rules"]


@pytest.mark.anyio
async def test_removing_an_instrument_added_since_start_up_offers_no_tools(tmp_path):
    path = example_path(tmp_path)
    async with served(path) as (_app, client):
        edited(await edit(client, "supply2", after=SUPPLY2))
        before = await table(client, "supply2")
        result = edited(await edit(client, "supply2", before=before))
    assert result["action"] == "remove"
    assert "never loaded" in result["next"]
    assert "status" not in result["next"]
    assert "outputs off" not in result["next"]


@pytest.mark.anyio
async def test_change_names_old_and_new(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    async with served(path) as (_app, client):
        result = edited(
            await edit(
                client,
                "supply",
                before={"timer_default_s": 3600, "wiring": {"CH1": OLD_CH1}},
                after={"timer_default_s": 600, "wiring": {"CH1": "nothing"}},
            )
        )
    assert result["action"] == "change"
    assert sorted(result["changes"]) == [
        "timer_default_s: 3600 → 600",
        f'wiring.CH1: "{OLD_CH1}" → "nothing"',
    ]
    assert path.read_bytes() == original.replace(
        b"timer_default_s = 3600", b"timer_default_s = 600"
    ).replace(f'CH1 = "{OLD_CH1}"'.encode(), b'CH1 = "nothing"')


@pytest.mark.anyio
async def test_change_adds_a_missing_wiring_key(tmp_path):
    path = example_path(tmp_path)
    body = path.read_text()
    assert body.count('CH2 = "nothing"\nCH3 = "nothing"\n') == 1
    path.write_text(
        body.replace('CH2 = "nothing"\nCH3 = "nothing"\n', 'CH2 = "nothing"\n')
    )
    assert "CH3" not in load_bench(path).units["supply"].wiring
    async with served(path) as (_app, client):
        result = edited(
            await edit(
                client,
                "supply",
                before={"wiring": {"CH3": None}},
                after={"wiring": {"CH3": "a 1 kΩ resistor"}},
            )
        )
    assert result["changes"] == ['wiring.CH3: (absent) → "a 1 kΩ resistor"']
    assert load_bench(path).units["supply"].wiring["CH3"] == "a 1 kΩ resistor"


@pytest.mark.anyio
async def test_before_compares_loaded_values(tmp_path):
    path = example_path(tmp_path)
    body = path.read_text()
    assert body.count("CH1 = { volts = 5.5,") == 1
    path.write_text(body.replace("CH1 = { volts = 5.5,", "CH1 = { volts = 5.0,"))
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        assert whole["limits"]["CH1"]["volts"] == 5.0
        assert whole["wiring_date"] == "2026-12-09"
        wrong = copy.deepcopy(whole)
        wrong["limits"]["CH1"]["volts"] = 4.9
        refused = await edit(client, "supply", before=wrong)
        assert refused.is_error
        assert "limits.CH1.volts" in text(refused)
        assert "5.0" in text(refused)
        assert path.read_bytes() == original
        whole["limits"]["CH1"]["volts"] = 5
        result = edited(await edit(client, "supply", before=whole))
    assert result["action"] == "remove"
    assert "supply" not in load_bench(path).units


@pytest.mark.anyio
async def test_before_mismatch_refuses_and_writes_nothing(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        journal = app.journal.operations()
        refused = await edit(
            client,
            "supply",
            before={"timer_default_s": 1200},
            after={"timer_default_s": 600},
        )
        assert refused.is_error
        assert "3600" in text(refused)
        assert app.journal.operations() == journal
        assert bench_edits(app) == []
        assert app.waiting_for_restart == []
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_change_refuses_limits_serials_and_driver(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        ch1 = (await table(client, "supply"))["limits"]["CH1"]
        cases = [
            (
                {"limits": {"CH1": ch1}},
                {"limits": {"CH1": {**ch1, "volts": 5}}},
                LIMITS_REFUSAL,
            ),
            ({"usb_serial": "1234567"}, {"usb_serial": "7654321"}, SERIALS_REFUSAL),
            (
                {"instrument_serial": "1234567"},
                {"instrument_serial": "7654321"},
                SERIALS_REFUSAL,
            ),
            ({"driver": "keithley2230"}, {"driver": "tek_mso2000"}, SERIALS_REFUSAL),
        ]
        for before, after, refusal in cases:
            result = await edit(client, "supply", before=before, after=after)
            assert result.is_error
            assert text(result) == refusal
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
        app.sims["supply"].garble_next("MEASURE:VOLTAGE? ALL")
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
async def test_bench_scan_prefers_the_configured_driver_for_shared_usb_ids(tmp_path):
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1", serial="1234567")
    result = await scan(old_drop_in_bench(tmp_path), sysfs)
    (device,) = result["devices"]
    assert (device["driver"], device["unit"]) == ("old2230", "supply")


@pytest.mark.anyio
async def test_remove_refuses_a_driver_that_cant_read_outputs_off(tmp_path):
    path = old_drop_in_bench(tmp_path)
    original = path.read_bytes()
    async with served(path) as (app, client):
        await settle(app)
        assert type(app.drivers["supply"]).model == "old2230"
        whole = await table(client, "supply")
        refused = await edit(client, "supply", before=whole)
        assert refused.is_error
        assert (
            "Beamfind can't confirm that all switchable outputs on supply are off"
            in text(refused)
        )
        assert "beamfind restart" in text(refused)
        assert bench_edits(app) == []
        assert app.retiring == set()
    assert path.read_bytes() == original


@pytest.mark.anyio
async def test_removed_unit_only_reads_and_turns_off(tmp_path):
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        edited(await edit(client, "supply", before=whole))
        assert app.retiring == {"supply"}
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
                before={"timer_default_s": 3600},
                after={"timer_default_s": 600},
            )
        )
        assert second["changes"] == ["timer_default_s: 3600 → 600"]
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
@pytest.mark.parametrize("busy", ["lease", "grant", "output"])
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
        elif busy == "grant":
            await call_as(other, theirs, "bench_arm", ARM, results, "busy")
            reason = f"for {ARM['label']} ({other.public_id})"
        else:
            reason = "supply: CH1 on"
        if "busy" in results:
            assert not results["busy"].is_error, text(results["busy"])
        await call_as(me, client, "bench_restart", {}, results, "restart")
        refused = results["restart"]
        assert refused.is_error
        assert text(refused).startswith("Beamfind can't restart now: ")
        assert reason in text(refused)
        assert "bench_release" not in text(refused)  # not this session's lease
        stays_up(app, stop)


@pytest.mark.anyio
async def test_restart_refused_while_caller_holds_a_unit(tmp_path):
    app = from_file(write_bench(tmp_path))
    me = new_session()
    async with restartable(app, me) as stop, connected(app, "legacy", me) as client:
        reserved = await client.call_tool("bench_reserve", RESERVE)
        assert not reserved.is_error, text(reserved)
        refused = await client.call_tool("bench_restart")
        assert refused.is_error
        assert f"supply: held by {RESERVE['label']} ({me.public_id})" in text(refused)
        assert (
            "next step: This session holds supply. Call bench_release, then"
            " try bench_restart again." in text(refused)
        )
        stays_up(app, stop)
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        restarted = await client.call_tool("bench_restart")
        assert not restarted.is_error, text(restarted)
        assert app.draining and stop.is_set()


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
async def test_restart_ignores_an_absent_scope(tmp_path):
    """An unplugged instrument with no outputs, the scope, doesn't keep the bench
    busy; an unplugged supply, whose outputs can't be read, does."""
    app = from_file(example_path(tmp_path))
    for name in ("supply", "scope"):
        app.sims[name].gone = True
    me = new_session()
    async with restartable(app, me) as stop, connected(app, "legacy", me) as client:
        for name in ("supply", "scope"):
            assert app.workers[name].state.health is Health.ABSENT
        refused = await client.call_tool("bench_restart")
        assert refused.is_error
        assert "supply: health absent" in text(refused)
        assert "scope:" not in text(refused)
        stays_up(app, stop)
        app.sims["supply"].gone = False
        status = await client.call_tool("supply_status")  # reads every output off
        assert not status.is_error, text(status)
        await settle(app)
        assert app.workers["scope"].state.health is Health.ABSENT
        restarted = await client.call_tool("bench_restart")
        assert not restarted.is_error, text(restarted)
        assert app.draining and stop.is_set()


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
async def test_before_takes_a_usb_serial_with_spaces_from_the_file(tmp_path):
    """The file's USB serial has spaces around it, which after refuses but the
    file may hold: bench_file_read's entry, copied into before, removes it."""
    path = write_bench(
        tmp_path,
        EXAMPLE.read_text().replace(
            'usb_serial = "1234567"', 'usb_serial = " 1234567 "'
        ),
    )
    async with served(path) as (app, client):
        await settle(app)
        whole = await table(client, "supply")
        assert whole["usb_serial"] == " 1234567 "
        edited(await edit(client, "supply", before=whole))
    assert "[units.supply]" not in path.read_text()


@pytest.mark.anyio
async def test_before_takes_wiring_over_two_lines_from_the_file(tmp_path):
    """The file's CH2 wiring spans two lines, which after refuses but the file may
    hold: it changes to one line with its text from bench_file_read in before."""
    path = write_bench(
        tmp_path,
        EXAMPLE.read_text().replace(
            'CH2 = "scope CH2, AC coupled, no load"',
            'CH2 = """scope CH2, AC coupled,\nno load"""',
        ),
    )
    async with served(path) as (app, client):
        await settle(app)
        old = (await table(client, "supply"))["wiring"]["CH2"]
        assert old == "scope CH2, AC coupled,\nno load"
        edited(
            await edit(
                client,
                "supply",
                before={"wiring": {"CH2": old}},
                after={"wiring": {"CH2": "scope CH2, AC coupled, no load"}},
            )
        )
    assert load_bench(path).units["supply"].wiring["CH2"] == (
        "scope CH2, AC coupled, no load"
    )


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
@pytest.mark.parametrize(
    ("model", "suggestion"),
    [("DMM4020", "dmm4020"), ("8808A", "fluke8808a"), ("45", "fluke45")],
)
async def test_bench_scan_uses_the_connected_meters_identity(
    tmp_path, monkeypatch, model, suggestion
):
    sysfs = FakeTtys(tmp_path / "sys")
    sysfs.add_cable("ttyUSB0", "3-2.4")
    monkeypatch.setattr(setup_tools, "DEV_ROOT", sysfs.dev)
    path = write_bench(tmp_path, SERIAL_UNIT_TABLE.replace("serialmeter", "dmm4020"))
    result = await scan(path, sysfs, meter_model=model)
    [cable] = result["serial_ports"]
    assert cable["unit"] == "meter"
    assert f'use driver = "{suggestion}"' in cable["notes"][0]


@pytest.mark.anyio
async def test_scan_lists_a_usb_serial_adapter_without_opening_it(
    tmp_path, monkeypatch
):
    sysfs = FakeTtys(tmp_path / "sys")
    sysfs.add(0, "3-2.1", serial="1234567")  # the supply, by USBTMC
    sysfs.set_attribute("3-2.1", "manufacturer", "Keithley")
    sysfs.add_cable("ttyUSB0", "3-2.4")  # the meter's FTDI cable
    sysfs.add_cable("ttyUSB1", "3-2.5", vid="1a86", pid="7523", serial=None)
    sysfs.dev.mkdir()
    node = sysfs.dev / "ttyUSB0"
    node.touch()  # ttyUSB1's node is left out: it can't be read
    monkeypatch.setattr(setup_tools, "DEV_ROOT", sysfs.dev)
    path = write_bench(tmp_path, EXAMPLE.read_text() + SERIAL_UNIT_TABLE)
    drop_in_meter(path)
    # Nothing opens a serial node: not pyserial, not the transport, not a file read.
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

    result = await scan(path, sysfs)
    [device] = result["devices"]
    assert (device["node"], device["unit"]) == ("/dev/usbtmc0", "supply")
    cable, no_serial = result["serial_ports"]
    assert cable == {
        "node": str(node),
        "usb_path": "3-2.4",
        "vid": "0403",
        "pid": "6001",
        "usb_serial": "A1B2C3D4",
        "group": grp.getgrgid(os.stat(node).st_gid).gr_name,
        "can_open": os.access(node, os.R_OK | os.W_OK),
        "unit": "meter",
        "notes": cable["notes"],
    }
    assert cable["notes"][0] == setup_tools.SERIAL_PORT_NOTE
    assert "bench_scan sends it nothing" in cable["notes"][0]
    assert "can't tell what's behind it" in cable["notes"][0]
    assert len(cable["notes"]) == (1 if cable["can_open"] else 2)
    assert (no_serial["node"], no_serial["usb_serial"]) == (
        str(sysfs.dev / "ttyUSB1"),
        None,
    )
    assert (no_serial["group"], no_serial["can_open"], no_serial["unit"]) == (
        None,
        None,
        None,
    )
    assert not any("can't open" in note for note in no_serial["notes"])
    assert setup_tools.NO_CABLE_SERIAL in no_serial["notes"]
    assert any("couldn't read" in note for note in no_serial["notes"])
    assert result["notes"] == []
    assert not [name for name in opened if name.startswith(str(sysfs.dev))]


@pytest.mark.anyio
async def test_bench_file_edit_adds_a_serial_unit(tmp_path):
    path = example_path(tmp_path)
    drop_in_meter(path)
    original = path.read_bytes()
    async with served(path) as (_, client):
        added = edited(await edit(client, "meter", after=METER))
        assert added["changes"] == [
            'driver: (absent) → "serialmeter"',
            'usb_vid: (absent) → "0403"',
            'usb_pid: (absent) → "6001"',
            'usb_serial: (absent) → "A1B2C3D4"',
            'instrument_serial: (absent) → "1234567"',
            "baud: (absent) → 9600",
            "data_bits: (absent) → 8",
            'parity: (absent) → "none"',
            "stop_bits: (absent) → 1",
            'flow_control: (absent) → "none"',
            'current_jack: (absent) → "10A"',
            "fixture_revision: (absent) → 1",
            "timer_default_s: (absent) → 3600",
            'wiring_date: (absent) → "2026-12-20"',
            'wiring.volts: (absent) → "across CH1 of the supply"',
            'wiring.current: (absent) → "nothing"',
            'wiring.connector: (absent) → "only the USB-serial cable"',
        ]
        assert added["allow_rules"] == []
        written = path.read_bytes()
        assert written.startswith(original)
        appended = written[len(original) :].decode()
        assert "[units.meter]" in appended and "[units.meter.wiring]" in appended
        assert "[units.meter.limits]" not in appended
        for line in ('usb_vid = "0403"', "baud = 9600", 'flow_control = "none"'):
            assert line in appended.splitlines()
        meter = load_bench(path).units["meter"]
        assert (meter.usb_pid, meter.stop_bits, meter.current_jack) == (
            "6001",
            1,
            "10A",
        )
        shown = await table(client, "meter")
        assert shown == {
            **METER,
            "wiring_date": "2026-12-20",
            "fixture_revision": 1,
            "timer_default_s": 3600,
            "limits": {},
        }

        # The cable changes only as serials do; its line settings and the jack
        # change by an ordinary edit.
        for name, value in (("usb_vid", "067b"), ("usb_pid", "6015")):
            result = await edit(
                client, "meter", before={name: METER[name]}, after={name: value}
            )
            assert result.is_error and text(result) == CABLE_REFUSAL
        changed = edited(
            await edit(
                client,
                "meter",
                before={"baud": 9600, "parity": "none"},
                after={"baud": 19200, "parity": "even"},
            )
        )
        assert changed["changes"] == ["baud: 9600 → 19200", 'parity: "none" → "even"']
        changed = edited(
            await edit(
                client,
                "meter",
                before={"current_jack": "10A"},
                after={"current_jack": "mA"},
            )
        )
        assert changed["changes"] == ['current_jack: "10A" → "mA"']

        # Removing it compares every field it has, its line settings included.
        shown = await table(client, "meter")
        partial_before = {name: v for name, v in shown.items() if name != "baud"}
        result = await edit(client, "meter", before=partial_before)
        assert result.is_error and "baud is missing" in text(result)
        removed = edited(await edit(client, "meter", before=shown))
        assert "baud: 19200 → (absent)" in removed["changes"]
        assert 'current_jack: "mA" → (absent)' in removed["changes"]

        # A meter has no outputs, so the meter driver refuses a limits table, and
        # the edit adding one is refused with nothing written.
        before = path.read_bytes()
        result = await edit(
            client,
            "meter",
            after={
                **METER,
                "driver": "fluke45",
                "limits": {"CH1": {"volts": 5.0, "amps": 0.1}},
            },
        )
        assert result.is_error and "has no limits" in text(result), text(result)
        assert path.read_bytes() == before
    assert "meter" not in load_bench(path).units


@pytest.mark.anyio
async def test_usbtmc_units_keep_their_tables_and_edits_when_a_serial_unit_is_added(
    tmp_path,
):
    path = example_path(tmp_path)
    drop_in_meter(path)
    loaded = load_bench(path).units
    async with served(path) as (app, client):
        tables = {name: await table(client, name) for name in ("supply", "scope")}
        for shown in tables.values():
            assert not shown.keys() & set(OPTIONAL_FIELDS)
        original = path.read_bytes()
        edited(await edit(client, "meter", after=METER))
        assert path.read_bytes().startswith(original)
        for name, shown in tables.items():
            assert await table(client, name) == shown
            assert load_bench(path).units[name] == loaded[name]

        # A USBTMC unit's edits name only what changed, with no serial fields.
        old, new = "AFG output", "AFG CH1 output"
        changed = edited(
            await edit(
                client,
                "scope",
                before={"wiring": {"CH1": old}},
                after={"wiring": {"CH1": new}},
            )
        )
        assert changed["changes"] == [f'wiring.CH1: "{old}" → "{new}"']
        refused = await edit(
            client,
            "supply",
            before={"current_jack": "10A"},
            after={"current_jack": "mA"},
        )
        assert refused.is_error
        assert "by USBTMC, so the bench file can't give current_jack" in text(refused)
        refused = await edit(client, "supply2", after={**SUPPLY2, "baud": 9600})
        assert refused.is_error
        assert "reaches its instrument by USBTMC, so after can't give baud" in text(
            refused
        )

        # And removing one compares the fields it has, none of them serial ones.
        scope = await table(client, "scope")
        removed = edited(await edit(client, "scope", before=scope))
        assert not any(
            line.split(":")[0] in OPTIONAL_FIELDS for line in removed["changes"]
        )
        for op in bench_edits(app):
            for shown in (op["detail"]["before"], op["detail"]["after"]):
                assert None not in (shown or {}).values()
    assert load_bench(path).units["supply"] == loaded["supply"]
