"""Siglent's SPD3303X and SPD1000X on the supply class, over their simulator. The supply check
judges every test that uses ``spd_rig``, from a log in its own words (``spd_log``)."""

import contextlib
import random
import re
from dataclasses import replace
from functools import partial
from itertools import pairwise
from types import SimpleNamespace

import pytest
from supply_check import RATED

from beamfind.first_contact import AnswerRefused, first_contact
from beamfind.instruments import siglent_spd1000x
from beamfind.instruments.base import ToolError
from beamfind.instruments.siglent_spd import CH3, OFF_CAVEAT, Said, SiglentSPD, judged
from beamfind.instruments.siglent_spd1000x import FOUR_WIRES, SiglentSPD1000X
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.korad_ka import NOTHING, Load
from beamfind.sim.siglent_spd import Sides, SimSiglentSPD
from beamfind.transports.open import Usbtmc
from tests.conftest import FakeClock
from tests.instruments.spd_play import Player, any_supply
from tests.instruments.spd_rig import spd_rig

pytestmark = pytest.mark.anyio
LIVE = {"channel": "CH1", "expect_before": {"volts": 5.0, "amps": 0.5}}


@pytest.mark.parametrize(
    "output,answers,live,why",
    [
        ("CH1", (0x04, 0.0, 0.0, 0x04), "off", None),
        ("CH1", (0x05, 0.499, -0.019, 0x04), "off", None),  # at its current limit
        ("CH1", (0x24, 0.0, 0.0, 0x24), "off", None),  # and CH2 is on
        ("CH2", (0x24, 5.0, 0.0, 0x26), "on", None),
        ("CH1", (0x14, 0.0, 0.0, 0x14), "on", None),  # set to 0 V, or after a trip
        ("CH1", (0x04, 5.0, 0.0, 0x04), "unknown", "off, but it measures 5.000 V"),
        ("CH1", (0x04, 0.5, 0.0, 0x04), "unknown", "such as a battery"),
        ("CH1", (0x04, -12.1, 0.0, 0x04), "off", None),  # which it can't make itself
        ("CH1", (0x04, 0.0, 0.02, 0x04), "unknown", "0.020 A"),
        # The last one is what it's set to. One that's on holds that, or gives amps.
        ("CH2", (0x14, 1.2, 0.0, 0x14, 3.3), "off", None),  # the other rail's
        ("CH1", (0x04, 12.6, 0.0, 0x04, 14.4), "off", None),  # a battery's
        ("CH1", (0x04, 3.06, 0.0, 0x04, 3.3), "off", None),
        ("CH1", (0x04, 3.07, 0.0, 0x04, 3.3), "unknown", "such as a battery"),
        ("CH1", (0x04, 14.6, 0.0, 0x04, 14.4), "unknown", "such as a battery"),
        ("CH1", (0x04, 1.2, 0.02, 0x04, 3.3), "unknown", "0.020 A"),
        ("CH2", (0x0C, 5.0, 0.0, 0x0C, 12.0), "unknown", "such as a battery"),
        ("CH2", (0x24, 0.0, 0.0, 0x04), "unknown", "0x24 and 0x4, which don't agree"),
        ("CH2", (0x04, 0.0, 0.0, 0x24), "unknown", "don't agree on CH2"),
        # In series and in parallel CH1 drives both, whatever CH2's own bit says.
        ("CH2", (0x1C, 0.0, 0.0, 0x1C), "unknown", "CH2 counts as on with it"),
        ("CH2", (0x18, 0.0, 0.0, 0x18), "unknown", "CH2 counts as on with it"),
        ("CH2", (0x0C, 0.0, 0.0, 0x0C), "off", None),
        # An SPD1305X has the 4-wire sense where that says CH2, and no mode.
        ("its own", (0x00, 0.0, 0.0, 0x00), "off", None),
        ("its own", (0x20, 0.0, 0.0, 0x20), "off", None),
        ("its own", (0x20, 0.0, 0.0, 0x00), "off", None),  # the key was just pressed
        ("its own", (0x30, 0.0, 0.0, 0x10), "on", None),
        ("its own", (0x20, 12.6, 0.0, 0x20, 14.4), "off", None),
        ("its own", (0x20, 5.0, 0.0, 0x20), "unknown", "off, but it measures 5.000 V"),
        (
            "its own",
            (0x10, 0.0, 0.0, 0x00),
            "unknown",
            "0x10 and 0x0, which don't agree",
        ),
    ],
)
def test_only_answers_that_agree_say_off(output, answers, live, why):
    row = SiglentSPD.row_for("Siglent Technologies", "SPD3303X")
    if output == "its own":
        output, row = "CH1", SiglentSPD1000X.row_for("Siglent Technologies", "SPD1305X")
    found, reason = judged(row, Said(*answers[:4]), output, *answers[4:])
    assert found == live and (reason is None if why is None else why in reason), reason


