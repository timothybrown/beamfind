"""The Keithley 2230 driver: connection, status, configuration and turning off (Task 15).

The driver runs as the server runs it: under a real InstrumentWorker, over the
server's kind of transport (a UsbtmcTransport reading blind, StbMode.NONE) around a
SimKernelPort and a Sim2230 with 10 Ω on CH1, all on one fake clock (rulings R13 and
R15). Its tools are called through their ToolSpec handlers, with a stand-in for Task
18's App that holds the worker.

Each test cites where its behaviour comes from: the brief (plan Task 15), a ruling,
the design, or the bench (docs/Instruments.md).
"""

import ast
import asyncio
import copy
import errno
import inspect
import itertools
import json
import math
import re
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    LIMITS_2220,
    WIRING_2220,
    FakeClock,
    FakeSysfs,
    power_on_notices,
    set_up,
    timed,
)
from pydantic import ValidationError

import beamfind
from beamfind import bench_tools
from beamfind.bench_tools import SAFE_S, _safe_sequence
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import CommandArgs, _command_set, _query_sequence
from beamfind.config import ChannelLimit, ConfigError, load_bench
from beamfind.effects import Effect
from beamfind.instruments import keithley2230 as k2230
from beamfind.instruments.base import (
    CallContext,
    Identity,
    ModelRow,
    SafeReport,
    ToolError,
    check_driver,
)
from beamfind.instruments.keithley2230 import (
    ChannelSettings,
    Keithley2230,
    live_verdict,
    off_verdict,
)
from beamfind.instruments.loader import load_drivers
from beamfind.journal import Journal
from beamfind.sim import keithley2230 as sim_k2230
from beamfind.sim.keithley2230 import SAVE_DELAY_S, Sim2230
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports import discovery
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded, DeviceGone
from beamfind.transports.discovery import find_usbtmc
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.workers import (
    Authority,
    Health,
    InstrumentWorker,
    Priority,
    Refused,
    SequenceContext,
    UnitState,
)

pytestmark = pytest.mark.anyio

EXAMPLE = Path(__file__).resolve().parents[2] / "deploy" / "bench.example.toml"
# The behavioural tests' bench file: the example's supply, a cap asked for on each
# channel.
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "bench.toml"

TOKEN = "token-a"
READER = Authority(TOKEN, "session A", "none")
SAFE = Authority(TOKEN, "session A", "safe")
WAIT_S = 5.0  # real seconds a test waits for the worker thread
PAIR_UNKNOWN = {"V1+V2": "unknown", "I1+I2": "unknown"}
PAIR_REASONS = ["V1+V2 unknown", "I1+I2 unknown"]
ALL_OFF = {"CH1": "off", "CH2": "off", "CH3": "off"} | {"V1+V2": "off", "I1+I2": "off"}
# The queries the bench saw answered in local mode (ruling R33): every other query
# may wedge the 2230 there.
LOCAL_QUERIES = {
    "*IDN?",
    "OUTPUT?",
    "SYSTEM:ERROR?",
    "VOLTAGE?",
    "CURRENT?",
    "CHANNEL:OUTPUT?",
    "OUTPUT:ENABLE?",
}
LOCAL_READINGS = ("MEASURE:VOLTAGE? ", "MEASURE:CURRENT? ", "FETCH:POWER? ")


class App:
    """Task 18's App, as far as the driver's tools use it: the unit's worker."""

    def __init__(self, workers: dict[str, InstrumentWorker]) -> None:
        self.workers = workers


async def _no_progress(progress, total, message) -> None:
    return None


class ModeRecordingSim(Sim2230):
    """A Sim2230 that records each message with whether it arrived in remote mode."""

    def __init__(self, *args, **kwargs) -> None:
        self.modes: list[tuple[str, bool]] = []
        super().__init__(*args, **kwargs)

    def handle(self, message: bytes) -> None:
        self.modes.append((message.decode("latin-1").removesuffix("\n"), self.remote))
        super().handle(message)


class Rig:
    """A started worker running Keithley2230 against a Sim2230 on a fake clock."""

    def __init__(self, journal_dir: Path, unit, sim: Sim2230, clock: FakeClock):
        # Remote while held (Task 31): what the App's hold would say ("free" leaves
        # every Task 15 and 16 test as it was), and each takeover reported, after
        # which hold says "taken_back", as the App's leases would.
        self.hold = "free"
        self.takeovers: list[tuple[str, str]] = []
        self.clock = clock
        self.sim = sim
        self.unit = unit
        self.driver = Keithley2230(unit, sleep=clock.sleep)
        self.catalog = load_catalog(Keithley2230.catalog_path())
        self.journal = Journal(journal_dir)
        self.worker = InstrumentWorker(
            unit,
            self.driver,
            self.open_transport,
            self.catalog,
            self.journal,
            admit=lambda authority, unit, *, label: None,
            authorize=lambda *args, **kwargs: None,
            finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
            on_generation=lambda unit, generation: None,
            hold=lambda unit: self.hold,
            on_taken_back=self.on_taken_back,
            clock=clock.monotonic,
            sleep=clock.sleep,
            kernel_log=lambda usb_path, since: [],  # never the real journalctl
        )
        self.app = App({unit.name: self.worker})
        self.specs = {spec.name: spec for spec in self.driver.tool_specs(unit.name)}
        self.holds: list[threading.Event] = []

    def on_taken_back(self, unit: str, detail: str) -> list[dict]:
        self.takeovers.append((unit, detail))
        self.hold = "taken_back"
        return []

    def hold_next(self, prefix: str) -> threading.Event:
        """The sim's hold_next, released at teardown if a failing test didn't."""
        event = self.sim.hold_next(prefix)
        self.holds.append(event)
        return event

    def open_transport(self) -> UsbtmcTransport:
        return UsbtmcTransport(
            lambda: SimKernelPort(
                self.sim, self.clock.monotonic, sleep=self.clock.sleep
            ),
            Keithley2230.stb_mode,
            usb_path="1-8.4",
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    @property
    def state(self) -> UnitState:
        return self.worker.state

    def busy(self) -> list[str]:
        """Each output that the snapshot doesn't have as off, and the driver's reasons."""
        layout, known = (
            self.driver.layout,
            (self.state.snapshot or {}).get("channels", {}),
        )
        live = {
            name: known.get(name, {}).get("live", "unknown")
            for name in (*layout.channels, *layout.combined_outputs)
        }
        lit = [f"{name} {state}" for name, state in live.items() if state != "off"]
        return lit + self.driver.busy_reasons(self.state)

    async def initialize(self) -> None:
        """Start-up (open, identify, on_connect, snapshot), and wait for it."""
        self.worker.initialize()
        await self.settle()

    async def settle(self) -> None:
        """Return once everything queued before now has run."""
        await self.run(lambda ctx: None, writes=False, priority=Priority.JOB)

    async def call(self, tool: str, arguments: dict | None = None, *, authority=READER):
        spec = self.specs[f"supply_{tool}"]
        args = spec.input_model.model_validate(arguments or {})
        call = CallContext(
            session=None,
            app=self.app,
            authority=authority,
            report_progress=_no_progress,
        )
        return await spec.handler(call, args)

    async def run(
        self,
        fn,
        *,
        writes: bool = True,
        authority: Authority = READER,
        priority: Priority = Priority.NORMAL,
        allow_unhealthy: bool = False,
        label: str = "test",
    ):
        return await self.worker.submit(
            fn,
            label=label,
            authority=authority,
            writes=writes,
            deadline_s=30.0,
            priority=priority,
            allow_unhealthy=allow_unhealthy,
        )

    async def bench_safe(self):
        """What bench_safe submits on a quarantined or wedged unit (ruling R1)."""
        return await self.run(
            self.driver.emergency_off,
            authority=SAFE,
            priority=Priority.SAFE,
            allow_unhealthy=True,
            label="bench_safe",
        )

    async def stop_once(self):
        """A turn-off of the whole supply with no second try, as when no time is left
        for one: a reply it loses goes to the driver's own recovery."""
        return await self.run(
            lambda ctx: self.driver._turn_off(ctx, None),
            priority=Priority.SAFE,
            label="supply_output_off",
        )

    def sent_since(self, mark: int) -> list[str]:
        return self.sim.received[mark:]


@pytest.fixture
async def make_rig(tmp_path, unit_config):
    rigs: list[Rig] = []

    def make(*, unit=None, sim_class=Sim2230, **sim_options) -> Rig:
        clock = FakeClock()
        options = {"loads": {"CH1": 10.0}} | sim_options
        sim = sim_class(clock=clock.monotonic, **options)
        journal_dir = tmp_path / f"rig{len(rigs)}"
        journal_dir.mkdir()
        rig = Rig(journal_dir, unit or unit_config(), sim, clock)
        rigs.append(rig)
        rig.worker.start()
        return rig

    yield make
    for rig in rigs:
        for event in rig.holds:
            event.set()
        await rig.worker.stop(drain_s=WAIT_S)
        # stop() waits on the fake clock: wait for the thread itself too.
        thread = rig.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


async def wait_until(condition) -> None:
    """Wait for something the worker thread does, such as reaching a held message."""
    end = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.001)


def panel_on(sim: Sim2230, *channels: str) -> None:
    """Enable ``channels`` and press Output, from the front panel."""
    for channel in channels:
        sim.panel_enable(channel, True)
    if not sim.master:
        sim.panel_press_output()


async def replug(rig: Rig) -> None:
    """Unplug and replug the sim, then open the new connection generation."""
    generation = rig.state.generation
    rig.sim.gone = True
    rig.sim.gone = False
    await rig.call("status")
    assert rig.state.generation == generation + 1


class UnreadableChannelSim(Sim2230):
    """CH1's CHANNEL:OUTPUT? is malformed, so its state is unknown (probe P2)."""

    def _channel_output(self, call):
        if self.selected == "CH1":
            call.none()
            return "malformed"
        return super()._channel_output(call)


def is_write(message: str) -> bool:
    return "?" not in message


def selection_at_each(messages: list[str], start: str) -> list[tuple[str, str]]:
    """Each message with the channel selected when it arrived (assuming each select
    took effect), starting from ``start``."""
    selected, out = start, []
    for message in messages:
        out.append((message, selected))
        if message.startswith("INSTRUMENT:SELECT "):
            selected = message.split()[1]
    return out


# The driver's identity and constants (brief: Interfaces)


def test_driver_declaration():
    d = Keithley2230
    assert d.model == "keithley2230"
    assert d.models is k2230.KEITHLEY_ROWS  # test_the_keithley_table checks it
    assert d.vid == "05e6"
    assert d.pids() == ("2230", "2220")
    assert d.catalog_file == "keithley2230.json"
    assert d.output_bearing is True
    assert d.predicates == frozenset({"selected_channel_live", "named_channel_live"})
    # Task 10: READ_STB fails with EIO on this firmware, so replies are read blind.
    assert d.stb_mode is StbMode.NONE
    # Ruling R45: no standing notice speaks of power-on output. The unit's Output
    # Recall setting, which Beamfind can't read, is a note once per connection
    # instead (OUTPUT_RECALL_NOTE).
    assert not hasattr(d, "POWER_ON_NOTICE")
    # The channels and their ratings are the unit's layout (design §7).
    assert not hasattr(d, "MODEL_MAX") and not hasattr(d, "CHANNELS")
    three = k2230.LAYOUT_2230
    assert {name: three.rating(name) for name in three.channels} == {
        "CH1": (30.0, 1.5),
        "CH2": (30.0, 1.5),
        "CH3": (6.0, 5.0),
    }
    assert d.QUANTUM == 0.001
    assert (d.SETTLE_S, d.OFF_VOLTS) == (0.5, 0.1)
    assert d.ChannelName.__args__ == ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    # The catalog names exactly the predicates the driver can establish.
    assert set(load_catalog(d.catalog_path()).predicates) == d.predicates


def test_the_package_loads_it():
    assert load_drivers(None)["keithley2230"] is Keithley2230


def test_simulator_has_10_ohms_on_ch1(tmp_path, unit_config):
    sim = Keithley2230.simulator(unit_config(), tmp_path / "sim.json", None, "STALL")
    assert isinstance(sim, Sim2230)
    assert sim.loads == {"CH1": 10.0}
    assert sim.state_file == tmp_path / "sim.json"
    assert (sim.kill_after, sim.stall_after) == (None, "STALL")


def test_tools(unit_config):
    # This task's tools; Task 16's file checks the whole set and the marked ones.
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    here = {
        "supply_status": Effect.PASSIVE,
        "supply_configure": Effect.CONFIGURE,
        "supply_output_off": Effect.CONFIGURE,
    }
    assert {name: specs[name].effect for name in here} == here
    assert not any(specs[name].marked for name in here)
    assert specs["supply_status"].read_only
    assert specs["supply_output_off"].output_model is SafeReport


def strings(value) -> list[str]:
    """Every string in a JSON value, keys and values."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in [*strings(k), *strings(v)]]
    if isinstance(value, list):
        return [s for item in value for s in strings(item)]
    return []


def test_no_text_promises_power_up_off(unit_config):
    """The supply powers up with its outputs off only while its Output Recall setting
    is off, and Beamfind can't read that setting (Instruments, 2026-12-13). Scan
    the README, the guide pages, catalog, driver, simulator and tool descriptions
    and schemas for unconditional promises about power-up."""
    promise = re.compile(r"always powers? up", re.IGNORECASE)
    texts = strings(json.loads(Keithley2230.catalog_path().read_text()))
    texts += [inspect.getsource(k2230), inspect.getsource(sim_k2230)]
    root = Path(__file__).resolve().parents[2]
    for page in [root / "README.md", *sorted((root / "guide").glob("*.md"))]:
        texts += page.read_text(encoding="utf-8").splitlines()
    for spec in Keithley2230(unit_config()).tool_specs("supply"):
        texts += [spec.title, spec.description]
        texts += strings(spec.input_model.model_json_schema())
        texts += strings(spec.output_model.model_json_schema())
    found = [text for text in texts if promise.search(text)]
    assert found == []


def guide_passages() -> list[str]:
    """The paragraphs and list items of the README and every guide page, each joined
    into one string. Not the pages of the HP 66xx and the E3631A: their Output On/Off key
    needs Local first, and the display of the first says Dis."""
    root = Path(__file__).resolve().parents[2]
    lines: list[str] = []
    for page in [root / "README.md", *sorted((root / "guide").glob("*.md"))]:
        if page.name in ("hp66xx.md", "hp-e3631a.md"):
            continue
        lines += [*page.read_text(encoding="utf-8").splitlines(), ""]
    passages: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line.strip() or re.match(r"\s*(?:[-*]|\d+\.)\s", line):
            if current:
                passages.append(" ".join(current))
            current = []
        if line.strip():
            current.append(line.strip())
    if current:
        passages.append(" ".join(current))
    return passages


def test_the_guide_stop_action_is_menu_then_output_while_a_display_shows_readings():
    """The stop action at the panel, in the order the owner set. In REM the panel
    ignores every key but Menu, so Menu comes first. The Output key turns every
    enabled channel on or off together (Keithley Series 2200 user manual, p. 7):
    it toggles, so pressing it with the outputs off, as after a timer's expiry or
    a Beamfind turn-off, which leave the enables set, turns them on. With the
    outputs off, every channel's display shows OFF (p. 16), so that is the check
    before pressing it. Every passage there that tells the reader to press Output
    names the REM and Menu step before it, says that the key toggles, and gives
    the OFF display check, never a light on the key, which neither the manual
    nor the bench has shown."""
    press_output = re.compile(
        r"(?i:\bpress(?:es|ed|ing)?\b)[^.]*?\bOutput\b(?!\**\s+Recall)"
    )
    menu_first = re.compile(r"\bREM\b[^.]*\bMenu\b")
    off_display = re.compile(r"\bdisplay shows\b[^.:;]*\bOFF\b")
    told = [p for p in guide_passages() if press_output.search(p)]
    assert len(told) >= 2  # the stop action, on the supply's page and the safety page
    for passage in told:
        press = press_output.search(passage)
        menu = menu_first.search(passage)
        assert menu is not None and menu.start() < press.start(), passage
        assert "toggle" in passage, passage
        assert off_display.search(passage), passage
        assert not re.search(r"\blit\b", passage), passage


def runtime_texts() -> list[tuple[str, str]]:
    """Every string src/beamfind builds at run time, as (where, text): each literal,
    implicit concatenations joined, an f-string with its fields shown as ``{}``.
    Docstrings are left out."""
    root = Path(beamfind.__file__).parent
    found = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                skip.update(id(value) for value in node.values)
            body = getattr(node, "body", None)
            if (
                isinstance(body, list)
                and body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                skip.add(id(body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(
                    v.value if isinstance(v, ast.Constant) else "{}"
                    for v in node.values
                )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
            ):
                text = node.value
            else:
                continue
            found.append((f"{path.relative_to(root)}:{node.lineno}", text))
    return found


def test_no_runtime_text_offers_the_output_key_without_its_caveats():
    """What the service tells the person at the bench follows the guide's stop
    action. Any run-time text that offers the panel's Output key as a way to turn
    outputs off says that the key toggles and gives the OFF display check, since
    pressed with the outputs off it turns every enabled channel on (Opus's
    re-review of the fix wave). Text that only warns that the key turns a channel
    on needs neither."""
    key = re.compile(
        r"\bOutput key\b|(?i:\bpress(?:es|ed|ing)?\b)[^.;]*\bOutput\b(?!\s+Recall)"
    )
    off = re.compile(r"\boff\b", re.IGNORECASE)
    texts = runtime_texts()
    assert len(texts) > 1000  # the scan reads the whole package
    offered = [
        (where, text) for where, text in texts if key.search(text) and off.search(text)
    ]
    bare = [
        (where, text)
        for where, text in offered
        if "toggle" not in text or not re.search(r"\bOFF\b", text)
    ]
    assert bare == []


def test_paired_2220_framing_docs_do_not_state_unchecked_behavior_as_fact():
    """That a 2220 ignores a CH2 selection in series or parallel is assumed from
    the bench's 2230 and isn't checked on a 2220, so begin_write's paragraph on
    the paired 2220 says so rather than stating it (Sol's re-review of the fix
    wave; the merged final review's G19)."""
    paragraphs = inspect.getdoc(Keithley2230.begin_write).split("\n\n")
    paired_2220 = next(p for p in paragraphs if p.startswith("A 2220 in series"))
    assert "which the supply ignores" not in paired_2220, (
        "begin_write states the 2220 ignores CH2 without qualifying the assumption"
    )
    assert "assumed" in paired_2220
    assert "checked on a 2220" in paired_2220


def test_the_output_recall_note(unit_config):
    """The note for each connection's first result, on every model the table lists:
    the unit's Output Recall setting may bring outputs back on at power-up, and
    nothing remote reads it."""
    note = (
        "If Output Recall is on (Menu > User Settings), outputs that were on when the"
        " supply lost power, or were turned off a second or two before, come back on"
        " when it powers up; Beamfind can't read that setting."
    )
    assert k2230.OUTPUT_RECALL_NOTE == note
    for layout, unit in (
        (k2230.LAYOUT_2230, unit_config()),
        (k2230.LAYOUT_2220, unit_2220(unit_config)),
    ):
        driver = Keithley2230(unit)
        for row in k2230.KEITHLEY_ROWS:
            if row.layout is not layout:
                continue
            for firmware in ("1.15-1.03", "9.99-9.99"):
                identity = Identity(row, "1234567", firmware)
                assert driver.connection_notes(identity) == [note]


def test_tool_inputs_are_checked(unit_config):
    specs = {s.name: s for s in Keithley2230(unit_config()).tool_specs("supply")}
    configure = specs["supply_configure"].input_model
    output_off = specs["supply_output_off"].input_model
    for bad in (
        {},
        {"channels": {}},  # at least one channel
        {"channels": {"CH1": {}}},  # each with at least one field
        {"channels": {"CH4": {"volts": 1.0}}},
        {"channels": {"CH1": {"volts": -1.0}}},
        {"channels": {"CH1": {"volts": math.nan}}},
        {"channels": {"CH1": {"amps": math.inf}}},
        {"channels": {"CH1": {"volts": "5"}}},
        {"channels": {"CH1": {"enabled": "yes"}}},
        {"channels": {"CH1": {"volts": 1.0, "ovp": 2.0}}},  # unknown keys refused
    ):
        with pytest.raises(ValidationError):
            configure.model_validate(bad)
    assert configure.model_validate({"channels": {"CH2": {"enabled": False}}})
    # A turn-off's names are never refused for their shape.
    for names in ([], ["CH1", "CH1"], ["ch4"]):
        assert output_off.model_validate({"channels": names}).channels == names
    assert output_off.model_validate({"channels": "CH2"}).channels == ["CH2"]
    assert output_off.model_validate({}).channels is None
    assert output_off.model_validate({"channels": ["CH2"]}).channels == ["CH2"]


# validate_unit and the channel layout (design §7; Review Focus 5)


def unit_2220(unit_config, **overrides):
    """A valid two-channel unit: the example bench file's CH1 and CH2."""
    return unit_config(limits=LIMITS_2220, wiring=WIRING_2220, **overrides)


def unit_for(unit_config, layout, **overrides):
    """A valid unit whose limits give ``layout``."""
    if layout is k2230.LAYOUT_2220:
        return unit_2220(unit_config, **overrides)
    return unit_config(**overrides)


# A test that runs on each layout, its ids "2230" and "2220": the mutation check
# names each layout's cases in a group of its own (tools/safety_mutants.py).
layouts = pytest.mark.parametrize(
    "layout", [k2230.LAYOUT_2230, k2230.LAYOUT_2220], ids=["2230", "2220"]
)
# Each layout's channel outside the grant and, on the 2230, outside every combined
# output: what a test leaves live while it turns CH1 off.
OTHER = {k2230.LAYOUT_2230.name: "CH3", k2230.LAYOUT_2220.name: "CH2"}


def rig_options(unit_config, layout) -> dict:
    """``make_rig``'s options for a rig of ``layout``: a unit whose limits give it,
    and the sim playing its base model."""
    model = "2220-30-1" if layout is k2230.LAYOUT_2220 else "2230-30-1"
    return {"unit": unit_for(unit_config, layout), "model": model}


def opt_in_cap_options(unit_config, layout, *, ch1_volts=12.0):
    options = rig_options(unit_config, layout)
    managed = OTHER[layout.name]
    limits = {
        name: {"volts": 3.6, "amps": 0.3, "supply_volts_cap": name == managed}
        for name in layout.channels
    }
    limits["CH1"] = {"volts": ch1_volts, "amps": 1.0}
    return options | {
        "unit": unit_config(
            limits=options["unit"].limits | limits, wiring=options["unit"].wiring
        )
    }


def output_on_args(name, volts, amps):
    return timed(
        {
            "channels": [name],
            "expect": {name: {"volts": volts, "amps": amps}},
            "timer_s": 60,
        }
    )


def cap_writes(rig, mark=0):
    return [
        (send.channel, send.text)
        for send in rig.sim.sent[mark:]
        if send.text.startswith(("VOLTAGE:LIMIT ", "VOLTAGE:LIMIT:STATE "))
    ]


@layouts
async def test_connect_installs_caps_only_where_asked(make_rig, unit_config, layout):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    await rig.initialize()
    managed = OTHER[layout.name]
    assert cap_writes(rig) == [
        (managed, "VOLTAGE:LIMIT 3.6"),
        (managed, "VOLTAGE:LIMIT:STATE ON"),
    ]
    status = await rig.call("status")
    assert status.channels[managed].cap == "managed"
    assert all(c.cap == "off" for name, c in status.channels.items() if name != managed)


@layouts
async def test_output_on_requires_only_managed_caps(make_rig, unit_config, layout):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    await rig.initialize()
    rig.sim.panel_set_vlimit("CH1", 12, False)
    set_up(rig.sim).panel_set("CH1", volts=0, amps=0)
    mark = len(rig.sim.sent)
    result = await rig.call("output_on", output_on_args("CH1", 0, 0))
    assert result.live["CH1"] == "on"
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert cap_writes(rig, mark) == []
    await rig.call("output_off")
    await rig.call("configure", {"channels": {"CH1": {"enabled": False}}})
    managed = OTHER[layout.name]
    rig.sim.panel_set_vlimit(managed, 5, True)
    set_up(rig.sim, managed).panel_set(managed, volts=0, amps=0)
    mark = len(rig.sim.sent)
    result = await rig.call("output_on", output_on_args(managed, 0, 0))
    assert result.live[managed] == "on"
    assert cap_writes(rig, mark) == [
        (managed, "VOLTAGE:LIMIT 3.6"),
        (managed, "VOLTAGE:LIMIT:STATE ON"),
    ]
    wire = [send.text for send in rig.sim.sent[mark:]]
    assert (
        wire.index("VOLTAGE:LIMIT 3.6")
        < wire.index("VOLTAGE:LIMIT?", wire.index("VOLTAGE:LIMIT 3.6"))
        < wire.index("VOLTAGE:LIMIT:STATE ON")
        < wire.index("OUTPUT ON")
    )


@layouts
async def test_found_cap_is_reported_and_binds(make_rig, unit_config, layout):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    set_up(rig.sim).panel_set("CH1", volts=6, amps=0.2)
    rig.sim.panel_set_vlimit("CH1", 5, True)
    await rig.initialize()
    status = (await rig.call("status")).channels["CH1"]
    assert (status.cap, status.vlimit, status.vlimit_on) == (
        "found, not managed by Beamfind",
        5.0,
        True,
    )

    async def configure(volts):
        return await rig.call("configure", {"channels": {"CH1": {"volts": volts}}})

    async def direct(volts):
        app = SimpleNamespace(
            config=SimpleNamespace(units={"supply": rig.unit}),
            workers=rig.app.workers,
            catalogs={"supply": rig.catalog},
            drivers={"supply": rig.driver},
        )
        return await _command_set(
            CallContext(None, app, READER, _no_progress),
            CommandArgs(instrument="supply", command=f"VOLTage {volts}"),
        )

    async def turn_on(volts):
        return await rig.call("output_on", output_on_args("CH1", volts, 0.2))

    async def set_live(volts, before):
        return await rig.call(
            "set_live",
            {
                "channel": "CH1",
                "volts": volts,
                "expect_before": {"volts": before, "amps": 0.2},
                "timer_s": 60,
            },
        )

    mark = len(rig.sim.received)
    for operation in (configure, direct, turn_on):
        with pytest.raises(ToolError, match=r"CH1.*cap.*5\.0"):
            await operation(6)
    assert rig.sim.live() == set()
    assert "VOLTAGE 6" not in rig.sent_since(mark)
    await configure(4)
    await direct(4)
    assert (await turn_on(4)).live["CH1"] == "on"
    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match=r"CH1.*cap.*5\.0"):
        await set_live(6, 4)
    assert "VOLTAGE 6" not in rig.sent_since(mark)
    assert (await set_live(3, 4)).after.volts_set == 3.0
    assert (await set_live(4, 3)).after.volts_set == 4.0

    rig.sim.panel_set_vlimit("CH1", 5, False)
    assert (await set_live(6, 4)).after.volts_set == 6.0
    await rig.call("output_off")
    await configure(6)
    await direct(6)
    assert (await turn_on(6)).live["CH1"] == "on"


