"""What scopes with saved setups share: ``SetupScope``.

- **The save before the first change.** Once in each lease, as the first write of a
  session's goes out, the scope's setup is read and kept on the lab machine
  (``SetupStore``). If that fails, the write is refused.
- **The tools** that save a copy when asked and list what's kept.

A type gives ``setup_text``, and has its own way to put a setup back.
"""

import dataclasses
import time
from abc import ABCMeta, abstractmethod
from collections.abc import Callable

import anyio
from pydantic import BaseModel

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    DriverServices,
    Identity,
    ToolError,
    ToolInput,
    ToolResult,
    tool,
)
from beamfind.journal import public_id
from beamfind.scope.base import ScopeDriver, unchanged
from beamfind.scope.setups import (
    SETUP_SEQUENCE_S,
    SetupReason,
    SetupRecord,
    SetupStore,
)
from beamfind.stores import StoreRefused
from beamfind.workers import SequenceContext


class SetupSnapshotArgs(ToolInput):
    pass


class SetupListArgs(ToolInput):
    pass


class SetupInfo(BaseModel):
    """A kept setup's record (``SetupRecord``)."""

    id: str
    unit: str
    model: str
    firmware: str
    taken_wall: float
    session_public_id: str | None
    reason: SetupReason
    bytes: int

    @classmethod
    def of(cls, record: SetupRecord) -> SetupInfo:
        return cls(**dataclasses.asdict(record))


class SetupSnapshotOut(ToolResult):
    """The setup just kept."""

    setup: SetupInfo


class SetupListOut(ToolResult):
    """The scope's saved setups, newest first."""

    unit: str
    setups: list[SetupInfo]


