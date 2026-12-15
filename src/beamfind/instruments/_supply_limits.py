"""File-backed limits changes on a supply's worker."""

from collections.abc import Mapping
from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from beamfind.benchfile import (
    BenchFileChanged,
    BenchFileRefused,
    Candidate,
    RenamedButUnfinished,
    set_limits,
)
from beamfind.config import BenchConfig, ChannelLimit
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    ToolError,
    ToolInput,
    ToolResult,
    tool,
)
from beamfind.journal import JournalError
from beamfind.limits import ChannelPolicy, LimitsError, classify
from beamfind.transports.base import ContractViolation, TransportError
from beamfind.workers import Cancelled, Refused, SequenceContext

# The schemas name every channel in the family. The driver checks the unit's layout.
ChannelName = Literal["CH1", "CH2", "CH3"]


class LowerArgs(ToolInput):
    limits: dict[ChannelName, dict[str, int | float | str | bool]] = Field(min_length=1)
    reason: str | None = Field(None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _one_line(cls, reason: str | None) -> str | None:
        if reason is not None and not reason.isprintable():
            raise ValueError("give one line of printable text")
        return reason


class CapRead(BaseModel):
    vlimit: float | None
    on: bool | None
    managed: bool


class LimitsResult(ToolResult):
    op_id: str
    before: dict[str, dict[str, float | str | bool]]
    after: dict[str, dict[str, float | str | bool]]
    caps: dict[str, CapRead]
    notices: list[str]
    grants_ended: list[str]


class SupplyLimitsTools:
    """The supply-specific checks and cap work share one remote write sequence."""

    def _read_limits_snapshot(self, ctx: SequenceContext, channels: list[str]) -> dict:
        """Read the requested settings and every output and timer. A snapshot
        has one timestamp, so never copy old output verdicts into a new one.
        Keep earlier settings from this write sequence on a private copy.

        Only a requested channel's failed read stops the caller. Another
        channel's refused selection or misfit reply was read to its end, so the
        descriptor stays usable: that channel is all unknown and the rest are
        read. A fault that leaves the I/O ambiguous still ends the read."""
        snap = self._read_selected(ctx, channels)
        previous = self._limits_snapshot
        for name in self.layout.channels:
            if name in channels:
                continue
            if previous is not None:
                snap["channels"][name] = previous["channels"][name].copy()
            try:
                self._select(ctx, name)
                self._read_settings(
                    ctx, snap["master"], snap["channels"][name], name, output_only=True
                )
            except ToolError:
                # The refused selection was already a sign of local mode.
                self._unread(snap, name)
            except ContractViolation:
                self._unread(snap, name)
                self._saw(ctx, name, "unknown", None)
        self._store(ctx, snap)
        self._limits_snapshot = snap
        return snap

    @staticmethod
    def _unread(snap: dict, name: str) -> None:
        """Nothing of this channel stands: not its output, nor a reading from
        earlier in the sequence."""
        channel = dict.fromkeys(snap["channels"][name])
        channel["live"] = "unknown"
        snap["channels"][name] = channel

    def _check_setpoints(
        self,
        ctx: SequenceContext,
        channels: list[str],
        ceilings: Mapping[str, ChannelLimit],
    ) -> list[str]:
        snap = self._read_limits_snapshot(ctx, channels)
        problems = []
        for name in channels:
            if snap["channels"][name]["live"] == "unknown":
                problems.append(
                    f"{name}'s output state couldn't be read on {self._name(ctx)}"
                    ", so the limits weren't lowered and the bench file wasn't changed"
                )
            for field, symbol in (("volts", "V"), ("amps", "A")):
                value = snap["channels"][name][f"{field}_set"]
                bound = getattr(ceilings[name], field)
                if value is None:
                    problems.append(
                        f"{name}'s {field} setpoint couldn't be read on {self._name(ctx)}"
                        ", so the limits weren't lowered and the bench file wasn't changed"
                    )
                elif value > bound:
                    unit = self.unit.name
                    problems.append(
                        f"{name}'s setpoint of {value:g} {symbol} exceeds the proposed"
                        f" {bound:g} {symbol} limit. Turn it off with {unit}_output_off"
                        f" if necessary and lower the setpoint with {unit}_configure,"
                        f" or lower the limit to no less than {value:g} {symbol}"
                    )
        return problems

    def _read_caps(
        self, ctx: SequenceContext, channels: list[str]
    ) -> dict[str, CapRead]:
        """Read these caps and refresh status, with or without a preflight."""
        snap = self._read_limits_snapshot(ctx, channels)
        return {
            name: CapRead(
                vlimit=snap["channels"][name]["vlimit"],
                on=snap["channels"][name]["vlimit_on"],
                managed=self._managed(name),
            )
            for name in channels
        }

    def _tighten_caps(
        self,
        ctx: SequenceContext,
        channels: list[str],
        policies: Mapping[str, ChannelPolicy],
    ) -> list[str]:
        """The caller supplies the renamed policies even if publication failed."""
        notices = []
        for name in channels:
            policy = policies[name]
            if policy["supply_volts_cap"] is not True:
                continue
            target = self.resolve(name, policy).volts
            snap = self._read_selected(ctx, [name])
            key = f"cap-skipped:{name}"
            self._clear(ctx, key)
            self._install_cap(ctx, name, snap, target)
            if key in self._conditions:
                notice = (
                    f"{self._conditions[key]}. The target for {name} is {target:g} V"
                )
                self._condition(ctx, key, notice)
                notices.append(notice)
        return notices

    def _lower_policies(self, args: LowerArgs) -> tuple[dict, dict]:
        """Classify complete field sets before checking dependencies between fields."""
        model = self.limits_model
        before = {name: dict(self.policy(name)) for name in args.limits}
        partial = {
            name: model.parse_partial(name, fields)
            for name, fields in args.limits.items()
        }
        proposed = {name: old | partial[name] for name, old in before.items()}
        raise_tool = f"{self.unit.name}_limits_raise"
        try:
            direction = classify(model, before, proposed)
        except LimitsError as e:
            raise ToolError(f"{e}. Use {raise_tool} for a raise") from e
        if direction == "raise":
            raise ToolError(f"this loosens protection. Use {raise_tool} for a raise")
        if direction == "unchanged":
            raise ToolError("nothing changes in the bench file's limits")
        after = {}
        for name, fields in partial.items():
            if before[name] == proposed[name]:
                continue
            policy = model.merge(name, before[name], fields)
            if problem := self.check_policy(name, policy):
                raise ToolError(problem)
            after[name] = dict(policy)
        return {name: before[name] for name in after}, after

    def _prepare_limits(
        self, call: CallContext, kind: str, before: dict, after: dict
    ) -> Candidate:
        """Edit just the changed fields and independently check the whole result."""
        app = call.app
        unit = self.unit.name
        changes = {
            name: {k: v for k, v in policy.items() if before[name][k] != v}
            for name, policy in after.items()
        }

        def edit(doc):
            for name, fields in changes.items():
                set_limits(doc, unit, name, fields)

        def allowed(current: BenchConfig, candidate: BenchConfig) -> str | None:
            old = current.units[unit]
            limits = dict(old.limits)
            for name, fields in changes.items():
                limits[name] = limits[name] | fields
            updated = old.model_copy(update={"limits": limits})
            expected = current.model_copy(
                update={"units": {**current.units, unit: updated}}
            )
            if candidate != expected:
                return "unexpected change outside the requested limit fields"
            return None

        assert app.bench_file is not None
        return app.bench_file.prepare(kind, edit, in_force=app.config, allowed=allowed)

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> LimitsResult:
        app = call.app
        app.check_writable_bench()
        try:
            before, after = self._lower_policies(args)
        except LimitsError as e:
            raise ToolError(str(e)) from e
        channels = list(after)
        ceilings = {name: self.resolve(name, after[name]) for name in channels}
        outcome = {"file": "unchanged", "caps": {}}
        op_id = None
        status = "unknown"
        try:
            with self.write_sequence(ctx) as found:
                problems = self._check_setpoints(ctx, channels, ceilings)
                if problems:
                    raise ToolError(". ".join(problems), unit=self.unit.name)
                candidate = self._prepare_limits(call, "limits_lower", before, after)
                detail = {
                    "kind": "limits_lower",
                    "before": before,
                    "after": after,
                    "reason": args.reason,
                    "sha256_before": candidate.sha256_before,
                    "sha256_after": candidate.sha256_after,
                }
                op_id = ctx.record_change("limits_lower", detail)
                ctx.check_cancelled()
                try:
                    app.commit_bench(
                        self.unit.name,
                        replace(candidate, check_cancelled=ctx.check_cancelled),
                        op_id,
                    )
                except RenamedButUnfinished:
                    # commit_bench already froze later writes. Finish protection
                    # in this sequence even if the driver has the old policy.
                    outcome["file"] = "renamed"
                    source = candidate.config.units[self.unit.name]
                else:
                    outcome["file"] = "written"
                    source = self.unit

                policies = {name: self._read_policy(source, name) for name in channels}
                result = self._protect_lower(
                    ctx, call, op_id, detail, policies, outcome
                )
                result.notes.extend(self._found_notes(ctx, found))
            # Even the last remote hand-back can fail after the rename.
            status = "done"
            return result
        except Cancelled:
            status = "failed"
            outcome["reason"] = "cancelled"
            raise
        except (BenchFileChanged, BenchFileRefused, OSError) as e:
            if outcome["file"] == "unchanged":
                status = "failed"
            outcome["reason"] = str(e)
            raise ToolError(str(e)) from e
        except (Refused, ToolError, TransportError) as e:
            if outcome["file"] == "unchanged":
                status = "failed"
            else:
                e.add_note(
                    f"Limits written to the bench file ({op_id}). Check {self.unit.name}_status for caps."
                )
            outcome["reason"] = str(e)
            raise
        finally:
            if op_id is not None:
                ctx.record_outcome(op_id, status, outcome)

    def _protect_lower(
        self,
        ctx: SequenceContext,
        call: CallContext,
        op_id: str,
        detail: dict,
        policies: Mapping[str, ChannelPolicy],
        outcome: dict,
    ) -> LimitsResult:
        app = call.app
        unit = self.unit.name
        notices = []
        outcome["notices"] = notices
        outcome["caps"] = dict.fromkeys(policies, "unknown")
        try:
            ceilings = {
                name: self.resolve(name, policy) for name, policy in policies.items()
            }
            ended = app.arming.revoke_exceeding(unit, ceilings, reason="limits lowered")
            outcome["grants_ended"] = ended
            caps = {}
            failed: ToolError | ContractViolation | None = None
            for name, policy in policies.items():
                try:
                    notices.extend(self._tighten_caps(ctx, [name], policies))
                    cap = self._read_caps(ctx, [name])[name]
                except (ToolError, ContractViolation) as e:
                    # Read to its end: the next channel's cap still goes in, and
                    # this one stays unknown, with its notice below.
                    failed = failed or e
                    continue
                cap.managed = policy["supply_volts_cap"]
                caps[name] = cap
                outcome["caps"][name] = cap.model_dump()
            if failed is not None:
                for notice in notices:
                    failed.add_note(notice)
                raise failed
            if outcome["file"] == "renamed":
                raise ToolError(" ".join([app.frozen_notice(), *notices]))
            return LimitsResult(
                op_id=op_id,
                before=detail["before"],
                after=detail["after"],
                caps=caps,
                notices=notices,
                grants_ended=ended,
            )
        except (Refused, ToolError, TransportError) as e:
            for name, policy in policies.items():
                if outcome["caps"][name] == "unknown" and policy["supply_volts_cap"]:
                    target = ceilings[name].volts
                    notice = f"{name}'s cap at {target:g} V could not be confirmed"
                    self._condition(ctx, f"cap-skipped:{name}", notice)
                    notices.append(notice)
                    e.add_note(notice)
            raise
        finally:
            try:
                app.journal.event(
                    "limits", unit, detail, op_id, session=ctx.authority.session
                )
            except JournalError as e:
                ctx.note(f"couldn't audit the limits change: {e}")

    @tool(name="limits_lower", title="Lower limits", effect=Effect.CONFIGURE)
    async def limits_lower(self, call: CallContext, args: LowerArgs) -> LimitsResult:
        """Lower Keithley 2220/2230 limits in the bench file and in this service.
        Give only the changes per channel: smaller volts or amps, or supply_volts_cap
        true with a numeric voltage. Each changed channel's present setpoints must
        fit. Ends grants above the new limits. Installs requested voltage caps only
        if off, keeping tighter caps. A live channel waits until off and the next
        connection or output_on. Clears status events (*CLS)."""
        self._refuse_lacking("limits_lower", args.limits)
        return await self._submit(
            call, "limits_lower", lambda ctx: self._lower(ctx, call, args), writes=True
        )
