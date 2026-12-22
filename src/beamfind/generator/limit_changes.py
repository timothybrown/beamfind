"""The generator's limits frame: the shared one (``beamfind.limit_changes``) in
the generator's words (``LIMITS_WORDS``), under the names the generator uses."""

from beamfind.limit_changes import (
    FailedRaise,
    LimitsChange,
    LimitsWords,
    prepare_limits,
    yield_to_turn_off,
)

__all__ = [
    "LIMITS_WORDS",
    "FailedRaise",
    "LimitsChange",
    "prepare_limits",
    "yield_to_turn_off",
]

# Why the generator refuses a lower's or a raise's tables, as it read before the
# frame became shared code.
LIMITS_WORDS = LimitsWords(
    unknown_channels="Unknown generator channels: {channels}",
    unreadable="{error}. Use {name}_limits_raise for a raise.",
    loosens="To loosen a bound or change the load, use {name}_limits_raise.",
    unchanged="Reduce high or increase low. Leave unchanged values out.",
    channel_unchanged=(
        "For {channel}, reduce high or increase low. Leave unchanged values out."
    ),
    incomplete="Give high, low and load for exactly {channels}.",
)
