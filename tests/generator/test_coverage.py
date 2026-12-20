"""The command matrix must preserve alternatives in printed headers."""

from beamfind.catalog.model import load_catalog
from beamfind.instruments.base import CATALOG_DIR
from tools.coverage import coverage


def test_coverage_preserves_header_alternatives_and_escapes_prose():
    catalog = load_catalog(CATALOG_DIR / "tek_afg.json")
    alternatives = [e for e in catalog.entries if "|" in e.header]
    assert len(alternatives) == 9
    alternatives[0].refused = "use A | B"
    matrix = coverage(catalog)
    for entry in alternatives:
        assert f"| `{entry.header}` |" in matrix
    assert r"refused: use A \| B" in matrix
