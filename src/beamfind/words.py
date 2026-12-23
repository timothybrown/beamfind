"""Small pieces of the text Beamfind shows, shared by whatever writes it."""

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
