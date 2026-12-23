"""The record on screen, through MCP, the worker and the scope oracle."""

import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import test_server as srv
from conftest import WALL_START
from scope import test_capture
from scope.capture_observer import LINES_REUSED, NOTE
from scope.test_arm_fetch import TRIGGERING, arm, tool
from scope.test_capture import COUNT, PANEL, RUN, STATE, STOP, WAVE
from scope.xfails import stopped_xfail
from scope_oracle import COUNT_ZERO_WARNING, STOPPED_WARNING

from beamfind.sim.tek_mso2000 import LINE, Signal

pytestmark = pytest.mark.anyio
bench = test_capture.bench

REUSED = (
    "Beamfind didn't take this acquisition, so how it was triggered (a real "
    "trigger, Auto or a force) is unknown. The stored settings were read now "
    "and may differ from the record's; the record's own scaling describes it "
    "as acquired."
)
ZERO = (
    "The scope's acquisition count reads 0: settings changed after this record "
    "was taken, a Single was stopped early, or nothing has been acquired since "
    "power-on. A channel turned on since then returns data that isn't from this "
    "record, and the scope gives no sign of it."
)
STOPPED = (
    "Beamfind stopped an unfinished Single at {}, and nothing has completed "
    "since, so the data on screen may be partial or not a record at all."
)


class WithWarnings:
    """Observer supplies notes and samples. Translate the actual MCP warnings too."""

    def __init__(self, oracle, result):
        self.oracle = oracle
        self.result = result

    def check(self, history):
        (outcome,) = history.results
        if not self.result.is_error:
            codes = []
            for warning in self.result.structured_content["warnings"]:
                if warning == ZERO:
                    codes.append(COUNT_ZERO_WARNING)
                elif re.fullmatch(
                    re.escape(STOPPED).replace(r"\{\}", r"\d\d:\d\d:\d\d"), warning
                ):
                    codes.append(STOPPED_WARNING)
            history.results = [replace(outcome, warnings=tuple(codes))]
        return self.oracle.check(history)


async def screen(r, *channels, refusal=None, **options):
    r.mark = len(r.tap.received)
    args = dict(record="on_screen", channels=list(channels or ["CH4"]), **options)
    result = await r.client.call_tool("scope_capture", args)
    oracle = r.observer.oracle
    r.observer.oracle = WithWarnings(oracle, result)
    try:
        r.observer.check(args, result)
    finally:
        r.observer.oracle = oracle
    assert not list(r.store.root.glob(".staging/*"))
    if refusal is not None:
        assert result.is_error and not result.structured_content, srv.text(result)
        assert refusal in srv.text(result), srv.text(result)
        return srv.text(result)

    assert not result.is_error, srv.text(result)
    data = result.structured_content
    saved = r.store.get(data["capture_id"])
    assert data["trigger"] == saved.label == "reused"
    assert data["trigger_wall"] is None and data["waited_s"] == 0
    assert data["channels_turned_on"] == []
    assert REUSED in saved.notes and REUSED in data["notes"]
    assert saved.warnings == data["warnings"]
    assert saved.numacq == data["settings"]["acquisition"]["numacq"]
    channels = [name for name in args["channels"] if name.startswith("CH")]
    assert list(data["summaries"]) == channels
    return data


def panel_single(r):
    r.sim.press_single()
    r.clock.sleep(4)
    assert not r.sim.running and r.sim.record.complete
    return r.sim.record


def read_only(r):
    assert [s for s in r.sent if "?" not in s] == ["HEADer OFF"]
    assert "SET?" not in r.sent and WAVE not in r.sent
    assert not r.store.list()


def transfer(ch, points, average=False):
    return [
        f"DATa:SOUrce {ch}",
        "DATa:COMPosition " + ("SINGULAR_YT" if average else "COMPOSITE_YT"),
        "DATa:RESOlution FULL",
        "DATa:ENCdg RIBINARY",
        "DATa:WIDth 2" if average else "DATa:WIDth 1",
        "DATa:STARt 1",
        f"DATa:STOP {points}",
    ]


async def test_on_screen_after_panel_single_reused(bench):
    async with bench() as r:
        record = panel_single(r)
        data = await screen(r, timeout_s=None, if_no_trigger=None)
        assert r.sim.record is record
        assert data["settings"]["trigger"]["mode"] == "auto"
        assert data["summaries"]["CH4"]["points"] == record.length
        assert len(data["previews"]["CH4"]["max"]) == 100
        assert 'record="on_screen"' in r.app.registry.get("scope_capture").description


async def test_on_screen_refused_while_running(bench):
    async with bench() as r:
        r.sim.press_run()
        await screen(r, refusal="press Single or Stop, or take a new capture")
        assert r.sim.running
        read_only(r)


async def test_on_screen_refuses_an_off_channel_never_turns_it_on(bench):
    async with bench() as r:
        panel_single(r)
        await screen(r, "CH4", "CH1", refusal="CH1 is off")
        assert not r.sim.channels["CH1"].on
        read_only(r)


async def test_unread_selection_is_not_off(bench):
    async with bench() as r:
        panel_single(r)
        r.reply("SELect:CH4?", b"0\x85")
        message = await screen(r, refusal="couldn't read whether CH4 is on")
        assert "CH4 is off" not in message
        read_only(r)


async def test_on_screen_refused_with_pending_arm(bench):
    async with bench() as r:
        await arm(r)
        pending = r.driver.pending_arm
        message = await screen(r, refusal="pending arm")
        assert "scope_fetch" in message
        assert 'scope_configure and {"run": false} alone' in message
        assert not r.sent and r.driver.pending_arm is pending and r.sim.running


@pytest.mark.parametrize(
    "option,value",
    [
        ("timeout_s", 10),
        ("timeout_s", 0),
        ("if_no_trigger", "error"),
        ("if_no_trigger", "force"),
    ],
)
async def test_on_screen_refuses_timeout_and_force_args(bench, option, value):
    async with bench() as r:
        await screen(r, refusal=option, **{option: value})
        assert not r.sent


async def test_on_screen_other_mode_refused(bench):
    async with bench() as r:
        r.sim.acq_mode = "PEAK"
        message = await screen(r, refusal="PEAK")
        assert "Sample or Average" in message
        read_only(r)


