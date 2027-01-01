"""The E3631A on the supply class, with one switch for its three outputs, behind a pretend
adapter and on a serial line. The supply check judges every test, from a log in its own
words (``hp_e3631a_log``)."""

import random
from collections import deque

import pytest

from beamfind import daemon
from beamfind.sim.hp_e3631a import IDENTITY, NAMES
from beamfind.view import bench_view
from tests.instruments import hp_e3631a_rig as rig
from tests.instruments.hp66xx_rig import LINK
from tests.instruments.hp_e3631a_rig import hp_e3631a_rig
from tests.instruments.test_hp66xx import Play

pytestmark = pytest.mark.anyio

LEVELS = {"P6V": (5, 1), "P25V": (12, 0.5), "N25V": (12, 0.5)}
NOW = {"channel": "P25V", "expect_before": {"volts": 12.0, "amps": 0.5}}


def all_are(live):
    return dict.fromkeys(NAMES, live)


async def test_a_turn_on_names_every_output_and_sends_one_on(tmp_path, monkeypatch):
    async with hp_e3631a_rig(tmp_path, monkeypatch) as r:
        await r.set_up(**LEVELS)
        found = await r.call("psu_preview_output_on", channels=["P6V"])
        assert found.error and "P25V and N25V would come on too" in found.text
        found = await r.call("psu_preview_output_on", channels=[*NAMES])
        given = found.data["arguments"] | {"channels": ["P6V", "N25V"]}
        found = await r.call("psu_output_on", **given)
        assert found.error and "P25V would come on too" in found.text, found.text
        assert "OUTPut ON" not in r.texts
        assert (await r.turn_on()).data["outputs"] == all_are("on")
        await r.call("psu_output_off")
        r.behind, r.act = ["OUTPut ON"], r.hang_up
        found = await r.turn_on()
        assert "P6V, P25V and N25V may be on" in found.text, found.text
        assert r.texts.count("OUTPut ON") == 2
        assert (await r.call("psu_output_off")).data["outputs"] == all_are("off")


async def test_old_errors_are_left_if_a_stop_waits(tmp_path, monkeypatch):
    """Each answer takes a third of a second at 1200 baud."""
    async with hp_e3631a_rig(tmp_path, monkeypatch) as r:
        await r.set_up(**LEVELS)
        await r.turn_on()
        r.sim.errors[:] = [-113] * 9
        asked = r.stop_behind("psu_output_off", "SYSTem:ERRor?")
        r.sent.clear()
        await r.call("command_query", instrument="psu", command="OUTPut?")
        assert (await asked[0][1]).data["outputs"] == all_are("off")
        assert r.texts[: r.texts.index("OUTPut OFF")].count("SYSTem:ERRor?") == 1


@pytest.mark.parametrize("how", ["a stop of one", "a timer that's due"])
async def test_what_turns_one_off_turns_all_off_and_ends_their_timers(
    tmp_path, monkeypatch, how
):
    async with hp_e3631a_rig(tmp_path, monkeypatch) as r:
        await r.set_up(**LEVELS)
        await r.turn_on()
        for timer_s, amps in (("none", 0.9), (300.0, 0.8)):
            now = {
                "channel": "P6V",
                "expect_before": {"volts": 5.0, "amps": amps + 0.1},
            }
            found = await r.call("psu_set_live", **now, timer_s=timer_s, amps=amps)
            assert "P25V's timer ends first" in found.text, found.text
            [unit] = (await r.call("bench_status")).data["units"]
            assert unit["no_timer"] == [], timer_s
            assert "P25V's timer ends first" in str(unit["notices"])
            assert r.sim.remote and unit["remote"] == "unknown"

        def pending():
            return [name for name in NAMES if r.driver.timer.pending_op(name)]

        r.odd = ["OUTPut?"] * 9  # so nothing reads off yet
        if how == "a stop of one":
            found = await r.call("psu_output_off", channels=["n25v", "CH9"])
            assert "so this stop was for P6V and P25V too" in found.text, found.text
            assert "CH9 isn't an output" in found.text, found.text
        else:
            await r.wait(65)
        assert not r.sim.now.output and pending() == [*NAMES]
        r.odd = []
        if how == "a stop of one":
            for _ in range(2):  # the first proves the link again, and ends no timer
                found = await r.call("psu_output_off", channels=["N25V"])
                assert found.data["outputs"] == all_are("off"), found.text
        else:
            await r.wait(20)
        assert pending() == []


