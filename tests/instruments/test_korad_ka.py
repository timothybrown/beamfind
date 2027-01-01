"""The Korad KA family on the supply class, over its simulated line. The supply check judges
every test that uses ``korad_rig``, from a log in its own words (``korad_log``)."""

import random
import re
from functools import partial
from types import SimpleNamespace

import pytest
from korad_log import answer_in_its_words
from supply_check import KORADS

from beamfind import daemon
from beamfind.config import ConfigError
from beamfind.first_contact import AnswerRefused, NoFullAnswer, first_contact
from beamfind.instruments.korad_ka import LINE, REFUSED, KoradKA, Said, judged
from beamfind.setup_tools import _OnPort
from beamfind.sim.korad_ka import NOTHING, BadLine, Load, Sides, SimKoradKA
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.discovery import UsbDevice
from beamfind.transports.line import LineTransport
from beamfind.transports.serial import LineSettings
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.instruments.korad_play import BATTERY, Player, any_supply
from tests.instruments.korad_rig import BENCH, korad_rig
from tests.test_benchfile import write_bench

pytestmark = pytest.mark.anyio
STOPS = ["psu_output_off", "bench_safe"]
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


OFF_SAYS = "with a meter yet. After a turn-off, look at its OUT light or a meter."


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
        (True, [], 0, None, 0.35),  # after a lost answer too: who's there comes after
        (True, ["*IDN?"], 0, None, 0.35),
        (True, [], 1, None, 0.35),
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
        r.lose, r.odd = [*lose], ["*IDN?"] * garble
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
        # That sentence has just told what it read.
        assert "didn't read the voltage" not in said and OFF_SAYS in said
        # Who it is was asked behind both, and before anything that counts.
        after = [text for _, text in r.sent if text != "OUT0"]
        assert behind or after[0] == "*IDN?", r.sent


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("serial", ["1234567", None])
@pytest.mark.parametrize("model", ["KA3005P", "72-2550"])
async def test_a_stop_that_fails_says_why_and_what_helps(
    tmp_path, monkeypatch, stop, serial, model
):
    how = {"sides": Sides(volts_while_off="terminals"), "model": model}
    async with korad_rig(tmp_path, monkeypatch, serial=serial, **how) as r:
        await turned_on(r)
        name = r.sim.name
        other = name.replace("1234567", "7654321").replace("V2.0", "V1.3")
        # Swapped on the same connection: a call that isn't a stop sends nothing more.
        r.sim.name = other
        r.sent.clear()
        failed = await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=6.0)
        assert "isn't the supply" in failed.text, failed.text
        assert {text for _, text in r.sent} == {"*IDN?"}
        r.sim.name, r.sim.gone = name, True
        found = await r.call(stop)
        said = f"{found.text} {found.data}"
        assert "unknown" in said and "power button, which always works" in said
        # Another one at its port gets the OFF, and then its name says that nothing counts.
        r.sim.name, r.sim.gone = other, False
        r.sent.clear()
        assert "unknown" in str(vars(await r.call(stop)))
        assert {text for _, text in r.sent} == {"OUT0", "*IDN?"}
        # The stop goes on until the right one is back. Any call asks one that's silent at
        # first for its name once more.
        r.sim.name = name
        await r.wait(10)
        assert not r.sim.on and r.app.workers["psu"].state.health.value == "ok"
        r.clean, r.lose = False, ["*IDN?"]
        found = await r.call("psu_status")
        assert not found.error and ("gives no serial" in found.text) is (serial is None)
        r.sim.connect(BATTERY)
        found = await r.call(stop)
        said = f"{found.text} {found.data}"
        assert "'CH1': 'unknown'" in said and HELD in said, said
        assert "power button, which" not in said and "bench_safe" not in found.text
        r.odd = ["STATUS?"]  # and that isn't the next read's reason
        assert "battery" not in (await r.call("psu_status")).text
        r.sim.connect(NOTHING)
        await r.wait(11)
        r.sim.connect(BATTERY)
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        assert HELD in (why := found.data["blocked"]) and "only after a turn-on" in why
        # A stop alone brings one back that was away.
        r.sim.connect(NOTHING)
        r.sim.gone = True
        assert (await r.call("psu_status")).error
        r.sim.gone = False
        await r.call(stop)
        assert r.app.workers["psu"].state.health.value == "ok"


