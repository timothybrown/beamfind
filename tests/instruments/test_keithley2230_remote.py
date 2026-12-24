"""The 2230 stays in remote while a session holds it (Task 31; Design 5.2, the
user's, 2026-12-11): the takeover check, the hand-back, and the user's Menu key.

Task 15's rig: a real InstrumentWorker running Keithley2230 over a UsbtmcTransport
reading blind, around a SimKernelPort and a Sim2230 (10 Ω on CH1) on one fake clock.
``rig.hold`` is what the App's ``hold`` would say; a takeover lands in
``rig.takeovers`` and turns it ``"taken_back"``, as the App's leases would.

Bench facts the check relies on (docs/Instruments.md, bench run 1 and Task 30): in
local mode ``INSTRUMENT:SELECT`` is refused with -200 and changes nothing, while
``SYSTEM:ERROR?`` still answers; the owner's test of 2026-12-11: the Menu key returns
the panel to local, and nothing else on the panel works in remote.
"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
import test_keithley2230_base as base
from conftest import LIMITS_2220, WIRING_2220, set_up
from test_keithley2230_base import ALL_OFF, WAIT_S, is_write, panel_on, wait_until

from beamfind import bench_tools
from beamfind.command_tools import CommandArgs, _command_set
from beamfind.instruments import keithley2230 as k2230
from beamfind.instruments.base import CallContext, ToolError
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.leases import UNUSABLE_FILE, UNUSABLE_FILE_CAUSE
from beamfind.sim.keithley2230 import SAVE_DELAY_S, Sim2230
from beamfind.transports.base import AmbiguousIO, DeviceGone
from beamfind.workers import TAKEN_BACK, TREATED_AS_TAKEN_BACK, Health
from tests.output_audit import check_off

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]

make_rig = base.make_rig  # Task 15's rig fixture

CONFIGURE = {"channels": {"CH1": {"volts": 1.0, "amps": 0.2}}}
# The takeover check on a unit left in remote with CH2 selected.
CHECK_CH2 = ["SYSTEM:ERROR?", "INSTRUMENT:SELECT CH2", "SYSTEM:ERROR?"]


async def held_rig(make, *, live=False, **options):
    """A rig after a held write: the panel selected CH2 and, if ``live``, turned CH1
    on; then a session's configure while ``rig.hold`` is "held"."""
    rig = make(**options)
    await rig.initialize()
    rig.sim.panel_select("CH2")
    if live:
        panel_on(rig.sim, "CH1")
    rig.hold = "held"
    args = {"channels": {"CH2": {"volts": 2.0}}} if live else CONFIGURE
    await rig.call("configure", args)
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    return rig


async def idle(rig) -> None:
    """Wait until the worker has nothing queued or running, without an item of our
    own (which would read the error queue)."""
    await wait_until(lambda: rig.state.queued == 0 and rig.state.busy is None)


def test_menu_is_the_local_key():
    # The owner's test, 2026-12-11: Menu returns the 2230 to local mode.
    assert Keithley2230.local_key == "Menu"


