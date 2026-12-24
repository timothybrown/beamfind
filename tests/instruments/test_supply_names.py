"""A supply's texts name its own tools, whatever the bench file calls it."""

import ast
import json
import re
from pathlib import Path

import pytest

import beamfind
from beamfind import daemon
from beamfind.app import App
from beamfind.config import load_bench
from beamfind.instruments import keithley2230
from beamfind.instruments.base import ToolError
from tests.instruments import test_supply_limits_raise as raises
from tests.test_app_swap import write_bench
from tests.test_command_tools import panel_on
from tests.test_server import connected, running, settle, text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
session = raises.session

BODY = (
    raises.body("2230")
    .replace("units.supply", "units.psu")
    .replace('"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 1, amps = 0.1 }')
    .replace("amps = 0.5 }", "amps = 0.5, supply_volts_cap = true }")
)
# A tool of an instrument named "supply": the policy's cap fields are no tools.
OTHERS_TOOL = re.compile(r"\bsupply_(?!volts_cap|amps_cap)\w+")


def configure(channel=None, *, combine=None, **settings):
    arguments = {} if combine is None else {"combine": combine}
    if channel is not None:
        arguments["channels"] = {channel: settings}
    return "psu_configure", arguments


def direct(command):
    return "command_set", {"instrument": "psu", "command": command}


def combined(mode):
    return lambda app, sim, patch: sim.panel_combine(mode)


def on(*channels):
    return lambda app, sim, patch: panel_on(sim, *channels)


def sim_does(method, *args):
    return lambda app, sim, patch: getattr(sim, method)(*args)


def mode_unread_once_off(app, sim, patch):
    read = app.drivers["psu"].read_mode

    def fail(ctx):
        if "OUTPUT OFF" in sim.received:
            raise ToolError("no reply")
        return read(ctx)

    patch.setattr(app.drivers["psu"], "read_mode", fail)


def mode_changes_after_the_settings(app, sim, patch):
    read = sim._combine
    patch.setattr(
        sim,
        "_combine",
        lambda call: "Parallel" if sim.channels["CH3"].volts == 2 else read(call),
    )


def set_live_off(app, sim, patch):
    patch.setattr(keithley2230, "SET_LIVE_ENABLED", False)


