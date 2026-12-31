"""What holds for a model whose commands come from its manual, until somebody has
confirmed them at their bench. ``tests.from_manual`` has the instrument."""

from datetime import datetime

import pytest

from beamfind.catalog.scpi import parse
from beamfind.config import ConfigError
from beamfind.daemon import idle_answer
from beamfind.generator.levels import format_change
from beamfind.setup_tools import _ask_about_manual
from beamfind.workers import Authority, Refused
from tests.from_manual import (
    FIRMWARE,
    PAGE,
    Acme,
    ByAnUntriedLink,
    Confirmed,
    acme_bench,
    use_acme,
)
from tests.generator.test_timer import turn_on as start_timer
from tests.test_bench_identify import Bus, identify, says
from tests.test_benchfile_units import example_path
from tests.test_server import settle, text, wait_for
from tests.test_setup_tools import edit, edited, served, table

pytestmark = pytest.mark.anyio

OFF = ["OUTPut1 OFF", "OUTPut2 OFF"]
OUTPUTS = ["OUTPut1?", "OUTPut2?"]
ERRORS = "SYSTem:ERRor?"
LIMITS = {ch: {"high": 0.5, "low": -0.5, "load": "high_z"} for ch in ("CH1", "CH2")}
IDN = {"instrument": "acme", "command": "*IDN?"}
WIDER = {ch: {"high": 2.0, "low": -2.0, "load": "high_z"} for ch in ("CH1", "CH2")}


async def new_firmware(b, how):
    """The instrument comes back with another firmware than the confirmed one."""
    b.sim.firmware = "3.1"
    if how == "power cycle":
        b.sim.power_cycle()
        b.clock.sleep(14)
    if how != "same connection":
        return
    # On the same connection, as a serial cable would have it.
    authority = Authority(b.session.token, "test", "none")
    await b.worker.submit(
        lambda ctx: ctx.identity_stale("it restarted"),
        label="t",
        authority=authority,
        writes=False,
        deadline_s=9,
    )


async def raise_limits(b):
    before = b.driver.unit.limits
    change = format_change(
        b.driver._configured_row(b.driver.unit), "acme", before, WIDER
    )
    return await b.call("acme_limits_raise", before=before, after=WIDER, change=change)


@pytest.mark.parametrize("how", ["power cycle", "same connection", "query", "raise"])
async def test_without_the_line_every_call_but_a_turn_off_is_refused(
    tmp_path, monkeypatch, how
):
    async with acme_bench(tmp_path, monkeypatch, cls=Confirmed, line=False) as b:
        edited(await b.call("acme_configure", channel="CH1", amplitude=1))
        preview = edited(await b.call("acme_preview_output_on", channels=["CH1"]))
        await new_firmware(b, how)
        # The very call that finds out sends nothing after it, even one that asks for
        # itself.
        mark, ran = len(b.tap.received), []
        if how == "raise":
            found = await raise_limits(b)
        elif how == "query":
            found = await b.call("command_query", **IDN)
        else:
            found = await b.call("acme_status")
        assert b.tap.received[mark:] == ["*IDN?"], text(found)
        b.worker.schedule_background("w", ran.append, interval_s=1, deadline_s=5)
        direct = {"instrument": "acme"}
        results = {
            how: found,
            "configure": await b.call("acme_configure", channel="CH1", offset=0.1),
            "output_on": await b.call("acme_output_on", **preview["arguments"]),
            "lower": await b.call("acme_limits_lower", limits=LIMITS),
            "limits_raise": await raise_limits(b),
            "command_query": await b.call("command_query", **IDN),
            "set": await b.call("command_set", **direct, command="SOUR1:FREQ 2000"),
        }
        for name, result in results.items():
            assert result.is_error, name
            for words in (
                "acme is model AFG9999 on firmware 3.1. Its commands come from",
                "That includes the turn-off, so keep the panel in reach",
                "add `unconfirmed = true` to its entry",
                "acme_output_off and bench_safe still work",
            ):
                assert words in text(result), (name, text(result))
        b.clock.sleep(2)
        await wait_for(lambda: not b.worker.background_scheduled("w"))
        assert set(b.tap.received[mark:]) == {"*IDN?"} and not ran
        # Each asks again, so the one after an update back to the first goes through.
        b.sim.firmware = FIRMWARE
        assert not (await b.call("acme_status")).is_error


