"""bench_identify: which instruments setup asks who they are, and which get nothing.

Each instrument is simulated and plugged in to a fake sysfs beside the bench's own, and
reached through the family's real transport. The simulated port stands in for the node.
"""

import asyncio
import errno
import json
import os
import re
import threading
import time
from functools import partial
from itertools import count
from pathlib import Path

import anyio
import pytest

from beamfind import daemon, setup_record, setup_tools
from beamfind.bench_tools import STATUS_READ_S
from beamfind.cli import render_status
from beamfind.config import ConfigError
from beamfind.doctor import _claims
from beamfind.instruments.base import OptionPair
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import Journal
from beamfind.sim.hp3488a import Sim3488A
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_spd import SimSiglentSPD
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.sim.usb import FIRST_DEVNUM, SIM_USB_PATH
from beamfind.sim.usbgpib import SimUsbGpib, SimUsbGpibPort
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.stores import PublishUncertain
from beamfind.transports import discovery, tek_afg
from beamfind.transports import usbgpib as usbgpib_wire
from beamfind.transports.base import TransportError
from tests.conftest import FakeClock, FakeSysfs, ScriptedDevice
from tests.test_adapter_asks import ADDRESS, LINK, SERIAL, behind_one, reachable
from tests.test_benchfile_units import example_path
from tests.test_first_contact import second_error
from tests.test_server import (
    WAIT_S,
    connected,
    new_session,
    settle,
    text,
    wait_for,
)
from tests.test_setup_tools import (
    SUPPLY2,
    bench_edits,
    cancel_from_inside,
    edit,
    edited,
    served,
    table,
    turn_on_ch1,
)

pytestmark = pytest.mark.anyio

SCOPE = {"vid": "0699", "pid": "03a4", "product": "MSO2024B"}
AFG = {"vid": "0699", "pid": "0349", "product": "AFG2021"}
RIGOL = {"vid": "1ab1", "pid": "09c4", "product": "DM3058 R0001", "serial": "R0001"}
SHARES_THE_SCOPES_IDS = """\
from beamfind.instruments.tek_mso2000 import TekMSO2000Family


class Mine(TekMSO2000Family):
    model = "mine"
"""

ASKS_AS_THE_SUPPLY_DOES = """\
from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.keithley2230 import Keithley2230


class Mine(Keithley2230):
    model = "mine"
    identity_sequence = IdentitySequence()
"""


def says(*fields):
    """An instrument that answers ``*IDN?`` with ``fields``. With none it's silent."""
    reply = [(", ".join(fields).encode() + b"\n", True)] if fields else []
    return ScriptedDevice({b"*IDN?\n": reply})


def supply(model="2230-30-1", serial="7000001", firmware="1.15-1.03"):
    return says("Keithley instruments", model, serial, firmware)


def new_supply(serial="7000001"):
    """The two-channel model, which is what ``NEW`` and ``SUPPLY2`` describe."""
    return supply("2220-30-1", serial)


NEW = {**SUPPLY2, "usb_serial": "A1", "instrument_serial": "7000001"}


class Bus(FakeSysfs):
    """A fake sysfs with a simulated instrument behind each node."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path / "sys")
        self.behind = {}
        self.as_it_opens = lambda: None
        monkeypatch.setattr(discovery, "FdKernelPort", self.open)
        monkeypatch.setattr(discovery, "UsbGpibPort", self.open)
        # The one wait that takes real time: for a reply an AFG may still owe.
        monkeypatch.setattr(tek_afg, "_SLOWEST_MS", 100)
        # Only Linux says which start of the computer this is.
        boot = tmp_path / "bus_boot"
        boot.write_text("this start of the computer")
        monkeypatch.setattr(setup_record, "BOOT_ID", boot)

    def open(self, node):
        self.as_it_opens()
        sim = self.behind[node]
        if isinstance(sim, SimUsbGpib):
            return SimUsbGpibPort(sim, sleep=time.sleep)
        sleep = time.sleep if isinstance(sim, SimTekAFG) else None
        return SimKernelPort(sim, sleep=sleep)

    def plug(self, minor, usb_path, sim, **ids):
        self.add(minor, usb_path, **ids)
        self.behind[Path(f"/dev/usbtmc{minor}")] = sim
        return sim

    def replug(self, minor, usb_path, sim, **ids):
        """Whatever is there is unplugged, and ``sim`` plugged in."""
        self.remove(minor, usb_path)
        return self.plug(minor, usb_path, sim, **ids)


@pytest.fixture
def bus(tmp_path, monkeypatch):
    return Bus(tmp_path, monkeypatch)


async def identify(client, *usb_paths):
    """bench_identify on what bench_scan finds at ``usb_paths``: each one's answer."""
    scanned = edited(await client.call_tool("bench_scan"))["devices"]
    named = [
        {"usb_path": found["usb_path"], "devnum": found["devnum"]}
        for path in usb_paths
        for found in scanned
        if found["usb_path"] == path
    ]
    result = await client.call_tool("bench_identify", {"devices": named})
    # In words a newcomer can use: no exception's class.
    assert not re.search(r"[a-z](Error|IO|Gone|Exceeded|Uncertain)\b", text(result))
    return edited(result)["devices"]


