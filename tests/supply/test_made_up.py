"""What a supply can be without, on one that nobody has (``made_up``)."""

from dataclasses import replace

import pytest

from beamfind import app as app_module
from beamfind.config import ConfigError
from beamfind.instruments.loader import load_drivers
from tests.supply.conformance import CHECKS, OUTPUTS, run_conformance, supply_rig
from tests.supply.made_up import ADAPTER, MadeUpSupply, trip

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def offered(monkeypatch):
    drivers = load_drivers(None) | {MadeUpSupply.model: MadeUpSupply}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)


@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path, monkeypatch):
    await run_conformance(
        ADAPTER, tmp_path=tmp_path, monkeypatch=monkeypatch, only=check
    )


async def test_what_it_lacks_or_cannot_take_is_refused_with_the_reason(
    tmp_path, monkeypatch
):
    reason = "supply_amps_cap: the supply's over-current shutoff has no level, since it"
    reason += " trips at the amps that are set"
    asked = "amps = 2, supply_amps_cap = true }"
    bench = ADAPTER.bench.replace("amps = 2 }", asked, 1)
    with pytest.raises(ConfigError, match=f"units.psu.limits.CH1.{reason}"):
        async with supply_rig(replace(ADAPTER, bench=bench), tmp_path, monkeypatch):
            pass
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:
        await r.call("psu_status")
        before = {output: dict(r.driver.policy(output)) for output in OUTPUTS}
        # Alone, and beside something that a raise can do.
        for more in ({}, {"amps": 3}):
            wanted = {"supply_amps_cap": True, **more}
            after = before | {"CH2": before["CH2"] | wanted}
            given = {"before": before, "after": after, "change": "psu CH2"}
            for tool, arguments in (
                ("psu_limits_lower", {"limits": {"CH2": wanted}}),
                ("psu_status", {"after": after}),
                ("psu_limits_raise", given),
            ):
                found = await r.call(tool, **arguments)
                assert found.error and f"CH2.{reason}" in found.text, found.text

        r.set_up()
        least = "0.001 A is too little for CH1. The least is 0.002 A."
        found = await r.call("psu_configure", channel="CH1", amps=0.001)
        assert found.error and least in found.text, found.text
        await r.turn_on("CH1")
        now = {"expect_before": {"volts": 5.0, "amps": 0.5}, "timer_s": 60.0}
        found = await r.call("psu_set_live", channel="CH1", amps=0.001, **now)
        assert found.error and least in found.text and not r.sets(found.sent)


async def test_a_trip_that_nothing_clears_blocks_a_turn_on_in_its_own_words(
    tmp_path, monkeypatch
):
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:

        async def preview():
            return (await r.call("psu_preview_output_on", channels=["CH1"])).data

        r.set_up()
        given = await r.propose("CH1")
        r.on("CH1")
        assert "psu_set_live" in (await preview())["blocked"]
        r.adapter.key(r.sim, "CH1")
        trip(r.sim)
        tripped, way = "CH1's over-voltage shutoff has tripped.", "Turn CH1 off, find"
        for still in (" CH1 reads on all the same.", ""):
            assert (await r.call("psu_status")).data["notes"] == [tripped + still]
            blocked = (await preview())["blocked"]
            assert blocked.startswith(f"{tripped}{still} {way}"), blocked
            found = await r.call("psu_output_on", **given)
            assert found.error and tripped in found.text and not r.sets(found.sent)
            if still:  # what isn't read isn't called fine
                r.answer(":OUTPut:OVP:QUES? CH1", "?!")
                assert "isn't known" in (await preview())["blocked"]
                r.answer(None, None)
            await r.stop()
        r.sim.panel_clear_trip("CH1")
        assert not (await r.turn_on("CH1")).error and r.live()["CH1"]