async def own_stop(b):
    result = edited(await b.call("acme_output_off"))
    assert result["outputs"] == {"CH1": "off", "CH2": "off"}
    return [*OFF, *OUTPUTS, ERRORS]


async def bench_safe(b):
    assert edited(await b.call("bench_safe"))["all_off"] is True
    return [*OFF, *OUTPUTS, ERRORS]


async def due_timer(b):
    start_timer(b.driver.timer, "earlier", 60)
    b.clock.sleep(61)
    await wait_for(lambda: b.driver.timer.view("CH1") is None)
    b.sim.second_on = False  # the timer is CH1's alone
    return [OFF[0], *OUTPUTS, ERRORS]


async def restart_check(b):
    answer = await idle_answer(b.app, drain=False)
    assert "acme CH1 last read on" in str(answer["reasons"])
    b.sim.output_on = b.sim.second_on = False
    assert (await idle_answer(b.app, drain=False))["idle"]
    return [*OUTPUTS, *OUTPUTS]


async def removal(b):
    entry = await table(b.client, "acme")
    assert "CH1 reads on" in text(await edit(b.client, "acme", before=entry))
    b.sim.output_on = b.sim.second_on = False
    edited(await edit(b.client, "acme", before=entry))
    return [*OUTPUTS, ERRORS] * 2


@pytest.mark.parametrize(
    "stop", [own_stop, bench_safe, due_timer, restart_check, removal]
)
async def test_without_the_line_everything_that_stops_or_checks_works(
    tmp_path, monkeypatch, stop
):
    """And each sends what it sends on any other instrument."""
    async with acme_bench(tmp_path, monkeypatch, line=False) as b:
        b.sim.output_on = b.sim.second_on = True
        assert (await b.call("acme_status")).is_error
        mark = len(b.tap.received)
        sent = await stop(b)
        assert b.tap.received[mark:] == sent
        assert "SYSTem:KLOCk?" not in b.tap.received  # the generator's set-up
        assert not b.sim.output_on and not b.sim.second_on


async def test_only_what_the_manual_gives_for_that_model_goes_out(
    tmp_path, monkeypatch
):
    """On each way out of a sequence, with every command verified on another model."""

    def direct(line):
        return lambda ctx: ctx.direct(parse(ctx._worker._catalog, line))

    refused = {
        "SOURce1:PHASe": lambda ctx: ctx.send("source.phase", {"x": 1, "phase": 0.5}),
        "TRACe:DATA": lambda ctx: ctx.send_block(
            "trace.data", b"\0\1", {"memory": "EMEMory"}
        ),
        "SYSTem:VERSion?": lambda ctx: ctx.query("system.version"),
        "SCReen?": lambda ctx: ctx.query_bytes("screen.read"),
        "SCReen:PRINt": lambda ctx: ctx.request("screen.print"),
        "*OPT?": direct("*OPT?"),  # another profile's page
        "SOURce1:PHASe 0.25": direct("SOURce1:PHASe 0.25"),
    }
    async with acme_bench(tmp_path, monkeypatch) as b:
        authority = Authority(b.session.token, "test", "none")
        for command, send in refused.items():
            with pytest.raises(Refused, match="no manual page or bench record"):
                await b.worker.submit(
                    send, label="t", authority=authority, writes=True, deadline_s=9
                )
            assert not any(m.startswith(command) for m in b.tap.received)
        # Typed and direct calls say the same, and what's cited goes.
        for tool, arguments, sent in (
            ("acme_configure", {"channel": "CH1", "phase": 0.5}, False),
            ("acme_configure", {"channel": "CH1", "frequency": 2000.0}, True),
            ("command_set", {"command": "SOUR1:PHAS 0.25"}, False),
            ("command_set", {"command": "SOUR1:FREQ 3000"}, True),
            ("command_query", {"command": "*OPT?"}, False),
            ("command_query", {"command": "SOUR1:FREQ?"}, True),
        ):
            where = {"instrument": "acme"} if tool.startswith("command") else {}
            result = await b.call(tool, **where, **arguments)
            assert result.is_error is not sent, text(result)
            assert sent or "no manual page or bench record" in text(result)
        assert not any("PHAS" in m and "?" not in m for m in b.tap.received)
        assert "*OPT?" not in b.tap.received and b.sim.setup.frequency == 3000
        for query, backing in (("OUTPut", f"manual, {PAGE}"), ("*OPT", "none")):
            found = await b.call("command_search", instrument="acme", query=query)
            forms = found.structured_content["hits"][0]["forms"]
            assert {form["backing"] for form in forms} == {backing}


