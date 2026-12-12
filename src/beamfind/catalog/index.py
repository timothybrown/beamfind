"""An instrument's command index (Design 8), which command_search reads.

The index lists every command in the programmer manual: its header as printed, its
group and its page. These are facts; it keeps none of the manual's text. It is
generated from the manual (``tools/build_index.py``). It finds commands; it doesn't
make them executable: that is the hand-reviewed catalog's job (``catalog.model``),
joined to the index by header. The catalog's own description of each command is what
``search`` matches besides the header and group, and what command_search shows.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import ConfigDict, StrictStr, TypeAdapter, ValidationError
from pydantic.dataclasses import dataclass

from beamfind.config import ConfigError


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class IndexEntry:
    header: StrictStr  # exactly as printed, typos included
    group: StrictStr
    page: StrictStr  # as printed in the footer, e.g. "2-35"


_ENTRIES = TypeAdapter(list[IndexEntry])


def load_index(path: Path) -> list[IndexEntry]:
    """Read and check an index file: a JSON list of entries, one per header."""
    try:
        data = json.loads(path.read_bytes())
    except OSError as e:
        raise ConfigError(f"{path}: can't read it: {e.strerror}") from e
    except ValueError as e:  # not JSON, or not UTF-8
        raise ConfigError(f"{path}: {e}") from e
    try:
        entries = _ENTRIES.validate_python(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()
        )
        raise ConfigError(f"{path}: {problems}") from e
    seen: set[str] = set()
    for entry in entries:
        # command_search joins the index to the catalog by header.
        if entry.header in seen:
            raise ConfigError(f"{path}: header {entry.header!r} is listed twice")
        seen.add(entry.header)
    return entries


# Builder's number: a shorter word ("v", "a") appears in nearly every entry.
MIN_WORD = 2
# A word: letters and digits in any script, so "μV" is one word, not a separator
# and "v".
_WORD = re.compile(r"[^\W_]+")


def query_words(query: str) -> list[str]:
    """The words ``search`` looks for: each run of letters and digits (in any
    script), case-folded, once each, in order, leaving out those shorter than
    MIN_WORD. Case folding, not lower-casing, makes the micro sign that keyboards
    type (U+00B5) the Greek mu the manual prints (U+03BC)."""
    found = dict.fromkeys(_WORD.findall(query.casefold()))
    return [word for word in found if len(word) >= MIN_WORD]


def search(
    index: list[IndexEntry],
    query: str,
    limit: int = 10,
    descriptions: Mapping[str, str] | None = None,
) -> list[IndexEntry]:
    """The entries that match the query's words, best first.

    ``descriptions`` maps a header to the catalog's own description of that command;
    a header it lacks (not in the catalog) has none. The query is only words
    (``query_words``): letters and digits, case ignored (case-folded on both sides);
    anything else separates them, and words shorter than MIN_WORD are left out. A
    word matches a field (header, group or description) when it appears anywhere in
    it, so "volt" finds "VOLTage". An entry scores one for each word in each field it
    matches, so a word in the header and the description counts twice. Entries that
    match nothing are left out; ties are ordered by header.
    """
    words = query_words(query)
    descriptions = descriptions or {}
    scored = []
    for entry in index:
        fields = (
            entry.header.casefold(),
            entry.group.casefold(),
            descriptions.get(entry.header, "").casefold(),
        )
        score = sum(word in field for word in words for field in fields)
        if score:
            scored.append((-score, entry.header, entry))
    scored.sort(key=lambda item: item[:2])
    return [entry for _, _, entry in scored[:limit]]
