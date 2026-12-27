"""Keysight's 34461A multimeter over USB, from its manual. Nobody on the project owns one.

The pages are those of the Truevolt Series Operating and Service Guide (34460-90901,
Edition 13).

``NoCurrentMeter`` keeps it out of current. The manual doesn't say whether a circuit in an
amps jack stays closed when the function, the range or the control changes.

Any query may put the meter in remote (p. 81 says so of its two larger sisters), so each
call gives the panel back at its end, except in current or while a session holds the
meter. No query tells whether it's in remote. The model's catalog has no command for a
current setting, nor one that starts a measurement but ``READ?``, which is the driver's
own.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._no_current import (
    _VALUE,
    ConfigureArgs,
    ConfigureResult,
    Function,
    NoCurrentMeter,
    StatusResult,
    _number,
    _switch,
)
from beamfind.instruments.base import CallContext, Identity, IdentitySequence, tool
from beamfind.meter.types import (
    MeterConfiguration,
    MeterModelRow,
    ReadArgs,
    Reading,
    ReadResult,
    StatusArgs,
)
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

# untested: k34461a-no-current
NOT_GIVEN_BACK = (
    "Beamfind doesn't give the meter's panel back now, since that might start it measuring"
    " by itself. Press Local at the meter when the circuit can take it."
)


class Keysight34461A(NoCurrentMeter):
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
    # untested: k34461a-no-current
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
    not_given_back = NOT_GIVEN_BACK
    last_reading_step = 'read with mode "latest" gives the last reading'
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
            " gives the panel back, except in current, or press Local. Going back to"
            " local clears its stored readings."
        )
        return [note]

    # What its base asks for

    def _scaling(self, ctx: SequenceContext) -> dict[str, Any]:
        scaled = _switch(ctx.query("scaling"))
        if not scaled:
            return {"scaling": "off" if scaled is False else None}
        names = {"DB": "dB", "DBM": "dBm"}
        kind = names.get(ctx.query("scaling.function").strip())
        waits = kind != "dBm" and _switch(ctx.query("scaling.auto"))
        return {"scaling": kind, "scaling_waits": waits}

    def _null(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        if kind.null is None:
            return {"null": False}
        now: dict[str, Any] = {"null": _switch(ctx.query(f"{kind.null}.null"))}
        if now["null"]:
            now["null_value"] = _number(ctx.query(f"{kind.null}.null.value"))
            now["null_waits"] = _switch(ctx.query(f"{kind.null}.null.auto"))
        return now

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

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        """``latest`` is the meter's last measurement (p. 252), in current too."""
        if not latest:
            return super().read_sample(ctx, before, latest, index, wall)
        now = self._seen
        assert now is not None
        reply = ctx.query("data.last")
        read_at = wall()
        match = _VALUE.fullmatch(reply.strip())
        if match is None:
            ctx.poison(f"{reply!r} isn't one reading")
        reading = self._reading(
            now,
            match[1],
            unit=match[2],
            range_code=None,
            read_at=read_at,
            acquisition="latest",
            may_be_arbitrarily_old=True,
            sample_index=index,
        )
        return [reading], before

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, terminals, range, trigger, null and scaling, and
        show Beamfind's last reading. It works in a current function too and starts no
        measurement.
        Like every call, it may put the meter in remote and gives the panel back at its
        end. That can stop readings running at the panel and clears the stored ones. In
        current it doesn't give the panel back: the user presses Local.
        The meter can't say whether it's in remote or where the leads are. Check the
        wiring with the user. Null means unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "latest" gives the meter's last one, of unknown
        age, and works in current too. "settled" (DC volts and ohms only) looks for three
        readings within three steps of the meter's resolution on one range. "burst" takes
        count fresh readings, with statistics. Both use timeout_s within a 60-second call.
        In a current function, or if the function can't be read, only "latest" works.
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

    @tool(name="configure", title="Change meter settings", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Set the function, then the range, the speed and the trigger, and read each back.
        Check the wiring first. Resistance, continuity and diode tests pass up to about
        1 mA through the circuit, depending on the range.
        Before hazardous voltages, go through the input's limits in guide/meter.md with
        the user. No range is a permission.
        It never selects current, and refuses every change while the meter is in current:
        then the user chooses another function at the panel first.
        Each function keeps its own settings and null. 2-wire and 4-wire ohms share theirs.
        A change of function switches scaling off and clears the stored readings.
        Check sent, stopped and the settings read back."""
        return await self._submit(
            call, "configure", lambda ctx: self._configure(ctx, args)
        )
