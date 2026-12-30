"""OWON's SPE supplies on the supply class, over their simulated line. The supply check judges
every test that uses ``spe_rig``, from a log in its own words (``spe_log``)."""

import random

import pytest
from supply_check import SPES

from beamfind.catalog.model import load_catalog
from beamfind.instruments.base import ToolError
from beamfind.instruments.owon_spe import OwonSPE
from beamfind.sim.korad_ka import NOTHING, Load
from beamfind.sim.owon_spe import MODELS, Sides
from tests.instruments.korad_play import BATTERY
from tests.instruments.spe_play import Player, any_supply
from tests.instruments.spe_rig import CAPS, spe_rig

pytestmark = pytest.mark.anyio
STOPS = ["psu_output_off", "bench_safe"]
LIVE = {"channel": "CH1", "expect_before": {"volts": 5.0, "amps": 0.5}}
DIGITS = Sides(switch_says="digits", between=" ")


async def turned_on(r):
    await r.call("psu_configure", channel="CH1", volts=5, amps=0.5)
    found = await r.turn_on(timer_s="none")
    assert found.data["outputs"] == {"CH1": "on"}, found.text
    return found


@pytest.mark.parametrize(
    "switch,info,live,why",
    [
        ("OFF", "0.000,0.000,0.000,OFF,OFF,OFF,0", "off", None),
        ("0", "0.000 0.000 0.000 0 0 0 0", "off", None),
        ("OFF", "0.49,0.019,0.0,OFF,OFF,OFF", "off", None),  # fewer digits, no state
        ("OFF", "0.000,0.000,0.000,ON,OFF,OFF,3", "off", None),  # after a trip
        ("ON", "5.000,0.100,0.500,OFF,OFF,OFF,1", "on", None),
        ("1", "0.000 0.000 0.000 0 0 0 0", "on", None),  # it has just been turned on
        ("OFF", "0.500,0.000,0.000,OFF,OFF,OFF,0", "unknown", "it measures 0.50 V"),
        ("OFF", "12.100,0.000,0.000,OFF,OFF,OFF,0", "unknown", "such as a battery"),
        ("OFF", "0.000,0.020,0.000,OFF,OFF,OFF,0", "unknown", "0.020 A"),
        (
            "OFF",
            "0.000,0.000,0.000,OFF,OFF,OFF,1",
            "unknown",
            "says that it's off, but",
        ),
        ("OFF", "-12.000,0.000,0.000,OFF,OFF,OFF,0", "unknown", "it measures -12.00 V"),
        ("OFF ON", "0.000,0.000,0.000,OFF,OFF,OFF,0", "on", None),  # a key in between
        ("OFF", "0.000,0.000", "unknown", "answered MEASure:ALL:INFO?"),
        ("ERR", "0.000,0.000,0.000,OFF,OFF,OFF,0", "unknown", "answered OUTPut?"),
        ("OFF,", "0.000,0.000,0.000,OFF,OFF,OFF,0", "unknown", "answered OUTPut?"),
    ],
)
async def test_only_two_answers_that_agree_say_off(
    tmp_path, monkeypatch, switch, info, live, why
):
    async with spe_rig(tmp_path, monkeypatch, judged=False) as r:
        await r.wait(1)
        says = {"OUTPut?": switch.split(), "MEASure:ALL:INFO?": [info]}

        def spoil(asked, answer):
            """The last one again and again."""
            if asked not in says:
                return answer
            left = says[asked]
            return f"{left.pop(0) if len(left) > 1 else left[0]}\r\n".encode()

        r.sim.spoil = spoil
        found = await r.call("psu_status")
        assert found.data["outputs"]["CH1"]["output"] == live, found.text
        assert why is None or why in found.text, found.text


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("model", ["SPE6103", "DC310S"])
@pytest.mark.parametrize(
    "sides,lose,garble,lasts",
    [
        (Sides(), [], [], 0),
        (DIGITS, [], [], 0),
        (Sides(info=False), [], [], 0),
        (Sides(), ["OUTPut OFF"], [], 0),
        (Sides(), [], ["OUTPut?"], 0),
        (Sides(), ["MEASure:ALL:INFO?"], [], 0),
        (Sides(), [], [], 1),  # a lost answer in the call before
    ],
)
async def test_a_stop_reads_off_what_it_turned_off(
    tmp_path, monkeypatch, stop, model, sides, lose, garble, lasts
):
    async with spe_rig(tmp_path, monkeypatch, model=model, sides=Sides()) as r:
        await turned_on(r)
        await r.wait(3)
        r.sim.sides = sides
        if lasts:
            r.clean, r.lose = False, ["OUTPut?"]
            assert (await r.call("psu_status")).error
        r.lose, r.garbled = [*lose], [*garble]
        r.clean = r.clean and not garble
        began, r.sent = r.clock.now, []
        found = await r.call(stop)
        first = next(t for t, text in r.sent if text == "OUTPut OFF")
        assert first - began <= 0.7, r.sent
        said = f"{found.text} {found.data}"
        assert "'CH1': 'off'" in said and not r.sim.on, said
        assert "light of its On/Off key or a meter" in said and "charging port" in said
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert ("off and not on" in found.text) is not sides.info, found.text
        assert (found.data["arguments"] is None) is not sides.info


