"""Siglent's SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A multimeters. Nobody on the
project owns one.

Every command is from Siglent's SDM Series Programming Guide EN02A (PG), and for the last two
from the SDM4000A Remote Manual EN01A (RM). What holds at the panel is from the user manuals of
the SDM3055, EN03B (UM), of the SDM3045X, UM06034-E01A (UM45), and of the SDM4065A, EN01A (UM65).
What owners saw is from what they wrote about theirs.

Siglent took over the 34461A's commands, so ``TruevoltLike`` does most of it. No manual says
what a circuit in its one amps jack goes through as the function or the range changes. The
older guide's range command doesn't take 10 A (PG p. 71), and automatic ranges don't reach it
(UM p. 22), so 10 A is chosen at the panel alone. Three things are otherwise:

- **The older guide has no way back to local** and neither has a question for errors or for a
  Front/Rear switch. So an SDM3000's panel stays in remote until somebody presses Shift, and
  each setting is read back. In remote the meter measures only when it's asked, as owners saw.
- **The panel can show a second function beside the first (Dual),** and the guide has no
  word for it. The second one can be current while ``FUNC?`` says volts, and the two ranges
  may be one (UM p. 22). Beamfind can't see that, so its words warn of it.
- **A model with a scanner card measures the card's channels** while that's on. It's asked
  in each call, and gives only its status then. The guide has that question for those
  models alone (PG p. 125).

``READ?`` starts a measurement (PG p. 43, RM p. 22), though the page of its own has the text
of a command that reads old ones (PG p. 21, RM p. 7). ``unsure`` says so.

**An SDM4000A speaks as its older sisters do.** What differs is in its row: ranges, speeds, the
10 A range by command (RM p. 44) and a command that gives the panel back (RM p. 65).
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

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
from beamfind.instruments.base import CallContext, IdentitySequence, ToolError, tool
from beamfind.meter.readings import ConfigurationChanged
from beamfind.meter.types import MeterModelRow, ReadArgs, ReadResult, StatusArgs
from beamfind.sim.siglent_sdm import SimSiglentSDM
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext


@dataclass(frozen=True)
class SDMRow(MeterModelRow):
    """One without ``functions`` is a model that Beamfind only knows by name. ``steps`` has
    each speed and its last digit, as ``ScpiMultimeter.resolution``. ``card`` says whether
    it can have a scanner card, and ``newer`` whether it's an SDM4000A."""

    functions: Mapping[str, Function] = field(default_factory=dict)
    steps: Mapping[float, float | None] = field(default_factory=dict)
    card: bool = False
    newer: bool = False

    @property
    def supported(self) -> bool:
        return bool(self.functions)


def _functions(
    volts: tuple[float, ...], megohms: tuple[float, ...], farads: tuple[float, ...]
) -> dict[str, Function]:
    """With the model's ranges (PG pp. 70, 71, 80, 87, 88, 101 and 110). The two lowest for
    current are for DC alone."""
    low = volts[0] * 1000
    # untested: sdm-current
    dc = tuple(volts[0] / 10**n for n in (3, 2, 1, 0)) + (volts[0] * 10,)
    ohms = tuple(low * 10**n for n in range(4)) + tuple(m * 1e6 for m in megohms)
    ac = (*volts, 750.0)
    takes = {"VOLT": (*volts, 1000.0), "RES": ohms, "FRES": ohms}
    takes["VOLT:AC"] = ac
    found = {
        name: replace(kind, takes=takes.get(name, ()))
        for name, kind in FUNCTIONS.items()
        if name != "VOLT:RAT"
    }
    cap = Function("capacitance", "F", "capacitance", "capacitance", False, farads)
    return found | {"CAP": cap} | amps(dc, dc[2:])


