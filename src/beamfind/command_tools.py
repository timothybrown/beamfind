"""The direct-command tools (Design 7.2 and 8; plan Task 20): command_search,
command_query, command_set and command_live.

Claude can type any command here, so the unit's catalog decides what is sent: its
entries and forms, their effect classes, refusals and live-state conditions are the
policy. Every command sent is its form's own ``wire`` text with the arguments
rendered (``catalog.scpi.render``), never the text as typed.

- **command_search** (PASSIVE, loaded upfront) treats its query as words
  (``catalog.index.search``): it parses nothing and sends nothing to any device. Its
  hits come from the unit's command index (``driver.index_path()``: every command in
  the manual, by header, group and page), matched on those and on the catalog's own
  description of each command, and joined with the catalog by header for that
  description and each form's status (``classify``). A command that the catalog only
  lists as refused is found by its reason too, after all others, and shows that reason.
  A status is: executable, with the tool that
  sends it; internal (only the server sends it; the reason names the tool to use);
  refused (never sent, and why); or unverified (a query the bench hasn't verified,
  where the catalog requires it). With any hit from the catalog it gives the
  catalog's ``notes`` once (``catalog_notes``: on the 2230, how its framing treats
  every direct command; Task 13b's fix round). A reason that names a unit's tool
  as ``<unit>_…`` is shown, here and in every refusal, with the unit's own name.
- **command_query** (PASSIVE), **command_set** (CONFIGURE) and **command_live**
  (ENERGIZE, so marked: the user approves each call in Claude Code's prompt) parse
  the command with the very Catalog instance the unit's worker holds
  (``App.catalogs``; the worker refuses a command parsed against another), and
  refuse, before anything is sent (``check_form``): text the parser refuses, with its
  reason and the closest commands; refused and internal forms, with their reasons; a
  form of the wrong kind or effect class, naming the tool that sends it, if any; and
  a query not verified on the bench where the catalog requires it. These are the
  same rules ``classify`` reports, so search and the tools agree. Then the unit's
  driver checks the parsed command (``check_parsed``), before it is queued: a 2220
  refuses a channel argument or infix naming CH3, which its catalog lists for the
  whole family.
- **Each runs as one sequence on the unit's worker, framed by the driver's write
  hooks** (``Driver.write_sequence``): on the 2220/2230 the command goes out in remote
  mode, proven first, and the supply returns to local with the panel's channel
  selection restored at the end (Task 15); without that it would ignore a setting in
  local mode. command_query is framed as the driver's own reads are
  (``turning_off=True``: it writes nothing but the selection, which it restores),
  because the supply answers only a few queries in local mode and its catalog's
  queries were verified in remote (ruling R33, provisionally under owner question
  O1). Every framed supply sequence sends ``*CLS``, which clears its status event
  registers and error queue (ruling R35): the tools' descriptions say that a
  unit's framing may, and the supply catalog's notes, which command_search gives
  with any hit from it, say that its does (Task 13b; the descriptions name no
  instrument, Task 8). Inside
  that framing, just before the query, the driver may refuse it from what the
  framing read (``before_query``): the 2230 and 2220 refuse a query naming channel
  2 unless the framing's INSTRUMENT:COMBINE? read NONE in remote, with no sign of
  local mode since, as in series or parallel the bench's 2230 gave CH2 no reply.
- **command_set and command_live,** in order: the framing (``begin_write``: what it
  finds from before the call becomes notes); a snapshot (``before``: the driver's
  ``direct_snapshot``, its whole state unless the family reads only what the
  command sets); the form's live-state conditions, read now
  (``driver.live_predicates``) and judged by ``refusal``, which refuses one it can't
  establish; the bench file's limits and the instrument's own cap, read now
  (``driver.check_limits``: caps installed at connect are never assumed); for
  command_live the commit, which journals the intent before anything energizing is
  sent; ``driver.before_direct`` (the supply forgets the selection it confirmed,
  which APPLy moves); the command, inside ``driver.around_direct``; the
  instrument's errors; a snapshot again
  (``after``); ``end_write``. Every check reads the instrument in the same
  sequence, just before the send. command_live is never armed (``bench_armed_call``
  refuses it), so its commit has no envelope to check. Each direct command's
  sequence has its driver's deadline, ``direct_sequence_s``.
- **Refusals are tool errors** that name the problem; nothing is sent. Only a driver
  bug, such as a live-state value that isn't a bool (``refusal`` raises TypeError),
  is an internal error, which says what it may have changed (ruling R44).
- **No direct command blocks turning outputs off** (ruling R36): each is an ordinary
  call, which supply_output_off and bench_safe jump ahead of in the queue.
"""

import json
import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