async def test_on_screen_sends_no_acquisition_or_trigger_writes(bench):
    async with bench() as r:
        r.sim.channels["CH1"].on = True
        record = panel_single(r)
        data = await screen(r, "CH4", "CH1")
        assert r.sent[0] == "HEADer OFF"
        assert [cmd for cmd in r.sent if "?" not in cmd] == [
            "HEADer OFF",
            *transfer("CH4", record.length),
            *transfer("CH1", record.length),
        ]
        assert r.sent.index("SET?") < r.sent.index("DATa:SOUrce CH4")
        first, second = [i for i, c in enumerate(r.sent) if c == WAVE]
        start = r.sent.index("SET?")
        assert r.sent[start - 3 : start] == [STATE, COUNT, "SELect:CH4?"]
        assert r.sent[first + 1 : first + 6] == [
            STATE,
            COUNT,
            STATE,
            COUNT,
            "SELect:CH1?",
        ]
        assert r.sent[second + 1 : second + 6] == [
            STATE,
            COUNT,
            "ACQuire:MODe?",
            STATE,
            COUNT,
        ]
        counts = [e for e in r.events("command") if e.detail["text"] == COUNT]
        assert counts[-1].t - counts[-2].t == pytest.approx(0.5)
        assert r.app.journal.busy_until("scope") is None
        for ch in ["CH4", "CH1"]:
            assert r.store.load(
                data["capture_id"], ch
            ).tobytes() == r.sim._record_codes(record, ch)


async def test_count_zero_fetches_with_warning(bench):
    async with bench() as r:
        r.sim.channels["CH1"].on = True
        record = panel_single(r)
        r.sim.turn("CH1:SCALE", "2")
        r.clock.sleep(1.1)
        assert r.sim.numacq == 0
        data = await screen(r, "CH1")
        assert data["warnings"] == [ZERO]
        assert data["settings"]["channels"]["CH1"]["volts_per_div"] == 2
        saved = r.store.get(data["capture_id"])
        assert float(saved.channels["CH1"].preamble["YMULT"]) == pytest.approx(
            record.settings["CH1"].scale / 25
        )


async def test_count_above_zero_has_no_warning(bench):
    async with bench() as r:
        panel_single(r)
        assert r.sim.numacq == 1
        assert (await screen(r))["warnings"] == []


async def test_immediate_fetch_after_beamfind_capture(bench):
    async with bench() as r:
        new = await r.call()
        assert new["trigger"] == "triggered" and r.sim.trigger_mode == "AUTO"
        data = await screen(r)
        assert r.sim.numacq == 0 and data["warnings"] == [ZERO]
        assert (
            r.store.load(new["capture_id"], "CH4").tobytes()
            == r.store.load(data["capture_id"], "CH4").tobytes()
        )


NO_RECORDING = (
    "the scope has no recording: it was stopped before an acquisition was complete"
)
EITHER = "either the scope has no recording, or CH1 was off the scale throughout"
RECORDED = (
    "the scope has a recording, but CH1 is off the scale throughout in it, or isn't"
    " part of it"
)


