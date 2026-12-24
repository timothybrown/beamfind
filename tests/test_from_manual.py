"""What holds for a model whose commands come from its manual, until somebody has
confirmed them at their bench. ``tests.from_manual`` has the instrument."""

import pytest

from beamfind.catalog.scpi import parse
from beamfind.workers import Authority, Refused
from tests.from_manual import PAGE, acme_bench
from tests.test_server import text

pytestmark = pytest.mark.anyio


async def test_only_what_the_manual_gives_for_that_model_goes_out(
    tmp_path, monkeypatch
):
    """On each way out of a sequence, with every command verified on another model."""

    def direct(line):
        return lambda ctx: ctx.direct(parse(ctx._worker._catalog, line))

    refused = {
        "SOURce1:PHASe": lambda ctx: ctx.send("source.phase", {"x": 1, "phase": 0.5}),
        "TRACe:DATA": lambda ctx: ctx.send_block(
            "trace.data", b"\0\1", {"memory": "EMEMory"}
        ),
        "SYSTem:VERSion?": lambda ctx: ctx.query("system.version"),
        "SCReen?": lambda ctx: ctx.query_bytes("screen.read"),
        "SCReen:PRINt": lambda ctx: ctx.request("screen.print"),
        "*OPT?": direct("*OPT?"),  # another profile's page
        "SOURce1:PHASe 0.25": direct("SOURce1:PHASe 0.25"),
    }
    async with acme_bench(tmp_path, monkeypatch) as b:
        authority = Authority(b.session.token, "test", "none")
        for command, send in refused.items():
            with pytest.raises(Refused, match="no manual page or bench record"):
                await b.worker.submit(
                    send, label="t", authority=authority, writes=True, deadline_s=9
                )
            assert not any(m.startswith(command) for m in b.tap.received)
        # Typed and direct calls say the same, and what's cited goes.
        for tool, arguments, sent in (
            ("acme_configure", {"channel": "CH1", "phase": 0.5}, False),
            ("acme_configure", {"channel": "CH1", "frequency": 2000.0}, True),
            ("command_set", {"command": "SOUR1:PHAS 0.25"}, False),
            ("command_set", {"command": "SOUR1:FREQ 3000"}, True),
            ("command_query", {"command": "*OPT?"}, False),
            ("command_query", {"command": "SOUR1:FREQ?"}, True),
        ):
            where = {"instrument": "acme"} if tool.startswith("command") else {}
            result = await b.call(tool, **where, **arguments)
            assert result.is_error is not sent, text(result)
            assert sent or "no manual page or bench record" in text(result)
        assert not any("PHAS" in m and "?" not in m for m in b.tap.received)
        assert "*OPT?" not in b.tap.received and b.sim.setup.frequency == 3000
        for query, backing in (("OUTPut", f"manual, {PAGE}"), ("*OPT", "none")):
            found = await b.call("command_search", instrument="acme", query=query)
            forms = found.structured_content["hits"][0]["forms"]
            assert {form["backing"] for form in forms} == {backing}
