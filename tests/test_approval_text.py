"""The check of the lines a caller copies for the user to approve."""

import unicodedata
from functools import partial

from beamfind.approval_text import checked_text_problem


def test_only_the_callers_text_is_checked_for_characters_normalization_changes():
    shown = ["Trigger Out (to scope CH3 through 10 µs of cable) is always live."]
    problem = partial(checked_text_problem, mismatch="Copy the lines.")
    # The server's own µ, copied exactly, passes; so do a hyphen for the minus
    # and a nonbreaking space, which fold.
    assert problem(shown, shown) is None
    assert problem(["CH1 -0.5\u00a0V"], ["CH1 −0.5 V"]) is None
    # A character of the caller's own that normalization would change is
    # refused, naming it, even beside a µ the server wrote.
    retyped = [shown[0].replace("µ", "μ").replace("10", "1０")]
    assert "０" in problem(retyped, shown)
    assert "³" in problem(["10³ Ω"], ["103 Ω"])
    assert problem(["CH1 −0.5 V"], ["CH1 −0.6 V"]) == "Copy the lines."


def test_a_server_line_that_normalization_changes_must_be_copied_exactly():
    problem = partial(checked_text_problem, mismatch="Copy the lines.")
    for expected in (["load 10³ Ω"], ["CH1 to scope CH3 through 10 µs of cable"]):
        # Copied exactly, it passes.
        assert problem(expected, expected) is None
        # Folded to the same normalized text, it would show another meaning:
        # 103 Ω for 10³ Ω. It is refused, as is any fold of such a line.
        folded = [unicodedata.normalize("NFKC", expected[0])]
        assert folded != expected and problem(folded, expected) == "Copy the lines."
        spaced = [expected[0].replace(" ", "\u00a0")]
        assert problem(spaced, expected) is not None
    # A line without such a character still folds a minus and a space.
    folds = problem(["CH1 -0.5\u00a0V", "load 10³ Ω"], ["CH1 −0.5 V", "load 10³ Ω"])
    assert folds is None
