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
from beamfind.load.limits import LoadModelRow, shutoff_last_read, with_symbol
from beamfind.load.types import QUANTITIES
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
    display = "vfd matrix green"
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

    # What caps its settings, as last read. None is unread.
    _caps = MappingProxyType({"amps": None, "watts": None})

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

    # untested: itech-shutoff-order
    # untested: itech-watts-hold
    def read_changed(self, ctx: SequenceContext) -> dict[str, float | None]:
        """The shutoff's switch is last, so that it never runs with what the panel left."""
        of = {"volts": "volts", **self.level_settings}
        of |= {"cap_amps": "amps", "cap_watts": "watts"}
        found = {name: self._number(ctx, setting) for name, setting in of.items()}
        self._caps = {"amps": found["cap_amps"], "watts": found["cap_watts"]}
        entry = "current.shutoff.{}.read"
        found |= {n: self._byte(ctx, entry.format(n)) for n in ("delay", "state")}
        first = ("volts", "cap_amps", "cap_watts")
        return {n: found[n] for n in (*first, "amps", "watts", "delay", "state")}

    with_amps = MappingProxyType({"delay": DELAY_S, "state": 1})

    def said(self, name: str, value: float | None) -> tuple[str, str]:
        if name in QUANTITIES:
            return super().said(name, value)
        what = {
            "delay": "The delay of its shutoff for amps",
            "state": "Its shutoff for amps",
        }
        shown = {None: "unknown", 0: "off", 1: "on"}.get(value, str(value))
        if name == "delay":
            shown = "unknown" if value is None else f"{value:g} s"
        elif name != "state" and value is not None:
            shown = with_symbol(self._more[name], value)
        return what.get(name, f"Its limit for {self._more[name]}"), shown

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
        found = self.read_changed(ctx)
        levels, on = {q: found[q] for q in QUANTITIES}, found["state"]
        if on == 0:  # what it had while it was on says nothing any more
            self._last_levels = {**self._last_levels, "amps": None}
            self._notice(ctx, shutoff_last_read(self.unit.name, "amps"), None)
        if self._purpose == "read":
            self._note_panel(ctx, found)
        return levels if on == 1 else levels | {"amps": None}

    def _note_panel(
        self, ctx: SequenceContext, levels: Mapping[str, float | None]
    ) -> None:
        """What its panel shows for its shutoff and for Max-P, to compare."""
        delay, on = levels["delay"], levels["state"]
        amps, wait = (
            "unknown" if each is None else f"{each:g}"
            for each in (levels["amps"], delay)
        )
        says = "The load's shutoff for amps (A-LIMIT) couldn't be read."
        if on in (0, 1):
            switch = "on" if on else "off"
            says = f"The load's shutoff for amps (A-LIMIT) is {switch}: {amps} A, {wait} s."
        if on == 0:
            says += " A turn-on with max_amps switches it on."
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
