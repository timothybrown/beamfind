"""What every relay switch is held to and what they share: a switch whose relays connect other
instruments and boards.

**The bench file names its parts** (``config.Part``). A selector joins one common to one of
several positions, or to none. A relay is open or closed. Only a part's relays are ever
closed, and only by its name.

**Closing is an ordinary setting here,** whatever is wired. A switch can't know what a relay
carries, and one that asked each time would make a scan of ten points ten questions. So a
source is turned off before its relay moves, and turning it on asks as always.

**A selector opens before it closes.** Two sources that meet on its common are a short. So
``select`` reads every relay on that common, named or not. It opens all of them, also those that
read open, since an answer can be wrong, and with the whole card's reset where that has the
switch look at each contact. It reads that they're open, and closes the new one only then. If an
answer is missing or unclear, it closes nothing.

**What a switch says of a relay is mostly what it was told.** A family says where a switch looks at
the contact itself, and a result says which of the two it is.

A relay switch has no outputs, so no stop reaches it: ``bench_safe`` moves no relay. An open
relay isn't always the safe state either.
"""

import time
from abc import ABCMeta, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

import anyio
from pydantic import BaseModel, Field, StrictBool

from beamfind.config import NOWHERE, ConfigError, Part, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    SUMMARY_MAX,
    CallContext,
    Driver,
    ModelRow,
    Shown,
    ToolError,
    ToolInput,
    ToolResult,
    check_hooks,
    equipment_class,
    tool,
)
from beamfind.transports.base import TransportError
from beamfind.workers import Refused, SequenceContext

Contact = Literal["open", "closed", "unknown"]
Opened = Literal[
    "open, checked",
    "open, as the switch says",
    "not all open",
    "unknown",
    "not touched",
]
# Builder's numbers: how long after the last answer a call returns, for the contacts to stop
# bouncing, and the longest that a caller can ask for.
# untested: hp3488a-settles
SETTLE_S, SETTLE_MAX_S = 0.05, 10.0
CALL_S = 60.0
NOTHING_CLOSED = "Nothing was closed"
MESSAGE_MAX = 120  # with the command, as long a line as an AR488 takes (``ar488.MOST``)


@dataclass(frozen=True)
class SwitchModelRow(ModelRow):
    """A relay switch and the profile by which its catalog cites the manual."""

    profile: str


class Fit(NamedTuple):
    """A part on the card that's in its slot now: every relay on its common, whether the
    switch looks at a contact after it closes one, and whether after it opens them."""

    relays: list[str]
    checks: bool
    checks_open: bool = False


@dataclass
class Survey:
    """What the switch says of itself: the card in each slot in words, what each relay on the
    cards in use is, and why a part doesn't fit its card."""

    firmware: str | None = None
    cards: dict[str, str] = field(default_factory=dict)
    contacts: dict[str, Contact] = field(default_factory=dict)
    fits: dict[str, Fit] = field(default_factory=dict)
    misfits: dict[str, str] = field(default_factory=dict)


class StatusArgs(ToolInput):
    pass


class SelectArgs(ToolInput):
    part: str = Field(description="A part's name in the bench file")
    position: str = Field(
        description="One of a selector's positions, or none. For a relay: closed or open"
    )
    settle_s: float = Field(
        default=SETTLE_S,
        ge=0,
        le=SETTLE_MAX_S,
        allow_inf_nan=False,
        description="How long to wait at the end, before anything is measured. Other"
        " instruments can be used meanwhile",
    )
    show: StrictBool = Field(
        default=True,
        description="Show the position's name on the switch's display, or give the display"
        " back if nothing is closed. False leaves the display alone",
    )


class OpenAllArgs(ToolInput):
    pass


class MessageArgs(ToolInput):
    text: str = Field(
        max_length=MESSAGE_MAX,
        description="Letters, digits, spaces inside, and + - . , / ( ) =. 13 characters show"
        " at once. Empty gives the display back",
    )


class MessageResult(ToolResult):
    text: str

    def summary(self) -> str:
        return (
            f"The display shows {self.text!r}." if self.text else "The display is back."
        )


class PartState(BaseModel):
    part: str
    wired: str = Field(description="A selector's common, or what a relay joins")
    position: str | None = Field(
        description="By what the switch says. Null if it's at none of its positions, or if"
        " that isn't known: why says which"
    )
    closed: list[str] = Field(description="Each closed relay on the part's common")
    why: str | None


