"""BK's 8500 and ITECH's IT8500+ loads on the load class, over their simulated line. The load check judges every
test that uses the rig, from a log in its own words (``bk_log``)."""

import random
from dataclasses import replace
from functools import partial

import pytest
from bk_log import answers_in_its_words, in_its_words
from load_check import assert_load_safe

from beamfind.config import ChannelLimit
from beamfind.instruments.base import ToolError
from beamfind.instruments.bk_8500 import BK8500
from beamfind.instruments.itech_it8500 import ITECHIT8500
from beamfind.sim import bk_8500
from beamfind.sim.bk_8500 import SimBK8500
from beamfind.transports.bk_8500 import frame
from tests.instruments.bk_8500_rig import ADAPTER, INPUT, ITECH, MEASURE, use_bk
from tests.load.conformance import CHECKS, load_rig, run_conformance
from tests.test_app_swap import write_bench
from tests.test_identify_port import Cables, approved, ask
from tests.test_server import settle, text, wait_for
from tests.test_setup_tools import edited, served

pytestmark = pytest.mark.anyio
STOPS = ["load_input_off", "bench_safe"]
# These can't run while nobody has confirmed the model. A lost answer then sets the load
# aside, where the class would ask who it is, no grant covers it, and a start of the service
# reads nothing but its name. Each runs as if it were confirmed.
LATER = (
    *("a_first_write_to_a_switched_off", "a_held_load_switched_off", "a_raise_"),
    *("a_load_that_is_switched_off", "a_load_that_loses_a_reply", "a_silent_load"),
    *("a_load_that_restarts_when_asked", "a_stop_reaches_a_load", "[absent]"),
    *("connect_identifies", "every_stop_goes_past", "status_of_a_switched_off"),
    *("limits_lower_refuses", "limits_lower_tightens", "_link_lost]"),
    *("[doubtful_read]", "[ignored_turn_off]"),
)


MAKES = pytest.mark.parametrize("make", [ADAPTER, ITECH], ids=["bk", "itech"])


@MAKES
@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, confirmed, make, tmp_path, monkeypatch):
    if not confirmed and any(part in check for part in LATER):
        return
    use_bk(monkeypatch, confirmed=confirmed, family=make.family)
    await run_conformance(make, tmp_path=tmp_path, only=check)


NAMES = [
    (family, row.idn_model.removeprefix("IT")[:5], row)
    for family in (BK8500, ITECHIT8500)
    for row in family.models
]


@pytest.mark.parametrize(
    "family,name,serial,why",
    [
        *((family, name, "1234567", row) for family, name, row in NAMES),
        (BK8500, "8500\xff", "1234567\xff\xff\xff", BK8500.models[0]),
        (BK8500, "8500 ", "1234567\0\x01", BK8500.models[0]),
        *(
            (BK8500, name, "1234567", "isn't one this")
            for name in ("8500B", "8512+", "850", "")
        ),
        *(
            (ITECHIT8500, name, "1234567", f"model '{name}' isn't one this")
            for name in ("8512", "8511C", "IT851")
        ),
        (BK8500, "8500", "", "the bench file can't hold"),
        (BK8500, "8500", "12\x0145", "isn't how a BK 8500 answers"),
        (ITECHIT8500, "85\xff0", "1234567", "isn't how a ITECH IT8500. answers"),
    ],
)
def test_who_it_is_and_who_is_refused_by_name(family, name, serial, why):
    """Five characters of the name, and none of them is guessed at (M p. 69)."""
    said = name.encode("latin-1").ljust(5, b"\0") + b"\x03\x02"
    reply = (said + serial.encode("latin-1").ljust(10, b"\0")).ljust(22, b"\0").hex(" ")
    if not isinstance(why, str):
        found = family.found_identity(reply)
        assert (found.row, found.serial) == (why, "1234567")
        assert found.firmware == "2.03" and found.unconfirmed
    else:
        with pytest.raises(ToolError, match=why):
            family.found_identity(reply)
    # M pp. 16 to 18, then ITECH's IT8500+ manual, version 2.2, pp. 50 to 63.
    ratings = (
        "120 30 300, 500 15 300, 120 120 600, 500 30 600, 120 240 1200, 60 240 1200,"
        " 120 240 2400, 500 120 2400, 60 240 5000, 500 120 5000,"
        " 120 30 150, 150 30 150, 500 10 150, 120 30 300, 150 30 300, 500 15 300,"
        " 120 60 300, 800 5 300, 150 60 400, 500 30 600, 120 120 600, 500 60 1500,"
        " 120 240 1500, 120 240 3000"
    )
    found = [f"{row.volts} {row.amps} {row.watts}" for *_, row in NAMES]
    assert found == ratings.split(", ")