async def test_identify_asks_only_claimed_devices_outside_the_file(tmp_path, bus):
    path = example_path(tmp_path)
    folder = path.parent / "instruments"
    folder.mkdir()
    (folder / "mine.py").write_text(SHARES_THE_SCOPES_IDS)
    new = bus.plug(
        0, "2-1", supply("2220-30-1", firmware="1.01-1.20"), pid="2220", serial="A1"
    )
    # The bench's supply has this USB serial too, under other USB IDs.
    afg = SimTekAFG(serial="C000001")
    second_error("garbled")(afg)
    bus.plug(1, "2-2", afg, serial="1234567", **AFG)
    silent = {
        "2-3": bus.plug(2, "2-3", supply(), serial="A2"),  # not named
        "2-4": bus.plug(3, "2-4", supply()),  # the bench file's supply
        # Filed since the start, which asked it once.
        "2-5": bus.plug(4, "2-5", new_supply("7654321"), pid="2220", serial="7654321"),
        "2-6": bus.plug(5, "2-6", supply(), vid="ffff", serial="A3"),
        "2-7": bus.plug(6, "2-7", supply(), serial="A4", **SCOPE),
    }
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        edited(await edit(client, "supply2", after=SUPPLY2))
        found, generator, *others = await identify(
            client, "2-1", "2-2", "2-4", "2-5", "2-6", "2-7"
        )
        assert new.received == [b"*IDN?\n"]
        assert (found["outcome"], found["model"]) == ("identified", "2220-30-1")
        assert (found["tried_on_a_real_one"], found["product"]) == (False, "2230-30-1")
        assert found["channels"] == ["CH1", "CH2"]
        # What it gives to add it with is taken as it is. The AFG's wouldn't be.
        rest = {name: SUPPLY2[name] for name in found["add_also_needs"]}
        after = {**found["add"], **rest}
        edited(await edit(client, found["suggested_name"], after=after))
        assert (await table(client, "supply3"))["instrument_serial"] == "7000001"
        assert generator["add"] is None
        assert "supply already uses USB serial 1234567" in generator["notes"][-1]
        assert generator["outcome"] == "identified", generator["reason"]
        [error] = generator["errors_read_and_removed"]
        assert error.startswith("-113") and generator["channels"] == ["CH1"]
        assert "more may be there" in generator["notes"][0]
        assert found["errors_read_and_removed"] is None  # its list isn't read
        assert [name for name, sim in silent.items() if sim.received] == ["2-5"]
        assert silent["2-5"].received == [b"*IDN?\n"]
        assert {other["outcome"] for other in others} == {"not_asked"}
        for other, why in zip(
            others,
            ("of `supply`,", "of `supply2`,", "ffff:2230", "tek_mso2000 and mine"),
            strict=True,
        ):
            assert why in other["reason"]
        shown = edited(await client.call_tool("bench_log", {"limit": 200}))["records"]
        audited = [r for r in shown if r.get("unit") == "2-1"]
        assert [r["command"] for r in audited] == ["*IDN?"]
        assert audited[0]["session_id"] is not None


@pytest.mark.parametrize("ids", [("f4ec", "1430"), ("0483", "7540")])
async def test_an_instrument_is_known_by_either_pair_of_usb_ids(
    tmp_path, bus, monkeypatch, ids
):
    """By setup, the udev rule and the service. One with half of each is another."""
    path, clock = example_path(tmp_path), count()
    sims = [SimSiglentSPD("SPD3303X-E", clock=clock.__next__) for _ in range(3)]
    for n, (vid, pid) in enumerate([("0483", "1430"), ("f4ec", "7540"), ids]):
        bus.plug(n, f"2-{n + 1}", sims[n], vid=vid, pid=pid, serial="A1")
    find = partial(discovery.find_usbtmc, sysfs_root=bus.root, dev_root=bus.dev)
    monkeypatch.setattr(discovery, "find_usbtmc", find)
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        *others, found = await identify(client, "2-1", "2-2", "2-3")
        assert [other["outcome"] for other in others] == ["not_asked"] * 2
        assert found["model"] == "SPD3303X-E" and found["channels"] == ["CH1", "CH2"]
        limits = {name: {"volts": 6, "amps": 1} for name in found["channels"]}
        entry = found["add"] | {"limits": limits, "wiring_date": "2026-12-27"}
        entry |= {"wiring": dict.fromkeys(limits, "nothing")}
        refused = await edit(client, "new", after=entry)
        assert "nobody has confirmed" in text(refused), text(refused)
        edited(await edit(client, "new", after=entry | {"unconfirmed": True}))
        assert [[event.detail for event in sim.log] for sim in sims] == [
            [],
            [],
            ["*IDN?"],
        ]
        unit = app.file_config.units["new"]
        cls = app.driver_classes[unit.driver]
        assert cls.open_transport(unit).usb_path == "2-3"
        devices = edited(await client.call_tool("bench_scan"))["devices"]
        [scanned] = [found for found in devices if found["unit"] == "new"]
        assert "SPD3303X" in scanned["models"]
    claimed = _claims(tmp_path / "none")
    assert ids in claimed and ("0483", "1430") not in claimed


async def test_identify_never_asks_a_workers_device(tmp_path, bus):
    """A removed entry's worker runs until the restart, so it can't be added again before
    that, since nobody knows who it is. And a worker's device is known by its USB device,
    whatever serial its entry gives."""
    removed = bus.plug(0, "2-1", supply())
    # Where the simulated scope is, for its worker, but under another USB serial.
    ids = {**SCOPE, "serial": "A1", "devnum": FIRST_DEVNUM}
    opened = bus.plug(1, SIM_USB_PATH, supply(), **ids)
    path = example_path(tmp_path)  # where the scope has the supply's USB serial
    serial = 'usb_serial = "1234567"\n'
    path.write_text(path.read_text().replace(serial, serial.replace("1234567", "A9")))
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        before = await table(client, "supply")
        edited(await edit(client, "supply", before=before))
        # While the worker opens it, nobody waits for that.
        with app.device_locks.held(SIM_USB_PATH, FIRST_DEVNUM):
            asking = identify(client, "2-1", SIM_USB_PATH)
            answers = await asyncio.wait_for(asking, WAIT_S)
        assert [answer["outcome"] for answer in answers] == ["not_asked"] * 2
        assert "was `supply`, which was removed" in answers[0]["reason"]
        assert "`scope`" in answers[1]["reason"]
        again = await edit(client, "supply", after=before)
        assert again.is_error and "Restart Beamfind first" in text(again)
        assert "supply" not in app.file_config.units
        assert removed.received == opened.received == []


