"""The Rigol DP800 family on the supply class, over its simulated supply."""

from dataclasses import replace
from functools import partial

import pytest

from beamfind.instruments.base import ToolError, live_in
from beamfind.instruments.rigol_dp800 import RigolDP800, fitted_options
from beamfind.setup_tools import _check_accepted
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.workers import Authority, Health
from tests.safety_oracle import LIT
from tests.supply.conformance import (
    CHECKS,
    Adapter,
    run_conformance,
    supply_rig,
    with_limits,
)
from tests.test_server import settle

pytestmark = pytest.mark.anyio

CAPS = "supply_volts_cap = true, supply_amps_cap = true"
BENCH = """
[units.psu]
driver = "rigol_dp800"
usb_serial = "A1"
instrument_serial = "1234567"
wiring_date = 2026-12-24
unconfirmed = true

[units.psu.limits]
CH1 = { volts = "none", amps = 2 }
CH2 = { volts = 12.005, amps = 2 }
CH3 = { volts = 9, amps = 3 }

[units.psu.wiring]
CH1 = "nothing"
"""


def track(sim, on, output="CH1"):
    sim.panel_set_pair(track_together=False)
    sim.panel_set_track(output, on)


def program(sim, on, *, output, which):
    steps = {"timer": [("1", "1", 60)], "delayer": [(False, 60)]}[which]
    sim.panel_set_program(output, which, on, steps if on else ())


MOVERS = {
    "CH1's tracking": (track, ":OUTPut:TRACk? CH1"),
    "CH2's tracking": (partial(track, output="CH2"), ":OUTPut:TRACk? CH2"),
    "On/off sync": (
        lambda sim, on: sim.panel_set_pair(sync=on),
        ":SYSTem:ONOFFSync?",
    ),
    **{
        f"{output}'s {which}": (partial(program, output=output, which=which), query)
        for output in ("CH1", "CH2", "CH3")
        for which, query in (("timer", ":TIMEr?"), ("delayer", ":DELAY?"))
    },
    **{
        f"Trigger input {line}": (
            partial(lambda line, sim, on: sim.panel_set_trigger_input(line, on), line),
            f":TRIGger:IN? {line}",
        )
        for line in ("D0", "D1", "D2", "D3")
    },
}


def load(sim):
    sim.panel_set("CH1", volts="5")
    sim.set_load("CH1", 10)


def shutoff(sim, output, quantity, *, on, level=None):
    which = {"volts": "OVP", "amps": "OCP"}[quantity]
    level = None if level is None else str(level)
    sim.panel_set_protection(output, which, on=on, level=level)


def trip(sim, *quantities):
    """Trip the over-voltage shutoff, or these, and leave them at 5.5 V and 1 A."""
    sim.panel_set("CH1", volts="5", amps="0.5")
    sim.set_load("CH1", 20)
    for quantity in quantities or ["volts"]:
        shutoff(
            sim, "CH1", quantity, on=True, level={"volts": 4, "amps": 0.1}[quantity]
        )
    sim.panel_output_key("CH1")
    sim.set_load("CH1", None)
    assert len(sim.channel("CH1").tripped) == len(quantities or ["volts"])
    for quantity in quantities or ["volts"]:
        shutoff(
            sim, "CH1", quantity, on=True, level={"volts": 5.5, "amps": 1}[quantity]
        )


def hold_line(sim):
    """A trigger input that turns CH1 on for as long as its wire is high."""
    sim.panel_set_trigger_input("D0", True, type="HIGH", response="ON")
    sim.drive_line("D0", True)


def let_go(sim):
    sim.drive_line("D0", False)
    sim.panel_set_trigger_input("D0", False)


def start_delayer(sim):
    steps = [(False, 60), (True, 60)]
    sim.panel_set_program("CH1", "delayer", True, steps, cycles=None)


