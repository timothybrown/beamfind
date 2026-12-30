"""Outputs that Beamfind reads and switches off, whatever else it can do with them:
``SwitchedOutputs``. It reads them, stops them, tries again by the service timer, and says
what an output last read. Every generator is on it.

A family names its outputs (``switched``), and says how to read one and how to send its OFF
(``OutputHooks``)."""

import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from beamfind.instruments.base import Driver, OutputState, SafeReport, ToolError
from beamfind.output import readings as output_readings
from beamfind.service_timer import TimerBook, TimerHooks
from beamfind.transports.base import DeviceGone
from beamfind.words import listed
from beamfind.workers import Health, SequenceContext, UnitState

# A link clear, the identity check, every OFF and every read, with room to spare.
TURN_OFF_S = 30.0


def described(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


class OutputHooks(ABC):
    """What a family supplies for that."""

    # untested: sdg-off-gap
    # untested: dg1000z-off-gap
    # Seconds between one channel's first OFF of a stop and the next one's, for a family
    # that can lose one that comes too soon after another. The first waits for nothing.
    off_gap_s = 0.0

    @abstractmethod
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """On or off as read, else unknown. Never infer it from other state."""

    # untested: dg1000z-gated-unknown
    def unknown_because(self, channel: str) -> str | None:
        """Why the channel last read unknown although the generator answered, in sentences
        that also say how to end that, or None. The status and a stop's result say it."""
        return None

    # untested: dg1000z-gated-unknown
    def held_by_mode(self, channel: str) -> bool:
        """Whether the channel's own switch was just read as off, and only a mode chosen
        at the panel, read right after it, keeps the channel unknown. A stop doesn't go on
        with that. Never say it of an answer that is missing or unclear."""
        return False

    @abstractmethod
    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        """Send the channel's turn-off, and nothing else."""


class SwitchedOutputs(OutputHooks, Driver):
    """See the module docstring. A class on it declares the turn-off tool."""

    timer: TimerBook | None = None
    # The sequence that the stored readings are from.
    _recorded: SequenceContext | None = None

    @property
    @abstractmethod
    def switched(self) -> Collection[str]:
        """The names of the outputs, in order."""

    def _end_covers(self, channels: Iterable[str] | None = None) -> None:
        """End what lets a session change these channels live, for a class that has it."""

    def _record(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, OutputState],
        *,
        whole: bool = False,
    ) -> None:
        """Store fresh output readings as ``output_readings.store`` does. The first of a
        sequence leaves every other output unknown, since somebody may have used the
        panel after they were read."""
        whole = whole or self._recorded is not ctx
        self._recorded = ctx
        observed = self.timer.wall() if self.timer else time.time()
        timed = output_readings.store(
            ctx.unit, self.switched, readings, self.timer, observed, whole=whole
        )
        # A reconnect drops ownership, but the timer follows the instrument.
        ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **timed}
        channels = ctx.unit.snapshot["channels"]
        if readings and all(c["live"] == "off" for c in channels.values()):
            self._withdraw_panel_notice(ctx)

    def _read_outputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        """Read every output afresh. Whatever happens, store what was read and
        leave the rest unknown."""
        readings: dict[str, OutputState] = {}
        try:
            for ch in self.switched:
                readings[ch] = self.output_now(ctx, ch)
        finally:
            self._record(ctx, readings, whole=True)
        return readings

    def output_now(self, ctx: SequenceContext, channel: str) -> OutputState:
        """Read the channel's output. ``observe_reply`` stores the reading; a
        read that fails leaves the output unknown."""
        try:
            reading = self.read_output(ctx, channel)
        except BaseException:
            self._end_covers([channel])
            self._forget(ctx, channel)
            raise
        if reading != "on":
            self._end_covers([channel])
        return reading

    def _forget(self, ctx: SequenceContext, channel: str) -> None:
        """Before a write to the channel: unknown until read again."""
        self._record(ctx, {channel: "unknown"})

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._read_outputs(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        return output_readings.not_off(self._read_outputs(ctx))

    def idle_read(self) -> Callable[[SequenceContext], dict | None]:
        return self._idle_snapshot

    def _idle_snapshot(self, ctx: SequenceContext) -> dict | None:
        """The outputs for the check before a restart, and nothing else: an error
        already queued is left for the next call to report. The user keeps the panel
        meanwhile, as the AFG2021 showed on the bench."""
        try:
            return None if ctx.turn_off_waiting else self.snapshot(ctx)
        finally:
            ctx.skip_error_collection()

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """Each output unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        stop_tool = f"{unit}_{self.turn_off_suffix}"
        reasons = [] if state.unreachable else super().busy_reasons(state)
        way = f"{unit}_status reads it again"
        if not trust_off:
            way += " (after bench_reclaim, if its panel was taken back)"
        busy = output_readings.not_idle(state, self.switched, trust_off=trust_off)
        for ch, live in busy.items():
            found = f"last read {live}"
            if live == "off":
                found = (
                    "unknown, since it could have been turned on after the last read"
                )
            if state.health is Health.QUARANTINED:
                stop = "the generator is set aside after a fault, and"
                stop += f" {stop_tool} or bench_safe turns it off and reads it again"
            elif live == "on":
                stop = f"{way}, and {stop_tool} requests a stop"
            else:
                stop = way
            reasons.append(f"{unit} {ch} {found}: {stop}")
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    def _panel_notice(self, channels: Iterable[str]) -> str:
        channels = list(channels)
        stay = "stays" if len(channels) == 1 else "stay"
        return (
            f"Beamfind can't reach {self.unit.name} to send or verify a turn-off."
            f" {listed(channels)} {stay} unknown until read. {self.panel_stop()}"
        )

    def on_link_failure(self, ctx: SequenceContext) -> None:
        """The worker couldn't establish or recover the connection."""
        self._record(ctx, {}, whole=True)
        ctx.unit.off_verified = False
        self._stand_panel_notice(ctx)
        ctx.note(self._panel_notice(self.switched))

    def _stand_panel_notice(self, ctx: SequenceContext) -> None:
        text = self._panel_notice(self.switched)
        ctx.edit_notices(
            lambda notices: notices if text in notices else [*notices, text]
        )

    def _withdraw_panel_notice(self, ctx: SequenceContext) -> None:
        text = self._panel_notice(self.switched)
        if text in ctx.unit.notices:
            ctx.edit_notices(lambda notices: [n for n in notices if n != text])

    def _clear_link(self, ctx: SequenceContext) -> None:
        """The family's transport clear. Only a clear that ends in step unpoisons
        the link; one that fails raises, and nothing more is sent."""
        ctx.clear()
        # Cleared, the link no longer needs the panel, whatever the outputs read.
        self._withdraw_panel_notice(ctx)

    def _turn_off(
        self,
        ctx: SequenceContext,
        channels: list[str],
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager] = nullcontext,
        timer_item: bool = False,
    ) -> SafeReport:
        """Every Beamfind turn-off. A poisoned link is cleared first, and on
        the emergency route the identity is checked before any write. Then
        OFF goes to each channel, ``off_gap_s`` apart, and every output is read afresh.
        One of these channels that still reads on gets OFF once more and is read again.
        That needs an answer, and the first OFFs don't. Once this
        sequence runs, no lease, drain, quarantine or reading stops it. Nothing
        here waits on the disk before an OFF."""
        # Any turn-off, by any route, ends the covers on its channels.
        self._end_covers(channels)
        unit = self.unit.name
        transport = ctx.transport
        if transport is None:
            raise ToolError("Beamfind is not connected to the generator.", unit=unit)
        if transport.poisoned:
            try:
                self._clear_link(ctx)
            except DeviceGone:
                raise
            except Exception as e:
                self._end_covers()
                self._record(ctx, {}, whole=True)
                self._stand_panel_notice(ctx)
                stop = self._panel_notice(channels)
                raise ToolError(
                    f"{unit}'s link couldn't be cleared: {described(e)}",
                    unit=unit,
                    errors=[stop],
                    next_step=self.panel_stop(),
                ) from e
            ctx.note(f"{ctx.unit.busy or 'the turn-off'} cleared the link first")
        if emergency:
            self.identify(ctx)
        # The timer item takes its own marks and writes one record after all
        # due channels. Other callers own the marks for this sequence.
        book = None if timer_item else self.timer
        marks = {}
        verified = False
        readings: dict[str, OutputState] = {}
        read = lost = False

        def send(ch: str) -> None:
            readings[ch] = "unknown"  # until it's read after this
            if book is not None:
                marks[ch] = book.before_off(ch)
            with sending():
                self.send_off(ctx, ch)

        def was_read(ch: str) -> None:
            nonlocal verified
            if book is not None and ch in marks and readings[ch] == "off":
                book.verified_off(ch, marks[ch])
                verified = True

        try:
            with self.write_sequence(ctx, turning_off=True) as found:
                self._record(ctx, dict.fromkeys(channels, "unknown"))
                for ch in channels:
                    # untested: sdg-off-gap
                    if ch != channels[0] and self.off_gap_s:
                        self.sleep(self.off_gap_s)
                    send(ch)
                try:
                    for ch in self.switched:
                        readings[ch] = self.output_now(ctx, ch)
                        was_read(ch)
                    # A generator can lose an OFF that comes while it still carries out
                    # something else. The reading has waited for that, so this one can't
                    # get lost the same way, nor behind the next channel's.
                    for ch in channels:
                        if readings[ch] == "on":
                            send(ch)
                            readings[ch] = self.output_now(ctx, ch)
                            was_read(ch)
                finally:
                    self._record(ctx, readings, whole=True)
                read = True
                # end_write reads the error queue next. A link lost there
                # leaves every output unknown.
        except Exception as error:
            # The timer's item keeps the reading it saw after its OFF: the
            # fault came after it, and recovery follows this item.
            if not (timer_item and read):
                raise
            ctx.note(f"the link failed after the turn-off read: {described(error)}")
            lost = True
        finally:
            # A later read or cleanup can lose the link. The verified end
            # still stands, even though the current output is now unknown.
            if verified and book is not None and (problem := book.write_end_record()):
                ctx.note(problem)
        if not lost and readings and all(v == "off" for v in readings.values()):
            ctx.unit.off_verified = True
        report = SafeReport(
            unit=unit,
            outputs=readings,
            details={
                ch: (
                    f"{live}, read after the turn-off"
                    if live != "unknown"
                    else f"unknown after the turn-off: {why}"
                    if (why := self.unknown_because(ch))
                    else "unknown: the output couldn't be read after the turn-off"
                )
                for ch, live in readings.items()
            },
            cannot_switch=list(self.fixed_outputs().values()),
            errors=found,
        )
        unknown = [ch for ch in channels if readings[ch] == "unknown"]
        report._held.update(filter(self.held_by_mode, unknown))
        return report

    def turn_off_channel(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager] = nullcontext,
    ) -> OutputState:
        """The service timer's turn-off of its own channel (its ChannelTurnOff),
        with ``emergency=ctx.identity_delegated``. ``sending`` wraps the OFF
        alone. It only sends and reads: the timer's item takes the marks, ends
        the obligations and writes the end record itself. Every output read
        off sets ``off_verified``, as bench_safe's turn-off does. Returns the
        channel's reading after the OFF. A stop that goes on is over once only a mode
        keeps the channel unknown."""
        report = self._turn_off(
            ctx, [channel], emergency=emergency, sending=sending, timer_item=True
        )
        if channel in report._held and self.timer and not self.timer.in_doubt():
            self.timer.stop_over(channel)
        return report.outputs.get(channel, "unknown")

    def _first_off(
        self, ctx: SequenceContext, channel: str, wait: bool, sending: Callable
    ) -> None:
        """The book's ``first_off``. The channel is unknown until ``turn_off_channel``
        reads it."""
        self._end_covers([channel])
        self._record(ctx, {channel: "unknown"})
        # untested: sdg-off-gap
        if wait and self.off_gap_s:
            self.sleep(self.off_gap_s)
        sending()
        self.send_off(ctx, channel)

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """As the service stops, one more OFF for what somebody's stop hasn't read off
        yet. Every other output stays as it is."""
        going = self.timer.stopping()
        if not going:
            ctx.skip_error_collection()
            return False
        outputs = self._turn_off(ctx, going, emergency=ctx.identity_delegated).outputs
        for channel in going:
            if outputs[channel] == "off":
                self.timer.stop_over(channel)
        return True

    def _book_for(self, unit: str, *rest: Any, **options: Any) -> TimerBook:
        off_tool = f"{unit}_{self.turn_off_suffix}"
        words = {"instrument": self.instrument_label, "off_tool": off_tool}
        return TimerBook(unit, *rest, **words, **options)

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
        """The generator's book, kept as ``timer``: for the instrument's serial
        and every channel, refreshing ``state``'s timer flags whenever the
        obligations change."""
        self.timer = self._book_for(
            unit,
            self.unit.known_as,
            self.switched,
            state_dir,
            clock=clock,
            wall=wall,
            edit_notices=edit_notices,
            on_change=on_change,
            on_update=lambda: output_readings.refresh_timers(state, self.timer),
        )
        self.timer.first_off = self._first_off
        return self.timer

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._everything_off(ctx, emergency=False)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """Clear the connection to a quarantined or wedged generator and check
        its identity. Request a stop on each switchable output and read it."""
        return self._everything_off(ctx, emergency=True)

    def _everything_off(self, ctx: SequenceContext, *, emergency: bool) -> SafeReport:
        report = self._turn_off(ctx, list(self.switched), emergency=emergency)
        for channel, state in report.outputs.items():
            if state != "off":
                ctx.note(f"{channel} reads {state} after this. {self.panel_stop()}")
        return report

    def _stop_asked_for(
        self, ctx: SequenceContext, named: list[str] | None
    ) -> SafeReport:
        """What the class's turn-off tool gives ``own_stop`` to run."""
        channels = named or list(self.switched)
        report = self._turn_off(ctx, channels, emergency=ctx.identity_delegated)
        left = [ch for ch in channels if report.outputs.get(ch) != "off"]
        if left:
            read = ", ".join(f"{ch} reads {report.outputs.get(ch)}" for ch in left)
            ctx.note(f"{read} after this turn-off. {self.stop_failed()}")
        return report

    def _timer_hooks(self) -> TimerHooks:
        """What ``service_timer`` gives."""
        going = self.timer is not None and self.timer.stopping()
        return TimerHooks(
            new_book=self._new_timer,
            turn_off=self.turn_off_channel,
            clean_stop=self._clean_stop if going else None,
        )