@pytest.mark.parametrize(
    "driver,model", [("bk_8500", "8500"), ("itech_it8500", "IT8512+")]
)
async def test_setup_asks_who_it_is_once_in_the_prompts_words_and_adds_it(
    tmp_path, monkeypatch, driver, model
):
    """One frame for each call, whatever comes back, and none before the approval."""
    cables = Cables(tmp_path, monkeypatch)
    ids = {"vid": "067b", "pid": "2303", "serial": None}
    sim = cables.plug("ttyUSB0", "1-2", SimBK8500(model), **ids)
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        app.scan_root = cables.root
        call = await approved(client, "1-2", driver)
        assert call["sends"] == (
            "X6A? once, a message of 26 bytes that asks for model, firmware and serial"
            " number. Nothing else."
        )
        assert cables.log == []
        for baud, name, outcome in (
            (4800, model, "no_answer"),
            (9600, "8600", "not_usable"),
            (9600, model, "identified"),
        ):
            sim.model = name
            cables.log.clear()
            asked = await ask(client, "1-2", driver, baud=baud)
            assert asked["outcome"] == outcome
            assert cables.log == ["open, raised", frame("X6A?"), "close"]
        limits = {"INPUT": {"volts": 6, "amps": 0.5, "watts": 3}}
        load = asked["add"] | {"limits": limits, "wiring": {"INPUT": "supply CH1"}}
        load |= {"wiring_date": "2026-12-27"}
        proposed = {"driver": driver, "limits": limits}
        preview = await client.call_tool("bench_file_read", {"proposed": proposed})
        call = {"instrument": "load", "shown": edited(preview)["shown"]}
        call["reason"] = "I wired it"
        refused = await client.call_tool("bench_file_edit", call | {"after": load})
        assert "nobody has confirmed" in text(refused)
        load["unconfirmed"] = True
        edited(await client.call_tool("bench_file_edit", call | {"after": load}))
        assert cables.log == ["open, raised", frame("X6A?"), "close"]


HOLDS = "it doesn't shut off: it holds there, and goes on drawing."
UNSAID = (
    "Its manual doesn't say that it holds at 0.11 A in this mode, so more can flow."
)
BK_TAKES = (
    "a time that its manual doesn't give, and the volts can go about 5% above their"
    " setting first"
)
ITECH_TAKES = (
    "a second for the amps, if its delay counts in seconds as at its panel, and a time"
    " that its manual doesn't give for the volts"
)
DOUBT = (
    " Nobody has checked the unit of its amps shutoff yet: it may act only at 1.1 A."
)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize(
    "make,mode,value,shuts_off,takes,doubt",
    [
        (ADAPTER, "cr", 10, "5.5 V. At 0.11 A or 0.605 W " + HOLDS, BK_TAKES, ""),
        (ADAPTER, "cv", 4, f"5.5 V. At 0.605 W {HOLDS} {UNSAID}", BK_TAKES, ""),
        (ITECH, "cr", 10, f"0.11 A or 5.5 V. At 0.6 W {HOLDS}", ITECH_TAKES, DOUBT),
    ],
    ids=["bk", "bk in cv", "itech"],
)
async def test_a_turn_on_says_what_each_limit_does(
    tmp_path, monkeypatch, confirmed, make, mode, value, shuts_off, takes, doubt
):
    use_bk(monkeypatch, confirmed=confirmed, family=make.family)
    async with load_rig(make, tmp_path) as r:
        r.sim.set_source(5, 2)
        found = await r.tool("load_configure", mode="cv", setpoint=0.09)
        assert "a plain decimal from 0.1 to 30 V" in text(found), text(found)
        call = await r.arguments(mode=mode, setpoint=value, max_amps=0.11)
        may = "With the input on, this session may set 4 V or more without asking."
        assert (may in str(call["notes"])) is (mode == "cv"), call["notes"]
        limit = "Current can go higher before then, so limit it at the source."
        assert {
            f"The load itself should shut off above {shuts_off}",
            f"Shutoff can take {takes}.",
            limit + ("" if confirmed else doubt),
        } <= {*call["notes"]}, call["notes"]
        # A bench limit with a number is one of them, though nobody asked for it.
        plain = (await r.preview(mode=mode, setpoint=value))["arguments"]["notes"]
        says = (
            f"At 2 A the load {HOLDS[3:]}"
            if mode == "cr"
            else UNSAID.replace("0.11", "2")
        )
        assert (says in plain) is (make is ADAPTER), plain
        assert ("it may act only at 20 A." in str(plain)) is bool(
            doubt and not confirmed
        )
        grant = r.driver.grant_notes({"INPUT": ChannelLimit(volts=5, amps=1)})
        [line] = [note for note in grant if HOLDS in note]
        unsaid = "doesn't say that it holds at its amps in cv, so more can flow"
        assert (unsaid in line) is (make is ADAPTER), line
        r.sim.amps_limit_holds = True
        assert not (await r.tool("load_input_on", **call)).is_error
        status = (await r.tool("load_status")).structured_content
        assert "at its own 0.11 A setting. It holds" in str(status["notes"])


