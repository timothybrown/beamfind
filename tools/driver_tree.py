"""Draw the tree of driver classes in ``assets/``, from the drivers that Beamfind loads.

    uv run python tools/driver_tree.py

Run it after adding a family or a class, or once a model has been tried on a real bench.
The families, their models and what was tried come from the code. ``CLASSES`` has the words
for each equipment class, in the picture's order.

``--out`` draws somewhere else, and ``--plans`` adds families that aren't in the code yet:
a JSON list of ``{"under": "MeterDriver", "name": …, "models": …, "state": …}``."""

import argparse
import json
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

from beamfind.instruments.base import _EQUIPMENT_CLASSES, Driver
from beamfind.instruments.loader import load_drivers

ASSETS = Path(__file__).resolve().parents[1] / "assets"
CLASSES = {
    "Driver": ("Every instrument", "identity, approvals"),
    "SupplyDriver": ("Power supply", "limits, turn-on, turn-off"),
    "MainSwitchSupply": ("One main switch", "lights enabled channels"),
    "SeparateSwitchSupply": ("A switch per output", "or one that turns on all"),
    "DigitalScope": ("Oscilloscope", "status, screenshots"),
    "CountingScope": ("Counts its records", "settings, captures, setups"),
    "UncountedScope": ("Doesn't count them", "settings, new ones by guess"),
    "EventScope": ("Marks a trigger", "settings, new ones by marks"),
    "AnalogScope": ("Analog oscilloscope", "cursors, readings, setups"),
    "MeterDriver": ("Meter", "readings"),
    "Multimeter": ("Multimeter", "volts, ohms and amps"),
    "Counter": ("Counter", "frequency and time"),
    "GeneratorDriver": ("Generator", "signal limits, live changes"),
    "LoadDriver": ("Electronic load", "limits, timer, input"),
    "SwitchDriver": ("Relay switch", "opens before it closes"),
}
# Only what several have in common, so what's on them hangs on the class or family above.
LEFT_OUT = ("ScopeDriver", "GeneratorScope", "GeneratorEventScope")
THEMES = {
    "light": {
        "page": "#FBFCFA", "box": "#FFFFFF", "class": "#EAF3EC", "root": "#15231C",
        "line": "#A9BBAE", "text": "#15231C", "soft": "#4A5B50", "on_root": "#F2F5EF",
        "tried": "#087E24", "manual": "#955800", "plan": "#6B7A70",
    },
    "dark": {
        "page": "#0E1511", "box": "#17211B", "class": "#1F3026", "root": "#B6CDB9",
        "line": "#4B6353", "text": "#F2F5EF", "soft": "#B6CDB9", "on_root": "#0E1511",
        "tried": "#42ED3A", "manual": "#F0B04A", "plan": "#93A598",
    },
}  # fmt: skip
SANS = "system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
COLUMNS = ((20, 178), (238, 212), (490, 204), (734, 322))  # (x, width), root to family
WIDTH, HIGH, GAP, INDENT = 1076, 72, 12, 26


@dataclass
class Node:
    name: str  # the class
    title: str
    line: str
    state: str = ""  # of a family: "tried", "manual" or "plan"
    said: str = ""  # the state in words
    children: list[Node] = field(default_factory=list)
    x: float = 0
    y: float = 0
    width: float = 0

    @property
    def middle(self) -> float:
        return self.y + HIGH / 2

    @property
    def last_column(self) -> bool:
        """What's below it goes under it, moved in: a family, or a class that deep."""
        return self.x >= COLUMNS[3][0]


def family(cls: type[Driver]) -> Node:
    rows = [row for row in cls.models if getattr(row, "supported", True)]
    names = list(dict.fromkeys(row.idn_model for row in rows))
    tried = [row.idn_model for row in rows if row.bench_checked]
    if tried:
        state, said = "tried", f"{', '.join(tried)} tried on a real bench"
    elif any(row.from_manual for row in rows):
        state, said = "manual", "from its manual, not tried yet"
    else:
        state, said = "manual", "not tried yet"
    models = ", ".join(names)
    if len(models) + models.count("M") > 30:  # more than the box is wide
        models = f"{len(names)} models"
    title = cls.family_label.replace(" dialect", " family")
    return Node(cls.__name__, title, models, state, said)


def tree(plans: list[dict[str, str]]) -> Node:
    """Each class under the nearest one above it that is an equipment class or a family."""
    families = {cls: family(cls) for cls in load_drivers(None).values()}
    known = {cls.__name__: cls for cls in _EQUIPMENT_CLASSES | {Driver}}
    for name in LEFT_OUT:
        del known[name]
    nodes = {name: Node(name, *_words(name)) for name in sorted(known, key=_order)} | {
        node.name: node for node in families.values()
    }
    for cls in [*(known[name] for name in sorted(known, key=_order)), *families]:
        above = next((k.__name__ for k in cls.__mro__[1:] if k.__name__ in nodes), None)
        if above is not None:
            nodes[above].children.append(nodes[cls.__name__])
    for plan in plans:
        planned = Node("", plan["name"], plan["models"], "plan", plan["state"])
        nodes[plan["under"]].children.append(planned)
    return _pruned(nodes["Driver"])


