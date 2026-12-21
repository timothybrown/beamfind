"""The limits frame: read a lower and a raise into checked policies, then prepare
and publish the bench file's change on the instrument's worker."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from beamfind.benchfile import (
    BenchFileChanged,
    BenchFileRefused,
    Candidate,
    RenamedButUnfinished,
    set_limits,
)
from beamfind.config import BenchConfig
from beamfind.instruments.base import CallContext, Driver, ToolError
from beamfind.journal import JournalError
from beamfind.limits import LimitsError, PolicyValue, classify
from beamfind.workers import SequenceContext

# The tables a lower or a raise names, a channel's fields each, as the call gave
# them; and the policies read from them, one plain dict a channel.
type Tables = Mapping[str, Mapping[str, object]]
type Policies = dict[str, dict[str, PolicyValue]]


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
    before: Policies
    after: Policies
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

    def publish[Result](
        self,
        ctx: SequenceContext,
        call: CallContext,
        op_id: str,
        outcome: dict,
        *,
        revoke: str | None,
        result: Callable[..., Result],
    ) -> Result:
        """Write the change and publish it, ending the instrument's grants with the
        reason ``revoke`` (None ends none), then audit it. ``result`` is the
        class's own result, built from ``op_id``, ``change``, ``before`` and
        ``after``."""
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
        return result(
            op_id=op_id, change=self.change, before=self.before, after=self.after
        )


def prepare_limits(
    call: CallContext,
    unit: str,
    kind: str,
    before: Policies,
    after: Policies,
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


def lower_policies(driver: Driver, limits: Tables) -> tuple[Policies, Policies]:
    """``driver``'s policies in force on the channels ``limits`` names, and those
    policies with ``limits`` merged in, refused unless every field given tightens
    and each merged policy is one ``driver`` accepts (``check_policy``)."""
    model = driver.limits_model
    if unknown := limits.keys() - driver.unit.limits.keys():
        raise ToolError(f"Unknown generator channels: {', '.join(sorted(unknown))}")
    before = {ch: dict(driver.policy(ch)) for ch in limits}
    try:
        partial = {ch: model.parse_partial(ch, t) for ch, t in limits.items()}
        proposed = {ch: before[ch] | fields for ch, fields in partial.items()}
        # Classify before checking the merged range. Even a mixed change
        # must point to the marked tool for the fields that loosen.
        direction = classify(model, before, proposed)
    except LimitsError as e:
        raise ToolError(f"{e}. Use {driver.unit.name}_limits_raise for a raise.") from e
    if direction == "raise":
        raise ToolError(
            f"To loosen a bound or change the load, use {driver.unit.name}_limits_raise."
        )
    if direction != "lower":
        raise ToolError("Reduce high or increase low. Leave unchanged values out.")
    after = {}
    for ch, fields in partial.items():
        if not fields or any(before[ch][k] == v for k, v in fields.items()):
            raise ToolError(
                f"For {ch}, reduce high or increase low. Leave unchanged values out."
            )
        try:
            policy = model.merge(ch, before[ch], fields)
        except LimitsError as e:
            raise ToolError(str(e)) from e
        if problem := driver.check_policy(ch, policy):
            raise ToolError(f"{ch} {problem}")
        after[ch] = dict(policy)
    return before, after


def complete_policies(driver: Driver, tables: Tables) -> Policies:
    """A raise's ``before`` or ``after``: a whole policy for every channel of
    ``driver`` and no other, each read by its ``limits_model``."""
    if tables.keys() != driver.unit.limits.keys():
        raise ToolError(
            f"Give high, low and load for exactly {', '.join(driver.unit.limits)}."
        )
    try:
        return {
            ch: dict(driver.limits_model.parse_complete(ch, table))
            for ch, table in tables.items()
        }
    except LimitsError as e:
        raise ToolError(str(e)) from e
