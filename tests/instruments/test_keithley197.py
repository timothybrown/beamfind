"""Keithley's 197 and 175, and what the 195A shares with them, behind a network adapter, through the real service, the real VXI-11
transport and a pretend adapter in memory."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.instruments.keithley195 import Keithley195
from beamfind.instruments.keithley197 import Keithley197
from beamfind.sim.keithley_x import (
    ACV,
    DCA,
    DCV,
    OHM,
    SimKeithley195,
    SimKeithley197,
    sim_adapter,
)
from beamfind.workers import Health
from tests import test_adapter_asks as asks
from tests.conftest import INTERNAL, FakeClock, sim_assumptions
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text
from tests.test_setup_tools import edit, edited, served

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,20", "0123456789ABCDEF"
ENTRY = f"""
[units.dmm]
driver = "{{driver}}"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
{{line}}
wiring_date = 2026-12-27
wiring = {{{{ input = "a 1.5 V cell" }}}}
"""


@asynccontextmanager
async def bench(tmp_path, model="197"):
    """The service with the meter alone in its bench file, and a client."""
    driver, sim = Keithley197, SimKeithley197
    if model.startswith("195"):
        driver, sim = Keithley195, SimKeithley195
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    line = "" if model == "197" else "unconfirmed = true"  # which is confirmed
    meter = server.devices[LINK] = sim(model, clock=clock.monotonic)
    app = daemon.build_app(
        write_bench(tmp_path, ENTRY.format(driver=driver.model, line=line)),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"dmm": server},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, /, **arguments):
            result = await client.call_tool(f"dmm_{name}", arguments)
            await settle(app)
            return result

        state = app.workers["dmm"].state
        yield SimpleNamespace(
            app=app, state=state, server=server, meter=meter, clock=clock, call=call
        )


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("NDCV+1.23456E+2", ("dc_volts", 123.456, "V")),
        ("T1 NDCV+1.23456E+2", ("dc_volts", 123.456, "V")),  # another program's trigger
        ("NACV-0.50000E-1", ("ac_volts", -0.05, "V")),
        ("NOHM+1.50000E+3", ("ohms", 1500, "ohm")),
        ("NDCA+0.12300E-1", ("dc_current", 0.0123, "A")),
        ("NACA+1.00000E-3", ("ac_current", 0.001, "A")),
        ("NDCD-0.52000E+1", ("dc_volts", -5.2, "dB")),
        ("NACD+1.00000E+1", ("ac_volts", 10, "dB")),
        ("ZDCV-0.00012E+0", ("dc_volts", -0.00012, "V")),
        ("ZOHM+0.01105E+2", ("ohms", 1.105, "ohm")),
        ("NDEGC+0023.45E+0", ("temperature", 23.45, "°C")),  # on a 195A
        ("ODCV+2.20000E+0", ("dc_volts", None, "V")),
        ("OOHM", ("ohms", None, "ohm")),
        ("NDCV+1.2345E+0", None),  # a digit was lost
        ("+1.23456E+0", None),
        ("001,NDCV+1.23456E+0", None),  # from the data logger
        ("NDCI+1.23456E+0", None),
        ("NDCV+1.23456E+0 V", None),
        ("1960000000000000:", None),
    ],
)
async def test_a_reading_has_its_unit_and_nothing_else_is_taken_for_one(
    tmp_path, sent, expected
):
    """Read sends nothing. A status word that nobody has read comes first, and isn't one."""
    async with bench(tmp_path) as b:
        b.meter.trigger, sent = int(sent[:3] == "T1 "), sent.removeprefix("T1 ")
        assert not (await b.call("status")).is_error
        written = len(b.meter.written)
        b.meter.sends = [b"1970200000000:", sent.encode()]
        result = await b.call("read", count=1)
        assert len(b.meter.written) == written and b.state.health is Health.OK
        if expected is None:
            assert result.is_error and "isn't one reading of a" in text(result)
            assert "1.23" not in text(result)
            return
        [reading] = result.structured_content["readings"]
        assert (reading["function"], reading["value"], reading["unit"]) == expected
        assert reading["validity"] == ("overload" if sent[0] == "O" else "ok")
        assert ("baseline" in reading.get("not_the_input", "")) is (sent[0] == "Z")
        assert ("baseline" in text(result)) is (sent[0] == "Z")
        hidden = {"ZDCV": "at any voltage", "ZOHM": "any resistance"}.get(sent[:4], "")
        assert hidden in text(result)
        waits = b.meter.trigger == 1  # for any time, and not half a second
        assert reading["may_be_arbitrarily_old"] is waits
        assert ("0.5 s old" in text(result)) is not waits
        assert "2.2" not in text(result)
        assert ("reference impedance" in text(result)) is (expected[2] == "dB")


