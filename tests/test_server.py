"""The registry, the App and the MCP server (Task 18).

The server runs as Claude Code meets it, through the SDK's in-memory ``Client`` in
both protocol eras: ``legacy`` (the initialize handshake) and ``2026-07-28`` (each
request on its own). The App runs in simulate mode, one Sim2230 per unit.

Most tests fake time (Global Constraints, simulated time): one ``FakeClock`` drives
the App's workers, drivers, transports and simulated ports, and the sims passed in
are built on it, so a status call's MEASURE delay costs no real time. The tests
that are about real time build their own App.

``current_session`` stands in for the connection layer (Task 21): the ``session``
fixture sets it, and ``running`` opens the session's connection with the lease
manager after ``app.start()``, as Task 21 does before any call (ruling R42).
"""

import asyncio
import base64
import contextvars
import dataclasses
import json
import logging
import math
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import jsonschema
import pytest
from conftest import (
    LIMITS_2220,
    WIRING_2220,
    FakeClock,
    every_family,
    make_unit_config,
    set_up,
    timed,
)
from mcp import Client, MCPError
from mcp_types import ImageContent, TextContent
from meter.conformance import meter_unit
from pydantic import BaseModel, ConfigDict, model_validator
from scope.conformance import scope_unit

from beamfind import __version__, command_tools, daemon
from beamfind.app import App, SessionInfo
from beamfind.catalog.scpi import parse
from beamfind.config import BenchConfig, ChannelLimit, ConfigError, load_bench
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    ModelRow,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
    tool,
)
from beamfind.instruments.fluke45 import Fluke45Family
from beamfind.instruments.keithley2230 import (
    OUTPUT_RECALL_NOTE,
    ConfigureResult,
    Keithley2230,
)
from beamfind.instruments.loader import DROP_IN_PREFIX, load_drivers
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.journal import Journal, public_id
from beamfind.leases import LeaseHeld
from beamfind.registry import Registry
from beamfind.server import (
    INSTRUCTIONS,
    INSTRUCTIONS_LIMIT,
    INSTRUCTIONS_NEUTRAL_LIMIT,
    INSTRUCTIONS_PARAGRAPH_LIMIT,
    SETUP_GUIDE,
    build_server,
    current_session,
    instructions_for,
)
from beamfind.service_timer import TIMER_AUTHORITY
from beamfind.sim.keithley2230 import SAVE_DELAY_S, Sim2230
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded, DeviceGone
from beamfind.transports.discovery import DiscoveryError
from beamfind.transports.open import Usbtmc
from beamfind.workers import (
    Authority,
    Cancelled,
    Health,
    InstrumentWorker,
    Refused,
    UnitState,
    UnitUnavailable,
)

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
# The behavioural tests' bench file: the example's supply, a cap asked for on each
# channel.
FIXTURE = ROOT / "tests" / "fixtures" / "bench.toml"
UNMARKED = ROOT / "deploy" / "unmarked-tools.txt"
MODES = ["legacy", "2026-07-28"]
WAIT_S = 10.0  # real seconds a test waits for a worker
DRAIN_S = 10.0
REQUIRES = "anthropic/requiresUserInteraction"
ALWAYS = "anthropic/alwaysLoad"
INTERNAL = "internal error (see the service log)"
IDENTIFY_PORT = {
    "note": "",
    "sends": "",
    "cable": {
        "name": "FTDI FT232R USB UART",
        "vid": "0403",
        "pid": "6001",
        "usb_serial": None,
        "usb_path": "1-1",
        "devnum": 2,
    },
    "flow_control": "none",
    "stop_bits": 1,
    "parity": "none",
    "data_bits": 8,
    "baud": 9600,
    "driver": "dmm4020",
    "port": "/dev/ttyUSB0",
}
RESTARTING = "Beamfind is restarting; call again in a few seconds"


# Helpers


def example(state_dir: Path) -> BenchConfig:
    """The tests' bench file (``FIXTURE``), its state directory ``state_dir``."""
    return load_bench(FIXTURE).model_copy(update={"state_dir": state_dir})


def new_session(label: str = "session A") -> SessionInfo:
    return SessionInfo(
        token=str(uuid.uuid4()),
        label=label,
        connection_id=uuid.uuid4().hex,
        peer_uid=None,
    )


def text(result) -> str:
    return "\n".join(block.text for block in result.content)


async def wait_for(condition, timeout: float = WAIT_S) -> None:
    """Poll ``condition`` in real time until it holds; fail after ``timeout``."""
    with anyio.fail_after(timeout):
        while not condition():
            await anyio.sleep(0.005)


def idle(app: App) -> bool:
    return all(
        w.state.busy is None
        and w.state.queued == 0
        and w.state.health is not Health.INITIALIZING
        for w in app.workers.values()
    )


async def settle(app: App) -> None:
    """Wait until every worker has nothing queued or running: start-up included.
    Under a fake clock, stop() waits in fake time, so tests settle before stopping."""
    await wait_for(lambda: idle(app))


async def open_connection(app: App, info: SessionInfo) -> None:
    await anyio.to_thread.run_sync(
        app.leases.connection_opened, info.token, info.connection_id
    )


@asynccontextmanager
async def running(app: App, *sessions: SessionInfo, confirms: bool = True):
    """Start the App and open each session's connection, as Task 21 does before any
    call (ruling R42); at the end let the workers finish, close the connections and
    stop it. ``confirms`` is whether that reads every timed output off."""
    await app.start()
    try:
        for info in sessions:
            await open_connection(app, info)
        yield app
    finally:
        with anyio.move_on_after(WAIT_S):
            await settle(app)
        for info in sessions:
            await anyio.to_thread.run_sync(
                app.leases.connection_closed, info.token, info.connection_id
            )
        stopped = await app.stop(DRAIN_S)
    assert stopped is confirms


@asynccontextmanager
async def connected(app: App, mode: str, info: SessionInfo):
    """A client whose connection is ``info``'s session. In the legacy era the server
    runs in tasks started as the client connects; in-process 2026-07-28 runs each
    request in the calling task, so ``call_as`` sets the session there too."""
    reset = current_session.set(info)
    try:
        async with Client(build_server(app), mode=mode) as client:
            yield client
    finally:
        current_session.reset(reset)


async def call_as(info, client, name, arguments, results, key) -> None:
    current_session.set(info)  # this task's own copy of the context
    results[key] = await client.call_tool(name, arguments)


def sim_on(clock: FakeClock, **options) -> Sim2230:
    """The example supply's simulator, with the bench's 10 Ω load on CH1, on ``clock``."""
    return set_up(Sim2230(loads={"CH1": 10.0}, clock=clock.monotonic, **options))


def simulated(config: BenchConfig, clock: FakeClock, boot=None) -> App:
    """The supply-only bench on ``clock``, its only clock unless ``boot`` is given."""
    return App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=boot or clock.monotonic,
        sleep=clock.sleep,
    )


# Fixtures


@pytest.fixture
def example_config(tmp_path) -> BenchConfig:
    return example(tmp_path)


@pytest.fixture
async def session():
    info = new_session()
    reset = current_session.set(info)
    try:
        yield info
    finally:
        current_session.reset(reset)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def app(example_config, session, clock):
    """The tests' supply-only bench (``example``), simulated on a fake clock,
    started, with ``session``'s connection open."""
    built = simulated(example_config, clock)
    async with running(built, session):
        await settle(built)
        yield built


# Tools for the tests, registered before start


class NoArgs(ToolInput):
    pass


class RaiseArgs(ToolInput):
    kind: str


class Reached(ToolResult):
    reached: bool = True


def builtin(name: str, handler, input_model=NoArgs, output_model=Reached) -> ToolSpec:
    return ToolSpec(
        name=name,
        title=name,
        description=f"{name}, for the tests.",
        input_model=input_model,
        output_model=output_model,
        effect=Effect.PASSIVE,
        read_only=True,
        always_load=False,
        handler=handler,
        unit=None,
        targets=lambda args: [],
    )


def with_notes(error: BaseException, *notes: str) -> BaseException:
    for note in notes:
        error.add_note(note)
    return error


# What each kind of failure raises, and text its result must carry.
REPORTED = {
    "tool_error": (
        lambda: ToolError(
            "CH1 is live", unit="supply", next_step="call supply_output_off first"
        ),
        [
            "CH1 is live",
            "instrument: supply",
            "next step: call supply_output_off first",
        ],
    ),
    "lease_held": (
        lambda: LeaseHeld("supply", "session B", "abc123abc123", "a sweep", None),
        ["supply is held by session B (abc123abc123) until its call ends"],
    ),
    "unit_unavailable": (
        lambda: UnitUnavailable("supply is absent since start-up", UnitState("supply")),
        ["supply is absent since start-up"],
    ),
    "refused": (
        lambda: Refused("a stop ran after this call was made"),
        ["a stop ran after this call was made"],
    ),
    "cancelled": (lambda: Cancelled(), ["before the point of no return"]),
    "ambiguous": (
        lambda: with_notes(
            AmbiguousIO("read", "MEASURE:VOLTAGE? ALL", "no reply"),
            "unit: supply",
            'SYSTEM:ERROR? read -100, "Command error"',
        ),
        ["ambiguous read of 'MEASURE:VOLTAGE? ALL'", "unit: supply", "-100"],
    ),
    "gone": (
        lambda: with_notes(
            DeviceGone("the device went away"),
            "couldn't journal the outcome (unknown) of operation 1: disk full",
        ),
        ["the device went away", "couldn't journal the outcome"],
    ),
    "discovery": (
        lambda: with_notes(
            DiscoveryError("no USB device 05e6:2230 with serial 1234567"),
            "next step: check its USB cable",
        ),
        ["no USB device 05e6:2230", "next step: check its USB cable"],
    ),
    "deadline": (
        lambda: DeadlineExceeded("the deadline passed while reading"),
        ["the deadline passed while reading"],
    ),
}

# Failures nobody planned for: their text never reaches the client.
UNEXPECTED = {
    "runtime": lambda: RuntimeError("secret-internal-text"),
    "value": lambda: ValueError("secret-internal-text"),
    "type": lambda: TypeError("secret-internal-text"),
    "key": lambda: KeyError("secret-internal-text"),
    "noted": lambda: with_notes(RuntimeError("secret-internal-text"), "secret-note"),
}


def raising(kind: str) -> BaseException:
    if kind in REPORTED:
        return REPORTED[kind][0]()
    return UNEXPECTED[kind]()


class ExplodingInput(ToolInput):
    """An input model whose own validator fails unexpectedly: not a ValidationError."""

    x: int = 0

    @model_validator(mode="after")
    def _explode(self) -> ExplodingInput:
        raise KeyError("secret-internal-text")


class Seen(ToolResult):
    route: str
    session_id: str
    label: str
    token_matches: bool


async def probe(call: CallContext, args: NoArgs) -> Seen:
    return Seen(
        route=call.authority.route,
        session_id=call.session.public_id,
        label=call.authority.label,
        token_matches=call.authority.session == call.session.token,
    )


@pytest.fixture
async def raising_app(example_config, session, clock):
    """The fake-clock App with ``bench_raise``, which raises what its ``kind`` names;
    ``bench_reserve_as``, which reserves the supply for a session the lease manager
    doesn't know; and ``bench_probe`` (PASSIVE) and ``bench_zap`` (ENERGIZE, so
    marked), which report the call's session and route."""

    async def raise_handler(call: CallContext, args: RaiseArgs) -> Reached:
        raise raising(args.kind)

    async def reserve_unknown(call: CallContext, args: NoArgs) -> Reached:
        await call.app.lease_call(
            call.app.leases.reserve, ["supply"], "never-connected", "x", 10.0, "p"
        )
        return Reached()

    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    built.registry.add(builtin("bench_raise", raise_handler, RaiseArgs))
    built.registry.add(builtin("bench_reserve_as", reserve_unknown))
    built.registry.add(builtin("bench_probe", probe, output_model=Seen))
    built.registry.add(builtin("bench_explode", probe, ExplodingInput, Seen))
    built.registry.add(
        dataclasses.replace(
            builtin("bench_raise_write", raise_handler, RaiseArgs),
            effect=Effect.CONFIGURE,
            read_only=False,
            # Only configured units are named, each once: never argument text.
            targets=lambda args: ["supply", "psb", "supply", "x\nsecret_status"],
        )
    )
    built.registry.add(
        dataclasses.replace(
            builtin("bench_raise_configure", raise_handler, RaiseArgs),
            effect=Effect.CONFIGURE,
            read_only=False,
        )
    )
    built.registry.add(
        dataclasses.replace(
            builtin("bench_raise_marked", raise_handler, RaiseArgs),
            effect=Effect.ENERGIZE,
            read_only=False,
        )
    )
    built.registry.add(
        dataclasses.replace(
            builtin("bench_zap", probe, output_model=Seen),
            effect=Effect.ENERGIZE,
            read_only=False,
        )
    )
    async with running(built, session):
        await settle(built)
        yield built


# The tool list


async def _listed_by_effect(app: App, mode: str) -> dict:
    """The app's tools as the server lists them, each checked against its spec:
    requiresUserInteraction on exactly the ENERGIZE and DESTRUCTIVE tools;
    readOnlyHint true on exactly the PASSIVE ones; no destructiveHint or
    idempotentHint; alwaysLoad only on bench_status and command_search; the schemas
    and description its spec gives."""
    async with Client(server=build_server(app), mode=mode) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    specs = {spec.name: spec for spec in app.registry.specs()}
    assert tools.keys() == specs.keys()
    for name, listed in tools.items():
        spec = specs[name]
        meta = listed.meta or {}
        assert (meta.get(REQUIRES) is True) is (spec.effect in MARKED_EFFECTS), name
        assert REQUIRES not in meta or meta[REQUIRES] is True, name
        assert listed.annotations.read_only_hint is (spec.effect is Effect.PASSIVE)
        assert listed.annotations.destructive_hint is None
        assert listed.annotations.idempotent_hint is None
        assert listed.annotations.title == spec.title
        assert (ALWAYS in meta) is (name in {"bench_status", "command_search"}), name
        assert listed.input_schema == spec.input_model.model_json_schema()
        assert listed.output_schema == spec.output_model.model_json_schema()
        assert listed.input_schema["type"] == listed.output_schema["type"] == "object"
        assert listed.description == spec.description
    return tools