@layouts
@pytest.mark.parametrize("reply", ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"])
async def test_unread_cap_is_not_off(make_rig, unit_config, layout, reply):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    rig.sim.panel_set("CH1", volts=0, amps=0)
    await rig.initialize()
    rig.sim.garble_next(reply)
    assert (await rig.call("status")).channels["CH1"].cap == "unread"
    rig.sim.garble_next(reply)
    with pytest.raises(ToolError, match="CH1's cap couldn't be read"):
        await rig.call("output_on", output_on_args("CH1", 0, 0))
    assert rig.sim.live() == set()


@layouts
async def test_cap_value_verified_before_enabled(make_rig, unit_config, layout):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    # The value write is lost (no effect, no error), so its readback doesn't match.
    rig.sim.ignore_next("VOLTAGE:LIMIT 3.6")
    set_up(rig.sim, managed).panel_set(managed, volts=5, amps=0.2)
    await rig.initialize()
    assert "VOLTAGE:LIMIT 3.6" in rig.sim.received
    assert rig.sim.channels[managed].vlimit_on is False
    assert "VOLTAGE:LIMIT:STATE ON" not in rig.sim.received
    assert f"cap-skipped:{managed}" in rig.driver._conditions
    with pytest.raises(ToolError, match=rf"{managed}.*above its limit"):
        await rig.call("output_on", output_on_args(managed, 5, 0.2))
    assert rig.sim.live() == set()


@layouts
async def test_connect_cap_lowers_an_off_setpoint_and_says_so(
    make_rig, unit_config, layout
):
    # Bench 2026-12-15: a cap turned on below an off channel's setpoint lowers the
    # setpoint to the cap. Beamfind installs the cap the bench file asks for, reads
    # the setpoint back and says what it did; the line for a setpoint above its
    # limit (§7.3) no longer holds, so it isn't given.
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    set_up(rig.sim, managed).panel_set(managed, volts=5, amps=0.2)
    await rig.initialize()
    assert cap_writes(rig) == [
        (managed, "VOLTAGE:LIMIT 3.6"),
        (managed, "VOLTAGE:LIMIT:STATE ON"),
    ]
    assert (rig.sim.channels[managed].volts, rig.sim.live()) == (3.6, set())
    said = (
        f"{managed}'s setpoint was 5 V, above its 3.6 V limit; installing the cap"
        " lowered it to 3.6 V"
    )
    assert said in rig.state.notices
    assert rig.state.snapshot["channels"][managed]["volts_set"] == 3.6
    assert f"above-limit:{managed}:volts" not in rig.driver._conditions
    assert not [n for n in rig.state.notices if n.startswith(f"{managed}'s setpoint,")]
    assert (await rig.call("status")).channels[managed].volts_set == 3.6
    result = await rig.call("output_on", output_on_args(managed, 3.6, 0.2))
    assert result.live[managed] == "on"
    assert rig.sim.live() == {managed}


@layouts
@pytest.mark.parametrize("volts", [3.6, 2.0])
async def test_connect_cap_at_or_above_the_setpoint_says_nothing_of_it(
    make_rig, unit_config, layout, volts
):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    rig.sim.panel_set(managed, volts=volts, amps=0.2)
    await rig.initialize()
    assert rig.sim.channels[managed].vlimit_on is True
    assert rig.sim.channels[managed].volts == volts
    assert rig.state.snapshot["channels"][managed]["volts_set"] == volts
    assert not [n for n in rig.state.notices if "setpoint was" in n]


@layouts
async def test_output_on_cap_lowers_another_off_setpoint_and_says_so(
    make_rig, unit_config, layout
):
    # output_on installs every managed cap before anything goes live, so a channel
    # not going live has its setpoint lowered as at connect, and said.
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    await rig.initialize()
    rig.sim.panel_set_vlimit(managed, 6, False)
    rig.sim.panel_set(managed, volts=5)
    set_up(rig.sim).panel_set("CH1", volts=2, amps=0.1)
    result = await rig.call("output_on", output_on_args("CH1", 2, 0.1))
    assert result.live["CH1"] == "on"
    assert rig.sim.live() == {"CH1"}
    assert rig.sim.channels[managed].volts == 3.6
    said = (
        f"{managed}'s setpoint was 5 V, above its 3.6 V limit; installing the cap"
        " lowered it to 3.6 V"
    )
    assert said in rig.state.notices
    assert (await rig.call("status")).channels[managed].volts_set == 3.6


@layouts
async def test_a_deadline_before_the_setpoint_read_back_leaves_it_unknown(
    make_rig, unit_config, layout, monkeypatch
):
    # Sol's review of Task 5b: the cap took effect (and lowered the setpoint), then
    # the deadline passed before VOLTAGE? was sent. The snapshot mustn't keep the
    # old, higher setpoint: it is unknown until read.
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    rig.sim.panel_set(managed, volts=5)
    query = SequenceContext.query

    def late(ctx, entry, args=None):
        reply = query(ctx, entry, args)
        if entry == "voltage.limit.state" and rig.sim.received[-2:] == [
            "VOLTAGE:LIMIT:STATE ON",
            "VOLTAGE:LIMIT:STATE?",
        ]:
            rig.clock.sleep(31)
        return reply

    monkeypatch.setattr(SequenceContext, "query", late)
    with pytest.raises(Refused, match="deadline passed before 'VOLTAGE\\?'"):
        await rig.run(lambda ctx: None)
    assert rig.sim.channels[managed].volts == 3.6
    assert rig.state.snapshot["channels"][managed]["volts_set"] is None


@layouts
async def test_a_setpoint_change_beside_an_unverified_cap_isnt_credited_to_it(
    make_rig, unit_config, layout
):
    # Sol's review of Task 5b: the user presses Menu and lowers the setpoint while
    # the cap's state write is on its way; the write is refused in local mode, so
    # the cap isn't installed, and the change seen is reported as seen.
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    managed = OTHER[layout.name]
    rig.sim.panel_set(managed, volts=5)
    release = rig.hold_next("VOLTAGE:LIMIT:STATE ON")
    task = asyncio.create_task(rig.call("status"))
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE:LIMIT:STATE ON"])
    rig.sim.press_menu()
    rig.sim.panel_set(managed, volts=4.5)
    release.set()
    await task
    assert not rig.sim.channels[managed].vlimit_on
    assert rig.sim.channels[managed].volts == 4.5
    notices = rig.state.notices
    assert not [n for n in notices if "installing the cap lowered" in n], notices
    said = (
        f"{managed}'s setpoint read 5 V before its cap was written and 4.5 V after;"
        " the cap couldn't be verified as installed"
    )
    assert any(n.startswith(said) for n in notices), notices


class LostCapReadback(Sim2230):
    """Loses the reply to the first VOLTAGE? read after a cap was turned on (Sol's
    review of Task 5b), until ``lose`` is set False."""

    lose = True

    def handle(self, message: bytes) -> None:
        if (
            self.lose
            and message == b"VOLTAGE?\n"
            and self.received[-1:] == ["VOLTAGE:LIMIT:STATE?"]
            and "VOLTAGE:LIMIT:STATE ON" in self.received
        ):
            self.lose = False
            self.ignore_next("VOLTAGE?")
        super().handle(message)


@layouts
async def test_a_first_contact_turn_off_skips_the_cap_setup(
    make_rig, unit_config, layout
):
    # Turning off is never blocked by anything that isn't itself a safety problem:
    # a unit's turn-off as the first contact on a connection identifies the 2230
    # but leaves the protective set-up (the caps) to the next connect that isn't a
    # turn-off. Here that set-up's setpoint read-back would have lost its reply.
    options = opt_in_cap_options(unit_config, layout)
    rig = make_rig(sim_class=LostCapReadback, **options)
    managed = OTHER[layout.name]
    rig.sim.panel_set(managed, volts=5, amps=0.2)  # its cap would lower it
    panel_on(rig.sim, "CH1")
    result = await rig.call("output_off")
    assert rig.sim.live() == set()
    assert set(result.outputs.values()) == {"off"}, result.outputs
    assert cap_writes(rig) == []
    assert "*IDN?" in rig.sim.received
    rig.sim.lose = False
    await rig.call("status")
    assert cap_writes(rig) == [
        (managed, "VOLTAGE:LIMIT 3.6"),
        (managed, "VOLTAGE:LIMIT:STATE ON"),
    ]
    assert rig.sim.channels[managed].volts == 3.6


def menu_at_the_first_cls(rig, monkeypatch) -> list[bool]:
    """The user presses Menu just before the first *CLS: after the call's own
    SYSTEM:REMOTE, before its remote proof. Returns the list that records it."""
    original = rig.sim.handle
    pressed: list[bool] = []

    def handle(message: bytes) -> None:
        if message == b"*CLS\n" and not pressed:
            pressed.append(rig.sim.remote)
            rig.sim.press_menu()
        original(message)

    monkeypatch.setattr(rig.sim, "handle", handle)
    return pressed


@layouts
@pytest.mark.parametrize("stop", ["output_off", "bench_safe"])
async def test_a_first_contact_turn_off_enters_remote_again_after_menu(
    make_rig, unit_config, layout, stop, monkeypatch
):
    # Sol's re-review of Task 5b: a turn-off that is the first call on a connection
    # not set up enters remote itself; the user presses Menu between its
    # SYSTEM:REMOTE and its *CLS. A turn-off goes past that, as a held one does:
    # it enters remote once more and turns CH1 off, and says what happened.
    rig = make_rig(**rig_options(unit_config, layout))
    panel_on(rig.sim, "CH1")
    pressed = menu_at_the_first_cls(rig, monkeypatch)
    if stop == "bench_safe":
        report = await bench_safe_item(rig)
    else:
        report = await rig.call("output_off")
    assert pressed == [True]
    assert set(report.outputs.values()) == {"off"}, report.outputs
    assert not rig.sim.live()
    assert rig.sim.received.count("SYSTEM:REMOTE") >= 2
    assert any("entered remote mode once more" in n for n in report.notes), report.notes
    assert not rig.sim.remote


@layouts
async def test_a_turn_off_unproven_twice_still_says_nothing_was_written(
    make_rig, unit_config, layout, monkeypatch
):
    # The one re-entry is one: a 2230 that refuses the proof again (Menu pressed
    # at both) is reported as not in remote, and nothing is written.
    rig = make_rig(**rig_options(unit_config, layout))
    panel_on(rig.sim, "CH1")
    original = rig.sim.handle

    def handle(message: bytes) -> None:
        if message == b"*CLS\n":
            rig.sim.press_menu()
        original(message)

    monkeypatch.setattr(rig.sim, "handle", handle)
    with pytest.raises(ToolError) as failed:
        await rig.call("output_off")
    assert "nothing was written" in failed.value.what
    assert "bench_safe" in str(failed.value)
    assert rig.sim.received.count("SYSTEM:REMOTE") == 2
    assert "OUTPUT OFF" not in rig.sim.received
    assert rig.sim.live() == {"CH1"}


@layouts
@pytest.mark.parametrize("channels", [None, ["CH1"]], ids=["master", "CH1"])
async def test_a_turn_off_that_leaves_a_channel_on_names_bench_safe(
    make_rig, unit_config, layout, channels
):
    # Sol's re-review of Task 5b: the supply ignores OUTPUT OFF (or CHANNEL:OUTPUT
    # OFF), so the turn-off returns with CH1 still on: it says bench_safe still
    # turns the outputs off.
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    if channels is None:
        rig.sim.ignore_next("OUTPUT OFF")
    else:
        rig.sim.ignore_next("CHANNEL:OUTPUT OFF")
        rig.sim.ignore_next("OUTPUT:ENABLE 0")
    args = {} if channels is None else {"channels": channels}
    report = await rig.call("output_off", args)
    assert report.outputs["CH1"] == "on"
    assert any("CH1" in n and "bench_safe" in n for n in report.notes), report.notes


@layouts
async def test_a_turn_off_of_one_channel_says_nothing_of_another_left_on(
    make_rig, unit_config, layout
):
    # Only the channels the call turns off are its business: another left on is
    # no failure of it.
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    other = OTHER[layout.name]
    panel_on(rig.sim, "CH1", other)
    report = await rig.call("output_off", {"channels": [other]})
    assert report.outputs[other] == "off" and report.outputs["CH1"] == "on"
    assert not [n for n in report.notes if "bench_safe" in n], report.notes


@layouts
async def test_cap_notices_only_for_managed_channels(make_rig, unit_config, layout):
    managed = OTHER[layout.name]
    rig = make_rig(**opt_in_cap_options(unit_config, layout, ch1_volts="none"))
    rig.sim.panel_set_vlimit("CH1", 5, True)
    rig.sim.panel_set_vlimit(managed, 3, True)
    await rig.initialize()
    assert rig.sim.channels[managed].vlimit == 3
    status = await rig.call("status")
    assert status.channels["CH1"].cap == "found, not managed by Beamfind"
    assert {key for key in rig.driver._conditions if key.startswith("cap-kept:")} == {
        f"cap-kept:{managed}"
    }
    for name in ("CH1", managed):
        rig.sim.panel_set_vlimit(name, 5, False)
    panel_on(rig.sim, "CH1", managed)
    await replug(rig)
    assert {
        key for key in rig.driver._conditions if key.startswith("cap-skipped:")
    } == {f"cap-skipped:{managed}"}


def test_layout_comes_from_the_limits(unit_config):
    # Design §7: CH1 and CH2 mean the 2220 layout; CH1, CH2 and CH3 the 2230's. The
    # driver fixes it at construction, from the bench file.
    assert Keithley2230(unit_2220(unit_config)).layout is k2230.LAYOUT_2220
    assert Keithley2230(unit_config()).layout is k2230.LAYOUT_2230
    assert k2230.layout_for(["CH2", "CH1"]) is k2230.LAYOUT_2220
    assert k2230.layout_for(("CH3", "CH1", "CH2")) is k2230.LAYOUT_2230
    assert k2230.layout_for(["CH1"]) is None
    assert k2230.LAYOUTS == (k2230.LAYOUT_2230, k2230.LAYOUT_2220)
    two, three = k2230.LAYOUT_2220, k2230.LAYOUT_2230
    assert (three.name, three.channels) == ("three-channel", ("CH1", "CH2", "CH3"))
    assert three.ratings == ((30.0, 1.5), (30.0, 1.5), (6.0, 5.0))
    assert (three.toggle_via, three.takeover_via) == ("CH3", "CH3")
    assert (two.name, two.channels) == ("two-channel", ("CH1", "CH2"))
    assert two.ratings == ((30.0, 1.5), (30.0, 1.5))
    assert (two.toggle_via, two.takeover_via) == ("CH2", "CH1")
    assert three.rating("CH3") == (6.0, 5.0)
    assert two.rating("CH2") == (30.0, 1.5)


@pytest.mark.parametrize(
    "names",
    [{"CH1"}, {"CH1", "CH3"}, {"CH1", "CH2", "CH4"}],
    ids=lambda names: "+".join(sorted(names)),
)
def test_other_channel_sets_are_refused(unit_config, names):
    limits = {name: {"volts": 1.0, "amps": 0.1} for name in names}
    wiring = {name: "nothing" for name in names}
    with pytest.raises(ConfigError) as caught:
        Keithley2230(unit_config(limits=limits, wiring=wiring))
    text = str(caught.value)
    # The refusal names both layouts' channels.
    assert "CH1 and CH2 (a 2220)" in text
    assert "CH1, CH2 and CH3 (a 2230)" in text


@pytest.mark.parametrize(
    ("layout", "channel", "limit", "where", "maximum"),
    [
        ("three", "CH3", {"volts": 12.0, "amps": 0.1}, "CH3.volts", "6 V"),
        ("three", "CH3", {"volts": 1.0, "amps": 5.5}, "CH3.amps", "5 A"),
        ("three", "CH1", {"volts": 30.5, "amps": 0.1}, "CH1.volts", "30 V"),
        ("three", "CH2", {"volts": 5.0, "amps": 1.6}, "CH2.amps", "1.5 A"),
        ("two", "CH1", {"volts": 30.5, "amps": 0.1}, "CH1.volts", "30 V"),
        ("two", "CH2", {"volts": 5.0, "amps": 1.6}, "CH2.amps", "1.5 A"),
    ],
)
def test_limits_above_a_channels_rating_are_refused(
    unit_config, layout, channel, limit, where, maximum
):
    base = unit_config() if layout == "three" else unit_2220(unit_config)
    limits = base.limits | {channel: limit}
    with pytest.raises(ConfigError) as caught:
        Keithley2230(unit_config(limits=limits, wiring=base.wiring))
    text = str(caught.value)
    assert text.startswith(f"units.supply.limits.{where}: ")
    assert text.endswith(f"is above {channel}'s rating, {maximum}")


# The design's three spellings of a channel's limits (§7.3): soft limits only, no
# limit at all (only the channel's rating bounds it), and soft limits with the
# supply's own voltage cap.
SPELLINGS = {
    "CH1": {"volts": 5.5, "amps": 0.5},
    "CH2": {"volts": "none", "amps": "none"},
    "CH3": {"volts": 3.6, "amps": 0.3, "supply_volts_cap": True},
}


def test_three_spellings_load(tmp_path):
    """§7.3's example table, written as the bench file has it, builds a driver: a
    "none" resolves to the channel's rating, a number is the limit, and a cap
    flag left out reads false."""
    path = tmp_path / "bench.toml"
    path.write_text(
        f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n\n"
        + FIXTURE.read_text().split("[units.supply.limits]")[0]
        + "[units.supply.limits]\n"
        "CH1 = { volts = 5.5, amps = 0.5 }\n"
        'CH2 = { volts = "none", amps = "none" }\n'
        "CH3 = { volts = 3.6, amps = 0.3, supply_volts_cap = true }\n"
        '"V1+V2" = { volts = 0, amps = 0 }\n"I1+I2" = { volts = 0, amps = 0 }\n'
        '[units.supply.wiring]\nCH1 = "a"\nCH2 = "b"\nCH3 = "c"\n'
    )
    bench = load_bench(path)
    assert bench.state_dir == tmp_path / "state"
    unit = bench.units["supply"]
    driver = Keithley2230(unit)
    assert driver.ceilings("CH2") == ChannelLimit(volts=30.0, amps=1.5)
    assert driver.ceilings("CH3") == ChannelLimit(volts=3.6, amps=0.3)
    assert driver.ceilings("CH1") == ChannelLimit(volts=5.5, amps=0.5)
    assert driver.policy("CH3")["supply_volts_cap"] is True
    assert driver.policy("CH1")["supply_volts_cap"] is False
    assert dict(driver.policy("CH2")) == {
        "volts": "none",
        "high_voltage_v": 30,
        "amps": "none",
        "supply_volts_cap": False,
    }
    assert driver.limits_model.caps == frozenset({"supply_volts_cap"})


def test_layout_still_comes_from_the_keys(unit_config):
    """The layout comes from the channels the limits name, whatever their values: a
    2220 file with "none" everywhere is a 2220, and on a 2230's CH3, "none" is CH3's
    own rating, 6 V and 5 A, not the 30 V and 1.5 A of the others."""
    none = {"volts": "none", "amps": "none"}
    two = Keithley2230(
        unit_config(limits=dict.fromkeys(LIMITS_2220, none), wiring=WIRING_2220)
    )
    assert two.layout is k2230.LAYOUT_2220
    assert two.ceilings("CH2") == ChannelLimit(volts=30.0, amps=1.5)
    three = Keithley2230(unit_config(limits=dict.fromkeys(unit_config().limits, none)))
    assert three.layout is k2230.LAYOUT_2230
    assert three.ceilings("CH3") == ChannelLimit(volts=6.0, amps=5.0)
    assert three._limit("CH3") == (6.0, 5.0)
    assert three.check_policy("CH3", {"volts": 6.0, "amps": 5.0}) is None
    assert "CH3.volts" in three.check_policy("CH3", {"volts": 6.5, "amps": 5.0})


def test_wiring_for_a_channel_the_layout_lacks_is_refused(unit_config):
    # Review Focus 5: wiring naming CH3 on a two-channel bench file is refused at
    # load, naming the 2220 layout's channels.
    wiring = WIRING_2220 | {"CH3": "nothing"}
    with pytest.raises(ConfigError, match=r"CH3.*CH1 and CH2"):
        Keithley2230(unit_config(limits=LIMITS_2220, wiring=wiring))
    # And on a three-channel one, wiring for a channel no Keithley has.
    wiring = unit_config().wiring | {"CH4": "nothing"}
    with pytest.raises(ConfigError, match=r"CH4.*CH1, CH2 and CH3"):
        Keithley2230(unit_config(wiring=wiring))


def test_the_example_bench_file_loads_unchanged(tmp_path):
    bench = load_bench(EXAMPLE).model_copy(update={"state_dir": tmp_path})
    unit = bench.units["supply"]
    assert unit.limits.keys() == {"CH1", "CH2", "CH3", "V1+V2", "I1+I2"}
    assert Keithley2230(unit).layout is k2230.LAYOUT_2230


def test_the_simulator_plays_the_layouts_model(tmp_path, unit_config):
    # The bench's 2230-30-1 on 1.15-1.03 for a three-channel unit, and a 2220-30-1
    # for a two-channel one, each with 10 Ω on CH1 and the bench file's serial.
    three = Keithley2230.simulator(unit_config(), tmp_path / "a.json", None, None)
    assert (three.model, three.firmware) == ("2230-30-1", "1.15-1.03")
    assert three.channel_names == ("CH1", "CH2", "CH3")
    unit = unit_2220(unit_config, usb_serial="7654321", instrument_serial="7654321")
    two = Keithley2230.simulator(unit, tmp_path / "b.json", None, None)
    assert (two.model, two.firmware) == ("2220-30-1", "1.01-1.20")
    assert two.channel_names == ("CH1", "CH2")
    assert two.loads == {"CH1": 10.0}
    assert two.serial == "7654321"
    assert two.state_file == tmp_path / "b.json"


# The model table and identity (design §6 and §7)

# The eight *IDN? model names (Global Constraints), in the design's order.
NAMES_2230 = ("2230-30-1", "2230G-30-1", "2230J-30-1", "2230GJ-30-1")
NAMES_2220 = ("2220-30-1", "2220G-30-1", "2220J-30-1", "2220GJ-30-1")


def test_the_keithley_table():
    rows = k2230.KEITHLEY_ROWS
    assert Keithley2230.models is rows
    assert [row.idn_model for row in rows] == [*NAMES_2230, *NAMES_2220]
    for row in rows:
        assert isinstance(row, k2230.SupplyRow)
        assert isinstance(row, ModelRow)
        assert row.idn_maker == "Keithley instruments"
        series = row.idn_model[:4]
        assert row.pid == series  # 05e6:2230 or 05e6:2220
        expected = k2230.LAYOUT_2230 if series == "2230" else k2230.LAYOUT_2220
        assert row.layout is expected
    assert {row.idn_model for row in rows if row.name_seen} == {
        "2230-30-1",
        "2230G-30-1",
    }
    checked = {row.idn_model: row.bench_checked for row in rows if row.bench_checked}
    assert checked == {"2230-30-1": frozenset({"1.15-1.03"})}
    assert Keithley2230.pids() == ("2230", "2220")
    check_driver(Keithley2230)  # a table of ModelRow subclasses passes


@pytest.mark.parametrize("name", [*NAMES_2230, *NAMES_2220])
async def test_each_row_identifies(make_rig, unit_config, name):
    [row] = [row for row in k2230.KEITHLEY_ROWS if row.idn_model == name]
    rig = make_rig(unit=unit_for(unit_config, row.layout), model=name)
    await rig.initialize()
    assert rig.state.health is Health.OK
    assert rig.state.identity.row is row
    assert rig.driver.layout is row.layout
    assert tuple(rig.state.snapshot["channels"]) == (
        *row.layout.channels,
        "V1+V2",
        "I1+I2",
    )


@pytest.mark.parametrize(
    ("model", "layout", "implied", "has"),
    [
        ("2220-30-1", "three", "CH1, CH2 and CH3 (a three-channel", "CH1 and CH2"),
        ("2230-30-1", "two", "CH1 and CH2 (a two-channel", "CH1, CH2 and CH3"),
    ],
)
async def test_a_layout_mismatch_is_refused_with_nothing_written(
    make_rig, unit_config, model, layout, implied, has
):
    # Design §7: a 2220 under a three-channel bench file, or a 2230 under a
    # two-channel one, is refused at identity with nothing written, saying which
    # layout the bench file implies and which model answered.
    unit = unit_config() if layout == "three" else unit_2220(unit_config)
    rig = make_rig(unit=unit, model=model)
    with pytest.raises(ToolError) as caught:
        await rig.call("status")
    text = caught.value.what
    assert implied in text
    assert f"this supply is a {model}, which has {has}" in text
    assert caught.value.command == "*IDN?"
    assert rig.sim.received and set(rig.sim.received) == {"*IDN?"}
    assert rig.sim.remote is False
    assert rig.state.identity is None


async def test_the_series_2230g_is_refused(make_rig, unit_config):
    # A 2230G-30-6 (another series, on the same 05e6:2230) isn't in the table: it is
    # refused at identity, with nothing written.
    assert "2230" in Keithley2230.pids()
    assert Keithley2230.row_for("Keithley instruments", "2230G-30-6") is None
    rig = make_rig(model="2230G-30-6")
    with pytest.raises(ToolError, match=r"'2230G-30-6' isn't one this driver lists"):
        await rig.call("status")
    assert rig.sim.received and set(rig.sim.received) == {"*IDN?"}
    assert rig.state.identity is None


async def test_a_2220s_snapshot_has_no_ch3(make_rig, unit_config):
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    assert set(rig.state.snapshot["channels"]) == {"CH1", "CH2", "V1+V2", "I1+I2"}
    status = await rig.call("status")
    assert set(status.channels) == {"CH1", "CH2"}
    assert set(rig.state.snapshot["channels"]) == {"CH1", "CH2", "V1+V2", "I1+I2"}
    assert rig.busy() == []
    # bench_status names a unit's outputs from its limits and its snapshot.
    app = SimpleNamespace(
        config=SimpleNamespace(units={"supply": rig.unit}),
        workers={"supply": rig.worker},
        drivers={"supply": rig.driver},
        frozen_notice=lambda: None,
    )
    shown = bench_tools._unit_status(app, "supply", {}, {})
    assert shown.outputs == dict.fromkeys(LIMITS_2220, "off")


async def test_a_2220s_start_up_names_no_ch3(make_rig, unit_config):
    # Design §8: nothing a 2220's start-up (identify, on_connect and its caps) or a
    # status call sends names CH3, in independent mode.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    await rig.call("status")
    sent = rig.sim.received
    assert sent[0] == "*IDN?"
    assert "VOLTAGE:LIMIT 12" in sent and "VOLTAGE:LIMIT 6" in sent  # its caps
    assert not [m for m in sent if "CH3" in m.upper() or "ISUM" in m.upper()]
    # Its selection move goes through CH2, from the panel's CH1.
    proof = sent.index("*CLS")
    assert sent[proof + 1 : proof + 7] == [
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH2",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT?",
    ]


async def test_two_units_of_the_family_each_get_their_own_layout(
    tmp_path, unit_config, monkeypatch
):
    # Review Focus 2: a 2230 and a 2220 on one bench, each its own unit, each finds
    # its own device across both product IDs, gets its own layout and identifies as
    # its own model.
    sysfs = FakeSysfs(tmp_path / "sys")
    sysfs.add(0, "3-2.1", pid="2230", serial="1234567", product="2230-30-1")
    sysfs.add(1, "3-2.2", pid="2220", serial="7654321", product="2220-30-1")
    sims = {
        sysfs.dev / "usbtmc0": Sim2230(serial="1234567"),
        sysfs.dev / "usbtmc1": Sim2230(
            model="2220-30-1", firmware="1.01-1.20", serial="7654321"
        ),
    }
    searched = []

    def find(*args):
        searched.append(args)
        return find_usbtmc(*args, sysfs_root=sysfs.root, dev_root=sysfs.dev)

    monkeypatch.setattr(discovery, "find_usbtmc", find)
    monkeypatch.setattr(
        discovery, "FdKernelPort", lambda path: SimKernelPort(sims[path])
    )
    psa = Keithley2230(unit_config(name="psa"))
    psb = Keithley2230(
        unit_2220(
            unit_config, name="psb", usb_serial="7654321", instrument_serial="7654321"
        )
    )
    assert (psa.layout, psb.layout) == (k2230.LAYOUT_2230, k2230.LAYOUT_2220)
    a = await opened_through_discovery(psa, tmp_path / "a")
    b = await opened_through_discovery(psb, tmp_path / "b")
    assert searched == [
        ("05e6", ("2230", "2220"), "1234567"),
        ("05e6", ("2230", "2220"), "7654321"),
    ]
    assert a.state.identity.row.idn_model == "2230-30-1"
    assert b.state.identity.row.idn_model == "2220-30-1"
    assert (a.state.identity.serial, b.state.identity.serial) == ("1234567", "7654321")
    assert tuple(a.state.snapshot["channels"]) == (
        "CH1",
        "CH2",
        "CH3",
        "V1+V2",
        "I1+I2",
    )
    assert tuple(b.state.snapshot["channels"]) == ("CH1", "CH2", "V1+V2", "I1+I2")
    for sim in sims.values():
        assert sim.received[0] == "*IDN?"
    two = sims[sysfs.dev / "usbtmc1"].received
    assert not [m for m in two if "CH3" in m]


async def opened_through_discovery(driver: Keithley2230, journal_dir: Path):
    """A worker that has opened ``driver``'s unit through the driver's own
    ``open_transport``, as the App wires a real unit, identified it and run its
    on_connect; stopped again."""
    journal_dir.mkdir()
    unit = driver.unit
    worker = InstrumentWorker(
        unit,
        driver,
        lambda: driver.open_transport(unit),
        load_catalog(driver.catalog_path()),
        Journal(journal_dir),
        admit=lambda authority, unit: None,
        authorize=lambda *args, **kwargs: None,
        finished=lambda authority, unit, wrote: None,
        on_generation=lambda unit, generation: None,
        kernel_log=lambda usb_path, since: [],
    )
    worker.start()
    try:
        assert await worker.ensure_identified() == 1
    finally:
        assert await worker.stop(WAIT_S)
    return worker


# Verdicts (brief: Readings; make_safe and output_off step 4)


# Every combination of the three readings (master, enable, CHANNEL:OUTPUT?), each
# verdict written out: off only when all three were read and the output reads off;
# on only when all three read on; anything unread, or live with the master or the
# enable off, is unknown.
LIVE_VERDICTS = {
    (False, False, False): "off",
    (False, False, True): "unknown",
    # The output unread with the master off: the master alone never says off.
    (False, False, None): "unknown",
    (False, True, False): "off",  # enabled, master off (bench 2026-12-10)
    (False, True, True): "unknown",  # live with the master off: contradictory
    (False, True, None): "unknown",
    (False, None, False): "unknown",
    (False, None, True): "unknown",
    (False, None, None): "unknown",
    (True, False, False): "off",
    (True, False, True): "unknown",
    (True, False, None): "unknown",
    (True, True, False): "off",  # bench 2026-12-11 17:50Z: timed out
    (True, True, True): "on",
    (True, True, None): "unknown",
    (True, None, False): "unknown",
    (True, None, True): "unknown",
    (True, None, None): "unknown",
    # The master unread: never off, whatever the channel reads.
    (None, False, False): "unknown",
    (None, False, True): "unknown",
    (None, False, None): "unknown",
    (None, True, False): "unknown",
    (None, True, True): "unknown",  # missing
    (None, True, None): "unknown",
    (None, None, False): "unknown",
    (None, None, True): "unknown",
    (None, None, None): "unknown",
}


def test_live_verdicts_cover_every_reading():
    readings = (False, True, None)
    assert set(LIVE_VERDICTS) == set(itertools.product(readings, repeat=3))


@pytest.mark.parametrize(
    ("master", "enabled", "output", "expected"),
    [(*readings, verdict) for readings, verdict in LIVE_VERDICTS.items()],
)
def test_live_verdict(master, enabled, output, expected):
    assert live_verdict(master, enabled, output) == expected


async def test_status_with_the_master_unread_is_unknown(make_rig):
    """Through the driver: the master's reply unreadable, CH1 disabled and its
    output read off, and CH1 is still unknown, not off."""
    rig = make_rig()
    await rig.initialize()
    rig.sim.garble_next("OUTPUT?")
    status = await rig.call("status")
    assert status.master is None
    assert status.channels["CH1"].enabled is False
    assert rig.state.snapshot["channels"]["CH1"]["channel_output"] is False
    assert status.channels["CH1"].live == "unknown"


async def test_status_with_an_output_unread_is_unknown(make_rig):
    """Through the driver: the master on, CH1 disabled and its output unreadable,
    and CH1 is unknown, not off."""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH2")
    rig.sim.garble_next("CHANNEL:OUTPUT?")
    status = await rig.call("status")
    assert status.master is True
    assert status.channels["CH1"].enabled is False
    assert rig.state.snapshot["channels"]["CH1"]["channel_output"] is None
    assert status.channels["CH1"].live == "unknown"


async def test_status_with_an_output_unread_and_the_master_off_is_unknown(make_rig):
    """Through the driver: the master off, CH1 disabled and its output
    unreadable, and CH1 is unknown, not off by the master."""
    rig = make_rig()
    await rig.initialize()
    rig.sim.garble_next("CHANNEL:OUTPUT?")
    status = await rig.call("status")
    assert status.master is False
    assert status.channels["CH1"].enabled is False
    assert rig.state.snapshot["channels"]["CH1"]["channel_output"] is None
    assert status.channels["CH1"].live == "unknown"
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "unknown"


def stored_snapshots(rig, monkeypatch) -> list[dict]:
    """A copy of each snapshot the driver stores as the unit's, in order."""
    stored = []
    store = rig.driver._store

    def keep(ctx, snap):
        stored.append(copy.deepcopy(snap))
        store(ctx, snap)

    monkeypatch.setattr(rig.driver, "_store", keep)
    return stored


async def test_connect_with_an_output_unread_is_unknown(make_rig, monkeypatch):
    """The connect's own reading (on_connect's set-up, before its snapshot): the
    master off, CH1 disabled and its output unreadable, and CH1 is unknown."""
    rig = make_rig()
    stored = stored_snapshots(rig, monkeypatch)
    rig.sim.garble_next("CHANNEL:OUTPUT?")  # CH1's, in on_connect's set-up
    await rig.initialize()
    connect = stored[0]
    assert connect["master"] is False
    ch1 = connect["channels"]["CH1"]
    assert (ch1["enabled"], ch1["channel_output"], ch1["live"]) == (
        False,
        None,
        "unknown",
    )
    # The control: the channels read whole are off.
    assert [connect["channels"][ch]["live"] for ch in ("CH2", "CH3")] == ["off"] * 2


async def test_configure_preflight_with_an_output_unread_is_unknown(
    make_rig, monkeypatch
):
    """A write's preflight: the master off, CH1's output unreadable, and its
    reading is unknown, so the configure is refused and nothing is set."""
    rig = make_rig()
    await rig.initialize()
    stored = stored_snapshots(rig, monkeypatch)
    rig.sim.garble_next("CHANNEL:OUTPUT?")  # CH1's
    with pytest.raises(ToolError, match="CH1"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert rig.sim.channels["CH1"].volts == 1.0
    assert stored, "the preflight stored no reading"
    for snap in stored:
        assert snap["master"] is False
        ch1 = snap["channels"]["CH1"]
        assert (ch1["channel_output"], ch1["live"]) == (None, "unknown")


@pytest.mark.parametrize(
    ("master", "enabled", "output", "expected"),
    [
        (False, True, False, "off"),
        (False, None, None, "off"),  # the master reads 0
        (True, False, False, "off"),
        (True, True, False, "off"),  # its timer ran out
        (True, True, True, "on"),
        (False, True, True, "unknown"),  # contradictory
        (True, False, True, "unknown"),
        (False, None, True, "unknown"),
        (True, None, False, "unknown"),  # missing
        (True, None, True, "unknown"),
        (True, True, None, "unknown"),
        (None, False, False, "unknown"),
        (None, None, None, "unknown"),
    ],
)
def test_off_verdict(master, enabled, output, expected):
    verdict, reason = off_verdict(master, enabled, output)
    assert verdict == expected
    assert reason


@pytest.mark.parametrize("tool", ["output_off", "bench_safe", "status"])
@pytest.mark.parametrize(
    ("set_to", "left", "near"),
    [
        (5, 0.0999, None),
        (5, 0.1, False),
        (5, -3.7, False),
        (5, 4.75, True),
        (5, 4.74, False),
        (1, 0.95, True),  # exactly 5%, which floating point puts just past it
        (5, -5, False),
        (0.099, 0.1, False),
        ("set since", 5, "status"),  # only a status reads the new setting back
        ("unread", 5, "status"),
        (5, None, None),
    ],
)
async def test_an_output_that_is_off_is_reported_with_the_voltage_left_on_it(
    make_rig, tool, set_to, left, near
):
    """The switches alone make the verdict. The voltage left is compared with the
    setting as last read back."""
    rig = make_rig()
    rig.sim.panel_set("CH1", volts=1 if isinstance(set_to, str) else set_to)
    await rig.initialize()
    if isinstance(set_to, str):
        rig.sim.panel_set("CH1", volts=5)
    if set_to == "unread":
        rig.driver._readings["CH1"].volts = None
    everything = tool == "status"
    if left is None:
        rig.sim.garble_next("MEASURE:VOLTAGE? " + ("ALL" if everything else "CH1"))
        said = ["CH1 is off. Its voltage wasn't read."]
        if everything:
            said += [
                line.replace("CH1", name) for line in said for name in ("CH2", "CH3")
            ]
    else:
        rig.sim.leave_voltage("CH1", left)
        line = (
            f"CH1 is off, but {left:g} V is still on its terminals: it may still be"
            " discharging, or something else may be driving it."
        )
        if near is True or near == tool:
            line += (
                " This is about the voltage it was set to, so check at the terminals"
                " that it's off."
            )
        said = [] if near is None else [line]
    if tool == "status":
        report = await rig.call("status")
        outputs = {name: c.live for name, c in report.channels.items()}
    else:
        report = await (
            bench_safe_item(rig) if tool == "bench_safe" else rig.call(tool, {})
        )
        outputs = report.outputs
        assert rig.state.off_verified
    assert set(outputs.values()) == {"off"}
    assert [note for note in report.notes if " is off" in note] == said
    assert rig.busy() == []


# Status (brief: status; owner question O1)


async def test_the_first_call_after_a_power_cycle_reopens_once(make_rig):
    rig = make_rig()
    await rig.initialize()
    generation = rig.state.generation
    rig.clock.now += SAVE_DELAY_S + 0.5  # the caps saved: the delay isn't the point
    rig.sim.power_cycle()
    mark = len(rig.sim.received)

    status = await rig.call("status")

    assert status.master is False
    assert rig.state.generation == generation + 1
    assert rig.sent_since(mark)[0] == "*IDN?"
    assert rig.state.identity is not None
    assert any("is trying to reopen it once" in note for note in status.notes)


async def test_output_off_after_a_power_cycle_works_first_time(make_rig):
    rig = make_rig()
    rig.sim.output_recall = True
    await rig.initialize()
    generation = rig.state.generation
    panel_on(rig.sim, "CH1")
    rig.clock.now += SAVE_DELAY_S + 0.5  # the settings saved: the delay isn't the point
    rig.sim.power_cycle()
    assert rig.sim.live() == {"CH1"}
    mark = len(rig.sim.received)

    report = await rig.call("output_off")

    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set()
    assert rig.state.generation == generation + 1
    sent = rig.sent_since(mark)
    assert sent[0] == "*IDN?"
    assert sent.count("OUTPUT OFF") == 1


async def test_open_forgets_what_this_service_turned_on(make_rig):
    """A channel live on a new connection counts as found on, never as turned on by
    this service: the connection that saw it turned on is gone, and a power cycle
    with Output Recall on may have brought it back by itself. Here a wedged unit
    gets its one reopen per call after such a power cycle, with no lost device on
    the way to forget it."""
    rig = make_rig()
    rig.sim.output_recall = True
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.state.turned_on_by = {"CH1": "op-1"}  # as supply_output_on records it
    rig.sim.ignore_next("OUTPUT?")
    rig.sim.ignore_next("*IDN?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.WEDGED
    assert rig.state.turned_on_by == {"CH1": "op-1"}  # recovery kept it
    rig.clock.now += SAVE_DELAY_S + 0.5
    rig.sim.power_cycle()
    assert rig.sim.live() == {"CH1"}  # Output Recall brought it back
    generation = rig.state.generation

    status = await rig.call("status")

    assert rig.state.generation == generation + 1
    assert rig.state.health is Health.OK
    assert rig.state.turned_on_by == {}
    ch1 = status.channels["CH1"]
    assert (ch1.live, ch1.found_on) == ("on", True)


async def test_status_true_setpoints_while_panel_selects_other_channel(make_rig):
    # Instruments, bench run 1: in local mode VOLT? reads the panel's channel for
    # every "channel"; the true setpoints need remote and a verified selection.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set("CH1", volts=10)
    rig.sim.panel_select("CH2")
    status = await rig.call("status")
    assert status.channels["CH1"].volts_set == 10.0
    assert status.channels["CH2"].volts_set == 1.0
    assert rig.sim.selected == "CH2"


async def test_panel_setpoint_above_soft_limit_is_reported(make_rig, unit_config):
    """§7.3: a setpoint the panel left above the channel's soft limit is reported,
    in a standing line naming the channel, the setpoint and the limit, which goes
    once a reading finds it within the limit again."""
    limits = unit_config().limits | {
        "CH1": {"volts": 5.0, "amps": 1.0, "supply_volts_cap": True}
    }
    rig = make_rig(unit=unit_config(limits=limits))
    await rig.initialize()
    # Above the cap installed at connect, which the 2230 would have lowered it to
    # (bench 2026-12-15), so the panel turns the cap off first.
    rig.sim.panel_set_vlimit("CH1", 5, False)
    rig.sim.panel_set("CH1", volts=8)

    def above(notices: list[str]) -> list[str]:
        return [n for n in notices if n.startswith("CH1") and "8 V" in n]

    status = await rig.call("status")
    [line] = above(status.notices)
    assert "5 V" in line
    assert above(rig.state.notices) == [line]  # standing: bench_status shows it too
    rig.sim.panel_set("CH1", volts=4)
    status = await rig.call("status")
    assert above(status.notices) == above(rig.state.notices) == []
    assert not any(n.startswith("CH1's setpoint") for n in rig.state.notices)


async def test_a_live_channels_setpoint_above_its_limit_names_set_live(
    make_rig, unit_config
):
    """A channel the user turned on at the panel, its current setpoint then raised
    above its limit there (the family has no current cap): the standing line names
    supply_set_live, which changes a live channel, not supply_configure, which
    refuses one (Opus's review of Task 2)."""
    rig = make_rig(unit=unit_config())
    await rig.initialize()
    rig.sim.panel_enable("CH1", True)
    rig.sim.panel_press_output()
    rig.sim.panel_set("CH1", amps=1.2)
    status = await rig.call("status")
    assert status.channels["CH1"].live == "on"
    [line] = [n for n in status.notices if n.startswith("CH1's setpoint, 1.2 A")]
    assert "supply_set_live" in line and "supply_configure" not in line, line


async def test_status_reports_the_supply(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set("CH2", volts=5, amps=0.05)
    status = await rig.call("status")
    assert status.master is False
    assert (status.posetup, status.combine) == ("RCL0", "NONE")
    assert list(status.channels) == ["CH1", "CH2", "CH3"]
    ch2 = status.channels["CH2"]
    assert (ch2.volts_set, ch2.amps_set, ch2.enabled, ch2.live) == (
        5.0,
        0.05,
        False,
        "off",
    )
    assert (ch2.vlimit, ch2.vlimit_on) == (6.0, True)  # installed at connect
    assert (ch2.timer_on, ch2.timer_s) == (False, 60.0)
    assert (ch2.volts, ch2.amps, ch2.found_on) == (0.0, 0.0, False)
    assert status.observed_at == pytest.approx(time.time(), abs=60)
    assert power_on_notices(status.notices) == []  # ruling R45


@pytest.mark.parametrize("holder", [False, True])
async def test_status_reports_timed_channel_off_after_expiry(make_rig, holder):
    # Bench 2026-12-11 16:29Z and 17:50Z: both runs kept CH1 enabled.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set("CH3", volts=0)
    if holder:
        rig.sim.panel_enable("CH3", True)

    def arm_and_switch_on(ctx):
        ctx.send("system.remote")
        ctx.send("instrument.select", {"channel": "CH1"})
        ctx.send("output.timer.delay", {"seconds": 30})
        ctx.send("output.timer", {"state": True})
        ctx.send("output.enable", {"enable": 1})
        ctx.send("output.state", {"state": True})
        ctx.send("system.local")

    await rig.run(arm_and_switch_on)
    rig.clock.sleep(30)
    status = await rig.call("status")
    assert status.master is holder
    assert status.channels["CH1"].enabled is True
    assert status.channels["CH1"].live == "off"
    assert status.channels["CH1"].volts == 0
    assert status.channels["CH3"].live == ("on" if holder else "off")


async def test_status_and_every_write_return_to_local(make_rig):
    # Global Constraints: writes only inside SYSTem:REMote, returning to local at
    # the end of every sequence, with the selection as found.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_select("CH2")
    for tool, arguments in (
        ("status", {}),
        ("configure", {"channels": {"CH1": {"volts": 5.0}}}),
        ("output_off", {}),
        ("output_off", {"channels": ["CH3", "CH1"]}),
    ):
        await rig.call(tool, arguments)
        assert rig.sim.remote is False, tool
        assert rig.sim.selected == "CH2", tool


async def test_status_installs_nothing(make_rig):
    # Ruling R29: status's own sequence never runs on_connect or installs anything.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set_vlimit("CH1", 30, False)
    rig.sim.transitions.clear()
    status = await rig.call("status")
    assert [t for t in rig.sim.transitions if t.origin == "server"] == []
    assert status.channels["CH1"].vlimit_on is False
    assert rig.sim.channels["CH1"].vlimit_on is False


async def test_status_reports_unknown_fields(make_rig):
    # Brief: a reply that doesn't parse is recorded as unknown, never guessed.
    rig = make_rig()
    await rig.initialize()
    rig.sim.garble_next("OUTPUT:ENABLE?")
    status = await rig.call("status")
    assert status.channels["CH1"].enabled is None
    assert status.channels["CH1"].live == "unknown"
    assert status.channels["CH2"].live == "off"
    assert rig.busy() == ["CH1 unknown", *PAIR_REASONS]


async def test_status_enable_and_live_are_different_readings(make_rig):
    # Bench 2026-12-10: with the master off, CHANNEL:OUTPUT? read 0 on every channel
    # while OUTPUT:ENABLE? read 1, 1, 0.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_enable("CH1", True)
    rig.sim.panel_enable("CH2", True)
    status = await rig.call("status")
    for channel in ("CH1", "CH2"):
        assert status.channels[channel].enabled is True
        assert status.channels[channel].live == "off"
    rig.sim.panel_press_output()
    status = await rig.call("status")
    assert {ch: c.live for ch, c in status.channels.items()} == {
        "CH1": "on",
        "CH2": "on",
        "CH3": "off",
    }


async def test_status_parses_exponent_readings(make_rig):
    # Bench 2026-12-10: small readings come back in NR3, such as 8.01086e-05.
    rig = make_rig(loads={"CH1": 100_000.0})
    await rig.initialize()
    rig.sim.panel_set("CH1", volts=1, amps=0.1)
    panel_on(rig.sim, "CH1")
    status = await rig.call("status")
    assert status.channels["CH1"].amps == 1e-05
    assert status.channels["CH1"].volts == 1.0


# Write framing (brief: begin_write and end_write; ruling R33)


async def test_begin_and_end_write_frame_a_sequence(make_rig):
    rig = make_rig()
    rig.sim.panel_select("CH2")
    await rig.initialize()
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH2")

    def frame(ctx):
        mark = len(rig.sim.received)
        found = rig.driver.begin_write(ctx)
        during = (rig.sim.remote, rig.sim.selected, rig.sent_since(mark))
        rig.driver.end_write(ctx)
        return found, during, (rig.sim.remote, rig.sim.selected)

    found, (remote, selected, sent), after = await rig.run(frame)
    assert found == []
    assert remote is True and selected == "CH2"
    # The selection was proven by moving it to another channel and back, each
    # confirmed: in local mode a selection is ignored.
    # Through CH3, which is never combined (ruling R36(b)).
    toggle = [
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH3",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH2",
        "INSTRUMENT:SELECT?",
    ]
    start = sent.index("INSTRUMENT:SELECT?")
    assert sent[start : start + len(toggle)] == toggle
    assert sent[0] == "SYSTEM:REMOTE"
    assert "INSTRUMENT:COMBINE?" in sent
    assert after == (False, "CH2")
    # From CH3 it goes to CH1 and back.
    rig.sim.panel_select("CH3")
    _, (_, _, sent), after = await rig.run(frame)
    start = sent.index("INSTRUMENT:SELECT?")
    assert sent[start + 1 : start + 5 : 2] == [
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT CH3",
    ]
    assert after == (False, "CH3")

    def framed(turning_off: bool):
        def fn(ctx):
            with rig.driver.write_sequence(ctx, turning_off=turning_off) as found:
                return found

        return fn

    rig.sim.combine = "SERIES"
    assert await rig.run(framed(False)) == []
    assert rig.sim.remote is False
    assert await rig.run(framed(True)) == []
    assert rig.sim.remote is False


def selection_move(rig, panel: str) -> list[str]:
    """What a write framing sends after its remote proof, with the panel on
    ``panel``: the selection it reads, the move away, and the move back."""

    def frame(ctx):
        mark = len(rig.sim.received)
        with rig.driver.write_sequence(ctx):
            sent = rig.sent_since(mark)
        return sent

    rig.sim.panel_select(panel)
    return rig.run(frame)


async def test_a_2220_proves_its_selection_through_ch2(make_rig, unit_config):
    # Design §8: a 2220 moves the selection through CH2 (from CH2 itself, CH1), each
    # confirmed, in independent mode.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    for panel, via in (("CH1", "CH2"), ("CH2", "CH1")):
        sent = await selection_move(rig, panel)
        proof = sent.index("*CLS")
        assert sent[proof + 1 :] == [
            "SYSTEM:ERROR?",
            "INSTRUMENT:SELECT?",
            f"INSTRUMENT:SELECT {via}",
            "INSTRUMENT:SELECT?",
            f"INSTRUMENT:SELECT {panel}",
            "INSTRUMENT:SELECT?",
        ]
        assert not [m for m in sent if "CH3" in m]
        assert (rig.sim.remote, rig.sim.selected) == (False, panel)
    # The 2230's goes through CH3, as before (from CH3 itself, CH1).
    rig = make_rig()
    await rig.initialize()
    for panel, via in (("CH1", "CH3"), ("CH2", "CH3"), ("CH3", "CH1")):
        sent = await selection_move(rig, panel)
        proof = sent.index("*CLS")
        assert sent[proof + 1 :] == [
            "SYSTEM:ERROR?",
            "INSTRUMENT:SELECT?",
            f"INSTRUMENT:SELECT {via}",
            "INSTRUMENT:SELECT?",
            f"INSTRUMENT:SELECT {panel}",
            "INSTRUMENT:SELECT?",
        ]


def skipped_move(mode: str) -> str:
    """The note of a 2220's framing that skipped its selection move in ``mode``."""
    return (
        f"in {mode} mode the 2220 has only CH1 to select, so the selection move was"
        " skipped; OUTPUT OFF needs no selection"
    )


@pytest.mark.parametrize("short", ["2220", "2220G"])
async def test_texts_name_the_identified_model(make_rig, unit_config, short):
    rig = make_rig(unit=unit_2220(unit_config), model=f"{short}-30-1")
    await rig.initialize()
    rig.sim.panel_combine("SERIES")
    with pytest.raises(ToolError) as refused:
        await rig.call("setup_save", {"slot": 1})
    status = await rig.call("status")
    texts = [refused.value.what, refused.value.next_step, *status.notes]
    assert [
        next(line for line in texts if marker in line)
        for marker in ("supply_setup_save", "independent outputs", "move was")
    ] == [
        (
            f"INSTRUMENT:COMBINE? on the {short} read 'Series', not NONE (independent):"
            " supply_setup_save cannot save a combined setup"
        ),
        (
            f'use supply_configure(combine="off") to return the {short} to independent outputs;'
            " supply_output_off and bench_safe still turn the outputs off"
        ),
        (
            f"in SERIES mode the {short} has only CH1 to select, so the selection move"
            " was skipped; OUTPUT OFF needs no selection"
        ),
    ]
    assert all("the 2230" not in line for line in texts)


def framing(rig, *, turning_off: bool):
    """A write framing (``turning_off`` as given) with nothing in its body: its
    refusal (None if it passed), what it sent, and whether the driver recorded a
    sign of local mode in it (ruling R73)."""

    def frame(ctx):
        mark = len(rig.sim.received)
        refused = None
        try:
            with rig.driver.write_sequence(ctx, turning_off=turning_off):
                pass
        except ToolError as e:
            refused = e
        return refused, rig.sent_since(mark), rig.driver._local_sign is ctx

    return rig.run(frame)


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_a_combined_2220_turns_on_through_ch1(make_rig, unit_config, mode):
    pair = "V1+V2" if mode == "SERIES" else "I1+I2"
    unit = unit_2220(unit_config)
    unit.limits[pair] = {"volts": 12, "amps": 1}
    rig = make_rig(unit=unit, model="2220-30-1")
    await rig.initialize()
    settings = {pair: {"volts": 2.0, "amps": 0.1}}
    enabled = {pair: settings[pair] | {"enabled": True}}
    await rig.call("configure", {"combine": mode.lower(), "channels": enabled})
    mark = len(rig.sim.received)
    result = await rig.call(
        "output_on",
        timed({"channels": [pair], "expect": settings, "timer_s": 600}),
        authority=Authority(TOKEN, "session A", "prompt"),
    )
    assert skipped_move(mode) in result.notes
    assert result.live[pair] == "on" and rig.sim.master
    assert rig.journal.operations()[-1]["values"] == settings
    sent = rig.sent_since(mark)
    proof = sent.index("*CLS")
    assert sent[proof + 1 : proof + 3] == ["SYSTEM:ERROR?", "INSTRUMENT:SELECT?"]
    assert "INSTRUMENT:SELECT CH2" not in sent
    select = sent.index("INSTRUMENT:SELECT CH1")
    assert sent[select + 1] == "INSTRUMENT:SELECT?"
    on = sent.index("OUTPUT ON")
    assert "OUTPUT:TIMER?" in sent[sent.index("OUTPUT:TIMER ON") : on]
    assert "OUTPUT:ENABLE 1" not in sent
    assert "OUTPUT?" in sent[on + 1 :]
    assert rig.driver._local_sign is None
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")
    assert rig.sim.channels["CH1"].volts == 2.0
    assert rig.takeovers == []


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_a_combined_2220_turns_off_and_reads_through_all(
    make_rig, unit_config, mode
):
    # Review Focus 3. Design §8: a 2220 in series or parallel skips the selection
    # move, with a note (OUTPUT OFF needs no selection). CH1 is read by its own
    # selection, and CH2 through MEASURE:VOLTAGE? ALL: two values, CH2's repeating
    # CH1's (SIM_ASSUMPTIONS: two-channel models). A turn-off is judged off from
    # them.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_combine(mode)
    mark = len(rig.sim.received)
    status = await rig.call("status")
    sent = rig.sent_since(mark)
    assert status.combine == mode
    assert skipped_move(mode) in status.notes
    assert not [n for n in status.notes if "wasn't proven" in n]
    assert "INSTRUMENT:SELECT CH1" in sent
    assert "INSTRUMENT:SELECT CH2" not in sent
    assert [w for w in sent if w.startswith("MEASURE:VOLTAGE?")] == [
        "MEASURE:VOLTAGE? ALL",
    ]
    assert [w for w in sent if w.startswith("MEASURE:CURRENT?")] == [
        "MEASURE:CURRENT? CH1",
    ]
    # Plan 1.2 Task 4: the combined output has its own row, read through CH1.
    pair = "V1+V2" if mode == "SERIES" else "I1+I2"
    assert set(status.channels) == {"CH1", "CH2", pair}
    ch1, ch2 = status.channels["CH1"], status.channels["CH2"]
    assert ch1.live == "on" and ch1.volts == 1.0 and ch1.amps == pytest.approx(0.1)
    assert ch2.volts == ch1.volts  # ALL's CH2 slot repeats CH1's
    assert ch2.amps is None
    assert rig.driver._local_sign is None
    assert rig.sim.clear_log == [] and not rig.sim.stalled

    mark = len(rig.sim.received)
    report = await rig.call("output_off", {})
    sent = rig.sent_since(mark)
    proof = sent.index("*CLS")
    assert sent[proof + 1 : proof + 4] == [
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT?",
        "OUTPUT OFF",
    ]
    assert [w for w in sent if w.startswith("MEASURE:VOLTAGE?")] == [
        "MEASURE:VOLTAGE? ALL",
    ]
    assert rig.sim.master is False
    assert report.outputs == dict.fromkeys(LIMITS_2220, "off")
    assert skipped_move(mode) in report.notes
    assert not [n for n in report.notes if "wasn't proven" in n]
    assert "master" in report.details["CH2"]
    channels = rig.state.snapshot["channels"]
    assert channels["CH1"]["volts"] == channels["CH2"]["volts"] == 0
    assert rig.state.off_verified is True
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")
    assert rig.sim.clear_log == [] and not rig.sim.stalled
    assert rig.busy() == []


async def test_a_held_combined_2220_keeps_its_hold_on_refusal(make_rig, unit_config):
    # Design §8 (Sol's review): begin_write reads the panel's selection before it
    # refuses CH2 in series, so end_write finds it where it was and a held unit
    # stays held in remote on it. Twice: the second call's framing starts with the
    # takeover check on the held selection.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    rig.hold = "held"
    await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert (rig.sim.remote, rig.state.remote) == (True, "held")
    # The simulator's panel works in remote mode too, the worst case.
    rig.sim.panel_combine("SERIES")
    for _ in range(2):
        mark = len(rig.sim.received)
        with pytest.raises(ToolError, match=r"CH2 is part of V1\+V2") as refused:
            await rig.call("configure", {"channels": {"CH2": {"volts": 3.0}}})
        assert "didn't take the channel selection" not in str(refused.value)
        sent = rig.sent_since(mark)
        assert "SYSTEM:LOCAL" not in sent
        # Only the takeover check selects, and only the held selection.
        assert [m for m in sent if m.startswith("INSTRUMENT:SELECT ")] == [
            "INSTRUMENT:SELECT CH1",
        ]
        assert (rig.sim.remote, rig.sim.selected) == (True, "CH1")
        assert rig.state.remote == "held"
        assert rig.driver._held_selection == "CH1"
        assert rig.driver._local_sign is None
        assert rig.takeovers == []
    assert rig.sim.channels["CH1"].volts == 2.0


@pytest.mark.parametrize(
    "layout", [k2230.LAYOUT_2220, k2230.LAYOUT_2230], ids=["2220", "2230"]
)
@pytest.mark.parametrize("combine", ["independent", "unreadable"])
async def test_a_failed_selection_in_independent_mode_is_still_a_local_sign(
    make_rig, unit_config, layout, combine
):
    # Design §8, ruling R73: only a proven series or parallel mode skips a 2220's
    # move. A selection that fails in independent mode, or with the mode unreadable,
    # is still a sign of local mode, on either model, for a write (refused) and for
    # a turn-off or read (a note) alike.
    model = "2220-30-1" if layout is k2230.LAYOUT_2220 else "2230-30-1"
    rig = make_rig(unit=unit_for(unit_config, layout), model=model)
    await rig.initialize()
    for turning_off in (False, True):
        if combine == "unreadable":
            rig.sim.garble_next("INSTRUMENT:COMBINE?")
        rig.sim.ignore_next("INSTRUMENT:SELECT ")  # the move's first selection
        refused, sent, local_sign = await framing(rig, turning_off=turning_off)
        assert f"INSTRUMENT:SELECT {layout.toggle_via}" in sent
        assert local_sign is True
        if turning_off:
            assert refused is None
        else:
            assert refused.what.startswith(
                f"the {model.removesuffix('-30-1')} didn't take the channel selection:"
            )
        assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_a_combined_2230_still_moves_through_ch3(make_rig, mode):
    # The 2230 is unchanged: CH3 stays selectable in series and parallel (ruling
    # R36(b)), so its framing moves the selection through CH3 and back, proven, with
    # no note, for both a write and a turn-off.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_combine(mode)
    move = [
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH3",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT?",
    ]
    for turning_off in (False, True):
        refused, sent, local_sign = await framing(rig, turning_off=turning_off)
        proof = sent.index("*CLS")
        assert sent[proof + 1 :] == [*move, "SYSTEM:LOCAL"]
        assert local_sign is False
        assert refused is None
    status = await rig.call("status")
    assert not [n for n in status.notes if "skipped" in n]
    assert status.combine == mode


# Channels the model lacks (Task 6; the 2220/2230 design, §8)

LACKS_CH3 = "the 2220 has only CH1 and CH2"


async def test_output_off_skips_a_channel_the_model_lacks(make_rig, unit_config):
    # Design §8, CLAUDE.md: turning off is never blocked by a channel the model
    # lacks. CH1 is turned off and CH3 is skipped with a note; CH2, not named, stays
    # live. The report covers every channel of the layout, as it always does, and
    # says nothing of CH3.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH1", "CH3"]})
    sent = rig.sent_since(mark)
    assert report.outputs == {"CH1": "off", "CH2": "on"} | PAIR_UNKNOWN
    assert set(report.details) == {"CH1", "CH2", "V1+V2", "I1+I2"}
    skipped = (
        "CH3 isn't an output of supply, which has only CH1, CH2, V1+V2 and I1+I2, so"
        " there was nothing to turn off there"
    )
    assert [n for n in report.notes if "CH3" in n] == [skipped]
    assert not [m for m in sent if "CH3" in m]
    assert "INSTRUMENT:SELECT CH1" in sent
    assert "OUTPUT OFF" not in sent  # the master stays on, for CH2
    assert rig.sim.master is True
    assert rig.sim.channels["CH1"].enabled is False
    assert rig.sim.channels["CH2"].enabled is True
    assert set(rig.state.snapshot["channels"]) == {"CH1", "CH2", "V1+V2", "I1+I2"}


async def test_the_wire_refuses_ch3_on_a_2220(make_rig, unit_config):
    # Design §8: the driver's send path is a backstop. Whatever sends it, a rendered
    # command naming a channel outside the layout, by its argument or its infix, is
    # refused before any byte is written.
    rig = make_rig(unit=unit_2220(unit_config), model="2220-30-1")
    await rig.initialize()

    def wire(ctx):
        found = []
        for send in (
            lambda: ctx.send("instrument.select", {"channel": "CH3"}),
            lambda: ctx.query("measure.voltage", {"channel": "CH3"}),
            lambda: ctx.query(
                "status.operation.instrument.isummary.condition", {"x": 3}
            ),
        ):
            mark = len(rig.sim.received)
            with pytest.raises(ToolError) as refused:
                send()
            found.append((refused.value, rig.sent_since(mark)))
        # What the layout has still goes out (readings the 2230 answers in local).
        mark = len(rig.sim.received)
        ctx.query("measure.voltage", {"channel": "CH2"})
        ctx.query("measure.voltage", {"channel": "ALL"})
        return found, rig.sent_since(mark)

    found, allowed = await rig.run(wire)
    for refused, sent in found:
        assert sent == []
        assert LACKS_CH3 in refused.what
    assert [refused.what.split()[0] for refused, _ in found] == [
        "INSTRUMENT:SELECT",
        "MEASURE:VOLTAGE?",
        "STATUS:OPERATION:INSTRUMENT:ISUMMARY{x}:CONDITION?",
    ]
    assert allowed == ["MEASURE:VOLTAGE? CH2", "MEASURE:VOLTAGE? ALL"]


async def test_a_ch2_query_needs_its_own_framings_combine_read(make_rig):
    # Design §8: before_query judges by the mode read in this call's own framing.
    # Once that framing has ended, the mode it read no longer counts.
    rig = make_rig()
    await rig.initialize()
    parsed = parse(rig.catalog, "MEAS:VOLT? CH2")

    def sequence(ctx):
        with rig.driver.write_sequence(ctx, turning_off=True):
            rig.driver.before_query(ctx, parsed)  # NONE, read just now
        with pytest.raises(ToolError) as refused:
            rig.driver.before_query(ctx, parsed)
        return refused.value

    refused = await rig.run(sequence)
    assert "this call didn't prove the 2230's outputs independent" in refused.what
    assert rig.driver._combine == "NONE"  # the ended framing's read
    # Only a query naming CH2 needs it.
    for text in ("MEAS:VOLT? CH1", "MEAS:VOLT? ALL", "MEAS:CURR? CH3"):
        assert rig.driver.before_query(None, parse(rig.catalog, text)) is None


async def test_begin_write_returns_errors_found_before_the_call(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.sim.errors = ['-200, "Execution error"', '-410, "Query INTERRUPTED"']

    def fn(ctx):
        with rig.driver.write_sequence(ctx) as found:
            return found

    assert await rig.run(fn) == ['-200, "Execution error"', '-410, "Query INTERRUPTED"']


async def test_snapshot_inside_a_write_sequence_reads_within_it(make_rig):
    """Task 20: command_set takes a snapshot before and after its command, inside its
    own write sequence. The snapshot reads within that framing (no second
    SYSTEM:REMOTE or *CLS, and no SYSTEM:LOCAL until the sequence ends) and puts the
    selection back, verified, so what is sent next goes to the panel's channel."""
    rig = make_rig()
    rig.sim.panel_select("CH2")
    await rig.initialize()
    rig.sim.errors = ['-200, "Execution error"']

    def fn(ctx):
        with rig.driver.write_sequence(ctx) as found:
            mark = len(rig.sim.received)
            snap = rig.driver.snapshot(ctx)
            during = (rig.sim.remote, rig.sim.selected, rig.sent_since(mark))
        return found, snap, during

    mark = len(rig.sim.received)
    found, snap, (remote, selected, sent) = await rig.run(fn)
    assert found == ['-200, "Execution error"']  # the snapshot drained nothing
    assert remote is True and selected == "CH2"
    assert not {"SYSTEM:REMOTE", "SYSTEM:LOCAL", "*CLS"} & set(sent)
    assert sent[-2:] == ["INSTRUMENT:SELECT CH2", "INSTRUMENT:SELECT?"]
    assert snap["selected"] == "CH2"
    assert snap["channels"]["CH1"]["live"] == "off"
    assert rig.state.snapshot is snap
    whole = rig.sent_since(mark)
    assert whole.count("SYSTEM:REMOTE") == 1 and whole.count("SYSTEM:LOCAL") == 1
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH2")
    # On its own, a snapshot still frames itself.
    mark = len(rig.sim.received)
    await rig.run(rig.driver.snapshot, writes=False)
    alone = rig.sent_since(mark)
    assert alone[0] == "SYSTEM:REMOTE" and "SYSTEM:LOCAL" in alone
    assert rig.sim.remote is False


async def test_write_sequences_dont_nest(make_rig):
    """Task 20's review: a write sequence opened inside an open one on the same
    context is a driver bug. It raises before any I/O of its own, so it doesn't
    forget the panel's selection or begin a second framing."""
    rig = make_rig()
    rig.sim.panel_select("CH2")
    await rig.initialize()

    def fn(ctx):
        with rig.driver.write_sequence(ctx):
            mark = len(rig.sim.received)
            with pytest.raises(RuntimeError, match="write sequences don't nest"):
                rig.driver.begin_write(ctx)
            return rig.sent_since(mark), rig.driver._found_selection

    sent, found = await rig.run(fn)
    assert sent == [] and found == "CH2"
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH2")
    # The next sequence, on a new context, frames as usual.

    def again(ctx):
        with rig.driver.write_sequence(ctx) as found:
            return found, rig.sim.remote

    assert await rig.run(again) == ([], True)
    assert rig.sim.remote is False


class ReplugBeforeSim(Sim2230):
    """Once ``replug_before`` names a message, the device is unplugged and plugged
    back in just as that message arrives: the message is lost, and the connection
    it came on is dead (a new one works)."""

    replug_before: str | None = None

    def handle(self, message: bytes) -> None:
        text = message.decode("latin-1").removesuffix("\n")
        if text == self.replug_before:
            self.replug_before = None
            self.gone = True
            self.gone = False
            return
        super().handle(message)


async def test_bench_safe_reopens_after_a_replug_inside_its_framing(make_rig):
    """bench_safe's one reopen within its item runs the driver again on the same
    context, so its second begin_write must not take the first attempt's framing
    as still open: that framing closed with the connection, and turning off comes
    first (Task 20's review, on the nesting guard)."""
    rig = make_rig(sim_class=ReplugBeforeSim)
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.replug_before = "OUTPUT OFF"  # after the first attempt's framing opened
    report = await rig.run(
        rig.driver.make_safe, authority=SAFE, priority=Priority.SAFE, label="bench_safe"
    )
    assert any("is trying to reopen it once" in note for note in report.notes)
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False
    assert rig.sim.remote is False


class NthSelectIgnoredSim(Sim2230):
    """Once ``countdown`` is set, the INSTRUMENT:SELECT setting it counts down to is
    ignored: no effect, no error."""

    countdown: int | None = None

    def handle(self, message: bytes) -> None:
        text = message.decode("latin-1").removesuffix("\n")
        if self.countdown is not None and text.startswith("INSTRUMENT:SELECT "):
            self.countdown -= 1
            if self.countdown == 0:
                self.ignore_next(text)
        super().handle(message)


async def test_a_snapshot_whose_selection_cant_be_put_back_refuses(make_rig):
    """Inside a write sequence, a snapshot that can't put the selection back raises,
    so nothing is sent to a channel the panel didn't select; end_write still restores
    it and returns to local."""
    rig = make_rig(sim_class=NthSelectIgnoredSim)
    await rig.initialize()

    def fn(ctx):
        with rig.driver.write_sequence(ctx):
            # The snapshot selects CH1, CH2 and CH3 in turn, then CH1 again: its
            # fourth selection, putting the panel's back, is ignored.
            rig.sim.countdown = 4
            rig.driver.snapshot(ctx)
            ctx.send("source.voltage", {"volts": 2.0})

    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match="didn't take the channel selection"):
        await rig.run(fn)
    assert not any(m.startswith("VOLTAGE ") for m in rig.sent_since(mark))
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")


async def test_recover_frames_its_reads_after_a_poisoned_write_sequence(make_rig):
    """A write sequence whose transport is poisoned skips end_write. The recovery that
    follows runs on the same context, and must still enter remote before reading:
    its reads are never taken as inside that sequence's framing (ruling R33)."""
    rig = make_rig(sim_class=ModeRecordingSim)
    await rig.initialize()

    def fn(ctx):
        with rig.driver.write_sequence(ctx):
            ctx.unit.off_verified = True  # as if every output had just been read off
            rig.sim.remote = False  # as if the panel's Local key had been pressed
            rig.sim.ignore_next("OUTPUT?")
            ctx.query("output.state")

    mark = len(rig.sim.modes)
    with pytest.raises(AmbiguousIO):
        await rig.run(fn)
    assert rig.sim.clears == 1  # recovered: cleared, identified, read in remote
    assert rig.state.health is Health.OK
    after = rig.sim.modes[mark:]
    local = [text for text, remote in after if not remote and "?" in text]
    for text in local:
        assert text in LOCAL_QUERIES or text.startswith(LOCAL_READINGS), text
    assert rig.sim.remote is False


async def test_ignored_select_stops_the_sequence(make_rig):
    # Brief: Verified selection.
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.sim.received)
    rig.sim.ignore_next("INSTRUMENT:SELECT ")  # the next set, not the query
    with pytest.raises(ToolError, match="didn't take the channel selection"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 5.0}}})
    sent = rig.sent_since(mark)
    ignored = next(i for i, m in enumerate(sent) if m.startswith("INSTRUMENT:SELECT "))
    assert [m for m in sent[ignored + 1 :] if is_write(m)] == ["SYSTEM:LOCAL"]
    assert rig.sim.remote is False
    assert rig.sim.channels["CH1"].volts == 1.0


