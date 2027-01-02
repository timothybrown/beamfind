"""What's said of how old a state is, and of an instrument that doesn't answer."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from beamfind import bench_tools
from beamfind.cli import render_safe
from beamfind.read_now import OnUsb
from beamfind.transports.base import TransportError
from beamfind.view import bench_view
from beamfind.words import clock_or_date
from beamfind.workers import Ours, UnitState
from tests import test_kept, test_restart_absent
from tests.conftest import FakeSysfs
from tests.instruments.test_owon_oel import ADAPTER as LOAD
from tests.test_restart_absent import a_timer, read_on
from tests.test_server import text

pytestmark = pytest.mark.anyio
bench = test_restart_absent.bench
rack = test_kept.rack


async def status(b) -> tuple[dict, dict]:
    """bench_status whole, and its instruments by name."""
    whole = (await b.client.call_tool("bench_status", {})).structured_content
    return whole, {unit["name"]: unit for unit in whole["units"]}


async def test_every_state_says_how_old_it_is(bench):
    async with bench.serving() as b:
        await read_on(b, "afg")
        _, units = await status(b)
        assert units["afg"]["outputs"]["CH1"] == "last_read_on"
        assert units["afg"]["found_on"] == ["CH1"]
        assert units["afg"]["said"] == "Answered 0 s ago: CH1 was on then."
        # The door's readers know one word only.
        assert bench_view(b.app, 0)["bench"]["on"] == [["afg", "CH1"]]
        # Something else is read, which says nothing of the output.
        b.clock.sleep(45)
        await b.call("command_query", instrument="afg", command="SOURCE1:FREQUENCY?")
        _, units = await status(b)
        was = f"CH1 was on at {clock_or_date(units['afg']['observed_at'])}."
        assert units["afg"]["said"] == f"Answered 0 s ago. {was}"
        b.clock.sleep(3800)
        whole, units = await status(b)
        ago = "Last answered 63 min ago."
        assert whole["now"] - units["afg"]["last_answered"] == 3800
        assert units["afg"]["said"] == f"{ago} {was} Nobody has asked since."
        assert units["scope"]["said"].endswith(" min ago. Nobody has asked since.")


def test_an_output_that_read_on_before_its_off_last_read_off():
    state = UnitState(name="load")
    state.read_outputs({"INPUT": "on"})
    state.read_outputs({"INPUT": "off"})
    state.end_item(1e9)
    assert bench_tools._history(state, "INPUT").startswith("off at ")


async def nothing(b):
    pass


async def left_by_an_earlier_run(b):
    b.app.workers["afg"].state.left_on = {"CH1": Ours(b.clock.wall())}


async def the_load_stays_on(b):
    b.press_on("load")
    b.tap.answers[LOAD.input] = [b"ON\n"]  # whatever it's told


async def half_an_answer_comes(b):
    b.tap.answers |= {LOAD.input: [b"O"], LOAD.identify: [b"O"]}


CALM = (
    "afg didn't answer at {0}. It's switched off or unplugged, which is normal if the user"
    " isn't using it. Its outputs are unknown, not off. Ask the user if you need it. The"
    " next call tries again."
)
STILL_ON = (
    " If its power is off, so is CH1. If only its cable is out, CH1 may still be on, and"
    " Beamfind can't turn it off. Ask the user to look."
)


@pytest.mark.parametrize(
    ("name", "before", "said"),
    [
        ("afg", nothing, CALM),
        ("load", nothing, CALM),
        ("load", half_an_answer_comes, None),
        (
            "afg",
            lambda b: read_on(b, "afg"),
            "afg stopped answering at {0}. CH1 was on at {1}." + STILL_ON,
        ),
        (
            "load",
            lambda b: read_on(b, "load"),
            "afg stopped answering at {0}. CH1 was on at {1}." + STILL_ON,
        ),
        (
            "afg",
            lambda b: a_timer(b, "afg"),
            "afg stopped answering at {0}." + STILL_ON,
        ),
        (
            "afg",
            left_by_an_earlier_run,
            "afg stopped answering at {0}. Beamfind turned CH1 on at {1}, before its last"
            " restart, and it hasn't read off since." + STILL_ON,
        ),
    ],
    ids=[
        "off",
        "load off",
        "load there",
        "on",
        "load on",
        "a timer",
        "left on by an earlier run",
    ],
)
async def test_an_instrument_that_is_off_is_no_fault_unless_it_was_on(
    bench, monkeypatch, name, before, said
):
    """The load's cable stays in, so only its silence shows that it's off."""
    if said is None:
        async with bench.serving() as b:
            await before(b)
            assert "switched off or unplugged" not in text(await b.call("load_status"))
            b.tap.answers.clear()
        return
    output = "INPUT" if name == "load" else "CH1"
    said = said.replace("afg", name).replace("CH1", output)
    async with bench.serving() as b:
        then = clock_or_date(b.clock.wall())
        await before(b)
        b.clock.sleep(300)
        if name == "load":
            LOAD.switch_off(b.sims[name])
        else:
            b.sims[name].gone = True
        for _ in range(2):  # the connection was open, and then it's opened again
            first, *rest = text(await b.call(f"{name}_status")).splitlines()
            now = clock_or_date(b.app.workers[name].state.no_answer_at)
            assert first == said.format(now, then)
            _, units = await status(b)
            assert units[name]["said"] == first
            assert set(units[name]["outputs"].values()) == {"unknown"}
            keys = b.app.drivers[name].panel_stop()
            notices = str(units[name]["notices"])
            if before is nothing:  # no panel keys, and no device nodes either
                assert not rest and keys not in notices
            else:
                assert str(rest).count(keys) == 1 and keys in notices
        if f"{output} was on" in said:  # which another failure doesn't take away
            taken = Mock(side_effect=TransportError("another program has it"))
            monkeypatch.setattr(b.app.workers[name], "_open_transport", taken)
            await b.call(f"{name}_status")
            _, units = await status(b)
            assert units[name]["said"].endswith(f"{output} was on at {then}.")
            monkeypatch.undo()


async def test_one_that_is_back_says_so_once(bench, tmp_path):
    async with bench.serving() as b:
        await b.lose("scope")
        since = clock_or_date(b.app.workers["scope"].state.health_since)
        b.clock.sleep(600)
        assert (await b.call("scope_status")).is_error
        b.sims["scope"].gone = False
        bus = FakeSysfs(tmp_path / "usb" / "sys")
        bus.add(1, "2-2", vid="0699", pid="03a4", product="MSO2024B")
        usb, b.app.scan_root = OnUsb(b.app), bus.root  # and nobody has asked it yet
        assert usb.names() == set()
        await usb._task
        assert usb.names() == {"scope"}
        state = b.app.workers["scope"].state
        state.missing = False  # as if it was there and couldn't be opened
        assert usb.names() == set()
        state.missing = True
        b.clock.sleep(10)  # nobody has looked for a while
        assert usb.names() == set()
        tried = clock_or_date(b.app.workers["scope"].state.no_answer_at)
        _, units = await status(b)
        said = f"scope didn't answer at {tried}. The next call tries again."
        assert units["scope"]["said"] == said
        b.app.scan_root = None
        back = (
            f"scope is back, after being off or unplugged since {since}. Its settings may"
            " be its power-on ones, and approvals for it have ended."
        )
        for times in (1, 0):
            result = await b.call("scope_status")
            assert result.structured_content["notes"].count(back) == times, text(result)
        assert usb.names() == set()


@pytest.mark.parametrize("how", ["gone", "part of the list unread", "a call runs"])
async def test_one_that_is_not_on_usb_is_said_to_be_off_only_if_that_is_sure(
    bench, tmp_path, how
):
    async with bench.serving() as b:
        await read_on(b, "afg")
        at = clock_or_date(b.app.workers["afg"].state.on_at["CH1"])
        b.clock.sleep(60)
        bus = FakeSysfs(tmp_path / "usb" / "sys")
        bus.add(0, "2-1")  # the supply
        on_a_network = {"usb_serial": "", "address": "192.0.2.9"}
        scope = b.app.workers["scope"]
        scope.unit = scope.unit.model_copy(update=on_a_network)
        b.app.scan_root = bus.root
        if how == "part of the list unread":
            bus.add(1, "2-2", vid="0699", pid="0349", serial=None)
        if how == "a call runs":
            b.app.workers["afg"].state.busy = "afg_status"
        _, units = await status(b)
        afg = units.pop("afg")
        gone = how == "gone"
        assert (
            afg["said"]
            == "afg isn't on USB now, so it's switched off or unplugged. Its"
            f" outputs are unknown. CH1 was on at {at}."
        ) is gone
        assert afg["outputs"] == {"CH1": "unknown" if gone else "last_read_on"}
        assert (afg["found_on"] == []) is gone and (afg["health"] == "absent") is gone
        b.app.workers["afg"].state.busy = None
        # The load's cable and the scope aren't in that list.
        assert {unit["health"] for unit in units.values()} == {"ok"}


@pytest.mark.parametrize(
    ("gone", "before", "said"),
    [
        (None, nothing, "Every output Beamfind could reach read off."),
        (
            "afg",
            nothing,
            "Every output Beamfind could reach read off. afg didn't answer: CH1 is unknown.",
        ),
        (
            "afg",
            the_load_stays_on,
            "load: INPUT is on. afg didn't answer: CH1 is unknown.",
        ),
        (
            "afg",
            lambda b: read_on(b, "afg"),
            (
                "Every output Beamfind could reach read off. afg didn't answer: CH1 is"
                " unknown. CH1 was on at {0}."
            ),
        ),
        (
            "afg",
            left_by_an_earlier_run,
            (
                "Every output Beamfind could reach read off. afg didn't answer: CH1 is"
                " unknown. Beamfind turned CH1 on at {0}, before its last restart, and it"
                " hasn't read off since."
            ),
        ),
        (
            "supply",
            nothing,
            (
                "Every output Beamfind could reach read off. Beamfind could not confirm"
                " that supply CH1, CH2, CH3, I1+I2 and V1+V2 are off. another program has it"
            ),
        ),
    ],
)
async def test_a_stop_says_first_what_is_on_and_names_what_it_did_not_reach(
    bench, monkeypatch, gone, before, said
):
    async with bench.serving() as b:
        said = said.format(clock_or_date(b.clock.wall()))
        await before(b)
        b.clock.sleep(300)
        if gone:
            b.sims[gone].gone = True
        if gone == "supply":
            taken = Mock(side_effect=TransportError("another program has it"))
            monkeypatch.setattr(b.app.workers[gone], "_open_transport", taken)
        result = (await b.call("bench_safe")).structured_content
        b.tap.answers.clear()
        assert result["said"] == said == render_safe(result).splitlines()[0]
        assert result["not_reached"] == [gone] * bool(gone)
        assert result["all_off"] is not bool(gone)
        monkeypatch.undo()


async def test_an_adapter_that_is_off_is_named_once_for_all_behind_it(rack):
    b = SimpleNamespace(client=rack.client)
    behind = ["counter", "crt", "dvm", "switch"]
    for name in behind:
        rack.app.sims[name].reachable = False
        rack.app.sims[name].hang_up()
    for name in ("counter", "dvm"):
        result = await rack.client.call_tool(f"{name}_status", {})
        at = clock_or_date(rack.app.workers[name].state.no_answer_at)
        address = rack.app.drivers[name].unit.address
        said = (
            f"The GPIB adapter at {address} didn't answer at {at}, so nothing behind it can"
            " be reached: counter, crt, dvm, switch. It may be switched off or unplugged."
        )
        assert text(result) == said
    whole, units = await status(b)
    assert [line for line in whole["notes"] if "GPIB adapter at" in line] == [said]
    for name in behind:
        assert "GPIB" not in units[name].get("said", ""), name
    rack.app.sims["switch"].reachable = True
    rack.clock.sleep(1)
    await rack.call("switch", "status")
    whole, _ = await status(b)
    assert "GPIB adapter at" not in str(whole["notes"])