async def test_a_stop_waits_for_no_volts(tmp_path, monkeypatch):
    async with spe_rig(tmp_path, monkeypatch) as r:
        r.sim.connect(BATTERY)
        await r.wait(1)
        asked = r.stop_behind("bench_safe", "MEASure:ALL:INFO?")
        await r.call("psu_status")
        [(began, call)] = asked
        assert "such as a battery" in str((await call).data)
        assert next(t for t, text in r.sent if text == "OUTPut OFF") - began <= 0.2


@pytest.mark.parametrize("after,ends", [("on", "an on"), ("off", "an off")])
@pytest.mark.parametrize("which", ["ovp", "ocp", "otp", "other"])
async def test_a_trip_is_told_and_blocks_a_turn_on_until_it_is_gone(
    tmp_path, monkeypatch, which, after, ends
):
    sides = Sides(after_trip=after, trip_ends=ends)
    async with spe_rig(tmp_path, monkeypatch, sides=sides) as r:
        await turned_on(r)
        if which in ("otp", "other"):
            r.sim.shut_off(which)
        else:
            r.sim.connect(Load(10))
            r.sim.panel_set(**{which: {"ovp": 4, "ocp": 0.3}[which]})
        await r.wait(1)
        names = {"ovp": "over-voltage", "ocp": "over-current", "otp": "too hot"}
        names["other"] = "doesn't say why"
        found = await r.call("psu_status")
        assert found.data["outputs"]["CH1"]["output"] == after, found.text
        assert names[which] in found.text, found.text
        r.sim.connect(NOTHING)
        r.sim.panel_set(ovp=62, ocp=10.2)
        blocked = (await r.call("psu_preview_output_on", channels=["CH1"])).data
        assert blocked["arguments"] is None
        assert "power button" in blocked["blocked"] or after == "on"
        found = await r.call("psu_output_off")
        assert found.data["outputs"] == {"CH1": "off"}
        told = f"CH1's {names[which]} shutoff had tripped before this OFF" in found.text
        assert told is (which in ("ovp", "ocp")), found.text
        blocked = (await r.call("psu_preview_output_on", channels=["CH1"])).data
        assert (blocked["blocked"] is None) is (ends == "an off"), blocked
        if ends == "an on":  # as it says then
            assert names[which] in blocked["blocked"]
            r.sim.switch_off()
            r.sim.switch_on()
            await r.wait(3)
        await turned_on(r)


async def test_its_shutoffs_are_set_only_while_it_is_off(tmp_path, monkeypatch):
    """Else one could trip by it. A live change moves volts and amps alone."""
    async with spe_rig(tmp_path, monkeypatch, bench=CAPS) as r:
        r.sim.connect(Load(20))
        found = await r.call("psu_configure", channel="CH1", volts=5, amps=2)
        assert found.error and "a step below the over-current" in found.text
        await r.call("psu_configure", channel="CH1", volts=5, amps=0.5)
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        said = " ".join(found.data["arguments"]["notes"])
        for words in (
            "over-voltage shutoff goes from 62 V to 14 V",
            "over-current shutoff goes from 10.2 A to 2 A",
            "within reach of its power button",
            "If its display shows List at the top",
            "Its keys go on working",
        ):
            assert words in said, said
        # Too hot since the preview, so the last look finds it, and no ON goes out.
        r.behind, r.act = ["VOLTage:LIMit 14"], lambda: r.sim.shut_off("otp")
        found = await r.turn_on()
        assert found.error and "too hot" in found.text and "OUTPut ON" not in r.texts
        r.sim.switch_off()
        r.sim.switch_on()
        r.sim.panel_set(volts=5, amps=0.5, ovp=62, ocp=10.2)
        await r.wait(3)
        r.clean, r.garbled, r.garble = (
            False,
            ["VOLTage?"],
            b"5.00\r\n",
        )  # a digit got lost
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert found.data["arguments"] is None and "b'" not in found.data["blocked"]
        found = await turned_on(r)
        assert "V of 5 V and still coming up" in found.text, found.text
        assert (r.sim._ovp, r.sim._ocp) == (14, 2) and r.sim.tripped is None
        level = load_catalog(OwonSPE.catalog_path()).entry("limit.current").set
        with pytest.raises(ToolError, match="Only psu_output_on"):
            r.driver.check_wire(level, {"amps": 1})
        r.sent.clear()
        found = await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=6.0, amps=0.4)
        assert not found.error and r.sim.on, found.text
        sent = [text for _, text in r.sent if " " in text]
        assert sent == ["CURRent 0.4", "VOLTage 6"]
        await r.wait(3)
        found = await r.call("psu_status")
        gives = found.data["outputs"]["CH1"]
        assert (
            gives["regulation"] == "CV" and gives["volts"] == 6 and gives["amps"] == 0.3
        )
        # One that got lost is noticed before the next goes out.
        r.lose = ["CURRent 0.35"]
        r.sent.clear()
        live = LIVE | {"expect_before": {"volts": 6.0, "amps": 0.4}}
        found = await r.call("psu_set_live", **live, timer_s=60.0, volts=7.0, amps=0.35)
        assert found.error and "It's 0.4 now" in found.text, found.text
        assert "VOLTage 7" not in r.texts


