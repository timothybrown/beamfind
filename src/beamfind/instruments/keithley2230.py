"""The Keithley 2220/2230 supplies (Design 6, 9.3; plan Task 15).

This driver stands between Claude and a live supply, so it fails closed: what it
can't read is unknown, never guessed, and nothing it can't verify counts as off.

- **Models and channels** (the 2220/2230 design, §6 to §8). ``KEITHLEY_ROWS`` lists
  the family's eight models, each with its channel ``Layout``: CH1 to CH3 on a 2230,
  CH1 and CH2 on a 2220. A unit's layout comes from its bench file's limits, fixed
  when the driver is built (``self.layout``), and ``*IDN?`` must name a model of that
  layout (``row_problem``), else nothing is written. Every loop over the channels,
  every channel check and every rating reads the layout. A channel the layout lacks
  (CH3, or ISUMmary3, on a 2220) is refused before anything is queued, by the typed
  tools and by ``check_parsed`` for direct commands, and again at the wire
  (``check_wire``), whatever sends it; ``output_off`` skips it with a note, and
  refuses only a list naming no channel the model has.
- **Write framing** (Global Constraints, 2220/2230 protections). Every sequence that
  touches settings runs inside ``write_sequence``: ``begin_write`` enters remote,
  proves that settings take effect, records the panel's channel selection, drains the
  error queue and checks the combine mode; ``end_write`` restores the selection and
  returns to local, on every path, unless a session holds the unit.
  - **Remote while held** (Design 5.2; the user's, 2026-12-11; Task 31). A session's
    write leaves the supply in remote while a session holds it (a lease or a claim),
    and so does any sequence on a unit already in remote under a hold; the worker
    hands it back (``hand_back``) when the last hold ends. Before anything else goes
    to a unit left in remote, the takeover check (``_still_remote``) proves it is
    still in remote; if the user took the panel back (Menu, or the power switch),
    the takeover is reported, writes are refused until bench_reclaim, and turning
    off and reads still enter remote and return to local: a turn-off whose own
    framing meets the Menu key, after its takeover check passed, enters remote once
    more and finishes (backlog 4). ``on_connect`` there
    only reads, in local mode, and sets nothing: no SYSTEM:REMOTE, no cap (final
    review F13, backlog 3).
  - **Proving remote** (rulings R33 and R67). Bench 2026-12-11 16:17Z showed
    that local queries have a limited reply set and local ``*CLS`` queues -200
    without clearing the queue. So ``SYSTem:REMote`` is followed by a
    setting whose refusal shows in the error queue: ``*CLS``, after the queue has
    been drained. In local mode it is refused with -200 and changes nothing; in
    remote mode it clears the (already drained) queue, so ``SYSTEM:ERROR?`` reads 0.
    The selection is then proven by moving it to the layout's ``toggle_via`` and
    back (from that channel itself, CH1), since in local mode a selection is
    ignored: CH3 on a 2230, never part of a combined output (ruling R36(b)), and CH2
    on a 2220. In series or parallel a 2220 is assumed to ignore a CH2 selection
    with no error, leaving only CH1 to select, as the bench's 2230 does; that hasn't
    been checked on a 2220. So there the move is skipped with a note.
  - Reads that need remote (``status``, the start-up snapshot, recovery; owner
    question O1) use the same framing with ``turning_off=True``: they write nothing
    but the selection, which they restore, so a combined mode doesn't stop them;
    they report it. A snapshot taken inside an open write sequence (Task 20's direct
    commands) reads within that sequence's framing and puts the selection back.
- **Verified selection:** ``INSTRUMENT:SELECT CHn``, then ``INSTRUMENT:SELECT?``
  must read ``CHn``, else ToolError before anything is read or written on it.
- **Turning off is never blocked by a condition that doesn't threaten safety**
  (ruling R36). ``on_connect`` fails only on a transport fault: a combined mode, an
  unknown state or a cap it can't read or install is skipped with a notice. Once
  remote is proven, a turn-off goes on past a selection it can't prove. The
  master's ``OUTPUT OFF`` needs none. A channel whose selection fails is unknown
  unless the master reads off. The other channels are still turned off and checked.
  Every refusal that blocks a write says that bench_safe still turns the outputs
  off.
- **Off is what the switches read** (``off_verdict``). The voltage on an output's
  terminals isn't part of it: a capacitor may still be discharging, or something
  else in the circuit may drive it. It is measured where the outputs are checked,
  and each result says what is left on an output that's off (``_voltage_lines``).
  Only a change of the combine mode needs it low (``_check_combine``).
- **Notices:** the records of changes ("CH1 cap 30.1 V (off) → 12.0 V (on)") stand
  for the life of the service; a notice about a condition is withdrawn when a later
  reading shows the condition cleared. No standing notice speaks of power-on output
  (ruling R45). The supply powers up with its outputs off only while its Output
  Recall setting is off, and nothing remote reads that setting (bench 2026-12-13;
  OUTPut:PON, its remote form, wedges 1.15-1.03), so ``OUTPUT_RECALL_NOTE`` goes in
  the first result delivered on each connection, on every model
  (``connection_notes``): once, never as a standing notice.
- **Readings** are parsed strictly: state readings are ``0`` or ``1``; numbers go
  through ``float()`` (NR3 occurs: ``8.01086e-05``) and must be finite. Anything
  else is None (unknown). ``live_verdict`` and ``off_verdict`` say when a channel is
  on, off or unknown.
- **The snapshot** (``UnitState.snapshot``), which ``busy_reasons``, ``bench_status``
  and the idle check read: every sequence that reads channel state stores a whole
  new one once ``begin_write`` has passed, however it ends, with None (unknown) for
  every field it didn't read. Before a write that could energize a channel, that
  channel is stored as unknown, so a sequence that dies between the write and its
  readback never leaves it claiming off. After ambiguous I/O, recovery stores every
  channel unknown unless it reads them again. Its shape::

      {"observed_at": <wall time>, "master": bool | None, "combine": str | None,
       "posetup": str | None, "selected": "CHn" | None,
       "voltage_lines": {"CHn": <what is left on an output that's off>, ...},
       "channels": {"CH1": {"volts_set", "amps_set", "enabled", "channel_output",
                            "live" ("on" | "off" | "unknown"), "volts", "amps",
                            "measured" (whether its voltage was asked for),
                            "vlimit", "vlimit_on", "timer_on", "timer_s"}, ...}}

- **Energizing** (Task 16): ``output_on`` and ``set_live`` (ENERGIZE) and
  ``setup_save`` (DESTRUCTIVE) send their energizing write only after
  ``ctx.commit``, under the worker's lock, with everything it depends on read in the
  same sequence just before: what the user approved (``expect``) must be what the
  supply holds, to within half a QUANTUM, or the call is refused with the values that
  hold now. The commit's values are, per field, the larger of what the call states
  and what the supply holds.
  - ``output_on`` works only from the master off, and the channels that go live (each
    enabled one, as the master turns them all on) must be exactly those named.
    It changes no enable: that is ``configure``'s. Before its commit it writes only
    what can't energize: caps that only tighten, read back, and the whole transition is
    read again before the commit. After the commit, each channel's output timer, with the
    master read off just before and the timer read back; then OUTPUT ON, and each channel
    is judged as turning off judges it.
  - **The output timers go back** once every output is off (``put_changes_back``). What a
    run found there is in its intents (``changes``), and only a timer that still is what
    Beamfind set last goes back: state and delay, or only off if it was off.
  - ``set_live`` sets the channel's output timer, reads it back armed, and only
    then writes the setpoints, a lowered one first, all after its commit. The supply
    counts a live channel's timer from when the channel went live, and a delay
    write moves the deadline, never the start (bench 2026-12-12, timer-rearm), so
    the delay is the time live so far plus timer_s, counted from the latest moment
    the count had surely started (``LiveSince``; the owner's decision of
    2026-12-12): never due later than timer_s after the commit. Ruling R76 (D1(b))
    disabled it until that bench result; ``SET_LIVE_ENABLED`` still turns it off,
    refusing every call before any I/O.
  - **What the driver knows of a live channel's count** (``LiveSince``): the reply
    that confirmed the master on, for a channel output_on turned on with its timer
    armed; else the first reading that saw it live, with its timer state then. It
    is forgotten when a reading shows the channel off or unknown, when it is turned
    off, and whenever the supply wasn't proven in remote since (a framing that began
    without a passing takeover check, SYSTEM:LOCAL, a sign of local mode,
    recovery): in local mode the panel can turn a channel off and on again unseen,
    restarting its count.
  - A write sequence's ``*CLS`` clears the status event registers (ruling R35); the
    tools' descriptions say so.
- **Never sent:** any ``OUTPUT:PON`` form (ruling R26: it wedges this firmware), a
  ``SYSTem:POSetup`` setting (read and reported only), ``CHANNEL:OUTPUT ON``,
  ``*RCL`` (owner question O3), and a USBTMC clear unless every output was read off
  in the same sequence, emergency_off is turning them off (Global Constraints), or
  recovery holds an identity accepted on this connection, of any model and
  firmware the table accepts, and independent mode read in the failing remote
  framing, proven read in remote (R67/R69/R71/R72). The bench showed such a clear
  leaving live outputs unchanged on a 2230-30-1 on 1.15-1.03 (2026-12-11 16:45Z
  and 16:46Z); on any other model or firmware it is unchecked, and recovery says
  so, reporting what it reads after the clear.
"""

import copy
import json
import logging
import math
import re
import time
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from beamfind.approval_text import checked_text_problem
from beamfind.arming import NO_TIMER, NO_TIMER_UNDER_GRANT
from beamfind.catalog.model import ArgType, Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ChannelLimit, ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._supply_limits import ChannelName, SupplyLimitsTools, _CapWork
from beamfind.instruments.base import (
    CallContext,
    Identity,
    IdentitySequence,
    ModelRow,
    OutputState,
    SafeReport,
    Shown,
    ToolError,
    ToolInput,
    ToolResult,
    TurnOffArgs,
    status_identity,
    tool,
)
from beamfind.journal import Journal
from beamfind.limits import (
    NONE,
    ChannelPolicy,
    LimitsError,
)
from beamfind.output import readings as output_readings
from beamfind.output.put_back import Change, PutBack
from beamfind.output.readings import MAY_BE_THEIRS
from beamfind.sim.keithley2230 import Sim2230
from beamfind.supply.combine import (
    PARALLEL_I1I2,
    SERIES_V1V2,
    Combination,
    combination_for,
    combination_named,
    members_of,
    output_for,
    refusal,
    usable_outputs,
)
from beamfind.supply.high_voltage import (
    above_line,
    crosses,
    high_voltage_refusal,
    high_voltage_text,
)
from beamfind.supply.limits import QUANTITIES as _QUANTITIES
from beamfind.supply.limits import SUPPLY_LIMITS as _SHARED_LIMITS
from beamfind.supply.limits import above_rating, resolved, unlimited
from beamfind.supply.main_switch import MainSwitchSupply
from beamfind.supply.types import DEFAULT_TIMER_S, shown_output, shown_set
from beamfind.supply.voltage import (
    OFF_VOLTS,
    about_the_setting,
    at_limit_line,
    voltage_left,
    voltage_unread,
)
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded, DeviceGone
from beamfind.transports.open import Usbtmc
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.words import described, listed
from beamfind.workers import (
    HAND_BACK,
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    UNTESTED,
    Health,
    Refused,
    Route,
    SequenceContext,
    TurnOffFirst,
    UnitState,
)

if TYPE_CHECKING:
    from beamfind.app import App

log = logging.getLogger(__name__)

PAIRED_MODES = frozenset({"SERIES", "PARALLEL"})
# Every mode INSTRUMENT:COMBINE? reads as, once normalized (``_combine_mode``).
KNOWN_MODES = frozenset({"NONE", "TRACK", *PAIRED_MODES})
# The channels series and parallel join into one, carried by CH1.
COMBINED_CHANNELS = frozenset({"CH1", "CH2"})


@dataclass(frozen=True)
class Layout:
    """A supply's channels (design §7): their names, each one's rating as (volts,
    amps), in the same order, and the two channels the write framing leans on.

    ``toggle_via`` is where begin_write moves the selection to prove it, and back
    (from that channel itself, CH1). ``takeover_via`` is what the takeover check
    selects when there is no held selection: a channel that stays selectable in
    every mode, so a combined mode can't hide the -200 that a selection gets in
    local mode. ``model_prefix`` groups the models that share this layout, for
    refusals about a channel it lacks ("the 2220 has only CH1 and CH2")."""

    name: str
    channels: tuple[str, ...]
    ratings: tuple[tuple[float, float], ...]
    toggle_via: str
    takeover_via: str
    model_prefix: str
    combinations: tuple[Combination, ...] = ()

    @property
    def combined_outputs(self) -> tuple[str, ...]:
        return tuple(c.output for c in self.combinations)

    def rating(self, channel: str) -> tuple[float, float]:
        """``channel``'s rating, (volts, amps). The bench file's limits must be
        within it."""
        if combination := combination_named(self, channel):
            return combination.rating
        return self.ratings[self.channels.index(channel)]


# The 2230 models: two 30 V / 1.5 A channels and one 6 V / 5 A channel. CH3 is never
# part of a combined output (ruling R36(b)), so it serves both purposes.
LAYOUT_2230 = Layout(
    "three-channel",
    ("CH1", "CH2", "CH3"),
    ((30.0, 1.5), (30.0, 1.5), (6.0, 5.0)),
    toggle_via="CH3",
    takeover_via="CH3",
    model_prefix="2230",
    combinations=(SERIES_V1V2, PARALLEL_I1I2),
)
# The 2220 models: two 30 V / 1.5 A channels. In series or parallel a selection of
# CH2 is ignored with no error (as on the bench's 2230; assumed for the 2220), so the
# takeover check falls back to CH1, which stays selectable, and begin_write skips its
# move through CH2 there.
LAYOUT_2220 = Layout(
    "two-channel",
    ("CH1", "CH2"),
    ((30.0, 1.5), (30.0, 1.5)),
    toggle_via="CH2",
    takeover_via="CH1",
    model_prefix="2220",
    combinations=(SERIES_V1V2, PARALLEL_I1I2),
)
LAYOUTS = (LAYOUT_2230, LAYOUT_2220)
COMBINED_OUTPUTS = frozenset(
    name for layout in LAYOUTS for name in layout.combined_outputs
)

# A channel's limits (§7.3) are every supply's, but a combined output has no cap. The
# family has no current cap: the field is declared, so the model's own refusal names it,
# but no unit's ``limits_model`` takes it.
SUPPLY_LIMITS = replace(_SHARED_LIMITS, uncapped=COMBINED_OUTPUTS)


def _supply_policy_problem(
    layout: Layout, channel: str, policy: ChannelPolicy
) -> str | None:
    """Why ``policy`` can't be ``channel``'s on ``layout``: a channel the layout
    lacks, or a limit above the channel's rating (Review Focus 5). Named as
    ``<channel>.<field>``, as the limits model names its own refusals."""
    if channel in layout.combined_outputs:
        for cap in ("supply_volts_cap", "supply_amps_cap"):
            if cap in policy:
                return f"{channel}.{cap}: this output has no such cap"
    elif channel not in layout.channels:
        return (
            f"{channel}: a {layout.name} supply has no {channel}: use"
            f" {listed(layout.channels)}"
        )
    return above_rating(channel, policy, layout.rating(channel))


# The refusal of limits that give no layout: the bench file names the layout.
NO_LAYOUT = (
    "a Keithley 2220/2230's limits must name exactly CH1 and CH2 (a 2220) or CH1,"
    " CH2 and CH3 (a 2230), plus V1+V2 and I1+I2"
)


def layout_for(names: Iterable[str]) -> Layout | None:
    """Match physical channels, leaving the required combined rows to validation."""
    wanted = set(names) - COMBINED_OUTPUTS
    for layout in LAYOUTS:
        if set(layout.channels) == wanted:
            return layout
    return None


def _unit_layout(unit: UnitConfig) -> Layout:
    """The layout the unit's limits give, else ConfigError naming both, and the
    channels left out where the limits name part of a layout's: a channel left out
    is never taken as having no limit."""
    layout = layout_for(unit.limits)
    if layout is None:
        named = ", ".join(sorted(unit.limits)) or "none"
        text = f"units.{unit.name}.limits: {NO_LAYOUT}; they name {named}"
        channels = unit.limits.keys() - COMBINED_OUTPUTS
        within = [one for one in LAYOUTS if channels < set(one.channels)]
        if within:
            fewest = min(within, key=lambda one: len(one.channels))
            missing = [ch for ch in fewest.channels if ch not in unit.limits]
            text += f", leaving out {listed(missing)}"
        raise ConfigError(text)
    missing = [name for name in layout.combined_outputs if name not in unit.limits]
    if missing:
        lines = "\n".join(f'"{name}" = {{ volts = 0, amps = 0 }}' for name in missing)
        raise ConfigError(
            f"units.{unit.name}.limits: add the missing combined outputs:\n{lines}"
        )
    return layout


@dataclass(frozen=True)
class SupplyRow(ModelRow):
    """A row of the Keithley table: the model's ``layout`` beside ``ModelRow``'s
    fields."""

    layout: Layout

    def channel_names(self) -> tuple[str, ...]:
        return self.layout.channels


# The family's models (the programmer manual, p. iii; the user manual, pp. 3-4).
# Names seen on a real unit: the bench's 2230-30-1, and a 2230G-30-1 (on firmware
# 1.16-1.04); the others follow their pattern. The 2220's product ID isn't confirmed
# on a unit. G models are served over USB like the others.
_MAKER = "Keithley instruments"
_NONE: frozenset[str] = frozenset()
# untested: keithley-2220-usb-id
KEITHLEY_ROWS: tuple[SupplyRow, ...] = (
    SupplyRow(_MAKER, "2230-30-1", "2230", True, frozenset({"1.15-1.03"}), LAYOUT_2230),
    SupplyRow(_MAKER, "2230G-30-1", "2230", True, _NONE, LAYOUT_2230),
    SupplyRow(_MAKER, "2230J-30-1", "2230", False, _NONE, LAYOUT_2230),
    SupplyRow(_MAKER, "2230GJ-30-1", "2230", False, _NONE, LAYOUT_2230),
    SupplyRow(_MAKER, "2220-30-1", "2220", False, _NONE, LAYOUT_2220),
    SupplyRow(_MAKER, "2220G-30-1", "2220", False, _NONE, LAYOUT_2220),
    SupplyRow(_MAKER, "2220J-30-1", "2220", False, _NONE, LAYOUT_2220),
    SupplyRow(_MAKER, "2220GJ-30-1", "2220", False, _NONE, LAYOUT_2220),
)
# The published setting resolution, 1 mV and 1 mA: what the 2230 holds.
QUANTUM = 0.001
# Builder's numbers (Global Constraints), checked in Task 29: the wait before the
# readback that verifies turning off. OFF_VOLTS (``beamfind.supply.voltage``) also
# keeps a combine mode from being changed.
SETTLE_S = 0.5
# Builder's number: each tool's sequence deadline. MEASURE takes about 0.66 s a query
# (bench), and turning off reads six of them; a read that gets no reply fails on its
# own contract's deadline long before this.
SEQUENCE_S = 30.0
# The 2230's error queue holds 32 entries (programmer manual p. 3-9).
ERROR_QUEUE_MAX = 32
# OUTPut:TIMer:DELay's resolution: it takes 0.01 to 60000 s (programmer manual p.
# 2-31). A timer reads back armed when its delay is timer_s, or under it by less
# than half of this.
TIMER_QUANTUM = 0.01
# The 2230's longest output timer (OUTPut:TIMer:DELay, programmer manual p. 2-31):
# set_live's delay, the time a channel has been live plus timer_s, can't be longer.
TIMER_MAX_S = 60000
ONCE_OFF = "once every output reads off"

# Once per connection, in its first delivered result, on every model (the 2220/2230
# design, §10): Output Recall (user manual p. 20) can bring outputs back on at
# power-up, including those turned off a second or two before the power loss, since
# the unit saves its state late (bench 2026-12-13); nothing remote reads it.
OUTPUT_RECALL_NOTE = (
    "If Output Recall is on (Menu > User Settings), outputs that were on when the"
    " supply lost power, or were turned off a second or two before, come back on"
    " when it powers up; Beamfind can't read that setting."
)

QUARANTINE_NOTICE = (
    "{supply} stopped answering (since {since}, during {call}) while an output"
    " was on or unknown. An automatic clear needs this supply identified on this"
    " connection and independent mode read in the failing sequence. bench_safe"
    " can clear it and turn the outputs off"
)
NO_SELECTION = "{supply} didn't take the channel selection"
# Every refusal that blocks a write says so (ruling R36).
STILL_OFF = "bench_safe still turns the outputs off"
# What still turns a channel off when its own selection fails (ruling R36(d)). Here
# and below, {unit} is the supply's name in the bench file, which its tools start with.
MASTER_OFF = "{unit}_output_off() with no channels, or bench_safe, turns the master off"
# What a refusal before output_on's commit, with the master last read off, says.
NOT_SENT = "OUTPUT ON wasn't sent, and the master read off when this call last read it"
# Ruling R78: the slack the preview leaves, under an arming grant, between its
# proposed timer and the grant's seconds left, for the calls in between.
GRANT_SLACK_S = 60
# Ruling R76 (D1(b)) refused supply_set_live before any I/O until the bench's
# timer-rearm run settled how rewriting a live channel's timer counts; the bench
# follow-up (2026-12-12) enabled it again. False refuses it, as before.
SET_LIVE_ENABLED = True
SET_LIVE_DISABLED = (
    "{unit}_set_live is disabled for now, so nothing was sent: whether rewriting a"
    " live channel's output timer restarts its count is untested (the bench's"
    " timer-rearm run settles it), so it couldn't vouch for the dead-man timer it"
    " would report"
)
SET_LIVE_INSTEAD = (
    "to change a live channel's setpoints, turn every output off with"
    " {unit}_output_off and no channel list (turning off only that channel leaves"
    " the master on, and {unit}_output_on works only with the master off), set the"
    " new setpoints with {unit}_configure, then turn the channels on again with"
    " {unit}_output_on and a timer_s, which starts a fresh dead-man timer"
    " ({unit}_preview_output_on gives its arguments); until set_live returns, no"
    " channel can stay live while a live channel's setpoints change"
)
# Where configure's refusal of a live channel's setpoints points (ruling R78
# routed around set_live while it was disabled).
LIVE_ROUTE = "its setpoints change only through {unit}_set_live, which asks the user"


@dataclass(frozen=True)
class LiveSince:
    """What the driver knows of when a live channel's output timer started counting,
    on the worker's clock (``ctx.clock``). The 2230 counts it from when the channel
    went live (bench 2026-12-12, timer-rearm), so set_live's delay is the time since
    ``at`` plus timer_s.

    ``confirmed``: output_on turned the channel on with its timer armed, and ``at`` is
    the reply that confirmed the master on, so the count started no later. Otherwise
    ``at`` is the first reading that saw the channel live since the 2230 was last
    proven in remote, and ``timer_on`` what OUTPUT:TIMER? read then: if it read on,
    the count had started by then, whether it runs from the live edge or from a
    TIMER ON (the bench's untested case); if not, it may start at set_live's own
    TIMER ON. ``source`` says what showed it, as the notes do: "when …"."""

    at: float
    confirmed: bool
    timer_on: bool | None
    source: str = "when this service first saw it live"
    # Only for a delayed confirmation. The command bounds how early the
    # count could have started, but never adds credit to the delay.
    command_at: float | None = None


TURNED_ON = "when this service turned it on"
SAW_TIMED = "when this service first saw it live, its timer on"
SAW_LIVE = "when this service first saw it live"
SAW_OFF = "when this service saw its timer off"
ARMED_IT = "when set_live last armed its timer, read back on"
NONE_SET = 'when set_live turned its timer off (timer_s "none")'


@dataclass(frozen=True)
class LiveTimer:
    """set_live's timer: the ``delay`` to write, and how it was reckoned (``basis``):
    "confirmed" or "sighting", counted from ``since``, ``elapsed`` s before the
    commit; "timer_s", a second under timer_s, with ``since`` the sighting whose
    timer wasn't read on (None: none); or "none", no timer at all (``delay`` None:
    turned off, timer_s "none")."""

    delay: float | None
    basis: Literal["confirmed", "sighting", "timer_s", "none"]
    since: LiveSince | None
    elapsed: float | None
    # The earliest sighting of the channel live this stretch (or a hint from before
    # the 2230 was last in local mode, ``local``), when earlier than ``since``: the
    # bench's model counts from it (option B's check; the note's likely deadline).
    earliest: LiveSince | None = None
    local: bool = False


# Tool inputs and outputs


Setting = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


class StatusArgs(ToolInput):
    pass


_OUTPUT_NAMES = (
    "While combined, name the combined output (V1+V2 in series or I1+I2 in"
    " parallel). CH1 means that output and CH2 accepts only a turn-off."
)


class Setpoints(ToolInput):
    """What to change on one channel: at least one field."""

    volts: Setting | None = Field(
        None, description="Voltage setpoint in volts, at the supply's 1 mV resolution"
    )
    amps: Setting | None = Field(
        None, description="Current limit in amps, at the supply's 1 mA resolution"
    )
    enabled: StrictBool | None = Field(
        None,
        description=(
            "Set true only while the master output is off. Set false only"
            " for an independent channel. Use output_off to stop a pair."
        ),
    )

    @model_validator(mode="after")
    def _something_to_change(self) -> Setpoints:
        if self.volts is None and self.amps is None and self.enabled is None:
            raise ValueError("give at least one of volts, amps and enabled")
        return self


class ConfigureArgs(ToolInput):
    channels: dict[ChannelName, Setpoints] = Field(
        default_factory=dict,
        description=f"Outputs to change after any mode change. {_OUTPUT_NAMES}",
    )
    combine: Literal["series", "parallel", "off"] | None = None

    @model_validator(mode="after")
    def _some_change(self) -> ConfigureArgs:
        if not self.channels and self.combine is None:
            raise ValueError("name at least one channel or give combine")
        return self


class OutputOffArgs(TurnOffArgs):
    channels: list[str] | None = Field(
        None,
        description=(
            "Outputs to stop. Omit to turn every output off. A combined name"
            " always reaches both members. While paired, naming either member"
            f" or the pair turns the whole supply off. {_OUTPUT_NAMES}"
        ),
    )


class ChannelSettings(BaseModel):
    """A channel's settings as read back; None where a reading was missing or didn't
    parse."""

    volts_set: float | None
    amps_set: float | None
    enabled: bool | None
    live: OutputState
    vlimit: float | None
    vlimit_on: bool | None
    timer_on: bool | None
    timer_s: float | None


class ChannelStatus(BaseModel):
    """A channel as read now; None where a reading was missing or didn't parse."""

    volts_set: float | None
    amps_set: float | None
    enabled: bool | None = Field(description="OUTPut:ENABle?: the channel's enable")
    live: OutputState = Field(
        description="Whether it is energized now: the master and its enable both on"
    )
    volts: float | None = Field(description="Measured volts")
    amps: float | None = Field(description="Measured amps")
    regulation: Literal["CV", "CC"] | None = Field(
        description="As the readings say: constant voltage (CV), or at its current limit"
        " (CC). Null when it's off, unread or neither"
    )
    vlimit: float | None = Field(description="The supply's own voltage cap")
    vlimit_on: bool | None = Field(description="Whether that cap is active")
    cap: Literal["managed", "found, not managed by Beamfind", "off", "unread"] = Field(
        description=(
            '"managed" means the bench file asks for the cap. See vlimit and'
            " vlimit_on for the supply's cap value and whether it is in force."
        )
    )
    timer_on: bool | None
    timer_s: float | None
    found_on: bool = Field(
        description="On, but not turned on by this service since it started."
        f" {MAY_BE_THEIRS}"
    )
    no_timer: bool = Field(
        description=("On with its output timer off: it stays on until it is turned off")
    )
    limits: dict[str, float | str | bool] = Field(
        description=(
            "Bench limits for this output, including its high-voltage line."
            " While paired, CH1 shows the combined output's limits. Independent"
            " rows also say whether the supply's own voltage cap is requested."
            ' A limit of "none" uses the output rating.'
        )
    )
    part_of: str | None = Field(
        default=None,
        description=(
            "While the supply is combined, the combined output this channel is a"
            ' member of, e.g. "CH1 (V1+V2, series)": use that output\'s entry'
        ),
    )


class SupplyStatus(ToolResult):
    observed_at: float = Field(description="When it was read (Unix time)")
    master: bool | None = Field(description="The master output switch")
    posetup: str | None = Field(description="SYSTem:POSetup: RCL0 or RST")
    combine: str | None = Field(description="INSTrument:COMbine: NONE when independent")
    channels: dict[ChannelName, ChannelStatus]
    model: str | None = Field(
        description="The model read when identifying the supply"
        " (null if the supply isn't identified on this connection)"
    )
    firmware: str | None = Field(
        description="The firmware read when identifying the supply"
        " (null if the supply isn't identified on this connection)"
    )
    notices: list[str]

    def to_show(self) -> list[Shown]:
        return [
            one for name, c in self.channels.items() for one in shown_output(name, c)
        ]


class ConfigureResult(ToolResult):
    combine: str | None
    before: dict[ChannelName, ChannelSettings]
    after: dict[ChannelName, ChannelSettings]

    def to_show(self) -> list[Shown]:
        return [
            one
            for name, c in self.after.items()
            for one in shown_set(name, c.volts_set, c.amps_set)
        ]


# How long a channel stays on before the 2230's own timer turns it off: a subset of
# the instrument's 0.01 to 60000 s (Global Constraints, 2230 protections).
TimerSeconds = Annotated[
    int,
    Field(
        ge=1,
        le=60000,
        strict=True,
        description=(
            "The dead-man timer: seconds until the supply itself turns the channel off"
            " (OUTPut:TIMer), 1 to 60000"
        ),
    ),
]
# Or no timer at all (the owner's, fix round 1; open question 13): "none", spelled
# out so Claude Code's approval prompt shows it as given. Never under an arming grant.
_TIMER = (
    "The dead-man timer: seconds until the supply itself turns the channel off"
    ' (OUTPut:TIMer), 1 to 60000; or "none" for no timer, so it stays on'
    " until it is turned off (the user's approval only, never under an"
    " arming grant)"
)
Timer = Annotated[
    Annotated[int, Field(ge=1, le=60000, strict=True)] | Literal["none"],
    Field(description=_TIMER),
]


def _named_once(channels: list) -> list:
    if not channels:
        raise ValueError("name at least one channel")
    if len(set(channels)) != len(channels):
        raise ValueError("name each channel once")
    return channels


class Expect(ToolInput):
    """A channel's setpoints as the supply holds them, which the user approves."""

    volts: Setting = Field(description="The voltage setpoint, in volts")
    amps: Setting = Field(description="The current limit, in amps")


_HIGH_VOLTAGE = (
    "the preview's high_voltage text, word for word, when an output goes above"
    " its high-voltage line"
)


class PreviewOnArgs(ToolInput):
    proposed: dict[ChannelName, Expect] | None = Field(
        None,
        description="Setpoints to judge for high_voltage in place of the held ones",
    )
    channels: list[ChannelName] = Field(
        description=f"Outputs to turn on. {_OUTPUT_NAMES}"
    )
    timer_s: Timer | None = Field(
        None, description="The time that the user asked for, if they did"
    )

    @field_validator("channels")
    @classmethod
    def _check_channels(cls, channels: list) -> list:
        return _named_once(channels)


class PreviewOnResult(ToolResult):
    high_voltage: str | None = Field(
        description="Exact confirmation for output_on or set_live, absent when nothing crosses"
    )
    expect: dict[ChannelName, Expect] = Field(
        description=f"The setpoints of every output that would go live, for output_on. {_OUTPUT_NAMES}"
    )
    timer_s: int | Literal["none"] = Field(
        description=(
            "The one asked for, else the bench file's timer_default_s, or none. If nobody"
            " asked, there's always one under this session's arming grant, capped to fit"
            " its time limit. It must still fit the time left when output_on runs."
        )
    )
    approval_notes: list[str] = Field(
        description="Copy exactly to output_on, as its notes"
    )
    will_go_live: list[ChannelName] = Field(
        description="Every channel the master switch would turn on: the enabled ones."
        " Empty if one named is disabled"
    )
    blocked: list[str] = Field(description="Why output_on would refuse now")


class OutputOnArgs(ToolInput):
    channels: list[ChannelName] = Field(
        description=f"Every output that will go live, including each enabled output. {_OUTPUT_NAMES}"
    )
    expect: dict[ChannelName, Expect] = Field(
        description=f"Each output's setpoints as the supply holds them now. {_OUTPUT_NAMES}"
    )
    timer_s: Timer
    high_voltage: str | None = Field(None, description=_HIGH_VOLTAGE)
    notes: list[str] = Field(description="Copy exactly the preview's approval_notes")

    @field_validator("channels")
    @classmethod
    def _check_channels(cls, channels: list) -> list:
        return _named_once(channels)


class Measured(BaseModel):
    volts: float | None
    amps: float | None
    regulation: Literal["CV", "CC"] | None = Field(
        description="As the readings say: constant voltage (CV), or at its current limit"
        " (CC). Null when it's off, unread or neither"
    )


class TimerState(BaseModel):
    on: bool | None = Field(description="OUTPut:TIMer?")
    delay_s: float | None = Field(description="OUTPut:TIMer:DELay?")


class OutputOnResult(ToolResult):
    live: dict[ChannelName, OutputState] = Field(
        description="Each channel as read after the master went on"
    )
    measured: dict[ChannelName, Measured]
    timers: dict[ChannelName, TimerState]
    timer_s: int | Literal["none"]
    approved_via: Route = Field(description="prompt (the user's) or arming")
    op_id: str


class SetLiveArgs(ToolInput):
    channel: ChannelName = Field(
        description=f"The live output to change. {_OUTPUT_NAMES}"
    )
    volts: Setting | None = Field(
        None, description="The new voltage setpoint, in volts; leave out to keep it"
    )
    amps: Setting | None = Field(
        None, description="The new current limit, in amps; leave out to keep it"
    )
    expect_before: Expect = Field(description="The channel's setpoints as they are now")
    timer_s: Timer | None = Field(
        None, description=f"Leave out to keep the channel's timer as it is. {_TIMER}"
    )
    high_voltage: str | None = Field(None, description=_HIGH_VOLTAGE)

    @model_validator(mode="after")
    def _something_to_change(self) -> SetLiveArgs:
        if self.volts is None and self.amps is None:
            raise ValueError("give volts, amps or both")
        return self


class SetLiveResult(ToolResult):
    before: ChannelSettings
    after: ChannelSettings
    measured: Measured
    timer: TimerState
    due_by: float | None = Field(
        description=(
            "When the supply's own timer turns the channel off at the latest (Unix"
            " time), timer_s after the change; the notes say whether it may come"
            " sooner. None if the timer didn't read back armed"
        )
    )
    approved_via: Route = Field(description="prompt (the user's) or arming")
    op_id: str


class SetupSaveArgs(ToolInput):
    slot: int = Field(
        ge=1, le=30, strict=True, description="The setup memory slot, 1 to 30"
    )


class SetupSaveResult(ToolResult):
    slot: int
    saved: dict[ChannelName, ChannelSettings] = Field(
        description="The settings read just before *SAV"
    )
    op_id: str


# Readings


def _bit(reply: str) -> bool | None:
    """A state reading: ``0`` or ``1`` (bench 2026-12-10), else unknown."""
    return {"0": False, "1": True}.get(reply.strip())


