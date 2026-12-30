"""The Rigol DHO800 and DHO900 family on the type of scope that doesn't count its records,
over its simulated scope, through the server. What it shares with the DS1000Z is tested
there. ``scope_truth`` judges what a result says by what the simulator knows of it."""

import re
from functools import partial

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit
from scope_truth import Claim, ClaimedChannel, Judge

from beamfind.capture_tools import _load_waveform
from beamfind.first_contact import known_from
from beamfind.instruments import rigol_dho800, rigol_ds1000z
from beamfind.instruments.base import ToolError, check_driver
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.rigol_dho800 import SET_TO_NORMAL, RigolDHO800
from beamfind.sim._scope_records import Signal
from beamfind.sim.rigol_dho800 import Answers, SimRigolDHO800
from beamfind.sim.rigol_ds1000z import SimRigolDS1000Z

pytestmark = pytest.mark.anyio
STEP = Signal("step", 2.0, 0.0, at=1e9, noise=2)  # it never comes
SINE = Signal("sine", 2.5, -1.0, hz=330, noise=2)


@pytest.fixture(name="bench")
def rigol_bench(tmp_path, unit_config, monkeypatch):
    def start(model="DHO804", **answers):
        answers = Answers(**({"recovers_by": "reopen"} | answers))
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, RigolDHO800),
            RigolDHO800,
            lambda clock: SimRigolDHO800(model, clock=clock, answers=answers),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    check_driver(RigolDHO800)
    await run_conformance(
        RigolDHO800,
        lambda clock, serial: SimRigolDHO800(
            serial=serial,
            clock=clock,
            # Its transport isn't the driver's own, and has no limit.
            answers=Answers(stale_s=0.0, breaks_over=1e9),
        ),
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )


@pytest.mark.parametrize(
    "name,why",
    [
        ("DHO802", None),
        ("DHO924", None),
        ("DHO914S", "its driver is rigol_dho800_s"),
        ("DHO824", "doesn't name it"),
        ("NK DHO924S", "isn't Rigol's own"),
    ],
)
async def test_only_the_models_that_it_knows(bench, unit_config, name, why):
    driver = RigolDHO800(scope_unit(unit_config, RigolDHO800))
    maker = "NK TECHNOLOGIES" if name.startswith("NK") else "RIGOL TECHNOLOGIES"
    reply = f"{maker},{name.removeprefix('NK ')},1234567,00.01.05"
    if why is not None:
        with pytest.raises(ToolError, match=why):
            driver.check_identity(reply)
        return
    async with bench(name) as (call, sim, tap, _, _):
        sim.panel_set(source="EXT" if name == "DHO802" else "CHAN4")
        channels = driver.check_identity(reply).row.channel_names()
        status = await call("scope_status")
        assert [*status["channels"]] == [*channels]
        last = "external" if len(channels) == 2 else "CH4"
        assert (status["trigger"]["source"], status["trigger"]["position"]) == (
            last,
            None,
        )
        # One that it lacks may get no answer, which would cost the connection.
        ask = {"instrument": "scope", "command": ":CHANnel4:SCALe?"}
        out = await call("command_query", fails=len(channels) < 4, **ask)
        assert len(channels) == 4 or "no CH4" in out
        assert (":CHANnel4:SCALe?" in tap.received) is (len(channels) == 4)
        mark = len(tap.received)
        for tool, args in (
            ("scope_capture", {"channels": ["CH4"]}),
            ("scope_capture", {"channels": ["CH4"], "record": "on_screen"}),
            ("scope_arm", {"channels": ["CH4"]}),
            ("scope_configure", {"channels": {"CH4": {"offset": 0}}, "run": False}),
            ("scope_configure", {"trigger": {"source": "CH4", "mode": "normal"}}),
        ):
            if len(channels) < 4:
                said = await call(tool, fails=True, **args)
                assert "CH4" in said and "internal" not in said
                assert tap.received[mark:] == []