async def test_two_sessions_ask_a_silent_instrument_once(tmp_path, bus, monkeypatch):
    """The second waits for the first and then finds it isn't asked again. Meanwhile
    nothing else waits, though the disk is holding up the log of what was asked: not a
    stop, and not the reconnect of another instrument."""
    asked, release = threading.Event(), threading.Event()
    silent = bus.plug(0, "2-1", says(), serial="A1")
    append = Journal._append

    def stall(log, path, kind, build, **options):  # with that log's lock held
        if build().get("unit") == "2-1":
            asked.set()
            assert release.wait(2 * WAIT_S)
        append(log, path, kind, build, **options)

    monkeypatch.setattr(Journal, "_append", stall)
    other = new_session("session B")
    async with (
        served(example_path(tmp_path)) as (app, client),
        connected(app, "legacy", other) as second,
    ):
        app.scan_root = bus.root
        await settle(app)
        await turn_on_ch1(client)
        calls = []
        try:
            calls.append(asyncio.create_task(identify(client, "2-1")))
            await wait_for(asked.is_set)
            [scanned] = edited(await client.call_tool("bench_scan"))["devices"]
            assert "is asking it now" in scanned["note"]
            calls.append(asyncio.create_task(identify(second, "2-1")))
            await wait_for(lambda: app.calls["bench_identify"] == 2)
            generation = app.workers["scope"].state.generation
            app.sims["scope"].gone = True
            app.sims["scope"].gone = False
            for name in ("scope_status", "scope_status", "bench_safe"):
                result = await asyncio.wait_for(client.call_tool(name), WAIT_S)
            assert result.structured_content["all_off"] is True
            assert app.sims["supply"].live() == set()
            assert app.workers["scope"].state.generation > generation
            assert not any(call.done() for call in calls)
        finally:
            release.set()
        outcomes = [answer["outcome"] for call in calls for answer in await call]
        assert outcomes == ["no_answer", "not_asked"]
        assert silent.received == [b"*IDN?\n"]


REASONS = {
    "since the scan": "USB path 2-1 no longer has device 5",
    "as it opens": "USB path 2-1 no longer has device 5",
    "in use": "Nothing was sent to it: /dev/usbtmc0 is in use by another process.",
    "not allowed": "Beamfind's service isn't allowed to open it yet",
    "added": "of `supply2`, which is in the bench file",
    "frozen": "A change to the bench file didn't finish",
}


@pytest.mark.parametrize(
    ("when", "port"),
    [
        ("since the scan", "2-1"),
        ("as it opens", "2-2"),
        ("in use", "2-1"),
        ("not allowed", "2-1"),
        ("added", "2-1"),
        ("frozen", "2-1"),
        ("cancelled", "2-1"),
    ],
)
async def test_a_device_in_its_place_gets_nothing(when, port, tmp_path, bus):
    """Its node goes to the next instrument plugged in, on that port or another. Nor
    does ours, once another session has added it to the bench file, or a change to that
    file may have. When nothing was sent, whoever may be asked is asked at once."""
    ours = bus.plug(0, "2-1", supply(), serial="A1", devnum=5)
    other = supply(serial="7000002")

    def meanwhile():
        bus.as_it_opens = lambda: None
        if when == "in use":
            raise TransportError("/dev/usbtmc0 is in use by another process")
        if when == "not allowed":
            raise PermissionError(errno.EACCES, "Permission denied")
        if when == "added":
            # As by a private driver that lists no USB IDs, so the add asks nothing.
            app.scan_root, root = None, app.scan_root
            edited(anyio.from_thread.run(partial(edit, client, "supply2", after=NEW)))
            app.scan_root = root
            return None
        if when == "frozen":
            return app._freeze(OSError("the folder didn't sync"))
        if when == "cancelled":
            return cancel_from_inside(scope)
        bus.remove(0, "2-1")
        bus.plug(0, port, other, serial="A2", devnum=6)

    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        if when == "since the scan":
            meanwhile()
        else:
            bus.as_it_opens = meanwhile
        named = {"devices": [{"usb_path": "2-1", "devnum": 5}]}
        with anyio.CancelScope() as scope:
            result = edited(await client.call_tool("bench_identify", named))
            assert result["devices"][0]["outcome"] == "not_asked"
            assert REASONS[when] in result["devices"][0]["reason"]
        await wait_for(lambda: not app.calls["bench_identify"])
        assert ours.received == other.received == []
        [answer] = await identify(client, port)
        if when in ("added", "frozen"):
            assert answer["outcome"] == "not_asked" and ours.received == []
        else:
            assert answer["serial"] == ("7000001" if ours.received else "7000002")