class SetupScope(ScopeDriver, metaclass=ABCMeta):
    """A scope whose setup Beamfind keeps. See the module docstring."""

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._setups: SetupStore | None = None

    def attach(self, services: DriverServices) -> None:
        """Keep the App's services, and make the unit's setup store (``setups``) from
        them, with no I/O."""
        super().attach(services)
        # Made here, once, before any sequence or tool can ask for it; it writes
        # nothing until a setup is saved.
        root = services.state_dir / "scope" / self.unit.name / "setups"
        self._setups = SetupStore(root, clock=services.wall)

    @property
    def setups(self) -> SetupStore:
        """The unit's setup store, ``<state_dir>/scope/<unit>/setups/``, dated by
        the App's wall clock: made as the services are attached, and refused
        until then, as ``services`` is. It writes nothing until a setup is
        saved."""
        if self._setups is None:
            self.services  # noqa: B018 - refuses, saying why
        assert self._setups is not None
        return self._setups

    @abstractmethod
    def setup_text(self, ctx: SequenceContext) -> str:
        """The scope's setup as text, to store."""

    def _prepare_write(self, ctx: SequenceContext, text: str | None = None) -> bool:
        """Keep the pre-change setup once per lease; whether it kept one now."""
        unit = self.unit.name
        # No write the caller asked for once the call is known cancelled, ahead
        # of every shortcut: in a lease already kept for, between two settings,
        # or in a read's writes. A clean-up's put-backs still go (a capture puts
        # its trigger mode back). A scope has no outputs, so this is never a
        # turn-off's path.
        if not ctx.cleaning:
            ctx.check_cancelled()
        # No write, and so no save, on a unit taken back: asked as each write
        # goes, so a read's writes (waveform_read's DATa settings) are refused too.
        if self.services.taken_back(unit):
            raise self._taken_back(ctx)
        # A write with no session behind it (the service's own: a clean-up, a
        # poll) keeps no setup and marks no lease, whatever the epoch says: a
        # bench_reserve, or a claim refused before it wrote, can leave the epoch
        # new without any session's write.
        session = ctx.authority.session
        if session is not None:
            epoch = self.services.lease_epoch(unit)
            kept = self.services.setup_kept(unit)
        # The lookups can wait on the leases' lock: a cancel known meanwhile
        # stops the write too, in a lease already kept for.
        if not ctx.cleaning:
            ctx.check_cancelled()
        if session is None or kept == epoch:
            return False
        if self._arm_permit == "cleanup":
            return False
        try:
            if text is None:
                text = self.setup_text(ctx)
            record = self._save_setup(ctx, "before the first change", text)
        except (StoreRefused, OSError) as e:
            raise ToolError(
                f"couldn't keep {unit}'s setup before the first change in this"
                f" lease ({e}); {unchanged(ctx)}",
                unit=unit,
                command="SET?",
                next_step="check the state directory's disk, then call again",
            ) from e
        self.services.mark_setup_kept(unit, epoch, record.id)
        # SET? took seconds: a caller gone meanwhile gets no write.
        if not ctx.cleaning:
            ctx.check_cancelled()
        return True

    def _save_setup(
        self, ctx: SequenceContext, reason: SetupReason, text: str | None = None
    ) -> SetupRecord:
        """Read the setup, unless ``text`` holds it already read, and store it with
        ``reason``, the unit's identity and the call's session."""
        identity = ctx.unit.identity
        if identity is None:  # the worker identifies before any hook runs
            raise ToolError(
                f"{self.unit.name} hasn't been identified", unit=self.unit.name
            )
        if text is None:
            text = self.setup_text(ctx)
        if not isinstance(text, str) or not text.strip():
            raise ToolError(
                f"{self.unit.name}'s reply to SET? was empty, so its setup couldn't"
                f" be kept; {unchanged(ctx)}",
                unit=self.unit.name,
                command="SET?",
                next_step="call again; if the reply stays empty, the scope's"
                " status and its error queue may say why",
            )
        session = ctx.authority.session
        return self.setups.save(
            text,
            unit=self.unit.name,
            model=identity.row.idn_model,
            firmware=identity.firmware,
            session_public_id=None if session is None else public_id(session),
            reason=reason,
        )

    async def _saved_setup(self, call: CallContext, notices: list[str]) -> str | None:
        return await anyio.to_thread.run_sync(
            self._lease_setup, call, notices, limiter=call.app.disk_read_limiter
        )

    def _lease_setup(self, call: CallContext, notices: list[str]) -> str | None:
        """Check the file outside the lease lock. A lease can end during the read."""
        unit = self.unit.name
        leases = call.app.leases
        setup_id = leases.live_setup_id(unit)
        if setup_id is None:
            return None
        try:
            record, _ = self.setups.get(setup_id)
        except (StoreRefused, OSError) as e:
            notices.append(f"Couldn't read {unit}'s saved setup ({e})")
            return None
        if record.unit != unit or record.reason != "before the first change":
            notices.append(f"Setup {setup_id} isn't an automatic save for {unit}")
            return None
        return setup_id if leases.live_setup_id(unit) == setup_id else None

    @tool(
        name="setup_snapshot",
        title="Save the scope's setup on the lab machine",
        effect=Effect.PASSIVE,
        read_only=False,
    )
    async def setup_snapshot(
        self, call: CallContext, args: SetupSnapshotArgs
    ) -> SetupSnapshotOut:
        """Save a copy of the scope's full setup on the lab machine.
        Read it from the scope (about 3 s), save it under a new ID with the reason
        "asked for" and return its record. This writes only to Beamfind's store.
        It changes nothing on the scope, takes no lease and never touches the
        scope's own setup slots. Beamfind also saves the setup automatically
        before the first change in each lease. <instrument>_setup_list lists
        the saved setups."""
        # The result is built in the sequence, so the worker's notes reach it.
        return await self.sequence_call(
            call,
            self._snapshot,
            label="setup_snapshot",
            deadline_s=SETUP_SEQUENCE_S,
            writes=False,
        )

    @tool(
        name="setup_list",
        title="List saved setups for this scope",
        effect=Effect.PASSIVE,
    )
    async def setup_list(self, call: CallContext, args: SetupListArgs) -> SetupListOut:
        """List the setups saved on the lab machine for this scope, newest first.
        Each entry gives the ID, model, firmware, time read, session, size
        and reason ("before the first change" for an automatic save before
        the first change in a lease, or "asked for"). Reads only Beamfind's
        store, not the scope."""
        unit = self.unit.name
        try:
            # The disk reads' own threads (``App.disk_read_limiter``): a stalled
            # disk never holds a default thread, which a turn-off needs.
            records = await anyio.to_thread.run_sync(
                self.setups.list, unit, limiter=call.app.disk_read_limiter
            )
        except StoreRefused as e:
            raise ToolError(f"couldn't list {unit}'s setups: {e}", unit=unit) from e
        return SetupListOut(unit=unit, setups=[SetupInfo.of(r) for r in records])

    def _snapshot(self, ctx: SequenceContext) -> SetupSnapshotOut:
        try:
            return SetupSnapshotOut(
                setup=SetupInfo.of(self._save_setup(ctx, "asked for"))
            )
        except (StoreRefused, OSError) as e:
            raise ToolError(
                f"read {self.unit.name}'s setup, but couldn't keep it ({e})",
                unit=self.unit.name,
                next_step="check the state directory's disk, then call again",
            ) from e

    def _check_origin(self, record: SetupRecord, identity: Identity | None) -> None:
        """Refuse a setup kept from another model or firmware than the scope
        identified now: the learn string's headers and ranges are the
        firmware's."""
        unit = self.unit.name
        if identity is None:
            raise ToolError(f"{unit} hasn't been identified", unit=unit)
        model, firmware = identity.row.idn_model, identity.firmware
        if (record.model, record.firmware) != (model, firmware):
            raise ToolError(
                f"setup {record.id} was kept from a {record.model} with firmware"
                f" {record.firmware}, and {unit} is now a {model} with firmware"
                f" {firmware}; nothing was sent",
                unit=unit,
                next_step=(
                    f"restore a setup kept from this scope as it is now"
                    f" ({unit}_setup_list), or set it with {unit}_configure"
                ),
            )