async def test_beamfind_by_itself_only_asks_who_it_is_and_reads_its_outputs(
    tmp_path, monkeypatch
):
    """The rest of what a connection needs waits for somebody's first call."""
    async with acme_bench(tmp_path, monkeypatch) as b:
        assert b.tap.received == ["*IDN?", *OUTPUTS]
        assert (await idle_answer(b.app, drain=False))["idle"]
        assert b.tap.received[3:] == OUTPUTS
        edited(await b.call("acme_status"))
        assert b.tap.received[5] == "SYSTem:KLOCk?"  # the generator's set-up


def fails_once(b, command, then=lambda: None):
    """Drop the first ``command``, whose reply is then lost, and do ``then``."""
    lost = []

    def drop(message):
        if message != command or lost:
            return False
        lost.append(message)
        then()
        return True

    b.tap.drop = drop


def a_reply_behind(b, waiting):
    """The link answers each question with the answer to the one before it, ``waiting``
    first, until it's cleared."""
    pending = [waiting]

    def shift(reply):
        pending.append(reply)
        return reply if b.sim.cleared else pending.pop(0)

    b.tap.rewrite = lambda m: shift if "?" in m else None


# How the link is by the time of the stop: what the stop sends, where "ask" is *IDN?,
# "first" a stop's commands on a healthy link, "all" those after a fault and "part" as
# far as a reply that's lost; how many clears; what CH1 and CH2 then read. CH2 ignores
# its OFF where it stays on.
# Only the own stop tries again by itself where the connection it opened is lost.
REPLUG = "is replugged as it's asked"
HOLDS = "then holds an answer"
UNKNOWN, OFF_ON = ["unknown", "unknown"], ["off", "on"]
OFF_OFF = ["off", "off"]
LINKS = {
    "answers again": ("ask all", 0, OFF_OFF),
    "keeps CH2 on": ("ask all", 0, OFF_ON),
    "needs a clear": ("ask ask all", 1, OFF_OFF),
    "is dead": ("ask ask", 1, UNKNOWN),
    REPLUG: ("ask ask all", 0, OFF_OFF),
    "is a reply behind": ("ask all", 0, UNKNOWN),
    "garbles CH1": ("ask all", 0, UNKNOWN),
    "garbles the errors": ("ask all", 0, UNKNOWN),
    "fails in the stop": ("part-first ask ask all", 1, OFF_OFF),
    "fails as its time runs out": ("part-first ask", 0, UNKNOWN),
    # It isn't set aside, and an answer from before the service is still waiting.
    "holds an old answer": ("ask first ask ask all", 1, OFF_ON),
    # A stop before this one found CH2 on, so the instrument is still set aside.
    "then fails again": ("ask part-all ask all", 0, OFF_OFF),
    HOLDS: ("ask ask all", 1, OFF_ON),
}
IDENTITY = b"ACME,AFG9999,1234567,SCPI:99.0 FV:3.0\n"
# A model that somebody has confirmed keeps this way back.
STOPS = {"acme_output_off": Acme, "bench_safe": Confirmed, "timer": Acme}
CASES = [(k, s) for k in LINKS for s in STOPS if k != REPLUG or s == "acme_output_off"]