@pytest.mark.parametrize(
    ("behind", "odd", "reads"),
    [
        (["OUTPut?"], [], "unknown"),
        (["APPLy? P6V"], [], "off"),
        ([], ["SYSTem:VERSion?"], "unknown"),
    ],
)
async def test_one_answer_of_the_switch_counts_for_every_output(
    tmp_path, monkeypatch, behind, odd, reads
):
    """Somebody presses the key in the middle of that answer or right after it, or what
    stands between its two halves isn't a version."""
    async with hp_e3631a_rig(tmp_path, monkeypatch) as r:
        await r.call("psu_status")  # which connects
        r.behind, r.odd, r.act = behind, odd, r.sim.output_key
        found = (await r.call("psu_status")).data["outputs"]
        assert {o: each["output"] for o, each in found.items()} == all_are(reads)
        await r.call("psu_output_off")
        # An answer that came too late stands in front of the next ones.
        r.late = ["OUTPut?"]
        await r.call("psu_status")
        await r.wait(10)
        for _ in range(3):
            found = await r.call("psu_output_off")
        assert found.data["outputs"] == all_are("off"), found.text


async def test_a_setting_goes_to_its_output_and_n25vs_with_a_minus(
    tmp_path, monkeypatch
):
    old = deque([(0.0, b"0\n")])  # from before Beamfind started
    async with hp_e3631a_rig(tmp_path, monkeypatch, _replies=old) as r:
        assert r.driver.row is not None
        r.behind, r.act = ["INSTrument P25V"], lambda: r.sim.knob("P6V")
        found = await r.call("psu_configure", channel="P25V", volts=5)
        assert "didn't say that P25V is selected" in found.text, found.text
        await r.set_up(**LEVELS)
        assert "VOLTage -12" in r.texts
        found = await r.call("psu_preview_output_on", channels=[*NAMES])
        *_, switch, last = found.data["arguments"]["notes"]
        assert switch.startswith("One switch: all of them come on")
        assert last.endswith("N25V comes on at -12 V, limited to 0.5 A.")
        r.sim.ohms["N25V"] = 10
        found = await r.turn_on()
        [psu] = bench_view(r.app, 0)["instruments"]
        shown = {(s["output"], s["name"]): s["value"] for s in psu["readings"]}
        assert shown["N25V", "volts_set"] == -12 and shown["P25V", "volts_set"] == 12
        line = "0.5 A, so its voltage isn't held: -4.9995 V of -12 V"
        assert line in found.text, found.text
        found = await r.call("psu_status")
        assert found.data["outputs"]["N25V"]["volts_set"] == 12
        assert found.data["outputs"]["N25V"]["volts"] == -4.9995
        assert "minus sign: 12 means -12 V" in found.text
        stopped = await r.call("psu_output_off")
        assert "still on its terminals" not in stopped.text, stopped.text

        def wrong_sign():
            r.sim._replies[-1] = r.sim._replies[-1][0], b'"12.000000,0.500000"\n'

        r.behind, r.act = ["APPLy? N25V"], wrong_sign
        found = await r.call("psu_status")
        assert found.data["outputs"]["N25V"]["volts_set"] is None
        assert "APPLy? for N25V with '12 V'" in found.text, found.text


@pytest.mark.parametrize(
    ("stored", "says"),
    [
        ([], None),  # right after a power-on: 0 V, 5 A, 1 A and 1 A
        (["INST N25V", "VOLT:TRIG -12", "CURR:TRIG 0.5"], None),
        (["INST N25V", "VOLT:TRIG -12", "CURR:TRIG 0.8"], "take N25V to -12 V, 0.8 A"),
        (["INST P25V", "VOLT:TRIG 15"], "take P25V to 15 V, 1 A"),
        (["INST N25V", "CURR:TRIG 0.8"], "take N25V to -12 V, 0.8 A"),
        (["OUTP:TRAC ON"], "Tracking of P25V and N25V (its Track key) is on"),
    ],
)
async def test_what_could_move_an_output_blocks_a_turn_on(
    tmp_path, monkeypatch, stored, says
):
    async with hp_e3631a_rig(tmp_path, monkeypatch) as r:
        # On the easier side no level is stored after a power-on. Then the amps can be alone.
        r.sim.wakes_stored = stored[1:] != ["CURR:TRIG 0.8"]
        r.sim.power_cycle()
        await r.set_up(**LEVELS)
        for text in stored:
            r.sim.other(text)
        found = await r.call("psu_preview_output_on", channels=[*NAMES])
        if says is None:
            assert (await r.turn_on()).data["outputs"] == all_are("on")
            return
        assert found.data["arguments"] is None and says in found.text, found.text
        assert bool(r.log.state("OUTPut ON")["lines"])  # the check has to know it too


