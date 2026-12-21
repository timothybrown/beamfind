"""The meter equipment class: ``MeterDriver``, which every meter family subclasses.

The class holds what is the same for every meter: its four tools, its rows' profile,
the refusal of a limits table (a meter has no outputs for one to bound) and the
check of the bench file's current jack against the family's vocabulary. A family
gives its model table, catalog, transport and vocabulary.

The tools, each declared once here with its effect, which never changes:

- ``status`` (PASSIVE): read the meter's settings and its last reading;
- ``read`` (PASSIVE): take a reading;
- ``configure`` (CONFIGURE): change the measurement settings; it changes the
  current path under the DMM4020 profile's 10 A exceptions. DC or AC entry
  requires a declaration with no recorded mismatch. The jack probe follows
  primary entry but must confirm 10 A before secondary entry or a leave.
  A leave alone needs no declaration.
- ``current_path`` (ENERGIZE, never armable): switch into or out of current
  measurement, which can open or close the circuit the meter is wired into, so the
  user approves each call in Claude Code's prompt.

``configure`` and ``current_path`` run the family's sequences
(``configure_in``, ``current_path_in``), judged by the one effect table,
``beamfind.meter.effects``.

Every sequence on a meter starts the same way, which the family's framing does:
``reading(ctx)`` for one that only reads (as a direct query is framed), and
``write_sequence(ctx)`` for one that changes a setting (a typed tool starts with
``changing(ctx)``, which also takes remote before it reads anything it judges by).
Each reads the meter's power-on bit first (re-identifying the meter after a power
cycle), then compares the settings with ``remembered``, the configuration Beamfind
last read:
while a session held the meter in remote before the sequence, a difference
Beamfind didn't make is a takeover, and a write is refused.
"""

import inspect
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, model_validator

from beamfind.catalog.model import PROFILE_NAME
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    DriverServices,
    ToolError,
    ToolInput,
    equipment_class,
    tool,
)
from beamfind.meter.effects import CurrentPath
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    Display,
    MeterConfiguration,
    MeterModelRow,
    MeterResult,
    MeterStatus,
    ProbeRecord,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
    WireMode,
)
from beamfind.workers import SequenceContext

# What every tool says until its body is built.
NOT_BUILT = "isn't built yet, so nothing was sent to the meter"


FunctionName = Literal[
    "VDC", "VAC", "VACDC", "FREQ", "OHMS", "CONT", "DIODE", "ADC", "AAC", "AACDC"
]
RateName = Literal["S", "M", "F"]
RangeCode = Annotated[int, Field(ge=1, le=7)]
RANGE_DESCRIPTION = "Primary display range code"
RATE_DESCRIPTION = "Measurement speed (S slow, M medium, F fast)"


DISPLAY_ONLY_WITH_FUNCTION = (
    "display names the display a function goes on, so it needs a function: a"
    " range, autorange, rate, modifier or trigger acts on the primary display or"
    " the whole meter"
)


class ConfigureArgs(ToolInput):
    """meter_configure's settings, each optional. At most one function change: a
    ``function`` on ``display``, or ``clear_secondary``. The rest follow in this
    order: ``wires``, any ``DBCLR`` to clear or switch dB modes, ``range`` or
    ``autorange``, ``rate``, the remaining modifiers, then ``trigger``."""

    display: Display = "primary"
    function: FunctionName | None = None
    clear_secondary: bool = False
    wires: Literal[2, 4] | None = None
    range: RangeCode | None = Field(default=None, description=RANGE_DESCRIPTION)
    autorange: bool | None = None
    rate: RateName | None = Field(default=None, description=RATE_DESCRIPTION)
    hold_threshold: Annotated[int, Field(ge=1, le=4)] | None = None
    hold: bool | None = None
    db_ref: Annotated[int, Field(ge=1, le=21)] | None = None
    db: Literal["db", "power", "off"] | None = None
    rel: bool | None = None
    rel_base: Annotated[float, Field(allow_inf_nan=False)] | None = None
    minmax: Literal["min", "max", "both", "off"] | None = None
    compare_high: Annotated[float, Field(allow_inf_nan=False)] | None = None
    compare_low: Annotated[float, Field(allow_inf_nan=False)] | None = None
    compare: bool | None = None
    trigger: Annotated[int, Field(ge=1, le=5)] | None = None

    @model_validator(mode="after")
    def _one_way_each(self) -> Self:
        if self.function is not None and self.clear_secondary:
            raise ValueError(
                "one function change per call: give a function or clear_secondary,"
                " not both"
            )
        if self.range is not None and self.autorange is not None:
            raise ValueError("give range (which fixes it) or autorange, not both")
        if self.rel is not None and self.rel_base is not None:
            raise ValueError("give rel or rel_base (REL with that base), not both")
        if "display" in self.model_fields_set:
            if self.clear_secondary:
                if self.display != "secondary":
                    raise ValueError(
                        "clear_secondary clears the secondary display, not the"
                        " display given"
                    )
            elif self.function is None:
                raise ValueError(DISPLAY_ONLY_WITH_FUNCTION)
        given = self.model_dump(exclude={"display", "clear_secondary"})
        if self.clear_secondary or any(v is not None for v in given.values()):
            return self
        raise ValueError("say what to change: no setting was given")


