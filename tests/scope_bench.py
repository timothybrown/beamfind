"""One scope that doesn't count its records, as simulated, behind the whole server."""

from contextlib import asynccontextmanager

import test_server as srv
from conftest import FakeClock
from scope.conformance import DeviceTap

from beamfind import app as app_module
from beamfind.app import App
from beamfind.config import BenchConfig


@asynccontextmanager
async def scope_bench(tmp_path, unit, family, make_sim, patch):
    """``call`` asks a tool for its result, or for the text of its error. A family that
    the loader doesn't offer yet is there all the same."""
    drivers = app_module.load_drivers(None) | {family.model: family}
    patch.setattr(app_module, "load_drivers", lambda drivers_dir: drivers)
    clock = FakeClock()
    sim = make_sim(clock.monotonic)
    sim.reply_delay_s = 0.001
    tap = DeviceTap(sim)
    app = App(
        BenchConfig(units={"scope": unit}, state_dir=tmp_path),
        simulate=True,
        sims={"scope": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        async with srv.connected(app, "2026-07-28", session) as client:

            async def call(tool, fails=False, **args):
                out = await client.call_tool(tool, args)
                assert out.is_error is fails, srv.text(out)
                return srv.text(out) if fails else out.structured_content

            yield call, sim, tap, app, clock


def scope_unit(unit_config, family):
    return unit_config(
        name="scope",
        driver=family.model,
        usb_serial="1234567",
        instrument_serial="1234567",
        limits={},
        wiring={},
        unconfirmed=True,
    )