async def test_held_write_stays_in_remote(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_select("CH2")
    rig.hold = "held"
    mark = len(rig.sim.received)
    await rig.call("configure", CONFIGURE)
    assert (rig.sim.remote, rig.sim.selected) == (True, "CH2")
    assert "SYSTEM:LOCAL" not in rig.sent_since(mark)
    assert rig.state.remote == "held"
    assert rig.sim.channels["CH1"].volts == 1.0


async def test_free_sequences_return_to_local(make_rig):
    rig = make_rig()
    await rig.initialize()
    assert rig.state.remote == "local"
    for tool, arguments in [
        ("status", {}),
        ("configure", CONFIGURE),
        ("output_off", {}),
    ]:
        mark = len(rig.sim.received)
        result = await rig.call(tool, arguments)
        if tool == "output_off":
            check_off(rig.sim, result.outputs)
        assert (rig.sim.remote, rig.state.remote) == (False, "local"), tool
        assert [m for m in rig.sent_since(mark) if is_write(m)][-1] == "SYSTEM:LOCAL"


async def test_a_held_unit_is_checked_before_remote(make_rig):
    """The takeover check comes first. Ruling R76 (D5, amending Task 31's step):
    once it has passed, the framing goes on in the remote mode it proved, with no
    SYSTEM:REMOTE, which would undo a Menu press made since; the drain follows."""
    rig = await held_rig(make_rig)
    mark = len(rig.sim.received)
    await rig.call("configure", CONFIGURE)
    sent = rig.sent_since(mark)
    assert sent[:4] == [*CHECK_CH2, "SYSTEM:ERROR?"]
    assert "SYSTEM:REMOTE" not in sent
    assert rig.takeovers == []
    assert (rig.sim.remote, rig.state.remote) == (True, "held")


async def test_menu_then_write_is_refused_and_remote_not_taken_back(make_rig):
    rig = await held_rig(make_rig)
    rig.sim.press_menu()
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert caught.value.what.startswith(TAKEN_BACK)
    assert "bench_reclaim" in caught.value.next_step
    sent = rig.sent_since(mark)
    assert "SYSTEM:REMOTE" not in sent
    assert [m for m in sent if is_write(m)] == ["INSTRUMENT:SELECT CH2"]
    assert rig.sim.remote is False
    [(unit, detail)] = rig.takeovers
    assert unit == "supply" and "-200" in detail
    assert rig.state.remote == "local"
    assert rig.sim.channels["CH1"].volts == 1.0


async def test_menu_then_output_is_the_users_stop(make_rig):
    """Review Focus 8 at the driver: CH1 live from the panel, a held write, then
    the user presses Menu and Output; supply_output_off still turns off and
    verifies, and records the takeover."""
    rig = await held_rig(make_rig, live=True)
    assert rig.sim.live() == {"CH1"}
    rig.sim.press_menu()
    rig.sim.panel_press_output()
    assert rig.sim.live() == set()
    report = await rig.call("output_off")
    check_off(rig.sim, report.outputs)
    assert report.outputs == ALL_OFF
    await rig.settle()  # a stop answers before it records the takeover
    assert len(rig.takeovers) == 1
    assert rig.sim.remote is False
    status = await rig.call("status")
    assert all(c.live == "off" for c in status.channels.values())
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert len(rig.takeovers) == 1


async def test_while_taken_back_writes_send_nothing_and_turning_off_dips(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.hold = "taken_back"
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert "supply_output_off" in caught.value.next_step
    assert rig.sent_since(mark) == []  # not even the worker's error read
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    report = await rig.call("output_off")
    check_off(rig.sim, report.outputs)
    assert report.outputs["CH1"] == "off"
    assert rig.sim.live() == set()
    writes = [m for m in rig.sent_since(mark) if is_write(m)]
    assert writes[0] == "SYSTEM:REMOTE" and writes[-1] == "SYSTEM:LOCAL"
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


@pytest.mark.parametrize("menu", [False, True])
async def test_hand_back_checks_then_goes_local(make_rig, menu):
    rig = await held_rig(make_rig)
    if menu:
        rig.sim.press_menu()
    mark = len(rig.sim.received)
    rig.hold = "free"
    assert await asyncio.to_thread(rig.worker.request_hand_back)
    await idle(rig)
    sent = rig.sent_since(mark)
    if menu:
        assert len(rig.takeovers) == 1
        assert sent == CHECK_CH2  # nothing more: no SYSTEM:REMOTE, no error read
    else:
        assert rig.takeovers == []
        # Then the worker's own error read.
        assert sent == [*CHECK_CH2, "SYSTEM:LOCAL", "SYSTEM:ERROR?"]
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert not await asyncio.to_thread(rig.worker.request_hand_back)


async def test_power_cycle_while_held_is_a_takeover_and_a_replug_is_not(make_rig):
    rig = await held_rig(make_rig)
    # A replug: the supply stayed powered, so it is still in remote.
    rig.sim.gone = True
    with pytest.raises(DeviceGone):
        await rig.call("status")
    assert rig.state.remote == "held"  # a fault changes no record
    rig.sim.gone = False
    mark = len(rig.sim.received)
    await rig.call("status")
    assert rig.takeovers == []
    assert "*IDN?" in rig.sent_since(mark)  # it reopened
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    # A power cycle: it comes back in local mode. The settings were saved first: the
    # save delay isn't the point.
    generation = rig.state.generation
    rig.clock.now += SAVE_DELAY_S + 0.5
    rig.sim.power_cycle()
    await rig.call("status")
    assert rig.state.generation == generation + 1
    [(_, detail)] = rig.takeovers
    assert "-200" in detail
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


async def test_start_up_leaves_local_even_while_held(make_rig):
    rig = make_rig()
    rig.hold = "held"
    rig.sim.remote = True  # a crash left it in remote
    await rig.initialize()
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert rig.takeovers == []


async def test_lost_reply_while_held_then_menu_is_seen_by_bench_safe(make_rig):
    """The brief loses OUTPUT?'s reply, but since rulings R67/R69/R71 a reply lost
    after this framing's proven INSTRUMENT:COMBINE? (NONE, fw 1.15-1.03) is
    recovered by a clear. The mode read's own reply is lost here instead: no
    evidence, so it quarantines, as the brief means it to."""
    rig = await held_rig(make_rig, live=True)
    rig.sim.ignore_next("INSTRUMENT:COMBINE?")
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.call("configure", CONFIGURE)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    sent = rig.sent_since(mark)
    assert sent[-1] == "INSTRUMENT:COMBINE?"
    assert "SYSTEM:LOCAL" not in sent
    assert rig.state.remote == "held"
    rig.sim.press_menu()
    report = await rig.bench_safe()
    check_off(rig.sim, report.outputs)
    assert report.outputs["CH1"] == "off"
    assert rig.sim.live() == set()
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert rig.state.health is Health.OK
    await idle(rig)  # bench_safe answers before the worker records the takeover.
    assert len(rig.takeovers) == 1


async def test_recovery_under_a_hold_returns_to_local(make_rig):
    """A held write loses a reply after this framing's proven mode read: R67 lets
    recovery clear (CH1 live), and recovery's own reads end in local mode, as the
    worker's own I/O never keeps remote for a hold."""
    rig = await held_rig(make_rig, live=True)
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("configure", {"channels": {"CH2": {"volts": 3.0}}})
    assert rig.state.health is Health.OK
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert rig.takeovers == []


async def test_bench_safe_on_a_quarantined_held_unit_returns_to_local(make_rig):
    """bench_safe on a quarantined unit (emergency_off, which identifies the 2230
    itself) checks for a takeover first, then turns off and hands the panel back,
    even while a session holds it."""
    rig = await held_rig(make_rig, live=True)
    rig.sim.ignore_next("INSTRUMENT:COMBINE?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    mark = len(rig.sim.received)
    report = await rig.bench_safe()
    check_off(rig.sim, report.outputs)
    assert report.outputs == ALL_OFF
    sent = rig.sent_since(mark)
    start = sent.index("*IDN?") + 1  # after the clear and the identity check
    assert sent[start : start + 4] == [*CHECK_CH2, "SYSTEM:ERROR?"]
    assert "SYSTEM:REMOTE" not in sent  # R76 (D5): the check proved remote
    assert rig.takeovers == []
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert rig.state.health is Health.OK


class MenuBefore(Sim2230):
    """The user presses Menu just before the 2230 takes the next message starting
    with ``menu_before`` (then Output too, with ``and_output``: the user's stop);
    with ``lose_next``, the reply to the next such query is then lost too."""

    menu_before: bytes | None = None
    and_output = False
    lose_next: str | None = None

    def handle(self, message):
        if self.menu_before is not None and message.strip().startswith(
            self.menu_before
        ):
            self.menu_before = None
            self.press_menu()
            if self.and_output:
                self.panel_press_output()
            if self.lose_next is not None:
                self.ignore_next(self.lose_next)
        super().handle(message)


async def test_menu_before_combine_then_lost_reply_quarantines_without_clear(make_rig):
    """Ruling R72: a combine mode read while the unit was actually in local mode
    never counts as R67 evidence. Menu just before INSTRUMENT:COMBINE?, then the
    remote proof's reply is lost: no clear with CH1 live, quarantined."""
    rig = await held_rig(make_rig, live=True, sim_class=MenuBefore)
    rig.sim.menu_before = b"INSTRUMENT:COMBINE?"
    rig.sim.lose_next = "SYSTEM:ERROR?"
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO, match="SYSTEM:ERROR"):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.live() == {"CH1"}
    sent = rig.sent_since(mark)
    assert sent == [
        *CHECK_CH2,
        "SYSTEM:ERROR?",
        "INSTRUMENT:COMBINE?",
        "*CLS",
        "SYSTEM:ERROR?",
    ]


async def test_menu_during_the_framing_is_a_takeover(make_rig):
    """Menu after the takeover check passed, before the remote proof: the proof
    fails, which on a held unit only the Menu key explains. A write is refused as
    taken back, with nothing written."""
    rig = await held_rig(make_rig, sim_class=MenuBefore)
    rig.sim.menu_before = b"*CLS"
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert caught.value.what.startswith(TAKEN_BACK)
    assert len(rig.takeovers) == 1
    writes = [m for m in rig.sent_since(mark) if is_write(m)]
    assert writes == ["INSTRUMENT:SELECT CH2", "*CLS", "SYSTEM:LOCAL"]
    assert rig.sim.channels["CH1"].volts == 1.0
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


class MenuAfter(Sim2230):
    """The user presses Menu just after the 2230 has handled the ``count``-th
    message from now that starts with ``prefix`` (``menu_after``)."""

    menu_after: tuple[bytes, int] | None = None

    def handle(self, message):
        super().handle(message)
        if self.menu_after is not None and message.startswith(self.menu_after[0]):
            prefix, count = self.menu_after
            self.menu_after = (prefix, count - 1) if count > 1 else None
            if count == 1:
                self.press_menu()


async def test_a_read_after_a_passing_check_says_what_was_sent(make_rig):
    """Ruling R78 (the re-review's Opus N2): a read on a held unit whose takeover
    check passed sends no SYSTEM:REMOTE, so when Menu then makes its remote proof
    fail, the error doesn't claim one was sent."""
    rig = await held_rig(make_rig, sim_class=MenuAfter)
    rig.sim.menu_after = (b"SYSTEM:ERROR?", 2)
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("status")
    assert "SYSTEM:REMOTE" not in rig.sent_since(mark)
    error = caught.value
    assert "after the takeover check passed" in error.what
    assert "SYSTem:REMote" not in error.what and "SYSTEM:REMOTE" not in error.tried
    assert len(rig.takeovers) == 1


async def test_menu_after_a_passing_takeover_check_is_a_takeover(make_rig):
    """Ruling R76 (D5), the final review's interleaving (F3): Menu after the
    takeover check has passed (its second SYSTEM:ERROR?) and before the next
    command. Nothing takes remote back, so the remote proof fails: the write is
    refused as taken back, with nothing written."""
    rig = await held_rig(make_rig, sim_class=MenuAfter)
    rig.sim.menu_after = (b"SYSTEM:ERROR?", 2)
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert rig.sim.menu_after is None  # Menu was pressed
    assert caught.value.what.startswith(TAKEN_BACK)
    [(_, detail)] = rig.takeovers
    assert "*CLS was refused" in detail
    sent = rig.sent_since(mark)
    assert sent[:3] == CHECK_CH2
    assert "SYSTEM:REMOTE" not in sent
    assert not any(m.startswith("VOLTAGE ") for m in sent)
    assert rig.sim.channels["CH1"].volts == 1.0
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


# Backlog 4 (the re-review's Opus N3 and Sol 2): a turn-off that meets the Menu key
# during its own framing, after its takeover check passed, enters remote once more.

# The framing's own reads, from its drain to its remote proof, on a unit whose
# error queue is empty.
PROOF = ["SYSTEM:ERROR?", "INSTRUMENT:COMBINE?", "*CLS", "SYSTEM:ERROR?"]
# A Menu press, just before the mode read or just before *CLS.
MENU_AT = pytest.mark.parametrize(
    "menu_at", [b"INSTRUMENT:COMBINE?", b"*CLS"], ids=["the mode read", "the proof"]
)
TURN_OFFS = pytest.mark.parametrize("turn_off", ["output_off", "bench_safe"])
# What a turn-off writes once it is in remote, beside the selections.
TURN_OFF_WRITES = {
    "*CLS",
    "OUTPUT OFF",
    "CHANNEL:OUTPUT OFF",
    "OUTPUT:ENABLE 0",
    "SYSTEM:LOCAL",
}


async def turned_off(rig, turn_off: str):
    """supply_output_off (no channels), or bench_safe's own item on a healthy unit
    (make_safe); then a settle, by which bench_safe's takeover is recorded (it
    waits until the item has answered: ruling R73, M1)."""
    if turn_off == "bench_safe":
        report = await base.bench_safe_item(rig)
    else:
        report = await rig.call("output_off")
    await rig.settle()
    return report


@MENU_AT
@TURN_OFFS
async def test_a_turn_off_re_enters_remote_after_menu_in_its_framing(
    make_rig, turn_off, menu_at
):
    """CH1 live from the panel on a held unit. The user presses Menu after the
    turn-off's takeover check has passed, so its remote proof fails: a takeover,
    recorded. The turn-off then enters remote once more (recorded "unknown",
    SYSTEM:REMOTE, the drain, the mode read and the proof again), turns CH1 off and
    verifies it, and returns to local. The takeover stands: the next write is
    refused as taken back, with nothing sent."""
    rig = await held_rig(make_rig, live=True, sim_class=MenuBefore)
    assert rig.sim.live() == {"CH1"}
    rig.sim.menu_before = menu_at
    mark = len(rig.sim.received)
    report = await turned_off(rig, turn_off)
    assert rig.sim.menu_before is None  # Menu was pressed
    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set()
    assert rig.sim.measured("CH1")[0] < k2230.OFF_VOLTS
    [(_, detail)] = rig.takeovers
    assert "*CLS was refused" in detail
    sent = rig.sent_since(mark)
    assert sent.count("SYSTEM:REMOTE") == 1
    remote = sent.index("SYSTEM:REMOTE")
    assert sent[:remote] == [*CHECK_CH2, *PROOF]
    assert sent[remote + 1 : remote + 5] == PROOF
    # Backlog 4's review (Opus M3): after the re-entry, only turn-off traffic.
    writes = [m for m in sent[remote + 1 :] if is_write(m)]
    others = [
        m
        for m in writes
        if not m.startswith("INSTRUMENT:SELECT ") and m not in TURN_OFF_WRITES
    ]
    assert others == [], writes
    assert writes[-1] == "SYSTEM:LOCAL"
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert rig.sent_since(mark) == []


@TURN_OFFS
async def test_a_turn_off_re_enters_remote_only_once(make_rig, turn_off):
    """The re-entry is made once per framing: Menu pressed again at its own proof
    fails the turn-off as before backlog 4 (bench_safe's tool then reports every
    output unknown), and the next call turns it off."""

    class MenuTwice(Sim2230):
        presses = 0  # Menu before each of the next ``presses`` *CLS

        def handle(self, message):
            if self.presses and message.strip() == b"*CLS":
                self.presses -= 1
                self.press_menu()
            super().handle(message)

    rig = await held_rig(make_rig, live=True, sim_class=MenuTwice)
    rig.sim.presses = 2
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await turned_off(rig, turn_off)
    assert "didn't enter remote mode again" in caught.value.what
    await rig.settle()
    assert rig.sim.presses == 0
    sent = rig.sent_since(mark)
    assert sent.count("SYSTEM:REMOTE") == 1
    assert not any(m.endswith(" OFF") for m in sent)
    assert rig.sim.live() == {"CH1"}
    assert len(rig.takeovers) == 1
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    report = await turned_off(rig, turn_off)
    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set()


async def test_a_read_after_menu_in_its_framing_still_fails_once(make_rig):
    """Only a turn-off re-enters remote (backlog 4's scope): a read whose remote
    proof fails after its takeover check passed records the takeover and fails, as
    before; the next one reads (on the unit now taken back)."""
    rig = await held_rig(make_rig, sim_class=MenuBefore)
    rig.sim.menu_before = b"*CLS"
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("status")
    assert "after the takeover check passed" in caught.value.what
    assert "SYSTEM:REMOTE" not in rig.sent_since(mark)
    assert len(rig.takeovers) == 1
    status = await rig.call("status")
    assert status.channels["CH1"].volts_set == 1.0
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


async def test_unverified_selection_hands_back(make_rig):
    rig = await held_rig(make_rig)

    def sequence(ctx):
        with rig.driver.write_sequence(ctx):
            rig.driver._select(ctx, "CH1")
            rig.sim.garble_next("INSTRUMENT:SELECT?")

    mark = len(rig.sim.received)
    await rig.run(sequence)
    assert "SYSTEM:LOCAL" in rig.sent_since(mark)
    assert rig.state.remote == "local"
    assert rig.sim.remote is False


# Fix round 1 (ruling R73)


async def test_menu_during_a_held_body_is_not_lost(make_rig):
    """C1: the user presses Menu while a held configure's body has moved the selection
    (CH2 to CH1). Its after-read fails in local mode, and end_write's restore can't
    put CH2 back; its takeover check, before any SYSTEM:LOCAL, records the takeover,
    so the next write is refused and nothing takes remote back."""
    rig = await held_rig(make_rig, sim_class=MenuBefore)  # CH1 1 V, the panel on CH2
    rig.sim.menu_before = b"VOLTAGE "
    mark = len(rig.sim.received)
    with pytest.raises(ToolError):
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    [(_, detail)] = rig.takeovers
    assert "-200" in detail
    sent = rig.sent_since(mark)
    assert "SYSTEM:LOCAL" not in sent
    assert sent[-3:] == ["SYSTEM:ERROR?", "INSTRUMENT:SELECT CH2", "SYSTEM:ERROR?"]
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", {"channels": {"CH1": {"volts": 3.0}}})
    assert caught.value.what.startswith(TAKEN_BACK)
    assert rig.sent_since(mark) == []
    assert rig.sim.remote is False
    assert rig.sim.channels["CH1"].volts == 1.0


async def test_the_users_stop_during_a_held_body_with_an_output_on(make_rig):
    """C1, the user's whole stop action (How We Work: "Menu first, then Output")
    pressed mid-body, with CH1 live from the panel: recorded as a takeover."""
    rig = make_rig(sim_class=MenuBefore)
    await rig.initialize()
    rig.sim.panel_select("CH1")
    panel_on(rig.sim, "CH1")
    rig.hold = "held"
    await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    rig.sim.menu_before, rig.sim.and_output = b"VOLTAGE ", True
    with pytest.raises(ToolError):
        await rig.call("configure", {"channels": {"CH2": {"volts": 3.0}}})
    assert len(rig.takeovers) == 1
    assert rig.sim.live() == set()
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    with pytest.raises(ToolError, match=TAKEN_BACK):
        await rig.call("configure", {"channels": {"CH2": {"volts": 3.0}}})
    assert rig.sim.channels["CH2"].volts == 2.0


def lost_reply_in_a_framing(rig, before=None):
    """A read framed as turning off, in which ``before(ctx)`` runs after the remote
    proof, then OUTPUT?'s reply is lost."""

    def sequence(ctx):
        with rig.driver.write_sequence(ctx, turning_off=True):
            if before is not None:
                before(ctx)
            rig.sim.ignore_next("OUTPUT?")
            ctx.query("output.state")

    return sequence


async def live_rig(make, **options):
    rig = make(**options)
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    return rig


async def test_r67_evidence_stands_with_no_sign_of_local_mode(make_rig):
    # The control for the three below: fw 1.15-1.03 identified, NONE proven, and
    # nothing since: R67 lets recovery clear with CH1 live.
    rig = await live_rig(make_rig)
    with pytest.raises(AmbiguousIO):
        await rig.run(lost_reply_in_a_framing(rig), writes=False)
    assert rig.state.health is Health.OK
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]


async def test_r67_evidence_dropped_on_a_selection_that_doesnt_confirm(make_rig):
    """I1: Menu after the proof, then a selection: refused in local mode, it doesn't
    confirm. The framing goes on (it turns off, R36(c)); a reply lost later
    quarantines, with no clear."""
    rig = await live_rig(make_rig)

    def before(ctx):
        rig.sim.press_menu()
        with pytest.raises(ToolError, match="didn't take the channel selection"):
            rig.driver._select(ctx, "CH2")
        rig.sim.remote = True  # back in remote: the sign alone decides

    with pytest.raises(AmbiguousIO):
        await rig.run(lost_reply_in_a_framing(rig, before), writes=False)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.live() == {"CH1"}


async def test_r67_evidence_dropped_on_a_200_after_the_proof(make_rig):
    """I1: a -200 read from the error queue after the proof (the 2230's refusal in
    local mode) withdraws the evidence."""
    rig = await live_rig(make_rig)

    def before(ctx):
        rig.sim.errors.append('-200, "Execution error"')
        assert ctx.query("system.error").startswith("-200")

    with pytest.raises(AmbiguousIO):
        await rig.run(lost_reply_in_a_framing(rig, before), writes=False)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []


async def test_r67_evidence_dropped_after_a_failed_takeover_check(make_rig):
    """I1: the user pressed Menu (a takeover); the read framing that found it enters
    remote again and proves it, but the user is at the panel: a reply lost later in
    that framing quarantines, with no clear."""
    rig = await held_rig(make_rig, live=True)
    rig.sim.press_menu()
    with pytest.raises(AmbiguousIO):
        await rig.run(lost_reply_in_a_framing(rig), writes=False)
    assert len(rig.takeovers) == 1
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.live() == {"CH1"}


async def test_an_off_reading_before_a_sign_of_local_mode_licenses_no_clear(
    make_rig,
):
    """Final review F5's sibling path (backlog 2): a sign of local mode drops the off
    reading, as it drops R67's evidence. A held output_off reads every output off;
    just before its last reading, the user presses Menu, then Output with CH1
    enabled. end_write's selection restore, refused in local mode, is the sign; the
    takeover check after it loses its first reply. Recovery quarantines, and never
    clears with CH1 live."""
    rig = await held_rig(make_rig, sim_class=MenuBefore)  # the panel on CH2
    rig.sim.panel_enable("CH1", True)
    rig.sim.menu_before, rig.sim.and_output = b"MEASURE:CURRENT? CH3", True
    rig.sim.lose_next = "SYSTEM:ERROR?"
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.sim.clear_log == []
    sent = rig.sent_since(mark)
    assert sent[-3:] == ["INSTRUMENT:SELECT CH2", "INSTRUMENT:SELECT?", "SYSTEM:ERROR?"]
    assert "SYSTEM:LOCAL" not in sent
    assert rig.sim.live() == {"CH1"}
    assert rig.state.health is Health.QUARANTINED


async def test_a_reopened_held_unit_whose_set_up_fails_ends_in_local(make_rig):
    """I2: after a replug of a held unit, on_connect fails without a fault, so no
    hand-back can run on that connection: the read that reopened it, and on_connect's
    own framing, end in local even though a session still holds the unit."""
    rig = await held_rig(make_rig)
    rig.sim.gone = True
    with pytest.raises(DeviceGone):
        await rig.call("status")
    rig.sim.gone = False
    real = rig.driver._install_cap

    def broken(ctx, name, snap):
        raise RuntimeError("a driver bug in on_connect")

    rig.driver._install_cap = broken
    try:
        await rig.call("status")  # read-only: it goes on past the failed set-up
    finally:
        rig.driver._install_cap = real
    assert rig.worker._on_connect_done is False
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert rig.takeovers == []


async def test_a_failed_return_to_local_leaves_unknown_for_the_hand_back(make_rig):
    """I2: a free framing records "unknown" before SYSTEM:REMOTE. If end_write then
    fails before SYSTEM:LOCAL (a bug in its selection restore, not a transport
    fault), that record has the worker hand the unit back."""
    rig = make_rig()
    await rig.initialize()
    assert rig.state.remote == "local"

    def sequence(ctx):
        with rig.driver.write_sequence(ctx):
            rig.driver._select(ctx, "CH3")  # the restore will be due

            def broken(ctx, channel):
                raise RuntimeError("a driver bug in clean-up")

            rig.driver._select = broken

    try:
        with pytest.raises(RuntimeError, match="clean-up"):
            await rig.run(sequence)
    finally:
        del rig.driver._select
    await idle(rig)
    assert rig.sim.received[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]  # the hand-back
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


async def test_the_check_counts_only_a_drain_that_reached_0(make_rig):
    """I2: the takeover check's drain stops at a reply that isn't an error entry;
    then even a final 0 isn't proof the 2230 is still in remote (the brief)."""
    rig = await held_rig(make_rig)
    rig.sim.garble_next("SYSTEM:ERROR?")
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    [(_, detail)] = rig.takeovers
    assert "didn't empty" in detail


async def test_a_free_framing_lost_mid_body_is_not_held(make_rig):
    """I2: a framing with no hold records "unknown", never "held", so a fault
    mid-body leaves no takeover check due."""
    rig = make_rig()
    await rig.initialize()

    def sequence(ctx):
        with rig.driver.write_sequence(ctx):
            rig.sim.gone = True
            ctx.query("output.state")

    try:
        with pytest.raises(DeviceGone):
            await rig.run(sequence)
    finally:
        rig.sim.gone = False
    assert rig.state.remote == "unknown"


@pytest.mark.parametrize("first", ["driver", "worker"])
async def test_notice_writers_share_the_workers_lock(make_rig, first):
    """M2: the driver's and the worker's notice writers replace the list under the
    worker's lock, as reclaimed() does from another thread, so none of them loses
    another's update. Each kind of writer goes first once (R74: the worker's own)."""
    rig = make_rig()
    await rig.initialize()
    lock = rig.worker._lock
    entered, go = threading.Event(), threading.Event()
    written = "a condition" if first == "driver" else "a worker notice"

    def notices(ctx):
        entered.set()
        assert go.wait(WAIT_S)
        if first == "worker":
            rig.worker._notice("a worker notice")
        rig.driver._condition(ctx, "test", "a condition")
        rig.driver._notice(ctx, "a record")
        if first == "driver":
            rig.worker._notice("a worker notice")
        rig.driver._clear(ctx, "test")

    # Another thread holds the lock (as reclaimed() would) once the item is running.
    taken, release = threading.Event(), threading.Event()

    def hold_the_lock():
        with lock:
            taken.set()
            release.wait(WAIT_S)

    task = asyncio.create_task(rig.run(notices, writes=False))
    holder = threading.Thread(target=hold_the_lock)
    try:
        assert await asyncio.to_thread(entered.wait, WAIT_S)
        holder.start()
        assert await asyncio.to_thread(taken.wait, WAIT_S)
        go.set()
        await asyncio.sleep(0.2)
        assert not task.done()  # its first notice waits for the lock
        assert written not in rig.state.notices
    finally:
        go.set()
        release.set()
        if holder.is_alive():
            await asyncio.to_thread(holder.join, WAIT_S)
    await task
    assert {"a record", "a worker notice"} <= set(rig.state.notices)
    assert "a condition" not in rig.state.notices


# Fix round 2 (ruling R74)


@pytest.mark.parametrize("taken_back", [False, True])
async def test_end_writes_check_keeps_what_its_drain_found(make_rig, taken_back):
    """N1: end_write's takeover check drains the error queue before handing back;
    what it finds (the body's own errors) goes into the call's notes, as the worker's
    error read would have put it, whether or not the user took the panel back."""
    rig = await held_rig(make_rig)

    def sequence(ctx):
        with rig.driver.write_sequence(ctx, turning_off=True):
            rig.sim.errors.append('-221, "Settings conflict"')
            rig.hold = "free"  # the hold ends before end_write: it hands back
            if taken_back:
                rig.sim.press_menu()
        return SimpleNamespace(notes=[])

    result = await rig.run(sequence, writes=False)
    assert any('-221, "Settings conflict"' in note for note in result.notes)
    assert len(rig.takeovers) == taken_back
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


# Final review F13 (backlog 3): on a unit the user took back, on_connect only reads


def caps_written(sent: list[str]) -> list[str]:
    """The cap writes (not reads) among ``sent``."""
    return [m for m in sent if m.startswith(("VOLTAGE:LIMIT ", "VOLTAGE:LIMIT:STATE "))]


@base.layouts
@pytest.mark.parametrize("path", ["connect", "output_on"])
@pytest.mark.parametrize("phase", ["value", "state"])
async def test_a_redirected_cap_write_is_refused_in_local(
    make_rig, unit_config, monkeypatch, layout, path, phase
):
    rig = make_rig(**base.opt_in_cap_options(unit_config, layout))
    managed = base.OTHER[layout.name]
    if path == "output_on":
        await rig.initialize()
        set_up(rig.sim, managed).panel_set_vlimit(managed, 5.0, False)
    ch1 = rig.sim.channels["CH1"]
    before = (ch1.volts, ch1.vlimit, ch1.vlimit_on)
    mark = len(rig.sim.sent)
    handle = rig.sim.handle
    took_back = False

    def press_menu_during_off_check(message):
        nonlocal took_back
        value_sent = (managed, "VOLTAGE:LIMIT 3.6") in base.cap_writes(rig, mark)
        if (
            not took_back
            and message.strip() == b"OUTPUT?"
            and rig.sim.selected == managed
            and value_sent == (phase == "state")
        ):
            assert rig.sim.remote
            rig.sim.press_menu()
            rig.sim.panel_select("CH1")
            took_back = True
        handle(message)

    monkeypatch.setattr(rig.sim, "handle", press_menu_during_off_check)
    if path == "connect":
        await rig.initialize()
    else:
        with pytest.raises(ToolError):
            await rig.call("output_on", base.output_on_args(managed, 1, 0.1))
    assert took_back
    redirected = [
        send
        for send in rig.sim.sent[mark:]
        if send.channel == "CH1" and caps_written([send.text])
    ]
    assert all(send.remote is False for send in redirected), redirected
    assert (ch1.volts, ch1.vlimit, ch1.vlimit_on) == before
    assert not rig.sim.live()


@base.layouts
@pytest.mark.parametrize("path", ["configure", "command_set", "set_live"])
async def test_a_voltage_above_the_new_found_cap_is_refused_in_local(
    make_rig, unit_config, monkeypatch, layout, path
):
    rig = make_rig(**base.opt_in_cap_options(unit_config, layout))
    rig.sim.panel_set_vlimit("CH1", 8, True)
    await rig.initialize()
    ch1 = rig.sim.channels["CH1"]
    before = ch1.volts
    cap = 2 if path == "set_live" else 5
    volts = 3 if path == "set_live" else 6
    mark = len(rig.sim.sent)
    took_back = False

    def lower_cap():
        nonlocal took_back
        assert rig.sim.remote
        rig.sim.press_menu()
        rig.sim.panel_select("CH1")
        rig.sim.panel_set_vlimit("CH1", cap, True)
        # The set_live case starts with CH1 live. The panel turns it off.
        if rig.sim.master:
            rig.sim.panel_press_output()
        took_back = True

    if path == "configure":
        plan = rig.driver._plan

        def lower_after_plan(*args):
            result = plan(*args)
            lower_cap()
            return result

        monkeypatch.setattr(rig.driver, "_plan", lower_after_plan)
        try:
            await rig.call("configure", {"channels": {"CH1": {"volts": volts}}})
        except ToolError:
            pass
    elif path == "command_set":
        before_direct = rig.driver.before_direct

        def lower_before_direct(ctx, parsed):
            before_direct(ctx, parsed)
            lower_cap()

        monkeypatch.setattr(rig.driver, "before_direct", lower_before_direct)
        app = SimpleNamespace(
            config=SimpleNamespace(units={"supply": rig.unit}),
            workers=rig.app.workers,
            catalogs={"supply": rig.catalog},
            drivers={"supply": rig.driver},
        )
        try:
            await _command_set(
                CallContext(None, app, base.READER, base._no_progress),
                CommandArgs(instrument="supply", command=f"VOLTage {volts}"),
            )
        except ToolError:
            pass
    else:
        panel_on(rig.sim, "CH1")
        handle = rig.sim.handle

        def lower_during_timer_readback(message):
            if (
                not took_back
                and message.strip() == b"OUTPUT:TIMER?"
                and any(send.text == "OUTPUT:TIMER ON" for send in rig.sim.sent[mark:])
            ):
                lower_cap()
            handle(message)

        monkeypatch.setattr(rig.sim, "handle", lower_during_timer_readback)
        try:
            await rig.call(
                "set_live",
                {
                    "channel": "CH1",
                    "volts": volts,
                    "timer_s": 60,
                    "expect_before": {"volts": 1, "amps": 0.1},
                },
            )
        except ToolError:
            pass

    assert took_back
    above_cap = [
        send
        for send in rig.sim.sent[mark:]
        if send.text.startswith("VOLTAGE ")
        and float(send.text.split(maxsplit=1)[1]) > cap
    ]
    assert all(send.remote is False for send in above_cap), above_cap
    assert (ch1.volts, ch1.vlimit, ch1.vlimit_on) == (before, cap, True)
    assert not rig.sim.live()


def read_only_notice(rig) -> list[str]:
    model = "2230" if "CH3" in rig.unit.limits else "2220"
    prefix = f"on connecting, the {model} was only read"
    return [n for n in rig.state.notices if n.startswith(prefix)]


async def taken_back_rig(make, **options):
    """A held rig whose user pressed Menu, found by a refused write (a takeover,
    which marks the worker's re-check); then, while the panel is theirs, the user
    turns CH1's cap off."""
    rig = await held_rig(make, **options)
    rig.sim.press_menu()
    with pytest.raises(ToolError, match=TAKEN_BACK):
        await rig.call("configure", CONFIGURE)
    assert len(rig.takeovers) == 1
    rig.sim.panel_set_vlimit("CH1", 10.5, False)
    return rig


async def unplugged(rig) -> None:
    """A replug: a query meets the old connection gone; the next item opens anew.
    (A bare query, not a framed call: one cut off after it recorded the remote mode
    "unknown" would have the worker hand the unit back, a SYSTEM:LOCAL of its own.)"""
    rig.sim.gone = True
    with pytest.raises(DeviceGone):
        await rig.run(lambda ctx: ctx.query("output.state"), writes=False)
    rig.sim.gone = False
    assert rig.state.remote == "local"


@base.layouts
async def test_a_taken_back_connect_whose_reading_fails_still_says_so(
    make_rig, unit_config, layout
):
    """A reconnect to a unit taken back withdraws the last connect's notice. If its
    reading then fails, nothing has checked the caps: the notice still says so."""
    rig = await taken_back_rig(make_rig, **base.rig_options(unit_config, layout))
    await unplugged(rig)
    await rig.run(lambda ctx: None, writes=False)
    [notice] = [n for n in rig.state.notices if "was only read" in n]
    await unplugged(rig)
    rig.sim.ignore_next("INSTRUMENT:COMBINE?")
    with pytest.raises(AmbiguousIO):
        await rig.run(lambda ctx: None, writes=False)
    assert notice in rig.state.notices, rig.state.notices


@pytest.mark.parametrize(
    ("last", "unread"),
    [("on", None), ("unknown", "CHANNEL:OUTPUT?"), ("unknown", "OUTPUT?")],
)
@base.layouts
async def test_prepare_cap_rereads_the_channel(
    make_rig, unit_config, layout, monkeypatch, last, unread
):
    rig = make_rig(**base.opt_in_cap_options(unit_config, layout))
    await rig.initialize()
    managed = base.OTHER[layout.name]
    set_up(rig.sim, managed).panel_set_vlimit(managed, 5, True)
    rig.sim.panel_set(managed, volts=0, amps=0)
    check_on = rig.driver._check_on

    def check_then_change(ctx, snap, channels, stated, timer_s, *, combine_reply):
        result = check_on(
            ctx, snap, channels, stated, timer_s, combine_reply=combine_reply
        )
        if timer_s is None and last == "on":
            panel_on(rig.sim, managed)
        elif timer_s is None:
            rig.sim.garble_next(unread)
        return result

    monkeypatch.setattr(rig.driver, "_check_on", check_then_change)
    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match=f"because the channel reads {last}"):
        await rig.call("output_on", base.output_on_args(managed, 0, 0))
    assert rig.sim.live() == ({managed} if last == "on" else set())
    assert caps_written(rig.sent_since(mark)) == []
    assert rig.sim.channels[managed].vlimit == 5.0