@pytest.mark.parametrize("mode", MODES)
async def test_every_tool_is_marked_and_hinted_by_its_effect(
    mode, app, session, tmp_path
):
    """Global Constraints: requiresUserInteraction on exactly the ENERGIZE and
    DESTRUCTIVE tools; readOnlyHint true on exactly the PASSIVE ones; no
    destructiveHint or idempotentHint; alwaysLoad only on bench_status (and
    command_search). Every shipped driver's tools too: a meter lists three
    tools, none of them marked."""
    tools = await _listed_by_effect(app, mode)
    meter = App(
        BenchConfig(units={"meter": meter_unit(Fluke45Family)}, state_dir=tmp_path)
    )
    on_meter = await _listed_by_effect(meter, mode)
    assert {n for n in on_meter if n.startswith("meter_")} == {
        "meter_configure",
        "meter_measure",
        "meter_read",
        "meter_status",
    }
    assert {n for n, t in on_meter.items() if (t.meta or {}).get(REQUIRES)} == {
        "bench_arm",
        "bench_file_edit",
        "bench_identify_network",
        "bench_identify_port",
        "bench_reclaim",
        "command_live",
    }
    assert {n for n, t in tools.items() if (t.meta or {}).get(REQUIRES)} == {
        "bench_arm",
        "bench_file_edit",
        "bench_identify_network",
        "bench_identify_port",
        "bench_reclaim",
        "command_live",
        "supply_limits_raise",
        "supply_output_on",
        "supply_set_live",
        "supply_setup_save",
    }
    bench = load_bench(ROOT / "deploy" / "bench.example.toml")
    generator = App(
        BenchConfig(units={"afg": bench.units["afg"]}, state_dir=tmp_path / "afg")
    )
    on_generator = await _listed_by_effect(generator, mode)
    mixed = App(bench.model_copy(update={"state_dir": tmp_path / "mixed"}))
    async with Client(server=build_server(mixed), mode=mode) as client:
        all_tools = {t.name: t for t in (await client.list_tools()).tools}
    for name, listed in on_generator.items():
        if name.startswith("afg_"):
            assert all_tools[name] == listed
    assert {n for n, t in all_tools.items() if (t.meta or {}).get(REQUIRES)} == {
        n for n, t in tools.items() if (t.meta or {}).get(REQUIRES)
    } | {
        "afg_arb_save",
        "afg_limits_raise",
        "afg_output_on",
        "afg_set_live",
        "load_input_on",
        "load_limits_raise",
    }
    assert tools["bench_status"].meta == {ALWAYS: True}
    assert tools["command_search"].meta == {ALWAYS: True}


class Unwritten(Driver):
    """A driver class with no paragraph of its own (``Driver``'s default)."""


def test_neutral_instructions_within_budget():
    """The instrument-neutral text keeps to its budget of 1,575 characters, which
    leaves room beside it for four families' paragraphs at their full length, or for
    the five the package ships, which are shorter."""
    assert INSTRUCTIONS_NEUTRAL_LIMIT == 1575
    assert len(INSTRUCTIONS) <= INSTRUCTIONS_NEUTRAL_LIMIT


def _driver_classes(base: type[Driver] = Driver) -> set[type[Driver]]:
    """Every Driver subclass defined so far, at any depth."""
    found = set()
    for sub in base.__subclasses__():
        found.add(sub)
        found |= _driver_classes(sub)
    return found


def test_every_driver_paragraph_within_budget():
    """Task 13b: each family's paragraph is at most 600 characters, stripped as
    instructions_for joins it: every driver the loader knows (the package's and
    its entry points'), and every class a test module defines with a paragraph of
    its own, so a family added later is held to it without changing this test. A
    drop-in file's driver is the user's, which check_instructions reports at App
    build (test_a_drop_in_paragraph_over_its_budget_is_a_notice), and refuses on a
    bench past the cut (test_a_bench_whose_instructions_would_be_cut_fails_the_app)."""
    assert INSTRUCTIONS_PARAGRAPH_LIMIT == 600
    loaded = set(load_drivers(None).values())
    assert Keithley2230 in loaded
    defined = {
        driver
        for driver in _driver_classes()
        if isinstance(driver.__dict__.get("instructions_paragraph"), str)
        and not driver.__module__.startswith(DROP_IN_PREFIX)
    }
    over = {
        driver.__qualname__: len(driver.instructions_paragraph.strip())
        for driver in loaded | defined
        if len(driver.instructions_paragraph.strip()) > INSTRUCTIONS_PARAGRAPH_LIMIT
    }
    assert over == {}


def test_four_full_length_paragraphs_fit():
    """The neutral text and four families' paragraphs, each at the full 600
    characters and each different, joined as the server joins them, stay under
    Claude Code's cut; so does the budget itself, with the neutral text at its full
    1,575. A fifth at full length wouldn't fit. The package ships six families,
    whose own paragraphs together do
    (test_instructions_join_driver_paragraphs_under_budget)."""
    families = [
        type(
            f"Family{n}",
            (Driver,),
            {"instructions_paragraph": str(n) * INSTRUCTIONS_PARAGRAPH_LIMIT},
        )
        for n in range(4)
    ]
    joined = instructions_for(families)
    assert len(joined) == len(INSTRUCTIONS) + 4 * (1 + INSTRUCTIONS_PARAGRAPH_LIMIT + 1)
    assert len(joined) < INSTRUCTIONS_LIMIT
    worst = INSTRUCTIONS_NEUTRAL_LIMIT + 4 * (1 + INSTRUCTIONS_PARAGRAPH_LIMIT + 1)
    assert worst < INSTRUCTIONS_LIMIT


async def test_supply_detail_moved_to_tools(app):
    """Task 13b: what the supply's paragraph no longer says lives where Claude reads
    it when it acts, with the same meaning.

    - The turn-on flow, in the descriptions of supply_preview_output_on and
      supply_output_on: preview first, then output_on with its will_go_live as
      channels, its expect and its timer_s; every wanted channel in one call, from
      every output off; the channels the user didn't mention told, and changed only
      if they ask.
    - The direct-command notes: the general ones in the supply catalog's notes,
      which command_search gives, in its text too, with any hit from it (direct
      commands, queries too, go out in remote mode and hand the panel back as it
      was, with its selection; VOLTage and CURRent act on the panel's selected
      channel and APPLy names one, Task 13b's fix round 3; each clears the status
      registers and error queue (*CLS), so errors already queued are reported as
      found before the call); the rest in its refusals (INSTrument:SELect is
      refused since the selection is put back, which says the channel facts too;
      a setting for a live channel is refused, naming the unit's set_live; every
      ENERGIZE form is internal or refused, the outputs' naming the unit's tools).
    """
    paragraph = Keithley2230.instructions_paragraph
    preview = " ".join(app.registry.get("supply_preview_output_on").description.split())
    on = " ".join(app.registry.get("supply_output_on").description.split())
    for flat in (preview, on):
        for words in (
            "timer_s",
            "every enabled channel",
            "in one call",
            "every output off",
            "only if they ask",
        ):
            assert words in flat, (words, flat)
    # The mapping itself: the preview's will_go_live is output_on's channels, and
    # expect is the setpoints the supply holds now.
    assert "Call preview_output_on first" in on
    assert (
        "will_go_live as channels, its expect, its timer_s and its approval_notes as"
        in on
    )
    assert (
        "channels and expect must name every enabled channel, with the setpoints the"
        " supply holds now"
    ) in on
    assert (
        "Then call output_on with channels = will_go_live, this expect and timer_s"
        in preview
    )
    assert (
        "will_go_live is each enabled channel, and expect gives the setpoints each of"
        " them holds"
    ) in preview
    # The paragraph keeps only what Claude needs before choosing a tool.
    assert "will_go_live" not in paragraph and "enabled: false" not in paragraph
    for gone in ("*CLS", "VOLTage", "APPLy", "INSTrument:SELect", "ENERGIZE"):
        assert gone not in paragraph, gone

    catalog = app.catalogs["supply"]
    for words in (
        "Direct commands, queries too, go out in remote mode",
        "the panel is handed back as it was, selection included",
        "VOLTage and CURRent act on its selected channel; APPLy names one",
        "Each clears the status registers and error queue (*CLS)",
        "errors already queued are reported as found before the call",
    ):
        assert words in catalog.notes, (words, catalog.notes)
    entries = {entry.id: entry for entry in catalog.entries}
    selection = entries["instrument.select"].set.internal
    for words in (
        "the server puts the panel's selection back after every sequence",
        "VOLTage and CURRent act on the panel's selected channel",
        "APPLy, through command_set, names its channel",
    ):
        assert words in selection, (words, selection)
    for entry_id in ("source.voltage", "source.current"):
        when = entries[entry_id].set.refuse_when["selected_channel_live"]
        assert "<unit>_set_live" in when, entry_id
    apply = entries["source.apply"].set.refuse_when["named_channel_live"]
    assert "<unit>_set_live" in apply
    for entry in catalog.entries:
        for form in (entry.set, entry.query):
            if form is not None and form.effect is Effect.ENERGIZE:
                assert form.internal or form.refused or entry.refused, entry.id
    for entry_id in ("output.state", "output.enable", "channel.output"):
        assert "<unit>_output_on" in entries[entry_id].set.internal, entry_id
    # And the tools show them: the search gives the notes, a refusal its reason,
    # each with the unit's own name.
    async with Client(server=build_server(app), mode="legacy") as c:
        found = await c.call_tool(
            "command_search", {"instrument": "supply", "query": "*IDN"}
        )
        assert found.structured_content["catalog_notes"] == catalog.notes
        # An ordinary ten-hit search, whose text is the compact form, still says
        # which channel VOLTage acts on, in its text.
        voltage = await c.call_tool(
            "command_search", {"instrument": "supply", "query": "voltage"}
        )
        assert '"args"' not in voltage.content[0].text  # the compact form
        assert "selected channel" in voltage.content[0].text
        for command, words in (
            ("INST:SEL CH2", "VOLTage and CURRent act on the panel's selected channel"),
            ("OUTP OFF", "use supply_output_on, supply_output_off or supply_configure"),
        ):
            result = await c.call_tool(
                "command_set", {"instrument": "supply", "command": command}
            )
            assert result.is_error
            assert words in result.content[0].text, result.content[0].text


def test_instructions_join_driver_paragraphs_under_budget(tmp_path):
    """Task 8: the server's instructions are the instrument-neutral INSTRUCTIONS,
    then each paragraph of the drivers the bench's units use, once each, after a
    blank line. With every driver the package ships joined in, they stay under
    Claude Code's cut at 4,096 characters (Design 7)."""
    family = re.compile(r"2220|2230|Keithley|supply", re.IGNORECASE)
    assert family.findall(INSTRUCTIONS) == []
    paragraph = Keithley2230.instructions_paragraph
    assert paragraph and family.search(paragraph)
    joined = instructions_for([Keithley2230])
    assert joined == f"{INSTRUCTIONS}\n{paragraph}"
    assert joined.endswith("\n") and not joined.endswith("\n\n")
    # A paragraph shared by two units, or empty, adds nothing more.
    assert instructions_for([Keithley2230, Unwritten, Keithley2230]) == joined
    assert instructions_for([Unwritten]) == instructions_for([]) == INSTRUCTIONS
    # The server's are its bench's: here two units on the one driver.
    config = BenchConfig(
        units={
            "psa": make_unit_config(name="psa"),
            "psb": make_unit_config(
                name="psb", usb_serial="7654321", instrument_serial="7654321"
            ),
        },
        state_dir=tmp_path,
    )
    assert build_server(App(config)).instructions == joined
    # Every driver the package ships, together, within the budget.
    every = load_drivers(None).values()
    assert Keithley2230 in every
    assert Fluke45Family in every
    meter = Fluke45Family.instructions_paragraph.strip()
    assert 0 < len(meter) <= INSTRUCTIONS_PARAGRAPH_LIMIT
    assert "bench_safe" in meter and "can open it" in meter
    assert instructions_for(every).count(meter) == 1
    assert TekAFGFamily in every
    generator = TekAFGFamily.instructions_paragraph.strip()
    assert 0 < len(generator) <= INSTRUCTIONS_PARAGRAPH_LIMIT
    assert "output_off" in generator
    assert "bench_safe lists Trigger Out in cannot_switch" in generator
    assert "still drive 3.5 V with CH1 off" in generator
    assert (
        "Live _configure changes and _trigger need this session's approved range"
        in generator
    )
    assert (
        "Empty _configure() restores the load and Vpp display without that range"
        in generator
    )
    for cue in ("preview_output_on", "approved range", "set_live", "timer", "link up"):
        assert cue in generator
    assert instructions_for(every).count(generator) == 1
    assert len(instructions_for(every)) < 4096


def test_instructions_route_limit_changes_through_the_tools():
    lines = INSTRUCTIONS.splitlines()
    start = next(i for i, line in enumerate(lines) if "bench_file_edit" in line)
    assert lines[start : start + 3] == [
        "- Change bench.toml only with bench_file_edit or limits tools.",
        "- Restart only with its restart or bench_restart. Report file errors.",
        "- With no instruments, offer /mcp__beamfind__setup.",
    ]


async def test_setup_prompt_is_listed(app, session):
    async with connected(app, "legacy", session) as client:
        prompts = (await client.list_prompts()).prompts
    [setup] = [prompt for prompt in prompts if prompt.name == "setup"]
    assert setup.title == "Set up the bench"
    assert setup.description and len(setup.description.splitlines()) == 1
    assert not setup.arguments


async def test_setup_prompt_text(app, session):
    async with connected(app, "legacy", session) as client:
        [message] = (await client.get_prompt("setup")).messages
        assert message.role == "user"
        assert isinstance(message.content, TextContent)
        guide = message.content.text
        assert "bench_file_edit" in guide
        assert "bench_restart" in guide
        assert "never treat the chat as approval" in guide.lower()
        for cue in (
            "tek_afg",
            "CH1 −1 V to +1 V at High Z",
            "TRIGGER_OUT",
            "proposed",
            "shown",
            "afg_limits_lower",
            "afg_limits_raise",
            "lingering",
        ):
            assert cue in guide
        with pytest.raises(MCPError, match="unknown prompt"):
            await client.get_prompt("missing")


def test_the_guide_and_instructions_name_only_real_tools_and_arguments(tmp_path):
    """On a bench with every kind of instrument: each snake_case word is a tool, a
    driver, a driver's wiring key, or a field or value of a tool's arguments or
    result."""
    config = every_family(tmp_path)
    specs = {spec.name: spec for spec in App(config).registry.specs()}
    drivers = load_drivers(None)
    known = {*specs, *drivers}
    known.update(*(driver.wiring_keys or () for driver in drivers.values()))

    def learn(schema: object) -> None:
        if isinstance(schema, dict):
            known.update(schema.get("properties", ()))
            known.update(v for v in schema.get("enum", ()) if isinstance(v, str))
            schema = list(schema.values())
        for part in schema if isinstance(schema, list) else ():
            learn(part)

    for spec in specs.values():
        learn(spec.input_model.model_json_schema())
        learn(spec.output_model.model_json_schema())
    for unit in config.units.values():
        known.update(*unit.limits.values())  # their schema doesn't name the fields
    blocks = re.findall(r"```json\n(.*?)```", SETUP_GUIDE, re.DOTALL)
    rules, *previews = map(json.loads, blocks)
    stops = ["bench_safe", "supply_output_off"]
    assert rules["permissions"]["allow"] == [f"mcp__beamfind__{s}" for s in stops]
    assert len(previews) == 2
    for preview in previews:
        specs["bench_file_read"].input_model.model_validate(preview)
    said = f"{SETUP_GUIDE}\n{INSTRUCTIONS}".replace("mcp__beamfind__", "")
    words = set(re.findall(r"(?<!\w)[a-z0-9]+(?:_[a-z0-9]+)+(?!\w)", said))
    assert {"bench_identify", "bench_identify_port", "bench_identify_network"} <= words
    assert "bench_arm" in words
    assert words <= known, sorted(words - known)


