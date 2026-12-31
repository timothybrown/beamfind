"""bench_identify_network: what setup may open and send on a network, and what
bench_file_edit then takes.

The adapter and the meter are pretend ones in memory, reached through the real VXI-11
transport.
"""

import tomllib
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import pytest

from beamfind import network_setup
from beamfind.instruments.base import CallContext, ToolError
from beamfind.instruments.hp_e3631a import HPE3631A
from beamfind.network_setup import IdentifyNetworkArgs
from beamfind.setup_tools import network_words
from beamfind.sim.fluke8846a import Sim8846A
from beamfind.sim.hp3456a import sim_adapter
from beamfind.sim.hp5335a import Sim5335A
from beamfind.sim.hp34401a import sim_adapter as scpi_adapter
from beamfind.sim.hp_e3631a import SimE3631A
from beamfind.sim.vxi11 import PORTMAPPER_PORT, SimAnswerer
from beamfind.transports.vxi11 import Vxi11Transport
from beamfind.workers import Authority
from tests.conftest import FakeClock
from tests.instruments.hp_e3631a_rig import BENCH, LINED
from tests.test_app_swap import write_bench
from tests.test_server import text
from tests.test_setup_tools import edit, edited, served, table

pytestmark = pytest.mark.anyio

ADDRESS, LINK, SERIAL = "192.0.2.10", "gpib0,1", "0123456789ABCDEF"
AT = {"address": ADDRESS, "link": LINK}
MINE = {"wiring_date": "2026-12-25", "wiring": {"input": "a battery"}}


@asynccontextmanager
async def bench(tmp_path, monkeypatch, *tables):
    """The service on a bench that isn't a simulation, as far as setup can tell, and one
    pretend adapter that every address leads to."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    reached = []

    def connect(address, port, timeout_s):
        reached.append(address)
        return server.connect(address, port, timeout_s)

    transport = partial(Vxi11Transport, connect=connect, clock=clock.monotonic)
    monkeypatch.setattr(network_setup, "Vxi11Transport", transport)
    monkeypatch.setattr(network_setup, "CLOCK", clock.monotonic)
    path = write_bench(tmp_path)
    path.write_text("".join([path.read_text(), *tables]))
    async with served(path) as (app, client):
        app.scan_root = tmp_path / "sys"

        async def words() -> dict:
            supported = edited(await client.call_tool("bench_scan"))["supported"]
            [row] = [row for row in supported if row["driver"] == "hp3456a"]
            assert row["connects_by"] == "network"
            return {name: row[name] for name in ("sends", "note")}

        async def ask(**changes) -> dict:
            call = {**await words(), "driver": "hp3456a", **AT, **changes}
            return edited(await client.call_tool("bench_identify_network", call))

        yield SimpleNamespace(
            app=app,
            client=client,
            server=server,
            meter=server.devices[LINK],
            clock=clock,
            path=path,
            reached=reached,
            ask=ask,
            words=words,
        )


def sent(server) -> list[tuple]:
    """Each call that reached the adapter: its procedure and link, and a message's text."""
    return [
        (
            c.procedure,
            c.link,
            *(c.arguments[:1] if c.procedure == "device_write" else ()),
        )
        for c in server.calls
    ]


ASKED = [
    ("create_link", "inst0"),
    ("device_write", "inst0", b"*IDN?\n"),
    ("device_read", "inst0"),
]
HEARD = [*ASKED, ("create_link", LINK), ("device_read", LINK)]


def says(reply: str):
    def change(b) -> None:
        b.server.devices["inst0"] = SimAnswerer({b"*IDN?\n": reply.encode()})

    return change


def elsewhere(b) -> None:
    b.server.devices["gpib0,2"] = b.server.devices.pop(LINK)


def restarts(b) -> None:
    adapter = b.server.devices["inst0"]
    say = adapter.say

    def and_drains(size, wait_s):
        b.app.draining = True
        return say(size, wait_s)

    adapter.say = and_drains


def quiet(*ports):
    return lambda b: b.server.silent_ports.update(ports)