@base.layouts
async def test_texts_say_caps_only_where_asked(make_rig, unit_config, layout):
    rig = await taken_back_rig(make_rig, **base.rig_options(unit_config, layout))
    await unplugged(rig)
    await rig.run(lambda ctx: None, writes=False)
    [notice] = [n for n in rig.state.notices if "was only read" in n]
    reclaim = next(
        spec
        for spec in bench_tools.bench_tool_specs(rig.app)
        if spec.name == "bench_reclaim"
    )
    cap_entry = next(
        entry for entry in rig.catalog.entries if entry.id == "voltage.limit"
    )
    for description in (
        notice,
        reclaim.description,
        rig.specs["supply_output_on"].description,
        rig.specs["supply_preview_output_on"].description,
        cap_entry.description,
    ):
        assert "only where the bench file asks" in description


@base.layouts
async def test_on_connect_never_writes_after_panel_takeover(
    make_rig, unit_config, layout
):
    """Replug after Menu with CH1's cap disabled. Even a temporary return to
    remote would take the panel back from the user."""
    rig = await taken_back_rig(make_rig, **base.rig_options(unit_config, layout))
    await unplugged(rig)
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)
    sent = rig.sent_since(mark)
    assert sent[0] == "*IDN?"
    assert [m for m in sent if is_write(m)] == []
    assert "VOLTAGE:LIMIT?" in sent