def test_a_row_takes_no_other_outputs_places():
    """What is CH2's switch on one is the 4-wire sense on the other, so they can't be swapped."""
    two, one = SiglentSPD.models[0], SiglentSPD1000X.models[0]
    for row, places in ((one, two.word), (two, one.word)):
        with pytest.raises(ValueError, match="isn't for its outputs"):
            replace(row, word=places)


async def turned_on(r, volts=5, amps=0.5):
    for channel in ("CH1", "CH2"):
        found = await r.call("psu_configure", channel=channel, volts=volts, amps=amps)
        assert not found.error, found.text
    found = await r.turn_on("CH1", "CH2", timer_s="none")
    assert found.data["outputs"] == {"CH1": "on", "CH2": "on"}, found.text
    r.sent.clear()


ALL = "CH1 CH2 CH3"


@pytest.mark.parametrize(
    "stop,named,before,goes",
    [
        ("bench_safe", None, None, ALL),
        ("psu_output_off", None, None, ALL),
        ("psu_output_off", ["CH1"], None, "CH1"),
        ("psu_output_off", ["CH2"], None, "CH2"),
        ("psu_output_off", None, "a lost answer", ALL),
        # By another session, in the middle of a call.
        ("psu_output_off", None, "a setting", ALL),
        ("bench_safe", None, "the pause behind a setting", ALL),
        ("bench_safe", None, "a stop of CH1", f"CH1 {ALL} {ALL}"),
        ("psu_output_off", ["CH2"], "series", f"CH2 {ALL}"),  # CH1 drives both
        ("psu_output_off", ["CH1"], "a battery", f"CH1 {ALL}"),
        ("psu_output_off", ["CH2"], "two rails", "CH2"),
        ("psu_output_off", None, "locked keys", ALL),
    ],
)
async def test_a_stop_sends_each_output_one_off_with_its_whole_pause(
    tmp_path, monkeypatch, stop, named, before, goes
):
    """CH3's last, and only if it's a stop of both others. The volts still fall then."""
    async with spd_rig(tmp_path, monkeypatch) as r:
        slowly = before == "a stop of CH1"  # its volts fall, as with a large capacitor
        if slowly:
            monkeypatch.setattr("beamfind.sim.siglent_spd.CAPACITOR_F", 0.01)
        await turned_on(r, volts=1 if slowly else 14)
        r.sim.panel_output("CH3")
        if before == "a battery":  # one that's fuller than what CH1 is set to
            r.sim.connect("CH1", Load(0.5, 14.1))
        elif before == "two rails":  # CH1 lifts CH2 through the board
            await r.call("psu_output_off", channels=["CH2"])
            r.sim.connect("CH2", Load(100, 1.2))
            found = await r.call("psu_configure", channel="CH2", volts=3.3)
            assert not found.error, found.text
            assert (await r.turn_on("CH2")).data["outputs"]["CH2"] == "on"
            r.sent.clear()
        elif before == "series":
            r.sim.panel_mode("series")
        elif before == "locked keys":
            r.sim.panel_lock()
        elif before == "a lost answer":
            r.lose = ["MEASure:VOLTage? CH1"]
            assert (await r.call("psu_status")).error
        if slowly:
            waiting = r.stop_behind(stop, "MEASure:VOLTage? CH1")
            ask = r.act
            r.act = lambda: (ask(), r.queued())
            await r.call("psu_output_off", channels=["CH1"])
        elif before in ("a setting", "the pause behind a setting"):
            place = "at once" if before == "a setting" else "pause"
            waiting = r.stop_behind(stop, "CH1:VOLTage 9", place=place)
            given = {"channel": "CH1", "expect_before": {"volts": 14.0, "amps": 0.5}}
            await r.call("psu_set_live", **given, timer_s=60.0, volts=9, amps=0.6)
            assert "CH1:CURRent 0.6" not in r.texts
        else:
            found = await r.call(stop, **({} if named is None else {"channels": named}))
            waiting = None
        if waiting:
            [(asked, call)] = waiting
            found = await call
            off = next(
                at for at, text in r.sent if at > asked and text == "OUTPut CH2,OFF"
            )
            assert off - asked < 1.5  # it doesn't wait for volts that still fall
        offs = [text[7:10] for text in r.texts if text.endswith(",OFF")]
        assert offs == goes.split(), r.texts
        # Each has its pause: 0.3 s behind anything that gets no answer.
        for (at, first), (then, second) in pairwise(r.sent):
            if "OUTPut" in second:
                assert then - at >= (0.119 if "?" in first else 0.299), (first, second)
        reads = {n: "off" if n in offs else "on" for n in ("CH1", "CH2")}
        assert r.sim.live() == {"CH1", "CH2", "CH3"} - {*offs} and found.took < 12
        report = found.data.get("units", {}).get("psu", found.data)
        assert report["cannot_switch"] == [CH3] and OFF_CAVEAT in report["notes"]
        held, said = before == "a battery", " ".join(report["notes"])
        assert report["outputs"] == reads | ({"CH1": "unknown"} if held else {})
        assert ("such as a battery. If CH1's light is on" in said) is held, said
        lifted = "CH2 is off, but 1.2 V is still" in said
        assert lifted is (before == "two rails"), said


