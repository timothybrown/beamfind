"""The scopes with a generator inside, which Beamfind reads and switches off, over their
simulated scopes, through the server. ``sim.live`` is which outputs give a signal, whatever
the scope says of them."""

import asyncio
import contextvars
import errno
import time
from functools import partial
from unittest.mock import Mock

import pytest
from scope_bench import scope_bench, scope_unit
from test_server import wait_for

from beamfind.instruments.keysight_infiniivision import KeysightInfiniiVisionS
from beamfind.instruments.rigol_dho800 import RigolDHO800S
from beamfind.instruments.rigol_ds1000z import RigolDS1000ZS
from beamfind.instruments.rigol_mho900 import RigolMHO900S
from beamfind.instruments.rigol_mso5000 import RigolMSO5000S
from beamfind.scope.events import EventScope
from beamfind.scope.with_generator import GAVE_WAY
from beamfind.sim._scope_records import Signal
from beamfind.sim.keysight_infiniivision import Answers as KeysightAnswers
from beamfind.sim.keysight_infiniivision import SimInfiniiVision
from beamfind.sim.rigol_dho800 import Answers as DHOAnswers
from beamfind.sim.rigol_dho800 import SimRigolDHO800
from beamfind.sim.rigol_ds1000z import Answers, SimRigolDS1000Z
from beamfind.sim.rigol_mho900 import Answers as MHOAnswers
from beamfind.sim.rigol_mho900 import SimRigolMHO900
from beamfind.sim.rigol_mso5000 import Answers as MSOAnswers
from beamfind.sim.rigol_mso5000 import SimRigolMSO5000

pytestmark = pytest.mark.anyio
STEP = Signal("step", 2.0, 0.0, at=1e9, noise=2)  # it never comes
OFF = "scope_gen_output_off"
KEYSIGHT = partial(SimInfiniiVision, serial="1234567", generator=True)
FAMILIES = {
    "ds1000z": (RigolDS1000ZS, SimRigolDS1000Z, Answers),
    "dho800": (RigolDHO800S, SimRigolDHO800, DHOAnswers),
    "mho900": (RigolMHO900S, SimRigolMHO900, MHOAnswers),
    "mso5000": (RigolMSO5000S, SimRigolMSO5000, MSOAnswers),
    "infiniivision": (KeysightInfiniiVisionS, KEYSIGHT, KeysightAnswers),
}


@pytest.fixture(name="bench", params=FAMILIES)
def scope_with_generator(request, tmp_path, unit_config, monkeypatch):
    """Its generator is on, as somebody set it at the panel."""
    family, make_sim, answers = FAMILIES[request.param]

    def make(clock):
        model = family.models[1].idn_model
        sim = make_sim(model, clock=clock, answers=answers(recovers_by="reopen"))
        sim.put("CHAN1", STEP)
        sim.panel_generator(1)
        return sim

    unit = scope_unit(unit_config, family)
    return lambda: scope_bench(tmp_path, unit, family, make, monkeypatch)


def stop_when(app, call, asks, tool=OFF):
    """Ask for a stop from the scope's own thread, as soon as ``asks()`` says so, and hold
    that thread until the stop waits. What the stop gives."""
    loop, worker, stops, asked = (
        asyncio.get_running_loop(),
        app.workers[tool.split("_")[0]],
        [],
        [],
    )
    ours = contextvars.copy_context()  # the session is in it

    def look():
        if not asked and asks():
            asked.append(True)
            ask = lambda: stops.append(asyncio.ensure_future(call(tool)))
            loop.call_soon_threadsafe(ask, context=ours)
            end = time.monotonic() + 5
            while not worker._turn_off_waiting() and time.monotonic() < end:
                time.sleep(0.001)

    async def result():
        await wait_for(lambda: stops)
        return await stops[0]

    return look, result


