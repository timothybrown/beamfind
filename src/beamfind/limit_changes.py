"""The limits frame: how an instrument's limits tools change its limits in the
bench file, on the instrument's worker.

**Reading** (``lower_policies``, ``complete_policies``). A lower names only the
fields it changes. Every one must tighten (a number in place of "none" does),
and each channel's merged policy must be one the driver accepts. A raise gives
whole tables for exactly the instrument's channels. The refusals are in the
class's words (``LimitsWords``).

**Preparing** (``prepare_limits``) writes only the fields that change and checks
the whole resulting bench file against the configuration in force. It writes
nothing to disk.

**Publishing** (``LimitsChange.publish``) writes the file and puts the change in
force, ends the instrument's grants when the caller gives a reason to, and
audits the change. Its result is the class's own.

A waiting turn-off always goes first (``yield_to_turn_off``). A raise that fails
after its commit returns ``FailedRaise``, so that the worker journals the
outcome the sequence set.

What stays the class's: its change line, its checks of the instrument, the gate
the change passes (``record_change`` for a lower, ``commit_limits`` with its
recheck for a raise), the outcome it records, and which grants a change ends.
"""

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


@dataclass(frozen=True)
class LimitsWords:
    """The class's words for refusing a lower's or a raise's tables. Each is a
    template that may name the instrument as ``{name}``."""

    # A lower names channels the instrument lacks, listed as ``{channels}``.
    unknown_channels: str
    # A lower's fields can't be read or compared, for the reason ``{error}``,
    # such as a change that tightens one field and loosens another.
    unreadable: str
    # A lower would loosen a field, or change one that only a raise changes.
    loosens: str
    # A lower changes nothing.
    unchanged: str
    # A lower gives no field for the channel ``{channel}``, or gives one as it is.
    channel_unchanged: str
    # A raise's tables don't name exactly the instrument's channels, listed in
    # the bench file's order as ``{channels}``.
    incomplete: str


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


def lower_policies(
    driver: Driver, limits: Tables, words: LimitsWords
) -> tuple[Policies, Policies]:
    """``driver``'s policies in force on the channels ``limits`` names, and those
    policies with ``limits`` merged in, refused in ``words`` unless every field
    given tightens and each merged policy is one ``driver`` accepts
    (``check_policy``)."""
    model = driver.limits_model
    name = driver.unit.name
    if unknown := limits.keys() - driver.unit.limits.keys():
        channels = ", ".join(sorted(unknown))
        raise ToolError(words.unknown_channels.format(channels=channels, name=name))
    before = {ch: dict(driver.policy(ch)) for ch in limits}
    try:
        partial = {ch: model.parse_partial(ch, t) for ch, t in limits.items()}
        proposed = {ch: before[ch] | fields for ch, fields in partial.items()}
        # Classify before checking the merged range. Even a mixed change
        # must point to the marked tool for the fields that loosen.
        direction = classify(model, before, proposed)
    except LimitsError as e:
        raise ToolError(words.unreadable.format(error=e, name=name)) from e
    if direction == "raise":
        raise ToolError(words.loosens.format(name=name))
    if direction != "lower":
        raise ToolError(words.unchanged.format(name=name))
    after = {}
    for ch, fields in partial.items():
        if not fields or any(before[ch][k] == v for k, v in fields.items()):
            raise ToolError(words.channel_unchanged.format(channel=ch, name=name))
        try:
            policy = model.merge(ch, before[ch], fields)
        except LimitsError as e:
            raise ToolError(str(e)) from e
        if problem := driver.check_policy(ch, policy):
            raise ToolError(f"{ch} {problem}")
        after[ch] = dict(policy)
    return before, after


def complete_policies(driver: Driver, tables: Tables, words: LimitsWords) -> Policies:
    """A raise's ``before`` or ``after``: a whole policy for every channel of
    ``driver`` and no other, each read by its ``limits_model``, refused in
    ``words`` otherwise."""
    if tables.keys() != driver.unit.limits.keys():
        channels = ", ".join(driver.unit.limits)
        raise ToolError(
            words.incomplete.format(channels=channels, name=driver.unit.name)
        )
    try:
        return {
            ch: dict(driver.limits_model.parse_complete(ch, table))
            for ch, table in tables.items()
        }
    except LimitsError as e:
        raise ToolError(str(e)) from e