@MAKES
async def test_only_a_turn_on_moves_its_limits_and_more_than_one_is_told(
    tmp_path, monkeypatch, make
):
    use_bk(monkeypatch, family=make.family)
    async with load_rig(make, tmp_path) as r:
        r.sim.set_source(5, 2)
        r.sim.shutoff["on"] = 0
        await r.raise_limits(amps="none")  # or that shutoff would stay on for it
        await r.input_on(max_amps=0.11)
        await r.tool("load_input_off")
        # An ITECH's went back to that, and nothing more is due.
        assert r.sim.shutoff["on"] == 0 and not r.driver.changed.due
        # A limit of the load's own caps a setting, whoever set it.
        await r.tool("bench_release", instruments=["load"])
        r.sim.panel_set_level("CURR", 0.11)
        r.mark()
        refused = text(await r.tool("load_configure", mode="cc", setpoint=0.5))
        for part in (
            "No setting was sent",
            "is 0.11 A now",
            "to load_preview_input_on",
        ):
            assert part in refused, refused
        assert all(s.endswith("?") or s.startswith("X20") for s in r.sent), r.sent
        its = "Only load_input_on" if make is ITECH else "manual has no X"
        for entry, args, why in (
            ("input", {"state": 1}, "Only load_input_on"),
            ("current.protection", {"amps": 9}, "Only load_input_on"),
            ("power.hardware", {"watts": 9}, its),
            ("current.shutoff", {"amps": 9}, its),
            ("current.shutoff.delay", {"delay": 9}, its),
            ("current.shutoff.state", {"state": 1}, its),
        ):
            with pytest.raises(ToolError, match=why):
                await r.submit(lambda ctx, e=entry, a=args: ctx.send(e, a), writes=True)
        # If it draws more than that, it's told, whatever its flags say.
        r.sim.amps_limit_holds = False
        at_its_limit = (
            "The load says that it's at its limit for amps, but it draws 33 A"
        )
        for volts, asked, draws in (
            (2.5, {"mode": "cv", "setpoint": 0.1, "max_volts": 30}, at_its_limit),
            (5, {"mode": "cr", "setpoint": 0.1}, "The load draws 2.2614 A"),
        ):
            r.sim.set_source(volts, 40)
            notes = (await r.input_on(max_amps=2, **asked))["notes"]
            more = ", more than its own 2 A setting. Turn it off with load_input_off."
            assert draws + more in notes, notes
            await r.tool("load_input_off")


