"""A pending arm (Task 22) and what is seen of it between its calls.

``scope_arm`` leaves a Single waiting for its trigger and records a ``PendingArm``
on the driver, one per unit; ``scope_fetch`` takes its record. Each poll of the arm,
the fetch's own included, updates its ``WatchRecord``. The watch's own polls are
Task 23's. Every time is from ``App.wall``.

The arm ends with the driver's ``end_arm``: a fetch's result or refusal, a cancel
(``scope_configure`` with ``{"run": false}`` alone), or, from Task 23, the watch's
poll, its ``on_drop`` and the lease-end clean-up. ``end_arm`` takes no I/O and
waits on nothing but a lock held only to swap the record, so the worker's thread
can call it from ``on_drop`` ahead of its next item.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from beamfind.scope.capture import ReadyResult, _Plan


@dataclass
class WatchRecord:
    """What the arm's polls have seen: the request of the last state read that
    showed READY while running (``last_ready_wall``), the reply of the first that
    showed TRIG while running (``first_triggered_wall``, None if no running poll
    saw one), the reply of the first poll that read the scope stopped
    (``done_wall``), and anything a poll couldn't explain."""

    last_ready_wall: float | None = None
    first_triggered_wall: float | None = None
    done_wall: float | None = None
    unexplained: list[str] = field(default_factory=list)
    polls: int = 0

    @property
    def bracket(self) -> tuple[float, float] | None:
        """When the trigger came: after the last READY read went out, and by the
        first TRIG's reply or, with none seen, the Single seen done (Design 5.4)."""
        upper = self.first_triggered_wall
        if upper is None:
            upper = self.done_wall
        if self.last_ready_wall is None or upper is None:
            return None
        if upper < self.last_ready_wall:
            return None
        return (self.last_ready_wall, upper)


@dataclass
class PendingArm:
    """One unit's arm, from ``scope_arm`` to its end.

    ``session_key`` is the arming session's raw token, as the leases take it;
    ``run_at`` the worker clock at the RUN; ``armed_wall`` when ``scope_arm``
    returned; ``generation`` the connection it ran on, and ``lease_epoch`` the
    unit's lease number as the arm was published, its claim given up and its
    automatic lease set; ``plan`` the record as read at the arm, for the fetch
    (``capture._Plan``)."""

    session_key: str
    session_public_id: str
    channels: list[str]
    trigger_mode_to_restore: str
    settings_at_arm: dict
    armed_wall: float
    generation: int
    lease_epoch: int
    ready: ReadyResult
    run_at: float
    plan: _Plan
    watch: WatchRecord


class ArmView(BaseModel):
    """A pending arm as ``<unit>_status`` shows it: who armed, when, what its
    polls have seen, and, if the arm can no longer be fetched, why (``lost``)."""

    session_public_id: str
    armed_wall: float
    last_ready_wall: float | None
    first_triggered_wall: float | None
    done_wall: float | None
    unexplained: list[str]
    polls: int
    bracket: tuple[float, float] | None
    lost: str | None

    @classmethod
    def of(cls, arm: PendingArm, lost: str | None) -> ArmView:
        watch = arm.watch
        return cls(
            session_public_id=arm.session_public_id,
            armed_wall=arm.armed_wall,
            last_ready_wall=watch.last_ready_wall,
            first_triggered_wall=watch.first_triggered_wall,
            done_wall=watch.done_wall,
            unexplained=list(watch.unexplained),
            polls=watch.polls,
            bracket=watch.bracket,
            lost=lost,
        )