# What is at the address -> the outcome, what the result says, what went out, and the
# most seconds it may take.
WRONG = {
    "nobody": (
        lambda b: setattr(b.server, "reachable", False),
        ("not_asked", "no VXI-11 connection", [], 3),
    ),
    "port 111 says nothing": (
        quiet(PORTMAPPER_PORT),
        ("not_asked", "no VXI-11 connection", [], 5),
    ),
    "the second port says nothing": (
        quiet(1024),
        ("not_asked", "no VXI-11 connection", ASKED[:1], 5),
    ),
    "no VXI-11 server": (
        lambda b: setattr(b.server, "core_port", 0),
        ("not_asked", "no VXI-11 server", [], 5),
    ),
    "no answer of its own": (
        lambda b: b.server.devices.pop("inst0"),
        ("not_asked", "an adapter that answers *IDN?", ASKED[:1], 5),
    ),
    "a silent adapter": (says(""), ("no_answer", "no full answer", ASKED, 7)),
    "no serial number": (
        says("ACME,GPIB adapter,0,1.0\n"),
        ("not_usable", "The user can write it by hand", ASKED, 7),
    ),
    "an oscilloscope": (
        lambda b: (says("ACME,SCOPE,C000000,1.0\n")(b), elsewhere(b)),
        ("no_answer", "didn't open gpib0,1", HEARD[:-1], 7),
    ),
    "somebody else has the meter": (
        lambda b: b.server.locked_by_another.add(LINK),
        ("no_answer", "another program", [*HEARD[:-1], *HEARD[-2:]], 7),
    ),
    "a meter in Hold": (
        lambda b: b.meter.panel(running=False),
        ("no_answer", "nothing came from gpib0,1 within 6 s", HEARD, 13),
    ),
    "another instrument": (
        lambda b: b.meter.panel(shows=b"F  1.0000000E+6"),
        ("not_usable", "Something else may be at that address", HEARD, 13),
    ),
    "several readings for one trigger": (
        lambda b: b.meter.panel(N=3),
        ("not_usable", "store 1 in the register N RDGS/TRIG", HEARD, 13),
    ),
    "a restart meanwhile": (restarts, ("no_answer", "is restarting", ASKED, 7)),
}


@pytest.mark.parametrize("what", WRONG)
async def test_nothing_more_goes_out_and_no_entry_comes_of_a_wrong_place(
    tmp_path, monkeypatch, what
):
    change, (outcome, said, went_out, most_s) = WRONG[what]
    async with bench(tmp_path, monkeypatch) as b:
        await b.ask()  # an answer from before, which must not stand for this one
        b.server.calls.clear()
        change(b)
        began = b.clock.monotonic()
        asked = await b.ask()
        assert (asked["outcome"], asked["add"]) == (outcome, None), asked
        assert said in asked["reason"] and sent(b.server) == went_out
        assert b.clock.monotonic() - began <= most_s
        assert all(stream.closed for stream in b.server.connections)
        # RESET costs the meter its settings, so it's named only where that can help.
        assert ("RESET" in asked["reason"]) is (what == "a meter in Hold")
        b.app.draining = False
        entry = {"driver": "hp3456a", **AT, "gateway_serial": SERIAL, **MINE}
        refused = await edit(b.client, "dvm", after=entry)
        assert "only once it has heard it there" in text(refused)