@pytest.mark.parametrize(
    "module,family,make_sim",
    [
        (rigol_ds1000z, rigol_ds1000z.RigolDS1000ZS, SimRigolDS1000Z),
        (rigol_dho800, rigol_dho800.RigolDHO800S, SimRigolDHO800),
    ],
)
async def test_a_scopes_own_generator_is_named_and_left_alone(
    tmp_path, unit_config, monkeypatch, module, family, make_sim
):
    """A stop doesn't reach it, so whoever asks for one has to hear of it."""
    unit, model = scope_unit(unit_config, family), family.models[0].idn_model
    sims = partial(make_sim, model)
    async with scope_bench(
        tmp_path, unit, family, lambda clock: sims(clock=clock), monkeypatch
    ) as (call, _, tap, _, _):
        out = await call("bench_safe")  # before any call of the scope's own
        assert out["units"]["scope"]["cannot_switch"] == [module.GENERATOR]
        assert not out["all_off"]
        assert module.GENERATOR in (await call("scope_status"))["outputs"]
        await call("scope_configure", run=True, trigger={"mode": "auto"})
        await call("scope_capture", record="on_screen")
        theirs = re.compile(r"^:?(SOUR|OUTP|BOD)", re.IGNORECASE)
        assert not [text for text in tap.received if theirs.match(text)]


@pytest.mark.parametrize(
    "usb,name,driver",
    [
        ("1ab1:04ce", "DS1104Z Plus", "rigol_ds1000z"),
        ("1ab1:04ce", "DS1104Z-S Plus", "rigol_ds1000z_s"),
        ("1ab1:044d", "DHO924", "rigol_dho800"),
        ("1ab1:044d", "DHO924S", "rigol_dho800_s"),
    ],
)
def test_setup_tells_a_scope_with_a_generator_from_one_without(usb, name, driver):
    """They have one USB ID, so setup asks through both drivers at once."""
    claim = [cls for cls in load_drivers(None).values() if usb in cls.usb_ids()]
    found = known_from(claim, f"RIGOL TECHNOLOGIES,{name},1234567,00.01.05")
    assert found is not None and found.driver.model == driver


def judged(app, sim, out, began):
    """What a result says that isn't true of what the screen showed."""
    said = out["settings"]
    with app.capture_store.reader(out["capture_id"]) as record:
        waves = {
            ch: _load_waveform(app.capture_store, record, ch) for ch in out["channels"]
        }
    channels = {}
    for ch, wf in waves.items():
        now = said["channels"][ch]
        settings = {
            "on": now["enabled"], "scale": now["scale_per_div"], "offset": now["offset"],
            "probe": now["probe_ratio"], "coupling": now["coupling"].upper(),
            "invert": now["inverted"], "unit": {"V": "VOLT", "A": "AMP"}[now["unit"]],
        }  # fmt: skip
        channels[f"CHAN{ch[2:]}"] = ClaimedChannel(wf.volts(), wf.t0, wf.dt, settings)
    causes = {"trigger or Force key": "trigger or key", "not known": None}
    time = said["timebase"]
    claim = Claim(
        about=tuple(channels),
        channels=channels,
        new=out["recording"] == "new",
        triggered=causes.get(out["trigger"], out["trigger"]),
        settings={
            "time_scale": time["seconds_per_div"],
            "time_offset": time["offset_s"],
            "level": said["trigger"]["level"],
        },
        screen=True,
    )
    return Judge().judge(sim, began, claim)


def stop(sim):
    sim.panel_run_stop()