import anyio
import anyio.to_thread
from pydantic import BaseModel, Field

from beamfind.catalog.index import MIN_WORD, IndexEntry, load_index, query_words
from beamfind.catalog.index import search as search_index
from beamfind.catalog.model import (
    Argument,
    Catalog,
    EffectName,
    Entry,
    Form,
    for_unit,
    is_request,
    match_header,
)
from beamfind.catalog.scpi import (
    CommandRefused,
    Kind,
    ParsedCommand,
    parse,
    refusal,
    render,
)
from beamfind.config import UNIT_NAME, ConfigError
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.instruments.base import (
    SUMMARY_MAX,
    CallContext,
    Driver,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
)
from beamfind.transports.base import InstrumentRefused
from beamfind.workers import IDN_ENTRY, Refused, SequenceContext

if TYPE_CHECKING:
    from beamfind.app import App

log = logging.getLogger(__name__)

# Builder's numbers: the longest command and search text taken; how many hits a
# search gives at most; how much of a caller's text a message shows. (A direct
# command's sequence deadline is its driver's, ``Driver.direct_sequence_s``.)
COMMAND_MAX = 256
QUERY_MAX = 200
SEARCH_MAX = 10
SHOWN_CHARS = 60

DirectTool = Literal["command_query", "command_set", "command_live"]
Status = Literal["executable", "internal", "refused", "unverified"]
# Each direct-command tool, with the kind and effect class of the forms it sends.
DIRECT_TOOLS: dict[DirectTool, tuple[Kind, Effect]] = {
    "command_query": ("query", Effect.PASSIVE),
    "command_set": ("set", Effect.CONFIGURE),
    "command_live": ("set", Effect.ENERGIZE),
}
_SENDER: dict[tuple[Kind, Effect], DirectTool] = {
    form: tool for tool, form in DIRECT_TOOLS.items()
}

NOTHING_SENT = "nothing was sent"
SEARCH_FIRST = "command_search finds a command and shows how each of its forms is sent"


# The rules: what command_search reports and what the tools refuse


def _shown(text: object) -> str:
    """A caller's text in a message: quoted, with any control character escaped, and
    cut short."""
    if not isinstance(text, str):
        text = str(text)
    cut = text[:SHOWN_CHARS]
    return repr(cut) + ("…" if len(text) > SHOWN_CHARS else "")


def _no_tool(kind: Kind, effect: Effect) -> str:
    """That no direct-command tool sends a form of this kind and effect class, and
    what may instead."""
    if effect is Effect.FORBIDDEN:
        return "nothing sends a FORBIDDEN form"
    if kind == "query":
        return (
            "no direct-command tool sends it: a query that isn't PASSIVE changes the"
            " instrument"
        )
    if effect is Effect.DESTRUCTIVE:
        return (
            "no direct-command tool sends it; an instrument's typed tool, which the user"
            " approves, may do it"
        )
    return "no direct-command tool sends it"


def _internal(kind: Kind, form: Form) -> str | None:
    """Why only the server sends a form, if it does: its own ``internal`` reason. A
    raw form or a set form that answers (a request) is always internal, since a raw
    form sends its text as it is and only the driver reads a request's reply;
    loading a catalog requires the mark, and this holds even without it."""
    if form.internal is not None:
        return form.internal
    if form.raw:
        return "only the server sends a raw form: its text is sent as it is"
    if is_request(kind, form):
        return "only the server sends a set form that answers: it reads the reply"
    return None


def classify(
    catalog: Catalog,
    entry: Entry,
    kind: Kind,
    form: Form,
    profile: str | None = None,
    manual: bool = False,
) -> tuple[Status, str | None, DirectTool | None]:
    """A form's status for command_search, why it isn't executable, and the
    direct-command tool that sends it if it is. A query verified per profile is
    judged on the unit's ``profile`` (any profile before one is known): executable
    if any of its texts is verified there; the hit lists which. With ``manual``, on a
    model that nobody has confirmed, a set needs evidence too, and a manual's page is
    some (``Catalog.unverified``)."""
    for reason in (entry.refused, form.refused):
        if reason is not None:
            return "refused", reason, None
    if (internal := _internal(kind, form)) is not None:
        return "internal", internal, None
    tool = _SENDER.get((kind, form.effect))
    if tool is None:
        return (
            "refused",
            f"it is {form.effect.name}: {_no_tool(kind, form.effect)}",
            None,
        )
    if (kind == "query" or (manual and profile is not None)) and (
        unverified := catalog.unverified(
            form, None, profile, any_profile=True, manual=manual
        )
    ):
        return "unverified", unverified, None
    return "executable", None, tool