class ConfigureResult(MeterResult):
    """The settings read back before and after the call. ``sent`` lists the requested
    settings the meter accepted, in order. ``probes`` reports jack checks separately.
    ``stopped`` explains why the call stopped."""

    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()
    sent: list[str] = Field(default_factory=list)
    probes: list[ProbeRecord] = Field(default_factory=list)
    stopped: str | None = None

    def summary(self) -> str:
        return self.settings_summary(self.sent, self.stopped, self.probes)


class ExpectedDisplays(ToolInput):
    """The functions the caller believes each display has now; ``off`` for a
    secondary that is off."""

    primary: FunctionName
    secondary: FunctionName | Literal["off"]


class CurrentPathArgs(ToolInput):
    """meter_current_path's arguments: one thing to do (a function change, which may
    add a range or autorange and a rate; a ``clear``; a range or autorange; or a
    rate), and what the caller expects of it, each checked against the meter and
    the bench file."""

    display: Display = "primary"
    function: FunctionName | None = None
    clear: Literal["secondary", "rel", "minmax", "db"] | None = None
    range: RangeCode | None = Field(default=None, description=RANGE_DESCRIPTION)
    autorange: Literal[True] | None = None
    rate: RateName | None = Field(default=None, description=RATE_DESCRIPTION)
    expect: ExpectedDisplays
    current_path: CurrentPath
    jack: str = Field(description="Current jack declared in the bench file")
    wiring_mismatch: bool = Field(
        description="True if a wiring mismatch is recorded or its record is unreadable"
    )
    profile: Literal["dmm4020", "fluke45"]

    @model_validator(mode="after")
    def _one_thing(self) -> Self:
        if self.range is not None and self.autorange is not None:
            raise ValueError("give range (which fixes it) or autorange, not both")
        ranged = self.range is not None or self.autorange is not None
        if "display" in self.model_fields_set:
            if self.clear == "secondary":
                if self.display != "secondary":
                    raise ValueError(
                        "clear secondary clears the secondary display, not the"
                        " display given"
                    )
            elif self.function is None:
                raise ValueError(DISPLAY_ONLY_WITH_FUNCTION)
            elif self.display == "secondary" and ranged:
                # The rate is the whole meter's, so it may go beside one.
                raise ValueError(
                    "a range or autorange acts on the primary display, so it can't"
                    " go with a function on the secondary display"
                )
        if self.function is not None:
            if self.clear is not None:
                raise ValueError("do one thing: a function change or a clear, not both")
        elif self.clear is not None:
            if ranged or self.rate is not None:
                raise ValueError("a clear goes on its own, with no range or rate")
        elif ranged:
            if self.rate is not None:
                raise ValueError(
                    "a range goes on its own; only a function change may add a rate"
                )
        elif self.rate is None:
            raise ValueError(
                "say what to do: a function, a clear, a range or autorange, or a rate"
            )
        return self


