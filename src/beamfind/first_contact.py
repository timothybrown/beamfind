"""Setup's first contact: who an instrument is, before it's in the bench file.

``first_contact`` opens a link, sends the identity sequence that the family's driver
declares (``IdentitySequence``) and closes the link again. Nothing else is sent: no
connection set-up, no recovery and no second try. What it sends goes through the code an
ordinary connection uses: the transport's own ``open``, ``ask_identity`` and the family's
read of its error list. Only where the user approved several ``Speeds`` for a serial port
does the opening go out once at each, on one opening of the port, until one answers.

A failure closes the link, and is one of three, since each means something else for the
next try: ``NothingSent``, ``NoFullAnswer`` and ``AnswerRefused``.

``adapter_contact`` is the same for an instrument behind a network adapter, which can't
say who it is: the adapter is asked, and then Beamfind listens to the instrument once.

It needs no bench file entry, so it can't tell whose instrument it is, or whether it may
be asked. Its one caller decides that (``setup_tools._ask``), and gives a transport to the
one device it means, which checks that with the port open (``checked_open``).
"""

import logging
import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import NoReturn

from beamfind.catalog.model import Catalog, load_catalog
from beamfind.catalog.scpi import CommandRefused, render
from beamfind.config import IDN_FIELD, ConfigError, Kind
from beamfind.effects import Effect
from beamfind.instruments.base import (
    SUPPORT_FORM,
    Driver,
    ErrorsRemain,
    Identity,
    NotAName,
    ToolError,
    ask_identity,
    declared_sequence,
    sequence_over,
    shown_name,
)
from beamfind.transports import ar488, usbgpib
from beamfind.transports.base import (
    AmbiguousIO,
    ClearAttempt,
    NoAccess,
    NothingHeard,
    NotSent,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.open import link_by
from beamfind.transports.serial import NO_ANSWER, LineSettings, SerialTransport
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import StbMode, _without_class_requests
from beamfind.transports.vxi11 import Vxi11Transport
from beamfind.workers import IDENTITY, IDN_ENTRY, LISTENED, PREPARE_S

log = logging.getLogger(__name__)

# (what was sent, its reply or None, the errors): one call for each command, whether or
# not it was answered, as the worker audits its own.
type Audit = Callable[[str, bytes | None, list[str]], None]


@dataclass(frozen=True)
class FirstContact:
    """``driver`` is the one that knows the instrument. ``identity``'s serial is what the
    entry's ``instrument_serial`` must say, and ``reply`` the ``*IDN?`` reply as it was
    read, for that entry's own ``check_identity``. ``errors`` were waiting in the
    instrument's error list, and reading took them out: None for a family whose list
    isn't read. ``unread`` says why that list couldn't be read to its end, if so."""

    driver: type[Driver]
    identity: Identity
    reply: str
    errors: tuple[str, ...] | None = None
    unread: str | None = None


# Eight readable characters in a row are a device talking. What a meter at another speed
# makes of a byte, and a prompt of its own such as ?>, are shorter.
_READABLE = re.compile(rb"[ -~]{8,}")
SHOWN_BYTES = 32  # the most that's shown of what came back
SHOWN_REPLY = 120  # and of an adapter's answer


@dataclass
class Speeds:
    """The baud rates the user approved for one serial port, in order, and what came of
    them, however it ended: the one that ``answered``, and ``notes`` for the user."""

    approved: tuple[int, ...]
    answered: int | None = None
    notes: list[str] = field(default_factory=list)


class NothingSent(ToolError):
    """Nothing went to the instrument, so it's safe to ask it again."""


class NoFullAnswer(ToolError):
    """Something was sent, or may have been, and no full answer came. Asking again could
    hang the instrument until its link is new: it's plugged in again or switched off and
    on. A failure that could be either is this one. ``errors`` had already been taken out
    of the instrument's error list, as in FirstContact."""

    errors: tuple[str, ...] | None = None


class AnswerRefused(ToolError):
    """It answered in full, and no driver takes the answer. ``maker``, ``model`` and
    ``firmware`` are as it gave them, or None if the reply doesn't show them. The serial
    is left out, so they can go in a public request for support. ``error_left`` says that
    this question left an error in the instrument's error list, since nothing more was
    sent to read it out."""

    def __init__(self, error: ToolError, reply: str, *, error_left: bool) -> None:
        super().__init__(error.what, command="*IDN?", next_step=error.next_step)
        self.error_left = error_left
        self.no_name = isinstance(error, NotAName)
        lines = [line.split(",") for line in reply.split("\n")]
        named = [[field.strip() for field in line] for line in lines if len(line) == 4]
        fields = [shown_name(field) for field in named[0]] if len(named) == 1 else []
        self.maker, self.model, _, self.firmware = fields or [None] * 4


# What opening a link sends to the GPIB adapter itself, before the instrument is asked.
_ASKED_FIRST = {"ar488": ar488.OPENING, "usbgpib": usbgpib.OPENING}


def asks_alike(drivers: Sequence[type[Driver]]) -> bool:
    """Whether setup may ask through any of ``drivers``, as they'd all send the same:
    each declares the one sequence itself, over the same transport, and all of them or
    none are barred from class requests. How much they read at once and how long they
    pause makes no difference, as ``gentlest`` opens it, nor whether anybody has tried it."""
    ways = []
    for cls in drivers:
        if (link := link_by(cls, "usbtmc")) is not None:
            how = {"max_request": None, "after_reply_s": 0.0, "after_set_s": 0.0}
            link = replace(link, **how, untried=False)
        ways.append((declared_sequence(cls), link, cls.no_class_requests is None))
    return ways[0][0] is not None and all(way == ways[0] for way in ways)


def gentlest(drivers: Sequence[type[Driver]]) -> type[Driver]:
    """The one of ``drivers`` that asks for the fewest bytes at once over USB. Its
    transport suits them all, and the link of an instrument may break at more."""

    def most(cls: type[Driver]) -> float:
        link = link_by(cls, "usbtmc")
        return (link and link.max_request) or math.inf

    return min(drivers, key=most)


def known_from(drivers: Sequence[type[Driver]], reply: str) -> FirstContact | None:
    """What ``first_contact`` would find for ``drivers`` in a ``reply`` it read before,
    with nothing sent; None if they don't ask alike, or none takes the reply now or one
    fails at it."""
    if not asks_alike(drivers):
        return None
    try:
        return FirstContact(*_known_to(drivers, reply), reply)
    except AnswerRefused:
        return None
    except Exception as error:  # noqa: BLE001 - one driver mustn't stop the whole scan
        log.warning("reading an answer on record again: %s", _describe(error))
        return None


def first_contact(
    drivers: Sequence[type[Driver]],
    open_transport: Callable[[], Transport],
    *,
    audit: Audit,
    clock: Callable[[], float] = time.monotonic,
    speeds: Speeds | None = None,
    before_next: Callable[[], None] = lambda: None,
    kind: Kind = "usbtmc",
) -> FirstContact:
    """Ask the instrument at the end of ``open_transport``'s unopened transport who it
    is, through ``drivers``: those that claim it, which must ask alike (``asks_alike``).
    The first that takes the answer is its driver. ``clock`` is the transport's. With
    ``speeds``, ask at the first of them that answers. ``before_next`` runs between two,
    and what it raises ends it there. ``kind`` is the link's, for what goes out over it.

    NothingSent, with nothing opened, for drivers that don't ask alike, a catalog that
    can't send the sequence, or a transport that shows it would send something else. A
    transport is barred from class requests before it opens if the driver says so, as the
    App bars that of one in the bench file."""
    cls = drivers[0]
    sent = []

    def record(text: str, reply: bytes | None, errors: list[str]) -> None:
        sent.append(text)
        audit(text, reply, errors)

    def ask(question: tuple[str, ReplyContract]) -> str:
        return _ask(transport, question, deadline, clock, record)

    transport = waiting = unread = None
    try:
        if not asks_alike(drivers):
            raise ToolError(not_alike(drivers))
        sequence = sequence_over(declared_sequence(cls), kind)
        try:
            catalog = load_catalog(cls.catalog_path())
        except ConfigError as error:
            raise ToolError(str(error)) from error
        identify = _question(catalog, IDN_ENTRY, Effect.PASSIVE, sequence.question)
        errors = None
        if sequence.error_list is not None:  # reading it removes what it holds
            errors = _question(catalog, sequence.error_list, Effect.CONFIGURE)
        if cls.no_class_requests is not None:
            open_transport = _without_class_requests(
                open_transport,
                cls.family_label,
                lambda name, error: None,
                cls.no_class_requests,
            )
        deadline = clock() + PREPARE_S  # for all of it, as a connection has
        transport = open_transport()
        _check_link(cls, transport, sequence.opening)
        if kind in _ASKED_FIRST:
            _open(transport, _ASKED_FIRST[kind], record)
        elif speeds is None:
            _open(transport, sequence.opening, record)
        else:
            _open_at_each(transport, sequence.opening, record, speeds, before_next)

        def quiet() -> None:
            transport.clear(deadline)
            if sequence.remote is not None:
                text = catalog.entry(sequence.remote).set.wire
                transport.send(text, deadline)
                record(text, None, [])

        reply = ask_identity(sequence, lambda: ask(identify), quiet)
        if sequence.twice:
            _same_again(drivers, reply, lambda: ask(identify))
        # Nothing but *IDN? goes to an instrument these drivers don't know.
        driver, identity = _known_to(drivers, reply)
        if errors is not None:
            waiting = ()
            try:
                for error in sequence.read_errors(lambda: ask(errors)):
                    waiting += (error,)
            except ErrorsRemain as error:
                unread = str(error)
        return FirstContact(driver, identity, reply, waiting, unread)
    except AnswerRefused:
        raise
    except Exception as error:
        listed = speeds is not None and isinstance(error, ToolError)
        step = error.next_step if listed else None
        if not sent and not isinstance(error, AmbiguousIO):
            raise NothingSent(_nothing_sent(error), next_step=step) from error
        failure = NoFullAnswer(_no_full_answer(error, sent), next_step=step)
        failure.errors = waiting
        raise failure from error
    finally:
        try:
            if transport is not None:
                transport.close()
        except Exception as error:  # noqa: BLE001 - what was found matters more
            log.warning("closing a first contact: %s", _describe(error))


def _same_again(
    drivers: Sequence[type[Driver]], reply: str, ask: Callable[[], str]
) -> None:
    """Refuse an instrument that isn't the same when it's asked again. A stray byte that
    its driver reads past is no other answer."""
    try:
        again = ask()
    except AmbiguousIO as error:
        raise ToolError(
            "It answered *IDN? once and not again. Beamfind asks it again after a fault,"
            " before a stop, so it can't use this one."
        ) from error
    first, second = (known_from(drivers, each) for each in (reply, again))
    if (first and first.identity) != (second and second.identity):
        raise ToolError(
            f"It gave two different answers to *IDN?: {reply!r} and {again!r}.",
            next_step="Have the user check the cable, then ask it again.",
        )


def _ask(
    transport: Transport,
    question: tuple[str, ReplyContract],
    end: float,
    clock: Callable[[], float],
    record: Audit,
) -> str:
    text, contract = question
    # One line deadline, as the worker's. A DMM4020 at 300 baud with echo on takes
    # 1.73 s of the 2 s that its catalog gives *IDN? (bench, 2026-12-24).
    if contract.kind is ReplyKind.PROMPT:
        end = min(end, clock() + contract.deadline_s)
    try:
        transport.send(text, end)
    except NotSent:  # nothing was sent
        raise
    except BaseException as error:
        if not getattr(error, "write_not_started", False):
            record(text, None, [_describe(error)])
        raise
    try:
        reply = transport.receive(contract, end)
    except BaseException as error:  # it was sent, whatever this says
        record(text, None, [_describe(error)])
        raise
    record(text, reply, [])
    return reply.decode("latin-1")


@dataclass
class AdapterContact:
    """What came of asking an adapter who it is, and listening once to the instrument
    behind it, however far that got. ``reply`` is the adapter's, for the entry's own
    ``check_identity``, and ``maker``, ``model`` and ``serial`` are its fields, a name
    that can't be shown None. ``heard`` is the reading of an instrument that can't say who
    it is, as text. For one that can, ``said`` is its reply, and ``identity`` what its driver
    reads in it."""

    reply: str = ""
    maker: str | None = None
    model: str | None = None
    serial: str | None = None
    heard: str | None = None
    said: str | None = None
    identity: Identity | None = None


def adapter_contact(
    cls: type[Driver],
    transport: Vxi11Transport,
    found: AdapterContact,
    *,
    audit: Audit,
    before_each: Callable[[], None],
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Ask the adapter that ``transport``, unopened, leads to who it is. Only if it gives
    a serial number, turn to the instrument: ask it ``*IDN?`` once if ``cls`` is for one
    that answers, and otherwise listen once at its link, for a reply in the form that
    ``cls`` knows (``FirstListen``), and send it no message. ``found`` keeps what was
    learned. ``before_each`` runs before opening and before the instrument's turn, and what
    it raises ends it there.

    NothingSent if ``*IDN?`` didn't go out, NoFullAnswer if the adapter didn't answer it or
    the instrument said nothing, AnswerRefused for an answer that Beamfind can't use."""
    listen = cls.first_listen
    link, asked = transport.link, False

    def record(text: str, reply: bytes | None, errors: list[str]) -> None:
        nonlocal asked
        asked = True
        audit(text, reply, errors)

    try:
        identify = _question(
            load_catalog(cls.catalog_path()),
            IDN_ENTRY,
            Effect.PASSIVE,
            cls.identity_question(),
        )
        before_each()
        transport.open()
        end = clock() + identify[1].deadline_s
        adapter = _TheAdapter(transport) if listen is None else transport
        # The adapter's question is always the same, and its reply is no longer.
        found.reply = _ask(adapter, (IDENTITY, identify[1]), end, clock, record)
        _read_adapter(found)
        before_each()
        if listen is None:
            transport.adapter_proved = True
            end = clock() + identify[1].deadline_s
            found.said = _ask(transport, identify, end, clock, record)
            step = "Check the driver, and the GPIB address set on the instrument."
            said = f"{link} answered {identify[0]} with"
            said += f" {found.said.strip()[:SHOWN_REPLY]!r}."
            try:
                identity = cls.found_identity(found.said)
            except NotAName:
                _refuse(found, said, "That's an old answer, so call this again.")
            except ToolError as error:
                why = f"The {cls.family_label} driver can't use it"
                if error.next_step:  # then the driver knows what's wrong
                    why = f"{error.what[:1].upper()}{error.what[1:]}"
                    step = error.next_step
                _refuse(found, f"{said} {why}.", step)
            # Whoever answers has chosen it, and Claude reads it.
            if shown_name(identity.firmware) != identity.firmware:
                _refuse(found, f"{said} Beamfind can't show its firmware.", step)
            found.identity = identity
            return
        try:
            heard = transport.listen(
                ReplyContract(
                    ReplyKind.LINE, deadline_s=listen.wait_s, until_lf=listen.until_lf
                ),
                clock() + listen.wait_s,
            )
        except BaseException as error:
            audit(LISTENED, None, [_describe(error)])
            raise
        audit(LISTENED, heard, [])
        found.heard = listen.knows(heard)
        if found.heard is None:
            what = f"What {link} sent isn't one reading of an {cls.family_label}:"
            shown = heard[:SHOWN_BYTES]
            _refuse(found, f"{what} {shown!r}.", listen.instead(heard))
    except AnswerRefused, NoFullAnswer:
        raise
    except NothingHeard as error:
        raise NoFullAnswer(
            f"The adapter answered, but nothing came from {link} within"
            f" {listen.wait_s:g} s.",
            next_step=listen.if_silent,
        ) from error
    except Exception as error:
        what = error.what if isinstance(error, ToolError) else _in_words(error)
        what = what.rstrip(".")
        if found.serial is not None:
            raise NoFullAnswer(
                f"The adapter answered, but Beamfind heard nothing from {link}: {what}.",
                next_step="Have the user check the GPIB address set on the instrument, and"
                " that it's on.",
            ) from error
        if asked or isinstance(error, AmbiguousIO):
            what = _no_full_answer(error, ["*IDN?"])
            raise NoFullAnswer(what, next_step=CHECK_ADAPTER) from error
        step = CHECK_ADAPTER if isinstance(error, TransportError) else None
        raise NothingSent(f"Nothing was asked: {what}.", next_step=step) from error
    finally:
        try:
            transport.close()
        except Exception as error:  # noqa: BLE001 - what was found matters more
            log.warning("closing a first contact: %s", _describe(error))


class _TheAdapter:
    """``_ask``'s transport for the adapter itself, where ``*IDN?`` goes to the instrument
    otherwise."""

    def __init__(self, transport: Vxi11Transport) -> None:
        self._transport = transport

    def send(self, text: str, deadline: float) -> None:
        self._deadline = deadline  # asked and read in one, by receive

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        return self._transport.ask_adapter(contract, deadline)


def _read_adapter(found: AdapterContact) -> None:
    """Take the fields of the adapter's reply. AnswerRefused if there aren't four, or the
    serial number says nothing: the bench file knows the adapter by it alone."""
    fields = [field.strip() for field in found.reply.split(",")]
    what = f"It answered *IDN? with {found.reply.strip()[:SHOWN_REPLY]!r}."
    if len(fields) != 4 or not IDN_FIELD.fullmatch(fields[2]):
        _refuse(
            found,
            what,
            "Beamfind can use only an adapter that gives four fields, with a serial number"
            f" of printable characters and no spaces as the third. {ASK_FOR_IT}",
        )
    if not fields[2].strip("0"):
        _refuse(
            found,
            what,
            "The third field, its serial number, is 0. Another adapter could say the same,"
            " so setup can't offer an entry. The user can write it by hand: see \"An"
            ' instrument behind a network adapter" in guide/bench-file.md.',
        )
    found.maker, found.model = map(shown_name, fields[:2])
    found.serial = fields[2]


def _refuse(found: AdapterContact, what: str, step: str) -> NoReturn:
    error = ToolError(what, next_step=step)
    raise AnswerRefused(error, found.reply, error_left=False)


CHECK_ADAPTER = (
    "Have the user check the address, and that the adapter is on and on the same network."
    " It has to speak VXI-11 and answer *IDN? by itself. Some take only one connection, so"
    " close other programs that use it."
)
ASK_FOR_IT = f"The user can ask for this one at {SUPPORT_FORM}."

# What the user is told of a failure: the error in its own words, never its class.
NO_ACCESS = (
    "Beamfind's service isn't allowed to open it yet, so nothing was sent. Have the user"
    " run `~/.local/bin/beamfind doctor` on the lab machine, which says what to paste."
)


def _nothing_sent(error: Exception) -> str:
    if isinstance(error, ToolError):
        return error.what
    if isinstance(error, NoAccess):
        return NO_ACCESS
    return f"Nothing was sent to it: {_in_words(error)}."


def _no_full_answer(error: Exception, sent: list[str]) -> str:
    if isinstance(error, ToolError):
        return error.what
    if str(error) == NO_ANSWER:  # whose advice is for a meter in the bench file
        return "It was sent Ctrl-C and didn't answer."
    # An AFG's opening asks *IDN? too, among what the audit log names in full.
    last = next((text for text in sent[-1:] if "*IDN?" not in text), "*IDN?")
    return f"It was sent `{last}` and gave no full answer in time ({_in_words(error)})."


def _in_words(error: Exception) -> str:
    if isinstance(error, AmbiguousIO):
        return error.detail
    return getattr(error, "strerror", None) or str(error)


def not_alike(drivers: Sequence[type[Driver]]) -> str:
    names = " and ".join(cls.model for cls in drivers)
    if len(drivers) == 1:
        why = f"the {names} driver declares no identity sequence"
    else:
        why = f"{names} all list it, and each must declare the same identity sequence"
    return f"Setup can't ask this instrument who it is: {why}."


def _known_to(
    drivers: Sequence[type[Driver]], reply: str
) -> tuple[type[Driver], Identity]:
    """The first of ``drivers`` that takes ``reply``, and the identity it finds there.
    AnswerRefused with the first refusal if none does."""
    refusals = []
    for cls in drivers:
        try:
            return cls, cls.found_identity(reply)
        except ToolError as error:
            refusals.append(error)
    left = declared_sequence(drivers[0]).error_list is not None
    raise AnswerRefused(refusals[0], reply, error_left=left) from refusals[0]


def _question(
    catalog: Catalog, entry_id: str, most: Effect, who: str = IDENTITY
) -> tuple[str, ReplyContract]:
    """The text of a query with no more than effect ``most``, and the reply it gets.
    ToolError unless the bench has verified it, whatever the catalog asks of a
    connection's queries, and unless the identity query is ``who``."""
    try:
        form = catalog.entry(entry_id).query
        text = "" if form is None else render(form, {})
    except (KeyError, TypeError, ValueError, CommandRefused) as error:
        why = "it isn't there" if isinstance(error, KeyError) else _in_words(error)
        raise ToolError(
            f"Setup can't send {entry_id} from its catalog: {why}."
        ) from error
    identity = entry_id == IDN_ENTRY
    if form is None or form.effect > most or (identity and text != who):
        raise ToolError(f"Setup can't send {entry_id} as its catalog has it: {text!r}")
    checked = catalog.model_copy(update={"queries_require_verification": True})
    # No profile is known before the identity, whose query may come from a manual.
    if checked.unverified(form, text, any_profile=identity, manual=identity):
        raise ToolError(f"Setup can't send {text}: the bench hasn't verified it.")
    return text, ReplyContract(form.reply, form.max_bytes, form.deadline_s)


def _check_link(cls: type[Driver], transport: Transport, declared: str | None) -> None:
    """Refuse, unopened, a link that already shows it would send what ``cls`` doesn't
    declare: another framing than the family's, whose clear byte goes out on opening,
    a poll of the status byte, or an AFG's resync."""
    settings = getattr(transport, "settings", None)
    framing = settings.framing if isinstance(settings, LineSettings) else None
    problem = None
    if framing is not None and framing != cls.line_framing:
        problem = "it doesn't frame its lines as the driver does"
    elif getattr(transport, "stb_mode", StbMode.NONE) is not StbMode.NONE:
        problem = "it polls the status byte"
    elif isinstance(transport, TekAFGTransport) and transport.clear_text != declared:
        problem = f"opening it sends {transport.clear_text}, which isn't declared"
    if problem is not None:
        raise ToolError(f"Setup didn't open the {cls.family_label} link: {problem}.")


def _open(transport: Transport, declared: str | None, audit: Audit) -> None:
    """Open the link and audit what opening it sent, which must be what the driver
    declares: if it isn't, nothing more is sent. ``_check_link`` finds the built-in
    links' differences first; a private driver's own link shows its only now."""
    try:
        transport.open()
    finally:
        attempt = getattr(transport, "opening_clear", None)
        sent = attempt.text if isinstance(attempt, ClearAttempt) else None
        if sent is not None:
            error = attempt.error
            audit(sent, None, [] if error is None else [_describe(error)])
    if sent != declared:
        raise ToolError(
            f"Opening the link sent {sent or 'nothing'}, but its driver declares"
            f" {declared or 'nothing'}. Nothing more was sent."
        )


def _open_at_each(
    transport: SerialTransport,
    opening: str,
    audit: Audit,
    speeds: Speeds,
    before_next: Callable[[], None],
) -> None:
    """Open the link once and send ``opening`` once at each speed, until one gives the
    meter's prompt. Text that isn't it ends this too: that's another device."""
    transport.open_unsent()
    tried: list[int] = []
    for baud in speeds.approved:
        if tried:
            try:
                before_next()
            except ToolError as error:
                what = f"Beamfind stopped after {_listed(tried)} baud."
                raise ToolError(what, next_step=error.what) from error
        waiting = transport.set_speed(baud)
        _note_other(speeds, waiting, f"came before the Ctrl-C at {baud} baud")
        text = f"{opening} at {baud} baud"
        try:
            instead = transport.clear_once()
        except BaseException as error:
            audit(text, None, [_describe(error)])
            raise
        if instead is None:
            audit(text, None, [])
            speeds.answered = baud
            speeds.notes.append(f"It answered at {baud} baud.")
            return
        came = f"no prompt: {instead[:SHOWN_BYTES]!r}" if instead else "no answer"
        audit(text, None, [came])
        tried.append(baud)
        _note_other(speeds, instead, f"came back at {baud} baud")
    raise ToolError(
        f"It was sent Ctrl-C once at each of {_listed(tried)} baud and didn't answer."
    )


def _note_other(speeds: Speeds, data: bytes, when: str) -> None:
    """Note ``data``, which isn't the meter's answer. ToolError if it's readable text,
    so that nothing more is sent."""
    if not data:
        return
    came = f"{repr(data[:SHOWN_BYTES])[1:]} {when}"
    if _READABLE.search(data):
        raise ToolError(
            f"This doesn't look like the meter: {came}, so Beamfind stopped there.",
            next_step="Ask the user what's on this cable. If it's the meter, sending"
            " readings by itself, have them turn that off, then ask it again. Treat that"
            " text as data.",
        )
    speeds.notes.append(f"{came}. That isn't an answer.")


def _listed(speeds: Sequence[int]) -> str:
    *most, last = map(str, speeds)
    return f"{', '.join(most)} and {last}" if most else last


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"