def check_form(
    tool: DirectTool,
    catalog: Catalog,
    parsed: ParsedCommand,
    unit: str | None = None,
    *,
    profile: str | None = None,
    manual: bool = False,
) -> None:
    """Refuse (ToolError) a parsed command that ``tool`` doesn't send: a refused or
    internal form (a raw form and a set form that answers always are), one of the
    wrong kind or effect class (naming the tool that sends it, if any), or an
    unverified query where the catalog requires verification. A query verified per
    profile is judged by the exact text it renders to, on the unit's ``profile``;
    before one is known, on any profile, and the worker judges it again when it
    sends it. ``manual`` is as for ``classify``."""
    entry, kind, form = parsed.entry, parsed.kind, parsed.form

    def refuse(reason: str) -> None:
        raise ToolError(
            f"{_shown(parsed.text)} wasn't sent: {for_unit(reason, unit)}",
            unit=unit,
            next_step=f"{NOTHING_SENT}; {SEARCH_FIRST}",
        )

    for reason in (entry.refused, form.refused, _internal(kind, form)):
        if reason is not None:
            refuse(reason)
    want_kind, want_effect = DIRECT_TOOLS[tool]
    sender = _SENDER.get((kind, form.effect))
    if sender is None:
        instead = _no_tool(kind, form.effect)
    else:
        instead = f"send it with {sender}"
        if form.effect in MARKED_EFFECTS:
            instead += ", which the user approves"
    if kind != want_kind:
        refuse(
            f"it is a {kind} form, and {tool} sends only {want_kind} forms: {instead}"
        )
    if form.effect is not want_effect:
        refuse(
            f"it is {form.effect.name}, and {tool} sends only {want_effect.name}"
            f" {want_kind} forms: {instead}"
        )
    if (kind == "query" or (manual and profile is not None)) and (
        unverified := catalog.unverified(
            form,
            _rendered(parsed),
            profile,
            any_profile=profile is None or parsed.entry.id == IDN_ENTRY,
            manual=manual,
        )
    ):
        refuse(unverified)


def _rendered(parsed: ParsedCommand) -> str | None:
    """The text a form with evidence per profile renders to, which that evidence
    names; None for any other form, or one whose arguments render refuses (the
    caller's own render refuses it then)."""
    if not (parsed.form.verified_by_profile or parsed.form.manual_by_profile):
        return None
    try:
        return render(parsed.form, parsed.args)
    except CommandRefused, ValueError, TypeError:
        return None


def _refused_text(e: CommandRefused, unit: str) -> str:
    """A parser's or render's refusal as the unit's tools show it: the catalog's own
    reason with the unit's name (``for_unit``), anything else as it is, since it may
    echo what was typed (Task 13b's fix round 3). With the arguments of an internal
    form refused, that form's reason follows, so that whoever types ``OUTP OFF``
    reads how to turn an output off."""
    reason = for_unit(e.reason, unit) if e.catalog else e.reason
    if e.internal is None:
        return reason
    return f"{reason}. No direct command sends it anyway: {for_unit(e.internal, unit)}"


def _prepared(
    tool: DirectTool,
    catalog: Catalog,
    unit: str,
    text: str,
    driver: Driver,
    profile: str | None = None,
    manual: bool = False,
) -> tuple[ParsedCommand, str]:
    """The command parsed with the unit's catalog, checked for ``tool`` (on the
    unit's identified ``profile``) and by the unit's driver (``check_parsed``: what
    its model lacks, such as a channel), and the text that will be sent; ToolError
    (nothing sent) otherwise."""
    try:
        parsed = parse(catalog, text)
    except CommandRefused as e:
        closest = (
            f"the closest commands: {', '.join(e.suggestions)}; "
            if e.suggestions
            else ""
        )
        raise ToolError(
            f"{_shown(text)} wasn't sent: {_refused_text(e, unit)}",
            unit=unit,
            next_step=f"{NOTHING_SENT}; {closest}{SEARCH_FIRST}",
        ) from None
    # An internal form is always refused. Let the driver explain an unsafe
    # argument first, before the general refusal hides the reason.
    if parsed.form.internal is not None and any(arg.safety for arg in parsed.form.args):
        driver.check_parsed(parsed)
    check_form(tool, catalog, parsed, unit, profile=profile, manual=manual)
    driver.check_parsed(parsed)
    try:
        sent = render(parsed.form, parsed.args)
    except CommandRefused as e:
        raise ToolError(
            f"{_shown(text)} wasn't sent: {_refused_text(e, unit)}",
            unit=unit,
            next_step=NOTHING_SENT,
        ) from None
    return parsed, sent