def what_it_sends(pattern, stop):
    """The own stop names CH1 alone, and covers CH2 too after a fault."""
    first = OFF if stop == "bench_safe" else OFF[:1]
    after = OFF[:1] if stop == "timer" else OFF
    parts = {"ask": ["*IDN?"]}
    for name, off in (("first", first), ("all", after)):
        parts[name] = [*off, *OUTPUTS, ERRORS]
        parts[f"part-{name}"] = [*off, OUTPUTS[0]]
    return [message for part in pattern.split() for message in parts[part]]


async def loses_a_reply(b, link):
    """The link loses a reply, before the stop or in it, and then is as ``link`` says."""

    def replug():
        b.sim.gone = True
        b.sim.gone = False

    lost = "OUTPut1?" if link.startswith("fails") else "SOURce1:PHASe?"
    if link in ("needs a clear", "holds an old answer"):  # it comes back
        lost = "*IDN?"
        b.sim.gone = True
        await b.call("acme_status")
        b.sim.gone = False
    fails_once(b, lost)
    b.sim.clear_helps = link != "is dead"
    if not link.startswith("fails") and link != "holds an old answer":
        # Nothing goes after the reply that was lost, for the next call either.
        for _ in range(2):
            assert "No other call opens it" in text(await b.call("acme_status"))
            assert b.tap.received[-1] == lost and b.sim.cleared == 0
    if link not in ("needs a clear", "is dead", "fails in the stop"):
        b.tap.before = lambda m: b.sim.in_step() if m == "*IDN?" else None
    if LINKS[link][2] == OFF_ON or link.startswith(("garbles", "then", "is a reply")):
        b.tap.drop = lambda m: m == "OUTPut2 OFF"
    if link.startswith("then"):
        assert not (await b.call("bench_safe")).is_error
    if link in ("garbles CH1", "garbles the errors"):
        garbled = "OUTPut1?" if link == "garbles CH1" else ERRORS
        b.tap.rewrite = {garbled: lambda reply: b"5\n"}.get
    elif link == "answers again":  # and has another way to quote its errors
        b.tap.rewrite = {ERRORS: lambda reply: b"0,'No error'\n"}.get
    elif link in ("is a reply behind", "holds an old answer"):
        a_reply_behind(b, IDENTITY)
    elif link == HOLDS:
        a_reply_behind(b, b'0,"No error"\n')
    elif link == "then fails again":
        fails_once(b, "OUTPut1?")
    elif link == REPLUG:
        fails_once(b, "*IDN?", replug)
    elif link == "fails as its time runs out":  # 0.5 s of the 30 s are left
        b.tap.before = lambda m: b.clock.sleep(27.5) if m == OFF[0] else None
        b.tap.drop = lambda m: m in ("OUTPut1?", "*IDN?")


async def timers_try(b, after):
    """What goes out as that many seconds pass and a timer is due."""
    mark = len(b.tap.received)
    b.clock.sleep(after)
    await wait_for(lambda: len(b.tap.received) > mark)
    await settle(b.app)
    return b.tap.received[mark:]


