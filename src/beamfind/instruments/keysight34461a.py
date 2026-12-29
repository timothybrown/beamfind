"""Keysight's 34461A multimeter over USB, from its manual. Nobody on the project owns one.

The pages are those of the Truevolt Series Operating and Service Guide (34460-90901,
Edition 13).

**A range in current belongs to one of its two amps jacks** (p. 322): 10 A to the 10 A one,
at the front only, and the others to the 3 A one. So each choice of a range names the jack
first, and "auto" takes the one in the bench file. The manual doesn't say whether the circuit
there stays closed when the function or the range changes.

Any query may put the meter in remote (p. 81 says so of its two larger sisters), so each
call gives the panel back at its end, except while a session holds the meter. No query tells
whether it's in remote. The catalog has no command that starts a measurement but ``READ?``,
which is the driver's own.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._scpi_meter import (
    FUNCTIONS,
    Function,
    MeasureArgs,
    MeasureResult,
    Settings,
    StatusResult,
    TruevoltLike,
    _number,
    amps,
)
from beamfind.instruments.base import CallContext, Identity, IdentitySequence, tool
from beamfind.meter.types import MeterModelRow, ReadArgs, ReadResult, StatusArgs
from beamfind.sim.keysight34461a import Sim34461A
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

KEYSIGHT, AGILENT = "Keysight Technologies", "Agilent Technologies"


@dataclass(frozen=True)
class _NamedRow(MeterModelRow):
    """A model that Beamfind only knows by name."""

    @property
    def supported(self) -> bool:
        return False


def _row(cls: type[MeterModelRow], maker: str, model: str, pid: str | None = None):
    return cls(
        idn_maker=maker,
        idn_model=model,
        pid=pid,
        name_seen=False,
        bench_checked=frozenset(),
        profile=f"k{model.lower()}",
        from_manual=True,
    )


# The names are at pp. 265 and 266: newer firmware can still give Agilent's. The guide
# has no USB ID. Several projects on GitHub use this one for a 34461A.
# untested: k34461a-usb-id
ROWS = (
    _row(MeterModelRow, KEYSIGHT, "34461A", "1301"),
    _row(MeterModelRow, AGILENT, "34461A", "1301"),
    *(_row(_NamedRow, KEYSIGHT, model) for model in ("34460A", "34465A", "34470A")),
    _row(_NamedRow, AGILENT, "34460A"),
)

AMPS = (1e-4, 1e-3, 0.01, 0.1, 1.0, 3.0)  # p. 320
NOT_GIVEN_BACK = (
    "Beamfind doesn't give the meter's panel back now, since it couldn't read the meter's"
    " function. Press Local at the meter."
)


class Keysight34461A(TruevoltLike):
    model = "keysight34461a"
    # VXI-11 is on from the factory (p. 403).
    # untested: k34461a-network
    reached_by = (Usbtmc(), Vxi11(untried=True))
    models = ROWS
    vid = "2a8d"
    catalog_file = "keysight34461a.json"
    family_label = "Keysight 34461A"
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
        "no USBTMC clear or status-byte read is sent to a 34461A, since nobody has seen"
        " what one does there"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})
    current_jacks = frozenset({"3A", "10A", "none"})
    # From the same reports as the 34461A's own ID.
    # untested: k34461a-usb-id
    named_ids: ClassVar[Mapping[str, str]] = {
        "2a8d:0101": "It's probably a Keysight 34465A, which Beamfind doesn't support yet.",
        "0957:1a07": "It's probably an older 34461A, from Agilent. Beamfind knows only the"
        " newer USB ID, 2a8d:1301.",
    }
    functions = FUNCTIONS | amps((*AMPS, 10.0), (*AMPS, 10.0))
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
        if model != "34401A":
            return said
        return (
            f"{said}. A 34461A can give that name, and so can a 34460A (p. 150 of the"
            " Truevolt guide). If it's a 34461A, choose 34461A as its SCPI ID in the"
            " user settings at its panel, then try again"
        )

    def row_problem(self, row: MeterModelRow) -> str | None:
        if not row.supported:
            return f"Beamfind doesn't support the {row.idn_model} yet"
        return None

    # untested: k34461a-panel-back
    def connection_notes(self, identity: Identity) -> list[str]:
        note = (
            "Asking the meter who it is may have put its panel in remote. The next call"
            " gives the panel back, or press Local. Going back to local clears its stored"
            " readings."
        )
        return [note]

    # What its base asks for

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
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
        if not (kind.ranges or "").startswith("current."):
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
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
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