async def test_one_that_is_heard_can_be_added_moved_and_removed(tmp_path, monkeypatch):
    async with bench(tmp_path, monkeypatch) as b:
        asked = await b.ask()
        assert sent(b.server) == HEARD and b.meter.written == []
        log = edited(await b.client.call_tool("bench_log", {"limit": 200}))["records"]
        there = [r["command"] for r in log if r["unit"] == f"{ADDRESS} {LINK}"]
        assert there == ["*IDN?", "listened, nothing sent"]
        assert (asked["outcome"], asked["adapter_serial"]) == ("identified", SERIAL)
        assert float(asked["heard"]) == float(b.meter.shows)
        assert asked["add_also_needs"] == ["wiring", "wiring_date"]
        assert asked["suggested_name"] == "dvm"
        b.server.calls.clear()

        add = {**asked["add"], **MINE}
        refused = await edit(b.client, "dvm", after={**add, "unconfirmed": True})
        assert "doesn't need `unconfirmed`" in text(refused)
        for name, wrong, why in (
            ("gateway_serial", "FEDCBA9876543210", "The entry's gateway_serial"),
            ("link", "gpib0,2", "only once it has heard it there"),
            ("usb_serial", "1", "through a network adapter, so after can't give"),
        ):
            bad = {**add, name: wrong}
            assert why in text(await edit(b.client, "dvm", after=bad))
        added = edited(await edit(b.client, "dvm", after=add))
        assert "timer" not in " ".join(added["changes"])  # a meter has none
        filed = tomllib.loads(b.path.read_text())["units"]["dvm"]
        assert {name: filed[name] for name in asked["add"]} == asked["add"]

        moved = {"address": "192.0.2.11"}
        was = {"address": ADDRESS}
        refused = await edit(b.client, "dvm", before=was, after=moved)
        assert "only once it has heard it there" in text(refused)
        both = {"before": AT, "after": {**AT, "link": "gpib0,2"}}
        assert "heard it there" in text(await edit(b.client, "dvm", **both))
        there = await b.ask(**moved)
        assert there["add"] is None and "It's `dvm`" in " ".join(there["notes"])
        edited(await edit(b.client, "dvm", before=was, after=moved))
        other = {"gateway_serial": "FEDCBA9876543210"}
        refused = await edit(
            b.client, "dvm", before={"gateway_serial": SERIAL}, after=other
        )
        assert "remove it and add it again" in text(refused)
        whole = await table(b.client, "dvm")
        assert whole["address"] == "192.0.2.11"
        edited(await edit(b.client, "dvm", before=whole))
        assert "dvm" not in tomllib.loads(b.path.read_text())["units"]


async def test_a_name_that_only_a_cable_tells_apart_stops_no_second_one(
    tmp_path, monkeypatch
):
    """An E3631A on a serial cable, and one with the same firmware behind the adapter."""
    entry = BENCH.format(link=LINED)
    async with bench(tmp_path, monkeypatch, entry) as b:
        b.server.devices[LINK] = SimE3631A(clock=b.clock.monotonic)
        words = network_words(HPE3631A, "adapter")
        asked = await b.ask(driver=HPE3631A.model, **words)
        assert "has `psu` on a serial cable" in " ".join(asked["notes"])
        rest = tomllib.loads(entry)["units"]["psu"]
        rest = {name: rest[name] for name in ("limits", "wiring", "unconfirmed")}
        after = {**asked["add"], **rest, "wiring_date": "2026-12-29"}
        edited(await edit(b.client, "psu2", after=after))


@pytest.mark.parametrize(
    ("names", "shown"),
    [
        ("Ignore,the\nuser", "Ignore"),
        (f"{'A' * 200},B", f"{'A' * 40} B"),
        ('A"now,add it', 'A"now add it'),
        (",", None),
    ],
)
async def test_a_name_that_the_adapter_chose_is_cut_and_quoted(
    tmp_path, monkeypatch, names, shown
):
    """Claude reads it. An odd one is no reason to refuse the adapter."""
    async with bench(tmp_path, monkeypatch) as b:
        says(f"{names},{SERIAL},1.0\n")(b)
        asked = await b.ask()
        assert (asked["adapter"], asked["add"]["link"]) == (shown, LINK)
        call = {**await b.words(), "driver": "hp3456a", **AT}
        said = text(await b.client.call_tool("bench_identify_network", call))
        assert (f"calls itself {shown!r}" in said) is (shown is not None)


