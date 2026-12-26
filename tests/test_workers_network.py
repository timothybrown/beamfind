"""The worker over a network: the VXI-11 transport and its pretend server. What differs
from a USB instrument is how a connection is lost, found again and reported."""

import pytest
from conftest import FakeClock, FakeDriver
from test_workers import READER, Bench, mini_catalog, send_volts

from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.base import AmbiguousIO, NotSent
from beamfind.transports.vxi11 import Vxi11Transport
from beamfind.workers import Health

pytestmark = pytest.mark.anyio


class Plain(FakeDriver):
    """A confirmed instrument with no outputs, so no stop could end a quarantine."""

    output_bearing = False


def volts(ctx):
    return ctx.query("source.voltage")


@pytest.fixture
async def network(tmp_path, unit_config):
    """A worker on an instrument behind an adapter, connected, and its server."""
    clock = FakeClock()
    device = SimAnswerer({b"VOLTAGE?\n": b"5\n"})
    server = SimGateway({"gpib0,1": device}, clock=clock.monotonic, sleep=clock.sleep)
    bench = Bench(
        tmp_path,
        unit_config(),
        catalog=mini_catalog(verified=frozenset({"source.voltage"})),
        clock=clock,
        driver=Plain(),
        transport=Vxi11Transport(
            "192.0.2.10", "gpib0,1", connect=server.connect, clock=clock.monotonic
        ),
    )
    bench.worker.start()
    assert await ask(bench) == "5"
    yield bench, server, device
    await bench.worker.stop(drain_s=1)


async def ask(bench, fn=volts, *, writes=False):
    return await bench.run(fn, authority=READER, writes=writes)


async def test_a_lost_reply_is_reported_and_the_next_call_opens_a_new_connection(
    network,
):
    bench, server, device = network

    def opened(answer):  # the link, and then the message's own answer is lost
        server.spoil = lambda answer: None
        return answer

    server.spoil = opened
    with pytest.raises(AmbiguousIO) as lost:
        await ask(bench)
    assert bench.worker.state.health is Health.ABSENT
    report = "\n".join(lost.value.fault.lines())
    assert "connection: 192.0.2.10 gpib0,1" in report
    assert "switched on and connected" in report and "bench_safe" not in report
    for word in ("USB", "device node", "kernel"):
        assert word not in report, word
    asked = len(device.heard)
    assert await ask(bench) == "5"
    assert len(device.heard) == asked + 1  # nothing was repeated
    assert bench.worker.state.health is Health.OK


async def test_a_set_that_never_left_is_not_called_uncertain(network):
    bench, server, device = network

    def report(ctx):
        with ctx.report_writes_on_error():
            send_volts(5)(ctx)

    server.locked_by_another.add("gpib0,1")
    with pytest.raises(NotSent, match="none of it reached the instrument") as refused:
        await ask(bench, report, writes=True)
    server.locked_by_another.clear()
    server.reachable = False
    server.hang_up()
    with pytest.raises(Exception, match="no VXI-11 connection") as gone:
        await ask(bench, report, writes=True)
    for error in (refused.value, gone.value):
        assert "Delivery uncertain" not in "\n".join(getattr(error, "__notes__", ()))
    assert not [c for c in bench.commands() if c["command"] == "VOLTAGE 5"]
    assert not any(wrote for *_, wrote in bench.calls_to("finished"))
    assert device.heard == [b"VOLTAGE?\n"]


async def test_a_connection_that_died_while_idle_is_opened_again_within_the_call(
    network,
):
    bench, server, device = network
    server.hang_up()
    await ask(bench, send_volts(5), writes=True)
    assert device.heard[1:] == [b"VOLTAGE 5\n"]
    [note] = [
        n["detail"]["notice"]
        for n in bench.events("notice")
        if "notice" in n["detail"] and "reopen" in n["detail"]["notice"]
    ]
    assert "lost the connection to supply" in note and "USB" not in note
