"""Prepare and publish a generator's limits on its worker."""

from dataclasses import dataclass, field, replace

from beamfind.benchfile import (
    BenchFileChanged,
    BenchFileRefused,
    Candidate,
    RenamedButUnfinished,
    set_limits,
)
from beamfind.config import BenchConfig
from beamfind.generator.types import LimitsResult, LimitTables
from beamfind.instruments.base import CallContext, ToolError
from beamfind.journal import JournalError
from beamfind.workers import SequenceContext


def yield_to_turn_off(ctx: SequenceContext) -> None:
    """Disk work has no command where optional_io could raise TurnOffFirst."""
    if ctx.turn_off_waiting:
        raise ToolError(
            "a turn-off was waiting, so the limits weren't changed"
            " and the bench file wasn't written",
            unit=ctx.unit.name,
        )


@dataclass
class FailedRaise:
    """Return a known failure so the worker journals the outcome we set.
    The tool reports the error with the worker's notes after the sequence."""

    error: ToolError
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LimitsChange:
    before: LimitTables
    after: LimitTables
    change: str
    candidate: Candidate

    def detail(self) -> dict:
        return {
            "change": self.change,
            "sha256_before": self.candidate.sha256_before,
            "sha256_after": self.candidate.sha256_after,
        }

    def record(self) -> dict:
        return {
            "kind": self.candidate.operation,
            "before": self.before,
            "after": self.after,
            **self.detail(),
        }

    def publish(
        self,
        ctx: SequenceContext,
        call: CallContext,
        op_id: str,
        outcome: dict,
        *,
        revoke: str | None,
    ) -> LimitsResult:
        app, unit = call.app, ctx.unit.name
        candidate = replace(self.candidate, check_cancelled=ctx.check_cancelled)
        revision = app.limits_revision[unit]
        yield_to_turn_off(ctx)
        try:
            app.commit_bench(unit, candidate, op_id)
            outcome["file"] = "written"
        except RenamedButUnfinished as e:
            outcome["file"] = "renamed"
            raise ToolError(app.frozen_notice() or str(e)) from e
        except (BenchFileChanged, BenchFileRefused, OSError) as e:
            raise ToolError(str(e)) from e
        finally:
            # An interrupted publication can leave the new limits in force
            # even when the writer reported a failure and froze the bench.
            if revoke and (
                outcome["file"] != "unchanged" or app.limits_revision[unit] != revision
            ):
                app.arming.revoke_unit(unit, reason=revoke)
                ctx.note(f"Any grants covering {unit} have ended.")
        try:
            app.journal.event(
                "limits", unit, self.record(), op_id, session=ctx.authority.session
            )
        except JournalError as e:
            ctx.note(f"Could not audit the limits change. {e}")
        return LimitsResult(
            op_id=op_id, change=self.change, before=self.before, after=self.after
        )


def prepare_limits(
    call: CallContext,
    unit: str,
    kind: str,
    before: LimitTables,
    after: LimitTables,
    change: str,
) -> LimitsChange:
    """Write only the changed fields and check the entire resulting bench."""
    app = call.app

    def edit(doc):
        for ch, policy in after.items():
            fields = {k: v for k, v in policy.items() if before[ch][k] != v}
            if fields:
                set_limits(doc, unit, ch, fields)

    def allowed(current: BenchConfig, candidate: BenchConfig) -> str | None:
        old = current.units[unit]
        updated = old.model_copy(update={"limits": old.limits | after})
        expected = current.model_copy(update={"units": current.units | {unit: updated}})
        if candidate != expected:
            return "unexpected change outside the requested limit fields"
        return None

    assert app.bench_file is not None
    try:
        with app.bench_access():
            candidate = app.bench_file.prepare(
                kind, edit, in_force=app.config, allowed=allowed
            )
    except (BenchFileChanged, BenchFileRefused, OSError) as e:
        raise ToolError(str(e)) from e
    return LimitsChange(before, after, change, candidate)
