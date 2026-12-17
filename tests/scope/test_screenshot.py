"""Screenshots through MCP, with the simulated Tek and the scope oracle."""

import base64

import pytest
import test_server as srv
from scope import test_capture
from scope.test_arm_fetch import arm, tool
from scope.test_capture import STATE, TRIGGER
from scope.test_watch import poll, triggered
from scope_oracle import ScopeSequence

from beamfind.effects import Effect
from beamfind.sim.tek_mso2000 import SCREEN_PNG

pytestmark = pytest.mark.anyio
bench = test_capture.bench
FORMAT = "SAVe:IMAGe:FILEFormat"
INK = "HARDCopy:INKSaver"
START = "HARDCopy START"


async def screenshot(r, *, refusal=None):
    r.mark = len(r.tap.received)
    pending = r.driver.pending_arm
    if pending:
        polls = pending.watch.polls
    result = await r.client.call_tool("scope_screenshot", {})
    if pending:
        # The picture takes longer than a watch interval. Observe the whole
        # delayed poll separately, even if it started before MCP returned.
        await srv.wait_for(lambda: pending.watch.polls > polls and srv.idle(r.app))
        assert r.sent[-3:] == ["ALLEv?", TRIGGER, STATE]
        seqs = tuple(e.detail["seq"] for e in r.events("command")[-2:])
        r.observer.history.sequences["delayed poll"] = ScopeSequence("watch", seqs)
    r.observer.check({}, result, "scope_screenshot")
    if refusal is not None:
        assert result.is_error and not result.structured_content
        assert all(block.type == "text" for block in result.content)
        assert refusal in srv.text(result), srv.text(result)
        return
    assert not result.is_error, srv.text(result)
    summary, image = result.content
    assert summary.type == "text"
    assert all(
        k in summary.text
        for k in ("taken_wall", "running", "trigger_state", "put_back")
    )
    assert image.type == "image" and image.mime_type == "image/png"
    assert base64.b64decode(image.data, validate=True) == SCREEN_PNG
    data = result.structured_content
    assert data["bytes"] == len(SCREEN_PNG)
    return data


async def test_screenshot_returns_png_image_content(bench):
    async with bench() as r:
        before = r.clock.wall()
        data = await screenshot(r)
        spec = r.app.registry.get("scope_screenshot")
        assert spec.effect == Effect.CONFIGURE and not spec.marked
        assert not spec.always_load and spec.output_model.__name__ == "ScreenshotOut"
        assert set(data) == {
            "notes",
            "taken_wall",
            "running",
            "trigger_state",
            "bytes",
            "put_back",
        }
        assert before <= data["taken_wall"] < r.clock.wall()
        assert data["running"] is False and data["trigger_state"] == "saved"
        assert data["put_back"] == {"inksaver": ["1", "0"]}
        assert not r.store.list()


async def test_single_ends_during_setup_save(bench):
    async with bench() as r:
        r.sim.time_scale = 0.2
        r.sim.press_single()
        r.clock.sleep(2)
        assert r.sim.running
        seen = []
        r.after(
            START,
            lambda: seen.append((r.sim.running, r.sim.trigger_state, r.clock.wall())),
        )
        data = await screenshot(r)
        start = r.sent.index(START)
        assert r.sent.index("SET?") < start
        ((running, trigger, wall),) = seen
        assert running is False
        assert data["running"] is running, (data["taken_wall"], wall)
        assert data["taken_wall"] == wall
        assert trigger == "SAV" and data["trigger_state"] == "saved"
        assert r.sent[start - 2 : start] == [STATE, TRIGGER]
        assert r.sent.count(STATE) == r.sent.count(TRIGGER) == 1


