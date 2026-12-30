"""Siglent's SDS1000X-E scopes on the type of scope that doesn't count its records, over
their simulated scope, through the server. ``scope_truth`` judges what a recording says by
what the simulator knows of it."""

import pytest
from instruments.test_siglent_sds import SINE, STEP, judged, stop
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit

from beamfind.instruments.base import ToolError
from beamfind.instruments.siglent_sds1000xe import FORCED, SIGN, SiglentSDS1000XE
from beamfind.scope.uncounted import RAN_ON
from beamfind.setup_tools import _supported
from beamfind.sim._scope_records import Signal
from beamfind.sim.siglent_sds1000xe import Answers, SimSiglentSDS1000XE

pytestmark = pytest.mark.anyio


@pytest.fixture(name="bench")
def siglent_bench(tmp_path, unit_config, monkeypatch):
    def start(model="SDS1104X-E", **answers):
        answers = Answers(**({"recovers_by": "reopen"} | answers))
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, SiglentSDS1000XE),
            SiglentSDS1000XE,
            lambda clock: SimSiglentSDS1000XE(model, clock=clock, answers=answers),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    def paired(clock, serial):  # as its shortest record length needs
        answers = Answers(stale_s=0.0)
        sim = SimSiglentSDS1000XE(serial=serial, clock=clock, answers=answers)
        sim.panel_set("C2", on=True)
        return sim

    await run_conformance(
        SiglentSDS1000XE,
        paired,
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"C{ch[2:]}", on=False),
        error_read=(),
        learn_add=lambda text, added: text + added,
    )


async def test_only_the_models_that_it_knows(bench, unit_config):
    driver = SiglentSDS1000XE(scope_unit(unit_config, SiglentSDS1000XE))
    said = "Siglent Technologies,{},1234567,8.2.6.1.37R9"
    for other in ("SDS1104X HD", "SDS2204X-E"):
        with pytest.raises(ToolError, match="isn't one this driver lists"):
            driver.check_identity(said.format(other))
    four = dict.fromkeys(("SDS1104X-E", "SDS1204X-E", "SDS1104X-U"), 4)
    for name, count in {"SDS1202X-E": 2, **four}.items():
        assert (
            len(driver.check_identity(said.format(name)).row.channel_names()) == count
        )
    async with bench("SDS1202X-E") as (call, _, tap, app, _):
        ways = {w.connects_by: w for w in _supported(app) if w.driver == driver.model}
        assert "Siglent Technologies SDS1202X-E" in ways["network"].models
        for told in ("models", "from_manual"):
            usb, network = (getattr(ways[how], told) for how in ("USB", "network"))
            assert len(usb) == len(network) - 1
        assert [*(await call("scope_status"))["channels"]] == ["CH1", "CH2"]
        # What it may not answer isn't asked, since that would cost the connection.
        for command, why in {
            "C3:VDIV?": "no CH3",
            "C2:TRLV?": "trigger on CH2",
        }.items():
            ask = {"instrument": "scope", "command": command}
            assert why in await call("command_query", fails=True, **ask)
            assert command not in tap.received