@pytest.mark.parametrize("link,stop", CASES)
async def test_after_a_lost_reply_only_a_stop_opens_it_again(
    tmp_path, monkeypatch, link, stop
):
    pattern, cleared, read = LINKS[link]
    sent = what_it_sends(pattern, stop)
    # Where CH2 ignores its OFF and reads on, it gets one more and is read again.
    if stop != "timer" and (read == OFF_ON or link.startswith("garbles")):
        sent[-1:] = [OFF[1], OUTPUTS[1], ERRORS]
    async with acme_bench(tmp_path, monkeypatch, cls=STOPS[stop]) as b:
        b.sim.output_on = b.sim.second_on = True
        timer = b.driver.timer
        start_timer(timer, "earlier", 600)
        start_timer(timer, "later", 607, channels=("CH2",))
        recovered = []
        monkeypatch.setattr(b.driver, "recover", lambda ctx, e: recovered.append(e))
        if stop == "bench_safe" and link == "garbles the errors":
            # Some drivers leave the errors to the worker, which reads them afterwards.
            monkeypatch.setattr(b.driver, "end_write", b.driver.leave_write)
        await loses_a_reply(b, link)
        if stop == "timer":
            if link == "fails as its time runs out":  # it tries again, its time anew
                sent, cleared = [*sent, "*IDN?", "*IDN?"], 1
            assert (await timers_try(b, 601)) == sent
        else:
            mark = len(b.tap.received)
            named = {"channels": ["CH1"]} if stop == "acme_output_off" else {}
            said = await b.call(stop, **named)
            assert b.tap.received[mark:] == sent
            if pattern.endswith("all"):  # what the stop itself says of each output
                shown = edited(said)
                shown = shown["units"]["acme"] if stop == "bench_safe" else shown
                assert list(shown["outputs"].values()) == read
            for words, so in (
                ("tried to clear it once", link == "fails as its time runs out"),
                ("switch its power off", read == UNKNOWN),
                ("a timer still stands on", sent[-1] == ERRORS and link != HOLDS),
            ):
                assert (words in str(said)) is so, words
            [unit] = edited(await b.call("bench_status"))["units"]
            last = ["last_read_off" if state == "off" else state for state in read]
            assert list(unit["outputs"].values()) == last
            assert (unit["health"] == "ok") is (read == OFF_OFF)
        assert b.sim.cleared == cleared and not recovered
        # No reading on a link that was opened again ends a timer. Once it has proved
        # itself, the next one ends its own channel's.
        assert bool(timer.view("CH1")) is (link != HOLDS) and timer.view("CH2")
        if link == "is dead" and stop == "timer":  # CH2's try leaves CH1's pause alone
            assert (await timers_try(b, 5)) == sent and timer.wait_s() > 0
        b.sim.clear_helps, b.tap.before = True, None
        if link != "keeps CH2 on":
            b.tap.drop = b.tap.rewrite = None
        for seconds in (610, 11, 11):
            if timer.view("CH1"):
                await timers_try(b, seconds)
        assert timer.view("CH1") is None
        assert (timer.view("CH2") is None) is not b.sim.second_on


CHANGE = {"channel": "CH1", "change": {"frequency": 2000.0}}


@pytest.mark.parametrize(
    "name,given,live",
    [
        ("acme_configure", {"channel": "CH1", "frequency": 2000.0}, True),
        ("acme_preview_set_live", CHANGE, True),
        ("acme_set_live", CHANGE, True),
        ("acme_trigger", {"channel": "CH1"}, True),
        ("acme_limits_lower", {"limits": {"CH1": {"high": 0.9}}}, True),
        ("acme_preview_output_on", {"channels": ["CH1"]}, False),
        ("acme_output_on", {"channels": ["CH1"]}, False),
        ("command_query", {"instrument": "acme", "command": "OUTPut1?"}, True),
    ],
)
async def test_a_call_on_one_output_sees_that_the_other_went_off(
    tmp_path, monkeypatch, name, given, live
):
    """So the other one's approval is over, though somebody turns it on again before its
    next change. A direct question reads its own output alone, and what it didn't read
    ends nothing. ``live``: the call's own output is on."""
    async with acme_bench(tmp_path, monkeypatch) as b:

        async def approved(tool, given):
            tool = tool.replace("acme_", "acme_preview_")
            return edited(await b.call(tool, **given))["arguments"]

        edited(await b.call("acme_configure", channel="CH1", amplitude=0.5))
        both = {"channels": ["CH1"] * live + ["CH2"], "timer_s": 600}
        edited(await b.call("acme_output_on", **await approved("acme_output_on", both)))
        if name in ("acme_set_live", "acme_output_on"):
            given = await approved(name, given)
        b.sim.second_on = False
        found = await b.call(name, **given)
        assert not found.is_error, text(found)
        read = name != "command_query"
        seen = b.state.snapshot["channels"]["CH2"]["live"]
        assert seen == ("off" if read else "unknown") and b.driver.timer.view("CH2")
        b.sim.second_on = True
        change = {"channel": "CH2", "frequency": 3000.0}
        changed = await b.call("acme_configure", **change)
        assert changed.is_error is read, text(changed)
        assert ("CH2 is on and" in text(changed)) is read


