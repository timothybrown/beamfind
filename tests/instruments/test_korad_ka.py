"""The Korad KA family on the supply class, over its simulated line. The supply check judges
every test that uses ``korad_rig``, from a log in its own words (``korad_log``)."""

import random
from functools import partial

import pytest
from korad_log import answer_in_its_words

from beamfind.first_contact import AnswerRefused, NoFullAnswer, first_contact
from beamfind.instruments._korad_ka import REFUSED, KoradKA, Said, judged
from beamfind.sim.korad_ka import NOTHING, BadLine, Load, Sides, SimKoradKA
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.line import LineTransport
from beamfind.transports.serial import LineSettings
from tests.conftest import FakeClock
from tests.instruments.korad_rig import korad_rig

pytestmark = pytest.mark.anyio
STOPS = ["psu_output_off", "bench_safe"]
BATTERY = Load(0.5, 12.1)
LIVE = {"channel": "CH1", "expect_before": {"volts": 5.0, "amps": 0.5}}
CLEARED = "Clearing a trip at its key may bring the power back."
HELD = "something holds its terminals at 12.10 V, such as a battery"


@pytest.mark.parametrize(
    "answers,live,why",
    [
        ((0x11, 0.0, 0.0, 0x11), "off", None),
        ((0x12, 0.49, 0.009, 0x12), "off", None),  # what others answered while off
        ((0x20, 0.0, 0.0, 0x20), "off", None),
        ((0x51, 5.0, 0.0, 0x51), "on", None),
        ((0x51, 5.0, 0.5, 0x50), "on", None),  # it just reached its current limit
        ((0x51, 0.0, 0.0, 0x51), "on", None),  # set to 0 V
        ((0xFF, 0.0, 0.0, 0xFF), "unknown", "OVP or OCP had tripped"),
        ((0x11, 0.0, 0.0, 0xFF), "unknown", CLEARED),
        ((0x1D, 0.0, 0.0, 0x1D), "unknown", "one output can't"),
        ((0x11, 12.1, 0.0, 0x11), "unknown", HELD),
        ((0x11, 0.5, 0.0, 0x11), "unknown", "0.50 V, such as a battery"),
        ((0x11, 0.0, 0.01, 0x11), "unknown", "0x11, with 0.00 V, 0.010 A"),
        ((0x11, 5.0, 0.5, 0x11), "unknown", "don't fit together"),
        ((0x51, 5.0, 0.0, 0x11), "unknown", "don't fit together"),
        ((0x11, 0.0, 0.0, 0x51), "unknown", "don't fit together"),
        ((0x11, 0.0, 0.0, 0x31), "unknown", "don't fit together"),
        ((0x00, 0.0, 0.0, 0x37), "unknown", "don't fit together"),  # stray bytes
    ],
)
def test_only_four_answers_that_agree_say_off(answers, live, why):
    """The volts alone against it are most likely a battery's, and then nobody is sent for
    the power button."""
    found, reason = judged(Said(*answers))
    assert found == live and (why is None) is (reason is None)
    if why is not None:
        assert why in reason[0], reason
        assert ("power button" in reason[1]) is ("such as a battery" not in reason[0])


async def turned_on(r):
    await r.call("psu_configure", channel="CH1", volts=5, amps=0.5)
    assert (await r.turn_on(timer_s="none")).data["outputs"] == {"CH1": "on"}


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize(
    "fault,lose,garble,behind,late",
    [
        (False, [], 0, None, 0.35),
        (False, ["OUT0"], 0, None, 0.35),
        (False, [], 0, "STATUS?", 0.35),  # a call that has more to ask gives way
        (False, [], 0, "IOUT1?", 0.35),
        (False, [], 0, "VSET1:6.00", 0.35),
        (True, [], 0, None, 1.0),  # after a lost answer it asks who's there first
        (True, ["*IDN?"], 0, None, 1.5),
        (True, [], 1, None, 1.5),
    ],
)
async def test_a_stop_goes_out_at_once_and_twice(
    tmp_path, monkeypatch, stop, fault, lose, garble, behind, late
):
    async with korad_rig(tmp_path, monkeypatch) as r:
        await turned_on(r)
        if fault:
            r.clean, r.sim.line = False, BadLine(lost=1.0)
            assert (await r.call("psu_status")).error
            r.sim.line = BadLine()
        r.sent.clear()
        r.lose, r.garble = [*lose], garble
        if behind:
            asked = r.stop_behind(stop, behind)
            await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=6.0)
            [(began, call)] = asked
            found = await call
        else:
            began, found = r.clock.now, await r.call(stop)
        first, second = (t for t, text in r.sent if text == "OUT0")
        assert first - began <= late and 0.6 <= second - first <= 0.7
        said = f"{found.text} {found.data}"
        assert "'CH1': 'off'" in said and not r.sim.on, said
        assert "gave 5.00 V as last read on, and 0.00 now" in said, said
        assert (
            "didn't read the voltage" not in said
        )  # which that sentence has just told


