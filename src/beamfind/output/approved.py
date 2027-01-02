"""The frame of an approved change: a turn-on, or a live change that asks first."""

from typing import Self

from beamfind.cover import Cover
from beamfind.effects import Effect
from beamfind.service_timer import TimerBook, TimerPlan
from beamfind.workers import APPROVED_WAIT_S, SequenceContext, Status


class ApprovedChange:
    """One such call, opened around its write sequence. As it closes, whatever happened,
    it settles the timer once, with what the worker journals."""

    def __init__(self, ctx: SequenceContext, timer: TimerBook | None) -> None:
        self.ctx, self.timer = ctx, timer
        self.op_id: str | None = None
        self.status: Status = "unknown"
        # Before the call's last checks, so a note that changes after them ends its cover.
        self.rewired = ctx.unit.rewired

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _: object, error: BaseException | None, __: object) -> None:
        if error is not None:
            self.status = "failed" if self.ctx.unsent else "unknown"
        if self.op_id is not None:
            self.timer.settle(self.op_id, self.status)

    def commit(self, plan: TimerPlan, detail: dict, values: dict) -> None:
        """Commit, then start the timer, with nothing sent between. ``plan`` is made last
        before this, on every output that the change makes live: that can be more than the
        call named. Each needs its final values, since the gate judges only those."""
        if missing := [name for name in plan.channels if name not in values]:
            raise ValueError(f"no final values for {', '.join(missing)}")
        self.plan = plan
        self.op_id = self.ctx.commit(
            Effect.ENERGIZE, {**detail, **plan.detail()}, values, timer_s=plan.timer_s
        )
        self.timer.begin(self.op_id, plan)
        # Until the caller says more: the worker takes a call that returns for done.
        self.outcome("unknown", {"reason": "the call gave no outcome"})

    def stop_line(
        self, passed: str, stopped: str, wait_s: float = 0.0, own_s=APPROVED_WAIT_S
    ) -> str:
        """Asked right before each ON or live write: ``passed`` if the deadline is no more
        than ``wait_s`` away, ``stopped`` if the timer loop has, that it's too late if a
        busy bus has held the call up on a network, else empty. ``own_s`` is when that is on
        an instrument's own port. The call still needs time after it, to read back."""
        most, why = APPROVED_WAIT_S, "The bus was busy"
        if getattr(self.ctx.transport, "own_port", False):
            most, why = own_s, "Its port was busy, or it answers slowly"
        networked = getattr(self.ctx.transport, "networked", False)
        if networked and self.ctx.authority.waited() > most:
            return f"{why}, and it's been more than {most:g} s since your Yes."
        if self.timer.expired(self.plan, wait_s):
            return passed
        return stopped if self.timer.is_stopped() else ""

    def outcome(self, status: Status, detail: dict) -> None:
        """What the journal and the timer both get, unless something raises after it.
        ``failed`` only if nothing went live, since it drops the timer of every output
        in the plan. If some did, it's ``unknown``."""
        self.status = status
        self.ctx.set_outcome(status, detail)

    def cover[Envelope](self, channel: str, envelope: Envelope) -> Cover[Envelope]:
        """The cover to leave on ``channel``. Its count of stops is the call's own, so a
        stop accepted since the call was made ends it."""
        by, unit = self.ctx.authority, self.ctx.unit
        return Cover(
            channel=channel,
            session=by.session,
            op_id=self.op_id,
            generation=unit.generation,
            safe_epoch=self.ctx.safe_epoch,
            deadline=self.plan.deadline,
            envelope=envelope,
            grant_id=by.grant_id if by.route == "arming" else None,
            rewired=self.rewired,
        )
