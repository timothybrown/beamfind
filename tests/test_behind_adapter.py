"""What a class with outputs has to show before it may say ``over_network``: that a stop gets
through a GPIB bus that others use, behind an adapter that speaks VXI-11, and through a
network port of the instrument's own while another program has it.

Each class adds rigs and no test. The first is a made-up supply: the simulated DP800 at the
end of the bus, or on a port of its own. The generators are the AFG3021B and the AFG2021,
which is confirmed over USB, each with its own driver. The server carries out one request at a time, so all
others wait. One whose own time is over by then is dropped, with error 15.

What is only about a bus, ``BUS_RIGS`` runs: another instrument at the same address of a
connection that stays, and who is there, asked again in each call. A connection to a port of
its own leads to one instrument, which says once who it is."""

import asyncio
import struct
import time
from contextlib import asynccontextmanager
from contextvars import copy_context
from dataclasses import replace
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.instruments.base import IdentitySequence, check_driver, live_in
from beamfind.instruments.rigol_dho800 import RigolDHO800S
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.instruments.rigol_ds1000z import RigolDS1000ZS
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.instruments.tek_afg3000 import TekAFG3000
from beamfind.sim.rigol_dho800 import SimRigolDHO800
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.sim.rigol_ds1000z import SimRigolDS1000Z
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.sim.tek_afg3000 import SimAFG3021B
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports import vxi11
from beamfind.transports.open import Vxi11
from tests.conftest import FakeClock
from tests.test_adapter_asks import OnTheBus
from tests.test_server import DRAIN_S, connected, new_session, running, settle
from tests.test_setup_tools import edit, text

pytestmark = pytest.mark.anyio
ADDRESS, LINK, SERIAL = "192.0.2.10", "gpib0,5", "0123456789ABCDEF"
WRITE, READ, CREATE = 11, 12, 10  # VXI-11's procedures


class SupplyOnBus(RigolDP800):
    model = "onbus"
    reached_by = (Vxi11(behind_adapter=True),)
    vid = None
    models = tuple(replace(row, pid=None) for row in RigolDP800.models)
    no_class_requests = None
    identity_sequence = IdentitySequence()


class SupplyOnPort(SupplyOnBus):
    reached_by = (Vxi11(),)
    identity_sequence = IdentitySequence()


async def supply_to_042(call):
    before = {"volts": 5, "amps": 0.5}
    return {"channel": "CH1", "timer_s": 60, "expect_before": before, "volts": 0.42}


async def generator_to_042(call):
    seen = await call("preview_set_live", change={"amplitude": 0.42}, timer_s=60)
    return seen.structured_content["arguments"]


SUPPLY = SimpleNamespace(
    cls="SupplyOnBus",
    link=LINK,
    needs="if Beamfind, the computer, the network or the GPIB adapter fails.",
    limits="""[units.out.limits]
CH1 = { volts = 10, amps = 1 }
CH2 = { volts = 8, amps = 1 }
[units.out.wiring]
CH1 = "nothing"
""",
    sim=lambda clock: SimRigolDP800("DP821", serial="0", clock=clock.monotonic),
    on=lambda sim, names=("CH1", "CH2"): [sim._switch_one(n, True) for n in names],
    live=lambda sim: any(sim.channel(name).output for name in ("CH1", "CH2")),
    set_up=("configure", {"channel": "CH1", "volts": 5, "amps": 0.5}),
    turn_on=("output_on", {"channels": ["CH1"]}),
    stop="output_off",
    on_bytes=b"CH1,ON",
    off_bytes=b"CH1,OFF",
    asks_on=b"OUTPut? CH1",
    is_on=lambda message: message.upper().endswith("CH1,ON"),
    is_off=lambda message: message.upper().endswith("CH1,OFF"),
    another="RIGOL TECHNOLOGIES,DS1054Z,0,00.04.04",
    # Its own name, but for the firmware that a bad line has spoiled
    spoiled="RIGOL TECHNOLOGIES,DP821,0,00.\xff1.17",
    # Another one there: with other outputs, with the same, and of the same model
    others={"other": ("DP832", "0"), "same": ("DP821A", "0"), "serial": ("DP821", "7")},
    another_there=lambda clock, model, serial: SimRigolDP800(
        model, serial=serial, clock=clock.monotonic
    ),
    to_042=supply_to_042,  # a live change, with 0.42 only in the message that sets it
    drops_old_answers=False,
    off_again="unknown",  # what bench_status has of an off with its panel in remote
)


def generator_there(clock, model, serial="0"):
    """``_replies`` come before its own."""
    kind = SimTekAFG if model == "AFG2021" else SimAFG3021B
    sim = kind(clock.monotonic, serial=serial)
    sim.name, sim._replies, own = f"TEKTRONIX,{model}", [], sim.network_transfer

    def network_transfer(size):
        return (sim._replies.pop(0)[1], True) if sim._replies else own(size)

    sim.network_transfer = network_transfer
    return sim