@pytest.mark.parametrize(
    "mode,sides,says",
    [
        ("series", {}, "Series or parallel mode is on"),
        ("series", {"series": 0}, "Series or parallel mode couldn't be read"),
        ("parallel", {}, "Series or parallel mode is on"),
        ("timer", {}, "CH2's timer is on"),
    ],
)
async def test_what_can_move_an_output_blocks_a_setting_and_an_on_and_no_stop(
    tmp_path, monkeypatch, mode, sides, says
):
    """Also if somebody turns it on after Beamfind has looked for it."""
    async with spd_rig(tmp_path, monkeypatch, sides=Sides(**sides)) as r:

        def press():
            if mode == "timer":
                return r.sim.panel_timer("CH2", (9, 1, 500))
            return r.sim.panel_mode(mode)

        def quiet():
            sets = [text for text in r.texts if "?" not in text]
            r.sent.clear()
            return not sets

        def let_go():
            r.sim.panel_timer("CH2")
            r.sim.panel_mode("independent")

        await turned_on(r)
        change = partial(r.call, "psu_set_live", **LIVE, timer_s=60.0, volts=6.0)
        for behind in ("MEASure:CURRent? CH1", "CH1:CURRent?"):  # which is asked last
            r.behind, r.act = [behind], press
            found = await change()
            assert found.error and "isn't off any more" in found.text and quiet()
            assert "Nothing was changed" in found.text, found.text
            let_go()
        press()
        found = await change()
        assert found.error and says in found.text and quiet(), found.text
        notes = str((await r.call("psu_status")).data["notes"])
        told = says == "Series or parallel mode is on"
        assert notes.count(f"in {mode} mode: CH1 drives both") == told
        let_go()
        assert "drives both" not in str((await r.call("psu_status")).data["notes"])
        # Or behind the first of two settings: the one that goes up stays where it is.
        r.behind, r.act = ["CH1:CURRent 0.4"], press
        found = await change(amps=0.4)
        assert found.error and "isn't off any more" in found.text, found.text
        assert "CH1:VOLTage 6" not in r.texts
        assert not (await r.call("psu_output_off")).error and r.sim.live() == set()
        let_go()
        given = {"channel": "CH1", "volts": 4.0}
        found = await r.call("psu_preview_output_on", channels=["CH1"], timer_s=60.0)
        turn_on = partial(r.call, "psu_output_on", **found.data["arguments"])
        r.sent.clear()
        for call, looks in (
            (partial(r.call, "psu_configure", **given), 1),
            (turn_on, 2),  # in the last look, after the Yes
        ):
            r.behind, r.act = ["MEASure:CURRent? CH1"] * looks, press
            found = await call()
            assert found.error and "isn't off any more" in found.text, found.text
            assert quiet()
            found = await call()
            assert found.error and says in found.text and quiet(), found.text
            let_go()
        assert r.sim.live() == set() and not (await turn_on()).error
        # And CH3's ON never goes out, in an approved turn-on either.
        assert (await r.call("psu_preview_output_on", channels=["CH3"])).error
        found = await r.call("psu_output_off", channels=["ch3"])
        assert "Nothing was sent: CH3 can't be stopped by name. " + CH3 in found.text
        switch = r.app.catalogs["psu"].entry("output.state").set
        monkeypatch.setattr(r.driver, "energizing", True)
        passed = []
        for state in (False, True):
            with contextlib.suppress(ToolError):
                r.driver.check_wire(switch, {"channel": "CH3", "state": state})
                passed.append(state)
        assert passed == [False]