def test_example_checks_and_warns_about_unlimited_channel(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    example = ROOT / "deploy" / "bench.example.toml"
    assert daemon.main(["--check", "--config", str(example)]) == 0
    limits = load_bench(example).units["supply"].limits
    output = capsys.readouterr().out
    assert any(
        fields["volts"] == fields["amps"] == "none"
        and f"supply {channel} volts, amps" in output
        for channel, fields in limits.items()
    )
    assert any(fields.get("supply_volts_cap") is True for fields in limits.values())
    assert any(
        fields["volts"] != "none"
        and fields["amps"] != "none"
        and "supply_volts_cap" not in fields
        for fields in limits.values()
    )


async def test_tool_descriptions_name_the_family(app, session):
    async with connected(app, "legacy", session) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    single_model = re.compile(r"\b(?:the|a) (?:Keithley )?2230\b", re.IGNORECASE)
    assert not [
        name
        for name, tool in tools.items()
        if single_model.search(tool.description or "")
    ]
    assert "Keithley 2220/2230" in tools["supply_status"].description


def test_instructions_name_no_particular_machine():
    assert INSTRUCTIONS.startswith(
        "Beamfind drives the bench instruments on the lab machine."
    )


def test_instructions_cover_the_working_rules():
    """The working rules, in the neutral text or, for the supply's own, in its
    driver's paragraph (Task 8). The turn-on steps (expect, configure to disable a
    channel) are in the supply's tool descriptions since Task 13b
    (test_supply_detail_moved_to_tools)."""
    supply_bench = instructions_for([Keithley2230])
    for words in (
        "bench_reserve",
        "Confirm",
        "preview_output_on",
        "_output_on",
        "command_search",
        "bench_safe",
        "arming",
        "never",
    ):
        assert words in supply_bench, words
    for words in ("bench_reserve", "Confirm", "command_search", "bench_safe", "never"):
        assert words in INSTRUCTIONS, words
    # Every rule that binds every call is in the neutral text (Task 13b).
    flat = " ".join(INSTRUCTIONS.split())
    for words in (
        "Each has tools <instrument>_<tool>.",
        # Approval: only the prompt for a marked tool, or a grant approved in it.
        "Claude Code asks the user before every call of a marked tool",
        "The only other approval is an arming grant",
        "bench_arm, itself prompted, sets bounds for the session or up to 1 h",
        "bench_armed_call runs an energizing tool in it",
        "Approval never comes from the chat",
        "Never ask for typed approval.",
        # Asking once, before a test (the owner's words, 2026-12-29).
        "Before a test, work out everything it will turn on and ask for it all at once",
        "with bench_arm, while the user is there.",
        "Name any prompt that will still come later, and when.",
        "Give the approval up when the whole test is over, or before the user rewires",
        "(bench_release with end_approval).",
        # bench_safe.
        "If anything looks wrong, call bench_safe before any status check.",
        "It tries to stop all switchable outputs at once without asking.",
        "Success doesn't isolate the circuit. Check cannot_switch in the summary.",
        # Unknown is not off.
        "Otherwise, unknown isn't off. Check the status tool.",
        # Reserve.
        "Use bench_reserve before multi-step work to block other sessions' changes",
        "then bench_release.",
        # Confirm a stimulus.
        "Confirm a stimulus with its status tool before capturing or measuring.",
        # Direct commands.
        # Every direct command, command_live's too (Task 13b's fix round 3).
        "Run command_search before any direct command.",
    ):
        assert words in flat, words


async def test_reservation_distinguishes_a_lease_from_remote_control(app):
    description = app.registry.get("bench_reserve").description
    assert "first write" in description and "remote" in description
    page = (ROOT / "guide/safety.md").read_text()
    remote = page.split("**Remote while held.**")[1].splitlines()[0]
    for cue in ("bench_reserve", "supply_status", "first write", "local key", "Menu"):
        assert cue in remote


def test_instructions_cover_remote_mode():
    """Task 32: REM and bench_release handing the panel back, in the paragraph of
    the supply's driver, the one family with a remote mode (Task 8); its local key
    takes the unit back, which the neutral text's rule covers."""
    paragraph = Keithley2230.instructions_paragraph
    assert len(instructions_for([Keithley2230])) < 4096
    for words in ("bench_release", "REM"):
        assert words in paragraph, words
    flat = " ".join(paragraph.split())
    for words in (
        "If local, the supply stays local after bench_reserve and reads",
        "first write keeps it in remote while held",
        "3 minutes after a write",
        "REM",
        "only the local key works",
        "bench_release hands the panel back",
        "Menu is the 2230's local key",
        "changing the combine mode at the panel ends the hold",
    ):
        assert words in flat, words
    assert "bench_reclaim" not in paragraph  # the neutral rule's


def test_the_takeover_rule_is_instrument_neutral():
    """Every unit can be taken back (at its panel, or each one when the service has
    lost track of its leases: final review F14), so the rule for a unit taken back
    is in the neutral text, and a bench whose drivers add nothing has it too (Task
    8's fix round)."""
    for text in (INSTRUCTIONS, instructions_for([Unwritten])):
        flat = " ".join(text.split())
        for words in (
            "- Panel takeover or lost lease records end the lease.",
            "Writes need user approval of bench_reclaim.",
            "Stops still work.",
            "Don't reserve or reclaim to bypass this.",
        ):
            assert words in flat, words


async def test_server_identifies_itself(app, session):
    server = build_server(app)
    assert server.name == "beamfind"
    assert server.version == __version__
    assert server.instructions == instructions_for([Keithley2230])
    async with Client(server=server, mode="legacy") as c:
        assert c.instructions == server.instructions


def test_unmarked_tools_list_is_complete_and_never_marked(tmp_path):
    """Global Constraints: a name that has ever shipped unmarked never becomes
    marked. The file is sorted, one name per line, each once."""
    lines = UNMARKED.read_text().splitlines()
    assert lines == sorted(set(lines))
    assert all(line and line == line.strip() for line in lines)
    listed = set(lines)
    config = load_bench(ROOT / "deploy" / "bench.example.toml")
    app = App(config.model_copy(update={"state_dir": tmp_path}))
    specs = {spec.name: spec for spec in app.registry.specs()}
    unmarked = {name for name, spec in specs.items() if not spec.marked}
    assert "bench_file_read" in unmarked
    assert "bench_restart" in unmarked
    assert {"bench_identify", "bench_scan"} <= unmarked
    assert {n for n in unmarked if n.startswith("meter_")} == {
        "meter_configure",
        "meter_measure",
        "meter_read",
        "meter_status",
    }
    assert {n for n in unmarked if n.startswith("afg_")} == {
        "afg_arb_load",
        "afg_configure",
        "afg_limits_lower",
        "afg_output_off",
        "afg_preview_output_on",
        "afg_preview_set_live",
        "afg_status",
        "afg_trigger",
    }
    assert len([name for name in unmarked if name.startswith("scope_")]) == 9
    assert len([name for name in unmarked if name.startswith("capture_")]) == 3
    assert unmarked <= listed, sorted(unmarked - listed)
    marked_now = {name for name in listed if name in specs and specs[name].marked}
    assert not marked_now
    page = (ROOT / "guide/safety.md").read_text()
    marks = sum(spec.marked for spec in specs.values())
    assert f"example bench has {len(specs)} tools and {marks} marks" in page


# Calls


@pytest.mark.parametrize("mode", MODES)
async def test_successful_write_returns_structured_result(mode, app, session):
    async with Client(server=build_server(app), mode=mode) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        result = await c.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 2.5, "amps": 0.05}}}
        )
    assert not result.is_error
    jsonschema.validate(
        result.structured_content, tools["supply_configure"].output_schema
    )
    configured = ConfigureResult.model_validate(result.structured_content)
    assert configured.after["CH1"].volts_set == 2.5
    assert text(result) == configured.summary()
    assert app.sims["supply"].channels["CH1"].volts == 2.5


PNG = b"\x89PN"  # three bytes: the server sends what the tool attached, as it is


class Snapshot(ToolResult):
    taken: bool = True


class Camera2230(Keithley2230):
    """The 2230's driver with one more tool, ``snap``, whose result carries a PNG."""

    @tool(name="snap", title="Snap", effect=Effect.PASSIVE)
    async def snap(self, call: CallContext, args: NoArgs) -> Snapshot:
        """Returns a result with a 3-byte PNG attached, for the tests."""
        out = Snapshot()
        out.attach_image(PNG, "image/png")
        return out


@pytest.mark.parametrize("mode", MODES)
async def test_tool_result_carries_an_image(
    mode, example_config, session, clock, monkeypatch
):
    """Plan 2, Task 3: an image a tool's result carries goes as MCP image content
    after the summary, and never into the structured result, the summary or the
    listed output schema."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"keithley2230": Camera2230}
    )
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode=mode) as c:
            listed = {t.name: t for t in (await c.list_tools()).tools}["supply_snap"]
            result = await c.call_tool("supply_snap")
    assert not result.is_error, text(result)
    summary, image = result.content
    assert isinstance(summary, TextContent)
    assert summary.text == Snapshot().summary() == '{"notes":[],"taken":true}'
    assert isinstance(image, ImageContent)
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data, validate=True) == PNG
    assert image.model_dump(mode="json", by_alias=True, exclude_none=True) == {
        "type": "image",
        "data": base64.b64encode(PNG).decode("ascii"),
        "mimeType": "image/png",
    }
    assert result.structured_content == {"notes": [], "taken": True}
    assert set(listed.output_schema["properties"]) == {"notes", "taken"}
    assert listed.output_schema == Snapshot.model_json_schema()
    jsonschema.validate(result.structured_content, listed.output_schema)


@pytest.mark.usefixtures("set_live_enabled")  # its implementation's result
@pytest.mark.parametrize("mode", MODES)
async def test_every_tools_result_matches_its_listed_output_schema(
    mode, tmp_path, session
):
    """Review round 1: each tool's structured result, validated against the output
    schema the listing gives (what a client validates against). Every listed tool
    is exercised, the marked ones on the prompt route. command_live is refused for
    every 2230 command (its ENERGIZE forms are all internal or refused, Task 20), so
    its result is validated on a test catalog in test_command_tools."""
    from tests.test_app_swap import from_file, write_bench

    meter = FIXTURE.with_name("meter.toml").read_text()
    app = from_file(write_bench(tmp_path, FIXTURE.read_text() + "\n" + meter))
    async with running(app, session), Client(server=build_server(app), mode=mode) as c:
        with app.capture_store.stage() as stage:
            stage.add_channel(
                "CH1",
                b"\x01\x02",
                dtype="int8",
                preamble={
                    "XZERO": "0",
                    "XINCR": "0.5",
                    "YMULT": "1",
                    "YOFF": "0",
                    "YZERO": "0",
                },
                points=2,
                filter_hz=None,
                settings={},
            )
            record = stage.publish(
                unit="scope",
                model="MSO2024B",
                firmware="1.0",
                taken_wall=app.wall(),
                session_public_id=session.public_id,
                label="triggered",
                bracket=None,
                stimulus=None,
                numacq=None,
                averages=None,
                settings={},
                notes=[],
                warnings=[],
            )
        tools = {t.name: t for t in (await c.list_tools()).tools}
        results = {
            "bench_status": await c.call_tool("bench_status"),
            "bench_report": await c.call_tool(
                "bench_report",
                {
                    "instrument": "supply",
                    "began": "2026-12-23T10:00:00+01:00",
                    "parts": "1",
                    "mismatch": "None",
                    "result": "matched",
                    "safety_problem": False,
                },
            ),
            "capture_list": await c.call_tool("capture_list"),
            "capture_info": await c.call_tool(
                "capture_info", {"capture_id": record.id}
            ),
            "capture_window": await c.call_tool(
                "capture_window",
                {"capture_id": record.id, "channel": "CH1", "start_s": 0, "stop_s": 1},
            ),
            "meter_status": await c.call_tool("meter_status"),
            "meter_read": await c.call_tool("meter_read"),
            "meter_configure": await c.call_tool(
                "meter_configure", {"function": "dc_current"}
            ),
            "meter_measure": await c.call_tool("meter_measure", {"count": 2}),
            "supply_status": await c.call_tool("supply_status"),
            "supply_configure": await c.call_tool(
                "supply_configure", {"channels": {"CH1": {"volts": 2.0, "amps": 0.05}}}
            ),
            "supply_limits_lower": await c.call_tool(
                "supply_limits_lower", {"limits": {"CH1": {"volts": 11}}}
            ),
            "command_search": await c.call_tool(
                "command_search", {"instrument": "supply", "query": "voltage limit"}
            ),
            "command_query": await c.call_tool(
                "command_query", {"instrument": "supply", "command": "VOLT:LIM?"}
            ),
            "command_set": await c.call_tool(
                "command_set", {"instrument": "supply", "command": "VOLT 2.5"}
            ),
            "command_live": await c.call_tool(
                "command_live", {"instrument": "supply", "command": "OUTP ON"}
            ),
        }
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        results["supply_preview_output_on"] = preview
        plan = preview.structured_content
        results["supply_output_on"] = await c.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": plan["will_go_live"],
                    "expect": plan["expect"],
                    "timer_s": plan["timer_s"],
                }
            ),
        )
        results["supply_set_live"] = await c.call_tool(
            "supply_set_live",
            {
                "channel": "CH1",
                "volts": 2.5,
                "expect_before": plan["expect"]["CH1"],
                "timer_s": 600,
            },
        )
        results["bench_arm"] = await c.call_tool(
            "bench_arm",
            {
                "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
                "minutes": 10,
                "label": "schema check",
            },
        )
        results["bench_armed_call"] = await c.call_tool(
            "bench_armed_call",
            {
                "tool": "supply_set_live",
                "arguments": {
                    "channel": "CH1",
                    "volts": 3.0,
                    "expect_before": {"volts": 2.5, "amps": 0.05},
                    "timer_s": 600,
                },
            },
        )
        results["supply_output_off"] = await c.call_tool("supply_output_off")
        driver = app.drivers["supply"]
        before = {name: dict(driver.policy(name)) for name in driver.unit.limits}
        after = {**before, "CH1": {**before["CH1"], "volts": 11.5}}
        results["supply_limits_raise"] = await c.call_tool(
            "supply_limits_raise",
            {"before": before, "after": after, "reason": "schema check"},
        )
        results["supply_setup_save"] = await c.call_tool(
            "supply_setup_save", {"slot": 5}
        )
        results["bench_reserve"] = await c.call_tool(
            "bench_reserve",
            {
                "instruments": ["supply"],
                "minutes": 30,
                "purpose": "a sweep",
                "label": "session A",
            },
        )
        results["bench_release"] = await c.call_tool(
            "bench_release", {"instruments": ["supply"]}
        )
        results["bench_reclaim"] = await c.call_tool(
            "bench_reclaim", {"instruments": ["supply"]}
        )
        results["bench_file_read"] = await c.call_tool("bench_file_read")
        results["bench_scan"] = await c.call_tool("bench_scan")
        results["bench_identify"] = await c.call_tool(
            "bench_identify", {"devices": [{"usb_path": "1-1", "devnum": 2}]}
        )
        results["bench_identify_port"] = await c.call_tool(
            "bench_identify_port", IDENTIFY_PORT
        )
        results["bench_identify_network"] = await c.call_tool(
            "bench_identify_network",
            {
                "address": "192.0.2.10",
                "link": "gpib0,1",
                "driver": "hp3456a",
                "sends": "",
                "note": "",
            },
        )
        # Last of the writes: the limits tools refuse once an edit waits.
        results["bench_file_edit"] = await c.call_tool(
            "bench_file_edit",
            {
                "instrument": "supply2",
                "after": {
                    "driver": "keithley2230",
                    "usb_serial": "7654321",
                    "instrument_serial": "7654321",
                    "wiring_date": "2026-12-19",
                    "limits": LIMITS_2220,
                    "wiring": WIRING_2220,
                },
                "reason": "schema check",
            },
        )
        results["bench_log"] = await c.call_tool("bench_log", {"limit": 5})
        results["bench_safe"] = await c.call_tool("bench_safe")
        results["bench_status"] = await c.call_tool("bench_status")

        async def restarting(**_) -> dict:  # its result's shape, with no stop
            return {"restarting": True}

        app.restart = restarting
        results["bench_restart"] = await c.call_tool("bench_restart")
    assert results.keys() == tools.keys()  # every listed tool was exercised
    refused = results.pop("command_live")
    assert refused.is_error and "use supply_output_on" in text(refused)
    for name, result in results.items():
        assert not result.is_error, (name, text(result))
        jsonschema.validate(result.structured_content, tools[name].output_schema)
    for name in ("meter_status", "meter_read", "meter_configure", "meter_measure"):
        assert "meter" in text(results[name]).lower()
        assert not re.search(r"\bunit\b", text(results[name]), re.IGNORECASE)
    assert results["meter_configure"].structured_content["sent"] == ["ADC"]
    # The search result carries effect names ("ENERGIZE"), which the schema allows.
    effects = {
        form["effect"]
        for hit in results["command_search"].structured_content["hits"]
        for form in hit["forms"]
    }
    assert "ENERGIZE" in effects
    scan = results["bench_scan"].structured_content
    assert scan["devices"] == []
    assert scan["notes"] == [
        "Beamfind is running a simulation, so there are no real USB instruments to list."
    ]
    assert text(results["bench_scan"]) == scan["notes"][0]
    assert results["supply_set_live"].structured_content["after"]["volts_set"] == 2.5
    armed = results["bench_armed_call"].structured_content["result"]
    assert armed["after"]["volts_set"] == 3.0
    assert armed["approved_via"] == "arming"


@pytest.mark.parametrize("mode", MODES)
async def test_a_marked_tool_runs_on_the_prompt_route(mode, app, session):
    """A marked tool's call was approved in Claude Code's prompt: it commits on the
    prompt route (Design 9.2) and says so."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        plan = preview.structured_content
        assert plan["blocked"] == []
        on = await c.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": plan["will_go_live"],
                    "expect": plan["expect"],
                    "timer_s": plan["timer_s"],
                }
            ),
        )
        assert sim.master is True
        off = await c.call_tool("supply_output_off")
    assert not on.is_error, text(on)
    assert on.structured_content["approved_via"] == "prompt"
    assert on.structured_content["live"]["CH1"] == "on"
    [intent] = [
        i
        for i in app.journal.operations()
        if i["op_id"] == on.structured_content["op_id"]
    ]
    assert intent["route"] == "prompt"
    assert intent["session_id"] == session.public_id
    assert intent["status"] == "done"
    assert not off.is_error
    assert sim.master is False


