"""An instrument on a network port of its own: the 34461A, through the real service, the real
transport and a pretend port."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.sim.keysight34461a import Sim34461A
from beamfind.sim.vxi11 import SimGateway
from tests.conftest import FakeClock
from tests.test_adapter_asks import OnTheBus
from tests.test_server import connected, new_session, running, settle
from tests.test_setup_tools import text

pytestmark = pytest.mark.anyio

ADDRESS, PORT, SERIAL = "192.0.2.20", "inst0", "MY1234567"
ENTRY = f"""
[units.meter]
driver = "keysight34461a"
address = "{ADDRESS}"
instrument_serial = "{SERIAL}"
current_jack = "none"
unconfirmed = true
wiring_date = 2026-12-26
wiring = {{ volts = "nothing", current = "nothing", vm_comp = "nothing" }}
"""


def on_a_port(clock, serial=SERIAL):
    meter = OnTheBus(Sim34461A(clock.monotonic, serial=serial), clock)
    server = SimGateway({PORT: meter}, clock=clock.monotonic, sleep=clock.sleep)
    return SimpleNamespace(clock=clock, meter=meter, server=server)


@asynccontextmanager
async def bench(tmp_path):
    b = on_a_port(FakeClock())
    path = tmp_path / "bench.toml"
    path.write_text(f'state_dir = "{tmp_path / "state"}"\n{ENTRY}')
    b.app = daemon.build_app(
        path,
        drivers_dir=tmp_path / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"meter": b.server},
        monotonic=b.clock.monotonic,
        boot=b.clock.monotonic,
        sleep=b.clock.sleep,
        wall=b.clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(b.app, session), connected(b.app, "legacy", session) as client:
        await settle(b.app)

        async def call(name, **arguments):
            result = await client.call_tool(name, arguments)
            await settle(b.app)
            return result

        b.call = call
        yield b


@pytest.mark.parametrize("before", ["a power cycle", "a lost reply"])
@pytest.mark.parametrize("there", ["another model", "another serial number"])
async def test_another_one_at_the_address_gets_only_the_question(
    tmp_path, there, before
):
    async with bench(tmp_path) as b:
        assert not (await b.call("meter_status")).is_error
        if before == "a lost reply":
            b.meter.sim.lost = "FUNC"
            assert (await b.call("meter_status")).is_error
        else:
            b.server.hang_up()
        other = on_a_port(b.clock, serial="MY7654321").meter
        if there == "another model":
            other.sim.identity = f"RIGOL TECHNOLOGIES,DS1104Z,{SERIAL},00.04.04"
        b.server.devices[PORT] = other
        for asked in (1, 2):
            refused = await b.call("meter_status")
            assert refused.is_error and other.heard == ["*IDN?"] * asked
        shown = "DS1104Z" if there == "another model" else "MY7654321"
        assert shown in text(refused), text(refused)


@pytest.mark.parametrize("meanwhile", ["nothing", "locked", "off and on", "off"])
async def test_between_calls_the_port_is_free_and_the_next_one_finds_it(
    tmp_path, meanwhile
):
    """``off and on``: the connection is dead and nobody has said so."""
    async with bench(tmp_path) as b:
        assert not (await b.call("meter_status")).is_error
        assert not any(s.links or s.locks for s in b.server.connections if not s.closed)
        b.meter.heard.clear()
        if meanwhile == "locked":
            b.server.locked_by_another.add(PORT)
        if meanwhile == "off and on":
            b.server.spoil = lambda answer: None
        if meanwhile == "off":
            b.server.reachable = False
            b.server.hang_up()
        status = await b.call("meter_status")
        said = text(status)
        if meanwhile in ("nothing", "off and on"):
            assert not status.is_error, said
            asked = meanwhile == "off and on"
            assert b.meter.heard.count("*IDN?") == asked
            assert b.meter.heard[0] == "*IDN?" or not asked
        else:
            assert status.is_error and not b.meter.heard, said
            tells = "in use" if meanwhile == "locked" else f"menu shows {ADDRESS}"
            assert tells in said and "ncertain" not in said, said
