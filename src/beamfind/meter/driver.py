"""What every meter is held to and what they share.

    MeterDriver       no outputs, a reading, and the frame of a call
    ├─ Multimeter     volts, ohms and mostly current: its jack, and the note on it
    └─ Counter        frequency and time

A family has tools of its own, ``status`` and ``read`` at least.

Every sequence starts the same way, which the family's framing does: ``reading(ctx)`` for
one that only reads (as a direct query is framed), and ``write_sequence(ctx)`` for one that
changes a setting (a typed tool starts with ``changing(ctx)``, which also takes remote
before it reads anything it judges by). Where the meter can tell, each reads its power-on
bit first (re-identifying the meter after a power cycle), then compares the settings with
those that Beamfind last read: while a session held the meter in remote before the
sequence, a difference Beamfind didn't make is a takeover, and a write is refused.
"""

import time
from abc import ABCMeta, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import ClassVar, Final

from beamfind.catalog.model import PROFILE_NAME
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    check_hooks,
    equipment_class,
    tool_effects,
)
from beamfind.meter.types import MeterModelRow, Reading
from beamfind.transports.base import AmbiguousIO, ContractViolation, DeviceGone
from beamfind.workers import SequenceContext

TOOLS: Final = {"status": Effect.PASSIVE, "read": Effect.PASSIVE}
MAY_HAVE_OPENED = (
    "This may have opened the circuit in the amps jack, for a moment or for good."
)
AT_THE_REAR = "The meter measured its rear terminals, as its Front/Rear switch says."
WHICH_TERMINALS = (
    "The meter didn't say whether it measures its front or its rear terminals. Ask the user"
    " how its Front/Rear switch stands, and whether the leads are on that side."
)


