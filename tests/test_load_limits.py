"""The load's limits at the service's approval gate."""

from unittest.mock import patch

import pytest

from beamfind.effects import Effect
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_server import REQUIRES, connected, text


@pytest.mark.anyio
async def test_a_load_raise_is_never_armable(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as r:
        name = "load_limits_raise"
        spec = r.app.registry.get(name)
        assert spec.effect is Effect.ENERGIZE and spec.marked and not spec.armable
        async with connected(r.app, "legacy", r.session) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools[name].meta[REQUIRES] is True
        assert not (tools["load_limits_lower"].meta or {}).get(REQUIRES)
        for tool in (name, "load_limits_lower"):
            description = " ".join(tools[tool].description.split())
            assert "bench file" in description and "at once" in description

        await r.arm()
        before = r.driver.unit.limits
        after = {"INPUT": before["INPUT"] | {"amps": 5}}
        status = await r.tool("load_status", after=after)
        assert not status.is_error, text(status)
        args = {
            "before": before,
            "after": after,
            "change": status.structured_content["change"],
        }
        refused = await r.tool("bench_armed_call", tool=name, arguments=args)
        assert (
            refused.is_error
            and f"{name} is never run under an arming grant" in text(refused)
        )
        assert r.app.arming.active(r.session.token) is not None

        # Until identification, neither tool can put a number on "none".
        with patch.object(r.driver, "row", None):
            for tool, arguments in (
                (name, args),
                ("load_limits_lower", {"limits": {"INPUT": {"watts": 30}}}),
            ):
                refused = await r.tool(tool, **arguments)
                assert refused.is_error and "load_status" in text(refused)
        assert not r.app.journal.operations() and not r.app.limits_revision["load"]
