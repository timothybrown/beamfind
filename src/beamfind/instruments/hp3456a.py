"""HP's 3456A voltmeter of 1982, behind a network adapter: readings only.

It was written from the meter's Operating and Service Manual (03456-90006). The pages here
are those printed in it.

**Beamfind sends this meter nothing.** It has no ``*IDN?``, so its adapter is asked who it
is, and the bench file says that a 3456A is at that address (``Driver.transport_kind``).
Whoever addresses the meter to talk gets a reading (p. 3-26). On this bus an instrument
goes to remote when it's addressed to listen, so its panel should stay the user's. Nobody
has checked that yet.

**A reading is a number and nothing else** (p. 3-25). The meter doesn't say its function,
its range, or that its math has changed the number, and no command asks for them. So a
result has no unit, and says to ask the user.

**How old a reading is.** The manual doesn't say how long a finished one waits, nor that
the meter sends each only once. "Fresh" drops the first one that it hears and gives the
second, which should have been finished after the call began. That takes a meter that goes
on measuring by itself, as it does from power-on (p. 3-8). Until somebody has seen it on a
real one, every reading is marked as one that may be old.
"""

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import Field

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, Identity, ToolError, tool
from beamfind.meter.driver import MeterDriver
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    MeterResult,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
    _last_reading,
)
from beamfind.sim.hp3456a import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import NothingHeard, ReplyContract, ReplyKind
from beamfind.workers import IDN_ENTRY, SequenceContext

# Builder's number, for each reading: at 100 power line cycles one takes some 3.4 s. A
# settling delay can be longer than any wait (p. 3-11).
WAIT_S = 10.0
_READING = ReplyContract(ReplyKind.LINE, deadline_s=WAIT_S)
# Seven digits with a point after any of them, the first 0 or 1, then the exponent. The
# transport has taken off the LF (p. 3-25).
_NUMBER = re.compile(rb"([+-](?=[\d.]{8}E)[01]\d*\.\d*E[+-]\d)\r")
_OVERLOAD = re.compile(rb"[+-]1999999\.E\+?9\r")

NO_UNIT = "No unit: ask the user what the meter's panel shows."
SHOULD_BE_NEW = (
    "Beamfind dropped the reading that waited in the meter, so this one should have been"
    " finished after the call began. It may have begun before: after a change, wait for one"
    " measurement first. No one has checked this on a real 3456A yet, so compare it with the"
    " display."
)
WHAT_TO_PRESS = (
    "Have the user check that it's on, that its cable is in, and that its address is the"
    " one in the bench file's link. If so, it's probably in Hold, or waits for a single or"
    " external trigger: they press INT in the trigger keys at its panel, then you call"
    " again. A long settling delay looks the same"
)


class StatusResult(MeterResult):
    """What Beamfind knows without asking the meter anything."""

    model: str | None
    adapter_serial: str | None
    address: str
    link: str
    lock: Literal["held", "none", "unknown"]
    notice: str | None
    on_trust: str = Field(description="What Beamfind can't check")
    last_reading: Reading | None

    def summary(self) -> str:
        parts = [
            f"Meter {self.model or 'model unknown'} at {self.address} {self.link}."
        ]
        if self.last_reading is not None:
            parts.append(_last_reading(self.last_reading).strip())
        said = (self.notice, self.on_trust)
        parts += [line for line in said if line and line not in self.notes]
        return self._summary(" ".join(parts))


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
    transport_kind = "vxi11"
    catalog_file = "hp3456a.json"
    family_label = "HP 3456A"
    bench_sheet = "meter3456a"
    checked_text = None
    untested_sentence = "Compare its first readings with the meter's display."
    absent_next_step = (
        "check that the adapter has power and is on the network, and that the bench file"
        " has its address. It must answer *IDN? by itself. The next call opens the"
        " connection again"
    )
    wiring_keys = frozenset({"input"})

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

    # What nobody can check

    def _standing(self) -> str:
        return (
            "Beamfind can only check the adapter. It takes your word that the HP 3456A is at"
            f" {self.unit.link}."
        )

    def limit_notices(self) -> list[str]:
        """It has no limits, but bench_status shows these lines at all times."""
        return [self._standing()]

    def connection_notes(self, identity: Identity) -> list[str]:
        return [self._standing()]

    # Readings

    def _hear(self, ctx: SequenceContext, index: int) -> float | None:
        """The meter's next reading, or None for an overload. Nothing else that comes is
        ever taken, or shown, for a number."""
        try:
            reply = ctx.listen(_READING)
        except NothingHeard as silent:
            raise NothingHeard(
                f"{self.unit.name} gave no reading within {WAIT_S:g} s. {WHAT_TO_PRESS}"
            ) from silent
        if _OVERLOAD.fullmatch(reply):
            return None
        if number := _NUMBER.fullmatch(reply):
            return float(number[1])
        if b"," in reply:
            why = "It looks like several readings for one trigger."
            step = "have the user store 1 in the register N RDGS/TRIG at the panel"
        else:
            why = "Something else may be at that address."
            step = (
                "have the user check the meter's address and the bench file's link. If"
                " another program changed its output format, switching the meter off and on"
                " puts that back, and clears its stored readings and program"
            )
        what = f"What {self.unit.link} sent isn't one reading of a 3456A. {why}"
        if index > 1:  # those before it stand
            raise ConfigurationChanged(f"{what} Next, {step}.")
        raise ToolError(
            what, unit=self.unit.name, next_step=f"{step}. bench_log has it"
        )

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        if index == 1 and not latest:
            self._hear(ctx, index)  # it may have waited for any time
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
            may_be_arbitrarily_old=True,  # see the module docstring
            sample_index=index,
        )
        return [reading], before

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Check that the meter's adapter is the one in the bench file, and show the last
        reading that Beamfind took. This asks the meter nothing: it can't say who it is,
        its function, its range or its unit. Ask the user what its panel shows.
        lock says whether other programs on the network are kept off the meter while
        Beamfind is connected. It's unknown until the first reading."""
        return await self._passive(call, "status", self._status)

    def _status(self, ctx: SequenceContext) -> StatusResult:
        ctx.query(IDN_ENTRY)  # on a connection from before, the adapter may be gone
        unit, identity = self.unit, ctx.unit.identity
        assert unit.address is not None and unit.link is not None
        locked = getattr(ctx.transport, "locked", None)
        if locked is False:
            ctx.note(
                "The adapter gave no lock, so other programs can use the meter at the same"
                " time."
            )
        last = self.last_sample[0] if self.last_sample else None
        if last is not None and last.value is not None:
            ctx.note(NO_UNIT)
        return StatusResult(
            model=identity.row.idn_model if identity else None,
            adapter_serial=identity.serial if identity else None,
            address=unit.address,
            link=unit.link,
            lock="unknown" if locked is None else "held" if locked else "none",
            notice=self.untested(identity) if identity else None,
            on_trust=self._standing(),
            last_reading=last,
        )

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings, in whatever the meter's panel is set to.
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