@pytest.mark.parametrize(
    "during,most_s",
    [
        ("a trigger's wait", 0.5),
        ("a slow recording", 0.5),
        ("an arm", 0.5),
        ("a fetch", 0.5),
        ("lost points", 6),
        ("a lost picture", 11),
        ("a stuck message", 11),
    ],
)
async def test_a_stop_doesnt_wait_for_the_scopes_own_calls(bench, during, most_s):
    """Nor for longer than one answer that's under way and never comes."""
    tool, args, lost = {
        "a trigger's wait": ("capture", {"timeout_s": 60}, None),
        "a slow recording": ("capture", {}, None),
        "an arm": ("arm", {}, None),
        "a fetch": ("fetch", {"timeout_s": 60}, None),
        "lost points": ("capture", {"record": "on_screen"}, ":WAVeform:DATA?"),
        "a lost picture": ("screenshot", {}, ":DISPlay:DATA?"),
        "a stuck message": ("capture", {}, "nothing"),
    }[during]
    async with bench() as (call, sim, tap, app, clock):
        driver = app.drivers["scope"]
        slow = during == "a slow recording"
        if slow and driver.rolls_by_itself:
            sim.panel_set(roll=False)
        # One that shows when it's ready is armed too soon to be stopped in it.
        slow |= during == "an arm" and isinstance(driver, EventScope)
        await call(
            "scope_configure", timebase={"seconds_per_div": 1.0 if slow else 1e-3}
        )
        if during == "a fetch":
            await call("scope_arm")
        began, asked, off = clock.now, [], []

        def due():
            # The one that waits for its trigger has forced a recording before.
            wait = {"a trigger's wait": 15, "a slow recording": 2}.get(during, 0.3)
            if lost is None and clock.now - began < wait:
                return False
            # A wait in one piece would be over before anybody could look.
            asked.append(clock.now if lost else began + wait)
            return True

        look, stopped = stop_when(app, call, due)
        if during == "a stuck message":  # the scope doesn't take it at all
            sim.bulk_out_fault = lambda: None if asked else look() or errno.ETIMEDOUT
        plain = driver._sleep
        if lost is None:
            driver._sleep = lambda seconds: (plain(seconds), look())
        tap.drop = lambda text: (
            lost is not None and text.startswith(lost) and not look()
        )
        tap.before = lambda text: (
            off.append(clock.now) if text.endswith("OFF") else None
        )
        said = await call(f"scope_{tool}", fails=True, **args)
        tap.drop = lambda text: False
        out = await stopped()
        assert set(out["outputs"].values()) == {"off"} and not sim.live
        assert off[0] - asked[0] < most_s
        assert (GAVE_WAY in said) is (lost is None), said


async def test_after_a_lost_answer_only_a_stop_goes_on(bench):
    async with bench() as (call, sim, tap, app, _):
        tap.drop = lambda text: True
        assert "scope" in await call("scope_status", fails=True)
        [unit] = (await call("bench_status"))["units"]
        assert set(unit["outputs"].values()) == {"unknown"}
        failed = await call("bench_safe")  # it still doesn't answer
        assert not failed["all_off"] and sim.live
        assert set(failed["units"]["scope"]["outputs"].values()) == {"unknown"}
        assert "power switch" in str(failed)
        tap.drop = lambda text: False
        connection = app.workers["scope"].state.generation
        refused = await call("scope_configure", fails=True, run=True)
        assert "Once each output reads off" in refused
        out = await call(OFF)
        assert set(out["outputs"].values()) == {"off"} and not sim.live
        assert app.workers["scope"].state.generation > connection
        await call("scope_configure", run=True)


@pytest.mark.parametrize("late_s", [2.2, 6.0])
async def test_an_answer_that_comes_too_late_doesnt_hold_up_the_stop(bench, late_s):
    """It's still in the scope as the stop asks who's there on a new connection. On a DS1000Z
    a clear drops it, the last resort. A DHO is never cleared, but asked again and
    again. Its answers may be one behind after that, so it can say unknown."""
    async with bench() as (call, sim, _, app, _):
        dho = app.drivers["scope"].never_cleared
        sim.answers.recovers_by = "clear"
        sim.reply_delay_s = late_s
        await call("scope_status", fails=True)
        sim.reply_delay_s = 0.001
        out = await call("bench_safe")
        assert not sim.live, out
        assert out["all_off"] or (dho and "unknown" in str(out["units"]["scope"]))
        assert ("clear" in {event.kind for event in sim.log}) is not dho