# Bench, 2026-12-22. A placeholder's times never follow the settings. The records
# that look like one (off the scale, count 0, 1 ns a sample) must still be read.
@pytest.mark.parametrize(
    ("how", "sources", "refusal"),
    [
        ("panel", ["D0"], NO_RECORDING),
        ("panel", ["CH1"], EITHER),
        ("panel", ["CH1", "D0"], NO_RECORDING),
        ("cancel", ["D0"], NO_RECORDING),
        ("cancel", ["CH1"], EITHER),
        ("cancel", ["CH1", "D0"], NO_RECORDING),
        ("cancel, singular", ["CH1"], "COMPOSITE_YT"),
        ("lookalike", ["CH1", "D0"], RECORDED),
        ("lookalike", ["CH1", "CH4"], EITHER),
        ("changed", ["CH1", "D0"], None),
        ("fastest", ["CH1", "D0"], None),
        ("delayed", ["CH1", "D0"], None),
        ("counted", ["CH1", "D0"], None),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else None,
)
async def test_the_placeholder_is_refused_and_a_real_record_read(
    bench, how, sources, refusal
):
    async with bench(keep_ready_record=False) as r:
        r.sim.channels["CH1"].on = r.sim.lines["D0"].on = True
        r.sim.acquire()
        if how == "panel":
            r.sim.time_scale, r.sim.trigger_mode = 2, "NORM"
            r.sim.press_single()
            r.clock.sleep(15)
            r.sim.press_stop()
        elif how.startswith("cancel"):
            if how != "cancel":
                r.sim.placeholder_composition = "SINGULAR_YT"
            await arm(r)
            await tool(r, "scope_configure", run=False)
        else:
            volts = 0.1 if how == "fastest" else 50
            r.sim.signals["CH1"] = Signal("dc", amplitude_v=volts)
            r.sim.time_scale = {"changed": 1e-3, "fastest": 2e-9}.get(how, 10e-6)
            if how == "delayed":
                r.sim.delay_mode, r.sim.delay_time = True, 200e-6
            r.sim.acquire()
            if how != "counted":
                r.sim.turn("CH1:SCALE", "2")
        r.clock.sleep(2)
        assert r.sim.numacq == (how == "counted")
        if refusal is not None:
            message = await screen(r, *sources, refusal=refusal)
            assert ("either" in message) == (refusal == EITHER)
            if how == "lookalike":  # a new capture would replace the rest
                assert "read it again without CH1" in message
            else:
                assert "take a new capture" in message or how == "cancel, singular"
            assert not r.store.list()
            return
        data = await screen(r, *sources)
        assert (ZERO in data["warnings"]) == (how != "counted")
        clipped = data["summaries"]["CH1"]["clipped"]
        assert clipped == (0 if how == "fastest" else r.sim.record.length)


def stop_warning(r):
    stopped = WALL_START + r.events("stop")[-1].t
    return STOPPED.format(datetime.fromtimestamp(stopped, UTC).strftime("%H:%M:%S"))


async def interrupted(r):
    """A Single that Beamfind stopped, with an earlier recording still on screen."""
    if r.sim.record is None:
        r.sim.acquire()
    r.quiet()
    await r.call(timeout_s=0, refusal="no trigger")
    assert not r.sim.running and not r.sim.acquisitions[-1].complete


# A restore that stops a Single keeps its record too, but refuses every
# channel (test_restore_that_finds_the_scope_running_refuses_every_channel).
@pytest.mark.parametrize("path", ["capture", "configure", "cancel"])
async def test_after_beamfind_stopped_an_unfinished_single_the_warning_says_so(
    bench, path
):
    async with bench() as r:
        r.sim.acquire()
        if path == "capture":
            await interrupted(r)
        elif path == "cancel":
            await arm(r)
            await tool(r, "scope_configure", run=False)
        else:
            snap = await tool(r, "scope_setup_snapshot")
            r.quiet()
            r.sim.trigger_mode = "NORM"
            r.sim.press_single()
            if path == "configure":
                await tool(r, "scope_configure", run=False)
            else:
                await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert not r.sim.running and not r.sim.acquisitions[-1].complete
        warning = stop_warning(r)
        for _ in range(2):
            r.clock.sleep(5)
            data = await screen(r)
            assert warning in data["warnings"] and ZERO not in data["warnings"]


@pytest.mark.parametrize("completed", [True, False], ids=["completed", "panel-stop"])
async def test_failed_arm_after_two_timeouts(bench, completed):
    async with bench() as r:
        await tool(r, "scope_configure", trigger={"source": "CH4"})
        await interrupted(r)
        await interrupted(r)
        await tool(
            r,
            "scope_configure",
            timebase={"seconds_per_div": 0.001},
            trigger={"mode": "auto"},
            run=True,
        )
        r.sim.signals["CH4"] = LINE
        if not completed:
            r.after(RUN, r.sim.press_stop)
        await tool(r, "scope_arm", channels=["CH4"], refusal=TRIGGERING)
        assert r.sim.record.complete is completed
        assert not any(record.complete for record in r.sim.acquisitions[1:-1])
        assert r.driver.stopped_single(r.worker.state.generation) is not completed
        if completed:
            assert (await screen(r))["warnings"] == [ZERO]
        else:
            await screen(r, refusal=EITHER.replace("CH1", "CH4"))


@pytest.mark.parametrize("seen", ["fetch", "status", "before_restore", "during_save"])
async def test_completed_panel_single_retires_stop(bench, seen):
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        await interrupted(r)
        r.sim.trigger_source = "LINE"
        if seen == "during_save":
            r.after("SET?", r.sim.press_single)
        else:
            panel_single(r)
        if seen == "status":
            await tool(r, "scope_status")
        elif seen in ("before_restore", "during_save"):
            await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert r.sim.record.complete and r.sim.numacq == 1
        if seen == "during_save":
            start = [e for e in r.events("command") if e.detail["text"] == "SET?"][-1]
            write = next(
                e for e in r.events("command") if e.detail["text"].startswith("*RST;")
            )
            assert start.t <= r.sim.record.start_t < r.sim.record.end_t < write.t
        if seen == "fetch":
            assert (await screen(r))["warnings"] == []
        assert not r.driver.stopped_single(r.worker.state.generation)
        r.sim.turn("CH4:SCALE", "2")
        r.clock.sleep(2)
        assert (await screen(r))["warnings"] == [ZERO]


@pytest.mark.parametrize("how", ["single", "continuous", "zero"])
async def test_average_on_screen(bench, how):
    async with bench() as r:
        r.average()
        r.sim.turn("ACQuire:NUMAVg", "4")
        if how == "continuous":
            r.sim.press_run()
            r.clock.sleep(3)
            r.sim.press_stop()
            r.clock.sleep(1)
            assert r.sim.numacq > 4
        else:
            panel_single(r)
            if how == "zero":
                r.sim.turn("CH4:SCALE", "2")
                r.clock.sleep(2)
            assert r.sim.numacq == (0 if how == "zero" else 4)
        count = r.sim.numacq
        data = await screen(r)
        assert (ZERO in data["warnings"]) == (how == "zero")
        saved = r.store.get(data["capture_id"])
        assert saved.numacq == count and saved.averages == 4
        assert saved.channels["CH4"].dtype == ">i2"
        assert [cmd for cmd in r.sent if "?" not in cmd] == [
            "HEADer OFF",
            *transfer("CH4", r.sim.record.length, average=True),
        ]


def partial(r, count):
    r.sim.press_single()
    for _ in range(300):
        if len(r.sim.acquisitions) >= count:
            break
        r.clock.sleep(0.01)
    r.quiet()
    r.clock.sleep(1)
    assert r.sim.running and r.sim.numacq == count


@pytest.mark.parametrize("by", ["panel", "beamfind"])
@pytest.mark.parametrize("count", [1, 3])
async def test_partial_average_requires_stopped_warning(bench, by, count):
    async with bench() as r:
        r.average()
        # The oracle dates panel actions to the connection of the preceding
        # command. Establish it before pressing Single.
        await tool(r, "scope_status")
        partial(r, count)
        if by == "panel":
            r.sim.press_stop()
            message = await screen(r, refusal="partial")
            assert str(count) in message and "NUMAVG" in message and "4" in message
            read_only(r)
        else:
            await tool(r, "scope_configure", run=False)
            assert r.sim.numacq == count
            data = await screen(r)
            assert stop_warning(r) in data["warnings"] and ZERO not in data["warnings"]
            assert r.store.get(data["capture_id"]).averages == 4
            # The lines hold real data (bench, 2026-12-22).
            r.sim.turn("SELect:D0", "ON")
            data = await screen(r, "D0")
            assert stop_warning(r) in data["warnings"]
            assert data["digital"]["summary"]["lines"][0]["transitions"] > 0
            # In Sample the scope offers only SINGULAR_YT for it (bench, 2026-12-22).
            r.sim.turn("ACQuire:MODe", "SAMple")
            await screen(r, refusal="replied 'SINGULAR_YT'")


async def test_completed_average_retires_stop(bench):
    async with bench() as r:
        r.average()
        r.sim.turn("ACQuire:NUMAVg", "4")
        partial(r, 2)
        await tool(r, "scope_configure", run=False)
        r.sim.trigger_source = "LINE"
        panel_single(r)
        assert r.sim.numacq == 4
        assert (await screen(r))["warnings"] == []


@pytest.mark.parametrize("where", ["first", "between", "last", "final_read"])
async def test_panel_action_mid_fetch_refused(bench, where):
    async with bench() as r:
        r.sim.channels["CH1"].on = True
        panel_single(r)
        n = 1 if where in ("first", "between") else 2

        def action():
            r.sim.press_run()
            if where == "final_read":
                r.sim.press_stop()

        r.after(
            COUNT if where in ("between", "final_read") else WAVE,
            action,
            when=lambda: r.sent.count(WAVE) == n,
        )
        await screen(r, "CH4", "CH1", refusal=PANEL)
        assert r.sent.count(WAVE) == n
        assert r.sim.running is (where != "final_read")
        assert not r.store.list()
        assert all(
            cmd.startswith(("DATa:", "HEADer ")) for cmd in r.sent if "?" not in cmd
        )


async def test_hidden_panel_single_needs_panel_note(bench):
    async with bench(fill_s=0.03, reset_lag_s=0.01, count_lag_s=0.1) as r:
        r.sim.time_scale = 0.001
        r.sim.channels["CH1"].on = True
        first = panel_single(r)
        r.after(WAVE, r.sim.press_single)
        data = await screen(r, "CH4", "CH1")
        last = r.sim.record
        assert last.complete and last.id != first.id and r.sim.numacq == 1
        assert [e.detail["acquisition"] for e in r.events("waveform")] == [
            first.id,
            last.id,
        ]
        assert NOTE in data["notes"] and NOTE in r.store.get(data["capture_id"]).notes


@pytest.mark.parametrize("zero", [False, True])
async def test_restored_settings_are_current_and_every_data_write_is_repeated(
    bench, zero
):
    async with bench() as r:
        r.sim.data_source = "CH1"
        r.sim.data_width = 2
        r.sim.data_start = 25
        r.sim.data_stop = 1000
        r.sim.data_composition = "SINGULAR_YT"
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("CH4:SCALE", "1")
        r.sim.turn("HORizontal:RECOrdlength", "1000000")
        record = panel_single(r)
        if zero:
            r.sim.turn("CH4:SCALE", "2")
            r.clock.sleep(2)
        for attempt in range(2):
            if attempt:
                await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
                assert r.sim.data_start == 25 and r.sim.data_stop == 1000
            assert r.sim.record is record
            data = await screen(r)
            saved = r.store.get(data["capture_id"])
            assert data["warnings"] == ([ZERO] if zero else [])
            assert float(saved.channels["CH4"].preamble["YMULT"]) == pytest.approx(
                1 / 25
            )
            assert saved.channels["CH4"].points == record.length
            if attempt:
                assert data["settings"]["channels"]["CH4"]["volts_per_div"] == 5
                assert data["settings"]["timebase"]["record_length_actual"] == 125000
            assert [cmd for cmd in r.sent if "?" not in cmd] == [
                "HEADer OFF",
                *transfer("CH4", record.length),
            ]


@pytest.mark.parametrize("query", [STATE, COUNT, WAVE])
@pytest.mark.parametrize("late", [False, True])
async def test_garbled_poll_or_transfer_stops_descriptor_io(bench, query, late):
    async with bench() as r:
        r.sim.channels["CH1"].on = True
        panel_single(r)
        connection = r.sim.connection
        r.reply(
            query,
            b"???",
            when=lambda: not late or r.sent.count(WAVE) >= (2 if query == WAVE else 1),
        )
        await screen(r, "CH4", "CH1", refusal=query)
        old = [
            e.detail["text"]
            for e in r.events("command")
            if e.detail["connection"] == connection
        ]
        assert old[-1] == query and r.events("reauthorize")
        assert not r.store.list() and r.app.journal.busy_until("scope") is None


@pytest.mark.parametrize(
    "query,reason",
    [
        ("ACQuire:NUMAVg?", "average count"),
        ("DATa:SOUrce?", "DATa:SOUrce"),
        ("DATa:COMPosition:AVAILable?", "available"),
        ("DATa:COMPosition?", "DATa:COMPosition"),
        ("WFMOutpre:RECOrdlength?", "record length"),
    ],
)
async def test_undecipherable_setting_refuses_transfer(bench, query, reason):
    async with bench() as r:
        r.average()
        panel_single(r)
        r.reply(query, b"?")
        await screen(r, refusal=reason)
        assert WAVE not in r.sent and not r.store.list()


async def test_data_write_not_taken(bench):
    async with bench() as r:
        r.sim.channels["CH1"].on = True
        panel_single(r)
        r.tap.drop = lambda cmd: cmd == "DATa:SOUrce CH1"
        await screen(r, "CH1", refusal="DATa:SOUrce read 'CH4'")
        assert WAVE not in r.sent and not r.store.list()


@pytest.mark.parametrize("average", [False, True])
async def test_immediate_status_can_still_read_the_pre_stop_count(bench, average):
    async with bench() as r:
        # Keep the lease, so SET? won't give NUMACq time to settle at STOP.
        await tool(r, "scope_configure", run=False)
        if average:
            r.average()
            r.sim.press_single()
            r.clock.sleep(1.55)
            assert r.sim.record.complete and r.sim.numacq == 1
        else:
            panel_single(r)
            # Wait in READY before the count drops, so that the record stays.
            r.quiet()
            r.sim.trigger_mode, r.sim.fill_s = "NORM", 0.04
            r.sim.press_single()
            r.clock.sleep(0.3)
        await tool(r, "scope_configure", run=False)
        assert not r.sim.acquisitions[-1].complete
        status = await tool(r, "scope_status")
        assert status["acquisition"]["numacq"] == 1
        data = await screen(r)
        assert r.sim.numacq == (1 if average else 0)
        assert stop_warning(r) in data["warnings"]


async def test_completion_read_while_running_retires_stop(bench):
    async with bench() as r:
        await interrupted(r)
        r.sim.press_run()
        r.clock.sleep(3)
        status = await tool(r, "scope_status")
        assert status["running"] and status["acquisition"]["numacq"] > 0
        r.sim.press_stop()
        r.sim.turn("CH4:SCALE", "2")
        r.clock.sleep(2)
        assert ZERO in (await screen(r))["warnings"]


async def test_positive_count_on_a_stop_by_restore_can_belong_to_that_stop(bench):
    # A restore keeps the count, even when the panel Single's reset was
    # still to come. The old count is no evidence of a later acquisition.
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        panel_single(r)

        def late_single():
            r.clock.sleep(3.1)
            r.sim.press_single()

        r.after("SET?", late_single)
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert not r.sim.record.complete and r.sim.numacq == 1
        # The restore found the scope running, so every channel waits for an
        # observed acquisition; the count (1) read meanwhile retires nothing.
        await screen(r, refusal=restore_refusal("CH4"))
        assert r.driver.stopped_single(r.worker.state.generation)


REPLUG_XFAIL = stopped_xfail("capture")


@pytest.mark.parametrize("same_scope", [pytest.param(True, marks=REPLUG_XFAIL), False])
async def test_stopped_warning_at_reconnection(bench, same_scope):
    async with bench() as r:
        # The observer starts after startup. Give it the first identity too.
        await tool(r, "command_query", instrument="scope", command="*IDN?")
        await interrupted(r)
        warning = stop_warning(r)
        generation = r.worker.state.generation
        r.sim.gone = True
        assert (await r.client.call_tool("scope_status", {})).is_error
        if not same_scope:
            r.sim.model = "DPO2024B"
        r.sim.gone = False
        await tool(r, "scope_status")
        assert r.worker.state.generation > generation
        assert not r.sim.acquisitions[-1].complete
        warnings = (await screen(r))["warnings"]
        if same_scope:
            assert warning in warnings and ZERO not in warnings
        else:
            assert ZERO in warnings and warning not in warnings


async def test_power_on_code_inside_event_text_preserves_the_stop(bench):
    async with bench() as r:
        await interrupted(r)
        r.reply("ALLEv?", b'113,"Undefined header; BAD,401,"')
        await tool(r, "scope_status")
        r.tap.rewrite = None
        assert stop_warning(r) in (await screen(r))["warnings"]


@pytest.mark.parametrize(
    "query,reply",
    [
        ("*ESR?", b"132"),
        ("*ESR?", b"+0128"),
        ("ALLEv?", b'401,"Power on"'),
        ("ALLEv?", b':ALLE 401,"Power on"'),
    ],
)
async def test_reported_reset_ends_the_stopped_warning(bench, query, reply):
    async with bench() as r:
        await interrupted(r)
        # Log the reset independently of the report being tested. Leave
        # another record on screen, and a count of 0, which retires nothing.
        r.sim.power_cycle()
        r.sim.acquire()
        r.sim.numacq = 0
        reports = {"*ESR?": b"0", "ALLEv?": b'0,"No events"'}
        reports[query] = reply
        r.tap.rewrite = lambda text: (
            (lambda _: reports[text] + b"\n") if text in reports else None
        )
        await tool(r, "scope_status")
        r.tap.rewrite = None
        assert not r.driver.stopped_single(r.worker.state.generation)
        assert ZERO in (await screen(r))["warnings"]


async def test_count_change_seen_during_a_refused_transfer_still_retires_stop(bench):
    async with bench(fill_s=0.04, reset_lag_s=0.01, count_lag_s=0.1) as r:
        await interrupted(r)
        r.sim.trigger_source = "LINE"
        r.sim.time_scale = 0.001
        r.after(WAVE, r.sim.press_single)
        await screen(r, refusal=PANEL)
        assert r.sim.record.complete and r.sim.numacq == 1
        r.sim.turn("CH4:SCALE", "1")
        r.clock.sleep(2)
        assert (await screen(r))["warnings"] == [ZERO]


async def test_change_in_average_target_during_transfer_refuses(bench):
    async with bench() as r:
        r.average()
        panel_single(r)
        r.after(WAVE, lambda: r.sim.turn("ACQuire:NUMAVg", "8"))
        await screen(r, refusal=PANEL)
        assert not r.store.list()


async def test_changed_mode_during_transfer_refuses_even_at_zero(bench):
    async with bench() as r:
        panel_single(r)
        r.sim.turn("CH4:SCALE", "1")
        r.clock.sleep(2)
        r.after(WAVE, lambda: r.sim.turn("ACQuire:MODe", "AVErage"))
        await screen(r, refusal=PANEL)
        assert not r.store.list()


async def test_later_partial_average_after_a_sample_timeout_is_not_excused(bench):
    async with bench() as r:
        await interrupted(r)
        r.average()
        r.sim.trigger_source = "LINE"
        r.sim.press_single()
        r.clock.sleep(1.55)
        r.sim.press_stop()
        r.clock.sleep(1)
        assert r.sim.numacq == 1
        await screen(r, refusal="partial")
        read_only(r)


async def test_off_during_save_refuses_without_enabling(bench):
    async with bench() as r:
        panel_single(r)
        r.after("SET?", lambda: r.sim.turn("SELect:CH4", "OFF"))
        await screen(r, refusal="turned off")
        assert not r.sim.channels["CH4"].on
        assert WAVE not in r.sent
        assert all(
            cmd.startswith(("DATa:", "HEADer ")) for cmd in r.sent if "?" not in cmd
        )


async def test_transfer_in_a_different_mode_is_refused_even_if_changed_back(bench):
    async with bench() as r:
        panel_single(r)

        def switch(cmd):
            if cmd == "SET?":
                r.sim.turn("ACQuire:MODe", "AVErage")
            if cmd == WAVE:
                r.sim.turn("ACQuire:MODe", "SAMple")

        r.tap.after = switch
        await screen(r, refusal=PANEL)
        assert not r.store.list()


async def test_restore_cannot_silently_truncate_a_wide_average(bench):
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        r.average()
        r.sim.turn("ACQuire:NUMAVg", "4")
        record = panel_single(r)
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert (
            record.mode == "AVE" and r.sim.acq_mode == "SAM" and r.sim.record is record
        )
        await screen(r, refusal="Average")
        assert not r.store.list()


@pytest.mark.parametrize("stop", ["timeout", "configure"])
@pytest.mark.parametrize("average", [False, True])
async def test_configure_reads_a_completion_after_a_stop(bench, stop, average):
    async with bench() as r:
        if stop == "timeout":
            await interrupted(r)
        else:
            await tool(r, "scope_status")
            r.quiet()
            r.sim.trigger_mode = "NORM"
            r.sim.press_single()
            await tool(r, "scope_configure", run=False)
        if average:
            r.average()
            r.sim.turn("ACQuire:NUMAVg", "4")
        r.sim.trigger_source = "LINE"
        panel_single(r)
        change = {"averages": 4} if average else {"mode": "sample"}
        await tool(r, "scope_configure", acquisition=change)
        assert COUNT in r.sent and r.sim.numacq == (4 if average else 1)
        r.sim.turn("CH4:SCALE", "2")
        r.clock.sleep(2)
        assert (await screen(r))["warnings"] == [ZERO]


async def test_a_reduced_target_does_not_retire_the_stop(bench):
    async with bench() as r:
        r.average()
        await tool(r, "scope_status")
        partial(r, 3)
        await tool(r, "scope_configure", run=False)
        r.clock.sleep(2)
        await tool(r, "scope_status")
        r.sim.turn("ACQuire:NUMAVg", "2")
        assert r.sim.numacq == 3
        assert stop_warning(r) in (await screen(r))["warnings"]


@pytest.mark.parametrize("query", ["ACQUIRE:NUMACQ", "WAVFRM"])
async def test_timeout_ends_io_without_publication(bench, query):
    async with bench() as r:
        panel_single(r)
        r.sim.reply_delay_s[query] = 100
        command = COUNT if query == "ACQUIRE:NUMACQ" else WAVE
        await screen(r, refusal=command)
        assert r.events("reauthorize") and not r.store.list()
        assert [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ][-1] == command


async def test_restore_reenabled_channel_refused_before_transfer(bench):
    async with bench() as r:
        r.sim.turn("SELect:CH1", "ON")
        old = panel_single(r)
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("SELect:CH1", "OFF")
        latest = panel_single(r)
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert r.sim.numacq == 1 and "CH1" not in latest.channels
        assert r.sim._source_record("CH1") is old
        await screen(
            r,
            "CH4",
            "CH1",
            refusal="a setup restore turned on CH1 and no later acquisition has been observed",
        )
        read_only(r)


@pytest.mark.parametrize("zeroed", [True, False])
async def test_an_offset_sent_after_a_restore_leaves_true_evidence(bench, zeroed):
    # That write may zero the count or leave it: the bench hasn't shown which. CH1
    # waits for a later acquisition either way, and only a zero shows the next one.
    async with bench(zero_lag_s=1.0 if zeroed else 1e6) as r:
        for setting, value in (
            ("SELect:CH1", "ON"),
            ("CH1:SCA", "1"),
            ("CH1:OFFS", "2"),
        ):
            r.sim.turn(setting, value)
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("SELect:CH1", "OFF")
        panel_single(r)
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert r.sim.channels["CH1"].offset == 2
        assert r.sim.numacq == (0 if zeroed else 1)
        if zeroed:
            panel_single(r)
        assert r.sim.numacq == 1
        refusal = None if zeroed else "a setup restore turned on CH1"
        await screen(r, "CH1", "CH4", refusal=refusal)


@pytest.mark.parametrize("completion", ["panel", "capture"])
async def test_restored_channel_waits_for_observed_acquisition(bench, completion):
    async with bench() as r:
        r.sim.turn("SELect:CH1", "ON")
        panel_single(r)
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("SELect:CH1", "OFF")
        latest = panel_single(r)
        for _ in range(2):
            await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
            assert r.sim.numacq == 1 and r.sim._source_record("CH4") is latest
            await screen(r, "CH1", refusal="a setup restore turned on CH1")
            assert WAVE not in r.sent
            assert (await screen(r, "CH4"))["warnings"] == []

        r.sim.turn("CH4:SCALE", "2")
        r.clock.sleep(2)
        assert r.sim.numacq == 0
        await screen(r, "CH1", refusal="a setup restore turned on CH1")
        if completion == "capture":
            await r.call()
        else:
            panel_single(r)
            assert r.sim.numacq == 1
        assert r.sim.record.complete and "CH1" in r.sim.record.channels
        await screen(r, "CH1", "CH4")


@pytest.mark.parametrize("unread", ["before", "after", "count"])
async def test_unread_restore_evidence_cannot_clear_channel_refusal(bench, unread):
    async with bench() as r:
        r.sim.turn("SELect:CH1", "ON")
        panel_single(r)
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("SELect:CH1", "OFF")
        panel_single(r)
        r.reply(
            COUNT if unread == "count" else "SELect:CH1?",
            b"?",
            when=lambda: (
                any(s.startswith("*RST;") for s in r.sent) == (unread != "before")
            ),
        )
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        r.tap.rewrite = None
        assert r.sim.numacq == 1 and "CH1" not in r.sim.record.channels
        reason = "turned on" if unread == "count" else "may have turned on"
        await screen(r, "CH1", refusal=f"a setup restore {reason} CH1")
        read_only(r)


async def test_reducing_numavg_before_first_read_preserves_stop_warning(bench):
    async with bench() as r:
        r.average()
        await tool(r, "scope_status")
        partial(r, 3)
        await tool(r, "scope_configure", run=False)
        warning = stop_warning(r)
        r.clock.sleep(2)
        await tool(r, "scope_configure", acquisition={"averages": 2})
        assert not r.sim.record.complete and r.sim.numacq == 3
        assert warning in (await screen(r))["warnings"]


async def test_partial_average_after_cancelled_sample_arm_is_refused(bench):
    async with bench() as r:
        await arm(r)
        await tool(r, "scope_configure", run=False)
        r.clock.sleep(2)
        assert not r.sim.record.complete and r.sim.numacq == 0
        r.sim.turn("ACQuire:MODe", "AVErage")
        r.sim.turn("ACQuire:NUMAVg", "4")
        r.sim.trigger_source = "LINE"
        r.sim.press_single()
        r.clock.sleep(2.1)
        r.sim.press_stop()
        r.clock.sleep(2)
        assert r.sim.numacq == 1
        await screen(
            r, refusal="partial Average: the acquisition count is 1, NUMAVG is 4"
        )
        read_only(r)


@pytest.mark.parametrize("lease_kept", [False, True])
async def test_partial_count_equal_to_new_panel_target_still_needs_warning(
    bench, lease_kept
):
    async with bench() as r:
        r.average()
        if lease_kept:
            await tool(r, "scope_configure", run=False)
        else:
            await tool(r, "scope_status")
        partial(r, 2)
        await tool(r, "scope_configure", run=False)
        warning = stop_warning(r)
        assert ("SET?" in r.sent) != lease_kept
        r.sim.turn("ACQuire:NUMAVg", "2")
        assert not r.sim.record.complete and r.sim.numacq == 2
        assert warning in (await screen(r))["warnings"]


async def test_partial_average_after_stopping_panel_sample_is_refused(bench):
    async with bench() as r:
        await tool(r, "scope_status")
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        await tool(r, "scope_configure", run=False)
        assert "SET?" in r.sent and r.sim.numacq == 0
        r.average()
        r.sim.trigger_source = "LINE"
        r.sim.press_single()
        r.clock.sleep(1.55)
        r.sim.press_stop()
        r.clock.sleep(1)
        assert r.sim.numacq == 1
        await screen(
            r, refusal="partial Average: the acquisition count is 1, NUMAVG is 4"
        )
        read_only(r)


async def test_late_status_reply_cannot_make_an_unsettled_count_evidence(bench):
    async with bench() as r:
        await tool(r, "scope_configure", run=False)
        r.average()
        r.sim.press_single()
        r.clock.sleep(1.55)
        assert r.sim.record.complete and r.sim.numacq == 1
        await tool(r, "scope_configure", run=False)
        # Average now counts immediately. Inject the stale reply explicitly.
        r.reply(COUNT, b"0")
        r.sim.reply_delay_s["ACQUIRE:NUMACQ"] = 1.1
        status = await tool(r, "scope_status")
        assert status["acquisition"]["numacq"] == 0 and r.sim.numacq == 1
        r.sim.reply_delay_s["ACQUIRE:NUMACQ"] = 0
        r.tap.rewrite = None
        assert stop_warning(r) in (await screen(r))["warnings"]


async def test_completed_average_after_average_timeout_retires_stop(bench):
    async with bench() as r:
        r.average()
        await interrupted(r)
        r.sim.trigger_source = "LINE"
        panel_single(r)
        assert r.sim.numacq == 4
        assert (await screen(r))["warnings"] == []


# The stop record's evidence, row by row (the table beside ScopeDriver's
# tracker in driver.py). Each row is an event; each case says what a later
# settled count read must, or mustn't, establish after it.

MODE = "TRIGger:A:MODe"


async def one_constituent_of_four(r):
    """A later panel Average stopped after one constituent: a count (1) the
    stopped Sample couldn't leave, so only a completion explains it."""
    r.average()
    r.sim.trigger_source = "LINE"
    r.sim.press_single()
    r.clock.sleep(1.55)
    r.sim.press_stop()
    r.clock.sleep(2)
    assert r.sim.numacq == 1
    await screen(r, refusal="partial Average: the acquisition count is 1, NUMAVG is 4")
    read_only(r)


def completed_single(r, *, mode="SAMple", averages=None):
    """A later panel Single that completes, its count read settled."""
    r.sim.turn("ACQuire:MODe", mode)
    if averages is not None:
        r.sim.turn("ACQuire:NUMAVg", str(averages))
    r.sim.trigger_source = "LINE"
    panel_single(r)
    return r.sim.numacq


@pytest.mark.parametrize("average", [False, True])
async def test_setup_save_at_a_stop_gives_the_target_in_the_bench_field_order(
    bench, average
):
    async with bench() as r:
        await tool(r, "scope_status")
        if average:
            r.average()
            partial(r, 2)
        else:
            r.quiet()
            r.sim.trigger_mode = "NORM"
            r.sim.press_single()
        mode = "AVE" if average else "SAM"
        saved = []

        def save(cmd):
            if cmd == "SET?":
                saved.append(r.sim._learn_string())

        r.tap.after = save
        await tool(r, "scope_configure", run=False)
        r.tap.after = None
        # The bench's SET? has NUMEnv between MODe and NUMAVg.
        (learn,) = saved
        assert f";MOD {mode};NUME INFI;NUMAV " in learn
        assert r.sent.count("SET?") == 1 and not r.sim.record.complete
        r.clock.sleep(2)
        if average:
            assert completed_single(r, mode="AVErage") == 4
            assert (await screen(r))["warnings"] == []
        else:
            await one_constituent_of_four(r)


@pytest.mark.parametrize("average", [False, True])
async def test_readback_in_the_same_call_gives_the_target(bench, average):
    async with bench() as r:
        # Keep the lease, so the stop has no setup save to read.
        await tool(r, "scope_configure", run=False)
        if average:
            r.average()
            r.sim.press_single()
            r.clock.sleep(1.55)
            assert r.sim.running and 0 < len(r.sim.acquisitions) < 4
            change = {"mode": "average", "averages": 4}
        else:
            r.quiet()
            r.sim.trigger_mode = "NORM"
            r.sim.press_single()
            r.clock.sleep(3)
            change = {"mode": "sample"}
        out = await tool(r, "scope_configure", acquisition=change, run=False)
        assert out["acquisition"]["mode"]["accepted"] == change["mode"]
        assert "SET?" not in r.sent and r.sent.index(COUNT) < r.sent.index(STOP)
        assert not r.sim.record.complete
        r.clock.sleep(2)
        if average:
            assert completed_single(r, mode="AVErage") == 4
        else:
            assert completed_single(r) == 1
        for _ in range(2):
            status = await tool(r, "scope_status")
            assert status["acquisition"]["numacq"] == (4 if average else 1)
        assert (await screen(r))["warnings"] == []


@pytest.mark.parametrize("later", ["partial", "fewer_averages", "sample"])
async def test_confirmed_trigger_put_back_zeroes_the_count_after_an_average_timeout(
    bench, later
):
    async with bench() as r:
        r.average()
        await interrupted(r)
        assert r.sim.trigger_mode == "AUTO" and f"{MODE} AUTO" in r.sent
        r.clock.sleep(2)
        assert r.sim.numacq == 0
        if later == "partial":
            await one_constituent_of_four(r)
        elif later == "fewer_averages":
            assert completed_single(r, mode="AVErage", averages=2) == 2
            assert (await screen(r))["warnings"] == []
        else:
            assert completed_single(r) == 1
            assert (await screen(r))["warnings"] == []


@pytest.mark.parametrize("put_back", ["unconfirmed", "no_change"])
async def test_put_back_that_changes_nothing_known_establishes_nothing(bench, put_back):
    async with bench() as r:
        r.average()
        if put_back == "no_change":
            r.quiet()
            r.sim.trigger_mode = "NORM"
            await r.call(timeout_s=0, refusal="no trigger")
            assert f"{MODE} AUTO" not in r.sent
        else:
            r.quiet()
            r.reply(f"{MODE}?", b"NORMAL", when=lambda: f"{MODE} AUTO" in r.sent)
            await r.call(timeout_s=0, refusal="original trigger mode")
            r.tap.rewrite = None
            assert r.sim.trigger_mode == "AUTO"
        assert not r.sim.running and not r.sim.record.complete
        generation = r.worker.state.generation
        r.clock.sleep(2)
        # Two of four: a count the interrupted Average could have left. The
        # scope oracle's history knows it completed, so no on-screen fetch:
        # the stop record itself must outlive it (the stricter guess).
        assert completed_single(r, mode="AVErage", averages=2) == 2
        for _ in range(2):
            assert (await tool(r, "scope_status"))["acquisition"]["numacq"] == 2
        assert r.driver.stopped_single(generation)


def restore_refusal(ch, *, read=True):
    stopped = "stopped" if read else "may have stopped"
    return (
        f"a setup restore {stopped} a running acquisition, so {ch} may hold an"
        " earlier record's data, and no later acquisition has been observed"
    )


@pytest.mark.parametrize("running", ["single", "continuous", "unread"])
async def test_restore_that_finds_the_scope_running_refuses_every_channel(
    bench, running
):
    async with bench(keep_ready_record=False) as r:
        r.sim.turn("SELect:CH1", "ON")
        r.sim.turn("SELect:D0", "ON")
        panel_single(r)
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.turn("SELect:D0", "OFF")  # the restore turns it on
        if running == "single":
            r.quiet()
            r.sim.turn("TRIGger:A:MODe", "NORMal")
            r.sim.press_single()
        elif running == "continuous":
            r.sim.press_run()
        r.clock.sleep(5)
        assert r.sim.running == (running != "unread") and r.sim.channels["CH1"].on
        mark = len(r.tap.received)
        r.reply(
            STATE,
            b"?",
            when=lambda: running == "unread" and "SET?" in r.tap.received[mark:],
        )
        await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        r.tap.rewrite = None
        if running == "continuous":
            assert r.sim.record.complete and "CH1" in r.sim.record.channels
        elif running == "single":
            assert "CH1" not in r.sim.record.channels
            assert r.sim._source_record("CH1").id != r.sim.record.id
        for ch in ("CH4", "CH1", "D0"):
            refusal = restore_refusal(ch, read=running != "unread")
            assert "take a new capture" in await screen(r, ch, refusal=refusal)
            read_only(r)
        generation = r.worker.state.generation
        assert r.driver.stopped_single(generation) == (running == "single")
        # A completion seen after the restore is a record of every channel on.
        if running == "single":
            r.sim.trigger_source = "LINE"
            r.sim.turn("TRIGger:A:MODe", "AUTO")
            panel_single(r)
        else:
            # Its put-back of Auto zeroes the count.
            await r.call(channels=["CH4", "CH1"])
        assert {"CH1", "CH4"} <= set(r.sim.record.channels)
        warnings = [] if running == "single" else [ZERO]
        assert (await screen(r, "CH4", "CH1", "D0"))["warnings"] == warnings


@pytest.mark.parametrize("change", [{"averages": 2}, {"mode": "sample"}, {}])
async def test_configure_stop_keeps_the_target_before_its_acquisition_changes(
    bench, change
):
    async with bench() as r:
        await tool(
            r,
            "scope_configure",
            acquisition={"mode": "average", "averages": 4},
            timebase={"seconds_per_div": 1},
            trigger={"mode": "normal", "source": "line"},
        )
        r.sim.press_single()
        r.clock.sleep(24)
        assert r.sim.running and r.sim.numacq == 2
        await tool(r, "scope_configure", acquisition=change, run=False)
        r.clock.sleep(3)
        record = r.sim.record
        assert not r.sim.running and not record.complete
        assert r.sim.numacq == (0 if "mode" in change else 2)
        if "mode" in change:  # it started the Single again, and none completed
            await screen(r, "CH4", refusal=EITHER.replace("CH1", "CH4"))
            assert r.driver.stopped_single(r.worker.state.generation)
            return
        data = await screen(r, "CH4")
        assert r.sim.record is record
        assert stop_warning(r) in data["warnings"]


async def test_completed_panel_average_cannot_be_judged_by_a_later_target(bench):
    async with bench() as r:
        await tool(
            r,
            "scope_configure",
            acquisition={"mode": "average", "averages": 4},
            trigger={"mode": "normal", "source": "line"},
            timebase={"seconds_per_div": 0.001},
        )
        record = panel_single(r)
        assert r.sim.numacq == 4
        await tool(r, "scope_configure", acquisition={"averages": 16})
        message = await screen(r, refusal="can't establish Average completion")
        assert r.sim.record is record and record.complete
        assert (
            "from the current settings" in message and "partial Average" not in message
        )
        assert "acquisition count is 4, NUMAVG is 16" in message
        assert "re-run the capture" in message
        read_only(r)


# --- The digital lines ----------------------------------------------------------------


async def test_on_screen_lines_say_their_settings_were_read_now(bench):
    async with bench() as r:
        r.digital("D0", "D9")
        record = panel_single(r)
        data = await screen(r, "D9", "CH4", "D0")
        assert data["notes"].count(LINES_REUSED) == 1
        assert r.store.get(data["capture_id"]).digital.lines.asked == ("D9", "D0")
        assert r.sim.record is record
        writes = [c for c in r.sent if "?" not in c]
        assert writes[0] == "HEADer OFF"
        assert all(c.startswith("DATa:") for c in writes[1:])


@pytest.mark.parametrize(
    ("names", "reply", "refusal"),
    [
        (["D0", "D9"], (None, b""), "turn D9 on, then read the screen again"),
        (["CH4", "D9"], ("SELect:D9?", b"?"), "couldn't read whether D9 is on"),
        (["digital"], ("SELect:D5?", b"?"), "couldn't read whether D5 is on"),
        (["digital"], ("SELect:D0?", b"0"), "needs a line that is on now"),
    ],
)
async def test_on_screen_refuses_a_line_that_doesnt_read_on(
    bench, names, reply, refusal
):
    async with bench() as r:
        r.digital("D0")
        panel_single(r)
        r.reply(*reply)
        await screen(r, *names, refusal=refusal)
        read_only(r)
        assert not r.sim.lines["D9"].on


@pytest.mark.parametrize(
    "by", ["panel", "direct", "configure", "restore", "capture", "arm", "run"]
)
async def test_lines_turned_on_after_the_record_are_read(bench, by):
    # The scope records every line, on or off. The record on screen has D0's edge. The
    # one before it, taken with D0 on, has none.
    async with bench() as r:
        r.sim.lines["D0"].on = True
        panel_single(r)
        snap = await tool(r, "scope_setup_snapshot")
        r.digital()
        r.sim.time_scale = 0.001
        record = panel_single(r)
        d0 = {"lines": {"D0": {"enabled": True}}}
        if by == "panel":
            r.sim.turn("SELect:D0", "ON")
        elif by == "direct":
            await tool(r, "command_set", instrument="scope", command="SELect:D0 ON")
        elif by == "configure":
            await tool(r, "scope_configure", digital=d0)
        elif by == "restore":
            await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        elif by == "arm":
            r.quiet()
            await tool(r, "scope_arm", channels=["D0"])
            await tool(r, "scope_configure", run=False)
        else:
            if by == "run":  # still running as the capture turns D0 on
                r.sim.press_run()
                r.clock.sleep(4)
                record = None
            r.quiet()
            await r.call(channels=["D0"], timeout_s=0, refusal="no trigger")
        data = await screen(r, "D0", "CH4")
        assert record in (None, r.sim.record)
        assert data["digital"]["summary"]["lines"][0]["transitions"] == 1
