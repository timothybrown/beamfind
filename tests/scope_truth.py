"""Judge what Beamfind claims about a recording by what the simulated scope knows.

It asks nothing of Beamfind. Its input is the simulator, when the call began, and the
claim. A yes has to be true. "Not known" is always allowed, but ``Judge.not_known``
counts it by signal and sequence, so that an ordinary signal that often gets it shows up.

1. Every channel that the claim is about has samples. They are those of blocks that the
   scope sent since the call began, in order, with the right volts and times, and all of
   one record. Which record that was is the simulator's own word, so two records that
   look alike are still two.
2. New: that record began after the call did.
3. Triggered: by its trigger or the Force key, or by Beamfind's own force.
4. The scope was last seen running so long before the record's end: up to then, every
   point is the record's own. How long is too long is for the reader of the result.
5. The settings are the record's, whatever else the claim says.

A claim about the screen is about what the screen showed: its volts and times go by the
settings of the moment it was read, and so do the settings in the claim.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isclose
from typing import Any, Literal

import numpy as np

from beamfind.sim._scope_records import Acquisition, Read, RecordingScope

CODE = 0.05  # how far a sample may be off, in codes
POINT = 0.5  # and a time, in points
CAUSES = {
    "trigger or key": ("trigger", "force key"),
    "forced by Beamfind": ("force command",),
}
WORDS = ("new", "triggered", "ran_to_s")


@dataclass(frozen=True)
class ClaimedChannel:
    """Samples in volts, the first one's time counted from the trigger, the time from one
    to the next, and the channel's settings by their names in ``Channel``."""

    volts: np.ndarray
    start_s: float
    step_s: float
    settings: Mapping[str, Any] = field(default_factory=dict)
    first: int = 1  # the first sample's number, in the memory or on the screen


@dataclass(frozen=True)
class Claim:
    """What a result says of a recording. False and None are "not known"."""

    about: tuple[str, ...]  # the channels that the result is about
    channels: Mapping[str, ClaimedChannel] = field(default_factory=dict)
    new: bool = False
    triggered: Literal["trigger or key", "forced by Beamfind"] | None = None
    # How long before the record's end the scope was last seen running. None: nobody
    # saw it run after the trigger.
    ran_to_s: float | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)  # by names in Settings
    screen: bool = False


def _same(claimed: Any, true: Any) -> bool:
    """Also as the wire has it: 1 for on, and a number as text."""
    if isinstance(true, bool):
        return str(claimed) in (str(true), str(int(true)))
    if isinstance(true, float):
        return isclose(float(claimed), true, rel_tol=1e-5, abs_tol=1e-15)
    return str(claimed) == str(true)


def _differing(claimed: Mapping[str, Any], true: Any, whose: str = "") -> list[str]:
    names = {"depth": "points"}  # Settings.depth is a row of a table
    return [
        f"settings: {whose}{name} was {was}"
        for name, value in claimed.items()
        if not _same(value, was := getattr(true, names.get(name, name)))
    ]


def _volts(read: Read) -> tuple[np.ndarray, float]:
    """What the block says in volts, and the volts of one code."""
    if not read.screen:
        step = read.record.numbers(read.channel)[0]
        return read.record.volts(read.channel, read.codes), step
    step, origin, reference = read.settings.channel(read.channel).numbers(own=False)
    return (read.codes.astype(float) - origin - reference) * step, step


def _is_from(claimed: ClaimedChannel, read: Read) -> bool:
    """Whether the claimed samples are in this block, at the place that they claim."""
    at = claimed.first - read.first
    if at < 0 or claimed.first + len(claimed.volts) > read.last + 1:
        return False
    true, code = _volts(read)
    true = true[at : at + len(claimed.volts)]
    return bool((np.abs(claimed.volts - true) <= CODE * code).all())


def _times(name: str, claimed: ClaimedChannel, read: Read) -> list[str]:
    if read.screen:
        step = read.settings.time_scale / 100
        now = read.settings
        start = now.time_offset - now.divisions / 2 * now.time_scale
    else:
        step, start = 1 / read.record.settings.rate, read.record.settings.start_s
    first_off = claimed.start_s - start - (claimed.first - 1) * step
    last_off = first_off + (len(claimed.volts) - 1) * (claimed.step_s - step)
    right = max(abs(first_off), abs(last_off)) <= POINT * step
    return [] if right else [f"times: {name}'s aren't the record's"]


def _wrong(
    record: Acquisition, reads: Mapping[str, Read], claim: Claim, call_began: float
) -> list[str]:
    """What the claim says that isn't true of this record."""
    wrong = []
    for name, channel in claim.channels.items():
        true = reads[name].settings if claim.screen else record.settings
        wrong += _times(name, channel, reads[name])
        wrong += _differing(channel.settings, true.channel(name), f"{name}'s ")
    wrong += _differing(claim.settings, true)
    if claim.new and record.began < call_began:
        wrong.append("new: the record began before the call")
    if claim.triggered and record.by not in CAUSES[claim.triggered]:
        wrong.append(f"triggered: {claim.triggered}, but it was {record.by}")
    if claim.ran_to_s is not None:
        points, rate = record.settings.points, record.settings.rate
        first, last = record.filled
        sure = points - max(claim.ran_to_s, 0) * rate
        if record.triggered is None or first > 0 or last < sure - 1:
            wrong.append(f"ran: only points {first + 1} to {last} are the record's own")
    return wrong


class Judge:
    def __init__(self) -> None:
        self.claims: Counter[tuple[str, str]] = Counter()  # by signal and sequence
        self.not_known: Counter[tuple[str, str, str]] = Counter()  # and which word

    def judge(
        self,
        scope: RecordingScope,
        call_began: float,
        claim: Claim,
        *,
        signal: str = "",
        sequence: str = "",
    ) -> list[str]:
        """Everything in the claim that isn't true. Empty if it's right."""
        self.claims[signal, sequence] += 1
        for word in WORDS:
            if (value := getattr(claim, word)) is None or value is False:
                self.not_known[signal, sequence, word] += 1
        missing = [
            f"channels: {name} has no samples"
            for name in dict.fromkeys((*claim.about, *claim.channels))
            if name not in claim.channels or not len(claim.channels[name].volts)
        ]
        if missing or not claim.channels:
            says = claim.new or claim.triggered or claim.ran_to_s is not None
            if not missing and (says or claim.settings):
                missing = ["channels: the claim has none"]
            return missing
        # For each channel, the blocks that its samples can come from, by record.
        found: dict[str, dict[int, Read]] = {
            name: {
                read.record.number: read
                for read in scope.reads
                if read.t >= call_began
                and (read.channel, read.screen) == (name, claim.screen)
                and read.record is not None
                and _is_from(channel, read)
            }
            for name, channel in claim.channels.items()
        }
        unread = [name for name, reads in found.items() if not reads]
        if unread:
            return [f"samples: {name}'s aren't what was read" for name in unread]
        judged = [
            _wrong(
                next(iter(found.values()))[number].record,
                {name: reads[number] for name, reads in found.items()},
                claim,
                call_began,
            )
            for number in set.intersection(*map(set, found.values()))
        ]
        return min(judged, key=len, default=["samples: they are of several records"])
