"""Siglent's SDS scopes on the type of scope that doesn't count its records, over
its simulated scope, through the server. ``scope_truth`` judges what a recording says by
what the simulator knows of it."""

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit
from scope_truth import Claim, ClaimedChannel, Judge

from beamfind.capture_tools import _load_waveform
from beamfind.instruments import siglent_sds1000xe as older
from beamfind.instruments.base import ToolError
from beamfind.instruments.siglent_sds import GENERATOR, TIMES, WAVEGEN, SiglentSDS
from beamfind.scope.uncounted import BY_TRIGGER, IN_AUTO, LEFT_STOPPED, RAN_ON
from beamfind.sim import siglent_sds1000xe as older_sim
from beamfind.sim._scope_records import Signal
from beamfind.sim.siglent_sds import Answers, SimSiglentSDS

pytestmark = pytest.mark.anyio
STEP = Signal("step", 2.0, 0.0, at=1e9, noise=2)  # it never comes
SINE = Signal("sine", 2.5, -1.0, hz=330, noise=2)


@pytest.fixture(name="bench")
def siglent_bench(tmp_path, unit_config, monkeypatch):
    def start(model="SDS824X HD", **answers):
        driver, sim, says = SiglentSDS, SimSiglentSDS, Answers
        if model.endswith("X-E"):
            driver, sim = older.SiglentSDS1000XE, older_sim.SimSiglentSDS1000XE
            says = older_sim.Answers
        answers = says(**({"recovers_by": "reopen"} | answers))
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, driver),
            driver,
            lambda clock: sim(model, clock=clock, answers=answers),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(
        SiglentSDS,
        lambda clock, serial: SimSiglentSDS(
            serial=serial, clock=clock, answers=Answers(stale_s=0.0)
        ),
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"C{ch[2:]}", on=False),
        error_read=(),
        learn_add=lambda text, added: text + added,
    )


@pytest.mark.parametrize(
    "name,firmware,why",
    [
        ("SDS802X HD", "4.8.12.1.1.6.5", None),
        ("SDS824X HD", "4.8.12.1.1.6.5", None),
        ("SDS1102X HD", "5.5.6.1.1.0.2", None),
        ("SDS2354X HD", "1.2.0.2", None),
        ("SDS2104X Plus", "5.4.1.3.5R3", None),
        ("SDS2102X Plus", "5.3.1.3.9R10", None),
        ("SDS2104X Plus", "a new form", None),
        ("SDS2104X Plus", "5.4.1.3.5R2", "needs 1.3.5R3 or newer"),
        ("SDS2354X HD", "5.4.12.1.1.9.9", "needs 1.2.0.2 or newer"),
        ("SDS1204X-E", "8.2.6.1.37R9", "older commands"),
        ("SDS6204A", "4.8.12.1.1.6.5", "isn't one this driver lists"),
    ],
)
async def test_only_the_models_that_it_knows(bench, unit_config, name, firmware, why):
    driver = SiglentSDS(scope_unit(unit_config, SiglentSDS))
    reply = f"Siglent Technologies,{name},1234567,{firmware}"
    if why is not None:
        for check in (driver.check_identity, SiglentSDS.found_identity):
            with pytest.raises(ToolError, match=why):
                check(reply)
        return
    async with bench(name) as (call, _, tap, _, _):
        channels = driver.check_identity(reply).row.channel_names()
        assert [*(await call("scope_status"))["channels"]] == [*channels]
        # One that it lacks may get no answer, which would cost the connection.
        ask = {"instrument": "scope", "command": ":CHANnel4:SCALe?"}
        out = await call("command_query", fails=len(channels) < 4, **ask)
        assert len(channels) == 4 or "has no CH4" in out
        assert (":CHANnel4:SCALe?" in tap.received) is (len(channels) == 4)