ASKED = (
    ("CH1", "volts", 30.0, "30"),  # "none" is the rating, though 32 V can be set
    ("CH1", "volts", 30.0004, None),
    ("CH1", "volts", 31.0, None),
    ("CH1", "volts", 1e30, None),
    ("CH2", "volts", 12.005, "12.005"),
    ("CH2", "volts", 12.0059, None),  # rounded down it would pass
    ("CH3", "volts", 1.2349, "1.234"),
    ("CH3", "volts", 5.001, None),  # above its rating, though 9 V is allowed
    ("CH3", "volts", -1.0, None),
    ("CH1", "amps", 2.0, "2"),
    ("CH1", "amps", 2.5, None),  # within its rating
)

# CH1's and CH2's own shutoffs are asked for at CAPPED's limits.
PROMPTS = (
    (  # CH1's own are off, however tight. CH2's were set at the panel, tighter than asked.
        {
            "CH1": (5, 0.5, ("volts", 3, False), ("amps", 3, False)),
            "CH2": (11, 0.2, ("volts", 11.2, True), ("amps", 0.1, True)),
        },
        {"channels": ["CH1", "CH2"], "timer_s": 60.0},
        """
Beamfind is untested on this supply. Stay within reach of its keys.
After your Yes, power can take 15 seconds to come on. Leave the panel alone until then.
Beamfind tries to turn CH1 and CH2 off within 60 s of switching them on. CH1 and CH2 \
stay on if Beamfind, the computer or USB fails.
CH1's over-voltage shutoff goes from off to 5.5 V, give or take 0.53 V.
CH1's over-current shutoff goes from off to 1 A, give or take 0.51 A.
CH2's over-voltage shutoff stays at 11.2 V, give or take 0.56 V, tighter than your limit.
CH2's over-current shutoff stays at 0.1 A, give or take 0.51 A, tighter than your limit.
CH1 is set to 5 V, so it may shut off at once.
CH2 is set to 11 V, so it may shut off at once.
If one doesn't come on, the others stay on without it.
CH1 comes on at 5 V, limited to 0.5 A. CH2 follows at once, at 11 V, limited to 0.2 A.
""",
    ),
    (  # One is right already, the other is on and looser.
        {"CH1": (4.9, 0.5, ("volts", 5.5, True), ("amps", 3, True))},
        {"channels": ["ch1"], "timer_s": "none"},
        """
Beamfind is untested on this supply. Stay within reach of its keys.
After your Yes, power can take 15 seconds to come on. Leave the panel alone until then.
No timer. CH1 can stay on for good.
CH1's over-voltage shutoff stays at 5.5 V, give or take 0.53 V.
CH1's over-current shutoff goes from 3 A to 1 A, give or take 0.51 A.
CH1 comes on at 4.9 V, limited to 0.5 A.
""",
    ),
    (  # One that tripped, and the bench file's own time.
        {"CH1": (5, 0.5, ("amps", 1, True), "tripped")},
        {"channels": ["CH1"], "timer_s": 3600.0},
        """
Beamfind is untested on this supply. Stay within reach of its keys.
After your Yes, power can take 15 seconds to come on. Leave the panel alone until then.
Beamfind tries to turn CH1 off within 3600 s of switching it on. CH1 stays on if \
Beamfind, the computer or USB fails.
CH1's over-voltage shutoff stays at 5.5 V, give or take 0.53 V.
CH1's over-current shutoff stays at 1 A, give or take 0.51 A.
CH1 is set to 5 V, so it may shut off at once.
CH1's over-voltage shutoff has tripped. Yes clears it. Do you know why it tripped?
CH1 comes on at 5 V, limited to 0.5 A.
""",
    ),
    (  # The bench file asks for none here, but one that's on is said all the same.
        {"CH3": (1, 0.5, ("volts", 5.2, True), ("amps", 1, False))},
        {"channels": ["CH3"], "timer_s": "none"},
        """
Beamfind is untested on this supply. Stay within reach of its keys.
After your Yes, power can take 15 seconds to come on. Leave the panel alone until then.
No timer. CH3 can stay on for good.
CH3's over-voltage shutoff stays at 5.2 V, give or take 0.53 V, set at the supply.
CH3 comes on at 1 V, limited to 0.5 A.
""",
    ),
)