@pytest.mark.parametrize("mode", MODES)
async def test_calls_carry_the_session_and_route(mode, raising_app, session):
    """Step 5: the session's token and label, the prompt route for a marked tool and
    no route for any other."""
    async with Client(server=build_server(raising_app), mode=mode) as c:
        passive = await c.call_tool("bench_probe", {})
        marked = await c.call_tool("bench_zap", {})
    for result, route in ((passive, "none"), (marked, "prompt")):
        assert not result.is_error, text(result)
        seen = result.structured_content
        assert seen["route"] == route
        assert seen["session_id"] == session.public_id
        assert seen["label"] == session.label
        assert seen["token_matches"] is True


@pytest.mark.parametrize("mode", MODES)
async def test_absent_arguments_mean_an_empty_object(mode, app, session):
    async with Client(server=build_server(app), mode=mode) as c:
        result = await c.call_tool("supply_status")
    assert not result.is_error
    assert set(result.structured_content["channels"]) == {"CH1", "CH2", "CH3"}


@pytest.mark.parametrize("mode", MODES)
async def test_unknown_tool_is_a_tool_error(mode, app, session):
    async with Client(server=build_server(app), mode=mode) as c:
        result = await c.call_tool("supply_explode", {})
    assert result.is_error
    assert text(result) == "unknown tool: supply_explode"


@pytest.mark.parametrize("mode", MODES)
async def test_invalid_arguments_are_tool_errors(mode, app, session):
    sim = app.sims["supply"]
    mark = len(sim.received)
    async with Client(server=build_server(app), mode=mode) as c:
        result = await c.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": ["CH1"],
                    "expect": {"CH1": {"volts": 5.0, "amps": 0.1}},
                    "timer_s": 0,
                }
            ),
        )
        extra = await c.call_tool("supply_status", {"verbose": True})
    assert result.is_error
    assert "timer_s" in text(result)
    assert extra.is_error
    assert "verbose" in text(extra)
    assert sim.received[mark:] == []  # nothing reached the instrument


@pytest.mark.parametrize("mode", MODES)
async def test_draining_refuses_calls(mode, app, session):
    sim = app.sims["supply"]
    mark = len(sim.received)
    app.draining = True
    async with Client(server=build_server(app), mode=mode) as c:
        tools = await c.list_tools()  # discovery still answers
        result = await c.call_tool("supply_status")
        status = await c.call_tool("bench_status")
    assert tools.tools
    for refused in (result, status):
        assert refused.is_error
        assert text(refused) == RESTARTING
    assert sim.received[mark:] == []


@pytest.mark.parametrize("mode", MODES)
async def test_calls_in_flight_are_counted(mode, example_config, session, clock):
    """Task 22: a call counts in ``app.calls`` from the server's draining check until
    it is answered, however it ends, so the daemon's idle check sees it before it
    reaches a worker. A refused call never counts."""
    seen: dict = {}
    release = anyio.Event()

    async def wait(call: CallContext, args: NoArgs) -> Reached:
        seen["inside"] = dict(call.app.calls)
        await release.wait()
        return Reached()

    async def fail(call: CallContext, args: NoArgs) -> Reached:
        seen["failing"] = dict(call.app.calls)
        raise RuntimeError("secret")

    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    built.registry.add(builtin("bench_wait", wait))
    built.registry.add(builtin("bench_fail", fail))
    results: dict = {}
    async with running(built, session):
        await settle(built)
        async with connected(built, mode, session) as c:
            async with anyio.create_task_group() as tg:
                tg.start_soon(call_as, session, c, "bench_wait", {}, results, "wait")
                await wait_for(lambda: "inside" in seen)
                assert built.calls == {"bench_wait": 1}
                release.set()
            assert not results["wait"].is_error
            assert built.calls == {}
            failed = await c.call_tool("bench_fail", {})
            assert failed.is_error
            assert seen["failing"] == {"bench_fail": 1}
            assert built.calls == {}
            built.draining = True
            refused = await c.call_tool("bench_wait", {})
            assert text(refused) == RESTARTING
            assert built.calls == {}


@pytest.mark.parametrize("mode", MODES)
async def test_bench_safe_runs_while_draining(mode, app, session):
    """Ruling R36: turning off is never blocked by a condition that isn't a safety
    problem, and a drain is one: bench_safe still runs until the workers stop."""
    sim = app.sims["supply"]
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    app.draining = True
    for worker in app.workers.values():
        worker.drain()  # as App.stop does first
    async with Client(server=build_server(app), mode=mode) as c:
        safe = await c.call_tool("bench_safe")
    assert not safe.is_error, text(safe)
    assert safe.structured_content["units"]["supply"]["outputs"]["CH1"] == "off"
    assert sim.master is False


@pytest.mark.parametrize("mode", MODES)
async def test_check_write_refuses_before_queueing(mode, app, session):
    """Step 4: another session's lease refuses a write at once, without waiting for
    the worker, which is busy with B's held sequence; a read still runs."""
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, other.label, 10.0, "a sweep"
    )
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    mark = len(sim.received)
    held = sim.hold_next("MEASURE")
    results: dict = {}
    try:
        async with (
            connected(app, mode, session) as ca,
            connected(app, mode, other) as cb,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(call_as, other, cb, "supply_status", None, results, "b")
            await wait_for(
                lambda: any(m.startswith("MEASURE") for m in sim.received[mark:])
            )
            configure = {"channels": {"CH1": {"volts": 2.0}}}
            with anyio.fail_after(2.0):  # B's sequence holds the worker for 10 s
                await call_as(session, ca, "supply_configure", configure, results, "a")
            assert worker.state.busy is not None  # still held: A never queued
            assert worker.state.queued == 0
            held.set()
            await call_as(session, ca, "supply_status", None, results, "read")
    finally:
        held.set()
    write = results["a"]
    assert write.is_error
    assert f"supply is held by session B ({other.public_id})" in text(write)
    assert "a sweep" in text(write)
    assert other.token not in text(write)
    assert not results["b"].is_error
    assert not results["read"].is_error
    assert not any(m.startswith("VOLTAGE ") for m in sim.received[mark:])


async def test_a_lease_refuses_a_write_but_never_output_off(app, session):
    """Another session's lease refuses this session's configure, and the refusal says
    nothing of stopping. It doesn't refuse supply_output_off."""
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, other.label, 10.0, "a sweep"
    )
    async with Client(server=build_server(app), mode="legacy") as c:
        configure = await c.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 2.0}}}
        )
        off = await c.call_tool("supply_output_off")
    assert configure.is_error and "bench_safe" not in text(configure)
    assert f"supply is held by session B ({other.public_id})" in text(configure)
    assert not off.is_error, text(off)
    assert set(off.structured_content["outputs"].values()) == {"off"}


@pytest.mark.parametrize("mode", MODES)
async def test_write_gate_runs_at_dequeue(mode, app, session):
    """Session B's write passes the fast check and queues behind A's sequence; A
    reserves the unit while its sequence runs; B is refused when its item leaves the
    queue (Global Constraints: the worker checks and claims the lease at dequeue)."""
    sim = app.sims["supply"]
    other = new_session("session B")
    await open_connection(app, other)
    worker = app.workers["supply"]
    mark = len(sim.received)
    held = sim.hold_next("MEASURE")
    results: dict = {}
    try:
        async with (
            connected(app, mode, session) as ca,
            connected(app, mode, other) as cb,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(call_as, session, ca, "supply_status", None, results, "a")
            await wait_for(
                lambda: any(m.startswith("MEASURE") for m in sim.received[mark:])
            )
            configure = {"channels": {"CH1": {"volts": 2.0}}}
            tg.start_soon(
                call_as, other, cb, "supply_configure", configure, results, "b"
            )
            await wait_for(lambda: worker.state.queued == 1)
            await app.lease_call(
                app.leases.reserve,
                ["supply"],
                session.token,
                session.label,
                10.0,
                "mine",
            )
            held.set()
    finally:
        held.set()
    assert not results["a"].is_error
    refused = results["b"]
    assert refused.is_error
    assert f"supply is held by session A ({session.public_id})" in text(refused)
    assert not any(m.startswith("VOLTAGE ") for m in sim.received[mark:])
    assert sim.channels["CH1"].volts != 2.0


@pytest.mark.parametrize("mode", MODES)
async def test_progress_with_and_without_a_token(mode, example_config, session, clock):
    async def progressing(call: CallContext, args: NoArgs) -> Reached:
        await call.report_progress(0.5, 1.0, "half way")
        await call.report_progress(1.0, 1.0, None)
        return Reached()

    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    built.registry.add(builtin("bench_progress", progressing))
    seen: list[tuple] = []

    async def on_progress(progress, total, message) -> None:
        seen.append((progress, total, message))

    async with (
        running(built, session),
        Client(server=build_server(built), mode=mode) as c,
    ):
        with_token = await c.call_tool(
            "bench_progress", {}, progress_callback=on_progress
        )
        await wait_for(lambda: len(seen) == 2)
        without = await c.call_tool("bench_progress", {})
    assert not with_token.is_error
    assert seen == [(0.5, 1.0, "half way"), (1.0, 1.0, None)]
    assert not without.is_error
    assert len(seen) == 2


async def test_a_failing_progress_report_does_not_fail_the_call(
    example_config, session, clock
):
    async def progressing(call: CallContext, args: NoArgs) -> Reached:
        await call.report_progress(0.5, 1.0, "half way")
        return Reached()

    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    built.registry.add(builtin("bench_progress", progressing))

    async def broken(progress, total, message) -> None:
        raise RuntimeError("the client's callback failed")

    async with (
        running(built, session),
        Client(server=build_server(built), mode="2026-07-28") as c,
    ):
        result = await c.call_tool("bench_progress", {}, progress_callback=broken)
    assert not result.is_error


# Error mapping (step 7; Design 13)


@pytest.mark.parametrize("kind", sorted(REPORTED))
async def test_reported_failures_carry_their_text_and_notes(kind, raising_app, session):
    async with Client(server=build_server(raising_app), mode="legacy") as c:
        result = await c.call_tool("bench_raise", {"kind": kind})
    assert result.is_error
    for words in REPORTED[kind][1]:
        assert words in text(result)
    assert INTERNAL not in text(result)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(UNEXPECTED))