async def test_a_replug_while_taken_back_connects_reading_only(make_rig):
    """F13: the new connection's on_connect reads what local mode answers and sets
    nothing: no SYSTEM:REMOTE, no selection, no cap (the user's CH1 cap stays off).
    Its notice says the caps wait for the first write once the unit isn't taken
    back; the takeover's own notice says that needs bench_reclaim."""
    rig = await taken_back_rig(make_rig)
    await unplugged(rig)
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)  # opens, identifies, connects
    sent = rig.sent_since(mark)
    assert sent[0] == "*IDN?"
    assert [m for m in sent if is_write(m)] == []
    assert "INSTRUMENT:SELECT?" in sent and "VOLTAGE:LIMIT?" in sent
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    [notice] = read_only_notice(rig)
    assert "caps weren't checked" in notice and "no longer taken back" in notice
    assert any(n.startswith(TAKEN_BACK) for n in rig.state.notices)
    # Local mode reads the panel's own channel only (a selection is refused there).
    snapshot = rig.state.snapshot
    assert (snapshot["master"], snapshot["selected"]) == (False, "CH2")
    assert snapshot["channels"]["CH2"]["vlimit_on"] is True
    assert snapshot["channels"]["CH1"]["live"] == "unknown"
    assert len(rig.takeovers) == 1


