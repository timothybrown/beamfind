"""Setup's first contact: who an instrument is, before it's in the bench file.

``first_contact`` opens a link, sends the identity sequence that the family's driver
declares (``IdentitySequence``) and closes the link again. Nothing else is sent: no
connection set-up, no recovery and no second try. A failure closes the link and is
raised as it came. What it sends goes through the code an ordinary connection uses: the
transport's own ``open``, ``ask_identity`` and the family's read of its error list.

It needs no bench file entry, so it can't tell whose instrument it is, or whether it may
be asked. The caller decides that, and gives a transport to the one device it means.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from beamfind.app import _without_class_requests
from beamfind.catalog.model import Catalog, load_catalog
from beamfind.catalog.scpi import render
from beamfind.effects import Effect
from beamfind.instruments.base import (
    Driver,
    Identity,
    ToolError,
    ask_identity,
    declared_sequence,
)
from beamfind.scope.driver import ScopeDriver
from beamfind.transports.base import (
    ClearAttempt,
    DeadlineExceeded,
    ReplyContract,
    ReplyKind,
    Transport,
)
from beamfind.workers import IDN_ENTRY, PREPARE_S

log = logging.getLogger(__name__)

# (what was sent, its reply or None, the errors): one call for each command, whether or
# not it was answered, as the worker audits its own.
type Audit = Callable[[str, bytes | None, list[str]], None]


@dataclass(frozen=True)
class FirstContact:
    """``identity``'s serial is what the entry's ``instrument_serial`` must say.
    ``errors`` were waiting in the instrument's error list, and reading took them out."""

    identity: Identity
    errors: tuple[str, ...] = ()


def first_contact(
    cls: type[Driver],
    open_transport: Callable[[], Transport],
    *,
    audit: Audit,
    clock: Callable[[], float] = time.monotonic,
) -> FirstContact:
    """Ask the instrument at the end of ``open_transport``'s unopened transport who it
    is, through driver ``cls``. ``clock`` is the transport's. ToolError, with nothing
    opened, for a driver that declares no sequence of its own, or whose catalog can't
    send it. A scope's transport is barred from class requests before it opens, as the
    App bars a scope's in the bench file."""
    sequence = declared_sequence(cls)
    if sequence is None:
        raise ToolError(
            f"Setup can't ask this instrument who it is: the {cls.model} driver"
            " declares no identity sequence."
        )
    catalog = load_catalog(cls.catalog_path())
    identify = _question(catalog, IDN_ENTRY, Effect.PASSIVE)
    errors = None
    if sequence.error_list is not None:  # reading it removes what it holds
        errors = _question(catalog, sequence.error_list, Effect.CONFIGURE)
    if issubclass(cls, ScopeDriver):
        open_transport = _without_class_requests(
            open_transport, cls.family_label, lambda name, error: None
        )
    deadline = clock() + PREPARE_S  # for all of it, as a connection has
    transport = open_transport()

    def ask(question: tuple[str, ReplyContract]) -> str:
        text, contract = question
        end = deadline
        if contract.kind is ReplyKind.PROMPT:  # one line deadline, as the worker's
            end = min(end, clock() + contract.deadline_s)
        try:
            transport.send(text, end)
            reply = transport.receive(contract, end)
        except DeadlineExceeded:  # nothing was sent
            raise
        except BaseException as error:
            audit(text, None, [_describe(error)])
            raise
        audit(text, reply, [])
        return reply.decode("latin-1")

    try:
        _open(transport, sequence.opening, audit)
        # Nothing but *IDN? goes to an instrument this driver doesn't know.
        identity = cls.found_identity(ask_identity(sequence, lambda: ask(identify)))
        waiting = [] if errors is None else sequence.read_errors(lambda: ask(errors))
        return FirstContact(identity, tuple(waiting))
    finally:
        try:
            transport.close()
        except Exception as error:  # noqa: BLE001 - what was found matters more
            log.warning("closing a first contact: %s", _describe(error))


def _question(
    catalog: Catalog, entry_id: str, most: Effect
) -> tuple[str, ReplyContract]:
    """The verified text of a query with no more than effect ``most``, and the reply it
    gets."""
    form = catalog.entry(entry_id).query
    if form is None or form.effect > most:
        raise ToolError(f"{entry_id} isn't a query that setup may send.")
    text = render(form, {})
    any_profile = entry_id == IDN_ENTRY  # no profile is known yet
    if problem := catalog.unverified(form, text, any_profile=any_profile):
        raise ToolError(problem)
    return text, ReplyContract(form.reply, form.max_bytes, form.deadline_s)


def _open(transport: Transport, declared: str | None, audit: Audit) -> None:
    """Open the link and audit what opening it sent, which must be what the driver
    declares: if it isn't, nothing more is sent."""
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


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"
