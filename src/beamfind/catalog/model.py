"""Catalogs (Design 8): an instrument's executable entries, written and reviewed by hand.

Every command the server sends is a form's hand-written ``wire`` text plus its rendered
arguments, and every direct command is parsed against an entry's ``pattern``
(``catalog.scpi``). The header matching both use lives here, so loading a catalog can
check that each wire parses back to its own entry.

A reason (``refused``, ``internal``, a ``refuse_when`` text), an entry's
description or the catalog's notes that name one of a unit's own tools spell the
unit ``<unit>`` (``UNIT_PLACEHOLDER``), as in
``<unit>_set_live``: ``for_unit`` gives it the unit's own name on every path that
shows a catalog's text to Claude (command_search, the direct-command tools'
refusals, the worker's refusals). A
catalog's optional ``notes`` say what holds for every direct command on the model,
at most ``CATALOG_NOTES_LIMIT`` characters; command_search shows them once with any
hit from the catalog (Task 13b's fix round).
"""

import itertools
import json
import re
from dataclasses import asdict
from enum import StrEnum, auto
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from beamfind.catalog.index import load_index
from beamfind.config import ConfigError
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.transports.base import ReplyKind


def _effect_by_name(value: object) -> Effect:
    if isinstance(value, Effect):
        return value
    if isinstance(value, str) and value in Effect.__members__:
        return Effect[value]
    raise ValueError(
        f"{value!r} isn't an effect: use one of {', '.join(Effect.__members__)}"
    )


# On disk an effect is its name ("ENERGIZE"), never its number; its JSON schema says
# so too, so a result carrying one validates against the schema it is listed with.
EffectName = Annotated[
    Effect,
    BeforeValidator(_effect_by_name),
    PlainSerializer(lambda e: e.name, return_type=str),
    WithJsonSchema({"type": "string", "enum": list(Effect.__members__)}),
]

# A NaN limit would pass every comparison.
Finite = Annotated[float, Field(allow_inf_nan=False)]


def _not_blank(reason: str) -> str:
    if not reason.strip():
        raise ValueError("give a reason: it can't be blank")
    return reason


# Why something is refused. A blank one would read as "not refused" somewhere.
Reason = Annotated[str, AfterValidator(_not_blank)]


def _record_not_blank(record: str) -> str:
    if not record.strip():
        raise ValueError(
            "a bench record can't be blank: name the run that verified the form's"
            " exact text, or leave it out"
        )
    return record


# The bench run that verified a form's exact text. A blank one would read as
# verified wherever a record's presence is checked.
BenchRecord = Annotated[str, AfterValidator(_record_not_blank)]


def _names_a_page(citation: str) -> str:
    if not re.fullmatch(r"\S.* pp?\. \S.*", citation):
        raise ValueError(
            f"{citation!r} isn't a citation: name the manual and the page, such as"
            " 'DP800 PG p. 2-63'"
        )
    return citation


# The manual's page that a command was taken from.
Citation = Annotated[str, AfterValidator(_names_a_page)]
# A profile: one way a family's models speak, such as a meter's own command set or
# its emulation of another model. The identified model's row names it (``profile``).
PROFILE_NAME = re.compile(r"[a-z][a-z0-9_]*")
# A rendered text: printable ASCII, a header and any arguments after a space.
_RENDERED = re.compile(r"[!-~]+(?: [ -~]*)?")

