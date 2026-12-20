"""Generator connections, service timers and the scope's view of a turn-off."""

import pytest

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.journal import Journal
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.test_server import running, settle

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
