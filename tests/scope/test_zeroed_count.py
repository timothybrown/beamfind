"""A scope whose count is set to 0 before RUN, since a fast record can be over before the
first look at it, and one behind a network adapter, whose bus others use too. Both are the
simulated Tektronix with a count like a TDS 784C's (bench 2026-12-25): no lag in Sample,
and with the scope stopped only a channel's position zeroes it."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import test_server as srv
from scope.bench import scope_bench  # noqa: F401 - the bench fixture
from scope.made_up import OnABus, Zeroing

from beamfind import app as app_module
from beamfind.app import App
from beamfind.config import BenchConfig, UnitConfig
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope import watch
from beamfind.scope.types import RecordPlace
from beamfind.sim.tek_mso2000 import LINE, Signal, SimMSO2000
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.test_adapter_asks import OnTheBus

pytestmark = pytest.mark.anyio

RUN, STOP = "ACQuire:STATE RUN", "ACQuire:STATE STOP"
COUNT, MOVE = "ACQuire:NUMACq?", "CH1:POSition "
PROMPT = {
    "zero_lag_s": 0,
    "reset_lag_s": 0,
    "count_lag_s": 0,
    "late_count_s": 0,
    "stale_s": 0.12,
    "fill_s": 0,
    "linger_s": 0,
}
ADDRESS, LINK, SERIAL = "192.0.2.10", "gpib0,3", "0123456789ABCDEF"


class Sim(SimMSO2000):
    moving = False
    behind_s = 0.17  # an Average's count

    def _setting_changed(self):
        if self.moving or self._acquiring is not None:
            super()._setting_changed()

    def _set_position(self, call):
        self.moving = True
        try:
            super()._set_position(call)
        finally:
            self.moving = False

    def _count_at(self, t, value, **how):
        late = self.behind_s if value and self.acq_mode == "AVE" else 0
        super()._count_at(t + late, value, **how)


@pytest.fixture(autouse=True)
def _its_count(monkeypatch):
    monkeypatch.setattr("scope.bench.SimMSO2000", Sim)


async def call(client, name, **arguments):
    result = await client.call_tool(f"scope_{name}", arguments)
    said = srv.text(result)
    return SimpleNamespace(
        bad=result.is_error, said=said, out=result.structured_content
    )


def a_fast_signal(sim):
    sim.signals["CH1"] = Signal("sine", 1.0, 1e5)
    sim.time_scale = 1e-6
    sim.trigger_source = "CH1"


@pytest.mark.parametrize("family", [Zeroing, TekMSO2000Family])
async def test_a_record_over_before_the_first_look_counts_if_the_count_was_zeroed(
    bench, family
):
    async with bench(family=family, **PROMPT) as (client, sim, tap, _, clock):
        a_fast_signal(sim)
        tap.after = lambda text: clock.sleep(0.005)  # what a message takes
        sim.acquire()  # an old record, with a count of 1 as the new one's will be
        old = sim.record.id
        for channel in ("CH1", "CH2"):  # the second one with a lease that has its setup
            took = await call(client, "capture", channels=[channel])
            if family is TekMSO2000Family:
                assert took.bad and "can't tell this record is new" in took.said
                return
            assert not took.bad, took.said
            assert sim.record.id > old and sim.record.complete
            old = sim.record.id
            sent = tap.received[: tap.received.index(RUN)]
            assert any(text.startswith(MOVE) for text in sent)
            assert sent[-3:] == [COUNT, COUNT, "ACQuire:STOPAfter SEQUENCE"]
            tap.received.clear()


@pytest.mark.parametrize("tool", ["capture", "arm"])
async def test_nothing_starts_unless_the_count_went_to_0(bench, monkeypatch, tool):
    monkeypatch.setattr(Zeroing, "writes_position", False)
    async with bench(family=Zeroing, **PROMPT) as (client, sim, tap, app, _):
        sim.acquire()
        old = sim.record.id
        refused = await call(client, tool, channels=["CH1"])
        assert refused.bad and "Nothing was started" in refused.said
        assert RUN not in tap.received and sim.record.id == old
        assert sim.trigger_mode == "AUTO" and app.drivers["scope"].pending_arm is None


@pytest.mark.parametrize("tool", ["capture", "arm"])
async def test_the_family_refuses_before_anything_is_written(bench, tool):
    """It goes by the channels that will be on, not by those that are."""
    async with bench(family=Zeroing, **PROMPT) as (client, sim, tap, _, _):
        sim.time_scale = 40e-9
        sim.channels["CH1"].on, sim.channels["CH2"].on = True, False
        tap.received.clear()
        refused = await call(client, tool, channels=["CH2"])
        assert refused.bad and "many acquisitions" in refused.said
        assert all("?" in text or text == "HEADer OFF" for text in tap.received)
        assert not sim.channels["CH2"].on
        alone = await call(client, "capture", channels=["CH1"], if_no_trigger="force")
        assert not alone.bad, alone.said


@pytest.mark.parametrize("tool", ["capture", "arm"])
async def test_the_family_says_how_the_record_lies(bench, monkeypatch, tool):
    """Eleven times as long as the screen, with little of it before the trigger."""
    monkeypatch.setattr(Zeroing, "place", RecordPlace(110.0, 0.1))
    async with bench(family=Zeroing, **PROMPT) as (client, sim, _, _, _):
        sim.time_scale = 1.0
        refused = await call(client, tool, channels=["CH1"])
        assert refused.bad and "over the 120 s limit" in refused.said
        how = {
            "capture": "12.5 s pre-trigger + 99 s fill",
            "arm": "99 s after the trigger",
        }
        assert how[tool] in refused.said


async def test_a_record_read_from_the_screen_says_what_its_count_does_not_show(bench):
    async with bench(family=Zeroing, **PROMPT) as (client, sim, tap, _, _):
        sim.trigger_source, sim.signals["CH1"] = "CH1", Signal("sine", 1.0, 5.0)
        assert not (await call(client, "capture", channels=["CH1"])).bad
        await call(client, "configure", channels={"CH2": {"enabled": True}})
        both = {"channels": ["CH1", "CH2"], "record": "on_screen"}
        shown = await call(client, "capture", **both)
        assert "turned on since then can hold an older record" in str(
            shown.out["warnings"]
        )
        # An Average cut short, whose count then passes for a whole one of fewer.
        sim.acq_mode, sim.num_avg, sim.time_scale = "AVE", 64, 1e-3

        def dies(text):
            if text == COUNT and sim.numacq >= 6:
                sim.signals["CH1"] = Signal()

        tap.after = dies
        cut = await call(client, "capture", channels=["CH1"], timeout_s=0)
        assert cut.bad and 4 < sim.numacq < 64, (cut.said, sim.numacq)
        shown = await call(client, "capture", channels=["CH1"], record="on_screen")
        assert "the average may be incomplete" in str(shown.out["warnings"])
        sim.num_avg = 4
        shown = await call(client, "capture", channels=["CH1"], record="on_screen")
        assert "Beamfind stopped an unfinished Single" in str(shown.out["warnings"])


@pytest.mark.parametrize("tool", ["capture", "fetch"])
async def test_a_setting_changed_at_the_panel_during_the_transfer_refuses_the_record(
    bench, tool
):
    """The count shows it only on the MSO2000. The settings would be another record's."""
    async with bench(family=Zeroing, **PROMPT) as (client, sim, tap, _, clock):
        sim.trigger_source = "CH1"
        if tool == "fetch":
            assert not (await call(client, "arm", channels=["CH1"])).bad
        sim.signals["CH1"] = LINE
        clock.sleep(1)

        def turned(text):
            if text == "WAVFrm?":
                sim.turn("CH1:SCAle", "2.0")

        tap.after = turned
        asked = {"channels": ["CH1"]} if tool == "capture" else {}
        took = await call(client, tool, **asked)
        assert took.bad and "CH1's volts_per_div changed since the" in took.said