def _number(reply: str) -> float | None:
    """A number in NR1, NR2 or NR3 (``8.01086e-05``); unknown unless finite."""
    try:
        value = float(reply.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _numbers(reply: str, count: int) -> list[float | None]:
    """An ``ALL`` reading: ``count`` numbers separated by commas; all unknown unless
    there are exactly that many."""
    parts = reply.split(",")
    if len(parts) != count:
        return [None] * count
    return [_number(part) for part in parts]


def _word(reply: str) -> str | None:
    text = reply.strip()
    return text or None


def _combine_mode(reply: str) -> str | None:
    # Bench 2026-12-11 16:23:51Z: these two modes have mixed-case wire replies.
    mode = _word(reply)
    return mode.upper() if mode in ("Series", "Parallel") else mode


_ERROR = re.compile(r"\s*([+-]?\d+)\s*,")


def _error_code(reply: str) -> int | None:
    """The code of a ``SYSTEM:ERROR?`` reply, ``<code>, "<text>"``."""
    m = _ERROR.match(reply)
    return int(m[1]) if m else None


def quantized(value: float) -> float:
    """``value`` at the 2230's resolution (QUANTUM), as it holds it."""
    return round(round(value / QUANTUM) * QUANTUM, 6) + 0.0


def cap_volts(limit: float) -> float:
    """The cap a bench limit installs: the limit floored to the 2230's resolution
    (QUANTUM), so the cap is never above it (final review F20). A sub-millivolt
    limit, such as 5.0006 V, installs 5.000 V, never 5.001 V. It is floored from
    the limit as written (its shortest decimal form), so binary rounding can't
    lose a step."""
    return _floor_setpoint(limit)


def _floor_setpoint(limit: float) -> float:
    """The highest whole millivolt or milliamp at or below the limit."""
    floored = Decimal(repr(limit)).quantize(Decimal(repr(QUANTUM)), ROUND_FLOOR)
    return float(floored) + 0.0


def live_verdict(
    master: bool | None, enabled: bool | None, channel_output: bool | None
) -> OutputState:
    """A channel's state from its readings: ``CHANNEL:OUTPUT?`` is whether it is live,
    and expiry can turn it off with master and enable both on (bench 2026-12-11
    17:50Z). Missing readings or a live indication with master or enable off
    are unknown."""
    if master is None or enabled is None or channel_output is None:
        return "unknown"
    if channel_output and not (master and enabled):
        return "unknown"
    return "on" if channel_output else "off"


def off_verdict(
    master: bool | None, enabled: bool | None, channel_output: bool | None
) -> tuple[OutputState, str]:
    """Turning off's verdict on one channel from its switches, with the reason:
    ``live_verdict``'s, and off by the master alone where the channel's own readings
    are missing. A timed-out channel can still be enabled with the master on (bench
    2026-12-11 17:50Z). Neither the voltage nor the current is any part of it: an
    output that's off can still have voltage on it, and one that's on with no load
    draws nothing (CH2 drives only the scope)."""
    live = live_verdict(master, enabled, channel_output)
    if live != "unknown":
        return live, f"{live} by state"
    if channel_output is True and (master is False or enabled is False):
        return "unknown", "its state readings contradict each other"
    if master is False:
        return "off", "off by the master"
    return "unknown", "its state readings are missing"


def _within(stated: float, held: float | None) -> bool:
    """Whether a stated setpoint is the one read back, to within half a QUANTUM."""
    return held is not None and abs(stated - held) <= QUANTUM / 2


def _timer_armed(on: bool | None, delay: float | None, timer_s: float) -> bool:
    """A timer read back on with its delay ``timer_s``: never longer, and shorter by
    less than half TIMER_QUANTUM."""
    return (
        on is True
        and delay is not None
        and timer_s - TIMER_QUANTUM / 2 <= delay <= timer_s
    )


def timer_delay(seconds: float) -> float:
    """``seconds`` rounded down to a whole second, never up: the delay set_live
    writes. The bench has verified only whole-second delays (2026-12-12), so none
    finer is written (fix round 1)."""
    return float(math.floor(seconds))


def due_text(wall: float) -> str:
    """A wall time as set_live's notes show it: rounded up to the whole second, so
    never earlier than the deadline it bounds, with its date unless it is today's
    (fix round 1, Sol 1)."""
    moment = time.localtime(math.ceil(wall))
    if moment[:3] == time.localtime()[:3]:
        return time.strftime("%H:%M:%S", moment)
    return time.strftime("%Y-%m-%d %H:%M:%S", moment)


# untested: keithley-timer-was-off
def _same_timer(one: Sequence[Any], held: Sequence[Any]) -> bool:
    """Whether a timer's state and delay are the same, to within its resolution."""
    return held[0] is one[0] and _timer_armed(True, held[1], one[1])


def _is_back(back: Sequence[Any], held: Sequence[Any]) -> bool:
    """The delay of one that goes back as off stays as it is."""
    return _same_timer(back, held) if back[0] else held[0] is False


def _goes_back_on(before: Sequence[Any]) -> bool:
    """Whether a timer that was so goes back on. With a delay that Beamfind doesn't set,
    it goes back as off."""
    on, delay = before
    return on and 1 <= delay <= TIMER_MAX_S


def timer_notes(
    names: Sequence[str], timer_s: int | str, before: Mapping[str, Sequence[Any]]
) -> list[str]:
    """The lines a turn-on of these outputs is approved with: their timer for this run, and
    what goes back after it. ``before`` has each timer that could be read."""
    if timer_s == NO_TIMER:
        lines = [f"No timer. {listed(names)} can stay on for good."]
    else:
        come = "they come" if len(names) > 1 else "it comes"
        lines = [
            (
                f"The supply's own timer turns {listed(names)} off {timer_s} s after {come}"
                " on, also if Beamfind stops."
            )
        ]
        if off := [name for name, (on, _) in before.items() if not on]:
            whose = f"{off[0]}'s timer was off, and is"
            if len(off) > 1:
                whose = f"The timers of {listed(off)} were off, and are"
            lines.append(f"{whose} off again {ONCE_OFF}.")
    for name, own in before.items():
        if not own[0]:
            continue
        back = _goes_back_on(own)
        if timer_s == NO_TIMER:
            then = f"on again {ONCE_OFF}" if back else "stays off"
            lines.append(
                f"{name}'s own timer is on at {own[1]:g} s. It's switched off for this run,"
                f" and {then}."
            )
        else:
            then = f", and is again {ONCE_OFF}" if back else f". It's off {ONCE_OFF}"
            lines.append(f"{name}'s own timer was on at {own[1]:g} s{then}.")
    return lines


def _timer_off_reason(seen: LiveSince | None) -> str:
    """Why set_live credits no time live: what showed the channel's timer off (or
    not on) last (fix round 2)."""
    if seen is None:
        return "this service hasn't seen its output timer on"
    if seen.source == NONE_SET:
        return 'its output timer was off: set_live turned it off (timer_s "none")'
    if seen.source == SAW_OFF:
        return "its output timer was off when this service last read it"
    if seen.timer_on is False:
        return "its output timer was off when this service first saw it live"
    return "its output timer couldn't be read when this service first saw it live"


def _cap_installed(cap: float | None, cap_on: bool | None, limit: float) -> bool:
    """A cap that is on and at or below the bench limit, as the 2230 can hold it
    (``cap_volts``: floored to QUANTUM, final review F20): installed, so output_on
    leaves it (never loosened). No tolerance above it: a cap a step above the
    floored limit is above the limit itself (round 3's A7-2)."""
    return cap_on is True and cap is not None and cap <= cap_volts(limit)


def _expect_json(setpoints: dict[str, tuple[float, float]]) -> str:
    """Setpoints as an output_on ``expect``, in JSON, so a refusal gives back exactly
    what a call that the 2230's state allows would send."""
    return json.dumps(
        {name: {"volts": v, "amps": a} for name, (v, a) in setpoints.items()}
    )


def _timer_text(delay: float | None, on: bool | None) -> str:
    state = "unreadable" if on is None else ("on" if on else "off")
    return f"{_shown_number(delay, 's')} ({state})"


def _regulation(channel: dict[str, Any]) -> Literal["CV", "CC"] | None:
    """Whether a live output holds its voltage or is at its current limit, from readings
    that every caller has anyway. The supply's condition register says it too (p. 3-5),
    but a lost reply to one more query could cost a turn-on its outcome. The margins are
    builder's numbers: at 2 V and 0.1 A the bench's 2230 was within 3 mV and 1 mA."""
    volts, amps = channel["volts"], channel["amps"]
    volts_set, amps_set = channel["volts_set"], channel["amps_set"]
    if channel["live"] != "on" or None in (volts, amps, volts_set, amps_set):
        return None
    if abs(volts - volts_set) <= 0.001 * volts_set + 0.02:
        return "CV"
    at_limit = amps >= 0.98 * amps_set - min(0.005, amps_set / 2)
    return "CC" if volts < volts_set and at_limit else None


def _measured(channel: dict[str, Any]) -> Measured:
    return Measured(
        volts=channel["volts"], amps=channel["amps"], regulation=_regulation(channel)
    )


def _timer(channel: dict[str, Any]) -> TimerState:
    return TimerState(on=channel["timer_on"], delay_s=channel["timer_s"])


# The snapshot

_CHANNEL_FIELDS = (
    "volts_set",
    "amps_set",
    "enabled",
    "channel_output",
    "live",
    "volts",
    "measured",
    "amps",
    "vlimit",
    "vlimit_on",
    "timer_on",
    "timer_s",
)
_SETTINGS_FIELDS = tuple(ChannelSettings.model_fields)
_STATUS_FIELDS = tuple(
    name
    for name in ChannelStatus.model_fields
    if name not in ("regulation", "cap", "found_on", "no_timer", "limits", "part_of")
)


def _blank_channel() -> dict[str, Any]:
    channel: dict[str, Any] = dict.fromkeys(_CHANNEL_FIELDS)
    channel["live"] = "unknown"
    return channel


def _blank(channels: Iterable[str]) -> dict[str, Any]:
    """A snapshot with nothing read: each of ``channels`` (the unit's layout's)
    unknown."""
    return {
        "observed_at": None,
        "master": None,
        "combine": None,
        "posetup": None,
        "selected": None,
        "channels": {ch: _blank_channel() for ch in channels},
    }


def _settings(channel: dict[str, Any]) -> ChannelSettings:
    return ChannelSettings(**{name: channel[name] for name in _SETTINGS_FIELDS})


def _shown_bit(value: bool | None) -> str:
    return "unreadable" if value is None else str(int(value))


def _shown_mode(mode: str | None) -> str:
    """A combine mode as a reason names it: unreadable, or quoted if unknown."""
    if mode in KNOWN_MODES:
        return mode
    return "unreadable" if mode is None else f"{mode!r}, which isn't a mode"


def _shown_number(value: float | None, unit: str) -> str:
    return f"unreadable {unit}" if value is None else f"{value:g} {unit}"


def _cap_text(volts: float | None, on: bool | None) -> str:
    shown = "unreadable" if volts is None else f"{volts} V"
    state = "unreadable" if on is None else ("on" if on else "off")
    return f"{shown} ({state})"


def _simulator(
    unit: UnitConfig,
    state_file: Path | None,
    kill_after: str | None,
    stall_after: str | None,
) -> Sim2230:
    """The unit's simulated supply, of its layout: the bench's 2230-30-1 on 1.15-1.03
    for three channels, a 2220-30-1 on 1.01-1.20 for two; with the bench's 10 Ω load
    on CH1 (Design 15), answering *IDN? with the bench file's serial."""
    if _unit_layout(unit) is LAYOUT_2220:
        model, firmware = "2220-30-1", "1.01-1.20"
    else:
        model, firmware = "2230-30-1", "1.15-1.03"
    return Sim2230(
        loads={"CH1": 10.0},
        state_file=state_file,
        kill_after=kill_after,
        stall_after=stall_after,
        serial=unit.instrument_serial,
        model=model,
        firmware=firmware,
    )


# The family's paragraph of the server's instructions (Task 8): what Claude needs to
# know of these supplies before choosing a tool, beyond the instrument-neutral text,
# joined after it; at most 600 characters (Task 13b). The turn-on steps are in
# preview_output_on's and output_on's descriptions; what holds for every direct
# command is in the catalog's notes, which command_search gives, and the rest in
# its reasons (INSTrument:SELect, the live-channel refusals and the forms it
# refuses).
INSTRUCTIONS_PARAGRAPH = """\
Keithley 2220/2230 supplies:
- If local, the supply stays local after bench_reserve and reads. A session's \
first write keeps it in remote while held (by reservation or for 3 minutes after a write). \
While REM shows, only the local key works. It takes the panel back. \
Menu is the 2230's local key, so changing the combine mode at the panel ends the hold. \
bench_release hands the panel back.
- <instrument>_output_on lights every enabled channel, from every output off. \
<instrument>_preview_output_on gives its arguments. First say which others light, \
and at what. Change or disable none unasked.
"""


@dataclass(frozen=True)
class _CapSkip:
    """Why an installation was actually skipped, before any write."""

    reason: Literal["mode", "on", "unknown", "unread"]
    at_connect: bool
    mode: str | None = None


@dataclass(frozen=True)
class _CapAttempt:
    """The last unsuccessful operation and the evidence behind its result."""

    detail: str
    cap: float | None
    active: bool | None
    live: OutputState | None
    pairs: int
    kind: Literal["failure", "stopped", "left"]


@dataclass
class _CapReadings:
    """Evidence for notices only. A sparse snapshot (especially a stop) is
    not a new reading of every field. Never feed these values to a gate."""

    volts: float | None = None
    amps: float | None = None
    # Partial reads can leave the two setpoints from different modes.
    volts_mode: str | None = None
    amps_mode: str | None = None
    # A direct current reply on re-entry after a takeover. The selection
    # could have moved again between the last check and the query.
    possible_amps: float | None = None
    possible_amps_mode: str | None = None
    live: OutputState = "unknown"
    last_on: bool = False
    cap: float | None = None
    active: bool | None = None
    pairs: int = 0
    confirmed: int = 0
    # Historical facts that a reading alone cannot supply.
    skip: _CapSkip | None = None
    frozen_lower_waits: bool = False
    kept_by_raise: bool = False
    installed: float | None = None
    reports: tuple[str, ...] = ()
    attempt: _CapAttempt | None = None
    # ``live`` was read before a sign of local mode: the panel may have
    # changed it since, so advice treats it as unknown until the next reading.
    live_before_local: bool = False
    # The call that handed the panel back since ``live`` was read: from the
    # next call on the panel has been the user's, so advice treats it the same.
    handed_back: SequenceContext | None = None

    def output(self, live: OutputState) -> None:
        self.live = live
        self.live_before_local = False
        self.handed_back = None
        # A malformed reply cannot establish that an output stopped.
        if live != "unknown":
            self.last_on = live == "on"
            if self.attempt and self.attempt.live not in (None, live):
                self.attempt = None

    def control(self, bit: bool | None) -> None:
        # One master or enable bit can invalidate a verdict but cannot
        # establish a new one. In particular, a 1 can end off-based advice.
        if bit is False and self.last_on:
            self.live = "unknown"
            self.last_on = False
            if self.attempt and self.attempt.live == "on":
                self.attempt = None
        elif bit is not False and self.live == "off":
            self.live = "unknown"

    def failed(
        self,
        detail: str,
        live: OutputState | None = None,
        *,
        kind: Literal["failure", "stopped", "left"] = "failure",
    ) -> None:
        # A follow's later readback can already contradict its reason.
        if live is not None and self.live not in ("unknown", live):
            self.attempt = None
            return
        self.attempt = _CapAttempt(
            detail, self.cap, self.active, live, self.pairs, kind
        )

    def standing_attempt(self, pending: bool) -> _CapAttempt | None:
        attempt = self.attempt
        # A failed write remains explanatory only for its observed value,
        # state and output. A stopped raise's uncertainty requires no later
        # complete reading. A raise left in place can still need its step.
        if (
            attempt is not None
            and (pending or attempt.kind == "left")
            and (attempt.live is None or attempt.live == self.live)
            and (attempt.cap is None or attempt.cap == self.cap)
            and (attempt.active is None or attempt.active == self.active)
            and (attempt.kind != "stopped" or attempt.pairs == self.pairs)
            and (attempt.kind == "left" or attempt.pairs >= self.confirmed)
        ):
            return attempt
        return None

    def defer_for_mode(self, reply: str) -> None:
        """A cap read before pairing cannot confirm a member's current cap."""
        self.cap = self.active = None
        self.attempt = None
        self.skip = _CapSkip("mode", at_connect=False, mode=reply)

    def policy_changed(self, limit: float | None) -> None:
        """Keep only installation and raise evidence that still applies."""
        if limit is None:
            self.kept_by_raise = False
            return
        if self.cap is not None and self.cap >= cap_volts(limit):
            self.kept_by_raise = False
        if not _cap_installed(self.installed, True, limit):
            self.installed = None
            self.reports = ()

    def reading(
        self, cap: float | None, active: bool | None, bound: float | None
    ) -> None:
        """A contradiction ends continuity. A gap merely hides a verified
        installation until the same value and state are read together."""
        if active is False or (cap is not None and cap != self.installed):
            self.installed = None
            self.reports = ()
        if (
            bound is None
            or active is False
            or (cap is not None and cap >= cap_volts(bound))
        ):
            self.kept_by_raise = False
        if self.attempt and (
            (cap is not None and self.attempt.cap not in (None, cap))
            or (active is not None and self.attempt.active not in (None, active))
        ):
            self.attempt = None
        self.cap, self.active = cap, active


class _CapEnableRefused(ToolError):
    """The last output reading prevented enabling a cap."""

    def __init__(self, live: OutputState, master: bool | None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.live, self.master = live, master


class Keithley2230(SupplyLimitsTools, MainSwitchSupply):
    """The Keithley 2220 and 2230 supplies. See the module docstring."""

    model = "keithley2230"
    reached_by = (Usbtmc(),)
    display = "vfd matrix green"
    models = KEITHLEY_ROWS
    vid = "05e6"
    catalog_file = "keithley2230.json"
    family_label = "Keithley 2220/2230"
    bench_sheet = "supply"
    checked_text = "a 2230-30-1 on firmware 1.15-1.03"
    untested_sentence = "It should work, but watch the first outputs you turn on."
    # Task 10: READ_STB fails with EIO on this firmware, so replies are read blind.
    stb_mode = StbMode.NONE
    # The owner's test, 2026-12-11: in remote mode every key but Menu is ignored, and
    # Menu returns the 2230 to local.
    local_key = "Menu"
    predicates = frozenset({"selected_channel_live", "named_channel_live"})
    instructions_paragraph = INSTRUCTIONS_PARAGRAPH
    limits_model = replace(SUPPLY_LIMITS, caps=frozenset({"supply_volts_cap"}))
    identity_sequence = IdentitySequence()
    simulator = _simulator

    QUANTUM: ClassVar[float] = QUANTUM
    SETTLE_S: ClassVar[float] = SETTLE_S
    OFF_VOLTS: ClassVar[float] = OFF_VOLTS
    ChannelName: ClassVar[Any] = ChannelName

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        # The unit's channels and their ratings, from the bench file's limits
        # (validate_unit has checked them): fixed for the life of the driver, and
        # checked against the model *IDN? names (row_problem).
        self.layout: Layout = _unit_layout(unit)
        # Per write sequence, cleared by begin_write before its first I/O: the
        # selection it found (end_write restores it), the selection last confirmed,
        # and the combine mode it read.
        self._found_selection: str | None = None
        self._selected: str | None = None
        self._combine: str | None = None
        self._leaving_mode: SequenceContext | None = None
        self._combine_reply = ""  # the wire reply for the framing's messages
        # R67/R69/R71: identity belongs to the physical connection: it is the
        # worker's record (``ctx.unit.identity``). Combine proof belongs to the
        # failing remote framing because the panel can change it in local. R72: a
        # combine read counts only once the remote proof that follows it in the
        # same framing has passed, so one read after the user pressed Menu never
        # counts; until then it is pending.
        self._combine_read: tuple[SequenceContext, str | None] | None = None
        self._combine_pending: tuple[SequenceContext, str | None] | None = None
        # Ruling R73 (I1): the framing that saw a sign of local mode (a selection that
        # didn't confirm, a -200 after its remote proof, a failed takeover check).
        # Recovery on it never clears on R67's evidence, and its proof promotes none.
        # And the framing whose remote proof passed, for the -200 sign.
        self._local_sign: SequenceContext | None = None
        self._proven: SequenceContext | None = None
        # Whether a sign of local mode came since this framing's latest remote proof
        # that passed (or since it began, before one): an off check across it
        # grants recover no licence.
        self._signed_since_proof = False
        # Final review F5: the framing whose off check read every output off, with
        # no sign of local mode since its latest remote proof, which is recover's
        # licence to clear. Dropped as a framing begins, before its SYSTEM:LOCAL,
        # after which the panel is the user's, and on a sign of local mode
        # (``_saw_local``). (``ctx.unit``'s ``off_verified`` keeps its
        # item-level meaning: the worker ends a quarantine on it once bench_safe's
        # item, which ends in local, is done.)
        self._off_read: SequenceContext | None = None
        # Remote while held (Design 5.2): whether this framing is in remote, having
        # sent SYSTEM:REMOTE or found it still held (end_write returns to local
        # only then), and the selection the 2230 was
        # last left on in remote under a hold, which the takeover check selects
        # again. Kept across connections: a replug doesn't leave remote.
        self._entered = False
        self._held_selection: str | None = None
        # An ignored restore to CH2 can leave the framing's CH3 selected.
        # Reading that same CH3 on the next call cannot establish user intent.
        self._selection_lost = False
        # The sequence whose write framing is open: set once begin_write has passed,
        # cleared by end_write (and by begin_write and recover), so a snapshot taken
        # inside that sequence reads within it (``_reading``). Compared by identity:
        # holding the context keeps it alive, so no later one can share its id.
        self._framing: SequenceContext | None = None
        # Only readings taken inside this write sequence can be carried from
        # one channel's limits check or cap readback to the next.
        self._limits_snapshot: dict[str, Any] | None = None
        # The standing notices about conditions, by key, so each can be withdrawn
        # when its condition clears (``_condition``).
        self._conditions: dict[str, str] = {}
        # Leaving a pair owes each managed member an independent cap check.
        # Re-entering a mode cannot turn that debt into the usual exemption.
        self._member_caps_due: set[str] = set()
        # A lower can discover a missing cap during its connection setup,
        # before its own sequence starts. Remember the opening operation
        # without keeping a completed worker item alive.
        self._target_sources: WeakValueDictionary[str, SequenceContext] = (
            WeakValueDictionary()
        )
        self._readings = {name: _CapReadings() for name in self.layout.channels}
        # The only explanations that can survive a connection change,
        # already worded for an unknown output while identity is pending.
        self._neutral_advice: dict[str, str] = {}
        # Settings whose next reading in this framing is a write readback.
        self._setting_readbacks: set[tuple[str, str]] = set()
        self._notice_generation: int | None = None
        self._mode_reply: str | None = None
        self._direct_query: str | None = None
        # A validated edit may reach disk even if the running driver refuses
        # the swap. Only notices use this copy, never installation.
        self._unfinished_unit: UnitConfig | None = None
        # A lower can ask for a tighter cap than a frozen connect will
        # install. Its request still bounds explanations until restart.
        self._frozen_lower_caps: dict[str, float] = {}
        # on_connect's sequence, while its set-up runs: a takeover its check finds
        # stops its framing there, as a write's (final review F13, backlog 3).
        self._connecting: SequenceContext | None = None
        # A turn-off's sequence (``_turn_off``), while it runs: the one framing that
        # enters remote once more after a takeover at its remote proof (backlog 4,
        # the re-review's N3), so the user's Menu key never defeats a stop.
        self._turning_off: SequenceContext | None = None
        # When each live channel's output timer surely started counting, as far as
        # this driver knows (``LiveSince``), for set_live's delay (bench 2026-12-12).
        self._live_since: dict[str, LiveSince] = {}
        # And what it knew before the 2230 was last in local mode, a hint only: if
        # the channel stayed on since, its count had started by then. set_live
        # refuses a change that the hint shows would switch it off at once (the
        # owner's option B, fix round 1); it never counts a delay from one.
        self._live_hints: dict[str, LiveSince] = {}
        # The earliest reading this stretch that saw each channel live, whatever its
        # timer (fix round 2): under the bench's model its count had started by then,
        # so option B judges every delay by it. It becomes a hint at local mode.
        self._live_first: dict[str, LiveSince] = {}
        # What runs changed of the channels' own timers: each its state and its delay.
        self.changed = PutBack()
        # And each as its last commit found it: ours too, until a write is read back.
        self._at_commit: dict[str, list[Any]] = {}

    # The unit

    def _name(self, ctx: SequenceContext) -> str:
        """The short name of the model identified on this connection."""
        identity = ctx.unit.identity
        if identity is None:
            return "the supply"
        return f"the {identity.row.idn_model.removesuffix('-30-1')}"

    def _retry(self, ctx: SequenceContext) -> str:
        return (
            f"call again; if it keeps happening, check {self._name(ctx)}'s front panel"
        )

    def _found_notes(self, ctx: SequenceContext, found: list[str]) -> list[str]:
        return [
            f"found in {self._name(ctx)}'s error queue before this call: {error}"
            for error in found
        ]

    def _combine_read_text(self, ctx: SequenceContext, reply: str) -> str:
        return f"INSTRUMENT:COMBINE? on {self._name(ctx)} read {reply.strip()!r}"

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        if entry_id == self._direct_query:
            self._direct_query = None
            self._direct_reading(ctx, entry_id, reply)
        if entry_id == "system.error":
            # R73: in remote mode nothing this driver sends after its proof is
            # refused with -200; a -200 then means the 2230 went to local.
            if self._proven is ctx and _error_code(reply) == -200:
                self._saw_local(ctx)
            return
        if entry_id != "instrument.combine":
            return
        # R72: pending until a remote proof after it in this framing. A later read
        # that disagrees with the proven one withdraws it: the mode changed, so the
        # panel had the 2230 in local. One that agrees leaves it standing.
        read = (ctx, _combine_mode(reply))
        if self._combine_read is not None and self._combine_read != read:
            self._combine_read = None
        self._combine_pending = read
        # A refused write may have no snapshot. Do no notice work in front
        # of a turn-off. A malformed reply cannot disprove a known mode.
        if self._mode_reply != reply and (
            read[1] in ("NONE", "TRACK", *PAIRED_MODES)
            or self._mode_reply is None
            or self._connecting is ctx
        ):
            self._mode_reply = reply
            if self._turning_off is None:
                self._publish_explanations(ctx)

    def _failed_direct_read(self, ctx: SequenceContext) -> None:
        """A sent query still in flight never reached observe_reply. A
        deadline before the send leaves no command in flight."""
        entry, self._direct_query = self._direct_query, None
        if entry in ("voltage.limit", "voltage.limit.state") and ctx._in_flight:
            self._unread_direct_cap(ctx)

    def _unproven_selection(self, ctx: SequenceContext) -> bool:
        """Whether a direct query may have reached another channel than
        ``_selected``: none was read back, or a sign of local mode came since
        this framing's latest remote proof that passed. A sign before that
        proof (a takeover check that failed) is answered by it: the selection
        was read back in remote after it."""
        return self._selected is None or (
            self._local_sign is ctx
            and (self._proven is not ctx or self._signed_since_proof)
        )

    def _unread_direct_cap(self, ctx: SequenceContext) -> None:
        # Reads can proceed without a proven selection. In that case
        # the lost reply could have contradicted any channel's proof.
        if self._unproven_selection(ctx):
            for name in self.layout.channels:
                self._cap_value(ctx, name, None)
        else:
            self._cap_value(ctx, self._selected, None)

    def _direct_reading(self, ctx: SequenceContext, entry: str, reply: str) -> None:
        """A passive query observes one field. It cannot verify an install
        by combining replies across calls, even with the same selection."""
        if entry == "output.state":
            bit = _bit(reply)
            for seen in self._readings.values():
                seen.control(bit)
            self._publish_explanations(ctx)
            return
        name = self._selected
        if name is None or self._unproven_selection(ctx):
            if (entry == "voltage.limit" and _number(reply) is None) or (
                entry == "voltage.limit.state" and _bit(reply) is None
            ):
                self._unread_direct_cap(ctx)
            elif entry in ("voltage.limit", "voltage.limit.state"):
                # A valid reply from an unknown channel credits none, but it
                # withdraws each confirmation it contradicts: a disabled cap
                # contradicts every active one, a value every other value.
                value, active = _number(reply), _bit(reply)
                for other in self.layout.channels:
                    seen = self._readings.get(other)
                    if not isinstance(seen, _CapReadings):
                        continue
                    if entry == "voltage.limit.state":
                        contradicted = active is False and seen.active is True
                    else:
                        contradicted = seen.cap is not None and seen.cap != value
                    if contradicted:
                        self._cap_value(ctx, other, None)
            return
        seen = self._readings[name]
        if entry == "voltage.limit":
            self._cap_value(ctx, name, _number(reply))
            return
        elif entry == "voltage.limit.state":
            active = _bit(reply)
            if active != seen.active or active is None:
                # A changed bit contradicts the previous pair. It cannot
                # confirm the old voltage under the new state.
                seen.reading(None, active, self._cap_notice_bound(ctx, name))
            if active is not True:
                self._cap_target(ctx, name)
        elif entry == "source.voltage":
            if (value := _number(reply)) is not None:
                seen.volts = value
                seen.volts_mode = self._combine
        elif entry == "source.current":
            if (value := _number(reply)) is not None:
                if self._local_sign is ctx:
                    # The query gives no channel name. Neither attribute this
                    # number nor let it retire a previously known warning.
                    seen.possible_amps = value
                    seen.possible_amps_mode = self._combine
                else:
                    seen.amps = value
                    seen.amps_mode = self._combine
                    seen.possible_amps = None
        elif entry == "output.enable":
            seen.control(_bit(reply))
        elif entry == "channel.output":
            bit = _bit(reply)
            live = "unknown" if bit is None else "on" if bit else "off"
            seen.output(live)
            # An off read with the panel perhaps in use takes away no earlier on.
            if live == "on" or self._local_sign is not ctx:
                ctx.unit.read_outputs({name: live})
        else:
            return
        self._publish_explanations(ctx, name)

    def _forget_combine(self) -> None:
        """Drop the combine evidence: a framing starts, or the 2230 goes to local."""
        self._combine_read = None
        self._combine_pending = None

    def _saw_local(self, ctx: SequenceContext) -> None:
        """A sign that the 2230 was in local mode during this framing (ruling R73):
        its R67 evidence is dropped, and none is proven for it from here. So is an
        off reading taken before the sign (final review F5, backlog 2): the panel
        may have turned outputs on since. And no off check grants the licence until
        a remote proof passes again (a turn-off's one re-entry): one whose readings
        straddle the sign may have read an output off before the panel turned it on,
        and one after it may read the 2230 still in local mode. And so is
        ``LiveSince``: the panel may have turned a channel off and on again,
        restarting its count."""
        self._forget_combine()
        self._off_read = None
        self._local_sign = ctx
        self._signed_since_proof = True
        self._forget_live(local=True)
        if self._turning_off is None:
            self._distrust_output(ctx)

    def _distrust_output(
        self,
        ctx: SequenceContext,
        *,
        handing_back: bool = False,
        entering: bool = False,
    ) -> None:
        """Advice stops trusting each channel's output reading, as the panel was
        or may have been the user's since: at once for a sign of local mode or an
        unproven entry (``live_before_local``), or from the next call for this
        call's own hand-back (recorded in ``handed_back``). The next output
        reading restores it."""
        stale = []
        records = getattr(self, "_readings", None)
        for name in self.layout.channels:
            seen = records.get(name) if isinstance(records, dict) else None
            if not isinstance(seen, _CapReadings):
                stale.append(name)
                continue
            if handing_back:
                if seen.handed_back is None:
                    seen.handed_back = ctx
                continue
            # Setup can hand back and re-enter in one call. A takeover sign
            # still disowns that reading immediately.
            if entering and seen.handed_back is ctx:
                continue
            seen.live_before_local = True
            stale.append(name)
        # A refusal or an unrelated query may never rebuild these lines.
        # A separate hand-back has no fresh reading of its own to preserve.
        if stale and self._neutral_advice:
            neutral = {
                key: line
                for key, line in self._neutral_advice.items()
                if key.split(":")[1] in stale
            }
            self._replace_explanations(ctx, tuple(stale), neutral, advice_only=True)

    def _forget_live(
        self, names: Iterable[str] | None = None, *, local: bool = False
    ) -> None:
        """Forget what this driver knew of when these channels' timers started
        counting (``LiveSince``), every channel of the layout for None: the next
        reading that sees one live counts from then, never earlier than its count
        truly started, so set_live's delay counted from it may be early, never late.
        With ``local`` (the 2230 was, or may have been, in local mode: its panel the
        user's), what it knew stays as a hint (``_live_hints``: its earliest sighting
        this stretch, or an earlier hint); otherwise (the channel seen off or
        unknown, or turned off) the hint goes too."""
        for name in self.layout.channels if names is None else names:
            self._live_since.pop(name, None)
            first = self._live_first.pop(name, None)
            if not local:
                self._live_hints.pop(name, None)
            elif first is not None:
                hint = self._live_hints.get(name)
                if hint is None or first.at < hint.at:
                    self._live_hints[name] = first

    def _saw(
        self, ctx: SequenceContext, name: str, live: OutputState, timer_on: bool | None
    ) -> None:
        """A reading of ``name`` just taken: live ("on"), it records the first time
        this driver saw it so (``_live_first``), and the count's reference
        (``_live_since``) unless it knows one, with its timer state then; a timer
        read off on a channel counted from a timer on ends that reference (fix round
        2: whether the 2230's count runs on while the timer is off is untested), so
        the next set_live credits no time live. Off or unknown, it forgets (the
        channel may come on again with a new count). The time is taken after the
        reading, so the count started no later."""
        if live != "on":
            self._forget_live([name])
            return
        clock = ctx.clock()
        source = SAW_TIMED if timer_on is True else SAW_LIVE
        self._live_first.setdefault(name, LiveSince(clock, False, timer_on, source))
        seen = self._live_since.get(name)
        if seen is None:
            self._live_since[name] = LiveSince(clock, False, timer_on, source)
        elif timer_on is False and (seen.confirmed or seen.timer_on is True):
            self._live_since[name] = LiveSince(clock, False, False, SAW_OFF)

    def validate_unit(self, unit: UnitConfig) -> None:
        """Require limits within each physical and combined output's rating.
        Wiring describes only the layout's physical channels. Each
        refusal names the field as ``units.<unit>.limits.<channel>.<field>``."""
        layout = _unit_layout(unit)
        where = f"units.{unit.name}.limits"
        for channel in (*layout.channels, *layout.combined_outputs):
            try:
                policy = self._read_policy(unit, channel)
            except LimitsError as e:
                raise ConfigError(f"{where}.{e}") from None
            problem = _supply_policy_problem(layout, channel, policy)
            if problem is not None:
                raise ConfigError(f"{where}.{problem}")
        extra_wiring = sorted(unit.wiring.keys() - set(layout.channels))
        if extra_wiring:
            raise ConfigError(
                f"supply {unit.name}: wiring names {', '.join(extra_wiring)}, which a"
                f" {layout.name} supply doesn't have: use {listed(layout.channels)}"
            )

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit:
        """The resolver: each "none" in ``policy`` is ``channel``'s rating."""
        return resolved(policy, self.layout.rating(channel))

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        """A channel this unit's layout lacks, or a bound above the rating."""
        return _supply_policy_problem(self.layout, channel, policy)

    def _limit(self, channel: str) -> tuple[float, float]:
        """``channel``'s bench limit, (volts, amps), resolved (``ceilings``): a
        "none" is the channel's rating. The driver's checks read the unit's limits
        through here."""
        limit = self.ceilings(channel)
        return limit.volts, limit.amps

    def high_voltage_v(self, channel: str) -> float:
        """The line is separate from the volts and amps a grant covers."""
        value = self.policy(channel)["high_voltage_v"]
        return self.layout.rating(channel)[0] if value == NONE else float(value)

    def _managed(self, channel: str) -> bool:
        """Whether the bench file asks Beamfind to install this channel's cap."""
        if channel in self.limits_model.uncapped:
            return False
        return self.policy(channel)["supply_volts_cap"] is True

    def row_problem(self, row: ModelRow) -> str | None:
        """A model whose channels aren't the bench file's layout (design §7): the
        identity is refused, with nothing written."""
        layout = self.layout
        if isinstance(row, SupplyRow) and row.layout is layout:
            return None
        has = (
            listed(row.layout.channels)
            if isinstance(row, SupplyRow)
            else "no layout this driver knows"
        )
        return (
            f"the bench file's limits name {listed(layout.channels)} (a {layout.name}"
            f" supply), but this supply is a {row.idn_model}, which has {has}"
        )

    def connection_notes(self, identity: Identity) -> list[str]:
        """``OUTPUT_RECALL_NOTE``, whatever the model and firmware: any unit of the
        family may have Output Recall on, the bench's own included, and nothing
        remote reads it. The worker queues it once per connection, for the first
        result delivered on it."""
        return [OUTPUT_RECALL_NOTE]

    # Write framing

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Enter remote and prove that settings take effect (module docstring), record
        the selection, drain the error queue, and check the combine mode. Returns the
        errors found from before this call. TRACK and unrecognized modes allow
        only leaving the mode and ``turning_off`` (also used for remote reads).

        With ``turning_off``, once remote is proven, a selection it can't prove is a
        note, not a refusal (ruling R36(c)): the master's OUTPUT OFF needs no
        selection, and each channel's own selection is verified where it is used.

        A 2220 in series or parallel (its ``toggle_via``, CH2, is one the mode
        combines) skips the move with a note. So does a 2220 leaving a mode
        that could be paired. A skipped move is no sign of
        local mode; one that fails in any other mode still is (ruling R73). In those
        modes ``_off_check`` still selects CH2. The bench's 2230 ignores that
        selection with no error, and a 2220 is assumed to do the same, though that
        isn't yet checked on a 2220. A selection that doesn't confirm counts as a
        sign of local mode (ruling T8a), so recovery there quarantines.

        **Remote while held** (Design 5.2; Task 31):

        1. On a unit the user took back, a write is refused before any I/O
           (``_taken_back``); turning off and reads go on.
        2. On a unit Beamfind left in remote under a hold (``ctx.unit.remote`` is
           ``"held"``), the takeover check (``_still_remote``) comes first. If the
           user took the panel back, it is reported (``ctx.report_takeover``); a
           write, and on_connect's set-up (F13), are then refused with nothing more
           sent, and turning off and reads go on.
        3. Unless the unit is still in remote, its mode is recorded ``"unknown"``,
           and only then is SYSTEM:REMOTE sent. A held unit whose check passed is
           sent none (ruling R76, D5): that would undo a Menu press made since the
           check, which the remote proof (4) catches instead.
        4. The combine mode is read between SYSTEM:REMOTE and the remote proof
           (``*CLS``, then ``SYSTEM:ERROR?``), so it counts as R67 evidence only
           once that proof has passed (ruling R72): a read after the user pressed
           Menu never counts. A proof that fails on a held unit means the user
           pressed Menu during this framing: a takeover. A write is then refused,
           and a read fails; a turn-off (``_turning_off``) enters remote once more,
           as in 3, and goes on (backlog 4: a Menu press never stops a stop). So
           does a turn-off whose proof fails just after its own SYSTEM:REMOTE, as
           when Menu is pressed between the two on a unit not held (Task 5b): once,
           and no takeover is reported, as there is no hold to take back.
        5. After the proof, if ``ctx.remote_hold()`` is ``"held"``, the mode is
           recorded ``"held"``, and the selection INSTRUMENT:SELECT? then reads is
           the held selection.

        Once it has passed, the sequence's framing is open (``_reading``) until
        end_write. Write sequences don't nest: one begun inside its own open framing
        raises RuntimeError before anything is sent or forgotten. (The framing is
        closed by end_write, which clears it first, and by recover, so bench_safe's
        reopen within its item begins again on the same context.)"""
        if self._framing is ctx:
            raise RuntimeError("write sequences don't nest")
        self._setting_readbacks.clear()
        self._direct_query = None
        self._found_selection = None
        self._selected = None
        self._combine = None
        self._combine_reply = ""
        self._forget_combine()
        self._local_sign = None
        self._proven = None
        self._signed_since_proof = False
        self._off_read = None
        self._framing = None
        self._limits_snapshot = None
        self._entered = False
        # Turning off asks nothing here (M1: it never waits on the leases' lock).
        if not turning_off and ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        found: list[str] = []
        still = False
        if ctx.unit.remote == "held":
            still, found = self._still_remote(ctx)
            # On a unit the user took back, on_connect sets nothing (F13): its
            # framing stops here, as a write's does, and it then only reads.
            if not still and (not turning_off or self._connecting is ctx):
                raise self._taken_back(ctx, errors=found)
        if not still:
            # Not proven in remote since the last framing: the panel may have turned
            # a channel off and on again, restarting its timer's count unseen.
            self._forget_live(local=True)
            # A stop replaces every verdict in the guarded _store after
            # verification. Never consult notice records ahead of it.
            if self._turning_off is None:
                self._distrust_output(ctx, entering=True)
        self._entered = True  # from here the 2230 is, or may be, in remote
        # Backlog 4 (N3): the reply of a proof that failed on the user's Menu key,
        # once a turn-off has entered remote again after it.
        refused: str | None = None
        checked = still  # the takeover check proved remote: no SYSTEM:REMOTE first
        while True:
            if not still:
                # Ruling R76 (D5): only a unit the check didn't prove in remote is
                # sent SYSTEM:REMOTE. One that passed goes on in the mode it proved:
                # sending it again would undo a Menu press made since the check,
                # which the remote proof below catches instead (local *CLS queues
                # -200).
                ctx.record_remote("unknown")
                ctx.send("system.remote")
            found += self._drain_errors(ctx)
            # Ruling R72: read inside the proof's bracket, so it counts only if the
            # 2230 was in remote when it was read (a Menu press leaves local mode
            # until the next SYSTEM:REMOTE, so the proof after it would fail).
            self.read_mode(ctx)
            # The proof that remote took effect, using only queries the 2230
            # answers in local mode (ruling R33): a setting refused there with -200.
            ctx.send("common.cls")
            reply = ctx.query("system.error").strip()
            code = _error_code(reply)
            if code == 0:
                break
            if still and code is not None:
                # The takeover check passed moments ago and nothing since leaves
                # remote mode, so only the Menu key can have put it in local.
                if self._turning_off is None:
                    self._distrust_output(ctx)
                ctx.report_takeover(
                    f"{self._name(ctx)} left remote mode during the framing: *CLS was refused"
                    f" after the takeover check passed (SYSTEM:ERROR? read {reply!r})"
                )
                if not turning_off:
                    raise self._taken_back(ctx, errors=[*found, reply])
                if self._turning_off is ctx:
                    # Backlog 4 (N3): a turn-off finishes, as one on a unit already
                    # taken back does (turning off still enters remote, then returns
                    # to local): once, from "unknown", with SYSTEM:REMOTE and the
                    # proof again. The takeover stands, and the Menu press is a sign
                    # of local mode in this framing (R73): no R67 evidence from it.
                    self._saw_local(ctx)
                    refused, still = reply, False
                    continue
            if (
                not still
                and refused is None
                and code is not None
                and self._turning_off is ctx
            ):
                # Task 5b: refused just after this framing's own SYSTEM:REMOTE, as
                # when the user presses Menu between the two. A turn-off goes past
                # that as past a takeover: once more, from "unknown", and the
                # refusal is a sign of local mode (R73).
                self._saw_local(ctx)
                refused = reply
                continue
            raise self._unproven(ctx, still, refused, reply, found, checked=checked)
        if refused is not None and not checked:
            ctx.note(
                f"{self._name(ctx)} refused *CLS just after SYSTEM:REMOTE during this"
                f" turn-off ({refused!r}), as it does when its Menu key is pressed"
                " between the two, so it entered remote mode once more to turn the"
                " outputs off, and returns to local at the end"
            )
        elif refused is not None:
            ctx.note(
                f"the user took {self._name(ctx)}'s panel back during this call (its Menu key:"
                f" *CLS was refused after the takeover check passed, {refused!r}), so"
                " it entered remote mode once more to turn the outputs off, and"
                " returns to local at the end; writes stay refused until the user"
                " approves bench_reclaim"
            )
        pending = self._combine_pending
        if pending is not None and pending[0] is ctx and self._local_sign is not ctx:
            self._combine_read = pending  # proven read in remote (R72)
        self._combine_pending = None
        self._proven = ctx
        self._signed_since_proof = False
        held = ctx.remote_hold() == "held"
        if held:
            ctx.record_remote("held")
        try:
            # The panel's selection is read first, whatever the mode, so end_write
            # finds it unmoved after a refusal and a held unit keeps its hold.
            current = self._current_selection(ctx)
            self._found_selection = current
            if self._combine == "NONE" or current != "CH3":
                self._selection_lost = False
            elif still and current != self._held_selection:
                # The takeover check selected the held channel by name, but
                # a paired supply can ignore that selection without an error.
                self._selection_lost = True
            if held:
                self._held_selection = current
            if self.layout.toggle_via in COMBINED_CHANNELS and (
                self._combine in PAIRED_MODES
                or (self._leaving_mode is ctx and self._may_be_paired())
            ):
                # Design §8: in series or parallel a selection of CH2 is ignored
                # with no error (bench 2026-12-11 16:23Z), so a toggle channel that
                # the mode combines leaves nothing to move to, and the move would
                # prove nothing (a 2220).
                if self._combine in PAIRED_MODES:
                    ctx.note(
                        f"in {self._combine} mode {self._name(ctx)} has only CH1 to select, so the"
                        " selection move was skipped; OUTPUT OFF needs no selection"
                    )
                else:
                    ctx.note("the selection move was skipped because CH2 may be paired")
            else:
                # In local mode a selection is ignored, so reselecting the panel's
                # own channel would prove nothing: move it away and back, each
                # confirmed, through the layout's toggle channel (from that channel
                # itself, CH1).
                via = self.layout.toggle_via
                self._select(ctx, via if current != via else "CH1")
                self._select(ctx, current)
        except ToolError as e:
            if not turning_off:
                raise
            ctx.note(
                f"{self._name(ctx)}'s channel selection wasn't proven ({e.what}); this sequence"
                " only turns outputs off or reads, so it goes on: OUTPUT OFF needs no"
                " selection, and each channel's selection is verified where it is used"
            )
        if (
            not turning_off
            and self._leaving_mode is not ctx
            and self._combine != "NONE"
            and not combination_for(self.layout, self._combine)
        ):
            raise self._combined_refusal(
                ctx, found, "only turning outputs off and leaving the mode are allowed"
            )
        self._framing = ctx
        return found

    def _combined_refusal(
        self, ctx: SequenceContext, found: list[str], reason: str
    ) -> ToolError:
        return ToolError(
            f"{self._combine_read_text(ctx, self._combine_reply)}, not NONE (independent): {reason}",
            unit=self.unit.name,
            command="INSTRUMENT:COMBINE?",
            errors=found,
            next_step=(
                f'use {self.unit.name}_configure(combine="off") to return {self._name(ctx)} to independent outputs;'
                f" {self.unit.name}_output_off and bench_safe still turn the outputs off"
            ),
        )

    def end_write(self, ctx: SequenceContext) -> None:
        """Restore the selection begin_write found, verified. Then, if a session
        holds the unit (``ctx.remote_hold()``) and that selection is verified, stay
        in remote: record ``"held"`` and keep the selection as the held selection.
        Otherwise record ``"unknown"``, return to local, and record ``"local"``.

        Before returning to local from a unit recorded "held", the takeover check
        (ruling R73): the user may have pressed Menu during the body, and then a
        restore that failed in local mode is all that shows it. If it fails, the
        takeover is reported and nothing more is sent.

        Copes with a begin_write that didn't finish: after one that sent nothing
        (a takeover refusal), it sends nothing either; with no selection recorded it
        only returns to local, which is harmless if remote was never entered. The
        combine evidence ends with the framing (R67/R71)."""
        # Device loss and completed, oversized replies can bypass
        # recovery. Account for the missing reply before cleanup I/O
        # can replace the command in flight or the selected channel.
        self._failed_direct_read(ctx)
        self._framing = None
        self._forget_combine()
        if not self._entered:
            return
        found = self._found_selection
        if found is not None and self._selected != found:
            try:
                self._select(ctx, found)
            except ToolError as e:
                ctx.note(
                    f"{self._name(ctx)}'s channel selection wasn't restored to {found}: {e}"
                )
            finally:
                if self._selected != found:
                    self._selection_lost = True
        if (
            found is not None
            and self._selected == found
            and ctx.remote_hold() == "held"
        ):
            ctx.record_remote("held")
            self._held_selection = found
            return
        if ctx.unit.remote == "held":
            # R73 (C1): left in remote under a hold, so the user may have pressed
            # Menu (and Output) during the body: check before handing back, so the
            # takeover is recorded rather than lost under SYSTEM:LOCAL.
            still, found_errors = self._still_remote(ctx)
            # Its drain read the body's own errors, which the worker's error read
            # would otherwise have reported (R74, N1).
            for error in found_errors:
                ctx.note(
                    f"found in {self._name(ctx)}'s error queue at the end of this call: {error}"
                )
            if not still:
                ctx.skip_error_collection()
                return
        self._return_to_local(ctx)

    def _return_to_local(self, ctx: SequenceContext) -> None:
        """SYSTEM:LOCAL, recorded "unknown" before and "local" after, so a failure in
        between leaves the hand-back to finish it. The evidence for recover's clear
        goes first, the combine mode's (R71) and the off reading's (final review
        F5): in local the panel can change the mode and turn outputs on."""
        self._forget_combine()
        self._off_read = None
        if self._turning_off is None:
            # A session write can enter remote on its provisional claim,
            # then be refused without writing. The worker finishes that
            # call's return to local after dropping the claim. Preserve
            # its own readings, never ones from a pre-existing hold.
            last = self._proven
            returning = ctx.authority is not HAND_BACK or (
                ctx.unit.remote == "held"
                and last is not None
                and last._remote_at_start != "held"
                and not last._wrote
            )
            self._distrust_output(ctx, handing_back=returning)
        self._forget_live(local=True)  # there the panel can relight one unseen
        ctx.record_remote("unknown")
        ctx.send("system.local")
        ctx.record_remote("local")

    def _still_remote(self, ctx: SequenceContext) -> tuple[bool, list[str]]:
        """The takeover check, on a unit Beamfind left in remote: read SYSTEM:ERROR?
        until 0, select the held selection (if there is none, the layout's
        ``takeover_via``: CH3 on a 2230, CH1 on a 2220), and read SYSTEM:ERROR?
        again. Only 0 means it is still in remote: in local mode the selection is
        refused with -200 and changes nothing (bench run 1). Otherwise the user took
        the panel back (its Menu key or its power switch), which it reports
        (``ctx.report_takeover``). Returns whether it is still in remote, and what
        the first drain found (errors from before this call).

        It doesn't read the selection back: the error code alone tells remote from
        local, and begin_write confirms the selection right after."""
        found, emptied = self._drain(ctx)
        channel = self._held_selection or self.layout.takeover_via
        ctx.send("instrument.select", {"channel": channel})
        reply = ctx.query("system.error").strip()
        if emptied and _error_code(reply) == 0:
            return True, found
        why = f"SYSTEM:ERROR? read {reply!r} after INSTRUMENT:SELECT {channel}"
        if not emptied:
            why += ", and the error queue didn't empty before it"
        self._saw_local(ctx)
        ctx.report_takeover(f"{self._name(ctx)} was in local mode: {why}")
        return False, found

    def _unproven(
        self,
        ctx: SequenceContext,
        still: bool,
        refused: str | None,
        reply: str,
        found: list[str],
        *,
        checked: bool,
    ) -> ToolError:
        """begin_write's refusal when its remote proof failed (``reply``): after a
        takeover check that passed (``still``, no SYSTEM:REMOTE sent), after the
        turn-off's one re-entry (``refused``: the first proof's reply, after the
        takeover check if ``checked``, else after SYSTEM:REMOTE), or after
        SYSTEM:REMOTE."""
        errors = [*found, reply]
        if still:
            # No SYSTEM:REMOTE went out (R76, D5): the check had proved remote.
            what = (
                f"{self._name(ctx)} left remote mode after the takeover check passed: *CLS"
                f" was refused (it left {reply!r} in its error queue)"
            )
            tried = "the takeover check, then *CLS, then SYSTEM:ERROR?"
        elif refused is not None and not checked:
            what = (
                f"{self._name(ctx)} didn't enter remote mode: a setting sent after"
                f" SYSTem:REMote was refused twice (*CLS left {refused!r}, then"
                f" {reply!r}, in its error queue)"
            )
            tried = "SYSTEM:REMOTE, then *CLS and SYSTEM:ERROR?, twice"
            errors = [*found, refused, reply]
        elif refused is not None:
            what = (
                f"{self._name(ctx)} left remote mode after the takeover check passed (*CLS"
                f" was refused, {refused!r}), and didn't enter remote mode again: a"
                f" setting sent after SYSTem:REMote was refused (*CLS left {reply!r}"
                " in its error queue)"
            )
            tried = (
                "the takeover check, then *CLS and SYSTEM:ERROR?; then SYSTEM:REMOTE,"
                " *CLS and SYSTEM:ERROR? once more"
            )
            errors = [*found, refused, reply]
        else:
            what = (
                f"{self._name(ctx)} didn't enter remote mode: a setting sent after"
                f" SYSTem:REMote was refused (*CLS left {reply!r} in its error"
                " queue)"
            )
            tried = "SYSTEM:REMOTE, then *CLS, then SYSTEM:ERROR?"
        return ToolError(
            f"{what}, so nothing was written",
            unit=self.unit.name,
            command="*CLS",
            tried=tried,
            errors=errors,
            next_step=(
                f"{self._retry(ctx)}; bench_safe tries again to turn the outputs off. If"
                f" {self._name(ctx)} stays in local mode, turn them off at its panel: if"
                " the display shows REM, press Menu first; then press Output once, only"
                " if a channel shows readings rather than OFF, since the key toggles;"
                " if unsure, use the power switch"
            ),
        )

    def _taken_back(
        self, ctx: SequenceContext, errors: Iterable[str] = ()
    ) -> ToolError:
        """A write's refusal on a unit the user took back: nothing more is sent,
        and the worker leaves the error queue unread. A unit taken back for another
        reason than its panel (the lease file set aside at start-up, final review
        F14) is refused with that reason (``ctx.takeover_why``), not the panel's."""
        ctx.skip_error_collection()
        why = ctx.takeover_why
        if why is None:
            what = (
                f"{TAKEN_BACK}: {self._name(ctx)} is the user's at its front panel (its Menu"
                " key or its power switch), so nothing was written"
            )
        else:
            what = f"{TREATED_AS_TAKEN_BACK} ({why}), so nothing was written"
        return ToolError(
            what,
            unit=self.unit.name,
            errors=errors,
            next_step=(
                "writes are refused until the user approves bench_reclaim; turning"
                f" off still works ({self.unit.name}_output_off, bench_safe)"
            ),
        )

    def hand_back(self, ctx: SequenceContext) -> None:
        """The worker's hand-back, once nobody holds the unit (and at a clean stop).
        On a unit left in remote under a hold, the takeover check first: if the user
        took the panel back, that is reported and nothing more is sent. Otherwise
        SYSTEM:LOCAL, recorded "unknown" before and "local" after, with what the
        check's drain found as notes."""
        found: list[str] = []
        if ctx.unit.remote == "held":
            still, found = self._still_remote(ctx)
            if not still:
                ctx.skip_error_collection()
                return
        self._return_to_local(ctx)
        for error in found:
            ctx.note(
                f"found in {self._name(ctx)}'s error queue at the hand-back: {error}"
            )

    @contextmanager
    def _reading(self, ctx: SequenceContext) -> Iterator[list[str]]:
        """A sequence that reads in remote (owner question O1) and writes nothing but
        the selection, which it restores: framed as a write sequence, so it returns
        to local on every path, and with ``turning_off`` so that it works in, and
        reports, a combined mode.

        Inside this sequence's own open write framing (Task 20's command_set and
        command_live take a snapshot before and after their command), remote is
        already proven, the errors found already returned and the panel locked: it
        reads within that framing, finding nothing, and then puts the selection back,
        verified (ToolError otherwise), so what the sequence sends next goes to the
        panel's channel. Its end_write returns to local."""
        if self._framing is ctx:
            yield []
            found = self._found_selection
            if found is not None and self._selected != found:
                self._select(ctx, found)
            return
        with self.write_sequence(ctx, turning_off=True) as found:
            yield found

    def _select(self, ctx: SequenceContext, channel: str) -> None:
        """Select ``channel`` and confirm it, else ToolError. A selection only frames
        what the sequence reads or writes on the channel, and end_write puts the
        panel's back, so it isn't the caller's write (``ctx.framing``): a call refused
        after reading leaves no automatic lease, and no hold (Task 31)."""
        with ctx.framing():
            ctx.send("instrument.select", {"channel": channel})
        self._selected = None
        reply = ctx.query("instrument.select")
        got = reply.strip()
        self._selected = got if got in self.layout.channels else None
        if got != channel:
            # R73: in remote a selection always takes. In a paired mode CH2's is
            # ignored: there is no R67 evidence to drop then, but this still
            # withholds recover's off licence until a remote proof passes again.
            self._saw_local(ctx)
            raise ToolError(
                f"{NO_SELECTION.format(supply=self._name(ctx))}: INSTRUMENT:SELECT?"
                f" read {reply!r} after INSTRUMENT:SELECT {channel}",
                unit=self.unit.name,
                command=f"INSTRUMENT:SELECT {channel}",
                next_step=f"{self._retry(ctx)}; {STILL_OFF}",
            )

    def _current_selection(self, ctx: SequenceContext) -> str:
        reply = ctx.query("instrument.select")
        current = reply.strip()
        if current not in self.layout.channels:
            raise ToolError(
                f"INSTRUMENT:SELECT? read {reply!r}, not a channel",
                unit=self.unit.name,
                command="INSTRUMENT:SELECT?",
                next_step=f"{self._retry(ctx)}; {STILL_OFF}",
            )
        self._selected = current
        return current

    def _on_channel[T](
        self, ctx: SequenceContext, channel: str, read: Callable[[], T]
    ) -> T:
        """``read()`` with ``channel`` selected, then the selection put back."""
        current = self._current_selection(ctx)
        if current == channel:
            return read()
        self._select(ctx, channel)
        result = read()
        self._select(ctx, current)
        return result

    # Reading

    def _drain_errors(self, ctx: SequenceContext) -> list[str]:
        """Read ``SYSTEM:ERROR?`` until code 0, or ERROR_QUEUE_MAX entries."""
        return self._drain(ctx)[0]

    def _drain(self, ctx: SequenceContext) -> tuple[list[str], bool]:
        """``_drain_errors``, and whether it reached code 0."""
        found: list[str] = []
        for _ in range(ERROR_QUEUE_MAX):
            reply = ctx.query("system.error").strip()
            code = _error_code(reply)
            if ctx.looking and code != 0:
                # At once, since this reading may not end well.
                ctx.note(*self._found_notes(ctx, [reply]))
            if code == 0:
                return found, True
            if code is None:
                found.append(
                    f"{self._name(ctx)}'s error queue gave {reply!r}, which isn't an error"
                    " entry; it wasn't read further"
                )
                return found, False
            found.append(reply)
        found.append(
            f"read {ERROR_QUEUE_MAX} entries from {self._name(ctx)}'s error queue without"
            " reaching its end; the rest weren't read"
        )
        return found, False

    def _channel_live(self, ctx: SequenceContext, master: bool | None) -> OutputState:
        """The selected channel's state, from its two state readings."""
        enabled = _bit(ctx.query("output.enable"))
        channel_output = _bit(ctx.query("channel.output"))
        live = live_verdict(master, enabled, channel_output)
        if self._selected is not None:
            self._readings[self._selected].output(live)
            # A direct write can be refused here without another snapshot.
            self._publish_explanations(ctx, self._selected)
        return live

    def _read_setpoints(self, ctx: SequenceContext, channel: dict, name: str) -> None:
        # A missing reading cannot supersede a warning. A write to
        # that setting makes its old number obsolete even if the new
        # one is unreadable. The snapshot always reports this read.
        seen = self._readings[name]
        channel["volts_set"] = _number(ctx.query("source.voltage"))
        if (
            channel["volts_set"] is not None
            or (name, "volts") in self._setting_readbacks
        ):
            seen.volts = channel["volts_set"]
            seen.volts_mode = self._combine
        self._setting_readbacks.discard((name, "volts"))
        channel["amps_set"] = _number(ctx.query("source.current"))
        if channel["amps_set"] is not None or (name, "amps") in self._setting_readbacks:
            seen.amps = channel["amps_set"]
            seen.amps_mode = self._combine
            seen.possible_amps = None
        self._setting_readbacks.discard((name, "amps"))

    def _read_settings(
        self,
        ctx: SequenceContext,
        master: bool | None,
        channel: dict[str, Any],
        name: str,
        *,
        output_only: bool = False,
        read_cap: bool = True,
    ) -> None:
        """Fill ``channel`` from the selected channel, ``name``'s, readings, as they
        come; then note whether it was seen live (``_saw``). With output_only,
        read just the output and timer, leaving setpoints and caps alone."""
        seen = self._readings[name]
        if not output_only:
            self._read_setpoints(ctx, channel, name)
        channel["enabled"] = _bit(ctx.query("output.enable"))
        channel["channel_output"] = _bit(ctx.query("channel.output"))
        channel["live"] = live_verdict(
            master, channel["enabled"], channel["channel_output"]
        )
        if channel["live"] == "off":  # every bit read
            channel["live"], _ = self._switch_verdict(name, master, channel)
        seen.output(channel["live"])
        if not output_only and read_cap:
            self._read_cap(ctx, name, channel)
        channel["timer_on"] = _bit(ctx.query("output.timer"))
        channel["timer_s"] = _number(ctx.query("output.timer.delay"))
        self._saw(ctx, name, channel["live"], channel["timer_on"])

    def _switch_verdict(
        self, name: str, master: bool | None, channel: dict[str, Any]
    ) -> tuple[OutputState, str]:
        """``off_verdict`` on ``name``. CH1 and CH2 are off only by the master while
        they are joined, or may be."""
        state, why = off_verdict(master, channel["enabled"], channel["channel_output"])
        if (
            state == "off"
            and master is not False
            and name in COMBINED_CHANNELS
            and self._may_be_paired()
        ):
            return (
                "unknown",
                "CH1 and CH2 may be joined, and the master didn't read off",
            )
        return state, why

    @contextmanager
    def _read_selected(
        self, ctx: SequenceContext, channels: list[str]
    ) -> Iterator[dict]:
        """Publish the new readings even if selection or a later query fails.
        Keep the snapshot private until the caller finishes filling it."""
        snap = self._framed()
        try:
            snap["master"] = master = _bit(ctx.query("output.state"))
            pair = self._combination()
            for name in channels:
                self._select(ctx, name)
                channel = snap["channels"][name]
                if pair and name in pair.members:
                    # Limits work checks the pair's setpoints, never member caps.
                    self._read_settings(ctx, master, channel, name, read_cap=False)
                else:
                    self._read_settings(ctx, master, channel, name)
            yield snap
        finally:
            self._store(ctx, snap)

    def _read_channels(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        master: bool | None,
        *,
        recovering: bool = False,
    ) -> None:
        for name in self.layout.channels:
            if name == "CH2" and (
                self._combine in PAIRED_MODES
                or (self._leaving_mode is ctx and self._may_be_paired())
            ):
                continue  # it has no independent selection (bench 2026-12-11 16:23Z)
            try:
                self._select(ctx, name)
            except ToolError as e:
                if not (recovering and name == "CH2" and self._may_be_paired()):
                    raise
                # An unreadable mode can hide the same ignored selection. Keep
                # the sign of local mode and leave CH2 blank in the fresh snapshot.
                ctx.note(f"After the clear CH2 remains unknown. {e.what}")
                continue
            self._read_settings(ctx, master, snap["channels"][name], name)

    def _read_state(
        self, ctx: SequenceContext, snap: dict[str, Any], *, posetup: bool = False
    ) -> None:
        """Fill ``snap``: the master, the combine mode begin_write read, POSetup if
        asked, and every channel's settings, each with a verified selection."""
        snap["selected"] = self._found_selection
        snap["combine"] = self._combine
        snap["master"] = master = _bit(ctx.query("output.state"))
        if posetup:
            snap["posetup"] = _word(ctx.query("system.posetup"))
        self._read_channels(ctx, snap, master)

    def _combined_states(self, snap: dict) -> Iterator[tuple[Combination, OutputState]]:
        """The active carrier can prove on. Only all members can prove off."""
        active = combination_for(self.layout, snap["combine"])
        channels = snap["channels"]
        for pair in self.layout.combinations:
            if pair == active and channels[pair.carrier]["live"] == "on":
                state = "on"
            elif all(channels[name]["live"] == "off" for name in pair.members):
                state = "off"
            else:
                state = "unknown"
            yield pair, state

    def unused_outputs(self, snapshot: dict | None) -> Collection[str]:
        """Each pair that isn't combined, and the members of the one that is."""
        combine = (snapshot or {}).get("combine")
        if combine is None:  # unread: each of them may be in use
            return ()
        active = combination_for(self.layout, combine)
        pairs = {p.output for p in self.layout.combinations if p != active}
        return pairs | ({*active.members} if active else set())

    def _output_reading(self, snap: dict, name: str) -> dict:
        """A combined output has its carrier's settings and the pair's verdict."""
        pair = combination_named(self.layout, name)
        if pair is None:
            return snap["channels"][name]
        return snap["channels"][pair.carrier] | {
            "live": dict(self._combined_states(snap))[pair]
        }

    def _store(self, ctx: SequenceContext, snap: dict[str, Any] | None) -> None:
        """Make ``snap`` the unit's snapshot; drop each channel seen off from
        ``turned_on_by``. Both are replaced, never changed, so a reader on another
        thread never sees one change.

        A sequence starts its snapshot once ``begin_write`` has passed, and stores
        it however it ends, with whatever it couldn't read unknown. One that stopped
        before (None) has read and written nothing on a channel, so the unit's last
        snapshot stands."""
        if snap is None:
            if self._turning_off is ctx:
                # Entry failed before verification could replace old advice.
                # The stop has already failed on its own terms.
                try:
                    self._distrust_output(ctx)
                except Exception:  # noqa: BLE001 - preserve the stop failure
                    self._invalidate_notices(ctx)
            return
        snap["observed_at"] = time.time()
        snap["voltage_lines"] = self._voltage_lines(snap)
        # Keep the physical readings separate for cap work and tool readbacks.
        combined: dict[str, dict[str, Any]] = {}
        for pair, live in self._combined_states(snap):
            combined[pair.output] = {"live": live}
            if live == "on":
                carrier = snap["channels"][pair.carrier]
                combined[pair.output] |= {
                    name: carrier[name] for name in ("timer_on", "timer_s")
                }
        ctx.unit.snapshot = snap | {"channels": snap["channels"] | combined}
        ctx.unit.snapshot_at = snap["observed_at"]
        ctx.unit.read_outputs(
            {name: c["live"] for name, c in ctx.unit.snapshot["channels"].items()}
        )
        stopped = self._turning_off is ctx
        if not stopped:
            # A blank channel (e.g. CH2 in series) has no off verdict. A
            # populated one can predate a later live check during installation.
            for name, channel in snap["channels"].items():
                if channel["live"] == "unknown":
                    self._readings[name].output("unknown")
            self._publish_explanations(ctx, setup=self._connecting is ctx)
        off = {
            ch for ch, c in ctx.unit.snapshot["channels"].items() if c["live"] == "off"
        }
        if off & ctx.unit.turned_on_by.keys():
            ctx.unit.turned_on_by = {
                ch: op for ch, op in ctx.unit.turned_on_by.items() if ch not in off
            }
        if stopped:
            # Keep even a broken notice record out of the verification
            # loop and out of the stop's result.
            try:
                if ctx.unit.generation != self._notice_generation:
                    self._reset_cap_readings(ctx)
                for name, channel in snap["channels"].items():
                    seen = self._readings[name]
                    seen.output(channel["live"])
                    # A channel the check didn't reach is unknown even when
                    # the master contradicts a previous live skip.
                    if channel["live"] == "unknown" and snap["master"] is False:
                        seen.control(False)
                self._publish_explanations(ctx)
            except Exception:  # noqa: BLE001 - only notice bookkeeping
                self._invalidate_notices(ctx)
                ctx.note("could not update supply notices after the stop")

    def _note_setup_for_lower(self, ctx: SequenceContext, text: str) -> None:
        """Report setup on the lower that ran it, even on a refusal or if the
        same notice already stands from a previous connection. The worker sets
        busy to the submitted tool name before running setup."""
        if (
            self._connecting is ctx
            and ctx.unit.busy == f"{self.unit.name}_limits_lower"
        ):
            ctx.note(f"During connection setup, {text}")

    def _notice(self, ctx: SequenceContext, text: str) -> None:
        """A standing report for status and bench_status, once: the records of
        changes, which stay for the life of the service."""
        ctx.edit_notices(
            lambda notices: notices if text in notices else [*notices, text]
        )
        self._note_setup_for_lower(ctx, text)

    def _condition(
        self,
        ctx: SequenceContext,
        key: str,
        text: str,
    ) -> None:
        """A notice about a condition, standing until ``_clear(key)``; a new text for
        the same key replaces the old. The list is replaced, never changed."""
        old = self._conditions.get(key)
        self._conditions[key] = text

        def edit(notices: list[str]) -> list[str]:
            if old is not None and old != text and old in notices:
                notices.remove(old)
            if text not in notices:
                notices.append(text)
            return notices

        ctx.edit_notices(edit)
        # A provisional target can change during this very lower. Report
        # setup's changes and explanations, without copying a stale target.
        if not key.startswith("cap-target:"):
            self._note_setup_for_lower(ctx, text)

    def _clear(self, ctx: SequenceContext, key: str) -> None:
        """Withdraw the condition notice ``key``, if it stands: its condition cleared."""
        old = self._conditions.pop(key, None)
        if old is not None:
            ctx.edit_notices(lambda notices: [n for n in notices if n != old])

    def _stored_policy(self, ctx: SequenceContext, name: str) -> ChannelPolicy:
        units = ctx.frozen_limit_units
        source = self._unfinished_unit or (units[1] if units else self.unit)
        return self._read_policy(source, name)

    def _cap_notice_bound(self, ctx: SequenceContext, name: str) -> float | None:
        """The cap actually requested, which can differ from the file's
        standing target after an unfinished rename."""
        if ctx.bench_frozen:
            connect = self._connect_cap_targets(ctx).get(name)
            lower = self._frozen_lower_caps.get(name)
            if connect is None:
                return lower
            return connect if lower is None else min(connect, lower)
        policy = self._stored_policy(ctx, name)
        if policy["supply_volts_cap"] is True:
            return self.resolve(name, policy).volts
        return None

    def _installed_notice(
        self, ctx: SequenceContext, name: str, cap: float, text: str
    ) -> None:
        seen = self._readings[name]
        seen.installed = cap
        if text not in seen.reports:
            seen.reports += (text,)
        self._publish_explanations(ctx, name)

    def _kept_cap_notice(
        self,
        ctx: SequenceContext,
        name: str,
        cap: float,
        bound: float,
        *,
        step_policy: ChannelPolicy | None,
    ) -> str:
        line = (
            f"{name} cap {cap} V on {self._name(ctx)} is tighter than the bench file's"
            f" {bound} V"
        )
        if step_policy is not None:
            return (
                line
                + ", so it was kept; "
                + self._raised_cap_step(name, cap, True, step_policy, step_policy)
            )
        return line + "; kept"

    def _pair_read_off(self, snap: dict | None, pair: Combination) -> bool:
        """For notices, require the master and both members off. Status can't
        select CH2 and the carrier alone can't prove the pair off."""
        return bool(
            snap
            and combination_for(self.layout, snap["combine"]) == pair
            and snap["master"] is False
            and all(snap["channels"][name]["live"] == "off" for name in pair.members)
        )

    def _explanations(self, ctx: SequenceContext, name: str) -> dict[str, str]:
        """Derive this channel's entire standing explanation from its own
        readings and the current policy. The target has separate ownership:
        only _cap_target sees fresh pairs and deferred lowers."""
        seen = self._readings[name]
        # Advice follows the running limits shown by status. A frozen
        # service can have a different stored policy for cap targets.
        unit = self.unit.name
        lines = {}
        back = seen.handed_back
        stale = seen.live_before_local or (back is not None and back is not ctx)
        live = "unknown" if stale else seen.live
        key = f"high-voltage:{name}"
        judged = output_for(self.layout, name, seen.volts_mode)
        line = self.high_voltage_v(judged)
        if seen.volts is not None and crosses(seen.volts, line):
            said = f"{self._shown(judged)} is set to {above_line(seen.volts, line)}"
            self._neutral_advice[key] = f"{said} (output unknown)"
            state = live
            if judged != name and live == "off":
                pair = combination_for(self.layout, seen.volts_mode)
                if not pair or not self._pair_read_off(ctx.unit.snapshot, pair):
                    state = "unknown"
            lines[key] = f"{said} (output {state})"
        else:
            self._neutral_advice.pop(key, None)

        for quantity, symbol in _QUANTITIES:
            key = f"above-limit:{name}:{quantity}"
            value = getattr(seen, quantity)
            mode = getattr(seen, f"{quantity}_mode")
            judged = output_for(self.layout, name, mode)
            policy = self.policy(judged)
            limit = self.resolve(judged, policy)
            most = getattr(limit, quantity)
            if value is None or value <= most:
                self._neutral_advice.pop(key, None)
                continue
            bound = "rating" if policy[quantity] == NONE else "limit"
            said = (
                f"{self._shown(judged)}'s setpoint, {value:g} {symbol}, is above its {bound},"
                f" {most:g} {symbol}"
            )
            advice = f": its output state is unknown; check {unit}_status"
            self._neutral_advice[key] = said + advice
            if live == "on":
                advice = (
                    f", while it is on: lower it ({unit}_set_live) or turn it"
                    f" off ({unit}_output_off)"
                )
            elif live == "off":
                advice = (
                    f": {unit}_output_on refuses {judged} until it is lowered"
                    f" ({unit}_configure)"
                )
            lines[key] = said + advice

        possible = seen.possible_amps
        key = f"above-limit:{name}:possible-amps"
        self._neutral_advice.pop(key, None)
        if possible is not None:
            judged = output_for(self.layout, name, seen.possible_amps_mode)
            policy = self.policy(judged)
            limit = self.resolve(judged, policy)
            if possible > limit.amps and (
                possible != seen.amps or seen.possible_amps_mode != seen.amps_mode
            ):
                bound = "rating" if policy["amps"] == NONE else "limit"
                lines[key] = self._neutral_advice[key] = (
                    f"CURRENT? read {possible:g} A after a panel takeover. If"
                    f" {self._shown(judged)} was still selected, this exceeds its"
                    f" {bound} of {limit.amps:g} A."
                    f" Check {unit}_status for the channel and output state"
                )

        cap, active = seen.cap, seen.active
        if active and cap == seen.installed:
            for i, report in enumerate(seen.reports):
                lines[f"cap-installed:{name}:{i}"] = report
        bound = self._cap_notice_bound(ctx, name)
        if bound is None:
            return lines
        if active and cap is not None and cap < cap_volts(bound):
            step = self._stored_policy(ctx, name) if seen.kept_by_raise else None
            lines[f"cap-kept:{name}"] = self._kept_cap_notice(
                ctx, name, cap, bound, step_policy=step
            )

        key = f"cap-skipped:{name}"
        # A frozen connect can still be waiting after a pair confirms
        # the file's looser target, or when the file dropped management.
        pending = (
            not _cap_installed(cap, active, bound)
            if ctx.bench_frozen
            else f"cap-target:{name}" in self._conditions
        )
        if (attempt := seen.standing_attempt(pending)) is not None:
            lines[key] = attempt.detail
        elif pending and (reason := self._skip_reason(ctx, name)):
            lines[key] = reason
        return lines

    def _skip_reason(self, ctx: SequenceContext, name: str) -> str | None:
        """Describe an actual skip for either a result or a standing line."""
        seen = self._readings[name]
        skip = seen.skip
        # A later connect can skip its own, looser cap for a different
        # reason. Only a fresh live verdict can speak for the lower again.
        if seen.last_on and (
            seen.frozen_lower_waits or (skip and skip.reason in ("on", "unknown"))
        ):
            return f"{name} is on: its cap isn't installed until it's off"
        if skip is None:
            return None
        later = "it is installed at the next connection or output_on"
        when = " at connect" if skip.at_connect else ""
        if skip.reason == "mode" and skip.mode == self._mode_reply:
            return (
                f"{name}'s cap wasn't installed{when}"
                f" ({self._combine_read_text(ctx, skip.mode)}, not NONE"
                f" (independent)); {later}"
            )
        elif skip.reason == "unknown" and seen.live == "unknown":
            return (
                f"{name}'s cap wasn't installed{when} (its state was unknown: its"
                f" readings were missing or contradicted each other); {later}"
            )
        elif skip.reason == "unread":
            return (
                f"{name}'s cap couldn't be read, so it wasn't written: writing it could"
                " loosen it"
            )
        return None

    def _publish_explanations(
        self, ctx: SequenceContext, channel: str | None = None, *, setup: bool = False
    ) -> None:
        """Replace just the derived lines in one worker edit. Preserve other
        writers' notices and report setup once even if its facts are unchanged."""
        names = (channel,) if channel else self.layout.channels
        current = {
            key: line
            for name in names
            for key, line in self._explanations(ctx, name).items()
        }
        self._replace_explanations(ctx, names, current)
        if setup:
            for key, line in current.items():
                if not key.startswith("cap-installed:"):
                    self._note_setup_for_lower(ctx, line)

    def _replace_explanations(
        self,
        ctx: SequenceContext,
        names: tuple[str, ...],
        current: dict[str, str],
        *,
        advice_only: bool = False,
    ) -> None:
        prefixes = ("above-limit:", "high-voltage:")
        if not advice_only:
            prefixes += ("cap-kept:", "cap-installed:", "cap-skipped:")
        previous = {
            key: line
            for key, line in self._conditions.items()
            if key.startswith(prefixes) and key.split(":")[1] in names
        }
        if previous != current:
            for key in previous:
                del self._conditions[key]
            self._conditions.update(current)

            def edit(notices: list[str]) -> list[str]:
                kept = [n for n in notices if n not in previous.values()]
                return kept + [n for n in current.values() if n not in kept]

            ctx.edit_notices(edit)

    def _no_limit(self, channel: str) -> str | None:
        """The warning for ``channel``'s quantities whose limit is "none" (§7.3),
        naming the rating that alone bounds each, or None if each has a number."""
        return unlimited(channel, self.policy(channel), self.layout.rating(channel))

    def limit_notices(self) -> list[str]:
        """Each channel's line for a quantity whose limit is "none" (§7.3), from the
        policy in force: it stands whether or not the 2230 was ever read."""
        return [
            text
            for name in self.unit.limits
            if (text := self._no_limit(name)) is not None
        ]

    # Hooks the worker calls

    def replace_unit(self, unit: UnitConfig) -> None:
        """Keep standing targets current while the limits record is written."""
        previous = self.unit
        super().replace_unit(unit)
        ctx = self._framing
        if ctx is None:
            return
        # The policy is visible to bench_status now. The normal refresh
        # after commit will also handle a freeze or a refused swap.
        try:
            for name in self.layout.channels:
                old = self._read_policy(previous, name)
                new = self.policy(name)
                if any(old[k] != new[k] for k in ("volts", "supply_volts_cap")):
                    self._cap_target(ctx, name, policy_changed=True)
        except Exception:  # noqa: BLE001 - notices must not interrupt publication
            ctx.note("could not refresh cap targets during publication")

    def _invalidate_notices(self, ctx: SequenceContext) -> None:
        """Drop cached claims without consulting any channel evidence.
        Even a damaged cache must never prevent identity or mask a stop."""
        try:
            self._replace_explanations(ctx, self.layout.channels, self._neutral_advice)
            for name in self.layout.channels:
                policy = self._stored_policy(ctx, name)
                if policy["supply_volts_cap"] is True:
                    self._pending_target(ctx, name, self.resolve(name, policy).volts)
        except Exception:  # noqa: BLE001 - only notice bookkeeping
            ctx.note("could not invalidate cached supply notices")

    def identify(self, ctx: SequenceContext) -> Identity:
        """A stop can be the first call and bypass setup. Withdraw the
        previous connection's evidence even while identification waits."""
        if ctx.unit.generation != self._notice_generation:
            # Invalidate only the public cache. Do not consult the channel
            # records or derive explanations in front of a possible stop.
            self._mode_reply = self._direct_query = None
            self._invalidate_notices(ctx)
        return super().identify(ctx)

    def on_connect(self, ctx: SequenceContext) -> None:
        """A connection generation's protective set-up (brief: on_connect).

        Takes stock and installs caps only where the bench file asks for one, the
        cap only tightens, and the channel reads off. Drains the error queue and records
        each change in the unit's notices. Never sends any OUTPUT:PON form (ruling
        R26) or a POSetup setting, and gives no standing power-on notice (ruling
        R45): the supply powers up with its outputs off only while Output Recall is
        off, which nothing remote reads, so a channel it finds on is reported found
        on, and the Output Recall note comes once per connection instead
        (``connection_notes``).

        While the service is frozen, the caps it installs are
        ``_connect_cap_targets``: after this unit's bench-file change was renamed
        but didn't finish, the renamed policy's managed caps, each no looser than
        the previous policy's where that managed the channel too; after a refused
        swap, or when another unit's change froze the service, the running
        policy's. A cap is never turned off or loosened while frozen.

        It fails only on a transport fault (ruling R36(a)). SAFE-priority turn-offs
        (supply_output_off and bench_safe) skip this set-up once identity is
        verified. The worker refuses other writes if set-up fails. A combined
        mode, a channel whose state is unknown, a cap it can't read or install,
        or any other refusal skips what it affects, with a notice that
        stands until a later reading shows the condition cleared. The writes that
        depend on them refuse on their own (configure, check_limits, output_on).

        **On a unit the user took back** (``ctx.taken_back``, or a takeover its own
        check finds; final review F13, backlog 3) it only reads
        (``_take_stock_in_local``): no SYSTEM:REMOTE, no cap, nothing set. The caps
        wait for the re-check that runs it again before the first write once the
        user approves bench_reclaim. Its notice says they wait for the first write
        once the unit isn't taken back, not for bench_reclaim: it stands until that
        write, past the reclaim, and a reconnect in between makes it again.
        """
        self._connecting = ctx
        try:
            self._check_protections(ctx)
        finally:
            self._connecting = None

    def _check_protections(self, ctx: SequenceContext) -> None:
        self._clear(ctx, "connect")
        if ctx.taken_back or not self._set_up(ctx):
            self._take_stock_in_local(ctx)

    def _set_up(self, ctx: SequenceContext) -> bool:
        """on_connect's set-up (its docstring). Returns False when its takeover check
        found the panel the user's, or its remote proof failed on a unit taken back
        in its framing: it stopped there, before its readings and any cap."""
        self._pending_cap_notices(ctx)
        frozen = ctx.bench_frozen
        snap = None
        try:
            # Framed as turning off: a combined mode is reported, not refused.
            with self.write_sequence(ctx, turning_off=True) as found:
                snap = _blank(self.layout.channels)
                if found:
                    self._condition(
                        ctx,
                        "connect-errors",
                        f"on connecting, {self._name(ctx)}'s error queue held: "
                        + "; ".join(found),
                    )
                snap["selected"] = self._found_selection
                snap["combine"] = self._combine
                snap["master"] = master = _bit(ctx.query("output.state"))
                snap["posetup"] = _word(ctx.query("system.posetup"))
                for name in self.layout.channels:
                    try:
                        self._select(ctx, name)
                        self._read_settings(ctx, master, snap["channels"][name], name)
                    except ToolError:
                        snap["channels"][name] = _blank_channel()  # unknown
                if frozen:
                    for name, bench in self._connect_cap_targets(ctx).items():
                        self._install_cap(ctx, name, snap, bench)
                for name in () if frozen else self.layout.channels:
                    if self._managed(name):
                        self._install_cap(ctx, name, snap, self.ceilings(name).volts)
                errors = self._drain_errors(ctx)
                if errors:
                    self._condition(
                        ctx,
                        "cap-errors",
                        f"installing {self._name(ctx)}'s caps left in its error queue: "
                        + "; ".join(errors),
                    )
        except ToolError as e:
            if snap is None and ctx.taken_back:
                return False
            self._condition(
                ctx,
                "connect",
                f"on connecting, {self._name(ctx)}'s protections weren't all checked: {e.what};"
                f" any cap not installed waits for the next connection; {STILL_OFF}",
            )
        finally:
            self._store(ctx, snap)
        return True

    def _connect_cap_targets(self, ctx: SequenceContext) -> dict[str, float]:
        """The caps a connect installs, by channel, with their bounds: the running
        policy's managed caps; or, once this unit's bench-file change was renamed
        but didn't finish and the running driver accepted the renamed policy, that
        policy's managed caps, each no looser than the previous policy's where that
        managed the channel too."""
        units = ctx.frozen_limit_units
        if units is None:
            return {
                name: self.ceilings(name).volts
                for name in self.layout.channels
                if self._managed(name)
            }
        old, new = units
        targets = {}
        for name in self.layout.channels:
            policy = self._read_policy(new, name)
            if policy["supply_volts_cap"] is not True:
                continue
            bound = self.resolve(name, policy).volts
            previous = self._read_policy(old, name)
            if previous["supply_volts_cap"] is True:
                bound = min(bound, self.resolve(name, previous).volts)
            targets[name] = bound
        return targets

    def _pending_cap_notices(self, ctx: SequenceContext) -> None:
        """Publish every stored target before setup's first I/O."""
        self._mode_reply = None
        self._direct_query = None
        self._reset_cap_readings(ctx)
        for name in self.layout.channels:
            self._cap_target(ctx, name)
        self._publish_explanations(ctx)

    def _reset_cap_readings(self, ctx: SequenceContext) -> None:
        for name in self.layout.channels:
            seen = self._readings.get(name)
            if not isinstance(seen, _CapReadings):
                self._readings[name] = _CapReadings()
                continue
            seen.cap = seen.active = None
            seen.live = "unknown"
            seen.last_on = False
            # Reconnecting says nothing about a previously excessive
            # setting. Its warning survives, with no output verdict.
            seen.skip = None
            seen.attempt = None
        self._notice_generation = ctx.unit.generation

    def _cap_target(
        self,
        ctx: SequenceContext,
        name: str,
        cap: float | None = None,
        active: bool | None = None,
        *,
        policy_changed: bool = False,
    ) -> None:
        """Only a fresh pair can discharge a stored target. Never use _store:
        a snapshot can carry earlier settings or a partial write. Keep the
        original line across connections while the target stays the same."""
        key = f"cap-target:{name}"
        policy = self._stored_policy(ctx, name)
        seen = self._readings[name]
        if policy["supply_volts_cap"] is not True:
            self._member_caps_due.discard(name)
            seen.policy_changed(None)
            self._clear(ctx, key)
            return
        # Report the file's limit, even when _connect_cap_targets installs
        # the tighter of two limits after an unfinished rename.
        limit = self.resolve(name, policy).volts
        if policy_changed:
            seen.policy_changed(limit)
        if _cap_installed(cap, active, limit):
            self._clear(ctx, key)
            return
        self._pending_target(ctx, name, limit, replace=policy_changed)

    def _pending_target(
        self, ctx: SequenceContext, name: str, limit: float, *, replace: bool = False
    ) -> None:
        key = f"cap-target:{name}"
        if not replace and key in self._conditions:
            return  # preserve the lower's exact deferred explanation
        when = "Beamfind can retry at the next connection or output_on"
        if ctx.taken_back:
            when = (
                "Before the first write once the supply is no longer taken back, Beamfind"
                f" will re-check the cap and install it if needed and safe. {when}"
            )
        self._target_sources[key] = ctx
        # Match the lower and the safety oracle. Digits beyond six
        # significant figures are below the supply's voltage resolution.
        self._condition(
            ctx,
            key,
            f"{name}'s cap isn't confirmed. {when}. The target for {name} is {limit:g} V",
        )

    @staticmethod
    def _cap_io_started(ctx: SequenceContext, before: int) -> bool:
        """The worker counts completed sends and retains an interrupted
        transfer in flight. Its optional command list is populated earlier,
        before validation and the deadline check, so cannot prove a send."""
        if ctx._sends_returned != before:
            return True
        if ctx._in_flight is None:
            return False
        # USBTMC records the command after setting the timeout and before
        # calling port.write. A different command proves this send did not
        # reach the port. A match (even a repeat) remains ambiguous.
        transport = ctx.transport
        return (
            type(transport) is not UsbtmcTransport
            or transport._command == ctx._in_flight
        )

    def _read_cap(self, ctx: SequenceContext, name: str, channel: dict) -> None:
        """Read the selected channel's pair, including partial results on failure."""
        channel["vlimit"] = channel["vlimit_on"] = None
        before = ctx._sends_returned
        try:
            channel["vlimit"] = _number(ctx.query("voltage.limit"))
            self._cap_value(ctx, name, channel["vlimit"])
            channel["vlimit_on"] = _bit(ctx.query("voltage.limit.state"))
        finally:
            if self._cap_io_started(ctx, before):
                self._cap_pair(ctx, name, channel)

    def _cap_value(self, ctx: SequenceContext, name: str, cap: float | None) -> None:
        """A contradictory value counts even while the state reply is pending."""
        seen = self._readings[name]
        if name in COMBINED_CHANNELS and self._combine != "NONE":
            cap = None
        if cap is not None and cap == seen.cap:
            return
        seen.reading(cap, None, self._cap_notice_bound(ctx, name))
        stored = self.resolve(name, self._stored_policy(ctx, name)).volts
        if cap is None or cap > stored:
            self._cap_target(ctx, name)
        self._publish_explanations(ctx, name)

    def _cap_pair(self, ctx: SequenceContext, name: str, channel: dict) -> None:
        cap, active = channel["vlimit"], channel["vlimit_on"]
        seen = self._readings[name]
        bound = self._cap_notice_bound(ctx, name)
        if name in COMBINED_CHANNELS and self._combine != "NONE":
            # A paired carrier's cap is the combined output's (in series the
            # members' sum), never the member cap Beamfind installs: kept apart
            # from its confirmation until the mode reads NONE (Task 3 review).
            seen.reading(None, None, bound)
            self._cap_target(ctx, name)
            self._publish_explanations(ctx, name)
            return
        seen.reading(cap, active, bound)
        if cap is not None and active is not None:
            seen.pairs += 1
            if bound is not None and _cap_installed(cap, active, bound):
                self._member_caps_due.discard(name)
                seen.confirmed = seen.pairs
                seen.skip = None
                seen.frozen_lower_waits = False
        self._cap_target(ctx, name, cap, active)
        self._publish_explanations(ctx, name)

    def _take_stock_in_local(self, ctx: SequenceContext) -> None:
        """on_connect on a unit the user took back (final review F13, backlog 3): it
        reads only what the 2230 answers in local mode (Task 30's local-queries run,
        bench 2026-12-11 16:17Z) and sets nothing, so the panel stays the user's.
        Local mode refuses a selection, so only the panel's own channel is
        read. CH2 stays unknown if it may be paired. The generic notice stands
        until the next on_connect. Each target stays until confirmed or no
        longer requested."""
        self._pending_cap_notices(ctx)
        # Frozen or not, the caps weren't checked, whether or not the reading below
        # fails, so this is said first. This notice stands until the next
        # on_connect, including one in bench_reclaim. The takeover's own notice
        # says whether reclaim is needed.
        self._condition(
            ctx,
            "connect",
            f"on connecting, {self._name(ctx)} was only read: it had been taken back,"
            " and no write had re-checked it since, so its caps weren't checked."
            " Before the first write once it is no longer taken back, Beamfind checks"
            " the caps and installs them only where the bench file asks and doing so"
            " tightens the cap",
        )
        snap = _blank(self.layout.channels)
        try:
            snap["master"] = master = _bit(ctx.query("output.state"))
            snap["combine"] = self.read_mode(ctx)
            snap["posetup"] = _word(ctx.query("system.posetup"))
            selected = ctx.query("instrument.select").strip()
            if selected in self.layout.channels:
                snap["selected"] = selected
                # The panel can name CH2 even when it has no independent state
                # bits. Local setup has no ALL voltage to prove it off.
                if selected == "CH2" and self._may_be_paired():
                    return
                self._read_settings(ctx, master, snap["channels"][selected], selected)
        finally:
            self._store(ctx, snap)

    def _install_cap(
        self,
        ctx: SequenceContext,
        name: str,
        snap: dict[str, Any],
        target: float,
    ) -> str | None:
        """Install ``name``'s cap if that only tightens it and the channel reads off;
        otherwise leave it, with a notice saying why (ruling R36(a)). The cap is the
        bench limit floored to the 2230's resolution (``cap_volts``, F20). After an
        unfinished rename, even the stored value of a disabled cap can only tighten.
        Return the notice of a setpoint the cap lowered, if any (the lower's result
        says it too)."""
        channel = snap["channels"][name]
        bench = target
        limit = cap_volts(bench)
        cap, cap_on = channel["vlimit"], channel["vlimit_on"]
        if ctx.bench_frozen and cap_on is False and cap is not None:
            limit = min(limit, cap_volts(cap))
        seen = self._readings[name]
        seen.attempt = None
        seen.skip = None
        at_connect = self._connecting is ctx
        if cap_on is True and cap is not None and cap <= limit:
            return
        if self._combine != "NONE" and (
            at_connect or name not in usable_outputs(self.layout, self._combine)
        ):
            seen.skip = _CapSkip("mode", at_connect, self._combine_reply)
            return
        if channel["live"] != "off":
            seen.skip = _CapSkip(channel["live"], at_connect)
            return
        if cap is None or cap_on is None:
            seen.skip = _CapSkip("unread", at_connect)
            return
        # Read the channel's state again just before writing (Design 9.1).
        try:
            self._select(ctx, name)
        except ToolError as e:
            self._read_again(snap, name, "unknown", _bit(ctx.query("output.state")))
            seen.failed(f"{name}'s cap isn't installed: {e.what}")
            return
        master = _bit(ctx.query("output.state"))
        live = self._channel_live(ctx, master)
        self._read_again(snap, name, live, master)
        if live != "off":
            seen.skip = _CapSkip(live, at_connect)
            return
        try:
            lowered = self._write_cap_read_setpoint(
                ctx, name, channel, limit, master, bench
            )
        except ToolError as e:
            refused = isinstance(e, _CapEnableRefused)
            if refused:
                self._read_again(snap, name, e.live, e.master)
            seen.failed(e.what, e.live if refused else None)
            return None
        self._notice(
            ctx,
            f"{name} cap {_cap_text(cap, cap_on)} → {_cap_text(channel['vlimit'], True)}",
        )
        return lowered

    @staticmethod
    def _read_again(
        snap: dict[str, Any], name: str, live: OutputState, master: bool | None
    ) -> None:
        """``name``'s switches were read again: ``snap`` takes that for the earlier
        reading, so nothing later in the call goes by it. If the master doesn't read
        as it did, no other output's off stands either, unless it is off now: then
        they are off by it."""
        changed = master is not False and master != snap["master"]
        for other, channel in snap["channels"].items():
            if other == name:
                channel["live"] = live
            elif channel["live"] == "off" and changed:
                channel["live"] = "unknown"
        snap["master"] = master

    def _write_cap_read_setpoint(
        self,
        ctx: SequenceContext,
        name: str,
        channel: dict[str, Any],
        limit: float,
        master: bool | None,
        bound: float,
    ) -> str | None:
        """``_write_cap``, then the setpoint read back into ``channel``, whether the
        cap was verified or refused (ToolError): a cap that goes active below the
        setpoint lowers it to the cap (bench 2026-12-15, a channel that was off), so
        the reading from before the install doesn't stand. A setpoint it lowered is
        a notice, naming ``bound``, the limit the cap was installed for (a frozen
        connect's target, or the bench file's). Until it is read back the setpoint
        is unknown, so a fault or a deadline before the read-back leaves no stale
        value; a transport fault reads nothing more. A change seen after a cap that
        couldn't be verified isn't credited to the cap. Return the setpoint's
        notice, if any, once the cap is verified."""
        before = channel["volts_set"]
        channel["volts_set"] = None  # the cap may lower it: unknown until read
        cap, active = channel["vlimit"], channel["vlimit_on"]
        sent = ctx._sends_returned
        seen = self._readings[name]
        try:
            try:
                self._write_cap(ctx, name, channel, limit, master)
            finally:
                # A raise can start with a confirmed tighter cap. Its fresh
                # pair still holds if the value write never reached I/O.
                if not self._cap_io_started(ctx, sent):
                    seen.cap, seen.active, seen.volts = cap, active, before
                    self._cap_target(ctx, name, cap, active)
                    self._publish_explanations(ctx, name)
                else:
                    self._cap_pair(ctx, name, channel)
        except ToolError:
            try:
                self._setpoint_after_cap(
                    ctx, name, channel, before, limit, bound, installed=False
                )
            except TurnOffFirst:
                # The cap's own refusal stands, and its setpoint stays unknown;
                # the turn-off still waits, so the next optional command yields.
                pass
            raise
        return self._setpoint_after_cap(ctx, name, channel, before, limit, bound)

    def _setpoint_after_cap(
        self,
        ctx: SequenceContext,
        name: str,
        channel: dict[str, Any],
        before: float | None,
        cap: float,
        bound: float,
        *,
        installed: bool = True,
    ) -> str | None:
        """Read the selected channel's voltage setpoint after its ``cap`` was
        written, and say so if the cap lowered it: above its limit, ``bound``, or,
        where a frozen connect kept a tighter stored cap, above that cap. If the cap
        wasn't verified as ``installed``, any change seen is reported as seen, not
        as the cap's doing (the panel may have made it). Return the notice given,
        if any, for a caller whose result should say it too."""
        after = _number(ctx.query("source.voltage"))
        channel["volts_set"] = after
        self._readings[name].volts = after
        self._readings[name].volts_mode = self._combine
        self._publish_explanations(ctx, name)
        if before is None:
            return None
        if after is None:
            # Unread, but a cap verified below the setpoint lowers it (bench
            # 2026-12-15): say it may have, rather than nothing.
            if not installed or before <= cap + QUANTUM / 2:
                return None
            text = (
                f"{name}'s setpoint was {before:g} V, above the {cap:g} V cap;"
                f" installing the cap may have lowered it to {cap:g} V (its"
                " setpoint couldn't be read back)"
            )
        elif not installed:
            if abs(after - before) <= QUANTUM / 2:
                return None
            text = (
                f"{name}'s setpoint read {before:g} V before its cap was written"
                f" and {after:g} V after; the cap couldn't be verified as"
                " installed, so what changed it isn't known"
            )
        elif after >= before - QUANTUM / 2:
            return None
        else:
            above = (
                f"its {bound:g} V limit"
                if before > bound + QUANTUM / 2
                else f"the {cap:g} V cap"
            )
            text = (
                f"{name}'s setpoint was {before:g} V, above {above}; installing the"
                f" cap lowered it to {after:g} V"
            )
        self._notice(ctx, text)
        return text

    def _forget_cap_reading(self, name: str) -> None:
        """Once ``name``'s cap is written, its earlier cap reading, and its setpoint
        (which an enabled cap can lower), are obsolete: a later refresh in this
        sequence carries them as unknown until they are read again. The stored
        snapshot is shared, so replace the private copy rather than change it."""
        previous = self._limits_snapshot
        if previous is None:
            return
        channel = previous["channels"][name] | dict.fromkeys(
            ("vlimit", "vlimit_on", "volts_set")
        )
        self._limits_snapshot = previous | {
            "channels": previous["channels"] | {name: channel}
        }

    def _write_cap(
        self,
        ctx: SequenceContext,
        name: str,
        channel: dict[str, Any],
        limit: float,
        master: bool | None,
    ) -> None:
        """Write a cap on the selected, off channel, verifying its value before enabling it."""
        self._forget_cap_reading(name)
        # Once the value can change, its old state cannot confirm the new
        # value, even if the cap was already on before a raise.
        channel["vlimit"] = channel["vlimit_on"] = None
        seen = self._readings[name]
        seen.cap = seen.active = seen.volts = None
        self._cap_target(ctx, name)
        self._publish_explanations(ctx, name)
        ctx.send("voltage.limit", {"volts": limit})
        got = _number(ctx.query("voltage.limit"))
        channel["vlimit"] = got
        seen.reading(got, None, self._cap_notice_bound(ctx, name))
        self._publish_explanations(ctx, name)
        if got is None or abs(got - limit) > QUANTUM / 2:
            raise ToolError(
                f"{name}'s cap read back {_cap_text(got, channel['vlimit_on'])} after"
                f" writing {limit} V, so the cap value couldn't be verified",
                unit=self.unit.name,
                command="VOLTAGE:LIMIT",
                next_step=f"{self._master_text(master)}; {self._retry(ctx)}; {STILL_OFF}",
            )
        master = _bit(ctx.query("output.state"))
        live = channel["live"] = self._channel_live(ctx, master)
        if live != "off":
            raise _CapEnableRefused(
                live,
                master,
                f"{name}'s cap wasn't enabled because the channel reads {live}",
                unit=self.unit.name,
                command="VOLTAGE:LIMIT:STATE",
                next_step=f"{self._master_text(master)}; {STILL_OFF}",
            )
        ctx.send("voltage.limit.state", {"state": True})
        got_on = _bit(ctx.query("voltage.limit.state"))
        channel["vlimit_on"] = got_on
        if got_on is not True:
            raise ToolError(
                f"{name}'s cap read back {_cap_text(got, got_on)} after it was set to"
                f" {limit} V (on), so it may not be installed",
                unit=self.unit.name,
                command="VOLTAGE:LIMIT:STATE",
                next_step=f"{self._master_text(master)}; {self._retry(ctx)}; {STILL_OFF}",
            )

    # A raise's caps (supply_limits_raise, Design 7.2)

    def _raise_readings(
        self, ctx: SequenceContext, channels: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Each of ``channels``' off verdict (``_switch_verdict``) and cap, for a
        raise's gate and its recheck, with the voltage left there for bench_status.
        The shared snapshot read refreshes status; a requested channel's failed
        selection stops the caller (ToolError). A reading that fails is None, so
        its verdict or cap is unknown, never off."""
        readings = {}
        with self._read_selected(ctx, channels) as snap:
            self._refresh_other_outputs(ctx, channels, snap)
            for name in channels:
                channel = snap["channels"][name]
                self._measure_volts(ctx, snap, name)
                verdict, why = self._switch_verdict(name, snap["master"], channel)
                channel["live"] = verdict
                self._readings[name].output(verdict)
                self._publish_explanations(ctx, name)
                readings[name] = {
                    "verdict": verdict,
                    "why": why,
                    "vlimit": channel["vlimit"],
                    "on": channel["vlimit_on"],
                    "volts_set": channel["volts_set"],
                }
        self._limits_snapshot = snap
        return readings

    def _raise_problems(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, Mapping[str, Any]],
        before: Mapping[str, ChannelPolicy] | None = None,
        after: Mapping[str, ChannelPolicy] | None = None,
    ) -> list[str]:
        """Why a raise can't move these channels' caps: one that doesn't read off
        (on or unknown), a cap that couldn't be read, or outputs combined; and,
        given ``before`` and ``after`` (the gate and the recheck, before the
        file is written), a setpoint that the new cap would lower, or that
        couldn't be read: a cap installed below the setpoint lowers it (bench
        2026-12-15). Only where the follow would write the cap at the new limit
        ("moved"): a cap it leaves, keeps or switches off lowers nothing. Without them (after the rename) no next step is given: a
        raise again would change nothing."""
        problems = []
        gate = after is not None
        then = ": turn it off, then raise" if gate else ""
        if not readings.keys() <= set(usable_outputs(self.layout, self._combine)):
            problems.append(
                f"{self._combine_read_text(ctx, self._combine_reply)}, not NONE"
                " (independent), so no cap is moved"
            )
        for name, reading in readings.items():
            if reading["verdict"] != "off":
                problems.append(
                    f"{name} reads {reading['verdict']} on {self._name(ctx)}"
                    f" ({reading['why']}){then}"
                )
            elif reading["vlimit"] is None or reading["on"] is None:
                problems.append(
                    f"{name}'s cap couldn't be read on {self._name(ctx)}, so it"
                    " can't be moved"
                )
            if not gate:
                continue
            assert before is not None
            # Only a cap the follow would write at the new limit can lower the
            # setpoint: the follow's own rule decides (_raised_cap_move).
            move = self._raised_cap_move(
                name, reading["vlimit"], reading["on"], before[name], after[name]
            )
            if move != "moved":
                continue
            # Numbers only from the resolver: a limit may be "none" (the rating).
            target = cap_volts(self.resolve(name, after[name]).volts)
            setpoint = reading["volts_set"]
            if setpoint is None:
                problems.append(
                    f"{name}'s voltage setpoint couldn't be read on"
                    f" {self._name(ctx)}, so the raise can't check that its"
                    f" {target:g} V cap leaves the setpoint alone"
                )
            elif setpoint > target + QUANTUM / 2:
                problems.append(
                    f"{name}'s setpoint of {setpoint:g} V is above the {target:g} V"
                    " cap this raise would install, which would lower it: set it to"
                    f" {self.resolve(name, before[name]).volts:g} V or less with"
                    f" {self.unit.name}_configure, or raise it to at least"
                    f" {setpoint:g} V"
                )
        return problems

    def _raised_cap_step(
        self,
        name: str,
        cap: float | None,
        cap_on: bool | None,
        old: ChannelPolicy,
        new: ChannelPolicy,
    ) -> str:
        """What moves ``name``'s cap once a raise wrote the file but left the cap
        as it was: raising again would change nothing, so it is refused. The step
        names the calls and no partial list of what they check (each refusal says
        what it needs), and no limit it can't stand behind: a cap not read is sent
        to status for its reading, never given one. A dropped cap has no target,
        and a "none" limit is the rating: numbers come only from the resolver."""
        unit = self.unit.name
        if new["supply_volts_cap"] is not True:
            return (
                f"the bench file no longer manages {name}'s cap, so Beamfind leaves"
                " it as it is; change it at the panel if it should be off"
            )
        target = cap_volts(self.resolve(name, new).volts)
        if cap_on is False:
            return (
                f"it is installed at {target:g} V at the next connection or output_on"
            )
        calls = (
            f"with {unit}_limits_lower and {unit}_limits_raise; each says what it"
            " needs first"
        )
        if cap is None or cap_on is None:
            return (
                f"its cap reading isn't known: {unit}_status reads it; if it reads"
                f" on below {target:g} V, lower its limit to the value it reads,"
                f" then raise it again ({calls}); if it reads off, it is installed"
                f" at {target:g} V at the next connection or output_on"
            )
        to = min(cap, self.resolve(name, old).volts)
        return f"to move it, lower its limit to {to:g} V, then raise it again ({calls})"

    def _raised_cap_move(
        self,
        name: str,
        cap: float | None,
        cap_on: bool | None,
        old: ChannelPolicy,
        new: ChannelPolicy,
    ) -> str | None:
        """What a raise's follow does with a cap read as ``cap`` (``cap_on``) on a
        channel that reads off: "left" if it is off (nothing binds), "kept" if it
        is tighter than ``cap_volts`` of the old limit, else "moved" to the new
        limit or "switched off" if the new policy drops it; None if it wasn't read.
        The gate's setpoint check and the follow share it, so they can't drift."""
        if cap is None or cap_on is None:
            return None
        if cap_on is False:
            return "left"
        old_volts = self.resolve(name, old).volts  # "none" is the rating
        if cap < cap_volts(old_volts) - QUANTUM / 2:
            return "kept"
        return "moved" if new["supply_volts_cap"] is True else "switched off"

    def _unconfirmed_cap(self, name: str, policy: ChannelPolicy) -> str:
        what = "off"
        if policy["supply_volts_cap"] is True:
            what = f"at {cap_volts(self.resolve(name, policy).volts):g} V"
        return f"{name}'s cap {what} could not be confirmed"

    def _follow_raised_cap(
        self,
        ctx: SequenceContext,
        name: str,
        old: ChannelPolicy,
        new: ChannelPolicy,
        work: _CapWork | None = None,
    ) -> tuple[str, str | None, str | None]:
        """After the raise's rename, move ``name``'s managed cap to the new limit, or
        switch it off if the new policy drops it, only if it reads off now and is
        on at ``cap_volts`` of the old limit or above (``_raised_cap_move``);
        return what happened ("moved", "switched off", "kept", "left" or
        "unconfirmed"), its notice, and, for a cap left because it wasn't read,
        why, so a later reading can give the notice a step. A tighter cap is
        kept; nothing else is written. A cap whose write can't be read back is
        unconfirmed: it is at the old value or the new, each within the new limit."""
        keeps = new["supply_volts_cap"] is True
        # Numbers only from the resolver: a limit may be "none" (the rating).
        bound = self.resolve(name, new).volts
        target = cap_volts(bound) if keeps else None
        seen = self._readings[name]

        def left(
            why: str,
            cap: float | None,
            cap_on: bool | None,
            output: OutputState | None = None,
        ) -> tuple[str, str, str | None]:
            notice = self._left_cap_notice(name, why, cap, cap_on, old, new)
            unread = cap is None or cap_on is None
            if work is not None:
                work.output = output
            if keeps:
                seen.failed(notice, output, kind="stopped" if unread else "left")
            return "left", notice, (why if unread else None)

        try:
            # Its state again, just before the write (Design 9.1).
            reading = self._raise_readings(ctx, [name])[name]
        except ToolError as e:
            return left(e.what, None, None)
        cap, cap_on = reading["vlimit"], reading["on"]
        if problems := self._raise_problems(ctx, {name: reading}):
            verdict = reading["verdict"]
            return left(
                "; ".join(problems), cap, cap_on, verdict if verdict != "off" else None
            )
        move = self._raised_cap_move(name, cap, cap_on, old, new)
        if move == "left":
            # Nothing binds; the next connection or output_on installs a kept cap.
            return "left", None, None
        if move == "kept":
            if keeps:
                seen.kept_by_raise = True
                notice = self._kept_cap_notice(ctx, name, cap, bound, step_policy=new)
            else:
                step = self._raised_cap_step(name, cap, cap_on, old, new)
                notice = (
                    f"{name} cap {cap} V on {self._name(ctx)} was tighter than the bench"
                    f" file's {self._volts_text(name, old)}, so it was kept; {step}"
                )
                self._notice(ctx, notice)
            return "kept", notice, None
        # The setpoint as read just now: a cap installed below it lowers it, and
        # _write_cap_read_setpoint says so (the gate refused a setpoint above the
        # new cap; the panel can still change it since).
        channel = {
            "volts_set": reading["volts_set"],
            "vlimit": cap,
            "vlimit_on": cap_on,
        }
        if work is not None:
            work.channel = channel
        try:
            # The cap commands act on the selected channel: select it, and read it
            # off once more on that selection (as _install_cap does).
            self._select(ctx, name)
            master = _bit(ctx.query("output.state"))
            if (live := self._channel_live(ctx, master)) != "off":
                return left(
                    f"{name} reads {live} on {self._name(ctx)}", cap, cap_on, live
                )
        except ToolError as e:
            return left(e.what, cap, cap_on)
        lowered = None
        try:
            if keeps:
                lowered = self._write_cap_read_setpoint(
                    ctx, name, channel, target, master, bound
                )
            else:
                self._forget_cap_reading(name)
                ctx.send("voltage.limit.state", {"state": False})
                seen.active = None
                self._publish_explanations(ctx, name)
                if _bit(ctx.query("voltage.limit.state")) is not False:
                    raise ToolError(f"{name}'s cap didn't read back off")
                channel["vlimit_on"] = False
                seen.reading(cap, False, bound)
        except ToolError as e:
            notice = f"{self._unconfirmed_cap(name, new)}: {e.what}"
            if keeps:
                seen.failed(
                    notice, e.live if isinstance(e, _CapEnableRefused) else None
                )
            else:
                self._notice(ctx, notice)
            return "unconfirmed", notice, None
        after = _cap_text(target, True) if keeps else _cap_text(cap, False)
        notice = f"{name} cap {_cap_text(cap, cap_on)} → {after}"
        self._notice(ctx, notice)
        if lowered is not None:
            # The panel changed the setpoint since the recheck: the result says so.
            notice = f"{notice}; {lowered}"
        return ("moved" if keeps else "switched off"), notice, None

    def _volts_text(self, name: str, policy: ChannelPolicy) -> str:
        """``policy``'s voltage limit as text: its number as written, or a
        "none" with the rating it stands for."""
        if policy["volts"] == "none":
            return f"none (the {self.resolve(name, policy).volts:g} V rating)"
        return f"{policy['volts']} V"

    def _left_cap_notice(
        self,
        name: str,
        why: str,
        cap: float | None,
        cap_on: bool | None,
        old: ChannelPolicy,
        new: ChannelPolicy,
    ) -> str:
        """The notice of a cap a raise's follow left, with the step from the
        reading given. The caller keeps it standing for a managed cap while
        its reason still holds."""
        step = self._raised_cap_step(name, cap, cap_on, old, new)
        return f"{name}'s cap wasn't moved: {why}; {step}"

    def snapshot(self, ctx: SequenceContext, *, paired_off: bool = False) -> dict:
        """The master, combine, POSetup, the selection, and each channel's settings,
        read in remote, with the selection restored; also stored as the unit's. On
        its own it frames itself; inside an open write sequence it reads within it
        (``_reading``). With ``paired_off``, a paired CH2 is judged as design §8
        says (``_judge_paired_member``), measuring ALL."""
        snap = None
        try:
            with self._reading(ctx):
                snap = _blank(self.layout.channels)
                self._read_state(ctx, snap, posetup=True)
                if paired_off:
                    self._judge_paired_member(ctx, snap, measure=True)
        finally:
            self._store(ctx, snap)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        """Each channel not read off now, with why: a fresh read in remote, framed
        as ``snapshot`` is, and each channel judged as turning off judges it
        (``_switch_verdict``), so a state that can't be read counts as not off. Then
        the mode and master are read again (``_confirm_measured``), so a panel
        change during the check never passes as off. A combined output is off only
        when every member is. Stored as the unit's snapshot; if the read doesn't
        finish, every channel it had as off is stored unknown, since nothing
        confirmed it."""
        snap = None
        finished = False
        try:
            with self._reading(ctx):
                snap = _blank(self.layout.channels)
                self._read_state(ctx, snap, posetup=True)
                reasons = self._read_measured(ctx, snap, snap["master"])
                self._confirm_measured(ctx, snap, reasons)
            finished = True
        finally:
            if snap is not None and not finished:
                for channel in snap["channels"].values():
                    if channel["live"] == "off":
                        channel["live"] = "unknown"
            self._store(ctx, snap)
        return [
            f"{name} reads {snap['channels'][name]['live']} ({why})"
            for name, why in reasons.items()
            if snap["channels"][name]["live"] != "off"
        ]

    def _confirm_measured(
        self, ctx: SequenceContext, snap: dict[str, Any], reasons: dict[str, str]
    ) -> None:
        """After ``_read_measured``, before its off verdicts count: CH1 and CH2
        while joined, judged as status judges them (``_judge_paired_member``, which
        reads the mode again), then the master and the mode read again. A channel
        whose verdict rests on a master or mode that didn't read the same afterwards
        is unknown, with why in ``reasons``. A mode that isn't one the driver knows
        (``KNOWN_MODES``), before or after, counts as unreadable: two identical
        garbled replies say nothing about whether it changed."""
        was = {name: snap["channels"][name]["live"] for name in ("CH1", "CH2")}
        self._judge_paired_member(ctx, snap, measure=False)
        for name, live in was.items():
            if snap["channels"][name]["live"] != live:
                reasons[name] = (
                    f"CH1 and CH2 are joined, and the mode didn't read"
                    f" {snap['combine']} again after the measurement"
                )
        master = _bit(ctx.query("output.state"))
        mode = _combine_mode(ctx.query("instrument.combine"))
        if master is None or master != snap["master"]:
            names = list(self.layout.channels)
            why = (
                f"the master read {_shown_bit(snap['master'])} before the measurement"
                f" and {_shown_bit(master)} after it"
            )
        elif mode not in KNOWN_MODES or mode != snap["combine"]:
            names = [name for name in self.layout.channels if name in COMBINED_CHANNELS]
            why = (
                f"the mode read {_shown_mode(snap['combine'])} before the measurement"
                f" and {_shown_mode(mode)} after it"
            )
        else:
            return
        for name in names:
            channel = snap["channels"][name]
            if channel["live"] == "off":
                channel["live"] = "unknown"
                reasons[name] = why

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """Drain the error queue: until code 0 or 32 entries, noting a truncation.
        After a clear that dropped a reply, ``-410, "Query INTERRUPTED"`` is expected."""
        found = self._drain_errors(ctx)
        if self._framing is ctx and not found:
            # A direct set the 2230 took without an error makes the old number
            # of each setting it wrote obsolete, even if the snapshot after it
            # stops before reading the new one.
            self._forget_written_settings()
        return found

    def _forget_written_settings(self) -> None:
        """Retire only settings written and still awaiting readback."""
        for name, field in self._setting_readbacks:
            if isinstance(seen := self._readings.get(name), _CapReadings):
                if field == "volts":
                    seen.volts = None
                else:
                    seen.amps = None
                    seen.possible_amps = None

    watch_takes_panel = True

    def watch_read(self, app: App) -> Callable[[SequenceContext], SupplyStatus]:
        return self._status

    def idle_read(self) -> Callable[[SequenceContext], dict | None]:
        return self.idle_snapshot

    def idle_snapshot(self, ctx: SequenceContext) -> dict | None:
        """Refresh outputs like status, without the measurements, but for a joined
        pair's: CH2 has no state bits, and is judged by the master and the mode read
        again after MEASURE:VOLTAGE? ALL (design §8), optional I/O that a waiting
        turn-off goes before."""
        if ctx.remote_hold() != "free" or ctx.turn_off_waiting:
            return None
        return self.snapshot(ctx, paired_off=True)

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """After ambiguous I/O, clear only with every output verified off in this
        sequence's framing, before it returned to local (final review F5: after
        SYSTEM:LOCAL the panel is the user's), or with an identity accepted on this
        connection (R67: any row of the table, any firmware it accepts) and
        independent mode read in this sequence's remote framing, proven in remote by
        the *CLS check after it (R69, R72), and no sign of local mode since in this
        framing: a selection that didn't confirm, a -200 after the proof, or a
        failed takeover check (ruling R73). Otherwise quarantine without I/O. After
        clearing, identify and read in remote. The bench showed the live clear
        leaving the outputs unchanged on a 2230-30-1 on 1.15-1.03 (2026-12-11
        16:45Z and 16:46Z); on any other model or firmware the note says that is
        unchecked, and what it reports after the clear is what it read.

        The residual case, accepted by R73 for now and to be settled on the bench:
        between two such signs the user presses Menu, changes the combine mode at
        the panel, and a reply is lost (by itself: every query this driver sends
        answers in local mode). Recovery then clears on the framing's proven NONE,
        in a combined mode. Nothing can be sent before the clear to see it.
        On the verified-off path, the master must still read off. A successful
        read stores a fresh snapshot, leaving CH2 unknown if the mode was
        unreadable and CH2 selection didn't confirm. The worker handles a device
        lost during recovery. Other failures wedge the connection.

        It runs on the failed sequence's own context, whose end_write was skipped,
        so that sequence's framing is closed first: recovery's reads frame
        themselves, entering remote again (ruling R33)."""
        self._framing = None
        self._forget_live()  # what the 2230 did meanwhile is unknown
        # A poisoned transport skipped end_write.
        self._failed_direct_read(ctx)
        # F5: this framing's off reading, not yet ended by its SYSTEM:LOCAL; and
        # still the item's (the worker drops it with a stale connection).
        off_verified = ctx.unit.off_verified and self._off_read is ctx
        # R67: the identity accepted on this connection, the worker's record (None
        # after an *IDN? that was refused or got no reply), of any row and firmware.
        identity = ctx.unit.identity
        if not off_verified and not (
            identity is not None
            and self._combine_read == (ctx, "NONE")
            and self._local_sign is not ctx
        ):
            if ctx.unit.generation != self._notice_generation:
                self._reset_cap_readings(ctx)
            for name in self.layout.channels:
                self._cap_value(ctx, name, None)
            self._condition(
                ctx,
                "quarantine",
                QUARANTINE_NOTICE.format(
                    supply=self._name(ctx),
                    since=time.strftime("%H:%M:%S"),
                    call=ctx.unit.busy or "a call",
                ),
            )
            self._store(ctx, _blank(self.layout.channels))
            return Health.QUARANTINED
        earlier = self._found_selection
        snap = _blank(self.layout.channels)
        try:
            transport = ctx.transport
            if transport is None:
                raise ToolError("the transport isn't open", unit=self.unit.name)
            transport.clear(ctx.deadline)
            if off_verified:
                ctx.note(
                    f"recovery sent {self._name(ctx)} a USBTMC clear: every output had been"
                    " read off in this sequence"
                )
            # untested: keithley-clear-live
            elif identity.bench_checked:
                ctx.note(
                    f"recovery sent {self._name(ctx)} a USBTMC clear with outputs possibly on,"
                    " in independent mode: on this model and firmware the bench"
                    " showed that a clear leaves live outputs unchanged (2026-12-11"
                    " 16:45Z and 16:46Z)"
                )
            else:
                ctx.note(
                    f"recovery sent {self._name(ctx)} a USBTMC clear with outputs possibly on,"
                    " in independent mode: what a clear does to live outputs hasn't"
                    " been checked on this model and firmware, so the outputs"
                    " reported after it are what was read then"
                )
            # Identity before any write after the clear.
            self.identify(ctx)
            with self._reading(ctx):
                if earlier is not None:
                    self._found_selection = earlier  # put the panel's back at the end
                reply = ctx.query("output.state")
                snap["master"] = master = _bit(reply)
                if master is None or (off_verified and master):
                    expected = "0" if off_verified else "0 or 1"
                    raise ToolError(
                        f"after the clear, OUTPUT? read {reply.strip()!r},"
                        f" expected {expected}",
                        unit=self.unit.name,
                    )
                snap["combine"] = self._combine
                snap["selected"] = self._found_selection
                self._read_channels(ctx, snap, master, recovering=True)
        except DeviceGone:
            raise
        except Exception as e:  # noqa: BLE001 - report failed recovery as WEDGED
            ctx.note(f"recovery failed: {type(e).__name__}: {e}")
            self._store(ctx, _blank(self.layout.channels))
            return Health.WEDGED
        self._store(ctx, snap)
        if not off_verified:
            self._clear(ctx, "quarantine")
        return Health.OK

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        """bench_safe on a healthy unit: the master off, verified."""
        return self._turn_off(ctx, None)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """A safe stop on a quarantined or wedged unit (ledger ruling R1): a USBTMC
        clear, the identity check (which raises before any write on a mismatch),
        then the master off, verified, in remote. No on_connect and no replay.

        It also runs as bench_safe's escalation (ruling R76, D3), on the context
        whose make_safe met ambiguous I/O and whose end_write was skipped: that
        framing is closed first, as recover closes it, and its combine evidence is
        dropped, so a recovery after this route fails (its clear, say) never clears
        on a reading taken before it."""
        self._framing = None
        self._forget_combine()
        transport = ctx.transport
        if transport is None:
            raise ToolError("the transport isn't open", unit=self.unit.name)
        transport.clear(ctx.deadline)
        tool = ctx.unit.busy or "bench_safe"
        ctx.note(f"{tool} sent {self._name(ctx)} a USBTMC clear before turning it off")
        self.identify(ctx)
        named = tool == f"{self.unit.name}_output_off"
        return self._turn_off(ctx, None, advise=named, read_mode=named)

    # Channels the model lacks (design §8): the tools' schemas and the catalog name
    # CH1 to CH3, the whole family's, so a 2220 refuses CH3 at run time, before
    # anything is queued, and again at the wire, whatever sends it.

    def _lacking(self, names: Iterable[str]) -> str:
        """That a call names channels outside the layout: "it names CH3, and the 2220
        has only CH1 and CH2"."""
        return (
            f"it names {listed(names)}, and the {self.layout.model_prefix} has only"
            f" {listed(self.layout.channels)}"
        )

    def _channel_problem(self, form: Form, args: Mapping[str, Any]) -> str | None:
        """Why ``form`` with ``args`` would reach a channel the model lacks, or None:
        a channel argument that isn't one of the layout's channels or ALL, or an
        infix above the layout's channel count (every infix in this family's catalog
        numbers a channel: ISUMmary<x> under STATus:OPERation:INSTrument and
        STATus:QUEStionable:INSTrument). ``check_parsed`` and ``check_wire`` share
        it, so a direct command and the wire are judged alike."""
        channels = self.layout.channels
        named = {"channel"} | {
            arg.name for arg in form.args if arg.type is ArgType.CHANNEL
        }
        for name in sorted(named & args.keys()):
            if args[name] not in (*channels, "ALL"):
                return self._lacking([str(args[name])])
        for name in form.infix_ranges or {}:
            value = args.get(name)
            if isinstance(value, int) and value > len(channels):
                return (
                    f"its <{name}> is {value}, a channel number, and the"
                    f" {self.layout.model_prefix} has only {listed(channels)}"
                )
        return None

    def _instead(self) -> str:
        return " or ".join(self.layout.channels)

    def check_parsed(self, parsed: ParsedCommand) -> None:
        """Refuse a direct command naming a channel the model lacks, by its argument
        or its infix, as it is parsed: before it is queued, so before any framing,
        live_predicates or check_limits could select that channel."""
        problem = self._channel_problem(parsed.form, parsed.args)
        if problem is not None:
            instead = (
                " or ".join(
                    f"ISUMMARY{i}" for i in range(1, len(self.layout.channels) + 1)
                )
                if parsed.form.infix_ranges
                else self._instead()
            )
            raise ToolError(
                f"{parsed.text!r} wasn't sent: {problem}",
                unit=self.unit.name,
                command=parsed.text,
                next_step=f"nothing was sent; use {instead}; {STILL_OFF}",
            )

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """The backstop at the wire: a command naming a channel the model lacks is
        refused before it is rendered, whatever sends it (a tool, recovery, a
        selection being restored, on_connect)."""
        problem = self._channel_problem(form, args)
        if problem is not None:
            raise ToolError(
                f"{form.wire} wasn't sent: {problem}",
                unit=self.unit.name,
                next_step=STILL_OFF,
            )

    def _refuse_lacking(
        self, tool: str, named: Iterable[str], *, limits: bool = False
    ) -> None:
        """Refuse a typed tool's call that names a channel the model lacks anywhere
        in its arguments, before it is queued: one refuses the whole call. With
        ``limits``, the model's combined outputs are names it has (whether one can be
        used is the mode's question, asked in the sequence)."""
        allowed = self.layout.channels
        if limits:
            allowed += self.layout.combined_outputs
        lacking = [n for n in dict.fromkeys(named) if n not in allowed]
        if lacking:
            raise ToolError(
                f"{tool} refused: {self._lacking(lacking)}",
                unit=self.unit.name,
                next_step=f"nothing was sent; use {self._instead()}; {STILL_OFF}",
            )

    # untested: keithley-paired-queries
    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse a direct query naming channel 2, by its CH2 argument or by an infix
        of 2 (ISUMMARY2), unless this call's own open framing holds a combine reading
        of NONE that still stands (design §8). In series and parallel the bench's 2230
        gave MEASURE:VOLTAGE? CH2 no reply (2026-12-11 16:23:51Z), and a read with no
        reply leaves the connection needing recovery, which quarantines in a combined
        mode; the 2220 is assumed to behave the same, and an infix of 2 is refused
        too, the stricter guess, since no bench run shows whether it is answered.

        What stands is the reading recovery's clear relies on (rulings R72, R73): read
        in this framing, proven in remote by the proof after it, and not dropped since
        by a sign of local mode (``_saw_local``: the panel may have changed the mode),
        a later reading that disagrees, or the framing's end. The raw ``_combine`` is
        what was read, not what stands. ALL still reads every channel."""
        argument = parsed.args.get("channel") == "CH2"
        infix = any(
            parsed.args.get(name) == 2 for name in parsed.form.infix_ranges or {}
        )
        if not (argument or infix) or self._independent_proven(ctx):
            self._direct_query = parsed.entry.id
            return
        read = self._combine_read
        if (
            self._framing is ctx
            and self._local_sign is not ctx
            and read is not None
            and read[0] is ctx
        ):
            found = self._combine_read_text(ctx, self._combine_reply)
        else:
            found = (
                f"this call didn't prove {self._name(ctx)}'s outputs independent"
                " (INSTRUMENT:COMBINE? NONE, read in remote mode, with no sign of local"
                " mode since)"
            )
        if argument:
            named = "CH2"
            instead = (
                "ALL reads every channel (in series or parallel CH1 carries the"
                " combined output); in independent mode, call again to read CH2 on its"
                " own"
            )
        else:
            named = "channel 2"
            instead = (
                "use ISUMMARY1 for channel 1; in independent mode, call again to read"
                " ISUMMARY2"
            )
        raise ToolError(
            f"{parsed.text!r} wasn't sent: {found}, and in series or parallel a query"
            f" naming {named} may get no reply (MEASURE:VOLTAGE? CH2 got none on the"
            " bench), which would leave the connection needing recovery",
            unit=self.unit.name,
            command=parsed.text,
            next_step=f"the query wasn't sent; {instead}",
        )

    def _independent_proven(self, ctx: SequenceContext) -> bool:
        """Whether this call's open framing holds INSTRUMENT:COMBINE? NONE, proven in
        remote, with no sign of local mode since: the test recover's clear makes of
        the same evidence."""
        return (
            self._framing is ctx
            and self._combine_read == (ctx, "NONE")
            and self._local_sign is not ctx
        )

    def live_predicates(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> dict[str, bool]:
        """The predicates ``parsed``'s form refuses on, read now: whether the
        selected channel (a fresh INSTRUMENT:SELECT?) and the channel an APPLy names
        are live. One it can't read is left out, which refuses."""
        wanted = set(parsed.form.refuse_when) & self.predicates
        found: dict[str, bool] = {}
        if not wanted:
            return found
        master = _bit(ctx.query("output.state"))
        if "selected_channel_live" in wanted:
            selected = ctx.query("instrument.select").strip()
            if selected in self.layout.channels:
                self._selected = selected
                self._check_selected_target(ctx, parsed, selected)
                live = self._channel_live(ctx, master)
                if live != "unknown":
                    found["selected_channel_live"] = live == "on"
        channel = parsed.args.get("channel")
        if "named_channel_live" in wanted and channel in self.layout.channels:
            # Refuse before the live check could try to select CH2.
            self._check_direct_target(ctx, parsed, channel)
            live = self._on_channel(
                ctx, channel, lambda: self._channel_live(ctx, master)
            )
            if live != "unknown":
                found["named_channel_live"] = live == "on"
        return found

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """APPLy selects the channel it names, so the selection last confirmed is
        forgotten before a direct set form goes out. The after-snapshot confirms it
        again and puts the panel's back; if the sequence fails before that, end_write
        still puts it back (Task 20's review)."""
        # Only a setpoint write supersedes the previous reading. The
        # step-size commands use the same argument names.
        if parsed.entry.id in ("source.voltage", "source.current", "source.apply"):
            name = parsed.args.get("channel", self._selected)
            for field in ("volts", "amps"):
                if name in self.layout.channels and field in parsed.args:
                    self._setting_readbacks.add((name, field))
        self._selected = None

    def _check_direct_target(
        self, ctx: SequenceContext, parsed: ParsedCommand, target: str
    ) -> None:
        if self._combine == "NONE" or target not in COMBINED_CHANNELS:
            return
        pair = combination_for(self.layout, self._combine)
        read = self._combine_read_text(ctx, self._combine_reply)
        if pair is None:
            raise ToolError(
                f"{read}, not NONE (independent). Direct sets on {target} are refused"
                " until the supply reads NONE",
                unit=self.unit.name,
                command=parsed.text,
                next_step=STILL_OFF,
            )
        raise ToolError(
            f"{read}. Direct sets on {target} are refused while it is part of"
            f" {pair.output}",
            unit=self.unit.name,
            command=parsed.text,
            next_step=(
                f"use {self.unit.name}_configure or {self.unit.name}_set_live with"
                f" {pair.output}; {STILL_OFF}"
            ),
        )

    def _check_selected_target(
        self, ctx: SequenceContext, parsed: ParsedCommand, selected: str
    ) -> None:
        """Require the fresh selection to agree with this framing's original."""
        if self._combine == "NONE":
            return
        self._check_direct_target(ctx, parsed, selected)
        if (
            self._framing is ctx
            and self._combine_read == (ctx, self._combine)
            and self._combination() is not None
            and selected == self._found_selection == "CH3"
            and not self._selection_lost
        ):
            return
        raise ToolError(
            f"{parsed.text!r} sets the selected channel, but this call couldn't"
            " verify CH3 as the intended selection",
            unit=self.unit.name,
            command=parsed.text,
            next_step=(
                f"name the channel with APPLY or {self.unit.name}_configure;"
                f" {STILL_OFF}"
            ),
        )

    def check_limits(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse a value above the lower of the bench file's limit and the 2230's
        active cap, for the channel it targets: the one it names, or the selected
        one. Both the value sent and the value the 2230 holds (QUANTUM) are
        checked. A channel its timer turned off with its enable and the master still
        on is set as any channel that is off: a setpoint write doesn't turn it back
        on (bench 2026-12-12 13:10:54Z, relight), so the final fix wave's refusal
        (ruling R76, D7) is lifted."""
        safety = [
            arg for arg in parsed.form.args if arg.safety and arg.name in parsed.args
        ]
        channel = parsed.args.get("channel")
        if self._combine != "NONE":
            for key in parsed.form.infix_ranges or {}:
                self._check_direct_target(ctx, parsed, f"CH{parsed.args[key]}")
        step = parsed.entry.id in ("source.voltage.step", "source.current.step")
        if channel is None and (safety or (step and self._combine != "NONE")):
            channel = self._current_selection(ctx)
            self._check_selected_target(ctx, parsed, channel)
        elif channel is not None:
            self._check_direct_target(ctx, parsed, channel)
        if not safety:
            return
        if channel not in self.layout.channels:
            raise ToolError(
                f"{parsed.text!r} targets {channel!r}, not one of {self._name(ctx)}'s channels",
                unit=self.unit.name,
                command=parsed.text,
                next_step=STILL_OFF,
            )
        _, amps_limit = self._limit(channel)
        problems = []
        for arg in safety:
            value = parsed.args[arg.name]
            if arg.unit == "V":
                ceiling, what = self._volts_ceiling(ctx, channel, parsed.text)
            elif arg.unit == "A":
                ceiling, what = amps_limit, f"{channel}'s limit, {amps_limit} A"
            else:
                raise ToolError(
                    f"{parsed.text!r} sets {arg.name}, which the driver for"
                    f" {self._name(ctx)} doesn't check against the bench file's limits",
                    unit=self.unit.name,
                    command=parsed.text,
                    next_step=f"use the supply's typed tools; {STILL_OFF}",
                )
            if max(value, quantized(value)) > ceiling:
                problems.append(f"{channel}: {value:g} {arg.unit} is above {what}")
        if problems:
            raise ToolError(
                "; ".join(problems),
                unit=self.unit.name,
                command=parsed.text,
                next_step=(
                    "raise the bench file's limit with the user, or ask for less;"
                    f" {STILL_OFF}"
                ),
            )

    def _volts_ceiling(
        self, ctx: SequenceContext, channel: str, command: str
    ) -> tuple[float, str]:
        """The most ``channel`` may be set to: the bench limit, or the 2230's active
        cap if lower, read now."""
        bench, _ = self._limit(channel)

        def read_cap() -> tuple[float | None, bool | None]:
            reading = {}
            self._read_cap(ctx, channel, reading)
            return reading["vlimit"], reading["vlimit_on"]

        cap, cap_on = self._on_channel(ctx, channel, read_cap)
        if cap_on is None or (cap_on and cap is None):
            raise ToolError(
                f"{channel}'s cap on {self._name(ctx)} couldn't be read, so {command!r} isn't"
                " checked against it",
                unit=self.unit.name,
                command=command,
                next_step=f"{self._retry(ctx)}; {STILL_OFF}",
            )
        if cap_on and cap is not None and cap < bench:
            return cap, f"{self._name(ctx)}'s cap on {channel}, {cap} V"
        return bench, f"{channel}'s limit, {bench} V"

    # Turning off

    def _may_be_paired(self) -> bool:
        """Only a recognized NONE or TRACK reply rules out a paired output."""
        return self._combine not in ("NONE", "TRACK")

    # Combined outputs (Plan 1.2, Task 4). While a combination's mode reads, its
    # output is driven through its carrier (CH1): CH1 means the output then.

    def _combination(self, mode: str | None = None) -> Combination | None:
        """The combination ``mode`` (default: the last read mode) makes active."""
        return combination_for(self.layout, self._combine if mode is None else mode)

    def driven_with(self, output: str) -> Collection[str]:
        return {output, self._carrier(output)}

    def _carrier(self, name: str) -> str:
        """The physical channel ``name`` is driven through."""
        pair = combination_named(self.layout, name)
        return name if pair is None else pair.carrier

    def _outputs(self, mode: str | None) -> tuple[str, ...]:
        """The outputs usable in ``mode``; the channels when none are (TRACK or an
        unreadable mode, where a turn-on is refused anyway)."""
        return usable_outputs(self.layout, mode) or self.layout.channels

    def _mapped(self, names: list[str]) -> list[str]:
        """``names`` with CH1 read as the active combined output, refused (before
        anything is written) when one can't be used in the mode the supply last
        read, or when two name the same output."""
        mapped: list[str] = []
        problems = []
        for name in names:
            output = output_for(self.layout, name, self._combine)
            why = refusal(output, self.layout, self._combine, self.unit.name)
            if why is not None:
                problems.append(why)
            elif output in mapped:
                problems.append(f"{name} and another name both mean {output}")
            else:
                mapped.append(output)
        if problems:
            raise ToolError(
                "; ".join(dict.fromkeys(problems)),
                unit=self.unit.name,
                next_step=f"nothing was written; {STILL_OFF}",
            )
        return mapped

    def _shown(self, name: str) -> str:
        """``name`` as a refusal says it: a combined output by its label."""
        pair = combination_named(self.layout, name)
        return name if pair is None else pair.label

    def _carried_note(self, names: list[str] | tuple[str, ...]) -> str | None:
        """Names the combined output for a call that drives one."""
        pair = self._combination()
        if pair is None or pair.output not in names:
            return None
        return (
            f"{pair.label}: {pair.output}'s setpoints are held by {pair.carrier},"
            f" judged against {pair.output}'s row in the limits file"
        )

    def _turn_off(
        self,
        ctx: SequenceContext,
        channels: list[str] | None,
        *,
        advise: bool = False,
        read_mode: bool = False,
    ) -> SafeReport:
        """Turn the master off for a whole-unit or possibly paired stop, and for channels
        by name if no other is enabled: their enables stay as they are then. Otherwise
        turn both controls off on each named channel. Verify after SETTLE_S.
        Framed as a turn-off (``_turning_off``): a takeover at its remote proof
        doesn't stop it (backlog 4).

        With ``read_mode``, report any change of mode after verifying the stop
        (design §7). The reading never blocks the stop."""
        snap = None
        self._turning_off = ctx
        try:
            with self.write_sequence(ctx, turning_off=True) as found:
                snap = _blank(self.layout.channels)
                snap["selected"] = self._found_selection
                snap["combine"] = self._combine
                not_turned_off: dict[str, str] = {}
                widened = (
                    channels is not None
                    and self._may_be_paired()
                    and not COMBINED_CHANNELS.isdisjoint(channels)
                )
                if widened:
                    channels = None
                self._forget_live(
                    self.layout.channels if channels is None else channels
                )
                alone = False
                if channels is None:
                    ctx.send("output.state", {"state": False})
                else:
                    alone = self._alone(ctx, channels)
                    if alone:  # as the panel's Output button does
                        ctx.send("output.state", {"state": False})
                    # How the two controls relate is a bench question (Task 30), so
                    # both are sent; CHANNEL:OUTPUT is only ever sent OFF. A channel
                    # whose selection fails is skipped, not the rest (R36(d)).
                    # untested: keithley-off-by-both
                    for name in () if alone else channels:
                        try:
                            self._select(ctx, name)
                        except ToolError as e:
                            not_turned_off[name] = e.what
                            ctx.note(
                                f"{name} wasn't turned off: {e.what};"
                                f" {MASTER_OFF.format(unit=self.unit.name)}"
                            )
                            continue
                        ctx.send("channel.output", {"state": False})
                        ctx.send("output.enable", {"enable": 0})
                self.sleep(SETTLE_S)
                outputs, details = self._off_check(ctx, snap, not_turned_off)
                if widened:
                    reason = (
                        f"In {self._combine} mode CH1 and CH2 form one output."
                        if self._combine in PAIRED_MODES
                        else "Beamfind couldn't read the combine mode. CH1 and CH2"
                        " may form one output."
                    )
                    result = (
                        "turned off the whole supply"
                        if ctx.unit.off_verified
                        else "could not verify the whole supply off"
                    )
                    ctx.note(
                        f"{reason} A per-channel stop of CH1 can end combined mode."
                        " On the bench it took a 2230 out of SERIES."
                        " To stop the output, Beamfind sent the master"
                        f" OUTPUT OFF command and {result}."
                    )
                if read_mode:
                    self._mode_after_off(ctx, snap)
                report = SafeReport(
                    unit=self.unit.name,
                    outputs=outputs,
                    details=details,
                    errors=found,
                    notes=list(self._voltage_lines(snap).values()),
                )
        finally:
            try:
                self._store(ctx, snap)
            finally:
                self._turning_off = None
        read = {n: snap["channels"][n]["enabled"] for n in channels or ()}
        disabled = [] if alone else [n for n, on in read.items() if on is False]
        still = [n for n, on in read.items() if on and report.outputs.get(n) == "off"]
        if advise and still:
            them, are = ("it", "is") if len(still) == 1 else ("them", "are")
            ctx.note(
                f"{', '.join(still)} {are} still enabled, so the supply's Output button"
                f" turns {them} on again, and so does {self.unit.name}_output_on"
            )
        if advise and disabled:
            ctx.note(
                f"this left {', '.join(disabled)} disabled. To enable it again, turn"
                f" every output off first ({self.unit.name}_output_off with no channels),"
                f" then use {self.unit.name}_configure"
            )
        if advise:
            # Use the scope of the actual stop, including any widening above.
            targets = self.layout.channels if channels is None else channels
            left = [n for n in targets if report.outputs.get(n) != "off"]
            if left:
                read = ", ".join(f"{n} reads {report.outputs.get(n)}" for n in left)
                ctx.note(f"{read} after this turn-off. {self.stop_failed()}")
        return report

    def _alone(self, ctx: SequenceContext, channels: list[str]) -> bool:
        """Whether every channel but ``channels`` reads disabled now, so that the master
        reaches nothing else. In any doubt, no. It reads the enables alone and records
        nothing, so that no notice or damaged record can hold up a stop."""
        if self._combine != "NONE":
            return False
        try:
            for name in self.layout.channels:
                if name not in channels:
                    self._select(ctx, name)
                    if _bit(ctx.query("output.enable")) is not False:
                        return False
        except ToolError:
            return False
        return True

    def _off_check(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        not_turned_off: dict[str, str],
    ) -> tuple[dict[str, OutputState], dict[str, str]]:
        """Read the master, and each channel's two state readings and measured volts
        and amps; give each channel its verdict (``_switch_verdict``). The volts are
        only for the lines about what is left there. Every channel off sets
        ``off_verified``, and recover's licence (``_off_read``) only if no sign of
        local mode came since the framing's latest remote proof: in series or
        parallel the check's own CH2 selection, which the 2230 ignores, is one, so
        there it grants none. The verdicts stand either way.

        A channel whose selection failed, here or when turning it off
        (``not_turned_off``), is judged by the master alone (ruling R37; the brief's
        step 4): off if it reads 0, else unknown. Whenever Series or Parallel is
        possible, read voltage with ALL and omit CH2 current. A standalone CH2
        voltage query gets no reply in those modes (R37, bench 2026-12-11
        16:23:51Z). A failed selection does not stop the other checks (ruling
        R36(d))."""
        snap["master"] = master = _bit(ctx.query("output.state"))
        paired_possible = self._may_be_paired()
        if paired_possible:
            self._measure_volts(ctx, snap)
        outputs: dict[str, OutputState] = {}
        details: dict[str, str] = {}
        for name in self.layout.channels:
            channel = snap["channels"][name]
            failed = None
            if name in not_turned_off:
                failed = f"it wasn't turned off by itself: {not_turned_off[name]}"
            try:
                self._select(ctx, name)
            except ToolError as e:
                failed = failed or f"its selection failed: {e.what}"
            else:
                channel["enabled"] = _bit(ctx.query("output.enable"))
                channel["channel_output"] = _bit(ctx.query("channel.output"))
            if not paired_possible:
                self._measure_volts(ctx, snap, name)
            verdict, reason = self._switch_verdict(name, master, channel)
            if failed is not None:
                if verdict == "off" and master is False:
                    reason = f"{failed}; off by the master"
                else:
                    verdict = "unknown"
                    reason = (
                        f"{failed}; not off by the master ({reason});"
                        f" {MASTER_OFF.format(unit=self.unit.name)}"
                    )
            channel["live"] = outputs[name] = verdict
            if verdict != "on":
                self._forget_live([name])
            if not paired_possible or name != "CH2":
                channel["amps"] = _number(
                    ctx.query("measure.current", {"channel": name})
                )
            details[name] = (
                f"{verdict}, {reason}: OUTPUT? {_shown_bit(master)}, OUTPUT:ENABLE?"
                f" {_shown_bit(channel['enabled'])}, CHANNEL:OUTPUT?"
                f" {_shown_bit(channel['channel_output'])}; measured"
                f" {_shown_number(channel['volts'], 'V')},"
                f" {_shown_number(channel['amps'], 'A')}"
            )
        for pair, state in self._combined_states(snap):
            outputs[pair.output] = state
            details[pair.output] = f"{state}, " + ", ".join(
                f"{member} {outputs[member]}" for member in pair.members
            )
        if all(verdict == "off" for verdict in outputs.values()):
            ctx.unit.off_verified = True
            if not self._signed_since_proof:
                self._off_read = ctx  # recover's licence, until this framing's LOCAL
            self._clear(ctx, "quarantine")
        return outputs, details

    def _mode_after_off(self, ctx: SequenceContext, snap: dict[str, Any]) -> None:
        """Read the combine mode after a turn-off's check and say a change: the
        panel may have left (or entered) a mode meanwhile. Never raises: the stop
        has been sent and verified on its own terms."""
        was = self._combine
        try:
            now = self.read_mode(ctx)
        except Exception as e:  # noqa: BLE001 - a turn-off is never blocked
            ctx.note(
                f"the combine mode couldn't be read after the turn-off"
                f" ({described(e)}): {self.unit.name}_status reads it again"
            )
            return
        snap["combine"] = now
        if now != was:
            shown = {"NONE": "NONE (independent)"}
            ctx.note(
                f"the supply now reads {shown.get(now, now or 'unreadable')}, not"
                f" {shown.get(was, was or 'unreadable')}; combine it again before the"
                " next turn-on if that was not intended"
            )

    # Configure

    def read_mode(self, ctx: SequenceContext) -> str | None:
        self._combine_reply = ctx.query("instrument.combine")
        self._combine = _combine_mode(self._combine_reply)
        return self._combine

    def set_mode(
        self, ctx: SequenceContext, mode: Literal["SERIES", "PARALLEL", "NONE"]
    ) -> str | None:
        """After the full off check, guard the combine like OUTPUT:ENABLE 1.
        It can enable CH2. No other command may intervene after OUTPUT?."""
        entry = {
            "SERIES": "instrument.combine.series",
            "PARALLEL": "instrument.combine.parallel",
            "NONE": "instrument.combine.off",
        }[mode]
        reply = ctx.query("output.state")
        if _bit(reply) is not False:
            raise ToolError(
                f"OUTPUT? read {reply.strip()!r} just before combining. The master must read 0",
                unit=self.unit.name,
                command="OUTPUT?",
                next_step=STILL_OFF,
            )
        # Even a lost reply must not leave evidence for recovery from the
        # previous mode, or a claim that either member's cap is installed.
        self._forget_combine()
        self._selected = None
        for name in ("CH1", "CH2"):
            self._cap_target(ctx, name)
            seen = self._readings[name]
            seen.volts = seen.amps = seen.cap = seen.active = None
        ctx.send(entry)
        if mode == "NONE":
            # Record this before readback so an interrupted restoration counts.
            self._member_caps_due.update(
                name for name in COMBINED_CHANNELS if self._managed(name)
            )
        actual = self.read_mode(ctx)
        errors = self._drain_errors(ctx)
        if actual in PAIRED_MODES and self._found_selection == "CH2":
            # CH2 has no selection to restore. Verify CH1 at end_write
            # instead of attempting a move that would falsely signal local.
            self._found_selection = "CH1"
            ctx.note("CH2 is part of the pair, so the selection returns to CH1")
        if errors:
            raise ToolError(
                f"after requesting {mode}, {self._combine_read_text(ctx, self._combine_reply)}",
                unit=self.unit.name,
                errors=errors,
                next_step=f"check {self.unit.name}_status before continuing; {STILL_OFF}",
            )
        return actual

    def _configure_targets(
        self,
        ctx: SequenceContext,
        wanted: dict[str, Setpoints],
        mode: str | None,
        found: list[str],
    ) -> dict[str, Setpoints]:
        """``wanted`` keyed by the outputs it means in ``mode``, the mode the settings
        are written in (CH1 is the combined output there); refused, before anything
        is written, for a name that can't be used in that mode, two names for one
        output, or a disable of the pair (design §8: a member's OUTPUT:ENABLE 0
        takes the supply out of it). TRACK and an unread mode are begin_write's."""
        pair = combination_for(self.layout, mode)
        if pair is None and mode != "NONE":
            return wanted
        mapped: dict[str, Setpoints] = {}
        reasons = []
        for name, settings in wanted.items():
            output = output_for(self.layout, name, mode)
            if pair is not None and settings.enabled is False and output == pair.output:
                reasons.append(
                    f"clearing {pair.carrier}'s enable takes {self._name(ctx)} out of"
                    f" {pair.mode}: {self.unit.name}_output_off turns {pair.output} off;"
                    f' leave {pair.mode} with {self.unit.name}_configure(combine="off")'
                )
            elif (
                why := refusal(output, self.layout, mode, self.unit.name)
            ) is not None:
                reasons.append(why)
            elif output in mapped:
                reasons.append(f"{name} and another name both mean {output}")
            else:
                mapped[output] = settings
        if not reasons:
            return mapped
        raise ToolError(
            "configure refused: " + "; ".join(dict.fromkeys(reasons)),
            unit=self.unit.name,
            errors=found,
            next_step=f"nothing was changed; {STILL_OFF}",
        )

    def _check_combine(self, ctx: SequenceContext, snap: dict, target: str) -> None:
        """Every output must read off. For a change of the mode, CH1 and CH2 must
        also read under OFF_VOLTS: the supply joins the two or parts them inside, so
        a battery or a charged capacitor on one could drive the other, whatever the
        switches say. CH3 is no part of that."""
        reasons = self._read_measured(ctx, snap, snap["master"])
        problems = []
        if snap["master"] is not False:
            problems.append(
                f"the master must be off (OUTPUT? read {_shown_bit(snap['master'])})"
            )
        for name, why in reasons.items():
            live = snap["channels"][name]["live"]
            if live != "off":
                problems.append(f"{name} reads {live} ({why})")
        active = combination_for(self.layout, self._combine)
        if active and target not in ("NONE", self._combine):
            problems.append(f"leave {active.mode} first")
        if problems:
            raise self._combine_refused("; ".join(problems))

        if target == self._combine:
            return  # No mode command, so no setpoint reset.
        entering = self._combination(target)
        why = f"Changing the mode needs CH1 and CH2 under {OFF_VOLTS} V"
        for name, other in (("CH1", "CH2"), ("CH2", "CH1")):
            volts = snap["channels"][name]["volts"]
            if volts is None:
                left = "its voltage wasn't read"
            elif abs(volts) >= OFF_VOLTS:
                left = f"{volts:g} V is on its terminals"
            else:
                continue
            if entering:
                why = f"Joining would connect it to {other}"
            problems.append(f"{name} is off, but {left}. {why}.")
        if problems:
            raise self._combine_refused(" ".join(problems))
        # The 2230 resets setpoints before any requested settings can take
        # effect (bench 2026-12-19). Pre-lowering cannot prevent this step.
        for name in (entering.output,) if entering else ("CH1", "CH2"):
            volts, amps = self._limit(name)
            if volts < 1 or amps < 0.1:
                raise self._reset_refused(entering, name, volts, amps)

    def _reset_refused(
        self, entering: Combination | None, name: str, volts: float, amps: float
    ) -> ToolError:
        """The mode change's refusal in plain words, as the owner asked
        (2026-12-19): what the reset would do, which limit it passes, how to
        raise it, and that turning off still works. Each limit is printed
        exactly, so one just under 0.1 A doesn't read as 0.1 A."""

        def exact(value: float) -> str:
            short = f"{value:g}"
            return short if float(short) == float(value) else repr(float(value))

        passed = [
            text
            for over, text in (
                (volts < 1, f"{exact(volts)} V"),
                (amps < 0.1, f"{exact(amps)} A"),
            )
            if over
        ]
        limits = " and ".join(passed) + (" limits" if len(passed) > 1 else " limit")
        if entering is not None:
            change = (
                f"Switching to {entering.mode.lower()} would reset {name}"
                f" to 1 V and 0.1 A, above its {limits}."
            )
        else:
            leaving = (
                f"Leaving {self._combine.lower()}"
                if self._combine in PAIRED_MODES
                else "Returning to independent channels"
            )
            change = (
                f"{leaving} would reset CH1 and CH2 to 1 V and 0.1 A each,"
                f" above {name}'s {limits}."
            )
        return ToolError(
            change,
            next_step=f"Raise that limit with {self.unit.name}_limits_raise, then"
            f" try again. {STILL_OFF}.",
        )

    def _combine_refused(self, reason: str) -> ToolError:
        return ToolError(
            f"combine refused: {reason}",
            unit=self.unit.name,
            next_step=(
                f'use {self.unit.name}_configure(combine="off") to leave a mode;'
                f" {STILL_OFF}"
            ),
        )

    def _write_setpoints(
        self,
        ctx: SequenceContext,
        channel: str,
        volts: float | None,
        amps: float | None,
    ) -> None:
        if volts is not None:
            ctx.send("source.voltage", {"volts": volts})
            self._setting_readbacks.add((channel, "volts"))
        if amps is not None:
            ctx.send("source.current", {"amps": amps})
            self._setting_readbacks.add((channel, "amps"))

    # untested: keithley-combine-lowers
    def _lower_for_combine(
        self, ctx: SequenceContext, channels: dict, target: str
    ) -> list[str]:
        """Bound the transition itself, before any cap can be put back. The tested
        2230 resets setpoints, but allow for firmware that sums or copies them.
        Plan both quantities before writing either."""
        entering = self._combination(target)
        active = self._combination()
        if entering:
            sources = entering.members
            destinations = (entering.output,)
        elif active:
            sources = (active.carrier,)
            destinations = active.members
        elif self._may_be_paired():
            # An unreadable mode can hide a pair. Only CH1 is safe to select.
            sources = ("CH1",)
            destinations = ("CH1", "CH2")
        else:
            return []  # Leaving TRACK doesn't copy setpoints.

        limits = {name: self._limit(name) for name in destinations}
        plan: dict[str, dict[str, float]] = {}
        notes = []
        action = "combining" if entering else "returning to independent channels"
        for i, (field, unit) in enumerate(_QUANTITIES):
            label = "voltage" if field == "volts" else "current"
            held = {name: channels[name][f"{field}_set"] for name in sources}
            for name, value in held.items():
                if value is None:
                    raise self._combine_refused(
                        f"{name}'s {label} setpoint couldn't be read"
                    )
            summed = (target, field) in (("SERIES", "volts"), ("PARALLEL", "amps"))
            result = quantized(sum(held.values())) if summed else max(held.values())
            # Allow for each member taking the carrier's value up to its rating.
            excess = [
                (limit[i], row)
                for row, limit in limits.items()
                if min(result, self.layout.rating(row)[i]) > limit[i]
            ]
            if not excess:
                continue
            limit, row = min(excess)
            bound = _floor_setpoint(limit / 2 if summed else limit)
            for name, value in held.items():
                if value <= bound:
                    continue
                # A panel setting can already exceed today's row. The lowering
                # write must fit the row in force *before* the mode changes too.
                if not entering and not active:
                    raise self._combine_refused(
                        f"couldn't read the mode to lower {name}'s {label} safely"
                    )
                source = output_for(self.layout, name, self._combine)
                lowered = min(bound, _floor_setpoint(self._limit(source)[i]))
                plan.setdefault(name, {})[field] = lowered
                notes.append(
                    f"lowered {name} to {lowered:g} {unit} before {action} to keep"
                    f" {row} within its {limit:g} {unit} limit"
                )

        for name, changes in plan.items():
            self._select(ctx, name)
            channel = channels[name]
            expected = {field: channel[f"{field}_set"] for field, _ in _QUANTITIES}
            expected.update(changes)
            for field in changes:
                channel[f"{field}_set"] = None
            self._write_setpoints(ctx, name, changes.get("volts"), changes.get("amps"))
            self._read_setpoints(ctx, channel, name)
            for field, unit in _QUANTITIES:
                got = channel[f"{field}_set"]
                if got != expected[field]:
                    label = "voltage" if field == "volts" else "current"
                    raise self._combine_refused(
                        f"{name}'s {label} setpoint read back {_shown_number(got, unit)}, expected"
                        f" {expected[field]:g} {unit}."
                        f" Check {self.unit.name}_status for earlier changes"
                    )
        return notes

    def _combine_changes(self, before: dict, after: dict) -> list[str]:
        def show(value, unit):
            if value is None:
                return "unknown"
            return f"{value:g} {unit}" if unit else ("on" if value else "off")

        notes = []
        for name in self.layout.channels:
            for key, label, unit in (
                ("volts_set", "voltage", "V"),
                ("amps_set", "current", "A"),
                ("enabled", "enable", ""),
                ("vlimit", "cap value", "V"),
                ("vlimit_on", "cap state", ""),
            ):
                old, new = before[name][key], after[name][key]
                if old == new and new is not None:
                    continue

                notes.append(
                    f"{name}'s {label} read {show(old, unit)} before the combine and {show(new, unit)} afterwards"
                )
        return notes

    def _restore_member_caps(self, ctx: SequenceContext, snap: dict) -> list[str]:
        notes = []
        for name, bound in self._connect_cap_targets(ctx).items():
            if name not in COMBINED_CHANNELS:
                continue
            if lowered := self._install_cap(ctx, name, snap, bound):
                notes.append(lowered)
            channel = snap["channels"][name]
            if not _cap_installed(channel["vlimit"], channel["vlimit_on"], bound):
                notes.append(
                    f"{name}'s managed cap at {bound:g} V could not be confirmed."
                    f" Check {self.unit.name}_status"
                )
        return notes

    def _configure(
        self,
        ctx: SequenceContext,
        wanted: dict[str, Setpoints],
        combine: Literal["series", "parallel", "off"] | None,
    ) -> ConfigureResult:
        """A mode change and the subsequent settings share one remote framing."""
        snap = None
        if combine == "off":
            self._leaving_mode = ctx
        try:
            with self.write_sequence(ctx) as found:
                notes = self._found_notes(ctx, found)
                target = {
                    "series": "SERIES",
                    "parallel": "PARALLEL",
                    "off": "NONE",
                }.get(combine)
                wanted = self._configure_targets(
                    ctx, wanted, target or self._combine, found
                )
                wants_pair = not wanted.keys().isdisjoint(self.layout.combined_outputs)
                snap = _blank(self.layout.channels)
                self._read_state(ctx, snap)
                if target:
                    self._check_combine(ctx, snap, target)
                elif wants_pair:
                    self._judge_paired_member(ctx, snap, measure=True)
                names = list(
                    dict.fromkeys(
                        [*self.layout.channels, *wanted] if combine else wanted
                    )
                )
                # A combined output reads through its carrier (design §5).
                carrier = {name: self._carrier(name) for name in names}
                before = {
                    name: _settings(self._output_reading(snap, name)) for name in names
                }
                changed = target is not None and self._combine != target
                if changed:
                    previous = copy.deepcopy(snap["channels"])
                    notes.extend(self._lower_for_combine(ctx, snap["channels"], target))
                    snap = _blank(self.layout.channels)
                    self._store(ctx, copy.deepcopy(snap))
                    if self.set_mode(ctx, target) != target:
                        raise ToolError(
                            f"requested {target} but {self._combine_read_text(ctx, self._combine_reply)}",
                            unit=self.unit.name,
                            next_step=f"check {self.unit.name}_status before continuing; {STILL_OFF}",
                        )
                    self._read_state(ctx, snap)
                    self._read_measured(ctx, snap, snap["master"])
                    notes.extend(self._combine_changes(previous, snap["channels"]))
                    if (pair := self._combination(target)) is not None:
                        limit_v, limit_a = self._limit(pair.output)
                        notes.append(
                            f"{pair.carrier} now carries {pair.label}: while"
                            f" {self._name(ctx)} reads {target}, {pair.carrier} means"
                            f" {pair.output}, its setpoints judged against"
                            f" {pair.output}'s row ({limit_v:g} V, {limit_a:g} A), not"
                            f" {pair.carrier}'s"
                        )
                    if target == "NONE":
                        notes.extend(self._restore_member_caps(ctx, snap))
                elif target:
                    notes.append(
                        f"the supply already reads {target}. No combine command was sent"
                    )
                if target and wants_pair:
                    # The combine already measured ALL. Confirm its mode before
                    # using that measurement to authorize settings on the pair.
                    self._judge_paired_member(ctx, snap, measure=False)
                left = self._voltage_lines(snap)
                plan = self._plan(ctx, snap, wanted, changed)
                if plan:
                    snap = self._mark_unknown(ctx, snap, [carrier[n] for n in plan])
                for name in (*self.layout.channels, *self.layout.combined_outputs):
                    if name not in plan:
                        continue
                    volts, amps, enabled = plan[name]
                    # A combined output is written through its carrier; a disable
                    # of it was refused (_configure_targets).
                    channel = carrier[name]
                    self._select(ctx, channel)
                    if enabled is False:
                        with ctx.taking_energy_away("channel.output", "output.enable"):
                            ctx.send("channel.output", {"state": False})
                            ctx.send("output.enable", {"enable": 0})
                    self._write_setpoints(ctx, channel, volts, amps)
                    if enabled is True:  # last, and only with the master read off now
                        reply = ctx.query("output.state")
                        if _bit(reply) is not False:
                            raise ToolError(
                                f"OUTPUT? read {reply.strip()!r} just before enabling"
                                f" {name}: with the master on, enabling it would turn"
                                " it on, so it wasn't enabled; what was written before"
                                " it stands",
                                unit=self.unit.name,
                                command="OUTPUT:ENABLE 1",
                                next_step=(
                                    f"check {self._name(ctx)}'s front panel, then call again;"
                                    f" {STILL_OFF}"
                                ),
                            )
                        ctx.send("output.enable", {"enable": 1})
                if plan:
                    snap = _blank(self.layout.channels)
                    snap["combine"] = self.read_mode(ctx)
                if target is not None and snap["combine"] != target:
                    # Do not select channels on the basis of a mode that
                    # no longer agrees with the request.
                    self._forget_combine()
                    self._forget_written_settings()
                    writes = []
                    if changed:
                        writes.append(f"the mode change initially read as {target}")
                        if target == "NONE":
                            writes.append("any cap installations")
                    if plan:
                        writes.append(f"settings sent to {', '.join(plan)}")
                    raise ToolError(
                        f"requested {target} but the final {self._combine_read_text(ctx, self._combine_reply)}",
                        unit=self.unit.name,
                        command="INSTRUMENT:COMBINE?",
                        next_step=(
                            f"Earlier writes stand ({', '.join(writes)})."
                            f" Check {self.unit.name}_status before continuing. {STILL_OFF}"
                        ),
                    )
                if plan:
                    self._read_state(ctx, snap)
                    if wants_pair:
                        self._judge_paired_member(ctx, snap, measure=True)
                    # A line from before the settings stands for an output that's
                    # still off and wasn't measured again.
                    for name, channel in snap["channels"].items():
                        if channel["measured"] or channel["live"] != "off":
                            left.pop(name, None)
                    left |= self._voltage_lines(snap)
                notes[:0] = left.values()
                after = {
                    name: _settings(self._output_reading(snap, name)) for name in names
                }
        except DeadlineExceeded:
            # Configure marks each setting after its send returns. A deadline
            # before the readback leaves its new value unknown.
            self._forget_written_settings()
            raise
        finally:
            self._leaving_mode = None
            self._store(ctx, snap)
        for name, (volts, amps, enabled) in plan.items():
            read = after[name]
            for field, asked, got in (
                ("volts", volts, read.volts_set),
                ("amps", amps, read.amps_set),
            ):
                if asked is not None and (
                    got is None or abs(got - asked) > QUANTUM / 2
                ):
                    notes.append(f"{name}'s {field} read back {got}, not {asked}")
            if enabled is not None and read.enabled is not enabled:
                notes.append(f"{name}'s enable read back {read.enabled}, not {enabled}")
        return ConfigureResult(
            combine=snap["combine"], before=before, after=after, notes=notes
        )

    def _plan(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        wanted: dict[str, Setpoints],
        mode_changed: bool,
    ) -> dict[str, tuple[float | None, float | None, bool | None]]:
        """What to write on each channel, (volts, amps, enabled), quantized; or
        ToolError naming every reason the call is refused."""
        master = snap["master"]
        problems: list[str] = []
        plan = {}
        for name, setpoints in wanted.items():
            channel = self._output_reading(snap, name)
            live = channel["live"]
            setting = setpoints.volts is not None or setpoints.amps is not None
            if live == "unknown" and (setting or setpoints.enabled is True):
                advice = (
                    "both members must read off"
                    if name in self.layout.combined_outputs
                    else "disabling it is allowed"
                )
                problems.append(
                    f"{name}'s state couldn't be read, so it isn't changed ({advice})"
                )
                continue
            if setting and live == "on":
                route = LIVE_ROUTE.format(unit=self.unit.name)
                problems.append(f"{name} is on: {route}")
            if setpoints.enabled is True and master is not False:
                state = "unreadable" if master is None else "on"
                problems.append(
                    f"the master is {state}: enabling {name} would turn it on; turn"
                    f" every output off first ({self.unit.name}_output_off with no"
                    " channels), then enable it"
                )
            if setting and live == "on":
                # Refused for being on; set_live judges its setpoints, so neither
                # a limit nor a cap stands in for that refusal (a combined output
                # is judged by its own row, which may be below the carrier's).
                continue
            limit_v, limit_a = self._limit(name)
            output, name = name, self._shown(name)
            volts = amps = None
            if setpoints.volts is not None:
                volts = quantized(setpoints.volts)
                shown = f"{volts:g} V"
                if volts != setpoints.volts:
                    shown += (
                        f" ({setpoints.volts:g} at {self._name(ctx)}'s 1 mV resolution)"
                    )
                cap, cap_on = channel["vlimit"], channel["vlimit_on"]
                if cap_on is None or (cap_on and cap is None):
                    problems.append(
                        f"{name}'s cap couldn't be read, so its voltage isn't changed"
                    )
                elif cap_on and cap is not None and cap < limit_v and volts > cap:
                    problems.append(
                        f"{name}: {shown} is above its cap on {self._name(ctx)}, {cap} V"
                    )
                elif volts > limit_v:
                    problems.append(f"{name}: {shown} is above its limit, {limit_v} V")
            if setpoints.amps is not None:
                amps = quantized(setpoints.amps)
                if amps > limit_a:
                    shown = f"{amps:g} A"
                    if amps != setpoints.amps:
                        shown += f" ({setpoints.amps:g} at {self._name(ctx)}'s 1 mA resolution)"
                    problems.append(f"{name}: {shown} is above its limit, {limit_a} A")
            plan[output] = (volts, amps, setpoints.enabled)
        if problems:
            outcome = (
                f"the supply now reads {self._combine}. The mode change and any cap"
                f" installations stand. Check {self.unit.name}_status"
                if mode_changed
                else "nothing was changed"
            )
            raise ToolError(
                "configure refused: " + "; ".join(problems),
                unit=self.unit.name,
                next_step=(
                    f"{outcome}; fix the request, or turn the outputs off; {STILL_OFF}"
                ),
            )
        return plan

    # Turning on, live changes and saving setups (Task 16)
    #
    # Each energizing write passes ctx.commit first, under the worker's lock, with
    # every check it depends on read in the same sequence just before (Design 9.2).
    # What these sequences write before their commit can't energize anything: caps
    # only tighten, and a channel's output timer is armed, each only with the master
    # read off just before.

    def _framed(self) -> dict[str, Any]:
        """A blank snapshot with what begin_write read: the selection and combine."""
        snap = _blank(self.layout.channels)
        snap["selected"] = self._found_selection
        snap["combine"] = self._combine
        return snap

    def _read_each(
        self, ctx: SequenceContext, snap: dict[str, Any], master: bool | None
    ) -> dict[str, str]:
        """Every channel's settings, each with a verified selection, after an
        energizing write: a channel whose selection fails stays unknown and the
        others are still read. Returns why each that failed did."""
        failed = {}
        for name in self.layout.channels:
            if name == "CH2" and self._combine in PAIRED_MODES:
                # Its ignored selection would falsely signal local control
                # and discard CH3's continuous timer reference.
                continue
            try:
                self._select(ctx, name)
            except ToolError as e:
                failed[name] = e.what
                continue
            self._read_settings(ctx, master, snap["channels"][name], name)
        return failed

    def _measure_volts(
        self, ctx: SequenceContext, snap: dict[str, Any], channel: str = "ALL"
    ) -> None:
        """The voltage on ``channel``'s terminals, or on every channel's, into
        ``snap``. No verdict rests on it."""
        names = self.layout.channels if channel == "ALL" else (channel,)
        for name in names:
            snap["channels"][name] |= {"measured": True, "volts": None}
        reply = ctx.query("measure.voltage", {"channel": channel})
        for name, volts in zip(names, _numbers(reply, len(names)), strict=True):
            snap["channels"][name]["volts"] = volts

    def _voltage_lines(self, snap: dict[str, Any]) -> dict[str, str]:
        """What to say of the voltage left on each output that reads off, where it was
        asked for with this reading: OFF_VOLTS or more either way, or a voltage
        that wasn't read."""
        lines = {}
        for name in self.layout.channels:
            channel = snap["channels"][name]
            volts = channel["volts"]
            if channel["live"] != "off" or not channel["measured"]:
                continue
            if volts is None:
                lines[name] = voltage_unread(name)
            elif abs(volts) >= OFF_VOLTS:
                lines[name] = (
                    f"{voltage_left(name, volts)}{self._near_its_setting(name, volts)}"
                )
        return lines

    def _near_its_setting(self, name: str, volts: float) -> str:
        try:
            return about_the_setting(volts, self._readings[name].volts)
        except Exception:  # noqa: BLE001 - a broken record never stops a turn-off
            return ""

    def _limited(self, snap: dict[str, Any]) -> list[str]:
        """A line for each output in use that is at its current limit."""
        found = {
            name: self._output_reading(snap, name)
            for name in self._outputs(snap["combine"])
        }
        lines = (
            at_limit_line(
                name, _regulation(c), c["volts"], c["volts_set"], c["amps_set"]
            )
            for name, c in found.items()
        )
        return [line for line in lines if line]

    def _judge_paired_member(
        self, ctx: SequenceContext, snap: dict[str, Any], *, measure: bool
    ) -> None:
        """CH1 and CH2 while joined, with the master read off: off only if the mode
        reads the same again. CH2 has no state bits of its own then, so it is off by
        the master. CH1's missing bits aren't made up for. With ``measure``, take
        ALL first, and yield both queries to a waiting turn-off."""
        if snap["combine"] not in PAIRED_MODES or snap["master"] is not False:
            return
        carrier, channel = snap["channels"]["CH1"], snap["channels"]["CH2"]
        channel["live"] = "unknown"
        try:
            with ctx.optional_io([]) if measure else nullcontext():
                if measure:
                    self._measure_volts(ctx, snap)
                mode = _combine_mode(ctx.query("instrument.combine"))
        except TurnOffFirst:
            return
        if mode == snap["combine"]:
            channel["live"], _ = off_verdict(False, None, None)
        elif carrier["live"] == "off":
            carrier["live"] = "unknown"
            self._readings["CH1"].output("unknown")

    def _read_measured(
        self, ctx: SequenceContext, snap: dict[str, Any], master: bool | None
    ) -> dict[str, str]:
        """Every channel's measured volts and amps (two ``ALL`` readings, which need
        no selection), and its verdict as turning off gives it (rulings R36 and
        R37), once both are in. Returns each verdict's reason."""
        self._measure_volts(ctx, snap)
        amps = _numbers(
            ctx.query("measure.current", {"channel": "ALL"}), len(self.layout.channels)
        )
        reasons = {}
        for name, a in zip(self.layout.channels, amps, strict=True):
            channel = snap["channels"][name]
            channel["amps"] = a
            channel["live"], reasons[name] = self._switch_verdict(name, master, channel)
            self._readings[name].output(channel["live"])
            if channel["live"] != "on":
                self._forget_live([name])
        return reasons

    def _mark_unknown(
        self, ctx: SequenceContext, snap: dict[str, Any], names: Iterable[str]
    ) -> dict[str, Any]:
        """``snap`` with ``names`` unknown, stored, before a write that could
        energize them: a sequence that dies before its readback never leaves them
        claiming off."""
        marked = copy.deepcopy(snap)
        for name in names:
            marked["channels"][name] = _blank_channel()
        self._store(ctx, marked)
        return marked

    def _master_on_text(self) -> str:
        return (
            "the master is on: output_on works only with every output off; turn them"
            f" off with {self.unit.name}_output_off and no channels, then turn on every"
            " channel you want in one call"
        )

    def _limit_problems(
        self,
        ctx: SequenceContext,
        name: str,
        channel: dict[str, Any],
        volts: float,
        amps: float,
    ) -> list[str]:
        """Why ``name`` can't hold ``volts`` and ``amps``: above the lower of the bench
        file's limit and the 2230's active cap, or a cap that couldn't be read."""
        limit_v, limit_a = self._limit(name)
        cap, cap_on = channel["vlimit"], channel["vlimit_on"]
        problems = []
        name = self._shown(name)
        if cap_on is None or (cap_on and cap is None):
            problems.append(f"{name}'s cap couldn't be read")
        elif cap_on and cap is not None and cap < limit_v and volts > cap:
            problems.append(
                f"{name}: {volts:g} V is above its cap on {self._name(ctx)}, {cap} V"
            )
        elif volts > limit_v:
            problems.append(f"{name}: {volts:g} V is above its limit, {limit_v} V")
        if amps > limit_a:
            problems.append(f"{name}: {amps:g} A is above its limit, {limit_a} A")
        return problems

    def _on_problems(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        channels: list[str],
        stated: dict[str, tuple[float, float]] | None,
        timer_s: int | str | None,
        *,
        combine_reply: str,
    ) -> tuple[
        list[str], list[str], dict[str, tuple[float, float]], dict[str, ChannelLimit]
    ]:
        """What turning on ``channels`` meets in ``snap`` (brief steps 4 and 5, and with
        ``timer_s``, after the preparation, step 8): every problem that refuses it;
        the channels that would go live, the master turning on every enabled one; the
        setpoints they hold; and the commit values, per field the larger of what is
        stated and what is held. ``stated`` is the call's expect; the preview (None)
        states what is held."""
        problems: list[str] = []
        master, combine = snap["master"], snap["combine"]
        if master is True:
            problems.append(self._master_on_text())
        elif master is None:
            problems.append("the master switch couldn't be read (OUTPUT?)")
        outputs = usable_outputs(self.layout, combine)
        if not outputs:
            problems.append(
                f"{self._combine_read_text(ctx, combine_reply)}, not NONE (independent),"
                " SERIES or PARALLEL: track and an unread mode are refused"
            )
            outputs = self.layout.channels
        # A combined output is read through its carrier (design §5).
        states = {name: snap["channels"][self._carrier(name)] for name in outputs}
        for name in channels:
            if name not in outputs:
                # The mode changed since this call mapped its names (the recheck).
                why = refusal(name, self.layout, combine, self.unit.name) or (
                    f"{name} means {output_for(self.layout, name, combine)} there"
                )
                problems.append(f"{self._combine_read_text(ctx, combine_reply)}: {why}")
        channels = [name for name in channels if name in outputs]
        pair = combination_for(self.layout, combine)
        if pair is not None and pair.output in channels:
            for member in pair.members:
                if member in self._member_caps_due and self._managed(member):
                    problems.append(
                        f"{member}'s cap wasn't confirmed after leaving a mode."
                        f' Use {self.unit.name}_configure(combine="off") to restore'
                        f" it before turning on {pair.output}"
                    )
        if pair is not None and pair.output not in channels:
            # CH2's enable can't be read while paired (entering the mode may leave
            # it enabled), so the master may turn the pair on with what is asked.
            problems.append(
                f"{self._combine_read_text(ctx, combine_reply)}: while the supply is"
                f" in {pair.mode} the master switch may turn {pair.output} on too, as"
                f" {' and '.join(pair.members)}'s enables can't all be read; include"
                f" {pair.output} in channels and expect, or leave {pair.mode} first"
                f' ({self.unit.name}_configure with combine "off")'
            )
        for name in outputs:
            channel = states[name]
            if channel["live"] == "unknown":
                problems.append(
                    f"{name}'s state couldn't be read (OUTPUT:ENABLE?"
                    f" {_shown_bit(channel['enabled'])}, CHANNEL:OUTPUT?"
                    f" {_shown_bit(channel['channel_output'])})"
                )
            if channel["vlimit"] is None or channel["vlimit_on"] is None:
                problems.append(f"{name}'s cap couldn't be read")
        enabled = {name for name in outputs if states[name]["enabled"] is True}
        dark = self._disabled(snap, channels)
        live = [n for n in outputs if n in enabled or (n in channels and n not in dark)]
        if dark:
            one = len(dark) == 1
            problems.append(
                f"{', '.join(dark)} {'is' if one else 'are'} disabled, and output_on"
                f" enables nothing: if the user wants {'it' if one else 'them'} on,"
                f" enable {'it' if one else 'them'} with {self.unit.name}_configure"
                " first"
            )
        held: dict[str, tuple[float, float]] = {}
        for name in live:
            volts, amps = states[name]["volts_set"], states[name]["amps_set"]
            if volts is None or amps is None or volts < 0 or amps < 0:
                problems.append(
                    f"{name}'s setpoints couldn't be read (VOLTAGE?"
                    f" {_shown_number(volts, 'V')}, CURRENT? {_shown_number(amps, 'A')})"
                )
            else:
                held[name] = (volts, amps)
        preview = stated is None
        if stated is None:
            stated = held
        others = [name for name in live if name not in channels]
        if others and not dark:  # first settle what is disabled
            one = len(others) == 1
            them = "it" if one else "them"
            problems.append(
                f"{', '.join(others)} {'is' if one else 'are'} enabled, so the master"
                f" switch would turn {them} on too: channels and expect must name every"
                f" channel that goes live ({', '.join(live)}). Tell the user what"
                f" {', '.join(others)} would put out; disable {them}, or change"
                f" {'its' if one else 'their'} setpoints, only if they ask"
            )
        elif not preview and not dark and set(stated) != set(live):
            problems.append(
                "expect must give the setpoints of exactly the channels that go live"
                f" ({', '.join(live)}), not of {', '.join(sorted(stated)) or 'none'}"
            )
        values = {}
        for name, (held_v, held_a) in held.items():
            stated_v, stated_a = stated.get(name, (held_v, held_a))
            wrong = []
            if not _within(stated_v, held_v):
                wrong.append(f"{stated_v:g} V where it holds {held_v:g} V")
            if not _within(stated_a, held_a):
                wrong.append(f"{stated_a:g} A where it holds {held_a:g} A")
            if wrong:
                problems.append(f"{name}: expect gives {' and '.join(wrong)}")
            volts, amps = max(stated_v, held_v), max(stated_a, held_a)
            problems.extend(self._limit_problems(ctx, name, states[name], volts, amps))
            values[name] = ChannelLimit(volts=volts, amps=amps)
        if timer_s is not None:
            # After the preparation: managed caps installed. A
            # combined output's carrier cap isn't Beamfind's (design §7).
            for name in outputs:
                if not self._managed(name):
                    continue
                channel = states[name]
                cap, cap_on = channel["vlimit"], channel["vlimit_on"]
                limit, _ = self._limit(name)
                if None not in (cap, cap_on) and not _cap_installed(cap, cap_on, limit):
                    problems.append(
                        f"{name}'s cap reads {_cap_text(cap, cap_on)} after preparation;"
                        f" it must be on at {cap_volts(limit)} V or below"
                    )
        return list(dict.fromkeys(problems)), live, held, values

    def _disabled(self, snap: Mapping[str, Any], names: Iterable[str]) -> list[str]:
        """Those of ``names`` usable in the mode whose enable read off."""
        usable = usable_outputs(self.layout, snap["combine"])
        return [
            name
            for name in names
            if name in usable
            and snap["channels"][self._carrier(name)]["enabled"] is False
        ]

    def _stays_off(self, snap: Mapping[str, Any]) -> list[str]:
        """A line on the channels that are disabled, which no turn-on lights. A joined
        pair isn't named: not all of its enables can be read."""
        off = self._disabled(snap, self.layout.channels)
        if not off:
            return []
        return [f"disabled, so a turn-on leaves it off: {', '.join(off)}"]

    def _high_voltage(self, volts: Mapping[str, float]) -> str | None:
        """Mapped outputs in the same order as the turn-on's commit values."""
        return high_voltage_text(
            (self._shown(name), value, line)
            for name, value in volts.items()
            if crosses(value, line := self.high_voltage_v(name))
        )

    def _check_high_voltage(
        self, ctx: SequenceContext, volts: Mapping[str, float], supplied: str | None
    ) -> None:
        why = high_voltage_refusal(
            self._high_voltage(volts), supplied, armed=ctx.authority.route == "arming"
        )
        if why:
            raise ToolError(why, unit=self.unit.name, next_step=STILL_OFF)

    def _check_on(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        channels: list[str],
        stated: dict[str, tuple[float, float]],
        timer_s: int | str | None,
        *,
        combine_reply: str,
    ) -> dict[str, ChannelLimit]:
        """``_on_problems``, refusing on any; else the commit values. The refusal
        gives back the channels and expect that the 2230's state asks for now."""
        problems, live, held, values = self._on_problems(
            ctx, snap, channels, stated, timer_s, combine_reply=combine_reply
        )
        if not problems:
            return values
        unit = self.unit.name
        if snap["master"] is False:
            done = "nothing was written; " if timer_s is None else ""
            done += NOT_SENT
            if any(c["channel_output"] is True for c in snap["channels"].values()):
                done += (
                    ", but a channel read on after that, so it may have been turned on"
                    f" at the panel: {unit}_output_off turns it off"
                )
        else:
            done = f"OUTPUT ON wasn't sent; {self._master_text(snap['master'])}"
        if live and not self._disabled(snap, channels):
            done += (
                f"; {self._name(ctx)} now holds channels={json.dumps(live)} and"
                f" expect={_expect_json(held)}: a call with them asks the user again"
            )
        raise ToolError(
            "; ".join(problems), unit=unit, next_step=f"{done}; {STILL_OFF}"
        )

    def _master_text(self, master: bool | None) -> str:
        """What output_on's last OUTPUT? reading says of the master, truthfully."""
        if master is False:
            return "the master read off when this call last read it"
        if master is True:
            return (
                "the master read on (turned on during this call, from the front"
                f" panel?): {self.unit.name}_output_off turns it off"
            )
        return (
            "the master couldn't be read (OUTPUT?):"
            f" {self.unit.name}_output_off turns it off"
        )

    def _prepare_cap(
        self, ctx: SequenceContext, name: str, snap: dict[str, Any], begun: list[str]
    ) -> None:
        """output_on's managed cap on ``name``, as at connect: written only
        where none is installed, so never loosened, then read back; a readback that
        differs refuses (ToolError). A cap installed before is kept. The cap is the
        bench limit floored to the 2230's resolution (``cap_volts``, F20). ``begun``
        gets it before the write."""
        channel = snap["channels"][name]
        bench, _ = self._limit(name)
        limit = cap_volts(bench)
        cap, cap_on = channel["vlimit"], channel["vlimit_on"]
        if _cap_installed(cap, cap_on, bench):
            return
        self._select(ctx, name)
        master = _bit(ctx.query("output.state"))
        live = self._channel_live(ctx, master)
        self._read_again(snap, name, live, master)
        if live != "off":
            raise ToolError(
                f"{name}'s cap wasn't written because the channel reads {live}",
                unit=self.unit.name,
                command="VOLTAGE:LIMIT",
                next_step=f"{self._master_text(master)}; {self._retry(ctx)}; {STILL_OFF}",
            )
        begun.append(f"{name}'s cap ({limit:g} V, on)")
        try:
            self._write_cap_read_setpoint(ctx, name, channel, limit, master, bench)
        except _CapEnableRefused as e:
            self._read_again(snap, name, e.live, e.master)
            raise
        self._notice(
            ctx,
            f"{name} cap {_cap_text(cap, cap_on)} → {_cap_text(channel['vlimit'], True)}",
        )

    def _master_off(
        self,
        ctx: SequenceContext,
        name: str,
        seen: dict[str, bool | None],
        before: str,
        not_done: str,
    ) -> None:
        """Refuse (ToolError) unless OUTPUT? reads 0 now, just before a timer write on
        ``name`` (``before`` says which): had the front panel turned the master on, it
        would reach a live channel.
        ``seen["master"]`` keeps the reading."""
        unit = self.unit.name
        reply = ctx.query("output.state")
        seen["master"] = master = _bit(reply)
        if master is False:
            return
        if master:
            state = "the master is on"
            how = "so it was turned on during this call (from the front panel?)"
        else:
            state = "the master couldn't be read"
            how = "so a write might reach a live channel"
        raise ToolError(
            f"{state}: OUTPUT? read {reply.strip()!r} just before {before}, {how};"
            f" {not_done}, and OUTPUT ON wasn't sent; {name} is enabled, so it may be live",
            unit=unit,
            command="OUTPUT?",
            next_step=f"{unit}_output_off turns the outputs off; {STILL_OFF}",
        )

    def _arm_timer(
        self, ctx: SequenceContext, name: str, channel: dict[str, Any], timer_s: int
    ) -> None:
        """Set ``name``'s output timer to ``timer_s`` and turn it on, read back armed;
        else ToolError."""
        ctx.send("output.timer.delay", {"seconds": timer_s})
        ctx.send("output.timer", {"state": True})
        channel["timer_s"] = delay = _number(ctx.query("output.timer.delay"))
        channel["timer_on"] = on = _bit(ctx.query("output.timer"))
        self._timer_is(name, on, delay)
        if not _timer_armed(on, delay, timer_s):
            raise ToolError(
                f"{name}'s timer read back {_timer_text(delay, on)} after it was set to"
                f" {timer_s} s (on)",
                unit=self.unit.name,
                command="OUTPUT:TIMER",
                next_step=f"{NOT_SENT}; {self._retry(ctx)}; {STILL_OFF}",
            )

    def _timer_off(
        self, ctx: SequenceContext, name: str, channel: dict[str, Any]
    ) -> None:
        """timer_s "none": turn ``name``'s output timer off, read back off; else
        ToolError."""
        ctx.send("output.timer", {"state": False})
        channel["timer_s"] = delay = _number(ctx.query("output.timer.delay"))
        channel["timer_on"] = on = _bit(ctx.query("output.timer"))
        if on is not False:
            raise ToolError(
                f"{name}'s timer read back {_timer_text(delay, on)} after it was turned"
                " off (timer_s none)",
                unit=self.unit.name,
                command="OUTPUT:TIMER OFF",
                next_step=f"{NOT_SENT}; {self._retry(ctx)}; {STILL_OFF}",
            )

    # The output timers of a run, and what was there before

    def _is_ours(self, name: str, held: list[Any]) -> bool:
        """Whether ``name``'s timer still is what Beamfind set last, or would have."""
        due = self.changed.due.get(name)
        ours = [] if due is None else [due.set, self._at_commit.get(name, due.set)]
        return any(_same_timer(one, held) for one in ours)

    def _before_run(self, name: str, channel: Mapping[str, Any]) -> list[Any] | None:
        """``name``'s timer as the run found it, by what it is now. None if unread."""
        held = [channel["timer_on"], channel["timer_s"]]
        if None not in held and not self._is_ours(name, held):
            return held
        due = self.changed.due.get(name)
        return None if due is None else list(due.before)

    def _timer_is(self, name: str, on: bool | None, delay: float | None) -> None:
        """Behind our write: what the supply made of it is ours too, taken whole or not."""
        due = self.changed.due.get(name)
        if due is not None and None not in (on, delay):
            self.changed.due[name] = due._replace(set=[on, delay])
            self._at_commit.pop(name, None)

    def _timers_before(
        self, snap: Mapping[str, Any], names: Iterable[str]
    ) -> dict[str, list[Any]]:
        found = {n: self._before_run(n, snap["channels"][n]) for n in names}
        return {name: own for name, own in found.items() if own is not None}

    def _timer_changes(
        self, snap: Mapping[str, Any], names: Iterable[str], delay: float | str
    ) -> dict[str, Change]:
        """The book with this run's change in it, for its intent."""
        changes, before = dict(self.changed.due), self._timers_before(snap, names)
        for name in names:
            changes.pop(name, None)
            held = snap["channels"][name]["timer_s"]
            to = [False, held] if delay == NO_TIMER else [True, delay]
            if (own := before.get(name)) and not _same_timer(own, to):
                changes[name] = Change(own, to)
        return changes

    def _begin_run(
        self, op_id: str, changes: dict[str, Change], snap: Mapping[str, Any]
    ) -> None:
        self.changed.run = op_id
        self._at_commit = {
            name: [snap["channels"][name][field] for field in ("timer_on", "timer_s")]
            for name in changes
        }
        self.changed.begin(changes)

    def _check_notes(
        self, snap: Mapping[str, Any], channels: list[str], timer_s, given: list[str]
    ) -> None:
        """Refuse a turn-on whose text isn't what the supply's timers say now."""
        before = self._timers_before(snap, map(self._carrier, channels))
        lines = timer_notes(channels, timer_s, before)
        shown = json.dumps(lines, ensure_ascii=False)
        if problem := checked_text_problem(
            given, lines, mismatch=f"notes must be these lines, word for word: {shown}"
        ):
            raise ToolError(
                problem,
                unit=self.unit.name,
                next_step=f"{NOT_SENT}; preview it again with"
                f" {self.unit.name}_preview_output_on and this timer_s; {STILL_OFF}",
            )

    def read_journal(self, journal: Journal) -> None:
        """The book as the last run left it, or the last put-back. An older Beamfind's intents
        don't say what was there: if a channel's timer still is what one set, it was off
        before."""
        due: dict[str, Any] = {}
        held: dict[str, Any] = {}
        try:
            last = journal.put_back_last(self.unit.name) or {"op_id": ""}
            for op in journal.operations(unit=self.unit.name):
                detail = op["detail"]
                if "timer_s" not in detail:
                    continue
                if "changes" not in detail:
                    delay = detail.get("delay_s", detail["timer_s"])
                    names = {*map(self._carrier, op["channels"])}
                    due = {name: own for name, own in due.items() if name not in names}
                    if isinstance(delay, int | float):
                        due |= dict.fromkeys(names, ([False, delay], [True, delay]))
                elif detail.get("serial") == self.unit.known_as:
                    # If it died before its write, each still is as the one before left it.
                    done = op["status"] == "done"
                    held = {} if done else {name: own[1] for name, own in due.items()}
                    due = detail["changes"]
                self.changed.run = op["op_id"]
                if op["op_id"] == last["op_id"]:
                    due, held = last["due"], {}
            self.changed.begin(due)
            self._at_commit = held
        except Exception:  # the turn-ons go on without it
            log.exception("%s: couldn't read what to put back", self.unit.name)

    def changes_due(self, state: UnitState) -> bool:
        return bool(self.changed.due) and state.snapshot.get("master") is False

    def put_changes_back(self, ctx: SequenceContext) -> None:
        were_due = dict(self.changed.due)
        try:
            with self.write_sequence(ctx) as found, ctx.optional_io([]):
                for note in self._found_notes(ctx, found):
                    ctx.note(note)
                pair = self._combination()
                for name in list(self.changed.due):
                    # In a pair only its carrier can be selected.
                    if not pair or name == pair.carrier or name not in pair.members:
                        self._put_timer_back(ctx, name)
        except (ToolError, Refused, TurnOffFirst) as why:
            log.info("%s: its timers don't go back yet: %s", self.unit.name, why)
        if self.changed.due != were_due:
            ctx.record_put_back(self.changed.run, self.changed.due)
        if not self.changed.due:
            self._clear(ctx, "timers")
        elif ctx.remote_hold() == "taken_back":
            each = [
                f"{name} on at {own[1]:g} s" if _goes_back_on(own) else f"{name} off"
                for name, (own, _) in self.changed.due.items()
            ]
            self._condition(
                ctx,
                "timers",
                f"{self.unit.name}'s own timers go back after bench_reclaim, {ONCE_OFF}:"
                f" {listed(each)}.",
            )

    def _put_timer_back(self, ctx: SequenceContext, name: str) -> None:
        """Only one that still is what Beamfind set. Another is somebody else's by now."""
        before = self.changed.due[name].before
        self._select(ctx, name)

        def read() -> list[Any]:
            on = _bit(ctx.query("output.timer"))
            return [on, _number(ctx.query("output.timer.delay"))]

        held = read()
        if None in held:
            return
        back = [True, before[1]] if _goes_back_on(before) else [False, None]
        if self._is_ours(name, held) and not _is_back(back, held):
            writes = [("output.timer", {"state": back[0]})]
            if back[0]:
                writes.insert(0, ("output.timer.delay", {"seconds": back[1]}))
            for entry, args in writes:
                self._master_off(
                    ctx, name, {}, f"{name}'s timer was to go back", "it wasn't written"
                )
                ctx.send(entry, args)
            held = read()
            channels = ctx.unit.snapshot["channels"]
            now = channels[name] | {"timer_on": held[0], "timer_s": held[1]}
            ctx.unit.snapshot |= {"channels": channels | {name: now}}
            if not _is_back(back, held):
                return
        del self.changed.due[name]

    def _refuse_errors(self, ctx: SequenceContext) -> None:
        if errors := self._drain_errors(ctx):
            raise ToolError(
                f"{self._name(ctx)} reported errors while output_on prepared, so it"
                " wasn't turned on",
                unit=self.unit.name,
                errors=errors,
                next_step=f"{NOT_SENT}; {self._retry(ctx)}; {STILL_OFF}",
            )

    def _output_on(
        self,
        ctx: SequenceContext,
        channels: list[str],
        expect: dict[str, Expect],
        timer_s: int | str,
        high_voltage: str | None,
        notes: list[str],
    ) -> OutputOnResult:
        """output_on lights exactly the channels that are enabled, and changes no enable:
        that is configure's. Nothing that could energize is sent before the commit,
        which comes only after every expect value, the set that goes live and the caps have
        been read back and match."""
        unit = self.unit.name
        self._no_timer_armed(ctx, timer_s)
        # Every channel expect names, in channel order: one the layout lacks is never
        # dropped, so it can't match the channels that go live, and is refused.
        stated = {
            name: (expect[name].volts, expect[name].amps) for name in sorted(expect)
        }
        snap = None
        begun: list[str] = []
        try:
            # 1. Remote confirmed, errors drained, combine NONE, or a combination's
            # mode with its output asked for by name or by its carrier (design §5).
            with self.write_sequence(ctx) as found:
                if self._combine != "NONE" and self._combination() is None:
                    raise self._combined_refusal(
                        ctx, found, "output_on requires independent outputs"
                    )
                channels = self._mapped(channels)
                stated = dict(zip(self._mapped(list(stated)), stated.values()))
                carriers = [self._carrier(name) for name in channels]
                snap = self._framed()
                # 2. Only from master off: it lights every enabled channel at once.
                reply = ctx.query("output.state")
                snap["master"] = master = _bit(reply)
                if master is not False:
                    what = (
                        self._master_on_text()
                        if master
                        else f"the master switch couldn't be read (OUTPUT? read"
                        f" {reply.strip()!r}): output_on works only with every output"
                        " off"
                    )
                    raise ToolError(what, unit=unit, next_step=STILL_OFF)
                seen: dict[str, bool | None] = {"master": master}
                # 3. Every channel, each with a verified selection.
                self._read_channels(ctx, snap, master)
                # 4 and 5. What goes live, its setpoints, the limits and caps.
                values = self._check_on(
                    ctx, snap, channels, stated, None, combine_reply=self._combine_reply
                )
                self._check_high_voltage(
                    ctx, {name: v.volts for name, v in values.items()}, high_voltage
                )
                self._check_notes(snap, channels, timer_s, notes)
                ctx.check_cancelled()
                try:
                    # 6. The caps, as at connect.
                    # Paired members' caps aren't Beamfind's (design §7).
                    for name in self._outputs(self._combine):
                        if self._managed(name):
                            self._prepare_cap(ctx, name, snap, begun)
                    snap = self._mark_unknown(ctx, snap, carriers)
                    # 7. Any error since the start refuses.
                    self._refuse_errors(ctx)
                    # 8. The whole transition again.
                    snap = self._framed()
                    snap["combine"] = self.read_mode(ctx)
                    combine_reply = self._combine_reply
                    snap["master"] = master = _bit(ctx.query("output.state"))
                    seen["master"] = master
                    self._read_channels(ctx, snap, master)
                    values = self._check_on(
                        ctx,
                        snap,
                        channels,
                        stated,
                        timer_s,
                        combine_reply=combine_reply,
                    )
                    self._check_high_voltage(
                        ctx, {name: v.volts for name, v in values.items()}, high_voltage
                    )
                    self._check_notes(snap, channels, timer_s, notes)
                    changes = self._timer_changes(snap, carriers, timer_s)
                    off = {name: c["live"] for name, c in snap["channels"].items()}
                    off |= {p.output: live for p, live in self._combined_states(snap)}
                    ctx.unit.read_outputs(off)  # so what comes on now is Beamfind's
                    # 9. The point of no return.
                    op_id = ctx.commit(
                        Effect.ENERGIZE,
                        {
                            "channels": list(channels),
                            "expect": {
                                name: {"volts": v, "amps": a}
                                for name, (v, a) in stated.items()
                            },
                            "timer_s": timer_s,
                            "changes": changes,
                            "serial": self.unit.known_as,
                            **({"high_voltage": high_voltage} if high_voltage else {}),
                        },
                        values=values,
                        timer_s=timer_s,
                    )
                except BaseException:
                    ctx.note(
                        "If the main switch was turned on at the panel during this call,"
                        " every enabled channel came on and stays on:"
                        f" {unit}_output_off turns them off"
                    )
                    if begun:
                        ctx.note(
                            "Before it stopped, output_on had begun setting"
                            f" {', '.join(begun)}. What it set stays. It changed no"
                            " enable."
                        )
                    raise
                self._begin_run(op_id, changes, snap)
                # 9b. Each channel's timer, on or off as approved and read back, with the
                # master read off just before. A stop in here leaves them to the put-back.
                for name in carriers:
                    channel = snap["channels"][name]
                    self._select(ctx, name)
                    try:
                        self._master_off(
                            ctx,
                            name,
                            seen,
                            f"{name}'s output timer was to be set",
                            "its timer wasn't written",
                        )
                    except ToolError:  # so what was read off before counts no more
                        snap = self._mark_unknown(ctx, snap, self.layout.channels)
                        snap["master"] = seen["master"]
                        raise
                    if timer_s != NO_TIMER:
                        self._arm_timer(ctx, name, channel, timer_s)
                    elif channel["timer_on"] is not False:
                        self._timer_off(ctx, name, channel)
                self._refuse_errors(ctx)
                # 10. The master: every channel reads unknown until read back. The
                # reply after it is when each channel went live, at the latest
                # (set_live counts its timer from there; bench 2026-12-12).
                snap = self._mark_unknown(ctx, snap, self.layout.channels)
                command_at = ctx.clock()
                ctx.send("output.state", {"state": True})
                on = _bit(ctx.query("output.state")) is True
                lit_at = ctx.clock() if on else None
                # 11 and 12.
                self.sleep(SETTLE_S)
                snap = self._framed()
                result = self._read_on(
                    ctx, snap, channels, timer_s, op_id, lit_at, command_at
                )
                result.notes[:0] = self._found_notes(ctx, found)
                if (carried := self._carried_note(channels)) is not None:
                    result.notes.insert(0, carried)
        finally:
            self._store(ctx, snap)
        return result

    def _read_on(
        self,
        ctx: SequenceContext,
        snap: dict[str, Any],
        channels: list[str],
        timer_s: int | str,
        op_id: str,
        lit_at: float | None,
        command_at: float,
    ) -> OutputOnResult:
        """After the master went on (brief steps 11 and 12): every channel read and
        judged, ``turned_on_by`` for each asked for that reads on, and the outcome:
        unknown if one asked for reads unknown, done if each reads on, else
        failed (the master stayed off, or a channel didn't come on). Each asked for
        that reads on with its timer on went live by ``lit_at``, the reply that
        confirmed the master on (``LiveSince``, confirmed)."""
        unit = self.unit.name
        snap["master"] = master = _bit(ctx.query("output.state"))
        delayed = lit_at is None and master is True
        if delayed:
            # The first OUTPUT? may not have confirmed ON yet. Count only
            # from this confirmation, never from the unconfirmed command.
            lit_at = ctx.clock()
        failed = self._read_each(ctx, snap, master)
        reasons = self._read_measured(ctx, snap, master)
        # Each output usable in the mode, a combined one read through its carrier.
        outputs = self._outputs(self._combine)
        carrier = {name: self._carrier(name) for name in outputs}
        states = {name: snap["channels"][carrier[name]] for name in outputs}
        failed = {
            name: failed[carrier[name]] for name in outputs if carrier[name] in failed
        }
        reasons = {name: reasons[carrier[name]] for name in outputs}
        # Never off on the carrier alone: only every member proves it.
        combined = {pair.output: state for pair, state in self._combined_states(snap)}
        live = {name: combined.get(name, states[name]["live"]) for name in outputs}
        asked = [live[name] for name in channels]
        if "unknown" in asked:
            status = "unknown"
        elif all(state == "on" for state in asked):
            status = "done"
        else:
            status = "failed"
        on = [name for name in channels if live[name] == "on"]
        # A combined output and its carrier: status asks of either.
        turned_on = {n: op_id for name in on for n in (name, carrier[name])}
        if turned_on:
            ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **turned_on}
        for name in on:
            if lit_at is None:
                continue
            timer_on = states[name]["timer_on"]
            # Timers are the carrier's: set_live reads them there.
            physical = carrier[name]
            start = LiveSince(
                lit_at,
                True,
                timer_on,
                "when this service confirmed the output on" if delayed else TURNED_ON,
                command_at if delayed else None,
            )
            self._live_first[physical] = start
            if timer_on is True:
                self._live_since[physical] = start
        ctx.set_outcome(status, {"master": master, "live": live})
        notes = [
            *self._voltage_lines(snap).values(),
            *self._limited(snap),
            *self._stays_off(snap),
        ]
        for name in outputs:
            if name in failed:
                notes.append(
                    f"{name}'s selection failed after the master went on"
                    f" ({failed[name]}): judged by the master"
                )
            if name not in channels and live[name] != "off":
                notes.append(
                    f"{name} wasn't asked for, but reads {live[name]} ({reasons[name]})"
                    f": it was enabled after this call's checks (from the front"
                    f" panel?); {unit}_output_off turns it off"
                )
        if status == "done" and timer_s == NO_TIMER:
            notes.append(
                "each channel turned on stays on with no output timer (timer_s none,"
                f" as approved), until {unit}_output_off or bench_safe turns it off"
            )
        elif status == "done":
            notes.append(
                f"each channel turned on turns itself off after {timer_s} s (its"
                f" output timer), unless {unit}_output_off comes first. {ONCE_OFF[0].upper()}"
                f"{ONCE_OFF[1:]}, the timers go back to what they were"
            )
        else:
            notes.append(
                "not every channel asked for came on: "
                + "; ".join(
                    f"{name} {live[name]} ({reasons[name]})" for name in channels
                )
            )
            # A channel that reads off with the master read off, but enabled, lights
            # when the master goes on; one that reads unknown may be live.
            shown = {True: "on", False: "off", None: "unreadable"}[master]
            for name in channels:
                channel = states[name]
                if live[name] == "unknown":
                    master_text = (
                        "the master couldn't be read (OUTPUT?)"
                        if master is None
                        else f"the master read {shown}"
                    )
                    notes.append(
                        f"{name} reads unknown ({reasons[name]}) and {master_text},"
                        f" so it may be live: {unit}_output_off turns it off"
                    )
                elif (
                    live[name] == "off"
                    and master is False
                    and channel["enabled"] is True
                ):
                    notes.append(
                        f"{name} stays enabled: it lights"
                        f" when the master goes on (the panel's Output key too);"
                        f" {unit}_configure disables it"
                    )
        result = OutputOnResult(
            live=live,
            measured={name: _measured(states[name]) for name in outputs},
            timers={name: _timer(states[name]) for name in outputs},
            timer_s=timer_s,
            approved_via=ctx.authority.route,
            op_id=op_id,
            notes=notes,
        )
        set_to = {name: self._output_reading(snap, name) for name in outputs}
        result._shown = tuple(
            one
            for name, c in set_to.items()
            for one in shown_set(name, c["volts_set"], c["amps_set"])
        )
        return result

    def _preview(
        self,
        ctx: SequenceContext,
        channels: list[str],
        proposed: dict[str, Expect] | None,
        timer_s: int | str,
    ) -> PreviewOnResult:
        """preview_output_on: read as status does (owner question O1), and give what
        output_on needs, with every reason it would refuse now."""
        snap = None
        try:
            with self._reading(ctx) as found:
                snap = self._framed()
                combine_reply = self._combine_reply
                snap["master"] = master = _bit(ctx.query("output.state"))
                self._read_each(ctx, snap, master)
        finally:
            self._store(ctx, snap)
        # CH1 means the combined output in its mode; anything else unusable there
        # is among the reasons it would refuse (_on_problems).
        channels = list(
            dict.fromkeys(
                output_for(self.layout, name, snap["combine"]) for name in channels
            )
        )
        problems, live, held, _ = self._on_problems(
            ctx, snap, channels, None, None, combine_reply=combine_reply
        )
        notes = self._found_notes(ctx, found)
        identity = ctx.unit.identity
        notice = None if identity is None else self.untested(identity)
        if notice is not None:
            notes.insert(0, notice)
        notes += self._stays_off(snap)
        # A channel going live with a quantity no limit bounds (§7.3): said, not
        # refused.
        notes += [text for name in live if (text := self._no_limit(name)) is not None]
        if (carried := self._carried_note(live)) is not None:
            notes.insert(0, carried)
        pair = combination_for(self.layout, snap["combine"])
        if pair and pair.output in live:
            carrier = snap["channels"][pair.carrier]
            if carrier["vlimit_on"] is False and carrier["vlimit"] is not None:
                limit = self.ceilings(pair.output).volts
                notes.append(
                    f"{pair.label} has no cap in the supply: only Beamfind's"
                    f" {limit:g} V limit and your approval bound it"
                )
        # Keep expect and blocked about the actual turn-on. A proposed live
        # change judges only its own output, even if others are enabled.
        judged = {name: v for name, (v, _) in held.items()}
        if proposed is not None:
            targets = dict(zip(self._mapped(list(proposed)), proposed.values()))
            if not targets or (lacking := targets.keys() - set(live)):
                which = f", not {', '.join(sorted(lacking))}" if targets else ""
                raise ToolError(
                    f"proposed must name outputs that are enabled{which}",
                    unit=self.unit.name,
                )
            if master is True:
                judged = {
                    name: quantized(targets[name].volts)
                    for name in live
                    if name in targets
                }
            else:
                # As in _on_problems, judge the larger of stated and held.
                for name, target in targets.items():
                    judged[name] = max(target.volts, quantized(target.volts))
        if self._disabled(snap, channels):
            live, held = [], {}  # nothing to copy into a call until that is settled
        return PreviewOnResult(
            high_voltage=self._high_voltage(judged),
            expect={
                name: Expect(volts=volts, amps=amps)
                for name, (volts, amps) in held.items()
            },
            timer_s=timer_s,
            approval_notes=timer_notes(
                live, timer_s, self._timers_before(snap, map(self._carrier, live))
            )
            if live
            else [],
            will_go_live=live,
            blocked=problems,
            notes=notes,
        )

    def _check_live(
        self,
        ctx: SequenceContext,
        channel: str,
        now: dict[str, Any],
        expect_before: Expect,
    ) -> tuple[float, float]:
        """set_live's steps 2 and 3: the channel is live and holds ``expect_before``;
        returns what it holds."""
        unit = self.unit.name
        if now["live"] == "off":
            raise ToolError(
                f"{channel} can't be changed live: it's off: use {unit}_configure",
                unit=unit,
                next_step=(
                    f"{unit}_configure changes a channel that's off, without asking;"
                    f" {unit}_output_on turns it on"
                ),
            )
        if now["live"] != "on":
            raise ToolError(
                f"{channel}'s state couldn't be read (OUTPUT:ENABLE?"
                f" {_shown_bit(now['enabled'])}, CHANNEL:OUTPUT?"
                f" {_shown_bit(now['channel_output'])}), so it isn't changed",
                unit=unit,
                next_step=f"{self._retry(ctx)}; {STILL_OFF}",
            )
        volts, amps = now["volts_set"], now["amps_set"]
        if volts is None or amps is None:
            raise ToolError(
                f"{channel}'s setpoints couldn't be read (VOLTAGE?"
                f" {_shown_number(volts, 'V')}, CURRENT? {_shown_number(amps, 'A')}),"
                " so it isn't changed",
                unit=unit,
                next_step=f"{self._retry(ctx)}; {STILL_OFF}",
            )
        wrong = []
        if not _within(expect_before.volts, volts):
            wrong.append(f"{expect_before.volts:g} V where it holds {volts:g} V")
        if not _within(expect_before.amps, amps):
            wrong.append(f"{expect_before.amps:g} A where it holds {amps:g} A")
        if wrong:
            now_json = json.dumps({"volts": volts, "amps": amps})
            raise ToolError(
                f"{channel}: expect_before gives {' and '.join(wrong)}, so nothing was"
                " changed",
                unit=unit,
                next_step=(
                    f"it now holds expect_before={now_json}: a call with it asks the"
                    f" user again; {STILL_OFF}"
                ),
            )
        return volts, amps

    def _live_timer(
        self, ctx: SequenceContext, channel: str, now: dict[str, Any], timer_s: int
    ) -> LiveTimer:
        """set_live's delay, read just before its commit (bench 2026-12-12, the four
        timer-rearm runs: the 2230 counts a live channel's timer from when it went
        live, and the deadline is that moment plus the delay set now; the owner's
        decision of that day). It is never due later than ``timer_s`` after the
        commit, under either reading of the bench's untested case:

        - counted from ``LiveSince`` when output_on confirmed the channel on, or a
          reading saw it live with its timer on, with no timer read off since: the
          count started by then, so the time since then plus ``timer_s``, rounded
          down to a whole second, is due by ``timer_s`` after now; for a channel
          this service didn't turn on, sooner by however long it was live before;
        - otherwise (first seen with its timer off or unreadable, or its timer off
          since: set_live "none", or read off; fix round 2, since whether the count
          runs on while the timer is off is untested), a second under ``timer_s``,
          crediting no time live: due by then after the channel went live, or after
          set_live's own TIMER ON, whichever the 2230 counts from.

        A reference this reading contradicts is dropped first: live with its timer on
        at a delay of d s, the channel's count can't have started d s or more ago (it
        would have turned off by now), so it went off and on again unseen.

        Option B (the owner's, fix rounds 1 and 2), on whichever delay is chosen: by
        the bench's model the count runs from when the channel went live, so from
        its earliest sighting this stretch (``_live_first``), or from before the
        2230 was last in local mode (a hint, if it stayed on); a delay that puts in
        the past would switch it off at once, so it is refused, naming a timer_s
        that keeps it on, reckoned the same way, "none", and turning it off and on.
        A delay past the 2230's longest, TIMER_MAX_S, is refused too, naming the most
        ``timer_s`` that fits."""
        unit = self.unit.name
        clock = ctx.clock()
        delay_now = now["timer_s"]

        def contradicted(ref: LiveSince | None) -> bool:
            return (
                ref is not None
                and now["timer_on"] is True
                and delay_now is not None
                and ref.at <= clock - delay_now
            )

        seen = self._live_since.get(channel)
        if contradicted(seen):
            seen = LiveSince(clock, False, True, SAW_TIMED)
            self._live_since[channel] = seen
        for store in (self._live_first, self._live_hints):
            if contradicted(store.get(channel)):
                store.pop(channel, None)  # it went off and on again since
        elapsed: float | None = None
        # untested: keithley-timer-was-off
        if seen is None or not (seen.confirmed or seen.timer_on is True):
            delay, basis = float(max(timer_s - 1, 1)), "timer_s"
        else:
            elapsed = clock - seen.at
            delay = timer_delay(elapsed + timer_s)
            basis = "confirmed" if seen.confirmed else "sighting"
            if delay > TIMER_MAX_S:
                self._too_long(ctx, channel, seen, elapsed, delay, timer_s)
            if seen.command_at is not None:
                # The delay is rounded down. Even a sub-second confirmation
                # gap can put a one-second request in the past.
                longest = clock - seen.command_at
                shortest = math.floor(longest) + 1
                if now["timer_on"] is True and delay_now is not None:
                    # Still live, so the current delay hasn't elapsed either.
                    shortest = min(shortest, math.ceil(delay_now))
                if delay < shortest:
                    need = shortest - math.floor(elapsed)
                    raise ToolError(
                        f"{channel}'s timer may have counted {longest:g} s since the"
                        f" master command. With timer_s {timer_s} the {delay:g} s"
                        " delay could switch it off at once. Nothing was written.",
                        unit=unit,
                        next_step=(
                            f"Increase timer_s. The shortest that keeps it on now is {need}."
                            f" Check again before retrying. {STILL_OFF}"
                        ),
                    )
        first, hint = self._live_first.get(channel), self._live_hints.get(channel)
        local = hint is not None and (first is None or hint.at < first.at)
        earliest = hint if local else first
        if (
            earliest is not None
            and seen is not None
            and basis != "timer_s"
            and earliest.at >= seen.at
        ):
            earliest = None  # no earlier than the delay's own reference
        if earliest is None or earliest.at + delay > clock:
            return LiveTimer(delay, basis, seen, elapsed, earliest, local)
        # By the bench's model this delay is already past: the write would switch
        # the channel off at once. Refuse, with nothing written.
        if basis == "timer_s":
            need = math.floor(clock - earliest.at) + 2  # its delay: timer_s - 1
        else:
            assert elapsed is not None
            need = math.floor(clock - earliest.at - math.floor(elapsed)) + 1
        base = time.time() - clock
        since = due_text(base + earliest.at)
        if need <= TIMER_MAX_S:
            # The check runs again after the user's approval, which takes their
            # time: suggest two minutes' room, in whole minutes (fix round 1).
            suggested = min(math.ceil((need + 120) / 60) * 60, TIMER_MAX_S)
            longer = (
                f"timer_s {suggested} or more keeps it on, if it stayed on since"
                f" {since} (a suggestion, with room for the approval: the shortest"
                f" that keeps it on now is {need}, a second more for each second until"
                f" the call; timer_s N then turns it off by about N s after {since});"
                " or "
            )
        else:
            longer = "no timer_s keeps it on, if it stayed on since then; "
        if local:
            what = (
                f"{channel} was on at {since} ({earliest.source}), but {self._name(ctx)} was"
                " back in local mode since, so this service can't confirm"
                f" {channel} stayed on since {since}. If it did,"
            )
        else:
            what = f"{channel} has been on since {since} ({earliest.source}), so"
        credit = (
            f" (a delay of {delay:g} s, crediting no time already live:"
            f" {_timer_off_reason(seen)})"
            if basis == "timer_s"
            else ""
        )
        raise ToolError(
            f"{what} its output timer has been counting since then at the latest"
            f" ({self._name(ctx)} counts from when {channel} went live), so timer_s {timer_s}"
            f"{credit} would switch it off at once; nothing was written",
            unit=unit,
            next_step=(
                f'{longer}timer_s "none" turns its timer off (the user\'s approval'
                " only, never under an arming grant); or turn every output off"
                f" ({unit}_output_off with no channels) and on again with"
                f" {unit}_output_on, which starts a fresh count. To keep a count for"
                " a later set_live, reserve the supply first (bench_reserve): it then"
                f" stays in remote, where nothing restarts a count unseen; {STILL_OFF}"
            ),
        )

    def _too_long(
        self,
        ctx: SequenceContext,
        channel: str,
        seen: LiveSince,
        elapsed: float,
        delay: float,
        timer_s: int,
    ) -> None:
        """Refuse (ToolError) a delay past the 2230's longest, TIMER_MAX_S."""
        unit = self.unit.name
        most = math.floor(TIMER_MAX_S - elapsed)
        fits = (
            f"timer_s {most} is the most that fits now (less by the time until"
            " the next call)"
            if most >= 1
            else "no timer_s fits now"
        )
        raise ToolError(
            f"{channel}'s output timer has been counting at least {elapsed:.0f} s"
            f" (counted {seen.source}), and {self._name(ctx)} counts it from when"
            f" {channel} went live, so timer_s {timer_s}"
            f" needs a delay of {delay:g} s, past {self._name(ctx)}'s longest, {TIMER_MAX_S}"
            f" s: {fits}, so nothing was written",
            unit=unit,
            next_step=(
                "call again with a timer_s that fits, or turn every output off"
                f" ({unit}_output_off with no channels) and on again with"
                f" {unit}_output_on, which starts a fresh count; {STILL_OFF}"
            ),
        )

    def _sooner(
        self, snap: Mapping[str, Any], changed: str, due_wall: float, base: float
    ) -> list[str]:
        """A line for each other live output whose own timer ends before the one that
        ``changed`` now has: a live change moves one deadline, not the others'."""
        lines = []
        for name in self._outputs(self._combine):
            channel = snap["channels"][self._carrier(name)]
            seen = self._live_since.get(self._carrier(name))
            if name == changed or seen is None or channel["timer_on"] is not True:
                continue
            if channel["live"] != "on" or channel["timer_s"] is None:
                continue
            due = base + seen.at + channel["timer_s"]
            if due < due_wall:
                lines.append(
                    f"{name} keeps its own timer and turns off sooner, by {due_text(due)}"
                )
        return lines

    def _timer_note(
        self,
        ctx: SequenceContext,
        channel: str,
        timer: LiveTimer,
        timer_s: int,
        due_wall: float,
        base: float,
    ) -> str:
        """What set_live's result says of the deadline it set, honestly: by when
        (``due_text``, rounded up, dated unless today), and, for a delayed
        confirmation or a sighting, how early it may fire. With an earlier
        sighting, when the bench's model has it turn off. ``base`` turns the
        worker's clock into wall time."""
        unit = self.unit.name
        off = (
            f"{channel} turns itself off by {due_text(due_wall)}, {timer_s} s after this"
            f" change (its output timer), unless {unit}_output_off comes first"
        )
        seen, earliest = timer.since, timer.earliest
        likely = ""
        if earliest is not None and timer.delay is not None:
            when = due_text(base + earliest.at)
            confirm = (
                f", but {self._name(ctx)} was in local mode since, so this service can't confirm"
                " it stayed on"
                if timer.local
                else ""
            )
            likely = (
                f". {channel} was on at {when} ({earliest.source}){confirm}: if it"
                " stayed on, by the bench's model (a count from when it went live) it"
                f" turns off by about {due_text(base + earliest.at + timer.delay)}"
            )
        if timer.basis == "confirmed" and seen is not None:
            if seen.command_at is not None:
                gap = math.ceil((seen.at - seen.command_at) * 1000) / 1000
                return (
                    f"{channel} turns itself off by {due_text(due_wall)} unless"
                    f" {unit}_output_off comes first. This service counts from {seen.source}"
                    f" and rounds the delay down to {timer.delay:g} s."
                    f" The timer may fire up to {gap:g} s sooner than due_by"
                    " because it could have started at the master command."
                )
            return (
                f"{off}: {self._name(ctx)} counts the timer from when {channel} went live,"
                f" {timer.elapsed:.0f} s before this change ({seen.source}), so its"
                f" delay is now {timer.delay:g} s"
            )
        if timer.basis == "sighting" and seen is not None:
            return (
                f"{off}, at the latest, and may fire sooner: {self._name(ctx)} counts the timer"
                f" from when {channel} went live, and its count had started by"
                f" {due_text(base + seen.at)}, {seen.source}, {timer.elapsed:.0f} s"
                f" before this change, so its delay is now {timer.delay:g} s; it fires"
                f" sooner by however long it had been counting before then{likely}"
            )
        under = " (a second under timer_s, for the latter)" if timer_s > 1 else ""
        sooner = (
            likely if likely else f", due at once if {channel} had been live that long"
        )
        return (
            f"{off}, at the latest, and may fire sooner: {_timer_off_reason(seen)}, so"
            f" {self._name(ctx)} may count the timer from when {channel} went live, or from"
            f" this change's TIMER ON: its delay is now {timer.delay:g} s{under}"
            f"{sooner}"
        )

    def _kept_timer(
        self, ctx: SequenceContext, channel: str, now: dict[str, Any]
    ) -> int | str:
        """For a set_live that names no timer: the timer_s with which ``_live_timer`` sets
        the delay that the channel has already."""
        on, delay, seen = now["timer_on"], now["timer_s"], self._live_since.get(channel)
        if on is False:
            return NO_TIMER
        if on is None or delay is None:
            raise ToolError(
                f"{channel}'s timer couldn't be read, so it can't be kept",
                unit=self.unit.name,
                next_step=f"nothing was changed; give timer_s, or try again; {STILL_OFF}",
            )
        elapsed = 0.0 if seen is None else ctx.clock() - seen.at
        if seen is not None and elapsed >= delay:
            return math.floor(delay)  # it went off and on again unseen
        counted = seen is not None and (seen.confirmed or seen.timer_on is True)
        if not counted:
            return min(math.floor(delay) + 1, TIMER_MAX_S)
        return math.ceil(delay - elapsed)

    def _no_timer_armed(self, ctx: SequenceContext, timer_s: int | str | None) -> None:
        """Refuse timer_s "none" on the arming route before anything is sent (fix
        round 2, Sol 1; bench_armed_call and the commit refuse it too)."""
        if timer_s in (None, NO_TIMER) and ctx.authority.route == "arming":
            raise ToolError(
                NO_TIMER_UNDER_GRANT,
                unit=self.unit.name,
                next_step=f"nothing was sent; {STILL_OFF}",
            )

    @staticmethod
    def _timer_took(timer: LiveTimer, on: bool | None, delay: float | None) -> bool:
        """Whether a readback shows set_live's timer as it was written: off for
        timer_s "none", else armed at its delay."""
        if timer.delay is None:
            return on is False
        return _timer_armed(on, delay, timer.delay)

    def _set_live(
        self,
        ctx: SequenceContext,
        channel: str,
        volts: float | None,
        amps: float | None,
        expect_before: Expect,
        timer_s: int | str | None,
        high_voltage: str | None,
    ) -> SetLiveResult:
        """set_live (brief steps 1 to 7). After the commit, with the selection
        verified again: the output timer (``_live_timer``), read back armed as
        written, and only then the setpoints, so a fault or a refused timer write
        never leaves a new setpoint live without its timer (the final review's
        F1). For timer_s "none", the setpoints and then the timer."""
        unit = self.unit.name
        self._no_timer_armed(ctx, timer_s)
        snap = None
        try:
            with self.write_sequence(ctx) as found:
                if self._combine != "NONE" and self._combination() is None:
                    raise self._combined_refusal(
                        ctx, found, f"set_live cannot change {channel} independently"
                    )
                # The output asked for (CH1 is the combined one in its mode), judged
                # by its own row and committed under its name; the channel that
                # carries it is the one read and written (design §5).
                (output,) = self._mapped([channel])
                channel = self._carrier(output)
                snap = self._framed()
                snap["master"] = master = _bit(ctx.query("output.state"))
                # 2 and 3. The channel, with a verified selection.
                self._select(ctx, channel)
                now = snap["channels"][channel]
                self._read_settings(ctx, master, now, channel)
                before = _settings(now)
                held_v, held_a = self._check_live(ctx, channel, now, expect_before)
                # 4. The final values: the new ones, or what it holds; checked as
                # stated and as the 2230 will hold them (QUANTUM).
                final_v = held_v if volts is None else quantized(volts)
                final_a = held_a if amps is None else quantized(amps)
                commit_v = held_v if volts is None else max(volts, final_v)
                commit_a = held_a if amps is None else max(amps, final_a)
                problems = self._limit_problems(ctx, output, now, commit_v, commit_a)
                if problems:
                    raise ToolError(
                        "; ".join(problems),
                        unit=unit,
                        next_step=(
                            "nothing was changed; ask for less, or raise the bench"
                            f" file's limit with the user; {STILL_OFF}"
                        ),
                    )
                self._check_high_voltage(ctx, {output: final_v}, high_voltage)
                # 5. The timer's delay, reckoned just before the commit; or none.
                if timer_s is None:
                    timer_s = self._kept_timer(ctx, channel, now)
                if timer_s == NO_TIMER:
                    timer = LiveTimer(None, "none", None, None)
                else:
                    timer = self._live_timer(ctx, channel, now, timer_s)
                # 5b. The mode again, as output_on's recheck: a combine or uncombine
                # from the panel since begin_write would send what was approved for
                # one output to another.
                mode = self.read_mode(ctx)
                if output not in usable_outputs(self.layout, mode):
                    why = refusal(output, self.layout, mode, unit) or (
                        f"{output} means {output_for(self.layout, output, mode)} there"
                    )
                    raise ToolError(
                        f"{self._combine_read_text(ctx, self._combine_reply)}: {why}",
                        unit=unit,
                        command="INSTRUMENT:COMBINE?",
                        next_step=(
                            f"nothing was changed; {self._retry(ctx)}; {STILL_OFF}"
                        ),
                    )
                # 6. The point of no return.
                self._check_high_voltage(ctx, {output: final_v}, high_voltage)
                changes = self._timer_changes(
                    snap, [channel], NO_TIMER if timer.delay is None else timer.delay
                )
                found_timers = snap
                snap = self._mark_unknown(ctx, snap, [channel])
                op_id = ctx.commit(
                    Effect.ENERGIZE,
                    {
                        "channel": output,
                        "volts": volts,
                        "amps": amps,
                        "expect_before": {
                            "volts": expect_before.volts,
                            "amps": expect_before.amps,
                        },
                        "timer_s": timer_s,
                        "delay_s": timer.delay,
                        "changes": changes,
                        "serial": self.unit.known_as,
                        **({"high_voltage": high_voltage} if high_voltage else {}),
                    },
                    values={output: ChannelLimit(volts=commit_v, amps=commit_a)},
                    timer_s=timer_s,
                )
                self._begin_run(op_id, changes, found_timers)
                # 7. With the selection verified again: the timer, read back armed;
                # then the setpoints. A timer is turned off last instead, once both
                # read back, so the channel keeps the old one if a stop comes between
                # the writes or a setpoint doesn't take.
                try:
                    self._select(ctx, channel)
                except ToolError as e:
                    raise ToolError(
                        f"nothing was written after the approval: {e.what}",
                        unit=unit,
                        command=e.command,
                        next_step=f"{channel} is as it was; {self._retry(ctx)}; {STILL_OFF}",
                    ) from e
                writes = []  # the one being lowered first, never both new highs
                if volts is not None:
                    writes.append(
                        (final_v < held_v, "source.voltage", "volts", final_v)
                    )
                if amps is not None:
                    writes.append((final_a < held_a, "source.current", "amps", final_a))
                writes.sort(key=lambda w: not w[0])

                def write_setpoints() -> None:
                    for _, entry, field, value in writes:
                        ctx.send(entry, {field: value})
                        self._setting_readbacks.add((channel, field))

                if timer.delay is None:
                    write_setpoints()
                    # If one didn't take, the old timer is what still bounds it.
                    volts_read = _number(ctx.query("source.voltage"))
                    amps_read = _number(ctx.query("source.current"))
                    if _within(final_v, volts_read) and _within(final_a, amps_read):
                        ctx.send("output.timer", {"state": False})
                else:
                    ctx.send("output.timer.delay", {"seconds": timer.delay})
                    ctx.send("output.timer", {"state": True})
                delay_read = _number(ctx.query("output.timer.delay"))
                timer_read = _bit(ctx.query("output.timer"))
                self._timer_is(channel, timer_read, delay_read)
                armed_at = ctx.clock()  # after the 2230 took both
                armed = self._timer_took(timer, timer_read, delay_read)
                if armed and timer.basis == "timer_s":
                    # Its count has surely started now, whichever way the 2230
                    # counts: a later set_live counts from here.
                    self._live_since[channel] = LiveSince(
                        armed_at, False, True, ARMED_IT
                    )
                elif armed and timer.delay is None:
                    # Its timer is off from here: a later set_live credits no time
                    # live (fix round 2: a paused count is untested).
                    self._live_since[channel] = LiveSince(
                        armed_at, False, False, NONE_SET
                    )
                if armed and timer.delay is not None:
                    write_setpoints()
                # 8. Read back every channel, the one changed included.
                self.sleep(SETTLE_S)
                snap = self._framed()
                snap["master"] = master = _bit(ctx.query("output.state"))
                failed = self._read_each(ctx, snap, master)
                self._read_measured(ctx, snap, master)
                after = self._output_reading(snap, output)
                readings = (
                    after["volts_set"],
                    after["amps_set"],
                    after["timer_on"],
                    after["timer_s"],
                )
                if (
                    channel in failed
                    or None in readings
                    or not (armed or None not in (delay_read, timer_read))
                ):
                    status = "unknown"
                elif (
                    armed
                    and _within(final_v, after["volts_set"])
                    and _within(final_a, after["amps_set"])
                    and self._timer_took(timer, after["timer_on"], after["timer_s"])
                ):
                    status = "done"
                else:
                    status = "failed"
                # When it turns off at the latest: counted from LiveSince, or, for
                # timer_s itself, from when the 2230 took the TIMER ON.
                due = (
                    None
                    if timer.delay is None
                    else timer.since.at + timer.delay
                    if timer.basis != "timer_s" and timer.since is not None
                    else armed_at + timer.delay
                )
                base = time.time() - ctx.clock()  # the worker's clock to wall time
                # Nothing is due once it reads off (Sol 1, fix round 1), or with
                # no timer.
                due_wall = (
                    base + due
                    if due is not None and armed and after["live"] != "off"
                    else None
                )
                ctx.set_outcome(
                    status,
                    {
                        "volts_set": after["volts_set"],
                        "amps_set": after["amps_set"],
                        "timer_on": after["timer_on"],
                        "timer_s": after["timer_s"],
                        "live": after["live"],
                        "delay_s": timer.delay,
                        "due_by": due_wall,
                    },
                )
                notes = [
                    *self._voltage_lines(snap).values(),
                    *self._limited(snap),
                    *self._found_notes(ctx, found),
                ]
                asked = (
                    "turned off (timer_s none)"
                    if timer.delay is None
                    else f"set to {timer.delay:g} s (on)"
                )
                if not armed and timer.delay is not None:
                    notes.append(
                        f"{channel}'s timer read back"
                        f" {_timer_text(delay_read, timer_read)} after it was {asked},"
                        f" so no setpoint was written: it held {held_v:g} V and"
                        f" {held_a:g} A; {unit}_output_off turns it off"
                    )
                elif status != "done":
                    notes.append(
                        f"{channel} reads {after['volts_set']} V and"
                        f" {after['amps_set']} A, its timer"
                        f" {_timer_text(after['timer_s'], after['timer_on'])}, not"
                        f" {final_v:g} V and {final_a:g} A with its timer {asked}"
                    )
                if channel in failed:
                    notes.append(f"{channel} couldn't be read back: {failed[channel]}")
                if due_wall is not None:
                    notes.append(
                        self._timer_note(ctx, channel, timer, timer_s, due_wall, base)
                    )
                    notes += self._sooner(snap, output, due_wall, base)
                elif armed and timer.delay is None and after["live"] == "off":
                    notes.append(
                        f"{channel} reads off after the change. Its output timer is off,"
                        " as approved (timer_s none), but may have run out before that"
                    )
                elif armed and timer.delay is None:
                    notes.append(
                        f"{channel}'s output timer is off, as approved (timer_s"
                        f" none): it stays on until {unit}_output_off or bench_safe"
                        " turns it off"
                    )
                elif armed:
                    notes.append(
                        f"{channel} reads off after the write, at its readback: its"
                        " output timer, which counts from when it went live, had"
                        f" reached the delay set, {timer.delay:g} s, so {self._name(ctx)}"
                        " turned it off (its enable stays on); nothing is due."
                        f" {unit}_output_on turns it on again with a fresh timer once"
                        " every output is off"
                    )
                timer_before = _timer_text(before.timer_s, before.timer_on)
                notes.append(f"{channel}'s timer was {timer_before} before this call")
                if (carried := self._carried_note([output])) is not None:
                    notes.insert(0, carried)
                result = SetLiveResult(
                    before=before,
                    after=_settings(after),
                    measured=_measured(after),
                    timer=_timer(after),
                    due_by=due_wall,
                    approved_via=ctx.authority.route,
                    op_id=op_id,
                    notes=notes,
                )
                set_to = after["volts_set"], after["amps_set"]
                result._shown = tuple(shown_set(output, *set_to))
        finally:
            self._store(ctx, snap)
        return result

    def _setup_save(self, ctx: SequenceContext, slot: int) -> SetupSaveResult:
        """setup_save (brief): read the settings, journal them with the unit and its
        connection generation at the commit, then ``*SAV``. An error in the queue
        after it makes the outcome unknown: the slot can't be read back."""
        snap = None
        try:
            with self.write_sequence(ctx) as found:
                if self._combine != "NONE":
                    raise self._combined_refusal(
                        ctx,
                        found,
                        f"{self.unit.name}_setup_save cannot save a combined setup",
                    )
                snap = _blank(self.layout.channels)
                self._read_state(ctx, snap, posetup=True)
                snap["observed_at"] = time.time()
                saved = {
                    name: _settings(snap["channels"][name])
                    for name in self.layout.channels
                }
                op_id = ctx.commit(
                    Effect.DESTRUCTIVE,
                    {
                        "slot": slot,
                        "snapshot": copy.deepcopy(snap),
                        "instrument_serial": self.unit.instrument_serial,
                        "generation": ctx.unit.generation,
                    },
                    values={},
                )
                ctx.send("common.sav", {"slot": slot})
                notes = self._found_notes(ctx, found)
                errors = self._drain_errors(ctx)
                if errors:
                    ctx.set_outcome("unknown", {"errors": errors})
                    notes.append(
                        f"{self._name(ctx)} reported errors after *SAV {slot}, so slot {slot} may"
                        f" not hold these settings: {'; '.join(errors)}"
                    )
        finally:
            self._store(ctx, snap)
        return SetupSaveResult(slot=slot, saved=saved, op_id=op_id, notes=notes)

    # Tools

    async def _submit[T](
        self,
        call: CallContext,
        name: str,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
        outlives_stops: bool = False,
    ) -> T:
        """Run ``fn`` as one sequence on this unit's worker (Task 18's App holds
        them)."""
        worker = call.app.workers[self.unit.name]
        return await worker.submit(
            fn,
            label=f"{self.unit.name}_{name}",
            authority=call.authority,
            writes=writes,
            outlives_stops=outlives_stops or name == "limits_lower",
            deadline_s=SEQUENCE_S,
        )

    def _status(self, ctx: SequenceContext) -> SupplyStatus:
        snap = None
        try:
            with self._reading(ctx) as found:
                snap = _blank(self.layout.channels)
                self._read_state(ctx, snap, posetup=True)
                count = len(self.layout.channels)
                all_channels = {"channel": "ALL"}
                self._measure_volts(ctx, snap)
                self._judge_paired_member(ctx, snap, measure=False)
                if self._combine in PAIRED_MODES:
                    # CH2's own current isn't readable here: ALL's CH2 slot repeats
                    # CH1's (bench 2026-12-12 13:14:40Z), and CH2's own query was
                    # never sent (R71).
                    amps = [
                        None
                        if name == "CH2"
                        else _number(ctx.query("measure.current", {"channel": name}))
                        for name in self.layout.channels
                    ]
                else:
                    amps = _numbers(ctx.query("measure.current", all_channels), count)
                for name, a in zip(self.layout.channels, amps, strict=True):
                    snap["channels"][name]["amps"] = a
        finally:
            self._store(ctx, snap)
        turned_on_by = ctx.unit.turned_on_by
        managed = (
            set(self._connect_cap_targets(ctx))
            if ctx.bench_frozen
            else {name for name in self.layout.channels if self._managed(name)}
        )
        if snap["combine"] != "NONE":
            managed.difference_update(COMBINED_CHANNELS)
        channels = {}
        # The active combined output, read through its carrier (design §5), with
        # its own row's limits; never off on the carrier alone.
        pair = combination_for(self.layout, snap["combine"])
        rows = dict(snap["channels"])
        if pair is not None:
            rows[pair.output] = self._output_reading(snap, pair.output)
        for name, c in rows.items():
            if c["vlimit"] is None or c["vlimit_on"] is None:
                cap = "unread"
            elif c["vlimit_on"] is False:
                cap = "off"
            elif name in managed:
                cap = "managed"
            else:
                cap = "found, not managed by Beamfind"
            channels[name] = ChannelStatus(
                **{field: c[field] for field in _STATUS_FIELDS},
                regulation=_regulation(c),
                cap=cap,
                found_on=c["live"] == "on" and name not in turned_on_by,
                no_timer=c["live"] == "on" and c["timer_on"] is False,
                limits=dict(
                    self.policy(output_for(self.layout, name, snap["combine"]))
                ),
                part_of=(
                    pair.label if pair is not None and name in pair.members else None
                ),
            )
        untimed = [
            f"{name} on, no timer: it stays on until it is turned off"
            for name, c in channels.items()
            if c.no_timer
        ]
        found_on = [name for name, c in channels.items() if c.found_on]
        notices = [*ctx.unit.notices, *self.limit_notices()]
        frozen = ctx.frozen_notice
        if frozen is not None:
            notices.append(frozen)
        notices += output_readings.whose(ctx.unit, found_on)
        if ctx.looking:
            found = []  # noted already
        elif not found:
            # What on_connect found in the error queue has been reported, and the
            # queue is drained now.
            self._clear(ctx, "connect-errors")
            self._clear(ctx, "cap-errors")
        model, firmware = status_identity(ctx.unit.identity)
        return SupplyStatus(
            observed_at=snap["observed_at"],
            master=snap["master"],
            posetup=snap["posetup"],
            combine=snap["combine"],
            channels=channels,
            model=model,
            firmware=firmware,
            notices=notices,
            notes=[
                *self._voltage_lines(snap).values(),
                *self._limited(snap),
                *untimed,
                *self._found_notes(ctx, found),
            ],
        )

    @tool(name="status", title="Supply status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> SupplyStatus:
        """Read the supply's settings and check which outputs are on.
        Reports the Keithley 2220/2230's master output, POSetup and combine mode.
        For each channel it reports whether it's enabled and whether it's live,
        its setpoints, measured volts and amps, voltage cap and output timer, and
        whether it's at its current limit, where its voltage isn't held.
        CH3 exists on 2230 models only.
        Briefly enters remote to read the true per-channel settings, then hands the
        panel back as it was. The read leaves output settings unchanged but clears
        status events and the error queue (*CLS). Connecting first may apply a
        requested voltage cap and lower an off channel's voltage setting."""
        return await self._submit(call, "status", self._status, writes=False)

    @tool(name="configure", title="Configure supply channels", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Change settings or combine channels on the supply without turning any output on.
        While a channel is off, set its voltage or current limit, enable it or
        disable it. Refused for a live channel's setpoints (set_live changes
        those, with the user's approval), for enabling a channel while the
        master output is on, and for values above the bench file's limits or the
        supply's cap. With the master and every output off, combine CH1 and CH2
        in series or parallel, or leave a mode with combine="off". Output settings
        follow the mode change. The new limits must allow the mode change's
        reset to 1 V and 0.1 A. Reports settings before and after."""
        wanted = dict(args.channels)
        self._refuse_lacking("configure", wanted, limits=True)
        return await self._submit(
            call,
            "configure",
            lambda ctx: self._configure(ctx, wanted, args.combine),
            writes=True,
            # One that only disables channels takes energy away, as a stop does.
            outlives_stops=args.combine is None
            and all(
                change.model_dump(exclude_none=True) == {"enabled": False}
                for change in wanted.values()
            ),
        )

    @tool(name="output_off", title="Turn off supply outputs", effect=Effect.CONFIGURE)
    async def output_off(self, call: CallContext, args: OutputOffArgs) -> SafeReport:
        """Turn supply outputs off. Without channels, which is what people mostly want, it
        turns the whole supply off and leaves the enables alone. Name channels only if
        others have to stay on.
        In series or parallel, or if the mode is unknown, naming CH1 or CH2
        stops all outputs, even CH3 if present.
        Stopping some by name while another is enabled also disables them, so a later
        output_on leaves them off until configure enables them. If no other is enabled,
        they stay enabled. To keep one ready at 0 V, use set_live.
        Never asks, jumps the queue, and works past leases, a restart and faults.
        Recovery from a fault stops the whole supply. Another session or a grant
        can turn an output on again. The result says so.
        Reports each channel as off, on or unknown, with its readings."""

        def stop(ctx: SequenceContext, named: list[str] | None) -> SafeReport:
            if ctx.identity_delegated:
                return self.emergency_off(ctx)
            # A combined output names its members, in any mode (design §8): CH1 and CH2
            # then widen to the master off whenever the supply may be paired.
            channels = named and list(
                dict.fromkeys(m for n in named for m in members_of(self.layout, n))
            )
            if channels and set(channels) == set(self.layout.channels):
                channels = None  # the main switch alone: every enable stays as it was
            return self._turn_off(ctx, channels, advise=True, read_mode=True)

        known = (*self.layout.channels, *self.layout.combined_outputs)
        return await self.own_stop(
            call, args.channels, known, stop, deadline_s=SEQUENCE_S
        )

    @tool(
        name="preview_output_on",
        title="Preview turning supply outputs on",
        effect=Effect.PASSIVE,
    )
    async def preview_output_on(
        self, call: CallContext, args: PreviewOnArgs
    ) -> PreviewOnResult:
        """Preview which supply outputs would turn on and at what settings.
        When an armed turn-on runs, the timer must still fit any time left on the grant.
        The preview reads the settings for output_on without changing them.
        Connecting first may apply a requested voltage cap and lower an off
        channel's voltage setting.
        The master switch turns on every enabled channel, so will_go_live is each
        enabled channel, and expect gives the setpoints each of them holds. If a
        channel you name is disabled, both are empty and blocked says so. timer_s is the
        bench file's timer_default_s, or none: a timer is only for who asks.
        If this session has an arming grant for the supply with a time limit, the
        preview caps timer_s at the grant's remaining time minus one minute (minimum
        one second). blocked lists every reason output_on would refuse now (such as
        "the master is on"). output_on installs a cap
        only where the bench file asks for one.
        If the user asks for a time, give it as timer_s.
        Then call output_on with channels = will_go_live, this expect and timer_s, and
        approval_notes as notes, to turn on all of them in one call, from every output
        off. Pass high_voltage word for word when present. First tell the user
        which other channels will light, and at what. Change or disable one only if
        they ask. To
        preview a live change, give its final setpoints in proposed. This changes
        only high_voltage, leaving expect and blocked about the current settings.
        Reads as status does: it briefly enters remote and hands the panel
        back as it was, which clears the supply's status event registers and error
        queue (*CLS)."""
        channels = list(args.channels)
        self._refuse_lacking(
            "preview_output_on", [*channels, *(args.proposed or {})], limits=True
        )
        timer_s, capped = self._proposed_timer(call, args.timer_s)
        result = await self._submit(
            call,
            "preview_output_on",
            lambda ctx: self._preview(ctx, channels, args.proposed, timer_s),
            writes=False,
        )
        # If the worker also delivered this notice as the first connection note,
        # keep that copy in place with the other connection notes.
        notes = result.notes
        if notes and notes[0].startswith(UNTESTED) and notes[0] in notes[1:]:
            del notes[notes.index(notes[0], 1)]
        return result.model_copy(update={"notes": [*notes, *capped]})

    def _proposed_timer(
        self, call: CallContext, asked: int | str | None
    ) -> tuple[int | str, list[str]]:
        """The timer that the preview proposes, and a note if a grant caps it. One that was
        asked for stays, since the user can approve it without the grant. Ruling R78
        (the re-review's Opus N4): an armed call's timer must end within its grant (R76,
        D2(a)), so under this session's grant on this unit it is capped at the grant's
        seconds left, less GRANT_SLACK_S for the calls in between (at least 1 s), unless it
        has no time limit."""
        if asked is not None:
            return asked, []
        timer_s = self.unit.timer_default_s or NO_TIMER
        arming = getattr(call.app, "arming", None)
        session = getattr(call.session, "token", None)
        grant = arming.active(session) if arming and session else None
        if grant is None or self.unit.name not in grant.envelope:
            return timer_s, []
        left = grant.expires_monotonic - call.app.monotonic()
        if timer_s == NO_TIMER:  # which no grant allows
            timer_s = DEFAULT_TIMER_S
        if left == math.inf:
            return timer_s, []
        cap = max(1, math.floor(left - GRANT_SLACK_S))
        if timer_s <= cap:
            return timer_s, []
        return cap, [
            (
                f"timer_s is {cap} s, not the supply's {timer_s} s: this session's"
                f" arming grant has {left:.0f} s left, and an armed call's timer must end"
                " within it"
            )
        ]

    @tool(
        name="output_on",
        title="Turn on all enabled supply outputs",
        effect=Effect.ENERGIZE,
    )
    async def output_on(self, call: CallContext, args: OutputOnArgs) -> OutputOnResult:
        """Turn on every enabled channel of the supply. It enables none itself.
        In series or parallel, CH1 means CH1 and CH2.
        With timer_s="none", outputs stay on until switched off.
        The user approves each call. This switches on the master output.
        It works only with every output off. Call
        preview_output_on first and pass its will_go_live as channels, its expect,
        its timer_s and its approval_notes as notes. Both channels and expect must name every enabled channel,
        with the setpoints the supply holds now: they all light in one call.
        Tell the user about the ones they didn't mention. Disable one, or change
        its setpoints, only if they ask. A disabled channel stays off: configure
        enables it if they want it on.
        The supply turns each output off after timer_s seconds unless you
        choose "none" to disable the timers. Only the user can approve "none".
        An arming grant never covers it.
        Once every output reads off, Beamfind sets each output's own timer back to what
        it was before. The notes say what that is.
        Just before acting Beamfind reads everything again and
        refuses if anything differs from expect, or is above the bench limits or the
        supply's caps, giving back the expect the supply's state asks for. Before the
        master goes on it installs a voltage cap only where the bench file asks for
        one and sets each channel's timer, reading each back.
        Reports each channel on, off or unknown,
        with measured volts and amps and its timer. Like every supply tool that
        writes, it clears the supply's status event registers and error queue
        (*CLS)."""
        channels = list(args.channels)
        expect = dict(args.expect)
        self._refuse_lacking("output_on", [*channels, *expect], limits=True)
        return await self._submit(
            call,
            "output_on",
            lambda ctx: self._output_on(
                ctx, channels, expect, args.timer_s, args.high_voltage, args.notes
            ),
            writes=True,
        )

    @tool(name="set_live", title="Change a live supply output", effect=Effect.ENERGIZE)
    async def set_live(self, call: CallContext, args: SetLiveArgs) -> SetLiveResult:
        """Raise or lower a live supply output's voltage, current limit or both, and set or disable its timer if the user asks for that.
        Without timer_s, its timer stays as it is.
        With timer_s="none", the supply won't turn that output off automatically.
        While combined, name the combined output (V1+V2 in series or I1+I2 in
        parallel). CH1 means that output and CH2 accepts only a turn-off.
        If the resulting voltage exceeds its line, even on an amps-only change,
        pass high_voltage from preview_output_on with the proposed setpoints.
        The user approves each call. expect_before gives the output's
        setpoints as they are now (status gives them), and the call is refused if
        they differ; the new values must be within the bench limits and the supply's
        cap. timer_s is how long the channel may stay on after the change, at most:
        the supply counts its output timer from when the channel went live, so the
        timer's delay becomes the time it has been live plus timer_s (refused past
        the supply's 60000 s), read back armed before the setpoints are written, a
        lowered one first. The delay rounds down to whole seconds. For a channel
        this service turned on and held in remote, it counts from confirmation.
        If confirmation was delayed, the timer may fire sooner by up to the time
        from the master command to confirmation. A channel first seen live may
        have been counting even longer. due_by and the notes say when.
        If the delay could already have elapsed given the command time or an
        earlier sighting, the refusal names the shortest timer_s that keeps it on.
        To keep the count between calls, reserve the supply first (bench_reserve).
        It then stays in remote, where nothing restarts a count unseen.
        timer_s "none" turns the channel's timer off instead, so it stays on until
        turned off. Only the user can approve this, never an arming grant.
        Reports the channel before and after, its measured volts and amps, and its
        timer. Like every supply tool that writes, it clears the supply's status event
        registers and error queue (*CLS)."""
        if not SET_LIVE_ENABLED:
            # Ruling R76 (D1(b)): before any I/O, journal entry or queueing.
            raise ToolError(
                SET_LIVE_DISABLED.format(unit=self.unit.name),
                unit=self.unit.name,
                next_step=SET_LIVE_INSTEAD.format(unit=self.unit.name),
            )
        self._refuse_lacking("set_live", [args.channel], limits=True)
        return await self._submit(
            call,
            "set_live",
            lambda ctx: self._set_live(
                ctx,
                args.channel,
                args.volts,
                args.amps,
                args.expect_before,
                args.timer_s,
                args.high_voltage,
            ),
            writes=True,
        )

    @tool(
        name="setup_save",
        title="Overwrite a saved supply setup",
        effect=Effect.DESTRUCTIVE,
    )
    async def setup_save(
        self, call: CallContext, args: SetupSaveArgs
    ) -> SetupSaveResult:
        """Replace the selected numbered setup with the supply's current settings.
        These include voltage settings, current limits, enabled channels, voltage caps and timers.
        The user approves each call. Choose a setup number from 1 to 30.
        Beamfind reads the settings just before saving and returns them.
        The journal records the supply, the settings and the setup number.
        Recalling a setup isn't offered.
        Like every supply tool that writes, it clears the supply's status
        event registers and error queue (*CLS)."""
        return await self._submit(
            call,
            "setup_save",
            lambda ctx: self._setup_save(ctx, args.slot),
            writes=True,
        )