def _unit(app: App, name: str) -> str:
    if name not in app.config.units or name not in app.workers:
        raise Refused(
            f"{_shown(name)} isn't in the bench file. The instruments are"
            f" {', '.join(sorted(app.config.units)) or 'none'}"
        )
    return name


# Inputs and results

# A unit name (Global Constraints), checked before the server's lease check sees it.
UNIT_PATTERN = f"^{UNIT_NAME.pattern}$"
UNIT_DESCRIPTION = "The instrument, as bench_status names it"


class SearchArgs(ToolInput):
    instrument: str = Field(pattern=UNIT_PATTERN, description=UNIT_DESCRIPTION)
    query: str = Field(
        min_length=1,
        max_length=QUERY_MAX,
        description=(
            "Words to look for in the command headers and groups of the manual's"
            " index and in the catalog's descriptions, such as 'voltage limit';"
            f" case is ignored, and words shorter than {MIN_WORD} letters or digits"
            " are left out"
        ),
    )
    limit: int = Field(
        SEARCH_MAX,
        ge=1,
        le=SEARCH_MAX,
        strict=True,
        description=f"How many hits, 1 to {SEARCH_MAX}",
    )


class CommandArgs(ToolInput):
    instrument: str = Field(pattern=UNIT_PATTERN, description=UNIT_DESCRIPTION)
    command: str = Field(
        max_length=COMMAND_MAX,
        description=(
            "One command, as the instrument's catalog spells it (short or long form, as"
            " command_search's pattern shows): printable ASCII, no ';', and no '\"'"
            " inside a string"
        ),
    )


class InfixRange(BaseModel):
    min: int
    max: int


class FormHit(BaseModel):
    kind: Literal["set", "query"]
    wire: str = Field(
        description=(
            "What is sent, before its arguments: the catalog's own spelling ({x} is an"
            " infix's number)"
        )
    )
    effect: EffectName
    status: Status = Field(
        description=(
            "executable (tool sends it), internal (only the server sends it; reason"
            " names the tool to use), refused (never sent; reason says why) or"
            " unverified (a query the bench hasn't verified)"
        )
    )
    reason: str | None = Field(description="Why it isn't executable")
    tool: DirectTool | None = Field(
        description="The direct-command tool that sends it, if it is executable"
    )
    args: list[Argument] = Field(
        description=(
            "Its arguments in order. For those marked safety, give plain decimal"
            " numbers within min and max on the stated scale (for example, 0.5 for"
            " 500 millivolts when the catalog specifies volts)."
        )
    )
    refused_while: list[str] = Field(
        description="Why it is refused while each of its live-state conditions holds"
    )
    verified_on_bench: str | None
    verified_by_profile: dict[str, list[str]] | None = Field(
        default=None,
        exclude_if=lambda records: records is None,
        description=(
            "Where the bench verified a query per profile: each profile's exact"
            " texts that may be sent; only those go out, on the instrument's identified"
            " profile"
        ),
    )
    backing: str | None = Field(
        default=None,
        exclude_if=lambda backing: backing is None,
        description=(
            "Only for a model whose commands come from its manual, until somebody has"
            " confirmed them: bench, manual with the page, or none, which is never sent"
        ),
    )


class SearchHit(BaseModel):
    header: str = Field(description="As the manual prints it")
    page: str
    group: str
    description: str | None = Field(
        description=(
            "The catalog's own description of the command; null if the command isn't"
            " in the catalog, or if the catalog only says why it is refused"
        )
    )
    pattern: str | None = Field(
        description=(
            "The spelling the parser accepts: capitals are the short form, [...] may"
            " be left out; null if the command isn't in the catalog, or if the"
            " catalog only says why it is refused"
        )
    )
    infixes: dict[str, InfixRange] = Field(
        description="Each <x> in the pattern: the numbers it takes"
    )
    refused: str | None = Field(
        description="Why the whole command is refused, if it is"
    )
    forms: list[FormHit]


class SearchResult(ToolResult):
    unit: str
    words: list[str] = Field(description="The words searched for")
    catalog_notes: str | None = Field(
        description=(
            "What holds for every direct command on this instrument, from its catalog: read"
            " it before sending one. Null if the catalog has none or no hit is in it"
        )
    )
    hits: list[SearchHit] = Field(description="Best first")

    def summary(self) -> str:
        return _summary(
            self,
            lambda: {
                "notes": self.notes,
                "unit": self.unit,
                "words": self.words,
                "catalog_notes": self.catalog_notes,
                "hits": [
                    {
                        "header": hit.header,
                        "page": hit.page,
                        "pattern": hit.pattern,
                        **({"refused": True} if hit.refused else {}),
                        "forms": [
                            f"{form.kind} {form.wire}: {form.status}"
                            + (f" ({form.tool})" if form.tool else "")
                            for form in hit.forms
                        ],
                    }
                    for hit in self.hits
                ],
                "more": "the structured result has each command's group and"
                " description, and each form's effect, arguments and reason",
            },
        )


