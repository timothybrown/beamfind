"""The load class: its tools, its limits, remote control and everything that turns
its input off. Families translate commands and replies (``hooks``)."""

import inspect
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from pathlib import Path
from typing import ClassVar, Literal, NoReturn

from beamfind.arming import LevelRange
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ChannelLimit, ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    Identity,
    OutputState,
    SafeReport,
    ToolError,
    ToolResult,
    equipment_class,
    tool,
    tool_effects,
)
from beamfind.limits import ChannelPolicy, LimitsError
from beamfind.load.hooks import LoadHooks
from beamfind.load.limits import (
    INPUT,
    LOAD_LIMITS,
    LoadModelRow,
    bound,
    limit_line,
)
from beamfind.load.types import InputOffArgs, NoArgs
from beamfind.service_timer import OffMark, TimerBook, TimerHooks
from beamfind.transports.base import DeviceGone, Transport, TransportError
from beamfind.workers import (
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Priority,
    SequenceContext,
    UnitState,
)

# A restarted load's wait, the identity check, the stop and its reads, with room to
# spare.
TURN_OFF_S = 30.0

# All that a reply given in local shows. It names no one: a power cut does it too.
FOUND_LOCAL = "found in local: it was power-cycled, or its panel was taken back"
PAST_EVERYTHING = "bench_safe turns the input off past any lease or quarantine."

# What a sequence is for, which decides how it takes and leaves remote control.
type Purpose = Literal["stop", "write", "read", "query"]


