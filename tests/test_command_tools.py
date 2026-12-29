"""The direct-command tools (Task 20): command_search, command_query, command_set and
command_live.

They run as the server runs them: through the SDK's in-memory ``Client`` over an App
in simulate mode on one fake clock (``test_server``'s fixtures), against a Sim2230
with 10 Ω on CH1. The 2230's catalog has no ENERGIZE form a direct command may send,
nor an unverified query it would otherwise send, so those paths also run against a
fake driver on a catalog made from ``tests/catalog/mini.json`` (``fake_app``).

Each test cites where its behaviour comes from: the brief (plan Task 20), a ruling
(the ledger's R-numbers), or the design.
"""

import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import ClassVar

import jsonschema
import pytest
import test_server as srv
from conftest import (
    LIMITS_2220,
    WIRING_2220,
    FakeClock,
    ScriptedDevice,
    make_unit_config,
)
from mcp import Client
from scope.bench import scope_bench  # noqa: F401 - bench fixture
from test_server import (
    INTERNAL,
    new_session,
    open_connection,
    running,
    settle,
    text,
)

from beamfind import command_tools
from beamfind.app import App
from beamfind.catalog.index import load_index, query_words
from beamfind.catalog.model import ArgType, Catalog, Form, load_catalog
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, parse, render
from beamfind.command_tools import classify
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.instruments.base import SUMMARY_MAX, Driver, ModelRow, ToolError
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.server import build_server
from beamfind.sim.keithley2230 import Sim2230
from beamfind.transports.open import Usbtmc
from beamfind.workers import Health

pytestmark = pytest.mark.anyio

# test_server's fixtures: the example bench, simulated on a fake clock and started,
# with the session's connection open.
app = srv.app
session = srv.session
clock = srv.clock
example_config = srv.example_config

TESTS = Path(__file__).resolve().parent
MINI = TESTS / "catalog" / "mini.json"
PON_REASON = "never sent on any model: on fw 1.15-1.03"
FRAMING = ("SYSTEM:REMOTE", "*CLS", "INSTRUMENT:SELECT CH", "SYSTEM:LOCAL")
# The queries the bench saw answered in local mode (rulings R33 and R34): every other
# query may wedge the 2230 there.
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


# Helpers


def query(unit: str, command: str) -> dict:
    return {"instrument": unit, "command": command}


def panel_on(sim: Sim2230, *channels: str) -> None:
    """Enable ``channels`` and press Output, from the front panel."""
    for channel in channels:
        sim.panel_enable(channel, True)
    if not sim.master:
        sim.panel_press_output()


def writes(messages: list[str]) -> list[str]:
    return [m for m in messages if "?" not in m]


async def call(app: App, name: str, arguments: dict):
    async with Client(server=build_server(app), mode="legacy") as c:
        return await c.call_tool(name, arguments)


async def listed(app: App) -> dict:
    async with Client(server=build_server(app), mode="legacy") as c:
        return {t.name: t for t in (await c.list_tools()).tools}


class ModeRecordingSim(Sim2230):
    """A Sim2230 that records each message with whether it arrived in remote mode."""

    def __init__(self, *args, **kwargs) -> None:
        self.modes: list[tuple[str, bool]] = []
        super().__init__(*args, **kwargs)

    def handle(self, message: bytes) -> None:
        self.modes.append((message.decode("latin-1").removesuffix("\n"), self.remote))
        super().handle(message)


@pytest.fixture
async def mode_app(example_config, session, clock):
    """The example bench whose simulated supply records each message's mode."""
    sim = ModeRecordingSim(loads={"CH1": 10.0}, clock=clock.monotonic)
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


# The fake driver and its catalog (brief: command_live's path is tested with
# tests/catalog/mini.json and a fake driver)


def fake_catalog() -> dict:
    """mini.json, with verified queries required (each of its queries verified but
    SYSTEM:VERSION?), plus *IDN?, two ENERGIZE forms a direct command may send (BOOST,
    refused while the selected channel is live, and KICK, which names a channel), and
    a DESTRUCTIVE one (*RST)."""
    data = json.loads(MINI.read_text())
    data["model"] = "fake"
    data["queries_require_verification"] = True
    for entry in data["entries"]:
        if "query" in entry:
            entry["query"]["verified_on_bench"] = "test"
    data["entries"] += [
        {
            "id": "common.idn",
            "header": "*IDN?",
            "page": "9-1",
            "group": "Common",
            "description": "Queries the identity.",
            "pattern": "*IDN",
            "query": {
                "wire": "*IDN?",
                "effect": "PASSIVE",
                "reply": "line",
                "verified_on_bench": "test",
            },
        },
        {
            "id": "source.boost",
            "header": "[SOURce:]BOOSt",
            "page": "9-2",
            "group": "Source",
            "description": "Raises the selected channel's output at once, in μV steps.",
            "pattern": "[SOURce:]BOOSt",
            "set": {
                "wire": "BOOST",
                "effect": "ENERGIZE",
                "args": [
                    {
                        "name": "volts",
                        "type": "number",
                        "unit": "V",
                        "min": 0,
                        "max": 30,
                        "safety": True,
                    }
                ],
                "refuse_when": {"selected_channel_live": "the selected channel is on"},
            },
        },
        {
            "id": "common.rst",
            "header": "*RST",
            "page": "9-3",
            "group": "Common",
            "description": "Resets the instrument.",
            "pattern": "*RST",
            "set": {"wire": "*RST", "effect": "DESTRUCTIVE"},
        },
        {
            "id": "source.kick",
            "header": "[SOURce:]KICK",
            "page": "9-5",
            "group": "Source",
            "description": "Pulses the named channel's output at once.",
            "pattern": "[SOURce:]KICK",
            "set": {
                "wire": "KICK",
                "effect": "ENERGIZE",
                "args": [
                    {
                        "name": "channel",
                        "type": "channel",
                        "values": ["CH1", "CH2", "CH3"],
                    }
                ],
            },
        },
        {
            "id": "system.version",
            "header": "SYSTem:VERSion?",
            "page": "9-4",
            "group": "System",
            "description": "Queries the SCPI version.",
            "pattern": "SYSTem:VERSion",
            "query": {"wire": "SYSTEM:VERSION?", "effect": "PASSIVE", "reply": "line"},
        },
    ]
    return data


# What the catalog's file only lists as refused
LISTED = {
    "refused": "it cuts the network: see <unit>_status",
    "commands": ["LXI:RESet"],
}


# The index beside it: every catalog header, plus one the catalog lacks.
NOT_IN_CATALOG = "MEASure:FREQuency?"


def fake_index(catalog: dict) -> list[dict]:
    entries = [
        {"header": e["header"], "group": e["group"], "page": e["page"]}
        for e in catalog["entries"]
    ]
    entries.append({"header": "LXI:RESet", "group": "Rest", "page": "9-8"})
    return entries + [{"header": NOT_IN_CATALOG, "group": "Measure", "page": "9-9"}]


class FakeMini(Driver):
    """A driver on the fake catalog: its hooks record their calls in ``calls``;
    ``live`` is what live_predicates establishes; ``found`` is what begin_write finds
    from before the call; check_limits refuses volts above CH1's bench limit;
    ``errors`` is what collect_errors reads; with ``fail_snapshot_in`` set to n, the
    nth snapshot from then on raises ToolError; check_parsed records each command's
    text in ``checked`` and refuses one naming CH3, as a two-channel model would."""

    model = "fake"
    reached_by = (Usbtmc(),)
    models = (ModelRow("Fake", "Mini", "5678", True, frozenset({"1.0"})),)
    vid = "1234"
    catalog_file = "fake.json"
    family_label = "fake"
    checked_text = "a Mini on firmware 1.0"
    untested_sentence = "It should work."
    predicates = frozenset({"selected_channel_live"})
    folder: ClassVar[Path] = TESTS  # set to the test's own folder

    @classmethod
    def catalog_path(cls) -> Path:
        return cls.folder / cls.catalog_file

    def __init__(self, unit, *, sleep=time.sleep) -> None:
        super().__init__(unit, sleep=sleep)
        self.calls: list[str] = []
        self.live: dict = {"selected_channel_live": False}
        self.found: list[str] = []
        self.errors: list[str] = []
        self.fail_snapshot_in: int | None = None
        self.checked: list[str] = []

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self.checked.append(parsed.text)
        if parsed.args.get("channel") == "CH3":
            raise ToolError("the fake has only CH1 and CH2", unit=self.unit.name)

    def begin_write(self, ctx, *, turning_off: bool = False) -> list[str]:
        self.calls.append(f"begin_write(turning_off={turning_off})")
        return list(self.found)

    def end_write(self, ctx) -> None:
        self.calls.append("end_write")

    def live_predicates(self, ctx, parsed: ParsedCommand) -> dict:
        self.calls.append("live_predicates")
        return dict(self.live)

    def check_limits(self, ctx, parsed: ParsedCommand) -> None:
        self.calls.append("check_limits")
        volts = parsed.args.get("volts")
        if volts is not None and volts > self.unit.limits["CH1"]["volts"]:
            raise ToolError(f"{volts} V is above CH1's limit", unit=self.unit.name)

    def before_direct(self, ctx, parsed: ParsedCommand) -> None:
        self.calls.append("before_direct")

    def snapshot(self, ctx) -> dict:
        self.calls.append("snapshot")
        if self.fail_snapshot_in is not None:
            self.fail_snapshot_in -= 1
            if self.fail_snapshot_in == 0:
                self.fail_snapshot_in = None
                raise ToolError("the state couldn't be read", unit=self.unit.name)
        return {"volts": float(ctx.query("source.voltage"))}

    def collect_errors(self, ctx) -> list[str]:
        self.calls.append("collect_errors")
        return list(self.errors)


SCRIPT = {
    b"*IDN?\n": [(b"Fake,Mini,1234567,1.0\n", True)],
    b"VOLTAGE?\n": [(b"1.5\n", True)],
    b"INSTRUMENT:COMBINE?\n": [(b"NONE\n", True)],
    b"SYSTEM:VERSION?\n": [(b"1999.0\n", True)],
}