# As in the test of the SDS800X HD: the scope's answers, what's on it before, what somebody
# does while it waits, and what comes of it.
@pytest.mark.parametrize(
    "answers,before,act,found",
    [
        ({}, {}, None, "trigger"),
        ({}, {"signal": STEP}, None, "force"),
        ({}, {"never": True, "signal": STEP}, None, "force"),
        ({"header": "LONG", "stale_s": 1.4}, {}, None, "trigger"),
        ({"header": "OFF", "stopped_says": "as it was"}, {}, None, "trigger"),
        ({}, {"part": (4, 100, 7)}, None, "trigger"),
        ({}, {"waits": True, "signal": STEP}, None, "force"),
        # A length that needs a limit, on a scope that says 1 for every point.
        ({"every_point": 1}, {"part": (1, 0, 0), "deep": 1_400_000, "slow": 5e-5}, None, "trigger"),
        ({}, {"model": "SDS1202X-E"}, None, "trigger"),
        ({}, {"signal": STEP}, stop, "CH1 is left out: the scope has no recording"),
        (
            {"nothing_there": "zero"},
            {"signal": STEP},
            stop,
            "CH1 is left out: the scope has no recording",
        ),
        ({"stopped_memory": "old"}, {"signal": STEP}, stop, "the same as before"),
        # Somebody lets it run again once it has triggered, or turns a knob in a read.
        ({}, {"then": lambda sim: sim.panel_set(sweep="AUTO")}, None, "the scope ran again"),
        ({"stale_s": 0.0}, {"first": lambda sim: sim.panel_single(), "slow": 1e-2}, None, "the scope ran again"),
        ({}, {"then": lambda sim: sim.panel_set("C1", scale=1.0), "on_screen": 1e-3}, None, "somebody changed CH1"),
        ({}, {"deep": 1_400_000, "slow": 2e-3, "on_screen": 5e-4}, None, "CH1 is left out: it has over 357002 points"),
        ({}, {"on_screen": 1e-3}, None, "This was read from the screen"),
        ({}, {"on_screen": 5e-4}, None, "could be read. CH1 is left out: it has 7000 points"),
    ],
)  # fmt: skip
async def test_a_recording_is_called_new_only_if_it_is(
    bench, answers, before, act, found
):
    """And its volts and times are right, and other programs' settings are left alone."""
    model = before.get("model", "SDS1104X-E")
    async with bench(model, **answers) as (call, sim, tap, app, clock):
        await call("scope_status")  # the first result begins with the notice
        if before.get("never"):
            sim.panel_set(sweep="NORM", level=1.0)
        # The second channel goes off the screen at both ends.
        sim.panel_set("C1", probe=10.0)
        sim.panel_set("C1", scale=0.5, offset=-0.7)
        sim.panel_set("C2", scale=0.5, invert=True, unit="A")
        sim.panel_set("C2", on=True)
        deep, a_div = before.get("deep", 14_000), before.get("slow", 1e-3)
        sim.panel_set(time_scale=a_div, level=1.0, depth=deep)
        sim.put("C1", before.get("signal", SINE))
        sim.put("C2", Signal("sine", 3.0, -3.0, hz=0.21 / a_div, noise=1))
        clock.sleep(2)
        sim.part = part = before.get("part", (0, 0, 0))
        if "waits" in before:  # a Single, which a second one would end
            sim.panel_single()
            clock.sleep(1)
        done = []

        def while_it_waits(message):
            waits = sim.running and clock.now > sim.acquisitions[-1].ready + 2
            if act and not done and message == "SAST?" and waits:
                done.append(act(sim))
            # Of the first channel's last read.
            reads = sum(m == "C1:WF? DAT2" for m in tap.received)
            last = reads == (1 if "on_screen" in before else 3)
            if "then" in before and last and message == "C1:OFST?" and not done:
                done.append(before["then"](sim))
            if "first" in before and reads == 2 and message == "HSMD?" and not done:
                done.append(not sim.running and before["first"](sim))

        tap.before = while_it_waits
        began, fails = clock.now, "left out" in found or "somebody" in found
        ask = {"timeout_s": 5, "if_no_trigger": "force"}
        if "on_screen" in before:
            sim.panel_run_stop()
            clock.sleep(2)
            ask = {"record": "on_screen"}
            sim.panel_set(time_scale=before["on_screen"])
        out = await call("scope_capture", fails=fails, **ask)
        assert sim.part == part
        if fails:
            assert found in out and app.capture_store.list() == []
            tap.before = None
            sim.put("C1", SINE)
            if "deep" in before:
                sim.panel_run_stop()
                sim.panel_set(time_scale=1e-3, depth=14_000)
            out, found = await call("scope_capture"), "trigger"
        # After the force it runs on in auto, until Beamfind stops it.
        wrong = judged(app, sim, out, began)
        if "then" in before and "ran again" in found:  # and the notes say so
            wrong.remove("samples: they are of several records")
        assert [w for w in wrong if found != "force" or "auto" not in w] == []
        by = {"trigger": "trigger or Force key", "force": "forced by Beamfind"}
        assert out["trigger"] == by.get(found, "not known")
        assert (out["recording"] == "new") is (found in by)
        for text in (RAN_ON, FORCED):
            assert (text in out["notes"]) is (found == "force")
        assert found in by or found in out["notes"][0]
        if found in by and "waits" not in before and not fails:
            was = "normal" if before.get("never") else "auto"
            assert f"The scope's trigger mode was {was} before this." in out["notes"]
        ask = {"capture_id": out["capture_id"], "channel": "CH1"}
        part = await call("capture_window", **ask, start_s=0, stop_s=1e-6)
        assert (out["notes"][0] in part["notes"]) is (found not in by)
        second = out["channels"]["CH2"]
        assert second["clipped"] > 0 and second["max"] < 2
        assert second["inverted"] is True


