"""An MSO/DPO2000 channel that's in amps or turned over, from the panel to the numbers."""

import numpy as np
import pytest
import test_server as srv
from scope.bench import scope_bench  # noqa: F401 - bench fixture

from beamfind.capture_tools import _load_waveform
from beamfind.scope.captures import SIGN_UNKNOWN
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
                out.is_error and "CH1 is set to A" in text and "CH1:SCAle 0.5" in text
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


@pytest.mark.parametrize("record", ["new", "on_screen"])
async def test_an_inverted_channels_sign_is_said(bench, record):
    """From the screen, what's set now needn't be what the recording was made with."""
    async with bench() as (client, sim, _tap, app, _clock):
        at_the_panel(sim, INVert="ON")
        new = {"channels": ["CH1"], "if_no_trigger": "force"}
        out, text = await call(client, "scope_capture", **new)
        if record == "on_screen":
            sim.turn("CH1:INVert", "OFF")
            args = {"channels": ["CH1"], "record": record}
            out, text = await call(client, "scope_capture", **args)
        mean, settings = kept(app, out)
        assert mean == pytest.approx(-1.5, abs=0.05)
        inverted, said = {
            "new": (True, "CH1 is inverted at the scope"),
            "on_screen": (None, SIGN_UNKNOWN),
        }[record]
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