@pytest.mark.parametrize("original,wire", [("BMP", "BMP"), ("TIF", "TIFF")])
async def test_screenshot_sets_and_puts_back_format_and_inksaver(bench, original, wire):
    async with bench() as r:
        r.sim.image_format = original
        data = await screenshot(r)
        assert data["put_back"] == {"format": [original, "PNG"], "inksaver": ["1", "0"]}
        assert r.sim.image_format == original and r.sim.ink_saver
        assert r.sent.index("SET?") < r.sent.index(f"{FORMAT} PNG")
        assert [s for s in r.sent if "?" not in s] == [
            "HEADer OFF",
            f"{FORMAT} PNG",
            f"{INK} OFF",
            START,
            f"{FORMAT} {wire}",
            f"{INK} ON",
        ]
        last = r.sent.index(f"{INK} ON")
        assert r.sent[last + 1 : last + 3] == [f"{FORMAT}?", f"{INK}?"]


async def test_no_writes_when_already_png_and_off(bench):
    async with bench() as r:
        # Rule 9 counts even the answering HARDCopy START as a set. Use a
        # lease with its own real prior change and check the entire shot.
        await tool(r, "scope_configure", run=False)
        kept = r.driver.setups.list("scope")
        r.sim.ink_saver = False
        data = await screenshot(r)
        assert data["put_back"] == {}
        assert [s for s in r.sent if "?" not in s] == ["HEADer OFF", START]
        assert "SET?" not in r.sent and r.driver.setups.list("scope") == kept
        assert r.sent.count(f"{FORMAT}?") == r.sent.count(f"{INK}?") == 2


async def test_screenshot_while_armed_keeps_the_arm(bench):
    async with bench() as r:
        await arm(r)
        pending = r.driver.pending_arm
        data = await screenshot(r)
        assert data["running"] is True and data["trigger_state"] == "ready"
        assert r.driver.pending_arm is pending
        assert r.sim.running and r.sim.trigger_state == "READY" and r.sim.numacq == 0
        assert r.sim.ink_saver
        assert [s for s in r.sent if "?" not in s] == [
            "HEADer OFF",
            f"{INK} OFF",
            START,
            f"{INK} ON",
        ]
        await poll(r)
        await triggered(r)
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


@pytest.mark.parametrize("running", [False, True])
async def test_screenshot_sends_no_acquisition_or_trigger_writes(bench, running):
    async with bench() as r:
        if running:
            r.sim.press_run()
        else:
            r.sim.press_single()
            r.clock.sleep(4)
            assert r.sim.numacq == 1
        data = await screenshot(r)
        assert data["running"] is running and r.sim.running is running
        if not running:
            assert r.sim.numacq == 1
        assert r.sent.index(STATE) < r.sent.index(START)
        assert r.sent.index(TRIGGER) < r.sent.index(START)
        assert [s for s in r.sent if "?" not in s] == [
            "HEADer OFF",
            f"{INK} OFF",
            START,
            f"{INK} ON",
        ]


async def test_two_screenshots_in_a_row(bench):
    async with bench() as r:
        for n in range(2):
            data = await screenshot(r)
            assert data["put_back"] == {"inksaver": ["1", "0"]}
            assert r.sent.count("SET?") == 1 - n
            assert r.sent.count(START) == 1 and r.sim.ink_saver
            assert r.sent.index(f"{INK} ON") < r.sent.index(
                f"{INK}?", r.sent.index(START)
            )


def quarantined(r, connection, last):
    old = [
        e.detail["text"]
        for e in r.events("command")
        if e.detail["connection"] == connection
    ]
    assert old[-1] == last and len(r.events("reauthorize")) == 1


async def test_bad_reply_not_attached(bench):
    async with bench() as r:
        await tool(r, "scope_configure", run=False)
        r.sim.ink_saver = False
        connection = r.sim.connection
        r.reply(START, b"#13bad")
        await screenshot(r, refusal="PNG")
        quarantined(r, connection, START)


async def test_screenshot_timeout_quarantines(bench):
    async with bench() as r:
        connection = r.sim.connection
        r.sim.reply_delay_s["HARDCOPY"] = 11
        await screenshot(r, refusal=START)
        quarantined(r, connection, START)
        assert f"{INK} OFF" in r.sent and f"{INK} ON" not in r.sent