@pytest.mark.parametrize("offset_s", [0.0, 4e-3, -3e-3])
@pytest.mark.parametrize("shows", ["earlier", "later"])
async def test_the_times_are_right_or_the_result_doubts_them(bench, offset_s, shows):
    async with bench(delay_shows=shows) as (call, sim, _, app, _):
        sim.put("C1", SINE)
        sim.panel_set(depth=14_000)
        time = {"seconds_per_div": 1e-3, "offset_s": offset_s}
        out = await call("scope_configure", timebase=time, trigger={"level": 0.5})
        assert (SIGN in str(out["notes"])) is bool(offset_s)
        began = sim.clock()
        out = await call("scope_capture")
        found = [text.split(":")[0] for text in judged(app, sim, out, began)]
        assert bool(found) is (shows == "later" and bool(offset_s))
        doubt = f"off by {2 * abs(offset_s):g} s"
        assert (doubt in str(out["notes"])) is bool(offset_s)
        part = {"capture_id": out["capture_id"], "channel": "CH1"}
        part = await call("capture_window", **part, start_s=0, stop_s=1e-5)
        assert part["mode"] == "raw" and "not its own" not in str(part["notes"])
        assert (doubt in str(part["notes"])) is bool(offset_s)
        # An offset of four digits, at a scale that shows more than three.
        sim.panel_set("C1", scale=0.005)
        sim.panel_set("C1", offset=-1.234)
        out = await call("scope_capture", if_no_trigger="force", timeout_s=1)
        assert "CH1's offset with three digits only" in str(out["notes"])


def channel(**settings):
    return {"channels": {"CH1": settings}}


AUTO = {"run": True, "trigger": {"mode": "auto"}}


# What the scope does before, what's asked, and what the error or a note says. None: taken.
@pytest.mark.parametrize(
    "stopped,asked,found",
    [
        (False, {"timebase": {"seconds_per_div": 1e-3, "record_length": 140_000}}, None),
        (False, {"timebase": {"seconds_per_div": 1e-3, "offset_s": 2.0}}, None),
        (False, {"timebase": {"record_length": 60_000}}, "no record_length 60000"),
        (False, {"timebase": {"record_length": 70_000}}, "the scope took 14000000"),
        (False, channel(probe_ratio=3.7), "The nearest it can be: 2 and 5"),
        (False, channel(probe_ratio=10.0, scale_per_div=5.0, offset=12.34567), None),
        (False, channel(offset=0.0, enabled=True, coupling="ac", bandwidth_limit="20mhz"), None),
        (False, channel(scale_per_div=50.0), "50 V was asked for, and the scope took 10 V"),
        (False, {"trigger": {"slope": "either", "level": 0.5, "holdoff_s": 1e-3}}, None),
        (False, {"trigger": {"source": "line"}}, None),
        (
            False,
            channel(scale_per_div=0.002, offset=-1.009) | {"trigger": {"level": 0.996}},
            "0.996 V was asked for, and the scope took 1 V",
        ),
        (False, {"acquisition": {"mode": "peak"}}, None),
        (False, {"run": False}, None),
        (False, {"trigger": {"mode": "normal"}}, None),
        # What a stopped scope would ignore, or start by.
        (False, {"run": False, "trigger": {"mode": "normal"}}, "has no trigger mode"),
        (False, {"run": False, "acquisition": {"mode": "peak"}}, "in a call of its own"),
        (True, {"timebase": {"record_length": 140_000}}, "only while it runs"),
        (True, {"run": True}, "doesn't say which trigger mode"),
        (True, AUTO | {"timebase": {"record_length": 140_000}}, None),
        (True, AUTO | {"acquisition": {"mode": "peak"}}, None),
        (True, {"timebase": {"seconds_per_div": 1e-3}}, None),
    ],
)  # fmt: skip
async def test_a_setting_that_got_lost_is_never_called_taken(
    bench, stopped, asked, found
):
    async with bench() as (call, sim, tap, _, clock):
        clock.sleep(1)
        if stopped:
            sim.panel_run_stop()
        mark = len(tap.received)
        out = await call("scope_configure", fails=found is not None, **asked)
        assert found is None or found in out
        if found and "Nothing was changed" in out:
            assert all("?" in message for message in tap.received[mark:])
        if found is None:
            assert all(
                setting["requested"] == setting["accepted"]
                or setting["requested"] == pytest.approx(setting["accepted"], rel=1e-2)
                for setting in out["settings"].values()
            )