def generator(driver, model, firmware):
    return SimpleNamespace(
        cls=driver.__name__,
        model=model,
        link=LINK,
        needs="the computer awake and the network and the GPIB adapter connected.",
        limits="""[units.out.limits]
CH1 = { high = 5, low = -5, load = 50 }
[units.out.wiring]
CH1 = "nothing"
""",
        sim=lambda clock: generator_there(clock, model),
        on=lambda sim, names=(): sim._set_output(True, "panel"),
        live=lambda sim: sim.output_on,
        set_up=("configure", {"amplitude": 0.5, "frequency": 1000}),
        turn_on=("output_on", {"channels": ["CH1"]}),
        stop="output_off",
        on_bytes=b"OUTPut1 ON",
        off_bytes=b"OUTPut1 OFF",
        asks_on=b"OUTPut1?",
        is_on=lambda message: message == "OUTPut1 ON",
        is_off=lambda message: message == "OUTPut1 OFF",
        another="TEKTRONIX,MSO2024B,0,CF:91.1CT FV:v1.56",
        spoiled=f"TEKTRONIX,{model},0,SCPI:99.0 FV:\xff{firmware}",
        others={  # and neither driver supports another model with one output
            "other": ("AFG3102", "0"),
            "same": (model, "8"),
            "serial": (model, "7"),
        },
        another_there=generator_there,
        to_042=generator_to_042,
        drops_old_answers=True,  # at the next message (PM p. 3-12)
        off_again="last_read_off",  # its panel can be used at any time
    )


GENERATOR = generator(TekAFG3000, "AFG3021B", "2.0")
CONFIRMED = generator(TekAFGFamily, "AFG2021", "1.1.9")


def on_port(rig, cls, needs):
    own = {"cls": cls, "link": "inst0", "needs": needs}
    return SimpleNamespace(**{**vars(rig), **own})


SUPPLY_PORT = on_port(
    SUPPLY, "SupplyOnPort", "if Beamfind, the computer or the network fails."
)
BUS_RIGS = [
    pytest.param(SUPPLY, id="supply"),
    pytest.param(GENERATOR, id="generator"),
    pytest.param(CONFIRMED, id="generator-confirmed"),
]
RIGS = [
    *BUS_RIGS,
    pytest.param(SUPPLY_PORT, id="supply-port"),
    *(
        pytest.param(
            on_port(rig, rig.cls, "computer awake and the network connected."),
            id=f"generator-port-{rig.model}",
        )
        for rig in (GENERATOR, CONFIRMED)
    ),
]


class ScopeOnPort(RigolDHO800S):
    model = "onport"
    reached_by = (Vxi11(),)
    vid, no_class_requests = None, None
    models = tuple(replace(row, pid=None) for row in RigolDHO800S.models)
    identity_sequence = IdentitySequence()


def scope_there(clock):
    """A scope's generator, on the scope's own port. Beamfind never turns it on."""
    sim = SimRigolDHO800("DHO914S", serial="0", clock=clock.monotonic)
    sim.name = "RIGOL TECHNOLOGIES,DHO914S"
    return sim


SCOPE_PORT = SimpleNamespace(
    cls="ScopeOnPort",
    link="inst0",
    limits="[units.out.wiring]\n",
    sim=scope_there,
    on=lambda sim: sim.panel_generator(1),
    live=lambda sim: bool(sim.live),
    stop="gen_output_off",
    off_bytes=b"RUNStop OFF",  # a stop's first message, before the output's own OFF
    is_off=lambda message: message == ":SOURce:OUTPut:STATe OFF",
)


class OtherScopeOnPort(RigolDS1000ZS):
    model = "onport"
    reached_by = (Vxi11(),)
    vid, no_class_requests = None, None
    models = tuple(replace(row, pid=None) for row in RigolDS1000ZS.models)
    identity_sequence = IdentitySequence()


def other_scope_there(clock):
    sim = SimRigolDS1000Z("DS1104Z-S Plus", serial="0", clock=clock.monotonic)
    sim.name = "RIGOL TECHNOLOGIES,DS1104Z-S Plus"
    return sim


OTHER_SCOPE_PORT = SimpleNamespace(
    **vars(SCOPE_PORT)
    | {
        "cls": "OtherScopeOnPort",
        "sim": other_scope_there,
        "off_bytes": b":OUTPut1 OFF",
        "is_off": lambda message: message == ":OUTPut1 OFF",
    }
)
STOPPED = [
    *RIGS,
    pytest.param(SCOPE_PORT, id="scope-port"),
    pytest.param(OTHER_SCOPE_PORT, id="other-scope-port"),
]