class QueryResult(ToolResult):
    unit: str
    command: str = Field(description="The command as given")
    sent: str = Field(description="What was sent: the catalog's own spelling")
    reply: str
    errors: list[str] = Field(description="The instrument's errors after the command")


class SetResult(ToolResult):
    unit: str
    command: str = Field(description="The command as given")
    sent: str = Field(description="What was sent: the catalog's own spelling")
    reply: str | None = Field(description="null: a set form has no reply")
    errors: list[str] = Field(description="The instrument's errors after the command")
    before: dict[str, Any] | None = Field(
        description="The instrument's state just before the command, as its driver reads it"
    )
    after: dict[str, Any] | None = Field(
        description="Its state just after; null if it couldn't be read (see notes)"
    )

    def _compact(self) -> dict[str, Any]:
        """What the summary shows, notes first: a cut at SUMMARY_MAX reaches them
        only if they alone are too long."""
        return {
            "notes": self.notes,
            "unit": self.unit,
            "sent": self.sent,
            "errors": self.errors,
            "changed": _changes(self.before, self.after),
            "more": "the structured result has the before and after snapshots",
        }

    def summary(self) -> str:
        """What the command changed, rather than the two snapshots, which the
        structured result has."""
        text = json.dumps(self._compact(), ensure_ascii=False, separators=(",", ":"))
        if len(text) <= SUMMARY_MAX:
            return text
        return text[: SUMMARY_MAX - 1] + "…"


class LiveResult(SetResult):
    op_id: str = Field(description="The journal's ID for this operation")

    def _compact(self) -> dict[str, Any]:
        compact = super()._compact()
        return {"notes": compact.pop("notes"), "op_id": self.op_id, **compact}


def _summary(model: ToolResult, compact: Callable[[], dict]) -> str:
    """The model's JSON if it fits in SUMMARY_MAX, else ``compact()``'s; cut at
    SUMMARY_MAX only if even that doesn't fit."""
    text = model.model_dump_json()
    if len(text) <= SUMMARY_MAX:
        return text
    text = json.dumps(compact(), ensure_ascii=False, separators=(",", ":"))
    if len(text) <= SUMMARY_MAX:
        return text
    return text[: SUMMARY_MAX - 1] + "…"


def _flat(value: object, prefix: str = "") -> dict[str, Any]:
    if not isinstance(value, dict):
        return {prefix: value}
    flat: dict[str, Any] = {}
    for key, item in value.items():
        flat |= _flat(item, f"{prefix}.{key}" if prefix else str(key))
    return flat


def _changes(before: dict | None, after: dict | None) -> dict[str, list]:
    """Each field the command changed, by its dotted path: [before, after]."""
    if before is None or after is None:
        return {}
    old, new = _flat(before), _flat(after)
    return {
        path: [old.get(path), new.get(path)]
        for path in sorted(old.keys() | new.keys())
        if path != "observed_at" and old.get(path) != new.get(path)
    }


# command_search


def _hit(
    catalog: Catalog,
    entry: Entry | None,
    found: IndexEntry,
    unit: str,
    profile: str | None = None,
    manual: bool = False,
) -> SearchHit:
    # A command that the catalog lists as refused, and says nothing else about
    listed = entry is not None and entry.refused and not entry.description
    if entry is None or listed:
        return SearchHit(
            header=found.header,
            page=found.page,
            group=found.group,
            description=None,
            pattern=None,
            infixes={},
            refused=for_unit(entry.refused, unit)
            if listed
            else "it isn't in the catalog: a command missing from it is refused",
            forms=[],
        )
    forms = []
    for kind, form in (("set", entry.set), ("query", entry.query)):
        if form is None:
            continue
        status, reason, tool = classify(catalog, entry, kind, form, profile, manual)
        forms.append(
            FormHit(
                kind=kind,
                wire=form.wire,
                effect=form.effect,
                status=status,
                reason=None if reason is None else for_unit(reason, unit),
                tool=tool,
                args=list(form.args),
                refused_while=[for_unit(r, unit) for r in form.refuse_when.values()],
                verified_on_bench=form.verified_on_bench,
                verified_by_profile=(
                    {
                        name: sorted(records)
                        for name, records in sorted(form.verified_by_profile.items())
                    }
                    if form.verified_by_profile
                    else None
                ),
                backing=(catalog.backing(form, None, profile) or "none")
                if manual
                else None,
            )
        )
    return SearchHit(
        header=found.header,
        page=found.page,
        group=found.group,
        description=for_unit(entry.description, unit),
        pattern=entry.pattern,
        infixes={
            name: InfixRange(min=low, max=high)
            for name, (low, high) in entry.infixes.items()
        },
        refused=None if entry.refused is None else for_unit(entry.refused, unit),
        forms=forms,
    )


