"""Setup tools through the in-memory MCP client."""

import pytest

from beamfind.setup_tools import BenchFileView
from tests.test_app_swap import from_file
from tests.test_benchfile_units import example_path
from tests.test_server import connected, new_session, running, text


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
