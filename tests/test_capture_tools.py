"""Read saved scope captures through the in-process MCP server."""

import builtins
import csv
import errno
import importlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import anyio
import numpy as np
import pytest
from conftest import FakeClock
from mcp import Client
from test_bench_tools import turn_on_ch1
from test_server import (
    DRAIN_S,
    WAIT_S,
    connected,
    example,
    new_session,
    open_connection,
    running,
    settle,
    sim_on,
    text,
    wait_for,
)

from beamfind import stores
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


def save(
    store,
    clock,
    codes,
    channels=1,
    *,
    t0="-0.5",
    dt="0.25",
    preamble=None,
    digital=None,
):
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
        if digital is not None:
            stage.add_digital(**digital)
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


async def test_app_start_keeps_expired_captures_and_leftovers(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    expired = save(store, clock, np.array([2, 4], dtype=np.int8))
    # Past both the default age and the default budget. A sparse file keeps the
    # saved waveform readable.
    with (root / expired.id / "padding").open("wb") as file:
        file.truncate(2 * 1024**3 + 1)
    clock.sleep(8 * 86400)
    abandoned = root / ".staging" / "c-20261214-000000-abcd"
    abandoned.mkdir()
    (abandoned / "CH1.bin").write_bytes(b"\x01")
    retired = root / ".trash" / "interrupted"
    retired.mkdir(parents=True)
    (retired / "CH1.bin").write_bytes(b"\x01")

    app = App(
        BenchConfig(units={}, state_dir=tmp_path), wall=clock.wall, boot=time.monotonic
    )
    async with running(app):
        # Opening the store writes nothing: the first stage clears the stages
        # and the next prune the trash.
        assert abandoned.is_dir()
        assert retired.is_dir()
        # Give a prune running beside start-up, if there were one, time to act.
        await anyio.sleep(0.2)
        assert [record.id for record in app.capture_store.list()] == [expired.id]
    assert (root / expired.id).is_dir()
    assert abandoned.is_dir()
    assert retired.is_dir()


async def test_app_start_creates_no_capture_folder(tmp_path):
    app = App(
        BenchConfig(units={}, state_dir=tmp_path),
        wall=FakeClock().wall,
        boot=time.monotonic,
    )
    async with running(app):
        assert app.capture_store is not None
        assert app.capture_store.list() == []
    assert not (tmp_path / "captures").exists()


async def test_stalled_store_writes_do_not_hold_up_start_or_bench_safe(
    tmp_path, monkeypatch
):
    clock = FakeClock()
    sim = sim_on(clock)
    root = tmp_path / "captures"
    published = save(
        CaptureStore(root, clock=clock.wall), clock, np.array([2, 4], dtype=np.int8)
    )
    abandoned = root / ".staging" / "c-20261214-000000-abcd"
    abandoned.mkdir()
    (abandoned / "CH1.bin").write_bytes(b"\x01")
    retired = root / ".trash" / "interrupted"
    retired.mkdir(parents=True)
    (retired / "CH1.bin").write_bytes(b"\x01")

    # A disk that serves reads but stalls writes, under the capture folder only:
    # the journal and the leases share the module-level functions patched here.
    release = threading.Event()
    stalled = []

    def stalling(name, real, applies=lambda *args: True):
        def blocked(*args, **kwargs):
            if applies(*args):
                stalled.append(name)
                if not release.wait(2):
                    raise OSError(errno.EIO, f"stalled {name}")
            return real(*args, **kwargs)

        return blocked

    def under_root(path, *_):
        path = Path(path)
        return path == root or root in path.parents

    monkeypatch.setattr(
        Path, "mkdir", stalling("mkdir", Path.mkdir, applies=under_root)
    )
    monkeypatch.setattr(
        shutil, "rmtree", stalling("rmtree", shutil.rmtree, applies=under_root)
    )
    monkeypatch.setattr(
        stores, "_sync_directory", stalling("sync", stores._sync_directory)
    )
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    try:
        with anyio.fail_after(1.5):
            await app.start()
        await open_connection(app, session)
        async with connected(app, "legacy", session) as client:
            await turn_on_ch1(client)
            assert sim.live() == {"CH1"}
            safe = await client.call_tool("bench_safe", {})
            assert not safe.is_error, text(safe)
            assert safe.structured_content["all_off"] is True
            assert not sim.live()
            listed = await client.call_tool("capture_list", {})
            assert not listed.is_error, text(listed)
            ids = [entry["id"] for entry in listed.structured_content["captures"]]
            assert ids == [published.id]
        assert stalled == []
        assert abandoned.is_dir()
        assert retired.is_dir()
    finally:
        release.set()
        with anyio.move_on_after(WAIT_S):
            await settle(app)
        await anyio.to_thread.run_sync(
            app.leases.connection_closed, session.token, session.connection_id
        )
        assert await app.stop(DRAIN_S)


async def test_capture_store_startup_failure_leaves_bench_safe_available(tmp_path):
    clock = FakeClock()
    sim = sim_on(clock)
    (tmp_path / "captures").touch()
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
        status = await client.call_tool("bench_status", {})
        assert not status.is_error, text(status)
        notices = status.structured_content["notices"]
        assert any("couldn't open the capture store" in notice for notice in notices)
        listed = await client.call_tool("capture_list", {})
        assert listed.is_error
        assert "unavailable" in text(listed)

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
    assert not root.exists()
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


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("XINCR", "0.5\x85"),
        ("XZERO", "\xa00.5"),
        ("YMULT", "0.5\x85"),
        ("YOFF", "9.9100E+37"),
        ("YZERO", "1e-999"),
    ],
)
@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("capture_info", {}),
        ("capture_window", {"channel": "CH1", "start_s": -1, "stop_s": 1}),
    ],
)
async def test_saved_tek_calibration_must_be_a_reading(
    bench, field, value, name, options
):
    app, clock, client = bench
    record = save(
        app.capture_store,
        clock,
        np.array([1, 2], dtype=np.int8),
        preamble={field: value},
    )
    result = await client.call_tool(name, {"capture_id": record.id, **options})
    assert result.is_error and "invalid calibration" in text(result)