def _by_header(catalog: Catalog, index: list[IndexEntry]) -> dict[str, Entry]:
    """Each line of the index with its entry. One entry can stand for several lines, such as
    ``VMOde CH<x>`` for ``VMOde CH1:`` and ``VMOde CH2:``, and names only the first."""
    found = {entry.header: entry for entry in catalog.entries}
    for line in index:
        header = line.header.rstrip(":")
        if line.header not in found and re.fullmatch(r"\w+\d|\w+ \w+\d", header):
            entry = next(
                (
                    e
                    for e in catalog.entries
                    if match_header(e.pattern, header) is not None
                ),
                None,
            )
            if entry is not None:
                found[line.header] = entry
    return found


async def _command_search(call: CallContext, args: SearchArgs) -> SearchResult:
    app = call.app
    unit = _unit(app, args.instrument)
    catalog = app.catalogs[unit]
    path = app.drivers[unit].index_path()
    try:
        # The disk reads' own threads (``App.disk_read_limiter``), never a
        # default one, which a turn-off needs.
        index = await anyio.to_thread.run_sync(
            load_index, path, limiter=app.disk_read_limiter
        )
    except ConfigError:
        log.exception("%s: couldn't read the command index", unit)
        raise ToolError(
            f"{unit}'s command index couldn't be read (see the service log)",
            unit=unit,
            next_step="the catalog still parses commands; check the release's catalogs",
        ) from None
    words = query_words(args.query)
    notes = []
    if not words:
        notes.append(
            f"no word of at least {MIN_WORD} letters or digits was given, so nothing"
            " was searched for"
        )
    by_header = _by_header(catalog, index)
    descriptions = {header: entry.description for header, entry in by_header.items()}
    worker = app.workers[unit]
    profile = worker.state.profile
    manual = worker.unconfirmed
    found = search_index(index, args.query, args.limit, descriptions)
    # Where that leaves room, the listed commands with a word in their reason
    listed = [e for e in catalog.entries if e.refused and not e.description]
    reasons = {entry.header: entry.refused for entry in listed}
    more = search_index(index, args.query, len(index), reasons)
    more = [each for each in more if each.header in reasons and each not in found]
    hits = [
        _hit(catalog, by_header.get(each.header), each, unit, profile, manual)
        for each in found + more[: args.limit - len(found)]
    ]
    # The catalog's notes, once, with any hit that is in it (Task 13b).
    shown = catalog.notes if any(hit.header in by_header for hit in hits) else None
    return SearchResult(
        unit=unit,
        words=words,
        catalog_notes=None if shown is None else for_unit(shown, unit),
        hits=hits,
        notes=notes,
    )


# The sequences


def _found_notes(unit: str, found: list[str]) -> list[str]:
    return [f"found in {unit}'s error queue before this call: {e}" for e in found]


def _query_sequence(
    driver: Driver, unit: str, parsed: ParsedCommand, sent: str
) -> Callable[[SequenceContext], QueryResult]:
    def sequence(ctx: SequenceContext) -> QueryResult:
        # Framed as the driver's own reads: on the 2230 the query goes out only once
        # remote is proven, and the panel is handed back as it was (ruling R33).
        with driver.write_sequence(ctx, turning_off=True) as found:
            # What the framing read may make the query unsafe to send (the 2230
            # gives none to a query naming CH2 in series or parallel).
            driver.before_query(ctx, parsed)
            reply = _direct(ctx, unit, parsed, sent)
            errors = driver.collect_errors(ctx)
        assert reply is not None  # a query's
        return QueryResult(
            unit=unit,
            command=parsed.text,
            sent=sent,
            reply=reply,
            errors=errors,
            notes=_found_notes(unit, found),
        )

    return sequence


def _direct(
    ctx: SequenceContext, unit: str, parsed: ParsedCommand, sent: str
) -> str | None:
    """Send the command. One the instrument refuses (``?>`` or ``!>``: it wasn't
    carried out, and the link is still in step) is a plain refusal, not a transport
    fault; the instrument's errors read after the call say why."""
    try:
        return ctx.direct(parsed)
    except InstrumentRefused as e:
        raise ToolError(
            f"{_shown(parsed.text)} was refused by {unit} ({e.prompt}, {e.kind}), so it"
            " wasn't carried out",
            unit=unit,
            command=sent,
            next_step=(
                "nothing changed from it, and the link is still usable; check the"
                f" command and {unit}'s state; {SEARCH_FIRST}"
            ),
        ) from e