async def test_unexpected_failures_never_leak_their_text(
    kind, mode, raising_app, session, caplog
):
    async with Client(server=build_server(raising_app), mode=mode) as c:
        result = await c.call_tool("bench_raise", {"kind": kind})
    assert result.is_error
    assert text(result) == INTERNAL
    assert "secret" not in str(result.model_dump())
    assert "secret-internal-text" in caplog.text  # it is in the service log


@pytest.mark.parametrize("mode", MODES)
async def test_an_unexpected_failure_after_a_commit_says_what_it_may_have_changed(
    mode, app, session, monkeypatch, caplog
):
    """Ruling R44 (review round 1): a driver bug after output_on's commit leaves the
    master on and the outcome journaled unknown; the reply says the unit may have
    changed and what to check, in fixed words, never the exception's text."""

    def broken(self, *args, **kwargs):
        raise KeyError("driver-bug-after-commit")

    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        plan = preview.structured_content
        monkeypatch.setattr(Keithley2230, "_read_on", broken)
        on = await c.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": plan["will_go_live"],
                    "expect": plan["expect"],
                    "timer_s": plan["timer_s"],
                }
            ),
        )
        master = sim.master
        monkeypatch.undo()
        off = await c.call_tool("supply_output_off")
    assert on.is_error
    assert text(on) == (
        f"{INTERNAL}\nit may have changed supply before failing: check bench_status"
        " and supply_status before going on"
    )
    assert "driver-bug" not in str(on.model_dump())
    assert "driver-bug-after-commit" in caplog.text
    assert master is True  # it had changed the supply
    [op] = app.journal.operations(unit="supply")
    assert op["status"] == "unknown"
    assert not off.is_error


@pytest.mark.parametrize("mode", MODES)
async def test_what_an_unexpected_failure_may_have_changed(mode, raising_app, session):
    """The units come from the tool's targets: only units the bench file names,
    each once, never argument text; a tool that isn't read-only with none names the
    bench; a read-only tool keeps the plain message (ruling R44 and its Task 19
    follow-up)."""
    async with Client(server=build_server(raising_app), mode=mode) as c:
        write = await c.call_tool("bench_raise_write", {"kind": "noted"})
        marked = await c.call_tool("bench_raise_marked", {"kind": "runtime"})
        configure = await c.call_tool("bench_raise_configure", {"kind": "runtime"})
        passive = await c.call_tool("bench_raise", {"kind": "runtime"})
    assert text(write) == (
        f"{INTERNAL}\nit may have changed supply before failing: check"
        " bench_status and supply_status before going on"
    )
    the_bench = (
        f"{INTERNAL}\nit may have changed the bench before failing: check"
        " bench_status before going on"
    )
    assert text(marked) == the_bench
    assert text(configure) == the_bench
    assert text(passive) == INTERNAL
    for result in (write, marked, configure, passive):
        assert result.is_error
        assert "secret" not in str(result.model_dump())
        assert "psb" not in text(result)


@pytest.mark.parametrize("mode", MODES)
async def test_an_unexpected_failure_names_only_status_tools_that_exist(
    mode, raising_app, session, monkeypatch
):
    """<unit>_status is named only if the registry has it."""
    real_get = raising_app.registry.get
    monkeypatch.setattr(
        raising_app.registry,
        "get",
        lambda name: None if name == "supply_status" else real_get(name),
    )
    async with Client(server=build_server(raising_app), mode=mode) as c:
        write = await c.call_tool("bench_raise_write", {"kind": "runtime"})
    assert text(write) == (
        f"{INTERNAL}\nit may have changed supply before failing: check"
        " bench_status before going on"
    )


@pytest.mark.parametrize("mode", MODES)
async def test_a_failure_before_the_tool_runs_changed_nothing(
    mode, app, session, monkeypatch
):
    """An unexpected failure before the handler starts (here in the lease check)
    keeps the plain message: nothing can have changed."""

    def broken(unit, token):
        raise OSError("secret-internal-text")

    monkeypatch.setattr(app.leases, "check_write", broken)
    sim = app.sims["supply"]
    mark = len(sim.received)
    async with Client(server=build_server(app), mode=mode) as c:
        result = await c.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 2.0}}}
        )
    assert result.is_error
    assert text(result) == INTERNAL
    assert sim.received[mark:] == []


@pytest.mark.parametrize("mode", MODES)
async def test_an_input_model_that_fails_unexpectedly_never_leaks(
    mode, raising_app, session
):
    async with Client(server=build_server(raising_app), mode=mode) as c:
        result = await c.call_tool("bench_explode", {})
    assert result.is_error
    assert text(result) == INTERNAL
    assert "secret" not in str(result.model_dump())


@pytest.mark.parametrize("mode", MODES)
async def test_a_lease_methods_value_error_is_a_tool_error(mode, raising_app, session):
    """Task 17: a lease method's ValueError for an unknown session is the caller's
    to read, not an internal error."""
    async with Client(server=build_server(raising_app), mode=mode) as c:
        result = await c.call_tool("bench_reserve_as", {})
    assert result.is_error
    assert "this session has no open connection" in text(result)
    assert "never-connected" not in text(result)


@pytest.mark.parametrize("mode", MODES)
async def test_a_session_without_a_token_cant_write(mode, app):
    """check_write's ValueError for a session with no token is a tool error."""
    nameless = SessionInfo(token="", label="nobody", connection_id="c", peer_uid=None)
    sim = app.sims["supply"]
    mark = len(sim.received)
    async with connected(app, mode, nameless) as c:
        results: dict = {}
        configure = {"channels": {"CH1": {"volts": 2.0}}}
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                call_as, nameless, c, "supply_configure", configure, results, 0
            )
    result = results[0]
    assert result.is_error
    assert "a lease needs the session's token" in text(result)
    assert sim.received[mark:] == []


@pytest.mark.parametrize("mode", MODES)
async def test_no_session_is_an_internal_error(mode, app, session):
    reset = current_session.set(None)  # as if the connection layer set none
    try:
        async with Client(server=build_server(app), mode=mode) as c:
            result = await c.call_tool("supply_status")
    finally:
        current_session.reset(reset)
    assert result.is_error
    assert text(result) == INTERNAL


async def test_an_unset_session_is_an_internal_error(app, session):
    """In-process 2026-07-28 runs the request in the calling task, so a task in a
    fresh context reaches the server with no session set at all."""
    async with Client(server=build_server(app), mode="2026-07-28") as c:
        call = asyncio.get_running_loop().create_task(
            c.call_tool("supply_status"), context=contextvars.Context()
        )
        result = await call
    assert result.is_error
    assert text(result) == INTERNAL


# The App's units and connections


@pytest.mark.parametrize("route", ["prompt", "arming"])
async def test_an_approved_output_on_does_not_reopen_after_a_replug(
    route, app, session, clock, monkeypatch
):
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    open_transport = worker._open_transport
    opens = []

    def record_open():
        opens.append(sim.connection)
        return open_transport()

    monkeypatch.setattr(worker, "_open_transport", record_open)
    arguments = timed(
        {
            "channels": ["CH1"],
            "expect": {"CH1": {"volts": 5.0, "amps": 0.2}},
            "timer_s": 60,
        }
    )
    async with connected(app, "legacy", session) as c:
        configured = await c.call_tool(
            "supply_configure", {"channels": arguments["expect"]}
        )
        assert not configured.is_error, text(configured)
        tool = "supply_output_on"
        if route == "arming":
            grant = await c.call_tool(
                "bench_arm",
                {
                    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
                    "minutes": 10,
                    "label": "replug test",
                },
            )
            assert not grant.is_error, text(grant)
            arguments = {"tool": tool, "arguments": arguments}
            tool = "bench_armed_call"
        generation = worker.state.generation
        clock.sleep(SAVE_DELAY_S + 0.5)  # the settings saved: the delay isn't the point
        sim.power_cycle()
        mark = len(sim.received)

        result = await c.call_tool(tool, arguments)

        assert opens == []
        assert result.is_error
        assert "device was replugged" in text(result)
        assert worker.state.generation == generation
        assert sim.received[mark:] == []
        assert sim.master is False
        assert app.journal.operations() == []
        status = await c.call_tool("supply_status")
        assert not status.is_error, text(status)
        assert opens == [sim.connection]
        assert worker.state.generation == generation + 1
        assert sim.received[mark] == "*IDN?"


CH1_ON = {"CH1": {"volts": 5.0, "amps": 0.2}}
TURN_ON = timed({"channels": ["CH1"], "expect": CH1_ON, "timer_s": 60})
WAITING = {  # what each call is; the others need no approval
    "prompt": ("supply_output_on", TURN_ON),
    "arming": (
        "bench_armed_call",
        {"tool": "supply_output_on", "arguments": TURN_ON},
    ),
    "unmarked": ("supply_configure", {"channels": {"CH1": {"volts": 4.0}}}),
    "off": ("supply_output_off", {}),
    "bench_safe": ("bench_safe", {}),
}

OTHER = Authority(None, "other", "none")


async def submit(worker, fn, label: str, authority: Authority) -> None:
    await worker.submit(
        lambda ctx: fn(), label=label, authority=authority, writes=False, deadline_s=99
    )


def wait_until(condition) -> None:
    """``wait_for`` on a worker's thread."""
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def audited(app: App, session: SessionInfo) -> list[dict]:
    """The audit log's records of ``session``: what was sent for it, and refusals."""
    path = app.config.state_dir / "audit.jsonl"
    lines = path.read_text().splitlines() if path.exists() else []
    records = [json.loads(line) for line in lines]
    return [r for r in records if r.get("session_id") == session.public_id]


@pytest.mark.parametrize(
    ("kind", "waits_for", "seconds", "runs"),
    [
        ("prompt", "another call", 15.0, False),
        ("arming", "another call", 15.0, False),
        ("prompt", "start-up", 15.0, False),
        ("prompt", "the leases", 15.0, False),  # before it is queued
        ("arming", "the leases", 15.0, False),
        ("prompt", "connecting", 15.0, False),
        ("prompt", "a sleep", 15.0, False),
        ("prompt", "another call", 14.9, True),
        ("arming", "another call", 14.9, True),
        ("prompt", "connecting", 14.9, True),
        ("prompt", "its own sequence", 20.0, True),  # begun: it isn't stopped
        ("unmarked", "another call", 50.0, True),
        ("off", "another call", 50.0, True),
        ("bench_safe", "another call", 50.0, True),
        ("timer", "another call", 50.0, True),
    ],
)
async def test_an_approved_call_that_waited_15_s_is_refused(
    kind, waits_for, seconds, runs, example_config, session, clock, monkeypatch
):
    """An approved call that hasn't begun 15 s after it arrived is refused with nothing
    of it sent, whatever it waited for: somebody may be at the wiring by now. Once begun
    it runs on. What needs no approval, a turn-off above all, is never refused so."""
    asleep = []
    app = simulated(example_config, clock, lambda: clock.now + sum(asleep))
    sim, driver = app.sims["supply"], app.drivers["supply"]

    def wait(*args) -> None:
        if waits_for in ("another call", "start-up", "a sleep"):
            wait_until(lambda: app.workers["supply"].state.queued == 1)
        if waits_for == "a sleep":
            asleep.append(seconds)
        else:
            clock.sleep(seconds)

    def slow(owner, name: str) -> None:
        then = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *a, **k: (wait(), then(*a, **k))[1])

    if waits_for == "start-up":
        slow(driver, "identify")
    results: dict = {}
    async with running(app, session), connected(app, "legacy", session) as c:
        worker = app.workers["supply"]
        if waits_for != "start-up":
            await settle(app)
            await c.call_tool("supply_configure", {"channels": CH1_ON})
        if kind == "arming":
            assert not (await c.call_tool("bench_arm", ARM_CH1)).is_error
        if waits_for == "connecting":
            worker._close()
            slow(driver, "identify")
        elif waits_for == "the leases":
            slow(app.leases, "check_write")
        elif waits_for == "its own sequence":
            slow(driver, "_output_on")
        mark = len(audited(app, session))
        async with anyio.create_task_group() as tg:
            if waits_for in ("another call", "a sleep"):
                tg.start_soon(submit, worker, wait, "meter_burst", OTHER)
                await wait_for(lambda: worker.state.busy == "meter_burst")
            if kind == "timer":
                tg.start_soon(submit, worker, lambda: None, "timer", TIMER_AUTHORITY)
            else:
                tg.start_soon(call_as, session, c, *WAITING[kind], results, "call")
        if runs:
            assert kind == "timer" or not results["call"].is_error, results
            assert sim.master is (kind in ("prompt", "arming"))
            if kind == "bench_safe":  # one it couldn't stop is no error of the call
                assert results["call"].structured_content["all_off"] is True
            return
        assert results["call"].is_error
        assert "supply_output_on waited over 15 s" in text(results["call"])
        assert {r["type"] for r in audited(app, session)[mark:]} <= {"refused"}
        assert app.journal.operations() == [] and sim.master is False


ARM_CH1 = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 10,
    "label": "first call",
}


def recall_notes(notes: list[str]) -> list[str]:
    return [note for note in notes if OUTPUT_RECALL_NOTE in note]


async def test_a_first_bench_arm_carries_the_connection_notes(app, session):
    """The connection's notes go in the first result that reaches Claude for the
    unit after it's identified, whichever tool that is (the 2220/2230 design,
    §11). After a start that can be bench_arm, whose identify item returns only a
    generation, so bench_arm takes them itself, first and labelled with the unit
    as bench_status does; the next result doesn't repeat them."""
    async with connected(app, "legacy", session) as c:
        arm = await c.call_tool("bench_arm", ARM_CH1)
        assert not arm.is_error, text(arm)
        status = await c.call_tool("supply_status", {})
    assert not status.is_error, text(status)
    notes = arm.structured_content["notes"]
    assert notes[0] == f"supply: {OUTPUT_RECALL_NOTE}", notes
    assert recall_notes(notes) == notes[:1]
    assert recall_notes(status.structured_content["notes"]) == []


async def test_a_bench_arm_refused_after_identify_carries_the_connection_notes(
    app, session, monkeypatch
):
    """A refusal is a result that reaches Claude too: one raised once the unit is
    identified carries the notes it took, once."""

    def refuse(*args, **kwargs):
        raise ValueError("a refusal for the test")

    monkeypatch.setattr(app.arming, "grant", refuse)
    async with connected(app, "legacy", session) as c:
        arm = await c.call_tool("bench_arm", ARM_CH1)
        status = await c.call_tool("supply_status", {})
    assert arm.is_error
    assert text(arm).startswith("bench_arm refused: a refusal for the test")
    assert text(arm).count(OUTPUT_RECALL_NOTE) == 1
    assert not status.is_error, text(status)
    assert recall_notes(status.structured_content["notes"]) == []