NEW, OVER, OHMS = 1.5, 1000.0, {"function": OHM}
DB = 5.7404  # 1.5 V against 0.7746 V


@pytest.mark.parametrize(
    ("model", "panel", "asked", "sent", "expected"),
    [
        ("197", {}, {}, "G0X", (NEW, "V", 2)),
        ("197", {"range": 3}, {"range": 2, "count": 3}, "R2G0X", (NEW, "V", 2)),
        # In auto the word has the range in use, and that can change as the call runs.
        ("197", {"range": 3}, {"range": "auto"}, "R0G0X", (NEW, "V", 2)),
        ("197", {"DCV": 9.0}, {"range": "auto"}, "R0G0X", (9, "V", 20)),
        ("197", {"DCV": 9.0}, {}, "G0X", (9, "V", 20)),
        ("175", {"function": OHM}, {"range": 2e6}, "R5G0X", (1e6, "ohm", 2e6)),
        # The three ranges of that button are 5, 6 and 7 in the word.
        (
            "197",
            {**OHMS, "OHM": 3e7},
            {"range": 2e6},
            "R5G0X",
            (3e7, "ohm", 2e8),
        ),
        (
            "197",
            {**OHMS, "OHM": 1e9},
            {},
            "G0X",
            (None, "ohm", 2e8),
        ),  # open leads
        ("197", {}, {"db": True}, "D1G0T0X", (DB, "dB", 200)),  # another's trigger
        ("197", {"range": 3}, {"db": True}, "D1G0X", (DB, "dB", 200)),
        (
            "197",
            {"range": 3},
            {"db": False},
            "G0X",
            (NEW, "V", 20),
        ),  # it's off already
        ("197", {}, {"rel": True}, "Z0G0X|U0X|Z1X", (0, "V", 2)),
        ("197", {}, {"rel": False}, "Z0G0X", (NEW, "V", 2)),
        ("197", {"DCV": OVER}, {"range": 2}, "R2G0X", (None, "V", 2)),
        # In amps the buttons choose the range.
        (
            "197",
            {"function": DCA, "range": 4},
            {"count": 2},
            "G0X",
            (0.0123, "A", 0.2),
        ),
        (
            "197",
            {"function": DCA},
            {"range": 2},
            None,
            "its buttons choose the range",
        ),
        ("197", {"function": DCA}, {"db": True}, None, "its buttons choose the range"),
        ("197", {"function": OHM}, {"range": 2}, None, "2 isn't a range of ohms"),
        ("197", {}, {"range": 2e3}, None, "2000 isn't a range of volts"),
        ("197", {"function": OHM}, {"db": True}, None, "dB works only in volts"),
    ],
)
async def test_measure_gives_only_what_began_after_the_call_and_in_its_settings(
    tmp_path, model, panel, asked, sent, expected
):
    """The pretend meter keeps an old reading, and has another under way that no code ends.
    Its baseline is an old one too, and Z1 alone would leave it. A status word that nobody has
    read comes before all of them. On a slow adapter one more is done before Z1 comes."""
    async with bench(tmp_path, model) as b:
        if "rel" in asked or asked.get("db"):  # REL in volts, which dB doesn't share
            b.meter.hear(b"Z1X\n", True)
        if other := "T0" in (sent or ""):
            b.meter.hear(b"T1X\n", True)
        b.clock.sleep(5)
        b.meter.panel(**({"DCV": NEW, "OHM": 1e6} | panel))
        written = len(b.meter.written)
        b.meter.sends = [b.meter._word().encode()]  # so U0X's own answer waits
        b.server.trickle_s = 0.01 if asked.get("rel") else 0.0
        result = await b.call("measure", **asked)
        messages = [m.decode().strip() for m in b.meter.written[written:]]
        if sent is None:
            assert result.is_error and expected in text(result)
            assert "No setting was sent" in text(result) and set(messages) == {"U0X"}
            return
        # T1 with an overload and then T0 would freeze it, so it stays in T0.
        assert messages[-3 - sent.count("|") :] == ["U0X", *sent.split("|"), "U0X"]
        assert ("one-shot on talk before" in text(result)) is other
        said = result.structured_content
        readings = said["readings"]
        assert len(readings) == asked.get("count", 1) and not said["partial"]
        for reading in readings:
            assert (
                reading["unit"] == expected[1] and not reading["may_be_arbitrarily_old"]
            )
            assert reading["value"] == pytest.approx(expected[0], abs=1e-3)
            assert ("not_the_input" in reading) is asked.get("rel", False)
        assert said["range"] == expected[2]
        assert b.meter.trigger == 0 and b.meter.running  # and its display with it
        # So a reading waits half a second there at most, which nobody has seen of a 175.
        assert ("0.5 s old" in text(await b.call("read"))) is (model == "197")