class Bus:
    """The adapter with the instrument at its end, or the instrument's own port, and what
    else goes on there."""

    def __init__(self, rig):
        self.clock, self.rig = FakeClock(), rig
        self.sim = rig.sim(self.clock)
        self.device = OnTheBus(self.sim, self.clock)
        says = f"ACME,GPIB adapter,{SERIAL},1.0\n".encode()
        self.server = SimGateway(
            {"inst0": SimAnswerer({b"*IDN?\n": says}), rig.link: self.device},
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )
        self.free_at = 0.0  # when others are through with the bus
        self.at_the_adapter = False  # whether that's for its own link, not ours
        self.in_use = {}  # procedures that get error 11, each until then
        self.muted = False  # whether the instrument hears and does nothing
        self.stuck = False  # whether its output comes on again after an OFF
        self.slow = []  # how long it takes for each of the next messages, in seconds
        self.names = []  # what it answers first when it's asked who it is, None for nothing
        self.hears, self.sim.handle = self.sim.handle, self._handle
        self.when = {}  # what happens as a message with these bytes comes
        self.core, self.server._core = self.server._core, self._core

    def _core(self, stream, procedure, arguments):
        for part in [part for part in self.when if part in arguments]:
            self.when.pop(part)()
        now = self.clock.monotonic()
        name = b"inst0" if self.at_the_adapter else self.rig.link.encode()
        ours = procedure != CREATE or name in arguments
        if ours and now < self.in_use.get(procedure, 0):
            return 0.0, struct.pack(">I", 11) + bytes(12)
        if procedure in (WRITE, READ):
            link = stream.links.get(struct.unpack_from(">I", arguments)[0])
            wait = self.free_at - self.clock.monotonic()
            if link == self.rig.link and wait > 0:
                at = ">2I" if procedure == WRITE else ">3I"
                own = struct.unpack_from(at, arguments)[-1] / 1000
                if own < wait:
                    return own, struct.pack(">I", 15) + bytes(8)
                self.clock.sleep(wait)
        return self.core(stream, procedure, arguments)

    def _handle(self, message):
        if self.muted:
            return
        self.clock.sleep(self.slow.pop() if self.slow else 0)
        if message != b"*IDN?\n" or not self.names:
            self.hears(message)
            if self.stuck and self.rig.is_off(message.decode().strip()):
                self.rig.on(self.sim)
        elif (name := self.names.pop(0)) is not None:
            self.answer(f"{name}\n")

    def answer(self, line):
        self.sim._replies.append((self.clock.now, line.encode("latin-1")))

    def hold(self, seconds):
        self.free_at = self.clock.monotonic() + seconds

    @property
    def live(self):
        return self.rig.live(self.sim)

    def heard(self, which):
        return [message for message in self.device.heard if which(message)]


@pytest.fixture(name="bench")
def bench_fixture(tmp_path):
    @asynccontextmanager
    async def start(bus):
        path = tmp_path / "bench.toml"
        way = f'link = "{LINK}"\ngateway_serial = "{SERIAL}"'
        if bus.rig.link != LINK:
            way = 'instrument_serial = "0"'
        path.write_text(
            f'state_dir = "{tmp_path / "state"}"\n[units.out]\ndriver = "onbus"\n'
            f'address = "{ADDRESS}"\n{way}\n'
            f"unconfirmed = true\nwiring_date = 2026-12-25\n{bus.rig.limits}\n"
        )
        folder = tmp_path / daemon.DRIVERS_FOLDER
        folder.mkdir(exist_ok=True)
        cls = bus.rig.cls
        (folder / "onbus.py").write_text(
            f"from tests.test_behind_adapter import {cls}\n\n"
            f'class DropIn({cls}):\n    model = "onbus"\n'
            f"    identity_sequence = {cls}.identity_sequence\n"
        )
        app = daemon.build_app(
            path,
            drivers_dir=folder,
            simulate=True,
            sims={"out": bus.server},
            monotonic=bus.clock.monotonic,
            boot=bus.clock.monotonic,
            sleep=bus.clock.sleep,
            wall=bus.clock.wall,
            hand_back_poll_s=None,
        )
        session = new_session()
        async with running(app, session), connected(app, "legacy", session) as client:
            await settle(app)

            async def call(tool, **args):
                name = tool if tool.startswith("bench_") else f"out_{tool}"
                result = await client.call_tool(name, args)
                await settle(app)
                # A stop that seemed to go on for good would end others' waits for good.
                link = app.workers["out"]._transport
                assert link is None or not link.waits_for_bus, tool
                return result

            def disconnect():
                if (link := app.workers["out"]._transport) is not None:
                    link._core.stream.ended = True

            call.app, call.client, call.disconnect = app, client, disconnect
            yield call
        there = [*vxi11._THERE[ADDRESS]]
        assert not any(each.waits_for_bus or each.stop_waits() for each in there)

    return start


async def pass_time(call, bus, seconds):
    bus.clock.sleep(seconds)
    call.app.drivers["out"].timer._on_change()  # as time does for the service
    await asyncio.sleep(0.05)
    await settle(call.app)


async def stop_through(call, bus):
    """Until no stop goes on. The service's end would wait for one on the fake clock."""
    for _ in range(20):
        if not call.app.drivers["out"].timer.stopping():
            return
        await pass_time(call, bus, 10)
    pytest.fail("a stop still goes on")


async def standing(call):
    """The timer's notices of CH1 in bench_status."""
    [unit] = (await call("bench_status")).structured_content["units"]
    return [n for n in unit["notices"] if "Service timer" in n and "CH2" not in n]


async def turned_on(call, bus, timer_s=300):
    """The approved call, ready to send."""
    tool, args = bus.rig.set_up
    done = await call(tool, **args)
    assert not done.is_error, text(done)
    tool, args = bus.rig.turn_on
    seen = await call(f"preview_{tool}", timer_s=timer_s, **args)
    notes = " ".join(seen.structured_content["arguments"]["notes"])
    assert (bus.rig.needs in notes) is (timer_s != "none") and "USB" not in notes, notes
    untried = "nobody has tried it that way" in text(await call("bench_status"))
    assert untried is (bus.rig.cls == TekAFGFamily.__name__)
    return tool, seen.structured_content["arguments"]