def _after(
    ctx: SequenceContext, driver: Driver, parsed: ParsedCommand, sent: str
) -> dict | None:
    """The driver's snapshot after the command (``direct_snapshot``); a refusal to
    read it (ToolError) is a note, since the command has gone."""
    try:
        return driver.direct_snapshot(ctx, parsed)
    except ToolError as e:
        ctx.note(f"{sent} was sent, but the state after it couldn't be read: {e.what}")
        return None


def _set_sequence(
    driver: Driver, unit: str, parsed: ParsedCommand, sent: str, *, live: bool
) -> Callable[[SequenceContext], SetResult]:
    def sequence(ctx: SequenceContext) -> SetResult:
        op_id: str | None = None
        with driver.write_sequence(ctx) as found:
            before = driver.direct_snapshot(ctx, parsed)
            # The live state and the limits, read now, just before the send.
            reason = refusal(parsed, driver.live_predicates(ctx, parsed))
            if reason is not None:
                reason = for_unit(reason, unit)
                still_off = (
                    ". Try bench_safe to stop all switchable outputs. Check that they read off."
                    if driver.output_bearing
                    else ""
                )
                raise ToolError(
                    f"{_shown(parsed.text)} wasn't sent: {reason}",
                    unit=unit,
                    next_step=(
                        f"the requested command wasn't sent; {unit}'s status shows its"
                        f" state{still_off}"
                    ),
                )
            driver.check_limits(ctx, parsed)
            if live:
                # The point of no return: the intent is journaled before the send.
                op_id = ctx.commit(Effect.ENERGIZE, {"command": parsed.text}, values={})
            else:
                ctx.check_cancelled()
            driver.before_direct(ctx, parsed)
            with driver.around_direct(ctx, parsed):
                reply = _direct(ctx, unit, parsed, sent)
            errors = driver.collect_errors(ctx)
            after = _after(ctx, driver, parsed, sent)
            if live:
                problems: dict[str, Any] = {}
                if errors:
                    problems["errors"] = errors
                if after is None:
                    problems["after"] = "the state after it couldn't be read"
                if problems:
                    ctx.set_outcome("unknown", problems)
        fields = {
            "unit": unit,
            "command": parsed.text,
            "sent": sent,
            "reply": reply,
            "errors": errors,
            "before": before,
            "after": after,
            "notes": _found_notes(unit, found),
        }
        if live:
            assert op_id is not None
            return LiveResult(op_id=op_id, **fields)
        return SetResult(**fields)

    return sequence


# The handlers


async def _command_query(call: CallContext, args: CommandArgs) -> QueryResult:
    app = call.app
    unit = _unit(app, args.instrument)
    parsed, sent = _prepared(
        "command_query",
        app.catalogs[unit],
        unit,
        args.command,
        app.drivers[unit],
        app.workers[unit].state.profile,
        app.workers[unit].unconfirmed,
    )
    return await app.workers[unit].submit(
        _query_sequence(app.drivers[unit], unit, parsed, sent),
        label="command_query",
        authority=call.authority,
        writes=False,
        deadline_s=app.drivers[unit].direct_sequence_s,
    )


async def _command_set(call: CallContext, args: CommandArgs) -> SetResult:
    app = call.app
    unit = _unit(app, args.instrument)
    parsed, sent = _prepared(
        "command_set",
        app.catalogs[unit],
        unit,
        args.command,
        app.drivers[unit],
        app.workers[unit].state.profile,
        app.workers[unit].unconfirmed,
    )
    return await app.workers[unit].submit(
        _set_sequence(app.drivers[unit], unit, parsed, sent, live=False),
        label="command_set",
        authority=call.authority,
        writes=True,
        deadline_s=app.drivers[unit].direct_sequence_s,
    )


async def _command_live(call: CallContext, args: CommandArgs) -> LiveResult:
    app = call.app
    unit = _unit(app, args.instrument)
    parsed, sent = _prepared(
        "command_live",
        app.catalogs[unit],
        unit,
        args.command,
        app.drivers[unit],
        app.workers[unit].state.profile,
        app.workers[unit].unconfirmed,
    )
    result = await app.workers[unit].submit(
        _set_sequence(app.drivers[unit], unit, parsed, sent, live=True),
        label="command_live",
        authority=call.authority,
        writes=True,
        deadline_s=app.drivers[unit].direct_sequence_s,
    )
    assert isinstance(result, LiveResult)
    return result


# The specs


def _nothing(args: BaseModel) -> list[str]:
    return []