@base.layouts
@pytest.mark.parametrize(
    "mode, expected",
    [
        ("SERIES", "unknown"),
        ("PARALLEL", "unknown"),
        (None, "unknown"),
        ("NONE", "off"),
        ("TRACK", "off"),
    ],
)
async def test_local_connect_with_ch2_selected_at_the_panel(
    make_rig, unit_config, layout, mode, expected
):
    """A cancelled status can leave just local setup's snapshot. A paired
    CH2 needs the master and its ALL voltage even if the panel names it."""
    rig = make_rig(**base.rig_options(unit_config, layout))
    rig.worker.mark_taken_back(rig.clock.wall())
    rig.sim.panel_combine(mode or "SERIES")
    rig.sim.panel_select("CH2")
    if mode is None:
        rig.sim.garble_next("INSTRUMENT:COMBINE?")
    await rig.run(lambda ctx: None, writes=False)  # stop after on_connect
    snapshot = rig.state.snapshot
    assert (snapshot["master"], snapshot["selected"]) == (False, "CH2")
    assert snapshot["channels"]["CH2"]["live"] == expected


async def test_a_frozen_replug_while_taken_back_still_says_it_was_only_read(
    make_rig,
):
    """Opus review M3: while the service is frozen, a connect on a unit taken back
    still only reads, and still says so: its caps weren't checked."""
    rig = await taken_back_rig(make_rig)
    rig.worker._bench_frozen = lambda: True
    await unplugged(rig)
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)  # opens, identifies, connects
    assert [m for m in rig.sent_since(mark) if is_write(m)] == []
    [notice] = read_only_notice(rig)
    assert "caps weren't checked" in notice


