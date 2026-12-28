"""HP's 3456A voltmeter of 1982, behind a network adapter.

It was written from the meter's Operating and Service Manual (03456-90006). The pages here
are those printed in it.

It has no ``*IDN?``, so its adapter is asked who it is, and the bench file says that a
3456A is at that address (``Driver.reached_by``).

**``status`` and ``read`` send the meter nothing.** Whoever addresses the meter to talk gets
a reading (p. 3-26). On this bus an instrument goes to remote when it's addressed to
listen, so its panel should stay the user's. Nobody has checked that yet.

**A reading is a number and nothing else** (p. 3-25). The meter doesn't say its function,
its range, or that its math has changed the number, and no command asks for them. So a
result has no unit, and says to ask the user.

**How old a reading is.** The manual doesn't say how long a finished one waits, nor that
the meter sends each only once. "Fresh" drops the first one that it hears and gives the
second, which should have been finished after the call began. That takes a meter that goes
on measuring by itself, as it does from power-on (p. 3-8). On a real one each reading came
once (bench 2026-12-25), but nobody has changed the voltage during a call yet, so every
reading is marked as one that may be old.

**A reading that waits when the meter is sent settings is worth nothing, whatever it looks
like.** The meter then writes its output anew, and can spoil it: 3 of 61 had a wrong
character (``+1>00#122E+0``, or a NUL for a digit), and a scope on the bus showed that the
meter sent it so. A wrong digit would look right. With no message in between 5,108 were all
in order. After settings with Hold and no trigger it also sends its last reading once more,
96 ms later, 29 times out of 29 (all bench 2026-12-25). So what comes between a message and
the reading that a trigger ordered is thrown away, always.

**``measure`` orders each reading, so it knows the unit and the age.** It's the only tool
that writes to the meter, and only once a reply in the 3456A's own form has come on this
connection (``_check_it_is_one``, which in Hold has to ask for one). For each reading
(``_order``):

1. every setting, with Hold;
2. listen until nothing comes for a moment, and keep nothing of it: that's the last reading
   once more, or one that the message may have spoilt (above). Never leave this step out;
3. every setting again, since somebody may have pressed LOCAL, with a single trigger last.
   A measurement that Hold didn't stop starts anew with it (p. 3-8);
4. listen for the reading.

**A measurement from before the call may still be under way,** and finish at any moment, also
right before an order. The manual doesn't say that Hold ends it, or that the trigger does. So a
call first goes through all four steps with one quick measurement, and throws away what comes:
that's either the quick one, or the old one, which is done then.

The meter reports nothing back, so a code that it refused shows only on its display (p. 3-4),
and each result says so.

**It does say whether it measures its front or its rear terminals** (SW1, p. 3-27), and a
reading from the wrong ones looks like any other. ``measure`` asks right after its last
reading (``_ask_terminals``). The meter is in Hold then and has nothing else to say, but for
its last reading once more.
"""

import re
import time
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import Field, StrictBool

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    SUMMARY_MAX,
    CallContext,
    FirstListen,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.meter.adapter import StatusResult, adapter_status
