"""Judge what Beamfind claims about a recording by what the simulator knows.

It asks nothing of Beamfind. Its input is the simulator's own list of acquisitions,
when the call began, and the claim. A yes has to be true. "Not known" is always
allowed, but ``Judge.not_known`` counts it by signal and sequence, so that an ordinary
signal that often gets it shows up.

1. All samples of all channels are those of one record, in order, with the right volts
   and times. Unless the claim says whole, it may be a record that was cut short, and
   then every sample is what the memory held.
2. New: that record began after the call did.
3. Triggered: by its trigger or the Force key, or by Beamfind's own force.
4. Whole: it was triggered and filled to its end, every point is there, and the
   settings in the claim are the record's. A claim can leave the last moment open
   (``open_s``), and then it only has to be filled up to there.

Records can hold the same samples, as those of a steady level do. The claim then only
has to be true of one of them.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from math import isclose
from typing import Any, Literal, Protocol

import numpy as np

CODE = 0.05  # how far a sample may be off, in codes
POINT = 0.5  # and a time, in points
CAUSES = {
    "trigger or key": ("trigger", "force key"),
    "forced by Beamfind": ("force command",),
}


class Record(Protocol):
    """What the judge asks of a simulator's record (``Acquisition``)."""

    number: int
    began: float
    by: str | None  # what triggered it
    whole: bool
    pieces: tuple  # empty: it never got into the memory
    filled: tuple[int, int]  # its own points, the first and the one after the last
    settings: Any

    @property
    def channels(self) -> tuple[str, ...]: ...

    def volts(self, name: str) -> np.ndarray: ...

    def numbers(self, name: str) -> tuple[float, int, int]: ...


@dataclass(frozen=True)
class ClaimedChannel:
    """Samples in volts from the record's first point on, the first one's time counted
    from the trigger, the time from one to the next, and the channel's settings."""

    volts: np.ndarray
    start_s: float
    step_s: float
    settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Claim:
    """What a result says of a recording. False and None are "not known"."""

    channels: Mapping[str, ClaimedChannel]
    new: bool = False
    triggered: Literal["trigger or key", "forced by Beamfind"] | None = None
    whole: bool = False
    settings: Mapping[str, Any] = field(default_factory=dict)
    open_s: float = 0.0


def _same(claimed: Any, true: Any) -> bool:
    if isinstance(true, float):
        return isclose(claimed, true, rel_tol=1e-5, abs_tol=1e-15)
    return claimed == true


def _holds(record: Record, claim: Claim) -> bool:
    """Whether all the claimed samples are this record's."""
    for name, channel in claim.channels.items():
        if name not in record.channels:
            return False
        true = record.volts(name)[: len(channel.volts)]
        if true.shape != channel.volts.shape:
            return False
        code = record.numbers(name)[0]
        if not (np.abs(channel.volts - true) <= CODE * code).all():
            return False
    return True


def _wrong(record: Record, claim: Claim, call_began: float) -> list[str]:
    """What the claim says that isn't true of this record."""
    wrong, true = [], record.settings
    for name, channel in claim.channels.items():
        last = len(channel.volts) - 1
        first_off = channel.start_s - true.start_s
        last_off = first_off + last * (channel.step_s - 1 / true.rate)
        if max(abs(first_off), abs(last_off)) * true.rate > POINT:
            wrong.append(f"times: {name}'s aren't the record's")
    if claim.new and record.began < call_began:
        wrong.append("new: the record began before the call")
    if claim.triggered and record.by not in CAUSES[claim.triggered]:
        wrong.append(f"triggered: {claim.triggered}, but it was {record.by}")
    if claim.whole:
        left_s = (true.points - record.filled[1]) / true.rate
        if not record.whole and (record.by is None or left_s > claim.open_s):
            wrong.append("whole: the record was cut short")
        if any(len(c.volts) != true.points for c in claim.channels.values()):
            wrong.append("whole: points are missing")
        for name, value in claim.settings.items():
            if not _same(value, getattr(true, name)):
                wrong.append(f"settings: {name} was {getattr(true, name)}")
        for channel, claimed in claim.channels.items():
            for name, value in claimed.settings.items():
                was = getattr(true.channel(channel), name)
                if not _same(value, was):
                    wrong.append(f"settings: {channel}'s {name} was {was}")
    return wrong


class Judge:
    def __init__(self) -> None:
        self.claims: Counter[tuple[str, str]] = Counter()  # by signal and sequence
        self.not_known: Counter[tuple[str, str, str]] = Counter()  # and which word

    def judge(
        self,
        records: Iterable[Record],
        call_began: float,
        claim: Claim,
        *,
        signal: str = "",
        sequence: str = "",
    ) -> list[str]:
        """Everything in the claim that isn't true. Empty if it's right."""
        self.claims[signal, sequence] += 1
        for word in ("new", "triggered", "whole"):
            if not getattr(claim, word):
                self.not_known[signal, sequence, word] += 1
        if not claim.channels:
            says = claim.new or claim.triggered or claim.whole
            return ["samples: there are none"] if says else []
        found = [
            _wrong(record, claim, call_began)
            for record in records
            if record.pieces and _holds(record, claim)
        ]
        return min(found, key=len, default=["samples: they aren't one record's"])