LINE = "RS-232"
OFF_TWICE = ["SYSTem:REMote", "OUTPut OFF"] * 2


def pressed_local(r):
    r.sim.local()


def cut_off(r):
    """An answer broke off as the port closed. Its rest comes once the port is open again."""
    r.sim._going = b"HEWLETT-PACKARD,E3631A,0,2.1-5.0-1.0\r\n"
    r.sim.computer_ready(False)


def another(r):
    r.sim.identity = "HEWLETT-PACKARD,E3632A,0,1.1-5.0-1.0"
    r.server.locked_by_another.add(r.log.link)


@pytest.mark.parametrize(
    ("what", "reads"), [(pressed_local, "off"), (cut_off, "off"), (another, "unknown")]
)
async def test_a_stop_on_a_port_just_opened_sends_its_off_first(
    tmp_path, monkeypatch, what, reads
):
    async with hp_e3631a_rig(tmp_path, monkeypatch, LINE) as r:
        await r.set_up(**LEVELS)
        assert (await r.turn_on("none")).data["outputs"] == all_are("on")
        r.hang_up()
        what(r)
        r.sent.clear()
        stopped = await r.call("psu_output_off", channels=["P25V"])
        assert r.texts[:5] == [*OFF_TWICE, "*IDN?"] or what is cut_off
        assert not r.sim.now.output
        if reads == "unknown":
            assert "off" not in (stopped.data.get("outputs") or {}).values()
            assert "OUTPut?" not in r.texts and "power switch" in stopped.text
            r.sim.identity = IDENTITY  # back again
            r.server.locked_by_another.clear()
            r.hang_up()
            stopped = await r.call("psu_output_off")
        assert stopped.data["outputs"] == all_are("off"), stopped.text


@pytest.mark.parametrize("asked", ["OUTPut?", "SYSTem:VERSion?"])
@pytest.mark.parametrize("half", [0, 1])
async def test_an_old_0_is_never_off(tmp_path, monkeypatch, asked, half):
    """It comes in front of the first or the second answer of the switch, or of the version."""
    async with hp_e3631a_rig(tmp_path, monkeypatch, LINE) as r:
        await r.set_up(**LEVELS)
        await r.turn_on()

        def old():
            r.old = {asked: b"0\r\n"}

        r.behind, r.act = ["OUTPut?"] * half, old
        if not half:
            old()
        found = await r.call("psu_status")
        assert found.data["outputs"]["P6V"]["output"] == "unknown", found.text
        assert r.sim.now.output


@pytest.mark.parametrize("talks", [False, True])
async def test_remote_goes_out_before_the_name_only_after_silence(
    tmp_path, monkeypatch, talks
):
    """In a call that somebody made. Never as Beamfind connects by itself."""
    async with hp_e3631a_rig(tmp_path, monkeypatch, LINE, talks=talks) as r:
        remote = "SYSTem:REMote"
        assert remote not in [event.detail for event in r.sim.log]
        assert not (await r.call("psu_status")).error
        first = ["*IDN?"] if talks else ["*IDN?", remote, "*IDN?"]
        assert r.texts[: len(first)] == first and r.texts.count(remote) == 1 - talks
        await r.set_up(**LEVELS)
        await r.turn_on()
        r.sim.local()  # and each write takes the panel again, long before its ON
        found = await r.call("psu_set_live", **NOW, timer_s=60.0, amps=0.4)
        assert found.data["outputs"] == all_are("on"), found.text


async def test_one_in_local_is_not_as_if_switched_off(tmp_path, monkeypatch):
    """It doesn't answer there either, and what Beamfind turned on is still on."""
    async with hp_e3631a_rig(tmp_path, monkeypatch, LINE) as r:
        # As at the start, when nobody has asked for it to be put in remote.
        [unit] = (await r.call("bench_status")).data["units"]
        assert unit["health"] == "absent" and "said" not in unit
        await r.set_up(**LEVELS)
        await r.turn_on("none")
        await r.call("bench_release", instruments=["psu"])
        r.sim.local()
        answer = await daemon.idle_answer(r.app, drain=False)
        assert r.sim.now.output and not answer["idle"], answer
        assert "Beamfind turned P6V on at" in str(answer["reasons"])