AT_SHUTOFF = (
    ("CH1", 5.499, 0.999, None, None),
    ("CH1", 5.5, 0.5, None, "5.499 V, a step below the over-voltage shutoff"),
    ("CH1", 5, 1, None, "The most is 0.999 A, a step below"),
    ("CH1", 5.6, 0.5, None, "The most is 5.499 V, a step below"),
    ("CH1", 5, 1.1, None, "The most is 0.999 A, a step below"),
    ("CH3", 5.2, 0.5, None, "The most is 5 V, its limit"),
    # Set at the panel. Amps may lie above theirs, as with any fuse.
    (
        "CH1",
        5,
        0.5,
        ("volts", 3.6),
        "over-voltage shutoff is at 3.6 V, below its 5",
    ),
    ("CH1", 5, 0.5, ("volts", 5), "over-voltage shutoff is at 5 V, too close to"),
    ("CH1", 5, 0.5, ("volts", 5.001), None),
    ("CH1", 5, 0.5, ("amps", 0.2), None),
    ("CH3", 5, 0.5, ("volts", 5), "press Back, select CH3, press OVP"),
    ("CH3", 5, 0.5, ("volts", 5.1), None),
    ("CH3", 5, 0.5, ("volts", 3, False), None),
)


ADAPTER = Adapter(
    family=RigolDP800,
    make_sim=partial(SimRigolDP800, "DP832A"),
    another_model=partial(SimRigolDP800, "DP821"),
    not_supported=partial(SimRigolDP800, "DP831A"),
    bench=BENCH,
    identify="*IDN?",
    connected=("*OPT?", ":SYSTem:POWEron?"),
    comes_back=lambda sim: sim.panel_set_power_on(last=True),
    said_of_that="a trigger input that was set up may turn one on",
    state=":OUTPut? {ch}",
    off=":OUTPut {ch},OFF",
    volts=":SOURce{n}:VOLTage",
    amps=":SOURce{n}:CURRent",
    measure=":MEASure:ALL? {ch}",
    regulation=":OUTPut:CVCC? {ch}",
    errors=":SYSTem:ERRor?",
    local=":SYSTem:LOCal",
    key=SimRigolDP800.panel_output_key,
    load=load,
    cannot_switch="The trigger outputs D0 to D3",
    leave_volts=lambda sim, output, volts: sim.left_volts.update({output: volts}),
    movers=MOVERS,
    pair_only=("CH1's tracking", "CH2's tracking", "On/off sync"),
    spoiled="0,0,0,0,0,DP8-TRIGGE",
    nothing_fitted="0",
    restarts=(
        ("Trigger input D0", hold_line, let_go, True),
        (
            "CH1's delayer",
            start_delayer,
            lambda sim: sim.panel_set_program("CH1", "delayer", False),
            False,
        ),
    ),
    ends_on=lambda sim: sim.panel_set_program(
        "CH1", "delayer", True, [(False, 1)], end="ON"
    ),
    slow=":TIMEr?",
    set=lambda sim, output, volts, amps: sim.panel_set(
        output, volts=str(volts), amps=str(amps)
    ),
    shutoff=shutoff,
    trip=trip,
    on=":OUTPut {ch},ON",
    trips={
        quantity: (
            f":OUTPut:{name}:VALue {{ch}},",
            f":OUTPut:{name} {{ch}},ON",
            f":OUTPut:{name}:QUES? {{ch}}",
            f":OUTPut:{name}:CLEAR {{ch}}",
        )
        for quantity, name in {"volts": "OVP", "amps": "OCP"}.items()
    },
    framing=":INSTrument:NSELect ",
    overload=lambda sim: (
        sim.panel_set_protection("CH1", "OCP", on=True, level="0.1"),
        sim.set_load("CH1", 20),
    ),
    no_load=lambda sim: (
        sim.panel_set_protection("CH1", "OCP", on=False),
        sim.set_load("CH1", None),
    ),
    clears_only_the_label=lambda sim, yes: setattr(sim, "label_only_clear", yes),
    late=(":DELAY?", *(f":TRIGger:IN? D{n}" for n in range(4))),
    not_asked="A trigger input, if it has any, couldn't be read",
    is_remote=lambda sim: sim.remote,
    caps=CAPS,
    sets={
        "volts": [":OUTPut:OVP:VALue CH1,5.5", ":OUTPut:OVP CH1,ON"],
        "amps": [":OUTPut:OCP:VALue CH1,1", ":OUTPut:OCP CH1,ON"],
    },
    loosen=(
        lambda sim: shutoff(sim, "CH1", "amps", on=False),
        ":OUTPut:OCP:VALue CH1,1",
        "shutoff goes from off to 1 A",
    ),
    amps_changed=(
        lambda sim: shutoff(sim, "CH1", "amps", on=False, level=1),
        "over-current shutoff at 1 A, off",
    ),
    gives={"volts": 5.0, "amps": 0.5, "watts": 2.5},
    yes="YES",
    an_error='-113,"Undefined header"',
    over_rating="above CH3's rating, 5 V, so CH3 can't be turned on",
    asked=ASKED,
    rounded={1.2349: "1.234", 4.0009: "4.000"},
    prompts=PROMPTS,
    tighter="stays at 5.3 V, give or take 0.53 V, tighter than your limit",
    at_shutoff=AT_SHUTOFF,
    too_much=(
        ({"volts": 5.6}, "The most is 5.499 V"),
        ({"volts": 5.5}, "The most is 5.499 V"),
        ({"amps": 1.0}, "The most is 0.999 A"),
    ),
    no_amps_cap=(
        {"amps": 2, "supply_amps_cap": True},
        "over-current shutoff at 3.3 A, off",
    ),
    too_low=({"volts": 0.0005}, "The lowest is 0.001 V"),
    raises=(
        {"volts": 12.0, "supply_amps_cap": False},
        ("12", "11"),
        "volts 5.5 V → 12 V, own over-current shutoff asked for → not asked for",
    ),
    raise_any="press Back, select the output, press OVP or OCP",
    stays_off=(
        "An earlier trip may still block it, and switching the supply off and on may"
        " clear that."
    ),
    excused={"an_output_is_on_only_if_it_reads_on": 4},
)


