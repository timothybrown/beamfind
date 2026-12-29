"""Direct commands in SCPI (Design 8): parse them against a catalog, and render forms.

``parse`` is strict on purpose: a misspelt short form (``INST:COMB?``) once wedged the
2230. It finds the entry and form a text names and checks its arguments; the callers
apply ``internal`` and ``refuse_when`` (``refusal``). ``render`` writes what is sent.

Numbers are plain decimals, quantized to six places, or as many as their argument's
``places``, and sent in fixed point, unless their argument is marked ``nr3``: then they
may have an exponent, and are rounded to seven significant digits and sent in NR3
(``4.000000E-09``). Either way the limits are
checked on the rounded value, the one sent, so parse and render agree.

A raw form (the scope's learn string) renders as its text itself, after its own
checks: printable ASCII, not blank, within its length, with no query in it (no ``?``
outside double quotes) and no quoted string left open; ``;`` and ``"`` are allowed.
"""

import difflib
import math
import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from beamfind.catalog.index import load_index
from beamfind.catalog.model import (
    RAW_ARGUMENT,
    WIRE_INFIX,
    ArgType,
    Argument,
    Catalog,
    Entry,
    Form,
    match_header,
    pattern_nodes,
    short_form,
)
from beamfind.config import ConfigError

Kind = Literal["set", "query"]

_PRINTABLE = re.compile(r"[ -~]*")
_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)")
_NR3 = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")  # NR1, NR2 or NR3
_INT = re.compile(r"[+-]?\d+")
_STRING = re.compile(r'"((?:[^"]|"")*)"|\'((?:[^\']|\'\')*)\'')
_BOOLS = {"ON": True, "1": True, "OFF": False, "0": False}
# R48: A parser that splits at ';' before honouring quotes or resynchronizes
# at the next ';' after a malformed string could run a second command, such as
# OUTPUT ON through a tool that doesn't energize. The scope, AFG and DMM
# parsers have not been tested. The 2230 on fw 1.15-1.03 keeps a quoted semicolon and
# displays doubled quotes verbatim (bench 2026-12-11 16:21Z). A requested quote
# would display as two. Allowing semicolons here would only gain display text
# on this firmware, so both characters remain refused by the shared parser.
_NOT_IN_STRINGS = ';"'
_SUGGESTIONS = 3
# Only this much of a header is compared for suggestions, so a huge text stays quick.
_LIKENESS_CHARS = 100
_SHOWN_CHARS = 60  # of the user's text in a refusal


@dataclass
class ParsedCommand:
    entry: Entry
    kind: Kind
    form: Form
    args: dict[str, Any]  # infix values and arguments, by name
    text: str  # as given