async def test_a_stop_that_goes_on_ends_by_itself(tmp_path, monkeypatch):
    """One late answer, and nobody asks again. At 4800 baud a try has no time for a whole
    turn-off of each output, one after the other."""
    slow = rig.LINED.replace("baud = 9600", "baud = 4800")
    monkeypatch.setattr(rig, "LINED", slow)
    how = {"line": (4800, 8, "none", 2)}
    async with hp_e3631a_rig(tmp_path, monkeypatch, LINE, **how) as r:
        await r.set_up(**LEVELS)
        await r.turn_on("none")
        r.late = ["OUTPut?"]
        found = await r.call("psu_output_off", channels=["P25V"])
        assert "trying to turn off P6V and P25V and N25V" in found.text, found.text
        for _ in range(6):
            await r.wait(10)
        assert r.driver.timer.stopping() == [] and not r.sim.now.output
        assert (await r.turn_on()).data["outputs"] == all_are("on")


class E3631APlay(Play):
    def __init__(self, r, rnd):
        self.r, self.rnd, sim = r, rnd, r.sim
        self.calls = {
            self.turn_on: 5,
            self.change: 3,
            lambda: r.call("psu_status", full=rnd.random() < 0.3): 3,
            self.configure: 4,
            lambda: r.call("psu_output_off", channels=[rnd.choice(NAMES)]): 3,
            lambda: r.call("bench_safe"): 1,
            lambda: r.call("bench_status"): 1,
            lambda: r.wait(rnd.choice([1, 25, 65])): 3,
        }
        self.acts = {
            lambda: sim.knob("P6V", volts=round(rnd.uniform(0, 6), 1)): 1,
            sim.output_key: 2,
            sim.track_key: 0.5,
            lambda: sim.recall(1): 0.5,
            lambda: sim.other("VOLT:TRIG 0"): 1,
            lambda: sim.ohms.update({rnd.choice(NAMES): rnd.choice([1, 10, 1e6])}): 2,
            sim.power_cycle: 0.7,
            lambda: setattr(sim, "gone", True): 0.5,
            lambda: setattr(sim, "gone", False): 2,
            r.hang_up: 0.5,
            lambda: r.server.locked_by_another.add(LINK): 0.4,  # only on a bus
            r.server.locked_by_another.clear: 2,
            lambda: r.lose.append(rnd.choice(["*IDN?", "OUTPut?", "APPLy? P6V"])): 0.7,
            lambda: r.late.append(rnd.choice(["OUTPut?", "APPLy? P25V"])): 0.7,
            lambda: r.odd.append(rnd.choice(["OUTPut?", "SYSTem:VERSion?"])): 0.7,
        }

    async def turn_on(self):
        timer_s = self.rnd.choice([30.0, 60.0, "none"])
        given = {"channels": [*NAMES], "timer_s": timer_s}
        found = await self.r.call("psu_preview_output_on", **given)
        if given := found.data.get("arguments"):
            await self.r.call("psu_output_on", **given)

    async def change(self):
        now, name = self.r.sim.now, self.rnd.choice(NAMES)
        now = {"volts": abs(float(now.volts[name])), "amps": float(now.amps[name])}
        wanted = {self.rnd.choice([*now]): self.rnd.choice([0.3, 0.6, 1.5])}
        timer_s = self.rnd.choice([30.0, 90.0, "none"])
        given = {"channel": name, "expect_before": now, "timer_s": timer_s, **wanted}
        await self.r.call("psu_set_live", **given)

    async def configure(self):
        name = self.rnd.choice(NAMES)
        most = (6.5, 2.2) if name == "P6V" else (16, 0.9)
        volts, amps = (round(self.rnd.uniform(0, top), 2) for top in most)
        await self.r.call("psu_configure", channel=name, volts=volts, amps=amps)

    async def end(self):
        self.r.late = []
        await self.r.wait(10)
        await self.r.call("psu_output_off")
        await super().end()


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("link", ["GPIB", LINE])
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, link, seed):
    """Whatever Claude, a person and the link do, in any order. The supply check judges it."""
    rnd = random.Random(seed)
    async with hp_e3631a_rig(tmp_path, monkeypatch, link) as r:
        r.sim.wakes_stored = rnd.random() < 0.7
        await r.set_up(**LEVELS)
        play = E3631APlay(r, rnd)
        await play.go()
        await play.end()
