"""HP's 3488A switch/control unit, behind a network adapter: its relay cards 44470A, 44471A
and 44472A.

It was written from the operating manual 03488-90003, whose printed pages are given here, and
"SM p." are those of the service manual 03488-90012. One with a 44470A, a 44471A and a 44472A has
done most of the bench sheet (2026-12-28).

**Its relays latch.** Without power they stay as they are (p. 10), and all open when it's
switched on, reset or cleared (pp. 5, 78, 88). Nothing that it can be asked says that this has
happened, so each call reads the relays that it's about again.

**It looks at a contact only after it closed a relay,** and after the reset of a card, when all
should be open. After an ``OPEN`` it doesn't look (SM p. 8-18). The 44472A has no contacts for
that (p. 42). ``VIEW`` probably says what the relay was told to be: nobody has seen one that
sticks yet.

So on a 44470A, where one common is the whole card, a select resets the card (``CRESET``) before
it closes anything, and a relay that sticks closed is noticed. On a 44471A that would open other
parts too, and a 44472A has no contacts to look at: they get an ``OPEN`` for each relay.

**One relay in each message.** If a list has a channel that the card lacks, nobody knows how much
of it was done.

**The commands are carried out in their order,** so the answer to a question comes after what was
sent before it. The manual wants CR LF at a message's end (p. 86), without which the switch may let
go of the bus sooner. The question right after makes that harmless.

**A digital card is never touched.** ``VIEW`` can turn one of its outputs into an input (p. 220), so
each call asks which card the slot has before it asks about a relay.

**Old firmware shorts a 44472A's centre to its shield** for a moment at each ``CLOSE``, before
Rev. B (service note 3488A-15). ``REV``, which only the service manual has (SM p. 3-13), gives the
firmware's date.
"""

import re
import string
import time
from collections.abc import Callable
from pathlib import Path

from beamfind.config import Part, UnitConfig
from beamfind.instruments.base import NOT_REPORTED, IdentitySequence, ToolError
from beamfind.sim.ar488 import SimAr488
from beamfind.sim.hp3488a import Sim3488A, sim_adapter
from beamfind.sim.usbgpib import SimUsbGpib
from beamfind.sim.vxi11 import SimGateway
from beamfind.switch.driver import (
    CardOpened,
    Contact,
    Fit,
    Opened,
    Survey,
    SwitchDriver,
    SwitchModelRow,
)
from beamfind.transports.open import Ar488, UsbGpib, Vxi11, gpib_address, kind_of
from beamfind.workers import SequenceContext

MUX, RELAYS, VHF = "44470", "44471", "44472"
_TEN = [f"{n:02}" for n in range(10)]
_NUMBERS = {  # of each card's relays (p. 30)
    MUX: _TEN,
    RELAYS: _TEN,
    VHF: ["00", "01", "02", "03", "10", "11", "12", "13"],
}
_CHECKED = {MUX, RELAYS}  # those with a contact for it (p. 42)
# What each card's number comes with (p. 70). Two that don't go together are no answer.
_NAMES = {
    "00000": "NO CARD",
    MUX: "RELAY MUX",
    RELAYS: "GP RELAY",
    VHF: "VHF SW",
    "44473": "MATRIX SW",
    "44474": "DIGITAL IO",
    "44475": "BREADBOARD",
}
_ERRORS = {  # the register is a sum of these (p. 81)
    1: "it didn't know a command",
    2: "it couldn't do a command, such as for a relay that the card lacks",
    4: "a trigger came too fast",
    8: "a relay didn't move",
    16: "its mains voltage is out of range",
}
STUCK = _ERRORS[8]
_BEHIND_A_BOARD = (
    "check that the adapter is plugged in, that its GPIB plug is on the switch, that the"
    " switch is on, and that its bus address is the one in the bench file's link. Its relays"
    " stay as they were while it has no power. The next call asks it again"
)
# A text ends at : ; # CR and LF (p. 83), and what comes after it would be a command. So only
# these, of which none does anything but show.
_SHOWN = "+-.,/()= "


def _number(text: str) -> int | None:
    """A sign and five digits, as one gave them. Fewer are half an answer."""
    found = re.fullmatch(r"\+(\d{5})", text.strip())
    return int(found[1]) if found else None


def _pairs_without(slot: int, numbers: list[int | None]) -> bool:
    """Whether this can be two pairs of cards, none of them with this slot."""
    pairs = [numbers[:2], numbers[2:]]
    used = [n for pair in pairs if pair != [0, 0] for n in pair]
    fine = len(numbers) == 4 and all(n in range(1, 6) for n in used)
    return fine and len({*used}) == len(used) and slot not in used