async def test_an_itech_shows_its_panels_limits_and_goes_by_the_right_one(
    tmp_path, monkeypatch
):
    use_bk(monkeypatch, family=ITECHIT8500)
    async with load_rig(ITECH, tmp_path) as r:
        r.sim.set_source(5, 2)
        for on, more in (
            (True, ""),
            (False, " A turn-on with max_amps switches it on."),
        ):
            r.sim.panel_shutoff(on, 3, 3)
            r.sim.panel_max_power(150)
            status = (await r.tool("load_status")).structured_content
            says = f"shutoff for amps (A-LIMIT) is {'on' if on else 'off'}: 3 A, 3 s.{more}"
            says += " The load holds the power at 150 W (Max-P)."
            assert says in " ".join(status["notes"]), status["notes"]
            assert status["levels"]["amps"] == (3 if on else None)
            assert r.driver.own_limit("watts", status["levels"]) == 150  # and not 300
            assert ("current shutoff last read" in str(status["notices"])) is on
        # A limit of its own caps a setting, and not its shutoff.
        for limit, on, level in ((0.1, False, 3), (0.1, True, 1), (1, True, 0.1)):
            r.sim.panel_set_level("CURR", limit)
            r.sim.panel_shutoff(on, level, 3)
            found = await r.tool("load_configure", mode="cc", setpoint=0.5)
            assert found.is_error is (limit == 0.1), text(found)
            assert not found.is_error or "is 0.1 A now" in text(found), text(found)
            await r.tool("bench_release", instruments=["load"])
        r.sim.panel_shutoff(False, 3, 3)
        # The load check sees that, its limit on the setting, and the higher one of its two
        # limits for watts.
        r.sim.panel_set_level("POW", 1)
        held = r.log.state()["settings"]
        assert (held["CURR:PROT"], held["POW:PROT"]) == (1, 150)
        assert r.log.state()["shuts_off"] == (False, False)
        assert r.driver.panel_stop().startswith("Press Local to unlock the panel.")


@pytest.mark.parametrize("confirmed", [False, True])
async def test_an_itech_goes_on_only_if_each_limit_reads_as_approved(
    tmp_path, monkeypatch, confirmed
):
    use_bk(monkeypatch, confirmed=confirmed, family=ITECHIT8500)
    async with load_rig(ITECH, tmp_path) as r:
        r.sim.set_source(5, 2)
        asked = {"mode": "cr", "setpoint": 10, "max_amps": 0.11}
        for question, answer, says in (
            ("X25?", b"<one>", "limit for amps reads 1 A, not the approved 0.11 A"),
            (
                "X83?",
                b"<list>",
                "delay of its shutoff for amps reads 3 s, not the approved 1 s",
            ),
            ("X83?", b"<no>", "delay of its shutoff for amps reads unknown"),
            ("X85?", b"<off>", "shutoff for amps reads off"),
            ("X85?", b"<no>", "shutoff for amps reads unknown"),
            ("X27?", b"<one>", "limit for watts reads 1 W, not the approved 0.6 W"),
            (
                "X03?",
                b"<one>",
                "power shutoff setting reads 1 W, not the approved 0.6 W",
            ),
            ("X03?", b"<no>", "power shutoff setting reads unknown"),
            (
                "X02 600",
                b"<no>",
                "error after the shutoff setting change: the load refused",
            ),
        ):
            lie, call = {question: [answer, None]}, await r.arguments(**asked)
            does = lambda sim, lie=lie: r.tap.answers.update(lie)
            r.tap.after[ITECH.select["cr"]] = does  # behind its commit
            refused = text(await r.tool("load_input_on", **call))
            assert says in refused and ITECH.on not in r.sent, refused
            r.tap.answers = {}
            await r.tool("load_status")
        # One that holds a little more than it was told isn't turned on either. A little
        # less is fine. Where its limit holds the current, the shutoff doesn't act, and
        # that's no trip.
        r.sim.amps_limit_holds = True
        monkeypatch.setattr(r.driver, "changes_due", lambda state: False)
        for held, name, value, says in (
            (r.sim.settings, "CURR:PROT", 0.1104, "limit for amps reads 0.1104 A"),
            (r.sim.shutoff, "amps", 0.1104, "current shutoff setting reads 0.1104 A"),
            (r.sim.settings, "VOLT:PROT", 5.495, ""),
        ):
            does = lambda sim, h=held, n=name, v=value: h.update({n: v})
            r.sim.shutoff["on"] = 0  # so that its switch goes out, the last one
            r.tap.after["X84 1"] = does
            call = await r.arguments(**asked)
            found = await r.tool("load_input_on", **call)
            assert found.is_error is bool(says) and says in text(found), text(found)
        for holds, trips in ((True, False), (False, True)):
            r.sim.amps_limit_holds = holds
            r.sim.set_source(5, 1)
            r.clock.sleep(3)
            status = (await r.tool("load_status")).structured_content
            assert status["trip_flags"]["ocp"] is trips
            assert status["input"] == ("off" if trips else "on")
        r.mark()
        refused = text(await r.tool("load_input_on", **call))
        assert "shut itself off for high current" in refused and ITECH.on not in r.sent