def test_only_one_without_a_number_can_be_in_the_bench_file(tmp_path):
    """Their timers and the journal go by the name, on whatever cable they are."""
    entry = BENCH.format(serial="KORAD/KA3005P/V2.0")
    two = entry + entry.replace("units.psu", "units.psu2").replace('"1-2"', '"1-3"')
    with pytest.raises(ConfigError, match="psu2 and psu would have the same name"):
        daemon.check_bench(write_bench(tmp_path, two), drivers_dir=None)
    # Nor does the number that its USB port gives tell it from another.
    port, number = 'usb_port = "1-2"', 'usb_serial = "NT2009101400"'
    with pytest.raises(ConfigError, match="needs usb_port"):
        path = write_bench(tmp_path, entry.replace(port, number))
        daemon.check_bench(path, drivers_dir=None)
    device = UsbDevice("1-2", "0416", "5011", "NT2009101400", 7)
    identity = KoradKA.found_identity("KORADKA3005PV2.0")
    asked = _OnPort(None, SimpleNamespace(**LINE, other_speeds=[]))
    new = asked.entry(device, SimpleNamespace(driver=KoradKA, identity=identity))
    assert (new.usb_port, new.usb_serial) == ("1-2", None)


def test_the_log_keeps_a_garbled_name_as_it_came():
    """Else nobody would notice a driver that takes one for the supply's."""
    name = b"KORAD KA3005P V5.8 SN:1234567\x01" + b"7"
    assert answer_in_its_words("*IDN?", name) == name.decode()


async def test_an_answer_that_is_not_one_is_never_a_value(tmp_path, monkeypatch):
    async with korad_rig(tmp_path, monkeypatch) as r:
        await turned_on(r)
        r.sim.connect(Load(20))
        r.clean = False
        whole = {"output": "on", "volts_set": 5.0, "amps_set": 0.5, "volts": 5.0}
        whole |= {"amps": 0.25, "watts": None, "regulation": "CV"}
        lost = dict.fromkeys(("volts", "amps", "regulation")) | {"output": "unknown"}
        for odd, gone in (
            (None, {}),
            ("STATUS?", lost),
            ("VOUT1?", lost),
            ("VSET1?", {"volts_set": None}),
        ):
            r.odd = [odd]
            found = await r.call("psu_status")
            assert found.data["outputs"]["CH1"] == whole | gone, (odd, found.text)
            assert {*re.findall(r"answered (\S+) with", found.text)} == {odd} - {None}
        # So few volts, and no amps, that they don't speak against an "off".
        r.sim.connect(NOTHING)
        found = await r.call("psu_set_live", **LIVE, timer_s=60.0, volts=0.3)
        assert not found.error and found.data["outputs"] == {"CH1": "on"}, found.text
        r.odd = ["STATUS?", "STATUS?"]
        found = await r.call("psu_status")
        assert found.data["outputs"]["CH1"]["output"] == "unknown", found.text
        # Nor do new amps go out while nobody knows if the volts took.
        await r.call("psu_output_off")
        r.odd = ["VSET1?"]
        assert (await r.call("psu_configure", channel="CH1", volts=4, amps=2)).error
        assert "ISET1:2.000" not in [text for _, text in r.sent]
        # An answer that never came is a fault, and nothing goes out behind it.
        r.lose = ["IOUT1?"]
        assert (await r.call("psu_status")).error and r.sent[-1][1] == "IOUT1?"
        assert not (await r.call("psu_output_off")).error