def save_digital(bench, words, *, t0=-0.2, dt=0.1, analog=None, asked=("D15", "D3")):
    app, clock, _ = bench
    digital = {
        "data": np.asarray(words, dtype="<u2").tobytes(),
        "asked": asked,
        "on": [f"D{i}" for i in range(16)],
        "labels": {"D3": "data", "D15": "clock"},
        "thresholds_v": {"D0-D7": 1.4, "D8-D15": 2.0},
        "t0_s": t0,
        "dt_s": dt,
        "points": len(words),
        "record_length": len(words),
        "trigger": {"type": "edge", "source": "D15"},
        "raw": {"XZERO": str(t0), "XINCR": str(dt)},
    }
    return save(
        app.capture_store,
        clock,
        analog,
        channels=int(analog is not None),
        digital=digital,
    )


async def test_mixed_capture_has_independent_records(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6], dtype=np.int8)
    pure = save(app.capture_store, clock, codes)
    record = save_digital(bench, [0x7008, 8, 0x8000, 0, 8], analog=codes)
    folder = app.capture_store.root / record.id
    listed = await client.call_tool("capture_list", {})
    assert not listed.is_error, text(listed)
    entry = next(
        c for c in listed.structured_content["captures"] if c["id"] == record.id
    )
    assert entry["channels"] == {"CH1": 3, "digital": 5}
    assert "digital (5 points)" in text(listed)

    analog = await client.call_tool("capture_info", {"capture_id": pure.id})
    assert not analog.is_error, text(analog)
    assert "digital" not in analog.structured_content
    info = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not info.is_error, text(info)
    assert info.structured_content["channels"] == analog.structured_content["channels"]
    digital = info.structured_content["digital"]
    assert (
        digital["record"]
        == json.loads((folder / "manifest.json").read_text())["digital"]
    )
    assert digital["paths_on_beamfind"] == {
        "samples": str(folder / "digital.bin"),
        "changes": str(folder / "digital-changes.csv"),
    }
    assert "Beamfind" in text(info) and "digital" in text(info)
    assert "volts" not in json.dumps(digital) and "preview" not in digital
    summary = digital["summary"]
    assert (summary["points"], summary["dt_s"], summary["rate_hz"]) == (5, 0.1, 10)
    assert [line["line"] for line in summary["lines"]] == ["D15", "D3"]
    assert summary["lines"][0]["first_edge"] == {"direction": "rising", "time_s": 0}
    assert summary["first_changes"][0] == {
        "index": 2,
        "time_s": 0,
        "word": "0x8000",
        "changed": "0x8008",
    }

    args = {"channel": "CH1", "start_s": -0.25, "stop_s": 0}
    for capture in (pure, record):
        result = await client.call_tool(
            "capture_window", args | {"capture_id": capture.id}
        )
        assert not result.is_error, text(result)
        assert result.structured_content == {
            "notes": [],
            "capture_id": capture.id,
            "channel": "CH1",
            "points": 2,
            "mode": "raw",
            "times_s": [-0.25, 0.0],
            "volts": [1.25, 2.25],
            "buckets": None,
        }
    window = await digital_window(client, record, -0.25, 0)
    assert window["index"] == [0, 2]
    assert window["time_s"] == [-0.2, 0]
    assert window["word"] == ["0x0008", "0x8000"]
    assert window["changed"] == ["0x0000", "0x8008"]
    assert window["change_count"] == 1


