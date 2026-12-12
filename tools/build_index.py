"""Generate an instrument's command index from its programmer manual (Design 8).

    uv run python tools/build_index.py <manual.pdf> <out.index.json>

It reads the manual with ``pdftotext -layout`` from poppler (if it's missing:
``brew install poppler`` on macOS, the ``poppler-utils`` package on Debian, Ubuntu
and Fedora, ``poppler`` on Arch) and parses the "Commands Listed in
Alphabetical Order" section, written for the Keithley 2200 series programmer manual's
layout. It keeps only facts: each command's header, group and page. It extracts none
of the manual's prose, such as its descriptions of the commands: the catalog
describes each command in its own words. It prints the header count and hash for the
``.headers.sha256`` file, which is updated by hand, after checking the headers against
the manual, never by this script.

``pdftotext -layout`` output separates pages with form feeds. Each page in a section
starts with the section's title as its running head and ends with a footer that
carries its page number, either first ("2-14   Series 2200 ...") or last
("... Programmer Manual   2-15").
"""

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from beamfind.catalog.index import IndexEntry

ALPHABETICAL = "Commands Listed in Alphabetical Order"
GROUPS = "Command Groups"

_PAGE_NUMBER = re.compile(r"\s*(\d+-\d+)\s{2,}\S.*|.*\S\s{2,}(\d+-\d+)\s*")
# A command heading starts in column 0. It is a single word of header characters,
# with the manual's set-only or query-only note after it.
_HEADING = re.compile(r"([A-Za-z0-9*?:\[\]<>]+)(?: \((?:No Query Form|Query Only)\))?")
# A labelled field of an entry: the label, indented, then its value in a column.
_FIELD = re.compile(
    r"\s+(Group|Syntax|Related Commands|Arguments|Returns|Examples)\s{2,}(\S.*)"
)
_TABLE_HEAD = re.compile(r"(?:Command|Header)\s{2,}Description")
_TABLE_ROW = re.compile(r"(\S+)\s{2,}\S.*")


def _pages(manual_text: str, title: str) -> list[tuple[str, list[str]]]:
    """Each page of the section ``title``: its number and the lines between its
    running head and its footer."""
    pages = []
    for page in manual_text.split("\f"):
        lines = page.splitlines()
        text = [i for i, line in enumerate(lines) if line.strip()]
        if not text or lines[text[0]].strip() != title:
            continue
        footer = lines[text[-1]]
        number = _PAGE_NUMBER.fullmatch(footer)
        if number is None:
            raise ValueError(
                f"{title}: no page number in the footer {footer.strip()!r}"
            )
        pages.append((number[1] or number[2], lines[text[0] + 1 : text[-1]]))
    if not pages:
        raise ValueError(
            f"no pages titled {title!r}: is this pdftotext -layout output?"
        )
    return pages


def build_index(manual_text: str) -> list[IndexEntry]:
    """The commands in the manual's alphabetical section, in the manual's order.

    Each entry is a heading in column 0, its description, then labelled fields. The
    header is kept exactly as printed, typos included, without the "(No Query Form)"
    or "(Query Only)" note. The page is the one the heading is on; the group is the
    ``Group`` field's value, wherever the page breaks fall. The description is not
    kept: it is only checked to be there, as a sign that the heading was read as one.
    """
    entries: list[tuple[str, str, list[str]]] = []  # header, page, lines after it
    for number, lines in _pages(manual_text, ALPHABETICAL):
        for line in lines:
            heading = _HEADING.fullmatch(line.rstrip())
            if heading:
                entries.append((heading[1], number, []))
            elif entries:  # text before the first heading is the section's preface
                entries[-1][2].append(line)
    index = []
    for header, page, lines in entries:
        fields = [_FIELD.fullmatch(line) for line in lines]
        first_field = next((i for i, field in enumerate(fields) if field), len(lines))
        groups = [field[2].strip() for field in fields if field and field[1] == "Group"]
        where = f"{header} (p. {page})"
        if len(groups) != 1:
            raise ValueError(f"{where}: expected one Group field, found {len(groups)}")
        if not any(line.strip() for line in lines[:first_field]):
            raise ValueError(f"{where}: no description before its first field")
        index.append(IndexEntry(header, groups[0], page))
    headers = [entry.header for entry in index]
    if twice := sorted({h for h in headers if headers.count(h) > 1}):
        raise ValueError(f"headers listed twice: {', '.join(twice)}")
    return index


def group_table_headers(manual_text: str) -> list[str]:
    """The headers in the manual's command group tables, in order, as printed.

    A table runs from its "Command  Description" (or "Header  Description") line to
    the first blank line. A row starts in column 0; its description may wrap onto
    indented lines. A row the manual prints twice is listed twice.
    """
    headers = []
    for number, lines in _pages(manual_text, GROUPS):
        in_table = False
        for line in lines:
            if _TABLE_HEAD.fullmatch(line.strip()):
                in_table = True
            elif not line.strip():
                in_table = False
            elif in_table and not line[0].isspace():
                row = _TABLE_ROW.fullmatch(line.rstrip())
                if row is None:
                    raise ValueError(f"p. {number}: can't read the table row {line!r}")
                headers.append(row[1])
    return headers


def header_hash(headers: list[str]) -> str:
    """The ``.headers.sha256`` file's text: the SHA-256 of the sorted, newline-joined
    headers, then the header count."""
    digest = hashlib.sha256("\n".join(sorted(headers)).encode()).hexdigest()
    return f"{digest}\n{len(headers)}\n"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: build_index.py <manual.pdf> <out.index.json>", file=sys.stderr)
        return 2
    pdf, out = Path(argv[0]), Path(argv[1])
    try:
        text = subprocess.run(
            ["pdftotext", "-layout", str(pdf), "-"],
            capture_output=True,
            check=True,
            encoding="utf-8",
        ).stdout
    except FileNotFoundError:
        print(
            "needs pdftotext, from poppler: brew install poppler on macOS;"
            " poppler-utils on Debian, Ubuntu and Fedora; poppler on Arch",
            file=sys.stderr,
        )
        return 1
    except subprocess.CalledProcessError as e:
        print(f"pdftotext failed on {pdf}: {e.stderr.strip()}", file=sys.stderr)
        return 1
    try:
        index = build_index(text)
    except ValueError as e:
        print(f"{pdf}: {e}", file=sys.stderr)
        return 1
    data = [asdict(entry) for entry in index]
    out.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"{out}: {len(index)} headers. Their hash, for the .headers.sha256 file:")
    print(header_hash([entry.header for entry in index]), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