class SwitchStatus(ToolResult):
    model: str | None
    firmware: str | None = Field(description="Its date, as the switch gives it")
    cards: dict[str, str] = Field(description="By slot")
    parts: list[PartState]
    also_closed: list[str] = Field(
        description="Closed relays on the same cards that belong to no part"
    )
    notice: str | None

    def to_show(self) -> list[Shown]:
        return [
            Shown(part.part, text=part.position or "unknown") for part in self.parts
        ]

    def summary(self) -> str:
        at = [f"{p.part}: {p.position or f'unknown ({p.why})'}" for p in self.parts]
        parts = [f"{'; '.join(at) or 'The bench file names no parts'}."]
        if self.also_closed:
            parts.append(f"Also closed: {', '.join(self.also_closed)}.")
        if self.notice and self.notice not in self.notes:
            parts.append(self.notice)
        return " ".join(parts)[:SUMMARY_MAX]


class SelectResult(ToolResult):
    part: str
    position: str
    opened: list[str] = Field(description="The relays that this call opened first")
    closed: list[str] = Field(description="The relays that are closed now")
    checked: bool = Field(
        description="Whether the switch looked at the contacts: of each relay that it"
        " closed, or at none, that all are open. If not, this is what it was told to do"
    )
    waited_s: float

    def to_show(self) -> list[Shown]:
        return [Shown(self.part, text=self.position)]

    def summary(self) -> str:
        how = "checked by the contact" if self.checked else "as the switch says"
        parts = [f"{self.part} is at {self.position}, {how}."]
        if self.closed:
            parts.append(f"Closed: {', '.join(self.closed)}.")
        if self.opened:
            parts.append(f"Opened first: {', '.join(self.opened)}.")
        parts.append(f"Waited {self.waited_s:g} s.")
        return " ".join(parts)[:SUMMARY_MAX]


class CardOpened(BaseModel):
    slot: str
    card: str
    relays: Opened
    why: str | None = None


class OpenAllResult(ToolResult):
    cards: list[CardOpened]

    def summary(self) -> str:
        said = [
            f"slot {c.slot} ({c.card}): {c.relays}" + (f", {c.why}" if c.why else "")
            for c in self.cards
        ]
        return f"{'. '.join(said)}."[:SUMMARY_MAX]


def _named(part: Part, relays: Iterable[str]) -> list[str]:
    """Each relay with the positions of ``part`` that it's for."""
    found = []
    for relay in relays:
        places = [place for place in part.places if relay in part.channels(place)]
        words = " and ".join(places) or "not in the bench file"
        found.append(relay if part.relay == relay else f"{relay} ({words})")
    return found


def _state(name: str, part: Part, fit: Fit, contacts: Mapping[str, Contact]):
    closed = [r for r in fit.relays if contacts.get(r) == "closed"]
    unread = [r for r in fit.relays if contacts.get(r, "unknown") == "unknown"]
    place = next(
        (p for p in part.places if not unread and set(part.channels(p)) == {*closed}),
        None,
    )
    why = None
    if unread:
        why = f"what the switch says of {', '.join(unread)} isn't clear"
    elif place is None:
        why = "closed together or not a position: " + ", ".join(_named(part, closed))
    return PartState(
        part=name,
        wired=part.common or part.joins or "",
        position=place,
        closed=_named(part, closed),
        why=why,
    )