def panel(**buttons):
    return lambda b: b.meter.panel(**buttons)


def later(**buttons):
    """Once the reading that was under way before is done, and the next one too."""
    return lambda b: (b.clock.sleep(0.7), b.meter.panel(**buttons))


def rel(baseline):
    return lambda b: setattr(b.meter, "baseline", baseline)


# What goes wrong as the meter is asked for a reading after the settings: for the first, which is
# dropped, for the second, or for the status word after them.
WRONG = {
    "another function": {2: panel(function=ACV)},
    "for a moment": {1: panel(function=ACV), 2: later(function=DCV)},
    "another range": {2: panel(range=4)},
    "REL": {2: rel((DCV, 0.5))},
    "REL for a moment": {2: rel((DCV, 0.5)), "word": rel(None)},
    "a refused code": {},
    "silence": {2: lambda b: b.meter.sends.append(None)},
    "another form": {2: lambda b: b.meter.sends.append(b"NDCV+1.23E+0")},
    "a lost reply": {2: lambda b: setattr(b.server, "spoil", lambda answer: None)},
    "another function before Z1": {1: panel(function=ACV)},
    "stored readings": {1: lambda b: setattr(b.meter, "source", 1)},
    "a baseline over the range": {1: panel(DCV=1500.0), 2: later()},
    "a baseline that never came": {2: lambda b: b.meter.sends.append(None)},
    "a baseline and a lost reply": {
        2: lambda b: setattr(b.server, "spoil", lambda answer: None)
    },
}
SAYS = {
    "silence": "gave no reading within",
    "another form": "isn't one reading of a",
    "a lost reply": "ambiguous read",
    "a baseline over the range": "can't be the baseline",
    "a baseline that never came": "gave no reading within",
    "a baseline and a lost reply": "ambiguous read",
}


@pytest.mark.parametrize(
    ("what", "model"),
    [(what, "195A") for what in WRONG]
    + [(what, "197") for what in WRONG if what != "stored readings"],
)
async def test_a_measurement_that_went_wrong_gives_no_number_and_the_meter_runs_again(
    tmp_path, what, model
):
    asked = {"function": "dc_volts"} if model == "195A" else {}
    asked |= {"range": 2} if what == "another range" else {}
    if what == "a refused code" and model == "197":
        asked["range"] = 20
    async with bench(tmp_path, model) as b:
        b.meter.refuses = {"T0", "R3"} if what == "a refused code" else set()
        b.meter.speed, b.meter.filter = 6, 0  # as asked, so only the trigger can tell
        say, talks = b.meter.say, []

        def goes_wrong(size, wait_s):
            if b.meter.trigger == 0:
                word = b.meter._word_due
                talks.extend([] if word else [1])
                now = len(talks) if not word else "word" if len(talks) == 2 else None
                WRONG[what].get(now, lambda b: None)(b)
            return say(size, wait_s)

        b.meter.say = goes_wrong
        baseline = "a baseline" in what
        failed = await b.call(
            "measure", **asked, **({"rel": True} if baseline or "Z1" in what else {})
        )
        assert failed.is_error and SAYS.get(what, "weren't the ones") in text(failed)
        assert "1.23" not in text(failed) and "0.5" not in text(failed)
        lost = "a lost reply" in what
        key = "ZERO" if model == "195A" else "REL"
        assert (f"{key} is off again" in text(failed)) is (baseline and not lost)
        assert (f"{key} may still be on" in text(failed)) is (baseline and lost)
        assert lost or not baseline or b.meter.baseline is None
        assert (b"Z1X\n" in b.meter.written) is baseline
        assert b.meter.running
        b.meter.say, b.meter.refuses, b.meter.baseline = say, set(), None
        b.meter.panel(function=DCV, range=0, DCV=1.5)
        status = await b.call("status")  # which shows no reading that wasn't given
        assert not status.is_error
        assert status.structured_content["last_reading"] is None
        assert not (await b.call("measure", **asked)).is_error
        assert b.meter.trigger == 0 and b.meter.running


