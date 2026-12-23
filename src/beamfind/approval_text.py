"""Checking a copy of the lines a person must be shown before they approve something."""

import unicodedata


def normalize_checked_text(text: str) -> str:
    """Compare copied approval text without changing what the server shows."""
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def _changing(line: str) -> str | None:
    """The first character of ``line`` that normalization changes beyond the
    allowed folds of a minus and a space, or None."""
    for char in line:
        if char.isascii() or char == "−":
            continue
        if normalize_checked_text(char) not in (char, " "):
            return char
    return None


def checked_text_problem(
    given: list[str], expected: list[str], *, mismatch: str
) -> str | None:
    """Allow a minus or a space to fold, but never read e.g. 10³ Ω as 103 Ω.
    A line copied exactly from the server's passes as it is, so the server's
    own text, such as wiring from the bench file with a µ in it, never makes a
    copy refused. Any other line is refused if it holds a character that
    changes under normalization, and a server line that holds one must be
    copied exactly: folded, it could show another meaning.
    """
    for index, line in enumerate(given):
        if index < len(expected) and line == expected[index]:
            continue
        if char := _changing(line):
            return (
                f"The character {char!r} can change the meaning of the approval text."
                f" Copy the original text exactly. {mismatch}"
            )
        if index < len(expected) and _changing(expected[index]):
            return mismatch
    if [normalize_checked_text(line) for line in given] != [
        normalize_checked_text(line) for line in expected
    ]:
        return mismatch
    return None