class HP3488A(SwitchDriver):
    model = "hp3488a"
    models = (
        SwitchModelRow(
            idn_maker="HP",
            idn_model="3488A",
            pid=None,
            name_seen=True,
            # It can't say which firmware it has here, so this holds for each one.
            bench_checked=frozenset({NOT_REPORTED}),
            profile="hp3488a",
            from_manual=True,
        ),
    )
    vid = None
    # untested: ar488-switch
    reached_by = (
        Vxi11(behind_adapter=True),
        Ar488(untried=True),
        UsbGpib(untried=True),  # untested: usbgpib-instruments
    )
    identity_sequence = IdentitySequence(question="ID?")
    catalog_file = "hp3488a.json"
    family_label = "HP 3488A"
    suggested_name = "switch"
    bench_sheet = "hp3488a"
    checked_text = "one 3488A, whose firmware is not reported"
    untested_sentence = (
        "Try each part once with nothing but a meter on it before you rely on it."
    )
    unsure = "what it says of a relay whose contact sticks"
    absent_next_step = (
        "check that the switch is on and its bus address is the one in the bench file's link."
        " Its relays stay as they were while it has no power. If Beamfind says that it"
        " doesn't ask the address again by itself, ask it again with"
        " bench_identify_network, which the user approves"
    )

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        if kind_of(unit, type(self)) != "adapter":  # it's alone there
            self.absent_next_step = _BEHIND_A_BOARD

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway | SimAr488 | SimUsbGpib:
        assert unit.link is not None
        if (kind := kind_of(unit, HP3488A)) != "adapter":
            there = {gpib_address(unit.link): Sim3488A(clock)}
            if kind == "usbgpib":
                return SimUsbGpib(there, clock=clock)
            return SimAr488(there, unit.gateway_serial)
        assert unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """``HP3488A``, or another HP's name in the same form."""
        found = re.fullmatch(r"HP(\d{4,5}[A-Z])", reply.strip())
        if found is None:
            return super().identity_fields(reply)
        return ["HP", found[1], "none", NOT_REPORTED]

    # Asking

    def _ask(self, ctx: SequenceContext, entry: str, args: dict | None = None) -> str:
        return " ".join(ctx.request(entry, args).decode("latin-1").split())

    def _card(self, ctx: SequenceContext, slot: str) -> tuple[str, str]:
        """The card's number, or none if the answer isn't clear, and its name."""
        said = self._ask(ctx, "card.type", {"slot": int(slot)})
        name, _, number = said.rpartition(" ")
        if _NAMES.get(number) != name:
            return "", f"unclear: {said[:40]!r}"
        return number, "empty" if number == "00000" else f"{number} {name}"

    def contact(self, ctx: SequenceContext, relay: str) -> Contact:
        said = self._ask(ctx, "channel.view", {"channel": int(relay)})
        return {"OPEN 1": "open", "CLOSED 0": "closed"}.get(said, "unknown")

    def trouble(self, ctx: SequenceContext) -> str | None:
        said = self._ask(ctx, "system.error")
        errors = _number(said)
        if errors is None:
            return f"its answer about errors isn't clear: {said[:40]!r}"
        words = [text for bit, text in _ERRORS.items() if errors & bit]
        return ", ".join(words) or (f"error {errors}" if errors else None)

    def close(self, ctx: SequenceContext, relay: str) -> None:
        ctx.send("channel.close", {"channel": int(relay)})

    def open(self, ctx: SequenceContext, fit: Fit) -> None:
        # untested: hp3488a-checked
        if fit.checks_open:  # which looks at each contact, as OPEN doesn't (SM p. 8-18)
            ctx.send("card.reset", {"slot": int(fit.relays[0][0])})
            return
        for relay in fit.relays:
            ctx.send("channel.open", {"channel": int(relay)})

    @classmethod
    def message_problem(cls, text: str) -> str | None:
        fine = {*string.ascii_letters, *string.digits, *_SHOWN}
        if bad := next((char for char in text if char not in fine), None):
            return f"The display can't have {bad!r}: use letters, digits and + - . , / ( ) ="
        return "A space can't be first or last" if text != text.strip() else None

    def show(self, ctx: SequenceContext, text: str) -> None:
        if problem := self.message_problem(text):
            raise ValueError(problem)
        # untested: hp3488a-display
        if text:
            ctx.send("display.text", {"text": text})
        else:
            ctx.send("display.on")

    # Which relays belong together

    @classmethod
    def part_problem(cls, part: Part) -> str | None:
        relays = {r for place in part.places for r in part.channels(place)}
        if wrong := sorted(r for r in relays if not re.fullmatch(r"[1-5][01]\d", r)):
            return (
                f"{', '.join(wrong)} isn't a relay of a 3488A: its slot, 1 to 5, and two"
                " digits, such as 306"
            )
        if len({r[0] for r in relays}) > 1:
            return (
                "its relays are in different slots, and for now a part is on one card"
            )
        return None

    def _fit(self, card: str, name: str, part: Part) -> Fit | str:
        """The part on this card, or why it doesn't fit."""
        places = {place: part.channels(place) for place in part.places}
        relays = sorted({r for each in places.values() for r in each})
        slot = relays[0][0]
        if card not in _NUMBERS:
            return f"slot {slot} has no relay card that Beamfind knows"
        if lacks := [r for r in relays if r[1:] not in _NUMBERS[card]]:
            return f"a {card} has no relay {', '.join(lacks)}"
        if card == RELAYS:
            return Fit(relays, checks=True)
        if part.relay is not None:
            return f"a {card}'s relays share a common, so make it a selector"
        if any(len(each) > 1 for each in places.values()):
            return f"a position on a {card} has one relay, since two would be joined"
        common = [slot + n for n in _NUMBERS[card]]
        if card == VHF:
            common = [r for r in common if r[1] == relays[0][1]]
        if outside := [r for r in relays if r not in common]:
            return f"{', '.join(outside)} isn't on the same common as {relays[0]}"
        for other, its in self.unit.parts.items():
            theirs = {r for place in its.places for r in its.channels(place)}
            if other != name and theirs & {*common}:
                return f"it shares its common with {other!r}, so make them one part"
        return Fit(common, checks=card in _CHECKED, checks_open=card == MUX)

    def fit(self, ctx: SequenceContext, name: str, part: Part) -> Fit:
        slot = next(r for place in part.places for r in part.channels(place))[0]
        card, words = self._card(ctx, slot)
        fit = self._fit(card, name, part) if card else f"slot {slot} is {words}"
        if isinstance(fit, str):
            raise ToolError(
                f"{name} can't move: {fit}. Slot {slot} has: {words}. No relay was moved.",
                unit=self.unit.name,
                next_step="have the user look at the card in that slot, and put right what"
                " the bench file says of the part",
            )
        # Another program can have tied two cards together (p. 64).
        said = self._ask(ctx, "card.pair")
        numbers = [_number(each) for each in said.split(",")]
        if numbers != [0, 0, 0, 0] and not _pairs_without(int(slot), numbers):
            raise ToolError(
                f"{name} can't move: the switch says that cards are paired: {said[:40]!r}. A"
                " relay on one would move on the other too. No relay was moved.",
                unit=self.unit.name,
                next_step="turn off what's wired to the switch, then have the user press its"
                " RESET key, which opens every relay and ends each pair",
            )
        return fit

    def survey(self, ctx: SequenceContext) -> Survey:
        seen = Survey(firmware=self._ask(ctx, "system.revision")[:20])
        cards = {}
        for slot in "12345":
            cards[slot], seen.cards[slot] = self._card(ctx, slot)
        for name, part in self.unit.parts.items():
            slot = next(r for place in part.places for r in part.channels(place))[0]
            fit = self._fit(cards[slot], name, part)
            if isinstance(fit, str):
                seen.misfits[name] = fit
                continue
            seen.fits[name] = fit
            if slot + _NUMBERS[cards[slot]][0] not in seen.contacts:
                for number in _NUMBERS[cards[slot]]:
                    seen.contacts[slot + number] = self.contact(ctx, slot + number)
        return seen

    def open_cards(self, ctx: SequenceContext) -> list[CardOpened]:
        """Every card first, and only then its relays are read: a lost answer about one ends
        the call, and must leave none closed on a card behind it."""
        cards: dict[str, tuple[str, str, str | None]] = {}
        for slot in "12345":
            card, words = self._card(ctx, slot)
            why = None if card else "its answer about the card isn't clear"
            if card in _NUMBERS:
                ctx.send("card.reset", {"slot": int(slot)})
                why = self.trouble(ctx)
            cards[slot] = card, words, why
        found = []
        for slot, (card, words, why) in cards.items():
            relays: Opened = "not touched"
            if card in _NUMBERS:
                # untested: hp3488a-checked
                relays = (
                    "open, checked" if card in _CHECKED else "open, as the switch says"
                )
                if why:
                    relays = "not all open" if STUCK in why else "unknown"
                elif any(self.contact(ctx, slot + n) != "open" for n in _NUMBERS[card]):
                    relays, why = "unknown", "a relay doesn't clearly read open"
            found.append(CardOpened(slot=slot, card=words, relays=relays, why=why))
        return found