@pytest.mark.parametrize(
    ("model", "first", "says"),
    [
        ("197", "1970000000000:", None),
        ("175", "175000000000:", None),
        ("195A", "195A 600000200\n\xff00403=:", None),  # its delay isn't text
        ("195", "195 6000002000100403=:", None),
        ("197", "1960000000000000:", "model '196' isn't one this driver lists"),
        ("197", "195A 6000002000100403=:", "model '195A' isn't one this driver lists"),
        ("195A", "1970000000000:", "model '197' isn't one this driver lists"),
        # Digits that the manuals don't have, as a real 197A's range had.
        ("197", "1973929900000:", ["unknown (3)", "unknown (9)", "REL unknown"]),
        ("197", "1970800000000:", ["dc_volts", "range unknown (8)", "REL off"]),
        (
            "195A",
            "195A 608200:020020603=:",
            ["dc_volts", "unknown (8)", "ZERO unknown"],
        ),
        ("195A", "195A 870000200000040x=:", ["unknown (7)", "trigger unknown (8)"]),
        ("197", "197060000000:", "isn't how a Keithley 197/175 answers it"),
        ("195A", "195A 600000200010040=:", "isn't how a Keithley 195 answers it"),
        ("197", "0000000000:", "without its model number"),
        ("195A", "NDCV+1.23456E+0", "was a reading"),
        ("197", "ACME,197,0,1.0", "isn't how a Keithley 197/175 answers it"),
    ],
)
async def test_only_one_of_its_models_by_its_status_word_gets_a_setting(
    tmp_path, model, first, says
):
    """On each connection, and nothing else reaches it before that."""
    asked = {"function": "dc_volts"} if model.startswith("195") else {}
    async with bench(tmp_path, model) as b:
        assert b.meter.written == [b"U0X\n"]
        b.meter.written.clear()
        b.server.hang_up()
        if isinstance(says, list):  # each is said as it is, and it's still listened to
            b.meter.sends = [first.encode("latin-1")] * 3
            status = await b.call("status")
            assert all(one in text(status) for one in says), text(status)
            # A 195A is asked again right before its settings.
            b.meter.sends = [first.encode("latin-1")] * (1 + (model == "195A"))
            result = await b.call("measure", **asked)
            settings = [m for m in b.meter.written if m != b"U0X\n"]
            known = says[0] == "dc_volts"  # and with an unknown function none goes out
            assert bool(settings) is known and result.is_error is not known, text(
                result
            )
            assert known or "function that Beamfind doesn't know" in text(result)
            b.meter.sends = []
            assert (await b.call("read")).is_error is False
            return
        b.meter.sends = [first.encode("latin-1")]
        result = await b.call("measure", **asked)
        assert result.is_error is (says is not None), text(result)
        assert not b.meter.calibrated
        if says is not None:
            assert says in text(result) and b.meter.written == [b"U0X\n"]
            return
        said = (await b.call("status")).structured_content
        found = said["model"], said["function"], said["range"], said["trigger"]
        in_use = "auto" if model.startswith("195") else 2
        assert found == (model, "dc_volts", in_use, "continuous on talk")
    for name in ("keithley197", "keithley195"):
        for entry in sim_assumptions(name):
            assert not INTERNAL.search(entry), entry


@pytest.mark.parametrize(
    ("driver", "sim"), [(Keithley197, SimKeithley197), (Keithley195, SimKeithley195)]
)
async def test_setup_asks_for_the_status_word_once_and_a_yes_if_nobody_confirmed_it(
    tmp_path, monkeypatch, driver, sim
):
    clock = FakeClock()
    server = sim_adapter(
        asks.LINK, asks.SERIAL, clock=clock.monotonic, sleep=clock.sleep, meter=sim
    )
    b = SimpleNamespace(clock=clock, server=server)
    meter = server.devices[asks.LINK]
    async with served(write_bench(tmp_path)) as (app, client):
        ways = asks.reachable(monkeypatch, b, app, driver.model)
        call = await ways(client.call_tool)
        assert "U0X goes once to the instrument at link. Nothing else" in call["sends"]
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert meter.written == [b"U0X\n"]
        assert asked["model"] == f"Keithley {meter.model}"
        assert asked["suggested_name"] == "dmm"
        needs = {"wiring_date": "2026-12-27", "wiring": {"input": "a battery"}}
        entry = asked["add"] | needs
        if driver is Keithley195:  # a 197A has been, and a 197 gives the same word
            refused = await edit(client, "dmm", after=entry)
            assert "Ask the user whether they accept that" in text(refused)
            entry["unconfirmed"] = True
        edited(await edit(client, "dmm", after=entry))
        assert meter.written == [b"U0X\n"]