@pytest.mark.parametrize(
    "stopped,also_on,depth,length,model",
    [
        (False, (), 14_000_000, 140_000, "SDS1104X-E"),
        (False, ("C2",), 14_000_000, 70_000, "SDS1104X-E"),
        (True, (), 14_000_000, 140_000, "SDS1104X-E"),
        # 700,000 each, which gives twice as many here
        (False, ("C2",), 1_400_000, 70_000, "SDS1104X-E"),
        # No pair, so an X-E would keep its longer ones, and an X-U has one memory.
        (False, ("C3",), 14_000_000, 140_000, "SDS1104X-E"),
        (False, ("C3",), 14_000_000, 70_000, "SDS1104X-U"),
        (False, ("C2", "C3"), 14_000_000, 35_000, "SDS1104X-U"),
    ],
)
async def test_a_first_capture_that_is_too_long_says_what_to_call(
    bench, stopped, also_on, depth, length, model
):
    """The scope starts with 14 million points. Each call that the refusal names works."""
    async with bench(model) as (call, sim, _, _, clock):
        sim.put("C1", SINE)
        for channel in also_on:
            sim.panel_set(channel, on=True)
        ask = {} if depth == 14_000_000 else {"channels": ["CH1"]}
        sim.panel_set(time_scale=2e-3 if ask else 1e-3, level=1.0, depth=depth)
        clock.sleep(1)
        if stopped:
            sim.panel_run_stop()
        why = await call("scope_capture", fails=True, **ask)
        last = f'scope_configure with {{"timebase": {{"record_length": {length}}}}}'
        first = 'scope_configure with {"run": true, "trigger": {"mode": "auto"}}'
        assert last in why and (first in why) is stopped
        assert why.find(first) < why.index(last)
        assert sim.running is not stopped  # a running one lost nothing
        if stopped:
            await call("scope_configure", **AUTO)
        await call("scope_configure", timebase={"record_length": length})
        out = await call("scope_capture", **ask)
        assert length <= out["channels"]["CH1"]["points"] <= 2 * length


@pytest.mark.parametrize(
    "panel,why",
    [
        ({"time_mode": "XY"}, "its time mode is XY"),
        ({"history": True}, "its history is on"),
        ({"type": "AVERAGE"}, "in average mode"),
    ],
)
async def test_what_isnt_one_plain_recording_is_refused_first(bench, panel, why):
    """Before anything changes, since an arm that can't be fetched loses the event."""
    async with bench() as (call, sim, tap, _, _):
        sim.panel_set(depth=14_000, **panel)
        await call("scope_status")
        mark = len(tap.received)
        for tool in ("scope_capture", "scope_arm"):
            assert why in await call(tool, fails=True)
        assert all("?" in message for message in tap.received[mark:])


async def test_the_picture_is_the_scopes_bitmap(bench):
    """At 48 bytes a read, and as slow as an owner's scope answered."""
    async with bench() as (call, sim, tap, _, clock):
        sim.on_read_request = lambda size: clock.sleep(0.0025)
        out = await call("scope_screenshot")
        assert "SCDP" in tap.received and out["running"] is True
