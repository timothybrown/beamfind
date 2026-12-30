"""What a family supplies to the supply class: its commands and its replies' meaning.

The class sees one switch for each output, or with ``one_switch`` one for all. A value that
wasn't read is None or unknown, never a default. For every reply of the wrong form the
family calls the class's ``misread`` with the command as it was sent, since such a reply may
belong to another question."""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import ClassVar, NamedTuple

from beamfind.instruments.base import OutputState
from beamfind.supply.limits import Rated
from beamfind.supply.types import Connected, Measured, Quantity, Trip
from beamfind.supply.voltage import OFF_VOLTS
from beamfind.workers import RemoteMode, SequenceContext


class SupplyWords(NamedTuple):
    """What a person reads that holds for this family alone, from its own guides."""

    comes_on: str  # the prompt's line on how long an ON can take after the Yes
    follows: str  # how each further output of one call comes on after the first
    raise_volts: str  # how to raise {output}'s over-voltage shutoff at the panel
    raise_any: str  # the same for any shutoff of any output
    stays_off: str  # why one may stay off after an ON, though no shutoff tripped
    within_reach: str  # what a person stops it with


class Lacking(NamedTuple):
    """The shutoffs that lack something, and why, as what follows "since"."""

    which: tuple[Quantity, ...] = ()
    why: str = ""


class SupplyHooks(ABC):
    # Whether one switch turns every output on and off. Then one ``read_output`` counts for
    # all, a turn-on has to name them all and gives them to ``send_on`` in one call, and a
    # stop of one stops them all.
    one_switch: ClassVar[bool] = False
    # From this much on, either way, an output that's off is reported with its voltage.
    off_volts: ClassVar[float] = OFF_VOLTS
    words: ClassVar[SupplyWords | None] = None  # every family gives its own
    # Shutoffs that can be read but have no level of their own: their ``Trip.level`` is
    # None. ``Rated.shutoffs`` leaves out these and the next.
    no_level: ClassVar[Lacking] = Lacking()
    # Those that Beamfind can neither set nor read, or that the supply hasn't got. A status
    # and a turn-on's prompt say so. Every other one has to be in ``read_trips``.
    unreadable: ClassVar[Lacking] = Lacking()
    # What a person does about a trip on {output}, if Beamfind sends no clear. It then
    # blocks a turn-on. None if ``clear_trip`` clears it.
    no_clear: ClassVar[str | None] = None
    # When the keys come back by themselves, as a whole sentence, on a supply with neither
    # a key nor a command for that. It has no ``local_key``, and ``release_panel`` sends
    # nothing. A status and a turn-on's prompt say it.
    keys_return: ClassVar[str | None] = None
    # The mode that ``release_panel`` leaves it in: "unknown" where only its Local key ends
    # remote, which nothing reads.
    left_in: ClassVar[RemoteMode] = "local"
    # What a turn-on's prompt says too, if the supply is on a network port of its own.
    own_port: ClassVar[str | None] = None
    # What a turn-on's prompt and a stop that reads off say about its word for "off".
    # untested: korad-off-caveat
    off_caveat: ClassVar[str | None] = None
    # Whether the switch may go on reading on after a trip.
    # untested: hp66xx-trip-state
    trip_reads_on: ClassVar[bool] = False

    # True while an approved, committed turn-on sends what the family's ``check_wire``
    # refuses at any other time: an ON and everything that changes a shutoff.
    energizing: bool = False

    @abstractmethod
    def rated(self, output: str) -> Rated:
        """The output's ratings and steps on ``self.row``, the model identified last.
        No I/O."""

    @abstractmethod
    def connected(self, ctx: SequenceContext) -> Connected:
        """What the family reads once per connection. A full status calls it again."""

    @abstractmethod
    def read_output(self, ctx: SequenceContext, output: str) -> OutputState:
        """On or off as the switch reads, else unknown. Never infer it. If one query
        can say off while the output still gives power, as during a delay, ask what else
        tells: off means that each of them says off."""

    def why_unknown(self, output: str) -> tuple[str, str] | None:
        """Why the last read of this output came out unknown, and what a person does then,
        if the family can tell. No I/O."""
        return None

    def caution(self) -> str | None:
        """What a turn-on's prompt warns of, by how the supply was read last, such as that it
        senses at the load. No I/O."""
        return None

    def refuses(
        self, ctx: SequenceContext, output: str, volts: float | None
    ) -> tuple[str, str] | None:
        """Why this output may not be set, or with ``volts`` not go on or up to these, beyond
        what the class checks, and what a person does then. The preview asks it, and every
        write but a turn-off before it sends anything."""
        return None

    @abstractmethod
    def send_off(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """Send OFF for all of these outputs, and nothing else. If they're all there are, the
        OFF of an output that can't be read may follow, one of the ``fixed_outputs``."""

    @abstractmethod
    def send_on(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """Send ON for all of these outputs, in this order, and nothing else."""

    @abstractmethod
    def read_setpoints(
        self, ctx: SequenceContext, output: str
    ) -> tuple[float | None, float | None]:
        """The volts and the amps the output is set to."""

    @abstractmethod
    def write_setpoint(
        self, ctx: SequenceContext, output: str, quantity: Quantity, value: float
    ) -> None:
        """Send one setting. The caller reads it back."""

    @abstractmethod
    def read_measured(self, ctx: SequenceContext, output: str, on: bool) -> Measured:
        """What the output gives, and how it regulates if it reads ``on``."""

    def read_trips(self, ctx: SequenceContext, output: str) -> dict[Quantity, Trip]:
        """The supply's own shutoffs on this output's volts and amps. One that's missing
        and not in ``unreadable`` is unread. One that can't be switched off is on."""
        return {}

    def write_trip(
        self, ctx: SequenceContext, output: str, quantity: Quantity, level: float
    ) -> None:
        """Set one of the shutoffs that ``read_trips`` gives to this level, then switch
        it on, unless it can't be switched off. The caller reads it back."""
        raise NotImplementedError

    def clear_trip(self, ctx: SequenceContext, output: str, quantity: Quantity) -> None:
        """Clear one that tripped, by a command that leaves the output off. Never called
        on a family with ``no_clear``."""
        raise NotImplementedError

    @abstractmethod
    def movers(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> dict[str, OutputState]:
        """Each thing that could change an output by itself, such as "CH1's timer", and
        whether it's on, off or unknown. One that only carries a change from one output
        to another counts if it can reach from or to one of ``outputs``, which are those
        that a call changes."""

    def restarters(self, ctx: SequenceContext) -> dict[str, OutputState]:
        """Those of the ``movers`` that can turn an output on again after an OFF."""
        return {}

    @abstractmethod
    def read_error(self, ctx: SequenceContext) -> str | None:
        """Take the next error from the supply's list. None if there is none, or if the
        answer can't be read."""

    @abstractmethod
    def release_panel(self, ctx: SequenceContext) -> None:
        """Give the panel back to the person, and send nothing else. Nothing at all on
        one with ``keys_return``."""

    @abstractmethod
    def panel_stop(self) -> str:
        """How to turn the outputs off without Beamfind. No I/O."""

    @abstractmethod
    def fixed_outputs(self) -> Mapping[str, str]:
        """Each output that no turn-off reaches, or of which nothing can show that it's off,
        with the line that says so. No I/O."""