@equipment_class
class MeterDriver(Driver, metaclass=ABCMeta):
    """The base of every meter. See the module docstring.

    A family sets, beside ``Driver``'s attributes, ``models``: ``MeterModelRow`` rows. It
    has the tools in ``TOOLS`` at least."""

    models: ClassVar[tuple[MeterModelRow, ...]]

    instrument_label = "meter"
    output_bearing = False
    sets_and_reads = frozenset({"measure"})
    kind, display = "meter", "vfd numeric green"

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self.last_sample: list[Reading] = []

    def forget(self) -> None:
        """Forget what was read, until the next read."""
        self.last_sample = []

    @contextmanager
    def reading(self, ctx: SequenceContext) -> Iterator[list[str]]:
        """Frame a sequence that only reads: the start every sequence has (the
        power-on bit, then the comparison), and never remote, so the panel stays
        the user's. ``write_sequence(ctx, turning_off=True)``, which is how a
        direct query is framed. Yields what the start found from before the
        call, such as error bits."""
        with self.write_sequence(ctx, turning_off=True) as found:
            yield found

    @contextmanager
    def changing(self, ctx: SequenceContext) -> Iterator[list[str]]:
        """Frame a sequence that changes the meter: ``write_sequence(ctx)``, then
        at once the change's comparison and its remote (``settle``), so the panel
        is locked before the body reads anything it judges the change by. A typed
        tool that writes starts here. Yields what the start found from before the
        call."""
        with self.write_sequence(ctx) as found:
            self.settle(ctx)
            yield found

    def settle(self, ctx: SequenceContext, *, remote: bool = True) -> None:
        """Run a change's comparison now, taking remote first (``remote``), if it
        is still due in this sequence. The class's default does nothing; a family
        that defers its comparison to a change's first hook runs it here."""

    @classmethod
    def check_class(cls) -> None:
        """What holds for every meter (``Driver.check_class``): no outputs and no limits;
        meter rows, each naming a profile; the tools every meter has; and the hooks."""
        name = cls.__qualname__
        if cls.output_bearing is not False:
            raise TypeError(
                f"{name}.output_bearing must be False: a meter has no outputs, so"
                " bench_safe and the output checks pass it by"
            )
        if cls.limits_model is not None:
            raise TypeError(
                f"{name}.limits_model must be None: a meter has no outputs for"
                " limits to bound"
            )
        for row in cls.models:
            if not isinstance(row, MeterModelRow):
                raise TypeError(
                    f"{name}.models must hold MeterModelRow rows, not {row!r}"
                )
            if not (
                isinstance(row.profile, str) and PROFILE_NAME.fullmatch(row.profile)
            ):
                raise TypeError(
                    f"{name}: the {row.idn_model} row's profile must be lower-case"
                    f" letters, digits and '_', starting with a letter, not"
                    f" {row.profile!r}"
                )
        found = tool_effects(cls)
        if wrong := [t for t, effect in TOOLS.items() if found.get(t) is not effect]:
            raise TypeError(
                f"{name} lacks a tool that every meter has, or gives it another effect:"
                f" {', '.join(wrong)}"
            )
        check_hooks(cls, MeterDriver, MeterDriver.__abstractmethods__)

    @abstractmethod
    def read_sample(
        self,
        ctx: SequenceContext,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """Sample ``index`` of a call, from 1: a reading for each display the meter has."""

    def validate_unit(self, unit: UnitConfig) -> None:
        """A meter has no outputs: refuse ``limits``, which would have nothing to
        bound. A family that checks more calls this first."""
        if unit.limits:
            raise ConfigError(
                f"meter {unit.name}: a meter has no outputs, so its bench file entry has"
                f" no limits; remove {', '.join(sorted(unit.limits))}"
            )

    # How a meter's tools run: each is one sequence on the worker.

    def _that_reads[T](
        self, fn: Callable[[SequenceContext], T]
    ) -> Callable[[SequenceContext], T]:
        """A sequence that only reads, with what its start found in its notes."""

        def sequence(ctx: SequenceContext) -> T:
            with self.reading(ctx) as found:
                for note in found:
                    ctx.note(note)
                return fn(ctx)

        return sequence

    async def _passive[T](
        self, call: CallContext, label: str, fn: Callable[[SequenceContext], T]
    ) -> T:
        """One worker item including the opening comparison, without a lease."""
        return await call.app.workers[self.unit.name].submit(
            self._that_reads(fn),
            label=f"{self.unit.name}_{label}",
            authority=call.authority,
            writes=False,
            deadline_s=60.0,
        )

    SETTINGS_S: ClassVar[float] = 60.0  # a settings sequence's deadline

    async def _submit[T](
        self, call: CallContext, name: str, fn: Callable[[SequenceContext], T]
    ) -> T:
        worker = call.app.workers[self.unit.name]
        return await worker.submit(
            fn,
            label=f"{self.unit.name}_{name}",
            authority=call.authority,
            writes=True,
            deadline_s=self.SETTINGS_S,
        )


@equipment_class
class Multimeter(MeterDriver, metaclass=ABCMeta):
    """A meter for volts, ohms and mostly current. Measuring current is an ordinary
    setting, but its input is in series with what the lead is wired to. So a change can
    open that circuit, and the call says so (``noting_current``). Beside the tools of every
    meter it has ``measure``, which sets the meter and takes new readings.

    If the bench file has to say where the current lead is, ``current_jacks`` has the
    words that its ``current_jack`` may take."""

    current_jacks: ClassVar[frozenset[str] | None] = None

    @classmethod
    def check_class(cls) -> None:
        if tool_effects(cls).get("measure") is not Effect.CONFIGURE:
            raise TypeError(
                f"{cls.__qualname__} lacks the tool measure, or gives it another effect"
            )
        jacks = cls.current_jacks
        if jacks is not None and not (
            isinstance(jacks, frozenset)
            and jacks
            and all(
                isinstance(jack, str) and jack.strip() == jack != "" for jack in jacks
            )
        ):
            raise TypeError(
                f"{cls.__qualname__}.current_jacks must be a non-empty frozenset of"
                f" words: what the bench file's current_jack may say, not {jacks!r}"
            )

    def validate_unit(self, unit: UnitConfig) -> None:
        """``current_jack`` must be one of the family's words, if it has any."""
        super().validate_unit(unit)
        if self.current_jacks is None:
            return
        where, words = f"meter {unit.name}", ", ".join(sorted(self.current_jacks))
        if unit.current_jack is None:
            raise ConfigError(
                f"{where}: say where the meter's current lead is plugged in with"
                f" current_jack, one of {words}"
            )
        if unit.current_jack not in self.current_jacks:
            raise ConfigError(
                f"{where}: current_jack is {unit.current_jack!r}; use one of {words}"
            )

    @contextmanager
    def noting_current(self, ctx: SequenceContext, involved: bool) -> Iterator[None]:
        """Around the sending of one setting. If current is ``involved``, before it or
        after, the call says right away that the circuit may have opened, so the note is
        there however the call goes on. Also if the answer was lost, since the meter may
        have done it. Not if the meter refused it."""
        try:
            yield
        except AmbiguousIO, ContractViolation, DeviceGone:
            if involved:
                ctx.note(MAY_HAVE_OPENED, once=True)
            raise
        if involved:
            ctx.note(MAY_HAVE_OPENED, once=True)


@equipment_class
class Counter(MeterDriver, metaclass=ABCMeta):
    """A frequency counter: a meter whose readings are frequencies, times and counts."""

    instrument_label = "counter"
    kind, display = "counter", "led numeric red"
