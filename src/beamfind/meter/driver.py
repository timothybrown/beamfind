"""The meter equipment class: ``MeterDriver``, which every meter family subclasses.

The class holds what is the same for every meter: its four tools, its rows' profile,
the refusal of a limits table (a meter has no outputs for one to bound) and the
check of the bench file's current jack against the family's vocabulary. A family
gives its model table, catalog, transport and vocabulary.

The tools, each declared once here with its effect, which never changes:

- ``status`` (PASSIVE): read the meter's settings and its last reading;
- ``read`` (PASSIVE): take a reading;
- ``configure`` (CONFIGURE): change the measurement settings that leave the current
  path alone;
- ``current_path`` (ENERGIZE, never armable): switch into or out of current
  measurement, which can open or close the circuit the meter is wired into, so the
  user approves each call in Claude Code's prompt.

Their bodies are still to come: until then each refuses with nothing sent.

Every sequence on a meter starts the same way, which the family's framing does:
``reading(ctx)`` for one that only reads (as a direct query is framed), and
``write_sequence(ctx)`` for one that changes a setting. Each reads the meter's
power-on bit first (re-identifying the meter after a power cycle), then compares
the settings with ``remembered``, the configuration Beamfind last set or read:
while a session held the meter in remote before the sequence, a difference
Beamfind didn't make is a takeover, and a write is refused.
"""

import inspect
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import ClassVar, Literal

from beamfind.catalog.model import PROFILE_NAME
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    ModelRow,
    ToolError,
    ToolInput,
    ToolResult,
    equipment_class,
    tool,
)
from beamfind.meter.types import MeterConfiguration, Reading
from beamfind.workers import SequenceContext

# What every tool says until its body is built.
NOT_BUILT = "isn't built yet, so nothing was sent to the meter"


@dataclass(frozen=True)
class MeterModelRow(ModelRow):
    """A meter model: ``ModelRow`` with the profile it speaks, one way a family's
    models answer commands (its own command set, or its emulation of another
    model's). A catalog verifies its queries per profile (``verified_by_profile``),
    and the worker judges a unit's queries by its identified row's profile."""

    profile: str


# The tools' arguments and results. The bodies that fill them are still to come.


class StatusArgs(ToolInput):
    pass


class MeterStatus(ToolResult):
    model: str | None = None
    firmware: str | None = None
    profile: str | None = None
    configuration: MeterConfiguration = MeterConfiguration()
    last_reading: Reading | None = None


class ReadArgs(ToolInput):
    mode: Literal["fresh", "latest", "settled", "burst"] = "fresh"


class ReadResult(ToolResult):
    readings: list[Reading]


class ConfigureArgs(ToolInput):
    pass


class ConfigureResult(ToolResult):
    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()


class CurrentPathArgs(ToolInput):
    pass


class CurrentPathResult(ToolResult):
    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()


# The class's own methods: its policy, which a family doesn't override.
_CLASS_LAYER = ("validate_unit", "status", "read", "configure", "current_path")


@equipment_class
class MeterDriver(Driver):
    """The meter class. See the module docstring.

    A family sets, beside ``Driver``'s attributes: ``models``, ``MeterModelRow``
    rows; and ``current_jacks``, the words the bench file's ``current_jack`` may
    take for it (where the current lead is plugged in, or ``none``)."""

    models: ClassVar[tuple[MeterModelRow, ...]]
    current_jacks: ClassVar[frozenset[str]]
    output_bearing = False

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        # The stable configuration Beamfind last read (after its own changes, read
        # back), which the start of every sequence compares with a fresh read.
        # Every field is unknown (None) before the first read, and after a power
        # cycle, a recovery, or a reconnect while no session held the meter in
        # remote; a family keeps it across its own writes until they are read
        # back. The worker's thread alone changes it.
        self.remembered = MeterConfiguration()

    def forget(self) -> None:
        """Make every remembered setting unknown, until the next read."""
        self.remembered = MeterConfiguration()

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
        """The class's rules for a family (``Driver.check_class``): no outputs and
        no limits; meter rows, each naming a profile; a current-jack vocabulary;
        and the class's own methods left alone."""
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
        jacks = getattr(cls, "current_jacks", None)
        if not (
            isinstance(jacks, frozenset)
            and jacks
            and all(
                isinstance(jack, str) and jack.strip() == jack != "" for jack in jacks
            )
        ):
            raise TypeError(
                f"{name}.current_jacks must be a non-empty frozenset of words: what"
                f" the bench file's current_jack may say, not {jacks!r}"
            )
        for method in _CLASS_LAYER:
            if inspect.getattr_static(cls, method) is not vars(MeterDriver)[method]:
                raise TypeError(
                    f"{name} overrides {method}, the meter class's own, which a"
                    " family doesn't change"
                )

    # The bench file

    def validate_unit(self, unit: UnitConfig) -> None:
        """A meter has no outputs: refuse ``limits``, which would have nothing to
        bound. Its ``current_jack`` must be one of the family's words, since which
        jack the current lead is in decides what a current function does."""
        where = f"unit {unit.name}"
        if unit.limits:
            raise ConfigError(
                f"{where}: a meter has no outputs, so its bench file entry has no"
                f" limits; remove {', '.join(sorted(unit.limits))}"
            )
        words = ", ".join(sorted(self.current_jacks))
        if unit.current_jack is None:
            raise ConfigError(
                f"{where}: say where the meter's current lead is plugged in with"
                f" current_jack, one of {words}"
            )
        if unit.current_jack not in self.current_jacks:
            raise ConfigError(
                f"{where}: current_jack is {unit.current_jack!r}; use one of {words}"
            )

    # The tools

    def _not_built(self, tool_name: str) -> ToolError:
        return ToolError(
            f"{self.unit.name}_{tool_name} {NOT_BUILT}",
            unit=self.unit.name,
            next_step="use the direct commands (command_search first) meanwhile",
        )

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> MeterStatus:
        """Read the meter's settings and its last reading.
        Not built yet: every call is refused, with nothing sent to the meter."""
        raise self._not_built("status")

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take a reading from the meter.
        Not built yet: every call is refused, with nothing sent to the meter."""
        raise self._not_built("read")

    @tool(name="configure", title="Configure the meter", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Change the meter's measurement settings.
        Not built yet: every call is refused, with nothing sent to the meter."""
        raise self._not_built("configure")

    @tool(
        name="current_path",
        title="Switch the meter's current path",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def current_path(
        self, call: CallContext, args: CurrentPathArgs
    ) -> CurrentPathResult:
        """Switch the meter into or out of current measurement, which can open or close the circuit it is wired into.
        Not built yet: every call is refused, with nothing sent to the meter."""
        raise self._not_built("current_path")