async def test_local_mode_detected_before_any_write(make_rig):
    # Bench run 1: in local mode every setting is ignored with -200. Ruling R33: no
    # query outside the local list goes out there, so INSTRUMENT:SELECT? waits
    # until remote is proven.
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.sim.received)
    rig.sim.ignore_next("SYSTEM:REMOTE")
    with pytest.raises(ToolError, match="remote"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 5.0}}})
    sent = rig.sent_since(mark)
    assert not any(m.startswith(("VOLTAGE", "CURRENT", "OUTPUT")) for m in sent)
    assert "INSTRUMENT:SELECT?" not in sent
    assert rig.sim.stalled is False
    assert rig.sim.channels["CH1"].volts == 1.0
    assert rig.state.health is Health.OK


async def test_no_query_outside_the_local_list_in_local_mode(make_rig, monkeypatch):
    # Ruling R33, over start-up, every tool, a recovery and bench_safe.
    rig = make_rig(sim_class=ModeRecordingSim)
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    await rig.call("status")
    await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    await rig.call("output_off", {"channels": ["CH1"]})
    await rig.call("output_off", {})
    lose_the_restore_reply(rig, monkeypatch)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.sim.clears == 1  # recovered
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next(
        "INSTRUMENT:COMBINE?"
    )  # exercises emergency_off after quarantine
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    await rig.bench_safe()
    local = [text for text, remote in rig.sim.modes if not remote and "?" in text]
    assert local, "expected some queries in local mode"
    for text in local:
        assert text in LOCAL_QUERIES or text.startswith(LOCAL_READINGS), text
    assert rig.sim.pon_received == []  # ruling R26