@pytest.mark.parametrize(
    "name,serial",
    [
        ("OWON,SPE6103,24371986,FV:V5.2.0", "24371986"),
        ("OWON,SPE3051,1234567,FV:V1.0.2", "1234567"),
        ("KIPRIM,DC310S,1234567,FV:V3.3.0", "1234567"),
        ("KIPRIM,DC605S,1234567,FV:V1.0.2", "Kiprim DC605S. .* only the DC310S"),
        ("KIPRIM,DC310Pro,1234567,FV:V2.1.0", "only the DC310S"),
        ("OWON,SP6101,1234567,FV:V1.0.2", "isn't one this driver lists"),
        ("OWON,SPE8104,1234567,FV:V1.0.2", "isn't one this driver lists"),
        ("OWON,OEL1530,1234567,FV:V1.5.0", "isn't one this driver lists"),
        ("OWON,SPE6103,1234567", "four"),
        ("ERR", "four"),
    ],
)
def test_who_it_is_and_who_is_refused_by_name(name, serial):
    if serial.isdigit():
        assert OwonSPE.found_identity(name).serial == serial
        rated = {row.idn_model: (row.volts, row.amps) for row in OwonSPE.models}
        assert rated == SPES == MODELS
        return
    with pytest.raises(ToolError, match=serial):
        OwonSPE.found_identity(name)


async def test_one_that_was_off_works_once_it_is_on_and_only_if_it_is_the_right_one(
    tmp_path, monkeypatch
):
    """Its port goes away with its power. While it starts up it's there and says nothing."""
    async with spe_rig(tmp_path, monkeypatch) as r:
        name, other = r.sim.name, r.sim.name.replace("1234567", "7654321")
        r.sim.switch_off()
        assert (await r.call("psu_status")).error
        r.sim.switch_on()
        r.sent.clear()
        assert (await r.call("psu_status")).error  # after 2 s of silence it's there
        assert r.app.workers["psu"].state.health.value == "absent"
        r.sim.name = other
        await r.wait(3)
        found = await r.call("psu_status")
        assert found.error and "7654321" in found.text, found.text
        assert {*r.texts} == {"*IDN?"}
        r.plug_in(name)
        # After a lost answer one garbled or lost name costs a stop nothing.
        for lose, garble in (
            ([], b"7;7\r\n"),
            ([], b"7" * 129 + b"\n"),
            (["*IDN?"], b""),
        ):
            r.sim.switch_off()
            r.sim.switch_on()
            await r.wait(3)
            r.sim.panel_output()
            r.clean, r.lose = False, ["OUTPut?"]
            assert (await r.call("psu_status")).error
            r.lose, r.garble, r.garbled = lose, garble, ["*IDN?"] * bool(garble)
            found = await r.call("bench_safe")
            assert "'CH1': 'off'" in str(found.data) and not r.sim.on, found.text
        await turned_on(r)


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("line", ["good", "bad"])
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, line, seed):
    """Whatever Claude, a person and the line do, in any order. The supply check judges it."""
    rnd = random.Random(f"{line}{seed}")
    async with spe_rig(tmp_path, monkeypatch, **any_supply(rnd)) as r:
        player = Player(r, rnd, line)
        await player.play()
        await player.end()