def judged(app, sim, out, began):
    """What a result says that isn't true, and the settings and samples it has."""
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
            "invert": now["inverted"], "unit": now["unit"],
        }  # fmt: skip
        channels[f"C{ch[2:]}"] = ClaimedChannel(wf.volts(), wf.t0, wf.dt, settings)
    causes = {"trigger or Force key": "trigger or key", "not known": None}
    time, level = said["timebase"], said["trigger"]["level"]
    claim = Claim(
        about=tuple(channels),
        channels=channels,
        new=out["recording"] == "new",
        triggered=causes.get(out["trigger"], out["trigger"]),
        settings={
            "time_scale": time["seconds_per_div"],
            "time_offset": time["offset_s"],
            "level": level,
        },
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
        ({}, {"never": True, "signal": STEP}, None, "force"),
        ({"length_in": "bytes", "line_feeds": 1}, {}, None, "trigger"),
        ({"locks": False, "switches_on": False}, {"locked": True}, None, "trigger"),
        ({"lock_reads": "numbers"}, {}, None, "trigger"),
        ({"numbers_follow": "record", "cut_off": "screen"}, {}, None, "trigger"),
        ({}, {"cache": "ON", "order": "MSB", "points": 7}, None, "trigger"),
        ({}, {"older": True}, None, "trigger"),
        ({}, {"model": "SDS2104X Plus", "resolution": "8Bits"}, None, "trigger"),
        ({}, {"model": "SDS2104X Plus", "resolution": "10Bits"}, None, "trigger"),
        ({}, {"model": "SDS2354X HD"}, None, "trigger"),
        ({"after_force": "FStop"}, {"signal": STEP}, None, "force"),
        ({"after_force": "runs on"}, {}, None, "trigger"),
        ({"after_force": "runs on"}, {"signal": STEP}, None, "force"),
        ({}, {"unlock": "lost"}, None, "trigger"),
        ({}, {"signal": STEP}, stop, "CH1 is left out: the scope has no recording"),
        (
            {"nothing_there": "zero"},
            {"signal": STEP},
            stop,
            "CH1 is left out: the scope has no recording",
        ),
        ({"stopped_memory": "old"}, {"signal": STEP}, stop, "the same as before"),
        ({}, {"record": "on_screen"}, None, "This was read from the screen"),
        (
            {"numbers_follow": "record"},
            {"record": "on_screen", "turned": 2e-3},
            None,
            "nothing on the screen could be read. CH1 is left out: its numbers don't fit",
        ),
        (
            {},
            {
                "record": "on_screen",
                "model": "SDS2104X Plus",
                "resolution": "8Bits",
                "then": "10Bits",
            },
            None,
            "could be read. CH1 is left out: its points don't have the 10 bits",
        ),
    ],
)
async def test_a_recording_is_called_new_only_if_it_is(
    bench, answers, before, act, found
):
    """And its volts and times are right, and the scope is left as it was."""
    model = before.get("model", "SDS824X HD")
    async with bench(model, **answers) as (call, sim, tap, app, clock):
        await call("scope_status")  # the first result begins with the notice
        if "resolution" in before:
            sim.panel_set(resolution=before["resolution"])
        if before.get("never"):
            sim.panel_set(sweep="NORM", level=1.0)
        # The second channel goes off the screen at both ends.
        sim.panel_set("C1", probe=10.0)
        sim.panel_set("C1", scale=0.5, offset=-0.7)
        sim.panel_set("C2", on=True, scale=0.5, invert=True, unit="A")
        sim.panel_set(time_scale=1e-3, level=1.0, depth=10_000)
        sim.put("C1", before.get("signal", SINE))
        sim.put("C2", Signal("sine", 3.0, -3.0, hz=210, noise=1))
        clock.sleep(2)
        sim.locked = before.get("locked", False)
        for name in {"cache", "order", "points"} & before.keys():
            setattr(sim.wave, name, before[name])
        done, lost = [], ["unlock"] * ("unlock" in before)
        # Older firmware doesn't know the command for its cache.
        tap.drop = lambda message: (
            (message == ":SYSTem:REMote OFF" and lost and lost.pop())
            or ("older" in before and message.startswith(":WAVeform:ACCelerate"))
        )

        def while_it_waits(message):
            waits = sim.running and clock.now > sim.acquisitions[-1].ready + 2
            if act and not done and message == ":TRIGger:STATus?" and waits:
                done.append(act(sim))

        tap.before = while_it_waits
        began = clock.now
        fails = "left out" in found
        ask = {"timeout_s": 5, "if_no_trigger": "force"}
        if "record" in before:
            sim.panel_run_stop()
            clock.sleep(2)
            ask = {"record": before["record"]}
            sim.panel_set(time_scale=before.get("turned", 1e-3))
            if "then" in before:
                sim.panel_set(resolution=before["then"])
        out = await call("scope_capture", fails=fails, **ask)
        on = [channel.on for channel in sim.settings.channels]
        assert on == [True, True, False, False]
        assert sim.locked is before.get("locked", False)
        if fails:
            assert found in out and app.capture_store.list() == []
            tap.before = None
            sim.put("C1", SINE)
            out, found = await call("scope_capture"), "trigger"
        # One that runs on after a force may trigger by itself before it's stopped.
        also = (
            "auto"
            if (answers, found) == ({"after_force": "runs on"}, "force")
            else None
        )
        assert [
            w for w in judged(app, sim, out, began) if not also or also not in w
        ] == []
        assert (RAN_ON in out["notes"]) is (also is not None)
        kept = await call("capture_info", capture_id=out["capture_id"])
        assert (RAN_ON in str(kept)) is (also is not None)
        by = {"trigger": "trigger or Force key", "force": "forced by Beamfind"}
        assert out["trigger"] == by.get(found, "not known")
        assert (out["recording"] == "new") is (found in by)
        assert found in by or found in out["notes"][0]
        assert sim.reads[-1].record is sim.memory  # not an older one from its cache
        assert TIMES not in out["notes"]
        assert out["channels"]["CH2"]["clipped"] > 0
        assert out["channels"]["CH2"]["max"] < 2
        assert (out["channels"]["CH2"]["unit"], out["channels"]["CH2"]["inverted"]) == (
            "A",
            True,
        )
        assert tap.received.count("*IDN?") == 1  # no connection was lost


