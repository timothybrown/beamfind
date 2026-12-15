"""Read saved scope captures through the in-process MCP server."""

import builtins
import errno
import importlib
import json
import logging
import shutil
import sys
import threading

import anyio
import numpy as np
import pytest
from conftest import FakeClock
from mcp import Client
from test_bench_tools import panel_on, turn_on_ch1
from test_server import connected, example, new_session, running, sim_on, text, wait_for

from beamfind import daemon, stores
from beamfind.app import App, SessionInfo
from beamfind.config import BenchConfig
from beamfind.scope.captures import CaptureStore
from beamfind.server import build_server, current_session

pytestmark = pytest.mark.anyio


@pytest.fixture
async def bench(tmp_path):
    clock = FakeClock()
    app = App(
        BenchConfig(units={}, state_dir=tmp_path),
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    await app.start()
    token = current_session.set(SessionInfo("test-token", "test", "test", None))
    try:
        async with Client(build_server(app), mode="legacy") as client:
            yield app, clock, client
    finally:
        current_session.reset(token)
        assert await app.stop(10)


def save(store, clock, codes, channels=1, *, t0="-0.5", dt="0.25", preamble=None):
    with store.stage() as stage:
        for i in range(1, channels + 1):
            stage.add_channel(
                f"CH{i}",
                codes.tobytes(),
                dtype="int8",
                preamble={
                    "XZERO": t0,
                    "XINCR": dt,
                    "YMULT": "0.5",
                    "YOFF": "2.0",
                    "YZERO": "0.25",
                }
                | (preamble or {}),
                points=len(codes),
                filter_hz=20e6,
                settings={"volts_per_div": 0.5, "sentinel_codes": [-127]},
            )
        return stage.publish(
            unit="scope",
            model="MSO2024B",
            firmware="1.0",
            taken_wall=clock.wall(),
            session_public_id="session-a",
            label="forced",
            bracket=(clock.wall() - 1, clock.wall()),
            stimulus=None,
            numacq=1,
            averages=None,
            settings={"acquisition": "sample"},
            warnings=["forced trigger"],
            notes=["test capture"],
        )


async def test_window_raw_or_buckets_by_max_points(bench):
    app, clock, client = bench
    record = save(
        app.capture_store, clock, np.array([2, 4, -127, 8, 10, 6, 0, 12], dtype=np.int8)
    )
    args = {"capture_id": record.id, "channel": "CH1", "start_s": -0.25, "stop_s": 1.0}
    raw = await client.call_tool("capture_window", args | {"max_points": 6})
    assert not raw.is_error, raw.content
    assert raw.structured_content["mode"] == "raw"
    assert raw.structured_content["times_s"] == [-0.25, 0.0, 0.25, 0.5, 0.75, 1.0]
    assert raw.structured_content["volts"] == [1.25, None, 3.25, 4.25, 2.25, -0.75]
    bucketed = await client.call_tool("capture_window", args | {"max_points": 4})
    assert not bucketed.is_error, bucketed.content
    assert bucketed.structured_content["mode"] == "buckets"
    buckets = bucketed.structured_content["buckets"]
    assert buckets["min"] == [1.25, -0.75]
    assert buckets["max"] == [3.25, 4.25]
    assert buckets["min_times_s"] == [-0.25, 1.0]
    assert buckets["max_times_s"] == [0.25, 0.5]
    for changes in ({"max_points": 2001}, {"start_s": 2.0}, {"channel": "CH9"}):
        error = await client.call_tool("capture_window", args | changes)
        assert error.is_error
        assert "internal error" not in error.content[0].text


async def test_window_includes_the_sample_at_trigger_zero(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6, 8], dtype=np.int8)
    record = save(app.capture_store, clock, codes, t0="-0.3", dt="0.1")
    args = {"capture_id": record.id, "channel": "CH1", "start_s": 0, "stop_s": 0}
    for bound in (0.0, 1e-9):
        result = await client.call_tool(
            "capture_window", args | {"start_s": bound, "stop_s": bound}
        )
        assert not result.is_error, text(result)
        assert result.structured_content["volts"] == [3.25]
        assert result.structured_content["times_s"] == [0.0]

    result = await client.call_tool(
        "capture_window", args | {"start_s": -0.3, "max_points": 2}
    )
    assert not result.is_error, text(result)
    assert result.structured_content["points"] == 4
    assert result.structured_content["buckets"]["max_times_s"] == [0.0]