async def test_a_write_refused_after_a_replug_while_taken_back_sends_nothing(
    make_rig,
):
    """F13: the first contact after a replug is a write the unit refuses: nothing at
    all is sent, not even *IDN?. A turn-off still works: it connects (reading only),
    then enters remote, turns off and returns to local, writing no cap."""
    rig = await taken_back_rig(make_rig)
    await unplugged(rig)
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert rig.sent_since(mark) == []
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    report = await rig.call("output_off")
    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set()
    sent = rig.sent_since(mark)
    assert sent[0] == "*IDN?"
    assert caps_written(sent) == []
    writes = [m for m in sent if is_write(m)]
    assert writes[0] == "SYSTEM:REMOTE" and writes[-1] == "SYSTEM:LOCAL"
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


@base.layouts
async def test_start_up_on_a_unit_taken_back_connects_reading_only(
    make_rig, unit_config, layout
):
    """F13: a takeover recorded before this start (or the lease file set aside,
    F14). Start-up's on_connect sets nothing; its snapshot, a read, still enters
    remote and returns to local. Once reclaimed, the first write re-checks the caps
    before its own setting, and the notice goes."""
    rig = make_rig(**base.rig_options(unit_config, layout))
    rig.sim.panel_set_vlimit("CH1", 10.5, False)
    rig.worker.mark_taken_back(time.time() - 60)
    rig.hold = "taken_back"
    await rig.initialize()
    sent = list(rig.sim.received)
    assert caps_written(sent) == []
    remote = sent.index("SYSTEM:REMOTE")  # the start-up snapshot's
    assert "*IDN?" in sent[:remote]
    assert [m for m in sent[:remote] if is_write(m)] == []
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert read_only_notice(rig)
    rig.hold = "free"
    assert rig.worker.reclaimed(rig.worker.takeovers())
    mark = len(rig.sim.received)
    await rig.call("configure", CONFIGURE)
    sent = rig.sent_since(mark)
    caps = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE:LIMIT ")]
    settings = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE ")]
    assert caps and settings and max(caps) < min(settings), sent
    channel = rig.sim.channels["CH1"]
    assert (channel.vlimit, channel.vlimit_on) == (
        rig.driver.ceilings("CH1").volts,
        True,
    )
    assert read_only_notice(rig) == []

    # No output_on was approved, from the fresh simulator through reclaim.
    await idle(rig)
    rig.sim.tick()
    turned_on = [
        t
        for t in rig.sim.transitions
        if t.origin == "server" and t.field in ("master", "live") and t.new
    ]
    assert turned_on == []