# on_connect (brief: on_connect; ruling R26; Review Focus 3)


async def test_initialization_returns_supply_to_local(make_rig):
    rig = make_rig()
    rig.sim.remote = True
    await rig.initialize()
    assert rig.sim.remote is False
    assert rig.state.health is Health.OK


async def test_initialization_never_sends_pon_and_gives_no_power_on_notice(make_rig):
    # Ruling R26: no OUTPUT:PON form is ever sent; ruling R45: no power-on notice.
    rig = make_rig()
    await rig.initialize()
    assert rig.sim.pon_received == []
    assert not any("PON" in m for m in rig.sim.received)
    assert not any(
        m.startswith("SYSTEM:POSETUP") and is_write(m) for m in rig.sim.received
    )
    status = await rig.call("status")
    assert status.posetup == "RCL0"
    assert power_on_notices(status.notices) == []
    rig.sim.gone = True  # a replug: a new connection generation
    rig.sim.gone = False
    status = await rig.call("status")
    assert rig.state.generation == 2
    assert power_on_notices(status.notices) == []
    assert rig.sim.pon_received == []
    assert not any("PON" in m for m in rig.sim.received)


async def test_connect_installs_limits_and_reports_previous(make_rig):
    # Global Constraints: VOLTage:LIMit with its state ON, per channel, from the
    # bench file. Never-set caps read 30.1, 30.1 and 6.1 V with state 0 (bench).
    rig = make_rig()
    await rig.initialize()
    assert {ch: (c.vlimit, c.vlimit_on) for ch, c in rig.sim.channels.items()} == {
        "CH1": (12.0, True),
        "CH2": (6.0, True),
        "CH3": (0.0, True),
    }
    for change in (
        "CH1 cap 30.1 V (off) → 12.0 V (on)",
        "CH2 cap 30.1 V (off) → 6.0 V (on)",
        "CH3 cap 6.1 V (off) → 0.0 V (on)",
    ):
        assert change in rig.state.notices
    # A later connection finds them installed and changes nothing.
    rig.sim.transitions.clear()
    await replug(rig)
    assert [t for t in rig.sim.transitions if t.origin == "server"] == []


