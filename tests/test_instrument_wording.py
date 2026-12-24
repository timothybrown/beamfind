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

    families = {
        name: app.drivers[spec.unit].model
        for name in tools
        if (spec := app.registry.get(name)).unit is not None
    }
    # The AFG3021B isn't on the example bench. Its tools are the AFG2021's.
    assert {*families.values(), "tek_afg3000"} == {
        driver.model for driver in load_drivers(None).values()
    }

    for name, tool in tools.items():
        for obj in _objects(tool.input_schema):
            assert not {"unit", "units"}.intersection(obj.get("properties", {})), name
        _check_descriptions(tool)
