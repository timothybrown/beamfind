"""Keysight's 34460A, 34461A, 34465A and 34470A multimeters over USB or their network port,
from their manual. Nobody on the project owns one.

The pages are those of the Truevolt Series Operating and Service Guide (34460-90901,
Edition 13).

**A range in current belongs to one of its two amps jacks** (p. 322): 10 A to the 10 A one,
at the front only, and the others to the 3 A one. So each choice of a range names the jack
first, and "auto" takes the one in the bench file. The manual doesn't say whether the circuit
there stays closed when the function changes. Of a change of range it says so only for the
34465A and 34470A, on the 3 A jack (p. 329).

**What differs from one model to the next is in its row** (``TruevoltRow``). A 34460A has one
amps jack and no inputs at the rear, so it's neither asked nor told which.

Any query may put the meter in remote (p. 81 says so of its two larger sisters), so each
call gives the panel back at its end, except while a session holds the meter. No query tells
whether it's in remote. The catalog has no command that starts a measurement but ``READ?``,
which is the driver's own.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field

from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._scpi_meter import (
    _RESOLUTION,
    FUNCTIONS,
    OHMS,
    Function,
    MeasureArgs,
    MeasureResult,
    Settings,
    StatusResult,
    TruevoltLike,
    _number,
    amps,
)
from beamfind.instruments.base import (
    CallContext,
    Identity,
    IdentitySequence,
    ToolError,
    tool,
)
from beamfind.meter.types import MeterModelRow, ReadArgs, ReadResult, StatusArgs
from beamfind.sim.keysight34461a import Sim34461A
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

KEYSIGHT, AGILENT = "Keysight Technologies", "Agilent Technologies"


AMPS = (1e-4, 1e-3, 0.01, 0.1, 1.0, 3.0)  # p. 320


def _functions(
    amps_dc: tuple[float, ...] = AMPS,
    jack: tuple[float, ...] = (10.0,),
    ohms: tuple[float, ...] = OHMS,
) -> dict[str, Function]:
    """With the model's ranges. ``jack`` is the 10 A one's."""
    found = {
        n: replace(f, takes=ohms) if "RES" in n else f for n, f in FUNCTIONS.items()
    }
    return found | amps((*amps_dc, *jack), (*AMPS, *jack))


# Capacitance is read if somebody chose it at the panel, and never chosen (p. 309).
# untested: k34461a-capacitance
_BIG = _functions((1e-6, 1e-5, *AMPS), ohms=(*OHMS, 1e9)) | {
    "CAP": Function("capacitance", "F", None, "capacitance")
}


@dataclass(frozen=True)
class TruevoltRow(MeterModelRow):
    """A model with its functions and their ranges, its steps at each speed as a part of the
    range (p. 453), and its gate times (p. 333). A ``small`` one has no 10 A jack and nothing
    to connect at the rear."""

    functions: Mapping[str, Function] = field(default_factory=_functions)
    steps: Mapping[float, float] = field(default_factory=lambda: _RESOLUTION)
    gates: tuple[float, ...] = (0.01, 0.1, 1)
    small: bool = False


def _row(maker: str, model: str, pid: str | None, *more: Any) -> TruevoltRow:
    return TruevoltRow(
        maker,
        model,
        pid,
        False,
        frozenset(),
        profile=f"k{model.lower()}",
        from_manual=True,
        not_by_usb=pid is None,
        **dict(zip(("functions", "steps", "gates", "small"), more)),
    )


# The faster speeds of the DIG option aren't here, since nothing shows whether it's there.
_SMALL = (
    _functions(jack=()),
    {0.02: 3e-4, 0.2: 1e-4, 1.0: 3e-5, 10.0: 1e-5, 100.0: 3e-6},
    (0.01, 0.1, 1),
    True,
)
_GATES = (0.001, 0.01, 0.1, 1)
_STEPS_34465A = {
    0.02: 3e-6,
    0.06: 1.5e-6,
    0.2: 7e-7,
    1.0: 3e-7,
    10.0: 1e-7,
    100.0: 3e-8,
}
_STEPS_34470A = {0.02: 1e-6, 0.06: 5e-7, 0.2: 3e-7, 1.0: 1e-7, 10.0: 3e-8, 100.0: 1e-8}
# The names are at pp. 265 and 266: newer firmware can still give Agilent's. The guide
# has no USB ID. Several projects on GitHub use 1301 for a 34461A, an owner's log has 1601 for
# a 34460A, and sigrok's wiki 0101 for a 34465A. Nobody named the 34470A's.
# untested: k34461a-usb-id
ROWS = (
    _row(KEYSIGHT, "34461A", "1301"),
    _row(AGILENT, "34461A", "1301"),
    _row(KEYSIGHT, "34460A", "1601", *_SMALL),
    _row(AGILENT, "34460A", "1601", *_SMALL),
    _row(KEYSIGHT, "34465A", "0101", _BIG, _STEPS_34465A, _GATES),
    _row(KEYSIGHT, "34470A", None, _BIG, _STEPS_34470A, _GATES),
)

NOT_GIVEN_BACK = (
    "Beamfind doesn't give the meter's panel back now, since it couldn't read the meter's"
    " function. Press Local at the meter."
)


class KeysightMeasureArgs(MeasureArgs):
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", which is all that frequency takes, or 0.1, 1, 10, 100 or 1000 V, or'
            " 100 to 1e8 ohms in decades. For current 1e-4, 0.001, 0.01, 0.1, 1 or 3 A on"
            " the 3 A jack, or 10 for the 10 A jack, which a 34460A doesn't have. A 34465A"
            ' or 34470A also has 1e9 ohms, and 1e-6 and 1e-5 A for DC. "auto" takes the'
            " jack in the bench file"
        ),
    )
    nplc: float | None = Field(
        default=None,
        description="Power line cycles for DC volts, DC current and ohms: 0.02, 0.2, 1,"
        " 10 or 100, and 0.06 on a 34465A or 34470A",
    )


class Keysight34461A(TruevoltLike):
    model = "keysight34461a"
    # VXI-11 is on from the factory (p. 403). On a 34460A the port is an option (p. 26).
    # untested: k34461a-network
    reached_by = (Usbtmc(), Vxi11(untried=True))
    models = ROWS
    vid = "2a8d"
    catalog_file = "keysight34461a.json"
    family_label = "Keysight Truevolt"
    bench_sheet = "meter34461a"
    checked_text = None
    untested_sentence = (
        "Check the first readings against another meter. Before hazardous voltages, the"
        " manual asks for a full self-test at the panel with every lead off (p. 15)."
    )
    # untested: k34461a-current
    unsure = "whether a circuit in its amps jack stays closed as the function changes"
    # No instructions_paragraph: a bench with every family has no room for one more
    # (``beamfind.server``), so the tools' descriptions say it all.
    absent_next_step = (
        "check that the meter is switched on and its USB cable is in. The next call"
        " opens the link again. An old measurement may still be running. If the panel"
        " doesn't react, press Local"
    )
    local_key = "Local"  # p. 150
    identity_sequence = IdentitySequence()
    # untested: k34461a-usb-clear
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a Truevolt meter, since nobody has"
        " seen what one does there"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})
    current_jacks = frozenset({"3A", "10A", "none"})
    # From the same reports as the 34461A's own ID.
    # untested: k34461a-usb-id
    named_ids: ClassVar[Mapping[str, str]] = {
        "2a8d:0201": "It's probably a Keysight 34470A, which Beamfind knows only by its"
        " network port so far. Please send us bench_scan's support_request, so that we"
        " learn its USB ID.",
        "0957:1a07": "It's probably an older 34461A, from Agilent. Beamfind knows only the"
        " newer USB ID, 2a8d:1301.",
    }
    functions = _functions()
    scales: ClassVar[Mapping[str, str]] = {
        **TruevoltLike.scales,
        "PCT": "percent",  # p. 219
        "SCAL": "Mx-B",
        "SCALE": "Mx-B",
    }
    _small = False
    not_given_back = NOT_GIVEN_BACK
    diode_open = "5 V across the diode test"  # p. 244. p. 78 says 5 V.
    pulse = "3.3 V"  # p. 457
    jack_conducts = "may still conduct to LO, whatever the meter shows"  # p. 18

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> Sim34461A:
        return Sim34461A(clock=clock, serial=unit.instrument_serial)

    # Who it is

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        pairs = {
            "34401A": ("34460A", "34461A"),
            "34410A": ("34465A", "34470A"),
            "34411A": ("34465A", "34470A"),
        }
        if (pair := pairs.get(model)) is None:
            return said
        return (
            f"{said}. A {pair[0]} or {pair[1]} can give that name (p. 150 of the Truevolt"
            " guide). If it's one of them, choose its own number as its SCPI ID in the"
            " user settings at its panel, then try again"
        )

    def row_problem(self, row: MeterModelRow) -> str | None:
        if (
            isinstance(row, TruevoltRow)
            and row.small
            and self.unit.current_jack == "10A"
        ):
            return f"a {row.idn_model} has no 10 A jack, and the bench file has a lead in it"
        return None

    def check_notes(self, unit: UnitConfig) -> None:
        super().check_notes(unit)
        if self._small and unit.current_jack == "10A":
            raise ConfigError(f"{unit.name} has no 10 A jack")

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        assert ctx.unit.identity is not None
        row = ctx.unit.identity.row
        assert isinstance(row, TruevoltRow)
        self.functions, self.resolution = row.functions, row.steps
        self.gates, self._small, self.rear = row.gates, row.small, not row.small

    # untested: k34461a-panel-back
    def connection_notes(self, identity: Identity) -> list[str]:
        note = (
            "Asking the meter who it is may have put its panel in remote. The next call"
            " gives the panel back, or press Local. Going back to local clears its stored"
            " readings."
        )
        return [note]

    # What its base asks for

    def _check_ready(self, now: Settings) -> None:
        if now.scaling in ("percent", "Mx-B"):
            raise ToolError(
                f"Beamfind started no measurement: the meter's scaling ({now.scaling}) is on,"
                " and Beamfind doesn't read numbers in that.",
                unit=self.unit.name,
                next_step="have the user agree to switch it off, then send CALCulate:SCALe"
                " OFF with command_set",
            )
        super()._check_ready(now)

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        if self._small:
            return {"amps_terminals": "3A"}
        chosen = _number(ctx.query(f"{kind.ranges}.terminals"))
        amps = {3.0: "3A", 10.0: "10A"}.get(chosen)
        if amps == "3A":  # the range queries are the 3 A input's (p. 322)
            return {"amps_terminals": amps}
        fixed = amps == "10A"
        return {
            "amps_terminals": amps,
            "range": 10.0 if fixed else None,
            "autorange": False if fixed else None,
        }

    def _no_jack(self, now: Settings) -> str | None:
        if now.amps_terminals is None:
            return "Beamfind couldn't read which amps jack is chosen"
        if now.amps_terminals == "10A" and now.terminals != "front":
            return (
                "the 10 A jack is chosen, which is at the front only, and the Front/Rear"
                f" switch is {now.terminals or 'unknown'}"
            )
        return None

    def _range_steps(
        self, kind: Function, wanted: str | float | None
    ) -> list[tuple[str, str | float]]:
        """The jack goes first. On the 10 A one there's nothing more to set."""
        jack, now = self.unit.current_jack, self._seen
        steps = super()._range_steps(kind, wanted)
        if self._small or not (kind.ranges or "").startswith("current."):
            return steps
        assert now is not None
        rear = now.terminals == "rear"
        if wanted == 10 and rear:
            raise self._unsent(
                "The 10 A jack is at the front only, and the Front/Rear switch is at the"
                " rear."
            )
        if wanted is None and jack == "none":
            return steps
        high = wanted == 10 or wanted in (None, "auto") and jack == "10A" and not rear
        chosen = (f"{kind.ranges}.terminals", 10.0 if high else 3.0)
        return [chosen] if high else [chosen, *steps]

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, terminals, range, trigger, null and scaling, and
        show Beamfind's last reading. It starts no measurement.
        Like every call, it may put the meter in remote and gives the panel back at its
        end. That can stop readings running at the panel and clears the stored ones.
        The meter can't say whether it's in remote or where the leads are. Check the
        wiring with the user. Null means unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "latest" gives the meter's last one, of unknown
        age. "settled" (DC volts, DC current and ohms only) looks for three
        readings within three steps of the meter's resolution on one range. "burst" takes
        count fresh readings, with statistics. Both use timeout_s within a 60-second call.
        If the function can't be read, only "latest" works. If current is measured on
        another jack than the bench file's lead is in, the notes say so.
        A fresh reading is refused if the meter waits for a trigger or has a null that
        waits for its first reading.
        Resistance, continuity and diode tests pass up to about 1 mA through the circuit.
        A reading isn't given if the settings changed while it was taken.
        Each measurement gives a 3.3 V pulse at the rear VM Comp connector, as the panel's
        own ones do.
        The call may put the meter in remote. It gives the panel back at its end unless a
        session holds the meter, which clears the stored readings and can end readings
        running at the panel.
        Check validity, partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(
        self, call: CallContext, args: KeysightMeasureArgs
    ) -> MeasureResult:
        """Set what you give of function, range, speed and trigger, read each back, and then
        take count new readings. The settings stay. With count 0 it only sets. If a setting
        didn't take, the call stops, says why and gives no reading.
        Check the wiring first. Resistance, continuity and diode tests pass up to about
        1 mA through the circuit, depending on the range.
        Before hazardous voltages, go through the input's limits in guide/meter.md with
        the user. No range is a permission.
        Current goes through an amps jack, in series: at most 3 A or 10 A, by the jack. A
        lead left there may short what it touches in every function. A change into, within
        or out of current can open that circuit. If something is connected there, ask the
        user first.
        Each function keeps its own settings and null. 2-wire and 4-wire ohms share theirs.
        A change of function switches scaling off and clears the stored readings.
        Check stopped, validity, partial, reason and notes before using a value."""
        return await self._submit(
            call,
            "measure",
            lambda ctx: self._set_and_read(ctx, args, call.app.wall),
        )