@pytest.mark.parametrize("rig", STOPPED)
@pytest.mark.parametrize("stop", ["own", "bench_safe"])
@pytest.mark.parametrize(
    "trouble",
    ["in use", "in use at the link", "in use at the answer", "held"],
)
async def test_a_stop_gets_through_a_busy_bus(bench, rig, stop, trouble):
    bus = Bus(rig)
    async with bench(bus) as call:
        assert not (await call("status")).is_error
        rig.on(bus.sim)
        off = rig.stop if stop == "own" else "bench_safe"
        connection = call.app.workers["out"].state.generation
        now = bus.clock.monotonic()
        if trouble.startswith("in use"):
            step = {"link": CREATE, "answer": READ}.get(trouble.split()[-1], WRITE)
            bus.in_use[step] = now + (1.5 if step == READ else 3)
        else:  # held at the first question, and once more at the OFF
            bus.hold(25)
            bus.when[rig.off_bytes] = lambda: bus.hold(10)
        said = text(await call(off))
        took = bus.clock.monotonic() - now
        assert took < 40 and "may be on" not in said, said
        assert call.app.workers["out"].state.generation == connection
        assert not bus.live and len(bus.heard(rig.is_off)) == 1
        # A port of its own leads to one instrument, which is asked once.
        asked = bus.heard(lambda message: message == "*IDN?")
        assert rig.link == LINK or len(asked) == 1


@pytest.mark.parametrize("rig", RIGS)
@pytest.mark.parametrize("stop", ["own", "bench_safe"])
@pytest.mark.parametrize(
    "then", ["it's free", "in use for long", "a turn-on", "the end", "it stays on"]
)
async def test_a_stop_goes_on_once_its_call_is_over(bench, rig, stop, then, caplog):
    """Another one keeps the bus for longer than a stop waits. Until the stop is through,
    nothing undoes it, and after that it undoes nothing."""
    caplog.set_level("INFO")
    bus = Bus(rig)
    async with bench(bus) as call:
        tool, args = await turned_on(call, bus, "none")
        rig.on(bus.sim)
        refused = text(await call(rig.stop, channels=["CH9"]))
        assert "Nothing was sent" in refused and "goes on" not in refused
        if then == "it's free":
            bus.hold(100)
        else:
            bus.in_use[WRITE] = 1e9
        stopped = await call(rig.stop if stop == "own" else "bench_safe")
        said = f"{text(stopped)} {stopped.structured_content}"  # a long text is cut
        assert bus.live and ("may be on" in said or then != "it's free"), said
        assert "goes on trying to turn off CH1" in said, said
        assert "a stop of out CH1 was asked for" in (await standing(call))[0]
        began = bus.clock.monotonic()
        await pass_time(call, bus, 10)
        assert bus.live and bus.clock.monotonic() - began < 21  # others wait, too
        bus.in_use.clear()
        if then == "a turn-on":
            refused = text(await call(tool, **args))
            assert "so no output of out can be turned on" in refused, refused
        if then == "it stays on":  # the last OFF counts only if it reads off
            bus.stuck, timer = True, call.app.drivers["out"].timer
            assert not await call.app.stop(DRAIN_S)
            assert "turned off at the service's stop" not in caplog.text
            assert "without confirming that CH1" in call.app.unfinished["out"]
            for channel in timer.stopping():  # for the service's end after this
                timer.stop_over(channel)
            return
        for _ in range(0 if then == "the end" else 10):
            await pass_time(call, bus, 10)
            assert not (then == "a turn-on" and bus.heard(rig.is_on))
        if then == "a turn-on":
            assert not bus.live and not (await call(tool, **args)).is_error
            for _ in range(3):
                await pass_time(call, bus, 10)
            assert bus.live and not await standing(call)
            return
    assert not bus.live  # the service sent one more OFF as it stopped


@pytest.mark.parametrize("stop", [SCOPE_PORT.stop, "bench_safe"])
@pytest.mark.parametrize("why", ["the port is in use", "a Bode plot isn't read"])
async def test_a_stop_of_a_scopes_generator_goes_on_too(bench, stop, why):
    """Beamfind never turns that on, so no turn-on has made its timer."""
    bus = Bus(SCOPE_PORT)
    async with bench(bus) as call:
        await call("status")
        bus.rig.on(bus.sim)
        if why == "the port is in use":
            bus.in_use[WRITE] = 1e9
        else:  # it starts again after each OFF, and the output's own switch reads off
            on = {"on": lambda sim: sim.panel_bode(True)}
            bus.rig = SimpleNamespace(**vars(SCOPE_PORT) | on)
            bus.stuck, bus.sim.odd = True, {"bode": "?"}
        stopped = await call(stop)
        said = f"{text(stopped)} {stopped.structured_content}"
        assert bus.live and "goes on trying to turn off GEN1" in said, said
        bus.in_use.clear()
        bus.stuck = False
        bus.sim.odd.clear()
        for _ in range(3):
            await pass_time(call, bus, 10)
        assert not bus.live and not call.app.drivers["out"].timer.stopping()