async def digital_window(client, record, start, stop):
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            "start_s": start,
            "stop_s": stop,
        },
    )
    assert not result.is_error, text(result)
    assert result.structured_content["mode"] == "digital"
    assert (
        not {"volts", "times_s", "buckets", "preview"}
        & result.structured_content.keys()
    )
    return result.structured_content["digital"]


async def test_window_between_samples_masks_the_held_word_and_counts_only_later_edges(
    bench,
):
    _, _, client = bench
    record = save_digital(bench, [0, 0xFFFF, 0x1008, 0x0008, 0x1000])
    window = await digital_window(client, record, -0.01, 0.1)
    assert window["index"] == [1, 2]
    assert window["time_s"] == [-0.1, 0]
    assert window["word"] == ["0x8008", "0x0008"]
    assert window["changed"] == ["0x0000", "0x8000"]
    assert window["change_count"] == 1
    for stop in (0.03, 0.1):
        steady = await digital_window(client, record, 0.01, stop)
        assert steady["index"] == [2]
        assert steady["word"] == ["0x0008"]
        assert steady["changed"] == ["0x0000"]
        assert steady["change_count"] == 0


@pytest.mark.parametrize(("start", "stop"), [(-1, -0.21), (0.01, 1)])
async def test_digital_window_wholly_outside(bench, start, stop):
    _, _, client = bench
    record = save_digital(bench, [0, 0, 8])
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            "start_s": start,
            "stop_s": stop,
        },
    )
    assert not result.is_error, text(result)
    assert "outside" in text(result) and "no word" in text(result)
    window = result.structured_content["digital"]
    assert (
        window["index"] == window["time_s"] == window["word"] == window["changed"] == []
    )
    assert window["change_count"] == 0


@pytest.mark.parametrize(("t0", "dt"), [(-0.2, 0.1), (50.0, 1.25e-9)])
async def test_digital_list_times_select_both_endpoints(bench, t0, dt):
    app, _, client = bench
    record = save_digital(bench, [0, 8, 0x8000, 0, 8], t0=t0, dt=dt)
    with (app.capture_store.root / record.id / "digital-changes.csv").open() as file:
        rows = list(csv.DictReader(file))
    for first, last in [(1, 3), (1, 1), (3, 3), (2, 4)]:
        window = await digital_window(
            client, record, float(rows[first]["time_s"]), float(rows[last]["time_s"])
        )
        expected = rows[first : last + 1]
        assert window["change_count"] == len(expected)
        assert window["index"] == [int(r["index"]) for r in expected]
        assert window["time_s"] == [float(r["time_s"]) for r in expected]
        assert window["word"] == [r["word"] for r in expected]
        assert window["changed"] == [r["changed"] for r in expected]
    # Just inside the analog endpoint tolerance at the trigger.
    if t0 < 0:
        near = await digital_window(client, record, 1e-9, 1e-9)
        assert near["index"] == [2] and near["change_count"] == 1
    else:
        # Between the rounded list time and the true time of sample 1.
        before = await digital_window(client, record, t0, 50.00000000122)
        assert before["index"] == [0] and before["change_count"] == 0


