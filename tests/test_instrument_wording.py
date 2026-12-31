"""Check the tool list Claude receives for a bench with one of each family."""

import re

import pytest
from mcp import Client
from mcp_types import Tool

from beamfind.app import App
from beamfind.instruments.loader import load_drivers
from beamfind.server import build_server
from tests.conftest import every_family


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
            # What a scope's channel measures in is a unit too, and no instrument.
            own = r"\[units[.\]]|unit \"?A\b|(channel|source)'s unit"
            prose = re.sub(own, " ", description)
            assert not re.search(r"\bunits?\b", prose, re.IGNORECASE), (
                tool.name,
                description,
            )


@pytest.mark.anyio
async def test_instrument_wording(tmp_path):
    app = App(every_family(tmp_path))
    async with Client(server=build_server(app), mode="legacy") as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    families = {
        name: app.drivers[spec.unit].model
        for name in tools
        if (spec := app.registry.get(name)).unit is not None
    }
    # These aren't on the example bench. The AFG3021B's tools are the AFG2021's.
    off_bench = {"tek_afg3000", "keysight34461a", "hp3456a", "hp5335a", "tek_tds"}
    off_bench |= {
        "tek_2400",
        "tek_tds2000",
        "hp34401a",
        "fluke8846a",
        "hp66xx",
        "hp_e3631a",
        "rigol_ds1000z",
        "rigol_ds1000z_s",
        "korad_ka",
        "owon_spe",
        "siglent_sds",
        "siglent_sds1000xe",
        "keysight_infiniivision",
        "keysight_infiniivision_s",
        "siglent_sdg",
        "rigol_dg1000z",
        "rigol_dg800",
        "keysight33220a",
        "siglent_spd",
        "siglent_spd1000x",
        "siglent_sdm",
        "rigol_dho800",
        "rigol_dho800_s",
        "rigol_mho900",
        "rigol_mho900_s",
        "rigol_mso5000",
        "rigol_mso5000_s",
        "keithley197",
        "keithley195",
        "keithley2000",
        "bk_8500",
        "itech_it8500",
        "hp3457a",
        "hp3478a",
        "hp3488a",
    }
    assert {*families.values(), *off_bench} == {
        driver.model for driver in load_drivers(None).values()
    }

    for name, tool in tools.items():
        for obj in _objects(tool.input_schema):
            named = {"unit", "units"}.intersection(obj.get("properties", {}))
            if obj.get("title") == "ChannelIn":
                named -= {"unit"}  # a scope channel's V or A, and no instrument
            assert not named, name
        _check_descriptions(tool)