@pytest.mark.parametrize("when", ["before its record", "as it opens"])
async def test_an_older_call_leaves_a_newer_instruments_record(when, tmp_path, bus):
    """While our call is under way, another instrument like ours is put on its port, is
    asked and stays silent. It gets no second question, now or later."""
    ours = bus.plug(0, "2-1", supply(), serial="A1", devnum=5)
    silent = says()
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        answers, begin = [], app.setup_record.begin

        def ask():
            bus.as_it_opens = lambda: None
            answers.extend(anyio.from_thread.run(identify, client, "2-1"))

        def meanwhile():
            app.setup_record.begin = begin
            bus.remove(0, "2-1")
            bus.plug(0, "2-1", silent, serial="A1", devnum=6)
            ask()

        def begin_late(*args, **more):
            meanwhile()
            bus.as_it_opens = ask  # if our call gets that far
            return begin(*args, **more)

        if when == "as it opens":
            bus.as_it_opens = meanwhile
        else:
            app.setup_record.begin = begin_late
        answers.extend(await identify(client, "2-1"))
        answers.extend(await identify(client, "2-1"))
        outcomes = [answer["outcome"] for answer in answers]
        assert outcomes == ["no_answer", "not_asked", "not_asked"]
        assert (ours.received, silent.received) == ([], [b"*IDN?\n"])


async def test_an_instrument_that_gave_no_full_answer_is_left_alone(
    tmp_path, bus, monkeypatch
):
    """Also after a restart or a crash, and one whose answer can't be used, until it's
    plugged in again or the computer restarts. It loses the record of who it was, which
    until then answers for it."""
    path = example_path(tmp_path)
    ids = {**SCOPE, "serial": "A1"}
    scope = bus.plug(0, "2-1", says("TEKTRONIX", "MSO2024B", "C1", "FV:v1.56"), **ids)
    unknown = bus.plug(1, "2-2", supply("2231A-30-3"), serial="A2")
    record = tmp_path / "state" / setup_record.RECORD_FILE
    boot = tmp_path / "boot"
    boot.write_text("this start of the computer")
    monkeypatch.setattr(setup_record, "BOOT_ID", boot)
    seen = []  # the scan's note on the scope, before each call

    async def ask(*expected):
        async with served(path) as (app, client):  # a restart each time
            app.scan_root = bus.root
            assert app.setup_record.path == record
            await settle(app)
            scanned = edited(await client.call_tool("bench_scan"))["devices"]
            seen.append(scanned[0]["note"])
            answers = await identify(client, "2-1", "2-2")
        assert tuple(answer["outcome"] for answer in answers) == expected
        return answers

    _, refused = await ask("identified", "not_usable")
    assert (refused["model"], refused["firmware"]) == ("2231A-30-3", "1.15-1.03")
    assert "bench_scan has a request for support" in refused["reason"]
    assert refused["serial"] is None and "C1" in record.read_text()
    again, _ = await ask("identified", "not_asked")
    assert again["serial"] == "C1" and scope.received == [b"*IDN?\n"]
    assert re.search(r"this at \d\d:\d\d. Nothing was sent now", again["notes"][0])
    assert "ask it who it is" in seen[0] and "sends it nothing" in seen[1]
    boot.write_text("the next start of the computer")  # with the devnums as before
    asking = []
    scope.handle = lambda _: asking.append(record.read_text())  # and no reply
    await ask("no_answer", "not_usable")
    kept = json.loads(record.read_text())["devices"]
    assert (kept["2-1"]["outcome"], kept["2-1"]["reply"]) == ("unanswered", None)
    said = kept["2-2"]
    assert (said["model"], said["firmware"]) == ("2231A-30-3", "1.15-1.03")
    assert "7000001" not in str(kept)
    boot.rename(tmp_path / "unread")  # which isn't another start
    await ask("not_asked", "not_asked")
    (tmp_path / "unread").rename(boot)
    # What a crash during the question leaves.
    kept["2-1"] = json.loads(asking[0])["devices"]["2-1"]
    record.write_text(json.dumps({"version": 1, "devices": kept}))
    crashed, _ = await ask("not_asked", "not_asked")
    assert "stopped while it was asking" in crashed["reason"]
    bus.replug(1, "2-2", unknown, serial="A2", devnum=99)
    await ask("not_asked", "not_usable")
    scope.stalled = False
    boot.write_text("another start of the computer")
    await ask("no_answer", "not_usable")
    assert len(asking) == 2 and unknown.received == [b"*IDN?\n"] * 4
    # With no start of the computer known, an answer stands for nothing later.
    boot.unlink()
    bus.replug(0, "2-1", scope, devnum=97, **ids)
    del scope.handle
    scope.stalled = False
    await ask("identified", "not_asked")
    await ask("identified", "not_asked")
    assert scope.received == [b"*IDN?\n"] * 3


@pytest.mark.parametrize(
    "fault",
    ["full disk", "folder not synced", "cut short", "version", "devices", "reply"],
)
async def test_nothing_is_asked_without_a_record(fault, tmp_path, bus, monkeypatch):
    """A record that can't be written, or one that can't be read or lacks a part, says
    nothing of who mustn't be asked. Nothing is left in it that says one was."""
    new = bus.plug(0, "2-1", supply(), serial="A1")
    write = setup_record.write_json_atomic

    def failing(path, value):
        if fault == "full disk":
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, value)
        raise PublishUncertain(path.name)

    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        await identify(client, "2-1")
        bus.replug(0, "2-1", new, serial="A1", devnum=99)
        record = app.setup_record.path
        before = record.read_text()
        if fault in ("full disk", "folder not synced"):
            monkeypatch.setattr(setup_record, "write_json_atomic", failing)
        elif fault == "cut short":
            record.write_text(before[:-9])
        else:
            kept = json.loads(before)
            for table in (kept, kept["devices"]["2-1"]):
                table.pop(fault, None)
            record.write_text(json.dumps(kept))
        [answer] = await identify(client, "2-1")
        assert answer["outcome"] == "not_asked"
        assert setup_record.RECORD_FILE in answer["reason"]
        assert new.received == [b"*IDN?\n"]
        if fault in ("full disk", "folder not synced"):
            assert record.read_text() == before