async def test_one_made_in_auto_after_the_arm_has_no_known_trigger(bench):
    """The armed one is over, and then somebody lets the scope run and stops it."""
    async with bench() as (call, sim, _, _, clock):
        sim.put("C1", Signal("level", 0, noise=2))
        sim.panel_set(time_scale=1e-3, level=1.0, depth=10_000, sweep="NORM")
        await call("scope_arm")
        sim.put("C1", Signal("step", 2.0, 0.0, at=clock.now + 0.02, noise=2))
        clock.sleep(0.1)
        assert not sim.running and sim.memory.by == "trigger"
        sim.panel_set(sweep="AUTO")
        clock.sleep(1)
        sim.panel_run_stop()
        assert sim.memory.by == "auto" and sim.memory.whole
        out = await call("scope_fetch")
        assert (out["recording"], out["trigger"]) == ("new", "not known")
        assert IN_AUTO in out["notes"] and BY_TRIGGER not in out["notes"]


async def test_a_level_from_before_keeps_its_own_unit(bench):
    async with bench() as (call, sim, tap, _, _):
        sim.panel_set("C1", scale=1)
        sim.panel_set("C2", unit="A", scale=0.1, on=True)
        sim.panel_set(source="C1", level=2)
        out = await call("scope_configure", trigger={"source": "CH2"})
        moved = out["also_changed"]["trigger level"]
        assert (moved["before"], moved["before_unit"], moved["unit"]) == (2, "V", "A")
        sim.panel_set(source="C1", level=2)
        tap.drop = lambda message: message.startswith(":CHANnel1:OFFSet ")
        asked = {"channels": {"CH1": {"offset": 0.5}}, "trigger": {"source": "CH2"}}
        said = await call("scope_configure", fails=True, **asked)
        assert f"trigger level from 2 V to {moved['after']:g} A" in said