async def test_a_bench_arm_whose_later_unit_fails_carries_the_earlier_notes(
    tmp_path, clock, session, monkeypatch
):
    """bench_arm identifies its units in name order. When psb can't be identified,
    the refusal carries the notes of psa, identified before it."""
    built = two_supplies(tmp_path, clock)

    async def unavailable():
        raise Refused("psb can't take the call now")

    async with running(built, session):
        await settle(built)
        monkeypatch.setattr(built.workers["psb"], "ensure_identified", unavailable)
        async with connected(built, "legacy", session) as c:
            arm = await c.call_tool(
                "bench_arm",
                {
                    "envelope": {
                        unit: {"CH1": {"volts": 5.0, "amps": 0.5}}
                        for unit in ("psa", "psb")
                    },
                    "minutes": 10,
                    "label": "two units",
                },
            )
            status = await c.call_tool("psa_status", {})
    assert arm.is_error
    assert text(arm).startswith("psb can't take the call now")
    assert text(arm).count(f"psa: {OUTPUT_RECALL_NOTE}") == 1
    assert "bench_arm: psb wasn't identified" in text(arm)
    assert not status.is_error, text(status)
    assert recall_notes(status.structured_content["notes"]) == []
    assert recall_notes(built.workers["psb"].take_connection_notes()) != []


async def test_a_bench_arm_internal_identify_failure_leaves_the_notes_pending(
    tmp_path, clock, session, monkeypatch
):
    """An error the server doesn't report reaches the caller as an internal error,
    without its notes. So when psb's identify fails that way, psa's notes, which
    no caller has seen, stay pending, and the next call shows them (Sol's
    re-review of the fix wave)."""
    built = two_supplies(tmp_path, clock)

    async def failed():
        raise RuntimeError("unexpected identify failure")

    async with running(built, session):
        await settle(built)
        monkeypatch.setattr(built.workers["psb"], "ensure_identified", failed)
        async with connected(built, "legacy", session) as c:
            arm = await c.call_tool(
                "bench_arm",
                {
                    "envelope": {
                        unit: {"CH1": {"volts": 5.0, "amps": 0.5}}
                        for unit in ("psa", "psb")
                    },
                    "minutes": 10,
                    "label": "two units",
                },
            )
            status = await c.call_tool("psa_status", {})
    assert arm.is_error
    assert text(arm).startswith(INTERNAL)
    assert "unexpected identify failure" not in text(arm)
    assert not status.is_error, text(status)
    assert recall_notes(status.structured_content["notes"]) == [OUTPUT_RECALL_NOTE]


async def test_a_bench_arm_whose_grant_fails_internally_leaves_the_notes_pending(
    app, session, monkeypatch
):
    """The same for a failure in the grant itself that the server doesn't report:
    the notes stay pending for the next call."""

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected grant failure")

    monkeypatch.setattr(app.arming, "grant", broken)
    async with connected(app, "legacy", session) as c:
        arm = await c.call_tool("bench_arm", ARM_CH1)
        status = await c.call_tool("supply_status", {})
    assert arm.is_error
    assert text(arm).startswith(INTERNAL)
    assert not status.is_error, text(status)
    assert recall_notes(status.structured_content["notes"]) == [OUTPUT_RECALL_NOTE]


async def test_arm_text_keeps_the_grant_id_with_many_connection_notes(
    tmp_path, clock, session, unit_config
):
    """The text beside bench_arm's result is cut at its bound, and a first arm over
    many supplies, each on firmware the bench didn't check, carries a long note
    for each. The grant's ID, which bench_armed_call needs, survives the cut
    however many notes there are (Sol's re-review of the fix wave)."""
    names = [f"supply{index}" for index in range(9)]
    built = App(
        BenchConfig(
            units={
                name: unit_config(name=name, instrument_serial=f"123456{index}")
                for index, name in enumerate(names)
            },
            state_dir=tmp_path,
        ),
        simulate=True,
        sims={
            name: Sim2230(
                serial=f"123456{index}",
                firmware=f"2.{index:02d}-1.03",
                clock=clock.monotonic,
            )
            for index, name in enumerate(names)
        },
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with connected(built, "legacy", session) as c:
            result = await c.call_tool(
                "bench_arm",
                {
                    "envelope": {
                        name: {"CH1": {"volts": 5.0, "amps": 0.5}} for name in names
                    },
                    "minutes": 10,
                    "label": "several supplies",
                },
            )
    assert not result.is_error, text(result)
    assert len(result.structured_content["notes"]) > len(names)  # each its own
    assert result.structured_content["grant_id"] in text(result), (
        "connection notes pushed grant_id out of the arm text summary"
    )


@pytest.mark.parametrize("mode", MODES)
async def test_generation_change_revokes_unit_grants(mode, app, session):
    worker = app.workers["supply"]
    generation = await worker.ensure_identified()
    envelope = {"supply": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}}
    app.arming.grant(session.token, session.label, envelope, 10, {"supply": generation})
    assert app.arming.active(session.token) is not None
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        sim.gone = True
        gone = await c.call_tool("supply_status")
        sim.gone = False
        back = await c.call_tool("supply_status")
    assert gone.is_error
    assert not back.is_error
    assert worker.state.generation == generation + 1
    assert app.arming.active(session.token) is None
    # A grant recorded on the replaced connection is refused (Task 17's signature).
    with pytest.raises(ValueError, match="reconnected"):
        app.arming.grant(
            session.token, session.label, envelope, 10, {"supply": generation}
        )


@pytest.mark.parametrize("mode", MODES)
async def test_one_sim_per_unit_survives_reopen(mode, app, session):
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    generation = worker.state.generation
    async with Client(server=build_server(app), mode=mode) as c:
        configured = await c.call_tool(
            "supply_configure", {"channels": {"CH2": {"volts": 3.3}}}
        )
        sim.gone = True
        gone = await c.call_tool("supply_status")
        sim.gone = False
        status = await c.call_tool("supply_status")
    assert not configured.is_error
    assert gone.is_error
    assert "instrument: supply" in text(gone)  # the fault report (Design 13)
    assert INTERNAL not in text(gone)
    assert not status.is_error
    assert status.structured_content["channels"]["CH2"]["volts_set"] == 3.3
    assert app.sims["supply"] is sim
    assert worker.state.generation == generation + 1


async def test_discovery_answers_while_a_unit_initializes(session, tmp_path):
    sim = Sim2230(loads={"CH1": 10.0})  # real time: the hold is real
    held = sim.hold_next("*IDN?")
    built = App(
        example(tmp_path), simulate=True, sims={"supply": sim}, boot=time.monotonic
    )
    try:
        async with running(built, session):
            await wait_for(lambda: "*IDN?" in sim.received)
            for mode in MODES:
                with anyio.fail_after(1.0):
                    async with Client(server=build_server(built), mode=mode) as c:
                        tools = {t.name for t in (await c.list_tools()).tools}
                assert "supply_status" in tools
            assert built.workers["supply"].state.health is Health.INITIALIZING
            held.set()
            await settle(built)
            assert built.workers["supply"].state.health is Health.OK
    finally:
        held.set()


def test_construction_creates_no_files(tmp_path):
    config = example(tmp_path / "s")
    App(config)
    simulated = App(config, simulate=True, sim_state_dir=tmp_path / "sims")
    assert list(tmp_path.iterdir()) == []
    assert isinstance(simulated.sims["supply"], Sim2230)
    assert simulated.sims["supply"].state_file == tmp_path / "sims" / "supply.json"
    assert simulated.workers == {}
    assert simulated.leases is None and simulated.journal is None


async def test_a_simulated_unit_answers_with_its_bench_files_serial(tmp_path, session):
    # The identity check compares *IDN?'s third field with instrument_serial, so the
    # simulator takes its serial from the bench file (real time, as --simulate runs).
    # The USB serial differs, so a simulator given it instead would fail the check.
    unit = make_unit_config(usb_serial="USB7654", instrument_serial="7654321")
    config = example(tmp_path).model_copy(update={"units": {"supply": unit}})
    built = App(config, simulate=True, boot=time.monotonic)
    sim = built.sims["supply"]
    async with running(built, session):
        await settle(built)
        assert built.workers["supply"].state.health is Health.OK
    assert "*IDN?" in sim.received
    sim.handle(b"*IDN?\n")
    assert sim.next_transfer(1024) == (
        b"Keithley instruments, 2230-30-1, 7654321, 1.15-1.03\n",
        True,
    )


async def test_start_creates_the_state(tmp_path, session):
    config = example(tmp_path / "s")
    clock = FakeClock()
    built = App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        assert (tmp_path / "s").is_dir()
        assert built.journal is not None and built.leases is not None
        assert built.workers["supply"].state.health is Health.OK
        with pytest.raises(ConfigError, match="frozen"):
            built.registry.add(spec_named("bench_late"))
        with pytest.raises(RuntimeError, match="already started"):
            await built.start()


async def test_start_reads_the_journals_incomplete_intents(tmp_path, session, clock):
    """An intent left by an earlier run is kept for bench_status."""
    config = example(tmp_path)
    journal = Journal(tmp_path)
    journal.intent(
        journal.new_op_id(),
        session="old-token",
        label="earlier run",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.1}},
        detail={},
    )
    built = App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        assert [i["label"] for i in built.incomplete] == ["earlier run"]


async def test_an_unreadable_journal_still_starts(tmp_path, session, clock):
    """bench_safe must stay available: a journal whose intents can't be read is a
    notice for bench_status, not a service that won't start."""
    (tmp_path / "intents.jsonl").mkdir()  # reading it fails
    built = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        assert built.incomplete == []
        [notice] = built.notices
        assert "couldn't read the journal's incomplete intents" in notice
        assert built.workers["supply"].state.health is Health.OK


async def test_a_journal_line_nested_too_deeply_still_starts(tmp_path, session, clock):
    """Final review F19 (ledger L84): a corrupted intents line nested past the
    parser's recursion limit is a JournalError, reported like any unreadable journal,
    not a RecursionError that stops start-up."""
    (tmp_path / "intents.jsonl").write_bytes(b"[" * 200_000 + b"]" * 200_000 + b"\n")
    built = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        [notice] = built.notices
        assert "couldn't read the journal's incomplete intents" in notice
        assert "nests too deeply" in notice
        assert built.workers["supply"].state.health is Health.OK


async def test_a_start_reads_nothing_back_from_the_audit_log(
    tmp_path, clock, monkeypatch
):
    """Searching months of commands takes seconds, and every other instrument's first
    line waits for that, until its time is up."""
    (tmp_path / "audit.jsonl").write_text("")
    config = example(tmp_path)
    scope = scope_unit(TekMSO2000Family)
    built = App(
        config.model_copy(update={"units": config.units | {"scope": scope}}),
        simulate=True,
        sims={
            "supply": sim_on(clock),
            "scope": SimMSO2000(serial=scope.instrument_serial, clock=clock.monotonic),
        },
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    read, real = set(), Path.open

    def noted(path, mode="r", *args, **kwargs):
        if "r" in mode:
            read.add(path.name)
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", noted)
    async with running(built):
        await settle(built)
    assert "marks.jsonl" in read and "audit.jsonl" not in read


async def test_fake_time_reaches_the_stack(session, tmp_path):
    clock = FakeClock()
    sim = sim_on(clock)
    built = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    assert built.drivers["supply"].sleep == clock.sleep
    async with running(built, session):
        await settle(built)
        fake_start, real_start = clock.now, time.monotonic()
        async with Client(server=build_server(built), mode="legacy") as c:
            result = await c.call_tool("supply_output_off")
        real = time.monotonic() - real_start
        # The reading waited SETTLE_S and the MEASURE reply's delay in fake time.
        assert clock.now - fake_start >= Keithley2230.SETTLE_S + 0.66
        # Arming measures on the same clock.
        generation = built.workers["supply"].state.generation
        envelope = {"supply": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}}
        built.arming.grant(session.token, "s", envelope, 1, {"supply": generation})
        clock.sleep(61)
        assert built.arming.active(session.token) is None
    assert not result.is_error
    assert real < 1.0


async def test_two_units_of_one_model(session, tmp_path):
    """Units psa and psb, both 2230s: their own tools and their own simulators,
    which the App builds (on real time)."""
    config = BenchConfig(
        units={
            "psa": make_unit_config(name="psa"),
            "psb": make_unit_config(name="psb", instrument_serial="7654321"),
        },
        state_dir=tmp_path,
    )
    built = App(config, simulate=True, boot=time.monotonic)
    assert built.sims["psa"] is not built.sims["psb"]
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            names = {t.name for t in (await c.list_tools()).tools}
            configured = await c.call_tool(
                "psa_configure", {"channels": {"CH1": {"volts": 4.0}}}
            )
    assert {"psa_status", "psb_status", "psa_output_on", "psb_output_on"} <= names
    assert not any(name.startswith("supply_") for name in names)
    assert not configured.is_error
    assert built.sims["psa"].channels["CH1"].volts == 4.0
    assert built.sims["psb"].channels["CH1"].volts != 4.0
    assert set(built.workers) == {"psa", "psb"}


# Construction refusals


def test_a_failing_driver_load_fails_the_app(tmp_path, monkeypatch):
    def broken(config_dir):
        raise ConfigError("drop-in.py: couldn't load it: SyntaxError")

    monkeypatch.setattr("beamfind.app.load_drivers", broken)
    with pytest.raises(ConfigError, match="drop-in.py"):
        App(example(tmp_path), simulate=True)


DROP_IN_2230 = '''\
from beamfind.instruments.keithley2230 import Keithley2230


class Bench2230(Keithley2230):
    """The 2230's driver under another model name, as a drop-in file."""

    model = "dropin2230"
'''


def test_the_app_loads_drop_in_drivers_from_its_drivers_dir(tmp_path):
    """Design 6: drop-in drivers come from ``drivers_dir`` (the daemon passes the
    instruments folder beside the bench file, Task 22); without one there are
    none, and a broken one fails the App."""
    folder = tmp_path / "instruments"
    folder.mkdir()
    (folder / "bench2230.py").write_text(DROP_IN_2230)
    config = BenchConfig(
        units={"psu": make_unit_config(name="psu", driver="dropin2230")},
        state_dir=tmp_path,
    )
    with pytest.raises(ConfigError, match="dropin2230"):
        App(config)
    built = App(config, drivers_dir=folder)
    assert type(built.drivers["psu"]).model == "dropin2230"
    assert built.registry.get("psu_status") is not None
    broken = folder / "broken.py"
    broken.write_text("raise RuntimeError('broken on purpose')\n")
    with pytest.raises(ConfigError, match="broken on purpose") as caught:
        App(config, drivers_dir=folder)
    assert str(broken) in str(caught.value)