_FARADS = (2e-9, 2e-8, 2e-7, 2e-6, 2e-5, 2e-4)
_SDM3045X = _functions((0.6, 6.0, 60.0, 600.0), (6, 60, 100), (*_FARADS, 0.01))
_SDM3055 = _functions((0.2, 2.0, 20.0, 200.0), (2, 10, 100), (*_FARADS, 0.01))
_SDM3065X = _functions(
    (0.2, 2.0, 20.0, 200.0), (1, 10, 100), (*_FARADS, 2e-3, 0.02, 0.1)
)
# These two differ from the SDM3055 and the SDM3065X in current alone (RM pp. 44, 52, 59, 63).
_AMPS = (2e-4, 2e-3, 0.02, 0.2, 2.0, 10.0)
_SDM4055A = _SDM3055 | amps(_AMPS, _AMPS[2:])
_SDM4065A = _SDM3065X | amps(_AMPS, _AMPS)
# The speeds are at PG p. 83. An SDM3045X shows 4 1/2 digits at 10 and 1 and 3 1/2 at 0.3
# (UM45 p. 11), and an SDM3055 5 1/2 at 10 and 4 1/2 at the others (UM p. 23). Siglent's
# manuals don't say it of the SDM3065X: they only have the noise.
# untested: sdm-settled
_STEPS_3045X = {0.3: 1 / 6000, 1.0: 1 / 60000, 10.0: 1 / 60000}
_STEPS_3055 = {0.3: 5e-5, 1.0: 5e-5, 10.0: 5e-6}
_STEPS_3065X = dict.fromkeys((0.005, 0.05, 0.5, 1.0, 10.0, 100.0))
# RM pp. 45, 50 and 60. An SDM4055A has 220,000 counts (its data sheet EN01A, p. 1), and
# nothing says that it keeps them at the faster speeds. Of the SDM4065A, RM p. 24 and UM65 p. 42
# have steps that don't agree.
_STEPS_4055A = {0.01: None, 1.0: None, 10.0: 5e-6}
_STEPS_4065A = dict.fromkeys((0.001, 0.01, 0.1, 1.0, 10.0, 100.0))


def _row(model: str, pid: str | None, *more: Any, seen: bool = False) -> SDMRow:
    return SDMRow(
        "Siglent Technologies",
        model,
        pid,
        seen,
        frozenset(),
        profile=model.lower().replace("-", ""),
        from_manual=True,
        not_by_usb=len(more) > 3,
        **dict(zip(("functions", "steps", "card", "newer"), more)),
    )


# The guide has no USB ID. Owners saw ee38 on an SDM3055, which some SDG generators have too,
# and 1208 on two SDM3065X-SC. Nobody named the SDM3045X's. ``other_ids`` are from owners'
# programs for an SDM3055. Nobody named an SDM4000A's, so those go by their network port, and
# what they call themselves is a guess from their sisters: no guide shows it.
# untested: sdm-usb-ids
# untested: sdm4000-name
ROWS = (
    _row("SDM3045X", None, _SDM3045X, _STEPS_3045X),
    _row("SDM3055", "ee38", _SDM3055, _STEPS_3055, seen=True),
    _row("SDM3055-SC", "ee38", _SDM3055, _STEPS_3055, True),
    _row("SDM3065X", "1208", _SDM3065X, _STEPS_3065X),
    _row("SDM3065X-SC", "1208", _SDM3065X, _STEPS_3065X, True, seen=True),
    _row("SDM4055A", None, _SDM4055A, _STEPS_4055A, False, True),
    _row("SDM4055A-SC", None, _SDM4055A, _STEPS_4055A, True, True),
    _row("SDM4065A", None, _SDM4065A, _STEPS_4065A, False, True),
    _row("SDM4065A-SC", None, _SDM4065A, _STEPS_4065A, True, True),
    _row("SDM3055X-E", None),
    _row("SDM3055A", None),
    _row("SDM4075A", None),
)


NOT_GIVEN_BACK = (
    "Beamfind doesn't give the meter's panel back now, since it couldn't read the meter's"
    " function. Have the user touch its screen and choose local."
)


class SDMMeasureArgs(MeasureArgs):
    range: Literal["auto"] | float | None = Field(
        default=None,
        description=(
            '"auto", which is all that frequency takes, or a range of this model. In volts:'
            " 0.2, 2, 20, 200 and 1000, or 750 at the top for AC volts. An SDM3045X has"
            " 0.6, 6, 60 and 600 below that. In ohms: 200 to 1e8, or from 600 on an"
            " SDM3045X. In amps, DC: 2e-4, 0.002, 0.02, 0.2 or 2, or 6e-4, 0.006, 0.06,"
            " 0.6 or 6 on an SDM3045X. An SDM4055A or SDM4065A also has 10. Of the two"
            " lowest, only an SDM4065A has any for AC"
        ),
    )
    nplc: float | None = Field(
        default=None,
        description=(
            "Power line cycles for DC volts, DC current and ohms: 0.3, 1 or 10. On an"
            " SDM3065X 0.005, 0.05, 0.5, 1, 10 or 100. On an SDM4055A 0.01, 1 or 10, and on"
            " an SDM4065A 0.001, 0.01, 0.1, 1, 10 or 100"
        ),
    )


