"""The HP 66xx family on the supply class, behind a pretend adapter. The supply check judges
every test that uses ``hp66xx_rig``, from a log in its own words (``hp66xx_log``)."""

import random
from types import SimpleNamespace

import pytest
from supply_check import HPS

from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.instruments.hp66xx import HP66xx
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.instruments.siglent_spd import SiglentSPD
from tests.instruments.hp66xx_rig import BENCH, LINK, hp66xx_rig

pytestmark = pytest.mark.anyio


async def set_up(r, volts=5, amps=0.5):
    found = await r.call("psu_configure", channel="CH1", volts=volts, amps=amps)
    assert not found.error, found.text


def battery(r):
    """Below the shutoff's 14 V, but not by as much as it may be off."""
    r.sim.options = "0"
    r.sim.connect(held=13.5)


def hidden(r):
    """Whatever is behind the open relays."""


def garbled(r):
    r.sim.options = "0"
    r.odd = ["*OPT?"] * 9


def hot(r):
    r.sim.fault("OT")


def fuse(r):
    r.sim.fault("FS")


def armed(r):
    r.sim.armed = True


def live_input(r):
    r.sim.inhibit = "LIVE"


def swapped(r):
    r.sim.reversed = True


def swapped_and_listed_otherwise(r):
    swapped(r)
    r.sim.options = "1CM, 760\r"


@pytest.mark.parametrize(
    ("what", "says"),
    [
        (battery, "holds CH1's terminals at 13.50 V. Its over-voltage shutoff at 14 V"),
        (hidden, "the open relays can hide a battery"),
        (garbled, "Relays at the output, if it has any, couldn't be read"),
        (hot, "CH1 has shut itself off, by too much heat"),
        (fuse, "The supply has to be opened for that fuse"),
        (armed, "An armed trigger is on"),
        (live_input, "The inhibit input at the back is on"),
        (swapped, "The relays' swap of plus and minus is on"),
        (swapped_and_listed_otherwise, "The relays' swap of plus and minus is on"),
    ],
)
async def test_what_this_family_has_beside_its_switch_blocks_a_turn_on(
    tmp_path, monkeypatch, what, says
):
    """Before anybody is asked for a Yes."""
    async with hp66xx_rig(tmp_path, monkeypatch, options="760") as r:
        await set_up(r)
        what(r)
        # The check has to know of whatever can move the output, too.
        moves = what not in (battery, hidden, garbled)
        assert bool(r.log.state()["lines"]) is moves
        r.server.hang_up()  # its options are read once on each connection
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert found.data["arguments"] is None and says in found.text, found.text
        if moves:  # nor does a setting go out that a clear could bring up
            found = await r.call("psu_configure", channel="CH1", volts=6)
            assert found.error and says in found.text, found.text


@pytest.mark.parametrize("family", [HP66xx, RigolDP800, SiglentSPD])
def test_a_blank_or_a_cr_around_a_reply_is_no_part_of_it(family):
    ctx = SimpleNamespace(query=lambda *asked: " 5.000\r")
    assert family._ask(None, ctx, "", r"\d\.\d{3}")[0] == "5.000"


@pytest.mark.parametrize(
    ("before", "level", "volts", "live", "allowed"),
    [
        (12.6, 14, 13.8, None, False),  # an ordinary charge
        (0, 5.25, 5, None, True),  # 5 V logic, with a shutoff as tight as it can be
        (0, 14, 12.8, 13.9, False),  # and a battery that's connected after the ON
        (12.6, 14, 12.8, 13.3, True),
        (0, 22, 5, 5.1, True),
        (0, 5.25, 5, 4.9, True),  # down, though still within the shutoff's reach
    ],
)
@pytest.mark.parametrize("options", ["0", "760"])
async def test_the_shutoff_is_kept_from_a_battery_and_not_from_a_load(
    tmp_path, monkeypatch, before, level, volts, live, allowed, options
):
    """``before`` is what holds the terminals as it's turned on. A C model with relays
    doesn't hide it."""
    bench = BENCH.replace("volts = 14", "volts = 20")
    bench = bench.replace(", supply_volts_cap = true", "")
    how = {"model": "6612C", "options": options, "bench": bench}
    async with hp66xx_rig(tmp_path, monkeypatch, **how) as r:
        r.sim.early = float(level != 5.25)  # a tight one that acts early only trips
        r.sim.panel(ovp=level)
        r.sim.connect(held=before, ohms=10)
        await set_up(r, volts, 2)
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        if live is None and not allowed:
            assert "to 14.5 V or more" in found.text, found.text
            return
        notes = " ".join(found.data["arguments"]["notes"])
        assert "it shorts whatever is connected" in notes and "power switch" in notes
        assert (await r.turn_on()).data["outputs"] == {"CH1": "on"}
        if live is not None:
            r.sim.connect(held=before or 12.6 * (level == 14))
            now = {"volts": float(volts), "amps": 2.0}
            given = {"channel": "CH1", "expect_before": now, "timer_s": 60.0}
            found = await r.call("psu_set_live", **given, volts=live)
            assert found.error is not allowed, found.text
        assert r.sim.now.live