class CurrentPathResult(MeterResult):
    """The settings read back before and after the call, the change to the current
    path and the commit's op ID. ``sent`` lists the requested settings the meter
    accepted, in order. ``probe`` reports any jack check after entry separately.
    ``stopped`` explains why the call stopped."""

    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()
    current_path: CurrentPath | None = None
    sent: list[str] = Field(default_factory=list)
    probe: ProbeRecord | None = None
    op_id: str | None = None
    stopped: str | None = None

    def summary(self) -> str:
        probes = [self.probe] if self.probe else []
        return self.settings_summary(self.sent, self.stopped, probes)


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
    instrument_label = "meter"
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
        # What the App lends the driver (``attach``): the state directory the
        # wiring-mismatch record lives in, and the wall clock. None until then.
        self.services: DriverServices | None = None

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self.wire_mode_as_sent = None

    def attach(self, services: DriverServices) -> None:
        """Keep the App's services (``Driver.attach``): the wiring-mismatch record
        is read from its state directory, lazily, on the worker. No I/O here."""
        if not isinstance(services, DriverServices):
            raise TypeError(f"attach takes DriverServices, not {services!r}")
        self.services = services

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
        where = f"meter {unit.name}"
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
        """Read the meter's settings and show the last reading if Beamfind has one.
        This takes no new measurement and does not put the meter in remote.
        read_at records when Beamfind received the reply. For no_data, it
        marks when the read attempt ended or Beamfind skipped the sample.
        Check the declared jack against the wiring. A past probe cannot tell
        where the lead is now. Wire mode is the last setting Beamfind sent.
        Null means unknown or unavailable."""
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
            reason = "The meter cannot report whether it is still in remote."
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
        """Request one or more readings from the meter.
        "fresh" requests a new measurement. "latest" returns the displayed value,
        which can be arbitrarily old in trigger types 2 to 5. Touch Hold and
        MIN MAX can return old values even with "fresh". Check may_be_arbitrarily_old.
        read_at records when Beamfind received the reply. For no_data, it
        marks when the read attempt ended or Beamfind skipped the sample.
        "settled" looks for three primary readings within three counts on one
        range. In "burst" mode, count sets the number of fresh samples.
        Statistics are reported by display.
        Both modes use timeout_s within a 60-second call.
        Check partial and reason before using the results.
        Reading takes no remote control and changes no measurement settings."""
        if self.read_sample is None:
            raise self._not_built("read")
        return await self._passive(
            call, "read", lambda ctx: take_readings(self, ctx, args, call.app.wall)
        )

    @tool(name="configure", title="Change meter settings", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Ask the meter to change its settings, which can start or stop current measurement.
        Check the wiring first. Resistance, continuity and diode tests pass
        current through the circuit. Choose at most one function on one display or
        clear_secondary. A primary function change can clear the secondary.
        Next come wires for resistance, then DBCLR if you set db to off or
        switch between dB and dB power. DBCLR also clears REL and MIN MAX
        and can restore autorange. Then come range or autorange, rate, the
        remaining modifiers and trigger (type 1, 2 or 3).
        On the DMM4020 profile, the primary display can start measuring
        current before Beamfind checks the jack. An incorrect 10 A declaration
        can switch the mA circuit. DC or AC current entry on either display
        needs a declared 10 A jack and no recorded or unreadable mismatch.
        Before secondary entry or leaving DC or AC current, a probe in this
        call must confirm 10 A while the primary measures DC or AC current.
        Other current path changes need approval. With current on either
        display on the Fluke 45 profile, range and rate changes need approval.
        Some settings need the panel or leaving current first.
        Check sent, stopped and the settings read back before continuing."""
        return await self._submit(
            call, "configure", lambda ctx: self.configure_in(ctx, args)
        )

    @tool(
        name="current_path",
        title="Change meter settings that can affect the circuit",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def current_path(
        self, call: CallContext, args: CurrentPathArgs
    ) -> CurrentPathResult:
        """Changing how the meter measures current can open or close the circuit.
        Even a range or speed change can affect the current path.
        Check the wiring and both displays first.
        This call can start or stop current measurement, change the primary
        display's range or change the meter's speed.
        Each call needs approval in Claude Code's prompt.
        Never recall a setup at the panel during a call, even in remote.
        Changing the primary function can clear the secondary display.
        Choose a function, a clear (secondary, rel, minmax or db), a primary
        range or autorange, or a rate. Clearing db also clears REL and
        MIN MAX and can restore autorange. A function can include a rate, and a
        primary function can also include a range or autorange.
        Give expect for both displays (off for an unused secondary), jack as
        declared, wiring_mismatch (true for a recorded or unreadable mismatch)
        and profile (dmm4020 or fluke45). Beamfind checks these and current_path
        before sending the requested settings. Use "enters" when a display
        starts measuring current and "leaves" when one stops, even if the other
        still measures current. Use "changes function" when one current function
        replaces another, even across displays. Otherwise use "changes range"
        or "changes rate".
        This tool can enter current without a probe. It probes only on the
        DMM4020 profile with 10 A declared, after the meter accepts primary
        DC or AC current entry. A confirmed mismatch stops further settings
        unless approved with wiring_mismatch true. Check sent and stopped."""
        return await self._submit(
            call, "current_path", lambda ctx: self.current_path_in(ctx, args)
        )

    # What a family gives the tools: each runs as one sequence on the worker.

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

    def configure_in(
        self, ctx: SequenceContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """meter_configure's sequence: the family's."""
        raise self._not_built("configure")

    def current_path_in(
        self, ctx: SequenceContext, args: CurrentPathArgs
    ) -> CurrentPathResult:
        """meter_current_path's sequence: the family's."""
        raise self._not_built("current_path")
