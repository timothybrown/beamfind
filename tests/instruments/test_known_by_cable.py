"""A supply that's known by its cable and falls silent between two calls. The supply check
judges each test too."""

import pytest

from tests.instruments.hp_e3631a_rig import hp_e3631a_rig
from tests.instruments.korad_rig import korad_rig

pytestmark = pytest.mark.anyio


def press_output(sim):
    """At its panel, which an E3631A gives back by its Local key."""
    if hasattr(sim, "panel_output"):
        assert sim.panel_output()
    else:
        sim.local()
        sim.output_key()


@pytest.mark.parametrize("which", ["Korad", "E3631A"])
@pytest.mark.parametrize(
    "what", ["off", "off, and was on", "half a name", "half a name then", "answers"]
)
async def test_it_counts_as_switched_off_only_if_nothing_comes_back_twice(
    tmp_path, monkeypatch, which, what
):
    """Then it works again once it's on, with no stop, which would end what somebody turned
    on by hand. Else it's set aside, as after any lost reply."""
    line = ("RS-232",) if which == "E3631A" else ()
    rig = hp_e3631a_rig if line else korad_rig
    async with rig(tmp_path, monkeypatch, *line) as r:
        r.clean = False
        await r.wait(20)  # until a Korad's keys work
        if what == "off, and was on":
            press_output(r.sim)
        assert not (await r.call("psu_status")).error
        says, opened = r.sim.output, r.sim.port_opened
        comes = 1 if what == "half a name" else 0

        def output(now, settings):
            nonlocal comes
            data = says(now, settings)[:comes]
            comes -= len(data)
            return data

        def opens(now):
            nonlocal comes
            opened(now)
            comes = {"half a name then": 1, "answers": 99}.get(what, comes)

        r.sim.output, r.sim.port_opened = output, opens
        found = await r.call("psu_status")
        off = what == "off"
        assert found.error and ("It's switched off or unplugged" in found.text) is off
        assert r.worker.state.health.value == ("absent" if off else "quarantined")
        if what in ("answers", "half a name then"):
            assert not r.worker.state.silent  # so a restart waits for it (``daemon``)
        r.sim.output, r.sim.port_opened = says, opened
        await r.wait(20)
        if what != "off, and was on":
            press_output(r.sim)
        again = await r.call("psu_status")
        assert again.error is not off, again.text
        assert not off or "'on'" in str(again.data["outputs"])