@pytest.mark.parametrize("place", ["pause", "silence"])
@pytest.mark.parametrize("tool,held", [("on", "OUT1"), ("live", "VSET1:6.00")])
async def test_a_stop_while_the_link_waits_holds_back_what_comes_next(
    tmp_path, monkeypatch, tool, held, place
):
    async with korad_rig(tmp_path, monkeypatch) as r:
        await turned_on(r)
        call = partial(r.call, "psu_set_live", **LIVE, timer_s=60.0, volts=6.0)
        looks = ["ISET1?"]
        if tool == "on":
            await r.call("psu_output_off")
            found = await r.call("psu_preview_output_on", channels=["CH1"])
            call = partial(r.call, "psu_output_on", **found.data["arguments"])
            looks *= 2
        r.sent.clear()
        asked = r.stop_behind("psu_output_off", *looks, place=place)
        assert (await call()).error
        assert not (await asked[0][1]).error
        assert held not in [text for _, text in r.sent] and not r.sim.on
        assert (await r.turn_on()).data["outputs"] == {"CH1": "on"}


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
        found = await r.call("psu_configure", channel="CH1", volts=5.009, amps=0.5)
        assert found.data["volts"] == 5.0, found.text
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        said = " ".join(found.data["arguments"]["notes"])
        for word in ("within reach of its power button", "within about 4 seconds"):
            assert word in said, said
        assert "above the set volts" in said and "keys may be dead" in said, said
        assert OFF_SAYS in said, said
        for lost in ("OUT1", None):
            r.sent.clear()
            r.lose = [lost] * (lost is not None)
            found = await r.turn_on()
            assert [text for _, text in r.sent].count("OUT1") == 1
            assert found.data["outputs"] == {"CH1": "off" if lost else "on"}
            assert ("It may have given power" in found.text) is bool(lost), found.text
            assert (CLEARED in found.text) is bool(lost), found.text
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
        ("TENMA 72-2550 V5.8 SN:1234567", "1234567"),
        ("TENMA72-2550V2.0", "TENMA/72-2550/V2.0"),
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
    rated = {
        row.idn_model: KoradKA.rated(SimpleNamespace(row=row), "CH1")
        for row in KoradKA.models
    }
    assert {name: (one.volts, one.amps) for name, one in rated.items()} == KORADS


# In 3 a stop comes while the link waits for silence before a setting, and in 31 before an ON.
@pytest.mark.parametrize("seed", [*range(6), 31])
@pytest.mark.parametrize("line", ["good", "bad"])
async def test_a_random_play_over_all_tools(tmp_path, monkeypatch, line, seed):
    """Whatever Claude, a person and the line do, in any order. The supply check judges it."""
    rnd = random.Random(f"{line}{seed}")
    how = any_supply(rnd) | {"seed": seed}
    async with korad_rig(tmp_path, monkeypatch, **how) as r:
        player = Player(r, rnd, line)
        await player.play()
        await player.end()


@pytest.mark.parametrize("stopped", [False, True])
async def test_one_that_is_off_as_beamfind_starts_works_once_it_is_on(
    tmp_path, monkeypatch, stopped
):
    """Its cable stays silent then, as it does with nobody at its end. After a stop, whose
    OFF went out first, only a stop that reads it off ends that."""
    begins = SimKoradKA.__init__
    off = lambda sim, **how: (begins(sim, **how), sim.switch_off())[0]
    monkeypatch.setattr(SimKoradKA, "__init__", off)

    async def health():
        [unit] = (await r.call("bench_status")).data["units"]
        return unit["health"], "probably switched off" in unit["health_reason"]

    async with korad_rig(tmp_path, monkeypatch) as r:
        assert (await r.call("psu_status")).error
        assert await health() == ("absent", True)
        if stopped:
            await r.call("psu_output_off")
            assert await health() == ("quarantined", False)
            # That stop goes on, and a restart doesn't wait for it: nothing was on.
            assert (await daemon.idle_answer(r.app, drain=False))["idle"]
        r.sim.switch_on()
        if stopped:
            await r.call("psu_output_off")
        again = await r.call("psu_status")
        assert not again.error, again.text


async def test_one_switched_off_while_beamfind_had_it_on_holds_no_restart(
    tmp_path, monkeypatch
):
    """It's set aside as it falls silent. Once it has answered, only a stop ends that."""
    async with korad_rig(tmp_path, monkeypatch) as r:
        await turned_on(r)
        await r.call("bench_release", instruments=["psu"])
        r.sim.switch_off()
        assert (await r.call("psu_status")).error
        assert r.app.workers["psu"].state.health is Health.QUARANTINED
        answer = await daemon.idle_answer(r.app, drain=False)
        assert answer["idle"] and "Beamfind turned CH1 on at" in str(answer)
        r.sim.switch_on()
        await r.wait(10)  # until its keys work
        assert r.sim.panel_output() and r.sim.on
        r.clean, r.lose = False, ["OUT0"] * 9
        await r.call("psu_output_off")
        answer = await daemon.idle_answer(r.app, drain=False)
        assert not answer["idle"] and "bench_safe ends that" in str(answer), answer
        r.lose = []
        await r.call("psu_output_off")
        assert (await daemon.idle_answer(r.app, drain=False))["idle"]
