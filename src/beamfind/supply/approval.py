"""What a person approves when a supply's outputs turn on: what each output holds, what
the turn-on does with the supply's own shutoffs, and the lines that say so.

The lines are the server's, compared word for word with the call's. A long prompt opens
at its end, so what the turn-on does is the last one, and what may stop a person comes
right before it. Nothing here talks to a supply."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Final

from beamfind.catalog.scpi import _decimal as shown
from beamfind.instruments.base import OutputState, ToolError
from beamfind.supply.hooks import SupplyWords
from beamfind.supply.limits import Rated
from beamfind.supply.types import Quantity, Trip
from beamfind.words import listed

# Each shutoff's name and its unit.
SHUTOFFS: Final = {
    "volts": ("over-voltage shutoff", "V"),
    "amps": ("over-current shutoff", "A"),
}


def exact(value: float) -> Decimal:
    return Decimal(str(value))


def at(volts: float, amps: float) -> str:
    return f"at {shown(volts)} V, {shown(amps)} A"


def reads(quantity: Quantity, trip: Trip) -> str:
    """A shutoff by its name, at the level it has, if any."""
    (name, unit), tripped = SHUTOFFS[quantity], ", tripped" if trip.tripped else ""
    level = "" if trip.level is None else f"at {shown(trip.level)} {unit}, "
    return f"{name} {level}{trip.on}{tripped}"


def trip_line(output: str, trips: Mapping[Quantity, Trip], live: OutputState) -> str:
    """Which of an output's shutoffs say that they tripped, or nothing if none does."""
    if not (names := [SHUTOFFS[q][0] for q, trip in trips.items() if trip.tripped]):
        return ""
    have = "have" if len(names) > 1 else "has"
    still = f". {output} reads on all the same" if live == "on" else ""
    return f"{output}'s {listed(names)} {have} tripped{still}."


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
                found.append(f"has its {reads(quantity, trip)}")
        return found

    def check_panel(self, step: Decimal, way: str) -> None:
        """Refuse volts that aren't a step below an over-voltage shutoff that's on, with
        the ``way`` to raise it. An over-current one may lie below the amps, as a fuse
        does (DP800 UG p. 2-3)."""
        now = self.trips.get("volts")
        if now is None or now.on != "on" or now.level is None:
            return
        if exact(self.volts) + step > exact(now.level):
            how = "below" if now.level < self.volts else "too close to"
            raise ToolError(
                f"{self.output}'s over-voltage shutoff is at {shown(now.level)} V, {how}"
                f" its {shown(self.volts)} V.",
                next_step=f"Set lower volts, or {way.format(output=self.output)}.",
            )


def tolerance(rated: Rated, quantity: Quantity, level: float) -> Decimal | None:
    """How far from its level a shutoff may act, or None if no guide says."""
    figure = None if level is None else rated.shutoffs[quantity].tolerance
    return None if figure is None else exact(level) * figure[0] + figure[1]


def _shutoff_line(one: Ready, quantity: Quantity, rated: Rated, no_level: str) -> str:
    name, unit = SHUTOFFS[quantity]
    if one.trips[quantity].level is None:
        return f"{one.output}'s {name} is on. It has no level of its own, since {no_level}."
    now, then, cap = one.trips[quantity], one.after[quantity], one.caps[quantity]
    before = f"{shown(now.level)} {unit}" if now.on == "on" else "off"
    how, why = "stays at" if now[:2] == then[:2] else f"goes from {before} to", ""
    if cap is None:
        why = ", set at the supply"
    elif then.level < cap:
        why = ", tighter than your limit"
    off, exactly = tolerance(rated, quantity, then.level), ""
    if off is not None:
        off = shown(float(off.quantize(Decimal("0.01"), ROUND_CEILING)))
        exactly = f", give or take {off} {unit}"
    known = "" if off else " How exact that is isn't known."
    return (
        f"{one.output}'s {name} {how} {shown(then.level)} {unit}{exactly}{why}.{known}"
    )


