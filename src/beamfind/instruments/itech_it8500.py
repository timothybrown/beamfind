"""ITECH's IT8500+ electronic loads, which speak BK's 8500 frames (``FramedLoad``).

Nobody on the project has one. F is ITECH's frame guide, 8500-401 version 1.1, and U its
IT8500+ user manual, version 2.2.

It has what a BK doesn't: a shutoff of its own for amps, with a level, a delay and a switch
(F p. 22). Above that level for longer than the delay the load turns its input off (U p.
41). A turn-on sets all three, and the limit that caps the current setting (0x24) to the
same amps. If that limit holds the current there, the load stays on. So the warning for amps
means that it holds while the input is on, and that it has shut off once it's off.

At its watts it only holds, and what holds is the hardware's protection, Max-P in its menu
(U pp. 25 and 42; 0x02, F pp. 21 and 22). The most input power (0x26, F p. 14) caps the power
setting. A turn-on sets both. It has a shutoff for watts too, but F has no command that
switches it on."""

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from beamfind.instruments.bk_8500 import WHO, FramedLoad, State, load_row, simulated
from beamfind.load.approval import Levels, step_of
from beamfind.load.limits import (
    LoadModelRow,
    held_to,
    shutoff_last_read,
    with_symbol,
)
from beamfind.workers import SequenceContext

# untested: itech-amps-delay
# F gives no unit (p. 22). The panel has seconds (U p. 25).
DELAY_S: Final = 1


def _row(
    model: str,
    volts: float,
    amps: float,
    watts: float,
    step: float = 0.001,
    ohms: float = 0.05,
) -> LoadModelRow:
    """U pp. 50 to 63, or ITECH's data sheet (2018, pp. 8 to 10) where that's stricter. The
    steps are the high range's."""
    of = {"maker": "ITECH", "profile": "itech", "ohms": (ohms, 7500)}
    return load_row(model, volts, amps, watts, step, watts_step=0.01, **of)