async def test_setup_asks_the_user_and_the_add_needs_their_answer(
    tmp_path, monkeypatch
):
    """For two on the bench, on a firmware that somebody has confirmed and another."""
    use_acme(tmp_path, monkeypatch, Confirmed)
    bus = Bus(tmp_path, monkeypatch)
    sims = []
    for minor, version in enumerate(("3.1", FIRMWARE)):
        sim = says("ACME", "AFG9999", f"700000{minor}", f"FV:{version}")
        sim.clear = sim.stb = lambda: pytest.fail("a class request reached it")
        ids = {"vid": "0699", "pid": "9999", "serial": f"A{minor}"}
        sims.append(bus.plug(minor, f"2-{minor + 1}", sim, **ids))
    path = example_path(tmp_path)
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        rows = edited(await client.call_tool("bench_scan"))["supported"]
        manual = {r["driver"]: r["from_manual"] for r in rows if "from_manual" in r}
        assert manual["acme"] == ["ACME AFG9999 (confirmed on 3.0)"]
        proposed = {"driver": "acme", "limits": LIMITS}
        read = await client.call_tool("bench_file_read", {"proposed": proposed})
        known = {**proposed, "wiring": {"CH1": "x"}, "wiring_date": "2026-12-23"}
        answers = await identify(client, "2-1", "2-2")
        for name, found, needed, said in (
            (
                "new1",
                answers[0],
                True,
                "AFG9999 on firmware 3.1. Its commands come from",
            ),
            ("new2", answers[1], False, "leave it out of after"),
        ):
            assert ("unconfirmed" in found["add_also_needs"]) is needed
            assert "unconfirmed" not in found["add"]
            assert (
                "give `unconfirmed = true` in after" in str(found["notes"])
            ) is needed
            after = {**found["add"], **known}
            shown = edited(read)["shown"]
            wrong = {} if needed else {"unconfirmed": True}
            refused = await edit(client, name, after=after | wrong, shown=shown)
            assert refused.is_error and said in text(refused), text(refused)
            assert ("so keep the panel in reach" in text(refused)) is needed
            assert name not in app.file_config.units
            right = {"unconfirmed": needed}
            added = edited(await edit(client, name, after=after | right, shown=shown))
            assert ("`/mcp__beamfind__bench_test new1`" in str(added)) is needed
            assert ("unconfirmed" in await table(client, name)) is needed
        # False is no line at all, since an older release refuses a key it doesn't know.
        lines = [path.read_text().count("unconfirmed")]
        for old, new in ((False, True), (True, False)):
            line = {"before": {"unconfirmed": old}, "after": {"unconfirmed": new}}
            edited(await edit(client, "new2", **line))
            lines.append(path.read_text().count("unconfirmed"))
        assert lines == [1, 2, 1]
    assert [sim.received for sim in sims] == [[b"*IDN?\n"]] * 2


@pytest.mark.parametrize("used", [False, True])
async def test_no_grant_covers_it_whenever_it_was_given(tmp_path, monkeypatch, used):
    levels = {"CH1": {"high": 0.6, "low": -0.6}}
    async with acme_bench(tmp_path, monkeypatch, cls=Confirmed) as b:
        edited(await b.call("acme_configure", channel="CH1", amplitude=1))
        preview = edited(await b.call("acme_preview_output_on", grant=levels))
        arm = {"envelope": {"acme": levels}, "minutes": 10, "label": "a sweep"}
        arm["notes"] = preview["grant_notes"]
        edited(await b.call("bench_arm", **arm))
        turn_on = {"channels": ["CH1"], "envelope": levels, "timer_s": 60}
        preview = edited(await b.call("acme_preview_output_on", **turn_on))
        call = {"tool": "acme_output_on", "arguments": preview["arguments"]}
        if used:  # it covers changes while CH1 is on, until a call finds the firmware
            edited(await b.call("bench_armed_call", **call))
            edited(await b.call("acme_configure", channel="CH1", frequency=2000))
            await new_firmware(b, "query")
            edited(await b.call("command_query", **IDN))
            live = await b.call("acme_configure", channel="CH1", frequency=3000)
            assert live.is_error and b.sim.setup.frequency == 2000
        else:  # the grant stands, and the armed call itself finds it
            await new_firmware(b, "same connection")
            armed = await b.call("bench_armed_call", **call)
            assert armed.is_error and "no arming grant covers it" in text(armed)
            assert not any(m.startswith("OUTPut1 ON") for m in b.tap.received)
        # Now it's known, so neither tool asks the instrument for more than its name.
        b.sim.gone = True
        await b.call("acme_status")
        b.sim.gone = False
        mark = len(b.tap.received)
        for tool, arguments in (("bench_armed_call", call), ("bench_arm", arm)):
            refused = await b.call(tool, **arguments)
            assert "no arming grant covers it" in text(refused), text(refused)
        assert b.tap.received[mark:] == ["*IDN?"] and not b.app.arming.snapshot()