@layouts
async def test_connect_keeps_a_tighter_cap(make_rig, unit_config, layout):
    rig = make_rig(**rig_options(unit_config, layout))
    rig.sim.panel_set_vlimit("CH1", 5, True)
    await rig.initialize()
    assert (rig.sim.channels["CH1"].vlimit, rig.sim.channels["CH1"].vlimit_on) == (
        5.0,
        True,
    )
    assert (
        f"CH1 cap 5.0 V on the {layout.model_prefix} is tighter than the bench file's"
        " 12.0 V; kept" in rig.state.notices
    )


async def test_connect_tightens_a_looser_cap(make_rig):
    rig = make_rig()
    rig.sim.panel_set_vlimit("CH2", 20, True)
    await rig.initialize()
    assert rig.sim.channels["CH2"].vlimit == 6.0
    assert "CH2 cap 20.0 V (on) → 6.0 V (on)" in rig.state.notices


async def test_connect_leaves_a_live_channel_cap_alone(make_rig):
    # Design 9.1: a live channel's cap isn't touched until the channel is off.
    rig = make_rig()
    panel_on(rig.sim, "CH1")
    await rig.initialize()
    for message, selected in selection_at_each(rig.sim.received, "CH1"):
        if message.startswith("VOLTAGE:LIMIT") and is_write(message):
            assert selected != "CH1", message
    assert rig.sim.channels["CH1"].vlimit_on is False
    assert rig.sim.channels["CH2"].vlimit_on is True
    assert "CH1 is on: its cap isn't installed until it's off" in rig.state.notices
    status = await rig.call("status")
    assert status.channels["CH1"].found_on is True
    assert status.channels["CH2"].found_on is False


@pytest.mark.parametrize(
    ("unread", "found"),
    [
        ("VOLTAGE:LIMIT?", (30, False)),
        ("VOLTAGE:LIMIT:STATE?", (30, False)),
        ("VOLTAGE:LIMIT:STATE?", (4, True)),  # tighter than the 12 V limit
    ],
)
async def test_connect_skips_a_cap_it_cannot_read(make_rig, unread, found):
    # A cap whose value or state can't be read isn't written: writing it could
    # loosen it. It is skipped with a notice, and on_connect doesn't fail, so nothing
    # that turns outputs off is refused (ruling R36(a)).
    rig = make_rig()
    rig.sim.panel_set_vlimit("CH1", *found)
    rig.sim.garble_next(unread)  # CH1's, during on_connect's stock
    await rig.initialize()
    ch1 = rig.sim.channels["CH1"]
    assert (ch1.vlimit, ch1.vlimit_on) == found
    assert rig.sim.channels["CH2"].vlimit_on is True
    assert rig.sim.remote is False
    skipped = (
        "CH1's cap couldn't be read, so it wasn't written: writing it could loosen it"
    )
    # Start-up reads every channel again at its end, and then knows a tighter one.
    kept = "CH1 cap 4.0 V on the 2230 is tighter than the bench file's 12.0 V; kept"
    assert (kept if found == (4, True) else skipped) in rig.state.notices
    assert not any("on_connect hasn't completed" in n for n in rig.state.notices)
    await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    assert rig.sim.channels["CH2"].volts == 2.0
    assert (await rig.call("output_off", {})).outputs == ALL_OFF
    # The next connection installs it, and the notice goes.
    await replug(rig)
    assert rig.sim.channels["CH1"].vlimit_on is True
    assert skipped not in rig.state.notices


# Final review F20 (backlog 4): a cap derived from a bench limit is floored to the
# 2230's resolution (QUANTUM), at or below the limit, never rounded up past it.


@pytest.mark.parametrize(
    ("limit", "cap"),
    [
        (5.0006, 5.0),
        (5.0, 5.0),
        (4.999, 4.999),
        (0.1, 0.1),
        (12.0, 12.0),
        (0.0, 0.0),
        (30.0009, 30.0),
    ],
)
def test_a_cap_is_floored_to_the_2230s_resolution(limit, cap):
    assert k2230.cap_volts(limit) == cap
    assert cap <= limit


@pytest.mark.parametrize(
    ("cap", "limit", "installed"),
    [
        (5.0, 5.0008, True),
        (5.0004, 5.0, False),
        (5.001, 5.0008, False),
        (4.999, 5.0, True),
    ],
)
def test_a_cap_above_the_floored_limit_isnt_installed(cap, limit, installed):
    """Round 3's A7-2: the driver's check agrees with the safety oracle's, with
    no tolerance above the floored limit."""
    assert k2230._cap_installed(cap, True, limit) is installed


def sub_millivolt_unit(unit_config, volts: float = 5.0006):
    """The example unit with CH1's limit at ``volts``, between two of the 2230's
    1 mV steps."""
    limits = unit_config().model_dump()["limits"]
    limits["CH1"]["volts"] = volts
    return unit_config(limits=limits)


async def test_connect_floors_a_sub_millivolt_limits_cap(make_rig, unit_config):
    """A 5.0006 V limit installs a 5.000 V cap, not 5.001 V. It counts as installed
    from then on, with no "tighter, kept" notice; a later connection writes
    nothing. A cap of 5.001 V the panel sets is above the limit, so the next
    connection installs 5.000 V again."""
    rig = make_rig(unit=sub_millivolt_unit(unit_config))
    await rig.initialize()
    channel = rig.sim.channels["CH1"]
    assert (channel.vlimit, channel.vlimit_on) == (5.0, True)
    assert "CH1 cap 30.1 V (off) → 5.0 V (on)" in rig.state.notices
    assert not any(n.startswith("CH1") and "kept" in n for n in rig.state.notices)
    assert not any("may not be installed" in n for n in rig.state.notices)
    rig.sim.transitions.clear()
    await replug(rig)
    assert [t for t in rig.sim.transitions if t.origin == "server"] == []
    rig.sim.panel_set_vlimit("CH1", 5.001, True)
    await replug(rig)
    assert (channel.vlimit, channel.vlimit_on) == (5.0, True)
    assert "CH1 cap 5.001 V (on) → 5.0 V (on)" in rig.state.notices


async def test_startup_stores_a_snapshot(make_rig):
    # Brief: snapshot gives the master, combine, the selection, and each channel's
    # setpoints, enables, cap and timer, with the selection restored.
    rig = make_rig()
    rig.sim.panel_select("CH3")
    await rig.initialize()
    snapshot = rig.state.snapshot
    assert snapshot["master"] is False
    assert snapshot["combine"] == "NONE"
    assert snapshot["selected"] == "CH3"
    assert snapshot["observed_at"] == pytest.approx(time.time(), abs=60)
    ch1 = snapshot["channels"]["CH1"]
    assert (ch1["volts_set"], ch1["amps_set"], ch1["enabled"]) == (1.0, 0.1, False)
    assert (ch1["vlimit"], ch1["vlimit_on"], ch1["timer_on"]) == (12.0, True, False)
    assert ch1["live"] == "off"
    assert rig.sim.selected == "CH3"
    assert rig.busy() == []


# Configure (brief: configure)


async def test_configure_reports_before_and_after(make_rig):
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.sim.received)
    result = await rig.call(
        "configure",
        {"channels": {"CH2": {"volts": 5.0, "amps": 0.05, "enabled": True}}},
    )
    assert list(result.before) == list(result.after) == ["CH2"]
    assert result.before["CH2"].volts_set == 1.0
    assert result.before["CH2"].enabled is False
    assert result.after["CH2"] == ChannelSettings(
        volts_set=5.0,
        amps_set=0.05,
        enabled=True,
        live="off",
        vlimit=6.0,
        vlimit_on=True,
        timer_on=False,
        timer_s=60.0,
    )
    writes = [m for m in rig.sent_since(mark) if is_write(m)]
    # The enable is written last.
    assert writes.index("OUTPUT:ENABLE 1") > writes.index("VOLTAGE 5")
    assert writes.index("OUTPUT:ENABLE 1") > writes.index("CURRENT 0.05")
    assert rig.state.snapshot["channels"]["CH2"]["enabled"] is True
    assert rig.busy() == []


async def test_configure_refuses_live_channel(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    for setpoints in ({"volts": 5.0}, {"amps": 0.5}):
        with pytest.raises(ToolError, match="CH1 is on") as caught:
            await rig.call("configure", {"channels": {"CH1": setpoints}})
        # set_live is the route again (the bench follow-up; R78 routed around it).
        assert "only through supply_set_live" in caught.value.what
    sent = rig.sent_since(mark)
    assert not any(m.startswith(("VOLTAGE ", "CURRENT ")) for m in sent)
    assert (rig.sim.channels["CH1"].volts, rig.sim.channels["CH1"].amps) == (1.0, 0.1)


async def test_configure_refuses_enable_while_master_on(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match="master is on"):
        await rig.call("configure", {"channels": {"CH2": {"enabled": True}}})
    assert not any(m.startswith("OUTPUT:ENABLE ") for m in rig.sent_since(mark))
    assert rig.sim.live() == {"CH1"}
    # Disabling is always allowed, a live channel included.
    result = await rig.call("configure", {"channels": {"CH1": {"enabled": False}}})
    assert result.after["CH1"].enabled is False
    assert result.after["CH1"].live == "off"
    assert rig.sim.live() == set()


async def test_configure_refuses_nothing_partially(make_rig):
    # One refused channel refuses the call: nothing is written on the others.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match="CH1"):
        await rig.call(
            "configure",
            {"channels": {"CH1": {"volts": 3.0}, "CH2": {"volts": 3.0}}},
        )
    assert not any(m.startswith("VOLTAGE ") for m in rig.sent_since(mark))


async def test_configure_checks_quantized_values(make_rig):
    # Global Constraints: limits are checked on the quantized value; the 2230 holds
    # 1 mV (QUANTUM), and that is what is written.
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.sim.received)
    await rig.call("configure", {"channels": {"CH1": {"volts": 12.0004}}})
    assert rig.sim.channels["CH1"].volts == 12.0
    assert "VOLTAGE 12" in rig.sent_since(mark)
    with pytest.raises(ToolError, match=r"12\.001"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 12.0006}}})
    with pytest.raises(ToolError, match="CH1"):
        await rig.call("configure", {"channels": {"CH1": {"amps": 1.0006}}})
    assert rig.sim.channels["CH1"].volts == 12.0


async def test_configure_respects_a_tighter_cap(make_rig):
    rig = make_rig()
    rig.sim.panel_set_vlimit("CH1", 5, True)
    await rig.initialize()
    with pytest.raises(ToolError, match=r"cap.*5\.0"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 6.0}}})
    await rig.call("configure", {"channels": {"CH1": {"volts": 5.0}}})
    assert rig.sim.channels["CH1"].volts == 5.0


def time_out(sim: Sim2230, clock: FakeClock, channel: str = "CH1") -> None:
    """``channel`` on with a 60 s timer and CH3 on with none, from the panel; then
    ``channel``'s timer expires with its enable and the master still on (bench
    2026-12-11 17:50Z)."""
    sim.channels[channel].timer_on = True
    sim.channels[channel].timer_delay = 60.0
    panel_on(sim, channel, "CH3")
    clock.sleep(61)
    sim.tick()
    state = sim.channels[channel]
    assert sim.master and state.enabled and state.timed_out
    assert sim.live() == {"CH3"}


async def test_configure_sets_a_timed_out_channels_setpoints_and_leaves_it_off(
    make_rig,
):
    """A channel whose timer turned it off with its enable and the master still on
    reads off, and a setpoint write doesn't turn it back on (bench 2026-12-12
    13:10:54Z, relight: VOLTAGE 1, CURRENT 0.2 and VOLTAGE 0.5 each applied, and the
    channel never relit), so configure sets it as any channel that is off: the
    final fix wave's refusal (ruling R76, D7) is lifted. The sim matches the bench:
    the channel stays off."""
    rig = make_rig()
    await rig.initialize()
    time_out(rig.sim, rig.clock)
    for setpoints in ({"volts": 5.0}, {"amps": 0.05}, {"volts": 2.0, "amps": 0.2}):
        result = await rig.call("configure", {"channels": {"CH1": setpoints}})
        assert result.after["CH1"].live == "off"
        assert rig.sim.live() == {"CH3"}
    state = rig.sim.channels["CH1"]
    assert (state.volts, state.amps) == (2.0, 0.2)
    assert state.enabled and state.timed_out and rig.sim.master


async def test_configure_refuses_a_channel_whose_state_is_unknown(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.sim.garble_next("CHANNEL:OUTPUT?")  # CH1's
    with pytest.raises(ToolError, match="CH1"):
        await rig.call("configure", {"channels": {"CH1": {"volts": 2.0}}})
    assert rig.sim.channels["CH1"].volts == 1.0


@pytest.mark.parametrize("wire_mode", ["Series", "Parallel"])
async def test_configure_refused_in_a_combined_mode(make_rig, monkeypatch, wire_mode):
    # A member is unavailable on its own. Turning off still works and
    # status reports the mode.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    mode = wire_mode.upper()
    rig.sim.panel_combine(mode)
    # Exercise the firmware's reply even before the simulator starts emitting it.
    monkeypatch.setattr(rig.sim, "_combine", lambda call: wire_mode)
    snapshot = rig.state.snapshot
    # Plan 1.2 Task 4: CH1 carries the combined output; CH2 is refused by name.
    pair = "V1+V2" if mode == "SERIES" else "I1+I2"
    with pytest.raises(
        ToolError,
        match=re.escape(f"CH2 is part of {pair} while the supply is in {mode.lower()}"),
    ):
        await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    # Refused before reading or writing any channel: the last snapshot stands.
    assert rig.state.snapshot is snapshot
    assert rig.sim.channels["CH2"].volts == 1.0
    status = await rig.call("status")
    assert status.combine == mode
    assert status.channels["CH2"].live == "unknown"
    report = await rig.call("output_off", {})
    assert report.outputs == ALL_OFF
    assert rig.sim.remote is False


@pytest.mark.parametrize(
    ("mode", "left", "why"),
    [
        ("series", "CH1", "Joining would connect it to CH2."),
        ("parallel", "CH2", "Joining would connect it to CH1."),
        ("off", "CH1", "Changing the mode needs CH1 and CH2 under 0.1 V."),
        ("series", "unread", "Joining would connect it to CH2."),
        ("series", "too late", ""),
    ],
)
async def test_a_change_of_the_mode_needs_ch1_and_ch2_under_a_tenth_of_a_volt(
    make_rig, unit_config, monkeypatch, mode, left, why
):
    """Every output reads off by its switches, and that stands if the deadline
    comes before the check is done ("too late", at the current). CH3's voltage is
    no part of it, and is said beside the change."""
    unit = unit_config()
    for name in ("V1+V2", "I1+I2"):
        unit.limits[name] = {"volts": 20, "amps": 1}
    rig = make_rig(unit=unit)
    await rig.initialize()

    async def change(to):
        return (await rig.call("configure", {"combine": to})).notes

    if mode == "off":
        await change("series")
    rig.sim.leave_voltage("CH3", 5)
    if left == "unread":
        rig.sim.garble_next("MEASURE:VOLTAGE? ALL")
        found = "CH1 is off, but its voltage wasn't read. "
    elif left == "too late":
        found = "deadline passed before 'MEASURE:CURRENT? ALL'"
    else:
        rig.sim.leave_voltage(left, 0.1)
        found = f"{left} is off, but 0.1 V is on its terminals. "
    mark = len(rig.sim.received)
    with monkeypatch.context() as patch:
        if left == "too late":
            query = SequenceContext.query

            def expire(ctx, entry, *args, **kwargs):
                if entry == "measure.current":
                    ctx.deadline = ctx.clock() - 1
                return query(ctx, entry, *args, **kwargs)

            patch.setattr(SequenceContext, "query", expire)
        with pytest.raises((ToolError, DeadlineExceeded), match=re.escape(found + why)):
            await change(mode)
    sent = rig.sent_since(mark)
    assert not any(text.startswith("INSTRUMENT:COMBINE:") for text in sent)
    cached = rig.state.snapshot["channels"]
    assert {channel["live"] for channel in cached.values()} == {"off"}
    if left in ("CH1", "CH2"):
        rig.sim.leave_voltage(left, -0.0999)
    lines = [note for note in await change(mode) if " is off, " in note]
    assert [line[:20] for line in lines] == ["CH3 is off, but 5 V "]


async def test_a_written_channel_reads_unknown_until_read_back(make_rig):
    # Brief: the snapshot never claims an output is off after a write that may have
    # turned it on: busy_reasons reads only the snapshot.
    rig = make_rig()
    await rig.initialize()
    release = rig.hold_next("OUTPUT:ENABLE 1")
    task = asyncio.create_task(
        rig.call("configure", {"channels": {"CH2": {"enabled": True}}})
    )
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:ENABLE 1"])
    assert rig.state.snapshot["channels"]["CH2"]["live"] == "unknown"
    assert rig.busy() == ["CH2 unknown", *PAIR_REASONS]
    release.set()
    await task
    assert rig.state.snapshot["channels"]["CH2"]["live"] == "off"
    assert rig.busy() == []


# Turning off (brief: make_safe and output_off; Design 9.3)


@layouts
async def test_output_off_master_verifies_all_off(make_rig, unit_config, layout):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    rig.state.turned_on_by = {"CH1": "op-1"}
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {})
    assert isinstance(report, SafeReport)
    assert report.unit == "supply"
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")
    assert rig.sim.master is False
    assert "OUTPUT OFF" in rig.sent_since(mark)
    assert rig.state.off_verified is True
    assert rig.state.turned_on_by == {}
    for channel in layout.channels:
        assert "A" in report.details[channel] and "V" in report.details[channel]
    assert rig.busy() == []


async def test_output_off_one_channel_while_another_is_live(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert report.outputs == {"CH1": "off", "CH2": "on", "CH3": "off"} | PAIR_UNKNOWN
    assert rig.sim.master is True
    assert rig.sim.live() == {"CH2"}
    sent = selection_at_each(rig.sent_since(mark), "CH1")
    assert ("CHANNEL:OUTPUT OFF", "CH1") in sent
    assert ("OUTPUT:ENABLE 0", "CH1") in sent
    assert rig.state.off_verified is False
    assert rig.busy() == ["CH2 on", *PAIR_REASONS]


@layouts
@pytest.mark.parametrize(
    "what", ["alone", "disabled already", "another", "unread", "not selected"]
)
async def test_output_off_of_the_only_enabled_channel_is_the_master_alone(
    make_rig, unit_config, layout, what
):
    """Its enable stays as it is then, and the result says so as it was read. In any
    doubt whether another is enabled, only its own controls go off."""
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, "CH1", *([OTHER[layout.name]] if what == "another" else []))
    if what == "disabled already":
        rig.sim.panel_enable("CH1", False)
    if what == "unread":
        rig.sim.garble_next("OUTPUT:ENABLE?")
    if what == "not selected":
        # A 2220's remote proof selects CH2 too, before the look at the others does.
        for _ in range(2 if len(layout.channels) == 2 else 1):
            rig.sim.ignore_next("INSTRUMENT:SELECT CH2")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH1"]})
    sent = rig.sent_since(mark)
    alone = what in ("alone", "disabled already")
    assert ("OUTPUT OFF" in sent, "OUTPUT:ENABLE 0" in sent) == (alone, not alone)
    assert report.outputs["CH1"] == "off" and "CH1" not in rig.sim.live()
    said = " ".join(report.notes)
    assert ("CH1 is still enabled" in said) is (what == "alone")
    assert ("this left CH1 disabled" in said) is not alone
    assert rig.sim.channels["CH1"].enabled is (what == "alone")


pair_targets = pytest.mark.parametrize(
    "targets", [["CH2"], ["CH1"], ["CH1", "CH2"]], ids=["CH2", "CH1", "both"]
)


# Once per layout, each with a mode and a named target: the cross-product of
# both is test_named_paired_stop_uses_the_master's.
@pytest.mark.parametrize(
    "layout, mode, targets",
    [
        (k2230.LAYOUT_2230, "SERIES", ["CH1", "CH2"]),
        (k2230.LAYOUT_2220, "PARALLEL", ["CH2"]),
    ],
    ids=["2230-SERIES-both", "2220-PARALLEL-CH2"],
)
async def test_named_stop_preserves_paired_mode(
    make_rig, unit_config, layout, mode, targets
):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine(mode)
    assert (await rig.call("status")).combine == mode
    mark = len(rig.sim.received)
    await rig.call("output_off", {"channels": targets})
    wire = rig.sent_since(mark)
    after = await rig.call("status")
    assert after.combine == mode, wire
    assert not any(m.startswith(("CHANNEL:OUTPUT ", "OUTPUT:ENABLE ")) for m in wire)
    assert wire.count("OUTPUT OFF") == 1 and not rig.sim.live()