async def test_an_answer_that_is_not_one_is_never_a_value(tmp_path, monkeypatch):
    async with spd_rig(tmp_path, monkeypatch) as r:
        await r.call("psu_configure", channel="CH1", volts=5, amps=0.5)
        await r.call("psu_configure", channel="CH2", volts=3.3, amps=0.1)
        r.sim.connect("CH1", Load(20))
        r.sim.connect("CH2", Load(20))
        # Each output's own, also where both are read before either is said.
        measured = (await r.turn_on("CH2", "CH1")).data["measured"]
        nothing = {"watts": None}
        assert measured["CH1"] == nothing | {
            "volts": 5,
            "amps": 0.25,
            "regulation": "CV",
        }
        assert measured["CH2"] == nothing | {
            "volts": 2,
            "amps": 0.1,
            "regulation": "CC",
        }
        whole = {"output": "on", "volts_set": 5.0, "amps_set": 0.5} | measured["CH1"]
        lost = dict.fromkeys(("volts", "amps", "regulation")) | {"output": "unknown"}
        for odd, gone in (
            (None, {}),
            ("SYSTem:STATus?", lost),
            ("MEASure:VOLTage? CH1", lost),
            ("MEASure:CURRent? CH1", lost),
            ("CH1:VOLTage?", {"volts_set": None}),
        ):
            r.odd = [odd]
            found = await r.call("psu_status")
            assert found.data["outputs"]["CH1"] == whole | gone, (odd, found.text)
            answered = re.findall(r"answered ([^\"]+) with '7;7'", found.text)
            assert {*answered} == {odd} - {None}
            assert found.data["outputs"]["CH2"]["output"] == "on"
        # If a reduction got lost, what goes up would go with the old one.
        r.lose = ["CH1:CURRent 0.1"]
        found = await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=9, amps=0.1)
        assert found.error and "CH1 may have changed. " in found.text, found.text
        assert "It's 0.5 now" in found.text and "CH1:VOLTage 9" not in r.texts
        # With an odd one in a stop none counts, and it starts again on a new connection.
        r.odd = ["MEASure:VOLTage? CH2"]
        r.sent.clear()
        assert not (await r.call("psu_output_off")).error
        assert "OUTPut CH1,OFF" in r.texts[r.texts.index("*IDN?") :]
        # One that never comes is a fault, and nothing goes out behind it.
        r.lose = ["CH1:CURRent?"]
        assert (await r.call("psu_status")).error and r.texts[-1] == "CH1:CURRent?"
        assert (await r.call("psu_output_off")).data["outputs"]["CH1"] == "off"
        # One that never measures CH1 still gets every OFF, and none is called off by it.
        r.sim.panel_output("CH1")
        r.sim.sides = Sides(measures_ch1=False)
        r.sent.clear()
        found = await r.call("psu_output_off")
        assert found.error or found.data["outputs"]["CH1"] == "unknown", found.text
        assert r.sim.live() == set() and "OUTPut CH3,OFF" in r.texts
        r.sim.sides = Sides()
        assert not (await r.call("psu_output_off")).error