@pytest.mark.parametrize("rig", BUS_RIGS)
@pytest.mark.parametrize("tool", ["status", "turn-on"])
@pytest.mark.parametrize("how", ["reset", "silence", "late"])
async def test_a_connection_that_died_between_calls_sets_nothing_aside(
    bench, rig, tool, how
):
    """The adapter restarted, and this computer finds it out as it opens the instrument's
    link. No message had gone out, so no reply is owed and no turn-off is needed first.
    ``late``: it didn't restart, and was busy with somebody else's long reading."""
    bus = Bus(rig)
    async with bench(bus) as call:
        name, args = await turned_on(call, bus, "none")
        if tool == "status":
            name, args = "status", {}
            rig.on(bus.sim)
        heard = len(bus.device.heard)
        if how == "silence":
            bus.server.spoil = lambda answer: None
        elif how == "reset":
            bus.when[LINK.encode()] = bus.server.hang_up
        else:
            bus.when[LINK.encode()] = lambda: bus.clock.sleep(8)
        connection = call.app.workers["out"].state.generation
        first = await call(name, **args)
        # An approved call isn't sent again by itself.
        if how == "late":
            assert not first.is_error and bus.live, text(first)
            assert call.app.workers["out"].state.generation == connection
            return
        assert first.is_error is (tool == "turn-on"), text(first)
        assert not first.is_error or len(bus.device.heard) == heard
        again = await call("status")
        assert not again.is_error and bus.live is (tool == "status"), text(again)
        if tool == "turn-on":
            assert not (await call(name, **args)).is_error and bus.live


async def silent(bus, call):
    """It was so as the service started. Nothing but a stop asks it again."""
    assert (await call("status")).is_error
    asked = len(bus.device.heard)
    assert (await call("status")).is_error
    assert len(bus.device.heard) == asked


async def lost(bus, call):
    bus.muted = True
    assert (await call("status")).is_error


async def lost_and_held(bus, call):
    await lost(bus, call)
    bus.hold(10)


async def away(bus, call):
    bus.server.reachable = False
    call.disconnect()
    said = text(await call(bus.rig.stop))
    assert "If it can't confirm off" in said and bus.live, said
    bus.server.reachable = True


async def never_asked(bus, call):
    bus.in_use[WRITE] = bus.clock.monotonic() + 3
    assert (await call("status")).is_error
    bus.in_use.clear()
    if bus.rig.link == LINK:  # on a port of its own it's still the same one
        # What was read before doesn't let an entry go, or limits be raised.
        assert live_in(call.app.workers["out"].state.snapshot, "CH1") == "unknown"
        bus.names = [bus.rig.spoiled]  # which the stop meets only after its OFF


async def adapter_in_use(bus, call):
    call.disconnect()
    bus.at_the_adapter = True
    bus.in_use[CREATE] = bus.clock.monotonic() + 3


async def uploading(bus, call):
    """The longest waveform has gone out, with line feeds in it. It isn't sent unless the
    output reads off: cut short, it could take the OFF for its own data. A supply takes
    none."""
    if not hasattr(bus.rig, "model"):
        return
    for reads in ("1", "?"):
        bus.sim._q_output = lambda unit, reads=reads: reads
        said = text(await call("arb_load", points=[1, 2]))
        assert "may not take a turn-off" in said and "out_output_off" in said, said
    del bus.sim._q_output
    bus.sim._set_output(False, "panel")
    bus.when[b"EMEMORY,#"] = lambda: bus.clock.sleep(26)  # at 10 kB/s
    points = [2570, 3338, 2570, 16382] * 32768
    loaded = await call("arb_load", points=points)
    assert not loaded.is_error, text(loaded)
    data = struct.pack(">131072H", *points).decode("latin-1")
    sent = bus.heard(lambda message: message.startswith("TRACe:DATA"))
    assert sent == [f"TRACe:DATA EMEMORY,#6262144{data}"]
    bus.rig.on(bus.sim)


@pytest.mark.parametrize("rig", STOPPED)
@pytest.mark.parametrize(
    "trouble",
    [silent, lost, lost_and_held, away, never_asked, adapter_in_use, uploading],
)
async def test_a_stop_gets_through_after_trouble(bench, rig, trouble):
    bus = Bus(rig)
    bus.muted = trouble is silent
    async with bench(bus) as call:
        await call("status")
        rig.on(bus.sim)
        await trouble(bus, call)
        bus.muted = False
        said = text(await call(rig.stop))
        assert not bus.live, said
        # It has said who it is, so every call may ask it again.
        call.disconnect()
        if hasattr(rig, "model"):  # which USB's resync would leave, and nothing here
            bus.sim.errors.append((-410, "Query INTERRUPTED"))
        again = await call("status")
        assert not again.is_error, text(again)
        assert "-410" in text(again) or not hasattr(rig, "model"), text(again)