# The scope's answers, what's on it before, what somebody does while it waits, and what
# comes of it: "trigger" or "force" for a new recording by that, else a part of the first
# note, or of the error.
@pytest.mark.parametrize(
    "answers,before,act,found",
    [
        ({}, {}, None, "trigger"),
        ({}, {"signal": STEP}, None, "force"),
        ({"sweep_returns": False}, {"signal": STEP}, None, "force"),
        ({"stale_s": 0, "line_feed_apart": False}, {"sweep": "NORM"}, None, "trigger"),
        ({}, {"time_scale": 0.2, "roll": False}, None, "trigger"),
        ({}, {"middle": 33_000}, None, "trigger"),
        # Numbers that would give wrong volts: one byte's reference, or a second shift.
        ({}, {"middle": 128}, None, "CH1 is left out: its reference, 128, isn't that"),
        ({}, {"shift": 500}, None, "CH1 is left out: its numbers don't fit its offset"),
        ({}, {"signal": STEP}, stop, "ambiguous read"),
        ({"nothing_there": "empty"}, {"signal": STEP}, stop, "it came as 0 points"),
        ({"stopped_memory": "old"}, {"signal": STEP}, stop, "the same as before"),
        ({}, {"record": "on_screen"}, None, "This was read from the screen"),
    ],
)
async def test_a_recording_is_called_new_only_if_it_is(
    bench, answers, before, act, found
):
    """And its volts and times are right."""
    async with bench(**answers) as (call, sim, tap, app, clock):
        await call("scope_status")  # the first result begins with the notice
        # The second channel goes off the screen at both ends.
        sim.panel_set("CHAN1", probe=10.0)
        sim.panel_set("CHAN1", scale=0.5, offset=-0.7)
        sim.panel_set("CHAN1", middle=before.get("middle", 32768))
        sim.panel_set("CHAN2", on=True, scale=0.5, invert=True, unit="AMP")
        sim.panel_set(sweep=before.get("sweep", "AUTO"), roll=before.get("roll", True))
        sim.panel_set(time_scale=before.get("time_scale", 1e-3), level=1.0)
        sim.put("CHAN1", before.get("signal", SINE))
        sim.put("CHAN2", Signal("sine", 3.0, -3.0, hz=210, noise=1))
        clock.sleep(5)
        done = []

        def while_it_waits(message):
            waits = sim.running and clock.now > sim.acquisitions[-1].ready + 2
            if act and not done and message == ":TRIGger:STATus?" and waits:
                done.append(act(sim))

        def shifted(message):
            sources = [m for m in tap.received if m.startswith(":WAVeform:SOURce ")]
            first = message == ":WAVeform:PREamble?" and sources[-1].endswith("1")
            if not first or "shift" not in before:
                return None
            return lambda reply: re.sub(
                rb",(-?\d+),(\d+)\n",
                lambda m: b",%d,%s\n" % (int(m[1]) + before["shift"], m[2]),
                reply,
            )

        tap.before, tap.rewrite = while_it_waits, shifted
        began = clock.now
        fails = found in ("ambiguous read", "it came as 0 points")
        ask = {"timeout_s": 5, "if_no_trigger": "force"}
        if "record" in before:
            sim.panel_run_stop()
            ask = {"record": before["record"]}
        out = await call("scope_capture", fails=fails, **ask)
        if fails:
            assert found in out and app.capture_store.list() == []
            tap.before = None
            sim.put("CHAN1", SINE)
            began = clock.now
            out, found = await call("scope_capture"), "trigger"
        assert judged(app, sim, out, began) == []
        if "left out" in found:
            assert out["left_out"] == ["CH1"] and found in str(out["notes"])
            found = "trigger"
        by = {"trigger": "trigger or Force key", "force": "forced by Beamfind"}
        assert out["trigger"] == by.get(found, "not known")
        assert (out["recording"] == "new") is (found in by)
        assert found in by or found in out["notes"][0]
        auto = "record" not in before and "sweep" not in before
        assert fails or out["notes"].count(SET_TO_NORMAL) == auto
        numbers = out["channels"]["CH2"]
        # What was cut off, at either end, isn't a reading.
        assert numbers["clipped"] > 0 and -2.184 < numbers["min"] < -2
        assert 2 < numbers["max"] < 2.1834
        assert (numbers["unit"], numbers["inverted"]) == ("A", True)
        assert not any(event.kind == "clear" for event in sim.log)


def setting(**settings):
    return {"channels": {"CH1": settings}}