def test_a_unit_with_no_driver_fails_the_app(tmp_path):
    config = BenchConfig(
        units={"psu": make_unit_config(name="psu", driver="nosuch")}, state_dir=tmp_path
    )
    with pytest.raises(ConfigError, match="nosuch"):
        App(config)


def test_a_catalog_predicate_the_driver_lacks_fails_the_app(tmp_path, monkeypatch):
    monkeypatch.setattr(
        Keithley2230, "predicates", frozenset({"selected_channel_live"})
    )
    with pytest.raises(ConfigError, match="named_channel_live"):
        App(example(tmp_path))


def test_a_catalog_whose_framing_doesnt_fit_is_refused(tmp_path, monkeypatch):
    """A catalog's replies must fit how its driver's transport frames them: on the
    meter's serial line, where every line gets a prompt, a query read as a plain
    line would wait for a reply that never ends; on a USBTMC link a reply read
    through a prompt would wait for a prompt that never comes. Either is refused as
    the App loads the catalog, naming the form. The shipped catalogs fit."""

    def altered(driver: type[Driver], entry_id: str, reply: str) -> None:
        data = json.loads(driver.catalog_path().read_text())
        [entry] = [entry for entry in data["entries"] if entry["id"] == entry_id]
        entry["query"]["reply"] = reply
        path = tmp_path / driver.catalog_file
        path.write_text(json.dumps(data))
        monkeypatch.setattr(driver, "catalog_path", classmethod(lambda cls: path))

    meter = BenchConfig(
        units={"meter": meter_unit(Fluke45Family)}, state_dir=tmp_path / "state"
    )
    App(meter)
    App(example(tmp_path))
    altered(Fluke45Family, "function.query", "line")
    with pytest.raises(
        ConfigError, match=r"read through its prompt.*function\.query's query form"
    ):
        App(meter)
    altered(Keithley2230, "common.idn", "prompt")
    with pytest.raises(ConfigError, match=r"no prompts to read.*common\.idn's query"):
        App(example(tmp_path))


LONG_DROP_IN = (
    DROP_IN_2230
    + """\
    instructions_paragraph = "Check the local fixture before using this unit. " * 90
"""
)


def test_a_bench_whose_instructions_would_be_cut_fails_the_app(tmp_path):
    """Task 8, Sol's review: Claude Code cuts a server's instructions at 4,096
    characters, which could take a family's safety rules, so an App whose bench's
    drivers' paragraphs would take the instructions past that is refused, like any
    other driver or bench file problem. The refusal gives the total and each
    configured driver's paragraph's length; the package's own drivers fit
    (test_instructions_join_driver_paragraphs_under_budget)."""
    folder = tmp_path / "instruments"
    folder.mkdir()
    (folder / "bench2230.py").write_text(LONG_DROP_IN)
    config = BenchConfig(
        units={
            "supply": make_unit_config(),
            "second": make_unit_config(
                name="second",
                driver="dropin2230",
                usb_serial="7654321",
                instrument_serial="7654321",
            ),
        },
        state_dir=tmp_path / "state",
    )
    long = ("Check the local fixture before using this unit. " * 90).strip()
    # The 2230's alone, then the drop-in's paragraph after a blank line.
    total = len(instructions_for([Keithley2230])) + 1 + len(long) + 1
    assert total >= 4096
    with pytest.raises(ConfigError) as caught:
        App(config, drivers_dir=folder)
    message = str(caught.value)
    assert f"{total:,} characters" in message, message
    assert "4,096" in message
    assert f"the neutral text {len(INSTRUCTIONS):,}" in message, message
    paragraph = len(Keithley2230.instructions_paragraph.strip())
    assert f"keithley2230 (instrument supply) {paragraph:,}" in message, message
    assert f"dropin2230 (instrument second) {len(long):,}" in message, message
    # The same drop-in with the 2230's own paragraph adds nothing: it fits.
    (folder / "bench2230.py").write_text(DROP_IN_2230)
    App(config, drivers_dir=folder)


async def test_a_drop_in_paragraph_over_its_budget_is_a_notice(
    tmp_path, caplog, session
):
    """Task 13b's fix round 3: a configured driver whose paragraph, stripped, is over
    INSTRUCTIONS_PARAGRAPH_LIMIT, on a bench whose joined text still fits under
    Claude Code's cut, doesn't stop the service (bench_safe stays reachable): it is
    a start-up notice in bench_status and a logged warning, naming the class, its
    model, its length and the limit. At the limit after stripping there is none."""
    folder = tmp_path / "instruments"
    folder.mkdir()
    over = " " + "x" * (INSTRUCTIONS_PARAGRAPH_LIMIT + 1) + " "
    (folder / "bench2230.py").write_text(
        DROP_IN_2230 + f"    instructions_paragraph = {over!r}\n"
    )
    config = BenchConfig(
        units={"supply": make_unit_config(driver="dropin2230")},
        state_dir=tmp_path / "state",
    )
    assert len(instructions_for([Keithley2230])) + len(over) < INSTRUCTIONS_LIMIT
    sentence = (
        "Bench2230 (dropin2230)'s instructions_paragraph is 601 characters, and each"
        " family's is at most 600"
    )
    with caplog.at_level(logging.WARNING, logger="beamfind.app"):
        built = App(config, drivers_dir=folder, simulate=True, boot=time.monotonic)
    assert any(sentence in notice for notice in built.notices), built.notices
    assert sentence in caplog.text
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            status = await c.call_tool("bench_status", {})
    assert not status.is_error
    assert sentence in json.dumps(status.structured_content)
    at_limit = " " + "x" * INSTRUCTIONS_PARAGRAPH_LIMIT + " "
    (folder / "bench2230.py").write_text(
        DROP_IN_2230 + f"    instructions_paragraph = {at_limit!r}\n"
    )
    assert App(config, drivers_dir=folder).notices == []


def test_a_bench_over_both_budgets_names_the_overlong_class(tmp_path):
    """Task 13b's fix round 2: when the joined text is over Claude Code's cut and a
    driver's paragraph is over its own budget too, the refusal names both: the
    total and the cut, and the class, its length and the 600 limit."""
    folder = tmp_path / "instruments"
    folder.mkdir()
    (folder / "bench2230.py").write_text(
        DROP_IN_2230 + "    instructions_paragraph = 'x' * 3000\n"
    )
    config = BenchConfig(
        units={"supply": make_unit_config(driver="dropin2230")},
        state_dir=tmp_path / "state",
    )
    with pytest.raises(ConfigError) as caught:
        App(config, drivers_dir=folder)
    message = str(caught.value)
    assert "4,096" in message and "3,000" in message, message
    assert "Bench2230 (dropin2230)'s instructions_paragraph is 3,000 characters" in (
        message
    )
    assert "at most 600" in message, message


class Loady(Driver):
    """A driver whose status tool asks to be loaded upfront."""

    model = "loady"
    reached_by = (Usbtmc(),)
    models = (
        ModelRow(
            "Keithley instruments", "2230-30-1", "2230", True, frozenset({"1.15-1.03"})
        ),
    )
    vid = "05e6"
    catalog_file = "keithley2230.json"
    family_label = Keithley2230.family_label
    checked_text = Keithley2230.checked_text
    untested_sentence = Keithley2230.untested_sentence
    predicates = Keithley2230.predicates

    @tool(name="status", title="Status", effect=Effect.PASSIVE, always_load=True)
    async def status(self, call: CallContext, args: NoArgs) -> Reached:
        """Reads it."""
        return Reached()


def test_a_driver_tool_that_asks_to_load_upfront_fails_the_app(tmp_path, monkeypatch):
    """Global Constraints: alwaysLoad only on bench_status, command_search and a
    unit's capture tool (Task 8), never on a driver's status."""
    monkeypatch.setattr(
        "beamfind.app.load_drivers",
        lambda config_dir: {"keithley2230": Keithley2230, "loady": Loady},
    )
    config = BenchConfig(
        units={"psu": make_unit_config(name="psu", driver="loady")}, state_dir=tmp_path
    )
    with pytest.raises(ConfigError, match="alwaysLoad"):
        App(config)


def test_simulators_only_in_simulate_mode(tmp_path):
    """A test that forgot simulate=True must not open the real instruments."""
    config = example(tmp_path)
    with pytest.raises(ValueError, match="simulate"):
        App(config, sims={"supply": Sim2230()})
    with pytest.raises(ValueError, match="simulate"):
        App(config, sim_state_dir=tmp_path)
    with pytest.raises(ValueError, match="nosuch"):
        App(config, simulate=True, sims={"nosuch": Sim2230()})


# The registry


def spec_named(name: str, *, always_load: bool = False, unit=None) -> ToolSpec:
    async def handler(call, args):
        return Reached()

    return ToolSpec(
        name=name,
        title="T",
        description="D.",
        input_model=NoArgs,
        output_model=Reached,
        effect=Effect.PASSIVE,
        read_only=True,
        always_load=always_load,
        handler=handler,
        unit=unit,
        targets=lambda args: [],
    )


def test_registry_refuses_duplicates_and_late_additions():
    registry = Registry()
    registry.add(spec_named("bench_one"))
    with pytest.raises(ConfigError, match="bench_one"):
        registry.add(spec_named("bench_one"))
    assert registry.get("bench_one").name == "bench_one"
    assert registry.get("bench_two") is None
    registry.freeze()
    with pytest.raises(ConfigError, match="frozen"):
        registry.add(spec_named("bench_two"))
    assert [s.name for s in registry.specs()] == ["bench_one"]


def test_registry_allows_always_load_on_the_two_builtins():
    """Of the built-in tools, only bench_status and command_search load upfront; a
    driver's only for a listed part (test_registry)."""
    registry = Registry()
    registry.add(spec_named("bench_status", always_load=True))
    registry.add(spec_named("command_search", always_load=True))
    for name, unit in (("bench_log", None), ("supply_status", "supply")):
        with pytest.raises(ConfigError, match="alwaysLoad"):
            registry.add(spec_named(name, always_load=True, unit=unit))


def test_registry_refuses_a_builtin_outside_the_reserved_prefixes():
    with pytest.raises(ConfigError, match="reserved"):
        Registry().add(spec_named("supply_extra"))


class LooseArm(BaseModel):
    """An input that would silently drop an argument the user approved."""

    volts_cap: float = 0.0


class LooseInner(BaseModel):
    amps_cap: float = 0.0


class LooseNested(ToolInput):
    inner: LooseInner


class AllowingInput(ToolInput):
    model_config = ConfigDict(extra="allow")


@pytest.mark.parametrize(
    "loose, named",
    [
        (LooseArm, "LooseArm"),
        (LooseNested, "LooseInner"),
        (AllowingInput, "AllowingInput"),
    ],
)
def test_a_builtin_input_that_accepts_unknown_keys_is_refused(loose, named):
    """Review round 1: a built-in tool's input refuses unknown keys, nested models
    included, as a driver's must (Design 9.2): the arguments the user approves are
    the ones the server acts on. Here an ENERGIZE bench_arm."""
    with pytest.raises(TypeError, match=named):
        dataclasses.replace(
            spec_named("bench_arm"),
            input_model=loose,
            effect=Effect.ENERGIZE,
            read_only=False,
        )


def test_registry_lists_tools_sorted_with_their_marks():
    registry = Registry()
    marked = dataclasses.replace(
        spec_named("supply_output_on", unit="supply"),
        effect=Effect.ENERGIZE,
        read_only=False,
    )
    registry.add(marked)
    registry.add(spec_named("bench_status", always_load=True))
    tools = registry.mcp_tools()
    assert [t.name for t in tools] == ["bench_status", "supply_output_on"]
    assert tools[0].meta == {ALWAYS: True}
    assert tools[1].meta == {REQUIRES: True}
    assert tools[1].annotations.read_only_hint is False


# The worker's callbacks


def test_authorize_refuses_an_unapproved_route(tmp_path):
    app = App(example(tmp_path))
    within = {"CH1": ChannelLimit(volts=5.0, amps=0.5)}
    for route, reason in (("none", "wasn't approved"), ("safe", "never commits")):
        with pytest.raises(Refused, match=reason):
            app.authorize(
                Authority("t", "l", route), "supply", 1, Effect.ENERGIZE, within
            )
    app.authorize(Authority("t", "l", "prompt"), "supply", 1, Effect.ENERGIZE, within)
    app.authorize(Authority("t", "l", "prompt"), "supply", 1, Effect.DESTRUCTIVE, {})


@pytest.mark.parametrize(
    "values",
    [
        {"CH1": ChannelLimit(volts=12.001, amps=0.5)},  # bench limit 12 V
        {"CH2": ChannelLimit(volts=1.0, amps=0.2)},  # bench limit 0.1 A
        {"CH4": ChannelLimit(volts=1.0, amps=0.1)},  # no such channel
        {"CH1": ChannelLimit.model_construct(volts=math.nan, amps=0.1)},
        {"CH1": ChannelLimit.model_construct(volts=-1.0, amps=0.1)},
    ],
)
def test_authorize_holds_every_route_to_the_bench_limits(tmp_path, values):
    app = App(example(tmp_path))
    for route in ("prompt", "arming"):
        with pytest.raises(Refused):
            app.authorize(
                Authority("t", "l", route, "g"), "supply", 1, Effect.ENERGIZE, values
            )


def test_authorize_reads_the_resolver(tmp_path):
    """The commit gate bounds each value by the driver's resolver (``ceilings``),
    never by the bench file's numbers itself: a stub resolver giving CH1 1 V
    refuses 2 V, which the file's 12 V would allow."""
    app = App(example(tmp_path))
    driver = app.drivers["supply"]
    driver.ceilings = lambda channel: ChannelLimit(volts=1.0, amps=1.0)
    prompt = Authority("t", "l", "prompt")
    app.authorize(
        prompt, "supply", 1, Effect.ENERGIZE, {"CH1": ChannelLimit(volts=1.0, amps=1.0)}
    )
    with pytest.raises(Refused, match="2 V is above the bench file's limit of 1 V"):
        app.authorize(
            prompt,
            "supply",
            1,
            Effect.ENERGIZE,
            {"CH1": ChannelLimit(volts=2.0, amps=0.1)},
        )


# Each quantity's case, on a channel whose limits are "none", so only its rating
# bounds it: (channel, rating, a value above it, symbol). Volts on CH3, as the
# catalog takes 0 to 30 V and the sim 0 to 6.1 V there: neither masks a check at
# CH3's 6 V, as the catalog's 30 V would at CH1's or CH2's rating. Amps on CH2,
# whose 1.5 A rating is under the catalog's 5 A.
BOUNDS = {
    "volts": ("CH3", 6.0, 6.05, "V"),
    "amps": ("CH2", 1.5, 1.55, "A"),
}