class SiglentSDM(TruevoltLike):
    model = "siglent_sdm"
    # untested: sdm-network
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = ROWS
    vid = "f4ec"
    # untested: sdm-usb-ids
    other_ids = ("f4ec:1201", "f4ec:1206")
    unlisted_ids = (
        "It may be one of Siglent's SDM meters. Beamfind knows the USB IDs of only some"
        " SDM3055 and SDM3065X. An SDM3045X, SDM3055, SDM3065X, SDM4055A or SDM4065A with"
        " another one works by its own network port. bench_scan's support_request has this"
        " one: please send it."
    )
    catalog_file = "siglent_sdm.json"
    family_label = "Siglent SDM"
    checked_text = None
    untested_sentence = (
        "Check the first readings against another meter, and keep Dual off."
    )
    # untested: sdm-read-is-new
    # untested: sdm-second-display
    unsure = (
        "whether each reading is a new measurement on every firmware, and what the meter does"
        " while its second display shows current"
    )
    bench_sheet = "meter-sdm"
    absent_next_step = (
        "check that the meter is switched on and its cable is in. The next call opens the"
        " link again. An old measurement may still be running. If the panel doesn't react,"
        " press Shift, or on an SDM4000A touch its screen and choose local"
    )
    local_key = "Shift (on an SDM4000A any)"  # UM65 p. 106
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an SDM, since nobody has seen what"
        " one does there"
    )
    wiring_keys = frozenset({"volts", "current", "vm_comp"})
    current_jacks = frozenset({"10A", "none"})

    # What differs from the base.
    rear = False
    # untested: sdm-no-error-list
    error_list = False
    gates = (0.001, 0.01, 0.1, 1)  # PG p. 82
    # untested: sdm-panel-stays
    gives_back = False
    not_given_back = (
        "The meter's panel stays in remote: it measures only when asked, and its display"
        " stands still, until its Shift key is pressed."
    )
    continuity_open = "2 kohm"  # PG p. 45
    # PG p. 47 has 2 V. UM45 p. 33 has a threshold that can be changed at the panel.
    diode_open = (
        "2 V across the diode test, or its threshold if that was changed at the panel, as"
        " with many LEDs"
    )
    pulse = "voltage"  # no manual of an SDM3000 says how high
    jack_conducts = "may still conduct to LO, whatever the meter shows"  # UM p. 4

    _card = False  # whether the model can have a scanner card
    _scan = "0"  # what an -SC last said of its card. Anything but off counts as on.

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimSiglentSDM:
        return SimSiglentSDM(clock=clock, serial=unit.instrument_serial)

    # Who it is

    def row_problem(self, row: MeterModelRow) -> str | None:
        if not row.supported:
            return f"Beamfind doesn't support the {row.idn_model} yet"
        return None

    def on_connect(self, ctx: SequenceContext) -> None:
        super().on_connect(ctx)
        assert ctx.unit.identity is not None
        row = ctx.unit.identity.row
        assert isinstance(row, SDMRow)
        self.functions, self.resolution = row.functions, row.steps
        self._card, self.gives_back = row.card, row.newer
        own = SiglentSDM.not_given_back, SiglentSDM.pulse
        newer = NOT_GIVEN_BACK, "5 V"  # UM65 p. 21
        self.not_given_back, self.pulse = newer if row.newer else own

    # What its base asks for

    def _amps(self, ctx: SequenceContext, kind: Function) -> dict[str, Any]:
        return {"amps_terminals": "10A"}  # the only ones

    # untested: sdm-60-hz
    def _reads_as(self, reply: str, sent: str | float) -> bool:
        """At 60 Hz the panel has other names for three speeds (PG p. 84, and p. 3 of the
        SDM3065X's service manual SM06036-E02F)."""
        other = {0.005: 0.006, 0.05: 0.06, 0.5: 0.6}.get(sent)
        same = other is not None and _number(reply) == other
        return same or super()._reads_as(reply, sent)

    # The scanner card

    # untested: sdm-scan-card
    def _ask_card(self, ctx: SequenceContext) -> None:
        if self._card:
            self._scan = ctx.query("scan").strip()

    def _settings(self, ctx: SequenceContext) -> Settings:
        self._ask_card(ctx)
        return super()._settings(ctx)

    def _scans(self) -> str | None:
        """What to say if the card is on, or may be."""
        if self._scan in ("0", "OFF"):
            return None
        return (
            "The meter's scanner card is on, or may be (ROUT:SCAN? gave"
            f" {self._scan!r}), so what it measures can be one of the card's channels."
            " Beamfind gives only its status while that's so."
        )

    def _not_while_scanning(self, ctx: SequenceContext) -> None:
        """Asked now, since somebody may have switched it on since the call began."""
        self._ask_card(ctx)
        if said := self._scans():
            raise ToolError(
                said,
                unit=self.unit.name,
                next_step=(
                    "have the user press Shift, or touch an SDM4000A's screen, and switch the"
                    " card's function off at the meter, then call this again"
                ),
            )

    def _guard(self, ctx: SequenceContext, *, begun: bool) -> str:
        """The function is asked last, right before what goes out."""
        self._not_while_scanning(ctx)
        return super()._guard(ctx, begun=begun)

    def _unchanged(self, ctx: SequenceContext, before: Settings) -> Settings:
        now = super()._unchanged(ctx, before)
        if said := self._scans():
            raise ConfigurationChanged(said)
        return now

    def _state_notes(self, now: Settings) -> list[str]:
        said = self._scans()
        return [*([said] if said else []), *super()._state_notes(now)]

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> ReadResult:
        self._not_while_scanning(ctx)
        now = self._seen
        assert now is not None
        if args.mode == "settled" and now.nplc and not self.resolution.get(now.nplc):
            model = ctx.unit.identity.row.idn_model if ctx.unit.identity else "SDM"
            raise ToolError(
                "Beamfind can't judge when this reading has settled: Siglent's manuals"
                f" don't say how fine an {model}'s readings are at this speed. It started"
                " no measurement.",
                unit=self.unit.name,
                next_step="take a burst and compare its readings",
            )
        return super()._read(ctx, args, wall)

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> StatusResult:
        """Read the meter's function, range, trigger, null and scaling, and show Beamfind's
        last reading. It starts no measurement.
        Like every call, it puts the meter in remote, where it measures only when asked and
        the display stands still. Only the Shift key at its panel gives the panel back. An
        SDM4055A or SDM4065A gets it back by itself after a call.
        Beamfind can't see the meter's second display (Dual).
        The meter can't say where the leads are. Check the wiring with the user. Null means
        unknown or not applicable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadResult:
        """Take one or more readings in the function that the meter is in.
        "fresh" starts a measurement. "latest" gives the meter's last one, of unknown age.
        "settled" (DC volts, DC current and ohms only, not on an SDM3065X or SDM4065A, and
        on an SDM4055A only at 10 power line cycles) looks for
        three readings within three steps of the meter's resolution on one range. "burst"
        takes count fresh readings, with statistics. Both use timeout_s within a 60-second
        call.
        If the function can't be read, only "latest" works. While a scanner card is on,
        nothing does.
        A fresh reading is refused if the meter waits for a trigger or has a null that
        waits for its first reading.
        Beamfind can't see the meter's second display (Dual). If it shows current, a
        setting can open the circuit in the amps jack: have the user switch Dual off
        first.
        Resistance, continuity and diode tests pass current through the circuit, 1 mA in
        the last two, with up to 8 V on open leads.
        A reading isn't given if the settings changed while it was taken.
        Each measurement gives a pulse at the rear VM Comp connector, as the panel's own
        ones do.
        An SDM3000 then stays in remote until the user presses its Shift key.
        Check validity, partial, reason and notes before using a value."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    # The input's limits are at UM pp. 4, 5 and 36, and UM65 p. 8. An SDM3055 may measure mains
    # of 600 V, and the others of 300 V (UM45 p. IV), so that's what it says for all of them.
    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: SDMMeasureArgs) -> MeasureResult:
        """Set what you give of function, range, speed and trigger, read each back, and then
        take count new readings. The settings stay. With count 0 it only sets. If a setting
        didn't take, the call stops, says why and gives no reading.
        Check the wiring first. Resistance, continuity and diode tests pass current through
        the circuit, 1 mA in the last two, with up to 8 V on open leads.
        Before hazardous voltages, go through the meter's input limits with the user: at
        most 1000 V DC or 750 V AC from HI to LO, 500 V peak from LO to earth on an SDM3000
        and 400 V on an SDM4000A, 200 V peak between the sense inputs, and on the mains 300 V
        AC, only at an outlet. No range is a permission.
        Beamfind can't see the meter's second display (Dual). If it shows current, a
        setting can open the circuit in the amps jack: have the user switch Dual off
        first.
        Current goes through the amps jack (I), in series, at most 10 A: up to 2 A, or 6 A on
        an SDM3045X. More needs the 10 A range, which on an SDM3000 only the panel has. A
        lead left there may short what it touches in every function. A change into, within or
        out of current
        can open that circuit. If something is connected there, ask the user first.
        It refuses every change while a scanner card is on.
        Each function keeps its own range and speed. A change of function switches dB and
        dBm off, and any change clears the stored readings.
        Check stopped, validity, partial, reason and notes before using a value."""
        return await self._submit(
            call,
            "measure",
            lambda ctx: self._set_and_read(ctx, args, call.app.wall),
        )