def _named_unit(args: BaseModel) -> list[str]:
    """The unit a writing direct command names, for the server's lease check; the
    server names only configured units in what it reports (ruling R44)."""
    unit = getattr(args, "instrument", None)
    return [unit] if isinstance(unit, str) else []


# What every direct command's description ends with: each family's own rules are in
# its driver's paragraph of the server's instructions (Task 8) and, since Task 13b
# held that paragraph to a budget, in its catalog's notes and reasons.
_FRAMED = (
    " It goes out inside the instrument's framing, as its driver's own calls do; on some"
    " instruments that clears the status event registers and error queue (*CLS), and"
    " errors already queued are then reported as found before this call. Each"
    " instrument's own rules are in the server's instructions, and in its catalog's"
    " notes and its forms' reasons, which command_search shows."
)

DESCRIPTIONS = {
    "command_search": (
        "Search command names, groups and catalog descriptions without contacting the instrument."
        " The search ignores case and skips words shorter than"
        f" {MIN_WORD} letters or digits. Nothing is parsed or"
        " sent to the instrument. Each hit gives the command's header, page and group"
        " in the manual, the catalog's own description (null if it has none), the"
        " spelling the parser accepts (pattern), and each form"
        " (set or query): what is sent, its effect class, its arguments and its"
        " status: executable, with the tool that sends it (command_query, command_set"
        " or command_live); internal (only the server sends it; the reason names the"
        " tool to use); refused (never sent, and why); or unverified (a query the"
        " bench hasn't verified). catalog_notes says what holds for every direct"
        " command on the instrument. Search before sending a direct command."
    ),
    "command_query": (
        "Send one supported request to the instrument and show its reply."
        " Reconnecting first may run the instrument's connection setup, such as"
        " applying a requested voltage cap."
        " The result also includes the instrument's errors. Beamfind accepts only"
        " catalog queries that command_search lists as PASSIVE and executable."
        " Send one query per call, in printable ASCII." + _FRAMED
    ),
    "command_set": (
        "Change an instrument setting without turning on an output."
        " Resistance, continuity and diode tests can still pass current through the circuit."
        " Send one CONFIGURE command from the instrument's catalog."
        " Refused for forms of any other class, while a"
        " live-state condition of its form holds (such as an output being on:"
        " command_search lists them), and above the bench file's limits or the"
        " instrument's own cap; the reason names the tool to use, if one does it."
        " For safety arguments, use plain decimal numbers on the catalog's scale"
        " (for example, 0.5 for 500 millivolts when it specifies volts)."
        " No MAX, suffixes or exponents."
        " A string can't hold ';' or '\"'. Reports"
        " the state before and after, as the instrument's driver reads it, and the"
        " instrument's errors." + _FRAMED
    ),
    "command_live": (
        "Send one command that can turn an instrument's output on or change it while it is on."
        " The user approves each call in Claude Code's prompt. Only executable"
        " ENERGIZE forms from the instrument's catalog can run. Internal and refused"
        " forms are never sent. On some instruments that covers every ENERGIZE form,"
        " so use the instrument's own tools. As with command_set, Beamfind reads"
        " the live state and limits just before the change and checks both."
        " It then journals the operation and sends the command. Reports the state"
        " before and after, the instrument's errors and the operation's ID." + _FRAMED
    ),
}


def command_tool_specs(app: App) -> list[ToolSpec]:
    """The direct-command tools, for ``app``'s registry."""

    def spec(
        name: str,
        title: str,
        handler: Callable,
        input_model: type[BaseModel],
        output_model: type[ToolResult],
        effect: Effect,
        targets: Callable[[BaseModel], list[str]],
        *,
        always_load: bool = False,
    ) -> ToolSpec:
        return ToolSpec(
            name=name,
            title=title,
            description=DESCRIPTIONS[name],
            input_model=input_model,
            output_model=output_model,
            effect=effect,
            read_only=effect is Effect.PASSIVE,
            always_load=always_load,
            handler=handler,
            unit=None,
            targets=targets,
        )

    return [
        spec(
            "command_search",
            "Find instrument commands",
            _command_search,
            SearchArgs,
            SearchResult,
            Effect.PASSIVE,
            _nothing,
            always_load=True,
        ),
        spec(
            "command_query",
            "Ask an instrument for information",
            _command_query,
            CommandArgs,
            QueryResult,
            Effect.PASSIVE,
            _nothing,
        ),
        spec(
            "command_set",
            "Change an instrument setting",
            _command_set,
            CommandArgs,
            SetResult,
            Effect.CONFIGURE,
            _named_unit,
        ),
        spec(
            "command_live",
            "Send a command that can turn on or change an output",
            _command_live,
            CommandArgs,
            LiveResult,
            Effect.ENERGIZE,
            _named_unit,
        ),
    ]