@asynccontextmanager
async def app_with(tmp_path: Path, clock: FakeClock, session, limits: dict):
    """A started App as the ``app`` fixture's, but with the supply's ``limits``."""
    unit = make_unit_config(limits=limits)
    built = App(
        example(tmp_path).model_copy(update={"units": {"supply": unit}}),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


async def _called(c, name: str, arguments: dict) -> tuple[bool, str]:
    result = await c.call_tool(name, arguments)
    return result.is_error, text(result)


def _tried(quantity: str, value: float) -> tuple[str, float, float]:
    """The channel a check of ``quantity`` is tried on, and the volts and amps it
    is tried with: ``value`` for ``quantity``, the other well inside its rating."""
    channel = BOUNDS[quantity][0]
    return (channel, value, 0.1) if quantity == "volts" else (channel, 5.0, value)


async def _configure(built, c, session, quantity, value):
    channel, volts, amps = _tried(quantity, value)
    setpoints = {channel: {"volts": volts, "amps": amps}}
    return await _called(c, "supply_configure", {"channels": setpoints})


async def _output_on(built, c, session, quantity, value):
    channel, volts, amps = _tried(quantity, value)
    sim = built.sims["supply"]
    # The cap off, so the panel's V-set can pass the channel's rating.
    sim.panel_set_vlimit(channel, sim.volts_max[channel], False)
    sim.panel_set(channel, volts=volts, amps=amps)
    expect = {channel: {"volts": volts, "amps": amps}}
    return await _called(
        c,
        "supply_output_on",
        timed({"channels": [channel], "expect": expect, "timer_s": 600}),
    )


async def _live(built, c, session, quantity) -> None:
    """set_live's precondition: the channel on, at 5 V and 0.1 A, as the user
    approved it."""
    inside = 5.0 if quantity == "volts" else 0.1  # so _tried gives 5 V and 0.1 A
    for done in (
        await _configure(built, c, session, quantity, inside),
        await _output_on(built, c, session, quantity, inside),
    ):
        assert not done[0], done
    assert BOUNDS[quantity][0] in built.sims["supply"].live()


async def _set_live(built, c, session, quantity, value):
    channel = BOUNDS[quantity][0]
    held = built.sims["supply"].channels[channel]
    before = {"volts": held.volts, "amps": held.amps}
    arguments = {"channel": channel, quantity: value, "expect_before": before}
    return await _called(c, "supply_set_live", arguments | {"timer_s": 600})


async def _command_set(built, c, session, quantity, value):
    channel, volts, amps = _tried(quantity, value)
    command = f"APPLY {channel},{volts},{amps}"
    return await _called(c, "command_set", {"instrument": "supply", "command": command})


async def _command_live(built, c, session, quantity, value):
    """command_live's own sequence (``_set_sequence`` with ``live``), which runs
    check_limits just before its commit, on APPLY: every 2230 form that energizes
    is refused or internal, so command_live itself never parses one."""
    channel, volts, amps = _tried(quantity, value)
    parsed = parse(built.catalogs["supply"], f"APPLY {channel},{volts},{amps}")
    sequence = command_tools._set_sequence(
        built.drivers["supply"], "supply", parsed, parsed.text, live=True
    )
    try:
        await built.workers["supply"].submit(
            sequence,
            label="command_live",
            authority=Authority(session.token, session.label, "prompt"),
            writes=True,
            deadline_s=30.0,
        )
    except ToolError as e:
        return True, str(e)
    return False, ""


async def _bench_arm(built, c, session, quantity, value):
    channel, volts, amps = _tried(quantity, value)
    envelope = {"supply": {channel: {"volts": volts, "amps": amps}}}
    arguments = {"envelope": envelope, "minutes": 10, "label": f"a grant on {channel}"}
    return await _called(c, "bench_arm", arguments)


async def _authorize(built, c, session, quantity, value):
    channel, volts, amps = _tried(quantity, value)
    try:
        built.authorize(
            Authority(session.token, session.label, "prompt"),
            "supply",
            built.workers["supply"].state.generation,
            Effect.ENERGIZE,
            {channel: ChannelLimit(volts=volts, amps=amps)},
        )
    except Refused as e:
        return True, e.reason
    return False, ""


def _refusal(check: str, quantity: str) -> str:
    """``check``'s own refusal of the value above ``quantity``'s rating."""
    channel, rating, above, symbol = BOUNDS[quantity]
    value = f"{channel}: {above:g} {symbol} is above"
    return {
        "supply_configure": f"configure refused: {value} its limit, {rating} {symbol}",
        "supply_output_on": f"{value} its limit, {rating} {symbol}",
        "supply_set_live": f"{value} its limit, {rating} {symbol}",
        "command_set": f"{value} {channel}'s limit, {rating} {symbol}",
        "command_live": f"{value} {channel}'s limit, {rating} {symbol}",
        "bench_arm": f"supply {value} the bench file's limit of {rating:g} {symbol}",
        "authorize": f"supply {value} the bench file's limit of {rating:g} {symbol}",
    }[check]


# Each check, by the tool or gate it is.
BOUNDED = {
    "supply_configure": _configure,
    "supply_output_on": _output_on,
    "supply_set_live": _set_live,
    "command_set": _command_set,
    "command_live": _command_live,
    "bench_arm": _bench_arm,
    "authorize": _authorize,
}
# The 2230 holds no current setpoint above CH1's or CH2's 1.5 A (the sim's range),
# so output_on, which judges the setpoints it reads, has no amps case.
CASES = [
    (quantity, check)
    for quantity in BOUNDS
    for check in BOUNDED
    if (quantity, check) != ("amps", "supply_output_on")
]


@pytest.mark.usefixtures("set_live_enabled")
@pytest.mark.parametrize(
    ("quantity", "check"), CASES, ids=[f"{q}-{check}" for q, check in CASES]
)
async def test_none_bounds_every_check_by_the_rating(
    tmp_path, clock, session, quantity, check
):
    """§7.3: on a channel whose limits are "none", every check bounds a value by the
    channel's rating, through the one resolver: a value above it is refused by the
    check under test, in its own words, with nothing written; at the rating it
    passes. Volts and amps each."""
    attempt = BOUNDED[check]
    _, rating, above, _ = BOUNDS[quantity]
    none = {"volts": "none", "amps": "none"}
    limits = make_unit_config().limits | {"CH2": none, "CH3": none}
    async with (
        app_with(tmp_path, clock, session, limits) as built,
        connected(built, "legacy", session) as c,
    ):
        sim = built.sims["supply"]
        sim.panel_enable("CH1", False)
        set_up(sim, BOUNDS[quantity][0])
        if check == "supply_set_live":
            await _live(built, c, session, quantity)
        mark, writes = len(sim.received), len(sim.transitions)
        refused, said = await attempt(built, c, session, quantity, above)
        assert refused and _refusal(check, quantity) in said, said
        assert not any(str(above) in message for message in sim.received[mark:])
        assert [t for t in sim.transitions[writes:] if t.origin == "server"] == []
        refused, said = await attempt(built, c, session, quantity, rating)
        assert not refused, said


def test_authorize_needs_an_arming_grant_that_covers_the_values(tmp_path):
    app = App(example(tmp_path), boot=time.monotonic)
    grant = app.arming.grant(
        "t",
        "l",
        {"supply": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}},
        10,
        {"supply": 1},
    )
    armed = Authority("t", "l", "arming", grant.id)
    app.authorize(
        armed, "supply", 1, Effect.ENERGIZE, {"CH1": ChannelLimit(volts=5.0, amps=0.5)}
    )
    with pytest.raises(Refused, match="above the grant"):
        app.authorize(
            armed,
            "supply",
            1,
            Effect.ENERGIZE,
            {"CH1": ChannelLimit(volts=6.0, amps=0.5)},
        )
    with pytest.raises(Refused, match="another session"):
        app.authorize(
            Authority("u", "l", "arming", grant.id),
            "supply",
            1,
            Effect.ENERGIZE,
            {"CH1": ChannelLimit(volts=1.0, amps=0.1)},
        )
    with pytest.raises(Refused, match="no such grant"):
        app.authorize(
            Authority("t", "l", "arming", None),
            "supply",
            1,
            Effect.ENERGIZE,
            {"CH1": ChannelLimit(volts=1.0, amps=0.1)},
        )


async def test_admit_and_finished_follow_the_route(app, session):
    """Route "safe" never claims; any other claims at admission and, if it wrote,
    leaves the automatic lease when it finishes."""
    safe = Authority(session.token, session.label, "safe")
    prompt = Authority(session.token, session.label, "prompt")
    app.admit(safe, "supply", label="bench_safe")
    assert app.leases.snapshot() == []
    app.admit(prompt, "supply", label="supply_configure")
    assert [e["running"] for e in app.leases.snapshot()] == [True]
    app.finished(prompt, "supply", True, label="supply_configure", stimulus_wall=None)
    [lease] = app.leases.snapshot()
    assert lease["holder_id"] == public_id(session.token)
    assert lease["running"] is False
    with pytest.raises(Refused, match="session's token"):
        app.admit(Authority(None, "start-up", "none"), "supply", label="start-up")


def test_session_info_keeps_its_token_out_of_its_repr():
    info = new_session()
    assert info.token not in repr(info)
    assert info.public_id == public_id(info.token)


async def test_no_repr_shows_a_session_token(tmp_path):
    """Ruling R43: a session token is never shown, so no repr or str of what
    carries one contains it: SessionInfo, Authority, CallContext (which holds both)
    and an arming Grant."""
    token = "tok-5f2b9c1e-never-shown"
    info = SessionInfo(token=token, label="session A", connection_id="c1", peer_uid=7)
    authority = Authority(token, "session A", "arming", "grant-1")
    app = App(example(tmp_path), boot=time.monotonic)

    async def no_progress(progress, total, message) -> None:
        return None

    call = CallContext(
        session=info, app=app, authority=authority, report_progress=no_progress
    )
    grant = app.arming.grant(
        token,
        "session A",
        {"supply": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}},
        10,
        {"supply": 1},
    )
    for value in (info, authority, call, grant):
        for shown in (repr(value), str(value), f"{value}", f"{value!r}"):
            assert token not in shown, shown
    # What the reprs still show: enough to tell them apart, without the token.
    assert "session A" in repr(authority) and "arming" in repr(authority)
    assert "session A" in repr(call)
    # Hiding it from the repr changes nothing else: the token is still compared.
    assert authority == Authority(token, "session A", "arming", "grant-1")
    assert authority != Authority("other", "session A", "arming", "grant-1")
    assert authority.session == token and call.authority.session == token


async def test_stop_drains_first_and_refuses_new_calls(example_config, session, clock):
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    await built.start()
    await open_connection(built, session)
    await settle(built)
    assert await built.stop(DRAIN_S) is True
    assert built.draining
    assert built.workers["supply"].draining
    async with Client(server=build_server(built), mode="legacy") as c:
        result = await c.call_tool("supply_status")
    assert result.is_error
    assert text(result) == RESTARTING


def two_supplies(tmp_path, clock: FakeClock) -> App:
    """Units psa and psb, simulated on one fake clock."""
    config = BenchConfig(
        units={
            "psa": make_unit_config(name="psa"),
            "psb": make_unit_config(name="psb", instrument_serial="7654321"),
        },
        state_dir=tmp_path,
    )
    return App(
        config,
        simulate=True,
        sims={"psa": sim_on(clock), "psb": sim_on(clock, serial="7654321")},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )


def new_worker_threads(before: set[threading.Thread]) -> list[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t not in before and t.name.startswith("worker-")
    ]


async def test_a_start_that_fails_part_way_stops_every_worker(
    tmp_path, clock, monkeypatch
):
    """Review round 1: psa's start-up is queued, then psb's can't be; start raises
    that error, and every worker it started is drained and its thread ends, so
    nothing is left half-started."""
    real_initialize = InstrumentWorker.initialize

    def initialize(self) -> None:
        if self.unit.name == "psb":
            raise RuntimeError("psb's start-up couldn't be queued")
        real_initialize(self)

    monkeypatch.setattr(InstrumentWorker, "initialize", initialize)
    built = two_supplies(tmp_path, clock)
    before = set(threading.enumerate())
    with pytest.raises(RuntimeError, match="couldn't be queued"):
        await built.start()
    assert built.draining
    assert set(built.workers) == {"psa", "psb"}
    assert all(worker.draining for worker in built.workers.values())
    await wait_for(lambda: not new_worker_threads(before), timeout=2.0)


@pytest.mark.parametrize("failure", ["returns False", "raises"])
async def test_stop_says_which_units_didnt_finish(
    failure, tmp_path, clock, session, caplog
):
    """Review round 1: stop is False when one worker's stop is False or raises, and
    the service log names that unit and why, and no other."""
    built = two_supplies(tmp_path, clock)
    await built.start()
    await open_connection(built, session)
    await settle(built)
    psb = built.workers["psb"]
    real_stop = psb.stop

    async def failing_stop(drain_s: float) -> bool:
        await real_stop(drain_s)
        if failure == "raises":
            raise RuntimeError("psb's stop failed")
        return False  # as if a committed sequence were still running

    psb.stop = failing_stop
    caplog.set_level("WARNING", logger="beamfind.app")
    assert await built.stop(DRAIN_S) is False
    assert list(built.unfinished) == ["psb"]  # each unit's reason, for the daemon
    records = [r for r in caplog.records if r.name == "beamfind.app"]
    assert not [r for r in records if r.getMessage().startswith("psa:")]
    [record] = [r for r in records if r.getMessage().startswith("psb:")]
    assert record.levelname == "ERROR"
    if failure == "raises":
        assert "couldn't stop" in record.getMessage()
        assert record.exc_info is not None  # with its traceback
    else:
        assert "didn't finish" in record.getMessage()


async def test_stop_before_start_is_harmless(example_config):
    built = App(example_config, simulate=True)
    assert await built.stop(0.0) is True


async def test_stop_refuses_a_bad_drain_time(example_config):
    built = App(example_config, simulate=True)
    for bad in (math.nan, math.inf, -1.0):
        with pytest.raises(ValueError):
            await built.stop(bad)


async def test_bench_status_reads_cached_state(app, session):
    sim = app.sims["supply"]
    mark = len(sim.received)
    async with Client(server=build_server(app), mode="legacy") as c:
        result = await c.call_tool("bench_status")
    assert not result.is_error
    [unit] = result.structured_content["units"]
    assert (unit["name"], unit["health"]) == ("supply", "ok")
    assert sim.received[mark:] == []  # no instrument I/O