def _order(name: str) -> tuple[int, str]:
    return list(CLASSES).index(name) if name in CLASSES else len(CLASSES), name


def _words(name: str) -> tuple[str, str]:
    return CLASSES.get(name, (name, ""))


def _pruned(node: Node) -> Node:
    """Without the classes that no family uses yet."""
    node.children = [
        child for child in map(_pruned, node.children) if child.state or child.children
    ]
    return node


def place(node: Node, depth: int, top: float) -> float:
    """Give it and all below it their places from ``top`` down. Returns where it ends."""
    column = 3 if node.state else depth
    node.x, node.width = COLUMNS[column]
    if node.last_column:
        node.y, end = top, top + HIGH + GAP
        for child in node.children:
            end = place(child, 3, end)
            child.x, child.width = child.x + INDENT, child.width - INDENT
        return end
    end = top
    for child in node.children:
        end = place(child, depth + 1, end)
    node.y = (node.children[0].y + node.children[-1].y) / 2
    return end


def draw(node: Node, theme: dict[str, str]) -> list[str]:
    parts, line = [], f'fill="none" stroke="{theme["line"]}" stroke-width="2"'
    for child in node.children:
        dashes = ' stroke-dasharray="5 5"' if child.state == "plan" else ""
        if node.last_column:
            x, turn = node.x + INDENT / 2, child.middle - 8
            way = (
                f"M{x} {node.y + HIGH}V{turn}Q{x} {child.middle} {x + 8} {child.middle}"
            )
            parts.append(f'<path d="{way}H{child.x}" {line}{dashes}/>')
        else:
            start, trunk = node.x + node.width, node.x + node.width + 20
            way = f"M{start} {node.middle}H"
            if abs(child.middle - node.middle) < 1:
                way += f"{child.x}"
            else:
                bend = 8 if child.middle > node.middle else -8
                way += (
                    f"{trunk - 8}Q{trunk} {node.middle} {trunk} {node.middle + bend}"
                    f"V{child.middle - bend}"
                    f"Q{trunk} {child.middle} {trunk + 8} {child.middle}H{child.x}"
                )
            parts.append(f'<path d="{way}" {line}{dashes}/>')
    for child in node.children:
        parts += draw(child, theme)
    return parts + _box(node, theme)


def _box(node: Node, theme: dict[str, str]) -> list[str]:
    root = node.name == "Driver"
    fill = theme["root" if root else "box" if node.state else "class"]
    strong, soft = (theme["on_root"],) * 2 if root else (theme["text"], theme["soft"])
    dashes = ' stroke-dasharray="5 5"' if node.state == "plan" else ""
    x, parts = node.x + 14, []

    def text(row: int, words: str, colour: str, size: float, more: str = "") -> None:
        at = f'x="{x}" y="{node.y + 24 + 19 * row}"'
        words = escape(words, quote=False)
        parts.append(
            f'<text {at} font-size="{size}" fill="{colour}"{more}>{words}</text>'
        )

    parts.append(
        f'<rect x="{node.x}" y="{node.y}" width="{node.width}" height="{HIGH}" rx="8"'
        f' fill="{fill}" stroke="{theme["line"]}" stroke-width="1.5"{dashes}/>'
    )
    text(0, node.title, strong, 16, ' font-weight="600"')
    if node.state:
        text(1, node.line, soft, 13)
        dot = theme[node.state]
        inside = dot if node.state == "tried" else fill
        parts.append(
            f'<circle cx="{x + 5}" cy="{node.y + 57.5}" r="4" fill="{inside}"'
            f' stroke="{dot}" stroke-width="2"/>'
        )
        x += 17
        text(2, node.said, dot, 13)
    else:
        text(1, node.name, soft, 12.5, f' font-family="{MONO}"')
        text(2, node.line, soft, 13)
    return parts


def picture(root: Node, theme: dict[str, str]) -> str:
    high = place(root, 0, 20) - GAP + 20
    shown = (
        "The tree of Beamfind's driver classes, from Driver to each instrument family"
    )
    size = f'viewBox="0 0 {WIDTH} {high:g}" role="img" font-family="{SANS}"'
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" {size}>',
            f"<title>{shown}</title>",
            f'<rect width="{WIDTH}" height="{high:g}" rx="12" fill="{theme["page"]}"/>',
            *draw(root, theme),
            "</svg>\n",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Draw the tree of driver classes.")
    parser.add_argument("--out", type=Path, default=ASSETS, help="folder (assets)")
    parser.add_argument("--plans", type=Path, help="families to add, as JSON")
    given = parser.parse_args()
    plans = json.loads(given.plans.read_text()) if given.plans else []
    for name, theme in THEMES.items():
        path = given.out / f"driver-tree-{name}.svg"
        path.write_text(picture(tree(plans), theme))
        print(path)


if __name__ == "__main__":
    main()