# What the scope answers, what's so before, what's asked, and what the error or a note
# says. None: taken.
@pytest.mark.parametrize(
    "answers,before,asked,found",
    [
        ({}, {}, {"timebase": {"seconds_per_div": 1e-3, "record_length": 1_000_000}}, None),
        ({}, {}, {"timebase": {"record_length": 5_000_000}}, None),
        ({}, {"source": "EXT"}, {"trigger": {"level": 0.2}}, None),
        ({}, {}, {"timebase": {"record_length": 60_000}}, "no record_length 60000"),
        ({}, {"more": True}, {"timebase": {"record_length": 25_000_000}}, "took 10000000"),
        ({"deep_depth": "refused"}, {}, {"timebase": {"record_length": 50_000_000}}, "took 10000"),
        ({}, {}, {"timebase": {"record_length": "auto"}}, None),
        # It rolls by itself from 50 ms a division on, and a shorter time ends that.
        ({}, {"time_scale": 0.05}, {"timebase": {"seconds_per_div": 0.02, "offset_s": 0.1}}, None),
        ({}, {"time_scale": 0.1}, {"timebase": {"seconds_per_div": 0.2}}, None),
        # Stopped, it has an offset there too.
        ({}, {"time_scale": 0.1}, {"timebase": {"offset_s": 0.1}, "run": False}, None),
        ({}, {"xy": True}, {"timebase": {"seconds_per_div": 0.02}}, "in the YT time mode"),
        ({}, {}, setting(probe_ratio=3.0), "nearest it can be: 2 and 5"),
        ({}, {}, setting(probe_ratio=10.0, scale_per_div=5.0, offset=12.34567), None),
        ({}, {}, setting(offset=1.5), "1.5 V was asked for, and the scope took 0 V"),
        ({}, {}, setting(coupling="ac", bandwidth_limit="20mhz"), None),
        ({}, {}, {"trigger": {"source": "CH2", "slope": "either", "holdoff_s": 1e-3}}, None),
        ({}, {}, {"trigger": {"source": "line"}}, "can't trigger on the mains"),
        ({}, {}, {"acquisition": {"mode": "peak"}, "run": False}, None),
        ({}, {}, {"acquisition": {"mode": "high_resolution"}}, "and the scope took sample"),
    ],
)  # fmt: skip
async def test_a_setting_is_taken_or_the_error_says_what_the_scope_took(
    bench, answers, before, asked, found
):
    async with bench(**answers) as (call, sim, _, _, _):
        sim.panel_set("CHAN2", on=before.pop("more", False))
        sim.panel_set(**before)
        out = await call("scope_configure", fails=found is not None, **asked)
        assert found is None or found in out
        assert found or all(
            taken["requested"] in ("auto", pytest.approx(taken["accepted"]))
            for taken in out["settings"].values()
        )


@pytest.mark.parametrize(
    "panel,why",
    [
        ({"xy": True}, "its time mode is XY"),
        ({"zoom": True}, "its zoom is on"),
        ({"type": "ULTR"}, "its UltraAcquire mode is on"),
        ({"type": "AVER"}, "is in average mode"),
        ({"time_scale": 0.05}, "is in roll mode"),
        ({"time_mode": "ROLL"}, "is in roll mode"),
    ],
)
async def test_what_isnt_one_plain_recording_is_refused_first(bench, panel, why):
    """Before anything changes. In roll a Single doesn't arm, and a shorter time ends it."""
    async with bench() as (call, sim, tap, _, _):
        sim.panel_set(**panel)
        await call("scope_status")
        mark = len(tap.received)
        for tool in ("scope_capture", "scope_arm"):
            said = await call(tool, fails=True)
            assert why in said
            assert "roll" not in why or "set a shorter seconds_per_div" in said
        assert all("?" in message for message in tap.received[mark:])
        if panel == {"time_scale": 0.05}:
            sim.panel_run_stop()
            sim.panel_run_stop()  # so it has just begun
            said = await call("scope_capture", True, record="on_screen")
            assert "stop the scope (run false)" in said
            await call("scope_configure", run=False)
            screen = await call("scope_capture", record="on_screen")
            assert "in roll mode, where time 0" in str(screen["notes"])
            await call("scope_configure", timebase={"seconds_per_div": 0.02})
            assert await call("scope_capture", if_no_trigger="force")
            # It's stopped now, and holds a slow one.
            short = {"timebase": {"seconds_per_div": 1e-6}}
            said = await call("scope_configure", True, **short)
            assert "call again with run true and a trigger mode" in said
            await call("scope_configure", **short, run=True)


async def test_a_picture_comes_over_usb_and_a_lost_answer_ends_nothing(bench):
    """A picture is longer than what the link takes in one request."""
    async with bench() as (call, sim, tap, app, _):
        out = await call("scope_screenshot")
        assert out["running"] is True and out["bytes"] > sim.answers.breaks_over
        tap.drop = lambda message: message.startswith(":DISPlay:DATA?")
        said = await call("scope_screenshot", fails=True)
        assert "opens a new connection" in said and "network cable" in said
        assert app.workers["scope"].state.health == "absent"
        tap.drop, mark = None, len(tap.received)
        assert (await call("scope_screenshot"))["bytes"] == out["bytes"]
        assert tap.received[mark] == "*IDN?"
        assert not any(event.kind == "clear" for event in sim.log)
