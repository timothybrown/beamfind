"""Print a catalog's coverage matrix (Design 7.2): what each command form can do.

    uv run python tools/coverage.py catalogs/keithley2230.json
    uv run python tools/coverage.py --markdown catalogs/tek_afg.json

When a header contains a pipe, the CLI keeps its literal spelling in a fenced
text table. Use --markdown for a Markdown table with escaped pipes in that case.

There is one row per entry with the header as the manual prints it,
its page, and the status of its set and of its query form, each one of

- ``executable (<effect>)``: a direct command may send it; a query verified per
  profile adds, for each profile, the exact texts the bench verified there, which
  are all it sends on that profile;
- ``internal: <reason>``: only the driver's sequences and the worker send it;
- ``refused: <reason>``: nobody sends it;
- ``unverified``: a query the catalog requires to be verified on the bench, not yet
  verified (on any profile);
- for a form that cites its manual's page, that page for each profile. It lets the form
  go to a model that nobody has confirmed, and to no other;
- ``-``: the entry has no such form.
"""

import sys
from pathlib import Path
from typing import Literal

from beamfind.catalog.model import Catalog, Entry, load_catalog
from beamfind.config import ConfigError


def form_status(catalog: Catalog, entry: Entry, kind: Literal["set", "query"]) -> str:
    """The status of ``entry``'s set or query form, as the matrix shows it."""
    form = getattr(entry, kind)
    status = _status(catalog, entry, kind)
    if form is None or not form.manual_by_profile:
        return status
    cited = "; ".join(
        f"{profile}: " + ", ".join(f"{text} ({page})" for text, page in pages.items())
        for profile, pages in sorted(form.manual_by_profile.items())
    )
    return f"{status}; from the manual on {cited}"


def _status(catalog: Catalog, entry: Entry, kind: Literal["set", "query"]) -> str:
    form = getattr(entry, kind)
    if entry.refused is not None:  # refused as a whole, with or without forms
        return f"refused: {entry.refused}"
    if form is None:
        return "-"
    if form.refused is not None:
        return f"refused: {form.refused}"
    if form.internal is not None:
        return f"internal: {form.internal}"
    if kind == "query" and catalog.unverified(form, any_profile=True) is not None:
        return "unverified"
    if kind == "query" and form.verified_by_profile:
        verified = "; ".join(
            f"{profile}: {', '.join(sorted(records)) or 'none'}"
            for profile, records in sorted(form.verified_by_profile.items())
        )
        return f"executable ({form.effect.name}; verified on {verified})"
    return f"executable ({form.effect.name})"


def coverage(catalog: Catalog, *, literal_headers: bool = False) -> str:
    """Keep the matrix safe to render even when a header contains alternatives."""
    fenced = literal_headers and any("|" in e.header for e in catalog.entries)
    rows = ["| Header | Page | Set | Query |", "|---|---|---|---|"]
    for entry in catalog.entries:
        cells = [
            entry.page,
            form_status(catalog, entry, "set"),
            form_status(catalog, entry, "query"),
        ]
        header = entry.header if fenced else entry.header.replace("|", r"\|")
        rows.append(
            f"| `{header}` | "
            + " | ".join(cell.replace("|", r"\|") for cell in cells)
            + " |"
        )
    if fenced:
        rows = ["```text", *rows, "```"]
    return "\n".join(rows) + "\n"


def main(argv: list[str]) -> int:
    markdown = argv[:1] == ["--markdown"]
    if markdown:
        argv = argv[1:]
    if len(argv) != 1:
        print("usage: coverage.py [--markdown] <catalog.json>", file=sys.stderr)
        return 2
    try:
        catalog = load_catalog(Path(argv[0]))
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    print(coverage(catalog, literal_headers=not markdown), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
