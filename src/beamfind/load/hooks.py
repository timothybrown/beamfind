"""What a family supplies to the load class: its commands and its replies' meaning."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import asdict
from types import MappingProxyType
from typing import ClassVar, Literal

from beamfind.config import UnitConfig
from beamfind.instruments.base import OutputState
from beamfind.limits import ChannelPolicy
from beamfind.load.approval import Levels
from beamfind.load.limits import INPUT, limit_warnings
from beamfind.load.types import MODES, QUANTITIES, Measurements, Mode
from beamfind.transports.base import Transport
from beamfind.workers import SequenceContext


class LoadHooks(ABC):
    # How long the load's own trips can take to turn its input off, in words.
    trip_time: ClassVar[str]
    # How long the input can go on reading on after a trip has stopped the current, in
    # seconds. Once a trip flag reads set, the class waits that long for off.
    off_lag_s: ClassVar[float]
    # The quantities that trip at their level. The others trip only above it.
    trips_at_level: ClassVar[frozenset[str]]
    # How many steps a constant-current setpoint stays under the current trip level.
    cc_margin_steps: ClassVar[int]
    # The quantities at whose shutoff setting the load only holds: it draws no more than
    # that, stays on, and never shuts off for it.
    holds: ClassVar[frozenset[str]] = frozenset()
    # The modes in which its manual says that it holds at its amps, if it does.
    amps_hold_in: ClassVar[frozenset[Mode]] = frozenset(MODES)
    # Whether the load takes no setting above its own shutoff settings. A turn-on then
    # sends those first.
    limits_first: ClassVar[bool] = False
    # Whether only the input's reply shows that the panel was taken back. A turn-on then
    # reads the input once more right before it goes out.
    looks_last: ClassVar[bool] = False
    # Whether an old answer can come late enough to pass for a new one. A stop that saw one
    # then runs once more.
    answers_late: ClassVar[bool] = False
    # How long a status or a change may take in all, in seconds.
    call_s: ClassVar[float] = 10.0
    # What the class is sending that the family otherwise refuses: the trip levels, or
    # the turn-on. Only an approved, committed turn-on sets it, or the putting back of what
    # one changed (``_energizing``).
    energizing: Literal["levels", "input"] | None = None

    def limit_notices(
        self, *, policies: Mapping[str, ChannelPolicy] | None = None
    ) -> list[str]:
        """Standing limits text. None selects the bench policy in force."""
        policy = self.policy(INPUT) if policies is None else policies[INPUT]
        return limit_warnings(policy, self.row, self.unit.name, self._last_levels)

    @abstractmethod
    def read_identity(self, ctx: SequenceContext) -> str:
        """The reply to ``*IDN?``. Raise if none that counts came."""

    @abstractmethod
    def read_input(self, ctx: SequenceContext) -> str | None:
        """Ask once whether the input is on. Return the reply, or None if none that
        counts came: refused, spoiled, out of time, or not verified on this model.
        Raise only for a link that was lost or broke off."""

    @abstractmethod
    def reads_input(self, entry_id: str) -> bool:
        """Whether a query of this catalog entry reads the input."""

    @abstractmethod
    def input_state(self, reply: str) -> OutputState:
        """That reply as on or off, else unknown."""

    def why_unknown(self, reply: str) -> str | None:
        """Why that reply says neither on nor off, and what to do, if it shows that."""
        return None

    def beside(self, ctx: SequenceContext, reply: str) -> Measurements | None:
        """The readings and trip flags that this reply about the input has too, if any."""
        return None

    def check_query_reply(
        self, entry_id: str, reply: str, checked: OutputState | None
    ) -> None:
        """Check a direct reply. None means no takeover check was due, unknown
        means the check didn't establish the input state. No I/O."""

    @abstractmethod
    def found_local(self, reply: str) -> bool:
        """Whether that reply is the one the load gives while its panel has control."""

    @abstractmethod
    def enter_remote(self, ctx: SequenceContext) -> None:
        """Take remote control, and send nothing else."""

    @abstractmethod
    def leave_remote(self, ctx: SequenceContext) -> None:
        """Give the panel control, and send nothing else."""

    @abstractmethod
    def send_off(self, ctx: SequenceContext) -> None:
        """Turn the input off, and send nothing else."""

    @abstractmethod
    def send_on(self, ctx: SequenceContext) -> None:
        """Turn the input on, once, and send nothing else. Refuse unless the call has
        committed. A refusal means that nothing was sent."""

    @abstractmethod
    def set_level(self, ctx: SequenceContext, quantity: str, value: float) -> None:
        """Send one trip level in volts, amps or watts. The caller reads it back."""

    def read_changed(self, ctx: SequenceContext) -> dict[str, float | None]:
        """Every setting that ``set_level`` and ``set_shutoff`` change: the three trip levels
        by quantity, and any more by names of the family's own. None is unread."""
        return self.read_levels(ctx)

    def changed_to(self, levels: Levels) -> dict[str, float]:
        """What a turn-on with these levels sets each of them to."""
        return asdict(levels)

    def limited_by(self, name: str) -> str | None:
        """The bench limit that holds this setting, "volts", "amps" or "watts", if any."""
        return name

    def shown(self, back: Mapping[str, float]) -> dict[str, float | None]:
        """The three levels of these settings, as far as they're among them. None is a shutoff
        that's switched off."""
        return {quantity: back[quantity] for quantity in QUANTITIES if quantity in back}

    # The highest of each that the family's catalog can send, where a load may hold more.
    most_sent: ClassVar[Mapping[str, float]] = MappingProxyType({})

    def part_of(self, name: str) -> str:
        """The setting that this one belongs to, such as a shutoff's level for its switch.
        Where somebody has changed that one, this one is theirs too."""
        return name

    def put_setting(self, ctx: SequenceContext, name: str, value: float) -> None:
        """Send one of them, as it was before a turn-on."""
        self.set_level(ctx, name, value)

    def set_shutoff(self, ctx: SequenceContext, levels: Levels) -> None:
        """Send what the load needs besides its trip levels to shut off or hold at them."""
        return

    def shutoff_problem(self, levels: Levels) -> str | None:
        """What of that isn't as a turn-on sets it, as last read with the trip levels
        (``read_levels``), or None. No I/O."""
        return None

    def own_limit(
        self, quantity: str, levels: Mapping[str, float | None]
    ) -> float | None:
        """The load's own setting that holds this quantity and caps its setpoint, of those
        read last with ``levels``. No I/O."""
        return levels.get(quantity)

    def off_by(self, quantity: str, reads: float) -> float | None:
        """How far a reading of this quantity can be off, in its own unit. None if nobody
        compares it with the load's own setting."""
        return None

    def amps_doubt(self, amps: float) -> str:
        """What nobody knows of the shutoff at these amps, as a sentence for the prompt.
        Empty if there's nothing."""
        return ""

    def read_problem(self) -> str | None:
        """None for a supported model, else why only identification and stops work."""
        return None

    @abstractmethod
    def read_mode(self, ctx: SequenceContext) -> Mode | None:
        """Active constant mode, or None for an unreadable or unsupported mode."""

    @abstractmethod
    def read_setpoint(self, ctx: SequenceContext, mode: Mode) -> float | None:
        """Stored setting in A, V, Ω or W by mode, or None if unreadable."""

    @abstractmethod
    def set_mode(self, ctx: SequenceContext, mode: Mode) -> None:
        """Send one constant mode. Only the read-back establishes what took effect."""

    @abstractmethod
    def set_setpoint(self, ctx: SequenceContext, mode: Mode, value: float) -> None:
        """Send the checked setting for the active mode. The caller reads it back."""

    @abstractmethod
    def check_set(self, ctx: SequenceContext, setting: str) -> None:
        """After read-back, report messages and name the setting in any refusal."""

    @abstractmethod
    def read_levels(self, ctx: SequenceContext) -> dict[str, float | None]:
        """All three trip levels by quantity (volts, amps, watts). None means
        unreadable. Zero is a reading with unknown protection."""

    @abstractmethod
    def read_short(self, ctx: SequenceContext) -> OutputState:
        """Short as on or off, unknown if unreadable."""

    @abstractmethod
    def read_remote_sense(self, ctx: SequenceContext) -> OutputState:
        """Remote sense as on or off, unknown if unreadable."""

    @abstractmethod
    def read_test_program(self, ctx: SequenceContext) -> str | None:
        """Normal or a named test program. None means unreadable or unrecognized."""

    @abstractmethod
    def observe_protection(
        self, ctx: SequenceContext, entry_id: str, reply: str
    ) -> None:
        """Record any trip flags or levels in a direct or stop reply. No I/O."""

    @abstractmethod
    def read_measurements(self, ctx: SequenceContext) -> Measurements | None:
        """The readings and trip flags. None for an unreadable reply or field. Its reply
        can have the input too, and is then the latest reading of it."""

    @abstractmethod
    def read_messages(self, ctx: SequenceContext) -> tuple[list[str], bool]:
        """What the load sent unasked since the last call, in words, and whether any
        of it could be a reply. No I/O."""

    @abstractmethod
    def restarted(self, transport: Transport) -> bool:
        """Whether a restart left the load in local, seen on this connection since
        the last call. No I/O."""

    @abstractmethod
    def panel_stop(self) -> str:
        """How to turn the input off without Beamfind, on the model identified last.
        No I/O."""

    def unit_problem(self, unit: UnitConfig) -> str | None:
        """Why the family can't use this entry, or None if it can."""
        return None