@pytest.mark.parametrize(
    "name,args", [("scope_screenshot", {}), ("scope_configure", {"run": False})]
)
@pytest.mark.parametrize("reply", [b"\x00", b"", b"???"])
async def test_unparseable_setup_reply(bench, name, args, reply):
    async with bench() as r:
        old = r.sim.connection
        r.reply("SET?", reply)
        out = await r.client.call_tool(name, args)
        r.observer.check(args, out, name)
        assert out.is_error and START not in r.sent
        sent = [
            e.detail["text"]
            for e in r.events("command")
            if e.detail["connection"] == old
        ]
        assert sent[sent.index("SET?") + 1 :] == []
        assert len(r.events("reauthorize")) == 1
        assert not r.driver.setups.list("scope")


@pytest.mark.parametrize(
    "name,args",
    [
        ("scope_screenshot", {}),
        ("scope_configure", {"run": False}),
        ("scope_capture", {"channels": ["CH4"]}),
        ("scope_setup_restore", None),
    ],
)
async def test_misplaced_setup_prefix(bench, name, args):
    async with bench() as r:
        if args is None:
            saved = await tool(r, "scope_setup_snapshot")
            args = {"setup_id": saved["setup"]["id"]}
        old, start = r.sim.connection, len(r.sim.log)
        r.tap.rewrite = lambda cmd: (
            (lambda raw: raw.replace(b"*RST;", b"*RST;:SET ", 1))
            if cmd == "SET?"
            else None
        )
        out = await r.client.call_tool(name, args)
        r.observer.check(args, out, name)
        sent = [
            e.detail["text"]
            for e in r.sim.log[start:]
            if e.kind == "command" and e.detail["connection"] == old
        ]
        assert sent[sent.index("SET?") + 1 :] == []
        assert out.is_error and len(r.events("reauthorize")) == 1


@pytest.mark.parametrize("prefix", [b"", b":SET "])
async def test_valid_setup_prefix(bench, prefix):
    async with bench() as r:
        r.tap.rewrite = lambda cmd: (
            (lambda raw: prefix + raw) if cmd == "SET?" else None
        )
        await screenshot(r)
        assert r.sent.index("SET?") < r.sent.index(START)


@pytest.mark.parametrize("query", [STATE, TRIGGER, f"{FORMAT}?", f"{INK}?"])
async def test_unread_screenshot_setting_stops_io(bench, query):
    async with bench() as r:
        connection = r.sim.connection
        if query in (STATE, TRIGGER):
            # These reads now follow any settings changes. Start at PNG/off
            # to exercise a garbled state reply with no write or setup save.
            r.sim.ink_saver = False
        else:
            r.sim.image_format = "BMP"
        r.reply(query, b"???", when=lambda: r.sim.connection == connection)
        await screenshot(r, refusal=query)
        quarantined(r, connection, query)
        assert START not in r.sent and "SET?" not in r.sent


@pytest.mark.parametrize(
    "setting,header", [(FORMAT, "SAVE:IMAGE:FILEFORMAT"), (INK, "HARDCOPY:INKSAVER")]
)
async def test_screenshot_put_back_not_confirmed_on_read_timeout(
    bench, setting, header
):
    async with bench() as r:
        r.sim.image_format = "BMP"
        connection = r.sim.connection
        r.after(f"{INK} ON", lambda: r.sim.reply_delay_s.update({header: 30}))
        await screenshot(r, refusal=f"{setting}?")
        quarantined(r, connection, f"{setting}?")
        assert START in r.sent and f"{FORMAT} BMP" in r.sent and f"{INK} ON" in r.sent


async def test_screenshot_refuses_mismatched_final_settings(bench):
    async with bench() as r:
        r.after(START, lambda: setattr(r.sim, "image_format", "BMP"))
        await screenshot(r, refusal="couldn't confirm")
        assert r.sim.image_format == "BMP" and r.sim.ink_saver


async def test_screenshot_refuses_ignored_inksaver_write(bench):
    async with bench() as r:
        r.sim.image_format = "BMP"
        r.tap.drop = lambda text: text == f"{INK} OFF"
        await screenshot(r, refusal="ink saver")
        assert START not in r.sent and r.sim.ink_saver
        assert f"{FORMAT} PNG" in r.sent and r.sim.image_format == "BMP"