# What the preamble has for the delay, or which way a delay goes, and what is wrong then.
@pytest.mark.parametrize("offset_s", [0.0, 4e-3, -3e-3])
@pytest.mark.parametrize(
    "answers,wrong",
    [
        ({}, []),
        ({"delay_reads": "first"}, ["times"]),
        ({"delay_shows": "earlier"}, ["settings"]),
    ],
)
async def test_the_times_are_right_or_the_result_doubts_them(
    bench, offset_s, answers, wrong
):
    async with bench(**answers) as (call, sim, _, app, clock):
        sim.put("C1", SINE)
        if not wrong:  # the delay is that of the reference point
            sim.panel_set(reference=40)
        time = {"seconds_per_div": 1e-3, "offset_s": offset_s, "record_length": 10_000}
        await call("scope_configure", timebase=time, trigger={"level": 0.5})
        began = clock.now
        out = await call("scope_capture")
        if not offset_s and "first" not in answers.values():
            wrong = []
        found = [text.split(":")[0] for text in judged(app, sim, out, began)]
        assert found == wrong and (TIMES in out["notes"]) is bool(wrong)


def channel(**settings):
    return {"channels": {"CH1": settings}}


# What the scope answers, what's asked, and what the error or a note says. None: taken.
@pytest.mark.parametrize(
    "answers,asked,found",
    [
        ({}, {"timebase": {"seconds_per_div": 1e-3, "record_length": 100_000}}, None),
        ({}, {"timebase": {"seconds_per_div": 1e-3, "offset_s": 2.0}}, None),
        ({}, {"timebase": {"seconds_per_div": 1e-3}, "trigger": {"level": 1.234567}}, None),
        ({}, {"timebase": {"record_length": 60_000}}, "no record_length 60000"),
        ({}, {"timebase": {"record_length": 20_000}}, "no record_length 20000"),
        ({"model": "SDS2204X HD"}, {"timebase": {"record_length": 200_000}}, None),
        ({}, {"timebase": {"offset_s": -1.0}}, "-1 s was asked for, and the scope took 0 s"),
        ({"out_of_range": "nearest"}, {"timebase": {"offset_s": -1.0}}, "took -5e-06 s"),
        ({}, channel(probe_ratio=3.7), None),
        ({}, channel(probe_ratio=2e6), "can't be 2000000.0"),
        ({}, channel(probe_ratio=10.0, scale_per_div=5.0, offset=12.34567), None),
        ({}, channel(impedance="50ohm", max_v=5), "has 1 megohm alone"),
        ({}, channel(scale_per_div=50.0), "50 V was asked for, and the scope took 1 V"),
        ({"out_of_range": "nearest"}, channel(scale_per_div=50.0), "the scope took 10 V"),
        ({}, channel(coupling="ac", bandwidth_limit="20mhz"), None),
        ({}, {"trigger": {"source": "CH2", "slope": "either", "holdoff_s": 1e-3}}, None),
        ({}, {"acquisition": {"mode": "peak"}, "run": False}, None),
        ({}, {"acquisition": {"mode": "high_resolution"}}, "and the scope took sample"),
        ({"few": True}, channel(offset=1.234567), "the scope took 1.23 V"),
        ({"kind": "PULSE"}, {"trigger": {"holdoff_s": 1e-3}}, "for an edge trigger"),
    ],
)  # fmt: skip
async def test_a_setting_that_got_lost_is_never_called_taken(
    bench, answers, asked, found
):
    few, kind = answers.pop("few", False), answers.pop("kind", "EDGE")
    model = answers.pop("model", "SDS824X HD")
    async with bench(model, **answers) as (call, sim, tap, _, _):
        sim.panel_set(trigger_type=kind)
        tap.drop = lambda message: few and message.startswith(":FORMat:DATA ")
        fails = found is not None and not few
        out = await call("scope_configure", fails=fails, **asked)
        assert found is None or found in str(out)
        if not fails:
            assert all(
                setting["requested"] == setting["accepted"]
                or setting["requested"] == pytest.approx(setting["accepted"], rel=1e-2)
                for setting in out["settings"].values()
            )
            assert few or "was asked for" not in str(out["notes"])