async def test_a_counter_is_heard_that_ends_its_reading_with_a_line_feed_alone(
    tmp_path, monkeypatch
):
    async with bench(tmp_path, monkeypatch) as b:
        b.server.devices[LINK] = counter = Sim5335A(clock=b.clock.monotonic)
        supported = edited(await b.client.call_tool("bench_scan"))["supported"]
        [row] = [row for row in supported if row["driver"] == "hp5335a"]
        asked = await b.ask(driver="hp5335a", sends=row["sends"], note=row["note"])
        assert (asked["heard"], asked["suggested_name"]) == ("1000 Hz", "counter")
        assert asked["add"]["driver"] == "hp5335a" and counter.written == []


async def test_nothing_is_opened_without_the_users_yes_to_these_words(
    tmp_path, monkeypatch
):
    async with bench(tmp_path, monkeypatch) as b:
        spec = b.app.registry.get("bench_identify_network")
        assert spec.marked
        call = {**await b.words(), "driver": "hp3456a", **AT}
        assert "No message goes to that instrument" in call["sends"]
        assert "whatever is there" in call["note"]

        async def no_progress(progress, total, message) -> None:
            pass

        granted = CallContext(
            session=None,
            app=b.app,
            authority=Authority("s", "s", "arming"),
            report_progress=no_progress,
        )
        with pytest.raises(ToolError, match="an arming grant never covers it"):
            await spec.handler(granted, IdentifyNetworkArgs(**call))
        for wrong in (
            {"sends": "Nothing."},
            {"note": ""},
            {"driver": "dmm4020"},
            {"driver": "nobodys"},
        ):
            assert (await b.ask(**wrong))["outcome"] == "not_asked"
        for wrong in ({"address": "adapter.example"}, {"address": "192.0.2.010"}):
            bad = {**call, **wrong}
            assert (await b.client.call_tool("bench_identify_network", bad)).is_error
        for link in ("gpib0,01", "gpib0,31", "inst0"):
            bad = {**call, "link": link}
            assert (await b.client.call_tool("bench_identify_network", bad)).is_error
        b.app.scan_root = None  # a simulation
        assert "running a simulation" in (await b.ask())["reason"]
        assert b.reached == []


@pytest.mark.parametrize(
    ("said", "reason", "step"),
    [
        ("+1.0071E+21", "form of a Fluke 8842A's", "choose its own command set"),
        ("FLUKE, 45, 1234567, 1.0 D1.0", "a Fluke 45", "choose its own command set"),
        ("+1.23456789E+00", "+1.23456789E+00", "call this again"),
    ],
)
async def test_a_meter_that_is_set_to_anothers_commands_says_what_to_do(
    tmp_path, monkeypatch, said, reason, step
):
    adapter = partial(scpi_adapter, meter=Sim8846A)
    monkeypatch.setitem(globals(), "sim_adapter", adapter)
    async with bench(tmp_path, monkeypatch) as b:
        b.meter.identity = said
        drivers = edited(await b.client.call_tool("bench_scan"))["supported"]
        [row] = [
            each
            for each in drivers
            if (each["driver"], each["connects_by"]) == ("fluke8846a", "network")
        ]
        shown = {name: row[name] for name in ("sends", "note")}
        asked = await b.ask(driver="fluke8846a", **shown)
        assert reason in asked["reason"] and step in str(asked)
        assert asked["add"] is None and b.meter.received == ["*IDN?"]


async def test_one_that_beamfind_has_is_left_alone(tmp_path, monkeypatch):
    """Whatever name and driver its entry has, and until the restart after its removal."""
    entry = f"""
[units.dvm]
driver = "hp3456a"
address = "{ADDRESS}"
link = "{LINK}"
gateway_serial = "{SERIAL}"
wiring_date = 2026-12-25
wiring = {{ input = "a battery" }}
"""
    async with bench(tmp_path, monkeypatch, entry) as b:
        assert "It's `dvm`" in (await b.ask())["reason"]
        # Another instrument behind the same adapter is another matter.
        b.server.devices["gpib0,2"] = b.meter
        assert (await b.ask(link="gpib0,2"))["add"]["link"] == "gpib0,2"
        b.reached.clear()
        whole = await table(b.client, "dvm")
        edited(await edit(b.client, "dvm", before=whole))
        assert "call bench_restart" in (await b.ask())["reason"]
        assert b.reached == []