@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path, monkeypatch):
    await run_conformance(
        ADAPTER, tmp_path=tmp_path, monkeypatch=monkeypatch, only=check
    )


@pytest.mark.parametrize(
    "ch3,said,worse",
    [
        ("volts = 5.5, amps = 0.5", "above CH3's rating", {"volts": 5.2}),
        # An unused output that still asks for the supply's own shutoffs.
        (f"volts = 0, amps = 0.1, {CAPS}", "too low", {"amps": 0}),
    ],
)
async def test_a_limit_that_never_fitted_stops_no_other_change(
    tmp_path, monkeypatch, ch3, said, worse
):
    """It can be in the file from before the supply was known. A new one is refused, by
    setup too."""
    limits = {"CH1": "volts = 6, amps = 1", "CH2": "volts = 6, amps = 1", "CH3": ch3}
    adapter = replace(ADAPTER, bench=with_limits(BENCH, limits))
    async with supply_rig(adapter, tmp_path, monkeypatch) as r:
        await r.call("psu_status")
        path = r.app.bench_file.path
        with pytest.raises(ToolError, match=said):
            _check_accepted(RigolDP800(r.driver.unit), r.state.identity)
        # Fits with an option that nobody has read yet.
        low = {"CH3": {"volts": 5, "amps": 0.005, "supply_amps_cap": True}}
        unit = r.driver.unit
        unit = unit.model_copy(update={"limits": unit.limits | low})
        assert RigolDP800(unit).limits_misfit(r.state.identity.row) is None

        async def change(tool, taken=True, **arguments):
            before = path.read_bytes()
            found = await r.call(tool, **arguments)
            assert found.error is not taken, found.text
            assert taken or (said in found.text and path.read_bytes() == before)
            assert r.app.frozen_reason is None
            return found

        await change("psu_limits_lower", limits={"CH1": {"volts": 5}})
        await change("psu_limits_lower", limits={"CH3": {"amps": 0.05}})
        await change("psu_limits_lower", False, limits={"CH3": worse})
        now = {ch: dict(r.driver.policy(ch)) for ch in limits}
        up = now | {"CH1": now["CH1"] | {"volts": 7}}
        shown = (await change("psu_status", after=up)).data["change"]
        given = {"before": now, "after": up, "change": shown}
        await change("psu_limits_raise", **given)