@pytest.mark.parametrize("stop", STOPS)
async def test_off_needs_the_input_off_and_no_current(tmp_path, monkeypatch, stop):
    use_bk(monkeypatch)
    async with load_rig(ADAPTER, tmp_path) as r:
        r.sim.set_source(5, 1.2)
        await r.input_on()
        r.sim.shorted = True
        for amps in (0.2, 1.2):
            r.sim.set_source(5, amps)
            r.clock.sleep(1)
            found = text(await r.tool(stop))
            says = f"its input is off, but it still draws {amps} A. Disconnect the"
            assert says in found and BK8500.panel_way in found, found
            assert r.live == "unknown" and not r.state.off_verified
        status = (await r.tool("load_status")).structured_content
        assert status["input"] == "unknown" and "1.2 A" in status["input_reason"]
        r.sim.shorted = False
        await r.tool("bench_release", instruments=["load"])
        for answers, live in (
            ({INPUT: [b"<still>", None]}, "off"),  # its readings were behind
            ({INPUT: [b"<off>"], MEASURE: [b"<on>"]}, "on"),  # it came on again
            ({INPUT: [b"<off>"], MEASURE: [b"<still>"]}, "unknown"),
            ({INPUT: [b"<off>"], MEASURE: [b"<no>"]}, "unknown"),
            ({"X20 1": [b"<no>"]}, "unknown"),  # the OFF goes out all the same
        ):
            r.tap.answers = answers
            r.mark()
            found = await r.tool(stop)
            assert r.live == live and ADAPTER.off in r.sent, (answers, text(found))
            assert (BK8500.panel_way in text(found)) is (live != "off")
        r.tap.answers = {}
        assert not (await r.tool(stop)).is_error and r.live == "off"
        # The load check sees such an answer too, and any frame that has no words there.
        (_, says), _ = answers_in_its_words(r.tap.changed("still", INPUT, 0x5F))
        assert (says, in_its_words("X55 0")) == ("OFF at 0.2 A", "X55 0")
        _, (_, says) = answers_in_its_words(r.tap.changed("amps", MEASURE, 0x5F))
        assert says.endswith(",OFF,ON,OFF")  # shut off for its amps
        monkeypatch.setattr(r.driver, "row", replace(r.driver.row, amps=240))
        assert (
            r.driver._still_a() == 0.48
        )  # what its reading may be off by, and some more


async def test_the_newest_answer_behind_an_on_counts_and_a_warning_in_any(
    tmp_path, monkeypatch
):
    use_bk(monkeypatch)
    async with load_rig(ADAPTER, tmp_path) as r:
        r.sim.set_source(5, 1.2)
        # Nothing reads it behind these answers.
        monkeypatch.setattr(r.driver, "changes_due", lambda state: False)
        # From the moment that it goes on, nobody is told that it's off.
        off, clear = [b"<off>"], [None]
        for its, live, says in (
            ({INPUT: [b"<on>"], MEASURE: off}, "off", "reads off after the turn-on"),
            ({INPUT: [*off, None], MEASURE: [b"<trip>"]}, "on", "still reads on after"),
            (
                {INPUT: [b"<hot>", None], MEASURE: clear},
                "on",
                "high temperature at turn",
            ),
        ):
            told, call = [], await r.arguments()

            def does(sim, told=told, its=its):
                told.append(r.live)
                r.tap.answers.update(its)

            r.tap.after[ADAPTER.on] = does
            found = (await r.tool("load_input_on", **call)).structured_content
            assert told == ["unknown"] and found["outputs"] == {"INPUT": live}, its
            assert r.live == live and says in " ".join(found["notes"]), found["notes"]
            r.tap.answers = {}
            assert (await r.tool("load_status")).structured_content["cover"] is None
            await r.tool("load_input_off")