@base.layouts
async def test_read_only_reconnect_reports_only_unconfirmed_caps(
    make_rig, unit_config, layout
):
    rig = make_rig(**base.opt_in_cap_options(unit_config, layout))
    managed = base.OTHER[layout.name]
    await rig.initialize()
    old = 6.1 if managed == "CH3" else 30.1
    expected = [f"{managed} cap {old} V (off) → 3.6 V (on)"]
    if layout is k2230.LAYOUT_2220:
        expected.insert(0, rig.driver.untested(rig.state.identity))
    assert rig.state.notices == expected

    rig.hold = "held"
    await rig.call("configure", CONFIGURE)
    rig.sim.press_menu()
    with pytest.raises(ToolError, match=TAKEN_BACK):
        await rig.call("configure", CONFIGURE)
    rig.sim.panel_select(managed)

    async def reconnect(volts, active, *, garble=None):
        await unplugged(rig)
        rig.sim.panel_set_vlimit(managed, volts, active)
        if garble:
            rig.sim.garble_next(garble)
        mark = len(rig.sim.received)
        await rig.run(lambda ctx: None, writes=False)
        assert not any(is_write(m) for m in rig.sent_since(mark))
        model = rig.sim.model.removesuffix("-30-1")
        generic = f"on connecting, the {model} was only read"
        assert any(n.startswith(generic) for n in rig.state.notices)
        return [n for n in rig.state.notices if "The target for" in n]

    pending = await reconnect(3.6, False)
    assert len(pending) == 1
    [notice] = pending
    assert notice.endswith(f". The target for {managed} is 3.6 V")
    assert await reconnect(3.6, True) == []
    assert await reconnect(3.6, True, garble="VOLTAGE:LIMIT?") == [notice]
    rig.hold = "free"
    assert rig.worker.reclaimed(rig.worker.takeovers())
    assert await reconnect(3, True) == []
    assert await reconnect(3, True, garble="VOLTAGE:LIMIT:STATE?") == [notice]
    assert not any(t.new and t.field in ("master", "live") for t in rig.sim.transitions)


@base.layouts
@pytest.mark.parametrize("limit,cap", [(3.0007, 3.0006), (3, 3.0004)])
async def test_local_cap_notice_uses_the_installation_threshold(
    make_rig, unit_config, layout, limit, cap
):
    options = base.rig_options(unit_config, layout)
    unit = options["unit"]
    limits = unit.limits | {"CH1": unit.limits["CH1"] | {"volts": limit}}
    options["unit"] = unit_config(limits=limits, wiring=unit.wiring)
    rig = make_rig(**options)
    rig.worker.mark_taken_back(time.time() - 60)
    rig.hold = "taken_back"
    rig.sim.panel_select("CH1")
    rig.sim.setpoint_quantum = 0.0001
    rig.sim.panel_set_vlimit("CH1", cap, True)
    await rig.initialize()
    assert rig.sim.channels["CH1"].vlimit == cap
    assert not caps_written(rig.sim.received)
    warned = any("The target for CH1" in n for n in rig.state.notices)
    assert warned == (not k2230._cap_installed(cap, True, limit))
    assert not any(t.new and t.field in ("master", "live") for t in rig.sim.transitions)


async def test_the_read_only_notice_stays_true_once_reclaimed(make_rig):
    """Backlog 3's review, Minor 3: bench_reclaim withdraws the takeover's notice but
    not the read-only one, as the caps stay unchecked until the first write. So that
    notice never says they wait for bench_reclaim. A replug after the reclaim and
    before that write connects reading only again, with the same words; the write
    then re-checks the caps, and the notice goes."""
    rig = await taken_back_rig(make_rig)
    await unplugged(rig)
    await rig.run(lambda ctx: None, writes=False)  # opens, identifies, connects
    [notice] = read_only_notice(rig)
    assert "bench_reclaim" not in notice
    rig.hold = "free"
    assert rig.worker.reclaimed(rig.worker.takeovers())
    assert not any(n.startswith(TAKEN_BACK) for n in rig.state.notices)
    assert read_only_notice(rig) == [notice]
    await unplugged(rig)
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)
    assert [m for m in rig.sent_since(mark) if is_write(m)] == []
    assert read_only_notice(rig) == [notice]
    await rig.call("configure", CONFIGURE)
    channel = rig.sim.channels["CH1"]
    assert (channel.vlimit, channel.vlimit_on) == (
        rig.driver.ceilings("CH1").volts,
        True,
    )
    assert read_only_notice(rig) == []
    assert not any(t.new and t.field in ("master", "live") for t in rig.sim.transitions)


async def test_a_unit_taken_back_for_an_unusable_lease_file_says_so(make_rig):
    """Backlog 3's review, Minor 2: a unit taken back at start-up because the lease
    file was set aside (F14) refuses a write with that reason and the same next
    step, never naming the panel. Once reclaimed, a later takeover at the panel is
    refused as the panel's again."""
    rig = make_rig()
    rig.worker.mark_taken_back(time.time() - 60, why=UNUSABLE_FILE)
    rig.hold = "taken_back"
    await rig.initialize()
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    error = caught.value
    assert rig.sent_since(mark) == []
    assert error.what.startswith(TREATED_AS_TAKEN_BACK), error.what
    assert UNUSABLE_FILE_CAUSE in error.what
    shown = "\n".join(error.lines())
    assert "Menu" not in shown and "power switch" not in shown
    assert error.next_step is not None and "bench_reclaim" in error.next_step
    rig.hold = "free"
    assert rig.worker.reclaimed(rig.worker.takeovers())
    rig.sim.panel_select("CH2")
    rig.hold = "held"
    await rig.call("configure", CONFIGURE)
    rig.sim.press_menu()
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert "Menu" in caught.value.what


