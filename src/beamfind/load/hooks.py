"""What a family supplies to the load class: its commands and its replies' meaning."""

from abc import ABC, abstractmethod
from collections.abc import Mapping

from beamfind.config import UnitConfig
from beamfind.instruments.base import OutputState
from beamfind.limits import ChannelPolicy
from beamfind.load.limits import INPUT, limit_warnings
from beamfind.load.types import Measurements
from beamfind.transports.base import Transport
from beamfind.workers import SequenceContext


class LoadHooks(ABC):
    def limit_notices(
        self, *, policies: Mapping[str, ChannelPolicy] | None = None
    ) -> list[str]:
        """Standing limits text. None selects the bench policy in force."""
        policy = self.policy(INPUT) if policies is None else policies[INPUT]
        return limit_warnings(policy, self.row, self.unit.name)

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
    def read_measurements(self, ctx: SequenceContext) -> Measurements | None:
        """The volts, amps and watts now, or None as for ``read_input``."""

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
        """Why the family can't reach the load as this bench file entry gives it."""
        return None
