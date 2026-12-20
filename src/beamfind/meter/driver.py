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
from typing import ClassVar

from beamfind.catalog.model import PROFILE_NAME
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    ToolError,
    ToolInput,
    ToolResult,
    equipment_class,
    tool,
)
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    MeterStatus,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
    WireMode,
)
from beamfind.workers import SequenceContext

# What every tool says until its body is built.
NOT_BUILT = "isn't built yet, so nothing was sent to the meter"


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

    # A family supplies a sample (both displays in one transaction) and the
    # status details its protocol can read. Until then those tools stay closed.
    read_sample = None
    status_details = None
    jack_status = None

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        # The stable configuration Beamfind last read (after its own changes, read
        # back), which the start of every sequence compares with a fresh read.
        # Every field is unknown (None) before the first read, and after a power
        # cycle or a reconnect while no session held the meter in remote; a family keeps it across its own writes until they are read
        # back. The worker's thread alone changes it.
        self.remembered = MeterConfiguration()
        self.last_sample: list[Reading] = []
        # Only a successful typed wire selection can set this. A function
        # query cannot distinguish two-wire from four-wire resistance.
        self.wire_mode_as_sent: WireMode | None = None

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self.wire_mode_as_sent = None

    def forget(self) -> None:
        """Make every remembered setting unknown, until the next read."""
        self.remembered = MeterConfiguration()
        self.wire_mode_as_sent = None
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

    async def _passive[T](
        self, call: CallContext, label: str, fn: Callable[[SequenceContext], T]
    ) -> T:
        """One worker item including the opening comparison, without a lease."""

        def sequence(ctx: SequenceContext) -> T:
            with self.reading(ctx) as found:
                for note in found:
                    ctx.note(note)
                return fn(ctx)

        return await call.app.workers[self.unit.name].submit(
            sequence,
            label=f"{self.unit.name}_{label}",
            authority=call.authority,
            writes=False,
            deadline_s=60.0,
        )

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> MeterStatus:
        """Read the meter's settings and its last reading.
        The last sample is from the last read call on this connection. Its time
        is when Beamfind read it. The wire mode is only what Beamfind last sent.
        Null means unknown or unavailable. This leaves the panel alone."""
        if self.status_details is None or self.jack_status is None:
            raise self._not_built("status")
        return await self._passive(call, "status", self._status)

    def _status(self, ctx: SequenceContext) -> MeterStatus:
        configuration, esr, local_key = self.status_details(ctx)
        identity = ctx.unit.identity
        remote = ctx.unit.remote
        reason = None
        if ctx.remote_hold() == "taken_back":
            remote = "taken_back"
            reason = (
                ctx.takeover_why
                or "Panel control was taken back. Writes wait for bench_reclaim."
            )
            self.wire_mode_as_sent = None
        elif remote == "unknown":
            reason = "The meter cannot report whether the panel is still locked."
        return MeterStatus(
            model=identity.row.idn_model if identity else None,
            firmware=identity.firmware if identity else None,
            serial=identity.serial if identity else None,
            profile=ctx.unit.profile,
            row=identity.row if identity else None,
            notice=self.untested(identity) if identity else None,
            health=ctx.unit.health,
            health_reason=ctx.unit.health_reason,
            remote=remote,
            remote_reason=reason,
            configuration=configuration,
            wire_mode_as_sent=self.wire_mode_as_sent,
            jack=self.jack_status(ctx),
            esr=esr,
            local_key=local_key,
            last_reading=self.last_sample[0] if self.last_sample else None,
            last_secondary=self.last_sample[1] if len(self.last_sample) == 2 else None,
        )

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take a reading from the meter.
        Fresh requests a new measurement. Latest reads the display, which can
        be arbitrarily old in trigger types 2 to 5. Times are when Beamfind read
        the replies. Settled waits for three consecutive primary readings within
        three counts on one range. Burst takes count fresh samples and reports
        statistics per display. Both stop starting samples after timeout_s,
        within a 60 second call. A change of settings can end the series early.
        No mode changes settings or locks the panel."""
        if self.read_sample is None:
            raise self._not_built("read")
        return await self._passive(
            call, "read", lambda ctx: take_readings(self, ctx, args, call.app.wall)
        )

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