async def test_returned_timestamp_selects_its_sample_as_both_endpoints(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6, 8], dtype=np.int8)
    record = save(app.capture_store, clock, codes, t0="50", dt="1.234567E-9")
    args = {"capture_id": record.id, "channel": "CH1"}
    whole = await client.call_tool(
        "capture_window", args | {"start_s": 49, "stop_s": 51}
    )
    assert not whole.is_error, text(whole)
    time_s = whole.structured_content["times_s"][1]
    one = await client.call_tool(
        "capture_window", args | {"start_s": time_s, "stop_s": time_s}
    )
    assert not one.is_error, text(one)
    assert one.structured_content["volts"] == [1.25]
    assert one.structured_content["times_s"] == [time_s]


@pytest.mark.parametrize(
    ("pair", "t0", "calibration"),
    [
        pytest.param(
            [-92, 121],
            "-0.005123456789",
            {"YMULT": "0.001234567891", "YOFF": "1.11223344", "YZERO": "0.027891234"},
            id="varied-calibration",
        ),
        pytest.param(
            [2, 3],
            "-0.00257123456789",
            {"YMULT": "0.0000625", "YOFF": "3.2345678", "YZERO": "0"},
            id="small-voltages",
        ),
    ],
)
async def test_default_window_on_full_length_channel_stays_under_30000_characters(
    bench, pair, t0, calibration
):
    app, clock, client = bench
    codes = np.tile(np.array(pair, dtype=np.int8), 625_000)
    record = save(
        app.capture_store,
        clock,
        codes,
        t0=t0,
        dt="4.123456789E-9",
        preamble=calibration,
    )
    args = {"capture_id": record.id, "channel": "CH1"}
    result = await client.call_tool(
        "capture_window", args | {"start_s": -1, "stop_s": 1}
    )
    assert not result.is_error, text(result)
    assert result.structured_content["mode"] == "buckets"
    assert result.structured_content["points"] == len(codes)
    size = len(result.model_dump_json())
    assert size < 30_000
    y_mult, y_off, y_zero = (
        float(calibration[key]) for key in ("YMULT", "YOFF", "YZERO")
    )
    expected_min = float(f"{(pair[0] - y_off) * y_mult + y_zero:.6g}")
    assert result.structured_content["buckets"]["min"][0] == expected_min
    time_s = result.structured_content["buckets"]["min_times_s"][1]
    raw = await client.call_tool(
        "capture_window", args | {"start_s": time_s, "stop_s": time_s}
    )
    assert not raw.is_error, text(raw)
    assert raw.structured_content["volts"] == [expected_min]
    assert raw.structured_content["times_s"] == [time_s]


@pytest.mark.parametrize("phase", ["retirement", "trash cleanup"])
async def test_stalled_startup_retention_allows_emergency_reply_and_shutdown(
    tmp_path, monkeypatch, caplog, phase
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    record = save(store, clock, np.array([2, 4], dtype=np.int8))
    clock.sleep(8 * 86400)
    trash = root / ".trash"
    if phase == "trash cleanup":
        leftover = trash / "interrupted"
        leftover.mkdir(parents=True)
        (leftover / "CH1.bin").write_bytes(b"\x01")
    sim = sim_on(clock)
    panel_on(sim, "CH1")
    assert sim.live() == {"CH1"}
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )

    syncing = threading.Event()
    release_sync = threading.Event()
    sync = stores._sync_directory

    def stall_sync(path):
        if (
            path == root
            and not syncing.is_set()
            and (phase == "trash cleanup" or not (root / record.id).exists())
        ):
            syncing.set()
            assert release_sync.wait(5), "the test did not release directory sync"
        sync(path)

    stop = anyio.Event()
    answered = anyio.Event()
    stopped = anyio.Event()

    async def serve_in_process(listener, serving_app, server, control_answer):
        assert serving_app is app
        token = current_session.set(new_session())
        try:
            async with Client(server, mode="legacy") as client:
                result = await client.call_tool("bench_safe", {})
                assert not result.is_error, text(result)
                assert result.structured_content["all_off"] is True
                listed = await client.call_tool("capture_list", {})
                assert not listed.is_error, text(listed)
                answered.set()
        finally:
            current_session.reset(token)
        await anyio.sleep_forever()

    async def run_daemon():
        assert (
            await daemon.serve_until_stopped(app, None, 10, stop, release="test")
            == daemon.EXIT_OK
        )
        stopped.set()

    monkeypatch.setattr(stores, "_sync_directory", stall_sync)
    monkeypatch.setattr(daemon, "serve", serve_in_process)
    limiter = anyio.to_thread.current_default_thread_limiter()
    original_tokens = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        with caplog.at_level(logging.INFO):
            async with anyio.create_task_group() as group:
                group.start_soon(run_daemon)
                try:
                    await wait_for(syncing.is_set, timeout=3)
                    with anyio.move_on_after(0.5):
                        await answered.wait()
                    replied_while_stalled = answered.is_set()
                    live_while_stalled = sim.live()
                    stop.set()
                    with anyio.move_on_after(0.5):
                        await stopped.wait()
                    stopped_while_stalled = stopped.is_set()
                finally:
                    release_sync.set()
                    stop.set()
            await wait_for(
                lambda: not (root / record.id).exists() and not list(trash.iterdir()),
                timeout=3,
            )
    finally:
        limiter.total_tokens = original_tokens
    assert not live_while_stalled and replied_while_stalled, (
        "bench_safe waited for retention"
    )
    assert stopped_while_stalled, "the App waited for retention at shutdown"
    assert record.id in caplog.text