@pytest.mark.parametrize("rig", RIGS)
@pytest.mark.parametrize("how", ["off", "taken", "was on"])
async def test_one_that_is_off_as_beamfind_starts_works_once_it_is_on(bench, rig, how):
    """People switch on only what they use. Nothing but the question who it is went out, so
    no turn-off has to come first. One that did take the question may be on, though the
    adapter's word for that got lost, and so may one that Beamfind turned on before."""
    bus = Bus(rig)
    hears = bus.device.hear

    def hear(data, end):
        if how != "taken":
            return 17  # nobody took it
        bus.server.spoil = lambda answer: None
        error = hears(data, end)
        bus.sim._replies.clear()
        return error

    def lose():
        bus.device.hear = hear
        bus.server.reachable = how == "taken" or rig.link == LINK

    if how != "was on":
        lose()
    async with bench(bus) as call:
        if how == "was on":
            tool, args = await turned_on(call, bus)
            assert not (await call(tool, **args)).is_error and bus.live
            lose()
            call.disconnect()
        assert (await call("status")).is_error
        [unit] = (await call("bench_status")).structured_content["units"]
        kept = how == "taken" or (how == "was on" and rig.link == LINK)
        assert unit["health"] == ("quarantined" if kept else "absent"), unit
        assert ("probably switched off" in unit["health_reason"]) is (how == "off"), (
            unit
        )
        bus.device.hear, bus.server.reachable = hears, True
        again = await call("status")
        assert again.is_error is kept, text(again)
        await call(rig.stop)
        assert not bus.live


@pytest.mark.parametrize("rig", BUS_RIGS)
@pytest.mark.parametrize(
    ("replies", "counts"),
    [
        (["spoiled"], True),
        (["spoiled"] * 99, False),
        (["another"], True),
        ([None], True),  # cut off
        ([None] * 99, False),  # though it hears, and does what it's told
        (["ON\n"], False),  # to an older question, so each one after it is one behind
    ],
    ids=["garbled", "garbled for good", "another", "none", "never", "an old answer"],
)
async def test_no_odd_answer_to_who_is_there_holds_a_stop_back(
    bench, rig, replies, counts
):
    """The connection has proved who is there, so the OFF goes first. After an odd answer
    the stop goes on as after a lost reply, on a new connection. Without the right name
    there, an off says nothing."""
    bus = Bus(rig)
    async with bench(bus) as call:
        await call("status")
        bus.names = [rig.spoiled]  # any other call sends nothing, and may come again
        assert (await call("status")).is_error
        assert not (await call("status")).is_error
        rig.on(bus.sim)
        if replies == ["ON\n"]:
            bus.answer(*replies)
            counts = rig.drops_old_answers
        else:
            bus.names = [getattr(rig, str(name), name) for name in replies]
        if replies == ["spoiled"] * 99:  # another call has met it before
            state = call.app.workers["out"].state
            connection = state.generation
            assert (await call("status")).is_error
            assert state.generation > connection  # which ends every cover
            [unit] = (await call("bench_status")).structured_content["units"]
            assert unit["outputs"]["CH1"] == "unknown"
        began = bus.clock.monotonic()
        said = text(await call(rig.stop))
        assert len(replies) > 1 or bus.clock.monotonic() - began < 15, said
        assert not bus.live and ('"CH1":"off"' in said) is counts, said
        assert ("goes on trying" in said) is not counts, said
        bus.names = []
        bus.sim._replies.clear()
        await stop_through(call, bus)  # it goes on until an answer counts


@pytest.mark.parametrize("rig", RIGS)
@pytest.mark.parametrize("there", ["garbled", "another", "nobody"])
async def test_a_timer_goes_on_until_its_instrument_is_back(bench, rig, there):
    bus = Bus(rig)
    async with bench(bus) as call:
        tool, args = await turned_on(call, bus, timer_s=30)
        assert not (await call(tool, **args)).is_error and bus.live
        reply = {"garbled": rig.spoiled, "another": rig.another}.get(there)
        said = {} if reply is None else {b"*IDN?\n": f"{reply}\n".encode("latin-1")}
        real = bus.server.devices[rig.link]
        bus.server.devices[rig.link] = SimAnswerer(said)
        call.disconnect()
        for _ in range(12):
            await pass_time(call, bus, 10)
        assert bus.live
        [unit] = (await call("bench_status")).structured_content["units"]
        assert unit["outputs"]["CH1"] == "unknown"
        bus.server.devices[rig.link] = real
        for _ in range(2):
            await pass_time(call, bus, 10)
        assert not bus.live


@pytest.mark.parametrize("rig", RIGS)
@pytest.mark.parametrize(
    "how", ["held", "in use", "held before", "in use, live", "slow", "too slow"]
)
async def test_no_turn_on_comes_late(bench, rig, how):
    """Another instrument takes the bus just as the approved turn-on is sent, or an
    approved live change. On a port of its own a supply may also be slower to answer, but a
    question that isn't taken ends the call soon."""
    bus = Bus(rig)
    async with bench(bus) as call:
        tool, args = await turned_on(call, bus)
        now = bus.clock.monotonic

        def taken():
            if how == "held":
                bus.hold(40)
            else:
                bus.in_use[WRITE] = now() + 3

        if how == "in use, live":
            assert not (await call(tool, **args)).is_error
            tool, args = "set_live", await rig.to_042(call)
            bus.when[b"0.42"] = taken
        elif "slow" in how:
            bus.slow = [4] * (5 if how == "slow" else 8)
        elif how == "held before":  # at a question on the way there
            bus.when[rig.asks_on] = lambda: bus.hold(25)
        else:
            bus.when[rig.on_bytes] = taken
        began = now()
        said = text(await call(tool, **args))
        own, slow = rig.link != LINK, "slow" in how
        dropped = own and how == "held before"  # its question isn't taken in time
        if slow or dropped:
            assert now() - began < (45 if slow else 15)
        else:
            assert now() - began < (35 if how == "held before" else 15)
        ended = [each["status"] for each in call.app.journal.operations()]
        if how == "slow" and rig.cls == "SupplyOnPort":
            assert ended == ["done"] and bus.live, said
            return
        if how == "in use, live":
            assert ended == ["done", "failed"] and "Nothing was changed" in said, said
            return
        if how == "held":  # handed over, so nobody knows
            assert "may be on" in said and "bus was busy" in said, said
        else:
            assert ended in ([], ["failed"]) and "may be on" not in said, said
            why = "or it answers slowly" if own else "The bus was busy"
            assert why in said or dropped or not (slow or how == "held before"), said
        bus.hold(0)
        bus.in_use.clear()
        assert not (await call(rig.stop)).is_error
        assert not bus.live and not bus.heard(rig.is_on)


