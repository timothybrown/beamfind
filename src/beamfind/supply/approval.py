"""What a person approves when a supply's outputs turn on: what each output holds, what
the turn-on does with the supply's own shutoffs, and the lines that say so.

The lines are the server's, compared word for word with the call's. A long prompt opens
at its end, so what the turn-on does is the last one, and what may stop a person comes
right before it. Nothing here talks to a supply."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from beamfind.catalog.scpi import _decimal as shown
from beamfind.instruments.base import OutputState, ToolError
from beamfind.supply.limits import Rated
from beamfind.supply.types import Quantity, Trip
from beamfind.words import listed

# Each shutoff's name, its unit and its key at the panel.
SHUTOFFS: Final = {
    "volts": ("over-voltage shutoff", "V", "OVP"),
    "amps": ("over-current shutoff", "A", "OCP"),
}


def exact(value: float) -> Decimal:
    return Decimal(str(value))


def at(volts: float, amps: float) -> str:
    return f"at {shown(volts)} V, {shown(amps)} A"


def reads(quantity: Quantity, trip: Trip) -> str:
    tripped = ", tripped" if trip.tripped else ""
    return f"{shown(trip.level)} {SHUTOFFS[quantity][1]}, {trip.on}{tripped}"


@dataclass(frozen=True)
class Ready:
    """An output as it was read before a change, or as a change would leave it. ``caps``
    are the levels that the bench file asks the supply's shutoffs for, None for none."""

    output: str
    volts: float
    amps: float
    trips: Mapping[Quantity, Trip]
    caps: Mapping[Quantity, float | None]

    @property
    def after(self) -> dict[Quantity, Trip]:
        """The shutoffs as they must read before an ON. One that's on and as tight as
        the bench file asks, or tighter, stays: it may be somebody's own fuse."""
        found = {}
        for quantity, now in self.trips.items():
            cap = self.caps[quantity]
            stays = cap is None or (now.on == "on" and now.level <= cap)
            found[quantity] = Trip(*(now[:2] if stays else (cap, "on")), False)
        return found

    def unlike(self, wanted: Ready) -> list[str]:
        """What of this isn't as ``wanted``."""
        found = []
        if (self.volts, self.amps) != (wanted.volts, wanted.amps):
            found.append(f"is set {at(self.volts, self.amps)}")
        for quantity, trip in self.trips.items():
            if trip != wanted.trips[quantity]:
                name = SHUTOFFS[quantity][0]
                found.append(f"has its {name} at {reads(quantity, trip)}")
        return found

    def check_shutoffs(self, rated: Rated, keys: str) -> None:
        """Refuse volts that aren't a step below the over-voltage shutoff, or either
        value if it isn't a step below what the bench file asks a shutoff for. An
        over-current shutoff set at the panel may lie below the amps, as a fuse does
        (DP800 UG p. 2-3). ``keys`` is what to press at the panel first."""
        for quantity, cap in self.caps.items():
            name, unit, key = SHUTOFFS[quantity]
            value = getattr(self, quantity)
            step = getattr(rated, f"{quantity}_step")
            if cap is not None and exact(value) + step > exact(cap):
                most = max((exact(cap) - step) // step * step, Decimal(0))
                raise ToolError(
                    f"{self.output}'s {shown(value)} {unit} isn't a step below"
                    f" {shown(cap)} {unit}, where your bench file wants its {name}.",
                    next_step=f"Set at most {shown(float(most))} {unit}.",
                )
            now = self.trips[quantity]
            if quantity == "amps" or now.on != "on":
                continue
            if exact(value) + step > exact(now.level):
                how = "below" if now.level < value else "too close to"
                raise ToolError(
                    f"{self.output}'s {name} is at {shown(now.level)} {unit}, {how} its"
                    f" {shown(value)} {unit}.",
                    next_step=f"Press {keys}, then {key}, and raise it or switch it off.",
                )


def tolerance(rated: Rated, quantity: Quantity, level: float) -> Decimal | None:
    """How far from its level a shutoff may act, or None if no guide says."""
    figure = rated.shutoffs[quantity].tolerance
    return None if figure is None else exact(level) * figure[0] + figure[1]


def ranges(one: Ready, rated: Rated) -> list[str]:
    """Where each shutoff that will be on may act."""
    lines = []
    for quantity, trip in one.after.items():
        name, unit, _ = SHUTOFFS[quantity]
        if trip.on == "on" and (off := tolerance(rated, quantity, trip.level)):
            low, high = (float(exact(trip.level) + by) for by in (-off, off))
            lines.append(
                f"{one.output}'s {name} may act anywhere from {shown(max(low, 0))} to"
                f" {shown(high)} {unit}."
            )
    return lines


def _shutoff_line(one: Ready, quantity: Quantity, rated: Rated, maker: str) -> str:
    name, unit, _ = SHUTOFFS[quantity]
    now, then = one.trips[quantity], one.after[quantity]
    level = f"{shown(then.level)} {unit}"
    if now[:2] != then[:2]:
        before = f"{shown(now.level)} {unit}" if now.on == "on" else "off"
        what = f"goes from {before} to {level}"
    elif then.level == one.caps[quantity]:
        what = f"stays at {level}"
    else:
        what = f"stays at {level}, set at the supply"
    off = tolerance(rated, quantity, then.level)
    how = "no figure for how exact it is"
    if off is not None:
        how = f"it ±{shown(float(off.quantize(Decimal('0.01'), ROUND_HALF_UP)))} {unit}"
    return f"{one.output}'s {name} {what}. {maker} gives {how}."


def turn_on_notes(
    found: Sequence[Ready],
    timer_s: float | str,
    rated: Callable[[str], Rated],
    *,
    maker: str,
    untested: bool,
) -> list[str]:
    """The lines a turn-on of these outputs, in this order, is approved with."""
    names = listed(one.output for one in found)
    notes = ["Power comes on a few seconds after your Yes, not at once."]
    if untested:
        notes.insert(
            0, "Beamfind is untested on this supply. Stay within reach of its keys."
        )
    if timer_s == "none":
        notes.append(f"No timer. {names} can stay on for good.")
    else:
        stay = "stays" if len(found) == 1 else "stay"
        notes.append(
            f"Beamfind tries to turn {names} off {shown(timer_s)} s after your Yes."
            f" {names} {stay} on if Beamfind, the computer or USB fails."
        )
    at_once, tripped = [], []
    for one in found:
        for quantity, trip in one.after.items():
            if trip.on == "on":
                notes.append(_shutoff_line(one, quantity, rated(one.output), maker))
                off = tolerance(rated(one.output), quantity, trip.level)
                near = off is not None and exact(one.volts) >= exact(trip.level) - off
                # Not for amps: half an amp either way would say it of nearly all.
                if quantity == "volts" and near:
                    at_once.append(
                        f"{one.output} is set to {shown(one.volts)} V, so it may shut"
                        " off at once."
                    )
            if one.trips[quantity].tripped:
                tripped.append(
                    f"{one.output}'s {SHUTOFFS[quantity][0]} has tripped. Yes clears it."
                    " Do you know why it tripped?"
                )
    comes = "comes on"
    last = []
    for one in found:
        last.append(
            f"{one.output} {comes} at {shown(one.volts)} V, limited to"
            f" {shown(one.amps)} A."
        )
        comes = "follows at once,"
    return [*notes, *at_once, *tripped, " ".join(last)]


def turned_on_notes(
    readings: Mapping[str, OutputState],
    tripped: Mapping[str, Sequence[str]],
    stopped: str,
    way_off: str,
    *,
    timed: bool,
    was_on: bool,
) -> list[str]:
    """What to say after the ONs of these outputs, those that came on first if they
    aren't all. ``stopped`` is why not every ON went out, and ``way_off`` the tool.
    Or, if it ``was_on``, after a live change of one."""
    notes = []
    on = [output for output, live in readings.items() if live == "on"]
    if on and len(on) < len(readings):
        others = [output for output in readings if output not in on]
        many, unread = len(on) > 1, "unknown" in readings.values()
        what = "may be" if unread else "are not" if len(others) > 1 else "is not"
        until = f"{'their timer' if many else 'its timer'} or " if timed else ""
        notes.append(
            f"{listed(on)} {'are' if many else 'is'} on, {listed(others)} {what}."
            f" {listed(on)} {'stay' if many else 'stays'} on until {until}{way_off}."
        )
    off = "now reads off" if was_on else "still reads off"
    if stopped:
        notes.append(f"Not every ON went out. {stopped}")
    for output, live in readings.items():
        if live == "unknown":
            notes.append(f"{output} reads unknown and may be on. Use {way_off}.")
        elif tripped[output]:
            still = off if live == "off" else "reads on all the same"
            notes.append(f"{output} {still}. Its {listed(tripped[output])} tripped.")
        elif live == "off" and not stopped:
            # DP800 UG pp. 2-4 and 2-57. A clear may leave a shutoff's block (DP800 PG
            # pp. 2-55, 2-86), and no guide says that switching off and on ends it.
            notes.append(
                f"{output} {off}. Its key was pressed, the supply is too hot,"
                " its fan stopped, or an earlier shutoff still blocks it. Its display may"
                " say which. Switching the supply off and on may clear it."
            )
    return notes