@layouts
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pair_targets
async def test_named_paired_stop_uses_the_master(
    make_rig, unit_config, layout, mode, targets
):
    # Start with every channel live, including the independent CH3 on a 2230.
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine(mode)
    assert rig.sim.live() == set(layout.channels)
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": targets})
    sent = rig.sent_since(mark)
    assert not rig.sim.master and not rig.sim.live()
    assert all(ch.enabled for ch in rig.sim.channels.values())
    assert [
        m for m in sent if is_write(m) and not m.startswith("INSTRUMENT:SELECT ")
    ] == ["SYSTEM:REMOTE", "*CLS", "OUTPUT OFF", "SYSTEM:LOCAL"]
    off = sent.index("OUTPUT OFF")
    assert sent[off + 1 : off + 3] == ["OUTPUT?", "MEASURE:VOLTAGE? ALL"]
    assert "MEASURE:VOLTAGE? CH2" not in sent
    assert "MEASURE:CURRENT? CH2" not in sent
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")
    assert rig.state.off_verified
    assert rig.state.snapshot["master"] is False
    for name in layout.channels:
        channel = rig.state.snapshot["channels"][name]
        assert channel["live"] == "off" and channel["volts"] == 0
    assert set(targets) == set(layout.channels) or any(
        mode in note
        and "CH1 and CH2 form one output" in note
        and "master OUTPUT OFF" in note
        and "A per-channel stop of CH1 can end combined mode" in note
        and "On the bench it took a 2230 out of SERIES" in note
        and "may leave CH2 on" not in note
        and "turned off the whole supply" in note
        for note in report.notes
    ), report.notes


@layouts
@pytest.mark.parametrize("mode", ["SERIES", "unread"])
async def test_named_paired_stop_garbled_readback(make_rig, unit_config, layout, mode):
    # With the mode unread too, CH1's own switches read off, being disabled. That
    # doesn't stand in for the master.
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    if mode == "unread":
        rig.sim.panel_enable("CH1", False)
        rig.sim.garble_next("INSTRUMENT:COMBINE?")
    else:
        rig.sim.panel_combine(mode)
    rig.sim.garble_next("OUTPUT?")
    report = await rig.call("output_off", {"channels": ["CH2"]})
    assert not rig.sim.live()
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "unknown")
    assert any("could not verify" in note for note in report.notes)
    assert not any("turned off the whole supply" in note for note in report.notes)
    assert not rig.state.off_verified
    assert all(c["live"] == "unknown" for c in rig.state.snapshot["channels"].values())
    assert any("bench_safe" in note for note in report.notes)


async def test_named_paired_stop_lost_readback(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_combine("PARALLEL")
    rig.sim.ignore_next("MEASURE:VOLTAGE? ALL")
    report = await rig.call("output_off", {"channels": ["CH2"]})
    # The second try clears the link, checks who it is and stops the whole supply.
    assert not rig.sim.live() and set(report.outputs.values()) == {"off"}
    assert [live for _, live in rig.sim.clear_log] == [frozenset()]
    assert rig.state.health is Health.OK


async def test_named_paired_stop_ignored_by_the_supply(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_combine("PARALLEL")
    rig.sim.ignore_next("OUTPUT OFF")
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert rig.sim.live() == {"CH1", "CH2", "CH3"}
    assert report.outputs == {
        "CH1": "on",
        "CH2": "unknown",
        "CH3": "on",
    } | PAIR_UNKNOWN | {"I1+I2": "on"}
    assert any("could not verify" in note for note in report.notes)
    assert not rig.state.off_verified
    assert any("bench_safe" in note for note in report.notes)


@layouts
@pytest.mark.parametrize("mode", ["NONE", "TRACK"])
@pair_targets
async def test_unpaired_stop_keeps_the_wire_and_result(
    make_rig, unit_config, layout, mode, targets
):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine(mode)
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": targets})

    def select(name):
        return [f"INSTRUMENT:SELECT {name}", "INSTRUMENT:SELECT?"]

    expected = [
        "SYSTEM:REMOTE",
        "SYSTEM:ERROR?",
        "INSTRUMENT:COMBINE?",
        "*CLS",
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT?",
        *select(layout.channels[-1]),
        *select("CH1"),
    ]
    # Naming every channel is the main switch's OFF alone, which disables none.
    whole = set(targets) == set(layout.channels)
    if whole:
        expected.append("OUTPUT OFF")
    elif mode == "NONE":  # one other that's enabled settles that they aren't alone
        others = [name for name in layout.channels if name not in targets]
        expected += [*select(others[0]), "OUTPUT:ENABLE?"]
    for name in () if whole else targets:
        expected += [*select(name), "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"]
    expected.append("OUTPUT?")
    for name in layout.channels:
        expected += [
            *select(name),
            "OUTPUT:ENABLE?",
            "CHANNEL:OUTPUT?",
            f"MEASURE:VOLTAGE? {name}",
            f"MEASURE:CURRENT? {name}",
        ]
    expected += ["INSTRUMENT:COMBINE?", *select("CH1"), "SYSTEM:LOCAL", "SYSTEM:ERROR?"]
    assert rig.sent_since(mark) == expected
    assert rig.sim.master is not whole and rig.sim.live() == set(layout.channels) - set(
        targets
    )
    assert report.outputs == {
        name: "off" if name in targets else "on" for name in layout.channels
    } | dict.fromkeys(
        PAIR_UNKNOWN, "off" if {"CH1", "CH2"} <= set(targets) else "unknown"
    )
    enabled = {name for name, ch in rig.sim.channels.items() if ch.enabled}
    assert enabled == set(layout.channels) - (set() if whole else set(targets))
    assert not any("whole supply" in note for note in report.notes)


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_paired_ch3_only_leaves_the_pair_live(make_rig, mode):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_combine(mode)
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH3"]})
    assert "OUTPUT OFF" not in rig.sent_since(mark)
    assert rig.sim.live() == {"CH1", "CH2"}
    assert report.outputs == {
        "CH1": "on",
        "CH2": "unknown",
        "CH3": "off",
    } | PAIR_UNKNOWN | {"V1+V2" if mode == "SERIES" else "I1+I2": "on"}
    assert rig.busy() == [
        "CH1 on",
        "CH2 unknown",
        "V1+V2 on" if mode == "SERIES" else "V1+V2 unknown",
        "I1+I2 on" if mode == "PARALLEL" else "I1+I2 unknown",
    ]
    assert not any("whole supply" in note for note in report.notes)


def assert_mode_safe_readback(sent):
    assert [m for m in sent if m.startswith("MEASURE:VOLTAGE?")] == [
        "MEASURE:VOLTAGE? ALL"
    ]
    assert "MEASURE:CURRENT? CH2" not in sent


@layouts
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("names", ["2", "1", "12", "23"])
async def test_bad_mode(make_rig, unit_config, layout, mode, names):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine(mode)
    assert rig.sim.live() == set(layout.channels)
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH" + n for n in names]})
    sent = rig.sent_since(mark)
    assert sent.index("INSTRUMENT:COMBINE?") < sent.index("OUTPUT OFF")
    assert sent.count("OUTPUT OFF") == 1
    assert "CHANNEL:OUTPUT OFF" not in sent and "OUTPUT:ENABLE 0" not in sent
    assert not rig.sim.live() and all(c.enabled for c in rig.sim.channels.values())
    assert_mode_safe_readback(sent)
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")
    assert rig.state.off_verified and not rig.sim.clear_log
    # A stop that names every channel is the whole supply's, with nothing to explain.
    assert len(names) == len(layout.channels) or any(
        "couldn't read" in note
        and "mode" in note
        and "CH1 and CH2 may form one output" in note
        and "A per-channel stop of CH1 can end combined mode" in note
        and "On the bench it took a 2230 out of SERIES" in note
        and "master OUTPUT OFF" in note
        and "turned off the whole supply" in note
        for note in report.notes
    ), report.notes


@layouts
@pytest.mark.parametrize("stop", ["output_off", "bench_safe"])
async def test_empty_mode_whole_unit(make_rig, unit_config, layout, monkeypatch, stop):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine("SERIES")
    monkeypatch.setattr(rig.sim, "_combine", lambda call: "")
    mark = len(rig.sim.received)
    report = await (bench_safe_item(rig) if stop == "bench_safe" else rig.call(stop))
    sent = rig.sent_since(mark)
    assert_mode_safe_readback(sent)
    assert sent.count("OUTPUT OFF") == 1 and not rig.sim.clear_log
    assert not rig.sim.live() and rig.state.off_verified
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")


@pytest.mark.parametrize("mode", ["NONE", "TRACK"])
async def test_empty_mode_named_stop(make_rig, monkeypatch, mode):
    # A successful CH2 selection does not substitute for the missing mode.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_combine(mode)
    monkeypatch.setattr(rig.sim, "_combine", lambda call: "")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH2"]})
    sent = rig.sent_since(mark)
    assert "OUTPUT OFF" in sent and not rig.sim.live()
    assert_mode_safe_readback(sent)
    assert report.outputs == ALL_OFF
    assert any(
        "couldn't read" in note and "whole supply" in note for note in report.notes
    )


@pytest.mark.parametrize("bad_mode", [False, True], ids=["paired", "unreadable"])
async def test_widened_stop_advice(make_rig, bad_mode):
    # CH1 is disabled and reads off by itself, which doesn't count while it may be
    # joined with CH2 and the master is on.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH2", "CH3")
    rig.sim.panel_combine("SERIES")
    if bad_mode:
        rig.sim.garble_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("OUTPUT OFF")
    expected = {"CH1": "unknown", "CH2": "unknown", "CH3": "on"}
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert report.outputs == expected | PAIR_UNKNOWN and not rig.state.off_verified
    advice = [note for note in report.notes if "bench_safe" in note]
    assert len(advice) == 1, report.notes
    for name, state in expected.items():
        assert (f"{name} reads {state}" in advice[0]) == (state != "off")


async def test_bad_mode_ch3_only_with_live_pair(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_combine("PARALLEL")
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": ["CH3"]})
    sent = rig.sent_since(mark)
    assert_mode_safe_readback(sent)
    assert "OUTPUT OFF" not in sent and rig.sim.live() == {"CH1", "CH2"}
    assert (
        report.outputs == {"CH1": "on", "CH2": "unknown", "CH3": "off"} | PAIR_UNKNOWN
    )
    assert not any("bench_safe" in note for note in report.notes)


@pytest.mark.parametrize("target", ["CH2", "CH3"])
async def test_stop_keeps_independent_scope(make_rig, target):
    # A confirmed NONE permits CH2 by itself. CH3 is independent even when
    # the mode reply is unreadable.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    if target == "CH3":
        rig.sim.garble_next("INSTRUMENT:COMBINE?")
    mark = len(rig.sim.received)
    report = await rig.call("output_off", {"channels": [target]})
    sent = rig.sent_since(mark)
    assert "OUTPUT OFF" not in sent
    assert sent.count("CHANNEL:OUTPUT OFF") == sent.count("OUTPUT:ENABLE 0") == 1
    assert rig.sim.live() == set(rig.sim.channels) - {target}
    assert (
        report.outputs
        == {ch: "off" if ch == target else "on" for ch in rig.sim.channels}
        | PAIR_UNKNOWN
    )
    assert not any(
        "bench_safe" in note or "whole supply" in note for note in report.notes
    )


@layouts
async def test_lost_mode_ends_stop_io(make_rig, unit_config, layout):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine("SERIES")
    rig.sim.ignore_next("INSTRUMENT:COMBINE?")
    report = await rig.call("output_off", {"channels": ["CH2"]})
    # Nothing was off yet, so it clears the link with every output on, then checks who
    # it is before OUTPUT OFF.
    [(_, live)] = rig.sim.clear_log
    assert live == set(layout.channels) and not rig.sim.live()
    sent = rig.sim.received
    assert "*IDN?" in sent[sent.index("INSTRUMENT:COMBINE?") : sent.index("OUTPUT OFF")]
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")
    assert rig.state.health is Health.OK


@layouts
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("retry", ["output_off", "bench_safe"])
async def test_second_stop_after_menu_refused_master_off(
    make_rig, unit_config, layout, mode, retry
):
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, *layout.channels)
    rig.sim.panel_combine(mode)
    args = {"channels": ["CH2"]}
    mark = len(rig.sim.received)
    gate = rig.hold_next("INSTRUMENT:SELECT?")  # after the successful remote proof
    first = asyncio.create_task(rig.call("output_off", args))
    await wait_until(lambda: rig.sent_since(mark)[-1:] == ["INSTRUMENT:SELECT?"])
    rig.sim.press_menu()
    gate.set()
    refused = await first
    assert "OUTPUT OFF" in rig.sent_since(mark)
    assert rig.sim.live() == set(layout.channels)
    assert all(state != "off" for state in refused.outputs.values())
    assert not rig.state.off_verified
    # The refused stop says that bench_safe still turns the outputs off.
    assert any("bench_safe" in n for n in refused.notes), refused.notes

    mark = len(rig.sim.received)
    report = await (
        bench_safe_item(rig) if retry == "bench_safe" else rig.call("output_off", args)
    )
    assert "OUTPUT OFF" in rig.sent_since(mark)
    assert not rig.sim.live()
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")
    assert rig.state.off_verified


async def test_output_off_ignored_reports_on(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT")  # the master's OUTPUT OFF
    report = await rig.call("output_off", {})
    assert report.outputs["CH1"] == "on"
    assert rig.sim.master is True
    assert rig.state.off_verified is False
    assert rig.busy() == ["CH1 on", *PAIR_REASONS]


async def test_output_off_open_load_channel(make_rig):
    # Brief: the verdict uses state and voltage, not current: CH2 drives only the
    # scope, so it draws nothing while on. The current is read and reported.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set("CH2", volts=5)
    panel_on(rig.sim, "CH1", "CH2")
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert report.outputs["CH2"] == "on"
    assert "0 A" in report.details["CH2"]
    assert "5 V" in report.details["CH2"]
    report = await rig.call("output_off", {"channels": ["CH2"]})
    assert report.outputs["CH2"] == "off"
    assert "0 A" in report.details["CH2"]


async def test_output_off_runs_at_safe_priority(make_rig):
    # Design 9.3: turning off jumps the queue, here past an earlier read.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    release = rig.hold_next("OUTPUT?")
    status = asyncio.create_task(rig.call("status"))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT?"])
    mark = len(rig.sim.received)
    later = asyncio.create_task(rig.call("status"))
    off = asyncio.create_task(rig.call("output_off", {}))
    await wait_until(lambda: rig.state.queued == 2)
    release.set()
    assert (await later).channels["CH1"].live == "off"
    await asyncio.gather(status, off)
    assert "OUTPUT OFF" in rig.sent_since(mark)


async def test_make_safe_turns_the_master_off(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH3")
    report = await rig.run(
        rig.driver.make_safe, authority=SAFE, priority=Priority.SAFE, label="bench_safe"
    )
    assert report.outputs == ALL_OFF
    assert report.cannot_switch == []
    assert rig.sim.master is False
    assert rig.sim.clears == 0  # a healthy unit isn't cleared


async def test_writes_refresh_the_snapshot(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    await rig.call("status")
    assert rig.busy() == ["CH1 on", *PAIR_REASONS]
    await rig.call("output_off", {})
    assert rig.busy() == []
    rig.sim.panel_enable("CH2", True)
    rig.sim.panel_press_output()
    await rig.call("status")
    assert "CH2 on" in rig.busy()


# Turning off is never blocked by a condition that doesn't threaten safety (ruling
# R36; review probes P1 to P8)


@pytest.mark.parametrize(
    ("mode", "reply"), [("SERIES", "Series"), ("NONE", "?#!"), ("NONE", "")]
)
async def test_output_off_works_when_connected_without_a_none_reply(
    make_rig, monkeypatch, mode, reply
):
    # P1. R36(a): without an independent mode reply, on_connect installs no caps,
    # with a notice, and doesn't fail, so supply_output_off isn't refused.
    rig = make_rig()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_combine(mode)
    monkeypatch.setattr(rig.sim, "_combine", lambda call: reply)
    await rig.initialize()
    read = f"INSTRUMENT:COMBINE? on the 2230 read {reply!r}, not NONE (independent)"
    for channel in ("CH1", "CH2", "CH3"):
        notice = (
            f"{channel}'s cap wasn't installed at connect ({read}); it is installed at"
            " the next connection or output_on"
        )
        assert notice in rig.state.notices
    assert not any(m.startswith("VOLTAGE:LIMIT ") for m in rig.sim.received)
    assert not any("on_connect hasn't completed" in n for n in rig.state.notices)
    report = await rig.call("output_off", {})
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False
    # Plan 1.2 Task 4: in series CH2 is a member of V1+V2, refused by name.
    member = "CH2 is part of V1+V2 while the supply is in series; use CH1"
    with pytest.raises(
        ToolError, match=re.escape(member if mode == "SERIES" else read)
    ) as refused:
        await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    assert "bench_safe" in str(refused.value)


async def test_output_off_works_when_a_state_is_unknown_at_connect(make_rig):
    # P2. R36(a): a channel whose state is unknown is skipped with a notice.
    rig = make_rig(sim_class=UnreadableChannelSim)
    panel_on(rig.sim, "CH1", "CH2")
    await rig.initialize()
    assert (
        "CH1's cap wasn't installed at connect (its state was unknown: its readings"
        " were missing or contradicted each other); it is installed at the next"
        " connection or output_on" in rig.state.notices
    )
    assert "CH2 is on: its cap isn't installed until it's off" in rig.state.notices
    assert rig.sim.channels["CH3"].vlimit_on is True
    report = await rig.call("output_off", {"channels": ["CH2"]})
    assert (
        report.outputs == {"CH1": "unknown", "CH2": "off", "CH3": "off"} | PAIR_UNKNOWN
    )
    report = await rig.call("output_off", {})
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False


async def test_bench_safe_turns_off_despite_an_unreadable_selection(make_rig):
    # P3. R36(c): once remote is proven, a selection that can't be proven doesn't
    # stop turning off: OUTPUT OFF needs no selection, and the check verifies it.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    mark = len(rig.sim.received)
    rig.sim.garble_next("INSTRUMENT:SELECT?")  # begin_write's
    report = await rig.bench_safe()
    assert "OUTPUT OFF" in rig.sent_since(mark)
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False
    assert any("selection" in note for note in report.notes)
    assert rig.state.health is Health.OK


async def test_make_safe_turns_off_despite_an_ignored_toggle(make_rig):
    # P3b.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    rig.sim.ignore_next("INSTRUMENT:SELECT ")  # the toggle's first select
    report = await rig.run(
        rig.driver.make_safe, authority=SAFE, priority=Priority.SAFE, label="bench_safe"
    )
    assert "OUTPUT OFF" in rig.sent_since(mark)
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False
    assert any("selection" in note for note in report.notes)
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_turning_off_where_ch2_cannot_be_selected(make_rig, mode):
    # P8. R36(b): the toggle goes through CH3, never combined; R36(d), R37: a
    # channel whose selection fails in the check is judged by the master alone (the
    # brief's step 4), and the report is kept.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    rig.sim.panel_combine(mode)
    for turn_off in (
        lambda: rig.call("output_off", {}),
        lambda: rig.run(
            rig.driver.make_safe,
            authority=SAFE,
            priority=Priority.SAFE,
            label="bench_safe",
        ),
    ):
        panel_on(rig.sim, "CH1")
        mark = len(rig.sim.received)
        report = await turn_off()
        sent = rig.sent_since(mark)
        assert "OUTPUT OFF" in sent
        assert [wire for wire in sent if wire.startswith("MEASURE:VOLTAGE?")] == [
            "MEASURE:VOLTAGE? ALL",
        ]
        assert [wire for wire in sent if wire.startswith("MEASURE:CURRENT?")] == [
            "MEASURE:CURRENT? CH1",
            "MEASURE:CURRENT? CH3",
        ]
        assert rig.sim.master is False
        assert report.outputs == ALL_OFF
        assert "selection" in report.details["CH2"]
        assert "master" in report.details["CH2"]
        assert rig.state.off_verified is True
        assert rig.state.snapshot["channels"]["CH2"]["amps"] is None
        assert rig.sim.clear_log == [] and not rig.sim.stalled
        assert rig.busy() == []


async def test_local_series_read_cannot_confirm_a_member_cap(make_rig, unit_config):
    unit = unit_config()
    unit.limits["V1+V2"] = {"volts": 45, "amps": 1.5}
    rig = make_rig(unit=unit)
    rig.worker.mark_taken_back(rig.clock.wall())
    rig.sim.panel_combine("SERIES")
    rig.sim.panel_select("CH1")
    rig.sim.panel_set("CH1", amps=1.2)
    rig.sim.panel_set_vlimit("CH1", 4, True)
    # Inspect local setup before startup's remote snapshot supersedes it.
    release = rig.hold_next("SYSTEM:REMOTE")
    rig.worker.initialize()
    await wait_until(lambda: rig.sim.received[-1:] == ["SYSTEM:REMOTE"])
    assert rig.state.snapshot["combine"] == "SERIES"
    assert any("The target for CH1 is 12 V" in n for n in rig.state.notices)
    assert not any("CH1's setpoint" in n or "CH1 cap 4" in n for n in rig.state.notices)
    release.set()
    await rig.settle()

    status = await rig.call("status")
    for name in ("CH1", "V1+V2"):
        assert status.channels[name].cap == "found, not managed by Beamfind"
    rig.sim.panel_combine("NONE")
    rig.sim.panel_set_vlimit("CH1", 4, True)
    status = await rig.call("status")
    assert status.channels["CH1"].cap == "managed"
    assert not any("The target for CH1" in n for n in status.notices)


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
async def test_paired_status_uses_all_voltage_and_omits_ch2_current(make_rig, mode):
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_combine(mode)
    mark = len(rig.sim.received)
    status = await rig.call("status")
    sent = rig.sent_since(mark)
    assert status.combine == mode and status.master is False
    assert [wire for wire in sent if wire.startswith("MEASURE:VOLTAGE?")] == [
        "MEASURE:VOLTAGE? ALL",
    ]
    assert [wire for wire in sent if wire.startswith("MEASURE:CURRENT?")] == [
        "MEASURE:CURRENT? CH1",
        "MEASURE:CURRENT? CH3",
    ]
    assert all(channel.volts == 0 for channel in status.channels.values())
    assert status.channels["CH1"].amps == status.channels["CH3"].amps == 0
    assert status.channels["CH2"].amps is None
    assert rig.sim.clear_log == [] and not rig.sim.stalled


@pytest.mark.parametrize("left", [0, 0.75])
async def test_bench_safe_where_ch2_cannot_be_selected(make_rig, left):
    # R37: in a combined mode, where the 2230 may refuse SELECT CH2, bench_safe
    # verifies CH2 off by the master, and lifts the quarantine, whatever voltage
    # is left on the combined output.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    rig.sim.panel_combine("SERIES")
    rig.sim.leave_voltage("CH1", left)
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    mark = len(rig.sim.received)
    report = await rig.bench_safe()
    sent = rig.sent_since(mark)
    assert "OUTPUT OFF" in sent
    assert "MEASURE:VOLTAGE? ALL" in sent
    assert "MEASURE:VOLTAGE? CH2" not in sent
    # Nothing was written for CH2 itself: only its (refused) selection.
    for message, selected in selection_at_each(sent, "CH1"):
        if is_write(message) and not message.startswith("INSTRUMENT:SELECT"):
            assert selected != "CH2", message
    assert rig.sim.master is False
    assert report.outputs == ALL_OFF
    assert "selection" in report.details["CH2"]
    assert rig.state.off_verified and rig.state.health is Health.OK
    said = [note[:19] for note in report.notes if "is still on" in note]
    assert said == (["CH1 is off, but 0.7", "CH2 is off, but 0.7"] if left else [])
    assert rig.busy() == []


async def test_a_channel_list_turn_off_goes_on_past_a_failed_selection(make_rig):
    # R36(d): the other channels are still turned off, and the report is kept.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2", "CH3")
    rig.sim.panel_select("CH2")
    rig.sim.ignore_next("INSTRUMENT:SELECT CH1")  # the turn-off's, after the toggle
    report = await rig.call("output_off", {"channels": ["CH1", "CH2"]})
    assert (
        report.outputs == {"CH1": "unknown", "CH2": "off", "CH3": "on"} | PAIR_UNKNOWN
    )
    assert rig.sim.live() == {"CH1", "CH3"}
    assert "supply_output_off() with no channels" in report.details["CH1"]
    assert any("CH1" in note and "bench_safe" in note for note in report.notes)
    assert rig.busy() == ["CH1 unknown", "CH3 on", *PAIR_REASONS]
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH2")


async def test_a_channel_not_turned_off_is_off_when_the_master_is(make_rig):
    # R37: a channel whose turn-off selection failed is still off when the master
    # reads 0; nothing is written for it.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_enable("CH1", True)  # enabled, master off: not live
    rig.sim.panel_enable("CH3", True)  # or the master's OFF is all that goes out
    rig.sim.panel_select("CH2")  # so the toggle (CH2, CH3, CH2) never selects CH1
    mark = len(rig.sim.received)
    rig.sim.ignore_next("INSTRUMENT:SELECT CH1")  # the turn-off's, after the toggle
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert report.outputs == ALL_OFF
    assert "wasn't turned off" in report.details["CH1"]
    sent = rig.sent_since(mark)
    assert "CHANNEL:OUTPUT OFF" not in sent
    assert "OUTPUT:ENABLE 0" not in sent
    assert rig.sim.channels["CH1"].enabled is True
    assert rig.state.off_verified is True


async def test_a_channel_not_turned_off_is_unknown_while_the_master_is_on(make_rig):
    # R37: with the master on, a channel whose turn-off selection failed is unknown,
    # even though the check then read it off by state.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH2")  # the master on; CH1 disabled
    rig.sim.panel_select("CH2")  # so the toggle (CH2, CH3, CH2) never selects CH1
    mark = len(rig.sim.received)
    rig.sim.ignore_next("INSTRUMENT:SELECT CH1")  # the turn-off's, after the toggle
    report = await rig.call("output_off", {"channels": ["CH1"]})
    assert (
        report.outputs == {"CH1": "unknown", "CH2": "on", "CH3": "off"} | PAIR_UNKNOWN
    )
    assert "OUTPUT:ENABLE? 0" in report.details["CH1"]
    assert "supply_output_off() with no channels" in report.details["CH1"]
    assert "CHANNEL:OUTPUT OFF" not in rig.sent_since(mark)


async def test_write_refusals_say_bench_safe_still_turns_off(make_rig):
    # R36: every refusal that blocks a write says bench_safe still turns the
    # outputs off.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    for arguments in (
        {"channels": {"CH1": {"volts": 5.0}}},  # live
        {"channels": {"CH2": {"enabled": True}}},  # master on
        {"channels": {"CH2": {"volts": 7.0}}},  # above the limit
    ):
        with pytest.raises(ToolError) as refused:
            await rig.call("configure", arguments)
        assert "bench_safe still turns the outputs off" in str(refused.value)
    rig.sim.ignore_next("INSTRUMENT:SELECT ")
    with pytest.raises(ToolError, match="selection") as refused:
        await rig.call("configure", {"channels": {"CH2": {"volts": 2.0}}})
    assert "bench_safe still turns the outputs off" in str(refused.value)


async def test_configure_rereads_the_master_before_enabling(make_rig):
    # Minor 3: a front-panel master-on between configure's read and its enable
    # would energize without the commit, so the master is read again just before.
    rig = make_rig()
    await rig.initialize()
    release = rig.hold_next("VOLTAGE 3")
    task = asyncio.create_task(
        rig.call("configure", {"channels": {"CH2": {"volts": 3.0, "enabled": True}}})
    )
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE 3"])
    rig.sim.panel_press_output()
    release.set()
    with pytest.raises(ToolError, match="master") as refused:
        await task
    assert "bench_safe still turns the outputs off" in str(refused.value)
    assert "OUTPUT:ENABLE 1" not in rig.sim.received
    assert rig.sim.channels["CH2"].enabled is False
    assert rig.sim.live() == set()
    assert rig.busy() == ["CH2 unknown", *PAIR_REASONS]  # written, not read back
    assert rig.sim.remote is False


OVERFLOWED = '120, "Parameter overflowed"'


@pytest.mark.parametrize("route", ["configure", "command_set"])
async def test_a_setpoint_refused_with_120_is_reported_as_a_refusal(make_rig, route):
    # The 2230 refuses a setpoint above an active cap with 120, a positive code
    # (bench 2026-12-15), where the simulator used to guess -222. Each route checks
    # the cap first, so the panel turns on a tighter cap between that check and the
    # write. The generic error drain reports the refusal, the setpoint reads back
    # unchanged, and nothing quarantines the unit or treats the write as ambiguous.
    rig = make_rig()
    await rig.initialize()
    release = rig.hold_next("VOLTAGE 3")
    if route == "configure":
        call = rig.call("configure", {"channels": {"CH2": {"volts": 3.0}}})
    else:
        app = SimpleNamespace(
            config=SimpleNamespace(units={"supply": rig.unit}),
            workers=rig.app.workers,
            catalogs={"supply": rig.catalog},
            drivers={"supply": rig.driver},
        )
        rig.sim.panel_select("CH2")
        call = _command_set(
            CallContext(None, app, READER, _no_progress),
            CommandArgs(instrument="supply", command="VOLTage 3"),
        )
    task = asyncio.create_task(call)
    await wait_until(lambda: rig.sim.received[-1:] == ["VOLTAGE 3"])
    rig.sim.panel_set_vlimit("CH2", 2, True)
    release.set()
    result = await task
    assert rig.sim.channels["CH2"].volts == 1.0
    if route == "configure":
        assert result.after["CH2"].volts_set == 1.0
        assert "CH2's volts read back 1.0, not 3.0" in result.notes
        refusals = [n for n in result.notes if OVERFLOWED in n]
    else:
        assert result.errors == [OVERFLOWED]
        assert result.after["channels"]["CH2"]["volts_set"] == 1.0
        refusals = result.errors
    assert refusals, result
    assert rig.state.snapshot["channels"]["CH2"]["volts_set"] == 1.0
    assert rig.state.health is Health.OK
    assert rig.sim.errors == []  # drained, not left for the next call
    assert rig.sim.remote is False
    status = await rig.call("status")
    assert status.channels["CH2"].volts_set == 1.0


async def test_condition_notices_are_withdrawn_when_they_clear(make_rig):
    # Minor 5: a notice about a condition goes when the condition clears; the
    # records of changes stand.
    rig = make_rig()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_set_vlimit("CH2", 4, True)
    rig.sim.errors = ['-200, "Execution error"']
    await rig.initialize()
    live = "CH1 is on: its cap isn't installed until it's off"
    kept = "CH2 cap 4.0 V on the 2230 is tighter than the bench file's 6.0 V; kept"
    queue = 'on connecting, the 2230\'s error queue held: -200, "Execution error"'
    assert {live, kept, queue} <= set(rig.state.notices)
    await rig.call("status")  # finds the error queue empty
    assert queue not in rig.state.notices
    rig.sim.panel_set_vlimit("CH2", 6, True)  # no longer tighter
    await rig.call("status")
    assert kept not in rig.state.notices
    await rig.call("output_off", {})
    assert live not in rig.state.notices  # off, but its cap still isn't installed
    assert any(n.endswith(". The target for CH1 is 12 V") for n in rig.state.notices)
    await replug(rig)
    assert live not in rig.state.notices
    assert "CH1 cap 30.1 V (off) → 12.0 V (on)" in rig.state.notices
    assert power_on_notices(rig.state.notices) == []  # ruling R45


async def test_a_deadline_overrun_still_returns_to_local(make_rig):
    # Minor 7. Ruling R27: end_write runs inside ctx.cleanup(), so a sequence held
    # past its deadline still restores the selection and returns to local.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    release = rig.hold_next("OUTPUT:ENABLE 0")
    task = asyncio.create_task(rig.call("output_off", {"channels": ["CH2"]}))
    await wait_until(lambda: rig.sim.received[-1:] == ["OUTPUT:ENABLE 0"])
    mark = len(rig.sim.received)
    rig.clock.now += k2230.SEQUENCE_S + 1
    release.set()
    with pytest.raises(DeadlineExceeded):
        await task
    sent = rig.sent_since(mark)
    assert "OUTPUT?" not in sent  # the deadline had passed: nothing more but clean-up
    assert sent[-1] == "SYSTEM:ERROR?" and "SYSTEM:LOCAL" in sent
    assert (rig.sim.remote, rig.sim.selected) == (False, "CH1")
    assert rig.state.health is Health.OK


# Recovery (brief: recover; R67 permits a clear with an output on in independent
# mode, on any unit identified on this connection).


@layouts
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("path", ["named", "whole", "safe"])
@pytest.mark.parametrize("queued", [True, False])
async def test_recovery(make_rig, unit_config, layout, mode, path, queued):
    # Lose a status reply in NONE, then change mode during recovery's identity
    # check. A malformed mode reply hides why CH2 cannot be selected.
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    sim = rig.sim
    panel_on(sim, *layout.channels)
    generation = rig.state.generation
    sim.ignore_next("OUTPUT?")
    gate = rig.hold_next("*IDN?")
    first = asyncio.create_task(rig.call("status"))
    await wait_until(lambda: sim.received[-1] == "*IDN?")
    sim.press_menu()
    sim.panel_combine(mode)
    sim.garble_next("INSTRUMENT:COMBINE?")
    mark = len(sim.received)

    async def stop():
        if path == "safe":
            return await bench_safe_item(rig)
        return await rig.call(
            "output_off", {"channels": ["CH2"]} if path == "named" else {}
        )

    if queued:
        second = asyncio.create_task(stop())
        await wait_until(lambda: rig.state.queued == 1)
    gate.set()
    with pytest.raises(AmbiguousIO) as raised:
        await first
    if not queued:
        assert rig.state.health is Health.OK
        assert sim.live() == set(layout.channels)
        channels = rig.state.snapshot["channels"]
        assert channels["CH2"]["live"] == "unknown"
        assert channels["CH2"]["enabled"] is None
        assert all(
            channels[ch]["live"] == "on" for ch in layout.channels if ch != "CH2"
        )
    report = await second if queued else await stop()
    assert "recover returned ok" in raised.value.fault.tried
    assert any("CH2 remains unknown" in note for note in raised.value.__notes__)
    wire = rig.sent_since(mark)
    assert wire.index("INSTRUMENT:COMBINE?") < wire.index("INSTRUMENT:SELECT CH2")
    assert "*IDN?" not in wire and sim.clears == 1
    assert rig.state.generation == generation and rig.state.health is Health.OK
    assert wire.count("OUTPUT OFF") == 1 and "OUTPUT ON" not in wire
    assert not sim.live() and rig.state.off_verified
    assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")


@pytest.mark.parametrize("fault", ["mode", "selection", "lost selection reply"])
async def test_recovery_still_requires_selection_evidence(make_rig, fault):
    rig = make_rig()
    await rig.initialize()
    sim = rig.sim
    panel_on(sim, "CH2")
    sim.ignore_next("OUTPUT?")
    gate = rig.hold_next("*IDN?")
    first = asyncio.create_task(rig.call("status"))
    await wait_until(lambda: sim.received[-1] == "*IDN?")
    if fault != "selection":
        sim.garble_next("INSTRUMENT:COMBINE?")
    if fault == "selection":
        sim.ignore_next("INSTRUMENT:SELECT CH2")
    if fault == "lost selection reply":
        select = rig.hold_next("INSTRUMENT:SELECT CH2")
    gate.set()
    if fault == "lost selection reply":
        await wait_until(lambda: sim.received[-1] == "INSTRUMENT:SELECT CH2")
        sim.ignore_next("INSTRUMENT:SELECT?")
        select.set()
    with pytest.raises(AmbiguousIO):
        await first
    if fault == "mode":
        assert rig.state.health is Health.OK
        assert rig.state.snapshot["channels"]["CH2"]["live"] == "on"
    else:
        assert rig.state.health is Health.WEDGED
        assert rig.state.snapshot["channels"]["CH2"]["live"] == "unknown"
        if fault == "lost selection reply":
            assert sim.received[-1] == "INSTRUMENT:SELECT?"


async def test_recover_live_in_independent_mode(make_rig):
    # R67: the clear preserves CH1 and recovers the connection. The failed call
    # itself still raises and is never replayed. On the bench-checked model and
    # firmware the note gives what the bench showed, naming no firmware.
    rig = make_rig()
    await rig.initialize()
    assert rig.state.identity.bench_checked
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO) as raised:
        await rig.call("status")
    assert rig.state.health is Health.OK
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]
    assert rig.state.snapshot["master"] is True
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "on"
    assert rig.sim.live() == {"CH1"} and rig.sim.remote is False
    note = next(n for n in raised.value.__notes__ if "USBTMC clear" in n)
    assert "outputs possibly on" in note and "independent mode" in note
    assert "1.15-1.03" not in note and "firmware 1." not in note
    assert "a clear leaves live outputs unchanged" in note and "R67" not in note
    assert "hasn't been checked" not in note


UNCHECKED = [
    ("2220-30-1", "1.01-1.20"),
    ("2230G-30-1", "1.16-1.04"),
    ("2230-30-1", "1.16-1.03"),  # the bench-checked model on other firmware
]


@pytest.mark.parametrize(
    ("model", "firmware"), UNCHECKED, ids=["2220", "2230G", "2230 other firmware"]
)
async def test_recover_clears_an_unchecked_model_and_firmware(
    make_rig, unit_config, model, firmware
):
    """R67's clear needs the unit identified on this connection, on any row of the
    table and any firmware it accepts: with CH1 live, independent mode proven in
    the failing framing and a reply lost, recovery clears and reads the outputs
    back unchanged. Its note names no firmware, and since no bench has shown what a
    clear does to live outputs on this model and firmware, it says so, and that
    what is reported after it is what was read."""
    layout = k2230.LAYOUT_2220 if model.startswith("2220") else k2230.LAYOUT_2230
    rig = make_rig(unit=unit_for(unit_config, layout), model=model, firmware=firmware)
    await rig.initialize()
    row = Keithley2230.row_for("Keithley instruments", model)
    assert rig.state.identity == Identity(row, "1234567", firmware)
    assert not rig.state.identity.bench_checked
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO) as raised:
        await rig.call("status")
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]
    assert rig.state.health is Health.OK
    assert rig.sim.live() == {"CH1"} and rig.sim.remote is False
    assert rig.state.snapshot["master"] is True
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "on"
    assert not any("stopped answering" in n for n in rig.state.notices)
    # The connection's untested notice names the firmware; recovery's note doesn't.
    note = next(n for n in raised.value.__notes__ if "USBTMC clear" in n)
    assert "outputs possibly on" in note and "independent mode" in note
    assert firmware not in note and "1.15-1.03" not in note
    assert "hasn't been checked on this model and firmware" in note
    assert "what was read" in note
    assert "leaves live outputs unchanged" not in note


