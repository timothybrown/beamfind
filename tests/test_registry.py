"""The tool registry: which tools may load upfront (Task 8).

The rest of the registry's tests are with the App's, in ``test_server``.
"""

import pytest
from test_server import ALWAYS, spec_named

from beamfind.config import ConfigError
from beamfind.registry import ALWAYS_LOADED, UPFRONT_DRIVER_PARTS, Registry


def test_upfront_allowed_for_capture_part_only():
    """A driver's tool may load upfront (alwaysLoad) only if its own name, after
    its unit's, is one UPFRONT_DRIVER_PARTS lists: the scope's capture. A built-in
    tool may only if ALWAYS_LOADED names it."""
    assert UPFRONT_DRIVER_PARTS == frozenset({"capture"})
    assert ALWAYS_LOADED == frozenset({"bench_status", "command_search"})
    registry = Registry()
    registry.add(spec_named("scope_capture", always_load=True, unit="scope"))
    registry.add(spec_named("bench_status", always_load=True))
    registry.add(spec_named("command_search", always_load=True))
    registry.add(spec_named("scope_status", unit="scope"))  # not upfront: fine
    for name, unit in (
        ("scope_status", "scope"),
        ("scope_capture_now", "scope"),
        ("capturex_status", "capturex"),
        ("supply_status", "supply"),
        ("capture_list", None),  # a built-in named for the part, not listed
        ("bench_log", None),
    ):
        with pytest.raises(ConfigError, match="alwaysLoad") as refused:
            Registry().add(spec_named(name, always_load=True, unit=unit))
        assert "capture" in str(refused.value), name
    listed = {tool.name: tool.meta for tool in registry.mcp_tools()}
    assert listed == {
        "bench_status": {ALWAYS: True},
        "command_search": {ALWAYS: True},
        "scope_capture": {ALWAYS: True},
        "scope_status": None,
    }