async def test_an_off_that_only_the_partner_takes_is_told_apart(tmp_path, monkeypatch):
    """With on/off sync and only CH1 tracked, CH2 takes no OFF of its own and follows
    CH1's (DP800 UG p. 2-12). If CH1 is off already, nothing turns CH2 off."""
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:
        await r.call("psu_status")
        for first in ("CH1", "CH2"):
            r.on(first)
            r.sim.panel_set_pair(sync=True, track_together=False)
            r.sim.panel_set_track("CH1", True)
            if first == "CH1":
                r.sim.panel_output_key("CH1")
                r.sim.panel_output_key("CH1")  # CH2 comes on with it
            found = await r.call("psu_output_off", channels=["CH2"])
            stuck = first == "CH2"
            assert r.sim.channel("CH2").output is stuck
            assert found.data["outputs"] == {
                "CH1": "off",
                "CH2": "on" if stuck else "off",
                "CH3": "off",
            }
            assert "CH2 didn't read off after the first OFF" in found.text
            assert ("CH2 reads on after this turn-off" in found.text) is stuck
            r.sim.panel_set_track("CH1", False)
            r.sim.panel_set_pair(sync=False)
            await r.stop()


async def test_a_delayer_counts_only_for_the_output_that_stayed_selected(
    tmp_path, monkeypatch
):
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:
        r.sim.panel_set_program("CH2", "delayer", True, [(False, 60)])
        r.sim.panel_select("CH2")

        async def reads(what):
            status = (await r.call("psu_status", full=True)).data
            assert f"CH2's delayer {what}" in status["movers"]
            assert f"CH2's delayer {what}" in (await r.stop()).text

        await reads("is on")
        assert r.sim.selected == "CH2"

        # Somebody selects another one just before Beamfind asks about CH2.
        def press(text):
            chosen = [t for t in r.sent if t.startswith(":INSTrument:NSELect ")]
            if text == ":INSTrument:NSELect 2" and chosen[-2].endswith("1"):
                r.sim.panel_select("CH3")

        r.tap.after = press
        await reads("couldn't be read")
        assert r.sim.selected == "CH2"


@pytest.mark.parametrize(
    ("reply", "fitted"),
    [
        ("0", set()),
        ("0,DP8-TRIGGER,0", {"DP8-TRIGGER"}),
        ("DP8-ACCURACY, 0,0,0,0,0,DP8-LAN\r", {"DP8-ACCURACY", "DP8-LAN"}),
        ("0,TRIGGER", None),
        ("", None),
    ],
)
def test_options_are_known_from_a_list_of_any_length_and_not_from_another_reply(
    reply, fitted
):
    assert fitted_options(reply) == fitted