@pytest.mark.parametrize(
    "stop,before,sides",
    [
        ("bench_safe", None, {}),
        ("psu_output_off", "4-wire sense", {}),
        ("psu_output_off", "a lost answer", {}),
        ("bench_safe", "a setting", {}),  # by another session, in the middle of a call
        ("psu_output_off", "a battery", {}),
        # What the supply doesn't take is never called off.
        ("psu_output_off", "a lock", {"lock": "remote too"}),
        ("psu_output_off", "an old firmware", {}),
    ],
)
async def test_a_stop_of_a_supply_with_one_output_is_one_off(
    tmp_path, monkeypatch, stop, before, sides
):
    """Nothing goes to a CH2 or a CH3, and the volts that it says it measures are old."""
    how = {"model": "SPD1305X", "sides": Sides(**sides)}
    async with spd_rig(tmp_path, monkeypatch, **how) as r:
        found = await r.call("psu_configure", channel="CH1", volts=14, amps=0.5)
        assert not found.error, found.text
        assert (await r.turn_on("CH1", timer_s="none")).data["outputs"] == {"CH1": "on"}
        r.sent.clear()
        waiting, stays = None, before in ("a lock", "an old firmware")
        if before == "4-wire sense":
            r.sim.panel_sense()
        elif before == "a battery":
            r.sim.connect("CH1", Load(0.5, 14.1))
        elif before == "a lock":
            r.sim.panel_lock()
        elif before == "an old firmware":
            r.sim.sides = Sides(line_feed="ignored")
        elif before == "a lost answer":
            r.lose = ["MEASure:VOLTage? CH1"]
            assert (await r.call("psu_status")).error
        elif before == "a setting":
            waiting = r.stop_behind(stop, "CH1:VOLTage 9")
            given = {"channel": "CH1", "expect_before": {"volts": 14.0, "amps": 0.5}}
            await r.call("psu_set_live", **given, timer_s=60.0, volts=9, amps=0.6)
        found = await (waiting[0][1] if waiting else r.call(stop))
        reads = {"a battery": "unknown"}.get(before, "on" if stays else "off")
        offs = [text for text in r.texts if text.startswith("OUTPut")]
        assert offs == ["OUTPut CH1,OFF"] * (1 if reads == "off" else 2), r.texts
        assert not [text for text in r.texts if "CH2" in text or "CH3" in text]
        assert r.sim.live() == ({"CH1"} if stays else set())
        report = found.data.get("units", {}).get("psu", found.data)
        assert report["outputs"] == {"CH1": reads}, found.text
        assert report["cannot_switch"] == []
        said = " ".join(report["notes"])
        assert (siglent_spd1000x.OFF_CAVEAT in said) is (reads == "off"), said
        assert ("held for a second" in found.text) is stays, found.text
        # The volts that are left are the last that it measured, as they still fall. A stop
        # after a lost answer leaves them out.
        took = [e.detail for e in r.log.seen if e.kind == "took"]
        volts = [d["reply"] for d in took if d["command"].text.startswith(":MEASure")]
        left = re.findall(r"but (\S+) V is still", said)
        told = reads == "off" and before != "a lost answer"
        some = [volts[-2]] if told and float(volts[-2]) >= 0.1 else []
        assert [*map(float, left)] == [*map(float, some)], (volts, said)
        r.sim.locked, r.sim.sides = False, Sides()  # as the rig ends, it turns it off


async def test_a_timer_of_the_supply_blocks_a_setting_and_an_on_and_4_wires_are_said(
    tmp_path, monkeypatch
):
    async with spd_rig(tmp_path, monkeypatch, model="SPD1168X") as r:
        given = {"channel": "CH1", "volts": 4.0, "amps": 1.0}
        preview = partial(
            r.call, "psu_preview_output_on", channels=["CH1"], timer_s=60.0
        )
        assert not (await r.call("psu_configure", **given)).error
        r.sim.panel_timer("CH1", (9, 1, 500))
        r.sent.clear()
        for call in (partial(r.call, "psu_configure", **given), preview):
            found = await call()
            assert "CH1's timer is on" in found.text and not r.sim.live(), found.text
        assert not [text for text in r.texts if "?" not in text]
        r.sim.panel_timer("CH1")
        # The prompt warns of the 4-wire sense, and a turn-on that it doesn't fit goes back.
        plain = (await preview()).data["arguments"]
        r.sim.panel_sense()
        warned = (await preview()).data["arguments"]
        assert FOUR_WIRES in warned["notes"] and FOUR_WIRES not in plain["notes"]
        found = await r.call("psu_output_on", **plain)
        assert (
            found.error and not r.sim.live() and "Nothing was turned on" in found.text
        )
        found = await r.call("psu_output_on", **warned)
        assert found.data["outputs"] == {"CH1": "on"}, found.text
        assert (await r.call("psu_status", full=True)).data["setup"] == [FOUR_WIRES]
        # A timer that somebody starts right behind an ON or a live change is told there.
        assert not (await r.call("psu_output_off")).error
        given = (await preview()).data["arguments"]
        live = {"channel": "CH1", "expect_before": given["expect"]["CH1"], "volts": 5}
        for name, asked, behind, volts in (  # its first step has the volts of each
            ("psu_output_on", given, "OUTPut CH1,ON", 4),
            ("psu_set_live", live | {"timer_s": 60.0}, "CH1:VOLTage 5", 5),
        ):
            assert "CH1's own timer" not in (await r.call("psu_status")).text
            r.behind, r.act = (
                [behind],
                partial(r.sim.panel_timer, "CH1", (volts, 1, 500)),
            )
            found = await r.call(name, **asked)
            assert "CH1's own timer is on" in str(found.data.get("notes")), found.text
            r.sim.panel_timer("CH1")
        r.driver._word = None  # as after an answer that makes no sense
        assert "couldn't be read" in r.driver.connected(None).setup[0]


