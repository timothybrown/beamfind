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
        out, text = await call(client, "scope_status")
        ch1 = out.structured_content["channels"]["CH1"]
        volts = ch1["volts_per_div"], ch1["offset_v"]
        assert (ch1["unit"], *volts) == ("A", None, None)
        assert out.structured_content["trigger"]["level_v"] is None
        assert "CH1 is set to A, not to volts: 0.5 A a division, offset 0 A" in text
        assert "The trigger level is 0 A" in text
        change = {"channels": {"CH1": {"offset_v": 0.1}}}
        out, text = await call(client, "scope_configure", **change)
        assert out.is_error and "sets an offset in volts alone" in text
        out, text = await call(
            client, "scope_capture", channels=["CH1"], if_no_trigger="force"
        )
        mean, settings = kept(app, out)
        assert mean == pytest.approx(1.5, abs=0.05) and settings["unit"] == "A"
        assert "CH1's recording is in amps, not in volts" in text
        # A setup that was saved in amps comes back without a false warning.
        out, _ = await call(client, "scope_setup_snapshot")
        setup = out.structured_content["setup"]["id"]
        out, text = await call(client, "scope_setup_restore", setup_id=setup)
        assert not out.is_error and "Restore warning" not in text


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


@pytest.mark.parametrize(
    ("reply", "said"),
    [(b'"W"\n', "CH1 is set to W, not to volts"), (b"?\n", "Couldn't read CH1's unit")],
)
async def test_another_unit_or_none_leaves_the_volts_out(bench, reply, said):
    async with bench() as (client, sim, tap, _app, _clock):
        at_the_panel(sim)
        tap.rewrite = lambda wire: (lambda _: reply) if wire == "CH1:YUNits?" else None
        out, text = await call(client, "scope_status")
        status = out.structured_content
        assert status["channels"]["CH1"]["volts_per_div"] is None and said in text
        assert status["trigger"]["level_v"] is None
        assert status["channels"]["CH2"]["volts_per_div"] is not None