async def test_a_supply_at_its_current_limit_is_said_to_give_less(
    tmp_path, monkeypatch
):
    """Every supply with a switch for each output has this from the same code."""
    async with hp66xx_rig(tmp_path, monkeypatch) as r:
        r.sim.connect(ohms=10)
        await set_up(r, 5, 0.3)
        line = (
            "CH1 is at its current limit, 0.3 A, so its voltage isn't held: 3 V of 5 V"
        )
        assert line in (await r.turn_on()).text
        assert line in (await r.call("psu_status")).text
        # Only its Local key ends remote.
        [unit] = (await r.call("bench_status")).data["units"]
        assert unit["remote"] == "unknown"
        r.sim.connect(ohms=100)
        assert "current limit" not in (await r.call("psu_status")).text


@pytest.mark.parametrize("sides", [{}, {"trip_reads_on": False}])
async def test_after_a_trip_only_a_person_clears_it(tmp_path, monkeypatch, sides):
    """The switch may read on though the power is gone, and the clear can bring it back."""
    async with hp66xx_rig(tmp_path, monkeypatch) as r:
        vars(r.sim).update(sides)
        r.sim.panel(ocp_on=True)
        await set_up(r)
        assert (await r.turn_on()).data["outputs"] == {"CH1": "on"}
        r.sim.connect(ohms=2)
        reads = "off" if sides else "on"
        found = await r.call("psu_status")
        assert found.data["outputs"]["CH1"]["output"] == reads
        assert "CH1's over-current shutoff has tripped" in found.text, found.text
        assert r.log.state()["channels"]["CH1"]["tripped"] == {"OCP"}  # for the check
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert "itself off, by its over-current shutoff" in found.text, found.text
        way = "Prot Clr at the supply. Power may come on by that, so turn CH1 off once more"
        assert "Turn CH1 off" in found.text and way in found.text, found.text
        stopped = await r.call("psu_output_off")
        assert stopped.data["outputs"] == {"CH1": "off"}, stopped.text
        assert way in stopped.text, stopped.text
        # What's set now is what a clear brings up, so nothing new goes out.
        assert (await r.call("psu_configure", channel="CH1", volts=13)).error
        assert "OUTPut:PROTection:CLEar" not in r.texts
        # One that comes after the first look is seen in the last one.
        r.sim.connect(ohms=1e6)
        r.sim.panel_clear()
        await r.call("psu_output_off")
        r.sent.clear()
        r.behind, r.act = ["MEASure:VOLTage?"] * 2, lambda: r.sim.fault("OT")
        found = await r.turn_on()
        assert found.error and "by too much heat" in found.text, found.text
        assert "OUTPut ON" not in r.texts
        # Outside an approved turn-on an OFF is all that goes out of what can energize.
        switch = SimpleNamespace(wire="OUTPut", effect=Effect.ENERGIZE)
        r.driver.check_wire(switch, {"state": False})
        with pytest.raises(ToolError, match="Only psu_output_on"):
            r.driver.check_wire(switch, {"state": True})


@pytest.mark.parametrize(
    "maker", ["HEWLETT-PACKARD", "Agilent Technologies", "AGILENT"]
)
@pytest.mark.parametrize("model", [*HPS, "66332A", "66312A", "6632A"])
def test_who_it_is_by_each_makers_name(maker, model):
    reply = f"{maker},{model},US1234567,A.01.04"
    if model in ("66312A", "6632A", "66332"):
        with pytest.raises(ToolError, match=f"model '{model}' isn't one"):
            HP66xx.found_identity(reply)
        return
    row = HP66xx.found_identity(reply).row
    rated = HP66xx.rated(SimpleNamespace(row=row), "CH1")
    assert (rated.volts, rated.amps) == HPS[model.removesuffix("A")]