@pytest.mark.parametrize(
    ("averages", "seconds_per_div", "later_s"), [(4, 0.2, 0), (2, 0.02, 1)]
)
async def test_an_average_whose_count_is_behind_is_no_restart(
    bench, averages, seconds_per_div, later_s
):
    """Its first record's, or its last one's if the signal comes after READY."""
    async with bench(family=Zeroing, **PROMPT) as (client, sim, tap, _, clock):
        sim.acq_mode, sim.num_avg = "AVE", averages
        sim.time_scale, sim.trigger_source = seconds_per_div, "CH1"
        started = []

        def comes(text):
            clock.sleep(0.01)
            if text == RUN:
                started.append(clock.now)
            if started and clock.now >= started[0] + later_s:
                sim.signals["CH1"] = LINE

        tap.after = comes
        took = await call(client, "capture", channels=["CH1"])
        assert not took.bad, took.said
        assert took.out["settings"]["acquisition"]["numacq"] == averages


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"quarantine_exit": "reenumeration"}, 'must be "safe": no USB link'),
        ({"no_class_requests": "a reason"}, "None for vid"),
    ],
)
def test_only_a_scope_on_usb_has_a_link_to_reset(changes, says):
    check_driver(OnABus)
    own = {"model": "wrong", "identity_sequence": IdentitySequence(), **changes}
    with pytest.raises(TypeError, match=says):
        check_driver(type("Wrong", (OnABus,), own))