# A mnemonic's capitals are its short form; the whole word, upper-cased, is its long form.
_MNEMONIC = r"[A-Z]+[a-z]*"
_SECOND_WORD = r"[A-Z]+(?:[_,][A-Z]+)*[a-z]*"  # also GATE_NCYC and FM,DEVI
_INFIX = r"<[a-z]+>"
# Optional nodes before the first required node carry their colon after the name
# ("[SOURce:]VOLTage"), the others before it ("VOLTage[:LEVel]"). Only required nodes
# take an infix, so a parsed command always has every infix's value.
_PATTERN = re.compile(
    rf"(?:\[{_MNEMONIC}:\])*{_MNEMONIC}(?:{_INFIX})?"
    rf"(?:\[:{_MNEMONIC}\]|:{_MNEMONIC}(?:{_INFIX})?)*"
    # A second word, for an instrument that names a setting there: ``CH1 VOLts:0.1``, or
    # ``C1:BSWV FRQ,1000``.
    rf"(?: {_SECOND_WORD}(?:{_INFIX})?)?"
)
_NODE = re.compile(rf"(\[)?[: ]?({_SECOND_WORD})(?:<([a-z]+)>)?:?\]?")
_COMMON = re.compile(r"\*[A-Z]+")  # an IEEE 488.2 common command, such as *IDN
# A program code from before SCPI, spelled out: F1, GA.01, W10STI, which stores a number, or
# U0X, whose X carries it out. Or a frame's command byte in hex, as X and two digits: X5F.
# Or an HP 3478A's B, which asks for its status, and its two lowest ranges. Or SCDP, a Siglent
# scope's question for its screen, which has no question mark.
_CODE = re.compile(
    r"[A-Z]{1,2}[0-9.]*[0-9]X?|W-?[0-9.]+ST[A-Z]|X[0-9A-F]{2}|B|R-[12]|SCDP"
)
# Enumerated values follow the same rule, and may end in digits ("CH1", "RCL0"), with one
# capital after them ("P25V"), and then parts in capitals and digits after underscores
# ("COMPOSITE_YT"), which both forms keep; or they are digits alone ("100000") or with one
# capital after them ("20M", "1.4M").
_VALUE = re.compile(
    r"[A-Z]+[a-z]*(?:[0-9]+[A-Z]?)?(?:_[A-Z0-9]+)*|[0-9]+[A-Z]?"
    r"|[0-9]+\.[0-9]+[A-Z]"
)
_INFIXED = re.compile(r"([A-Za-z]+)(\d+)")  # a header word with its infix: "ISUM2"
WIRE_INFIX = re.compile(r"\{(\w+)\}")  # an infix in a wire: "{x}"
# Printable ASCII without spaces, but for the one before a second word.
_WIRE_TEXT = re.compile(r"[!-~]+(?: [!-~]+[:,])?")
# The replies that carry data. A set form with one of them is a request: it answers,
# so only the driver sends it, and the worker reads its reply. The meter's prompt
# isn't data: a set form answered by it is an ordinary set form.
DATA_REPLIES = frozenset(set(ReplyKind) - {ReplyKind.NONE, ReplyKind.PROMPT})
# A raw form's one argument: the text it sends as it is.
RAW_ARGUMENT = "text"


def short_form(mnemonic: str) -> str:
    """``VOLTage`` → ``VOLT``; ``CH1`` → ``CH1``."""
    return re.sub("[a-z]", "", mnemonic)


class Node(NamedTuple):
    """One node of a pattern: ``VOLTage``, ``[:LEVel]`` or ``ISUMmary<x>``."""

    mnemonic: str
    infix: str | None = None
    optional: bool = False

    @property
    def short(self) -> str:
        return short_form(self.mnemonic)

    @property
    def long(self) -> str:
        return self.mnemonic.upper()


@cache
def pattern_nodes(pattern: str) -> tuple[Node, ...]:
    """The nodes of a pattern; ValueError if it isn't one."""
    if _COMMON.fullmatch(pattern) or _CODE.fullmatch(pattern):
        return (Node(pattern),)
    if not _PATTERN.fullmatch(pattern):
        raise ValueError(
            f"{pattern!r} isn't a pattern: write nodes as capitals then lower-case letters,"
            " joined by ':'; optional nodes as [NODE:] before the first required node and"
            " [:NODE] after it; an infix as <x> on a required node; or *NAME; or a"
            " program code, such as F1"
        )
    return tuple(Node(m[2], m[3], m[1] is not None) for m in _NODE.finditer(pattern))


def match_header(
    pattern: str, header: str, long_only: bool = False
) -> dict[str, int] | None:
    """``match_pattern`` for a header as it's written. Where the pattern has a space before
    its second word, and nowhere else, the header has one too."""
    if (" " in pattern) != (" " in header):
        return None
    return match_pattern(pattern, re.split("[: ]", header), long_only)


def match_pattern(
    pattern: str, words: list[str], long_only: bool = False
) -> dict[str, int] | None:
    """The infix values if ``words`` (a header split at ':') spell ``pattern``, else None.

    Each word is a node's short or long form, case-insensitively, and nothing in between;
    with ``long_only``, exactly its long form, upper case. ``[...]`` nodes may be left
    out, and an infixed node takes digits.
    """
    return _match(pattern_nodes(pattern), words, long_only)


def _match(
    nodes: tuple[Node, ...], words: list[str], long_only: bool
) -> dict[str, int] | None:
    if not nodes:
        return None if words else {}
    node, rest = nodes[0], nodes[1:]
    if node.optional and (skipped := _match(rest, words, long_only)) is not None:
        return skipped
    if not words or (infix := _match_node(node, words[0], long_only)) is None:
        return None
    tail = _match(rest, words[1:], long_only)
    return None if tail is None else infix | tail


def _match_node(node: Node, word: str, long_only: bool) -> dict[str, int] | None:
    def spells(text: str) -> bool:
        if long_only:
            return text == node.long
        return text.upper() in (node.short, node.long)

    if node.infix is None:
        return {} if spells(word) else None
    m = _INFIXED.fullmatch(word)
    if m is None or not spells(m[1]):
        return None
    try:
        return {node.infix: int(m[2])}
    except ValueError:  # more digits than int() converts
        return None


class _Model(BaseModel):
    # A misspelt key is an error, not ignored: a misspelt "refused" would make a form sendable.
    model_config = ConfigDict(extra="forbid")


