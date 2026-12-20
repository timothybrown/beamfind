"""The command matrix must preserve alternatives in printed headers."""

import re

from beamfind.catalog.model import load_catalog
from beamfind.instruments.base import CATALOG_DIR
from tools.coverage import coverage, form_status, main


def test_coverage_preserves_header_alternatives_and_escapes_prose():
    catalog = load_catalog(CATALOG_DIR / "tek_afg.json")
    alternatives = [e for e in catalog.entries if "|" in e.header]
    assert len(alternatives) == 10
    alternatives[0].refused = "use A | B"
    matrix = coverage(catalog)
    for row, entry in zip(matrix.splitlines()[2:], catalog.entries, strict=True):
        # Markdown splits on unescaped pipes even inside code spans.
        cells = re.split(r"(?<!\\)\|", row[1:-1])
        assert [cell.strip().replace(r"\|", "|") for cell in cells] == [
            f"`{entry.header}`",
            entry.page,
            form_status(catalog, entry, "set"),
            form_status(catalog, entry, "query"),
        ]
    assert r"refused: use A \| B" in matrix


def test_coverage_cli_preserves_literal_headers_and_offers_a_markdown_table(capsys):
    path = CATALOG_DIR / "tek_afg.json"
    catalog = load_catalog(path)
    assert main([str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "```text" and lines[-1] == "```"
    for row, entry in zip(lines[3:-1], catalog.entries, strict=True):
        assert row.startswith(f"| `{entry.header}`")
        assert len(row[1:-1].split(" | ")) == 4
    assert main(["--markdown", str(path)]) == 0
    assert capsys.readouterr().out == coverage(catalog)