@pytest.mark.parametrize(
    ("usb_serial", "pid"), [(None, "2230"), ("A1", "2220"), ("A" * 65, "2230")]
)
async def test_instruments_with_one_usb_serial_are_kept_apart(
    usb_serial, pid, tmp_path, bus
):
    """And neither is offered with values that couldn't find it, or that the bench file
    can't hold."""
    silent = bus.plug(0, "2-1", says(), pid=pid, serial=usb_serial)
    bus.plug(1, "2-2", supply(), serial=usb_serial)
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        for expected in ("no_answer", "not_asked"):
            first, second = await identify(client, "2-1", "2-2")
            assert (first["outcome"], second["serial"]) == (expected, "7000001")
            assert "plug it in again. That's enough" in first["reason"]
            assert second["add"] is None and "can't be added" in second["notes"][-1]
        assert silent.received == [b"*IDN?\n"]


LEVELS = "limits.CH1 = { high = 1, low = -1, load = 50 }\nwiring.CH1 = 'nothing'\n"
AN_AFG = f"instrument_serial = 'C000001'\n{LEVELS}"
BY_GPIB = f"address = '192.0.2.9'\nlink = 'gpib0,9'\ngateway_serial = '1'\n{LEVELS}"
IS_IT, MAY_BE = "remove that entry and add it again", "has `gen` behind an adapter"


@pytest.mark.parametrize(
    ("filed", "ways", "says_it", "add"),
    [
        (f"{AN_AFG}usb_serial = 'A2'", ["adapter"], IS_IT, "so first"),
        (f"{AN_AFG}address = '192.0.2.9'", ["USB", "adapter"], IS_IT, "so first"),
        (BY_GPIB, ["USB", "network"], MAY_BE, "only once it has heard it"),
    ],
    ids=["by USB", "by its port", "by GPIB"],
)
async def test_setup_sees_one_that_is_in_the_file_by_another_link(
    filed, ways, says_it, add, tmp_path, bus, monkeypatch
):
    """Two entries for one instrument could undo each other's limits. ``add`` is why
    another one behind an adapter isn't taken."""
    bus.plug(0, "2-1", SimTekAFG(serial="C000001"), serial="A1", **AFG)
    b, path = behind_one(FakeClock()), example_path(tmp_path)
    entry = f"[units.gen]\ndriver = 'tek_afg'\nwiring_date = 2026-12-26\n{filed}\n"
    path.write_text(f"{path.read_text()}\n{entry}")
    says_who = b"TEKTRONIX,AFG2021,C000001,SCPI:99.0 FV:1.1.9\n"
    there = b.server.devices[LINK] = SimAnswerer({b"*IDN?\n": says_who})
    async with served(path) as (app, client):
        reachable(monkeypatch, b, app)
        app.scan_root = bus.root
        for way in ways:
            if way == "USB":
                [asked] = await identify(client, "2-1")
            else:
                call = {"address": ADDRESS, "driver": "tek_afg"}
                call |= setup_tools.network_words(app.driver_classes["tek_afg"], way)
                call |= {"link": LINK} if way == "adapter" else {}
                b.server.devices["inst0"] = b.adapter if way == "adapter" else there
                asked = edited(await client.call_tool("bench_identify_network", call))
            assert says_it in " ".join(asked["notes"]), asked
            assert (asked["add"] is None) is (says_it is IS_IT), asked
        after = {"driver": "tek_afg", "address": ADDRESS, "link": LINK}
        after |= {"gateway_serial": SERIAL, "wiring_date": "2026-12-26"}
        after |= {"limits": {"CH1": {"high": 1, "low": -1, "load": 50}}}
        after |= {"wiring": {"CH1": "nothing"}}
        shown = ["CH1 −1 V to +1 V at 50 Ω"]
        refused = await edit(client, "gen2", after=after, shown=shown)
        assert refused.is_error and add in text(refused), text(refused)


async def test_the_user_says_which_of_two_drivers_a_model_takes(
    tmp_path, bus, monkeypatch
):
    """The one with an option and the one without. They're one instrument's all the same."""
    pair = OptionPair("keithley2230", "mine", "Does it have the option?")
    monkeypatch.setattr(Keithley2230, "option_pair", pair)
    path = example_path(tmp_path)
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "mine.py").write_text(ASKS_AS_THE_SUPPLY_DOES)
    bus.plug(0, "2-1", new_supply(), serial="A1")
    async with served(path) as (app, client):
        app.scan_root = bus.root
        [asked] = await identify(client, "2-1")
        assert asked["add"] is not None
        question = asked["notes"][0]
        assert pair.ask in question and "mine, otherwise keithley2230" in question
        [other] = {pair.without, pair.with_it} - {asked["add"]["driver"]}
        edited(await edit(client, "supply2", after={**NEW, "driver": other}))
        bus.plug(1, "2-2", new_supply(), serial="A2")
        [again] = await identify(client, "2-2")
        assert again["add"] is None and "It's `supply2`" in " ".join(again["notes"])
    filed = path.read_text()
    again = filed[filed.index("[units.supply2]") :].replace(
        "units.supply2", "units.spare"
    )
    again = again.replace(f'"{other}"', f'"{asked["add"]["driver"]}"')
    again = again.replace('"A1"', '"A2"')
    path.write_text(f"{filed}\n{again}")
    with pytest.raises(ConfigError, match="supply2 and spare are the same instrument"):
        daemon.build_app(path, drivers_dir=folder, simulate=True)