async def test_no_second_on_comes_late(bench):
    """A supply's port takes the first ON in time, but so slowly that the next is too late."""
    bus = Bus(SUPPLY_PORT)
    async with bench(bus) as call:
        for name in ("CH1", "CH2"):
            await call("configure", channel=name, volts=1, amps=0.5)
        seen = await call("preview_output_on", channels=["CH1", "CH2"], timer_s=300)
        assert not seen.is_error, text(seen)
        late = bus.clock.monotonic() + 31
        bus.slow = [3] * 6
        bus.when[b"CH1,ON"] = lambda: bus.clock.sleep(late - bus.clock.monotonic())
        said = text(await call("output_on", **seen.structured_content["arguments"]))
        assert "CH1 is on, CH2 is not" in said and "30 s since your Yes" in said, said
        assert bus.sim.channel("CH1").output and not bus.sim.channel("CH2").output
        assert not (await call("output_off")).is_error


@pytest.mark.parametrize("rig", BUS_RIGS)
@pytest.mark.parametrize("what", ["own", "bench_safe", "timer", "turn-on", "status"])
@pytest.mark.parametrize("which", ["other", "same", "serial"])
async def test_somebody_put_another_one_there(bench, rig, what, which):
    """The adapter stays, and the one before may still be on. ``fits``: the new one could be
    the one in the bench file, by its outputs. Then it's taken from the next call on."""
    bus, fits = Bus(rig), which != "other"
    async with bench(bus) as call:
        tool, args = await turned_on(call, bus)
        if what != "turn-on":
            await call(tool, **args)
            assert bus.live
            tool, args = {"own": rig.stop}.get(what, what), {}
        there = rig.another_there(bus.clock, *rig.others[which])
        ours, other = bus.device, OnTheBus(there, bus.clock)
        bus.server.devices[LINK] = other
        rig.on(there, ["CH1"])  # the timer's
        state = call.app.workers["out"].state
        connection = state.generation
        state.remote = "unknown"  # a panel not given back, which isn't this one's
        await call("bench_release", instruments=["out"])
        await settle(call.app)
        assert not other.heard
        if what == "timer":
            await pass_time(call, bus, 310)
        result = None if what == "timer" else await call(tool, **args)
        said = "" if result is None else text(result)
        if what == "status" and fits:
            said = str(result.structured_content["notes"])
        assert state.generation > connection or not fits  # which ends every cover
        stops = what in ("own", "bench_safe", "timer")
        assert '"all_off":true' not in said, said
        assert bool(other.heard and rig.is_off(other.heard[0])) is stops, other.heard
        assert not any(map(rig.is_on, other.heard))
        bench_says = await call("bench_status")
        if fits:
            assert "it was a" in said or what == "timer", said
            assert "Check it at its panel" in text(bench_says), text(bench_says)
        if what not in ("status", "timer"):  # which have read the new one by now
            [unit] = bench_says.structured_content["units"]
            # A stop goes on at once, and by now it may have read the new one.
            read = {"unknown", rig.off_again if stops and fits else "unknown"}
            assert unit["outputs"]["CH1"] in read
        # Nor does a new address in the bench file leave this one's timer behind.
        moved = {"before": {"link": LINK}, "after": {"link": "gpib0,6"}}
        assert "remove the entry" in text(await edit(call.client, "out", **moved))
        again = await call(rig.stop)
        assert not again.is_error is fits and not rig.live(there)
        bus.server.devices[LINK] = ours
        await call(rig.stop)
        await stop_through(call, bus)


