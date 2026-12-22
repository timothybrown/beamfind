"""A new Single on the simulated Tek, through MCP and the instrument worker."""

import asyncio
import logging
import shutil
import threading
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import pytest
import test_server as srv
from conftest import FakeClock
from scope.capture_observer import NOTE, Observer
from scope.conformance import SERIAL, DeviceTap

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope import captures
from beamfind.sim.keithley2230 import Sim2230
from beamfind.sim.tek_mso2000 import LINE, Signal, SimMSO2000
from beamfind.workers import Authority, Health

pytestmark = pytest.mark.anyio
RUN = "ACQuire:STATE RUN"
STOP = "ACQuire:STATE STOP"
STATE = "ACQuire:STATE?"
COUNT = "ACQuire:NUMACq?"
TRIGGER = "TRIGger:STATE?"
FORCE = "TRIGger FORCE"
WAVE = "WAVFrm?"
LINES = [f"D{n}" for n in range(16)]
FORCING = {"timeout_s": 0, "if_no_trigger": "force"}
NOT_NEW = "can't tell this record is new"
PANEL = "the panel was used during the fetch"


class Rig:
    def __init__(self, app, client, sim, tap, clock, session, monkeypatch):
        self.app, self.client, self.sim, self.tap = app, client, sim, tap
        self.clock, self.session = clock, session
        self.store = app.capture_store
        self.driver = app.drivers["scope"]
        self.worker = app.workers["scope"]
        self.observer = Observer(app, sim, tap, clock, session, monkeypatch)
        self.mark = len(tap.received)

    @property
    def sent(self):
        return self.tap.received[self.mark :]

    def events(self, kind):
        return [e for e in self.sim.log if e.kind == kind]

    def after(self, command, action, *, when=lambda: True):
        def once(text):
            if text == command and when():
                self.tap.after = None
                action()

        self.tap.after = once

    def reply(self, command, value, *, when=lambda: True):
        self.tap.rewrite = lambda text: (
            (lambda _: value + b"\n") if text == command and when() else None
        )

    async def call(self, *, channels=None, refusal=None, **options):
        self.mark = len(self.tap.received)
        args = {"channels": ["CH4"] if channels is None else channels, **options}
        result = await self.client.call_tool("scope_capture", args)
        self.observer.check(args, result)
        if refusal is not None:
            assert result.is_error, result.structured_content
            assert refusal in srv.text(result), srv.text(result)
            assert not result.structured_content
            assert not list(self.store.root.glob(".staging/*"))
            return srv.text(result)
        assert not result.is_error, srv.text(result)
        return result.structured_content

    def unchanged(self):
        assert [cmd for cmd in self.sent if "?" not in cmd] == ["HEADer OFF"]
        assert "SET?" not in self.sent
        assert not self.events("run")

    def stopped(self):
        assert not self.sim.running
        assert self.sim.trigger_mode == "AUTO"
        assert STOP in self.sent[self.sent.index(RUN) :]
        assert "TRIGger:A:MODe AUTO" in self.sent[self.sent.index(RUN) :]

    def quiet(self):
        self.sim.trigger_source = "CH4"

    def average(self, n=4):
        self.sim.time_scale = 0.001
        self.sim.acq_mode = "AVE"
        self.sim.num_avg = n

    def digital(self, *lines):
        """Turn these lines on. Every line stays low but D0, which rises 1000
        samples after READY and triggers, and D9, which rises 500 samples later."""
        for name, line in self.sim.lines.items():
            line.on = name in lines
            self.sim.set_digital_signal(name, ())
        self.sim.set_digital_signal("D0", ((1000, 3.3),))
        self.sim.set_digital_signal("D9", ((1500, 3.3),))
        self.sim.trigger_source = "D0"