async def test_the_scan_says_what_identify_would_do(tmp_path, bus, monkeypatch):
    """In identify's own words, opening nothing. A request for support, also after a
    restart, has what the instrument said and none of its serial numbers."""
    path = example_path(tmp_path)
    folder = path.parent / "instruments"
    folder.mkdir()
    (folder / "mine.py").write_text(SHARES_THE_SCOPES_IDS)
    sims = [
        bus.plug(0, "2-1", supply()),  # the bench file's
        bus.plug(1, "2-2", supply("2231A-30-3"), serial="A2"),
        bus.plug(2, "2-3", supply(), **RIGOL),
        bus.plug(3, "2-4", supply(), serial="A4"),  # its node is closed to us
        bus.plug(4, "2-5", supply(), serial="A5", **SCOPE),
        bus.plug(5, "2-6", supply(), serial="A6"),
    ]
    bus.set_attribute("2-3", "manufacturer", "RIGOL TECHNOLOGIES")
    bus.set_attribute("2-3", "product", "DM3058 r0001")
    bus.dev.mkdir()
    for minor in range(6):
        (bus.dev / f"usbtmc{minor}").touch()
    monkeypatch.setattr(setup_tools, "DEV_ROOT", bus.dev)
    monkeypatch.setattr(os, "access", lambda node, mode: node.name != "usbtmc3")
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await identify(client, "2-2")
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)

        def closed():
            raise PermissionError(errno.EACCES, "Permission denied")

        bus.as_it_opens = closed
        result = await client.call_tool("bench_scan")
        scanned, told = edited(result), text(result)
        *others, new = scanned["devices"]
        answers = await identify(client, "2-1", "2-2", "2-3", "2-4", "2-5")
    assert [d["note"] for d in others] == [answer["reason"] for answer in answers]
    assert all(d["note"] in told for d in (*others[1:], new))
    assert [d["can_be_asked"] for d in others] == [False] * 5
    assert [d["can_open"] for d in others] == [True, True, True, False, True]
    assert new["can_be_asked"] and "can ask it who it is" in new["note"]
    requests = [device["support_request"] for device in scanned["devices"]]
    assert [bool(r) for r in requests] == [False, True, True, False, False, False]
    refused, rigol = requests[1:3]
    assert "2231A-30-3" in refused and "1.15-1.03" in refused
    assert "7000001" not in refused and "A2" not in refused
    assert "1ab1:09c4" in rigol and "RIGOL TECHNOLOGIES, DM3058" in rigol
    assert "r0001" not in rigol.casefold()
    assert scanned["bench_file"].startswith("The bench file lists scope, supply")
    assert [len(sim.received) for sim in sims] == [0, 1, 0, 0, 0, 0]


async def test_a_tektronix_whose_usb_id_no_driver_has_may_be_an_afg3000(tmp_path, bus):
    """An AFG may give no name over USB, so only the user can say what it is."""
    unknown = says()
    bus.plug(0, "2-1", unknown, vid="0699", pid="034b", product="", serial="A1")
    bus.plug(1, "2-2", unknown, **RIGOL)
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        result = await client.call_tool("bench_scan")
        [afg, rigol] = edited(result)["devices"]
        [asked] = await identify(client, "2-1")
    for said in (afg["note"], text(result), asked["reason"]):
        assert "no driver for it (USB IDs 0699:034b)" in said
        assert "may be one of Tektronix's AFG3000 generators" in said
        assert "add the model from the front panel" in said
    assert "AFG3000" not in rigol["note"]
    for device in (afg, rigol):
        blank = "Maker and model on its front panel: (please fill in)"
        assert blank in device["support_request"].splitlines()
    assert not unknown.received


async def test_status_names_what_isnt_set_up_and_never_waits(
    tmp_path, bus, monkeypatch
):
    """From sysfs alone. When that can't be read or doesn't answer, the rest of the
    status comes as always."""
    sims = [
        bus.plug(0, "2-1", supply()),  # the bench file's
        bus.plug(1, "2-2", supply(), serial="A2"),
        bus.plug(2, "2-3", supply(), **RIGOL),  # no driver could set it up
    ]
    bus.set_attribute("2-2", "manufacturer", "Keithley")
    release = threading.Event()

    def stuck(*args, **kwargs):
        release.wait(2 * WAIT_S)
        return []

    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        try:
            for fault, says_so in (
                (None, "Found, not set up: Keithley 2230-30-1 (USB path 2-2)."),
                ("unreadable", "couldn't read the USB details of 1 instrument."),
                ("stuck", "didn't answer within"),
            ):
                if fault == "unreadable":
                    (bus.bus_devices / "2-2" / "idVendor").write_bytes(b"\xff")
                elif fault == "stuck":
                    monkeypatch.setattr(setup_tools, "list_usbtmc", stuck)
                began = time.monotonic()
                status = edited(await client.call_tool("bench_status"))
                assert time.monotonic() - began < STATUS_READ_S
                assert says_so in status["not_set_up"]
                assert status["not_set_up"] in render_status(status)
                assert "2-1" not in status["not_set_up"]
                assert "2-3" not in status["not_set_up"]
                assert {unit["health"] for unit in status["units"]} == {"ok"}
                assert not [line for line in status["notices"] if "USB" in line]
        finally:
            release.set()
    assert not any(sim.received for sim in sims)