async def test_digital_window_limit_counts_the_initial_edge_and_checks_the_path(bench):
    app, _, client = bench
    # Unrequested activity in the omitted tail, then an edge past the stop.
    record = save_digital(bench, [0, 8, 0, 8, 0x108, 0, 8])
    folder = app.capture_store.root / record.id
    for filename in ("digital-changes.csv", "digital.bin"):
        if filename == "digital.bin":
            (folder / "digital-changes.csv").unlink()
            info = await client.call_tool("capture_info", {"capture_id": record.id})
            assert not info.is_error, text(info)
            assert "missing" in text(info) and "digital.bin" in text(info)
            assert (
                info.structured_content["digital"]["paths_on_beamfind"]["changes"]
                is None
            )
        for start, indices in [(-0.2, [0, 1, 2]), (-0.1, [1, 2])]:
            result = await client.call_tool(
                "capture_window",
                {
                    "capture_id": record.id,
                    "channel": "digital",
                    "start_s": start,
                    "stop_s": 0.3,
                    "max_points": 2,
                },
            )
            assert not result.is_error, text(result)
            window = result.structured_content["digital"]
            assert window["change_count"] == 4
            assert window["index"] == indices
            assert window["path_on_beamfind"] == str(folder / filename)
            assert "not shown" in text(result) and "Beamfind" in text(result)


async def test_busy_digital_default_window_fits_with_long_times_and_indices(bench):
    app, _, client = bench
    words = np.tile(np.array([0xFFFF, 0], dtype="<u2"), 625_000)
    record = save_digital(
        bench,
        words,
        t0=-1.23456789123e-100,
        dt=1e-111,
        asked=[f"D{i}" for i in range(16)],
    )
    folder = app.capture_store.root / record.id
    assert not (folder / "digital-changes.csv").exists()
    info = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not info.is_error, text(info)
    assert "too busy" in text(info) and "digital.bin" in text(info)
    assert info.structured_content["digital"]["record"]["changes"] == {
        "state": "too busy",
        "rows": 1_250_000,
    }
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            # Halfway to the next change, so the initial word costs an extra row.
            "start_s": -1.234557891225e-100,
            "stop_s": 0,
        },
    )
    assert not result.is_error, text(result)
    window = result.structured_content["digital"]
    assert window["lines"] == [f"D{i}" for i in range(16)]
    assert window["change_count"] == 249_999
    assert window["index"] == list(range(1_000_000, 1_000_558))
    assert window["changed"] == ["0x0000"] + ["0xffff"] * 557
    assert window["word"][:2] == ["0xffff", "0x0000"]
    assert window["path_on_beamfind"] == str(folder / "digital.bin")
    assert len(result.model_dump_json()) < 30_000


async def test_digital_window_redirects_individual_lines(bench):
    _, _, client = bench
    record = save_digital(bench, [0, 8])
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "D3",
            "start_s": -1,
            "stop_s": 1,
        },
    )
    assert result.is_error and 'channel="digital"' in text(result)


async def test_digital_reads_verify_the_sample_checksum_even_with_a_change_list(bench):
    app, _, client = bench
    record = save_digital(bench, [0, 8])
    info = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not info.is_error, text(info)
    assert (
        info.structured_content["digital"]["summary"]["first_changes"][0]["word"]
        == "0x0008"
    )
    window = await digital_window(client, record, -1, 1)
    assert window["word"] == ["0x0000", "0x0008"]

    (app.capture_store.root / record.id / "digital.bin").write_bytes(bytes(4))
    for tool, extra in [
        ("capture_info", {}),
        ("capture_window", {"channel": "digital", "start_s": -1, "stop_s": 1}),
    ]:
        result = await client.call_tool(tool, {"capture_id": record.id, **extra})
        assert result.is_error and "SHA-256 mismatch" in text(result)


