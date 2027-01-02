"""What every scope has with the bench, digital or analog: ``ScopeDriver``.

It keeps the App's services, runs each tool's sequence on the worker's thread, and holds
the lease's rules: no write reaches a scope that the user has taken back, and none a
cancelled call. A scope has no outputs, but for a generator inside it
(``beamfind.scope.with_generator``), and is never cleared. What it can say and set is
its class's, ``DigitalScope``'s (``beamfind.scope.driver``, whose text has the reasons)."""

import time
from abc import ABCMeta
from collections.abc import Callable
from typing import Literal, get_args

from pydantic import Field, model_validator

from beamfind.catalog.model import Form
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    CallContext,
    Driver,
    DriverServices,
    ToolError,
    ToolInput,
    check_kept,
    equipment_class,
    equipment_type,
)
from beamfind.output.switched import SwitchedOutputs
from beamfind.transports.open import kinds_of
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import TAKEN_BACK, TREATED_AS_TAKEN_BACK, SequenceContext

# Which call a sequence's writes belong to, for the arm guard in begin_write (Task
# 22): scope_configure's cancel, the arm's own fetch, the screenshot and the
# lease-end clean-up.
ArmPermit = Literal["cancel", "fetch", "screenshot", "cleanup"]
ARM_PERMITS: tuple[str, ...] = get_args(ArmPermit)

# Its own methods: its policy, which a family doesn't override.
_BASE_LAYER = (
    "attach",
    "services",
    "begin_write",
    "before_write",
    "arm_permit",
    "_before_call",
    "sequence_call",
    "in_sequence",
)


def unchanged(ctx: SequenceContext) -> str:
    """What a write's refusal says it changed: nothing, or, once a write of the
    call's may have gone (``ctx.wrote``), nothing further."""
    if ctx.wrote:
        return "no further setting was changed; this call's earlier settings were sent"
    return "no setting was changed"


MAX_50_OHM_V = 5  # it takes 5 V rms, on each scope that has it


class ImpedanceIn(ToolInput):
    """What switches a channel's 50 ohms on and off, on a scope that has them. They take far
    less voltage than 1 megohm, which only somebody who knows the source can judge."""

    impedance: Literal["1Mohm", "50ohm"] | None = Field(
        default=None,
        description="50ohm is for a source that expects it, and loads the circuit. It needs"
        " max_v. Only some scopes have it",
    )
    max_v: float | None = Field(
        default=None,
        strict=True,
        ge=0,
        allow_inf_nan=False,
        description="With 50ohm: the highest voltage that the source can put on this input,"
        " DC plus AC peak. Ask the user if you aren't sure. Over 5 is refused",
    )

    @model_validator(mode="after")
    def _safe_at_50_ohms(self) -> ImpedanceIn:
        if self.impedance == "50ohm" and self.max_v is None:
            raise ValueError(
                "50ohm needs max_v, the highest voltage that the source can put on this"
                " input. Ask the user if you aren't sure"
            )
        if self.impedance == "50ohm" and self.max_v > MAX_50_OHM_V:
            raise ValueError(
                f"at 50 ohms the input takes {MAX_50_OHM_V} V rms and no more, and max_v is"
                f" {self.max_v:g} V. Leave it at 1Mohm"
            )
        if self.impedance is None and self.max_v is not None:
            raise ValueError("max_v goes with impedance")
        return self


def lost_50_ohms(ch: str) -> str:
    """What a restore says when it switched them off."""
    return (
        f"{ch} went from 50 ohms back to 1 megohm, as it was saved, so the circuit has lost"
        " that termination. An active probe there needs its 50 ohms back"
    )


def _check_permit(arm_permit: object) -> None:
    if arm_permit is not None and arm_permit not in ARM_PERMITS:
        raise ValueError(
            f"an arm permit is one of {', '.join(map(repr, ARM_PERMITS))} or None,"
            f" not {arm_permit!r}"
        )