async def test_only_the_pair_waits_for_what_moves_it(tmp_path, monkeypatch):
    """Tracking and the sync reach CH1 and CH2, and never CH3."""
    fits = replace(ADAPTER, bench=BENCH.replace("volts = 9", "volts = 5"))
    async with supply_rig(fits, tmp_path, monkeypatch) as r:
        for name in ADAPTER.pair_only:
            r.sim.panel_set("CH3", amps="1")
            switch, _ = MOVERS[name]
            switch(r.sim, True)
            for outputs in (["CH3"], ["CH1"], ["CH2"], ["CH3", "CH1"]):
                free = outputs == ["CH3"]
                found = await r.call("psu_configure", channel=outputs[-1], volts=1.0)
                assert found.error is not free, (name, outputs, found.text)
                found = await r.call("psu_preview_output_on", channels=outputs)
                blocked = found.data["blocked"]
                assert blocked is None if free else name in blocked, found.text
            assert not (await r.turn_on("CH3")).error and r.live()["CH3"]
            now = {"volts": r.sim.measured("CH3")[0], "amps": 1.0}
            given = {"expect_before": now, "timer_s": 60.0, "volts": 2.0}
            found = await r.call("psu_set_live", channel="CH3", **given)
            assert not found.error, found.text
            await r.stop()
            switch(r.sim, False)


@pytest.mark.parametrize("recovers_by", ["clear", "reopen", "nothing"])
async def test_a_link_that_is_a_reply_behind_never_gives_anothers_state(
    tmp_path, monkeypatch, recovers_by
):
    """CH2 is on and doesn't take its OFF, and the answer about CH1 comes in place of the
    one about it. A clear, a new connection or nothing puts the link right."""
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:
        r.sim.recovers_by = recovers_by
        truth = {"CH1": "off", "CH2": "on", "CH3": "off"}

        async def stops_tell_the_truth():
            r.on("CH2")
            r.tap.drop = lambda text: text == ":OUTPut CH2,OFF"
            for _ in range(3):
                found = await r.call("bench_safe")
                report = found.data["units"]["psu"]["outputs"]
                assert report in (truth, dict.fromkeys(truth, "unknown")), found.data
                assert report == truth or recovers_by == "nothing"
            r.tap.drop = None
            await r.call("bench_safe")
            assert not any(r.live().values())

        # One reply too many, with nothing lost, so that nothing says so.
        await r.call("psu_status")
        behind = [b"5.00\n"]

        def shifted(text):
            if text == "*IDN?" and recovers_by != "nothing":
                behind.clear()
            if behind and "?" in text:
                return lambda reply: (behind.append(reply), behind.pop(0))[1]

        r.tap.rewrite = shifted
        if recovers_by != "nothing":  # a second try says nothing of the first one's
            r.on("CH2")
            assert "after this turn-off" not in (await r.stop()).text
            assert not (await r.call("psu_status")).error
            behind.append(b"5.00\n")
        await stops_tell_the_truth()
        r.tap.rewrite = None
        await r.stop()

        # A reply that comes after Beamfind has stopped waiting for it.
        await r.call("psu_status")
        r.sim.reply_delay_s = 3.0
        assert (await r.call("psu_status")).error
        r.sim.reply_delay_s = 0.2
        r.clock.sleep(3)
        await stops_tell_the_truth()


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("recovers_by", ["clear", "reopen", "nothing"])
async def test_a_new_service_never_takes_an_old_reply_for_an_outputs_state(
    tmp_path, monkeypatch, recovers_by, killed
):
    """CH2 is on. The answer about CH1, which is off, comes too late for a service that then
    stops or is killed, and the next one may read it as the answer to its own question."""
    async with supply_rig(ADAPTER, tmp_path, monkeypatch) as r:
        r.sim.recovers_by = recovers_by
        await r.call("psu_status")
        r.on("CH2")
        r.sim.reply_delay_s = 3.0
        assert (await r.call("psu_status")).error
        r.sim.reply_delay_s = 0.2
        r.clock.sleep(3)
        if killed:
            r.kill()
    async with supply_rig(ADAPTER, tmp_path, monkeypatch, after=r) as r:
        for tool in ("bench_status", "psu_status", "psu_status"):
            await r.call(tool)
            assert (await r.bench())["outputs"]["CH2"] in (*LIT, "unknown")
            assert (
                live_in(r.state.snapshot, "CH2") != "off"
            )  # what an idle check trusts
        r.sim.recovers_by = "clear"
        await r.stop()
        assert not any(r.live().values())