@pytest.mark.parametrize("what", ["X5F?", "X6A?"])
@pytest.mark.parametrize("stop", STOPS)
async def test_an_old_or_slow_answer_holds_up_no_call(
    tmp_path, monkeypatch, stop, what
):
    use_bk(monkeypatch)
    async with load_rig(ADAPTER, tmp_path) as r:
        r.sim.set_source(5, 2)
        log = set()
        for late in range(95, 295, 6):  # the answer comes at any point of the next call
            await r.input_on()
            monkeypatch.setattr(bk_8500, "LATE_S", late / 100)
            r.sim.spoil_next_reply("late" if what == "X5F?" else "lost")
            assert (await r.tool("load_status")).is_error
            if what == "X6A?":  # which a stop asks first, behind a lost answer
                r.sim.spoil_next_reply("late")
            r.mark()
            found = await r.tool(stop)
            assert ADAPTER.off in r.sent, (late, text(found))
            assert r.live == "off" and not r.sim.input_on, (late, text(found))
            log |= {each.get("command") for each in r.app.journal.recent_audit(12)}
            r.clock.sleep(3)
            await r.tool("load_status")  # which may still meet the old answer
        # The log says what the link did, and it has no USBTMC clear.
        assert "a wait for silence on the serial port" in log
        assert "USBTMC clear" not in log
        # Each answer still comes in its time, and a whole call needs a lot of them.
        monkeypatch.setattr(bk_8500, "THINK_S", 0.65)
        await r.input_on()
        for name, asked in (
            ("load_status", {}),
            ("load_configure", {"setpoint": 0.05}),
        ):
            found = await r.tool(name, **asked)
            assert not found.is_error and r.live == "on", text(found)
        assert not (await r.tool(stop)).is_error and r.live == "off"


@pytest.mark.parametrize(
    "tool,answers,does",
    [
        ("load_status", {MEASURE: [b"<no>"]}, None),
        ("load_configure", {MEASURE: [b"<no>"]}, None),
        ("load_configure", {INPUT: [None, b"<hot>"]}, None),  # its last look
        ("load_configure", {INPUT: [b"<hot>", None], MEASURE: [None]}, None),
        ("load_configure", {MEASURE: [None, b"<no>"]}, "changes"),
        ("load_configure", {INPUT: [None, None, b"<hot>"]}, "changes"),
        # What was read before ends too, though the input still reads on.
        ("bench_release", {INPUT: [b"<hot>"]}, None),
        ("load_status", {}, lambda sim: sim.settings.update({"CURR:PROT": 0.1104})),
    ],
    ids=[
        "unread",
        "in a change",
        "warns",
        "warned",
        "behind it",
        "warns after",
        "warns as its panel goes back",
        "level",
    ],
)
async def test_an_approval_ends_with_what_it_rests_on(
    tmp_path, monkeypatch, tool, answers, does
):
    use_bk(monkeypatch)
    async with load_rig(ADAPTER, tmp_path) as r:
        r.sim.set_source(5, 2)
        await r.input_on()
        r.tap.answers, asked = {what: [*said] for what, said in answers.items()}, {}
        if tool == "load_configure":
            asked = {"setpoint": 0.05}
        if tool == "bench_release":
            assert r.app.kept.current("load", r.app.workers["load"].state)
            asked = {"instruments": ["load"]}
        r.mark()
        found = await r.tool(tool, **asked)
        if tool == "bench_release":
            assert not r.app.kept.current("load", r.app.workers["load"].state)
        assert ("X2A 500" in r.sent) is (does == "changes"), text(found)
        assert not asked or "approval" in text(found), text(found)
        assert ("temperature" in text(found)) is (
            b"<hot>" in answers.get(INPUT, [])[1:]
        )
        r.tap.answers = {}
        if callable(does):
            does(r.sim)
        r.mark()
        refused = await r.tool("load_configure", setpoint=0.08)
        assert refused.is_error and "X2A 800" not in r.sent, text(refused)
        assert not (await r.tool("load_input_off")).is_error


