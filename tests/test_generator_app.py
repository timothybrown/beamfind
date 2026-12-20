"""Generator connections, service timers and the scope's view of a turn-off."""

import pytest

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.journal import Journal
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def bench(tmp_path, unit_config, clock):
    afg = unit_config(
        name="afg",
        driver="tek_afg",
        limits={"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}},
        wiring={"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"},
    )

    def make(*, sims=None, **options):
        units = {"afg": afg}
        if sims and "scope" in sims:
            units["scope"] = unit_config(
                name="scope", driver="tek_mso2000", limits={}, wiring={}
            )
        return App(
            BenchConfig(units=units, state_dir=tmp_path),
            simulate=True,
            sims=sims,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
            **options,
        )

    return make


async def test_the_simulated_generator_uses_its_family_transport(
    bench, clock, tmp_path, monkeypatch
):
    app = bench()
    sim = app.sims["afg"]
    sent = []
    handle = sim.handle

    def receive(message):
        sent.append((message, clock.wall()))
        handle(message)

    monkeypatch.setattr(sim, "handle", receive)
    until = clock.wall() + 12
    Journal(tmp_path).busy("afg", until, "previous transfer")
    async with running(app):
        await settle(app)
        worker = app.workers["afg"]
        transport = worker._transport
        assert isinstance(transport, TekAFGTransport)
        port = transport._port
        assert isinstance(port, SimKernelPort) and port.device is sim
        assert transport._sleep == port.sleep == clock.sleep
        assert transport._clock == port.clock == sim.clock == clock.monotonic
        assert worker.state.health is Health.OK
        # The opening probes precede the wait. The worker still checks identity.
        probes = [m for m, t in sent if t < until]
        assert probes and set(probes) == {b"*IDN?\n"}
        assert sent[len(probes)][0] == b"*IDN?\n"
        assert port.clear_calls == port.stb_calls == 0


async def test_recover_and_emergency_off_use_the_audited_clear(
    bench, clock, monkeypatch
):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["afg"]
        transport = worker._transport
        port = transport._port
        budgets = []
        clear = transport.clear

        def clearing(deadline):
            budgets.append(deadline - clock.monotonic())
            return clear(deadline)

        monkeypatch.setattr(transport, "clear", clearing)
        port.fail_attributes_next = True
        failed = await client.call_tool("afg_status")
        assert failed.is_error
        assert worker.state.health is Health.OK
        assert worker.state.snapshot["channels"]["CH1"]["live"] == "off"

        app.sims["afg"].panel_channel_on_off()
        write = port.write

        def slow_failure(message):
            # An ambiguous OFF with less than a clear budget left.
            if message == b"OUTPut1 OFF\n":
                monkeypatch.setattr(port, "write", write)
                clock.sleep(28)
                raise TimeoutError("lost write")
            return write(message)

        monkeypatch.setattr(port, "write", slow_failure)
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)
        report = safe.structured_content["units"]["afg"]
        audit = [r for r in app.journal.recent_audit(100) if r["type"] == "command"]
        clears = [
            i for i, r in enumerate(audit) if r["command"] == transport.clear_text
        ]
        assert len(clears) == 2
        for i in clears:
            assert audit[i - 1]["errors"] and not audit[i]["errors"]
            assert audit[i + 1]["command"] == "*IDN?"
        assert budgets == pytest.approx([transport.clear_budget_s] * 2)
        assert report["outputs"] == {"CH1": "off"}
        note = next(n for n in report["notes"] if "escalated" in n)
        assert transport.clear_text in note
        assert "USBTMC clear" not in note and "master" not in note


@pytest.mark.parametrize("first_contact", [True, False])
async def test_a_failed_open_leaves_a_standing_panel_notice(
    bench, monkeypatch, first_contact
):
    app = bench()
    sim = app.sims["afg"]
    session = new_session()

    def jam(_size):
        raise OSError("raw read failed")

    if first_contact:
        sim.panel_channel_on_off()
        monkeypatch.setattr(sim, "raw_transfer", jam)
    async with running(app, session):
        await settle(app)
        state = app.workers["afg"].state
        if not first_contact:
            assert state.snapshot["channels"]["CH1"]["live"] == "off"
            sim.panel_channel_on_off()
            sim.gone = True
            sim.gone = False
            monkeypatch.setattr(sim, "raw_transfer", jam)
            async with connected(app, "legacy", session) as client:
                failed = await client.call_tool("afg_status")
                assert failed.is_error and "raw read failed" in text(failed)
        assert not state.connected and not state.off_verified
        panel = app.drivers["afg"].panel_stop()
        assert sum(panel in n for n in state.notices) == 1
        async with connected(app, "legacy", session) as client:
            status = await client.call_tool("bench_status")
            assert status.structured_content["units"][0]["outputs"] == {
                "CH1": "unknown"
            }
            assert sim.output_on
            monkeypatch.undo()
            off = await client.call_tool("afg_output_off")
            assert not off.is_error, text(off)
            assert not sim.output_on and not any(panel in n for n in state.notices)


async def test_invalid_turn_off_arguments_still_name_bench_safe(bench):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        for args in ({"channels": [1]}, {"channel": "CH1"}, {"channels": False}):
            result = await client.call_tool("afg_output_off", args)
            assert result.is_error and "invalid arguments" in text(result)
            assert "bench_safe" in text(result)


@pytest.mark.parametrize("tool", ["afg_status", "afg_configure", "afg_output_off"])
async def test_a_link_error_reaches_the_caller_with_its_notes(bench, monkeypatch, tool):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        port = app.workers["afg"]._transport._port

        def fail(ms):
            error = OSError("SET_TIMEOUT failed")
            error.add_note("link unavailable")
            raise error

        monkeypatch.setattr(port, "set_timeout", fail)
        result = await client.call_tool(tool)
        assert result.is_error
        assert "SET_TIMEOUT failed" in text(result)
        assert "link unavailable" in text(result)
        assert "bench_safe" in text(result)