@pytest.fixture
def bench(tmp_path, unit_config, monkeypatch):
    unit = unit_config(
        name="scope",
        driver=TekMSO2000Family.model,
        usb_serial=SERIAL,
        instrument_serial=SERIAL,
        limits={},
        wiring={},
    )

    @asynccontextmanager
    async def start(*, supply=False, **options):
        clock = FakeClock()
        sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic, **options)
        tap = DeviceTap(sim)
        units = {"scope": unit}
        sims = {"scope": tap}
        if supply:
            sims["supply"] = Sim2230(clock=clock.monotonic)
            units["supply"] = unit_config()
        app = App(
            BenchConfig(units=units, state_dir=tmp_path),
            simulate=True,
            sims=sims,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        session = srv.new_session()
        async with srv.running(app, session):
            await srv.settle(app)
            async with srv.connected(app, "2026-07-28", session) as client:
                yield Rig(app, client, sim, tap, clock, session, monkeypatch)

    return start


async def test_capture_triggered_on_line(bench):
    async with bench() as r:
        data = await r.call()
        spec = r.app.registry.get("scope_capture")
        assert spec.effect == Effect.CONFIGURE and spec.always_load and not spec.marked
        assert data["trigger"] == "triggered"
        assert data["bracket"] is None and data["stimulus"] is None
        assert data["channels_turned_on"] == []
        assert data["settings"]["trigger"]["mode"] == "normal"
        assert data["settings"]["acquisition"]["numacq"] == 1
        assert data["summaries"]["CH4"]["points"] == 125000
        assert len(data["previews"]["CH4"]["max"]) == 100
        assert r.sim.record.complete and not r.sim.record.untriggered
        assert r.sim.record.end_t - r.events("run")[0].t <= data["waited_s"] < 2.2
        assert r.sent[0] == "HEADer OFF"
        assert r.sent.index("SET?") < r.sent.index(STOP) < r.sent.index(RUN)
        r.stopped()


@pytest.mark.parametrize(
    "args",
    [
        {"channels": []},
        {"channels": ["CH1", "CH1"]},
        {"channels": ["CH3"]},
        {"channels": ["CH5"]},
        {"timeout_s": 61},
        {"timeout_s": -1},
        {"timeout_s": True},
        {"record": "on_screen", "timeout_s": 10},
        {"channels": ["D0", "D0"]},
        {"channels": ["digital", "digital"]},
        {"channels": ["digital", "D0"]},
        {"channels": ["D16"]},
        # Twenty names are every input there is.
        {"channels": ["CH1", "CH2", "CH3", "CH4", *LINES, "digital"]},
    ],
)
async def test_local_refusal_sends_nothing(bench, args):
    async with bench(model="MSO2022B", channels=2) as r:
        message = await r.call(**({"channels": ["CH1"]} | args), refusal="")
        assert "unknown tool" not in message.lower()
        if "record" in args:
            assert "timeout_s" in message and "on_screen" in message
        assert r.sent == []


async def test_capture_after_a_completed_single_ignores_the_stale_trig(bench):
    async with bench(stale_s=1.4, linger_s=5) as r:
        await r.call()
        assert r.sim.trigger_state == "TRIG"
        r.quiet()
        data = await r.call(**FORCING)
        assert data["trigger"] == "forced"
        assert r.events("force")[0].t - r.events("run")[-1].t >= 1.7 - 1e-6
        assert r.sim.record.id == 2


async def test_capture_timeout_returns_nothing_and_stops(bench):
    async with bench() as r:
        r.quiet()
        await r.call(refusal="no trigger in 10 s; scope stopped; nothing captured")
        assert WAVE not in r.sent and FORCE not in r.sent
        assert r.store.list() == []
        assert not r.sim.record.complete
        assert r.sim.record.end_t - r.events("run")[0].t == pytest.approx(
            11.7, abs=0.101
        )
        r.stopped()


@pytest.mark.parametrize("stale", [1.4, 10])
async def test_capture_force_waits_for_fresh_ready(bench, stale):
    async with bench(linger_s=5) as r:
        r.quiet()
        await r.call(timeout_s=1, refusal="no trigger")
        assert r.sim.trigger_state == "READY"
        r.sim.stale_s = stale
        assert (await r.call(**FORCING))["trigger"] == "forced"
        force = r.events("force")[0]
        assert force.t - r.events("run")[-1].t == pytest.approx(
            1.7 if stale == 1.4 else 3.7, abs=0.101
        )
        assert force.detail["outcome"] == "triggers"


async def test_force_label_even_if_signal_triggered_first(bench):
    async with bench() as r:
        r.quiet()

        def signal(text):
            if text == FORCE:
                r.sim.signals["CH4"] = LINE
                r.clock.sleep(0.03)

        r.tap.before = signal
        data = await r.call(**FORCING)
        assert r.events("force")[0].detail["outcome"] == "ignored"
        assert not r.sim.record.forced
        assert data["trigger"] == "forced"


@pytest.mark.parametrize("initial", [0, 1])
async def test_average_force_sends_one_per_missing_acquisition(bench, initial):
    # Bench, 2026-12-13: TRIG between forces in Average. Don't wait for READY again.
    async with bench() as r:
        r.average()
        r.quiet()
        if initial:
            r.sim.signals["CH4"] = LINE
            r.after(
                TRIGGER,
                lambda: r.sim.signals.__setitem__("CH4", Signal()),
                when=lambda: bool(r.sim.acquisitions),
            )
            r.sim.rearm_s = 0.2
        data = await r.call(timeout_s=2 if initial else 0, if_no_trigger="force")
        assert data["trigger"] == "forced"
        forces = r.events("force")
        assert len(forces) == 4 - initial
        assert [e.t - forces[0].t for e in forces] == pytest.approx(
            [0.4 * i for i in range(4 - initial)]
        )
        assert r.store.get(data["capture_id"]).numacq == 4
        assert len([a for a in r.sim.acquisitions if a.forced]) == 4 - initial
        r.stopped()


async def test_partial_average_refused(bench):
    async with bench() as r:
        r.average()
        r.after(TRIGGER, r.sim.press_stop, when=lambda: bool(r.sim.acquisitions))
        await r.call(refusal=NOT_NEW)
        assert WAVE not in r.sent and r.store.list() == []
        assert not r.sim.record.complete
        r.stopped()


async def test_average_force_too_long_refused_before_arming(bench):
    async with bench() as r:
        r.average(512)
        message = await r.call(**FORCING, refusal="120")
        assert "512" in message and "204.4" in message
        r.unchanged()


async def test_average_force_reserves_five_seconds(bench):
    async with bench() as r:
        r.average()
        r.quiet()
        r.after(FORCE, lambda: r.clock.sleep(10))
        await r.call(**FORCING, refusal="5 s")
        assert r.sent.count(FORCE) == 1 and WAVE not in r.sent
        r.stopped()


async def test_reset_not_seen_refuses(bench):
    async with bench() as r:
        r.reply(COUNT, b"1", when=lambda: RUN in r.sent)
        await r.call(refusal=NOT_NEW)
        assert WAVE not in r.sent
        r.stopped()


async def test_count_lag_settles(bench):
    async with bench(count_lag_s=0.5) as r:
        await r.call()
        wave = r.events("waveform")[0]
        assert wave.t >= r.sim.record.end_t + 0.5
        assert r.sent.count(COUNT) > r.sent.count(TRIGGER)


async def test_panel_run_mid_fetch_refuses(bench):
    async with bench() as r:
        r.after(WAVE, r.sim.press_run)
        await r.call(channels=["CH4", "CH1"], refusal=PANEL)
        assert r.sent.count(WAVE) == 1 and r.store.list() == []
        r.stopped()


async def test_panel_knob_mid_wait_is_a_second_reset_and_refuses(bench):
    async with bench(count_lag_s=0.1) as r:
        r.average(16)
        r.after(
            TRIGGER, lambda: r.sim.turn("CH4:SCAle", "1"), when=lambda: r.sim.numacq > 0
        )
        await r.call(refusal=NOT_NEW)
        assert r.events("run")[-1].detail["restart"]
        assert WAVE not in r.sent
        r.stopped()


async def test_replacement_single_between_channels_refused_when_seen(bench):
    async with bench() as r:
        r.after(COUNT, r.sim.press_single, when=lambda: WAVE in r.sent)
        await r.call(channels=["CH1", "CH4"], refusal=PANEL)
        assert r.sent.count(WAVE) == 1
        r.stopped()


@pytest.mark.parametrize("action", ["cancel", "count", "last"])
async def test_refusal_and_cancel_restore_trigger_mode_and_stop(bench, action):
    async with bench() as r:
        if action == "count":
            r.reply(COUNT, b"2", when=lambda: RUN in r.sent and not r.sim.running)
            await r.call(refusal=NOT_NEW)
        elif action == "last":

            def replacement():
                r.sim.press_single()
                r.sim.press_stop()

            r.after(COUNT, replacement, when=lambda: WAVE in r.sent)
            await r.call(refusal=PANEL)
            assert r.sent.count(WAVE) == 1
            assert r.events("panel")[-1].t + 0.5 <= r.clock.now + 1e-6
        else:
            entered, resume = threading.Event(), threading.Event()

            def pause():
                entered.set()
                assert resume.wait(5)

            r.after(TRIGGER, pause)
            call = CallContext(
                r.session,
                r.app,
                Authority(r.session.token, r.session.label, "none"),
                None,
            )
            tool = r.app.registry.get("scope_capture")
            assert tool is not None
            args = {"channels": ["CH4"]}
            task = asyncio.create_task(tool.handler(call, tool.input_model(**args)))
            try:
                await srv.wait_for(entered.is_set)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                resume.set()
            await srv.settle(r.app)
            r.observer.check(args, None)
            assert r.sent.count(TRIGGER) == 1
            assert r.driver.stopped_single(r.worker.state.generation)
        assert r.store.list() == [] and not list(r.store.root.glob(".staging/*"))
        r.stopped()


async def test_stopped_single_lifetime(bench):
    async with bench() as r:
        generation = r.worker.state.generation
        r.quiet()
        await r.call(timeout_s=0, refusal="no trigger")
        assert r.driver.stopped_single(generation)
        assert not r.driver.stopped_single(generation + 1)
        r.sim.acq_mode = "PEAK"
        await r.call(refusal="PEAK")
        assert r.driver.stopped_single(generation)
        r.sim.acq_mode = "SAM"
        r.sim.trigger_source = "LINE"
        r.after(WAVE, r.sim.press_run)
        await r.call(refusal=PANEL)
        assert not r.driver.stopped_single(generation)


async def test_capture_turns_on_requested_channel_and_says_so(bench):
    async with bench() as r:
        data = await r.call(channels=["CH3", "CH4", "CH1"])
        assert data["channels_turned_on"] == ["CH3", "CH1"]
        assert [
            cmd for cmd in r.sent if cmd.startswith("SELect:") and "?" not in cmd
        ] == ["SELect:CH3 ON", "SELect:CH1 ON"]
        assert [r.sim.channels[c].on for c in r.sim.channel_names] == [
            True,
            False,
            True,
            True,
        ]


async def test_selection_unknown_is_not_off(bench):
    async with bench() as r:
        r.reply("SELect:CH2?", b"OFF?")
        await r.call(channels=["CH1", "CH2"], refusal="whether CH2 is on")
        r.unchanged()


@pytest.mark.parametrize("cause", ["disk", "slow"])
async def test_too_big_or_too_slow_refused_before_arming(bench, monkeypatch, cause):
    async with bench() as r:
        r.average()
        r.sim.record_length = 1000000
        if cause == "disk":
            monkeypatch.setattr(
                shutil, "disk_usage", lambda _: SimpleNamespace(free=12345)
            )
        message = await r.call(
            channels=list(r.sim.channel_names),
            timeout_s=60 if cause == "slow" else 0,
            refusal="120" if cause == "slow" else "12345",
        )
        if cause == "disk":
            assert str(4 * (1250000 * 2 + 65536)) in message
        else:
            # 135.92 s plus three 10 ms records and three 60 ms rearms.
            assert "1250000" in message and "60 s timeout" in message
            assert "capture needs 136.13 s" in message
            assert (
                "0.03 s for the 3 records after the first + 0.18 s to rearm" in message
            )
        r.unchanged()


async def test_busy_marker_written_synced_and_cleared(bench):
    async with bench() as r:
        await r.call(channels=["CH1", "CH4"])
        assert [m["type"] for m in r.observer.history.journal_events] == [
            "busy",
            "busy_cleared",
        ] * 2
        assert r.app.journal.busy_until("scope") is None


@pytest.mark.parametrize("average", [False, True])
async def test_published_data_equals_sim_record(bench, average):
    async with bench() as r:
        if average:
            r.average()
        r.sim.signals["CH1"] = Signal("sine", 0.3, 3000)
        channels = ["CH1", "CH2", "CH3", "CH4"]
        data = await r.call(channels=channels)
        key = data["capture_id"]
        record = r.store.get(key)
        assert list(record.channels) == channels
        for ch in channels:
            codes = r.sim._record_codes(r.sim.record, ch)
            actual = r.store.load(key, ch)
            assert actual.tobytes()[:: 2 if average else 1] == codes
            if average:
                assert not any(actual.tobytes()[1::2])
            settings = record.channels[ch].settings
            assert settings["rails"] == ([-32257, 32257] if average else [-127, 127])
            assert settings["sentinel_codes"] == []
        assert record.averages == (4 if average else None)
        assert record.settings == data["settings"]
        info = await r.client.call_tool("capture_info", {"capture_id": key})
        assert not info.is_error
        for ch in channels:
            assert (
                info.structured_content["channels"][ch]["summary"]
                == data["summaries"][ch]
            )
            assert (
                info.structured_content["channels"][ch]["preview"]
                == data["previews"][ch]
            )


async def test_triggered_result_carries_the_panel_note(bench):
    async with bench() as r:
        data = await r.call()
        assert data["notes"].count(NOTE) == 1
        assert NOTE in r.store.get(data["capture_id"]).notes


async def test_panel_single_while_waiting_is_a_restart(bench):
    async with bench() as r:
        r.quiet()
        r.after(
            TRIGGER, r.sim.press_single, when=lambda: r.sim.trigger_state == "READY"
        )
        await r.call(refusal=NOT_NEW)
        assert WAVE not in r.sent
        r.stopped()


async def test_panel_force_is_labelled_triggered_with_the_note(bench):
    async with bench() as r:
        r.quiet()
        r.after(TRIGGER, r.sim.press_force, when=lambda: r.sim.trigger_state == "READY")
        data = await r.call()
        assert r.sim.record.force_origin == "panel" and FORCE not in r.sent
        assert data["trigger"] == "triggered" and NOTE in data["notes"]


async def test_panel_auto_mid_wait_at_roll_timebase_refused(bench):
    async with bench() as r:
        r.quiet()
        r.after(
            TRIGGER,
            lambda: r.sim.turn("TRIGger:A:MODe", "AUTO"),
            when=lambda: r.sim.trigger_state == "READY",
        )
        await r.call(
            refusal="the trigger mode was changed at the panel during the capture, so how this record was triggered is unknown"
        )
        # The wait reads the mode and refuses before the panel's roll completes.
        assert WAVE not in r.sent and r.sim.record.untriggered
        r.stopped()


def test_mode_change_does_not_show_armed_below_roll():
    clock = FakeClock()
    sim = SimMSO2000(clock=clock.monotonic, serial=SERIAL)
    sim.trigger_source = "CH4"
    sim.time_scale = 0.001
    sim.trigger_mode = "NORM"
    sim.press_single()
    clock.sleep(2)
    assert sim.trigger_state == "READY"
    sim.turn("TRIGger:A:MODe", "AUTO")
    clock.sleep(1.41)
    assert sim.trigger_state != "ARMED"


@pytest.mark.parametrize("count,finishes", [(1, True), (2, True), (2, False)])
async def test_slow_timebase_trigger_still_filling_waits_and_says_so(
    bench, count, finishes
):
    async with bench() as r:
        if count == 2:
            r.average(2)
        r.quiet()
        r.sim.time_scale = 1

        def signal(cmd):
            if cmd != TRIGGER or not r.sim.running:
                return
            if r.clock.now - r.events("run")[0].t >= 7.3:
                r.sim.signals["CH4"] = (
                    LINE if finishes or not r.sim.acquisitions else Signal()
                )

        r.tap.after = signal
        if finishes:
            data = await r.call(timeout_s=1)
            assert data["waited_s"] >= 12.3 + 10 * (count - 1)
            assert data["trigger"] == "triggered" and data["trigger_wall"] is not None
            assert data["settings"]["acquisition"]["numacq"] == count
        else:
            await r.call(
                timeout_s=1,
                refusal="the scope triggered but the record didn't complete in time",
            )
            assert WAVE not in r.sent
        r.stopped()


async def test_not_enough_time_left_before_a_transfer_stops_and_refuses(bench):
    async with bench() as r:
        r.after(COUNT, lambda: r.clock.sleep(19), when=lambda: WAVE in r.sent)
        await r.call(
            channels=["CH1", "CH4"], refusal="not enough time left to fetch CH4 safely"
        )
        assert r.sent.count(WAVE) == 1
        r.stopped()


@pytest.mark.parametrize("query", [STATE, COUNT, TRIGGER])
async def test_unknown_state_reply_during_a_wait_quarantines(bench, query):
    async with bench() as r:
        previous = r.worker.state.generation
        r.reply(query, b"?", when=lambda: RUN in r.sent and r.sim.connection == 0)
        await r.call(refusal="while waiting")
        assert r.worker.state.generation > previous
        original = [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ]
        assert original[-1] == query
        assert len(r.events("reauthorize")) == 1


async def test_other_acquisition_mode_refused_before_arming(bench):
    async with bench() as r:
        r.sim.acq_mode = "PEAKDETECT"
        await r.call(refusal="PEAKDETECT")
        r.unchanged()


@pytest.mark.parametrize(
    "query",
    [
        "HORizontal:RECOrdlength?",
        "HORizontal:SCAle?",
        "ACQuire:NUMAVg?",
        "TRIGger:A:MODe?",
    ],
)
async def test_unreadable_preflight_refuses_without_changes(bench, query):
    async with bench() as r:
        r.average()
        r.reply(query, b"??")
        await r.call(channels=["CH1"], refusal="couldn't read")
        r.unchanged()


async def test_optional_settings_stay_unknown(bench):
    async with bench() as r:
        r.tap.rewrite = lambda cmd: (
            (lambda _: b"garbled\n") if cmd in {"CH4:SCAle?", "CH4:OFFSet?"} else None
        )
        data = await r.call()
        for key in ("volts_per_div", "offset_v"):
            assert data["summaries"]["CH4"][key] is None
            assert r.store.get(data["capture_id"]).channels["CH4"].settings[key] is None


async def test_capture_prunes_expired_and_over_budget_first(bench, monkeypatch, caplog):
    async with bench() as r:
        expired = (await r.call())["capture_id"]
        r.clock.sleep(100)
        old = (await r.call())["capture_id"]
        r.store._max_age_s = 50
        r.store._max_total_bytes = 1
        caplog.set_level(logging.INFO)
        checked = []
        check = r.store.check_space

        def space(size):
            assert r.store.list() == []
            assert expired in caplog.text and old in caplog.text
            checked.append(size)
            check(size)

        monkeypatch.setattr(r.store, "check_space", space)
        await r.call()
        assert checked == [125000 + 65536]


async def test_capture_prune_runs_on_the_capture_limiter(bench, monkeypatch):
    async with bench(supply=True) as r:
        entered, resume = threading.Event(), threading.Event()
        prune = r.store.prune
        thread = []

        def stall():
            thread.append(threading.current_thread())
            entered.set()
            assert resume.wait(5)
            return prune()

        monkeypatch.setattr(r.store, "prune", stall)
        assert r.app.registry.get("scope_capture")
        task = asyncio.create_task(r.call())
        try:
            await srv.wait_for(entered.is_set)
            assert r.app.capture_read_limiter.borrowed_tokens == 1
            assert thread[0] != threading.current_thread()
            assert r.worker.state.busy is None and not r.sent
            supply = r.app.sims["supply"]
            for tool in ("supply_status", "supply_output_off", "bench_safe"):
                if tool != "supply_status":
                    # Start each turn-off with an independently live output.
                    supply.channels["CH1"].enabled = supply.master = True
                    assert supply.live() == {"CH1"}
                result = await r.client.call_tool(tool, {})
                assert not result.is_error, srv.text(result)
                if tool != "supply_status":
                    assert supply.live() == set()
            assert not task.done()
        finally:
            resume.set()
            await task


async def test_capture_prune_never_takes_a_read_capture(bench):
    async with bench() as r:
        key = (await r.call())["capture_id"]
        r.store._max_total_bytes = 0
        with r.store.reader(key):
            await r.call()
            assert len(r.store.load(key, "CH4")) == 125000
        await r.call()
        assert not (r.store.root / key).exists()


async def test_restore_rewrites_data_and_next_capture_sets_it_all(bench):
    async with bench() as r:
        r.sim.data_source = "CH1"
        r.sim.data_width = 2
        r.sim.data_start = 25
        r.sim.data_stop = 1000
        r.sim.data_composition = "SINGULAR_YT"
        for attempt in range(2):
            if attempt:
                [setup] = r.driver.setups.list("scope")
                args = {"setup_id": setup.id}
                result = await r.client.call_tool("scope_setup_restore", args)
                r.observer.check(args, result, "scope_setup_restore")
                assert not result.is_error, srv.text(result)
                assert r.sim.data_start == 25 and r.sim.data_stop == 1000
            await r.call()
            assert [
                cmd for cmd in r.sent if cmd.startswith("DATa:") and "?" not in cmd
            ] == [
                "DATa:SOUrce CH4",
                "DATa:COMPosition COMPOSITE_YT",
                "DATa:RESOlution FULL",
                "DATa:ENCdg RIBINARY",
                "DATa:WIDth 1",
                "DATa:STARt 1",
                "DATa:STOP 125000",
            ]


@pytest.mark.parametrize(
    ("field", "index", "value"),
    [
        ("WFID", 5, b'"Ch2, DC coupling"'),
        ("YMULT", 13, b"0"),
        ("XINCR", 9, b"1e-18"),
        ("XINCR", 9, b"1"),
        ("YOFF", 14, b"128"),
        ("YOFF", 14, b"-129"),
    ],
)
async def test_well_formed_wrong_transfer_refused_without_poison(
    bench, field, index, value
):
    async with bench() as r:

        def rewrite(reply):
            fields, block = reply.split(b";#", 1)
            fields = fields.split(b";")
            fields[index] = value
            return b";".join(fields) + b";#" + block

        r.tap.rewrite = lambda cmd: rewrite if cmd == WAVE else None
        await r.call(refusal=field)
        assert r.worker.state.health == Health.OK and not r.events("reauthorize")
        assert r.store.list() == []
        r.stopped()


async def test_exact_deadline_and_size_for_average(bench, monkeypatch):
    async with bench() as r:
        r.average(4)
        r.quiet()
        lengths = []
        times = []
        start = r.clock.now
        space = r.store.check_space

        def observed(size):
            lengths.append(size)
            space(size)

        monkeypatch.setattr(r.store, "check_space", observed)
        stop = r.driver.stop

        def stopping(ctx):
            times.append(ctx.deadline - start)
            return stop(ctx)

        monkeypatch.setattr(r.driver, "stop", stopping)
        await r.call(channels=["CH4", "CH2"], timeout_s=2, if_no_trigger="force")
        assert lengths == [2 * (250000 + 65536)]
        assert times[0] == pytest.approx(
            5 + 2 + 1.505 + 0.005 + 3 * 500000 / 505000 + 10 + 1.2
        )


@pytest.mark.parametrize("limit", [0.0, 0.5, 2.1])
async def test_count_settle_is_bounded(bench, limit):
    async with bench(count_lag_s=limit) as r:
        if limit > 2:
            await r.call(refusal=NOT_NEW)
            assert WAVE not in r.sent
        else:
            await r.call()


@pytest.mark.parametrize(
    ("states", "ready", "triggered"),
    [
        ([(1, 1, "saved"), (1, 1, "triggered"), (1, 0, "triggered")], False, False),
        ([(1, 0, "triggered"), (1, 0, "saved")], False, False),
        ([(1, 0, "armed"), (1, 0, "triggered")], False, True),
        ([(1, 0, "triggered"), (0, 0, "saved")], False, True),
        ([(1, 1, "armed"), (0, 1, "triggered")], False, False),
        ([(1, 0, "armed"), (1, 0, "ready")], True, False),
    ],
)
async def test_readiness_history(bench, states, ready, triggered):
    from beamfind.scope.capture import CaptureSequence, wait_ready

    async with bench() as r:
        index = 0

        def reply(text):
            nonlocal index
            running, count, status = states[index]
            wire = {
                "armed": "ARMED",
                "triggered": "TRIG",
                "saved": "SAV",
                "ready": "READY",
            }[status]
            value = {STATE: str(running), COUNT: str(count), TRIGGER: wire}.get(text)
            if text == TRIGGER:
                index = min(len(states) - 1, index + 1)
            if value is not None:
                return lambda _: (value + "\n").encode()

        r.tap.rewrite = reply

        def run(ctx):
            seq = CaptureSequence(r.driver, ctx, ctx.clock())
            return wait_ready(seq, pretrigger_s=1.7, deadline=ctx.clock() + 0.3)

        result = await r.worker.submit(
            run,
            label="test",
            authority=Authority(r.session.token, r.session.label, "none"),
            writes=False,
            deadline_s=2,
        )
        assert result.ready is ready and result.triggered_first is triggered
        assert result.reset_seen is any(count == 0 for _, count, _ in states)
        assert (result.ready_wall is not None) == ready


async def test_signal_during_force_readiness_gets_post_trigger_fill(bench):
    # At the deadline the previous READY is still visible. As soon as that
    # word changes the signal has already arrived. No force is needed.
    async with bench(stale_s=1.8) as r:
        r.sim.trigger_state = "READY"
        data = await r.call(**FORCING)
        assert data["trigger"] == "triggered" and FORCE not in r.sent
        assert r.sim.record.complete
        r.stopped()


async def test_panel_single_seen_by_cleanup_refuses(bench):
    async with bench() as r:
        r.after(
            COUNT,
            r.sim.press_single,
            when=lambda: (
                WAVE in r.sent and r.sent[r.sent.index(WAVE) :].count(COUNT) == 2
            ),
        )
        await r.call(refusal=PANEL)
        assert r.driver.stopped_single(r.worker.state.generation)
        assert r.store.list() == []
        r.stopped()


async def test_unreadable_stop_confirmation_still_restores_mode(bench):
    async with bench() as r:
        r.reply(STATE, b"?", when=lambda: r.sent.count(STOP) == 2)
        await r.call(refusal="couldn't confirm")
        r.stopped()


async def test_preflight_rejects_unreadable_run_state_before_writes(bench):
    async with bench() as r:
        r.reply(STATE, b"?", when=lambda: STOP not in r.sent)
        await r.call(refusal="couldn't read")
        r.unchanged()


async def test_average_count_resets_between_forces(bench):
    async with bench(count_lag_s=0.01, reset_lag_s=0.1) as r:
        r.average(8)
        r.quiet()
        r.after(FORCE, r.sim.press_single, when=lambda: r.sent.count(FORCE) == 2)
        await r.call(**FORCING, refusal=NOT_NEW)
        assert r.sent.count(FORCE) == 2 and WAVE not in r.sent
        r.stopped()


async def test_each_channel_has_its_own_pair_of_checks(bench):
    async with bench() as r:
        await r.call(channels=["CH4", "CH1"])
        first, second = [i for i, c in enumerate(r.sent) if c == WAVE]
        setup = [i for i, c in enumerate(r.sent) if c.startswith("DATa:SOUrce ")]
        assert r.sent[setup[0] - 3 : setup[0]] == [STATE, COUNT, "SELect:CH4?"]
        assert r.sent[first + 1 : setup[1]] == [
            STATE,
            COUNT,
            STATE,
            COUNT,
            "SELect:CH1?",
        ]
        assert r.sent[second + 1 : second + 5] == [STATE, COUNT, STATE, COUNT]
        reads = [e for e in r.events("command") if e.detail["text"] == COUNT]
        assert reads[-1].t - reads[-2].t == pytest.approx(0.5)


async def test_preexisting_panel_single_interrupted_by_capture(bench):
    async with bench() as r:
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        r.tap.drop = lambda cmd: cmd == RUN
        await r.call(refusal=NOT_NEW)
        assert r.driver.stopped_single(r.worker.state.generation)
        assert not r.sim.running and r.sim.trigger_mode == "NORM"


async def test_no_force_on_stale_trig_without_ready(bench):
    async with bench(stale_s=20) as r:
        r.quiet()
        r.sim.trigger_state = "TRIG"
        await r.call(**FORCING, refusal=NOT_NEW)
        assert FORCE not in r.sent and WAVE not in r.sent
        r.stopped()


async def test_ignored_single_setting_never_claims_a_record(bench):
    async with bench() as r:
        r.tap.drop = lambda text: text == "ACQuire:STOPAfter SEQUENCE"
        # A continuous Run can have count one when a panel Stop cuts off the
        # following screen. Even a stable count of one proves nothing then.
        r.after(TRIGGER, r.sim.press_stop, when=lambda: r.sim.numacq == 1)
        await r.call(refusal=NOT_NEW)
        assert WAVE not in r.sent and not r.sim.running
        assert not r.driver.stopped_single(r.worker.state.generation)


@pytest.mark.parametrize("which", ["mode", "select"])
async def test_writes_that_do_not_take_are_refused(bench, which):
    async with bench() as r:
        r.tap.drop = lambda text: (
            text == ("TRIGger:A:MODe NORMAL" if which == "mode" else "SELect:CH1 ON")
        )
        await r.call(channels=["CH1"], refusal="couldn't confirm")
        assert RUN not in r.sent and WAVE not in r.sent
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"


async def test_ambiguous_waveform_stops_all_io_on_that_connection(bench):
    async with bench() as r:
        r.reply(WAVE, b"unparseable")
        await r.call(refusal="WAVFrm?")
        assert r.events("reauthorize")
        assert [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ][-1] == WAVE
        assert r.app.journal.busy_until("scope") is None
        assert r.store.list() == []


async def test_prune_error_reaches_no_instrument(bench):
    async with bench() as r:
        r.store.root.mkdir()
        (r.store.root / ".trash").touch()
        await r.call(refusal=".trash")
        assert r.sent == []


async def test_garbled_trigger_mode_in_settings_does_not_claim_auto(bench):
    async with bench() as r:
        r.reply(
            "TRIGger:A:MODe?",
            b"?",
            when=lambda: (
                RUN in r.sent and not r.sim.running and r.sent.count(STOP) == 1
            ),
        )
        message = await r.call(refusal="couldn't read the trigger mode")
        assert "changed at the panel" not in message
        assert WAVE not in r.sent
        r.stopped()


async def test_single_warning_cleared_by_a_success(bench):
    async with bench() as r:
        r.quiet()
        await r.call(timeout_s=0, refusal="no trigger")
        generation = r.worker.state.generation
        assert r.driver.stopped_single(generation)
        await r.call(**FORCING)
        assert not r.driver.stopped_single(generation)
        assert r.worker.state.generation == generation


@pytest.mark.parametrize("count,timeout", [(16, 0.25), (32, 1), (64, 1)])
async def test_delayed_average_allows_time_between_records(bench, count, timeout):
    async with bench() as r:
        r.average(count)
        r.sim.time_scale = 4e-7
        r.sim.delay_time = 0.5
        r.sim.trigger_source = "CH1"
        r.sim.channels["CH1"].on = True
        r.sim.signals["CH1"] = Signal("sine", 1, 1e6)
        data = await r.call(channels=["CH1"], timeout_s=timeout)
        assert data["trigger"] == "triggered"
        assert r.store.get(data["capture_id"]).numacq == count


async def test_delayed_rearm_exceeds_worker_ceiling_before_writes(bench):
    async with bench() as r:
        r.average(128)
        r.sim.time_scale = 4e-7
        r.sim.delay_time = 0.7
        message = await r.call(timeout_s=1, refusal="120 s limit")
        assert "19.05 s to rearm" in message
        r.unchanged()


@pytest.mark.parametrize("delay,count", [(0.5, 128), (0, 256), (0.001, 128)])
async def test_average_allows_for_successive_line_crossings(bench, delay, count):
    async with bench() as r:
        r.average(count)
        r.sim.time_scale = 4e-7
        r.sim.delay_time = delay
        assert r.sim.trigger_source == "LINE"
        start = r.clock.now
        data = await r.call(timeout_s=0.25)
        assert r.clock.now - start < 120
        assert data["trigger"] == "triggered" and FORCE not in r.sent
        assert r.store.get(data["capture_id"]).numacq == count


async def test_average_stops_extending_when_progress_stalls(bench):
    async with bench(rearm_s=0.4) as r:
        r.average(32)
        r.sim.time_scale = 4e-7
        stalled = []

        def lose_signal():
            stalled.append(r.clock.now)
            r.sim.signals["LINE"] = Signal()

        r.after(COUNT, lose_signal, when=lambda: r.sim.numacq == 10)
        await r.call(timeout_s=0.25, refusal="didn't complete in time")
        [last_progress] = stalled
        last_poll = max(e.t for e in r.events("command") if e.detail["text"] == TRIGGER)
        assert last_poll - last_progress == pytest.approx(1 + 0.06 + 4e-6)
        assert WAVE not in r.sent
        r.stopped()


async def test_average_progress_preserves_transfer_time_at_the_ceiling(bench):
    async with bench(rearm_s=0.5) as r:
        r.average(256)
        r.sim.time_scale = 4e-7
        start = r.clock.now
        await r.call(
            channels=["CH1", "CH2", "CH3", "CH4"],
            timeout_s=0.25,
            refusal="didn't complete in time",
        )
        assert 90 < r.clock.now - start < 120 - 3 * 4 * 250000 / 505000
        assert WAVE not in r.sent
        r.stopped()


# --- The digital lines ----------------------------------------------------------------

# The observer's oracle compares every published word, time and line with the
# simulator's own record, so these tests check what the result says about them.

SHORTER = (
    'This would be the first "shorter_than" trigger seen on this scope: check that the'
    " record shows it."
)
ENDED = 'With "longer_than", the trigger is where the pattern ended.'
NOT_AVERAGED = "The digital lines aren't averaged"
OWN_TIMES = "Match them by time, never by sample number"


@pytest.mark.parametrize(
    ("trigger", "read", "said"),
    [
        (
            {"source": "D9", "slope": "rising"},
            {"type": "edge", "source": "D9", "slope": "rising"},
            [],
        ),
        (
            {"type": "pattern", "pattern": {"D9": "low", "D0": "high"}},
            {"type": "pattern", "pattern": "D0=high D9=low", "when": "true"},
            [],
        ),
        (
            {
                "type": "pattern",
                "pattern": {"D9": "low", "D0": "high"},
                "when": {"longer_than_s": 0.001},
            },
            {
                "type": "pattern",
                "pattern": "D0=high D9=low",
                "when": "longer_than 0.001",
            },
            [ENDED],
        ),
        (
            {
                "type": "pattern",
                "pattern": {"D9": "low", "D0": "high"},
                "when": {"shorter_than_s": 0.002},
            },
            {
                "type": "pattern",
                "pattern": "D0=high D9=low",
                "when": "shorter_than 0.002",
            },
            [SHORTER],
        ),
        (
            {
                "type": "state",
                "pattern": {"D9": "low"},
                "clock": {"line": "D0", "edge": "rising"},
            },
            {"type": "state", "pattern": "D9=low", "clock": "D0 rising"},
            [],
        ),
    ],
    ids=["edge", "pattern", "longer", "shorter", "state"],
)
async def test_capture_lines_alone_under_each_trigger(bench, trigger, read, said):
    async with bench() as r:
        r.digital("D9", "D0")
        r.sim.channels["CH4"].on = False
        result = await r.client.call_tool("scope_configure", {"trigger": trigger})
        r.observer.check({"trigger": trigger}, result, "scope_configure")
        assert not result.is_error, srv.text(result)
        if "type" in trigger:
            r.sim.script_logic_trigger(1000)
        data = await r.call(channels=["D9", "D0"])
        assert data["trigger"] == "triggered" and data["summaries"] == {}
        digital = r.store.get(data["capture_id"]).digital
        assert digital.trigger == read
        assert digital.lines.asked == ("D9", "D0") and digital.lines.on == ("D0", "D9")
        # Time 0 is D0's rise, or with "longer_than" D9's, which ends the pattern.
        changes = data["digital"]["summary"]["first_changes"]
        [at_zero] = [c["changed"] for c in changes if c["time_s"] == 0]
        d9 = said == [ENDED] or trigger.get("source") == "D9"
        assert at_zero == ("0x0200" if d9 else "0x0001")
        assert [n for n in data["notes"] if n in (SHORTER, ENDED)] == said
        assert r.sent.count(WAVE) == 1 and "DATa:SOUrce DIGITAL" in r.sent
        r.stopped()


async def test_digital_result_has_the_summary_and_the_files(bench):
    async with bench() as r:
        r.digital("D0", "D9")
        r.sim.lines["D0"].label = "DIO1"
        data = await r.call(channels=["D0", "D9"])
        digital = data["digital"]
        folder = r.store.root.absolute() / data["capture_id"]
        assert digital["paths_on_beamfind"] == {
            "samples": str(folder / "digital.bin"),
            "changes": str(folder / "digital-changes.csv"),
        }
        assert digital["changes"] == {"state": "written", "rows": 3}
        summary = digital["summary"]
        assert (summary["points"], summary["t0_s"], summary["dt_s"]) == (
            125000,
            -0.2,
            3.2e-6,
        )
        assert [
            (line["line"], line["label"], line["transitions"])
            for line in digital["summary"]["lines"]
        ] == [("D0", "DIO1", 1), ("D9", "", 1)]
        # D0 at the trigger, then D9 500 samples later: each in its own pod.
        assert digital["summary"]["first_changes"] == [
            {"index": 62500, "time_s": 0.0, "word": "0x0001", "changed": "0x0001"},
            {"index": 63000, "time_s": 0.0016, "word": "0x0201", "changed": "0x0200"},
        ]


@pytest.mark.parametrize("average", [False, True])
async def test_lines_and_channels_keep_their_own_times(bench, average):
    # With both pods on at 10 us/div the lines have half as many samples.
    async with bench() as r:
        r.digital("D0", "D9")
        if average:
            r.average()
        r.sim.time_scale = 10e-6
        data = await r.call(channels=["D0", "CH4", "D9"])
        channel, lines = data["summaries"]["CH4"], data["digital"]["summary"]
        assert (channel["points"], channel["dt"]) == (100_000, 1e-9)
        assert (lines["points"], lines["dt_s"]) == (50_000, 2e-9)
        assert lines["first_changes"][0]["time_s"] == 0
        record = r.store.get(data["capture_id"])
        assert record.channels["CH4"].dtype == (">i2" if average else "int8")
        assert record.digital.raw["BYT_NR"] == "4"
        notes = " ".join(data["notes"])
        assert notes.count(OWN_TIMES) == 1
        assert notes.count(NOT_AVERAGED) == average
        assert [w.detail["source"] for w in r.events("waveform")] == ["CH4", "DIG"]


@pytest.mark.parametrize(
    ("names", "turned_on"),
    [(["D0", "CH1", "D9"], ["D0", "CH1"]), (["digital"], [])],
    ids=["named", "digital"],
)
async def test_capture_turns_on_the_lines_it_names(bench, names, turned_on):
    async with bench() as r:
        r.digital("D9")
        data = await r.call(channels=names)
        assert data["channels_turned_on"] == turned_on
        enabled = [c for c in r.sent if c.startswith("SELect:") and "?" not in c]
        assert enabled == [f"SELect:{name} ON" for name in turned_on]
        assert all(r.sent.index(c) < r.sent.index(RUN) for c in enabled)


@pytest.mark.parametrize(
    ("on", "garbled", "names", "refusal"),
    [
        (["D9"], "SELect:D0?", ["D9", "D0", "D1"], "couldn't read whether D0 is on"),
        (["D9"], "SELect:D5?", ["digital"], "couldn't read whether D5 is on"),
        ([], None, ["digital", "CH1"], "no digital line is on"),
    ],
)
async def test_lines_that_cant_be_settled_change_nothing(
    bench, on, garbled, names, refusal
):
    async with bench() as r:
        r.digital(*on)
        r.reply(garbled, b"?")
        await r.call(channels=names, refusal=refusal)
        r.unchanged()


async def test_a_busy_record_says_it_has_no_change_list(bench):
    async with bench() as r:
        r.sim.lines["D0"].on = r.sim.lines["D1"].on = True  # square waves
        r.sim.trigger_source = "D0"
        r.sim.record_length = 1_000_000
        digital = (await r.call(channels=["D0", "D1"]))["digital"]
        assert digital["changes"]["state"] == "too busy"
        assert "too often for a change list" in digital["note"]
        assert "digital.bin has every sample" in digital["note"]
        assert digital["paths_on_beamfind"]["changes"] is None


LIMIT = "over the 120 s limit"
ALL = ["CH1", "CH2", "CH3", "CH4", *LINES]


@pytest.mark.parametrize(
    ("names", "averages", "timeout", "refusal"),
    [
        (LINES, None, 60, "no trigger in 60 s"),  # one transfer, not sixteen
        (ALL, None, 40, "no trigger in 40 s"),
        (ALL, None, 41, LIMIT),
        (ALL, 64, None, LIMIT),
    ],
)
async def test_the_lines_count_as_one_transfer_in_the_time_limit(
    bench, names, averages, timeout, refusal
):
    # A capture that fits is admitted, and then its trigger never comes.
    async with bench() as r:
        if averages:
            r.average(averages)
        r.sim.time_scale = 0.001
        r.sim.record_length = 1_000_000
        r.quiet()
        message = await r.call(channels=names, timeout_s=timeout, refusal=refusal)
        if refusal == LIMIT:
            width = 2 if averages else 1
            assert f"1250000 points × {width} bytes × 4 channels" in message
            assert "1250000 points × 4 bytes for the digital lines" in message
            r.unchanged()


@pytest.mark.parametrize("tool", ["scope_capture", "scope_arm", "on_screen"])
@pytest.mark.parametrize("names", [["D0", "CH4", "D9"], ["D0", "D9"]])
async def test_the_disk_check_counts_the_lines_once(bench, monkeypatch, tool, names):
    async with bench() as r:
        r.digital("D0", "D9")
        r.sim.acquire()
        sizes = []

        def full(size):
            sizes.append(size)
            raise OSError("full")

        monkeypatch.setattr(r.store, "check_space", full)
        args = {"channels": names}
        if tool == "on_screen":
            tool, args["record"] = "scope_capture", "on_screen"
        result = await r.client.call_tool(tool, args)
        assert result.is_error and "full" in srv.text(result)
        points = 1_250_000 if "record" in args else 125_000
        # The channel's codes, the lines' words and the longest change list.
        analog = points + 65536 if "CH4" in names else 0
        assert sizes == [analog + 2 * points + 250_000 * 48]


@pytest.mark.parametrize(
    ("fault", "refusal"),
    [
        ("line_off", "D9 read as off before the record's length was read"),
        ("panel_run", PANEL),
        ("garbled", "wasn't in WAVFrm?'s form"),
        ("late", "not enough time left to fetch the digital lines safely"),
        ("disk", "capture store failure"),
    ],
)
async def test_a_failed_digital_transfer_keeps_nothing(
    bench, monkeypatch, fault, refusal
):
    # CH4's transfer is done and staged by then.
    async with bench() as r:
        r.digital("D0", "D9")

        def digital():
            return "DATa:SOUrce DIGITAL" in r.sent

        if fault == "line_off":
            off = partial(r.sim.turn, "SELect:D9", "OFF")
            r.after("DATa:STARt 1", off, when=digital)
        elif fault == "panel_run":
            r.after(WAVE, r.sim.press_run, when=digital)
        elif fault == "garbled":
            r.reply(WAVE, b"unparseable", when=digital)
        elif fault == "late":
            r.after(COUNT, lambda: r.clock.sleep(25), when=lambda: WAVE in r.sent)
        else:

            def full(*args, **kwargs):
                raise OSError("full")

            monkeypatch.setattr(captures.CaptureStaging, "add_digital", full)
        await r.call(channels=["CH4", "D0", "D9"], refusal=refusal)
        assert r.events("waveform")[0].detail["source"] == "CH4"
        assert r.store.list() == []
        assert not r.sim.running


async def test_an_unread_label_or_threshold_is_left_out_with_a_note(bench):
    async with bench() as r:
        r.digital("D0", "D9")
        unread = {
            "D9:LABel?",
            "SELect:D5?",
            *(f"{line}:THREshold?" for line in LINES[8:]),
        }
        r.tap.rewrite = lambda c: (lambda _: b"?\n") if c in unread else None
        data = await r.call(channels=["D0", "D9"])
        digital = r.store.get(data["capture_id"]).digital
        assert digital.labels == {"D0": ""}
        assert digital.thresholds_v == {"D0-D7": 1.4}
        [note] = [n for n in data["notes"] if n.startswith("Couldn't read")]
        assert "D9's label" in note and "the D8-D15 threshold" in note
        assert "whether D5 is on" in note


async def test_a_logic_trigger_leaves_time_for_every_transfer(bench):
    # Its settings add about 100 queries. At 20 ms each, more than the bench took,
    # a capture that also turns all sixteen lines on must fit its own budget.
    async with bench() as r:
        r.digital()
        r.sim.trigger_type = "LOG"
        r.sim.logic_inputs["D0"] = "HIGH"
        r.sim.time_scale = 0.001
        r.sim.script_logic_trigger(round(9.5 / 8e-8))  # just inside the timeout
        r.tap.before = lambda command: r.clock.sleep(0.02)
        data = await r.call(channels=ALL)
        assert data["channels_turned_on"] == [*ALL[:3], *LINES]
        assert r.sent.count("TRIGger:A:LOGIc:INPut:D0?") == 4