async def test_a_takeover_found_at_connect_stops_its_set_up(make_rig):
    """F13: a power cycle while held. The new connection's on_connect runs the
    takeover check, which finds the panel the user's: it goes no further than the
    check's own selection, then reads as on any unit taken back. No SYSTEM:REMOTE,
    no cap."""
    rig = await held_rig(make_rig)  # the panel on CH2
    # The caps on_connect installed are saved, so the panel's change below is what
    # leaves CH1's cap off for on_connect to find.
    rig.clock.now += SAVE_DELAY_S + 0.5
    rig.sim.power_cycle()
    assert rig.sim.channels["CH1"].vlimit_on is True
    rig.sim.panel_set_vlimit("CH1", 10.5, False)
    rig.sim.gone = True  # keep the next item's wire log limited to on_connect
    with pytest.raises(DeviceGone):
        await rig.call("status")
    rig.sim.gone = False
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)  # opens, identifies, connects
    [(_, detail)] = rig.takeovers
    assert "-200" in detail
    sent = rig.sent_since(mark)
    assert [m for m in sent if is_write(m)] == ["INSTRUMENT:SELECT CH2"]
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert read_only_notice(rig)


async def test_a_held_reconnect_sees_a_restored_output_and_unread_channels_unknown(
    make_rig,
):
    """The 2220/2230 design, §12: a power cycle while held takes the panel back, so
    the new connection's on_connect only reads, in local mode, where only the
    panel's channel (CH1 after a power cycle) can be read in full. With Output
    Recall on, CH1 comes back on by itself: before any full status read it is
    reported found on, and the channels not yet read are unknown, never off."""
    rig = await held_rig(make_rig, live=True)  # CH1 on at the panel
    rig.sim.output_recall = True
    rig.clock.now += SAVE_DELAY_S + 0.5
    rig.sim.power_cycle()
    assert rig.sim.live() == {"CH1"} and rig.sim.selected == "CH1"
    rig.sim.gone = True  # keep the next item's wire log limited to on_connect
    with pytest.raises(DeviceGone):
        await rig.call("status")
    rig.sim.gone = False
    mark = len(rig.sim.received)
    await rig.run(lambda ctx: None, writes=False)  # opens, identifies, connects
    [(_, detail)] = rig.takeovers
    assert "-200" in detail
    assert [m for m in rig.sent_since(mark) if is_write(m)] == ["INSTRUMENT:SELECT CH2"]
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    channels = rig.state.snapshot["channels"]
    assert {name: c["live"] for name, c in channels.items()} == {
        "CH1": "on",
        "CH2": "unknown",
        "CH3": "unknown",
        "V1+V2": "unknown",
        "I1+I2": "unknown",
    }
    app = SimpleNamespace(
        config=SimpleNamespace(units={"supply": rig.unit}),
        workers=rig.app.workers,
        drivers={"supply": rig.driver},
        frozen_notice=lambda: None,
    )
    shown = bench_tools._unit_status(app, "supply", {}, {})
    assert shown.outputs == {
        "CH1": "on",
        "CH2": "unknown",
        "CH3": "unknown",
        "V1+V2": "unknown",
        "I1+I2": "unknown",
    }
    assert shown.found_on == ["CH1"]
    assert rig.sim.live() == {"CH1"}  # it only read


# The takeover check on a 2220 (design §8)


def unit_2220(unit_config):
    return unit_config(limits=LIMITS_2220, wiring=WIRING_2220)


def check_on(channel: str) -> list[str]:
    """The takeover check selecting ``channel``."""
    return ["SYSTEM:ERROR?", f"INSTRUMENT:SELECT {channel}", "SYSTEM:ERROR?"]


@pytest.mark.parametrize(
    ("model", "fallback"), [("2220-30-1", "CH1"), ("2230-30-1", "CH3")]
)
async def test_the_2220_takeover_check_falls_back_to_ch1(
    make_rig, unit_config, model, fallback
):
    """With no held selection, the check selects a channel that stays selectable in
    every mode, so a combined mode can't hide the -200 of local mode: CH1 on a 2220
    (Grok's review: CH2 is ignored in series or parallel), CH3 on a 2230, as before."""
    unit = unit_2220(unit_config) if model.startswith("2220") else unit_config()
    rig = await held_rig(make_rig, unit=unit, model=model)
    rig.driver._held_selection = None  # as after a held framing that couldn't read it
    mark = len(rig.sim.received)
    await rig.call("status")
    assert rig.sent_since(mark)[:3] == check_on(fallback)
    assert rig.takeovers == []
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    # With the panel taken back (local mode), it reports the takeover.
    rig.driver._held_selection = None
    rig.sim.press_menu()
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert rig.sent_since(mark) == check_on(fallback)
    [(_, detail)] = rig.takeovers
    assert "-200" in detail and f"INSTRUMENT:SELECT {fallback}" in detail
    if model.startswith("2220"):
        assert not [m for m in rig.sim.received if "CH3" in m]


async def test_the_2220_takeover_check_selects_the_held_selection(
    make_rig, unit_config
):
    """A 2220 held with CH2 selected: the check selects CH2 and reads SYSTEM:ERROR?,
    at begin_write and at end_write. 0 keeps the hold; after Menu, -200 reports the
    takeover. No message names CH3."""
    # begin_write's check.
    rig = await held_rig(make_rig, unit=unit_2220(unit_config), model="2220-30-1")
    mark = len(rig.sim.received)
    await rig.call("configure", CONFIGURE)
    assert rig.sent_since(mark)[:4] == [*CHECK_CH2, "SYSTEM:ERROR?"]
    assert rig.takeovers == []
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    rig.sim.press_menu()
    mark = len(rig.sim.received)
    with pytest.raises(ToolError) as caught:
        await rig.call("configure", CONFIGURE)
    assert caught.value.what.startswith(TAKEN_BACK)
    assert rig.sent_since(mark) == CHECK_CH2
    [(_, detail)] = rig.takeovers
    assert "-200" in detail and "INSTRUMENT:SELECT CH2" in detail
    assert not [m for m in rig.sim.received if "CH3" in m]

    # end_write's check: the hold ends during the body (then Menu too), so it checks
    # before handing the panel back.
    def ends_hold(menu: bool):
        def sequence(ctx):
            with rig.driver.write_sequence(ctx):
                if menu:
                    rig.sim.press_menu()
                rig.hold = "free"

        return sequence

    rig = await held_rig(make_rig, unit=unit_2220(unit_config), model="2220-30-1")
    mark = len(rig.sim.received)
    await rig.run(ends_hold(False))
    sent = rig.sent_since(mark)
    assert sent[:3] == CHECK_CH2
    assert sent[-5:] == [*CHECK_CH2, "SYSTEM:LOCAL", "SYSTEM:ERROR?"]
    assert rig.takeovers == []
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    rig.hold = "held"
    await rig.call("configure", CONFIGURE)
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    mark = len(rig.sim.received)
    await rig.run(ends_hold(True))
    sent = rig.sent_since(mark)
    assert sent[-3:] == CHECK_CH2
    assert "SYSTEM:LOCAL" not in sent
    [(_, detail)] = rig.takeovers
    assert "-200" in detail and "INSTRUMENT:SELECT CH2" in detail
    assert (rig.sim.remote, rig.state.remote) == (False, "local")
    assert not [m for m in rig.sim.received if "CH3" in m]
