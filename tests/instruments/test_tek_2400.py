"""Tektronix's 2465B through the server, the real transport and a pretend adapter, with the
simulated scope behind it."""

from contextlib import asynccontextmanager
from datetime import date

import pytest
import test_server as srv
from conftest import FakeClock

from beamfind.app import App
from beamfind.config import BenchConfig, UnitConfig
from beamfind.instruments.tek_2400 import _ALWAYS, Tek2400, split_setup
from beamfind.sim.tek_2400 import Signal, Sim2400, _Event
from beamfind.sim.vxi11 import SimAnswerer, SimGateway

pytestmark = pytest.mark.anyio
SERIAL, LINK = "0123456789ABCDEF", "gpib0,4"


@pytest.fixture(name="bench")
def analog_bench(tmp_path):
    @asynccontextmanager
    async def start(change=lambda sim: None):
        unit = UnitConfig(
            name="scope",
            driver=Tek2400.model,
            address="192.0.2.10",
            link=LINK,
            gateway_serial=SERIAL,
            wiring={},
            wiring_date=date(2026, 12, 25),
            unconfirmed=True,
        )
        clock = FakeClock()
        sim = Sim2400(clock.monotonic)
        sim.signals["CH1"] = Signal(999e3, 0.2465, 0.0)
        change(sim)
        says = SimAnswerer({b"*IDN?\n": f"ACME,Adapter,{SERIAL},1.0\n".encode()})
        server = SimGateway(
            {"inst0": says, LINK: sim}, clock=clock.monotonic, sleep=clock.sleep
        )
        app = App(
            BenchConfig(units={"scope": unit}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": server},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        session = srv.new_session()
        async with srv.running(app, session):
            await srv.settle(app)
            async with srv.connected(app, "2026-07-28", session) as client:

                async def call(tool, fails=False, **args):
                    out = await client.call_tool(f"scope_{tool}", args)
                    assert out.is_error is fails, srv.text(out)
                    return srv.text(out) if fails else out.structured_content

                call.client = client
                sim.received.clear()
                yield call, sim, server

    return start


def sets(sim):
    """What was sent that isn't a question."""
    return [m for m in sim.received if "?" not in m]


def settings(sim):
    """The simulated scope's settings, but for the level that it moves by itself."""
    return {k: v for k, v in sim.settings.items() if k != "ATRigger LEVel"}


async def test_status_shows_the_scope_and_changes_nothing(bench):
    def panel(sim):
        sim.settings |= {
            "CH1 COUpling": "FIFty",
            "CH2 VARiable": 6.502,
            "CH2 COUpling": "GND",
            "HMOde": "ALTernate",
            "ATRigger SLOpe": "MINUs",
            "LONGform": "ON",
        }
        sim.sweep_var = 3.0

    async with bench(panel) as (call, sim, _):
        out = await call("status")
        assert (out["model"], out["firmware"]) == (
            "2465B",
            "SYS:FV10 BB:FV02 GPIB:FV04",
        )
        ch = out["channels"]
        assert [(ch[c]["coupling"], ch[c]["impedance"]) for c in ch] == [
            ("dc", "50ohm"),
            ("gnd", "1Mohm"),
            (None, None),
            (None, None),
        ]
        assert [ch[c]["calibrated"] for c in ("CH1", "CH2", "CH3")] == [
            True,
            False,
            None,
        ]
        assert ch["CH2"]["position_div"] == -1.069 and ch["CH1"]["shown"] is True
        assert (
            out["sweeps"]["calibrated"] is False and out["sweeps"]["shown"] == "a_and_b"
        )
        assert out["a_trigger"]["slope"] == "falling" and out["triggered"] is True
        assert out["a_trigger"]["mode"] == "auto_level" and out["counter"] == "off"
        assert out["b_trigger"]["mode"] == "runs after the delay"
        assert not sets(sim)
        # Another way to end a reply, which the user can set in the scope's menu
        sim.line_feeds = True
        assert (await call("status"))["channels"] == ch
        # Another program turned the names off. They come back on, once.
        sim.settings["PATh"] = "OFF"
        out = await call("status")
        assert out["channels"]["CH1"]["impedance"] == "50ohm"
        assert sets(sim) == ["PATh ON"]
        sim.settings["DELTa MODe"] = "VOLts"  # its row has odd characters for symbols
        assert (await call("status"))["readout"] == "A1 0.050 V"


@pytest.mark.parametrize(
    ("mode", "knobs", "value", "unit"),
    [
        ("time", {}, 134.9e-9, "s"),
        ("frequency", {}, 7.41e6, "Hz"),
        ("volts", {}, 1.87, "V"),
        # A knob out of its detent: a ratio, which only the readout shows
        ("time", {"sweep_var": 3.0}, 54.0, "%"),
        ("frequency", {"sweep_var": 3.0}, 194.0, None),
        ("volts", {"CH1 VARiable": 6.502}, 74.9, "%"),
        # An unread knob, and a channel whose cursors nobody has seen
        ("volts", {"CH1 VARiable": "?"}, 1.87, None),
        ("volts", {"VMOde CH1": "OFF", "VMOde CH3": "ON"}, 1.87, None),
        # CH2 alone: its own scale and its own knob
        (
            "volts",
            {"VMOde CH1": "OFF", "VMOde CH2": "ON", "CH2 VOLts": 0.2, "READOut": "OFF"},
            0.749,
            "V",
        ),
        (
            "volts",
            {"VMOde CH1": "OFF", "VMOde CH2": "ON", "CH2 VOLts": 20, "READOut": "OFF"}
            | {"CH2 VARiable": 6.5},
            74.9,
            None,
        ),
        # A slow A sweep, where B can't follow, and B on another step by its knob
        (
            "time",
            {"HORizontal ASEcdiv": 0.2, "HORizontal BSEcdiv": 0.15},
            0.54,
            "s",
        ),
        (
            "frequency",
            {
                "HORizontal ASEcdiv": 0.1,
                "HORizontal BSEcdiv": 0.005,
                "HMOde": "BSWeep",
                "DELTa MODe": "CPERTime",
                "DTIme DELTa": 1.1785,
                "sweep_var": 2.0,
                "READOut": "OFF",
            },
            84.9,
            None,
        ),
        # Between two delays the A sweep counts, whatever is shown.
        (
            "time",
            {"HMOde": "BSWeep", "HORizontal ASEcdiv": 1e-3, "HORizontal BSEcdiv": 1e-4},
            2.699e-3,
            "s",
        ),
        # B alone, and a ratio that looks like its frequency
        (
            "frequency",
            {
                "HORizontal ASEcdiv": 0.1,
                "HORizontal BSEcdiv": 0.05,
                "HMOde": "BSWeep",
                "DELTa MODe": "CPERTime",
                "DTIme DELTa": 0.4303,
                "sweep_var": 1.5,
                "READOut": "OFF",
            },
            31.0,
            None,
        ),
        ("time", {"HORizontal ASEcdiv": 0.1, "HORizontal BSEcdiv": 0.05}, 0.27, "s"),
        # With the readout off nothing says so but the numbers.
        ("time", {"sweep_var": 3.0, "READOut": "OFF"}, 54.0, None),
        ("volts", {"CH1 VARiable": 6.502, "READOut": "OFF"}, 74.9, None),
        # The other knob doesn't matter.
        ("volts", {"sweep_var": 3.0}, 1.87, "V"),
    ],
)
async def test_a_cursor_reading_has_its_unit_only_if_that_is_sure(
    bench, mode, knobs, value, unit
):
    async with bench() as (call, sim, _):
        await call("cursors", mode=mode)
        for name, at in knobs.items():
            if name == "sweep_var":
                sim.sweep_var = at
            else:
                sim.turn(name, at)
        sim.received.clear()
        cursors = (await call("read", what="cursors"))["cursors"]
        reading = cursors["reading"]
        assert reading["value"] == pytest.approx(value, rel=0.002)
        assert (reading["unit"], cursors["mode"]) == (unit, mode)
        whose = "CH1" if mode == "volts" and "VMOde CH1" not in knobs else None
        whose = "CH2" if "VMOde CH2" in knobs else whose
        assert cursors["of"] == whose and not sets(sim)


async def test_cursors_are_placed_or_refused(bench):
    async with bench() as (call, sim, _):
        out = await call("cursors", mode="time", reference_div=9, delta_div=-8)
        assert out["cursors"]["reading"] == {
            "name": "time",
            "value": -400e-9,
            "unit": "s",
            "problem": None,
        }
        assert (out["cursors"]["reference_div"], out["cursors"]["delta_div"]) == (9, -8)
        assert "205" not in str(out)  # never both out of range on the way
        await call("cursors", mode="time", reference_div=0.7, delta_div=-0.75)
        # What was asked for goes out, also near a limit.
        out = await call("cursors", mode="time", reference_div=9.9, delta_div=0.05)
        assert out["cursors"]["reference_div"] == 9.9
        sim.received.clear()
        said = await call(
            "cursors", fails=True, mode="volts", reference_div=3, delta_div=2
        )
        assert "from -4 to 4" in said and not sets(sim)
        # Two delays with a B sweep that waits for its trigger: the scope's number is wrong.
        await call("cursors", mode="time")
        sim.settings |= {"HMOde": "ALTernate", "BTRigger MODe": "TRIGGERAble"}
        for named in ("TIMe", "CTIMe"):  # as it may stay from B alone
            sim.settings["DELTa MODe"] = named
            reading = (await call("read", what="cursors"))["cursors"]["reading"]
            assert reading["value"] is None and "delay" in reading["problem"]
        # With both sweeps shown there are no time cursors.
        sim.received.clear()
        said = await call(
            "cursors", fails=True, mode="time", reference_div=1, delta_div=1
        )
        assert "shows both sweeps" in said and not sets(sim)
        await call("cursors", mode="off")
        assert "no cursors are on" in await call("read", fails=True, what="cursors")


@pytest.mark.parametrize(
    ("what", "values"),
    [
        ("frequency", {"frequency": (999e3, "Hz"), "period": (1.001e-6, "s")}),
        (
            "volts",
            {
                "peak_to_peak": (0.493, "V"),
                "average": (0, "V"),
                "highest": (0.2465, "V"),
                "lowest": (-0.2465, "V"),
            },
        ),
        (
            "width",
            {
                "high": (504.5e-9, "s"),
                "high_part": (50.4, "%"),
                "low": (496.5e-9, "s"),
                "low_part": (49.6, "%"),
            },
        ),
        ("fall", {"fall": (295.3e-9, "s")}),
        ("time", {"time": (500.5e-9, "s")}),
    ],
)
async def test_a_measurement_and_every_setting_back(bench, what, values):
    def panel(sim):
        sim.settings |= {"HORizontal ASEcdiv": 1e-6, "HORizontal BSEcdiv": 0.5e-6}
        sim.settings |= {"CH1 COUpling": "FIFty", "CH1 VOLts": 0.1}
        sim.settings["INTEnsity READOut"] = 254

    async with bench(panel) as (call, sim, _):
        before = settings(sim)
        out = await call("measure", what=what)
        got = {v["name"]: (v["value"], v["unit"]) for v in out["values"]}
        assert got == {k: (pytest.approx(v), u) for k, (v, u) in values.items()}
        assert out["settings_back"] is True and out["channel"] == "CH1"
        assert settings(sim) == before
        assert not any("COU" in m or "ATRigger LEV" in m for m in sets(sim))
        # The setup that was kept is the one from before.
        [kept] = (await call("setup_list"))["setups"]
        sim.turn("CH1 VOLts", 2.0)
        sim.turn("CH1 VARiable", 3.0)
        assert (await call("setup_restore", setup_id=kept["id"]))["left"] == []
        assert settings(sim) == before


async def test_a_measurement_of_the_first_channel_shown(bench):
    """It's a change with a lease, whatever is put back, and none without a channel."""

    def panel(sim):
        sim.signals["CH2"] = Signal(1e3, 1.0, 0.0)
        sim.settings |= {"VMOde CH1": "OFF", "VMOde CH2": "ON"}

    async with bench(panel) as (call, sim, _):
        out = await call("measure", what="frequency", put_back=False)
        assert out["channel"] == "CH2" and out["values"][0]["value"] == 1000
        assert out["settings_back"] is None and sim.settings["CH2 VOLts"] == 1.0
        assert (await call("status"))["saved_setup_id"] is not None
        sim.settings["VMOde CH2"] = "OFF"
        assert "neither is shown" in await call("measure", fails=True, what="volts")


async def test_a_restore_puts_the_sweeps_back_together(bench):
    """A takes B with it, and B alone can only be shown if it's faster than A."""
    async with bench() as (call, sim, _):
        fast = {"a_seconds_per_div": 1e-3, "b_seconds_per_div": 1e-4, "shown": "b"}
        await call("configure", sweeps=fast)
        kept = (await call("setup_snapshot"))["setup"]["id"]
        for change in ({"HORizontal ASEcdiv": 5e-3, "HMOde": "ASWeep"}, {}):
            sim.settings |= change
            sim.sweep_var = 1.5
            out = await call("setup_restore", setup_id=kept)
            assert out["left"] == [] and "204" not in str(out["notes"])
        # A blank value is no value, and nothing is said to be back.
        show = sim._value_of
        sim._value_of = lambda name, s: "" if name == "CH1 POSition" else show(name, s)
        assert "empty setting" in await call("measure", fails=True, what="frequency")
        sim._value_of = show
        whole = sim._settings
        sim._settings = lambda rest: whole(rest).replace(",POS:-0.16", "")
        out = await call("measure", what="frequency")
        assert (
            out["settings_back"] is False
            and out["left"][0]["setting"] == "CH1 POSition"
        )
        # The same for one that's gone afterwards
        sim.received.clear()
        sim._settings = lambda rest: (
            whole(rest).replace(",POS:-0.16", "") if sets(sim) else whole(rest)
        )
        sim.settings["CH1 POSition"] = -0.16
        [left] = (await call("measure", what="frequency"))["left"]
        assert (left["setting"], left["now"]) == ("CH1 POSition", "not there")
        # One without a command, and one that's neither on nor off
        sim.received.clear()
        sim._settings = lambda rest: (
            whole(rest)
            if sets(sim)
            else whole(rest).replace(",UNIT:VOL", "").replace("MAG:OFF", "MAG:?")
        )
        left = (await call("measure", what="frequency"))["left"]
        assert {e["setting"] for e in left} == {"HORizontal MAGnify", "MSETup UNITs"}


async def test_a_number_that_stands_for_a_failure_is_no_value(bench):
    """Also beside a real one, which the scope gives without an event."""
    async with bench(lambda sim: sim.signals.update(CH1=None)) as (call, sim, _):
        before = settings(sim)
        values = (await call("measure", what="volts", slow=True))["values"]
        assert [v["value"] for v in values] == [None, 600e-6, None, None]
        assert "too small" in values[0]["problem"] and values[1]["problem"] is None
        assert settings(sim) == before
        sim._time_reading = lambda rest: "1.0E+99"
        reading = (await call("cursors", mode="time"))["cursors"]["reading"]
        assert reading["value"] is None and reading["problem"]
        sim.settings["CTT"] = "COUNt"
        sim.counted = 7.0  # from before anybody read it, so nobody knows of what
        said = await call("read", fails=True, what="counter")
        assert "no reading within 10 s" in said and sim.counted is None
        sim.counted = 1e98
        counter = (await call("read", what="counter"))["counter"]
        assert counter["value"] is None and "A trigger" in counter["problem"]
        assert "no reading within 10 s" in await call(
            "read", fails=True, what="counter"
        )
        sim.counted = 1234.5
        counter = (await call("read", what="counter"))["counter"]
        assert (counter["value"], counter["unit"]) == (1234.0, "Hz")


async def test_what_a_measurement_leaves_is_named(bench):
    """What the scope doesn't take back, also if the measurement itself failed."""
    async with bench() as (call, sim, _):
        set_ = sim._set

        def stubborn(name, setting, text):
            if name != "CH1 POSition":
                set_(name, setting, text)

        sim._set = stubborn
        out = await call("measure", what="frequency")
        assert out["settings_back"] is False
        assert out["left"] == [
            {"setting": "CH1 POSition", "was": "-0.16", "now": "0.003"}
        ]
        # Somebody turns a knob until it's over. The note's setup is the one from before.
        sim._set = set_
        sim.turn("CH1 POSition", 1.0)
        before, value = settings(sim), sim._value
        sim._value = lambda rest: setattr(sim, "touched", True) or value(rest)
        out = await call("measure", what="frequency")
        assert out["settings_back"] is False and len(out["left"]) == 6
        assert "201" in str(out["notes"]) and settings(sim) != before
        kept = str(out["notes"]).split("are in setup ")[1].split(".")[0]
        sim.touched, sim._value, sim._set = False, value, stubborn
        await call("setup_restore", setup_id=kept)
        skipped = {"INTEnsity READOut": 0, "CH1 POSition": 0}
        assert settings(sim) | skipped == before | skipped
        # A measurement that the scope refuses after it has moved something
        value = sim._value

        def refuse(rest):
            value(rest)
            raise _Event(204)

        sim._value = refuse
        sim.settings["CH1 POSition"] = -0.16
        said = await call("measure", fails=True, what="frequency")
        assert "204" in said and "CH1 POSition (0.003, was -0.16)" in said
        assert "scope_setup_restore with that id" in said
        sim._value, sim._set = value, set_
        # The scope can read a little past what it takes.
        sim.settings |= {"CH1 POSition": -12.0, "HORizontal POSition": 5.4612}
        left = (await call("measure", what="frequency"))["left"]
        assert {e["setting"] for e in left} == {"CH1 POSition", "HORizontal POSition"}


async def test_a_lost_measurement_says_where_the_settings_are(bench):
    async with bench() as (call, sim, server):
        before = settings(sim)
        # It takes longer than anybody waits. The adapter can't let go of the bus so soon.
        server.late_s[LINK] = 41
        answer = sim._value
        sim._value = lambda rest: answer(rest) and setattr(sim, "_takes", 500) or "1"
        said = await call("measure", fails=True, what="frequency")
        assert (
            "didn't finish in time" in said
            and "scope_setup_restore with that id puts them back" in said
        )
        assert settings(sim) != before
        sim._value, sim._ready_at, sim._deaf_until = answer, 0, 0
        kept = said.split("are in setup ")[1].split(".")[0]
        whole = sim._settings
        sim._settings = lambda rest: whole(rest).replace("READO:106.0,", "")
        assert (await call("setup_restore", setup_id=kept))["left"] == []
        assert sim.settings["INTEnsity READOut"] == 106  # it's the user's now
        skipped = {"INTEnsity READOut", "INTEnsity SWEep"}
        assert {k: v for k, v in settings(sim).items() if k not in skipped} == {
            k: v for k, v in before.items() if k not in skipped
        }


async def test_configure_says_what_the_scope_made_of_it(bench):
    async with bench() as (call, sim, _):
        out = await call(
            "configure",
            channels={
                "CH1": {"volts_per_div": 0.00201, "position_div": 1, "coupling": "ac"},
                "CH4": {"shown": True, "position_div": 4},
            },
            sweeps={"a_seconds_per_div": 1e-3, "b_seconds_per_div": 1e-4, "shown": "b"},
            a_trigger={
                "mode": "normal",
                "source": "CH4",
                "slope": "falling",
                "level": 0.2,
                "coupling": "hf_reject",
                "holdoff": 2.5,
            },
            bandwidth_limited=True,
        )
        accepted = {s["setting"]: s["accepted"] for s in out["settings"]}
        assert accepted == {
            "CH1.volts_per_div": 0.005,
            "CH1.position_div": 0.999,
            "CH1.coupling": "ac",
            "CH4.shown": True,
            "CH4.position_div": 3.999,
            "bandwidth_limited": True,
            "sweeps.a_seconds_per_div": 1e-3,
            "sweeps.b_seconds_per_div": 1e-4,
            "sweeps.shown": "b",
            "a_trigger.mode": "normal",
            "a_trigger.source": "CH4",
            "a_trigger.slope": "falling",
            "a_trigger.level": 0.2,
            "a_trigger.coupling": "hf_reject",
            "a_trigger.holdoff": 2.5,
        }
        assert sim.settings["ATRigger COUpling"] == "HFRej"
        [kept] = (await call("setup_list"))["setups"]
        assert kept["reason"] == "before the first change"
        sim.received.clear()
        for wrong in (
            {"channels": {"CH3": {"position_div": 5}}},
            {"channels": {"CH3": {"coupling": "dc"}}},
            {"sweeps": {"b_seconds_per_div": 1}},
        ):
            assert "nothing was sent" in await call("configure", fails=True, **wrong)
        assert not sim.received
        least = {"CH1": {"volts_per_div": 0.001}, "CH2": {"shown": True}}
        assert "minimum" in await call("configure", fails=True, channels=least)
        assert not sets(sim)


async def test_only_impedance_switches_the_50_ohms(bench):
    """On only for a voltage that they take, and off by a restore, which never sends them on.
    A coupling alone leaves them, and a direct command names the tool."""
    async with bench() as (call, sim, _):

        async def ch1(fails=False, **change):
            return await call("configure", fails=fails, channels={"CH1": change})

        at_dc = (await call("setup_snapshot"))["setup"]["id"]
        sim.received.clear()
        for wrong, why in (
            ({"impedance": "50ohm"}, "needs max_v"),
            ({"impedance": "50ohm", "max_v": 5.1}, "5 V rms"),
            ({"impedance": "50ohm", "max_v": True}, "valid number"),
            ({"impedance": "50ohm", "max_v": 1, "coupling": "ac"}, "always DC"),
            ({"max_v": 1}, "goes with impedance"),
        ):
            assert why in await ch1(fails=True, **wrong)
        assert not sim.received
        out = await ch1(impedance="50ohm", max_v=5, coupling="dc")
        assert [s["accepted"] for s in out["settings"]] == ["dc", "50ohm"]
        sim.turn("HORizontal TRACEsep", 0.0004)  # a hair past what it takes
        at_50 = (await call("setup_snapshot"))["setup"]["id"]
        sim.received.clear()
        assert "1Mohm" in await ch1(fails=True, coupling="gnd", position_div=1)
        assert not sets(sim)
        [kept] = (await ch1(coupling="dc"))["settings"]
        assert kept["accepted"] == "dc" and not sets(sim)
        out = await call("setup_restore", setup_id=at_dc)
        assert out["left"] == [] and sim.settings["CH1 COUpling"] == "DC"
        assert "lost that termination" in str(out["notes"])
        sim.turn("HORizontal TRACEsep", -2.0)
        sim.turn("DTIme REFerence", 1.0)
        sim.received.clear()
        out = await call("setup_restore", setup_id=at_50)
        assert {"setting": "CH1 COUpling", "was": "FIF", "now": "DC"} in out["left"]
        assert not any("COU" in m for m in sets(sim)) and "lost" not in str(out)
        assert sim.settings["HORizontal TRACEsep"] == 0
        assert sim.settings["DTIme DELTa"] == 2.6993
        for place, asked, now in (("FIFty", {}, "DC"), ("AC", {}, "AC")):
            sim.turn("CH1 COUpling", place)
            await ch1(impedance="1Mohm", **asked)
            assert sim.settings["CH1 COUpling"] == now
        for place in ("FIFty", "DC"):
            direct = {"instrument": "scope", "command": f"CH1 COUpling:{place}"}
            said = srv.text(await call.client.call_tool("command_set", direct))
            assert (
                "use scope_configure" in said and sim.settings["CH1 COUpling"] == "AC"
            )


async def test_the_counter_goes_on_and_off_and_comes_back(bench):
    """Also what it counts, and the B trigger's mode, which it sets."""
    was = {
        "CTT": "DBEvents",
        "COUNt MODe": "PERiod",
        "COUNt EVEnt": "WREcognizer",
        "BTRigger MODe": "TRIGGERAble",
    }
    async with bench(lambda sim: sim.settings.update(was)) as (call, sim, _):
        assert (await call("status"))["counter"] == "DBE"
        kept = (await call("setup_snapshot"))["setup"]["id"]
        for name in ("total", "frequency", "off"):
            [out] = (await call("configure", counter=name))["settings"]
            assert out == {"setting": "counter", "requested": name, "accepted": name}
            assert (await call("status"))["counter"] == name
            assert sim.settings["COUNt EVEnt"] == "ATRigger"
        out = await call("setup_restore", setup_id=kept)
        assert out["left"] == [] and "termination" not in str(out)
        assert {k: sim.settings[k] for k in was} == was
        sim.settings["CTT"] = "COUNt"
        assert (await call("status"))["counter"] == "period of the word recognizer"
        # A reading that waits has no name. One from before a change is never used.
        kept = (await call("setup_snapshot"))["setup"]["id"]
        for change in (
            call("configure", counter="frequency"),
            call("setup_restore", setup_id=kept),
        ):
            await change
            sim.counted = 7.0
            await call("read", fails=True, what="counter")
            sim.counted = 2.0
            name = (await call("read", what="counter"))["counter"]["name"]
            assert name == (await call("status"))["counter"]

        # Nor one from between two changes, by a command of its own too
        async def direct(command):
            args = {"instrument": "scope", "command": command}
            assert not (await call.client.call_tool("command_set", args)).is_error

        for name in ("frequency", "period", "frequency", "PERiod", "FREquency"):
            if name.islower():
                await call("configure", counter=name)
            else:
                await direct(f"COUNt MODe:{name}")
            assert sim.settings["COUNt MODe"].lower() == name.lower()
            if name.lower() == "period":
                sim.counted = 7.0
            else:
                await call("read", fails=True, what="counter")
        sim.counted = 2.0
        await direct("CH2 VOLts:0.1")  # which has nothing to do with it
        assert (await call("read", what="counter"))["counter"]["value"] == 2
        # Without that option nothing else of the call goes out.
        show = sim._show
        sim._show = lambda head, only: show(head if head != "CTT" else "?", only)
        sim.received.clear()
        both = {"counter": "off", "channels": {"CH1": {"shown": False}}}
        await call("configure", fails=True, **both)
        assert not sets(sim)


async def test_direct_commands(bench):
    """A question that the scope refuses gets one odd byte, which is no answer."""
    async with bench() as (call, _, _):

        async def direct(tool, command):
            args = {"instrument": "scope", "command": command}
            return await call.client.call_tool(tool, args)

        out = await direct("command_set", "CH2 VOLts:0.1")
        shown = srv.text(out)
        assert not out.is_error and "VOL:500.0E-3" in shown and "VOL:100.0E-3" in shown
        assert "MOD:OFF" in srv.text(await direct("command_query", "DELTa?"))
        out = await direct("command_query", "TDELta?")
        assert out.is_error and "204" in srv.text(out) and "\xff" not in srv.text(out)
        assert "MOD:OFF" in srv.text(await direct("command_query", "DELTa? MODe"))
        out = await direct("command_set", "CH3 POSition:9")
        assert out.is_error and "-4 to 4" in srv.text(out)


async def test_the_real_scopes_setup_is_read(bench):
    """As a 2465B gave it on 2026-12-25, also what the simulated one doesn't model."""
    text = (
        "ATR BEN:OFF,COU:DC,HOL:0.0,MOD:AUTOL,SLO:PLU,SOU:CH1,LEV:-17.55;BTR MOD:RUN,"
        "DSL:PLU,DLEV:0.0,COU:DC,SLO:PLU,SOU:CH1,LEV:-0.1;CH1 VOL:1.0,VAR:0.0,POS:-11"
        ".0,COU:DC;CH2 VOL:500.0E-3,VAR:0.0,POS:-1.069,COU:DC,INV:OFF;CH3 VOL:500.0E-"
        "3,POS:-2.003;CH4 VOL:500.0E-3,POS:-3.0;DELT TRACK:OFF;HMO ASW;DELA -0.05;DTI"
        " REF:4.014,DELT:2.6993;DVO REF:-1.873,DELT:3.7474;HOR ASE:50.0E-9,BSE:50.0E-"
        "9,MAG:OFF,POS:-0.881,TRACE:0.0;HMO ASW;DELT MOD:OFF,TRACK:OFF;INTE READO:0.0"
        ",SWE:0.0;LOC LLO;MSET AUTOS:AUTOS,MINF:HZ50,UNIT:VOL,STA:CH1P:0.0,STOP:CH1N:"
        "0.0;OPC OFF;PAT ON;PID ON;READO ON;RQS OFF;SWRQS OFF;VMO CH1:ON,CH2:OFF,CH3:"
        "OFF,CH4:OFF,ADD:OFF,BWL:OFF,INV:OFF,CHO:OFF;WARN ON;CTT OFF;COUN MOD:FRE,EVE"
        ":ATR;DBE SWE:ASW,STA:ATR,EVE:BTR,COUN:7;LTR ASW:AAN;RES R10P;CTT OFF;WRE RAD"
        ":BIN,CLO:UPC,WOR:#Y0 00000000 00000000;"
    )
    found = split_setup(text)
    assert not _ALWAYS - found.keys()
    assert found["ATRigger LEVel"] == "-17.55" and found["CH3 VOLts"] == "500.0E-3"
    assert found["MSETup STArt"] == "CH1P:0.0" and found["WARNing"] == "ON"
    assert (
        found["WREcognizer WORd"] == "#Y0 00000000 00000000" and found["HMOde"] == "ASW"
    )