async def test_startup_logs_a_retired_capture_when_a_later_rename_fails(
    tmp_path, monkeypatch, caplog
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    codes = np.array([2, 4], dtype=np.int8)
    first = save(store, clock, codes)
    clock.sleep(1)
    second = save(store, clock, codes)
    clock.sleep(8 * 86400)
    rename = stores.os.rename

    def fail_second_retirement(source, destination):
        if source == root / second.id:
            raise OSError(errno.EIO, "injected failure for the second capture")
        rename(source, destination)

    monkeypatch.setattr(stores.os, "rename", fail_second_retirement)
    app = App(BenchConfig(units={}, state_dir=tmp_path), wall=clock.wall)
    with caplog.at_level(logging.INFO):
        async with running(app):
            await wait_for(
                lambda: any("couldn't prune" in note for note in app.notices)
            )
            assert [item.id for item in app.capture_store.list()] == [second.id]
    assert first.id in caplog.text


async def test_app_start_prunes_expired_and_over_budget_captures_and_cleans_staging(
    tmp_path, caplog
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    codes = np.array([2, 4], dtype=np.int8)
    expired = save(store, clock, codes)
    clock.sleep(7 * 86400 + 1)
    oversized = save(store, clock, codes)
    # Retention counts all bytes in a record. A sparse file exercises the default
    # budget while keeping the saved waveform readable.
    with (root / oversized.id / "padding").open("wb") as file:
        file.truncate(2 * 1024**3 + 1)
    clock.sleep(1)
    kept = save(store, clock, codes)
    abandoned = root / ".staging" / "c-20261214-000000-abcd"
    abandoned.mkdir()
    (abandoned / "CH1.bin").write_bytes(b"\x01")

    app = App(BenchConfig(units={}, state_dir=tmp_path), wall=clock.wall)
    with caplog.at_level(logging.INFO, logger="beamfind.stores"):
        async with running(app):
            assert not abandoned.exists()
            await wait_for(
                lambda: (
                    not (root / expired.id).exists()
                    and not (root / oversized.id).exists()
                    and not list((root / ".trash").iterdir())
                )
            )
            assert [record.id for record in app.capture_store.list()] == [kept.id]
    for removed in (expired, oversized):
        assert not (root / removed.id).exists()
        assert removed.id in caplog.text


@pytest.mark.parametrize("failure", ["open", "prune"])
async def test_capture_store_startup_failure_leaves_bench_safe_available(
    tmp_path, monkeypatch, failure
):
    clock = FakeClock()
    sim = sim_on(clock)
    if failure == "open":
        (tmp_path / "captures").touch()
    else:

        def refuse_prune(self):
            raise OSError("injected prune failure")

        monkeypatch.setattr(CaptureStore, "prune", refuse_prune)
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        if failure == "prune":
            await wait_for(
                lambda: any("injected prune failure" in note for note in app.notices)
            )
        status = await client.call_tool("bench_status", {})
        assert not status.is_error, text(status)
        notices = status.structured_content["notices"]
        if failure == "open":
            assert any(
                "couldn't open the capture store" in notice for notice in notices
            )
        else:
            assert any("injected prune failure" in notice for notice in notices)
        listed = await client.call_tool("capture_list", {})
        if failure == "open":
            assert listed.is_error
            assert "unavailable" in text(listed)
        else:
            assert not listed.is_error, text(listed)

        await turn_on_ch1(client)
        assert sim.live() == {"CH1"}
        safe = await client.call_tool("bench_safe", {})
        assert not safe.is_error, text(safe)
        assert safe.structured_content["all_off"] is True
        assert not sim.live()


async def test_stalled_capture_read_does_not_delay_bench_safe(tmp_path, monkeypatch):
    clock = FakeClock()
    sim = sim_on(clock)
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    capture_started = threading.Event()
    release_capture = threading.Event()
    safe_done = anyio.Event()

    def stalled_list():
        capture_started.set()
        assert release_capture.wait(5)
        return []

    async with running(app, session), connected(app, "legacy", session) as client:
        await turn_on_ch1(client)
        assert sim.live() == {"CH1"}
        monkeypatch.setattr(app.capture_store, "list", stalled_list)

        async def safe_call():
            safe = await client.call_tool("bench_safe", {})
            assert not safe.is_error, text(safe)
            assert safe.structured_content["all_off"] is True
            safe_done.set()

        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(client.call_tool, "capture_list", {})
                try:
                    await wait_for(capture_started.is_set)
                    group.start_soon(safe_call)
                    await wait_for(lambda: not sim.live())
                    with anyio.move_on_after(0.5):
                        await safe_done.wait()
                    finished_while_stalled = safe_done.is_set()
                finally:
                    release_capture.set()
        finally:
            limiter.total_tokens = original_tokens
    assert finished_while_stalled, "bench_safe waited for the stalled capture read"


@pytest.mark.parametrize("damage", ["malformed JSON", "missing file", "invalid time"])
async def test_list_keeps_healthy_captures_when_one_manifest_is_unreadable(
    bench, caplog, damage
):
    app, clock, client = bench
    codes = np.array([2, 4], dtype=np.int8)
    good = save(app.capture_store, clock, codes)
    bad = save(app.capture_store, clock, codes)
    manifest = app.capture_store.root / bad.id / "manifest.json"
    if damage == "missing file":
        manifest.unlink()
    elif damage == "invalid time":
        fields = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(fields | {"taken_wall": "invalid"}))
    else:
        manifest.write_text("{")

    result = await client.call_tool("capture_list", {})
    assert not result.is_error, text(result)
    assert [entry["id"] for entry in result.structured_content["captures"]] == [good.id]
    assert any(bad.id in entry.message for entry in caplog.records)

    args = {"capture_id": bad.id}
    for tool, extra in (
        ("capture_info", {}),
        ("capture_window", {"channel": "CH1", "start_s": -1, "stop_s": 1}),
    ):
        result = await client.call_tool(tool, args | extra)
        assert result.is_error
        assert f"cannot read the manifest for capture {bad.id}" in text(result)


@pytest.mark.parametrize("root_is_file", [False, True], ids=["missing", "unreadable"])
async def test_list_reports_unavailable_capture_root(bench, root_is_file):
    app, _, client = bench
    root = app.capture_store.root
    shutil.rmtree(root)
    if root_is_file:
        root.touch()
    result = await client.call_tool("capture_list", {})
    if root_is_file:
        assert result.is_error
        assert "cannot list captures" in text(result)
    else:
        assert not result.is_error, text(result)
        assert result.structured_content["captures"] == []


async def test_four_channel_default_result_under_25000_tokens(bench):
    app, clock, client = bench
    codes = np.tile(np.array([2, 4, 2, 0], dtype=np.int8), 31_250)
    older = save(app.capture_store, clock, codes)
    clock.sleep(1)
    record = save(app.capture_store, clock, codes, channels=4)
    listed = await client.call_tool("capture_list", {})
    assert not listed.is_error, listed.content
    assert [entry["id"] for entry in listed.structured_content["captures"]] == [
        record.id,
        older.id,
    ]
    assert len(listed.content[0].text.splitlines()) == 2
    result = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not result.is_error, result.content
    info = result.structured_content
    assert len(result.model_dump_json()) < 100_000
    assert info["notes"] == record.notes
    assert info["warnings"] == record.warnings
    assert info["bracket"] == list(record.bracket)
    assert info["settings"] == record.settings
    assert list(info["channels"]) == ["CH1", "CH2", "CH3", "CH4"]
    for channel in info["channels"].values():
        assert "codes" not in channel
        assert channel["summary"]["points"] == len(codes)
        assert channel["summary"]["min"] == -0.75
        assert len(channel["preview"]["min"]) == 100
    tools = {item.name: item for item in (await client.list_tools()).tools}
    for name in ("capture_list", "capture_info", "capture_window"):
        assert tools[name].annotations.read_only_hint is True
        assert not tools[name].meta


def test_numpy_not_imported_by_app(monkeypatch):
    # A fresh import of Beamfind in this process also catches a numpy import when
    # another test has already cached numpy. Restore the original package objects.
    original = {
        name: module
        for name, module in sys.modules.copy().items()
        if name == "beamfind" or name.startswith("beamfind.")
    }
    real_import = builtins.__import__

    def guard(name, *args, **kwargs):
        assert name.split(".", 1)[0] != "numpy", f"startup imported {name}"
        return real_import(name, *args, **kwargs)

    for name in original:
        del sys.modules[name]
    monkeypatch.setattr(builtins, "__import__", guard)
    try:
        importlib.import_module("beamfind.app")
    finally:
        for name in sys.modules.copy():
            if name == "beamfind" or name.startswith("beamfind."):
                del sys.modules[name]
        sys.modules.update(original)
