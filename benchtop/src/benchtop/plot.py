"""Turns values into what the page draws: lines as fractions of the plot, and its numbers.

The page only joins the points of each run. So everything that could make a plot say
something else than the data is decided here: **a value that's missing ends a run,** and
digital lines end where their changes do. Long lists are thinned to the lowest and the
highest value of each column, so a spike of one point still shows.
"""

import math
from collections.abc import Iterator
from typing import Any

from benchtop.words import PREFIXES, symbol

type Run = list[tuple[float, float]]
COLUMNS = 1000
SCALED = ("s", "V", "A", "W", "Hz", "ohm", "Ω", "F", "H")


def scale(unit: str, size: float) -> tuple[float, str]:
    """What to divide values as large as ``size`` by, and the unit that they then have."""
    if unit == "s" and size >= 600:
        return (3600.0, "h") if size >= 7200 else (60.0, "min")
    if unit not in SCALED or not size:
        return 1.0, symbol(unit)
    power = max(-12, min(9, math.floor(math.log10(size) / 3) * 3))
    if unit == "s":
        power = min(power, 0)
    return 10.0**power, (PREFIXES | {-12: "p"})[power] + symbol(unit)


def amount(value: float, unit: str) -> str:
    by, shown = scale(unit, abs(value))
    return f"{value / by:.4g} {shown}".strip()


def columns(values: list[float | None], x0: float, dx: float) -> Iterator[Run]:
    """The runs of evenly spaced values, thinned if there are many."""
    size = max(1, math.ceil(len(values) / COLUMNS)) if len(values) > 2 * COLUMNS else 1
    run: Run = []
    for start in range(0, len(values), size):
        there: list[tuple[float, int]] = []
        for i, value in enumerate(values[start : start + size], start):
            if value is not None:
                there.append((value, i))
                continue
            run += _extremes(there, x0, dx)
            there = []
            if run:
                yield run
                run = []
        run += _extremes(there, x0, dx)
    if run:
        yield run


def _extremes(there: list[tuple[float, int]], x0: float, dx: float) -> Run:
    """The lowest and the highest of them, in their order."""
    if not there:
        return []
    ends = {min(there), max(there, key=lambda one: one[0])}
    return [(x0 + i * dx, v) for v, i in sorted(ends, key=lambda one: one[1])]


def recorded(answer: dict[str, Any]) -> list[Run]:
    """The runs of a channel's recording, as Beamfind's door gives it."""
    if "low" in answer:
        pairs = zip(
            zip(answer["low_times_s"], answer["low"], strict=True),
            zip(answer["high_times_s"], answer["high"], strict=True),
            strict=True,
        )
        parts = [
            sorted({low, high}) if low[1] is not None else [] for low, high in pairs
        ]
    else:
        points = zip(answer["times_s"], answer["values"], strict=True)
        parts = [[point] if point[1] is not None else [] for point in points]
    runs: list[Run] = [[]]
    for part, gap in zip(parts, answer.get("gaps", [False] * len(parts)), strict=True):
        runs[-1].extend(part)
        if (gap or not part) and runs[-1]:
            runs.append([])
    return [run for run in runs if run]


def levels(answer: dict[str, Any], line: str) -> list[Run]:
    """One digital line as steps from 0 to 1, as far as its changes are known. Its first
    level can be from a sample before ``from_s``, and holds there."""
    bit, run = int(line[1:]), []
    for its, word in zip(answer["times_s"], answer["words"], strict=True):
        at = max(its, answer["from_s"])
        if run:
            run.append((at, run[-1][1]))
        run.append((at, float(word >> bit & 1)))
    if run:
        run.append((answer["shown_to_s"], run[-1][1]))
    return [run]


def axis(low: float, high: float, unit: str) -> dict[str, Any]:
    """Its unit, and round numbers with where they stand."""
    by, shown = scale(unit, max(abs(low), abs(high)))
    low, high = low / by, high / by  # so that the steps are round in what's shown
    rough = (high - low) / 7
    ten = 10.0 ** math.floor(math.log10(rough))
    step = next(ten * n for n in (1, 2, 5, 10) if ten * n >= rough * 0.999)
    places = max(0, math.ceil(-math.log10(step) - 1e-9))
    first, last = math.ceil(low / step - 1e-9), math.floor(high / step + 1e-9)
    ticks = [
        [round((k * step - low) / (high - low), 5), f"{k * step:.{places}f}"]
        for k in range(first, last + 1)
    ]
    return {"unit": shown, "ticks": ticks}


def around(values: list[float], margin: float = 0.0) -> tuple[float, float]:
    """A range that holds them all and isn't empty."""
    low, high = min(values), max(values)
    room = (high - low) * margin if high > low else abs(high) * 0.1 or 1.0
    return low - room, high + room


def _drawn(lines: list[tuple[str, list[Run]]], x: tuple, y: tuple) -> list[dict]:
    def place(run: Run) -> list[float]:
        flat = []
        for at, value in run:
            flat += [
                round((at - x[0]) / (x[1] - x[0]), 5),
                round((value - y[0]) / (y[1] - y[0]), 5),
            ]
        return flat

    return [{"name": name, "runs": [place(r) for r in runs]} for name, runs in lines]


def plots(
    groups: dict[str, list[tuple[str, list[Run]]]],
    digital: list[tuple[str, list[Run]]],
    x_unit: str,
    covers: list[float],
) -> list[dict[str, Any]]:
    """One plot for each unit, and one for the digital lines. All go over the whole time that
    the data ``covers``, also where values are missing at its start or end."""
    x = around(covers)
    below = axis(*x, x_unit)
    made = []
    for unit, lines in groups.items():
        values = [v for _, runs in lines for run in runs for _, v in run]
        if not values:
            continue
        y = around(values, 0.05)
        drawn = _drawn(lines, x, y)
        made.append({"x": below, "y": axis(*y, unit), "lines": drawn, "lanes": False})
    if digital:
        count, lanes = len(digital), []
        for i, (name, runs) in enumerate(digital):
            base = count - 1 - i + 0.15
            lanes.append((name, [[(at, base + 0.7 * v) for at, v in r] for r in runs]))
        ticks = [
            [round((count - i - 0.5) / count, 5), n] for i, (n, _) in enumerate(digital)
        ]
        side = {"unit": "", "ticks": ticks}
        drawn = _drawn(lanes, x, (0, count))
        made.append({"x": below, "y": side, "lines": drawn, "lanes": True})
    return made
