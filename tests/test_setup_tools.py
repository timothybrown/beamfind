"""Setup tools through the in-memory MCP client."""

import asyncio
import threading

import pytest

from beamfind import benchfile
from beamfind.setup_tools import BenchFileView
from tests.test_app_swap import from_file
from tests.test_benchfile_units import example_path
from tests.test_server import WAIT_S, connected, new_session, running, text, wait_for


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
