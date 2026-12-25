"""Scope tools on the simulated Tek, through the server and its worker, on the Tek's
driver or a made-up ``family`` (``scope.made_up``)."""

from contextlib import asynccontextmanager

import pytest
import test_server as srv
from conftest import FakeClock
from scope.conformance import SERIAL, DeviceTap

from beamfind import app as app_module
from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.sim.tek_mso2000 import SimMSO2000


@pytest.fixture(name="bench")
def scope_bench(tmp_path, unit_config, monkeypatch):
    @asynccontextmanager
    async def start(*, family=TekMSO2000Family, line=False, rewrite=None, **options):
        """``line`` is whether the entry says ``unconfirmed = true``."""
        unit = unit_config(
            name="scope",
            driver=family.model,
            usb_serial=SERIAL,
            instrument_serial=SERIAL,
            limits={},
            wiring={},
            unconfirmed=line,
        )
        if family is not TekMSO2000Family:
            drivers = load_drivers(None) | {family.model: family}
            monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
        clock = FakeClock()
        sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic, **options)
        tap = DeviceTap(sim)
        tap.rewrite = rewrite
        app = App(
            BenchConfig(units={"scope": unit}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": tap},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        session = srv.new_session()
        async with srv.running(app, session):
            await srv.settle(app)
            async with srv.connected(app, "2026-07-28", session) as client:
                yield client, sim, tap, app, clock

    return start


def accept_unsnapped_gain(tap):
    """Inject a scope that keeps all gain digits for offset precision tests."""

    def accept(wire):
        if wire.startswith("CH1:PRObe:GAIN "):
            tap.device.channels["CH1"].gain = float(wire.split()[1])

    tap.after = accept


async def read(client, tool="scope_status"):
    result = await client.call_tool(tool, {})
    assert not result.is_error, srv.text(result)
    return result.structured_content
