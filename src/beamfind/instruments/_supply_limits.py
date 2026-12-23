"""File-backed limits changes on a supply's worker."""

from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

from beamfind.benchfile import (
    BenchFileChanged,
    BenchFileRefused,
    Candidate,
    RenamedButUnfinished,
    set_limits,
    set_wiring,
)
from beamfind.config import BenchConfig, ChannelLimit
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    OutputState,
    ToolError,
    ToolInput,
    ToolResult,
    tool,
)
from beamfind.journal import JournalError
from beamfind.limits import ChannelPolicy, LimitsError, classify
from beamfind.supply.combine import combination_for
from beamfind.transports.base import ContractViolation, DeadlineExceeded, TransportError
from beamfind.workers import Cancelled, Refused, SequenceContext, TurnOffFirst

# The schemas name every channel in the family. The driver checks the unit's layout.
ChannelName = Literal["CH1", "CH2", "CH3", "V1+V2", "I1+I2"]


class LowerArgs(ToolInput):
    limits: dict[ChannelName, dict[str, int | float | str | bool]] = Field(min_length=1)
    reason: str | None = Field(None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _one_line(cls, reason: str | None) -> str | None:
        if reason is not None and not reason.isprintable():
            raise ValueError("give one line of printable text")
        return reason


def _printable(text: str) -> str:
    if not text.isprintable():
        raise ValueError("give one line of printable text")
    return text


class RaiseArgs(ToolInput):
    before: dict[ChannelName, dict[str, int | float | str | bool]] = Field(min_length=1)
    after: dict[ChannelName, dict[str, int | float | str | bool]] = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=200)
    wiring: dict[ChannelName, Annotated[str, Field(max_length=200)]] | None = None

    @field_validator("reason")
    @classmethod
    def _one_line(cls, reason: str) -> str:
        return _printable(reason)

    @field_validator("wiring")
    @classmethod
    def _wiring_lines(cls, wiring: dict[str, str] | None) -> dict[str, str] | None:
        for text in (wiring or {}).values():
            _printable(text)
        return wiring


@dataclass
class _Raised:
    """A raise's sequence returns, so that a refusal after its commit is journaled
    as the outcome it set (failed), not as unknown: the tool raises ``error``
    once the sequence has ended. ``notes`` takes the worker's notes either way."""

    result: LimitsResult | None
    error: ToolError | None
    notes: list[str] = dataclass_field(default_factory=list)


RAISE_UNCHANGED = "the limits weren't raised and the bench file wasn't changed"


