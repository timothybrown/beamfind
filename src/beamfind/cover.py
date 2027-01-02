"""The cover: what an approved turn-on or live change leaves its session.

A cover is a session's approval to change a live output inside the envelope it
approved, without a new prompt. The envelope is a value the instrument's class
defines: whatever its approval bounds. A cover lives in memory only, so a
service restart ends every cover.

**The book** (``CoverBook``), one per instrument, holds one cover per channel.
The class records a cover once a channel reads on after an approved turn-on or
live change, and ends it (``end``) on a reading that isn't on, a read that
fails, a lost link, a failed identity check and the start of any turn-off.

**Judging a cover** (``usable``). A cover belongs to the session's token, so it
lasts across that session's reconnects, and no other session may use it. It
ends, judged in this order, once the instrument has reconnected, a stop has
run, its deadline has passed (or there is no clock to judge one by), or the
grant behind it has ended. The reason given for each is the class's own
(``CoverReasons``).
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from beamfind.workers import SequenceContext


@dataclass(frozen=True)
class Cover[Envelope]:
    """What a turn-on or a live change approved for its session on one channel."""

    channel: str
    session: str | None
    op_id: str
    generation: int
    safe_epoch: int
    # On the service timer's clock; None for a timer of "none".
    deadline: float | None
    # The class's own value for what the approval bounds.
    envelope: Envelope
    grant_id: str | None
    # How often the notes on its wiring had changed as the call began.
    rewired: int = 0


@dataclass(frozen=True)
class CoverReasons:
    """The class's words for why a session can't use a cover on a channel. Each
    is a template that names the channel as ``{channel}`` and may name the
    instrument as ``{name}``."""

    # The channel holds no cover.
    missing: str
    # The cover is another session's, and stands for that session.
    other_session: str
    # Each of the rest ends the cover. The instrument reconnected since it was
    # approved.
    reconnected: str
    # A stop ran since it was approved: bench_safe, or the instrument's own.
    stopped: str
    # Its deadline passed, or there is no clock to judge one by.
    deadline: str
    # The grant behind it ended.
    grant_ended: str


class CoverBook[Envelope]:
    """An instrument's covers, one per channel, judged in its class's words."""

    def __init__(self, reasons: CoverReasons) -> None:
        self.reasons = reasons
        self.covers: dict[str, Cover[Envelope]] = {}

    def end(self, channels: Iterable[str] | None = None) -> None:
        """End the covers on ``channels`` (every channel by default)."""
        covers = self.covers
        for channel in list(covers) if channels is None else list(channels):
            covers.pop(channel, None)

    def usable(
        self,
        ctx: SequenceContext,
        channel: str,
        arming: object | None,
        *,
        name: str,
        clock: Callable[[], float] | None,
    ) -> tuple[Cover[Envelope] | None, str]:
        """This session's cover on ``channel`` if it may still be used, else None
        and why not. A cover that has ended for every session is dropped.
        ``name`` is the instrument's; ``clock`` is the service timer's, read only
        to judge a deadline, and None when there is no timer."""
        reasons = self.reasons
        cover = self.covers.get(channel)
        if cover is None:
            return None, reasons.missing.format(channel=channel, name=name)
        if cover.session != ctx.authority.session:
            return None, reasons.other_session.format(channel=channel, name=name)
        why = None
        if cover.generation != ctx.unit.generation:
            why = reasons.reconnected
        elif cover.safe_epoch != ctx.unit.safe_epoch:
            why = reasons.stopped
        elif cover.rewired != ctx.unit.rewired:  # also one that was put aside meanwhile
            why = reasons.missing
        elif cover.deadline is not None and (
            clock is None or clock() >= cover.deadline
        ):
            why = reasons.deadline
        elif cover.grant_id is not None:
            active = getattr(arming, "active", None)
            grant = active(ctx.authority.session) if active is not None else None
            if grant is None or grant.id != cover.grant_id:
                why = reasons.grant_ended
        if why is not None:
            self.end([channel])
            return None, why.format(channel=channel, name=name)
        return cover, ""