async def test_a_call_that_gives_way_before_it_wrote_leaves_an_arm(bench):
    async with bench() as (call, sim, tap, app, _):
        await call("scope_configure", trigger={"mode": "normal"})
        await call("scope_arm")
        stop, stopped = stop_when(app, call, lambda: True)
        # The last answer before the call's first write.
        tap.before = lambda text: stop() if text.startswith(":SYSTem:LOCK") else None
        assert GAVE_WAY in await call("scope_configure", fails=True, run=False)
        assert set((await stopped())["outputs"].values()) == {"off"}
        assert ":STOP" not in tap.received[-12:]
        tap.before = lambda text: None
        sim.put("CHAN1", Signal("sine", 2.5, -1.0, hz=330, noise=2))
        assert (await call("scope_fetch"))["recording"] == "new"


async def test_old_errors_are_left_if_a_stop_waits(bench):
    async with bench() as (call, sim, tap, app, clock):
        sim.errors[:], sim.reply_delay_s = [-222] * 20, 0.2
        stop, stopped = stop_when(app, call, lambda: True)
        began = []

        def first(text):
            if text == ":SYSTem:ERRor?" and not began:
                began.append(clock.now)
                stop()

        tap.before = first
        assert GAVE_WAY in await call("scope_status", fails=True)
        assert set((await stopped())["outputs"].values()) == {"off"}
        assert clock.now - began[0] < 2 and sim.errors
        assert "*OPT?" not in tap.received  # which waits for an answer, too


async def test_a_direct_question_gives_way_to_a_stop(bench):
    """What Beamfind asks before it, too: here how the trigger is set."""
    asks = {"instrument": "scope", "command": ":TRIGger:HOLDoff?"}
    async with bench() as (call, sim, tap, app, _):
        if isinstance(app.drivers["scope"], EventScope):
            asks["command"] = ":TRIGger:EDGE:SLOPe?"
        await call("scope_status")
        tap.received.clear()
        await call("command_query", **asks)
        # It asks the same before that.
        *_, before = (n for n, m in enumerate(tap.received) if m == asks["command"])
        for nth in (1, before):  # its first question, and the last before that one
            sim.panel_generator(1)
            tap.received.clear()
            stop, stopped = stop_when(app, call, lambda: True)
            tap.before = lambda _, nth=nth, stop=stop: (
                stop() if len(tap.received) == nth else None
            )
            assert GAVE_WAY in await call("command_query", fails=True, **asks)
            assert set((await stopped())["outputs"].values()) == {"off"}
            assert tap.received[nth].endswith("OFF"), tap.received


async def test_a_stop_goes_past_a_takeover(bench, tmp_path):
    """Its lease file can't be read, so the scope counts as the user's."""
    (tmp_path / "leases.json").write_text("{")
    async with bench() as (call, sim, _, _, _):
        assert "bench_reclaim" in await call("scope_configure", fails=True, run=True)
        out = await call(OFF, channels=["gen1"])
        assert out["outputs"]["GEN1"] == "off" and not sim.live
        assert out["cannot_switch"]


async def test_the_scopes_own_calls_leave_the_outputs_readings(bench, monkeypatch):
    async with bench() as (call, _, tap, app, _):
        assert all(m == "*IDN?" or m.endswith("?") for m in tap.received)
        # Who it is, and two switches, or for each of two outputs its own and a Bode plot's.
        both = isinstance(app.drivers["scope"], RigolMSO5000S | RigolMHO900S)
        one = isinstance(app.drivers["scope"], KeysightInfiniiVisionS)
        assert len(tap.received) == (5 if both else 2 if one else 3)
        marked = Mock()  # it would hold up the first stop after a crash
        monkeypatch.setattr(app.journal, "busy", marked)
        status = await call("scope_status")
        assert "GEN1 is on" in status["outputs"][0]
        await call("scope_configure", run=True, trigger={"mode": "auto"})
        await call("scope_capture", record="on_screen")
        marked.assert_not_called()
        [unit] = (await call("bench_status"))["units"]
        assert unit["outputs"]["GEN1"] == "last_read_on" and unit["found_on"] == [
            "GEN1"
        ]
        assert not {"CH1", "CH2"} & unit["outputs"].keys()
        assert unit["snapshot"]["scope"]["enabled_channels"]["CH1"]
        # It stopped the scope since, so what it did before isn't shown.
        await call("scope_configure", run=True, trigger={"mode": "normal"})
        await call("scope_capture", fails=True, timeout_s=1)
        [unit] = (await call("bench_status"))["units"]
        assert unit["snapshot"].get("scope", {}).get("running") is not True
        # A direct command can't turn it on.
        for text in (
            ":OUTPut1 ON",
            ":SOURce:OUTPut:STATe ON",
            ":BODeplot:RUNStop ON",
            ":WGEN:OUTPut ON",
        ):
            await call("command_set", fails=True, instrument="scope", command=text)
        assert not [m for m in tap.received if m.endswith("ON") and "GEN" in m]


