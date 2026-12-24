"""Small pieces of the text Beamfind shows, shared by whatever writes it."""

import time
from collections.abc import Iterable


def listed(names: Iterable[str], join: str = "and") -> str:
    """["a"] as "a", ["a", "b"] as "a and b", ["a", "b", "c"] as "a, b and c"."""
    names = list(names)
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} {join} {names[-1]}"


def described(error: BaseException) -> str:
    """An error's type and message, "ValueError: too long"."""
    return f"{type(error).__name__}: {error}"


def clock_or_date(epoch: object) -> str:
    """The time of day, with the date when it isn't today's (bench 2026-12-12: a
    2026-12-11 operation read like today's)."""
    try:
        moment = time.localtime(epoch)  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError, OSError:
        return "an unknown time"
    if moment[:3] == time.localtime()[:3]:
        return time.strftime("%H:%M:%S", moment)
    return time.strftime("%Y-%m-%d %H:%M:%S", moment)
