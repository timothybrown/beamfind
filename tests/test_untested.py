"""What's there only because nobody has tested it has an entry in bench-sheets/untested,
and a tag at each place that belongs to it."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LISTS = ROOT / "bench-sheets" / "untested"
TAGGED = ("src", "guide", "bench-sheets", "tests/sim/assumptions")


def test_each_tag_has_one_entry_and_each_entry_a_tag():
    lists = "\n".join(p.read_text(encoding="utf-8") for p in LISTS.glob("*.md"))
    entries = re.findall(r"(?m)^## (\S+)$", lists)
    assert len(set(entries)) == len(entries)
    pages = [p for folder in TAGGED for p in (ROOT / folder).rglob("*.*")]
    tags = set()
    for page in (*pages, ROOT / "INSTRUMENTS.md"):
        if page.suffix in (".py", ".md", ".txt") and page.parent != LISTS:
            text = page.read_text(encoding="utf-8")
            tags |= {*re.findall(r"(?m)(?:# |<!-- |^)untested: (\S+)", text)}
    assert tags == set(entries)
