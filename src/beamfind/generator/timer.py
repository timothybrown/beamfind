"""The generator's service timer: the shared one (``beamfind.service_timer``) in
the generator's words, under the names the generator and its tests use.

What stays the generator's: its book (``TimerBook``), whose texts call the
instrument a generator and name its output_off tool, and the clock that counts
time spent in suspend, with the start-up refusal that names generator timers.
"""

import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from beamfind import service_timer
from beamfind.service_timer import (
    END_RECORD,
    END_RECORDS,
    MAX_TIMER_S,
    MIN_TIMER_S,
    NOTICE_PREFIX,
    RETRY_S,
    TIMER_AUTHORITY,
    TIMER_DETAIL,
    TIMER_ITEM_S,
    TIMER_LABEL,
    BadTimerDetail,
    ChannelTurnOff,
    Claim,
    Ended,
    Obligation,
    OffMark,
    Reading,
    Replayed,
    Result,
    Stamps,
    Submit,
    TimerAttempt,
    TimerItem,
    TimerPlan,
    TimerStopped,
    Wakeup,
    replay,
    run_due,
    run_timer,
    sync_notices,
    timer_item,
)
from beamfind.stores import write_json_atomic

__all__ = [
    "BOOTTIME_REQUIRED",
    "END_RECORD",
    "END_RECORDS",
    "MAX_TIMER_S",
    "MIN_TIMER_S",
    "NOTICE_PREFIX",
    "RETRY_S",
    "TIMER_AUTHORITY",
    "TIMER_DETAIL",
    "TIMER_ITEM_S",
    "TIMER_LABEL",
    "BadTimerDetail",
    "ChannelTurnOff",
    "Claim",
    "Ended",
    "Obligation",
    "OffMark",
    "Reading",
    "Replayed",
    "Result",
    "Stamps",
    "Submit",
    "TimerAttempt",
    "TimerBook",
    "TimerItem",
    "TimerPlan",
    "TimerStopped",
    "Wakeup",
    "replay",
    "run_due",
    "run_timer",
    "suspend_counting_clock",
    "sync_notices",
    "timer_item",
    "write_json_atomic",
]

BOOTTIME_REQUIRED = (
    "Beamfind requires Linux CLOCK_BOOTTIME to count time spent in suspend"
    " for arming grants and generator timers."
)


def suspend_counting_clock() -> Callable[[], float]:
    """The Linux clock that counts time spent in suspend."""
    boottime = getattr(time, "CLOCK_BOOTTIME", None)
    if boottime is None:
        raise RuntimeError(BOOTTIME_REQUIRED)

    def clock() -> float:
        return time.clock_gettime(boottime)

    return clock


class TimerBook(service_timer.TimerBook):
    """A generator's book: the shared one, whose texts call the instrument a
    generator and name its output_off tool, on the suspend-counting clock unless
    given ``clock``. The rest of its arguments are the shared book's."""

    def __init__(
        self,
        unit: str,
        serial: str,
        channels: Iterable[str],
        state_dir: Path,
        *,
        clock: Callable[[], float] | None = None,
        **options: Any,
    ) -> None:
        super().__init__(
            unit,
            serial,
            channels,
            state_dir,
            instrument="generator",
            off_tool=f"{unit}_output_off",
            clock=suspend_counting_clock() if clock is None else clock,
            **options,
        )