# bench_file_edit, adding a USB instrument


@pytest.mark.parametrize("asked", [True, False])
async def test_an_add_that_isnt_what_the_instrument_says_is_refused(
    asked, tmp_path, bus, monkeypatch
):
    """Both values are named, and nothing is written or journaled. The right entry goes in
    as it was approved. The instrument is asked once in all."""
    path = example_path(tmp_path)
    original = path.read_bytes()
    new = bus.plug(0, "2-1", new_supply(), pid="2220", serial="A1")
    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        if asked:
            await identify(client, "2-1")
            with monkeypatch.context() as faulty:  # one driver doesn't stop the scan
                faulty.setattr(Keithley2230, "found_identity", lambda reply: 1 / 0)
                [seen] = edited(await client.call_tool("bench_scan"))["devices"]
                assert "ask it who it is" in seen["note"]
        else:  # through a driver that came since the start, for the same USB IDs
            folder = path.parent / "instruments"
            folder.mkdir()
            (folder / "mine.py").write_text(ASKS_AS_THE_SUPPLY_DOES)
            refused = await edit(client, "supply2", after={**NEW, "driver": "mine"})
            assert refused.is_error and "bench_restart" in text(refused)
            assert new.received == []
        three = await table(client, "supply")  # a three-channel model's
        for wrong, *named in (
            ({"instrument_serial": "7000002"}, "'7000002'", "7000001"),
            ({k: three[k] for k in ("limits", "wiring")}, "CH3", "2220-30-1"),
            ({"usb_serial": "A9"}, "A9", "plugged in"),
        ):
            refused = await edit(client, "supply2", after={**NEW, **wrong})
            assert refused.is_error and "bench file is unchanged" in text(refused)
            assert [value in text(refused) for value in named] == [True, True], wrong
            assert "Not yet checked" not in text(refused)
            assert "the bench file names" not in text(refused)
        assert (path.read_bytes(), bench_edits(app)) == (original, [])
        assert app.waiting_for_restart == []
        edited(await edit(client, "supply2", after=NEW))
        added = await table(client, "supply2")
        assert {name: added[name] for name in NEW} == NEW
        assert new.received == [b"*IDN?\n"]


async def test_an_add_asks_an_instrument_plugged_in_since(tmp_path, bus, monkeypatch):
    """Another one is in its place, with its USB serial. One of another kind that comes
    as the add is about to ask gets nothing, though it has the same number. Another call
    can change limits while the add waits for its answer. Errors that the question took
    out of an AFG's list are given, also when the add is refused."""
    path = example_path(tmp_path)
    ids = {**AFG, "serial": "A1"}
    bus.plug(0, "2-1", SimTekAFG(serial="C000001"), **ids)
    after = {
        "driver": "tek_afg",
        "usb_serial": "A1",
        "instrument_serial": "C000001",
        "wiring_date": "2026-12-20",
        "wiring": {"CH1": "scope CH1", "TRIGGER_OUT": "nothing"},
        "limits": {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}},
    }
    shown = ["CH1 \u22120.5 V to +1 V at High Z"]

    async def add(client, serial):
        entry = {**after, "instrument_serial": serial}
        call = {"instrument": "afg2", "after": entry, "shown": shown, "reason": "new"}
        return await client.call_tool("bench_file_edit", call)

    lowered = []
    supplied, ask = supply(), setup_tools._ask_to_add

    def swapped(*args):
        bus.replug(0, "2-1", supplied, devnum=94, serial="A1")
        return ask(*args)

    async with served(path) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        await identify(client, "2-1")
        bus.replug(0, "2-1", SimTekAFG(), devnum=94, **ids)
        with monkeypatch.context() as as_it_asks:
            as_it_asks.setattr(setup_tools, "_ask_to_add", swapped)
            refused = await add(client, "C000001")
        assert refused.is_error and "another instrument now" in text(refused)
        assert supplied.received == []
        for devnum, serial in ((95, "C000001"), (96, "C000002")):
            other = SimTekAFG(serial="C000002")
            other.handle(b"NONSENSE\n")
            bus.replug(0, "2-1", other, devnum=devnum, **ids)
            lower = {"limits": {"CH1": {"volts": 100 - devnum}}}

            def meanwhile(lower=lower):
                bus.as_it_opens = lambda: None
                call = partial(client.call_tool, "supply_limits_lower", lower)
                lowered.append(anyio.from_thread.run(call))

            bus.as_it_opens = meanwhile
            result = await add(client, serial)
            assert not lowered.pop().is_error
            assert "-113" in text(result) and "removed these" in text(result)
            assert result.is_error is (serial == "C000001"), text(result)
            if result.is_error:
                assert "found 'C000002'. Beamfind read" in text(result)
                assert not bench_edits(app)
        assert app.file_config.units["supply"].limits["CH1"]["volts"] == 4
        assert app.file_config.units["afg2"].instrument_serial == "C000002"


