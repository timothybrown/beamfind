"""What a supply's results say of the voltage on an output whose switch reads off, or of one
that is at its current limit."""

from typing import Final

# From this much on its terminals, either way, an output that's off is reported with it.
OFF_VOLTS: Final = 0.1


def voltage_unread(output: str) -> str:
    return f"{output} is off. Its voltage wasn't read."


def voltage_left(output: str, volts: float) -> str:
    return (
        f"{output} is off, but {volts:g} V is still on its terminals: it may still be"
        " discharging, or something else may be driving it."
    )


def about_the_setting(volts: float, setting: float | None) -> str:
    """What to add if that's within 5% of what the output was set to, as last read
    back: a switch that says off and hasn't opened would show that voltage."""
    if setting is None or abs(setting) < OFF_VOLTS:
        return ""
    # The nanovolt keeps exactly 5% in, whatever rounding does.
    if abs(volts - setting) > 0.05 * abs(setting) + 1e-9:
        return ""
    return (
        " This is about the voltage it was set to, so check at the terminals that it's"
        " off."
    )


def voltage_line(
    output: str,
    volts: float | None,
    setting: float | None,
    least: float = OFF_VOLTS,
) -> str | None:
    """What to say of an output that reads off, or None if its terminals have less than
    ``least``, which counts as dead."""
    if volts is None:
        return voltage_unread(output)
    if abs(volts) < least:
        return None
    return voltage_left(output, volts) + about_the_setting(volts, setting)


def at_limit_line(
    output: str,
    regulation: str | None,
    volts: float | None,
    volts_set: float | None,
    amps_set: float | None,
) -> str | None:
    """What to say of a live output in constant current ("CC"), or None in any other."""
    if regulation != "CC":
        return None
    limit = "" if amps_set is None else f", {amps_set:g} A"
    gives = (
        "" if None in (volts, volts_set) else f": {volts:g} V of {volts_set:g} V set"
    )
    return f"{output} is at its current limit{limit}, so its voltage isn't held{gives}."