def _described(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


@equipment_class
class LoadDriver(LoadHooks, Driver):
    """An electronic load with one input, ``INPUT``. While it is on, the load draws
    power from the source, whatever happens to Beamfind or the link.

    Remote control takes the panel from whoever is at it. So Beamfind keeps remote
    only while a session holds the load, and hands the panel back after everything
    else (``begin_write``)."""

    models: ClassVar[tuple[LoadModelRow, ...]]
    instrument_label = "load"
    output_bearing = True
    quarantine_exit = "safe"
    limits_model = LOAD_LIMITS

    # The model identified last. It outlives the connection: the limits and the
    # panel's own stop depend on it while the load can't be reached.
    row: LoadModelRow | None = None
    # The input's service timer, once the App has started (``_new_timer``).
    timer: TimerBook | None = None
    # The connection identified last (``identify``).
    _link: Transport | None = None
    # The purpose the class gave the sequence about to begin (``_sequence``).
    _named: tuple[SequenceContext, Purpose] | None = None
    # The open sequence, its purpose, whether it took remote, and what the takeover
    # check read in it.
    _framing: SequenceContext | None = None
    _purpose: Purpose = "query"
    _entered = False
    _checked: OutputState | None = None
    # The stop under way (``_turn_off``): whether Beamfind had left the load in remote,
    # and whether the stop found a takeover that it hasn't reported yet.
    _was_held = False
    _unreported = False

    @classmethod
    def check_class(cls) -> None:
        if hasattr(LoadDriver, "model"):
            raise TypeError("only a family may declare a load model")
        if not cls.output_bearing or cls.quarantine_exit != "safe":
            raise TypeError(
                "a load has an input to turn off and leaves quarantine through"
                " bench_safe"
            )
        if cls.limits_model is not LOAD_LIMITS:
            raise TypeError("loads share the limits_model of volts, amps and watts")
        if cls.local_key is None:
            raise TypeError("a load's panel can take control back: set local_key")
        if not all(isinstance(row, LoadModelRow) for row in cls.models):
            raise TypeError("models must contain LoadModelRow entries")
        for name in LoadHooks.__abstractmethods__:
            method = inspect.getattr_static(cls, name)
            if (
                not inspect.isfunction(method)
                or getattr(method, "__isabstractmethod__", False)
                or inspect.iscoroutinefunction(method)
                or inspect.isgeneratorfunction(method)
                or inspect.isasyncgenfunction(method)
            ):
                raise TypeError(
                    f"{cls.__name__} must implement {name} as a synchronous method"
                )
            count = len(inspect.signature(getattr(LoadHooks, name)).parameters)
            try:
                inspect.signature(method).bind(*([None] * count))
            except TypeError as e:
                raise TypeError(f"{cls.__name__}.{name} has the wrong signature") from e
        for name, method in vars(LoadDriver).items():
            if (
                inspect.isfunction(method)
                and inspect.getattr_static(cls, name) is not method
            ):
                raise TypeError(f"{name} belongs to the load class")
        if tool_effects(cls) != tool_effects(LoadDriver):
            raise TypeError("the load class declares all load tools")

    # Limits. A turn-off never reads them.

    def validate_unit(self, unit: UnitConfig) -> None:
        if unit.limits.keys() != {INPUT}:
            given = ", ".join(unit.limits) or "none"
            raise ConfigError(
                f"Load {unit.name} has one input, so it needs one limits table,"
                f" {INPUT}. You supplied {given}."
            )
        try:
            self._read_policy(unit, INPUT)
        except LimitsError as e:
            raise ConfigError(f"units.{unit.name}.limits: {e}") from None
        problem = self.unit_problem(unit)
        if problem is not None:
            raise ConfigError(f"Load {unit.name}: {problem}")

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        if channel != INPUT:
            return f"{self.unit.name} has no input {channel}, only {INPUT}"
        return None

    def _rated(self) -> LoadModelRow:
        """The row a "none" takes its number from."""
        if self.row is None:
            unit = self.unit.name
            raise ToolError(
                f"Beamfind hasn't identified {unit} yet, so it doesn't know the"
                " model's rating.",
                unit=unit,
                next_step=f"call {unit}_status, which identifies it",
            )
        return self.row

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit:
        """Volts and amps only, the kind a commit and a grant carry
        (``resolve_watts`` has the third)."""
        row = self._rated()
        return ChannelLimit(
            volts=bound(policy, "volts", row), amps=bound(policy, "amps", row)
        )

    def resolve_watts(self, policy: ChannelPolicy) -> float:
        return bound(policy, "watts", self._rated())

    def limit_lines(
        self,
        *,
        policies: Mapping[str, ChannelPolicy] | None = None,
        ranges: Mapping[str, LevelRange] | None = None,
    ) -> list[str]:
        if ranges is not None:  # a generator's kind of grant, never a load's
            return []
        if policies is None:
            policies = {INPUT: self.policy(INPUT)}
        return [limit_line(policy, self.row) for policy in policies.values()]

    # What is known of the input

    def _record(self, ctx: SequenceContext, live: OutputState) -> None:
        """Store the input's latest reading, or "unknown" before each new one. The
        snapshot and ``turned_on_by`` are replaced, never changed, so a reader on
        another thread never sees half a change."""
        observed = time.time()
        pending = self.timer.pending_op(INPUT) if self.timer else None
        timer_on = pending is not None if self.timer else None
        ctx.unit.snapshot = {
            "observed_at": observed,
            "channels": {INPUT: {"live": live, "timer_on": timer_on}},
        }
        ctx.unit.snapshot_at = observed
        if live == "off":
            ctx.unit.turned_on_by = {}
        elif live == "on" and pending is not None:
            # A new connection forgets what turned the input on. Its timer doesn't.
            ctx.unit.turned_on_by = {INPUT: pending}

    def _ask(self, ctx: SequenceContext) -> tuple[OutputState, bool]:
        """Read the input afresh: its state, and whether the load answered as it
        does in local. ``observe_reply`` stores a reading that comes."""
        self._record(ctx, "unknown")
        reply = self.read_input(ctx)
        if reply is None:
            return "unknown", False
        return self.input_state(reply), self.found_local(reply)

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        # A direct reading replaces the input's, even if it fails.
        if self.reads_input(parsed.entry.id):
            self._record(ctx, "unknown")

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        # Every reading of the input, the class's own and direct ones, is the latest.
        if self.reads_input(entry_id):
            self._record(ctx, self.input_state(reply))

    def identify(self, ctx: SequenceContext) -> Identity:
        # Until this identity is accepted, nothing known before it stands.
        self._framing = None
        self._record(ctx, "unknown")
        identity = self.check_identity(self.read_identity(ctx))
        self.row = identity.row
        if ctx.transport is not self._link:
            links = [link for link in (self._link, ctx.transport) if link is not None]
            self._link = ctx.transport
            restarted = [self.restarted(link) for link in links]  # each is asked
            if any(restarted):
                # Finding it in local is no takeover then.
                ctx.record_remote("local")
        self._withdraw_panel_notice(ctx)
        return identity

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._read_now(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        live = self._read_now(ctx)
        if live == "off":
            return []
        return [f"{INPUT} reads {live}" + ("" if live == "on" else " (not read off)")]

    def busy_reasons(self, state: UnitState) -> list[str]:
        unit = self.unit.name
        snapshot = state.snapshot if isinstance(state.snapshot, dict) else {}
        entry = (snapshot.get("channels") or {}).get(INPUT)
        live = entry.get("live") if isinstance(entry, dict) else None
        reasons = super().busy_reasons(state)
        if live == "on":
            reasons.append(
                f"{unit} {INPUT} last read on: {unit}_status reads it again, and"
                f" {unit}_input_off turns it off"
            )
        elif live != "off":
            reasons.append(
                f"{unit} {INPUT} last read unknown: {unit}_status reads it again, and"
                f" {unit}_input_off turns it off"
            )
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        messages, _ = self.read_messages(ctx)
        return messages

    # A link that failed

    def _panel_notice(self) -> str:
        return (
            f"Beamfind can't reach {self.unit.name} to send or verify a turn-off."
            f" {INPUT} stays unknown until read. {self.panel_stop()}"
        )

    def on_link_failure(self, ctx: SequenceContext) -> None:
        """The worker couldn't establish or recover the connection."""
        self._record(ctx, "unknown")
        ctx.unit.off_verified = False
        text = self._panel_notice()
        ctx.edit_notices(
            lambda notices: notices if text in notices else [*notices, text]
        )
        ctx.note(text)

    def _withdraw_panel_notice(self, ctx: SequenceContext) -> None:
        # The stop it gave may have been for another model than this one's.
        start = self._panel_notice().removesuffix(self.panel_stop())
        ctx.edit_notices(
            lambda notices: [n for n in notices if not n.startswith(start)]
        )

    # Remote control

    @contextmanager
    def _sequence(self, ctx: SequenceContext, purpose: Purpose) -> Iterator[None]:
        """A write sequence with its purpose named. ``turning_off`` can't name one:
        a direct query's sequence sets it too."""
        self._named = ctx, purpose
        try:
            with self.write_sequence(ctx, turning_off=purpose != "write"):
                yield
        finally:
            self._named = self._framing = None

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Put the load where the sequence's commands work.

        - A **stop** takes remote unless its own first look has just found the load
          still there (``_look_first``). Nothing refuses it.
        - Every other sequence first checks that a load Beamfind left in remote is
          still there (``_still_remote``). If not, nothing takes it back.
        - A **write** then needs remote and an input that reads off.
        - A **read** needs remote too, except where the user has the panel.
        - A direct **query** never takes remote.

        Only the class names a stop or a read. Any other sequence is a query with
        ``turning_off`` and a write without it."""
        if self._framing is ctx:
            raise RuntimeError("write sequences don't nest")
        named, self._named = self._named, None
        if named is not None and named[0] is ctx:
            purpose = named[1]
        else:
            purpose = "query" if turning_off else "write"
        self._framing, self._purpose = ctx, purpose
        self._entered = False
        self._checked = None
        if purpose == "stop":
            if ctx.unit.remote != "held":
                self._enter(ctx)
            return []
        if purpose == "write" and ctx.remote_hold() == "taken_back":
            self._refuse_taken_back(ctx)
        held = ctx.unit.remote == "held"
        if held and not self._still_remote(ctx):
            if purpose == "read":
                return []
            self._refuse_taken_back(ctx)
        if not held and purpose != "query":
            self._enter(ctx)
        if purpose == "write":
            self._require_off(self._ask(ctx)[0] if not held else self._checked)
        return []

    def end_write(self, ctx: SequenceContext) -> None:
        """Keep remote while a session holds the load, after a write, and after a stop
        of a load that was in remote before it with no takeover found. Otherwise a
        stop, or any sequence that took remote, hands the panel back."""
        entered, self._entered = self._entered, False
        self._framing = None
        stop = self._purpose == "stop"
        if not (entered or stop):
            return
        self._report_found(ctx)  # it decides who gets the panel
        may_keep = self._was_held if stop else self._purpose == "write"
        if may_keep and ctx.remote_hold() == "held":
            ctx.record_remote("held")
        else:
            self._leave(ctx)

    def hand_back(self, ctx: SequenceContext) -> None:
        """The worker's hand-back, once nobody holds the load."""
        if ctx.unit.remote == "held" and not self._still_remote(ctx):
            return  # the panel has control already
        self._leave(ctx)

    def _enter(self, ctx: SequenceContext) -> None:
        self._entered = True
        ctx.record_remote("unknown")
        self.enter_remote(ctx)

    def _leave(self, ctx: SequenceContext) -> None:
        ctx.record_remote("unknown")
        self.leave_remote(ctx)
        ctx.record_remote("local")

    def _still_remote(self, ctx: SequenceContext) -> bool:
        """The takeover check, by reading the input (``found_local``). A load found in
        local was power-cycled or its panel was taken back, and either way it is the
        user's until they approve bench_reclaim.

        Any other answer doesn't prove that nobody touched the panel. That is why
        everything that energizes reads again what it depends on."""
        self._checked, local = self._ask(ctx)
        if local:
            self._report_local(ctx)
        return not local

    def _report_local(
        self, ctx: SequenceContext, *, remote: Literal["local", "unknown"] = "local"
    ) -> None:
        """Report a takeover, which ends the leases and grants on the load. It can
        wait on the disk."""
        ctx.report_takeover("a read was answered as in local", remote=remote)
        # The worker's notice says that the user took the panel back, and how. In a
        # bench_safe it is written once the stop has answered, so it keeps those words.
        how = f", with its {self.local_key} key or its power switch."

        def reworded(notice: str) -> str:
            if not notice.startswith(TAKEN_BACK):
                return notice
            notice = notice.replace(
                f"{TAKEN_BACK} at", f"{TREATED_AS_TAKEN_BACK} at", 1
            )
            return notice.replace(how, f", {FOUND_LOCAL}.", 1)

        ctx.edit_notices(lambda notices: [reworded(n) for n in notices])

    def _refuse_taken_back(self, ctx: SequenceContext) -> NoReturn:
        unit = self.unit.name
        raise ToolError(
            f"{TREATED_AS_TAKEN_BACK} ({ctx.takeover_why or FOUND_LOCAL}), so nothing"
            " was changed",
            unit=unit,
            next_step=(
                "writes are refused until the user approves bench_reclaim; turning"
                f" off still works ({unit}_input_off, bench_safe)"
            ),
        )

    def _require_off(self, live: OutputState | None) -> None:
        """Refuse a write unless its own sequence read the input off."""
        unit = self.unit.name
        if live == "on":
            raise ToolError(
                f"{unit} {INPUT} is on, so nothing was changed.",
                unit=unit,
                next_step=f"turn it off with {unit}_input_off first",
            )
        if live != "off":
            raise ToolError(
                f"{unit} {INPUT} is unknown: it didn't read on or off, so nothing was"
                " changed.",
                unit=unit,
                next_step=(
                    f"{unit}_status reads it again, and {unit}_input_off turns it off"
                ),
            )

    def _read_now(self, ctx: SequenceContext) -> OutputState:
        """The input now, taking remote for the read where that is allowed. While
        the user has the panel it is unknown."""
        self._record(ctx, "unknown")
        if ctx.remote_hold() == "taken_back":
            return "unknown"
        with self._sequence(ctx, "read"):
            if self._checked is not None:  # the takeover check read it just now
                return self._checked
            return self._ask(ctx)[0]

    # The service timer

    def service_timer(self) -> TimerHooks:
        """The input's timer. A clean stop of the service ends it early, since a load
        left on goes on drawing with nothing to turn it off."""
        return TimerHooks(
            new_book=self._new_timer,
            turn_off=self._timer_off,
            clean_stop=self._clean_stop,
        )

    def _new_timer(
        self,
        unit: str,
        state_dir: Path,
        *,
        state: UnitState,
        clock: Callable[[], float],
        wall: Callable[[], float],
        edit_notices: Callable[[Callable[[list[str]], list[str]]], None],
        on_change: Callable[[], None],
    ) -> TimerBook:
        """The load's timer book, kept as ``timer``."""
        self.timer = TimerBook(
            unit,
            self.unit.instrument_serial,
            self.unit.limits,
            state_dir,
            instrument=self.instrument_label,
            off_tool=f"{unit}_input_off",
            clock=clock,
            wall=wall,
            edit_notices=edit_notices,
            on_change=on_change,
            on_update=partial(self._refresh_timer, state),
        )
        return self.timer

    def _refresh_timer(self, state: UnitState) -> None:
        """Show whether a timer is pending now beside the input's last reading."""
        if self.timer is None or state.snapshot is None:
            return
        timer_on = self.timer.pending_op(INPUT) is not None
        channels = {
            name: {**entry, "timer_on": timer_on}
            for name, entry in state.snapshot["channels"].items()
        }
        state.snapshot = {**state.snapshot, "channels": channels}

    def _timer_off(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]],
    ) -> OutputState:
        """The timer's own turn-off (``ChannelTurnOff``). The timer's item marks each
        one with ``sending`` and ends the timer itself."""
        report = self._turn_off(ctx, emergency=emergency, sending=sending)
        return report.outputs[channel]

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """Turn the input off if a timer is pending (``TimerHooks.clean_stop``). An
        input on without one was left on by choice, or turned on at the panel."""
        if self.timer is None or self.timer.pending_op(INPUT) is None:
            return False
        self._turn_off(ctx, emergency=ctx.identity_delegated)
        return True

    # Turning off

    def _turn_off(
        self,
        ctx: SequenceContext,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> SafeReport:
        """Every Beamfind turn-off. Once it runs, no lease, drain, quarantine, limit
        or reading stops it.

        1. A poisoned link, or any with ``emergency``, is cleared and its identity
           checked before any write.
        2. A load Beamfind left in remote is asked whether it is still there
           (``_look_first``), since a stop that took remote unasked would hide that
           its panel was taken back. Whatever the answer, the turn-off goes out.
        3. The input is off only if this connection's own read after the turn-off
           says so. If that read is answered as in local, the panel was unlocked in
           between and the turn-off may not have counted: it goes out once more.
        4. If a line that could be a reply turns up at any point after the turn-off,
           the input's reading may have answered something else, so it is unknown.
        5. A timer pending as the last turn-off went out ends once the input is off by
           those rules, and on nothing less. Saving that comes last. The timer's item
           does both itself (``sending``).

        A takeover is only remembered until the turn-off has been read back. Reporting
        it saves the leases and writes the journal, and the turn-off waits for
        neither. It is reported once, even by a stop that fails partway."""
        unit = self.unit.name
        transport = ctx.transport
        if transport is None:
            raise ToolError("Beamfind is not connected to the load.", unit=unit)
        if emergency or transport.poisoned:
            self._clear_link(ctx)
            self.identify(ctx)
        self._was_held = ctx.unit.remote == "held"
        self._unreported = False
        mark: OffMark | None = None

        def send_off() -> None:
            nonlocal mark
            if sending is not None:
                with sending():
                    self.send_off(ctx)
                return
            if self.timer is not None:
                mark = self.timer.before_off(INPUT)
            self.send_off(ctx)

        try:
            if self._was_held:
                self._look_first(ctx)
            self._record(ctx, "unknown")
            with self._sequence(ctx, "stop"):
                send_off()
                self._heard_reply(ctx)  # what came before the turn-off
                live, local = self._ask(ctx)
                if local:
                    self._unreported = True
                    self._enter(ctx)
                    send_off()
                    live, _ = self._ask(ctx)
                readings = self.read_measurements(ctx)
        finally:
            self._report_found(ctx)  # if the link failed before end_write could
        if self._heard_reply(ctx):
            live = "unknown"
            self._record(ctx, live)
        if live == "off":
            ctx.unit.off_verified = True
            detail = "off, read after the turn-off"
            if self.timer is not None and mark is not None:
                self.timer.verified_off(INPUT, mark)
                if problem := self.timer.write_end_record():
                    ctx.note(problem)
        elif live == "on":
            detail = "on, read after the turn-off"
        else:
            detail = "unknown: no reading after the turn-off that can be trusted"
        detail += f". It measures {readings}." if readings else ". No measurements."
        if live != "off":
            ctx.note(
                f"{unit} {INPUT} reads {live} after this turn-off. {self.panel_stop()}"
            )
        return SafeReport(unit=unit, outputs={INPUT: live}, details={INPUT: detail})

    def _heard_reply(self, ctx: SequenceContext) -> bool:
        """Note what the load sent unasked since the last look. Return whether any of
        it could be a reply."""
        messages, could_be_reply = self.read_messages(ctx)
        for message in messages:
            ctx.note(message)
        return could_be_reply

    def _look_first(self, ctx: SequenceContext) -> None:
        """Remember a takeover if a load Beamfind left in remote answers as in local.

        No failure here ends the stop but a lost connection, which it can't go on
        without: it starts again on a new one. Unless the load says that its input is
        on or off, the stop takes remote, which it may no longer have."""
        live, local = "unknown", False
        try:
            live, local = self._ask(ctx)
        except DeviceGone:
            raise
        except Exception as e:  # noqa: BLE001 - noted, and the turn-off goes on
            ctx.note(
                f"The check for a takeover failed ({_described(e)}). The turn-off went"
                " on without it."
            )
        self._unreported = local
        if live == "unknown":
            ctx.record_remote("local" if local else "unknown")
        if ctx.transport is not None and ctx.transport.poisoned:
            self._clear_link(ctx)
            self.identify(ctx)

    def _report_found(self, ctx: SequenceContext) -> None:
        """Report the takeover a stop found, unless it has done so already."""
        if not self._unreported:
            return
        self._unreported = False
        self._report_local(ctx, remote="unknown")
        ctx.note(
            f"{self.unit.name} was {FOUND_LOCAL}. Writes are refused until the user"
            " approves bench_reclaim."
        )

    def _clear_link(self, ctx: SequenceContext) -> None:
        try:
            ctx.clear()
        except DeviceGone:
            raise
        except Exception as e:
            self._record(ctx, "unknown")
            unit = self.unit.name
            raise ToolError(
                f"{unit}'s link couldn't be cleared: {_described(e)}",
                unit=unit,
                next_step=self.panel_stop(),
            ) from e

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, emergency=False)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, emergency=True)

    def _past_everything(self) -> str:
        return f"{PAST_EVERYTHING} If it can't confirm off: {self.panel_stop()}"

    @tool(
        name="input_off",
        title="Turn off the load's input",
        effect=Effect.CONFIGURE,
        on_invalid=lambda driver, _: driver._past_everything(),
    )
    async def input_off(self, call: CallContext, args: InputOffArgs) -> SafeReport:
        """Turn the load's input off and check that it stopped drawing.
        This jumps the queue without asking. It works while the user has the panel,
        then hands the panel back. That can interrupt someone at the panel. Check the
        reading for off, on or unknown."""
        unit = self.unit.name
        route = call.authority.route

        def turn_off(ctx: SequenceContext) -> SafeReport:
            report = self._turn_off(ctx, emergency=ctx.identity_delegated)
            if report.outputs[INPUT] != "off":
                ctx.note(PAST_EVERYTHING)
            return report

        async def submit() -> SafeReport:
            return await call.app.workers[unit].submit(
                turn_off,
                label=f"{unit}_input_off",
                authority=call.authority,
                writes=True,
                deadline_s=TURN_OFF_S,
                priority=Priority.SAFE,
                allow_unhealthy=route == "safe",
            )

        try:
            try:
                return await submit()
            except DeviceGone:
                # A load that restarts in the middle of a stop, or a cable plugged
                # back in, takes a new connection. The worker opens one, and checks
                # the identity again, only for a new call. Turning off twice is safe.
                return await submit()
        except Exception as error:
            raised = self._failed_stop(error)
            if raised is error:
                raise
            raise raised from error

    def _failed_stop(self, error: Exception) -> Exception:
        """What a failed turn-off raises: it always names bench_safe, which goes
        past a lease and a quarantine, and the panel."""
        raised = error
        if isinstance(error, TransportError):
            unit = self.unit.name
            raised = ToolError(
                f"{unit}'s link failed during the turn-off ({_described(error)})."
                f" {INPUT} is unknown.",
                unit=unit,
            )
            for note in getattr(error, "__notes__", ()):
                raised.add_note(note)
        shown = "\n".join([str(raised), *getattr(raised, "__notes__", ())])
        if "bench_safe" not in shown or self.panel_stop() not in shown:
            raised.add_note(self._past_everything())
        return raised

    # The other tools

    def _not_yet(self, name: str) -> NoReturn:
        unit = self.unit.name
        raise ToolError(
            f"{unit}_{name} isn't available yet, so nothing was sent.",
            unit=unit,
            next_step=f"{unit}_input_off and bench_safe work",
        )

    @tool(name="status", title="Load status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Read the load's input, mode, setpoint, readings, protection levels and timer.
        Not available yet. Reading takes remote control, which can interrupt someone
        at the panel."""
        self._not_yet("status")

    @tool(name="configure", title="Configure the load", effect=Effect.CONFIGURE)
    async def configure(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Change the load's mode or setpoint.
        Not available yet. It takes remote control, which can interrupt someone at the
        panel."""
        self._not_yet("configure")

    @tool(
        name="preview_input_on",
        title="Preview turning on the load's input",
        effect=Effect.PASSIVE,
    )
    async def preview_input_on(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Prepare the exact arguments for turning the load's input on.
        Not available yet. Reading takes remote control, which can interrupt someone
        at the panel."""
        self._not_yet("preview_input_on")

    @tool(name="input_on", title="Turn on the load's input", effect=Effect.ENERGIZE)
    async def input_on(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Turn on the load's input so it draws power from the source, within limits you approve.
        Not available yet. It takes remote control, which can interrupt someone at the
        panel."""
        # Nothing here turns the input on. The one method that will must check,
        # right before its send, that ctx.commit has run in the same sequence
        # (ctx.op_id is set): ctx.send doesn't refuse an energizing command that
        # was never committed.
        self._not_yet("input_on")

    @tool(name="limits_lower", title="Lower the load's limits", effect=Effect.CONFIGURE)
    async def limits_lower(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Tighten the load's voltage, current and power limits.
        Not available yet. It takes remote control, which can interrupt someone at the
        panel."""
        self._not_yet("limits_lower")

    @tool(
        name="limits_raise",
        title="Raise the load's limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(self, call: CallContext, args: NoArgs) -> ToolResult:
        """Loosen the load's voltage, current and power limits.
        Not available yet. It takes remote control, which can interrupt someone at the
        panel."""
        self._not_yet("limits_raise")
