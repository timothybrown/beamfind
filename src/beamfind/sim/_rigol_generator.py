"""The generator inside a Rigol scope whose name has an S, as far as it's switched on and
off. What it gives isn't simulated. ``SIM_ASSUMPTIONS`` of each scope has what's a guess."""

import re
from typing import Any

from beamfind.sim.rigol_dp800 import _header, _Refused

_BOOL = {"ON": True, "1": True, "OFF": False, "0": False}


class GeneratorInside:
    """Before ``RecordingScope`` in a scope's bases. ``live`` is what tests judge by: the
    outputs that give a signal, whatever the scope says."""

    model: str
    generator_outputs: tuple[int, ...] = (1,)
    generator_command: re.Pattern[str]  # with the output's number, if it has two
    bode_command: re.Pattern[str] | None = None
    generator_says = ("0", "1")

    def _power_up(self) -> None:
        self._on: set[int] = set()
        self._sweeps, self._after_sweep = False, set()
        # A question's name, and what it's answered with instead. None is no answer.
        self.odd: dict[str, str | None] = {}
        super()._power_up()

    @property
    def has_generator(self) -> bool:
        return "S" in self.model.removeprefix("DS").removeprefix("MSO")

    @property
    def live(self) -> set[int]:
        return {1} if self._sweeps else set(self._on)

    def panel_generator(self, *on: int) -> None:
        self._on = set(on)

    def panel_bode(self, runs: bool) -> None:
        """Its end puts the output back to what it was, and the output's switch reads off
        meanwhile. Both are the harder guess."""
        if runs and not self._sweeps:
            self._after_sweep, self._on = self._on, set()
        elif self._sweeps and not runs:
            self._on = self._after_sweep
        self._sweeps = runs

    def _run_command(self, header: str, query: bool, rest: str) -> Any:
        if self.has_generator:
            for name, pattern in (
                ("output", self.generator_command),
                ("bode", self.bode_command),
            ):
                if pattern is not None and (found := pattern.fullmatch(header)):
                    n = int(found[1]) if pattern.groups else 1
                    return self._switch(name, n, None if query else rest)
        return super()._run_command(header, query, rest)

    def _switch(self, name: str, n: int, to: str | None) -> str | None:
        if to is None:
            now = self._sweeps if name == "bode" else n in self._on
            return self.odd.get(name, self.generator_says[now])
        if to not in _BOOL:
            raise _Refused(-224)
        if name == "bode":
            self.panel_bode(_BOOL[to])
        elif _BOOL[to]:
            self._on.add(n)
        else:
            self._on.discard(n)
        return None


DS1000Z_OUTPUT = re.compile(
    _header(":OUTPut<n>[:STATe]").pattern.replace(r"\d*", "[12]")
)
DHO800_OUTPUT = _header(":SOURce:OUTPut:STATe")
DHO800_BODE = _header(":BODeplot:RUNStop")