SET_LIVE = (
    "psu_set_live",
    {
        "channel": "CH1",
        "volts": 1,
        "expect_before": {"volts": 1, "amps": 0.1},
        "timer_s": 60,
    },
)
LEAVE = 'psu_configure(combine="off")'
# What happens at the panel or on the wire and what is called, then what the last
# call's text says.
CASES = {
    "a channel's selection fails": (
        [
            on("CH1", "CH2"),
            sim_does("panel_select", "CH2"),
            sim_does("ignore_next", "INSTRUMENT:SELECT CH1"),
            ("psu_output_off", {"channels": ["CH1"]}),
        ],
        "psu_output_off() with no channels, or bench_safe, turns the master off",
    ),
    "a live channel's settings": (
        [on("CH1"), configure("CH1", volts=1)],
        "only through psu_set_live, which asks the user",
    ),
    "an enable under the master": (
        [on("CH1"), configure("CH2", enabled=True)],
        "turn every output off first (psu_output_off with no channels)",
    ),
    "set_live turned off": ([set_live_off, SET_LIVE], "(psu_preview_output_on gives"),
    "a write in TRACK": (
        [combined("TRACK"), configure("CH3", volts=1)],
        "psu_output_off and bench_safe still turn the outputs off",
    ),
    "a preview in TRACK": (
        [combined("TRACK"), ("psu_preview_output_on", {"channels": ["V1+V2"]})],
        f"leave it with {LEAVE}",
    ),
    "a pair before combining": (
        [configure("V1+V2", volts=1)],
        'combine it first with psu_configure(combine="series")',
    ),
    "a member's enable": (
        [combined("SERIES"), configure("CH1", enabled=False)],
        f"leave series with {LEAVE}",
    ),
    "a combined setup": (
        [combined("SERIES"), ("psu_setup_save", {"slot": 1})],
        "psu_setup_save cannot save a combined setup",
    ),
    "a direct set on a member": (
        [combined("SERIES"), direct("APPLY CH2,5,0.1")],
        "use psu_configure or psu_set_live with V1+V2",
    ),
    "a direct set on an unverified selection": (
        [
            combined("SERIES"),
            sim_does("panel_select", "CH2"),
            on("CH2"),
            ("psu_status", {}),
            direct("VOLT 0"),
        ],
        "name the channel with APPLY or psu_configure",
    ),
    "a combine with an output on": (
        [on("CH3"), configure(combine="series")],
        f"use {LEAVE} to leave a mode",
    ),
    "a setting not lowered": (
        [
            sim_does("panel_set", "CH1", 4),
            sim_does("ignore_next", "VOLTAGE "),
            configure(combine="series"),
        ],
        "Check psu_status for earlier changes",
    ),
    "an error after combining": (
        [
            sim_does("error_on_next", "INSTRUMENT:COMBINE:SERIES", -200, "Execution"),
            configure(combine="series"),
        ],
        "check psu_status before continuing",
    ),
    "a combine that didn't take": (
        [
            sim_does("ignore_next", "INSTRUMENT:COMBINE:SERIES"),
            configure(combine="series"),
        ],
        "check psu_status before continuing",
    ),
    "a mode changed after the settings": (
        [
            combined("SERIES"),
            mode_changes_after_the_settings,
            configure("CH3", combine="off", volts=2),
        ],
        "Check psu_status before continuing",
    ),
    "a setting refused after a mode change": (
        [combined("SERIES"), configure("CH3", combine="off", volts=5)],
        "installations stand. Check psu_status",
    ),
    "a member's cap not back": (
        [
            configure(combine="series"),
            sim_does("ignore_next", "VOLTAGE:LIMIT:STATE ON"),
            configure(combine="off"),
        ],
        "could not be confirmed. Check psu_status",
    ),
    "a mode unread after a turn-off": (
        [mode_unread_once_off, ("psu_output_off", {})],
        "psu_status reads it again",
    ),
    "a panel taken back": (
        [configure("CH3", volts=1), sim_does("press_menu"), configure("CH3", volts=2)],
        "still works (psu_output_off, bench_safe)",
    ),
}


@pytest.mark.parametrize("steps, said", CASES.values(), ids=CASES)
async def test_a_supply_named_psu_names_its_own_tools(
    tmp_path, session, monkeypatch, steps, said
):
    clock = raises.FakeClock()
    sim = raises.Sim2230(model="2230-30-1", clock=clock.monotonic)
    app = daemon.build_app(
        write_bench(tmp_path, BODY),
        drivers_dir=tmp_path / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"psu": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        texts = []
        for step in steps:
            if callable(step):
                step(app, sim, monkeypatch)
            else:
                texts.append(text(await client.call_tool(*step)))
        assert said in texts[-1].replace('\\"', '"'), texts[-1]
        # What is kept and shown later: standing notices, statuses and the journal.
        for tool in ("bench_status", "bench_log"):
            texts.append(text(await client.call_tool(tool, {})))
        texts.append(json.dumps(app.journal.operations(), default=str))
        found = {name for each in texts for name in OTHERS_TOOL.findall(each)}
        assert not found, texts


def test_no_text_in_the_source_names_a_fixed_instruments_tool(tmp_path):
    """Read every text the service can show, reached by a test or not. Only an
    example may name one; a docstring counts where it is a tool's description."""
    example = Path(__file__).resolve().parents[2] / "deploy/bench.example.toml"
    app = App(load_bench(example).model_copy(update={"state_dir": tmp_path}))
    tools = {spec.name for spec in app.registry.specs() if spec.unit is not None}
    assert "supply_output_off" in tools
    fixed = re.compile(rf"\b({'|'.join(sorted(tools))})\b")
    found = []
    for path in Path(beamfind.__file__).parent.rglob("*.py"):
        tree = ast.parse(path.read_text())
        internal = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef)
            or (isinstance(node, ast.AsyncFunctionDef) and not node.decorator_list)
            if node.body and isinstance(node.body[0], ast.Expr)
        }
        found += [
            f"{path.name}:{node.lineno}: {node.value}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            if id(node) not in internal and fixed.search(node.value)
            if not re.search(r"\bsuch as|\bfor example", node.value)
        ]
    assert not found, "\n".join(found)