@asynccontextmanager
async def on_a_bus(tmp_path, monkeypatch):
    clock = FakeClock()
    sim = Sim(clock=clock.monotonic, **PROMPT)
    scope = OnTheBus(sim, clock)
    adapter = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{SERIAL},1.0\n".encode()})
    server = SimGateway(
        {"inst0": adapter, LINK: scope}, clock=clock.monotonic, sleep=clock.sleep
    )
    drivers = load_drivers(None) | {OnABus.model: OnABus}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    unit = UnitConfig(
        name="scope",
        driver=OnABus.model,
        address=ADDRESS,
        link=LINK,
        gateway_serial=SERIAL,
        limits={},
        wiring={},
        wiring_date="2026-12-25",
    )
    app = App(
        BenchConfig(units={"scope": unit}, state_dir=tmp_path),
        simulate=True,
        sims={"scope": server},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    async with srv.running(app, session), srv.connected(app, "legacy", session) as c:
        await srv.settle(app)

        polls, poll = [], watch._poll

        def counted(*args):
            polls.append(clock.now)
            return poll(*args)

        monkeypatch.setattr(watch, "_poll", counted)

        async def passes(times):
            """The arm's watch gets its turn, this many times."""
            for _ in range(times):
                before = len(polls)
                clock.sleep(0.25)
                worker = app.workers["scope"]
                with worker._lock:
                    worker._wake()
                await srv.wait_for(lambda n=before: len(polls) > n and srv.idle(app))

        yield SimpleNamespace(
            app=app, client=c, sim=sim, scope=scope, clock=clock, passes=passes
        )


@pytest.mark.parametrize("ends", ["fetch", "fetch while it fills", "lease"])
async def test_nothing_is_asked_on_a_shared_bus_while_an_arm_waits(
    tmp_path, monkeypatch, ends
):
    async with on_a_bus(tmp_path, monkeypatch) as b:
        b.sim.trigger_source, b.sim.trigger_mode = "CH1", "AUTO"
        b.sim.time_scale = 1.0 if ends == "fetch while it fills" else 0.04
        armed = await call(b.client, "arm", channels=["CH1"])
        assert not armed.bad, armed.said
        b.scope.heard.clear()
        await b.passes(4)
        assert b.scope.heard == []
        if ends != "lease":
            b.sim.signals["CH1"] = LINE
            b.clock.sleep(1)
            fetched = await call(b.client, "fetch")
            assert not fetched.bad, fetched.said
            assert fetched.out["trigger"] == "triggered"
            # It was there at the first look, so nobody knows when it came.
            assert fetched.out["trigger_wall"] is None and fetched.out["bracket"]
            assert "asked the scope nothing between the arm" in fetched.said
        else:
            await b.client.call_tool("bench_release", {"instruments": ["scope"]})
            await b.passes(1)
            assert STOP in b.scope.heard
        assert b.app.drivers["scope"].pending_arm is None
        assert not b.sim.running and b.sim.trigger_mode == "AUTO"
        # A lost reply takes a new connection, and nothing else.
        handle = b.sim.handle
        b.sim.handle = lambda text: None if COUNT.encode() in text else handle(text)
        assert (await call(b.client, "status")).bad
        b.sim.handle = handle
        assert b.app.workers["scope"].state.health is Health.ABSENT
        assert not (await call(b.client, "status")).bad
