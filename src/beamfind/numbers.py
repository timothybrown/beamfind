"""Numbers in instrument replies, shared by every instrument class.

``parse_nr3`` reads a reply in any of IEEE 488.2's decimal forms, NR1 (``42``), NR2
(``3.25``) or NR3 (``+0.9771E+0``), each with an optional sign. Many instruments
answer a reading they can't make with a fixed value, such as the Tek scope's
``9.9100E+37`` (Prog 2-194); which values mean what is family data, so the caller
passes its own table, and such a value comes back as a ``Sentinel`` naming what it
means, never as a number. Anything else that isn't a finite number is refused.
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

# NR1, NR2 or NR3 with an optional sign. ASCII digits only: Python's own float()
# would also read other scripts' digits, and an underscore between digits.
_NR3 = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")
# What surrounds a reply's number and isn't part of it, such as its line end.
_SPACE = " \t\r\n"

NO_SENTINELS: Mapping[float, str] = MappingProxyType({})


def _finite(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


@dataclass(frozen=True)
class Sentinel:
    """A reply whose value is one of the family's sentinels: no reading, and what
    the instrument means by it, such as "not a number"."""

    value: float
    meaning: str

    def __post_init__(self) -> None:
        if not _finite(self.value):
            raise ValueError(f"a sentinel is a finite number, not {self.value!r}")
        if not isinstance(self.meaning, str) or not self.meaning.strip():
            raise ValueError(
                f"a sentinel's meaning is text, such as 'not a number', not"
                f" {self.meaning!r}"
            )
        object.__setattr__(self, "value", float(self.value))


def parse_nr3(
    text: str, sentinels: Mapping[float, str] = NO_SENTINELS
) -> float | Sentinel:
    """The number ``text`` holds, in NR1, NR2 or NR3 with an optional sign; or a
    ``Sentinel`` when it equals one of ``sentinels``' values, with that value's
    meaning. Whitespace around the number is ignored, and nothing else is: an
    internal space, a unit or a quoted number raises ValueError, as does a number
    too large to hold. ``sentinels`` maps each sentinel value to what it means; a
    table that isn't one (a key that isn't a finite number, or a meaning that isn't
    text) raises before any reply is read. The reading is compared with each key as
    given, never with the key rounded to a float: a whole-number key no float can
    hold matches nothing. The table is copied once, and only the copy is checked
    and matched against."""
    if not isinstance(sentinels, Mapping):
        raise TypeError(f"sentinels is a mapping, not {sentinels!r}")
    table = dict(sentinels)
    for value, meaning in table.items():
        Sentinel(value, meaning)  # checks the entry
    if not isinstance(text, str):
        raise TypeError(f"a reply is text, not {type(text).__name__}")
    number = text.strip(_SPACE)
    if not _NR3.fullmatch(number):
        raise ValueError(f"{text!r} isn't a number in NR1, NR2 or NR3")
    value = float(number)
    if not math.isfinite(value):
        raise ValueError(f"{text!r} is too large to be a reading")
    for key, meaning in table.items():
        if value == key:
            return Sentinel(key, meaning)
    return value