class CommandRefused(Exception):
    """Why a command is refused. ``catalog`` marks a reason that is the catalog's
    own text (a refused entry's or form's), which alone may have ``<unit>``
    rendered (``catalog.model.for_unit``); any other may echo what was typed.
    ``internal`` is that form's own reason, where the arguments of a form that only
    the server sends are refused: it names what does the job, however the command was
    written."""

    def __init__(
        self,
        reason: str,
        suggestions: list[str] | None = None,
        *,
        catalog: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.suggestions = suggestions or []
        self.catalog = catalog
        self.internal: str | None = None


def quantize(value: float, places: int | None = None) -> float:
    """Rounded to 6 decimals, or ``places``. Adding 0.0 turns a negative zero into zero."""
    return round(value, places or 6) + 0.0


def quantize_nr3(value: float) -> float:
    """Rounded to the 7 significant digits NR3 is sent with; no negative zero."""
    return float(render_nr3(value)) + 0.0


def parse(catalog: Catalog, text: str) -> ParsedCommand:
    """The entry and form ``text`` names, with its arguments checked; else CommandRefused."""
    if not _PRINTABLE.fullmatch(text):
        raise CommandRefused(
            "use printable ASCII only: no CR, LF or other control characters"
        )
    body = text.strip(" ").removeprefix(":")
    if not body:
        raise CommandRefused("the command is empty")
    if len(_split(body, ";")) > 1:
        raise CommandRefused("one command per call: no ';'")
    typed, _, arg_text = _split_glued(catalog, body) or body.partition(" ")
    kind: Kind = "query" if typed.endswith("?") else "set"
    header = typed.removesuffix("?")

    matches = []
    for entry in catalog.entries:
        infixes = match_header(entry.pattern, header)
        if infixes is not None:
            matches.append((entry, infixes))
            kind = "query" if entry.unmarked_question else kind
    if not matches:
        reason = f"not catalogued yet: {_shown(typed)}"
        # Some indexes have both a numbered heading and one for all numbers.
        pages = dict.fromkeys(
            f"p. {page}"
            for spelling, page in _INDEX_PAGES.get(catalog.model, ())
            if spelling.fullmatch(header)
        )
        if pages:
            reason += f" ({', '.join(pages)})"
        raise CommandRefused(reason, _closest(catalog, header))
    reasons = [_refused_reason(entry, kind) for entry, _ in matches]
    if all(reason is not None for reason in reasons):
        raise CommandRefused(
            "; ".join(dict.fromkeys(reasons)), _closest(catalog, header), catalog=True
        )
    if len(matches) > 1:
        patterns = " and ".join(entry.pattern for entry, _ in matches)
        raise CommandRefused(
            f"ambiguous: {_shown(typed)} matches {patterns}; spell out the optional node that"
            " tells them apart"
        )

    entry, infixes = matches[0]
    form = getattr(entry, kind)
    for name, value in infixes.items():
        low, high = entry.infixes[name]
        if not low <= value <= high:
            raise CommandRefused(
                f"{entry.pattern}: <{name}> is {value}; use {low} to {high}"
            )
    try:
        args = _arguments(typed, form, arg_text)
        exact = any(arg.decimals is not None for arg in form.args)
        if exact and (only := render(form, infixes | args)) != body:
            raise CommandRefused(f"{_shown(body)} has to be written as {only}")
    except CommandRefused as e:
        e.internal = form.internal
        raise
    return ParsedCommand(entry, kind, form, infixes | args, text)


def render(form: Form, args: dict[str, Any]) -> str:
    """The text to send: ``form.wire`` with its infixes filled, then the arguments.

    It raises CommandRefused for a refused form or entry, an infix outside its entry's
    range (or a form that belongs to no entry, whose ranges it can't know), an argument
    the parser would refuse, limits included, and text that isn't printable ASCII. A
    value of the wrong type raises TypeError; a missing, misplaced or unknown argument
    raises ValueError. Trailing optional arguments may be left out. It doesn't apply
    ``internal`` (the driver sends those forms) or ``refuse_when`` (``refusal``).
    A raw form renders as its text alone (``_raw_text``).
    """
    for reason in (form.refused, form.entry_refused):
        if reason is not None:
            raise CommandRefused(reason, catalog=True)
    if form.raw:
        return _raw_text(form, args)
    names = {arg.name for arg in form.args} | set(WIRE_INFIX.findall(form.wire))
    if unknown := args.keys() - names:
        raise ValueError(
            f"{form.wire} has no argument or infix {', '.join(map(repr, sorted(unknown)))}"
        )
    wire = WIRE_INFIX.sub(lambda m: _infix_text(form, m[1], args.get(m[1])), form.wire)
    given = [arg for arg in form.args if arg.name in args]
    if given != form.args[: len(given)] or not all(
        arg.optional for arg in form.args[len(given) :]
    ):
        raise ValueError(
            f"{form.wire} takes {', '.join(arg.name for arg in form.args)}, in that order,"
            f" leaving out only trailing optional ones; got {', '.join(args)}"
        )
    if given:
        wire += "" if form.glued else " "
        wire += ",".join(_render_value(arg, args[arg.name]) for arg in given)
    if not _PRINTABLE.fullmatch(wire):
        raise CommandRefused(
            "use printable ASCII only: no CR, LF or other control characters"
        )
    return wire


def _raw_text(form: Form, args: dict[str, Any]) -> str:
    """A raw form's text, to send as it is: its one argument, ``text``, a str of
    printable ASCII (no CR, LF or other control character, nothing above 0x7E), not
    blank, and within ``max_len``. Unlike an ordinary string it may hold ``;`` and
    ``"``: it is a learn string the driver has checked, not a quoted value, and the
    transport sends it as one message. It holds no query: a ``?`` outside double
    quotes is refused, since nothing would read its reply (and an ``*IDN?`` there
    would go unobserved), and so is text that ends inside a quoted string."""
    if args.keys() != {RAW_ARGUMENT}:
        given = ", ".join(map(repr, args)) or "nothing"
        raise ValueError(
            f"{form.wire} is raw: it takes {RAW_ARGUMENT} alone; got {given}"
        )
    [arg] = form.args
    text = args[RAW_ARGUMENT]
    if not isinstance(text, str):
        raise TypeError(f"{arg.name} is {arg.type}, not {text!r}")
    if not _PRINTABLE.fullmatch(text):
        raise CommandRefused(
            "use printable ASCII only: no CR, LF or other control characters"
        )
    if not text.strip(" "):
        raise CommandRefused(f"{arg.name}: the text is empty")
    quoted = False  # a doubled quote closes and reopens, which is the same
    for char in text:
        if char == '"':
            quoted = not quoted
        elif char == "?" and not quoted:
            raise CommandRefused(
                f"{arg.name}: a learn string can't hold a query (a '?' outside"
                " quotes): nothing would read its reply"
            )
    if quoted:
        raise CommandRefused(f"{arg.name}: the text ends inside a quoted string")
    if arg.max_len is not None and len(text) > arg.max_len:
        raise CommandRefused(
            f"{arg.name}: {len(text)} characters; at most {arg.max_len}"
        )
    return text


def refusal(parsed: ParsedCommand, live: dict[str, bool | None]) -> str | None:
    """Why the instrument's live state refuses this command now, or None.

    Only False lets a command through. A predicate missing from ``live``, or None,
    couldn't be established, so it refuses; any other non-bool is a TypeError.
    """
    for predicate, reason in parsed.form.refuse_when.items():
        value = live.get(predicate)
        if value is None:
            return f"state unknown: {predicate}"
        if not isinstance(value, bool):
            raise TypeError(f"{predicate} must be True, False or None, not {value!r}")
        if value:
            return reason
    return None


def _split(text: str, separator: str) -> list[str]:
    """Split on ``separator`` outside "…" and '…' strings."""
    pieces = []
    start = 0
    quote = None
    for i, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None  # a doubled quote closes and reopens, which is the same
        elif char in "\"'":
            quote = char
        elif char == separator:
            pieces.append(text[start:i])
            start = i + 1
    pieces.append(text[start:])
    return pieces


def _refused_reason(entry: Entry, kind: Kind) -> str | None:
    form = getattr(entry, kind)
    if entry.refused is not None:
        return entry.refused
    if form is None:
        return f"{entry.pattern} has no {kind} form"
    return form.refused


def _split_glued(catalog: Catalog, body: str) -> tuple[str, str, str] | None:
    """A command and the value glued to it, if the catalog has such a set: what stands
    behind the last colon or comma, or all that stands behind the first comma."""
    for parts in (body.rpartition(":"), body.partition(","), body.rpartition(",")):
        for entry in catalog.entries if parts[1] else ():
            if (
                entry.set is not None
                and entry.set.glued == parts[1]
                and match_header(entry.pattern, parts[0]) is not None
            ):
                return parts
    return None


def _index_spelling(header: str) -> re.Pattern[str]:
    """For page references only. Index headings can include alternatives and
    optional digits outside the catalog grammar. Lower-case suffixes are optional
    as a whole, as in POSition."""
    notation = {
        "<x>": r"[0-9]+",
        "<function>": r"[A-Z][A-Z0-9_]*",
        "[": "(?:",
        "]": ")?",
        "{": "(?:",
        "}": ")",
        "(": "(?:",
        ")": ")",
        "|": "|",
    }
    parts = []
    heading = header.removesuffix("?")
    for token in re.findall(r"<x>|<function>|[a-z]+|.", heading):
        if token.isalpha() and token.islower():
            parts.append(f"(?:{token})?")
        else:
            parts.append(notation.get(token, re.escape(token)))
    # Also recognize a heading pasted verbatim from command_search.
    return re.compile(
        re.escape(heading) + "|" + "".join(parts), re.ASCII | re.IGNORECASE
    )


def _index_pages() -> dict[str, list[tuple[re.Pattern[str], str]]]:
    """Read the release's indexes once, keeping disk reads out of tool calls.
    A missing or unreadable index can only cost the refusal its page."""
    pages = {}
    for path in (Path(__file__).resolve().parents[3] / "catalogs").glob("*.index.json"):
        try:
            pages[path.name.removesuffix(".index.json")] = [
                (_index_spelling(e.header), e.page) for e in load_index(path)
            ]
        except ConfigError, re.PatternError:
            continue
    return pages


_INDEX_PAGES = _index_pages()


def _closest(catalog: Catalog, header: str) -> list[str]:
    """The patterns most like ``header``, compared with each one's short and long forms."""
    typed = header.upper()[:_LIKENESS_CHARS]

    def likeness(entry: Entry) -> float:
        nodes = pattern_nodes(entry.pattern)
        short = ":".join(node.short for node in nodes if not node.optional)
        long = ":".join(node.long for node in nodes)
        return max(
            difflib.SequenceMatcher(None, typed, form).ratio() for form in (short, long)
        )

    ranked = sorted(
        catalog.entries, key=likeness, reverse=True
    )  # ties keep catalog order
    return list(dict.fromkeys(entry.pattern for entry in ranked))[:_SUGGESTIONS]


def _arguments(typed: str, form: Form, text: str) -> dict[str, Any]:
    pieces = [piece.strip(" ") for piece in _split(text, ",")] if text else []
    required = sum(not arg.optional for arg in form.args)
    if not required <= len(pieces) <= len(form.args):
        expected = (
            f"{required} to {len(form.args)}" if form.args[required:] else str(required)
        )
        noun = "argument" if expected == "1" else "arguments"
        raise CommandRefused(
            f"{_shown(typed)} takes {expected} {noun}, not {len(pieces)}"
        )
    return {arg.name: _value(arg, piece) for arg, piece in zip(form.args, pieces)}


def _value(arg: Argument, text: str) -> Any:
    """The value of one argument as written; CommandRefused if it isn't one."""
    match arg.type:
        case ArgType.NUMBER if _is_nr3(arg):
            unit = f" in {arg.unit}" if arg.unit else ""
            if arg.suffix is not None:
                if not text.upper().endswith(arg.suffix):
                    raise CommandRefused(f"{arg.name}: write {arg.suffix} behind it")
                text = text[: -len(arg.suffix)]
            if not _NR3.fullmatch(text):
                raise CommandRefused(
                    f"{arg.name}: {_shown(text)!r} isn't a number{unit}: write digits,"
                    " with an exponent if you like (4E-9); no MAX, MIN, DEF, UP, DOWN or"
                    " suffixes"
                )
            value = quantize_nr3(float(text))
            if not math.isfinite(value):
                raise CommandRefused(f"{arg.name}: {_shown(text)} is too large")
            _check_range(arg, value)
            return value
        case ArgType.NUMBER if text.upper() in arg.words:
            return text.upper()
        case ArgType.NUMBER:
            unit = f" in {arg.unit}" if arg.unit else ""
            if not _NUMBER.fullmatch(text):
                raise CommandRefused(
                    f"{arg.name}: {_shown(text)!r} isn't a plain decimal number{unit}: no MAX, MIN,"
                    " DEF, UP, DOWN, suffixes or exponents"
                )
            value = quantize(float(text), arg.places)
            if not math.isfinite(value):
                raise CommandRefused(f"{arg.name}: {_shown(text)} is too large")
            _check_range(arg, value)
            return value
        case ArgType.INT:
            if not _INT.fullmatch(text):
                raise CommandRefused(
                    f"{arg.name}: {_shown(text)!r} isn't a whole number"
                )
            value = _int(text)
            _check_range(arg, value)
            return value
        case ArgType.BOOL:
            if text.upper() not in _BOOLS:
                raise CommandRefused(
                    f"{arg.name}: {_shown(text)!r} isn't ON, OFF, 1 or 0"
                )
            return _BOOLS[text.upper()]
        case ArgType.ENUM | ArgType.CHANNEL:
            for value in arg.values or []:
                if text.upper() in (short_form(value), value.upper()):
                    return value.upper()
            raise CommandRefused(
                f"{arg.name}: {_shown(text)!r} isn't one of {', '.join(arg.values or [])}"
            )
        case ArgType.STRING:
            m = _STRING.fullmatch(text)
            if m is None:
                raise CommandRefused(
                    f"{arg.name}: give one string in \"…\" or '…' (a ' inside '…' is"
                    " doubled), and nothing after it"
                )
            value = (
                m[1].replace('""', '"') if m[1] is not None else m[2].replace("''", "'")
            )
            for char in _NOT_IN_STRINGS:
                if char in value:
                    raise CommandRefused(
                        f"{arg.name}: a string can't hold {char!r}: no bench test has"
                        " shown that the instrument keeps it inside the string rather"
                        " than ending the string or the command there"
                    )
            if arg.max_len is not None and len(value) > arg.max_len:
                raise CommandRefused(
                    f"{arg.name}: {len(value)} characters; at most {arg.max_len}"
                )
            return value


def _check_range(arg: Argument, value: float) -> None:
    unit = f" {arg.unit}" if arg.unit else ""
    plain = partial(_decimal, places=arg.places)
    shown, limit = (render_nr3, _nr3_limit) if _is_nr3(arg) else (plain, plain)
    if arg.min is not None and value < arg.min:
        raise CommandRefused(
            f"{arg.name}: {shown(value)}{unit} is below the minimum, {limit(arg.min)}{unit}"
        )
    if arg.max is not None and value > arg.max:
        raise CommandRefused(
            f"{arg.name}: {shown(value)}{unit} is above the maximum, {limit(arg.max)}{unit}"
        )


def _int(digits: str) -> int:
    try:
        return int(digits)
    except ValueError:  # longer than int() converts
        raise CommandRefused(f"{_shown(digits)} has too many digits") from None


def _shown(text: str) -> str:
    """User text for a message: a long one is cut short."""
    return text if len(text) <= _SHOWN_CHARS else text[:_SHOWN_CHARS] + "…"


def _is_nr3(arg: Argument) -> bool:
    """Whether its numbers are NR3. Never a safety argument's, even one marked nr3
    after its catalog was checked: those stay plain decimals."""
    return arg.nr3 and not arg.safety


def _decimal(value: float, places: int | None = None) -> str:
    """Quantized, in fixed decimal, with trailing zeros trimmed."""
    return f"{quantize(value, places):.{places or 6}f}".rstrip("0").rstrip(".")


def render_nr3(value: float) -> str:
    """In NR3 with seven significant digits: ``4.000000E-09``. Never a negative zero."""
    return format(value + 0.0, ".6E")


def _nr3_limit(limit: float) -> str:
    """A limit in NR3, or in full if it has more digits than NR3 sends, so that a
    refused value never reads the same as its limit."""
    return render_nr3(limit) if quantize_nr3(limit) == limit else repr(limit + 0.0)


def _infix_text(form: Form, name: str, value: object) -> str:
    if type(value) is not int:
        raise TypeError(f"infix {name} needs an int, not {value!r}")
    if form.infix_ranges is None:
        raise CommandRefused(
            f"{form.wire}: <{name}>'s range is unknown; render forms of a loaded catalog"
        )
    low, high = form.infix_ranges[name]
    if not low <= value <= high:
        raise CommandRefused(f"{form.wire}: <{name}> is {value}; use {low} to {high}")
    return str(value)


def _render_value(arg: Argument, value: object) -> str:
    match arg.type:
        case ArgType.NUMBER if isinstance(value, str) and value in arg.words:
            text = value
        case ArgType.NUMBER if isinstance(value, int | float) and not isinstance(
            value, bool
        ):
            if _is_nr3(arg):
                text = render_nr3(_float(arg, value)) + (arg.suffix or "")
            else:
                text = _decimal(value, arg.places)
            if arg.decimals is not None:
                text = f"{quantize(value):.{arg.decimals}f}"
                if float(text) != quantize(value):
                    raise CommandRefused(
                        f"{arg.name}: {_decimal(value)} has over {arg.decimals} decimals"
                    )
        case ArgType.INT if type(value) is int:
            text = str(value)
        case ArgType.BOOL if isinstance(value, bool):
            text = "ON" if value else "OFF"
        case ArgType.ENUM | ArgType.CHANNEL if isinstance(value, str):
            text = _value(arg, value)  # its long form, upper case
        case ArgType.STRING if isinstance(value, str):
            text = '"' + value.replace('"', '""') + '"'
        case _:
            raise TypeError(f"{arg.name} is {arg.type}, not {value!r}")
    _value(arg, text)  # refuses what parse would refuse, limits included
    return text


def _float(arg: Argument, value: float) -> float:
    try:
        return float(value)
    except OverflowError:  # an int too large for a float
        raise CommandRefused(f"{arg.name}: the value is too large") from None
