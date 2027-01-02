"""The newest result of each tool that reads, and each scope's last picture, in memory.
Of a turn-on or a change of settings it's the settings, as read back.

A result counts only while nothing has changed on its instrument since and nobody has read
the outputs again (``ReadMark.current``). So a value can go too early, never too late, but
for two things that nobody tells Beamfind: a change at the panel, and a supply's own timer
that runs out. Whoever shows a value looks at that timer too. On and off never come from
here: they're in the unit's snapshot.

The server offers what each instrument's tool returns, on the event loop, and nothing here
waits. The results aren't changed after that.
"""

import base64
from dataclasses import dataclass
from typing import TYPE_CHECKING

from beamfind.workers import UnitState

if TYPE_CHECKING:
    from beamfind.instruments.base import ToolResult


@dataclass(frozen=True)
class Picture:
    """A scope's screen as it was at ``taken`` (wall time). It's never called current."""

    png: bytes
    taken: float


class Kept:
    def __init__(self) -> None:
        self._results: dict[str, dict[str, ToolResult]] = {}
        self._pictures: dict[str, Picture] = {}

    def offer(self, unit: str, tool: str, result: ToolResult, *, reads: bool) -> None:
        """Keep a result of a tool that ``reads``, if it's marked and newer than the one
        from that tool, and any result's picture."""
        mark = result._mark
        if mark is None:
            return
        if pictures := result.extra_content():
            png = base64.b64decode(pictures[-1].data)
            self._pictures[unit] = Picture(
                png, getattr(result, "taken_wall", mark.began)
            )
        if reads:
            kept = self._results.setdefault(unit, {})
            if tool not in kept or kept[tool]._mark.number < mark.number:
                kept[tool] = result

    def current(self, unit: str, state: UnitState) -> dict[str, ToolResult]:
        """Each tool's result that still counts, by the tool's own name."""
        kept = self._results.get(unit, {})
        return {tool: r for tool, r in kept.items() if r._mark.current(state)}

    def picture(self, unit: str) -> Picture | None:
        return self._pictures.get(unit)