@pytest.mark.parametrize(
    "bench,odd,on,sweeps,reads",
    [
        ("ds1000z", {}, (2,), False, {"GEN1": "off", "GEN2": "on"}),
        ("ds1000z", {"output": "OF"}, (), False, dict.fromkeys(("GEN1", "GEN2"), "unknown")),
        ("dho800", {}, (), False, {"GEN1": "off"}),
        ("dho800", {}, (), True, {"GEN1": "on"}),
        ("dho800", {"bode": ""}, (), True, {"GEN1": "unknown"}),
        ("dho800", {"output": "2"}, (), False, {"GEN1": "unknown"}),
        ("dho800", {"bode": ""}, (1,), False, {"GEN1": "on"}),
        ("mho900", {}, (2,), True, {"GEN1": "on", "GEN2": "on"}),
        ("mso5000", {}, (2,), False, {"GEN1": "off", "GEN2": "on"}),
        ("mso5000", {}, (2,), True, {"GEN1": "on", "GEN2": "on"}),
        ("infiniivision", {}, (1,), False, {"GEN1": "on"}),
        ("infiniivision", {"output": "2"}, (), False, {"GEN1": "unknown"}),
        ("mso5000", {"bode": ""}, (), True, dict.fromkeys(("GEN1", "GEN2"), "unknown")),
    ],
    indirect=["bench"],
)  # fmt: skip
async def test_off_is_only_what_was_read_off(bench, odd, on, sweeps, reads):
    """On the DHO that's both switches: a Bode plot sweeps the generator as well."""
    async with bench() as (call, sim, _, _, _):
        sim.panel_generator(*on)
        if sweeps:
            sim.panel_bode(True)
        sim.odd = odd
        status = await call("scope_status")
        [unit] = (await call("bench_status"))["units"]
        shown = {n: s.removeprefix("last_read_") for n, s in unit["outputs"].items()}
        assert shown == reads
        assert all(
            f"{n} is {live}" in status["outputs"][0] for n, live in reads.items()
        )
        out = await call("bench_safe")
        fixed = out["units"]["scope"]["cannot_switch"]
        assert fixed and fixed == status["outputs"][1:]
        assert out["all_off"] is (not odd) and not sim.live
        assert "unknown" in str(out["units"]) or not odd


@pytest.mark.parametrize("bench", ["mso5000"], indirect=True)
async def test_a_stop_of_one_output_ends_a_bode_plot_first(bench):
    """The plot's end puts both outputs back to what they were."""
    async with bench() as (call, sim, tap, _, _):
        sim.panel_generator(2)
        sim.panel_bode(True)
        out = await call(OFF, channels=["gen2"])
        assert out["outputs"]["GEN2"] == "off" and not sim.live
        sent = [text for text in tap.received if text.endswith("OFF")]
        assert sent == [":BODeplot:ENABle OFF", ":SOURce2:OUTPut:STATe OFF"]


@pytest.mark.parametrize("bench", ["dho800"], indirect=True)
async def test_a_bode_plot_that_ends_meanwhile_isnt_read_as_off(bench):
    """Its end puts the output on again, which read off while the plot ran."""
    async with bench() as (call, sim, tap, _, _):
        sim.panel_bode(True)
        ended = []

        def end(text):
            if text in (":BODeplot:RUNStop?", ":SOURce:OUTPut:STATe?") and not ended:
                ended.append(sim.panel_bode(False))

        tap.after = end
        assert "GEN1 is on" in (await call("scope_status"))["outputs"][0] and sim.live
