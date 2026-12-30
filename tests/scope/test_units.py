"""An MSO/DPO2000 channel that's in amps or turned over, from the panel to the numbers."""

import numpy as np
import pytest
import test_server as srv
from scope.bench import scope_bench  # noqa: F401 - bench fixture

from beamfind.capture_tools import _load_waveform
from beamfind.instruments._tek_scope import MAYBE_TURNED
from beamfind.sim.tek_mso2000 import Signal

pytestmark = pytest.mark.anyio


def at_the_panel(sim, **settings):
    sim.signals["CH1"] = Signal("dc", 1.5)
    for header, value in {"SELect_CH1": "ON", "TRIGger_A_EDGE_SOUrce": "CH1"}.items():
        sim.turn(header.replace("_", ":"), value)
    for header, value in settings.items():
        sim.turn(f"CH1:{header}", value)


async def call(client, tool, **args):
    out = await client.call_tool(tool, args)
    return out, srv.text(out)


def kept(app, out):
    """The mean of what Beamfind kept of CH1, and its settings."""
    store = app.capture_store
    record = store.get(out.structured_content["capture_id"])
    volts = _load_waveform(store, record, "CH1").volts()
    return float(np.mean(volts)), record.channels["CH1"].settings


async def test_amps_are_never_called_volts(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        at_the_panel(sim, SCAle="0.5", YUNits='"A"')
        sim.turn("TRIGger:A:LEVel:CH1", "1.2")
        out, _ = await call(client, "scope_status")
        ch1, trigger = (out.structured_content[k] for k in ("channels", "trigger"))
        ch1 = ch1["CH1"]
        volts = ch1["volts_per_div"], ch1["offset_v"], ch1["probe_ratio"]
        assert (ch1["unit"], *volts) == ("A", None, None, None)
        assert (ch1["scale_per_div"], ch1["offset"]) == (0.5, 0)
        level = {k: trigger[k] for k in ("level", "level_unit", "level_v")}
        assert level == {"level": 1.2, "level_unit": "A", "level_v": None}
        out, text = await call(
            client, "scope_capture", channels=["CH1"], if_no_trigger="force"
        )
        mean, settings = kept(app, out)
        assert mean == pytest.approx(1.5, abs=0.05) and settings["unit"] == "A"
        assert "CH1's recording is in amps, not in volts" in text
        record = app.capture_store.get(out.structured_content["capture_id"])
        assert level.items() <= record.settings["trigger"].items()
        # The recording stays in amps, whatever the channel is set to by now.
        sim.turn("CH1:YUNits", '"V"')
        screen = {"channels": ["CH1"], "record": "on_screen"}
        out, text = await call(client, "scope_capture", **screen)
        _, settings = kept(app, out)
        now = {settings[k] for k in ("volts_per_div", "offset_v", "probe_ratio")}
        assert (settings["unit"], now) == ("A", {None})


async def test_volts_asked_of_a_channel_in_amps_are_refused_before_a_write(bench):
    """The scope would take them for amps."""
    async with bench() as (client, sim, tap, _app, _clock):
        at_the_panel(sim, SCAle="1", YUNits='"A"')
        ch2 = {"CH2": {"volts_per_div": 0.1}}
        for change in (
            {"channels": ch2 | {"CH1": {"volts_per_div": 0.2}}},
            {"channels": ch2 | {"CH1": {"offset_v": 0.1}}},
            {"channels": ch2 | {"CH1": {"probe_ratio": 10}}},
            {"channels": ch2, "trigger": {"level_v": 0.3}},
            {"channels": ch2, "trigger": {"source": "CH1", "level_v": 0.3}},
        ):
            out, text = await call(client, "scope_configure", **change)
            assert (
                out.is_error and "CH1 is set to A" in text and "scale_per_div" in text
            )
        assert not [
            w for w in tap.received if w.startswith(("CH", "TRIG")) and " " in w
        ]
        # What isn't in volts is set as ever, and so is the scope's own command.
        sim.turn("TRIGger:A:LEVel:CH1", "3")
        out, text = await call(
            client, "scope_configure", channels={"CH1": {"position_div": 4}}
        )
        assert "CH1's trigger level changed from 3 A to 0.92 A" in text
        own = {"instrument": "scope", "command": "CH1:SCAle 0.5"}
        out, text = await call(client, "command_set", **own)
        assert not out.is_error and sim.channels["CH1"].scale == 0.5, text
        # A unit or a source that the scope ignored doesn't lend its name to the rest.
        tap.drop = lambda w: w.startswith(("CH1:YUNits ", "TRIGger:A:EDGE:SOUrce "))
        volts = {"CH1": {"unit": "V", "volts_per_div": 0.2}}
        out, text = await call(client, "scope_configure", channels=volts)
        assert "CH1's unit reads A, not V" in text and sim.channels["CH1"].scale == 0.5
        other = {"source": "CH2", "level": 0.1}
        out, _ = await call(client, "scope_configure", trigger=other)
        assert out.structured_content["trigger"]["level"]["accepted"] == "not read"


async def test_a_current_probe_is_set_up_in_one_call(bench):
    """An A622 at 100 mV/A. The unit goes first, then the gain, and what counts in them."""
    async with bench() as (client, sim, tap, _app, _clock):
        at_the_panel(sim, SCAle="0.5")
        probe = {"unit": "A", "amps_per_volt": 10, "scale_per_div": 2, "offset": 3}
        ask = {
            "channels": {"CH1": probe | {"inverted": True}},
            "trigger": {"level": 2},
        }
        out, text = await call(client, "scope_configure", **ask)
        assert not out.is_error, text
        out = out.structured_content
        for part, asked in (
            (out["channels"]["CH1"], probe),
            (out["trigger"], ask["trigger"]),
        ):
            assert {k: part[k]["accepted"] for k in asked} == asked
        sent = [w for w in tap.received if w.startswith(("CH1", "TRIG")) and " " in w]
        assert [w.partition(" ")[0] for w in sent] == [
            "CH1:YUNits",
            "CH1:INVert",
            "CH1:PRObe:GAIN",
            "CH1:SCAle",
            "CH1:OFFSet",
            "TRIGger:A:TYPe",
            "TRIGger:A:LEVel:CH1",
        ]
        ch1 = (await call(client, "scope_status"))[0].structured_content["channels"][
            "CH1"
        ]
        assert ch1["inverted"] and ch1["probe_ratio"] is None
        assert {k: ch1[k] for k in probe} == probe
        # And back, with a voltage probe's names.
        volts = {"unit": "V", "probe_ratio": 1, "volts_per_div": 0.5, "offset_v": 0.1}
        out, _ = await call(client, "scope_configure", channels={"CH1": volts})
        back = out.structured_content["channels"]["CH1"]
        assert {k: v["accepted"] for k, v in back.items()} == volts
        # What's on a stopped scope's screen keeps its sign.
        await call(client, "scope_configure", run=False)
        turned = {"CH1": {"inverted": False}}
        _, text = await call(client, "scope_configure", channels=turned)
        assert "recording on the screen is from before" in text


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        ({"CH1": {"amps_per_volt": 10}}, "CH1 is set to V"),
        ({"CH1": {"unit": "A", "volts_per_div": 1}}, "CH1 is set to A"),
        ({"CH1": {"unit": "A", "probe_ratio": 10}}, "CH1 is set to A"),
        ({"CH1": {"offset": 1, "offset_v": 1}}, "not both"),
        ({"CH1": {"offset_v": 1}}, "a unit that could not be read"),
        # 25 V is the most at the input, and 250 A with this probe.
        (
            {"CH1": {"unit": "A", "amps_per_volt": 10, "offset": 251}},
            "±250 A at the probe",
        ),
    ],
)
async def test_another_units_numbers_are_refused_before_a_write(bench, asked, why):
    async with bench() as (client, sim, tap, _app, _clock):
        at_the_panel(sim, SCAle="1")
        if "not be read" in why:
            tap.rewrite = lambda w: (lambda _: b"?\n") if w == "CH1:YUNits?" else None
        channels = {"CH2": {"volts_per_div": 0.1}} | asked
        out, text = await call(client, "scope_configure", channels=channels)
        assert out.is_error and why in text
        assert not [w for w in tap.received if w.startswith("CH") and " " in w]


