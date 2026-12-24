"""What a supply's results say of the voltage on an output that reads off. The switch
alone says that it's off, and none of this changes that."""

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
    if setting is None or setting < OFF_VOLTS:
        return ""
    # The nanovolt keeps exactly 5% in, whatever rounding does.
    if abs(volts - setting) > 0.05 * setting + 1e-9:
        return ""
    return (
        " This is about the voltage it was set to, so check at the terminals that it's"
        " off."
    )


def voltage_line(output: str, volts: float | None, setting: float | None) -> str | None:
    """What to say of an output that reads off, or None if its terminals are dead."""
    if volts is None:
        return voltage_unread(output)
    if abs(volts) < OFF_VOLTS:
        return None
    return voltage_left(output, volts) + about_the_setting(volts, setting)