from beamfind.meter.driver import MeterDriver
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
)
from beamfind.sim.hp3456a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import (
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Vxi11
from beamfind.workers import SequenceContext

# Builder's number, for each reading: at 100 power line cycles one takes some 3.4 s. A
# settling delay can be longer than any wait (p. 3-11).
WAIT_S = 10.0
_READING = ReplyContract(ReplyKind.LINE, deadline_s=WAIT_S)
# Seven digits with a point after any of them, the first 0 or 1, then the exponent. The
# transport has taken off the LF (p. 3-25).
_NUMBER = re.compile(rb"([+-](?=[\d.]{8}E)[01]\d*\.\d*E[+-]\d)\r")
_OVERLOAD = re.compile(rb"[+-]1999999\.E\+?9\r")
_SWITCH = re.compile(rb"[01]\r")  # the answer to SW1 (p. 3-27)

# Builder's numbers for ``measure``. How long the first reply on a connection may take,
# which one at 100 power line cycles does (4.2 s at 50 Hz, p. 1-6); how long the meter has
# to stay silent in Hold, a quarter less at the adapter; and how many old messages it may
# send before that.
FIRST_S = 5.0
SILENT_S = 1.0
# How long setup listens: a reading at 100 power line cycles in AC, 0.8 s more, and what
# the transport keeps back for the adapter's answer.
SETUP_S = 6.0
OLD_MAX = 5

_VOLTS = {"100mV": "R2", "1V": "R3", "10V": "R4", "100V": "R5", "1000V": "R6"}
_AC_VOLTS = {name: code for name, code in _VOLTS.items() if name != "100mV"}  # p. 3-5
_OHMS = {
    "100ohm": "R2",
    "1kohm": "R3",
    "10kohm": "R4",
    "100kohm": "R5",
    "1Mohm": "R6",
    "10Mohm": "R7",
    "100Mohm": "R8",
    "1Gohm": "R9",
}
# Each function's code, unit and ranges (p. 3-24).
_FUNCTIONS = {
    "VDC": ("F1", "V", _VOLTS),
    "VAC": ("F2", "V", _AC_VOLTS),
    "VACDC": ("F3", "V", _AC_VOLTS),
    "OHMS_2WIRE": ("F4", "ohm", _OHMS),
    "OHMS_4WIRE": ("F5", "ohm", _OHMS),
}
# Power line cycles: the code that stores them, and the most digits they allow (p. 3-11).
_SPEEDS = {
    0.01: ("W0.01STI", "W4STG"),
    0.1: ("W0.1STI", "W5STG"),
    1: ("W1STI", "W6STG"),
    10: ("W10STI", "W6STG"),
    100: ("W100STI", "W6STG"),
}
# Hold; autozero on, filter, math, reading storage and system output off, text with its
# end signal; one reading for each trigger, the meter's own delay; no shifted function, and
# autorange, which every function has, so that no step on the way is invalid (p. 3-4).
_FIXED = "T4 FL0 Z1 M0 RS0 SO0 P0 O1 W1STN W-1STD S0 R1"
# For AC below 400 Hz, the mains too, the filter has to be on (p. 3-9), so there it is
# unless the call says otherwise. It adds 0.8 s, and 0.65 s in DC (Table 3-3). Ohms can't
# use it (p. 1-5).
_AC = ("VAC", "VACDC")

NO_UNIT = "No unit: ask the user what the meter's panel shows."
# untested: hp3456a-may-be-old
SHOULD_BE_NEW = (
    "Beamfind dropped the reading that waited in the meter, so this one should have been"
    " finished after the call began. It may have begun before: after a change, wait for one"
    " measurement first. No one has checked this on a real 3456A with a changing voltage"
    " yet, so compare it with the display."
)
WHAT_TO_PRESS = (
    "Have the user check that it's on, that its cable is in, and that its address is the"
    " one in the bench file's link. If so, it's probably in Hold, or waits for a single or"
    " external trigger: they press LOCAL if its REMOTE light is on, and press INT in the"
    " trigger keys at its panel, then you call again. A long settling delay looks the same"
)
LOOK_AT_IT = (
    "Have the user look at its display: an E and a number is an error, such as a setting"
    " that it refused. Then check that it's still on, and call again"
)
# untested: hp3456a-ohms
OHMS_NOT_CHECKED = (
    "By its manual the meter sends ohms, not kilohms, but no one has checked that on a"
    " real 3456A yet. Compare the value with the display."
)
# On the two highest ranges the meter puts its 10 megohm divider across the input and calculates
# (p. 8-18). One whose divider had a fault gave about -92 to -100 megohms with open leads.
# untested: hp3456a-open-ohms
NEGATIVE_OHMS = (
    "A negative value in ohms is no resistance. A large one means that nothing is connected,"
    " that it's beyond the range, or that the meter's high ranges have a fault: measure a"
    " known voltage on its 100V range. One close to 0 is the meter's own error. With any other, check that the circuit is off and discharged, and in 4-wire ohms"
    " that the sense leads aren't swapped."
)
# untested: hp3456a-refused-code
NOT_CONFIRMED = (
    "The meter confirms no setting. Ask the user whether its display shows this function,"
    " and no E with a number. If there's an E, don't use this reading: it may be an old one,"
    " or in other settings."
)
FILTER_OFF = (
    "The filter was off. Below 400 Hz, the mains included, an AC reading isn't accurate"
    " without it."
)
ZERO_OFF = (
    "Auto zero is off, and stays off. That adds a little error, and more as the meter's"
    " temperature changes. In 4-wire ohms a change of the leads isn't corrected either."
)
# untested: hp3456a-panel-free
MAYBE_REMOTE = "If its REMOTE light is on, LOCAL gives the panel back."
# untested: hp3456a-terminals
WHICH_TERMINALS = (
    "The meter didn't say whether it measures its front or its rear terminals. Ask the user"
    " how its FRONT/REAR switch stands, and whether the leads are on that side."
)
OVERWRITTEN = (
    "What was set at the meter's panel is overwritten, and Beamfind couldn't tell what it"
    " was."
)
LOCKED = "Its panel is locked but for the LOCAL key."


def _own_reading(reply: bytes) -> str | None:
    """What ``reply`` says if it's one reading of a 3456A, to show a user in setup."""
    if _OVERLOAD.fullmatch(reply):
        return "an overload"
    number = _NUMBER.fullmatch(reply)
    return None if number is None else number[1].decode()


class _Damaged(ToolError):
    """One reading of the meter's that came with a wrong character."""


def _damaged(reply: bytes) -> bool:
    """Whether ``reply`` is a reading but for one or two characters."""
    digits = b"0123456789"
    number = [b"+-", *[b".%b" % digits] * 8, b"E", b"+-", digits, b"\r"]
    overload = [b"+-", *[bytes([each]) for each in b"1999999.E9\r"]]
    for form in (number, overload):
        wrong = sum(got not in right for got, right in zip(reply, form))
        if len(reply) == len(form) and 1 <= wrong <= 2:
            return True
    return False


def _not_one(reply: bytes, link: str) -> tuple[str, str]:
    """Why ``reply`` isn't one reading of a 3456A, and what to do."""
    if _damaged(reply):
        why = (
            "It's a reading that came damaged, as the meter has sent one just after it was"
            " sent settings."
        )
        return why, "read again"
    if b"," in reply:
        return (
            "It looks like several readings for one trigger.",
            "have the user store 1 in the register N RDGS/TRIG at the panel",
        )
    step = (
        f"have the user check the meter's address and {link}. If another program changed"
        " its output format, switching the meter off and on puts that back, and clears its"
        " stored readings and program"
    )
    return "Something else may be at that address.", step


def _instead(reply: bytes) -> str:
    """The same for setup."""
    why, step = _not_one(reply, "link")
    return f"{why} {step[:1].upper()}{step[1:]}. Then call again."


class MeasureArgs(ToolInput):
    function: Literal["VDC", "VAC", "VACDC", "OHMS_2WIRE", "OHMS_4WIRE"]
    range: str = Field(
        default="auto",
        description=f"auto. For VDC also {', '.join(_VOLTS)}. VAC and VACDC lack 100mV."
        f" For ohms {', '.join(_OHMS)}",
    )
    speed: float = Field(
        default=10,
        description="Power line cycles for each reading: 0.01, 0.1, 1, 10 or 100. More"
        " is slower and more precise",
    )
    count: int = Field(default=1, strict=True, ge=1, description="Readings to take")
    filter: StrictBool | None = Field(
        default=None,
        description="The analog filter. Left out, it's on in VAC and VACDC and off"
        " otherwise. Ohms can't use it",
    )
    autozero: StrictBool = Field(
        default=True,
        description="False: the meter measures its own zero only when a setting changes."
        " Beamfind sends the settings for each reading, so there it makes little"
        " difference. It shows in what the meter measures by itself afterwards",
    )

    @property
    def filtered(self) -> bool:
        return self.function in _AC if self.filter is None else self.filter


Terminals = Literal["front", "rear"]


class MeasureResult(ReadResult):
    """Readings that Beamfind ordered with these settings."""

    function: str
    range: str
    speed: float = Field(description="Power line cycles for each reading")
    filter: bool
    autozero: bool
    unit: Literal["V", "ohm"]
    terminals: Terminals | None = Field(
        description="Which ones the meter measured, by its FRONT/REAR switch, asked right"
        " after the last reading. Null: it didn't say"
    )

    def summary(self) -> str:
        what = (
            f"{self.function}, range {self.range}, {self.speed:g} power line cycles,"
            f" {self.terminals or 'unknown'} terminals."
        )
        return f"{what} {super().summary()}"[:SUMMARY_MAX]


class DvmStatus(StatusResult):
    terminals: Terminals | None = Field(
        description="As the meter last said in a measurement. The switch may have moved"
        " since. Null: not since Beamfind started"
    )
    terminals_read_at: float | None


class HP3456A(MeterDriver):
    model = "hp3456a"
    models = (
        MeterModelRow(
            idn_maker="HP",
            idn_model="3456A",
            pid=None,
            name_seen=False,
            bench_checked=frozenset(),
            profile="hp3456a",
            from_manual=True,
        ),
    )
    vid = None
    reached_by = (Vxi11(behind_adapter=True),)
    catalog_file = "hp3456a.json"
    family_label = "HP 3456A"
    suggested_name = "dvm"
    bench_sheet = "meter3456a"
    checked_text = None
    untested_sentence = (
        "We've tried only DC volts, on one. Compare its first readings with the meter's"
        " display."
    )
    absent_next_step = (
        "check that the adapter has power and is on the network, and that the bench file"
        " has its address. It must answer *IDN? by itself. The next call opens the"
        " connection again"
    )
    wiring_keys = frozenset({"input"})
    first_listen = FirstListen(
        SETUP_S,
        _own_reading,
        _instead,
        "Have the user check that the meter is on and its GPIB cable is in. They press"
        " LOCAL if its REMOTE light is on, then INT in the trigger keys, and you call"
        " again. A long settling delay looks the same: a reading has to be done within"
        f" {SETUP_S:g} s. If it's still silent, RESET shows the meter's GPIB address for a"
        " second (p. 3-3), but puts all its settings back.",
    )

    # The connection on which a reply in the 3456A's own form came last.
    _known_on: int | None = None
    # How many readings to drop before one is kept, also for "latest", since the meter was
    # sent settings: one may be spoilt (the module docstring), and with Hold it comes once
    # more, unless T1 went out after it.
    _to_drop = 0
    # What the meter last said of its FRONT/REAR switch, and when.
    _terminals: Terminals | None = None
    _terminals_read_at: float | None = None
    _owes_side = False  # it was asked, and the answer hasn't come

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway:
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    # Readings

    def _hear(
        self,
        ctx: SequenceContext,
        index: int,
        wait_s: float = WAIT_S,
        hint: str = WHAT_TO_PRESS,
    ) -> float | None:
        """The meter's next reading, or None for an overload. Nothing else that comes is
        ever taken, or shown, for a number."""
        if ctx.remaining_s() < wait_s:
            hint = "The call's time limit came first."
        try:
            reply = ctx.listen(replace(_READING, deadline_s=wait_s))
            if self._owes_side and _SWITCH.fullmatch(reply):  # that answer, late
                self._owes_side = False
                reply = ctx.listen(replace(_READING, deadline_s=wait_s))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {wait_s:.3g} s. {hint}"
            ) from silent
        overload, number = _OVERLOAD.fullmatch(reply), _NUMBER.fullmatch(reply)
        if overload or number:  # one spelling is both, and then it's no number
            self._known_on = ctx.unit.generation
            return None if overload or number is None else float(number[1])
        self._known_on = None
        why, step = _not_one(reply, "the bench file's link")
        what = f"What {self.unit.link} sent isn't one reading of a 3456A. {why}"
        if index > 1:  # those before it stand
            raise ConfigurationChanged(f"{what} Next, {step}.")
        kind = _Damaged if _damaged(reply) else ToolError
        raise kind(what, unit=self.unit.name, next_step=f"{step}. bench_log has it")

    def _drop_one(self, ctx: SequenceContext) -> None:
        """Hear one reading and throw it away, damaged ones too. Anything that isn't a
        3456A's still ends the call."""
        try:
            self._hear(ctx, 1)
        except _Damaged:
            pass
        self._to_drop = max(0, self._to_drop - 1)

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        for _ in range(max(self._to_drop, 0 if latest else 1) if index == 1 else 0):
            self._drop_one(ctx)  # it may have waited for any time
        value = self._hear(ctx, index)
        reading = Reading(
            display="primary",
            function=None,
            unit=None,
            range_code=None,
            value=value,
            validity="overload" if value is None else "ok",
            read_at=wall(),
            acquisition="latest" if latest else "fresh",
            # untested: hp3456a-may-be-old
            may_be_arbitrarily_old=True,  # see the module docstring
            sample_index=index,
        )
        return [reading], before

    # Readings that Beamfind orders (see the module docstring)

    def _check_it_is_one(self, ctx: SequenceContext) -> None:
        """Before the first message on a connection, a reply in the 3456A's own form. In
        Hold none comes, so the meter is asked which terminals its switch has chosen. That
        changes no setting (p. 3-27)."""
        if self._known_on == ctx.unit.generation:
            return
        try:
            self._hear(ctx, 1, FIRST_S)
            return
        except NothingHeard:
            ctx.send_codes(["code.sw1"])
        name, link = self.unit.name, self.unit.link
        try:
            reply = ctx.listen(replace(_READING, deadline_s=FIRST_S))
        except NothingHeard as silent:
            raise NothingHeard(
                f"{name} gave no reading, and no answer to SW1, which a 3456A answers in"
                " Hold too. No setting was sent. Have the user check that it's on, that its"
                f" cable is in, and that its address is the one in the bench file's link, {link}."
                f" {MAYBE_REMOTE}"
            ) from silent
        if not any(form.fullmatch(reply) for form in (_SWITCH, _NUMBER, _OVERLOAD)):
            raise ToolError(
                f"What {link} answered to SW1 isn't a 3456A's answer. Something else may be"
                " at that address. No setting was sent.",
                unit=name,
                next_step="have the user check the meter's address and the bench file's"
                f" link. bench_log has the answer. {MAYBE_REMOTE}",
            )
        self._known_on = ctx.unit.generation

    def _hold(self, ctx: SequenceContext, settings: list[str]) -> None:
        """Send every setting with Hold, then listen until nothing more comes."""
        ctx.send_codes(settings)
        for _ in range(OLD_MAX + 1):
            try:
                ctx.listen(replace(_READING, deadline_s=SILENT_S))
            except NothingHeard:
                return
        raise NothingHeard(
            f"{self.unit.name} goes on sending in Hold, so a new reading can't be told"
            f" from an old one. {LOOK_AT_IT}"
        )

    def _order(
        self,
        args: MeasureArgs,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        """One reading in ``args``' settings, in place of ``read_sample``."""
        function, unit, ranges = _FUNCTIONS[args.function]
        chosen = "R1" if args.range == "auto" else ranges[args.range]

        def codes(*texts: str) -> list[str]:
            fixed = _FIXED.split()
            if not args.autozero:  # only now: a shifted function refuses it (p. 3-4)
                fixed = [*(code for code in fixed if code != "Z1"), "Z0"]
            whole = [*fixed, function, *texts]
            return [f"code.{text.lower()}" for text in whole]

        filtered = ["FL1"] if args.filtered else []
        settings = codes(*filtered, chosen, *_SPEEDS[args.speed])
        if index == 1:
            self._hold(ctx, settings)
            # untested: hp3456a-quick-first
            ctx.send_codes(codes(chosen, *_SPEEDS[0.01], "T3"))
            try:
                ctx.listen(_READING)  # whatever it is, a slow old one too
            except NothingHeard as silent:
                raise NothingHeard(
                    f"{self.unit.name} gave no reading in these settings. {LOOK_AT_IT}"
                ) from silent
        for again in (False, True):
            self._hold(ctx, settings)
            began = ctx.clock()
            ctx.send_codes([*settings, "code.t3"])
            # Autoranging down can take three measurements more (p. 3-8), each 4.2 s at 100
            # power line cycles and 50 Hz (p. 1-6), and the filter's 0.8 s each time.
            value = self._hear(ctx, index, 5 + 0.17 * args.speed, LOOK_AT_IT)
            # Had the meter refused a code and with it the trigger, it might send its last
            # reading once more, 96 ms after the message. No measurement of 10 power line
            # cycles or more, begun after ``began``, can be done so soon. A faster one can, so
            # there only NOT_CONFIRMED says it.
            # untested: hp3456a-refused-code
            early = args.speed >= 10 and ctx.clock() - began < 0.9 * args.speed / 60
            # But an overload can: with open leads in ohms one came after 9 ms (bench
            # 2026-12-28, a meter that needed a repair). So that's ordered once more, and
            # believed if it comes again.
            # untested: hp3456a-open-ohms
            if value is not None or again or not early:
                break
        if early and value is not None:
            raise NothingHeard(
                f"{self.unit.name} sent a reading sooner than it can measure one, so it"
                f" isn't the one that was ordered. {LOOK_AT_IT}"
            )
        reading = Reading(
            display="primary",
            function=args.function,
            unit=unit,
            range_code=None if args.range == "auto" else int(chosen[1]),
            value=value,
            validity="overload" if value is None else "ok",
            read_at=wall(),
            acquisition="fresh",
            may_be_arbitrarily_old=False,
            sample_index=index,
        )
        return [reading], before

    def _ask_terminals(
        self, ctx: SequenceContext, wall: Callable[[], float]
    ) -> Terminals | None:
        """Which terminals the readings just taken are from. Whatever goes wrong here, they
        stand."""
        side: Terminals | None = None
        self._owes_side = True
        try:
            ctx.send_codes(["code.sw1"])
            # untested: hp3456a-terminals
            for _ in range(OLD_MAX):  # its last reading may come once more first
                reply = ctx.listen(replace(_READING, deadline_s=SILENT_S))
                if _SWITCH.fullmatch(reply):
                    side = "front" if reply[:1] == b"1" else "rear"
                    self._owes_side = False
                    break
        except TransportError:  # silence too. The worker reports a fault
            pass
        if side is None:
            ctx.note(WHICH_TERMINALS)
            return None
        if self._terminals not in (None, side):
            ctx.note(
                f"The meter's FRONT/REAR switch has moved from {self._terminals} to {side}"
                " since Beamfind's last measurement, perhaps during this one. Check that"
                f" the leads are on the {side} terminals."
            )
        self._terminals, self._terminals_read_at = side, wall()
        return side

    def _run_again(self, ctx: SequenceContext, args: MeasureArgs) -> None:
        """Let the meter measure by itself again, and say what stays changed."""
        if not ctx.wrote:  # nothing reached it, so nothing changed
            return
        again = False
        try:
            with ctx.cleanup():
                ctx.send_codes(["code.t1"])
                again, self._to_drop = True, 1
        except TransportError:  # the worker reports the fault
            pass
        now = (
            f"Beamfind told it to measure by itself again, in {args.function}, range"
            f" {args.range}, {args.speed:g} power line cycles, filter"
            f" {'on' if args.filtered else 'off'}, auto zero"
            f" {'on' if args.autozero else 'off'}."
            if again
            else "Beamfind couldn't tell it to measure by itself again. Before"
            f" {self.unit.name}_read the user has to press LOCAL, then INT."
        )
        ctx.note(f"{OVERWRITTEN} {now} {LOCKED}")

    def _measure(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        self._check_it_is_one(ctx)
        self._to_drop = 2
        try:
            taken = take_readings(
                self,
                ctx,
                ReadArgs(mode="burst" if args.count > 1 else "fresh", count=args.count),
                wall,
                partial(self._order, args),
            )
            terminals = self._ask_terminals(ctx, wall)
        finally:
            self._run_again(ctx, args)
        taken.notes.append(NOT_CONFIRMED)
        unit = _FUNCTIONS[args.function][1]
        if unit == "ohm":
            taken.notes.append(OHMS_NOT_CHECKED)
            if any((reading.value or 0) < 0 for reading in taken.readings):
                taken.notes.append(NEGATIVE_OHMS)
        if args.function in _AC and not args.filtered:
            taken.notes.append(FILTER_OFF)
        elif args.function not in _AC and not args.autozero:  # AC keeps its accuracy
            taken.notes.append(ZERO_OFF)
        return MeasureResult(
            **dict(taken),
            function=args.function,
            range=args.range,
            speed=args.speed,
            filter=args.filtered,
            autozero=args.autozero,
            unit=unit,
            terminals=terminals,
        )

    def _status(self, ctx: SequenceContext) -> DvmStatus:
        return DvmStatus(
            **dict(adapter_status(self, ctx, NO_UNIT)),
            terminals=self._terminals,
            terminals_read_at=self._terminals_read_at,
        )

    # The tools

    @tool(name="measure", title="Take a measurement", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Take one or more readings in the function, range and speed you give, with their
        unit. Each is measured after this call began, whatever the panel was set to.
        Check the wiring first, and take the leads off a source before a change to ohms. The
        most the input may see is 1000 V peak for VDC, for VAC and VACDC 1000 V peak, 700 V
        rms and 10^8 V Hz, whichever is least, and 350 V peak for ohms. The low terminal may
        be 200 V peak from the guard, and the guard 500 V peak from the case. A range is no
        permission. terminals says whether the meter measured its front or its rear ones: a
        reading from the wrong side looks like any other. For ohms, switch the circuit off and discharge it first: the meter sends
        up to 1 mA through it, and has up to 9.5 V with nothing connected.
        This overwrites what the user set at the panel, and can't notice what that was. The
        meter then keeps this function, range and speed and measures by itself, with its
        panel locked but for LOCAL. Nobody should use the panel during the call.
        The filter takes noise off a DC reading. In AC below 400 Hz, the mains included, a
        reading isn't accurate without it. Turn autozero off only if the user asks: it
        adds a little error, and is for what the meter then measures by itself.
        A reading takes about 1 s at 10 power line cycles and 5 s at 100, and with the
        filter 1 s more. A call takes 1 s more for its start. No new reading begins after 60 s. The
        meter confirms no setting: ask the user what its display shows. Check validity,
        partial, reason and notes before using a value."""
        name, ranges = self.unit.name, _FUNCTIONS[args.function][2]
        if args.range not in ("auto", *ranges):
            raise ToolError(
                f"{args.function} has no range {args.range!r}. Nothing was sent.",
                unit=name,
                next_step=f"use auto, {', '.join(ranges)}",
            )
        if args.speed not in _SPEEDS:
            raise ToolError(
                f"There's no speed of {args.speed:g} power line cycles. Nothing was sent.",
                unit=name,
                next_step=f"use {', '.join(f'{speed:g}' for speed in _SPEEDS)}",
            )
        if args.filter and args.function not in ("VDC", *_AC):
            raise ToolError(
                "The meter can't use its filter in ohms. Nothing was sent.",
                unit=name,
                next_step="leave filter out",
            )
        return await self._submit(
            call, "measure", lambda ctx: self._measure(ctx, args, call.app.wall)
        )

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> DvmStatus:
        """Check that the meter's adapter is the one in the bench file, and show the last
        reading that Beamfind took and which terminals it last measured. This asks the meter nothing: it can't say who it is,
        its function, its range or its unit. Ask the user what its panel shows.
        lock says whether other programs on the network were kept off the meter during the
        last call. Between calls they can use it. It's unknown until the first reading."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings, in whatever the meter is set to, without a unit.
        To get one with its unit, use the measure tool, which changes the settings.
        A reading is a number without a unit: volts, ohms, a ratio or the result of the
        meter's math. Ask the user what the panel shows, and never guess.
        "fresh" drops the reading that waits in the meter and gives the next one, so it
        takes two measurements: 7 s or more at 100 power line cycles. "latest" gives the
        one that waits, of unknown age. "burst" takes count fresh readings, with
        statistics, and begins none after timeout_s. "settled" doesn't work, since the
        meter doesn't say its range.
        In Hold, or while the meter waits for a single or external trigger, no reading
        comes: the call ends after 10 to 20 s and says what to press. Nothing is sent to
        the meter.
        Check validity, partial, reason and notes before using a value."""
        if args.mode == "settled":
            raise ToolError(
                "Beamfind can't judge when this meter has settled, since it doesn't say its"
                " range. Nothing was read.",
                unit=self.unit.name,
                next_step="take a burst and compare its readings",
            )
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        result = take_readings(self, ctx, args, wall)
        if any(reading.value is not None for reading in result.readings):
            result.notes.append(NO_UNIT)
            if args.mode != "latest":
                result.notes.append(SHOULD_BE_NEW)
        return result