async def test_a_restore_tells_the_unit_that_it_left(bench):
    async with bench() as (client, sim, _tap, _app, _clock):
        at_the_panel(sim, SCAle="0.5")
        out, _ = await call(client, "scope_setup_snapshot")
        setup = out.structured_content["setup"]["id"]
        at_the_panel(sim, INVert="ON", YUNits='"A"')
        out, text = await call(client, "scope_setup_restore", setup_id=setup)
        said = {c.pop("setting"): c for c in out.structured_content["changed"]}
        none = "doesn't apply"
        assert said["CH1.unit"] == {"before": "A", "after": "V"}
        assert said["CH1.volts_per_div"] == {"before": none, "after": 0.5}
        assert said["CH1.scale_per_div"] == {"before": 0.5, "after": none}
        assert said["trigger.level"] == {"before": 0, "after": none}
        assert "is inverted" not in text and "warning" not in text


@pytest.mark.parametrize(
    ("since", "inverted", "said"),
    [
        ("new", True, "CH1 is inverted at the scope"),
        ("read again", True, "CH1 is inverted at the scope"),
        ("switched off", None, MAYBE_TURNED),
        ("restored", None, MAYBE_TURNED),  # which keeps the count
    ],
)
async def test_an_inverted_channels_sign_is_said(bench, since, inverted, said):
    """The points keep the sign that they were recorded with, and a change of Invert sets the
    acquisition count to 0 (bench, 2026-12-29)."""
    async with bench() as (client, sim, _tap, app, clock):
        at_the_panel(sim)
        out, _ = await call(client, "scope_setup_snapshot")
        setup = out.structured_content["setup"]["id"]
        at_the_panel(sim, INVert="ON")
        take = {"channels": ["CH1"], "if_no_trigger": "force"}
        if since != "new":
            sim.press_single()
            clock.sleep(4)
            take = {"channels": ["CH1"], "record": "on_screen"}
        if since == "switched off":
            sim.turn("CH1:INVert", "OFF")
        if since == "restored":
            await call(client, "scope_setup_restore", setup_id=setup)
        out, text = await call(client, "scope_capture", **take)
        assert ("acquisition count reads 0" in text) is (since == "switched off")
        mean, settings = kept(app, out)
        assert mean == pytest.approx(-1.5, abs=0.05)
        assert settings["inverted"] is inverted and text.count(said) == 1


@pytest.mark.parametrize(("reply", "unit"), [(b'"W"\n', "W"), (b"?\n", None)])
async def test_another_unit_or_none_leaves_the_volts_out(bench, reply, unit):
    async with bench() as (client, sim, tap, _app, _clock):
        at_the_panel(sim)
        tap.rewrite = lambda wire: (lambda _: reply) if wire == "CH1:YUNits?" else None
        out, _ = await call(client, "scope_status")
        status = out.structured_content
        ch1, trigger = status["channels"]["CH1"], status["trigger"]
        assert (ch1["unit"], ch1["volts_per_div"]) == (unit, None)
        assert (trigger["level_unit"], trigger["level_v"]) == (unit, None)
        assert ch1["scale_per_div"] and "scale_per_div" not in status["channels"]["CH2"]
        assert status["channels"]["CH2"]["volts_per_div"] is not None