async def notices(b):
    """What the first call on this connection says, and what stands after it."""
    first = await b.call("acme_status")
    [unit] = edited(await b.call("bench_status"))["units"]
    return [text(first) + str(first.structured_content), str(unit["notices"])]


@pytest.mark.parametrize("line", [True, False])
async def test_its_notice_stands_until_somebody_confirms_it(
    tmp_path, monkeypatch, line
):
    said = (
        "come from the manual. That includes the turn-off, so keep the panel in reach."
    )
    way = "add `unconfirmed = true` to its entry"
    async with acme_bench(tmp_path / "new", monkeypatch, line=line) as b:
        before = await notices(b)
        b.sim.gone = True
        await b.call("acme_status")
        b.sim.gone = False
        for shown in before + await notices(b):
            assert said in shown and (way in shown) is not line, shown
        with monkeypatch.context() as m:  # one without outputs has none to turn on
            m.setattr(Acme, "output_bearing", False)
            asked = Acme.untested(b.state.identity) + _ask_about_manual(Acme)
            assert "come from the manual" in asked and "turn-o" not in asked
    # Then a page doesn't count any more, so each query needs its record.
    with pytest.raises(ConfigError, match=r"a bench record for .*OUTPut2\?"):
        async with acme_bench(
            tmp_path / "early", monkeypatch, cls=Confirmed, recorded=False
        ):
            pass
    async with acme_bench(tmp_path, monkeypatch, cls=Confirmed, line=line) as b:
        for shown in await notices(b):
            assert said not in shown and "Not yet checked" not in shown
        await new_firmware(b, "power cycle")
        for shown in await notices(b):
            assert said in shown and (way in shown) is not line


async def test_a_link_that_nobody_has_tried_shows_a_notice_and_changes_no_rule(
    tmp_path, monkeypatch
):
    """The model and its firmware are confirmed, so it needs no yes, and a grant covers
    it. The notice says nothing of a manual. On a firmware that nobody has confirmed, it's
    that one's, as over any link."""
    cls = ByAnUntriedLink
    async with acme_bench(tmp_path, monkeypatch, cls=cls, line=False) as b:
        for shown in await notices(b):
            assert "reached by USBTMC, and nobody has tried it that way" in shown
            assert "That includes the turn-off, so keep the panel in reach" in shown
            assert "come from the manual" not in shown, shown
            assert "`unconfirmed" not in shown
        began = datetime.fromtimestamp(b.clock.wall()).astimezone().isoformat()
        given = {"instrument": "acme", "began": began, "parts": "1", "result": "ok"}
        given |= {"mismatch": "none", "safety_problem": False}
        report = await b.call("bench_report", **given)
        assert "Reached by USBTMC" in edited(report)["report"]
        levels = {"CH1": {"high": 0.6, "low": -0.6}}
        edited(await b.call("acme_configure", channel="CH1", amplitude=1))
        preview = edited(await b.call("acme_preview_output_on", grant=levels))
        arm = {"envelope": {"acme": levels}, "minutes": 10, "label": "a sweep"}
        edited(await b.call("bench_arm", **arm, notes=preview["grant_notes"]))
        await new_firmware(b, "power cycle")
        for shown in await notices(b):
            assert "come from the manual" in shown and "tried it that way" not in shown