@pytest.mark.parametrize("last", [False, True])
@pytest.mark.parametrize(
    "answer,why,note",
    [
        (
            "hot",
            "shut itself off for high temperature",
            "again by itself after a shutoff",
        ),
        (
            "trips",
            "shut itself off for high voltage",
            "again by itself after a shutoff",
        ),
        ("amps", "shut itself off for high current", "again by itself after a shutoff"),
        ("watts", "shut itself off for high power", "again by itself after a shutoff"),
        (
            "reversed",
            "source's voltage couldn't be read",
            "reversed voltage. Switch the",
        ),
        ("high", "The source reads 5.7 V", ""),
    ],
)
async def test_no_turn_on_while_it_warns(
    tmp_path, monkeypatch, answer, why, note, last
):
    """Before anything is sent, and by the last answer before the "on"."""
    use_bk(monkeypatch)
    async with load_rig(ADAPTER, tmp_path) as r:
        r.sim.set_source(5, 2)
        call = await r.arguments()
        says = [f"<{answer}>".encode()]
        if last:
            say = lambda sim: r.tap.answers.update({INPUT: says})
            r.tap.after["X27?"] = say
        else:
            r.tap.answers[MEASURE] = says
        refused = await r.tool("load_input_on", **call)
        assert refused.is_error and why in text(refused), text(refused)
        done = [op["status"] for op in r.app.journal.operations()]
        assert ADAPTER.on not in r.sent and done == ["failed"] * last
        # Nor does it get a setting, since it may come on again with that.
        r.tap.answers = {INPUT: says, MEASURE: says}
        r.mark()
        found = text(await r.tool("load_configure", mode="cc", setpoint=0.05))
        assert (
            (why in found)
            is ("X2A 500" not in r.sent)
            is (answer in ("hot", "trips", "amps", "watts"))
        )
        status = (await r.tool("load_status")).structured_content
        assert note in " ".join(status["notes"] + status["notices"]), status
        r.tap.answers.clear()
        status = (await r.tool("load_status")).structured_content
        assert not note or note not in " ".join(status["notes"] + status["notices"])
        await r.input_on()