@equipment_class
class SwitchDriver(Driver, metaclass=ABCMeta):
    """The base of every relay switch. See the module docstring."""

    models: tuple[SwitchModelRow, ...]

    instrument_label = "relay switch"
    kind, display = "switch", "lcd alpha grey"
    sets_and_reads = frozenset({"select"})  # it reads where the relays are
    output_bearing = False
    takes_parts = True
    # Nobody would notice another switch in its place, and it might move that one's relays.
    asked_each_call = True

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._selecting = anyio.Lock()

    @classmethod
    def check_class(cls) -> None:
        name = cls.__qualname__
        if cls.output_bearing or cls.limits_model is not None:
            raise TypeError(f"{name}: a relay switch has no outputs and no limits")
        if not (cls.takes_parts and cls.asked_each_call):
            raise TypeError(
                f"{name}: a relay switch takes parts, and is asked each time"
            )
        check_hooks(cls, SwitchDriver, SwitchDriver.__abstractmethods__)

    # What a family gives. The rest runs on the worker, one sequence for each call.

    @classmethod
    @abstractmethod
    def part_problem(cls, part: Part) -> str | None:
        """Why no card could have this part, by its relays' numbers alone."""

    @abstractmethod
    def fit(self, ctx: SequenceContext, name: str, part: Part) -> Fit:
        """The part on the card that its slot has now. ToolError if it doesn't fit, or if an
        answer about it isn't clear."""

    @abstractmethod
    def contact(self, ctx: SequenceContext, relay: str) -> Contact:
        """What the switch says of a relay on a card that was looked at in this call."""

    @abstractmethod
    def close(self, ctx: SequenceContext, relay: str) -> None: ...

    @abstractmethod
    def open(self, ctx: SequenceContext, fit: Fit) -> None:
        """Open every relay on this common, also those that are open."""

    @abstractmethod
    def trouble(self, ctx: SequenceContext) -> str | None:
        """What the switch has to complain of since this was last asked, in words."""

    @abstractmethod
    def survey(self, ctx: SequenceContext) -> Survey: ...

    @abstractmethod
    def open_cards(self, ctx: SequenceContext) -> list[CardOpened]:
        """Open every relay of each card that it knows, one card after the other. One that it
        can't make out is passed over, and says so."""

    @classmethod
    @abstractmethod
    def message_problem(cls, text: str) -> str | None:
        """Why the switch's display can't have this text. Whatever could end the text and
        begin a command is one, since that could move a relay."""

    @abstractmethod
    def show(self, ctx: SequenceContext, text: str) -> None:
        """Put a text without a ``message_problem`` on the display. An empty one gives the
        display back."""

    def validate_unit(self, unit: UnitConfig) -> None:
        where = f"{self.instrument_label} {unit.name}"
        if unit.limits:
            raise ConfigError(f"{where}: a relay switch has no outputs, so no limits")
        owner: dict[str, str] = {}
        commons = [p.common.casefold() for p in unit.parts.values() if p.common]
        if twice := {each for each in commons if commons.count(each) > 1}:
            raise ConfigError(
                f"{where}: two parts have the common {twice.pop()!r}, so one of each could"
                " be closed at once. For now a common has one part, on one card"
            )
        for name, part in unit.parts.items():
            if problem := self.part_problem(part):
                raise ConfigError(f"{where}, part {name!r}: {problem}")
            for relay in {r for place in part.places for r in part.channels(place)}:
                if relay in owner:
                    raise ConfigError(
                        f"{where}: relay {relay} is in two parts, {owner[relay]!r} and"
                        f" {name!r}"
                    )
                owner[relay] = name

    # The tools

    @tool(name="status", title="Relay switch status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> SwitchStatus:
        """Read where each part of the relay switch is, by its name in the bench file, and
        which card each slot has. No relay moves.
        The switch says what it told each relay to do. It doesn't look at the contact for this,
        so a relay that sticks closed reads open. It opens every relay when it's switched on
        or cleared, and says nothing about that, so read this again when in doubt. If it
        doesn't answer, its relays aren't open: without power they stay as they were."""

        def look(ctx: SequenceContext) -> SwitchStatus:
            seen, identity = self.survey(ctx), ctx.unit.identity
            states, mine = [], set()
            for name, part in self.unit.parts.items():
                if name in seen.misfits:
                    wired = part.common or part.joins or ""
                    states.append(
                        PartState(
                            part=name,
                            wired=wired,
                            position=None,
                            closed=[],
                            why=seen.misfits[name],
                        )
                    )
                    continue
                mine.update(seen.fits[name].relays)
                states.append(_state(name, part, seen.fits[name], seen.contacts))
            others = [r for r in seen.contacts if r not in mine]
            if unclear := [r for r in others if seen.contacts[r] == "unknown"]:
                ctx.note(
                    f"What the switch says of {', '.join(unclear)}, which no part has, isn't"
                    " clear. It may be closed."
                )
            return SwitchStatus(
                model=identity.row.idn_model if identity else None,
                firmware=seen.firmware,
                cards=seen.cards,
                parts=states,
                also_closed=[r for r in others if seen.contacts[r] == "closed"],
                notice=self.untested(identity) if identity else None,
            )

        return await self._submit(call, "status", look, writes=False)

    @tool(
        name="select", title="Move a part of the relay switch", effect=Effect.CONFIGURE
    )
    async def select(self, call: CallContext, args: SelectArgs) -> SelectResult:
        """Set one part that the bench file names: a selector to one of its positions or to
        none, or a relay to closed or open.
        Closing never asks, whatever is wired to it. So first check in the bench file what
        both sides are, and the card's ratings. A source can stay on if the relay only
        brings its voltage to a meter's volts input or a scope. If it feeds a board or a load
        through the relay, turn it off first, then select, then turn it on, which asks as
        always. Never bring two sources together.
        A selector opens first: this opens every relay on its common, also those that the
        bench file doesn't name, reads that they're open, and only then closes the new one.
        If that isn't clear, nothing is closed, and the error says what is known. On a 44470A
        the switch also looks at the contacts, so a relay that sticks closed is noticed. On
        a 44471A only the open_all tool notices one, and on a 44472A nothing does.
        settle_s is waited at the end, before you measure. Then read the meter, and only then
        select the next position. The switch's display shows the name of the position."""
        part = self._part(args)

        def move(ctx: SequenceContext) -> SelectResult:
            if args.show:  # first, so that no old name stays, however this ends
                self.show(ctx, "")
            done = self._select(ctx, args, part)
            if args.show and (label := self._label(args, part)):
                self._display(ctx, label)
            return done

        async with self._selecting:  # so the position stands until this returns
            done = await self._submit(call, "select", move, writes=True)
            # Not on the worker: a link to the switch may hold the bus that others share.
            await anyio.to_thread.run_sync(
                call.app.sleep, args.settle_s, abandon_on_cancel=True
            )
        return done

    @tool(name="open_all", title="Open every relay", effect=Effect.CONFIGURE)
    async def open_all(self, call: CallContext, args: OpenAllArgs) -> OpenAllResult:
        """Open every relay on each relay card, also those that the bench file doesn't name.
        Cards of another kind aren't touched, such as digital ones. Where a card has a
        contact for it the switch checks that every relay did open, and says "open, checked".
        This also finds a relay that sticks closed.
        Open isn't always the safe state: an open sense lead makes a supply raise its output.
        So turn sources off first. The bench_safe tool moves no relay."""

        def everything(ctx: SequenceContext) -> OpenAllResult:
            self.show(ctx, "")
            self._from_before(ctx)
            return OpenAllResult(cards=self.open_cards(ctx))

        return await self._submit(call, "open_all", everything, writes=True)

    @tool(name="message", title="Show a message", effect=Effect.CONFIGURE)
    async def message(self, call: CallContext, args: MessageArgs) -> MessageResult:
        """Put a short text on the switch's front panel, or give the display back with an empty
        one. It moves no relay. 13 characters show at once, in capitals, and the arrow keys show
        the rest. The select tool shows its position by itself, over this text."""
        if problem := self.message_problem(args.text):
            raise ToolError(f"{problem}. Nothing was sent.", unit=self.unit.name)

        def send(ctx: SequenceContext) -> MessageResult:
            self._from_before(ctx)
            self.show(ctx, args.text)
            if said := self.trouble(ctx):
                raise ToolError(
                    "The switch didn't take the text.",
                    unit=self.unit.name,
                    errors=[said],
                )
            return MessageResult(text=args.text)

        return await self._submit(call, "message", send, writes=True)

    async def _submit[T](
        self,
        call: CallContext,
        name: str,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
    ) -> T:
        return await call.app.workers[self.unit.name].submit(
            fn,
            label=f"{self.unit.name}_{name}",
            authority=call.authority,
            writes=writes,
            deadline_s=CALL_S,
        )

    # The display, which is only a courtesy: the relays count, whatever it shows

    def _display(self, ctx: SequenceContext, text: str) -> None:
        said: str | None = "the switch didn't take the command for it"
        try:
            with ctx.cleanup():  # which ends quietly on a connection that's lost
                self.show(ctx, text)
                said = self.trouble(ctx)
        except TransportError, Refused, ToolError:
            pass
        if said:
            ctx.note(f"The switch's display may not show the position: {said}.")

    def _label(self, args: SelectArgs, part: Part) -> str:
        """What the display shows of a position: its name, or its relays' numbers if the
        name can't be shown. Nothing if no relay is closed."""
        relays = part.channels(args.position)
        if not relays:
            return ""
        place = f"{args.part} closed" if part.relay else args.position
        text = place.replace("\N{MINUS SIGN}", "-")
        fits = len(text) <= MESSAGE_MAX and self.message_problem(text) is None
        return text if fits else " ".join(relays)

    # How a part moves

    def _part(self, args: SelectArgs) -> Part:
        parts, unit = self.unit.parts, self.unit.name
        if args.part not in parts:
            names = ", ".join(map(repr, parts)) or "none yet"
            raise ToolError(
                f"The bench file has no part {args.part!r} for {unit}. It has {names}."
                " Nothing was sent.",
                unit=unit,
                next_step="use one of those names, or ask the user what's wired and add the"
                " part with bench_file_edit",
            )
        part = parts[args.part]
        if args.position not in part.places:
            raise ToolError(
                f"{args.part} has no position {args.position!r}. It has"
                f" {', '.join(map(repr, part.places))}. Nothing was sent.",
                unit=unit,
            )
        return part

    def _from_before(self, ctx: SequenceContext) -> None:
        if said := self.trouble(ctx):
            ctx.note(f"From before this call: {said}.")

    def _select(
        self, ctx: SequenceContext, args: SelectArgs, part: Part
    ) -> SelectResult:
        self._from_before(ctx)
        fit = self.fit(ctx, args.part, part)
        now: dict[str, Contact] = {r: self.contact(ctx, r) for r in fit.relays}
        wanted = part.channels(args.position)
        found = [r for r, contact in now.items() if contact == "closed"]
        self._all_clear(args, part, now, {"open", "closed"})
        there = bool(wanted) and {*found} == {*wanted}
        opened = [] if there else found
        if not there:
            ctx.check_cancelled()  # before the old path opens, too
            self.open(ctx, fit)
            now |= {relay: self.contact(ctx, relay) for relay in opened}
            self._all_clear(args, part, now, {"open"}, self.trouble(ctx))
        for relay in [] if there else wanted:
            ctx.check_cancelled()
            self.close(ctx, relay)
            said = self.trouble(ctx)
            now |= {each: self.contact(ctx, each) for each in wanted}
            done = wanted[: wanted.index(relay) + 1]
            if said or any(now[each] != "closed" for each in done):
                now[relay] = "unknown"
                error = self._stuck(args, part, now, f"{relay} may not be closed", said)
                self.open(ctx, fit)  # or the next call would find it closed, as told
                raise error
        if strangers := [r for r in opened if "not in" in _named(part, [r])[0]]:
            ctx.note(
                f"{', '.join(strangers)} was closed, which the bench file doesn't name."
                " It's open now. Ask the user who closed it."
            )
        return SelectResult(
            part=args.part,
            position=args.position,
            opened=_named(part, opened),
            closed=_named(part, wanted),
            checked=not there and (fit.checks if wanted else fit.checks_open),
            waited_s=args.settle_s,
        )

    def _all_clear(
        self,
        args: SelectArgs,
        part: Part,
        now: Mapping[str, Contact],
        good: set[Contact],
        said: str | None = None,
    ) -> None:
        """Before anything closes: go on only if each relay reads as one of ``good``."""
        bad = [relay for relay, contact in now.items() if contact not in good]
        if bad:
            what = f"{', '.join(bad)} doesn't clearly read open"
        elif said:
            what = "the switch reported an error"
        else:
            return
        raise self._stuck(args, part, now, f"{what}. {NOTHING_CLOSED}", said)

    def _stuck(
        self,
        args: SelectArgs,
        part: Part,
        now: Mapping[str, Contact],
        what: str,
        said: str | None,
    ) -> ToolError:
        known = [
            f"{', '.join(_named(part, rs))}: {state}"
            for state in ("closed", "unknown")
            if (rs := [r for r, contact in now.items() if contact == state])
        ]
        rest = "every relay on this common was open"
        if said:  # as told, which a contact that sticks isn't
            rest = "each relay on this common was open, but one may still be closed"
        return ToolError(
            f"{args.part} isn't at {args.position}: {what}. By what the switch said then,"
            f" {'; '.join(known) or rest}.",
            unit=self.unit.name,
            errors=[said] if said else [],
            next_step=f"turn off every source that's wired to {args.part}, then call"
            f" {self.unit.name}_open_all. It checks the relays where the card can, which"
            f" {self.unit.name}_status doesn't",
        )


__all__ = ["NOWHERE", "SwitchDriver"]
