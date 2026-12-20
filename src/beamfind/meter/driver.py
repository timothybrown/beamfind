"""The meter equipment class: ``MeterDriver``, which every meter family subclasses.

The class holds what is the same for every meter: its four tools, its rows' profile,
the refusal of a limits table (a meter has no outputs for one to bound) and the
check of the bench file's current jack against the family's vocabulary. A family
gives its model table, catalog, transport and vocabulary.

The tools, each declared once here with its effect, which never changes:

- ``status`` (PASSIVE): read the meter's settings and its last reading;
- ``read`` (PASSIVE): take a reading;
- ``configure`` (CONFIGURE): change the measurement settings; it changes the
  current path only in the owner's ordinary cases (entering or leaving DC or AC
  current with the 10 A jack declared, no mismatch recorded and the jack probed),
  and refuses every other change to it;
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
    ToolResult,
    equipment_class,
    tool,
)
from beamfind.meter.effects import CurrentPath
from beamfind.meter.readings import take_readings
from beamfind.meter.types import (
    Display,
    MeterConfiguration,
    MeterModelRow,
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


DISPLAY_ONLY_WITH_FUNCTION = (
    "display names the display a function goes on, so it needs a function: a"
    " range, autorange, rate, modifier or trigger acts on the primary display or"
    " the whole meter"
)


class ConfigureArgs(ToolInput):
    """meter_configure's settings, each optional. At most one function change: a
    ``function`` on ``display``, or ``clear_secondary``. The rest follow in this
    order: ``wires``, ``range`` or ``autorange``, ``rate``, the modifiers, then
    ``trigger``."""

    display: Display = "primary"
    function: FunctionName | None = None
    clear_secondary: bool = False
    wires: Literal[2, 4] | None = None
    range: RangeCode | None = None
    autorange: bool | None = None
    rate: RateName | None = None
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


class ConfigureResult(ToolResult):
    """The settings before the call and after it, each read back; every command
    sent, in order; each probe of the current jack; and, if the call stopped before
    its last step, why (``stopped``)."""

    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()
    sent: list[str] = Field(default_factory=list)
    probes: list[ProbeRecord] = Field(default_factory=list)
    stopped: str | None = None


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
    range: RangeCode | None = None
    autorange: Literal[True] | None = None
    rate: RateName | None = None
    expect: ExpectedDisplays
    current_path: CurrentPath
    jack: str
    wiring_mismatch: bool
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


class CurrentPathResult(ToolResult):
    """The settings before and after, each read back; every command sent, in order;
    what the call did to the current path; the probe after an entry, if one ran;
    the commit's op ID; and, if it stopped before its last step, why."""

    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()
    current_path: CurrentPath | None = None
    sent: list[str] = Field(default_factory=list)
    probe: ProbeRecord | None = None
    op_id: str | None = None
    stopped: str | None = None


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
        At most one function change per call (a function on a display, or
        clear_secondary); the rest follow in this order: wires (resistance only),
        range or autorange, rate, the modifiers, trigger (types 1 to 3). Every step
        is judged before anything is sent, in the state it will run in; a step that
        would switch the meter into or out of current measurement (or, on the
        Fluke 45 profile, change the range or rate while current is on) is
        refused with nothing sent, naming the current-path tool, or the panel
        where no tool can do it. The exceptions: entering DC or AC current on the
        primary when the bench file declares the 10 A jack and no wiring mismatch
        is recorded (the jack is probed right after, and a mismatch it finds is
        recorded), and leaving DC or AC current, or entering it on the secondary,
        once a probe in the same call confirms the 10 A jack. Each step is read
        back, with both displays; one that doesn't match stops the call and says
        what was sent. Reports the settings before and after, read back."""
        return await self._submit(
            call, "configure", lambda ctx: self.configure_in(ctx, args)
        )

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
        Do one thing: a function change (display and function, which may add a
        range or autorange and a rate), a clear (secondary, rel, minmax or db), a
        range or autorange, or a rate. Say what it does: expect (each display's
        function now, from the status), current_path (enters, leaves, changes
        function, changes range or changes rate), jack (the bench file's
        current_jack), wiring_mismatch (whether the status shows a mismatch
        recorded) and profile (dmm4020 or fluke45). Each is checked against a fresh
        read and the bench file before anything is sent, and refused with the right
        value if it is wrong; a change that leaves the current path alone is
        refused, naming the configure tool. changes function means one current
        function left for another; adding a current function beside another is
        enters, and clearing one is leaves. After entering DC or AC current on the
        primary with the 10 A jack declared (DMM4020 profile), it probes the jack:
        a mismatch it finds is recorded, and the call stops unless it was approved
        with wiring_mismatch true; it never probes before the user approves."""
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