@pytest.mark.parametrize("lost_at", ["SYSTEM:ERROR?", "INSTRUMENT:SELECT?"])
async def test_recover_refuses_earlier_combine_after_a_local_mode_gap(
    make_rig, lost_at
):
    rig = make_rig()
    await rig.initialize()
    assert (await rig.call("status")).combine == "NONE"
    assert not rig.sim.remote
    rig.sim.panel_combine("SERIES")
    panel_on(rig.sim, "CH1")
    mark = len(rig.sim.received)
    rig.sim.ignore_next(lost_at)
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.live() == {"CH1"}
    assert rig.sent_since(mark)[-1] == lost_at
    # Ruling R72 (Task 31): the framing reads the mode between SYSTEM:REMOTE and the
    # remote proof. A reply lost in the drain comes before any read in this framing,
    # so only the earlier NONE could have allowed a clear; one lost at the selection
    # comes after this framing read SERIES, which refuses the clear too.
    combine_read = "INSTRUMENT:COMBINE?" in rig.sent_since(mark)
    assert combine_read is (lost_at == "INSTRUMENT:SELECT?")


# Each of these calls ends its framing with SYSTEM:LOCAL, after which the panel is
# the user's, so the evidence its framing read for recover's clear ends there (R71;
# final review F5): the R67 combine evidence, after a read and after a turn-off that
# leaves a channel live (R72 m1), and the off evidence, after a turn-off that reads
# every output off (F5). The call, its arguments, and whether another channel (the
# layout's OTHER) is live before it.
AT_LOCAL = {
    "status": ("status", {}, False),
    "output_off CH1, another live": ("output_off", {"channels": ["CH1"]}, True),
    "output_off, all read off": ("output_off", {}, True),
    "bench_safe, all read off": ("bench_safe", None, True),
}


@pytest.mark.parametrize("call", AT_LOCAL)
@layouts
async def test_recover_refuses_evidence_from_before_local_in_same_item(
    make_rig, monkeypatch, unit_config, layout, call
):
    """At the call's SYSTEM:LOCAL the user selects SERIES and turns CH1 on at the
    panel, and the worker's SYSTEM:ERROR? after it is lost: recover quarantines, and
    never clears with CH1 live. On each layout (mutant L's groups)."""
    tool, args, another = AT_LOCAL[call]
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    if another:
        panel_on(rig.sim, OTHER[layout.name])
    original_handle = rig.sim.handle
    changed_mode = False

    def handle(message: bytes) -> None:
        nonlocal changed_mode
        original_handle(message)
        if message == b"SYSTEM:LOCAL\n" and not changed_mode:
            changed_mode = True
            assert not rig.sim.remote
            rig.sim.panel_combine("SERIES")
            panel_on(rig.sim, "CH1")
            rig.sim.ignore_next("SYSTEM:ERROR?")

    monkeypatch.setattr(rig.sim, "handle", handle)
    mark = len(rig.sim.received)
    # The worker reports the lost error read separately from the completed call. What
    # a stop read off isn't off any more.
    if tool == "bench_safe":
        unknown = dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "unknown")
        assert (await bench_safe_item(rig)).outputs == unknown
    else:
        result = await rig.call(tool, args)
        if tool == "status":
            assert result.combine == "NONE"
        else:
            assert result.outputs["CH1"] == "unknown"
    assert changed_mode and rig.sim.combine == "SERIES"
    assert "CH1" in rig.sim.live()
    assert rig.sim.clear_log == []
    assert rig.state.health is Health.QUARANTINED
    assert rig.sent_since(mark)[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]


@pytest.mark.parametrize("call", ["status", "output_off"])
@layouts
async def test_recover_evidence_ends_before_system_local_is_sent(
    make_rig, monkeypatch, unit_config, layout, call
):
    """R72 m2 and final review F5: the evidence is dropped before SYSTEM:LOCAL is
    sent, not after. Here LOCAL reaches the 2230, the user selects SERIES and turns
    CH1 on at the panel, and then the write fails (EIO): ambiguous I/O. The framing
    read NONE (status) or every output off (output_off) before it, but the panel has
    been the user's since: recover quarantines, and never clears with CH1 live. On
    each layout (mutant L's groups)."""
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    write = SimKernelPort.write
    failed: list[bytes] = []

    def write_then_fail(port, data: bytes) -> int:
        written = write(port, data)
        if data == b"SYSTEM:LOCAL\n" and not failed:
            failed.append(data)
            rig.sim.panel_combine("SERIES")
            panel_on(rig.sim, "CH1")
            raise OSError(errno.EIO, "Input/output error")
        return written

    monkeypatch.setattr(SimKernelPort, "write", write_then_fail)
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await (rig.stop_once() if call == "output_off" else rig.call(call))
    assert failed and rig.sim.combine == "SERIES"
    assert "CH1" in rig.sim.live()
    assert rig.sim.clear_log == []
    assert rig.state.health is Health.QUARANTINED
    assert rig.sent_since(mark)[-1] == "SYSTEM:LOCAL"


async def test_begin_write_discards_combine_already_read_in_same_item(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")

    def sequence(ctx):
        # The bench answers this query in local. Its result is outside the
        # impending framing even though both operations share the same context.
        assert not rig.sim.remote
        assert ctx.query("instrument.combine") == "NONE"
        rig.sim.panel_combine("SERIES")
        rig.sim.ignore_next("SYSTEM:ERROR?")
        with rig.driver.write_sequence(ctx, turning_off=True):
            pytest.fail("the framing prelude should have stopped the sequence")

    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.run(sequence, writes=False)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.live() == {"CH1"}
    assert rig.sent_since(mark) == [
        "INSTRUMENT:COMBINE?",
        "SYSTEM:REMOTE",
        "SYSTEM:ERROR?",
    ]


async def test_recover_unframed_read_cannot_use_earlier_combine(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT?")
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.run(lambda ctx: ctx.query("output.state"), writes=False)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sent_since(mark) == ["OUTPUT?"]


@layouts
async def test_recover_without_identity_on_this_connection_quarantines(
    make_rig, unit_config, layout
):
    """command_query's own sequence for a direct *IDN?: its framing reads
    independent mode, proven in remote, with no sign of local mode, and then the
    *IDN? reply is lost. That *IDN? withdrew the identity accepted earlier on this
    connection, so recovery may not clear with CH1 live: it quarantines, sending
    nothing, and reports every output unknown. On each layout (mutant K's
    groups)."""
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    generation = rig.state.generation
    sequence = _query_sequence(
        rig.driver, rig.unit.name, parse(rig.catalog, "*IDN?"), "*IDN?"
    )
    rig.sim.ignore_next("*IDN?")
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO, match=r"\*IDN\?"):
        await rig.run(sequence, writes=False, label="command_query")
    assert rig.sim.clear_log == []
    sent = rig.sent_since(mark)
    assert sent[-1] == "*IDN?" and sent.count("*IDN?") == 1
    # The framing read NONE in remote and proved it, and its selections confirmed,
    # before the lost reply: only the identity refuses the clear.
    assert sent[:5] == [
        "SYSTEM:REMOTE",
        "SYSTEM:ERROR?",
        "INSTRUMENT:COMBINE?",
        "*CLS",
        "SYSTEM:ERROR?",
    ]
    assert rig.state.generation == generation
    assert rig.state.identity is None
    assert rig.state.health is Health.QUARANTINED
    assert rig.state.snapshot["master"] is None
    assert {ch["live"] for ch in rig.state.snapshot["channels"].values()} == {"unknown"}
    notice = next(n for n in rig.state.notices if "stopped answering" in n)
    assert notice.startswith("the supply stopped answering (since ")
    assert "during command_query" in notice
    assert rig.sim.live() == {"CH1"}


REFUSED_IDENTITY = ["garbled", "wrong serial", "no firmware", "other layout"]


@pytest.mark.parametrize("refused", REFUSED_IDENTITY)
@layouts
async def test_recover_after_a_refused_identity_quarantines(
    make_rig, unit_config, layout, refused
):
    """A direct *IDN? in a framing that read independent mode, proven in remote,
    whose reply the table refuses (unreadable, another serial, a firmware field
    that doesn't read as one, a model of the other layout): the worker withdraws
    the identity, the query's error is the refusal, and when a later reply is lost
    recovery quarantines without a clear, CH1 live."""
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    generation = rig.state.generation
    parsed = parse(rig.catalog, "*IDN?")
    other_model = "2230-30-1" if layout is k2230.LAYOUT_2220 else "2220-30-1"

    def sequence(ctx):
        with rig.driver.write_sequence(ctx, turning_off=True):
            if refused == "garbled":
                rig.sim.garble_next("*IDN?")
            elif refused == "wrong serial":
                rig.sim.serial = "7654321"
            elif refused == "no firmware":
                rig.sim.firmware = ""
            else:
                rig.sim.model = other_model
            # A refused reply is the query's error; the sequence reads on.
            with pytest.raises(ToolError, match=r"command: \*IDN\?"):
                ctx.direct(parsed)
            assert ctx.unit.identity is None
            rig.sim.ignore_next("*IDN?")  # all that may go out now
            ctx.query("common.idn")

    with pytest.raises(AmbiguousIO, match="IDN"):
        await rig.run(sequence, writes=False)
    assert rig.sim.clear_log == []
    assert rig.state.generation == generation
    assert rig.state.identity is None
    assert rig.state.health is Health.QUARANTINED
    assert {ch["live"] for ch in rig.state.snapshot["channels"].values()} == {"unknown"}
    assert any("stopped answering" in n for n in rig.state.notices)
    assert rig.sim.live() == {"CH1"}
    assert rig.sim.received[-1] == "*IDN?"


async def test_recover_live_disconnect_after_clear_is_absent(make_rig, monkeypatch):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    clear = rig.sim.clear

    def clear_then_disconnect():
        clear()
        rig.sim.gone = True

    monkeypatch.setattr(rig.sim, "clear", clear_then_disconnect)
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO) as raised:
        await rig.call("status")
    assert rig.state.health is Health.ABSENT
    assert not rig.state.connected
    assert rig.state.snapshot is None
    assert rig.sim.clear_log[-1][1] == {"CH1"}
    assert "recovery found the device gone" in "\n".join(raised.value.__notes__)