@pytest.mark.parametrize(
    "name,says",
    [
        ("Siglent Technologies, SPD3303X, 1234567, 1.01.01.02.05,V3.0", None),
        ("Siglent Technologies,SPD3303X-E,1234567,1.01.01.02.05,V3.0", None),
        ("Siglent Technologies,SPD3303X,1234567,,", "firmware"),
        ("Siglent Technologies,SPD3303X,1234567", "not the four fields"),
        (
            "Siglent,SPD3303C,1234567,1.01.01.02",
            "the SPD3303C, since its status has another form",
        ),
        # Each of the two series has a driver of its own, which doesn't take the other's.
        ("Siglent Technologies,SPD1168X,1234567,1.01.01.02.05,V3.0", None),
        ("Siglent Technologies,SPD1305X,1234567,1.01.01.02.05,V3.0", None),
        ("Siglent,SPD1168X,1234567,2.01.01.06,V1.0", "maker: expected 'Siglent Tech"),
        ("Teledyne,T3PS30051P,1234567,1.01,V3.0", "nobody has compared the two"),
        ("RS PRO,RSPD3303X,1234567,1.01,V3.0", "nobody has compared the two"),
        ("ACME,SPD3303X,1234567,1.01,V3.0", "maker: expected 'Siglent Technologies'"),
        ("STMicroelectronics,Demo,1234567,1.01", "isn't one this driver lists"),
    ],
)
def test_who_it_is_and_who_is_refused_by_name(name, says):
    clock = FakeClock()
    sim = SimSiglentSPD(clock=clock.monotonic)
    sim._reply = lambda text: name
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    ours, other = SiglentSPD, SiglentSPD1000X
    if one := any(model in name for model in ("SPD1", "T3PS30051P")):
        ours, other = other, ours
    port = SimKernelPort(sim, **times)
    [link] = ours.reached_by
    assert type(link) is Usbtmc
    link = link.over(ours, None, lambda: port, **times)
    ask = partial(first_contact, [ours], lambda: link, clock=clock.monotonic)
    if says is not None:
        with pytest.raises(AnswerRefused, match=says):
            ask(audit=lambda *sent: None)
    else:
        found = ask(audit=lambda *sent: None).identity
        assert (found.serial, found.firmware) == ("1234567", "1.01.01.02.05-V3.0")
        model, last = found.row.idn_model, "CH1" if one else "CH2"
        rated = ours.rated(SimpleNamespace(row=found.row), last)
        assert (rated.volts, rated.amps) == RATED[model][last]
        assert rated.volts_step == rated.amps_step == sim_step(model)
        assert other.row_for(found.row.idn_maker, model) is None
        refused = other.unlisted(found.row.idn_maker, model, name)
        assert refused == f"The {model} has a driver of its own, {ours.model}"
    assert port.writes == [b"*IDN?\n"] and port.clear_calls == port.stb_calls == 0


def sim_step(model):
    return SimSiglentSPD(model, clock=lambda: 0).step


@pytest.mark.parametrize("seed", range(5))
@pytest.mark.parametrize("link", ["good", "bad"])
@pytest.mark.parametrize("series", ["SPD3", "SPD1"])
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, series, link, seed):
    """Whatever Claude, a person and the link do, in any order. The supply check judges it."""
    rnd = random.Random(f"{link}{seed}")
    async with spd_rig(tmp_path, monkeypatch, **any_supply(rnd, series)) as r:
        player = Player(r, rnd, link)
        await player.play()
        await player.end()
        assert r.sim.loads["CH1"] == NOTHING