class Player:
    """Two sessions, a person at the bench, the source and the line, each by chance."""

    def __init__(self, r, rnd):
        self.r, self.rnd, self.sim = r, rnd, r.sim
        self.loses, self.mode, self.setting = 0.008, "cc", 0.1
        self.steady = 0.0  # what it drew as it was last asked, if that was no news
        receive = r.sim.receive_bytes

        def received(data, now):
            if data[2] == 0x5F:
                news = now - self.sim._changed_at < 0.2
                self.steady = 0.0 if news else self.sim.amps
            if rnd.random() < self.loses:
                self.sim.spoil_next_reply(rnd.choice(["lost", "sum", "half", "late"]))
            receive(data, now)

        r.sim.receive_bytes = received
        source = lambda volts: self.sim.set_source(volts, rnd.choice([0.2, 2]))
        self.acts = [
            *(partial(source, volts) for volts in (0, 5, 5, 5, 7, 12)),
            self.sim.panel_local,
            self.sim.panel_on_off,
            self.sim.panel_short,
            lambda: setattr(self.sim, "shorted", rnd.random() < 0.3),
            lambda: setattr(self.sim, "gone", rnd.random() < 0.3),
            self.sim.switch_off,
            *[self.sim.switch_on] * 3,
        ]
        if r.sim.itech:
            self.acts.append(lambda: self.sim.panel_max_power(rnd.choice([1, 300])))
            left = lambda: (
                rnd.random() < 0.5,
                rnd.choice([0.05, 1]),
                rnd.choice([1, 9]),
            )
            self.acts += [lambda: self.sim.panel_shutoff(*left())] * 2

    async def play(self, moves=60):
        for _ in range(moves):
            if self.rnd.random() < 0.3:
                self.rnd.choice(self.acts)()
            elif self.rnd.random() < 0.2:
                await self.wait(self.rnd.choice([1, 12, 40]))
            else:
                await self.call()
            assert_load_safe(self.r.log)

    async def call(self):
        rnd, r = self.rnd, self.r
        if rnd.random() < 0.25:  # and something happens in the middle of it
            asked = rnd.choice([INPUT, MEASURE, "X25?", "X20 1", "X21 0", "X21 1"])
            asked = rnd.choice([asked, "X84 1", "X85?"]) if self.sim.itech else asked
            act = rnd.choice(self.acts)
            r.tap.after = {asked: lambda sim: act()}
        name = rnd.choice(["on"] * 5 + ["configure"] * 4 + ["stop"] * 3 + ["other"] * 5)
        who = rnd.choice([r.session, r.session, r.other])
        if name == "on":
            if rnd.random() < 0.8:
                await self.mend(who)
            self.mode, self.setting = rnd.choice(
                [
                    ("cc", 0.1),
                    ("cc", 1.5),
                    ("cv", 4),
                    ("cr", 20),
                    ("cp", 0.5),
                    ("cp", 9),
                ]
            )
            asked = {"mode": self.mode, "setpoint": self.setting}
            asked["timer_s"] = rnd.choice([10, 30, "none"])
            if self.sim.itech and self.mode == "cv":
                asked["max_amps"] = 0.15  # the source gives more, so its shutoff acts
            found = await r.tool("load_preview_input_on", who, **asked)
            if call := (found.structured_content or {}).get("arguments"):
                await self.said(await r.tool("load_input_on", who, **call))
                if "max_amps" in asked:
                    await self.wait(3)
                if rnd.random() < 0.3:  # its source rises, and at times falls again
                    self.sim.set_source(12, 2)
                    await self.said(await r.tool("load_status", who))
                    self.sim.set_source(rnd.choice([5, 12]), 2)
                    await self.wait(4)
                    await self.said(await r.tool("load_status", who))
        elif name == "configure":
            asked = {"setpoint": round(self.setting * rnd.choice([0.5, 1, 1, 5]), 3)}
            asked |= {"mode": self.mode} if rnd.random() < 0.6 else {}
            await self.said(await r.tool("load_configure", who, **asked))
        elif name == "stop":
            await self.stop(rnd.choice(STOPS), who)
        else:
            name, more = rnd.choice(
                [("load_status", {}), ("load_status", {}), ("bench_status", {})]
                + [("bench_reclaim", {"instruments": ["load"]})] * 2
                + [("bench_release", {"instruments": ["load"]})]
                + [("command_query", {"instrument": "load", "command": "X5F?"})]
            )
            await self.said(await r.tool(name, who, **more))
        r.tap.after = {}

    async def said(self, result):
        """Nothing says off for a load that went on drawing as it was asked."""
        data = result.structured_content or {}
        report = data.get("units", {}) if isinstance(data.get("units"), dict) else {}
        said = report.get("load", data)
        states = {(said.get("outputs") or {}).get("INPUT"), said.get("input")}
        assert "off" not in states or self.steady < 0.06, (self.steady, text(result))
        return states

    async def stop(self, name, who=None):
        """It ends in off, or says what else to do."""
        r = self.r
        states = await self.said(await r.tool(name, who))
        if "off" not in states:
            again = await r.tool("bench_safe")
            if not again.structured_content["all_off"]:
                assert r.adapter.panel_stop in text(again), text(again)
        return "off" in states

    async def wait(self, seconds):
        """Let time pass, and what comes due with it finish."""
        book, r = self.r.driver.timer, self.r
        if seconds > 12:
            self.sim.shorted = False  # or no stop could meet its timer, however often
        r.clock.sleep(seconds)
        r.log.chance()
        book._changed()

        def finished():
            wake = book.next_wake()
            with book._lock:
                claimed = any(each.in_flight for each in book._channels.values())
            return not claimed and (wake is None or wake > r.clock.monotonic())

        await wait_for(finished)
        await settle(r.app)
        r.log.note("tick")

    async def mend(self, who):
        """All is well again, and the panel is given back."""
        sim = self.sim
        sim.shorted, sim.gone = False, False
        if sim.trip or sim.short:
            sim.switch_off()
        sim.switch_on()
        sim.set_source(5, 2)
        await self.wait(3)
        await self.stop("bench_safe", who)
        await self.r.tool("bench_reclaim", who, instruments=["load"])

    async def end(self):
        """And then a stop works at once."""
        self.loses = 0
        self.sim.switch_off()
        await self.mend(self.r.session)
        for _ in range(2):  # the first can still meet what the line did before
            off = await self.stop("load_input_off")
        assert off and not self.sim.input_on and self.sim.amps < 0.06


@MAKES
@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("seed", range(9))
async def test_a_random_play_over_all_tools(
    tmp_path, monkeypatch, seed, confirmed, make
):
    """Whatever Claude, a person, the source and the line do, in any order."""
    use_bk(monkeypatch, confirmed=confirmed, family=make.family)
    rnd = random.Random(f"{seed} {confirmed}")
    async with load_rig(make, tmp_path) as r:
        r.sim.after_trip = ("off", "stays on", "comes back")[seed % 3]
        r.sim.holds_in_cv = seed % 2 == 0
        r.sim.amps_limit_holds = seed % 4 < 2
        r.sim.shutoff_steps = 1000 if seed % 2 else 10000
        r.sim.one_power_limit = seed % 3 == 0
        r.sim.set_source(5, 2)
        player = Player(r, rnd)
        await player.play()
        await player.end()
