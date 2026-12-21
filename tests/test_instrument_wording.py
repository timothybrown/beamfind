"""Check the tool list Claude receives for the example bench."""

import re
from pathlib import Path

import pytest
from mcp import Client
from mcp_types import Tool

from beamfind.app import App
from beamfind.config import load_bench
from beamfind.instruments.loader import load_drivers
from beamfind.server import build_server

_NOT_YET_SWEPT: set[str] = set()


def _objects(value):
    """Visit schema objects inside definitions, alternatives and arrays too."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _check_descriptions(tool: Tool):
    descriptions = [tool.title, tool.description]
    if tool.annotations is not None:
        descriptions.append(tool.annotations.title)
    descriptions.extend(obj.get("description") for obj in _objects(tool.input_schema))
    for description in descriptions:
        if isinstance(description, str):
            prose = re.sub(r"\[units[.\]]", " ", description)
            assert not re.search(r"\bunits?\b", prose, re.IGNORECASE), (
                tool.name,
                description,
            )


@pytest.mark.anyio
async def test_instrument_wording(tmp_path):
    bench = load_bench(
        Path(__file__).resolve().parents[1] / "deploy/bench.example.toml"
    )
    app = App(bench.model_copy(update={"state_dir": tmp_path}))
    async with Client(server=build_server(app), mode="legacy") as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert {
        "bench_arm",
        "bench_armed_call",
        "bench_file_edit",
        "bench_reclaim",
        "bench_release",
        "bench_reserve",
        "command_live",
        "command_query",
        "command_search",
        "command_set",
    } <= tools.keys()
    families = {
        name: app.drivers[spec.unit].model
        for name in tools
        if (spec := app.registry.get(name)).unit is not None
    }
    assert set(families.values()) == {
        driver.model for driver in load_drivers(None).values()
    }

    planted = tools["bench_arm"].model_copy(update={"description": "Arm these Units."})
    with pytest.raises(AssertionError, match="Arm these Units"):
        _check_descriptions(planted)

    planted = tools["bench_arm"].model_copy(update={"title": "Arm this unit"})
    with pytest.raises(AssertionError, match="Arm this unit"):
        _check_descriptions(planted)

    planted = tools["bench_arm"].model_copy(
        update={"output_schema": {"type": "object", "description": "Measurement unit."}}
    )
    _check_descriptions(planted)

    for name, tool in tools.items():
        for obj in _objects(tool.input_schema):
            assert not {"unit", "units"}.intersection(obj.get("properties", {})), name

    for name, tool in tools.items():
        if families.get(name) not in _NOT_YET_SWEPT:
            _check_descriptions(tool)