async def test_recover_live_withdraws_quarantine_notice(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    notice = next(n for n in rig.state.notices if "stopped answering" in n)

    # bench_safe's first clear does not switch the output off. It then reads NONE,
    # loses the first state reply and recovers with an output still on.
    rig.sim.ignore_next("OUTPUT OFF")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.bench_safe()
    assert rig.state.health is Health.OK
    assert notice not in rig.state.notices
    assert [live for _, live in rig.sim.clear_log] == [{"CH1"}, {"CH1"}]
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "on"
    assert not rig.state.off_verified


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL", "TRACK"])
async def test_recover_refuses_live_clear_in_combined_mode(make_rig, mode):
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_combine(mode)
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.received[-1] == "OUTPUT?"


async def test_identify_writes_nothing_before_its_identity_is_confirmed(
    make_rig, monkeypatch
):
    # The worker's own identify: an accepted *IDN? doesn't open the write gate until
    # identify's return has been checked against it.
    rig = make_rig()
    refused = []

    def identify(ctx):
        accepted = rig.driver.check_identity(ctx.query("common.idn"))
        try:
            ctx.send("system.remote")
        except Refused as e:
            refused.append(e)
        return replace(accepted, firmware="9.99-9.99")  # not what the reply read

    monkeypatch.setattr(rig.driver, "identify", identify)
    mark = len(rig.sim.received)
    with pytest.raises(Refused, match="identity wasn't confirmed"):
        await rig.call("status")
    assert len(refused) == 1
    assert rig.sent_since(mark) == ["*IDN?"]
    assert rig.sim.remote is False
    assert rig.state.identity is None


async def test_identity_strips_a_space_before_the_line_end(make_rig):
    # The transport takes only the LF off a line reply, so the driver gets the
    # space (the audit log records the reply as it got it); each field is stripped.
    rig = make_rig(firmware="1.15-1.03 ")
    await rig.initialize()
    replies = [
        record["reply"]
        for record in rig.journal.recent_audit(10_000)
        if record.get("command") == "*IDN?"
    ]
    assert replies and all(reply.endswith(", 1.15-1.03 ") for reply in replies)
    row = Keithley2230.row_for("Keithley instruments", "2230-30-1")
    assert rig.state.health is Health.OK
    assert rig.state.identity == Identity(row, "1234567", "1.15-1.03")
    assert rig.state.identity.bench_checked


async def test_recover_refuses_without_combine_read_on_this_connection(
    make_rig, monkeypatch
):
    rig = make_rig()
    await rig.initialize()  # there is a NONE reading for generation 1
    panel_on(rig.sim, "CH1")
    rig.sim.gone = True  # keep the reopen from reaching on_connect
    with pytest.raises(DeviceGone):
        await rig.call("status")
    rig.sim.gone = False
    monkeypatch.setattr(rig.driver, "on_connect", lambda ctx: None)
    rig.sim.ignore_next("OUTPUT?")
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.run(lambda ctx: ctx.query("output.state"), writes=False)
    assert rig.state.generation == 2
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sent_since(mark) == ["*IDN?", "OUTPUT?"]


async def test_recover_refuses_live_clear_when_current_identity_is_unknown(make_rig):
    rig = make_rig()
    await rig.initialize()  # identified on generation 1
    panel_on(rig.sim, "CH1")
    rig.sim.gone = True  # leave the next connection's identity unread
    with pytest.raises(DeviceGone):
        await rig.call("status")
    rig.sim.gone = False
    mark = len(rig.sim.received)
    rig.sim.ignore_next("*IDN?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.generation == 2
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sent_since(mark) == ["*IDN?"]


async def test_recover_refuses_live_clear_after_a_newer_direct_combine_read(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_combine("SERIES")
    parsed = parse(rig.catalog, "INSTRUMENT:COMBINE?")

    def sequence(ctx):
        assert ctx.direct(parsed).strip() == "Series"
        rig.sim.ignore_next("OUTPUT?")
        ctx.query("output.state")

    with pytest.raises(AmbiguousIO):
        await rig.run(sequence, writes=False)
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clear_log == []
    assert rig.sim.received[-1] == "OUTPUT?"


async def test_recover_live_is_wedged_if_identification_after_clear_fails(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("OUTPUT?")
    rig.sim.ignore_next("*IDN?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.WEDGED
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]
    assert rig.sim.received[-2:] == ["OUTPUT?", "*IDN?"]
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "unknown"
    assert rig.sim.live() == {"CH1"}


async def test_recover_quarantines_in_combined_mode_without_off_proof(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_combine("SERIES")
    rig.sim.ignore_next("OUTPUT?")  # wedges output_off's check before OUTPUT? is read
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clears == 0
    notice = next(n for n in rig.state.notices if "stopped answering" in n)
    assert notice.startswith("the 2230 stopped answering (since ")
    assert "during supply_output_off) while an output was on or unknown." in notice
    assert (
        "An automatic clear needs this supply identified on this connection and"
        " independent mode read in the failing sequence." in notice
    )
    assert "firmware" not in notice and "1.15-1.03" not in notice
    assert "R67" not in notice
    assert notice.endswith("bench_safe can clear it and turn the outputs off")
    assert rig.busy() == [
        "CH1 unknown",
        "CH2 unknown",
        "CH3 unknown",
        *PAIR_REASONS,
        "health quarantined",
    ]


async def test_stale_off_from_an_earlier_sequence_not_trusted(make_rig):
    rig = make_rig()
    await rig.initialize()
    report = await rig.call("output_off", {})
    assert report.outputs == ALL_OFF
    panel_on(rig.sim, "CH1")
    rig.sim.panel_combine("SERIES")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.clears == 0


def lose_the_restore_reply(rig: Rig, monkeypatch, then=None) -> None:
    """Once: lose the reply to end_write's selection restore after the off
    check and its mode query, then run ``then``. The reply is lost in remote,
    before SYSTEM:LOCAL, while the framing's off reading still stands (F5). The
    panel's selection must be one other than CH3, the off check's last."""
    handle = rig.sim.handle
    done = False

    def lose(message: bytes) -> None:
        nonlocal done
        handle(message)
        if message == b"MEASURE:CURRENT? CH3\n" and not done:
            done = True
            rig.sim.ignore_next("INSTRUMENT:SELECT?")
            if then is not None:
                then()

    monkeypatch.setattr(rig.sim, "handle", lose)


async def test_recover_clears_when_off_was_verified(make_rig, monkeypatch):
    """The verified-off licence: every output read off in this framing, and a reply
    lost before it returns to local. (After SYSTEM:LOCAL the reading licenses no
    clear: final review F5.)"""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.panel_select("CH2")
    rig.sim.leave_voltage("CH3", 3.7)  # the switches alone license it
    lose_the_restore_reply(rig, monkeypatch)
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert (
        "SYSTEM:LOCAL"
        not in rig.sent_since(mark)[: rig.sent_since(mark).index("*IDN?")]
    )
    assert rig.sim.clears == 1
    assert rig.sim.clear_log[0][1] == frozenset()  # nothing was live at the clear
    assert rig.state.health is Health.OK
    assert rig.sim.remote is False
    assert rig.sim.selected == "CH2"
    assert rig.busy() == []
    # It keeps working.
    assert (await rig.call("status")).master is False


def lose_a_reply_after_the_off_check(
    rig: Rig, monkeypatch, *, menu_before: str | None = None, then=None
) -> list[str]:
    """Once the turn-off's off check has returned, run ``then`` and lose the first
    selection restore or error drain reply before SYSTEM:LOCAL. The intervening
    mode query is only for a note and catches its own failures. With ``menu_before``,
    the user presses Menu just before the check sends INSTRUMENT:SELECT
    ``menu_before``. Returns the lost query's text, once it is lost."""
    off_check = rig.driver._off_check
    checking, checked, lost = [False], [False], []

    def check(ctx, snap, not_turned_off):
        checking[0] = True
        result = off_check(ctx, snap, not_turned_off)
        checking[0], checked[0] = False, True
        if then is not None:
            then()
        return result

    handle = rig.sim.handle

    def lose(message: bytes) -> None:
        text = message.decode("latin-1").removesuffix("\n")
        if checking[0] and menu_before and text == f"INSTRUMENT:SELECT {menu_before}":
            rig.sim.press_menu()
        if checked[0] and not lost and text in ("INSTRUMENT:SELECT?", "SYSTEM:ERROR?"):
            lost.append(text)
            rig.sim.ignore_next(text)
        handle(message)

    monkeypatch.setattr(rig.driver, "_off_check", check)
    monkeypatch.setattr(rig.sim, "handle", lose)
    return lost


@pytest.mark.parametrize("relit", [False, True], ids=["nothing relit", "holder relit"])
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL", "NONE, Menu in the check"])
@pytest.mark.parametrize(
    ("layout", "after_a_hold"),
    [(k2230.LAYOUT_2230, False), (k2230.LAYOUT_2230, True), (k2230.LAYOUT_2220, True)],
    ids=["2230", "2230 after a hold", "2220 after a hold"],
)
async def test_an_off_check_across_a_sign_of_local_mode_licenses_no_clear(
    make_rig, monkeypatch, unit_config, layout, after_a_hold, mode, relit
):
    """Recovery's off licence never rests on a reading from before a sign of local
    mode (R73). In series or parallel the off check's own CH2 selection is ignored,
    a sign; in independent mode here the user presses Menu just before the check
    selects the last channel. Every output still reads off, by its states or by the
    master and its voltage, but the panel may have been the user's since the first
    reading: the check grants no licence. So when a reply is lost after it and
    before SYSTEM:LOCAL, recovery quarantines and sends no clear, and none either
    when the user pressed Menu and relit the holder at the panel after the
    measurements, which a clear on the stale reading would have found live."""
    rig = make_rig(**rig_options(unit_config, layout))
    await rig.initialize()
    if after_a_hold:
        # A session's write left it in remote, and the hold has ended: the turn-off
        # hands back with the takeover check after the mode reread.
        # (On a 2220 in series or parallel, CH1 is the one channel to
        # select, so there is no selection to restore, and with no hold the
        # hand-back's first query comes after SYSTEM:LOCAL.)
        rig.hold = "held"
        await rig.call("configure", {"channels": {"CH1": {"volts": 1.0}}})
        rig.hold = "free"
    panel_on(rig.sim, "CH1")
    combine, _, menu = mode.partition(", ")
    rig.sim.panel_combine(combine)
    holder = OTHER[layout.name]

    def relight() -> None:
        if relit:
            rig.sim.press_menu()
            panel_on(rig.sim, holder)

    lost = lose_a_reply_after_the_off_check(
        rig,
        monkeypatch,
        menu_before=layout.channels[-1] if menu else None,
        then=relight,
    )
    mark = len(rig.sim.received)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.sim.clear_log == []
    sent = rig.sent_since(mark)
    assert lost and sent[-1] == lost[0] and "SYSTEM:LOCAL" not in sent
    assert rig.state.health is Health.QUARANTINED
    assert (holder in rig.sim.live()) is relit
    channels = rig.state.snapshot["channels"].values()
    assert {channel["live"] for channel in channels} == {"unknown"}


async def test_recover_failure_is_wedged(make_rig, monkeypatch):
    rig = make_rig()
    await rig.initialize()

    def lose_the_identity() -> None:
        rig.sim.ignore_next("*IDN?")  # recovery's identity check after its clear

    lose_the_restore_reply(rig, monkeypatch, then=lose_the_identity)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.sim.clears == 1
    assert rig.state.health is Health.WEDGED
    # The next call reopens it once (Task 12); the sim is still wedged on the
    # ignored *IDN?, so bench_safe clears it and turns everything off.
    report = await rig.bench_safe()
    assert report.outputs == ALL_OFF
    assert rig.state.health is Health.OK


async def test_recover_finding_the_master_on_is_wedged(make_rig, monkeypatch):
    # Brief: after the clear, OUTPUT? must read 0. Here the panel turns the output
    # on after the sequence verified it off, before the wedge.
    # (The sim keeps the Output key working in remote mode: the worst case.)
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_enable("CH1", True)
    lose_the_restore_reply(rig, monkeypatch, then=rig.sim.panel_press_output)
    with pytest.raises(AmbiguousIO):
        await rig.stop_once()
    assert rig.sim.clears == 1
    assert rig.state.health is Health.WEDGED
    assert rig.busy() == [
        "CH1 unknown",
        "CH2 unknown",
        "CH3 unknown",
        *PAIR_REASONS,
        "health wedged",
    ]


async def test_emergency_off_from_quarantine(make_rig):
    # Ledger ruling R1: bench_safe on a quarantined unit clears it, identifies it,
    # then turns the outputs off and verifies it; no on_connect and no replay.
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    assert rig.state.health is Health.QUARANTINED
    mark = len(rig.sim.received)
    report = await rig.bench_safe()
    assert report.outputs == ALL_OFF
    assert rig.sim.master is False
    assert rig.sim.clears == 1
    assert rig.sim.clear_log[0][1] == frozenset({"CH1"})  # bench_safe's exception
    sent = rig.sent_since(mark)
    assert sent[0] == "*IDN?"  # identity before any write
    assert sent[1] == "SYSTEM:REMOTE"
    assert "OUTPUT OFF" in sent
    assert not any(m.startswith("VOLTAGE:LIMIT ") for m in sent)  # no on_connect
    assert rig.state.health is Health.OK
    assert not any("stopped answering" in n for n in rig.state.notices)
    assert rig.busy() == []


async def test_emergency_off_checks_identity_before_any_write(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.garble_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("OUTPUT?")
    with pytest.raises(AmbiguousIO):
        await rig.call("status")
    rig.sim.serial = "7654321"
    mark = len(rig.sim.received)
    with pytest.raises(ToolError, match="7654321"):
        await rig.bench_safe()
    assert rig.sent_since(mark) == ["*IDN?"]
    assert rig.sim.master is True
    assert rig.state.health is Health.QUARANTINED


# bench_safe escalates within one call (ruling R76, D3, amending R1)

ESCALATED = "escalated once to its emergency route"


async def bench_safe_item(rig: Rig):
    """bench_safe's own item, as bench_tools submits it: make_safe on a healthy unit,
    emergency_off where the worker delegated identity."""
    return await rig.run(
        _safe_sequence(rig.driver),
        authority=SAFE,
        priority=Priority.SAFE,
        allow_unhealthy=True,
        label="bench_safe",
    )


@pytest.mark.parametrize(
    "lost",
    ["SYSTEM:ERROR?", "INSTRUMENT:COMBINE?", "INSTRUMENT:SELECT?"],
    ids=["the drain", "the mode read", "the selection just before the off"],
)
async def test_bench_safe_escalates_after_a_lost_reply_before_the_off(make_rig, lost):
    """F2: one lost reply on bench_safe's healthy route, before its OUTPUT OFF. The
    same call escalates once to the emergency route (clear, identify, OUTPUT OFF,
    verify), so the first stop still turns the output off, and says so."""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next(lost)
    mark = len(rig.sim.received)
    report = await bench_safe_item(rig)
    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set() and rig.sim.master is False
    sent = rig.sent_since(mark)
    assert sent.count("OUTPUT OFF") == 1
    assert sent.index(lost) < sent.index("*IDN?") < sent.index("OUTPUT OFF")
    # One clear, bench_safe's own, with CH1 live (Global Constraints' exception).
    assert [live for _, live in rig.sim.clear_log] == [frozenset({"CH1"})]
    assert any(ESCALATED in note for note in report.notes), report.notes
    assert rig.state.health is Health.OK
    assert (rig.sim.remote, rig.state.remote) == (False, "local")


@pytest.mark.parametrize("lost", ["OUTPUT?", "MEASURE:VOLTAGE? CH2"])
async def test_bench_safe_escalates_after_a_lost_reply_during_the_verify(
    make_rig, lost
):
    """F2: the reply lost after OUTPUT OFF, while verifying: the emergency route
    turns the master off again and verifies it."""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1", "CH2")
    rig.sim.ignore_next(lost)
    mark = len(rig.sim.received)
    report = await bench_safe_item(rig)
    assert report.outputs == ALL_OFF
    assert rig.sim.live() == set()
    sent = rig.sent_since(mark)
    assert sent.index("OUTPUT OFF") < sent.index(lost) < sent.index("*IDN?")
    assert sent.count("OUTPUT OFF") == 2
    assert rig.sim.clears == 1
    assert any(ESCALATED in note for note in report.notes), report.notes
    assert rig.state.health is Health.OK


async def test_a_failing_emergency_route_ends_bounded_and_reported(make_rig):
    """F2: the escalation itself loses a reply (the identity check after its clear).
    It doesn't escalate again: one clear, one *IDN?, then the ordinary recovery,
    which has no evidence to clear on, so the unit is quarantined with CH1 reported
    unknown, within the item's deadline (SAFE_S), and the escalation is named."""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    rig.sim.ignore_next("INSTRUMENT:COMBINE?")
    rig.sim.ignore_next("*IDN?")
    mark, started = len(rig.sim.received), rig.clock.now
    with pytest.raises(AmbiguousIO, match=r"\*IDN\?") as caught:
        await bench_safe_item(rig)
    assert rig.clock.now - started <= SAFE_S
    notes = "\n".join(getattr(caught.value, "__notes__", []))
    assert ESCALATED in notes
    sent = rig.sent_since(mark)
    assert sent.count("*IDN?") == 1
    assert "OUTPUT OFF" not in sent
    assert rig.sim.clears == 1
    assert rig.sim.live() == {"CH1"}
    assert rig.state.health is Health.QUARANTINED
    assert rig.busy() == [
        "CH1 unknown",
        "CH2 unknown",
        "CH3 unknown",
        *PAIR_REASONS,
        "health quarantined",
    ]
    # A second bench_safe, on the quarantined unit, is the emergency route itself.
    report = await bench_safe_item(rig)
    assert report.outputs == ALL_OFF
    assert rig.state.health is Health.OK


async def test_a_failed_emergency_clear_leaves_no_mode_evidence(make_rig, monkeypatch):
    """bench_safe's healthy route reads independent mode, proven in remote, then
    loses the reply to its selection, and escalates; the emergency route's clear
    fails, and the ordinary recovery decides on the same item. The mode reading
    belongs to the framing before the emergency route, which drops it on entry:
    recovery quarantines with CH1 live, with no clear of its own."""
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")
    clear = SimKernelPort.clear
    failed: list[int] = []

    def fail_first_clear(port) -> None:
        if not failed:
            failed.append(len(rig.sim.received))
            raise OSError(errno.EPIPE, "Broken pipe")
        clear(port)

    monkeypatch.setattr(SimKernelPort, "clear", fail_first_clear)
    rig.sim.ignore_next("INSTRUMENT:SELECT?")
    mark = len(rig.sim.received)
    with pytest.raises(Exception, match="USBTMC clear failed") as caught:
        await bench_safe_item(rig)
    assert failed, "the emergency route never tried its clear"
    assert rig.sim.clear_log == []
    sent = rig.sent_since(mark)
    assert sent.index("INSTRUMENT:COMBINE?") < sent.index("INSTRUMENT:SELECT?")
    assert sent[-1] == "INSTRUMENT:SELECT?" and "OUTPUT OFF" not in sent
    assert ESCALATED in "\n".join(getattr(caught.value, "__notes__", []))
    assert rig.state.health is Health.QUARANTINED
    assert rig.sim.live() == {"CH1"}


# Error collection (brief: collect_errors)


async def test_collect_errors_drains_to_32(make_rig):
    rig = make_rig()
    await rig.initialize()
    queued = [f'{-100 - i}, "error {i}"' for i in range(40)]
    rig.sim.errors = list(queued)  # more than the 2230 keeps, to see the cap
    found = await rig.run(rig.driver.collect_errors, writes=False)
    assert found[:32] == queued[:32]
    assert len(found) == 33
    assert "32" in found[32] and "error queue" in found[32]


async def test_collect_errors_stops_at_no_error(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.sim.errors = ['-200, "Execution error"']
    mark = len(rig.sim.received)
    found = await rig.run(rig.driver.collect_errors, writes=False)
    assert found == ['-200, "Execution error"']
    assert rig.sent_since(mark)[:2] == ["SYSTEM:ERROR?", "SYSTEM:ERROR?"]


# Direct commands' checks (brief: live_predicates and check_limits; Task 20 uses them)


async def test_live_predicates(make_rig):
    rig = make_rig()
    await rig.initialize()
    panel_on(rig.sim, "CH1")

    def predicates(text: str):
        def fn(ctx):
            with rig.driver.write_sequence(ctx):
                return rig.driver.live_predicates(ctx, parse(rig.catalog, text))

        return rig.run(fn)

    # The last snapshot read CH1 off, and CH1 is still the selected channel.
    assert rig.state.snapshot["channels"]["CH1"]["live"] == "off"
    assert await predicates("APPLY CH1,5,0.1") == {"named_channel_live": True}
    assert await predicates("VOLTAGE 5") == {"selected_channel_live": True}
    rig.sim.panel_select("CH2")
    assert await predicates("CURRENT 0.05") == {"selected_channel_live": False}
    assert await predicates("APPLY CH1,5,0.1") == {"named_channel_live": True}
    assert await predicates("APPLY CH3,0,0.1") == {"named_channel_live": False}
    assert rig.sim.selected == "CH2"
    mark = len(rig.sim.received)
    assert await predicates("DISPLAY:TEXT:CLEAR") == {}
    assert "OUTPUT?" not in rig.sent_since(mark)  # nothing to establish
    rig.sim.garble_next("CHANNEL:OUTPUT?")
    assert await predicates("VOLTAGE 5") == {}  # unreadable: left out, so refused


async def test_check_limits(make_rig):
    rig = make_rig()
    rig.sim.panel_set_vlimit("CH2", 4, True)  # tighter than the bench file's 6 V
    await rig.initialize()

    def check(text: str):
        def fn(ctx):
            with rig.driver.write_sequence(ctx):
                rig.driver.check_limits(ctx, parse(rig.catalog, text))

        return rig.run(fn)

    await check("VOLTAGE 12")  # CH1 selected: its limit is 12 V
    await check("CURRENT 1")
    with pytest.raises(ToolError, match=r"CH1.*12\.001"):
        await check("VOLTAGE 12.001")
    with pytest.raises(ToolError, match="CH1"):
        await check("VOLTAGE 12.0004")  # what is sent is checked, as is what it holds
    with pytest.raises(ToolError, match="CH1"):
        await check("CURRENT 1.001")
    rig.sim.panel_select("CH2")
    with pytest.raises(ToolError, match=r"CH2.*cap.*4\.0"):
        await check("VOLTAGE 5")
    await check("APPLY CH1,12,1")
    with pytest.raises(ToolError, match="CH3"):
        await check("APPLY CH3,0.001,0.1")  # CH3's limit is 0 V
    with pytest.raises(ToolError, match=r"CH2.*cap.*4\.0"):
        await check("APPLY CH2,4.5,0.05")
    assert rig.sim.selected == "CH2"
    await check("DISPLAY:TEXT:CLEAR")  # nothing bears on safety


async def test_no_tool_sends_pon(make_rig):
    # Ruling R26: no OUTPUT:PON form is ever sent; it wedges the supply.
    rig = make_rig()
    await rig.initialize()
    await rig.call("status")
    await rig.call("configure", {"channels": {"CH2": {"volts": 2.0, "enabled": True}}})
    await rig.call("output_off", {"channels": ["CH2"]})
    await rig.call("output_off", {})
    assert rig.sim.pon_received == []
    assert not any("PON" in m for m in rig.sim.received)


async def test_no_tool_here_energizes(make_rig):
    # Design 7.1: these tools never energize: no server write turns the master or a
    # channel on, and CHANNEL:OUTPUT is only ever sent OFF.
    rig = make_rig()
    await rig.initialize()
    rig.sim.panel_set("CH1", volts=5)
    await rig.call("configure", {"channels": {"CH2": {"enabled": True, "volts": 3.0}}})
    await rig.call("configure", {"channels": {"CH3": {"enabled": True}}})
    panel_on(rig.sim, "CH1")
    await rig.call("status")
    await rig.call("output_off", {"channels": ["CH2", "CH3"]})
    await rig.call("configure", {"channels": {"CH1": {"enabled": False}}})
    await rig.call("output_off", {})
    rig.sim.tick()
    turned_on = [
        t
        for t in rig.sim.transitions
        if t.origin == "server" and t.field in ("master", "live") and t.new
    ]
    assert turned_on == []
    assert "CHANNEL:OUTPUT ON" not in rig.sim.received
    assert "OUTPUT ON" not in rig.sim.received


def test_module_constants_match_the_class():
    # The channels are each unit's layout, not module constants (design §7).
    assert not hasattr(k2230, "CHANNELS") and not hasattr(k2230, "MODEL_MAX")
    assert not hasattr(k2230, "TOGGLE_VIA")
    assert k2230.SEQUENCE_S >= 10  # MEASURE takes 0.66 s a query (bench)


@layouts
async def test_a_direct_limit_check_confirms_only_a_fresh_active_cap(
    make_rig, unit_config, layout
):
    rig = make_rig(**opt_in_cap_options(unit_config, layout))
    await rig.initialize()
    name = OTHER[layout.name]
    target = f". The target for {name} is 3.6 V"

    def check(ctx):
        with rig.driver.write_sequence(ctx):
            rig.driver.check_limits(ctx, parse(rig.catalog, f"APPLY {name},3,0.1"))

    rig.sim.panel_set_vlimit(name, 2, False)
    await rig.run(check)
    assert sum(line.endswith(target) for line in rig.state.notices) == 1
    rig.sim.panel_set_vlimit(name, 2, True)
    with pytest.raises(ToolError, match=rf"{name}.*cap.*2\.0"):
        await rig.run(check)
    assert not any(line.endswith(target) for line in rig.state.notices)