class Play:
    """Claude, a person at the bench and the link, each by chance."""

    def __init__(self, r, rnd):
        self.r, self.rnd, sim = r, rnd, r.sim
        self.calls = {
            self.turn_on: 5,
            self.change: 3,
            lambda: r.call("psu_status", full=rnd.random() < 0.3): 3,
            self.configure: 4,
            lambda: r.call("psu_output_off"): 3,
            lambda: r.call("bench_safe"): 1,
            lambda: r.call("bench_status"): 1,
            lambda: r.wait(rnd.choice([1, 25, 65])): 3,
        }
        self.acts = {
            lambda: sim.panel(volts=round(rnd.uniform(0, 15), 2)): 1,
            lambda: sim.panel_output(rnd.random() < 0.5): 2,
            lambda: sim.panel(ocp_on=rnd.random() < 0.5): 1,
            sim.panel_clear: 1,
            lambda: sim.connect(ohms=rnd.choice([1, 10, 1e6])): 2,
            lambda: sim.connect(held=rnd.choice([0, 0, 12.1])): 1,
            lambda: sim.fault(rnd.choice(["OT", "RI"])): 0.5,
            lambda: setattr(sim, "inhibit", rnd.choice(["LATC", "LATC", "LIVE"])): 0.5,
            lambda: setattr(sim, "armed", rnd.random() < 0.3): 1,
            sim.power_cycle: 0.7,
            lambda: setattr(sim, "gone", True): 0.5,
            lambda: setattr(sim, "gone", False): 2,
            r.server.hang_up: 0.5,
            lambda: r.server.locked_by_another.add(LINK): 0.4,
            r.server.locked_by_another.clear: 2,
            lambda: r.lose.append(rnd.choice(["*IDN?", "OUTPut?", "VOLTage?"])): 0.7,
            lambda: r.odd.append(rnd.choice(["OUTPut?", "CURRent?"])): 0.7,
            lambda: r.odd.append("*IDN?"): 3,
        }

    async def go(self, moves=40):
        for _ in range(moves):
            if self.rnd.random() < 0.35:
                self.rnd.choices([*self.acts], [*self.acts.values()])[0]()
                self.r.log.note("tick")
                continue
            stops = []
            if self.rnd.random() < 0.3:
                stop = self.rnd.choice(["psu_output_off", "bench_safe"])
                last = ["OUTPut?", "CURRent?", "OUTPut ON", "VOLTage:PROTection?"]
                stops = self.r.stop_behind(stop, self.rnd.choice(last))
            await self.rnd.choices([*self.calls], [*self.calls.values()])[0]()
            for _, stopped in stops:
                await stopped
            self.r.behind = []

    async def turn_on(self):
        given = {"channels": ["CH1"], "timer_s": self.rnd.choice([30.0, 60.0, "none"])}
        found = await self.r.call("psu_preview_output_on", **given)
        if given := found.data.get("arguments"):
            await self.r.call("psu_output_on", **given)

    async def change(self):
        now = self.r.sim.now
        now = {"volts": float(now.volts), "amps": float(now.amps)}
        wanted = {self.rnd.choice([*now]): self.rnd.choice([0.2, 1.5, 3.3])}
        given = {"channel": "CH1", "expect_before": now, "timer_s": 60.0, **wanted}
        await self.r.call("psu_set_live", **given)

    async def configure(self):
        volts, amps = (round(self.rnd.uniform(0, top), 2) for top in (16, 2.2))
        await self.r.call("psu_configure", channel="CH1", volts=volts, amps=amps)

    async def end(self):
        """All is well again."""
        r = self.r
        r.lose, r.odd, r.sim.gone = [], [], False
        r.server.locked_by_another.clear()
        await r.wait(2)
        for _ in range(2):
            await r.call("psu_output_off")
        assert not r.sim.now.output


@pytest.mark.parametrize("seed", range(12))
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, seed):
    """Whatever Claude, a person and the link do, in any order. The supply check judges it."""
    rnd = random.Random(seed)
    how = {"model": rnd.choice([*HPS]).replace("66332", "66332A")}
    how["options"] = rnd.choice(["0", "0", "760"])
    if rnd.random() < 0.5:
        how["bench"] = BENCH.replace(", supply_volts_cap = true", "")
    if how["model"] in ("6631B", "6611C"):
        how["bench"] = how.get("bench", BENCH).replace("volts = 14", "volts = 8")
    if how["model"] in ("6634B", "6613C", "6614C"):
        how["bench"] = how.get("bench", BENCH).replace("amps = 2", "amps = 0.5")
    async with hp66xx_rig(tmp_path, monkeypatch, **how) as r:
        r.sim.trip_reads_on = rnd.random() < 0.7
        r.sim.clear_restores = rnd.random() < 0.7
        r.sim.both_modes = rnd.random() < 0.2
        play = Play(r, rnd)
        await play.go()
        await play.end()