@dataclass
class _CapWork:
    """One optional cap attempt. The commands locate the interruption. The
    channel being written holds the actual replies, including partial ones."""

    sent: list[tuple[str, dict | None]] = dataclass_field(default_factory=list)
    channel: dict = dataclass_field(default_factory=dict)
    output: OutputState | None = None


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
        with self._read_selected(ctx, channels) as snap:
            self._refresh_other_outputs(ctx, channels, snap)
        self._limits_snapshot = snap
        return snap

    def _refresh_other_outputs(
        self, ctx: SequenceContext, channels: list[str], snap: dict
    ) -> None:
        previous = self._limits_snapshot
        pair = combination_for(self.layout, self._combine)
        for name in self.layout.channels:
            if name in channels or (
                pair and name in pair.members and name != pair.carrier
            ):
                continue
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
            else:
                # Carry settings only after this read. An interruption must
                # never leave an old output or timer in the new snapshot.
                if previous is not None:
                    earlier = previous["channels"][name]
                    for field in ("volts_set", "amps_set", "vlimit", "vlimit_on"):
                        snap["channels"][name][field] = earlier[field]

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
        *,
        raising: bool = False,
    ) -> list[str]:
        snap = self._read_limits_snapshot(ctx, [self._carrier(n) for n in channels])
        unchanged = (
            RAISE_UNCHANGED
            if raising
            else "the limits weren't lowered and the bench file wasn't changed"
        )
        problems = []
        for name in channels:
            reading = snap["channels"][self._carrier(name)]
            if reading["live"] == "unknown":
                problems.append(
                    f"{name}'s output reads unknown on {self._name(ctx)}, so"
                    f" {unchanged}. If it still does on another try, turn it off with"
                    f" {self.unit.name}_output_off"
                )
            for field, symbol in (("volts", "V"), ("amps", "A")):
                value = reading[f"{field}_set"]
                bound = getattr(ceilings[name], field)
                if value is None:
                    problems.append(
                        f"{name}'s {field} setpoint couldn't be read on {self._name(ctx)}"
                        f", so {unchanged}"
                    )
                elif value > bound:
                    unit = self.unit.name
                    problems.append(
                        f"{name}'s setpoint of {value:g} {symbol} exceeds the proposed"
                        f" {bound:g} {symbol} limit. Turn it off with {unit}_output_off"
                        f" if necessary and lower the setpoint with {unit}_configure,"
                        f" or {'raise' if raising else 'lower'} the limit to no less than {value:g} {symbol}"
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

    @staticmethod
    def _cap_stopped(work: _CapWork) -> tuple[str, str | None]:
        """What a cap write that a waiting turn-off stopped (``TurnOffFirst``) left,
        from its commands and readbacks: "none" if it
        sent no cap command, "installed" once the cap reads back on, else
        "partial"; and, unless the setpoint was read back after it, what state that
        leaves the cap in. A command sent but not read back may or may not have
        taken effect, so the text names both."""
        sent = work.sent
        entries = [entry for entry, _ in sent]

        def last(entry: str) -> int | None:
            found = [i for i, e in enumerate(entries) if e == entry]
            return found[-1] if found else None

        def read_after(at: int, entry: str) -> bool:
            return entry in entries[at + 1 :]

        value_at, state_at = last("voltage.limit"), last("voltage.limit.state")
        if state_at is not None and not (sent[state_at][1] or {}).get("state"):
            if work.channel.get("vlimit_on") is False:
                return "installed", None
            return "partial", (
                "VOLTAGE:LIMIT:STATE OFF was sent but not read back, so it is off,"
                " or on as it was"
            )
        if value_at is None:
            return "none", None
        volts = f"{(sent[value_at][1] or {})['volts']:g}"
        if not read_after(value_at, "voltage.limit?"):
            return "partial", (
                f"VOLTAGE:LIMIT {volts} was sent but not read back, so it holds its"
                f" old value or {volts} V, switched on or off as it was"
            )
        got = work.channel.get("vlimit")
        if got is None:
            return "partial", "the cap value was unreadable after the write"
        volts = f"{got:g}"
        if state_at is None:
            return "partial", (
                f"its value reads back {volts} V but it wasn't switched on"
                " (VOLTAGE:LIMIT:STATE ON wasn't sent), so it is on or off as it was"
            )
        if not read_after(state_at, "voltage.limit.state?"):
            return "partial", (
                f"its value reads back {volts} V and VOLTAGE:LIMIT:STATE ON was sent,"
                " but its state wasn't read back, so it is on at that value, or as it was"
            )
        active = work.channel.get("vlimit_on")
        if active is not True:
            state = "off" if active is False else "unreadable"
            return (
                "partial",
                f"its value reads back {volts} V but its state was {state}",
            )
        if (
            read_after(state_at, "source.voltage?")
            and work.channel.get("volts_set") is not None
        ):
            return "installed", None
        return "installed", (
            f"it is installed at {volts} V (read back), but its setpoint wasn't read"
            " back: a cap below the setpoint lowers it to the cap"
        )

    def _tighten_caps(
        self,
        ctx: SequenceContext,
        channels: list[str],
        policies: Mapping[str, ChannelPolicy],
        work: _CapWork,
    ) -> list[str]:
        """The caller supplies the renamed policies even if publication failed."""
        notices = []
        for name in channels:
            policy = policies[name]
            if policy["supply_volts_cap"] is not True:
                continue
            target = self.resolve(name, policy).volts
            with self._read_selected(ctx, [name]) as reading:
                # Installation changes the cap and setpoint in its working copy.
                snap = deepcopy(reading)
            work.channel = snap["channels"][name]
            if (lowered := self._install_cap(ctx, name, snap, target)) is not None:
                notices.append(lowered)  # the panel moved the setpoint since
            seen = self._readings[name]
            if name in self._frozen_lower_caps and seen.skip is not None:
                seen.frozen_lower_waits = seen.skip.reason in ("on", "unknown")
            attempt = seen.attempt
            reason = attempt.detail if attempt else self._skip_reason(ctx, name)
            if reason:
                notices.append(f"{reason}. The target for {name} is {target:g} V")
            self._publish_explanations(ctx, name)
        return notices

    def _changed_cap_targets(
        self, ctx: SequenceContext, channels: list[str], members: tuple[str, ...]
    ) -> None:
        """Replace the target and retire explanations about the old policy
        before a waiting turn-off can pre-empt the next cap reading."""
        for name in channels:
            self._cap_target(ctx, name, policy_changed=True)
            seen = self._readings[name]
            seen.attempt = None
            seen.skip = None
        # Even a current-only change can be the first sign of pairing.
        # Keep an existing target's wording when its policy hasn't changed.
        for name in members:
            if self._stored_policy(ctx, name)["supply_volts_cap"] is True:
                if name not in channels:
                    self._cap_target(ctx, name)
                self._readings[name].defer_for_mode(self._combine_reply)
        # Current-only edits can change advice without another full read.
        self._publish_explanations(ctx)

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
        self,
        call: CallContext,
        kind: str,
        before: dict,
        after: dict,
        wiring: Mapping[str, str] | None = None,
    ) -> Candidate:
        """Edit just the changed fields, and any ``wiring`` given, and
        independently check the whole result."""
        app = call.app
        unit = self.unit.name
        wiring = dict(wiring or {})
        changes = {
            name: {k: v for k, v in policy.items() if before[name][k] != v}
            for name, policy in after.items()
        }
        changes = {name: fields for name, fields in changes.items() if fields}

        def edit(doc):
            for name, fields in changes.items():
                set_limits(doc, unit, name, fields)
            for name, text in wiring.items():
                set_wiring(doc, unit, name, text)

        def allowed(current: BenchConfig, candidate: BenchConfig) -> str | None:
            old = current.units[unit]
            limits = dict(old.limits)
            for name, fields in changes.items():
                limits[name] = limits[name] | fields
            updated = old.model_copy(
                update={"limits": limits, "wiring": old.wiring | wiring}
            )
            expected = current.model_copy(
                update={"units": {**current.units, unit: updated}}
            )
            if candidate != expected:
                return "unexpected change outside the requested limit fields"
            return None

        assert app.bench_file is not None
        with app.bench_access():
            return app.bench_file.prepare(
                kind, edit, in_force=app.config, allowed=allowed
            )

    def _physical_changes(self, before: dict, after: dict) -> list[str]:
        """Physical rows that need setpoint or cap work."""
        return [
            name
            for name in after
            if name in self.layout.channels
            and any(
                before[name][field] != after[name][field]
                for field in ("volts", "amps", "supply_volts_cap")
            )
        ]

    def _combined_changes(self, before: dict, after: dict) -> dict[str, ChannelLimit]:
        return {
            name: self.resolve(name, after[name])
            for name in after
            if name not in self.layout.channels and before[name] != after[name]
        }

    def _check_combined_setpoints(
        self, ctx: SequenceContext, combined: dict[str, ChannelLimit], *, raising: bool
    ) -> list[str]:
        pair = self._combination()
        if pair and pair.output in combined:
            return self._check_setpoints(ctx, [pair.output], combined, raising=raising)
        return []

    def _deferred_members(self, physical: bool) -> tuple[str, ...]:
        # Only a physical change has member cap work to defer.
        pair = combination_for(self.layout, self._combine) if physical else None
        return pair.members if pair else ()

    def _deferred_note(self, members: tuple[str, ...]) -> str:
        targets = ", ".join(
            f"{name} {self.ceilings(name).volts:g} V"
            if self._managed(name)
            else f"{name} unmanaged"
            for name in members
        )
        return (
            f"Member caps were left alone. The managed targets go in when the supply"
            f" leaves {self._combine} mode ({targets})"
        )

    def _limits_sequence(
        self, ctx: SequenceContext, *, physical: bool, combined: dict[str, ChannelLimit]
    ) -> AbstractContextManager[list[str]]:
        """A file-only change still needs the takeover check in begin_write."""
        if physical:
            return self.write_sequence(ctx)
        if ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        if combined:
            # A mode query also works in local. Only take remote for a row
            # in use, then judge by the mode the framing itself reads.
            try:
                with ctx.optional_io([]):
                    mode = self.read_mode(ctx)
            except TurnOffFirst:
                raise ToolError(
                    "a turn-off was waiting, so the limits weren't changed"
                    " and the bench file wasn't written",
                    unit=self.unit.name,
                ) from None
            pair = self._combination()
            if pair and pair.output in combined:
                return self.write_sequence(ctx)
            if not pair and mode not in ("NONE", "TRACK"):
                raise ToolError("Couldn't read the mode to check the combined limits")
        return nullcontext([])

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> LimitsResult:
        app = call.app
        app.check_writable_bench()
        try:
            before, after = self._lower_policies(args)
        except LimitsError as e:
            raise ToolError(str(e)) from e
        channels = self._physical_changes(before, after)
        combined = self._combined_changes(before, after)
        ceilings = {name: self.resolve(name, after[name]) for name in channels}
        outcome = {"file": "unchanged", "caps": {}}
        op_id = None
        status = "unknown"
        try:
            with self._limits_sequence(
                ctx, physical=bool(channels), combined=combined
            ) as found:
                members = self._deferred_members(bool(channels))
                independent = [name for name in channels if name not in members]
                if independent and (
                    problems := self._check_setpoints(ctx, independent, ceilings)
                ):
                    raise ToolError(". ".join(problems), unit=self.unit.name)
                if problems := self._check_combined_setpoints(
                    ctx, combined, raising=False
                ):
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
                    self._unfinished_unit = source
                else:
                    outcome["file"] = "written"
                    source = self.unit

                # Record the renamed requests before publishing any
                # explanations. A waiting stop can skip all optional I/O.
                if ctx.bench_frozen:
                    caps = self._frozen_lower_caps
                    for name in channels:
                        if after[name]["supply_volts_cap"] is True:
                            target = ceilings[name].volts
                            caps[name] = min(target, caps.get(name, target))
                changed_targets = [
                    name
                    for name in channels
                    if any(
                        before[name][k] != after[name][k]
                        for k in ("volts", "supply_volts_cap")
                    )
                ]
                self._changed_cap_targets(ctx, changed_targets, members)
                policies = {name: self._read_policy(source, name) for name in after}
                result = self._protect_lower(
                    ctx, call, op_id, detail, policies, independent, outcome
                )
                if members:
                    result.notes.append(self._deferred_note(members))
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

    def _lower_stopped(
        self,
        ctx: SequenceContext,
        name: str,
        policy: ChannelPolicy,
        work: _CapWork,
        ceiling: ChannelLimit,
    ) -> list[str]:
        """A lower's tightening of ``name``'s cap that a waiting turn-off stopped,
        before its first command (``work.sent`` empty) or at its next one: the notices
        saying what it left. Until the cap is known installed, the condition
        stands; the next connection or output_on installs it."""
        managed = policy["supply_volts_cap"] is True
        if not managed:
            return []
        stopped = (
            "a turn-off was waiting, so the lower stopped once the bench file was"
            " written"
        )
        left, text = self._cap_stopped(work)
        if left == "installed":
            if text is None:
                return []  # installed and its setpoint read: only the read-back waits
            notice = (
                f"{name}'s cap was installed, then {stopped}: {text};"
                f" {self.unit.name}_status reads it"
            )
            self._installed_notice(ctx, name, work.channel["vlimit"], notice)
            return [notice]
        target = f"cap-target:{name}"
        if target not in self._conditions:
            return []  # already confirmed, even if the final refresh was skipped
        later = (
            "it is installed at the next connection or output_on. The target for"
            f" {name} is {ceiling.volts:g} V"
        )
        if left == "none":
            notice = f"{name}'s cap wasn't installed: {stopped}; {later}"
        else:
            notice = (
                f"{name}'s cap wasn't confirmed: {stopped}, partway through the"
                f" cap's write: {text}; {later}"
            )
        # Even a current-only lower may be the first to find the cap missing.
        # Preserve the text of a target that predates this operation.
        if self._target_sources.get(target) is ctx:
            self._condition(ctx, target, notice)
        return [notice]

    def _protect_lower(
        self,
        ctx: SequenceContext,
        call: CallContext,
        op_id: str,
        detail: dict,
        policies: Mapping[str, ChannelPolicy],
        channels: list[str],
        outcome: dict,
    ) -> LimitsResult:
        app = call.app
        unit = self.unit.name
        notices = []
        outcome["notices"] = notices
        outcome["caps"] = dict.fromkeys(channels, "unknown")
        interrupted_before_install = None
        try:
            ceilings = {
                name: self.resolve(name, policy) for name, policy in policies.items()
            }
            ended = app.arming.revoke_exceeding(unit, ceilings, reason="limits lowered")
            outcome["grants_ended"] = ended
            caps = {}
            failed: ToolError | ContractViolation | None = None
            waiting = False
            for name in channels:
                policy = policies[name]
                # A turn-off queued for the unit goes first: it makes every channel
                # safe now, and a cap left looser than the new limit is installed
                # before any output_on turns the channel on (or at the next
                # connection), so tightening it here is only optional.
                waiting = waiting or ctx.turn_off_waiting
                work = _CapWork()
                if waiting:
                    outcome["caps"][name] = "not read"
                    notices.extend(
                        self._lower_stopped(ctx, name, policy, work, ceilings[name])
                    )
                    continue
                suffix = f". The target for {name} is {ceilings[name].volts:g} V"
                before = ctx._sends_returned
                try:
                    with ctx.optional_io(work.sent):
                        notices.extend(self._tighten_caps(ctx, [name], policies, work))
                        cap = self._read_caps(ctx, [name])[name]
                except DeadlineExceeded:
                    # The optional list includes the expired command. Count
                    # only sends which returned before this deadline.
                    sent = work.sent[: ctx._sends_returned - before]
                    if not any(entry == "voltage.limit?" for entry, _ in sent):
                        interrupted_before_install = name
                    raise
                except TurnOffFirst:
                    # It stopped before its next command: say what that left.
                    waiting = True
                    outcome["caps"][name] = "not read"
                    deferred = self._lower_stopped(
                        ctx, name, policy, work, ceilings[name]
                    )
                    # A skip just before this read-back already gave its reason.
                    # Keep that reason and give the target on the deferred line.
                    if notices and deferred and deferred[0].endswith(suffix):
                        notices[-1] = notices[-1].removesuffix(suffix)
                    notices.extend(deferred)
                    continue
                except (ToolError, ContractViolation) as e:
                    # Read to its end: the next channel's cap still goes in, and
                    # this one stays unknown, with its notice below.
                    failed = failed or e
                    continue
                finally:
                    # A final pair can confirm even a previously skipped cap.
                    # Keep the history without reporting a target that has gone.
                    if notices and f"cap-target:{name}" not in self._conditions:
                        notices[-1] = notices[-1].removesuffix(suffix)
                cap.managed = policy["supply_volts_cap"]
                caps[name] = cap
                outcome["caps"][name] = cap.model_dump()
            if unread := [n for n, c in outcome["caps"].items() if c == "not read"]:
                notices.append(
                    f"the caps of {', '.join(unread)} weren't read back: a turn-off"
                    f" was waiting; {unit}_status reads them"
                )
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
            for name in channels:
                policy = policies[name]
                if outcome["caps"][name] == "unknown" and policy["supply_volts_cap"]:
                    if f"cap-target:{name}" not in self._conditions:
                        notice = f"{name}'s final cap refresh was incomplete"
                    elif name == interrupted_before_install:
                        notice = (
                            f"{name}'s cap check was interrupted before installation"
                        )
                    else:
                        target = ceilings[name].volts
                        notice = f"{name}'s cap at {target:g} V could not be confirmed"
                        self._readings[name].failed(notice)
                        self._publish_explanations(ctx, name)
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

    @tool(name="limits_lower", title="Lower supply limits", effect=Effect.CONFIGURE)
    async def limits_lower(self, call: CallContext, args: LowerArgs) -> LimitsResult:
        """Lower the supply's limits in the bench file and in Beamfind.
        Give only the changes per row. Lower volts, amps or high_voltage_v,
        or request supply_volts_cap with a numeric voltage on a physical channel.
        V1+V2 and I1+I2 have no managed cap. Active output setpoints must fit when
        changing volts, amps or caps. Ends grants above the new limits.
        Installs requested voltage caps only
        if off, keeping tighter caps. A live channel waits until off and the next
        connection or output_on. Clears status events (*CLS)."""
        self._refuse_lacking("limits_lower", args.limits, limits=True)
        return await self._submit(
            call, "limits_lower", lambda ctx: self._lower(ctx, call, args), writes=True
        )

    def _raise_policies(self, args: RaiseArgs) -> tuple[dict, dict]:
        """Both tables read whole, each naming exactly the unit's channels."""
        model = self.limits_model
        channels = set(self.unit.limits)
        if set(args.before) != channels or set(args.after) != channels:
            raise ToolError(
                "a raise's before and after each name every channel with limits in"
                f" the bench file, and no other: {', '.join(sorted(channels))}"
                f"; {RAISE_UNCHANGED}"
            )
        try:
            before, after = (
                {name: dict(model.parse_complete(name, t)) for name, t in side.items()}
                for side in (args.before, args.after)
            )
        except LimitsError as e:
            raise ToolError(f"{e}; {RAISE_UNCHANGED}") from e
        return before, after

    def _raise_affected(self, before: dict, after: dict) -> list[str]:
        """The channels whose managed cap the raise moves or switches off: managed
        before, and the voltage limit loosens or the new policy drops the cap.
        Computed once; no other channel's cap is written."""
        model = self.limits_model
        return [
            name
            for name in self.layout.channels
            if name in before
            and before[name]["supply_volts_cap"] is True
            and (
                after[name]["supply_volts_cap"] is not True
                or model.direction("volts", before[name]["volts"], after[name]["volts"])
                == "looser"
            )
        ]

    def _raise(
        self, ctx: SequenceContext, call: CallContext, args: RaiseArgs
    ) -> _Raised:
        """Design 7.2. Refusals before the intent send and journal nothing."""
        app = call.app
        unit = self.unit.name
        app.check_writable_bench()
        before, after = self._raise_policies(args)
        try:
            # In memory, so a raise the gate would refuse sends nothing.
            app.authorize_limits(ctx.authority, unit, 0, before, after)
        except Refused as e:
            raise ToolError(f"{e.reason}; {RAISE_UNCHANGED}") from None
        affected = self._raise_affected(before, after)
        wiring = dict(args.wiring or {})
        cleared = list(app.hand_raised.get(unit, ()))
        physical = bool(self._physical_changes(before, after))
        combined = self._combined_changes(before, after)
        with self._limits_sequence(ctx, physical=physical, combined=combined) as found:
            notes = self._found_notes(ctx, found)
            members = self._deferred_members(physical)
            independent = [name for name in affected if name not in members]
            readings = self._raise_readings(ctx, independent) if physical else {}
            if problems := self._raise_problems(ctx, readings, before, after):
                raise ToolError(f"{'; '.join(problems)}; {RAISE_UNCHANGED}", unit=unit)
            if problems := self._check_combined_setpoints(ctx, combined, raising=True):
                raise ToolError("; ".join(problems), unit=unit)
            caps_read = {
                name: {"vlimit": r["vlimit"], "on": r["on"]}
                for name, r in readings.items()
            }
            candidate = self._prepare_limits(
                call, "limits_raise", before, after, wiring
            )
            detail = {
                "reason": args.reason,
                "wiring": wiring,
                "caps_read": caps_read,
                "sha256_before": candidate.sha256_before,
                "sha256_after": candidate.sha256_after,
            }

            def recheck() -> str | None:
                return self._raise_recheck(
                    ctx, before, after, caps_read, physical, combined
                )

            op_id = ctx.commit_limits(before, after, detail, recheck=recheck)
            # Committed: from here every path sets its outcome and returns.
            outcome: dict = {"file": "unchanged", "caps": {}, "followed": {}}
            frozen = app.frozen_reason
            try:
                app.commit_bench(
                    unit, replace(candidate, check_cancelled=ctx.check_cancelled), op_id
                )
            except RenamedButUnfinished as e:
                self._unfinished_unit = candidate.config.units[unit]
                self._changed_cap_targets(ctx, affected, members)
                return self._raise_unfinished(ctx, app, outcome, e, notes)
            except SystemExit, KeyboardInterrupt:
                # After rename the writer freezes but propagates an interrupt
                # unchanged, even if the running driver refused the swap.
                if app.frozen_reason != frozen:
                    self._unfinished_unit = candidate.config.units[unit]
                    try:
                        self._changed_cap_targets(ctx, affected, members)
                    except Exception:  # noqa: BLE001 - preserve the original interrupt
                        self._invalidate_notices(ctx)
                raise
            except (BenchFileChanged, BenchFileRefused, OSError, ToolError) as e:
                if app.frozen_reason != frozen:
                    # A freeze alone need not be this unit's rename.
                    if ctx.frozen_limit_units is not None:
                        self._changed_cap_targets(ctx, affected, members)
                    return self._raise_unfinished(ctx, app, outcome, e, notes)
                outcome["reason"] = str(e)
                ctx.set_outcome("failed", outcome)
                return _Raised(None, ToolError(f"{e}; {RAISE_UNCHANGED}"), notes)
            outcome["file"] = "written"
            try:
                self._changed_cap_targets(ctx, affected, members)
                if members:
                    notes.append(self._deferred_note(members))
                return self._raise_caps(
                    ctx,
                    op_id,
                    before,
                    after,
                    independent,
                    tuple(n for n in self.layout.channels if n not in members)
                    if physical
                    else (),
                    caps_read,
                    cleared,
                    outcome,
                    notes,
                )
            finally:
                try:
                    app.journal.event(
                        "limits",
                        unit,
                        {"kind": "limits_raise", "before": before, "after": after}
                        | detail,
                        op_id,
                        session=ctx.authority.session,
                    )
                except JournalError as e:
                    ctx.note(f"couldn't audit the limits change: {e}")

    def _raise_recheck(
        self,
        ctx: SequenceContext,
        before: dict,
        after: dict,
        caps_read: dict,
        physical: bool,
        combined: dict[str, ChannelLimit],
    ) -> str | None:
        """After the intent: identity, the policy in force and each affected
        channel's off verdict, cap and setpoint, read again; why the raise can't
        go on."""
        not_applied = "the raise was never applied and the bench file wasn't changed"
        self.identify(ctx)
        in_force = {name: dict(self.policy(name)) for name in self.unit.limits}
        if in_force != before:
            return (
                "the limits in force changed after the intent was written;"
                f" {not_applied}"
            )
        if combined:
            mode = self._combine
            try:
                with ctx.optional_io([]):
                    current = self.read_mode(ctx)
            except TurnOffFirst:
                return f"a turn-off was waiting, so {not_applied}"
            if current != mode:
                return f"The supply mode changed after the intent was written. {not_applied}"
            if problems := self._check_combined_setpoints(ctx, combined, raising=True):
                return (
                    f"The carrier recheck failed. {'; '.join(problems)}. {not_applied}"
                )
        if not physical:
            return None
        readings = self._raise_readings(ctx, list(caps_read))
        if problems := self._raise_problems(ctx, readings, before, after):
            return f"{'; '.join(problems)}; {not_applied}"
        for name, reading in readings.items():
            now = {"vlimit": reading["vlimit"], "on": reading["on"]}
            if now != caps_read[name]:
                return (
                    f"{name}'s cap read {caps_read[name]} and now reads {now}"
                    f"; {not_applied}"
                )
        return None

    def _raise_unfinished(
        self,
        ctx: SequenceContext,
        app,
        outcome: dict,
        e: BaseException,
        notes: list[str],
    ) -> _Raised:
        """The file was renamed but the service is frozen, perhaps still holding the
        old limits: no cap is moved, so each stays within the old limits."""
        outcome["file"] = "renamed"
        outcome["reason"] = str(e)
        ctx.set_outcome("unknown", outcome)
        message = (
            f"{app.frozen_notice()}. No cap was moved: each stays within the limits"
            " in force before the raise"
        )
        return _Raised(None, ToolError(message), notes)

    def _raise_stopped(
        self,
        ctx: SequenceContext,
        name: str,
        old: ChannelPolicy,
        new: ChannelPolicy,
        work: _CapWork,
        read: Mapping,
    ) -> tuple[str, str | None]:
        """A raise's follow of ``name``'s cap that a waiting turn-off stopped,
        before its first command (``work.sent`` empty) or at its next one: what it left
        ("left", "deferred", "moved", "switched off" or "stopped") and its notice.
        ``read`` is the cap as the recheck read it. Until the cap is known moved,
        the condition stands if the bench file manages it."""
        stopped = (
            "a turn-off was waiting, so the raise stopped once the bench file was"
            " written"
        )
        managed = new["supply_volts_cap"] is True
        left, text = self._cap_stopped(work)
        if left == "installed":
            moved = "moved" if managed else "switched off"
            notice = f"{name}'s cap was {moved}, then {stopped}"
            if text is not None:
                notice += f": {text}; {self.unit.name}_status reads it"
                self._installed_notice(ctx, name, work.channel["vlimit"], notice)
            else:
                self._notice(ctx, notice)
            return moved, notice
        if left == "none":
            if read["on"] is False:
                return "left", None  # nothing binds, as followed
            followed = "deferred"
            step = self._raised_cap_step(name, read["vlimit"], read["on"], old, new)
            notice = f"{name}'s cap wasn't moved: {stopped}; {step}"
        else:
            # Part-written: its reading isn't known, so the step names none.
            followed = "stopped"
            step = self._raised_cap_step(name, None, None, old, new)
            notice = (
                f"{name}'s cap wasn't confirmed: {stopped}, partway through the"
                f" cap's write: {text}; {step}"
            )
        if managed:
            self._readings[name].failed(notice, kind="stopped")
            self._publish_explanations(ctx, name)
        return followed, notice

    def _raise_caps(
        self,
        ctx: SequenceContext,
        op_id: str,
        before: dict,
        after: dict,
        affected: list[str],
        refresh: tuple[str, ...],
        caps_read: dict,
        cleared: list[str],
        outcome: dict,
        notes: list[str],
    ) -> _Raised:
        """Design 7.2 steps 5 and 6: the managed caps follow, then every channel's
        cap is read, and the outcome records the file and each cap. All of it is
        optional once the file is written (a cap left is the one found, which the
        gate and recheck read on an off channel): a turn-off queued for the unit
        stops it at the next channel, so the turn-off isn't kept waiting."""
        unit = self.unit.name
        notices: list[str] = []
        outcome["notices"] = notices
        unconfirmed = []
        # A cap the follow left unread: its notice, and why it was left.
        unread_why: dict[str, tuple[str | None, str, OutputState | None]] = {}
        waiting = False
        for name in affected:
            waiting = waiting or ctx.turn_off_waiting
            work = _CapWork()
            if waiting:
                followed, notice = self._raise_stopped(
                    ctx, name, before[name], after[name], work, caps_read[name]
                )
                outcome["followed"][name] = followed
                if notice is not None:
                    notices.append(notice)
                continue
            try:
                with ctx.optional_io(work.sent):
                    followed, notice, why = self._follow_raised_cap(
                        ctx, name, before[name], after[name], work
                    )
            except TurnOffFirst:
                # It stopped before its next command: say what that left.
                waiting = True
                followed, notice = self._raise_stopped(
                    ctx, name, before[name], after[name], work, caps_read[name]
                )
                why = None
            outcome["followed"][name] = followed
            if notice is not None:
                notices.append(notice)
            if why is not None:
                unread_why[name] = (notice, why, work.output)
            if followed == "unconfirmed":
                unconfirmed.append(notice or self._unconfirmed_cap(name, after[name]))
        caps: dict[str, CapRead] = {}
        for name in refresh:
            if name not in after:
                continue
            waiting = waiting or ctx.turn_off_waiting
            if waiting:
                outcome["caps"][name] = "not read"
                continue
            outcome["caps"][name] = "unknown"
            try:
                with ctx.optional_io([]):
                    cap = self._read_caps(ctx, [name])[name]
            except TurnOffFirst:
                waiting = True
                outcome["caps"][name] = "not read"
                continue
            except (ToolError, ContractViolation) as e:
                unconfirmed.append(f"{name}'s cap couldn't be read: {e}")
                continue
            if name in unread_why and cap.vlimit is not None and cap.on is not None:
                # The follow couldn't read it; this reading gives its step.
                old_notice, why, output = unread_why[name]
                notice = self._left_cap_notice(
                    name,
                    f"{why}; it was read afterwards",
                    cap.vlimit,
                    cap.on,
                    before[name],
                    after[name],
                )
                if old_notice in notices:
                    notices[notices.index(old_notice)] = notice
                else:
                    notices.append(notice)
                if after[name]["supply_volts_cap"] is True:
                    self._readings[name].failed(notice, output, kind="left")
            cap.managed = after[name]["supply_volts_cap"] is True
            caps[name] = cap
            outcome["caps"][name] = cap.model_dump()
            limit = self.resolve(name, after[name]).volts
            if (
                not cap.managed
                and before[name] != after[name]
                and cap.on
                and cap.vlimit is not None
                and cap.vlimit < limit
            ):
                notices.append(
                    f"{name}'s cap {cap.vlimit:g} V was found on: it is not managed"
                    " by Beamfind, so it was left, and it still binds below the"
                    f" {limit:g} V limit"
                )
        self._publish_explanations(ctx)
        if unread := [n for n, c in outcome["caps"].items() if c == "not read"]:
            notices.append(
                f"the caps of {', '.join(unread)} weren't read back: a turn-off was"
                f" waiting; {unit}_status reads them"
            )
        for line in cleared:
            notices.append(
                f"cleared the notice '{line}': the limits this raise wrote are"
                " recorded as Beamfind's"
            )
        if unconfirmed:
            ctx.set_outcome("unknown", outcome)
            error = ToolError(
                f"Limits raised in the bench file ({op_id}), but "
                + "; ".join(unconfirmed)
                + f". Check {unit}_status for caps",
                unit=unit,
            )
            return _Raised(None, error, [*notes, *notices])
        ctx.set_outcome("done", outcome)
        result = LimitsResult(
            op_id=op_id,
            before=before,
            after=after,
            caps=caps,
            notices=notices,
            grants_ended=[],
        )
        result.notes.extend(notes)
        return _Raised(result, None)

    @tool(
        name="limits_raise",
        title="Raise supply limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(self, call: CallContext, args: RaiseArgs) -> LimitsResult:
        """Raise supply limits, which can raise or remove a voltage cap.
        This updates the bench file and the limits Beamfind enforces.
        Give before, the limits in force, and after, each with every row's
        volts, amps and explicit high_voltage_v. Include supply_volts_cap
        on physical channels only. V1+V2 and I1+I2 are required. Refuses a change
        that lowers anything. A changed combined row must fit the carrier's
        setpoints in its mode. Moves or switches off a managed voltage cap only on
        a channel that reads off, keeping a tighter one, and refuses one whose
        setpoint is above the cap it would install; never touches an unmanaged
        cap or an output. Can set wiring text. Never under an arming grant.
        Clears status events (*CLS)."""
        self._refuse_lacking("limits_raise", [*args.before, *args.after], limits=True)
        if args.wiring:
            self._refuse_lacking("limits_raise", args.wiring)
        raised = await self._submit(
            call, "limits_raise", lambda ctx: self._raise(ctx, call, args), writes=True
        )
        if raised.error is not None:
            for note in raised.notes:
                raised.error.add_note(note)
            raise raised.error
        assert raised.result is not None
        raised.result.notes.extend(raised.notes)
        return raised.result