class ITECHIT8500(FramedLoad):
    model = "itech_it8500"
    simulator = simulated("IT8512+")
    models = (
        _row("IT8511+", 120, 30, 150),
        _row("IT8511A+", 150, 30, 150, ohms=0.1),
        _row("IT8511B+", 500, 10, 150, ohms=0.5),
        _row("IT8512+", 120, 30, 300),
        _row("IT8512A+", 150, 30, 300),
        _row("IT8512B+", 500, 15, 300, ohms=0.3),
        _row("IT8512C+", 120, 60, 300),
        _row("IT8512H+", 800, 5, 300, ohms=2),
        _row("IT8513A+", 150, 60, 400, ohms=0.1),
        _row("IT8513B+", 500, 30, 600, 0.01),
        _row("IT8513C+", 120, 120, 600, 0.01),
        _row("IT8514B+", 500, 60, 1500, 0.01),
        _row("IT8514C+", 120, 240, 1500, 0.01),
        _row("IT8516C+", 120, 240, 3000, 0.01),
    )
    family_label = "ITECH IT8500+"
    # untested: itech-name
    identity_sequence = WHO
    # untested: itech-watts-hold
    holds = frozenset({"watts"})
    level_settings = MappingProxyType({"amps": "shutoff", "watts": "max_power"})
    # untested: itech-amps-delay
    trip_time = (
        "a second for the amps, if its delay counts in seconds as at its panel, and a time"
        " that its manual doesn't give for the volts"
    )
    # untested: itech-amps-unit
    # untested: bk-after-a-trip
    unsure = (
        "whether it shuts off at the amps that Beamfind sets, what its input reads after"
        " that, or whether it then comes on again by itself"
    )
    # U pp. 14 and 19.
    panel_way = (
        "Press Local to unlock the panel. Then press On/Off once if the display doesn't"
        " show OFF. If unsure, disconnect the source."
    )

    # What caps its settings, and its shutoff's delay and switch, as last read. None is
    # unread.
    _caps = MappingProxyType({"amps": None, "watts": None})
    _shutoff = None, None

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """Only five characters of the name fit, without the IT (a guess). They tell the 14
        apart, "8511+" from "8511A". Any other name stays as it came, and is refused."""
        # untested: itech-name
        names = {row.idn_model[2:7]: row.idn_model for row in cls.models}
        maker, *rest = super().identity_fields(reply) or [""]
        return [maker, names.get(rest[0], rest[0]), *rest[1:]] if rest else []

    # untested: itech-amps-unit
    def amps_doubt(self, amps: float) -> str:
        if self.identity is not None and not self.identity.unconfirmed:
            return ""
        most = with_symbol("amps", float(Decimal(str(amps)) * 10))
        return (
            "Nobody has checked the unit of its amps shutoff yet: it may act only at"
            f" {most}."
        )

    # untested: itech-shutoff-flag
    def holds_now(self, said: State) -> frozenset[str]:
        return super().holds_now(said) | ({"amps"} if said.on else set())

    # What a turn-on changes beside the levels that people see: the two that cap its settings,
    # and its shutoff's delay and switch.
    _more = MappingProxyType(
        {"cap_amps": "amps", "cap_watts": "watts", "delay": None, "state": None}
    )

    def read_changed(self, ctx: SequenceContext) -> dict[str, float | None]:
        of = {"volts": "volts", **self.level_settings, "cap_amps": "amps"}
        found = {
            n: self._number(ctx, s) for n, s in {**of, "cap_watts": "watts"}.items()
        }
        entry = "current.shutoff.{}.read"
        return found | {n: self._byte(ctx, entry.format(n)) for n in ("delay", "state")}

    def changed_to(self, levels: Levels) -> dict[str, float]:
        # The shutoff's level goes back last of the three, since it says whose they are.
        caps = {"cap_amps": levels.amps, "cap_watts": levels.watts}
        return {"delay": DELAY_S, "state": 1} | super().changed_to(levels) | caps

    def limited_by(self, name: str) -> str | None:
        return self._more.get(name, name)

    def part_of(self, name: str) -> str:
        return "amps" if name in ("delay", "state") else name

    def shown(self, back: Mapping[str, float]) -> dict[str, float | None]:
        off = {"amps": None} if back.get("state") == 0 else {}
        return super().shown(back) | off

    def put_setting(self, ctx: SequenceContext, name: str, value: float) -> None:
        if name in ("delay", "state"):
            self._set(ctx, f"current.shutoff.{name}", name, value)
        else:
            setting = self.level_settings.get(name, self._more.get(name, name))
            self._set_number(ctx, setting, value)

    def _byte(self, ctx: SequenceContext, entry: str) -> int | None:
        reply = self._ask_for(ctx, entry)
        return None if reply is None else bytes.fromhex(reply)[0]

    def read_levels(self, ctx: SequenceContext) -> dict[str, float | None]:
        """The amps are those of its shutoff, and unknown while that's off. The watts are
        those of Max-P."""
        levels = super().read_levels(ctx)
        self._caps = {quantity: self._number(ctx, quantity) for quantity in self._caps}
        delay = self._byte(ctx, "current.shutoff.delay.read")
        on = self._byte(ctx, "current.shutoff.state.read")
        self._shutoff = delay, on
        if on == 0:  # what it had while it was on says nothing any more
            self._last_levels = {**self._last_levels, "amps": None}
            self._notice(ctx, shutoff_last_read(self.unit.name, "amps"), None)
        if self._purpose == "read":
            self._note_panel(ctx, levels)
        return levels if on == 1 else levels | {"amps": None}

    def _note_panel(
        self, ctx: SequenceContext, levels: Mapping[str, float | None]
    ) -> None:
        """What its panel shows for its shutoff and for Max-P, to compare."""
        delay, on = self._shutoff
        amps, wait = (
            "unknown" if each is None else f"{each:g}"
            for each in (levels["amps"], delay)
        )
        says = "The load's shutoff for amps (A-LIMIT) couldn't be read."
        if on in (0, 1):
            switch = "on" if on else "off"
            says = f"The load's shutoff for amps (A-LIMIT) is {switch}: {amps} A, {wait} s."
        if on == 0:
            says += " A turn-on sets it and switches it on."
        watts = levels["watts"]
        holds = "Its limit for watts (Max-P) couldn't be read."
        if watts is not None:
            holds = f"The load holds the power at {watts:g} W (Max-P)."
        ctx.note(f"{says} {holds}")

    def own_limit(
        self, quantity: str, levels: Mapping[str, float | None]
    ) -> float | None:
        """For the amps it's 0x24, and not the shutoff's level. For the watts it's 0x26 or
        Max-P, whichever is lower."""
        cap, level = self._caps.get(quantity), levels.get(quantity)
        if quantity != "watts":
            return cap if quantity == "amps" else level
        return min((each for each in (cap, level) if each is not None), default=None)

    # untested: itech-shutoff-order
    # untested: itech-watts-hold
    def set_shutoff(self, ctx: SequenceContext, levels: Levels) -> None:
        """The shutoff is switched on last, so that it never runs with what the panel left."""
        self._set_number(ctx, "max_power", levels.watts)
        self._set_number(ctx, "shutoff", levels.amps)
        self._set(ctx, "current.shutoff.delay", "delay", DELAY_S)
        self._set(ctx, "current.shutoff.state", "state", 1)

    def shutoff_problem(self, levels: Levels) -> str | None:
        delay, on = self._shutoff
        if on != 1:
            return f"Its shutoff for amps reads {'off' if on == 0 else 'unknown'}"
        if delay != DELAY_S:
            reads = "unknown" if delay is None else f"{delay} s"
            return f"The delay of its shutoff for amps reads {reads}, not {DELAY_S} s"
        for quantity, cap in self._caps.items():
            approved = getattr(levels, quantity)
            step = step_of(self._rated(), quantity)
            if cap is None or not held_to(approved, cap, step):
                reads = "unknown" if cap is None else with_symbol(quantity, cap)
                return (
                    f"Its limit for {quantity} reads {reads}, not the approved"
                    f" {with_symbol(quantity, approved)}"
                )
        return None
