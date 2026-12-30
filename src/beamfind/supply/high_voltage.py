"""The extra confirmation shown in a prompted supply call."""

from collections.abc import Iterable

from beamfind.catalog.scpi import _decimal


def crosses(volts: float, line: float) -> bool:
    return volts > line


def above_line(volts: float, line: float) -> str:
    return f"{_decimal(volts)} V, above your {_decimal(line)} V high-voltage line"


def high_voltage_text(crossing: Iterable[tuple[str, float, float]]) -> str | None:
    return (
        "; ".join(
            f"{label}: {above_line(volts, line)}" for label, volts, line in crossing
        )
        or None
    )


def high_voltage_refusal(
    required: str | None, supplied: str | None, *, armed: bool
) -> str | None:
    if required is not None and armed:
        return f"an arming grant cannot cover this change: {required}"
    if supplied == required:
        return None
    if required is None:
        return "omit high_voltage when no output exceeds its high-voltage line"
    return f"call it again with high_voltage set to this, word for word: {required}"