@equipment_class
class ScopeDriver(Driver, metaclass=ABCMeta):
    """The base of every scope class. See the module docstring."""

    output_bearing = False
    kind, display = "scope", "lcd screen"
    quarantine_exit = "reenumeration"
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a scope (one sent while the"
        " MSO2024B was busy hung its USB link until a power cycle)"
    )

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._services: DriverServices | None = None
        self._arm_permit: ArmPermit | None = None

    @classmethod
    def check_class(cls) -> None:
        """No outputs, never a class control request, and its own methods left alone."""
        name = cls.__qualname__
        if cls.output_bearing is not issubclass(cls, SwitchedOutputs):
            raise TypeError(
                f"{name}.output_bearing must be False: a scope has no outputs, and"
                " a scope's calls are refused, when they must be, only on an instrument"
                " without outputs. One with a generator inside is a GeneratorScope"
            )
        if cls.stb_mode is not StbMode.NONE:
            raise TypeError(
                f"{name}.stb_mode must be StbMode.NONE: polling the status byte"
                " (READ_STB) is a class control request, which the class never"
                " sends a scope"
            )
        by_usb = "usbtmc" in kinds_of(cls)
        if by_usb and cls.no_class_requests is None:
            raise TypeError(
                f"{name}.no_class_requests must stay as the class declares it, or say why"
                " in other words: a clear can hang a scope's USB link until a power cycle"
            )
        if cls.reached_by and not by_usb and cls.quarantine_exit != "safe":
            raise TypeError(
                f'{name}.quarantine_exit must be "safe": no USB link leads to it that'
                " Beamfind could reset"
            )
        check_kept(
            cls,
            equipment_type(cls),
            _BASE_LAYER,
            "the scope class's own policy, which a family doesn't change",
        )

    def attach(self, services: DriverServices) -> None:
        """Keep the App's services (``Driver.attach``), once, with no I/O."""
        if not isinstance(services, DriverServices):
            raise TypeError(f"attach takes DriverServices, not {services!r}")
        if self._services is not None:
            raise RuntimeError(
                f"{self.unit.name}'s driver has its services already: they are"
                " attached once"
            )
        self._services = services

    @property
    def services(self) -> DriverServices:
        """The App's services; refused until the App has attached them."""
        if self._services is None:
            raise RuntimeError(
                f"{self.unit.name}'s driver has no services: the App hasn't attached"
                " them (it does as it starts)"
            )
        return self._services

    @property
    def arm_permit(self) -> ArmPermit | None:
        """The running sequence's arm permit (``sequence_call``), for
        ``begin_write``; None outside one, and in a sequence with none."""
        return self._arm_permit

    async def sequence_call[T](
        self,
        call: CallContext,
        fn: Callable[[SequenceContext], T],
        *,
        label: str,
        deadline_s: float,
        writes: bool,
        arm_permit: ArmPermit | None = None,
        before_framing: Callable[[SequenceContext], None] | None = None,
    ) -> T:
        """Run ``fn`` as one sequence on the unit's worker, as every scope tool
        does: ``in_sequence`` on the worker's thread, labelled ``<unit>_<label>``,
        with the call's authority. ``writes`` claims the unit's lease as the
        worker admits it and frames the body as a write sequence. An optional
        ``before_framing`` checks the identified model without I/O."""
        _check_permit(arm_permit)
        worker = call.app.workers[self.unit.name]

        def sequence(ctx: SequenceContext) -> T:
            self._before_call(ctx)
            if before_framing is not None:
                # A local validation failure sends nothing, including error reads.
                ctx.skip_error_collection()
                before_framing(ctx)
            return self.in_sequence(ctx, fn, writes=writes, arm_permit=arm_permit)

        return await worker.submit(
            sequence,
            label=f"{self.unit.name}_{label}",
            authority=call.authority,
            writes=writes,
            deadline_s=deadline_s,
        )

    def in_sequence[T](
        self,
        ctx: SequenceContext,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
        arm_permit: ArmPermit | None = None,
    ) -> T:
        """The sequence ``sequence_call`` runs, on the worker's thread: ``HEADer
        OFF`` first, in ``ctx.framing()`` (no write, no lease; a family whose
        replies carry no headers sends nothing), then ``fn``; when ``writes``,
        both inside ``write_sequence``, whose ``begin_write`` comes before them and
        sends nothing (it refuses a scope taken back before any I/O).
        ``arm_permit`` stands on the driver until the sequence ends, however it
        ends (one sequence runs on a unit at a time)."""
        _check_permit(arm_permit)
        if type(writes) is not bool:
            raise TypeError(f"writes must be True or False, not {writes!r}")
        self._arm_permit = arm_permit
        try:
            if writes:
                # begin_write first: on a scope taken back it refuses before any
                # I/O, HEADer OFF included.
                with self.write_sequence(ctx):
                    self._header_off(ctx)
                    return fn(ctx)
            self._header_off(ctx)
            return fn(ctx)
        finally:
            self._arm_permit = None

    def _header_off(self, ctx: SequenceContext) -> None:
        """What goes out first in each sequence, in ``ctx.framing()``. Nothing here."""

    def _before_call(self, ctx: SequenceContext) -> None:
        """What a type has to say first in the next call's result, such as how a
        recording that was waiting has ended. No I/O. The class has nothing."""

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """A write sequence's start (``write_sequence``): on a unit taken back (the
        user's, or treated as such since the lease file was set aside at start-up)
        a write is refused before any I/O, until the user approves
        ``bench_reclaim``. A scope has no remote mode to enter and nothing to turn
        off, so it finds nothing otherwise."""
        if not turning_off and ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        return []

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        """Just before each write of the caller's goes out: none on a unit taken back,
        a clean-up's included, and none once the call is known cancelled but a
        clean-up's put-backs (``ctx.cleaning``)."""
        self._check_held(ctx)
        self._forget_readings(ctx)

    def _forget_readings(self, ctx: SequenceContext) -> None:
        # A direct command, a tool or a clean-up can change what bench_status
        # shows. Drop the old readings before the send, even if it later times out.
        ctx.unit.snapshot = None
        ctx.unit.snapshot_at = None

    def _taken_back(self, ctx: SequenceContext) -> ToolError:
        """A write's refusal on a unit taken back: nothing further is changed
        (``unchanged`` says whether the call's earlier settings went; a read's
        framed HEADer OFF may have gone before it), and the
        worker leaves the error queue unread. It gives the takeover's own reason
        where it isn't the user's (``ctx.takeover_why``)."""
        ctx.skip_error_collection()
        unit = self.unit.name
        why = ctx.takeover_why
        if why is None:
            what = f"{TAKEN_BACK}: {unit} is the user's, so {unchanged(ctx)}"
        else:
            what = f"{TREATED_AS_TAKEN_BACK} ({why}), so {unchanged(ctx)}"
        return ToolError(
            what,
            unit=unit,
            next_step=(
                f"writes to {unit} are refused until the user approves"
                " bench_reclaim; its reads still work"
            ),
        )

    def _check_held(self, ctx: SequenceContext) -> None:
        """Recheck takeover and cancellation after a pre-write read.
        A clean-up's put-backs still go on a cancelled call."""
        if self.services.taken_back(self.unit.name):
            raise self._taken_back(ctx)
        if not ctx.cleaning:
            ctx.check_cancelled()