@pytest.mark.parametrize("stop", STOPS)
async def test_a_stop_that_fails_says_why_and_what_helps(tmp_path, monkeypatch, stop):
    sides = Sides(volts_while_off="terminals")
    async with korad_rig(tmp_path, monkeypatch, sides=sides) as r:
        await turned_on(r)
        r.sim.gone = True
        found = await r.call(stop)
        said = f"{found.text} {found.data}"
        assert "unknown" in said and "power button, which always works" in said
        # Any call asks one that's silent at first for its name once more.
        r.sim.gone, r.clean, r.lose = False, False, ["*IDN?"]
        assert not (await r.call("psu_status")).error
        r.sim.connect(BATTERY)
        found = await r.call(stop)
        said = f"{found.text} {found.data}"
        assert "'CH1': 'unknown'" in said and HELD in said, said
        assert "power button, which" not in said and "bench_safe" not in found.text
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert HELD in (why := found.data["blocked"]) and "only after a turn-on" in why


def test_the_log_keeps_a_garbled_name_as_it_came():
    """Else nobody would notice a driver that takes one for the supply's."""
    name = b"KORAD KA3005P V5.8 SN:1234567\x01" + b"7"
    assert answer_in_its_words("*IDN?", name) == name.decode()


async def test_a_setting_is_read_back_before_the_next_and_an_on_goes_out_once(
    tmp_path, monkeypatch
):
    async with korad_rig(tmp_path, monkeypatch) as r:
        # From 12 V and 1 A. If the volts got lost, new amps would go with the old volts.
        r.lose = ["VSET1:5.00"]
        found = await r.call("psu_configure", channel="CH1", volts=5, amps=2)
        assert found.error and "It's 12 now" in found.text, found.text
        sent = [text for _, text in r.sent]
        assert sent[-2:] == ["VSET1:5.00", "VSET1?"] and "ISET1:2.000" not in sent
        found = await r.call("psu_configure", channel="CH1", volts=5, amps=0.5)
        assert not found.error, found.text
        for lost in ("OUT1", None):
            r.sent.clear()
            r.lose = [lost] * (lost is not None)
            found = await r.turn_on()
            assert [text for _, text in r.sent].count("OUT1") == 1
            assert found.data["outputs"] == {"CH1": "off" if lost else "on"}
            assert ("It may have given power" in found.text) is bool(lost), found.text
            assert (CLEARED in found.text) is bool(lost), found.text
        # A stop in the link's pause between the last look and the ON still holds it back.
        await r.call("psu_output_off")
        given = await r.call("psu_preview_output_on", channels=["CH1"], timer_s="none")
        r.sent.clear()
        asked = r.stop_behind("psu_output_off", "ISET1?", "ISET1?", in_pause=True)
        assert (await r.call("psu_output_on", **given.data["arguments"])).error
        assert not (await asked[0][1]).error
        assert "OUT1" not in [text for _, text in r.sent] and not r.sim.on
        assert not (await r.turn_on()).error
        r.sent.clear()
        r.lose = ["ISET1:0.200"]  # down goes first
        found = await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=6.0, amps=0.2)
        assert found.error and "It's 0.5 now" in found.text, found.text
        assert "VSET1:6.00" not in [text for _, text in r.sent] and r.sim.on


@pytest.mark.parametrize(
    "name,serial",
    [
        ("KORAD KA3005P V5.8 SN:1234567\x01", "1234567"),
        ("KORADKA3005PV2.0", "KORAD/KA3005P/V2.0"),
        ("KORADKA3003PV2.0\x01\x02", "KORAD/KA3003P/V2.0"),
        ("TENMA72-2540V2.0", "TENMA/72-2540/V2.0"),
        ("TENMA 72-2535 V2.1", "TENMA/72-2535/V2.1"),
        ("RND 320-KA3005P V2.0", "RND/320-KA3005P/V2.0"),
        ("KORAD KA3005P V5.8 SN:", None),
        ("KORAD KA3005P V5.", None),
        ("KORAD KA3005P", None),
        ("VELLEMANPS3005DV2.0", None),
        ("TENMA 72-2550 V2.0", "nobody has shown yet that these commands work"),
        ("KORADKD3005PV2.0", "its knob brings the output back"),
        ("KORAD KA3010P V5.8 SN:1234567", "10 A"),
    ],
)
def test_who_it_is_and_who_is_refused_by_name(name, serial):
    """Setup asks twice, and takes only one that says the same both times. A stray byte
    behind the second name says nothing else."""
    for again in ("the same", "a stray byte", "nothing", "another"):
        clock = FakeClock()
        sim = SimKoradKA(clock=clock.monotonic, sides=Sides(tail="none"))
        sim.sides = Sides(tail="none", name_once=again == "nothing")
        sim.name = name
        settings = LineSettings(9600, 8, "none", 1, "none", KoradKA.line_framing)
        port = partial(
            SimSerialPort, sim, settings, clock=clock.monotonic, sleep=clock.sleep
        )
        link = LineTransport(port, settings, clock=clock.monotonic, sleep=clock.sleep)

        def audit(text, reply, errors, sim=sim, again=again):
            if again == "another":
                sim.name = "KORADKA3005PV9.9"
            elif again == "a stray byte":
                sim.name = name + "\x02"

        ask = partial(
            first_contact, [KoradKA], lambda link=link: link, audit=audit,
            clock=clock.monotonic,
        )  # fmt: skip
        known = serial in REFUSED.values() or serial is None or " " in serial
        if again == "nothing":
            with pytest.raises(NoFullAnswer, match="once and not again"):
                ask()
        elif again == "another":
            with pytest.raises(NoFullAnswer, match="two different answers"):
                ask()
        elif known or "10 A" in serial:
            with pytest.raises(AnswerRefused, match=serial or "isn't the name|doesn't"):
                ask()
        else:
            assert ask().identity.serial == serial