def turn_on_notes(
    found: Sequence[Ready],
    timer_s: float | str,
    rated: Callable[[str], Rated],
    words: SupplyWords,
    no_level: str,
    standing: Sequence[str],
    *,
    untested: bool,
    can_fail: Sequence[str] = ("USB",),
    one_switch: bool = False,
) -> list[str]:
    """The lines a turn-on of these outputs, in this order, is approved with.
    ``can_fail`` is what lies between them and the computer (``CAN_FAIL``)."""
    names, many = listed(one.output for one in found), len(found) > 1
    notes = [words.comes_on]
    if untested:
        reach = f"Stay within reach of its {words.within_reach}."
        notes.insert(0, f"Beamfind is untested on this supply. {reach}")
    if timer_s == "none":
        notes.append(f"No timer. {names} can stay on for good.")
    else:
        notes.append(
            f"Beamfind tries to turn {names} off within {shown(timer_s)} s of switching"
            f" {'them' if many else 'it'} on. {names} {'stay' if many else 'stays'} on if"
            f" {listed(['Beamfind', 'the computer', *can_fail], 'or')} fails."
        )
    if "the GPIB adapter" in can_fail:  # whose bus others use too
        notes.append(
            "A turn-off has to wait while another instrument uses that adapter. The"
            " supply's own power switch doesn't."
        )
    notes.extend(standing)
    at_once, tripped = [], []
    for one in found:
        for quantity, trip in one.after.items():
            if trip.on == "on":
                notes.append(_shutoff_line(one, quantity, rated(one.output), no_level))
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
    if one_switch:
        tripped.append(
            "One switch: all of them come on, and any stop turns all of them off."
        )
    elif many:
        tripped.append("If one doesn't come on, the others stay on without it.")
    comes = "comes on"
    last = []
    for one in found:
        last.append(
            f"{one.output} {comes} at {shown(rated(one.output).signed(one.volts))} V,"
            f" limited to {shown(one.amps)} A."
        )
        comes = comes if one_switch else f"{words.follows},"
    return [*notes, *at_once, *tripped, " ".join(last)]


def turned_on_notes(
    readings: Mapping[str, OutputState],
    tripped: Mapping[str, Sequence[str]],
    stopped: str,
    way_off: str,
    stays_off: str,
    *,
    timed: bool,
    was_on: bool,
) -> list[str]:
    """What to say after the ONs of these outputs, those that came on first if they
    aren't all. ``stopped`` is why not every ON went out, ``way_off`` the tool, and
    ``stays_off`` the family's own words. Or, if it ``was_on``, after a live change."""
    notes = []
    on = [o for o, live in readings.items() if live == "on" and not tripped[o]]
    if on and len(on) < len(readings):
        others, many = [output for output in readings if output not in on], len(on) > 1
        off = all(readings[output] == "off" for output in others)
        what = "may be" if not off else "are not" if len(others) > 1 else "is not"
        until = f"{'their timer' if many else 'its timer'} or " if timed else ""
        notes.append(
            f"{listed(on)} {'are' if many else 'is'} on, {listed(others)} {what}."
            f" {listed(on)} {'stay' if many else 'stays'} on until {until}{way_off}."
        )
    if stopped:
        notes.append(f"Not every ON went out. {stopped}")
    for output, live in readings.items():
        off = f"{output} {'now' if was_on else 'still'} reads off"
        if live == "unknown":
            notes.append(f"{output} reads unknown and may be on. Use {way_off}.")
        elif tripped[output]:
            still = off if live == "off" else f"{output} reads on all the same"
            notes.append(f"{still}. Its {listed(tripped[output])} tripped.")
        elif live == "off" and not stopped:
            notes.append(
                f"{off}, and no shutoff says that it tripped. {stays_off} Its display may"
                " say more."
            )
    return notes