@pytest.fixture
async def fake_app(tmp_path, monkeypatch, session):
    """A started App with one unit, ``fake``, on FakeMini over a ScriptedDevice, its
    catalog and index written to tmp_path."""
    catalog = fake_catalog()
    whole = catalog | {"entries": [*catalog["entries"], LISTED]}
    (tmp_path / "fake.json").write_text(json.dumps(whole))
    (tmp_path / "fake.index.json").write_text(json.dumps(fake_index(catalog)))
    monkeypatch.setattr(FakeMini, "folder", tmp_path)
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda config_dir: {"fake": FakeMini}
    )
    clock = FakeClock()
    config = BenchConfig(
        units={"fake": make_unit_config(name="fake", driver="fake")},
        state_dir=tmp_path / "state",
    )
    built = App(
        config,
        simulate=True,
        sims={"fake": ScriptedDevice(SCRIPT, clock=clock.monotonic)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


def received(app: App) -> list[bytes]:
    return list(app.sims["fake"].received)


# Registration (Global Constraints; Design 7.2)


async def test_the_tools_and_their_marks(app):
    tools = await listed(app)
    specs = {s.name: s for s in app.registry.specs()}
    assert {"command_search", "command_query", "command_set", "command_live"} <= set(
        tools
    )
    assert specs["command_search"].effect is Effect.PASSIVE
    assert specs["command_query"].effect is Effect.PASSIVE
    assert specs["command_set"].effect is Effect.CONFIGURE
    assert specs["command_live"].effect is Effect.ENERGIZE
    assert tools["command_search"].meta == {"anthropic/alwaysLoad": True}
    assert tools["command_live"].meta == {"anthropic/requiresUserInteraction": True}
    for name in ("command_query", "command_set"):
        assert not tools[name].meta, name
    # The units a call writes, for the lease check: the unit named, for the writing
    # tools only (ruling R44's targets).
    for name, targets in (
        ("command_search", []),
        ("command_query", []),
        ("command_set", ["supply"]),
        ("command_live", ["supply"]),
    ):
        spec = specs[name]
        args = spec.input_model.model_validate(
            {"instrument": "supply", "query": "volt"}
            if name == "command_search"
            else query("supply", "VOLT 1")
        )
        assert spec.targets(args) == targets, name


async def test_descriptions_name_no_instrument(app):
    """Direct commands serve every family, so their descriptions, input and
    output field descriptions and examples name none. Each family's rules
    appear in its driver's paragraph of the server instructions and in its
    catalog's reasons."""
    tools = await listed(app)
    family = re.compile(r"2220|2230|Keithley|supply", re.IGNORECASE)
    for name in ("command_search", "command_query", "command_set", "command_live"):
        tool = tools[name]
        for part, words in (
            ("description", tool.description),
            ("input", json.dumps(tool.input_schema, ensure_ascii=False)),
            ("output", json.dumps(tool.output_schema, ensure_ascii=False)),
        ):
            assert family.findall(words) == [], (name, part)


async def test_commands_are_parsed_with_the_workers_own_catalog(app):
    """Ledger carry from Task 11: the worker refuses a command parsed against another
    Catalog object, so the tools parse with the one the App gave the worker."""
    assert app.workers["supply"]._catalog is app.catalogs["supply"]
    result = await call(app, "command_query", query("supply", "*IDN?"))
    assert not result.is_error, text(result)


async def test_inputs_refuse_unknown_keys(app):
    """A tool input model subclasses ToolInput: extra keys are refused."""
    for name, arguments in (
        ("command_search", {"instrument": "supply", "query": "volt", "extra": 1}),
        ("command_query", {"instrument": "supply", "command": "*IDN?", "extra": 1}),
        ("command_set", {"instrument": "supply", "command": "VOLT 1", "extra": 1}),
    ):
        result = await call(app, name, arguments)
        assert result.is_error and "invalid arguments" in text(result), name


async def test_unknown_unit_refused(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    for name, arguments in (
        ("command_search", {"instrument": "nosuch", "query": "volt"}),
        ("command_query", query("nosuch", "*IDN?")),
        ("command_set", query("nosuch", "VOLT 1")),
    ):
        result = await call(app, name, arguments)
        assert result.is_error, name
        assert "isn't in the bench file" in text(result), name
        assert "supply" in text(result), name
    assert sim.received[mark:] == []


@pytest.mark.parametrize("unit", ["Supply", "s", "supply!", "a" * 17, "1supply", ""])
async def test_unit_names_are_checked_before_anything_else(app, unit):
    """Check the instrument name against the required pattern before the
    server checks the lease."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    for name, arguments in (
        ("command_search", {"instrument": unit, "query": "volt"}),
        ("command_query", query(unit, "*IDN?")),
        ("command_set", query(unit, "VOLT 1")),
        ("command_live", query(unit, "VOLT 1")),
    ):
        result = await call(app, name, arguments)
        assert result.is_error and "invalid arguments" in text(result), name
    assert sim.received[mark:] == []
    assert app.journal.operations() == []


# command_search (brief; ledger carry from Task 7)


async def test_command_search_shows_status_without_parsing(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    trigger = await call(
        app, "command_search", {"instrument": "supply", "query": "trigger"}
    )
    assert not trigger.is_error, text(trigger)
    hits = {hit["header"]: hit for hit in trigger.structured_content["hits"]}
    [trg] = hits["*TRG"]["forms"]
    assert trg["status"] == "refused"
    assert trg["kind"] == "set"
    assert trg["effect"] == "ENERGIZE"
    assert "triggered levels aren't available" in trg["reason"]
    assert trg["tool"] is None
    # A command's text is only words to it: nothing is parsed.
    words = await call(
        app, "command_search", {"instrument": "supply", "query": "OUTP ON;"}
    )
    assert not words.is_error, text(words)
    assert words.structured_content["words"] == ["outp", "on"]
    headers = [hit["header"] for hit in words.structured_content["hits"]]
    assert "[SOURce:]OUTPut[:STATe][:ALL]" in headers
    # It sends nothing to any device.
    assert sim.received[mark:] == []


async def test_command_search_reads_the_index_beside_the_catalog(fake_app):
    """Hits come from driver.index_path()'s entries, joined with the catalog by header
    for each form's status."""
    result = await call(
        fake_app,
        "command_search",
        {"instrument": "fake", "query": "boost version frequency"},
    )
    assert not result.is_error, text(result)
    hits = {hit["header"]: hit for hit in result.structured_content["hits"]}
    assert set(hits) == {"[SOURce:]BOOSt", "SYSTem:VERSion?", NOT_IN_CATALOG}
    # Each hit carries the catalog's own description; null when it has no entry.
    assert hits["SYSTem:VERSion?"]["description"] == "Queries the SCPI version."
    assert hits[NOT_IN_CATALOG]["description"] is None
    assert "summary" not in hits["SYSTem:VERSion?"]
    [boost] = hits["[SOURce:]BOOSt"]["forms"]
    assert (boost["status"], boost["tool"], boost["effect"]) == (
        "executable",
        "command_live",
        "ENERGIZE",
    )
    assert boost["wire"] == "BOOST"
    assert boost["refused_while"] == ["the selected channel is on"]
    assert [a["name"] for a in boost["args"]] == ["volts"]
    assert hits["[SOURce:]BOOSt"]["pattern"] == "[SOURce:]BOOSt"
    [version] = hits["SYSTem:VERSion?"]["forms"]
    assert version["status"] == "unverified"
    assert "verified on the bench" in version["reason"]
    missing = hits[NOT_IN_CATALOG]
    assert missing["forms"] == [] and missing["pattern"] is None
    assert "isn't in the catalog" in missing["refused"]
    # Every status appears across the catalog.
    everything = await call(
        fake_app,
        "command_search",
        {"instrument": "fake", "query": "output voltage key", "limit": 10},
    )
    statuses = {
        form["status"]
        for hit in everything.structured_content["hits"]
        for form in hit["forms"]
    }
    assert {"executable", "internal", "refused"} <= statuses
    tools = await listed(fake_app)
    for found in (result, everything):
        jsonschema.validate(
            found.structured_content, tools["command_search"].output_schema
        )


async def test_command_search_shows_a_listed_command_with_its_reason(fake_app):
    """Its reason is searched too, but after everything else."""
    found = await call(
        fake_app, "command_search", {"instrument": "fake", "query": "network boost"}
    )
    first, reset = found.structured_content["hits"]
    assert first["header"] == "[SOURce:]BOOSt"
    assert reset == {
        "header": "LXI:RESet",
        "page": "9-8",
        "group": "Rest",
        "description": None,
        "pattern": None,
        "infixes": {},
        "refused": "it cuts the network: see fake_status",
        "forms": [],
    }
    # The short form says that it's refused, and the notes come with it alone too.
    many = found.structured_content | {"hits": [reset] * 15}
    short = command_tools.SearchResult.model_validate(many).summary()
    assert short.count('"refused":true') == 15
    fake_app.catalogs["fake"].notes = "Ask first."
    alone = await call(
        fake_app, "command_search", {"instrument": "fake", "query": "network"}
    )
    assert alone.structured_content["catalog_notes"] == "Ask first."


# What every 2230 direct command goes out with: the catalog's notes (Task 13b's fix
# round, replacing what the supply's paragraph of the server's instructions said).
FRAMING_NOTES = (
    "Direct commands, queries too, go out in remote mode, and the panel is handed"
    " back as it was, selection included. VOLTage and CURRent act on its selected"
    " channel; APPLy names one. Each clears the status registers and error queue"
    " (*CLS), so errors already queued are reported as found before the call."
)


@pytest.mark.parametrize(
    ("words", "header", "tool"),
    [("*IDN", "*IDN?", "command_query"), ("APPLy", "[SOURce:]APPly", "command_set")],
)
async def test_command_search_shows_the_catalogs_notes_once(app, words, header, tool):
    """Task 13b's fix round: an ordinary lookup, the search the instructions ask
    for before a direct command, gives the unit's catalog's notes, once for the
    result: on the 2230, how its framing treats every direct command."""
    assert app.catalogs["supply"].notes == FRAMING_NOTES
    result = await call(app, "command_search", {"instrument": "supply", "query": words})
    assert not result.is_error, text(result)
    content = result.structured_content
    hit = next(h for h in content["hits"] if h["header"] == header)
    assert any(form["tool"] == tool for form in hit["forms"])
    assert content["catalog_notes"] == FRAMING_NOTES
    assert text(result).count(FRAMING_NOTES) == 1  # the summary shows them too
    assert all("catalog_notes" not in h for h in content["hits"])
    tools = await listed(app)
    jsonschema.validate(content, tools["command_search"].output_schema)


async def test_command_search_shows_no_notes_without_a_catalog_hit(app, fake_app):
    """A catalog without notes gives none; nor does a search with no hit in the
    catalog, which has no form for them to cover."""
    assert fake_app.catalogs["fake"].notes is None
    result = await call(
        fake_app, "command_search", {"instrument": "fake", "query": "boost version"}
    )
    assert not result.is_error, text(result)
    assert result.structured_content["catalog_notes"] is None
    nothing = await call(
        app, "command_search", {"instrument": "supply", "query": "xyzzy plugh"}
    )
    assert not nothing.is_error, text(nothing)
    assert nothing.structured_content["hits"] == []
    assert nothing.structured_content["catalog_notes"] is None


@pytest.fixture
async def psu_app(tmp_path, session, clock):
    """The example supply under another name, psu, simulated and started."""
    config = BenchConfig(
        units={"psu": make_unit_config(name="psu")}, state_dir=tmp_path / "state"
    )
    built = App(
        config,
        simulate=True,
        sims={"psu": srv.sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


async def test_reasons_name_the_units_own_tools(psu_app):
    """Task 13b's fix round: a reason that names a unit's tool names this unit's,
    in the search and in the refusal, on a supply named psu."""
    tools = await listed(psu_app)
    assert {"psu_set_live", "psu_output_on", "psu_setup_save"} <= set(tools)
    hits = {}
    for words in ("APPLy", "output state", "*SAV"):
        found = await call(
            psu_app, "command_search", {"instrument": "psu", "query": words}
        )
        assert not found.is_error, text(found)
        hits |= {hit["header"]: hit for hit in found.structured_content["hits"]}
    shown = json.dumps(hits)
    assert "supply_" not in shown and "<unit>" not in shown
    [apply] = hits["[SOURce:]APPly"]["forms"]
    assert apply["refused_while"] == ["that channel is on: use psu_set_live"]
    assert "use psu_output_on, psu_output_off or psu_configure" in shown
    assert "use psu_setup_save" in shown
    # The refusals.
    panel_on(psu_app.sims["psu"], "CH1")
    for command, reason in (
        ("APPL CH1,5,0.1", "that channel is on: use psu_set_live"),
        ("VOLT 5", "the selected channel is on: use psu_set_live"),
        ("OUTP OFF", "use psu_output_on, psu_output_off or psu_configure"),
    ):
        refused = await call(psu_app, "command_set", query("psu", command))
        assert refused.is_error, command
        assert reason in text(refused), text(refused)
        assert "supply_" not in text(refused) and "<unit>" not in text(refused)


@pytest.fixture
def psu_with_refusals(tmp_path, monkeypatch, session, clock):
    """A factory for the example supply, named psu, on a copy of the 2230 catalog
    whose ``refused`` reasons name its tools with <unit>: SYSTem:VERSion? refused at
    the entry or at the form (its description names one too), DISPlay's set form,
    and MEASure:VOLTage?, which the driver's own status sends."""

    @asynccontextmanager
    async def build(level: str):
        data = json.loads(Keithley2230.catalog_path().read_text())
        entries = {entry["id"]: entry for entry in data["entries"]}
        version = entries["system.version"]
        (version if level == "entry" else version["query"])["refused"] = (
            "use <unit>_status"
        )
        entries["display.state"]["set"]["refused"] = "use <unit>_configure instead"
        version["description"] += " <unit>_status reads the firmware."
        entries["measure.voltage"]["query"]["refused"] = (
            "use <unit>_preview_output_on for setpoints"
        )
        path = tmp_path / "keithley2230.json"
        path.write_text(json.dumps(data))
        index = Keithley2230.index_path()
        monkeypatch.setattr(Keithley2230, "catalog_path", classmethod(lambda _: path))
        monkeypatch.setattr(Keithley2230, "index_path", classmethod(lambda _: index))
        config = BenchConfig(
            units={"psu": make_unit_config(name="psu")}, state_dir=tmp_path / "state"
        )
        built = App(
            config,
            simulate=True,
            sims={"psu": srv.sim_on(clock)},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        async with running(built, session):
            await settle(built)
            yield built

    return build


@pytest.mark.parametrize("level", ["entry", "form"])
async def test_refused_reasons_name_the_units_own_tools(psu_with_refusals, level):
    """Task 13b's fix round 2: a ``refused`` reason that names a unit's tool as
    <unit>_... names this unit's on every path that shows it: command_search,
    command_query's and command_set's refusals (the parser's), and the worker's
    refusal of a form the driver's own tool sends. No tool result holds <unit>,
    and nothing refused is sent."""
    results = []
    async with psu_with_refusals(level) as built:
        sim = built.sims["psu"]
        async with Client(server=build_server(built), mode="legacy") as c:

            async def run(name: str, arguments: dict):
                result = await c.call_tool(name, arguments)
                results.append(result)
                return result

            tools = {tool.name for tool in (await c.list_tools()).tools}
            assert {"psu_status", "psu_configure", "psu_preview_output_on"} <= tools
            found = await run(
                "command_search", {"instrument": "psu", "query": "SYST:VERS"}
            )
            hit = next(
                h
                for h in found.structured_content["hits"]
                if h["header"] == "SYSTem:VERSion?"
            )
            [form] = hit["forms"]
            assert form["reason"] == "use psu_status"
            assert hit["description"].endswith(" psu_status reads the firmware.")
            if level == "entry":
                assert hit["refused"] == "use psu_status"
            mark = len(sim.received)
            for tool, command, reason in (
                ("command_query", "SYST:VERS?", "use psu_status"),
                ("command_set", "DISP 1", "use psu_configure instead"),
            ):
                refused = await run(tool, query("psu", command))
                assert refused.is_error, command
                assert reason in text(refused), text(refused)
            assert sim.received[mark:] == []
            status = await run("psu_status", {})
            assert status.is_error
            assert "use psu_preview_output_on for setpoints" in text(status), text(
                status
            )
    shown = [
        json.dumps([c.model_dump() for c in r.content])
        + json.dumps(r.structured_content)
        for r in results
    ]
    assert not [t for t in shown if "<unit>" in t]


async def test_a_commands_own_text_is_never_renamed(app):
    """Task 13b's fix round 3: only the catalog's own text has <unit> replaced
    with the unit's name. What the caller typed, echoed in a refusal, is shown as
    typed."""
    for command, words in (
        ("VOLT <unit>", "volts: '<unit>' isn't a plain decimal number"),
        ("<unit>_set_live", "not catalogued yet: <unit>_set_live"),
    ):
        result = await call(app, "command_set", query("supply", command))
        assert result.is_error, command
        assert words in text(result), text(result)
        assert "'supply'" not in text(result) and "supply_set_live" not in text(result)


def test_command_search_describes_the_catalog_description():
    """The index keeps no text of the manual's; each hit's description is the
    catalog's own."""
    description = command_tools.DESCRIPTIONS["command_search"]
    assert "the catalog's own description" in description
    assert "and description" not in description
    field = command_tools.SearchHit.model_fields["description"].description
    assert "catalog" in field and "null" in field
    query = command_tools.SearchArgs.model_fields["query"].description
    assert "catalog's descriptions" in query


async def test_command_search_finds_a_word_only_in_a_catalog_description(app):
    """The index holds only facts (header, group and page), so a word in the catalog's
    own description, and in no header or group, still finds the command: here a word
    from *CLS's description."""
    catalog = app.catalogs["supply"]
    description = next(e.description for e in catalog.entries if e.header == "*CLS")
    index = load_index(app.drivers["supply"].index_path())
    names = [field.casefold() for e in index for field in (e.header, e.group)]
    word = next(
        w for w in query_words(description) if not any(w in name for name in names)
    )
    found = await call(
        app, "command_search", {"instrument": "supply", "query": word, "limit": 10}
    )
    assert not found.is_error, text(found)
    hits = {hit["header"]: hit for hit in found.structured_content["hits"]}
    assert hits["*CLS"]["description"] == description


async def test_command_search_keeps_non_ascii_letters(fake_app):
    """Ledger carry from Task 7: "μV" was split into "v", which matches nearly every
    entry. Words keep their non-ASCII letters."""
    micro = await call(
        fake_app, "command_search", {"instrument": "fake", "query": "μV"}
    )
    assert micro.structured_content["words"] == ["μv"]
    # Only the entry whose catalog description says "μV".
    assert [h["header"] for h in micro.structured_content["hits"]] == ["[SOURce:]BOOSt"]


async def test_command_search_ignores_short_words(app):
    """Ledger carry from Task 7: any one-letter word matched nearly every entry.
    Words shorter than 2 characters are left out."""
    short = await call(app, "command_search", {"instrument": "supply", "query": "v a"})
    assert short.structured_content["words"] == []
    assert short.structured_content["hits"] == []
    assert any("2 letters or digits" in n for n in short.structured_content["notes"])
    plain = await call(
        app, "command_search", {"instrument": "supply", "query": "limit"}
    )
    padded = await call(
        app, "command_search", {"instrument": "supply", "query": "a limit"}
    )
    assert padded.structured_content["hits"] == plain.structured_content["hits"]


async def test_command_search_finds_the_micro_sign_as_mu(fake_app):
    """Task 20's review: keyboards type U+00B5 MICRO SIGN (macOS Option-M), and the
    catalog has U+03BC GREEK SMALL LETTER MU; case folding makes them one."""
    query = {"instrument": "fake", "query": "μV"}
    greek = await call(fake_app, "command_search", query)
    micro = await call(fake_app, "command_search", query | {"query": "µV"})
    assert micro.structured_content["words"] == ["μv"]
    assert micro.structured_content["hits"] == greek.structured_content["hits"]
    assert [h["header"] for h in micro.structured_content["hits"]] == ["[SOURce:]BOOSt"]


async def test_command_search_lists_the_2230s_arguments_as_before(app):
    """Plan 2 Task 1's review (Sol): an argument's nr3 is left out unless it is set,
    so the 2230's results don't grow. Writing "nr3": false took this search past
    SUMMARY_MAX, to the compact form, which leaves the arguments out. Two hits, since
    Task 13b's fix round added the catalog's notes to every result with a hit."""
    result = await call(
        app, "command_search", {"instrument": "supply", "query": "parallel", "limit": 2}
    )
    assert not result.is_error, text(result)
    summary = json.loads(text(result))
    assert "more" not in summary  # the compact form's pointer to the structured result
    forms = [form for hit in summary["hits"] for form in hit["forms"]]
    assert any(form["args"] for form in forms)
    assert "nr3" not in text(result)
    assert "nr3" not in json.dumps(result.structured_content)


async def test_command_search_limit(app):
    result = await call(
        app, "command_search", {"instrument": "supply", "query": "voltage", "limit": 3}
    )
    assert len(result.structured_content["hits"]) == 3
    for limit in (0, 11):
        refused = await call(
            app,
            "command_search",
            {"instrument": "supply", "query": "volt", "limit": limit},
        )
        assert refused.is_error and "invalid arguments" in text(refused)


def test_search_status_agrees_with_the_gates():
    """What command_search calls executable, with its tool, is exactly what that tool
    accepts, and no other tool does; for every form in the 2230's catalog and the fake
    catalog, and the fake catalog with a set form that answers and a raw form."""
    answering = fake_catalog()
    answering["entries"] += ANSWERING_ENTRIES
    for catalog in (
        load_catalog(Keithley2230.catalog_path()),
        load_catalog_from(fake_catalog()),
        load_catalog_from(answering),
    ):
        for entry in catalog.entries:
            for kind in ("set", "query"):
                form = getattr(entry, kind)
                if form is None:
                    continue
                parsed = ParsedCommand(entry, kind, form, {}, form.wire)
                status, reason, tool = classify(catalog, entry, kind, form)
                assert (reason is None) is (status == "executable"), entry.id
                for name in command_tools.DIRECT_TOOLS:
                    try:
                        command_tools.check_form(name, catalog, parsed)
                        accepted = True
                    except ToolError:
                        accepted = False
                    assert accepted is (status == "executable" and tool == name), (
                        entry.id,
                        kind,
                        name,
                    )


def load_catalog_from(data: dict):
    from beamfind.catalog.model import Catalog

    return Catalog.model_validate(data)


# A set form that answers (a request) and a raw form, as Plan 2's scope has them.
ANSWERING_ENTRIES = [
    {
        "id": "image.capture",
        "header": "HARDCopy",
        "page": "test",
        "group": "Hard Copy",
        "description": "A test form: starts a screen image and answers with it.",
        "pattern": "HARDCopy",
        "set": {
            "wire": "HARDCOPY",
            "effect": "CONFIGURE",
            "args": [{"name": "value", "type": "enum", "values": ["STARt"]}],
            "reply": "binary",
            "internal": "scope_screenshot reads the screen",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "setup.restore",
        "header": "SETUp:RESTore",
        "page": "test",
        "group": "Save and Recall",
        "description": "A test form: sends a saved learn string back as it is.",
        "pattern": "SETUp:RESTore",
        "set": {
            "wire": "SETUP:RESTORE",
            "effect": "CONFIGURE",
            "raw": True,
            "args": [{"name": "text", "type": "string", "max_len": 65536}],
            "internal": "scope_setup_restore sends a checked learn string",
        },
    },
]


def test_direct_tools_refuse_request_and_raw_forms():
    """No direct-command tool sends a set form that answers or a raw form, and
    command_search calls them internal, even once one has lost its internal mark
    after loading (which loading refuses): a raw form would send the typed text as
    it is, and command_set would leave a request's reply unread (Plan 2, Task 2)."""
    data = fake_catalog()
    data["entries"] += ANSWERING_ENTRIES
    catalog = load_catalog_from(data)
    for typed, entry_id in (
        ("HARDCOPY START", "image.capture"),
        ('SETUP:RESTORE "OUTPUT ON"', "setup.restore"),
    ):
        parsed = parse(catalog, typed)
        entry = catalog.entry(entry_id)
        own = entry.set.internal
        for marked in (True, False):
            if not marked:
                entry.set.internal = None
            reason = own if marked else "only the server sends"
            for name in command_tools.DIRECT_TOOLS:
                with pytest.raises(ToolError, match=reason):
                    command_tools.check_form(name, catalog, parsed)
            status, why, tool = classify(catalog, entry, "set", entry.set)
            assert (status, tool) == ("internal", None)
            assert reason in why


def test_a_blank_bench_record_is_unverified_for_the_direct_tools():
    """A record left blank after loading (loading refuses one) doesn't verify a
    query: command_search calls it unverified and command_query refuses it, in the
    worker's own words (fix round 1)."""
    catalog = load_catalog_from(fake_catalog())
    entry = catalog.entry("source.voltage")
    entry.query.verified_on_bench = "  "
    reason = (
        "VOLTAGE? isn't verified on the bench, and fake's catalog sends only"
        " verified queries and forms that answer"
    )
    assert classify(catalog, entry, "query", entry.query) == (
        "unverified",
        reason,
        None,
    )
    with pytest.raises(ToolError, match=reason.replace("?", "\\?")):
        command_tools.check_form("command_query", catalog, parse(catalog, "VOLT?"))


# The gates every direct command passes before anything is sent (brief)


async def test_command_query_refuses_unverified_query(app):
    """Where the catalog requires it, a query is sent only if the bench verified its
    exact wire text (Global Constraints). Every executable 2230 query is verified, so
    this App's own catalog instance loses SYSTEM:VERSION?'s verification."""
    sim = app.sims["supply"]
    app.catalogs["supply"].entry("system.version").query.verified_on_bench = None
    mark = len(sim.received)
    result = await call(app, "command_query", query("supply", "SYST:VERS?"))
    assert result.is_error
    assert "isn't verified on the bench" in text(result)
    assert sim.received[mark:] == []  # refused before entering remote


async def test_each_endpoint_refuses_the_wrong_kind(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    for name in ("command_set", "command_live"):
        result = await call(app, name, query("supply", "SYST:VERS?"))
        assert result.is_error, name
        assert "send it with command_query" in text(result), name
    wrong = await call(app, "command_query", query("supply", "VOLT 5"))
    assert wrong.is_error
    assert "send it with command_set" in text(wrong)
    assert sim.received[mark:] == []


async def test_each_endpoint_refuses_the_wrong_effect(fake_app):
    mark = len(received(fake_app))
    to_set = await call(fake_app, "command_set", query("fake", "BOOS 5"))
    assert to_set.is_error and "send it with command_live" in text(to_set)
    to_live = await call(fake_app, "command_live", query("fake", "VOLT 5"))
    assert to_live.is_error and "send it with command_set" in text(to_live)
    for name in ("command_set", "command_live"):
        reset = await call(fake_app, name, query("fake", "*RST"))
        assert reset.is_error and "DESTRUCTIVE" in text(reset), name
        assert "no direct-command tool sends it" in text(reset), name
    assert received(fake_app)[mark:] == []
    assert fake_app.journal.operations() == []


async def test_command_live_refuses_output_forms(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    for command in ("OUTP ON", "OUTPUT:STATE:ALL 1", "CHAN:OUTP ON", "OUTP:ENAB 1"):
        result = await call(app, "command_live", query("supply", command))
        assert result.is_error, command
        assert "use supply_output_on" in text(result), command
    sent = sim.received[mark:]
    assert sent == []
    assert app.journal.operations() == []


async def test_command_live_refuses_refused_forms(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    for command, reason in (
        ("*TRG", "triggered levels aren't available"),
        ("*RCL 1", "recall restores saved setpoints"),
        ("OUTP:PON RCL0", PON_REASON),  # ruling R26
    ):
        result = await call(app, "command_live", query("supply", command))
        assert result.is_error, command
        assert reason in text(result), command
        assert INTERNAL not in text(result), command
    assert sim.received[mark:] == []
    assert sim.pon_received == []


async def test_command_query_refuses_pon(app):
    """Ruling R26: no OUTPUT:PON form is ever sent; it wedges fw 1.15-1.03."""
    sim = app.sims["supply"]
    for command in ("OUTP:PON?", "SOUR:OUTP:PON:STAT?"):
        result = await call(app, "command_query", query("supply", command))
        assert result.is_error, command
        assert PON_REASON in text(result), command
    for command in ("OUTP:PON RCL0", "OUTPUT:PON RST"):
        result = await call(app, "command_set", query("supply", command))
        assert result.is_error and PON_REASON in text(result), command
    assert sim.pon_received == []


async def test_a_string_carries_no_second_command(app):
    """Ruling R48 (Task 20's review probes): ';' and '"' inside a quoted string are
    refused until a bench test shows fw 1.15-1.03 keeps them inside it; otherwise
    OUTPUT ON could arrive through the unmarked command_set. Nothing is sent."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    for command, char in (
        ('DISP:TEXT "x;OUTP ON;"', "';'"),
        ('DISP:TEXT "a"";OUTP ON;"', "';'"),
        ('DISP:TEXT "say ""hi"""', "'\"'"),
    ):
        result = await call(app, "command_set", query("supply", command))
        assert result.is_error, command
        assert char in text(result), (command, text(result))
        assert INTERNAL not in text(result), command
    assert sim.received[mark:] == []
    assert sim.master is False and sim.display_text != "x;OUTP ON;"
    # A plain string still goes out, commas and single quotes included.
    plain = await call(app, "command_set", query("supply", 'DISP:TEXT "It\'s, bench"'))
    assert not plain.is_error, text(plain)
    assert sim.display_text == "It's, bench"


async def test_command_set_refuses_instrument_select(app):
    """Ruling R47: the server puts the panel's selection back after every sequence,
    so a selection made with command_set wouldn't last; APPLy names its channel.
    The driver's own selections still go out."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "INST:SEL CH2"))
    assert result.is_error
    assert "APPLy" in text(result) and "command_set" in text(result)
    assert INTERNAL not in text(result)
    assert sim.received[mark:] == []
    assert sim.selected == "CH1"
    found = await call(
        app, "command_search", {"instrument": "supply", "query": "instrument select"}
    )
    hits = {hit["header"]: hit for hit in found.structured_content["hits"]}
    forms = {form["kind"]: form for form in hits["INSTrument:SELect"]["forms"]}
    assert forms["set"]["status"] == "internal" and "APPLy" in forms["set"]["reason"]
    assert forms["query"]["status"] == "executable"
    # The refusal's reason says so, as the driver's paragraph of the server's
    # instructions did until Task 13b moved it here.
    reason = forms["set"]["reason"]
    assert "VOLTage and CURRent act on the panel's selected channel" in reason
    assert "APPLy, through command_set, names its channel" in reason
    # The search that found it gives the catalog's notes: the panel is handed back
    # with its channel selection after every direct command (Task 13b's fix round).
    notes = found.structured_content["catalog_notes"]
    assert "the panel is handed back as it was, selection included" in notes
    # The driver's own selections (the framing's toggle) still go out.
    status = await call(app, "command_query", query("supply", "INST:SEL?"))
    assert not status.is_error, text(status)
    assert "INSTRUMENT:SELECT CH3" in sim.received[mark:]


async def test_command_live_refuses_every_2230_form(app):
    """Brief: every 2230 ENERGIZE form is internal or refused, so command_live refuses
    every 2230 command, and nothing is sent or journaled."""
    sim = app.sims["supply"]
    catalog = app.catalogs["supply"]
    mark = len(sim.received)
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None:
                continue
            command = form.wire.replace("{x}", "1")
            if kind == "set" and form.args:
                command += " " + ",".join(sample(arg) for arg in form.args)
            result = await call(app, "command_live", query("supply", command))
            assert result.is_error, command
            assert INTERNAL not in text(result), command
    assert sim.received[mark:] == []
    assert sim.pon_received == []
    assert app.journal.operations() == []


def sample(arg) -> str:
    match arg.type:
        case "number" | "int":
            return "0"
        case "bool":
            return "ON"
        case "enum" | "channel":
            return arg.values[0]
        case "string":
            return '"x"'
    raise AssertionError(arg.type)


async def test_parse_errors_are_clear_tool_errors(app):
    """catalog.scpi refuses malformed text with a reason: it is the result's text,
    with the closest commands, never "internal error"."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    for command, reason in (
        ("VOLT 5;CURR 1", "one command per call"),
        ("VOLTT 5", "not catalogued yet"),
        ("VOLT 5kV", "isn't a plain decimal number"),
        ("VOLT MAX", "isn't a plain decimal number"),
        ("VOLT 1e1", "isn't a plain decimal number"),
        ("VOLT 61", "above the maximum"),
        ("APPL CH1,5", "takes 3 arguments"),
        # Only the server sends it, so what does its job is named here too.
        ("OUTP ALL,OFF", "not 2. No direct command sends it anyway: use supply_output"),
        ("VOLT 5\r\nOUTP ON", "printable ASCII"),
        ("", "empty"),
        ("INST:COMB?", "not catalogued yet"),  # the short form that once wedged it
    ):
        for name in ("command_set", "command_query"):
            result = await call(app, name, query("supply", command))
            assert result.is_error, (name, command)
            assert reason in text(result), (name, command, text(result))
            assert INTERNAL not in text(result), (name, command)
    not_found = await call(app, "command_set", query("supply", "VOLTT 5"))
    assert "not catalogued yet: VOLTT" in text(not_found)
    assert "p. " not in text(not_found)
    assert "command_search" in text(not_found)
    assert "[SOURce:]VOLTage" in text(not_found)  # a closest match
    # The index prints APPly (p. 2-25). The catalog follows the bench's APPLy.
    indexed = await call(app, "command_set", query("supply", "APP CH1,1,0.1"))
    assert indexed.is_error
    assert "not catalogued yet: APP (p. 2-25)" in text(indexed)
    assert sim.received[mark:] == []


async def test_direct_scope_refusals_give_the_index_page(bench):
    async with bench() as (client, _, tap, *_):
        mark = len(tap.received)
        for tool, command, page in (
            ("command_query", "MEASU:IMM:VAL?", "2-194"),
            ("command_set", "CH1:DESK 1E-9", "2-100"),
        ):
            result = await client.call_tool(tool, query("scope", command))
            assert result.is_error
            assert "not catalogued yet" in text(result)
            assert f"p. {page}" in text(result)
        result = await client.call_tool("command_set", query("scope", "ACQ:NUMAC 1"))
        assert result.is_error and "has no set form" in text(result)
        assert tap.received[mark:] == []


async def test_a_command_text_is_never_echoed_raw(app):
    """A refusal shows the text cut short and quoted, so it can't break a message."""
    result = await call(app, "command_set", query("supply", "X" * 200))
    assert result.is_error
    assert "X" * 100 not in text(result)


async def test_refusal_type_errors_are_not_swallowed(fake_app):
    """catalog.scpi's refusal raises TypeError on a live value that isn't a bool: a
    driver bug, which is an internal error (and says what it may have changed), never
    a refusal or a pass."""
    fake_app.drivers["fake"].live = {"selected_channel_live": "no"}
    result = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert result.is_error
    assert text(result).startswith(INTERNAL)
    assert "it may have changed fake" in text(result)  # ruling R44
    assert b"VOLTAGE 5\n" not in received(fake_app)


# command_query (brief; ruling R33)


async def test_command_query_reads_in_remote_and_returns_to_local(mode_app):
    """Ruling R33: a query verified on the bench in remote mode goes out only in
    remote mode, inside the driver's framing, which returns to local with the
    selection restored; ruling R35: that framing sends *CLS."""
    sim = mode_app.sims["supply"]
    sim.panel_select("CH2")
    mark = len(sim.modes)
    result = await call(mode_app, "command_query", query("supply", "VOLT?"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["sent"] == "VOLTAGE?"
    assert float(content["reply"]) == sim.channels["CH2"].volts
    assert content["errors"] == []
    modes = sim.modes[mark:]
    assert ("VOLTAGE?", True) in modes
    assert modes[0] == ("SYSTEM:REMOTE", False)
    assert writes([m for m, _ in modes])[-1] == "SYSTEM:LOCAL"
    assert "*CLS" in [m for m, _ in modes]
    assert (sim.remote, sim.selected) == (False, "CH2")
    tools = await listed(mode_app)
    jsonschema.validate(content, tools["command_query"].output_schema)


async def test_direct_commands_ask_nothing_outside_the_local_list_in_local_mode(
    mode_app,
):
    """Ruling R33 over every direct command: no query outside the bench's local-mode
    list goes out in local mode."""
    sim = mode_app.sims["supply"]
    mark = len(sim.modes)
    for name, command in (
        ("command_query", "INST:SEL?"),
        ("command_query", "STAT:QUES:INST:ISUM1:COND?"),
        ("command_query", "SYST:POS?"),
        ("command_set", "VOLT 2"),
        ("command_set", "APPL CH2,1,0.05"),
        ("command_set", 'DISP:TEXT "hi"'),
        ("command_set", "DISP:TEXT:CLE"),
    ):
        result = await call(mode_app, name, query("supply", command))
        assert not result.is_error, (command, text(result))
    panel_on(sim, "CH1")
    refused = await call(mode_app, "command_set", query("supply", "VOLT 3"))
    assert refused.is_error
    # The session's writes hold the 2230 in remote (Task 31): released, the worker
    # hands it back.
    released = await call(mode_app, "bench_release", {"instruments": ["supply"]})
    assert not released.is_error, text(released)
    await settle(mode_app)
    local = [m for m, remote in sim.modes[mark:] if not remote and "?" in m]
    assert local, "expected some queries in local mode (the error-queue drain)"
    for message in local:
        assert message in LOCAL_QUERIES or message.startswith(LOCAL_READINGS), message
    assert sim.remote is False


async def test_command_query_reports_errors_found_before_the_call(app):
    sim = app.sims["supply"]
    sim.errors = ['-200, "Execution error"']
    result = await call(app, "command_query", query("supply", "*IDN?"))
    assert not result.is_error, text(result)
    assert result.structured_content["reply"].startswith("Keithley instruments")
    assert any(
        "before this call" in n and "-200" in n
        for n in result.structured_content["notes"]
    )
    assert result.structured_content["errors"] == []


async def test_command_query_surfaces_a_refused_identity(app):
    """A direct *IDN? whose reply no longer names the bench file's unit: the call's
    error is the identity refusal, naming the field that failed, and nothing is
    written after the refused reply."""
    await settle(app)
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    expected = worker.unit.instrument_serial
    sim.serial = "7654321"
    mark = len(sim.received)
    result = await call(app, "command_query", query("supply", "*IDN?"))
    assert result.is_error
    message = text(result)
    assert f"serial: expected {expected!r}, found '7654321'" in message, message
    assert "command: *IDN?" in message
    sent = sim.received[mark:]
    assert writes(sent[sent.index("*IDN?") + 1 :]) == []
    assert worker.state.identity is None


# command_set (brief)


async def test_command_set_refuses_voltage_on_live_channel(app):
    sim = app.sims["supply"]
    panel_on(sim, "CH1")
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "VOLT 5"))
    assert result.is_error
    # set_live is the route again (the bench follow-up; R78 routed around it).
    assert "the selected channel is on: use supply_set_live" in text(result)
    assert (
        "the requested command wasn't sent; supply's status shows its state."
        " Try bench_safe to stop all switchable outputs. Check that they read off"
    ) in text(result)
    assert sim.channels["CH1"].volts == 1.0
    sent = sim.received[mark:]
    assert "SYSTEM:REMOTE" in sent and "*CLS" in sent
    assert not any(m.startswith("VOLTAGE ") for m in sent)
    await settle(app)  # refused before writing: no lease, so it is handed back
    assert sim.remote is False


async def test_command_set_refuses_apply_on_live_named_channel(app):
    sim = app.sims["supply"]
    panel_on(sim, "CH1")
    sim.panel_select("CH2")  # the selected channel is off: the named one decides
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "APPL CH1,5,0.1"))
    assert result.is_error
    assert "that channel is on: use supply_set_live" in text(result)
    assert not any(m.startswith("APPLY") for m in sim.received[mark:])
    assert sim.channels["CH1"].volts == 1.0
    await settle(app)  # refused before writing: no lease, so it is handed back
    assert (sim.remote, sim.selected) == (False, "CH2")


@pytest.mark.parametrize("command", ["VOLT 5", "CURR 0.05", "APPL CH1,5,0.1"])
async def test_command_set_sets_a_timed_out_channels_setpoints_and_leaves_it_off(
    app, clock, command
):
    """CH1's timer turned it off with its enable and the master still on (CH3 live).
    A setpoint write doesn't turn it back on (bench 2026-12-12 13:10:54Z, relight),
    so the final fix wave's refusal (ruling R76, D7) is lifted: a direct setpoint
    command on it goes out, and CH1 stays off, on the sim as on the bench."""
    sim = app.sims["supply"]
    sim.channels["CH1"].timer_on = True
    sim.channels["CH1"].timer_delay = 60.0
    panel_on(sim, "CH1", "CH3")
    clock.sleep(61)
    assert sim.live() == {"CH3"}
    assert sim.master and sim.channels["CH1"].enabled
    assert sim.selected == "CH1"
    result = await call(app, "command_set", query("supply", command))
    assert not result.is_error, text(result)
    assert (sim.channels["CH1"].volts, sim.channels["CH1"].amps) != (1.0, 0.1)
    assert sim.live() == {"CH3"}
    assert sim.channels["CH1"].timed_out


async def test_command_set_uses_the_selection_at_send_time(app):
    sim = app.sims["supply"]
    sim.panel_enable("CH1", False)
    panel_on(sim, "CH2")
    first = await call(app, "command_set", query("supply", "VOLT 2"))
    assert not first.is_error, text(first)  # CH1 selected, and off
    assert sim.channels["CH1"].volts == 2.0
    # The write holds the 2230 in remote, where the real panel's keys do nothing but
    # Menu (Task 31): released and handed back, the user selects CH2.
    released = await call(app, "bench_release", {"instruments": ["supply"]})
    assert not released.is_error, text(released)
    await settle(app)
    assert sim.remote is False
    sim.panel_select("CH2")
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "VOLT 5"))
    assert result.is_error
    assert "the selected channel is on: use supply_set_live" in text(result)
    assert not any(m.startswith("VOLTAGE ") for m in sim.received[mark:])
    assert sim.channels["CH2"].volts == 1.0
    assert sim.channels["CH1"].volts == 2.0


async def test_command_set_with_unknown_state_refused(app):
    """A live state that can't be read refuses. The snapshot before the command reads
    each channel's CHANNEL:OUTPUT? first (CH1, CH2, CH3), so the fourth is the live
    predicate's read of the selected channel, at send time."""
    sim = app.sims["supply"]
    for _ in range(4):
        sim.garble_next("CHANNEL:OUTPUT?")
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "VOLT 5"))
    assert result.is_error
    assert "state unknown" in text(result)
    sent = sim.received[mark:]
    assert sent.count("CHANNEL:OUTPUT?") == 4
    assert not any(m.startswith("VOLTAGE ") for m in sent)
    assert sim.channels["CH1"].volts == 1.0


async def test_command_set_refuses_above_the_limit_or_the_cap(app):
    """The bench file's limit, or the 2230's own cap where it is tighter, read now;
    a cap that can't be read refuses (ruling R37's carry: never assume it)."""
    sim = app.sims["supply"]
    independent = await call(app, "command_set", query("supply", "VOLT 31"))
    assert independent.is_error and "above CH1's limit, 12.0 V" in text(independent)
    above = await call(app, "command_set", query("supply", "VOLT 12.5"))
    assert above.is_error and "above CH1's limit, 12.0 V" in text(above)
    sim.panel_set_vlimit("CH1", 4.0, True)
    capped = await call(app, "command_set", query("supply", "VOLT 5"))
    assert capped.is_error and "the 2230's cap on CH1, 4.0 V" in text(capped)
    # The snapshot reads each channel's cap first; the fourth read is check_limits'.
    for _ in range(4):
        sim.garble_next("VOLTAGE:LIMIT?")
    unread = await call(app, "command_set", query("supply", "VOLT 3"))
    assert unread.is_error and "couldn't be read" in text(unread)
    applied = await call(app, "command_set", query("supply", "APPL CH2,6.5,0.05"))
    assert applied.is_error and "above CH2's limit, 6.0 V" in text(applied)
    assert sim.channels["CH1"].volts == 1.0
    assert sim.channels["CH2"].volts == 1.0


async def test_command_set_reports_before_and_after(app):
    sim = app.sims["supply"]
    result = await call(app, "command_set", query("supply", "VOLT 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["sent"] == "VOLTAGE 5"
    assert content["reply"] is None
    assert content["errors"] == []
    assert content["before"]["channels"]["CH1"]["volts_set"] == 1.0
    assert content["after"]["channels"]["CH1"]["volts_set"] == 5.0
    assert content["before"]["selected"] == content["after"]["selected"] == "CH1"
    assert sim.channels["CH1"].volts == 5.0
    summary = json.loads(text(result))
    assert summary["changed"]["channels.CH1.volts_set"] == [1.0, 5.0]
    tools = await listed(app)
    jsonschema.validate(content, tools["command_set"].output_schema)


def test_compact_summaries_put_notes_first():
    """A summary too long even in its compact form is cut at SUMMARY_MAX, and the
    notes, which can be a connection's one-time notes, come first, so the cut
    reaches them only if they alone are too long."""
    notes = ["a connection's first note", "and its second"]
    start = json.dumps({"notes": notes}, separators=(",", ":"))[:-1]
    fields = {
        "unit": "supply",
        "command": "VOLT 5",
        "sent": "VOLTAGE 5",
        "reply": None,
        "errors": [],
        "before": {f"field{n}": 0 for n in range(300)},
        "after": {f"field{n}": 1 for n in range(300)},
        "notes": notes,
    }
    hit = command_tools.SearchHit(
        header="VOLTage",
        page="2-1",
        group="Source",
        description=None,
        pattern="VOLTage",
        infixes={},
        refused=None,
        forms=[],
    )
    results = [
        command_tools.SetResult(**fields),
        command_tools.LiveResult(op_id="op-1", **fields),
        command_tools.SearchResult(
            unit="supply",
            words=["voltage"],
            catalog_notes=None,
            hits=[hit] * 100,
            notes=notes,
        ),
    ]
    for result in results:
        summary = result.summary()
        assert len(summary) == SUMMARY_MAX  # cut, even in its compact form
        assert summary.startswith(start), summary[:100]


async def test_command_set_reports_the_instruments_errors(app):
    sim = app.sims["supply"]
    sim.error_on_next("DISPLAY:TEXT ", -222, "Data out of range")
    result = await call(app, "command_set", query("supply", 'DISP:TEXT "x"'))
    assert not result.is_error, text(result)
    assert result.structured_content["errors"] == ['-222, "Data out of range"']


async def test_string_command_sends_one_message(app):
    sim = app.sims["supply"]
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", 'DISP:TEXT "Hello, bench"'))
    assert not result.is_error, text(result)
    sent = sim.received[mark:]
    assert sent.count('DISPLAY:TEXT "Hello, bench"') == 1
    assert sim.display_text == "Hello, bench"
    # Plan ruling C22: every other message is a query or the write framing's
    # (with *CLS, ruling R35).
    for message in sent:
        if message == 'DISPLAY:TEXT "Hello, bench"':
            continue
        assert "?" in message or message.startswith(FRAMING), message


async def test_command_set_takes_effect_from_local(app):
    """Brief: without the write framing, the 2230 would silently ignore the command in
    local mode."""
    sim = app.sims["supply"]
    assert (sim.remote, sim.selected, sim.live()) == (False, "CH1", set())
    result = await call(app, "command_set", query("supply", "VOLT 5"))
    assert not result.is_error, text(result)
    assert sim.channels["CH1"].volts == 5.0
    # Its automatic lease holds it in remote (Task 31), with the selection as before.
    assert (sim.remote, sim.selected) == (True, "CH1")


async def test_command_set_restores_the_panels_selection(app):
    """APPLy selects the channel it names; the framing puts the panel's selection
    back, and the after-snapshot reads it so."""
    sim = app.sims["supply"]
    sim.panel_select("CH3")
    result = await call(app, "command_set", query("supply", "APPL CH2,2.5,0.05"))
    assert not result.is_error, text(result)
    assert (sim.channels["CH2"].volts, sim.channels["CH2"].amps) == (2.5, 0.05)
    # Held in remote by the session's automatic lease (Task 31).
    assert (sim.remote, sim.selected) == (True, "CH3")
    assert result.structured_content["after"]["channels"]["CH2"]["volts_set"] == 2.5


async def test_a_failure_after_apply_still_restores_the_panels_selection(
    app, monkeypatch
):
    """Task 20's review: APPLy moves the selection to the channel it names. If the
    sequence then fails before its after-snapshot (here a driver bug in the error
    read), end_write still puts the panel's selection back: the selection it tracked
    is forgotten before a direct set form goes out."""
    sim = app.sims["supply"]
    sim.panel_select("CH3")
    driver = app.drivers["supply"]
    real = driver.collect_errors
    reads: list[int] = []

    def failing_once(ctx):
        reads.append(1)
        if len(reads) == 1:  # the sequence's own, right after the command
            raise RuntimeError("a driver bug after the command")
        return real(ctx)

    monkeypatch.setattr(driver, "collect_errors", failing_once)
    result = await call(app, "command_set", query("supply", "APPL CH2,2.5,0.05"))
    assert result.is_error and text(result).startswith(INTERNAL)
    assert sim.channels["CH2"].volts == 2.5  # the command went out
    # Held in remote by the session's automatic lease (Task 31).
    assert (sim.remote, sim.selected) == (True, "CH3")


async def test_command_set_runs_as_one_write_sequence(app):
    """One SYSTEM:REMOTE: the snapshots before and after are read inside the
    command's own framing. No SYSTEM:LOCAL: the session's write holds the 2230 in
    remote (Task 31)."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "CURR 0.5"))
    assert not result.is_error, text(result)
    sent = sim.received[mark:]
    assert sent.count("SYSTEM:REMOTE") == 1
    assert "SYSTEM:LOCAL" not in sent
    assert sent[0] == "SYSTEM:REMOTE"
    assert sent[-1] == "SYSTEM:ERROR?"  # the worker's error collection
    assert sim.channels["CH1"].amps == 0.5
    assert sim.remote is True


async def test_command_set_is_refused_in_a_combined_mode(app):
    sim = app.sims["supply"]
    sim.panel_combine("SERIES")
    mark = len(sim.received)
    result = await call(app, "command_set", query("supply", "VOLT 2"))
    assert result.is_error and "INSTRUMENT:COMBINE? on the 2230 read 'Series'" in text(
        result
    )
    assert not any(m.startswith("VOLTAGE ") for m in sim.received[mark:])
    await settle(app)  # refused before writing: no lease, so it is handed back
    assert sim.remote is False


async def test_command_set_takes_the_lease(app, session):
    """CONFIGURE: another session's lease refuses it; a query stays open (Design
    10)."""
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, "session B", 10.0, "a sweep"
    )
    refused = await call(app, "command_set", query("supply", "VOLT 2"))
    assert refused.is_error and "session B" in text(refused)
    allowed = await call(app, "command_query", query("supply", "VOLT?"))
    assert not allowed.is_error, text(allowed)
    assert app.sims["supply"].channels["CH1"].volts == 1.0


# command_live (brief)


async def test_command_live_path_with_test_catalog(fake_app):
    """An ENERGIZE form: the framing, the snapshot, the live predicates and the limits,
    then the commit (an intent), then the write, whose audit line carries the
    operation's ID; a DESTRUCTIVE form is refused."""
    driver = fake_app.drivers["fake"]
    driver.found = ["E1"]
    driver.calls.clear()
    mark = len(received(fake_app))
    tools = await listed(fake_app)
    result = await call(fake_app, "command_live", query("fake", "BOOS 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    jsonschema.validate(content, tools["command_live"].output_schema)
    assert driver.calls == [
        "begin_write(turning_off=False)",
        "snapshot",
        "live_predicates",
        "check_limits",
        "before_direct",  # after the commit, just before the send
        "collect_errors",
        "snapshot",
        "end_write",
        "collect_errors",  # the worker's, at the end of every sequence
    ]
    assert content["sent"] == "BOOST 5"
    assert content["before"] == content["after"] == {"volts": 1.5}
    assert any("before this call" in n and "E1" in n for n in content["notes"])
    [op] = fake_app.journal.operations()
    assert op["op_id"] == content["op_id"]
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "prompt", "done")
    assert op["detail"] == {"command": "BOOS 5"}
    audit = fake_app.journal.recent_audit(100)
    [boost] = [r for r in audit if r.get("command") == "BOOST 5"]
    assert boost["op_id"] == content["op_id"]  # sent after the commit
    assert received(fake_app)[mark:].count(b"BOOST 5\n") == 1

    reset = await call(fake_app, "command_live", query("fake", "*RST"))
    assert reset.is_error and "DESTRUCTIVE" in text(reset)
    assert b"*RST\n" not in received(fake_app)
    assert len(fake_app.journal.operations()) == 1


async def test_command_live_checks_before_its_commit(fake_app):
    """A live predicate that holds, one that can't be established, and a value above
    the limits each refuse before the commit: nothing is journaled or sent."""
    driver = fake_app.drivers["fake"]
    mark = len(received(fake_app))
    driver.live = {"selected_channel_live": True}
    live = await call(fake_app, "command_live", query("fake", "BOOS 5"))
    assert live.is_error and "the selected channel is on" in text(live)
    driver.live = {}
    unknown = await call(fake_app, "command_live", query("fake", "BOOS 5"))
    assert unknown.is_error and "state unknown" in text(unknown)
    driver.live = {"selected_channel_live": False}
    driver.calls.clear()
    high = await call(fake_app, "command_live", query("fake", "BOOS 20"))
    assert high.is_error and "above CH1's limit" in text(high)
    assert "check_limits" in driver.calls and driver.calls[-2:] == [
        "end_write",
        "collect_errors",
    ]
    assert not any(m.startswith(b"BOOST") for m in received(fake_app)[mark:])
    assert fake_app.journal.operations() == []


async def test_a_live_state_refusal_names_outputs_only_on_a_unit_with_them(
    fake_app, monkeypatch
):
    """A direct set refused for the live state says bench_safe still turns the
    outputs off only on a unit with outputs, as the takeover notice and the
    connection's refusal do (Task 8's fix round): the fake has none, and the same
    refusal on it as a unit with outputs says it."""
    driver = fake_app.drivers["fake"]
    driver.live = {"selected_channel_live": True}
    refused = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert refused.is_error and "the selected channel is on" in text(refused)
    assert "the requested command wasn't sent; fake's status shows its state" in text(
        refused
    )
    assert "bench_safe" not in text(refused) and "outputs" not in text(refused)
    monkeypatch.setattr(driver, "output_bearing", True)
    refused = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert refused.is_error
    assert (
        "fake's status shows its state. Try bench_safe to stop all switchable outputs. Check that they read off"
        in text(refused)
    )


async def test_an_after_state_that_cant_be_read_is_a_note(fake_app):
    """Brief step 6: the command has gone, so a snapshot after it that raises
    ToolError is a note and ``after`` is null, not an error."""
    driver = fake_app.drivers["fake"]
    driver.fail_snapshot_in = 2  # the one after the command
    result = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["before"] == {"volts": 1.5}
    assert content["after"] is None
    assert any(
        "VOLTAGE 5 was sent, but the state after it couldn't be read" in note
        for note in content["notes"]
    ), content["notes"]
    assert b"VOLTAGE 5\n" in received(fake_app)
    assert json.loads(text(result))["changed"] == {}


async def test_command_live_outcome_is_unknown_without_an_after_state(fake_app):
    """An energizing command whose after-state can't be read is journaled unknown."""
    driver = fake_app.drivers["fake"]
    driver.fail_snapshot_in = 2
    result = await call(fake_app, "command_live", query("fake", "BOOS 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["after"] is None
    assert any("couldn't be read" in note for note in content["notes"])
    [op] = fake_app.journal.operations()
    assert op["op_id"] == content["op_id"]
    assert op["status"] == "unknown"
    assert op["outcome_detail"] == {"after": "the state after it couldn't be read"}


async def test_command_live_outcome_is_unknown_after_instrument_errors(fake_app):
    """An energizing command the instrument reports errors for is journaled
    unknown, with the errors."""
    driver = fake_app.drivers["fake"]
    driver.errors = ['-222, "Data out of range"']
    result = await call(fake_app, "command_live", query("fake", "BOOS 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["errors"] == ['-222, "Data out of range"']
    assert content["after"] == {"volts": 1.5}
    [op] = fake_app.journal.operations()
    assert op["status"] == "unknown"
    assert op["outcome_detail"] == {"errors": ['-222, "Data out of range"']}


async def test_command_live_needs_the_prompt(fake_app, session):
    """Through bench_armed_call (no prompt of its own), command_live is refused: it is
    a built-in tool, never a unit's typed one (Task 19)."""
    result = await call(
        fake_app,
        "bench_armed_call",
        {"tool": "command_live", "arguments": query("fake", "BOOS 5")},
    )
    assert result.is_error
    assert fake_app.journal.operations() == []


async def test_command_set_and_query_on_the_fake_catalog(fake_app):
    driver = fake_app.drivers["fake"]
    driver.calls.clear()
    read = await call(fake_app, "command_query", query("fake", "VOLT?"))
    assert not read.is_error, text(read)
    assert read.structured_content["reply"] == "1.5"
    # Ruling R33: queries run inside the driver's framing, as a read.
    assert driver.calls[:2] == ["begin_write(turning_off=True)", "collect_errors"]
    assert "end_write" in driver.calls
    driver.calls.clear()
    written = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert not written.is_error, text(written)
    assert driver.calls[:4] == [
        "begin_write(turning_off=False)",
        "snapshot",
        "live_predicates",
        "check_limits",
    ]
    assert b"VOLTAGE 5\n" in received(fake_app)
    assert fake_app.journal.operations() == []  # CONFIGURE: no commit


def test_parse_refusals_have_reasons():
    """The parser's own refusals, which the tools pass on."""
    catalog = load_catalog(Keithley2230.catalog_path())
    with pytest.raises(CommandRefused, match="one command per call"):
        parse(catalog, "VOLT 1;VOLT 2")


def test_the_sequence_deadline_has_its_own_name():
    """Task 20's review: the direct commands' builder's number isn't the 2230
    driver's SEQUENCE_S, so it doesn't share its name. Task 8: it is each driver's
    own, direct_sequence_s, 30 s unless the driver says otherwise."""
    assert Driver.direct_sequence_s == Keithley2230.direct_sequence_s == 30.0
    assert not hasattr(command_tools, "SEQUENCE_S")
    assert not hasattr(command_tools, "DIRECT_SEQUENCE_S")


async def test_direct_commands_take_their_drivers_deadline(fake_app, monkeypatch):
    """Task 8: each direct command's sequence gets its unit's driver's
    direct_sequence_s, so a family whose snapshots take longer can give its direct
    sets more time."""
    worker = fake_app.workers["fake"]
    submit = worker.submit
    deadlines = []

    async def recording(fn, **options):
        deadlines.append((options["label"], options["deadline_s"]))
        return await submit(fn, **options)

    monkeypatch.setattr(worker, "submit", recording)
    monkeypatch.setattr(fake_app.drivers["fake"], "direct_sequence_s", 45.0)
    for name, command in (
        ("command_query", "VOLT?"),
        ("command_set", "VOLT 5"),
        ("command_live", "BOOS 5"),
    ):
        result = await call(fake_app, name, query("fake", command))
        assert not result.is_error, text(result)
    assert deadlines == [
        ("command_query", 45.0),
        ("command_set", 45.0),
        ("command_live", 45.0),
    ]


async def test_direct_set_uses_direct_snapshot(fake_app, monkeypatch):
    """Task 8: command_set's state before and after is its driver's
    direct_snapshot of the command, read in the same sequence, not its whole
    snapshot, so a family whose whole state is slow to read can read only what the
    command sets. (The base's direct_snapshot is the whole snapshot, as the other
    fake tests show.)"""
    driver = fake_app.drivers["fake"]
    device = fake_app.sims["fake"]
    seen = []

    def direct_snapshot(ctx, parsed: ParsedCommand) -> dict:
        seen.append(parsed.text)
        return {parsed.form.wire: float(ctx.query("source.voltage"))}

    def handle(message: bytes, handle=device.handle) -> None:
        # The fake's VOLTAGE set changes what VOLTAGE? reads, as an instrument's
        # would, so the two readings tell before from after (Sol's review).
        if message == b"VOLTAGE 5\n":
            device.script[b"VOLTAGE?\n"] = [(b"5\n", True)]
        handle(message)

    monkeypatch.setattr(driver, "direct_snapshot", direct_snapshot)
    monkeypatch.setattr(device, "handle", handle)
    driver.calls.clear()
    result = await call(fake_app, "command_set", query("fake", "VOLT 5"))
    assert not result.is_error, text(result)
    content = result.structured_content
    assert content["before"] == {"VOLTAGE": 1.5}
    assert content["after"] == {"VOLTAGE": 5.0}
    assert seen == ["VOLT 5", "VOLT 5"]
    assert "snapshot" not in driver.calls
    assert driver.calls[:3] == [
        "begin_write(turning_off=False)",
        "live_predicates",
        "check_limits",
    ]


# Channels a model lacks, and CH2 in a combined mode (Task 6; the 2220/2230 design,
# §8)

KEITHLEY = load_catalog(Keithley2230.catalog_path())


def channel_forms(catalog: Catalog) -> list[tuple[str, Form]]:
    """Every form ``classify`` calls executable that names a channel, by a
    ``channel`` argument or by an infix (each of the Keithley catalog's numbers a
    channel, such as ISUMMARY<x>), with the direct-command tool that sends it."""
    found = []
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None:
                continue
            status, _, tool = classify(catalog, entry, kind, form)
            named = "channel" in {arg.name for arg in form.args}
            if status == "executable" and (named or form.infix_ranges):
                found.append((tool, form))
    return found


CHANNEL_FORMS = channel_forms(KEITHLEY)
FORM_IDS = [f"{tool}-{form.wire}" for tool, form in CHANNEL_FORMS]
# What the catalog has today (Sol's and Opus's plan reviews): the list built from it
# must hold at least these, so a catalog change can't shrink it unseen.
TODAYS_CHANNEL_FORMS = {
    ("command_query", "MEASURE:VOLTAGE?"),
    ("command_query", "MEASURE:CURRENT?"),
    ("command_query", "MEASURE:POWER?"),
    ("command_query", "FETCH:VOLTAGE?"),
    ("command_query", "FETCH:CURRENT?"),
    ("command_query", "FETCH:POWER?"),
    ("command_set", "APPLY"),
    *(
        (tool, f"STATUS:{group}:INSTRUMENT:ISUMMARY{{x}}:{wire}")
        for group in ("OPERATION", "QUESTIONABLE")
        for tool, wire in (
            ("command_query", "CONDITION?"),
            ("command_query", "ENABLE?"),
            ("command_set", "ENABLE"),
        )
    ),
}


def naming(form: Form, channel: str) -> str:
    """``form`` as a command naming ``channel`` (CHn, or n as its infix) or ALL, with
    its other arguments at their least, as ``render`` sends it."""
    args: dict = {name: int(channel.removeprefix("CH")) for name in form.infix_ranges}
    for arg in form.args:
        if arg.name == "channel":
            args["channel"] = channel
        elif not arg.optional:
            assert arg.type in (ArgType.NUMBER, ArgType.INT), (form.wire, arg.name)
            least = 0 if arg.min is None else arg.min
            args[arg.name] = int(least) if arg.type is ArgType.INT else float(least)
    return render(form, args)


def takes_all(form: Form) -> bool:
    return any(arg.name == "channel" and "ALL" in arg.values for arg in form.args)


@asynccontextmanager
async def started_supply(tmp_path, session, clock, model: str, sim_class=Sim2230):
    """A bench with one supply of ``model``'s layout, simulated as that model (a
    ``sim_class``) on ``clock``, started, with ``session``'s connection open."""
    unit = make_unit_config()
    if model.startswith("2220"):
        unit = make_unit_config(limits=LIMITS_2220, wiring=WIRING_2220)
    config = BenchConfig(units={"supply": unit}, state_dir=tmp_path / "state")
    sim = sim_class(loads={"CH1": 10.0}, clock=clock.monotonic, model=model)
    built = App(
        config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


@pytest.fixture
async def app_2220(tmp_path, session, clock):
    """A bench whose one supply is a two-channel 2220-30-1."""
    async with started_supply(tmp_path, session, clock, "2220-30-1") as built:
        yield built


def test_the_channel_forms_are_built_from_the_catalog():
    built = {(tool, form.wire) for tool, form in CHANNEL_FORMS}
    assert built >= TODAYS_CHANNEL_FORMS, TODAYS_CHANNEL_FORMS - built
    # INSTRUMENT:SELECT is internal, and no executable command_live form names a
    # channel (Sol's plan review): check_form refuses those first.
    assert all(tool != "command_live" for tool, _ in CHANNEL_FORMS)
    assert ("command_set", "INSTRUMENT:SELECT") not in built
    for _, form in CHANNEL_FORMS:
        parsed = parse(KEITHLEY, naming(form, "CH3"))
        assert parsed.form is form
        assert parsed.args.get("channel", "CH3") == "CH3"
        assert all(parsed.args[name] == 3 for name in form.infix_ranges)
        assert "channel" in parsed.args or form.infix_ranges


@pytest.mark.parametrize(("tool", "form"), CHANNEL_FORMS, ids=FORM_IDS)
async def test_ch3_is_refused_before_anything_is_queued(app_2220, tool, form):
    # Design §8: a direct command naming a channel the unit's model lacks, by its
    # argument or its infix, is refused when it is parsed, before it is queued: so
    # before any framing, live_predicates or check_limits could select it.
    sim = app_2220.sims["supply"]
    mark = len(sim.received)
    command = naming(form, "CH3")
    result = await call(app_2220, tool, query("supply", command))
    assert result.is_error, command
    assert "the 2220 has only CH1 and CH2" in text(result)
    instead = "ISUMMARY1 or ISUMMARY2" if form.infix_ranges else "CH1 or CH2"
    assert f"nothing was sent; use {instead};" in text(result)
    assert sim.received[mark:] == []  # the worker ran no item
    assert app_2220.journal.operations() == []


@pytest.mark.parametrize(
    ("tool", "form", "channel"),
    [
        (tool, form, channel)
        for tool, form in CHANNEL_FORMS
        for channel in ("CH2", "ALL")
        if channel == "CH2" or takes_all(form)
    ],
    ids=[
        f"{tool}-{form.wire}-{channel}"
        for tool, form in CHANNEL_FORMS
        for channel in ("CH2", "ALL")
        if channel == "CH2" or takes_all(form)
    ],
)
async def test_a_channel_the_2220_has_passes(app_2220, tool, form, channel):
    sim = app_2220.sims["supply"]
    mark = len(sim.received)
    command = naming(form, channel)
    result = await call(app_2220, tool, query("supply", command))
    assert not result.is_error, text(result)
    assert result.structured_content["sent"] == command
    assert command in sim.received[mark:]


@pytest.mark.parametrize(("tool", "form"), CHANNEL_FORMS, ids=FORM_IDS)
async def test_ch3_passes_on_a_2230(app, tool, form):
    sim = app.sims["supply"]
    mark = len(sim.received)
    command = naming(form, "CH3")
    result = await call(app, tool, query("supply", command))
    assert not result.is_error, text(result)
    assert result.structured_content["sent"] == command
    assert command in sim.received[mark:]


async def test_command_live_checks_the_parsed_command_before_queueing(fake_app):
    """Design §8: command_live, like command_query and command_set, has the driver
    check the parsed command (``check_parsed``) before it is queued. No executable
    2230 form is sent by command_live, so the fake catalog's KICK, which names a
    channel, stands in for one."""
    driver = fake_app.drivers["fake"]
    driver.calls.clear()
    mark = len(received(fake_app))
    refused = await call(fake_app, "command_live", query("fake", "KICK CH3"))
    assert refused.is_error and "the fake has only CH1 and CH2" in text(refused)
    assert driver.checked == ["KICK CH3"]
    assert driver.calls == []  # no hook ran: nothing was queued
    assert received(fake_app)[mark:] == []
    assert fake_app.journal.operations() == []
    kicked = await call(fake_app, "command_live", query("fake", "KICK CH2"))
    assert not kicked.is_error, text(kicked)
    assert received(fake_app)[mark:].count(b"KICK CH2\n") == 1
    [op] = fake_app.journal.operations()
    assert op["detail"] == {"command": "KICK CH2"}
    for name, command in (("command_query", "VOLT?"), ("command_set", "VOLT 2")):
        result = await call(fake_app, name, query("fake", command))
        assert not result.is_error, text(result)
    assert driver.checked == ["KICK CH3", "KICK CH2", "VOLT?", "VOLT 2"]


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
async def test_a_ch2_query_is_refused_in_a_combined_mode(
    tmp_path, session, clock, model, mode
):
    # Design §8 (ruling P5, both models): in series or parallel the bench's 2230 gave
    # no reply to MEASURE:VOLTAGE? CH2, which wedges the connection until it is
    # cleared. So a direct query naming CH2 is sent only once its own framing has
    # read INSTRUMENT:COMBINE? as NONE; ALL still reads both channels.
    async with started_supply(tmp_path, session, clock, model) as built:
        sim = built.sims["supply"]
        sim.panel_combine(mode)
        mark = len(sim.received)
        refused = await call(built, "command_query", query("supply", "MEAS:VOLT? CH2"))
        assert refused.is_error
        short = model.removesuffix("-30-1")
        assert f"INSTRUMENT:COMBINE? on the {short} read {mode.title()!r}" in text(
            refused
        )
        assert "a query naming CH2 may get no reply" in text(refused)
        assert "the query wasn't sent; ALL reads every channel" in text(refused)
        sent = sim.received[mark:]
        assert "INSTRUMENT:COMBINE?" in sent  # read in this call's own framing
        assert not [m for m in sent if m.startswith("MEASURE:VOLTAGE?")]
        assert (sim.remote, sim.selected) == (False, "CH1")
        assert not sim.stalled
        assert built.workers["supply"].state.health is Health.OK
        read = await call(built, "command_query", query("supply", "MEAS:VOLT? ALL"))
        assert not read.is_error, text(read)
        assert read.structured_content["sent"] == "MEASURE:VOLTAGE? ALL"
        sim.panel_combine("NONE")
        independent = await call(
            built, "command_query", query("supply", "MEAS:VOLT? CH2")
        )
        assert not independent.is_error, text(independent)


@pytest.mark.parametrize("reply", ["?#!", "TRACK"])
async def test_a_ch2_query_is_refused_when_the_mode_reads_garbled_or_track(app, reply):
    # Design §8: neither a garbled reply nor TRACK proves independent outputs.
    sim = app.sims["supply"]
    if reply == "TRACK":
        sim.panel_combine("TRACK")
    else:
        sim.garble_next("INSTRUMENT:COMBINE?")
    mark = len(sim.received)
    refused = await call(app, "command_query", query("supply", "MEAS:VOLT? CH2"))
    assert refused.is_error
    assert f"INSTRUMENT:COMBINE? on the 2230 read {reply!r}" in text(refused)
    assert "a query naming CH2 may get no reply" in text(refused)
    assert not [m for m in sim.received[mark:] if m.startswith("MEASURE:VOLTAGE?")]
    assert app.workers["supply"].state.health is Health.OK


class MenuAndSeriesAfter(Sim2230):
    """The user presses Menu and sets series at the panel just after the 2230 has
    handled the next message starting with ``after``, once."""

    after: bytes | None = None

    def handle(self, message: bytes) -> None:
        super().handle(message)
        if self.after is not None and message.startswith(self.after):
            self.after = None
            self.press_menu()
            self.panel_combine("SERIES")


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
async def test_a_ch2_query_is_refused_after_a_local_sign_in_its_framing(
    tmp_path, session, clock, model
):
    # Sol's review of Task 6: the framing read NONE, proven in remote, then the user
    # pressed Menu and chose series while it checked the selection (just after it
    # read the panel's). Its selection move failed in local mode: a sign of local
    # mode (ruling R73), which drops the combine evidence. So the NONE no longer
    # counts, and the CH2 query is refused rather than wedging the supply.
    async with started_supply(
        tmp_path, session, clock, model, sim_class=MenuAndSeriesAfter
    ) as built:
        sim = built.sims["supply"]
        sim.after = b"INSTRUMENT:SELECT?"
        mark = len(sim.received)
        refused = await call(built, "command_query", query("supply", "MEAS:VOLT? CH2"))
        assert refused.is_error
        short = model.removesuffix("-30-1")
        assert f"this call didn't prove the {short}'s outputs independent" in text(
            refused
        )
        sent = sim.received[mark:]
        proof = sent.index("*CLS")
        assert sent[proof - 1] == "INSTRUMENT:COMBINE?"  # NONE, proven just after
        assert sent[proof + 1 : proof + 3] == ["SYSTEM:ERROR?", "INSTRUMENT:SELECT?"]
        assert sim.combine == "SERIES" and sim.after is None  # the user's, then
        assert not [m for m in sent if m.startswith("MEASURE:VOLTAGE?")]
        assert not sim.stalled
        assert built.workers["supply"].state.health is Health.OK


def isummary_queries() -> list[Form]:
    """The ISUMMARY<x> queries a direct command may send, under both status
    groups."""
    return [
        form
        for tool, form in CHANNEL_FORMS
        if tool == "command_query" and form.infix_ranges
    ]


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
async def test_an_isummary2_query_is_refused_unless_independent_is_proven(
    tmp_path, session, clock, model
):
    # The controller's ruling (T6a), the stricter guess: no bench run shows whether
    # a query naming channel 2 by its infix is answered in series or parallel, so it
    # is refused there as a CH2 argument is, and sent once NONE is proven.
    forms = isummary_queries()
    assert len(forms) == 4  # CONDITION? and ENABLE?, under both status groups
    async with started_supply(tmp_path, session, clock, model) as built:
        sim = built.sims["supply"]
        sim.panel_combine("SERIES")
        for form in forms:
            command = naming(form, "CH2")
            mark = len(sim.received)
            refused = await call(built, "command_query", query("supply", command))
            assert refused.is_error, command
            short = model.removesuffix("-30-1")
            assert f"INSTRUMENT:COMBINE? on the {short} read 'Series'" in text(refused)
            assert "a query naming channel 2 may get no reply" in text(refused)
            assert (
                "the query wasn't sent; use ISUMMARY1 for channel 1; in independent"
                " mode, call again to read ISUMMARY2"
            ) in text(refused)
            assert command not in sim.received[mark:]
        assert built.workers["supply"].state.health is Health.OK
        # Channel 1's still goes out in series.
        one = naming(forms[0], "CH1")
        read = await call(built, "command_query", query("supply", one))
        assert not read.is_error, text(read)
        sim.panel_combine("NONE")
        for form in forms:
            command = naming(form, "CH2")
            result = await call(built, "command_query", query("supply", command))
            assert not result.is_error, text(result)
            assert result.structured_content["sent"] == command