class ArgType(StrEnum):
    NUMBER = auto()  # a plain decimal number, quantized; with nr3, NR1, NR2 or NR3
    INT = auto()
    BOOL = auto()  # ON, OFF, 1 or 0; sent as ON or OFF
    ENUM = auto()  # one of `values`, in its short or long form
    CHANNEL = auto()  # an ENUM that names a channel
    STRING = auto()  # one quoted string of at most `max_len` characters


class Argument(_Model):
    name: str
    type: ArgType
    unit: str | None = None
    min: Finite | None = None
    max: Finite | None = None
    values: list[str] | None = None
    safety: bool = False
    # Written in NR3 (4.000000E-09) and parsed with exponents allowed, for a number
    # too small for six decimals, such as a scope's seconds per division. Only for a
    # number that doesn't bear on safety. Serialized only when set, so an argument
    # without it reads as it did before it existed (command_search's size budget).
    nr3: bool = Field(default=False, exclude_if=lambda nr3: not nr3)
    optional: bool = False
    max_len: int | None = None
    # Always sent with this many decimals, and refused in any other spelling:
    # ``VSET1:5.00``. Only after a wire that ends in a colon (``Form.glued``). Serialized
    # only when set, as ``nr3``.
    decimals: int | None = Field(default=None, ge=0, exclude_if=lambda n: n is None)
    # For a number too small for six decimals, on an instrument that wants no exponent: it
    # may have this many, as in ``0.0000000084``. Serialized only when set, as ``nr3``.
    places: int | None = Field(default=None, gt=6, exclude_if=lambda n: n is None)
    # Words that a number's place takes too, in capitals, such as HZ for High Z.
    # Serialized only when set, as ``nr3``.
    words: list[str] = Field(default=[], exclude_if=lambda words: not words)
    # What an ``nr3`` number is always sent with, such as S for seconds, where the manual
    # gives a unit and doesn't say what a number without one means. Serialized as ``nr3``.
    suffix: str | None = Field(default=None, exclude_if=lambda unit: unit is None)

    @field_validator("values")
    @classmethod
    def _check_values(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        owners: dict[str, int] = {}  # each short and long form -> the value it names
        for i, value in enumerate(values):
            if not _VALUE.fullmatch(value):
                raise ValueError(
                    f"{value!r} isn't a value: write capitals (the short form),"
                    " then lower-case letters, then digits, with at most one capital"
                    " after them, then any _PARTS in capitals and digits; or digits,"
                    " with at most one capital after them"
                )
            for form in {short_form(value), value.upper()}:
                first = owners.setdefault(form, i)
                if first != i:
                    raise ValueError(
                        f"{values[first]!r} and {value!r} share the form {form}"
                    )
        return values

    @model_validator(mode="after")
    def _check_type(self) -> Self:
        if self.type in (ArgType.ENUM, ArgType.CHANNEL) and not self.values:
            raise ValueError(f"{self.type} arguments need values")
        if self.type is ArgType.STRING and self.max_len is None:
            raise ValueError("string arguments need max_len")
        # Safety arguments take only plain numbers, checked against both limits.
        if self.safety and self.type not in (ArgType.NUMBER, ArgType.INT):
            raise ValueError(f"a safety argument is a number or int, not {self.type}")
        if self.safety and (self.min is None or self.max is None):
            raise ValueError("a safety argument needs both min and max")
        if self.nr3 and self.type is not ArgType.NUMBER:
            raise ValueError(f"nr3 is only for number arguments, not {self.type}")
        if self.nr3 and self.safety:
            raise ValueError(
                "a safety argument takes plain decimal numbers only, so it can't be nr3"
            )
        if (self.places or self.words) and (
            self.type is not ArgType.NUMBER or self.nr3 or self.decimals is not None
        ):
            raise ValueError("places and words are for plain numbers")
        if self.suffix is not None and not (self.nr3 and self.suffix.isupper()):
            raise ValueError("a suffix is in capitals, behind an nr3 number")
        if self.words and self.safety:
            raise ValueError("a safety argument takes numbers only, so no words")
        return self


class Form(_Model):
    """A set or a query: what is sent, what it does, and who may send it."""

    wire: str  # the canonical text sent, without arguments; "{x}" for an infix
    effect: EffectName
    args: list[Argument] = []
    reply: ReplyKind = ReplyKind.NONE
    max_bytes: int = 65536
    deadline_s: Finite = 2.0
    # A live-state predicate, and why a direct command is refused while it holds.
    refuse_when: dict[str, Reason] = {}
    verified_on_bench: BenchRecord | None = None
    # In place of verified_on_bench, where what the bench verified depends on the
    # profile and the infix: per profile, each exact rendered text verified there and
    # the bench run that did (``RANGE1?`` on two profiles, ``RANGE2?`` on one). A text
    # missing from the unit's profile isn't sent (``Catalog.unverified``). Serialized
    # only when given, so a form without it reads as before.
    verified_by_profile: dict[str, dict[str, BenchRecord]] = Field(
        default_factory=dict, exclude_if=lambda records: not records
    )
    # For a model whose commands come from its manual (``ModelRow.from_manual``): per
    # profile, the page each command is on. A query is named by its exact text, and a
    # set by what comes before its arguments, with each infix filled (``OUTPut1``, for
    # on and off alike). It counts only until a bench report confirms the firmware, and
    # beside either kind of bench record (``Catalog.unverified``). A catalog's file may
    # list the texts alone where the page is the entry's own (``_written_out``).
    manual_by_profile: dict[str, dict[str, Citation]] = Field(
        default_factory=dict, exclude_if=lambda pages: not pages
    )
    # Only the driver's sequences and the worker send it; why a direct command can't.
    internal: Reason | None = None
    refused: Reason | None = None  # nobody sends it, the driver included; why
    # A set form that sends its one string argument's text as it is, in place of its
    # wire: the scope's learn string, which no form can render. Only the driver sends
    # it (internal), and only text it has checked; it changes settings (CONFIGURE)
    # and answers nothing.
    raw: bool = False
    # A definite-length block follows the rendered arguments. Only send_block
    # supplies it, so neither the bytes nor their count is a text argument.
    block_arg: bool = Field(default=False, exclude_if=lambda block: not block)

    # What only its entry knows, recorded when the entry is validated, so that
    # scpi.render can check it: the infix ranges, and the entry's own refusal.
    _infix_ranges: dict[str, tuple[int, int]] | None = PrivateAttr(None)
    _entry_refused: str | None = PrivateAttr(None)

    @property
    def infix_ranges(self) -> dict[str, tuple[int, int]] | None:
        """Its entry's infix ranges; None until it belongs to an entry."""
        return self._infix_ranges

    @property
    def entry_refused(self) -> str | None:
        """Why its entry is refused as a whole, if it is."""
        return self._entry_refused

    @property
    def glued(self) -> str:
        """The colon or comma that its wire ends in, if its one argument follows that with
        no space between: one with ``decimals`` (``VSET1:5.00``), or after a second word
        (``CH1 COUpling:DC``, ``C1:OUTP LOAD,50``). Else nothing."""
        fixed = any(arg.decimals is not None for arg in self.args)
        return self.wire[-1:] if " " in self.wire or fixed else ""

    @model_validator(mode="after")
    def _optional_last(self) -> Self:
        flags = [arg.optional for arg in self.args]
        if flags != sorted(flags):
            raise ValueError("optional arguments must come after the required ones")
        return self

    @model_validator(mode="after")
    def _check_block(self) -> Self:
        if self.block_arg:
            if self.internal is None:
                raise ValueError("a block form must be internal")
            if self.raw or self.reply is not ReplyKind.NONE:
                raise ValueError("a block form cannot be raw or have a reply")
        return self

    @model_validator(mode="after")
    def _check_raw(self) -> Self:
        if not self.raw:
            return self
        if self.internal is None:
            raise ValueError(
                "a raw form must be internal: only the driver sends it, with text it"
                " has checked"
            )
        if self.effect is not Effect.CONFIGURE:
            raise ValueError(f"a raw form is CONFIGURE, not {self.effect.name}")
        if self.reply is not ReplyKind.NONE:
            raise ValueError(
                f"a raw form answers nothing: its reply is none, not {self.reply}"
            )
        shape = [(arg.name, arg.type, arg.optional) for arg in self.args]
        if shape != [(RAW_ARGUMENT, ArgType.STRING, False)]:
            raise ValueError(
                "a raw form takes exactly one argument, required:"
                f' {{"name": "{RAW_ARGUMENT}", "type": "string", "max_len": N}}'
            )
        if self.manual_by_profile:
            raise ValueError(
                "a raw form can't cite a manual: its text can hold any command"
            )
        return self

    @model_validator(mode="after")
    def _check_profiles(self) -> Self:
        """Each profile's records and citations name texts this form renders: its wire
        as written, each infix a number, then any arguments (the check compares exact
        text), which a set's citation leaves out."""
        if self.verified_by_profile and self.verified_on_bench is not None:
            raise ValueError(
                "give verified_on_bench or verified_by_profile, not both: a form is"
                " verified for every profile or per profile"
            )
        header = re.compile(
            "".join(
                r"\d+" if part.startswith("{") else re.escape(part)
                for part in re.split(r"(\{\w+\})", self.wire)
            )
        )
        for how, texts in (
            ("verified", self.verified_by_profile),
            ("cited", self.manual_by_profile),
        ):
            for profile, records in texts.items():
                if not PROFILE_NAME.fullmatch(profile):
                    raise ValueError(
                        f"{profile!r} isn't a profile name: lower-case letters, digits"
                        " and '_', starting with a letter"
                    )
                for text in records:
                    head = self.cited_as(text) if self.glued else text.split(" ", 1)[0]
                    if not _RENDERED.fullmatch(text) or not header.fullmatch(head):
                        raise ValueError(
                            f"{profile}'s {how} text {text!r} isn't a rendering of"
                            f" {self.wire}"
                        )
                    if how == "cited" and self.cited_as(text) != text:
                        raise ValueError(
                            f"{profile}'s cited text {text!r}: cite a set by what comes"
                            f" before its arguments, {self.cited_as(text)!r}"
                        )
        return self

    def cited_as(self, text: str) -> str:
        """What a citation calls ``text``, a rendering of this form: a query's exact
        text, or a set's without its arguments."""
        if self.glued:
            return "".join(text.rpartition(self.glued)[:2])
        return text if self.wire.endswith("?") else text.split(" ", 1)[0]

    def _join(self, entry: Entry) -> None:
        ranges = dict(entry.infixes)
        if self._infix_ranges is not None and (
            (self._infix_ranges, self._entry_refused) != (ranges, entry.refused)
        ):
            raise ValueError("a form object can belong to only one entry")
        self._infix_ranges = ranges
        self._entry_refused = entry.refused


class Entry(_Model):
    id: str  # stable, lower-case and dotted: "source.voltage"
    header: str  # the manual's heading exactly as printed, typos included
    page: str
    group: str
    description: str
    pattern: str  # the corrected syntax the parser matches
    infixes: dict[str, tuple[int, int]] = {}  # each <name>'s inclusive range
    set: Form | None = None
    query: Form | None = None
    refused: Reason | None = None  # refused as a whole; then it needs no forms

    @field_validator("pattern")
    @classmethod
    def _check_pattern(cls, pattern: str) -> str:
        pattern_nodes(pattern)
        return pattern

    @property
    def unmarked_question(self) -> bool:
        """Whether its query has no '?', as from before SCPI (Keithley's ``U0X``, or
        ``SCDP`` for a Siglent scope's screen)."""
        return self.query is not None and "?" not in self.query.wire

    @model_validator(mode="after")
    def _check_forms(self) -> Self:
        in_pattern = {node.infix for node in pattern_nodes(self.pattern) if node.infix}
        if missing := in_pattern - self.infixes.keys():
            raise ValueError(
                f"the pattern's {_names('<{}>', missing)} has no range in infixes"
            )
        if unused := self.infixes.keys() - in_pattern:
            raise ValueError(
                f"infixes has {_names('{!r}', unused)}, which the pattern lacks"
            )
        for name, (low, high) in self.infixes.items():
            if not 0 <= low <= high:
                raise ValueError(
                    f"<{name}>'s range, {low} to {high}, must be ascending and not negative"
                )
        if self.unmarked_question and (
            self.set or self.query.internal is None or not _CODE.fullmatch(self.pattern)
        ):
            raise ValueError(
                f"the query wire {self.query.wire!r} has no '?', so nothing tells it from"
                " a setting: it must be internal, and a program code in an entry without"
                " a set form"
            )
        for kind, form in _forms(self):
            _check_wire(kind, form)
            _check_answer(kind, form)
            if form.raw and in_pattern:
                raise ValueError(
                    "a raw form's entry can't have infixes: its text is sent in place"
                    " of its wire"
                )
            in_wire = set(WIRE_INFIX.findall(form.wire))
            if unknown := in_wire - in_pattern:
                raise ValueError(
                    f"the {kind} wire has {_names('{{{}}}', unknown)}, not in infixes"
                )
            if dropped := in_pattern - in_wire:
                raise ValueError(f"the {kind} wire lacks {_names('{{{}}}', dropped)}")
            names = [arg.name for arg in form.args] + sorted(in_pattern)
            if len(names) != len(set(names)):
                raise ValueError(
                    f"the {kind} form's argument and infix names must be unique"
                )
            form._join(self)
        return self


def _check_wire(kind: str, form: Form) -> None:
    wire = form.wire
    if not _WIRE_TEXT.fullmatch(wire) or ";" in wire:
        raise ValueError(
            f"the {kind} wire {wire!r} must be the header alone:"
            " printable ASCII, with no ';' and no space but before a second word that"
            " ends in ':' or ','"
        )
    shape = [(arg.type, arg.optional) for arg in form.args]
    if any(arg.decimals is not None for arg in form.args) and not (
        wire[-1] == ":" and shape == [(ArgType.NUMBER, False)]
    ):
        raise ValueError(
            "decimals are for the one number after a wire that ends in ':'"
        )
    if form.glued and [optional for _, optional in shape] != [False]:
        raise ValueError(
            f"the {kind} wire {wire!r} ends in {form.glued!r}, so it takes one value"
        )
    if kind == "query":
        if "?" in wire[:-1]:
            raise ValueError(f"the query wire {wire!r} must end in its only '?'")
        if form.reply is ReplyKind.NONE:
            raise ValueError("the query needs a reply kind, not none")
    elif "?" in wire:
        raise ValueError(f"the set wire {wire!r} can't have a '?'")


def _check_answer(kind: str, form: Form) -> None:
    """A set form that answers (a request) is internal, and never ENERGIZE or
    DESTRUCTIVE: it isn't counted as the caller's write. (A raw form is never a
    query: a query needs a reply kind, and a raw form answers nothing.)"""
    if not is_request(kind, form):
        return
    if form.internal is None:
        raise ValueError(
            f"the set form {form.wire!r} answers ({form.reply}), so it must be"
            " internal: only the driver sends it, and the worker reads its reply"
        )
    if form.effect in MARKED_EFFECTS:
        raise ValueError(
            f"the set form {form.wire!r} answers, so it can't be {form.effect.name}:"
            " a form that answers isn't counted as the caller's write"
        )


def is_request(kind: str, form: Form) -> bool:
    """Whether a form is a request: a set form that answers with data
    (``DATA_REPLIES``), such as the scope's ``HARDCopy START``. A set form
    answered by the meter's prompt isn't one."""
    return kind == "set" and form.reply in DATA_REPLIES


def _names(template: str, names: set[str]) -> str:
    return ", ".join(template.format(name) for name in sorted(names))


def _forms(entry: Entry) -> list[tuple[Literal["set", "query"], Form]]:
    pairs: list[tuple[Literal["set", "query"], Form | None]] = [
        ("set", entry.set),
        ("query", entry.query),
    ]
    return [(kind, form) for kind, form in pairs if form is not None]


# How a reason spells the unit in one of its tools' names, and the longest a
# catalog's notes may be (module docstring).
UNIT_PLACEHOLDER = "<unit>"
CATALOG_NOTES_LIMIT = 300


def for_unit(text: str, unit: str | None) -> str:
    """A catalog's text as the unit's tools show it: ``<unit>`` in a tool's name
    (``UNIT_PLACEHOLDER``) becomes the unit's own name, so a supply named psu is
    told to use psu_set_live. Without a unit the text is as the catalog has it."""
    return text if unit is None else text.replace(UNIT_PLACEHOLDER, unit)


def _written_out(cited: dict, guide: object, entry: dict) -> dict[str, Any]:
    """A form's ``manual_by_profile`` with a citation for each text. A list of texts, in
    place of texts with their pages, stands for the catalog's guide and the entry's own
    page. Profiles that share their texts are named together, as "dp822, dp821". Only
    what is listed gets a page, and only for the profiles named."""
    found: dict[str, Any] = {}
    for profiles, texts in cited.items():
        if isinstance(texts, list):
            page = entry.get("page")
            if not all(isinstance(t, str) and t.strip() for t in (guide, page, *texts)):
                raise ValueError(
                    f"{entry.get('id')}: only a catalog that names its guide and an"
                    " entry with a page can list texts without their pages"
                )
            texts = dict.fromkeys(texts, f"{guide} p. {page}")
        for profile in profiles.split(", "):
            if profile in found:
                raise ValueError(f"{entry.get('id')}: {profile} is cited twice")
            found[profile] = texts
    return found


class Catalog(_Model):
    model: str
    dialect: Literal["scpi"]
    queries_require_verification: bool = False
    predicates: list[str] = []  # the refuse_when keys the driver can evaluate
    notes: Annotated[Reason, Field(max_length=CATALOG_NOTES_LIMIT)] | None = None
    # The manual that the page of a text listed without one is in, such as "DP800 PG".
    guide: Reason | None = None
    # Whether a wire may be in the short form too, for an instrument on which only that has
    # been seen to work.
    short_wires: bool = False
    entries: list[Entry]

    _by_id: dict[str, Entry] = PrivateAttr(default_factory=dict)

    @field_validator("entries", mode="before")
    @classmethod
    def _cite_entry_pages(cls, entries: Any, info: ValidationInfo) -> Any:
        """Without changing the caller's own data. What isn't of the right type is left
        for its model to refuse."""
        written = []
        for entry in entries if isinstance(entries, list) else ():
            for kind in ("set", "query") if isinstance(entry, dict) else ():
                form = entry.get(kind)
                texts = form.get("manual_by_profile") if isinstance(form, dict) else 0
                if isinstance(texts, dict):
                    full = _written_out(texts, info.data.get("guide"), entry)
                    entry = entry | {kind: form | {"manual_by_profile": full}}
            written.append(entry)
        return written if isinstance(entries, list) else entries

    @model_validator(mode="after")
    def _check_entries(self) -> Self:
        by_id: dict[str, Entry] = {}
        wires: dict[tuple[str, str], str] = {}
        for entry in self.entries:
            if entry.id in by_id:
                raise ValueError(f"duplicate entry ID {entry.id!r}")
            by_id[entry.id] = entry
            for kind, form in _forms(entry):
                # Headers aren't case-sensitive, and a leading colon changes nothing,
                # so wires that differ only in these are the same command.
                same = form.wire.upper().removeprefix(":")
                first = wires.setdefault((kind, same), entry.id)
                if first != entry.id:
                    raise ValueError(
                        f"{first} and {entry.id} have the same {kind} wire {form.wire!r}"
                    )
                for predicate in form.refuse_when:
                    if predicate not in self.predicates:
                        raise ValueError(
                            f"{entry.id}: refuse_when uses {predicate!r},"
                            " which isn't in predicates"
                        )
                if (
                    form.verified_by_profile or form.manual_by_profile
                ) and not self.queries_require_verification:
                    how = "verified" if form.verified_by_profile else "cited"
                    raise ValueError(
                        f"{entry.id}: the {kind} form {form.wire!r} is {how} per"
                        " profile, which only a catalog that sends only verified"
                        " queries checks: set queries_require_verification"
                    )
                if (
                    self.queries_require_verification
                    and is_request(kind, form)
                    and form.verified_on_bench is None
                    and not form.verified_by_profile
                    and not form.manual_by_profile
                ):
                    raise ValueError(
                        f"{entry.id}: the set form {form.wire!r} answers, and the"
                        " catalog sends only what the bench has verified: give it"
                        " verified_on_bench"
                    )
        for entry in self.entries:
            for kind, form in _forms(entry):
                self._check_parses_back(entry, kind, form)
        self._by_id = by_id
        return self

    def _check_parses_back(self, entry: Entry, kind: str, form: Form) -> None:
        """The wire spells its own pattern in long form, or in either with ``short_wires``,
        and a form that can be sent matches no other entry, so parsing its wire finds this
        entry and form.

        The wire may be in any case, such as Tek's capitals for the short form
        (``HORizontal:RECOrdlength?``): it is sent as written, and its upper case is
        what is compared with the long form. One colon may lead it, as some manuals
        print it; ``scpi.parse`` takes it as well.
        """
        for filled in _infix_samples(entry.infixes):
            header = WIRE_INFIX.sub(lambda m, f=filled: str(f[m[1]]), form.wire)
            if header.isascii():  # beyond ASCII, upper case can make ASCII: "ſ" → "S"
                header = header.upper()
            header = header.removesuffix(form.glued)
            header = header.removeprefix(":").removesuffix("?")
            long_only = not self.short_wires
            if match_header(entry.pattern, header, long_only) != filled:
                raise ValueError(
                    f"{entry.id}: the {kind} wire {form.wire!r} doesn't spell"
                    f" {entry.pattern} in {'long' if long_only else 'either'} form (in any"
                    " case)"
                )
            if entry.refused is not None or form.refused is not None:
                continue
            others = [
                other.id
                for other in self.entries
                if other is not entry
                and match_header(other.pattern, header) is not None
            ]
            if others:
                raise ValueError(
                    f"{entry.id}: the {kind} wire {form.wire!r} also matches"
                    f" {', '.join(others)}, so it wouldn't parse back to its own entry"
                )

    def entry(self, id: str) -> Entry:
        """The entry with this ID; KeyError if there is none."""
        return self._by_id[id]

    def unverified(
        self,
        form: Form,
        text: str | None = None,
        profile: str | None = None,
        *,
        any_profile: bool = False,
        manual: bool = False,
    ) -> str | None:
        """Why this catalog doesn't send ``form`` (a query, or a set form that
        answers) as it stands, or None: where it sends only what the bench has
        verified, a form whose record is missing, or blank, isn't sent. The worker
        and the direct tools both refuse with this reason.

        A form verified per profile (``verified_by_profile``) is judged by ``text``,
        the exact text rendered to send, against ``profile``, the unit's identified
        profile, which the caller holds per unit. Before a profile is known (None)
        it isn't sent, unless ``any_profile`` (the identity query, or a preflight
        the worker repeats at send time): then any profile's record will do. With
        ``text`` None (command_search, the coverage matrix), any text verified on
        the profile will do.

        With ``manual``, the instrument's model is from its manual and nobody has
        confirmed it, or its identity isn't known yet, and a manual's page counts too.
        Once the profile is known, only that profile's own page or bench record does,
        for sets as for queries: a record that names no profile was made on another
        model."""
        if manual:
            if self.backing(form, text, profile) is not None:
                return None
            if profile is not None:
                return (
                    f"{form.wire if text is None else text} has no manual page or bench"
                    f" record for the {profile} profile in {self.model}'s catalog, and"
                    " nobody has confirmed this model and firmware on a bench"
                )
        if not self.queries_require_verification:
            return None
        by_profile = form.verified_by_profile
        if not by_profile:
            record = form.verified_on_bench
            if record and record.strip():
                return None
            return (
                f"{form.wire} isn't verified on the bench, and {self.model}'s catalog"
                " sends only verified queries and forms that answer"
            )
        shown = form.wire if text is None else text
        if profile is None and not any_profile:
            return (
                f"{shown} is verified on the bench per profile, and the profile"
                " isn't known until its identity is checked on this connection"
            )
        for name in sorted(by_profile) if profile is None else [profile]:
            records = by_profile.get(name, {})
            found = records.values() if text is None else [records.get(text)]
            if any(record and record.strip() for record in found):
                return None
        where = "any profile" if profile is None else f"the {profile} profile"
        return (
            f"{shown} isn't verified on the bench for {where}, and {self.model}'s"
            " catalog sends only verified queries and forms that answer"
        )

    def backing(
        self, form: Form, text: str | None = None, profile: str | None = None
    ) -> str | None:
        """What backs ``form`` on a model that nobody has confirmed: "bench", or
        "manual, " and the page, or None. Only a record or page of ``profile`` counts,
        or of any profile with None, and only for ``text``, or for any of the form's
        texts with None."""

        def found(texts: dict[str, dict[str, str]]) -> list[str]:
            names = sorted(texts) if profile is None else [profile]
            asked = None if text is None else {text, form.cited_as(text)}
            return [
                record
                for name in names
                for named, record in texts.get(name, {}).items()
                if (asked is None or named in asked) and record.strip()
            ]

        if found(form.verified_by_profile):
            return "bench"
        pages = list(dict.fromkeys(found(form.manual_by_profile)))
        return f"manual, {'; '.join(pages)}" if pages else None


def _infix_samples(infixes: dict[str, tuple[int, int]]) -> list[dict[str, int]]:
    """Each combination of the infixes' lowest and highest values."""
    names = sorted(infixes)
    ends = [sorted(set(infixes[name])) for name in names]
    return [dict(zip(names, values)) for values in itertools.product(*ends)]


def _letters(command: str) -> str:
    return re.sub("<[a-z]+>|[^A-Za-z]", "", command).upper()


class _RefusedList(_Model):
    refused: Reason
    commands: Annotated[list[str | dict[str, list[str]]], Field(min_length=1)]


def _each_refused(data: Any, path: Path) -> Any:
    """The catalog with an entry for each command of a list like this, in its place:

        {"refused": "never sent because …", "commands": ["LXI:RESet", {"[:A[<n>]]:B": ["A<n>:B", "[A:]B"]}]}

    A command is its printed header, or that header with the patterns that spell it,
    where it isn't a pattern itself. Its page and its group are the index's."""
    entries = data.get("entries") if isinstance(data, dict) else None
    lists = [e for e in entries or () if isinstance(e, dict) and "commands" in e]
    if not lists:
        return data
    index = {e.header: e for e in load_index(path.with_name(f"{path.stem}.index.json"))}
    taken = {e.get("header") for e in entries if isinstance(e, dict)}
    found = []
    for entry in entries:
        if entry not in lists:
            found.append(entry)
            continue
        listed = _RefusedList.model_validate(entry)
        for command in listed.commands:
            if isinstance(command, str):
                command = {command: [command.removeprefix(":").removesuffix("?")]}
            for header, patterns in command.items():
                spelt = set(map(_letters, patterns)) == {_letters(header)}
                if header not in index or header in taken or not spelt:
                    raise ConfigError(
                        f"{path}: the refused command {header!r} isn't in the index, is"
                        f" there twice or its patterns have other letters: {patterns}"
                    )
                taken.add(header)
                for pattern in patterns:
                    names = re.findall("<([a-z]+)>", pattern)
                    found.append(
                        asdict(index[header])
                        | {"id": f"refused {pattern}", "pattern": pattern}
                        | {"refused": listed.refused, "description": ""}
                        # Any number: the refusal comes before a look at its range
                        | {"infixes": dict.fromkeys(names, (0, 999))}
                    )
    return data | {"entries": found}


def load_catalog(path: Path) -> Catalog:
    """Read and check a catalog file (JSON)."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: can't read it: {e.strerror}") from e
    try:
        data = json.loads(raw, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}, line {e.lineno}, column {e.colno}: {e.msg}") from e
    except ValueError as e:  # not UTF-8, or a key given twice
        raise ConfigError(f"{path}: {e}") from e
    try:
        data = _each_refused(data, path)
        return Catalog.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"{path}: {_describe(e, data)}") from e


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A key given twice is an error: json keeps the last, and a reviewer may read the first."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _describe(error: ValidationError, data: object) -> str:
    """Each problem as "entries.3.set.effect (source.voltage): <message>", joined with "; "."""
    problems = []
    for e in error.errors():
        loc = e["loc"]
        where = ".".join(str(part) for part in loc)
        if len(loc) >= 2 and loc[0] == "entries" and isinstance(loc[1], int):
            entry = data["entries"][loc[1]]  # pydantic found it there, so it exists
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                where += f" ({entry['id']})"
        message = e["msg"].removeprefix("Value error, ")
        problems.append(f"{where}: {message}" if where else message)
    return "; ".join(problems)
