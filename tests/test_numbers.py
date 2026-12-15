"""The shared number parser (Plan 2's scope and Plan 3's meter read numbers with it).

A reply is NR1, NR2 or NR3 with an optional sign (IEEE 488.2's numeric forms). A
value equal to one of the family's sentinels comes back as a ``Sentinel`` naming
what it means, never as a number; anything else that isn't a finite number is
refused."""

import math
from collections.abc import Mapping

import pytest

from beamfind.numbers import Sentinel, parse_nr3

# The Tek scope's sentinels (family data): Prog 2-194, and the bench's 9.91E37.
TEK = {9.9e37: "infinite", 9.91e37: "not a number"}
# A meter-style table, as Plan 3's meter has: overload reads as 1E+9.
METER = {1e9: "overload"}


def test_parse_nr3_forms_and_sentinels():
    # NR3 with a one-digit exponent, as the scope sends it.
    assert parse_nr3("+0.9771E+0") == pytest.approx(0.9771)
    # NR1, NR2 and NR3, signed and unsigned, either case of exponent mark.
    assert parse_nr3("42") == 42.0
    assert parse_nr3("-7") == -7.0
    assert parse_nr3("+3.25") == 3.25
    assert parse_nr3(".5") == 0.5
    assert parse_nr3("5.") == 5.0
    assert parse_nr3("2.000000e+09") == 2e9
    assert parse_nr3("-4.000000E-02") == -0.04
    assert parse_nr3("1E3") == 1000.0
    # A reply's surrounding whitespace, such as its line end, is not part of it.
    assert parse_nr3(" 1.5E+0\n") == 1.5
    # Every result is a float, never an int.
    assert type(parse_nr3("42")) is float

    # A sentinel comes back as a Sentinel, however it is spelt.
    assert parse_nr3("9.9100E+37", TEK) == Sentinel(9.91e37, "not a number")
    assert parse_nr3("9.9E37", TEK) == Sentinel(9.9e37, "infinite")
    assert parse_nr3("+99.0E+36", TEK) == Sentinel(9.9e37, "infinite")
    # The same text with no table is just a number.
    assert parse_nr3("9.9100E+37") == 9.91e37
    # A meter-style table.
    assert parse_nr3("1.0E+9", METER) == Sentinel(1e9, "overload")
    assert parse_nr3("+1E+9", METER) == Sentinel(1e9, "overload")
    # Only a value equal to a key: a negative one, or a near one, is a number.
    assert parse_nr3("-1.0E+9", METER) == -1e9
    assert parse_nr3("1.0E+8", METER) == 1e8

    # Garbage raises ValueError.
    for text in (
        "",
        "   ",
        "abc",
        "1,2",
        "1.2.3",
        "E5",
        "1E",
        "1E+",
        "+",
        "--1",
        "0x10",
        "1_000",
        "+1 E-9",  # an internal space: Plan 3 removes it before parsing
        "inf",
        "nan",
        "Infinity",
        "1E999",  # overflows to infinity: not a finite number
        "-1E999",
        "1.5V",
        '"1.5"',
        "١٢",  # digits from another script
    ):
        with pytest.raises(ValueError):
            parse_nr3(text, TEK)


def test_parse_nr3_refuses_what_isnt_text():
    with pytest.raises(TypeError):
        parse_nr3(b"1.5")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        parse_nr3(1.5)  # type: ignore[arg-type]


def test_a_sentinel_key_is_compared_as_given():
    """A whole-number key is compared exactly, never rounded to a float first: 2**53
    and 2**53 + 1 are one float, but only a reading of 2**53 + 1 would be the
    sentinel, and no float is."""
    assert parse_nr3("9007199254740992", {2**53 + 1: "overload"}) == float(2**53)
    assert parse_nr3("1000000000", {10**9: "overload"}) == Sentinel(1e9, "overload")


def test_sentinel_is_frozen_and_its_table_is_checked():
    sentinel = Sentinel(9.91e37, "not a number")
    with pytest.raises(AttributeError):
        sentinel.value = 1.0  # type: ignore[misc]
    assert sentinel == Sentinel(9.91e37, "not a number")
    assert sentinel != 9.91e37
    # A sentinel is a finite number with words for what it means.
    for value, meaning in (
        (math.inf, "infinite"),
        (math.nan, "not a number"),
        (True, "yes"),
        ("9.9E37", "infinite"),
        (9.9e37, ""),
        (9.9e37, "  "),
        (9.9e37, None),
    ):
        with pytest.raises((TypeError, ValueError)):
            Sentinel(value, meaning)  # type: ignore[arg-type]
    # A table whose key or meaning isn't one refuses every parse, not just a match.
    with pytest.raises((TypeError, ValueError)):
        parse_nr3("1.0", {math.nan: "not a number"})
    with pytest.raises((TypeError, ValueError)):
        parse_nr3("1.0", {1e9: ""})
    with pytest.raises(TypeError, match="mapping"):
        parse_nr3("1.0", [(1e9, "overload")])  # type: ignore[arg-type]


class ChangesAsItIsRead(dict):
    """A sentinel table that gains a bad entry once its items have been read."""

    def items(self):
        yield from super().items()
        self[1.0] = ""


class ChangesAsItIsCopied(Mapping):
    """A sentinel table, not a dict, that gains a bad entry each time one of its
    entries is read, and counts the reads."""

    def __init__(self) -> None:
        self.entries: dict[float, str] = {9.9e37: "infinite"}
        self.reads = 0

    def __iter__(self):
        return iter(list(self.entries))

    def __len__(self) -> int:
        return len(self.entries)

    def __getitem__(self, key: float) -> str:
        self.reads += 1
        meaning = self.entries[key]
        self.entries[1.0] = ""
        return meaning


def test_a_sentinel_table_is_read_once():
    """The table is copied once, and that copy is both checked and matched against,
    so an entry added while it was being read is neither checked nor matched."""
    table = ChangesAsItIsRead({9.9e37: "infinite"})
    assert parse_nr3("1", table) == 1.0
    assert parse_nr3("9.9E37", ChangesAsItIsRead(TEK)) == Sentinel(9.9e37, "infinite")
    for reply, reading in (("1", 1.0), ("9.9E37", Sentinel(9.9e37, "infinite"))):
        copied = ChangesAsItIsCopied()
        assert parse_nr3(reply, copied) == reading
        assert copied.reads == 1  # one copy, one read of its one entry