@pytest.mark.parametrize("rig", RIGS)
@pytest.mark.parametrize(
    "then", ["a neighbour", "silence", "a stop", "a stop next to it"]
)
async def test_an_answer_waits_for_the_bus_and_no_stop_for_it(bench, rig, then):
    """A neighbour takes the bus between a question and its answer. If it's the instrument
    that says nothing, a turn-off waits as long as one answer takes, and no longer, also
    one of another instrument there. On a port of its own there's no bus to wait for."""
    own = rig.link != LINK
    bus = Bus(rig)
    async with bench(bus) as call:
        assert not (await call("status")).is_error
        rig.on(bus.sim)
        worker, now = call.app.workers["out"], bus.clock.monotonic
        loop, stops, heard = asyncio.get_running_loop(), [], bus._handle
        session = copy_context()
        clock = {"clock": now, "sleep": bus.clock.sleep, "connect": bus.server.connect}
        other = vxi11.Vxi11Transport(ADDRESS, "gpib0,7", adapter="inst0", **clock)
        other.waits_for_bus = True  # it's in the middle of a stop
        other.open()
        if then != "a stop next to it":
            other.let_go(now() + 1)

        def ask_to_stop():
            stops.append(asyncio.ensure_future(call(rig.stop)))

        def once(message):
            bus.sim.handle = heard
            if then == "a neighbour":
                heard(message)
                return bus.hold(12)
            bus.began = now()
            if then == "a stop":
                loop.call_soon_threadsafe(ask_to_stop, context=session)
                until = time.monotonic() + 10
                while not worker._turn_off_waiting():
                    assert time.monotonic() < until
                    time.sleep(0.001)

        def handle(message):
            if rig.asks_on in message:
                return once(message)
            return heard(message)

        bus.sim.handle = handle
        found = await call("status")
        if then == "a neighbour":
            assert found.is_error is own, text(found)
            assert (worker.state.health == "ok") is not own and bus.live
        elif then == "silence":
            assert found.is_error and now() - bus.began < (3 if own else 21)
            assert own or now() - bus.began > 15
        elif then == "a stop next to it":
            assert found.is_error and now() - bus.began < 3
        else:
            said = text(await stops[0])
            assert not bus.live and now() - bus.began < 6, said
        bus.hold(0)
        bus.sim._replies.clear()
        other.close()
        await call(rig.stop)
        await stop_through(call, bus)


@pytest.mark.parametrize("rig", BUS_RIGS)
async def test_a_new_connection_has_proved_nothing(bench, rig):
    """A call finds the old one cut and tries again, and another one is there."""
    bus = Bus(rig)
    async with bench(bus) as call:
        await call("status")
        there = rig.another_there(bus.clock, *rig.others["other"])
        bus.server.devices[LINK] = other = OnTheBus(there, bus.clock)
        call.disconnect()
        for tool in ("status", rig.stop):
            assert (await call(tool)).is_error
        assert set(other.heard) == {"*IDN?"}
        bus.server.devices[LINK] = bus.device
        await stop_through(call, bus)


DOUBTS = {
    "another": lambda bus: bus.names.append(bus.rig.another),
    "another of its kind": lambda bus: bus.names.append(
        f"TEKTRONIX,{bus.rig.model},7,SCPI:99.0 FV:1.1.9"
    ),
    "garbled": lambda bus: bus.names.append(bus.rig.spoiled),
    "no answer": lambda bus: bus.names.append(None),
    "not asked": lambda bus: bus.in_use.update({WRITE: bus.clock.monotonic() + 1}),
    "a new connection": lambda bus: None,
    # Which an adapter doesn't notice
    "a power cycle": lambda bus: bus.sim._queue(-500),
}


@pytest.mark.parametrize("rig", [rig for rig in RIGS if "generator" in rig.id])
@pytest.mark.parametrize("doubt", DOUBTS)
async def test_no_live_change_goes_out_after_a_doubt_who_is_there(bench, rig, doubt):
    """The session may change the signal within the approved range, until an answer to who
    is there isn't the right one or a new connection begins. The right answer afterwards
    doesn't bring that back, nor a grant."""
    bus = Bus(rig)
    async with bench(bus) as call:
        tool, args = await turned_on(call, bus)
        assert not (await call(tool, **args)).is_error
        assert not (await call("configure", frequency=2000)).is_error
        assert rig.needs in call.app.drivers["out"].grant_notes({})[-1]
        grant = {"CH1": {"high": 1, "low": -1}}
        notes = (await call("preview_output_on", grant=grant)).structured_content
        given = {"envelope": {"out": grant}, "notes": notes["grant_notes"]}
        armed = await call("bench_arm", minutes=30, label="a sweep", **given)
        # Only a confirmed one can have a grant.
        assert armed.is_error is (rig.model != "AFG2021"), text(armed)
        if doubt == "a new connection" or rig.link != LINK:  # which is asked only then
            call.disconnect()
        DOUBTS[doubt](bus)
        for _ in range(3):
            refused = await call("configure", frequency=3000)
            assert refused.is_error, text(refused)
            bus.clock.sleep(2)
        assert bus.live and bus.sim.setup.frequency == 2000
        assert not (await call("bench_status")).structured_content["grants"]
        if doubt == "no answer":  # after which nothing goes out before a stop
            await call(rig.stop)
            rig.on(bus.sim)
            refused = await call("configure", frequency=3000)
        assert not bus.heard(lambda message: "3000" in message)
        assert "no current approval" in text(refused), text(refused)


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"identity_sequence": None}, "can't say who it is"),
        ({"over_network": False}, "doesn't say over_network"),
    ],
)
def test_a_class_says_that_it_can(changes, says):
    check_driver(SupplyOnBus)
    sequence = {"identity_sequence": IdentitySequence()}
    with pytest.raises(TypeError, match=says):
        check_driver(
            type("Bad", (SupplyOnBus,), {"model": "bad", **sequence, **changes})
        )
