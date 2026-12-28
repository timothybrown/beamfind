"""The normalized operations a family supplies to the generator sequences."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from beamfind.catalog.model import Catalog
from beamfind.generator.levels import Load, Setting, Settings
from beamfind.generator.types import InstrumentError
from beamfind.instruments.base import OutputState, ToolError
from beamfind.workers import SequenceContext


class GeneratorHooks(ABC):
    # untested: sdg-off-gap
    # untested: dg1000z-off-gap
    # Seconds between one channel's first OFF of a stop and the next one's, for a family
    # that can lose one that comes too soon after another. The first waits for nothing.
    off_gap_s = 0.0
    # untested: dg1000z-pause-before-on
    # Seconds that a turn-on waits before it reads anything that it goes by, for a family
    # whose output can still give the signal from before the last setting.
    settle_s = 0.0
    # Whether each waveform comes with values of its own, so that what else a change asks
    # for can only be judged and put in order once the new waveform has been read.
    waveform_first = False
    # What nobody but the user can know about a live output, in the approval's words.
    approval_caveat: str | None = None

    @abstractmethod
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """On or off as read, else unknown. Never infer it from other state."""

    @abstractmethod
    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        """The channel whose output a query of this catalog entry reads, if any. One entry
        can read every channel, by its ``args``."""

    @abstractmethod
    def output_state(self, reply: str, channel: str) -> OutputState:
        """The reply to a query of this channel's output as on or off, else unknown. A
        reply that names another channel is unknown."""

    # untested: dg1000z-gated-unknown
    def unknown_because(self, channel: str) -> str | None:
        """Why the channel last read unknown although the generator answered, in sentences
        that also say how to end that, or None. The status and a stop's result say it."""
        return None

    @abstractmethod
    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        """Send the channel's turn-off, and nothing else."""

    @abstractmethod
    def send_on(self, ctx: SequenceContext, channel: str) -> None:
        """Send the channel's turn-on. Refuse unless the call has committed."""

    @abstractmethod
    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        """Include the display basis and a null for each unread setting."""

    def peaks_unknown(self, settings: Settings) -> str | None:
        """Why ``settings`` don't bound the signal, in a sentence, or None. For a family
        with a mode or a waveform that can go past the levels it shows."""
        return None

    # untested: sdg-harmonics-unread
    def unseen(self, channel: str, settings: Settings) -> str | None:
        """What this instrument can't say about ``settings`` though more could come out than
        they show, in a sentence that names the channel, or None. The status and each
        approval say it, and the peaks still count as known."""
        return None

    # untested: sdg-burst-rests
    # untested: dg1000z-step-off-only
    def rests(self, channel: str, settings: Settings) -> str | None:
        """What a channel that's on does beside its levels and settings, such as what it gives
        while its signal waits, in a sentence that names it, or None. Each approval and the
        result of a turn-on say it."""
        return None

    def coupling(self, ctx: SequenceContext) -> str | None:
        """What makes a change of one channel reach another one now, in one sentence that
        also says how to end it, or None. If it can't be read, say that. The status shows
        it, and nothing is set or turned on meanwhile. A family whose channels are always
        independent keeps this default."""
        return None

    @abstractmethod
    def check_setting(self, catalog: Catalog, name: str, value: Setting) -> Setting:
        """Preflight the command and return the normalized value that will be sent."""

    # untested: dg1000z-burst-idle
    def goes_along(
        self, changes: dict[str, Setting], settings: Settings
    ) -> dict[str, Setting]:
        """What else to set with ``changes`` while the channel is off, though the call didn't
        ask for it. It goes out, reads back and shows as if it had."""
        return {}

    def comes_first(self, changes: dict[str, Setting], current: Settings) -> str | None:
        """The one of ``changes`` that brings values of its own, so that the rest can only
        be judged and put in order once it's read, or None."""
        return "shape" if self.waveform_first and "shape" in changes else None

    def first_end(self, changes: dict[str, Setting], settings: Settings) -> str | None:
        """Whether only "high" or only "low" can go out first when both change, or None if
        that's all the same. For a family whose amplitude can have a lower limit than its
        peaks allow."""
        return None

    @abstractmethod
    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """Order coupled controls, keeping independent level writes in the given order."""

    def frequency_ceiling(self, shape: Setting) -> float | None:
        """The highest frequency, in Hz, the generator takes for ``shape`` (as
        configure names it) where the bench or a data sheet gives one below the
        catalog's own bound, else None. A request past it is refused before any write."""
        return None

    def range_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """Why the generator can't be asked for ``changes`` on top of ``settings``, which
        are at the declared load and in Vpp, or None. For a family whose manual gives
        ranges that depend on other settings, where nobody has seen the generator refuse a
        value outside them. Nothing of a change it objects to is sent. A family
        that leaves that to the generator keeps this default."""
        return None

    def live_problem(
        self, channel: str, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """Why ``changes`` can't be made on top of ``settings`` while the channel is on, in
        a sentence that also says what to do, or None. Nothing of such a change is sent. A
        family that can change everything live keeps this default."""
        return None

    @abstractmethod
    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        """Does the fresh readback agree with the value sent, allowing for rounding?"""

    def moved_since(self, sent: dict[str, Setting], settings: Settings) -> list[str]:
        """Which of ``sent``, each read back as asked right after it went out, read
        differently in ``settings``, each in a sentence. While the output is off the result
        has them as notes, and while it's on the call stops. A family that leaves that to
        the settings it shows keeps this default."""
        return []

    def display_error(self, name: str, settings: Settings) -> Decimal | None:
        """How far the reading of ``name`` in ``settings`` can lie from the level
        the generator holds, from the rounding of its display alone, or None if
        the family gives none. After an endpoint write the generator keeps the
        other end, so two readings of it may differ by their two errors together
        and no more."""
        return None

    @abstractmethod
    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        """Write once and name the other settings this write may move."""

    @abstractmethod
    def set_load(self, ctx: SequenceContext, channel: str, load: Load) -> None: ...

    @abstractmethod
    def set_vpp(self, ctx: SequenceContext, channel: str) -> None: ...

    @abstractmethod
    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        """Whether the panel is locked, or None if that couldn't be read. None as well for
        a family that sets ``locks_panel`` to False."""

    @abstractmethod
    def release_panel(self, ctx: SequenceContext) -> None: ...

    @abstractmethod
    def power_on(self, ctx: SequenceContext) -> str | None: ...

    @abstractmethod
    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None: ...

    @abstractmethod
    def leave_write(self, ctx: SequenceContext) -> None: ...

    @abstractmethod
    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]: ...

    @abstractmethod
    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """Drain the queue, omitting ordinary startup events."""

    @abstractmethod
    def external_inputs(self, settings: Settings) -> dict[str, bool | None]: ...

    @abstractmethod
    def fixed_outputs(self) -> dict[str, str]:
        """Each fixed output's wiring key and description, including its wiring."""

    def always_live(self) -> list[str]:
        """Each fixed output in a few words, with its wiring and no full stop, for
        a note the user approves, such as a grant's. A family whose descriptions
        are already that short may keep this default."""
        return list(self.fixed_outputs().values())

    @abstractmethod
    def panel_stop(self) -> str: ...

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        """Send the channel's manual trigger for a burst or sweep, and nothing else.
        A family with no manual trigger keeps this refusal."""
        raise ToolError("This generator has no manual trigger.")


class WaveformHooks(GeneratorHooks):
    """Additional operations for families with writable waveform memory."""

    waveform_codes: tuple[int, int]  # Inclusive bounds for each sample.
    waveform_length: tuple[int, int]  # Inclusive bounds for one cycle.

    @abstractmethod
    def selected_waveforms(self, ctx: SequenceContext, channel: str) -> set[str] | None:
        """Names as in configure, including active modulators, or None if unknown."""

    @abstractmethod
    def encode_waveform(self, points: list[int]) -> bytes:
        """Validate the entire waveform before changing edit memory."""

    @abstractmethod
    def prepare_waveform(self, ctx: SequenceContext, count: int) -> None: ...

    @abstractmethod
    def upload_waveform(self, ctx: SequenceContext, data: bytes) -> None: ...

    @abstractmethod
    def slot_locked(self, ctx: SequenceContext, slot: str) -> bool | None:
        """Validate the destination and read its write protection afresh."""

    @abstractmethod
    def save_waveform(self, ctx: SequenceContext, slot: str) -> None: ...