@pytest.mark.parametrize(
    "model,limits,missing",
    [
        (
            "DP832",
            "CH1, CH2, CH3",
            [
                ("trigger.in.state", {"line": "D0"}, ":TRIGger:IN? D0", "option"),
                ("trigger.out.state", {"line": "D0"}, ":TRIGger:OUT? D0", "option"),
                ("source.voltage", {"n": 1, "volts": 1.234}, None, "steps of 0.01"),
                ("source.current", {"n": 1, "amps": 0.0015}, None, "steps of 0.001"),
                (
                    "output.ovp.state",
                    {"channel": "CH1", "state": False},
                    None,
                    "Only psu_output_on sends :OUTPut:OVP",
                ),
            ],
        ),
        (
            "DP821",
            "CH1, CH2",
            [
                ("output.state", {"channel": "CH3"}, ":OUTPut? CH3", "only CH1 and"),
                ("output.state", {"channel": "CH3", "state": False}, None, "only CH1"),
                ("source.voltage", {"n": 3, "volts": 1.0}, None, "only CH1 and CH2"),
                ("instrument.nselect", {"channel": 3}, None, "only CH1 and CH2"),
                ("source.current", {"n": 2, "amps": 0.001}, None, "steps of 0.01"),
            ],
        ),
        (
            "DP822",
            "CH1, CH2",
            [("source.current", {"n": 1, "amps": 0.001}, None, "steps of 0.01")],
        ),
    ],
)
async def test_what_a_model_lacks_is_never_sent(
    tmp_path, monkeypatch, model, limits, missing
):
    # No multiple of every model's steps, and what only a DP832's shutoff can go down to.
    tables = dict.fromkeys(limits.split(", "), f"volts = 5.005, amps = 0.505, {CAPS}")
    tables["CH2"] = f"volts = 5, amps = 0.005, {CAPS}"
    bench = with_limits(BENCH, tables)
    most = {"DP832": 0.504, "DP821": 0.499, "DP822": 0.49}[model]
    adapter = replace(ADAPTER, bench=bench, make_sim=partial(SimRigolDP800, model))
    async with supply_rig(adapter, tmp_path, monkeypatch) as r:
        full = await r.call("psu_status", full=True)
        assert ("remote sense" in str(full.data["setup"])) is (model != "DP832")
        # A selection that the model can't have isn't put back.
        r.answer(":INSTrument:NSELect?", "3")
        full = await r.call("psu_status", full=True)
        assert not full.error, full.text
        assert (":INSTrument:NSELect 3" in full.sent) is (model == "DP832")
        r.answer(None, None)
        for amps, ok in ((most, True), (most + 0.001, False)):
            found = await r.call("psu_configure", channel="CH1", volts=1, amps=amps)
            assert found.error is not ok, found.text
            assert ok or f"The most is {most} A" in found.text, found.text
        for tool, given in (
            ("configure", {"channel": "CH2", "amps": 0}),
            ("preview_output_on", {"channels": ["CH2"]}),
        ):
            found = await r.call(f"psu_{tool}", **given)
            low = "CH2.amps: 0.005 A is too low for the supply's own shutoff"
            assert (low in found.text) is (model != "DP832"), found.text
        found = await r.call("psu_preview_output_on", channels=["CH1"])
        unsaid = "goes from off to 5 V. How exact that is isn't known."
        assert (unsaid in found.text) is (model == "DP822"), found.text
        authority = Authority(r.people[0][0].token, "test", "none")
        for entry, arguments, query, why in missing:

            def send(ctx, entry=entry, arguments=arguments, query=query):
                (ctx.send if query is None else ctx.query)(entry, arguments)

            mark = len(r.sent)
            with pytest.raises(ToolError, match=why):
                await r.worker.submit(
                    send, label="t", authority=authority, writes=True, deadline_s=9
                )
            if query is not None:
                found = await r.call("command_query", instrument="psu", command=query)
                assert found.error, found.text
            await settle(r.app)
            assert {*r.sent[mark:]} <= {ADAPTER.errors, ADAPTER.local}
        assert r.state.health is Health.OK