async def test_an_instrument_that_gave_no_answer_cant_be_added(tmp_path, bus):
    """Not after a restart either, nor through a driver that setup can't ask through: its
    worker would ask it again. One that such a driver is for, and that never was silent,
    is added as before, and the result says that nothing checked it, unless it has said
    who it is."""
    path = example_path(tmp_path)
    ids = {"vid": SCOPE["vid"], "pid": SCOPE["pid"]}
    silent = bus.plug(0, "2-1", says(), serial="A1", **ids)
    other = bus.plug(1, "2-2", says(), serial="A2", **ids)
    known = says("TEKTRONIX", "MSO2024B", "C3", "FV:v1.56")
    bus.plug(2, "2-3", known, serial="A3", **ids)
    record = tmp_path / "state" / setup_record.RECORD_FILE
    entry = {
        "driver": "tek_mso2000",
        "usb_serial": "A1",
        "instrument_serial": "C1",
        "wiring_date": "2026-12-20",
        "wiring": {},
    }
    for when in ("first", "restarted", "not alike", "crashed"):
        if when == "not alike":
            folder = path.parent / "instruments"
            folder.mkdir()
            (folder / "mine.py").write_text(SHARES_THE_SCOPES_IDS)
        elif when == "crashed":  # while it was asking
            record.write_text(record.read_text().replace("unanswered", "asking"))
        async with served(path) as (app, client):
            app.scan_root = bus.root
            await settle(app)
            if when == "first":
                await identify(client, "2-3")
            for _ in range(2):
                refused = await edit(client, "scope2", after=entry)
                assert refused.is_error and "unplug its USB cable" in text(refused)
                assert "USB is its remote interface" in text(refused)
                assert "by hand" not in text(refused)
            assert silent.received == [b"*IDN?\n"] and not bench_edits(app)
            if when == "crashed":
                answered = {**entry, "usb_serial": "A3"}
                wrong = await edit(client, "scope2", after=answered)
                assert wrong.is_error and "found 'C3'" in text(wrong)
                unchecked = {**entry, "usb_serial": "A2"}
                added = edited(await edit(client, "scope2", after=unchecked))
                assert "didn't check" in added["notes"][0]
    assert other.received == []


CHIP = "GPIB_09_0123456789ABCDEF0123"


def usbgpib(bus, serial=CHIP, maker="XyphroLabs", caps="1", vid="03eb"):
    """A UsbGpib with an HP 3488A at address 9."""
    there = {9: Sim3488A(time.monotonic)}
    sim = SimUsbGpib(there, clock=time.monotonic)
    ids = {"vid": vid, "pid": "2065", "serial": serial, "product": "GpibUsb"}
    bus.plug(0, "2-1", sim, **ids)
    (bus.bus_devices / "2-1" / "manufacturer").write_text(f"{maker}\n")
    interface = bus.bus_devices / "2-1:1.0"
    (interface / "device_capabilities").write_text(f"{caps}\n")
    return sim


async def ask_behind(client, driver):
    named = {"usb_path": "2-1", "devnum": 10}
    named |= {} if driver is None else {"driver": driver}
    result = await client.call_tool("bench_identify", {"devices": [named]})
    return edited(result)["devices"][0]


async def test_behind_a_usbgpib_the_driver_that_the_call_names_is_asked_for(
    tmp_path, bus, monkeypatch
):
    monkeypatch.setattr(usbgpib_wire, "SEND_S", 0.4)
    sim = usbgpib(bus)
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        [found] = edited(await client.call_tool("bench_scan"))["devices"]
        assert "address 9" in found["note"] and found["support_request"] is None
        for driver in (None, "hp66xx", "nothing"):
            asked = await ask_behind(client, driver)
            assert asked["outcome"] == "not_asked" and not sim.told, asked
        # A wrong one gets its own question, and can be put right without a replug. A 3488A
        # sends an empty line then.
        assert (await ask_behind(client, "hp34401a"))["outcome"] == "not_usable"
        said = await ask_behind(client, "hp3488a")
        assert [message for _, message in sim.heard] == [b"*IDN?\n", b"ID?\n"]
        entry = {"driver": "hp3488a", "usb_serial": CHIP, "link": "gpib0,9"}
        assert said["add"] == entry and said["serial"] is None and not sim.clears
        log = edited(await client.call_tool("bench_log", {"limit": 20}))["records"]
        sent = [r["command"] for r in log if r.get("unit") == "2-1"]
        assert sent == [usbgpib_wire.OPENING, "*IDN?", usbgpib_wire.OPENING, "ID?"]
        after = entry | {"wiring_date": "2026-12-30"}
        for wrong, why in (
            ({"link": "gpib0,8"}, "is at gpib0,9"),
            ({"driver": "tek_tds", "wiring": {}}, "only once it has said"),
        ):
            refused = await edit(client, "gpib", after=after | wrong)
            assert why in text(refused)
        edited(await edit(client, "gpib", after=after))
        assert "are on one Us" in text(await edit(client, "other", after=after))
        moved = {"before": {"link": "gpib0,9"}, "after": {"link": "gpib0,8"}}
        assert "remove it and add it" in text(await edit(client, "gpib", **moved))


@pytest.mark.parametrize(
    ("how", "why"),
    [
        ({"serial": "HP3488A"}, "has AutoID on"),
        ({"serial": CHIP[:20]}, "a short USB serial number"),
        ({"maker": "Somebody"}, "isn't a UsbGpib"),
        ({"caps": "0"}, "older than V2.0"),
        ({"vid": "05e6"}, "leave out driver"),
    ],
)
async def test_an_adapter_that_isnt_right_gets_nothing(tmp_path, bus, how, why):
    sim = usbgpib(bus, **how)
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        asked = await ask_behind(client, "hp3488a")
        assert asked["outcome"] == "not_asked" and why in asked["reason"]
        [found] = edited(await client.call_tool("bench_scan"))["devices"]
        assert not found["can_be_asked"] or how.keys() & {"maker", "caps"}
    assert not sim.told and not sim.heard and not sim.aborts