async def test_digital_reads_hold_the_record_off_the_event_loop(bench, monkeypatch):
    app, clock, client = bench
    store = app.capture_store
    record = save_digital(bench, [8])
    clock.sleep(8 * 86400)
    loop_thread = threading.current_thread()
    load = store.load
    reads = []

    def load_while_pruning(capture_id, channel):
        assert threading.current_thread() is not loop_thread
        assert store.prune() == []
        reads.append(channel)
        return load(capture_id, channel)

    monkeypatch.setattr(store, "load", load_while_pruning)
    info = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not info.is_error, text(info)
    window = await digital_window(client, record, -1, 1)
    assert window["word"] == ["0x0008"]
    assert reads == ["digital", "digital"]
    assert store.prune() == [record.id]


@pytest.mark.parametrize(("t0", "edge"), [(49.99999, 5), (49.95, 3)])
async def test_listed_and_computed_endpoints_keep_the_same_edge(bench, t0, edge):
    app, _, client = bench
    dt = 1.25e-9
    record = save_digital(bench, [0] * edge + [8, 0], t0=t0, dt=dt, asked=["D3"])
    with (app.capture_store.root / record.id / "digital-changes.csv").open() as file:
        _, rising, _ = csv.DictReader(file)
    listed = float(rising["time_s"])
    computed = t0 + edge * dt
    assert listed != computed
    start, stop = sorted((listed, computed))
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            "start_s": start,
            "stop_s": stop,
        },
    )
    assert not result.is_error, text(result)
    window = result.structured_content["digital"]
    assert window["index"] == [edge]
    assert window["time_s"] == [listed]
    assert window["word"] == window["changed"] == ["0x0008"]
    assert window["change_count"] == result.structured_content["points"] == 1


async def test_digital_window_between_samples_has_zero_points(bench):
    _, _, client = bench
    record = save_digital(bench, [0, 8, 0])
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            "start_s": -0.09,
            "stop_s": -0.01,
        },
    )
    assert not result.is_error, text(result)
    window = result.structured_content["digital"]
    assert window["index"] == [1]
    assert window["word"] == ["0x0008"] and window["changed"] == ["0x0000"]
    assert window["change_count"] == result.structured_content["points"] == 0


@pytest.mark.parametrize(
    ("start", "stop"), [(-1, 0), (0, 1), (-1, 1), (-2, -1), (1, 2), (-0.2, 0.2)]
)
async def test_digital_window_reports_the_record_range(bench, start, stop):
    _, _, client = bench
    record = save_digital(bench, [0, 8, 0, 8, 0])
    result = await client.call_tool(
        "capture_window",
        {
            "capture_id": record.id,
            "channel": "digital",
            "start_s": start,
            "stop_s": stop,
        },
    )
    assert not result.is_error, text(result)
    notes = result.structured_content["notes"]
    if start < -0.2 or stop > 0.2:
        assert "outside" in text(result)
        assert "-0.2 s to 0.2 s" in " ".join(notes)
    else:
        assert notes == []


async def test_digital_window_names_saved_lines_in_request_order(bench):
    _, _, client = bench
    record = save_digital(bench, [0xFFFF, 0])
    for start, stop in [(-0.2, -0.1), (1, 2)]:
        window = await digital_window(client, record, start, stop)
        assert window["lines"] == ["D15", "D3"]


async def test_digital_window_explains_bit_positions(bench):
    _, _, client = bench
    tools = {item.name: item for item in (await client.list_tools()).tools}
    description = tools["capture_window"].description
    assert "Bit n is Dn" in description
    assert "unlisted line always reads 0" in description


async def test_digital_window_refuses_an_unsaved_line(bench):
    _, _, client = bench
    record = save_digital(bench, [0xFFFF, 0])
    result = await client.call_tool(
        "capture_window",
        {"capture_id": record.id, "channel": "D11", "start_s": -1, "stop_s": 1},
    )
    assert result.is_error
    assert "D11 was not saved" in text(result)
    assert "D15, D3" in text(result) and 'channel="digital"' in text(result)


async def test_analog_window_schema_keeps_null_defaults(bench):
    _, _, client = bench
    tools = {item.name: item for item in (await client.list_tools()).tools}
    fields = tools["capture_window"].output_schema["properties"]
    for field in ("times_s", "volts", "buckets"):
        assert fields[field]["default"] is None
    record = save_digital(bench, [0, 8])
    await digital_window(client, record, -0.2, -0.1)