# In 16 a stop ends a call before the supply is done with its last command.
@pytest.mark.parametrize("seed", [*range(6), 16])
@pytest.mark.parametrize("line", ["good", "bad"])
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, line, seed):
    """Whatever Claude, a person and the line do, in any order. The supply check judges it."""
    rnd = random.Random(f"{line}{seed}")
    how = {"serial": rnd.choice(["1234567", None]), "seed": seed}
    how["sides"] = Sides(volts_while_off=rnd.choice(["zero", "terminals"]))
    async with korad_rig(tmp_path, monkeypatch, **how) as r:
        sim = r.sim
        r.clean = line == "good"
        if line == "bad":
            strays = {"strays": 0.1, "stray_bytes": b"\0\x37\x51", "burst": 4}
            sim.line = BadLine(lost=0.02, late=0.02, dropped=0.03, **strays)

        async def turn_on():
            timer = rnd.choice([30.0, 60.0, "none"])
            found = await r.call(
                "psu_preview_output_on", channels=["CH1"], timer_s=timer
            )
            if given := found.data.get("arguments"):
                await r.call("psu_output_on", **given)

        async def change():
            now = {name: float(v) for name, v in zip(("volts", "amps"), sim.setpoints)}
            wanted = {rnd.choice(["volts", "amps"]): rnd.choice([0.2, 1.5, 3.3])}
            given = {"channel": "CH1", "expect_before": now, "timer_s": 60.0, **wanted}
            await r.call("psu_set_live", **given)

        volts, amps = partial(rnd.uniform, 0, 15), partial(rnd.uniform, 0, 2.2)
        steps = {
            turn_on: 5,
            change: 3,
            lambda: r.call("psu_status", full=rnd.random() < 0.3): 3,
            lambda: r.call(
                "psu_configure", channel="CH1", volts=volts(), amps=amps()
            ): 4,
            lambda: r.call("psu_output_off"): 3,
            lambda: r.call("bench_safe"): 1,
            lambda: r.call("bench_status"): 1,
            lambda: r.wait(rnd.choice([1, 25, 65])): 3,
        }
        acts = {
            sim.panel_output: 2,
            lambda: sim.panel_knob("volts", round(volts(), 2)): 1,
            lambda: sim.connect(rnd.choice([NOTHING, Load(10), Load(0.0), BATTERY])): 2,
            sim.switch_off: 0.5,
            sim.switch_on: 1.5,
            lambda: setattr(sim, "gone", True): 0.5,
            lambda: setattr(sim, "gone", False): 1.5,
        }
        for _ in range(40):
            if rnd.random() < 0.3:
                rnd.choices([*acts], [*acts.values()])[0]()
                r.log.note("tick")
            else:
                stops, places = [], ["STATUS?", "IOUT1?", "VSET1?", "ISET1?", "OUT1"]
                if rnd.random() < 0.3:  # by the other session, in the middle of that
                    stop = rnd.choice(["psu_output_off", "bench_safe"])
                    pause = rnd.random() < 0.5
                    stops = r.stop_behind(stop, rnd.choice(places), in_pause=pause)
                await rnd.choices([*steps], [*steps.values()])[0]()
                for _, call in stops:
                    await call
                r.behind, r._due = [], None
        sim.line, sim.gone = BadLine(), False
        sim.switch_on()
        sim.connect(NOTHING)  # with a battery it never reads off
        await r.wait(2)
        for _ in range(2):  # the first may still meet what the line did before
            await r.call("psu_output_off")
        assert not sim.on
