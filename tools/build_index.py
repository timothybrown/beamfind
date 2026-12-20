"""Generate an instrument's command index from its programmer manual (Design 8).

    uv run python tools/build_index.py [--layout NAME] <manual.pdf> <out.index.json>

It reads the manual with ``pdftotext -layout`` from poppler (if it's missing:
``brew install poppler`` on macOS, the ``poppler-utils`` package on Debian, Ubuntu
and Fedora, ``poppler`` on Arch) and parses the "Commands Listed in
Alphabetical Order" section. The layout names the manual it was written for: ``k2200``
(the default), the Keithley Series 2200 Programming Technical Reference
(2220S-907-01), or ``tek2000``, the Tektronix MSO2000B/DPO2000B Programmer Manual
(077-0738-00). It keeps only facts: each command's header, group and page. It extracts
none of the manual's prose, such as its descriptions of the commands: the catalog
describes each command in its own words. It prints the header count and hash for the
``.headers.sha256`` file, which is updated by hand, after checking the headers against
the manual, never by this script.

``pdftotext -layout`` output separates pages with form feeds. Each page in a section
starts with the section's title as its running head and ends with a footer that
carries its page number, either first ("2-14   Series 2200 ...") or last
("... Programmer Manual   2-15").
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from beamfind.catalog.index import IndexEntry

ALPHABETICAL = "Commands Listed in Alphabetical Order"
GROUPS = "Command Groups"

_PAGE_NUMBER = re.compile(r"\s*(\d+-\d+)\s{2,}\S.*|.*\S\s{2,}(\d+-\d+)\s*")


@dataclass(frozen=True)
class Layout:
    """How one manual prints the entries of its alphabetical section."""

    # A command heading, in column 0: a single word of header characters (group 1),
    # with the manual's set-only or query-only note after it.
    heading: re.Pattern[str]
    # A labelled field of an entry: the label (group 1), indented, then its value in
    # a column (group 2).
    field: re.Pattern[str]
    title: str = ALPHABETICAL


_FIELD_LABELS = "Group|Syntax|Related Commands|Arguments|Returns|Examples"

# The Keithley Series 2200 Programming Technical Reference (2220S-907-01).
K2200 = Layout(
    heading=re.compile(
        r"([A-Za-z0-9*?:\[\]<>]+)(?: \((?:No Query Form|Query Only)\))?"
    ),
    field=re.compile(rf"\s+({_FIELD_LABELS})\s{{2,}}(\S.*)"),
)
# The Tektronix MSO2000B/DPO2000B Programmer Manual (077-0738-00). Its headers also
# have braces, bars, parentheses and underscores in them; one heading has its note
# with no space before it ("PASSWord(No Query Form)", p. 2-221); and an entry may
# have a Conditions field before its Group field.
TEK2000 = Layout(
    heading=re.compile(
        r"([A-Za-z0-9*?:\[\]<>{}|()_]+)(?: ?\((?:No Query Form|Query Only)\))?"
    ),
    field=re.compile(rf"\s+({_FIELD_LABELS}|Conditions)\s{{2,}}(\S.*)"),
)
# The Tektronix AFG2021 Programmer Manual (077-0587-01).
TEKAFG = Layout(
    heading=TEK2000.heading, field=TEK2000.field, title="Command Descriptions"
)
LAYOUTS = {"k2200": K2200, "tek2000": TEK2000, "tekafg": TEKAFG}

_TABLE_HEAD = re.compile(r"(?:Commands?|Header)\s{2,}Description")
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


def build_index(manual_text: str, layout: Layout = K2200) -> list[IndexEntry]:
    """The commands in the manual's alphabetical section, in the manual's order.

    Each entry is a heading in column 0, its description, then labelled fields. The
    header is kept exactly as printed, typos included, without the "(No Query Form)"
    or "(Query Only)" note. The page is the one the heading is on; the group is the
    ``Group`` field's value, wherever the page breaks fall. The description is not
    kept: it is only checked to be there, as a sign that the heading was read as one.
    """
    entries: list[tuple[str, str, list[str]]] = []  # header, page, lines after it
    for number, lines in _pages(manual_text, layout.title):
        for line in lines:
            heading = layout.heading.fullmatch(line.rstrip())
            if heading:
                entries.append((heading[1], number, []))
            elif entries:  # text before the first heading is the section's preface
                entries[-1][2].append(line)
    index = []
    for header, page, lines in entries:
        fields = [layout.field.fullmatch(line) for line in lines]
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

    It reads both layouts' tables, so it takes no layout. A table runs from its
    "Command  Description" (or "Commands" or "Header") line to the first blank line.
    A row starts in the column of that line's first word: column 0 in the 2200
    manual, indented in the Tek one. Its description may wrap onto lines indented
    further. A header cut after a colon goes on at the start of the next line (in
    the Tek manual). A row the manual prints twice is listed twice.
    """
    headers = []
    for number, lines in _pages(manual_text, GROUPS):
        column = None  # inside a table, the column its rows start in
        cut = False  # the last header ended with a colon: the next line finishes it
        for line in lines:
            indent = len(line) - len(line.lstrip())
            if _TABLE_HEAD.fullmatch(line.strip()):
                column, cut = indent, False
            elif not line.strip():
                column = None
            elif column is None or indent > column:
                continue  # text outside a table, or a row's wrapped description
            elif cut:
                headers[-1] += line.split()[0]
                cut = headers[-1].endswith(":")
            else:
                row = _TABLE_ROW.fullmatch(line.strip())
                if row is None:
                    raise ValueError(f"p. {number}: can't read the table row {line!r}")
                headers.append(row[1])
                cut = row[1].endswith(":")
    return headers


def header_hash(headers: list[str]) -> str:
    """The ``.headers.sha256`` file's text: the SHA-256 of the sorted, newline-joined
    headers, then the header count."""
    digest = hashlib.sha256("\n".join(sorted(headers)).encode()).hexdigest()
    return f"{digest}\n{len(headers)}\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="build_index.py",
        description="Generate a command index from a programmer manual.",
    )
    parser.add_argument(
        "--layout",
        choices=LAYOUTS,
        default="k2200",
        help="the manual's layout (default: k2200)",
    )
    parser.add_argument("pdf", type=Path, help="the programmer manual")
    parser.add_argument("out", type=Path, help="the index file to write")
    args = parser.parse_args(argv)
    pdf, out = args.pdf, args.out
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
        index = build_index(text, LAYOUTS[args.layout])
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