async def test_50_ohms_go_on_for_a_voltage_that_they_take(bench):
    """And before a scale that only 1 megohm has."""
    async with bench("SDS2104X Plus") as (call, sim, _, _, _):
        sim.panel_set("C1", scale=5.0)
        for volts in ({}, {"max_v": 5.1}):
            on = channel(impedance="50ohm", **volts)
            assert "max_v" in await call("scope_configure", fails=True, **on)
        on = channel(impedance="50ohm", max_v=5)
        no_such = on | {"timebase": {"record_length": "auto"}}
        assert "no record_length auto" in await call(
            "scope_configure", fails=True, **no_such
        )
        assert sim.settings.channel("C1").impedance == "ONEMeg"
        out = await call("scope_configure", **on)
        assert out["settings"]["CH1 impedance"]["accepted"] == "50ohm"
        assert out["also_changed"]["CH1 scale_per_div"]["after"] == 1
        off = channel(impedance="1Mohm", scale_per_div=5.0)
        out = await call("scope_configure", **off)
        assert out["settings"]["CH1 scale_per_div"]["accepted"] == 5
        assert (await call("scope_status"))["channels"]["CH2"]["impedance"] == "1Mohm"


@pytest.mark.parametrize(
    "model,generators",
    [
        ("SDS2354X HD", [WAVEGEN, GENERATOR]),
        ("SDS2104X Plus", [WAVEGEN]),
        ("SDS824X HD", [GENERATOR]),
        ("SDS1204X-E", [older.GENERATOR]),
        ("SDS1202X-E", []),
    ],
)
async def test_a_stop_of_everything_names_the_scopes_generators(
    bench, unit_config, model, generators
):
    """And sends them nothing: one without that option may not answer. A scope that hasn't
    said yet which model it is may have the module."""
    for driver in (SiglentSDS, older.SiglentSDS1000XE):
        unheard = driver(scope_unit(unit_config, driver)).fixed_outputs()
        assert "USB generator module" in unheard
    async with bench(model) as (call, _, tap, _, _):
        out = await call("bench_safe")  # before any call of the scope's own
        named = {name: unit["cannot_switch"] for name, unit in out["units"].items()}
        assert named == ({"scope": generators} if generators else {})
        assert not out["all_off"]
        outputs = (await call("scope_status"))["outputs"]
        assert set(generators) <= set(outputs)
        assert (WAVEGEN in outputs) is (WAVEGEN in generators)
        assert not any("OUTP" in message for message in tap.received)


@pytest.mark.parametrize(
    "panel,why",
    [
        ({"time_mode": "XY"}, "its time mode is XY"),
        ({"zoom": True}, "its zoom is on"),
        ({"history": True}, "its history is on"),
        ({"sequence": True}, "its sequence mode is on"),
        ({"type": "AVERage"}, "acquisition mode is average"),
    ],
)
async def test_what_isnt_one_plain_recording_is_refused_first(bench, panel, why):
    """Before anything changes, since an arm that can't be fetched loses the event."""
    async with bench() as (call, sim, tap, _, clock):
        sim.panel_set("C2", on=True)
        clock.sleep(1)
        sim.panel_run_stop()  # and what it holds is short
        sim.panel_set(**panel)
        await call("scope_status")
        mark = len(tap.received)
        for tool in ("scope_capture", "scope_arm"):
            assert why in await call(tool, fails=True)
        assert all("?" in message for message in tap.received[mark:])


async def test_how_much_is_read_goes_by_the_points_that_the_scope_has(bench):
    """Not by its highest rate, which it only has with one channel on."""
    async with bench() as (call, sim, tap, _, _):
        sim.panel_set("C2", on=True)
        sim.panel_set(time_scale=1e-4, depth=10_000_000)  # which gives a million each
        assert await call("scope_capture", channels=["CH1"], if_no_trigger="force")
        for tool in ("scope_capture", "scope_arm"):
            mark = len(tap.received)
            why = await call(tool, fails=True)
            assert "each channel has 1,000,000 points" in why and LEFT_STOPPED in why
            assert not any(":WAV" in message for message in tap.received[mark:])
            assert not sim.running and sim.settings.sweep == "SING"
        sim.panel_set(depth=10_000)  # though what it holds is long
        assert await call("scope_capture", if_no_trigger="force")
