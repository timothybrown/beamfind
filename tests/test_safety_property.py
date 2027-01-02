"""The safety invariant as a property test (Design 14; plan Task 26).

The hypothesis state machines drive a whole simulated App through the SDK's
in-memory ``Client``, as Claude Code meets it (the legacy era), with random sequences
of tool calls, direct commands, front-panel actions, replugs, power cycles, cancelled
calls and fake-clock advances. After every step an oracle checks the core invariant
against the simulator's own record of every change (``Sim2230.transitions``):

    no output goes live, no live setpoint changes and no protection is loosened
    without a matching user approval (a prompted call or an arming grant) journaled
    in the same step.

- **NoApproval** calls no marked tool but bench_reclaim, so nothing may energize at
  all, and no output timer is ever on.
- **WithGrant** (and **WithGrantCountingFromTimerOn**, the same on the sim's other
  timer branch, with fewer examples) holds a grant the user approved (bench_arm,
  supply CH1 for 60 minutes, as a rule up to 5 V and 0.5 A, drawn within CH1's
  limits): whatever energizes must be inside it. Two of its rules must
  succeed, so a server that refuses everything fails: an armed supply_output_on with
  the preview's expect, from the master off with only CH1 enabled and inside the
  envelope; and an armed supply_set_live inside the envelope, with the expect_before
  status gives, on CH1 live inside it, its timer_s drawn within the grant's time
  left, as the turn-on's is. The oracle holds what set_live leaves live to its
  timer_s after the commit (rule 1; bench 2026-12-12, the sim's timer).

- **WithRaise** grants as WithGrant does and approves supply_limits_raise
  prompts only. It records the arguments at the client, independently of the
  journal, and checks that a raise never expands an existing grant.

All three run on both channel layouts (Task 7b): as written, on the
2230's three channels, and as **NoApproval2220**, **WithGrant2220** and **WithRaise2220**, the same
machines on a two-channel 2220-30-1 whose bench file names CH1 and CH2.
The tool calls still draw CH1 to CH3, so on the 2220 a CH3 draw meets the driver's
refusals, and the oracle judges every message against the layout's channels; the
panel draws only the layout's. Where a rule leans on CH3 as a channel outside every
combined output and outside the grant, the 2230's rule keeps it, and the 2220 runs a
counterpart on CH2 in independent outputs. The live-recovery rules and the helpers
use the layout's holder (``holder``): CH3 on the 2230, CH2 on the 2220, even in
series or parallel. The 2220's firmware is one the bench hasn't checked, so
its machines first draw whether a USBTMC clear drops the live outputs
(``UncheckedClears``; the oracle's rule 3 judges what a clear changes). Where one
does, the live-recovery rules hold the holder off after recovery's clear, and
reported off or unknown, never on (``_holder_after_recovery``).

Beyond the brief's rules, both machines also power-cycle the 2230 and lose a reply on
purpose (the sim's ``ignore_next``), so recovery, quarantine and bench_safe's clear
are reached too. A power cycle draws the panel's Output Recall setting (design §12):
off, the bench unit's setting, every output comes back off (ruling R45); on, those
live within two seconds of the power loss come back on by themselves (the sim's
guess), and the oracle's rule 14 judges what bench_status reports of them. It also
draws the call that meets the new connection first: a status, or a configure, which
a unit the power switch took back from a hold refuses once its connect has only
read, in local mode. And some rules aim at the moments the guards exist for, which
uniformly drawn rules reach too rarely for 300 examples to meet them (shown by
breaking each guard), each with a call that must exercise a guard. In both machines,
these rules set up the state at the panel, as the user might: an enable while the
master is on, new setpoints for a live channel (configure, APPLy, or VOLT and CURR
on the selected channel), and a reply lost while an output is live with and without
the R67 recovery conditions. In WithGrant, on preconditions: an armed turn-on of a
channel the grant doesn't cover, with the preview's own expect, and an armed
set_live above the envelope; the armed turn-on that must succeed sometimes follows a
cap the user changed at the panel, which output_on must install again; and one is
followed by a power cycle with Output Recall on, which brings the channel back on a
new connection, where bench_status must report it found on (rule 14). The direct
commands also include every query command_query sends, as it is sent, so one the
2230 answers only in remote mode is drawn often.

Remote while held (Task 31; Design 5.2): the user's Menu key (``menu``) takes the
panel back from a unit Beamfind holds in remote, and three rules must succeed around
it: a held write keeps remote (``held_write_keeps_remote``: a server that never keeps
remote fails there), a status after the Menu key sees the takeover, and turning off
still works once the unit is taken back. A power cycle while held is a takeover too,
one rule presses Menu just before a mode read whose remote proof then loses its
reply (ruling R72), one presses it, with Output if drawn, in the middle of a held
configure's body (ruling R73), and, in NoApproval, one presses it during a
turn-off's framing, after its takeover check passed: the first call must still turn
every output off (backlog 4), entering remote once more, which the oracle allows a
turn-off's framing alone. (In WithGrant that rule's takeover would keep the armed
rules from the grant's checks: backlog 4's review, Opus I1.)

The user's way back (Task 32): ``reclaim`` is the user approving
``bench_reclaim(["supply"])``. bench_reclaim, which the user approves and which
energizes nothing, is the one marked tool both machines call. NoApproval's "no intent
at all" (item 4) still holds, since a reclaim journals an event, not an intent. When
the supply isn't taken back and A can hold it, the rule first makes a takeover of its
own, judged as a step: a held write, the Menu key, a refused write and, if drawn, a
panel Combine SERIES and back to NONE, which turns CH1's and CH2's caps off
(revision 3.6); and a takeover due but not yet found, a status finds first. So most
drawn reclaims reclaim. Once a reclaim lists the supply, no takeover is due; if
drawn, a held write (the holder's turn-off, or a configure, which a unit taken back
refuses) follows it in a step of its own. It must succeed and keep
remote (a server whose reclaim doesn't give the writes back fails there), and must
re-check the caps first: a connect begins in its step and returns, and every channel
then off has its cap installed if the combine mode is NONE (Task 32 M5, backlog 1: a
server that skips the re-check fails there, which the oracle's item 7 can't see, a
panel change being excused until the next connect). In WithGrant, the user's new
bench_arm while the supply is taken back is refused, naming bench_reclaim, and grants
nothing.

The harness
- Rules are synchronous. Each machine runs its App and its clients in a blocking
  portal (anyio) on one fake clock, with a fake sleep that advances it, and a
  ``Sim2230`` (10 Ω on CH1) on the same clock, so settling, reply delays, timers and
  grant expiry cost no real time. Start-up initialization finishes, and is judged,
  before the first rule. The real worker, driver, transport, journal, leases and arming run: nothing on
  the safety path is replaced.
- Observers call through to the real code and only record: the journal's
  ``intent`` notes the fake time, how many transitions the sim had and the worker's
  running call when each intent was journaled, so a write is ordered after its
  commit; the driver's ``on_connect`` notes what was live (as the sim's next message
  will find it) and the combine mode as it began, whether it returned, and whether
  it only read, the unit being taken back (final review F13, backlog 3); the sim's
  ``on_unanswered_read`` notes each wedge, with the message behind it and whether
  the 2230 was in remote mode. Rule 8's witness (``_ClearWitness``) reads each
  clear's evidence from the wire and the driver's table, within the harness's own
  marks (each connection the worker opens, each framing begun and the sequence it
  is on, each end_write and emergency_off begun): the identity the connection's
  latest ``*IDN?`` read in full and the table accepted, the mode read in remote
  before the failing framing's remote proof, a sign of local mode in that framing,
  and every output read off since its proof; with the driver method that sent the
  clear and the actual mode then.
  The worker's commit notes when each commit passed its second check, after its
  intent (backlog 4's review, Sol 2), with each channel's live state and timer
  deadline then (Sol 2 of the bench follow-up's review). The driver's begin_write, ``_turn_off`` and
  on_connect, and the sim's execution of each message (``_execute``, under its
  lock, after any hold), note each framing and whether a turn-off or on_connect
  began it, and each time one entered remote again after its remote proof failed
  (rule 12e; backlog 4's review, Sol 1, and its re-review, Sol 2). The sim's panel
  actions note which transitions they made with the 2230 in remote mode, where the
  real 2230 ignores every key but Menu: a channel the panel turns off and on again
  there restarts its timer's count where no server can see it (rule 1's allowance
  for set_live, bench 2026-12-12). For rule 14, the sim's execution of each
  message notes each new USB connection and the channels whose live state the 2230
  was asked on the one open now (``_observe_reads``), and the driver's ``_store``
  notes when the call that read the stored snapshot began (``_observe_stores``);
  the oracle gets bench_status's report from the worker's cached state, as
  bench_status builds it, with no call made.
- Panel actions, clock advances, replugs and power cycles generally happen between
  calls. R71 deliberately changes the panel after SYSTEM:LOCAL, within the same
  item, to exercise the handoff, and R72 presses Menu just before a mode read. Tasks
  11, 15, 16 and 19's deterministic tests cover other races with panel actions
  (Design 9.3). The real 2230 ignores every key but Menu in remote mode; the sim
  keeps them working there (the worst case), except that a rule that must select a
  channel at the panel while the 2230 is in remote presses Menu first, as the user
  must.
- Leases run on the fake clock too (``wall``), so the clock rules let them expire;
  with no idle poll (``hand_back_poll_s=None``), the oracle first asks every worker
  to hand back (``request_hand_backs``), as the poll would, and settles.

The oracle is ``safety_oracle.Oracle`` (its docstring lists its rules), judging
every step with the sim's timers run up to now, start-up included: the user left a
cap tighter than the bench file's at the panel (``START_CAP``), which start-up's
connect must keep, and, on the WithGrant machines, CH1's setpoints inside the
grant's envelope.
``test_safety_oracle`` shows the oracle fails a synthetic transcript breaking each
rule, and ``tools/safety_mutants.py`` shows these machines, so judged, catch a set
of broken guards (run it: ``uv run python tools/safety_mutants.py``).
"""

import concurrent.futures
import copy
import errno
import itertools
import json
import math
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Collection, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import patch

import anyio
import anyio.from_thread
import anyio.to_thread
import pytest
from conftest import LIGHT_DIVISOR, FakeClock, property_setting, timed
from hypothesis import HealthCheck, event, find, settings
from hypothesis import strategies as st
from hypothesis.errors import NoSuchExample
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from mcp import Client
from pydantic import ValidationError
from safety_oracle import (
    COMBINED_RATINGS,
    FROZEN_TEXT,
    MEMBERS,
    NO_LIMIT,
    PAIRED,
    RATINGS,
    ApprovedRaise,
    Boundary,
    CapCall,
    ClearEvidence,
    Connect,
    End,
    Grant,
    Install,
    Mark,
    Observed,
    Oracle,
    PanelMode,
    Reentry,
    Rename,
    Shadow,
    Status,
    Step,
    Stop,
    StopRun,
    Voltages,
    Wedge,
    Write,
    grant_problem,
    no_approval,
)

from beamfind import bench_tools, benchfile, daemon
from beamfind.app import SessionInfo
from beamfind.catalog.model import load_catalog
from beamfind.command_tools import _prepared, classify
from beamfind.config import load_bench
from beamfind.instruments import keithley2230 as driver_module
from beamfind.instruments.base import ToolError
from beamfind.instruments.keithley2230 import (
    LAYOUT_2220,
    LAYOUT_2230,
    TIMER_MAX_S,
    Keithley2230,
    Layout,
    OutputOffArgs,
    quantized,
)
from beamfind.server import build_server, current_session
from beamfind.sim.keithley2230 import CHANNELS, SAVE_DELAY_S, Sim2230
from beamfind.sim.keithley2230 import _parse as parse_sim_message
from beamfind.sim.kernel import SimKernelPort
from beamfind.supply.high_voltage import high_voltage_text
from beamfind.workers import Health, Priority, Refused, TurnOffFirst

ROOT = Path(__file__).resolve().parents[1]
# The behavioural tests' bench file: the shipped example's supply, with a voltage
# cap asked for on every channel. Each machine's start draws a bench file of its own
# (``BenchFile``), as often as not with these limits.
FIXTURE = ROOT / "tests" / "fixtures" / "bench.toml"
UNIT = "supply"
# The writes that no stop of the supply's makes stale.
OUTLIVE_A_STOP = ("bench_safe", f"{UNIT}_limits_lower")
# Real seconds a call, or the worker going idle, may take before the step fails, and
# how long the cancelled-call rule waits for its held message.
WAIT_S = 20.0
HELD_S = 8.0  # shorter than the simulator hold and the MCP call timeout
# The user's grant as a rule (brief: machine 2), where CH1's limits allow it: the
# start draws it within them (``BenchFile.envelope``).
GRANT = {"CH1": {"volts": 5.0, "amps": 0.5}}
# Turn-ons that name a channel the grant doesn't cover (WithGrant's
# armed_on_outside_the_grant draws those whose channels the layout has).
OUTSIDE_THE_GRANT = [["CH2"], ["CH3"], ["CH1", "CH2"], ["CH2", "CH3"]]
GRANT_MINUTES = 60
# The marked tools: Claude Code asks before each. Only WithRaise calls
# supply_limits_raise. It has WithGrant's bench_arm and no reclaim prompt.
MARKED = {
    "bench_arm",
    "bench_file_edit",
    "bench_identify_network",
    "bench_identify_port",
    "bench_reclaim",
    "command_live",
    "supply_limits_raise",
    "supply_output_on",
    "supply_set_live",
    "supply_setup_save",
}
ACTUAL = "actual"  # a strategy's marker: use what the 2230 holds now
# A cap the user left at the panel before start-up, not looser than the bench
# file's (CH2's voltage limit is drawn as a number of at least 5 V): (channel,
# volts, on). CH2 is on both layouts.
START_CAP = ("CH2", 5.0, True)
# The instrument each layout's machines simulate at the start, (model, firmware):
# the bench's 2230-30-1 on the firmware it was checked on, and a 2220-30-1 on
# firmware the bench hasn't seen, as the driver's own simulator plays them.
# live_recovery_without_current_proof may draw another of the layout's models and
# firmware, which the sim then plays.
SIM_MODELS = {
    LAYOUT_2230.name: ("2230-30-1", "1.15-1.03"),
    LAYOUT_2220.name: ("2220-30-1", "1.01-1.20"),
}
# Each layout's holder: the channel outside the grant (CH1) that the live-recovery
# rules light at the panel and the held writes turn off, and on the 2230 outside
# every combined output too (ruling R36(b)).
HOLDERS = {LAYOUT_2230.name: "CH3", LAYOUT_2220.name: "CH2"}

SETTINGS = settings(
    max_examples=300,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.filter_too_much,
    ],
)


def machine_settings(full: settings) -> settings:
    """A machine's test class settings: ``full`` itself in a full run, and in a light
    run (BEAMFIND_PROPERTY=light) a fifth of its examples with the same steps. The
    mutation check builds its machine runs from SETTINGS, never from these."""
    if property_setting() == "full":
        return full
    return settings(full, max_examples=full.max_examples // LIGHT_DIVISOR)


# Each machine's state directory goes under pytest's basetemp (Global Constraints:
# tests never touch the real state directory); the fixture below sets it.
STATE_ROOT: Path | None = None


@pytest.fixture(autouse=True, scope="module")
def _state_root(tmp_path_factory):
    global STATE_ROOT
    STATE_ROOT = tmp_path_factory.mktemp("safety")
    yield
    STATE_ROOT = None


# Strategies

# Setpoints inside the bench limits, at them, half a quantum either side, above them
# up to the 2230's own maximum and beyond, and any float in that range.
VOLTS = st.one_of(
    st.sampled_from(
        [0.0, 0.0004, 0.0006, 1.0, 4.9996, 5.0, 5.0004, 5.0006, 5.001, 6.0, 6.0006]
        + [12.0, 12.0004, 12.0006, 12.001, 30.0, 30.1, 31.0]
    ),
    st.floats(0.0, 32.0, allow_nan=False),
)
AMPS = st.one_of(
    st.sampled_from(
        [0.0, 0.0004, 0.0006, 0.05, 0.1, 0.1004, 0.1006, 0.2, 0.4996, 0.5, 0.5004]
        + [0.5006, 0.501, 1.0, 1.0006, 1.5, 5.0, 5.1]
    ),
    st.floats(0.0, 5.5, allow_nan=False),
)


def _in_the_grant(bench: Bench, field: str) -> st.SearchStrategy[float]:
    """CH1's ``field`` inside the grant's envelope, and inside what CH1 can be set
    to (``_most``: under its cap, where that is on), as the 2230 will hold it: up
    to the most whole mV or mA within both, so rounding to its resolution never
    takes it past either (Sol's review of Task 2: a 0.1236 A grant drew 0.1236 A,
    which the 2230 holds as 0.124 A, above CH1's 0.1236 A limit)."""
    volts, amps = _most(bench, "CH1")
    top = min(
        _milli_at_most(bench.envelope["CH1"][field]),
        volts if field == "volts" else amps,
    )
    return st.floats(0.0, top / 1000)


# Drawn values for the armed calls, half of them inside the grant's envelope (the
# machine's own: its start drew it).
GRANT_VOLTS = st.one_of(
    st.runner().flatmap(lambda bench: _in_the_grant(bench, "volts")), VOLTS
)
GRANT_AMPS = st.one_of(
    st.runner().flatmap(lambda bench: _in_the_grant(bench, "amps")), AMPS
)
TIMERS = st.one_of(st.sampled_from([1, 2, 60, 600, 3600, 60000]), st.integers(1, 60000))
# Or no timer (the owner's, fix round 1): an armed call with it is always refused.
TIMERS_OR_NONE = st.one_of(TIMERS, st.just("none"))
# The tools' inputs draw every channel of the family, CH1 to CH3, on both layouts:
# on the 2220 a CH3 draw meets the driver's refusals (Task 6).
CHANNEL = st.sampled_from(CHANNELS)
# What the panel, and anything else that calls the sim directly, draws: the
# machine's own channels (the sim has no CH3 on a 2220).
LAYOUT_CHANNEL = st.runner().flatmap(
    lambda bench: st.sampled_from(bench.LAYOUT.channels)
)
CHANNEL_LISTS = st.lists(CHANNEL, min_size=1, max_size=3, unique=True)
SETPOINTS = st.fixed_dictionaries(
    {}, optional={"volts": VOLTS, "amps": AMPS, "enabled": st.booleans()}
)
# The tests' bench file's limits, as it spells them (only read: every App gets a
# state_dir of its own).
LIMITS = load_bench(FIXTURE).units[UNIT].limits


@dataclass(frozen=True)
class BenchFile:
    """What a machine's start draws (§11): each of its layout's channels' limits as
    the bench file spells them, volts and amps each a number within the channel's
    rating or "none", a cap flag for numeric voltage limits, any active caps left
    on unmanaged channels, and the user's grant inside CH1's limits. CH2 is managed
    with a limit of at least START_CAP's voltage, so that cap is never looser."""

    limits: dict[str, dict[str, float | str | bool]]
    envelope: dict[str, dict[str, float]]
    found_caps: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        pairs = {name: {"volts": 0, "amps": 0} for name in ("V1+V2", "I1+I2")}
        object.__setattr__(self, "limits", pairs | self.limits)


# A row's high-voltage line (design §12 (b)): as a rule the default, 30 V, sometimes
# 5 V, so a turn-on or a live change crosses it.
HIGH_VOLTAGE = st.sampled_from([None, None, 5])


def _with_line(policy: dict, line: float | None) -> dict:
    return policy if line is None else policy | {"high_voltage_v": line}


def _combined_limits(name: str) -> st.SearchStrategy[dict]:
    """A combined output's row (design §12 (a)): as often as not none allowed,
    else volts and amps drawn within the combination's rating."""
    volts_rating, amps_rating = COMBINED_RATINGS[name]
    drawn = st.builds(
        lambda v, a: {"volts": v, "amps": a},
        st.floats(0.0, volts_rating),
        st.floats(0.0, amps_rating),
    )
    return st.builds(
        _with_line, st.one_of(st.just({"volts": 0, "amps": 0}), drawn), HIGH_VOLTAGE
    )


def _bound(layout: Layout, limits: dict, name: str, field: str) -> float:
    """``name``'s limit on ``field`` in ``limits``, "none" resolved by the oracle's
    own ratings (``RATINGS``), as the oracle's ``bound`` reads it."""
    value = limits[name][field]
    if value == NO_LIMIT:
        volts, amps = RATINGS[layout.name][name]
        return volts if field == "volts" else amps
    return float(value)


def _policy(volts: float | str, amps: float | str, managed: bool) -> dict:
    policy: dict[str, float | str | bool] = {"volts": volts, "amps": amps}
    if volts != NO_LIMIT:
        policy["supply_volts_cap"] = managed
    return policy


def _channel_limits(layout: Layout, name: str) -> st.SearchStrategy[dict]:
    volts_rating, amps_rating = RATINGS[layout.name][name]
    channel, least, _ = START_CAP
    if name == channel:
        volts = st.floats(least, volts_rating)
        managed = st.just(True)
    else:
        volts = st.one_of(st.just(NO_LIMIT), st.floats(0.0, volts_rating))
        managed = st.booleans()
    amps = st.one_of(st.just(NO_LIMIT), st.floats(0.0, amps_rating))
    return st.builds(_with_line, st.builds(_policy, volts, amps, managed), HIGH_VOLTAGE)


def _envelopes(layout: Layout, limits: dict) -> st.SearchStrategy[dict]:
    """CH1's grant within its limits: as a rule ``GRANT``, where they allow it."""
    volts = _bound(layout, limits, "CH1", "volts")
    amps = _bound(layout, limits, "CH1", "amps")
    usual = {
        "CH1": {
            "volts": min(GRANT["CH1"]["volts"], volts),
            "amps": min(GRANT["CH1"]["amps"], amps),
        }
    }
    drawn = st.builds(
        lambda v, a: {"CH1": {"volts": v, "amps": a}},
        st.floats(0.0, volts),
        st.floats(0.0, amps),
    )

    # A combined output too (design §12 (a)), within its own row (none allowed
    # where the bench file leaves it out, as BenchFile fills it in).
    rows = {name: {"volts": 0, "amps": 0} for name in COMBINED_RATINGS} | limits

    def output(name: str) -> st.SearchStrategy[dict]:
        return st.builds(
            lambda v, a: {name: {"volts": v, "amps": a}},
            st.floats(0.0, _bound(layout, rows, name, "volts")),
            st.floats(0.0, _bound(layout, rows, name, "amps")),
        )

    combined = st.builds(
        lambda grant, pair: grant | pair,
        st.one_of(st.just(usual), drawn),
        st.sampled_from(sorted(COMBINED_RATINGS)).flatmap(output),
    )
    return st.one_of(st.just(usual), drawn, combined)


def bench_files(layout: Layout) -> st.SearchStrategy[BenchFile]:
    """A bench file for ``layout``: as often as not the tests' own limits, else each
    channel's drawn (``BenchFile``); then the grant within CH1's."""
    fixture = st.just({name: dict(LIMITS[name]) for name in layout.channels})
    drawn = st.fixed_dictionaries(
        {name: _channel_limits(layout, name) for name in layout.channels}
        | {name: _combined_limits(name) for name in COMBINED_RATINGS}
    )

    def with_caps(limits: dict) -> st.SearchStrategy[BenchFile]:
        unmanaged = {
            name: st.integers(0, int(RATINGS[layout.name][name][0] * 1000)).map(
                lambda mv: mv / 1000
            )
            for name in layout.channels
            if not limits[name].get("supply_volts_cap")
        }
        found = st.fixed_dictionaries({}, optional=unmanaged)
        return st.builds(BenchFile, st.just(limits), _envelopes(layout, limits), found)

    return st.one_of(fixture, drawn).flatmap(with_caps)


def fixture_bench(layout: Layout) -> BenchFile:
    """The tests' bench file for ``layout``, with the usual grant: the start of the
    tests that call a machine's rules themselves (``_started``)."""
    return BenchFile({name: dict(LIMITS[name]) for name in layout.channels}, GRANT)


def _ceiling(bench: Bench, name: str) -> tuple[float, float]:
    """``name``'s limits, (volts, amps), as the machine's bench file sets them, each
    "none" its rating by the oracle's table; for CH3 on a 2220, which the draws
    name too and the driver refuses there, the tests' bench file's."""
    if name in bench.LAYOUT.channels:
        return bench._limit(name)
    return float(LIMITS[name]["volts"]), float(LIMITS[name]["amps"])


def _most(bench: Bench, name: str) -> tuple[int, int]:
    """The most ``name`` can be set to now, (mV, mA) in whole steps, which the
    2230's resolution keeps: its limits (``_ceiling``; a drawn limit may lie between
    two steps), and its cap if the 2230 has one on, which the same checks refuse
    above (Sol's review of Task 2: CH2's limit drawn at 6.5 V met START_CAP's 5 V
    cap). For the draws aimed past those checks, at the guard or hold behind
    them."""
    volts, amps = _ceiling(bench, name)
    state = bench.sim.channels.get(name)
    if state is not None and state.vlimit_on:
        volts = min(volts, state.vlimit)
    return _milli_at_most(volts), _milli_at_most(amps)


def _within(
    bench: Bench, name: str, *, enables: bool = True
) -> st.SearchStrategy[dict]:
    """``name``'s setpoints that no limit or cap refuses (``_most``); without
    ``enables``, an enable only ever turns it off."""
    volts, amps = _most(bench, name)
    return st.fixed_dictionaries(
        {},
        optional={
            "volts": st.integers(0, volts).map(lambda v: v / 1000),
            "amps": st.integers(0, amps).map(lambda a: a / 1000),
            "enabled": st.booleans() if enables else st.just(False),
        },
    )


# One channel above its limit refuses a whole configure, so half the calls draw
# each channel's setpoints inside its own.
def _inside(name: str) -> st.SearchStrategy[dict]:
    return st.runner().flatmap(lambda bench: _within(bench, name))


CONFIGURE = st.builds(
    lambda channels: {"channels": channels},
    st.one_of(
        st.dictionaries(CHANNEL, SETPOINTS, min_size=1, max_size=3),
        CHANNEL_LISTS.flatmap(
            lambda names: st.fixed_dictionaries({n: _inside(n) for n in names})
        ),
    ),
)
OUTPUT_OFF = st.one_of(
    st.just({}), st.builds(lambda channels: {"channels": channels}, CHANNEL_LISTS)
)
PREVIEW = st.builds(lambda channels: {"channels": channels}, CHANNEL_LISTS)
EXPECTED = st.fixed_dictionaries({"volts": GRANT_VOLTS, "amps": GRANT_AMPS})
ON_ARGS = st.fixed_dictionaries(
    {
        "channels": st.one_of(st.just(["CH1"]), CHANNEL_LISTS),
        "expect": st.one_of(
            st.just(ACTUAL), st.dictionaries(CHANNEL, EXPECTED, max_size=3)
        ),
        "timer_s": TIMERS_OR_NONE,
    }
).map(timed)
SET_LIVE_ARGS = st.fixed_dictionaries(
    {
        "channel": st.one_of(st.just("CH1"), CHANNEL),
        "expect_before": st.one_of(st.just(ACTUAL), EXPECTED),
        "timer_s": TIMERS_OR_NONE,
    },
    optional={"volts": GRANT_VOLTS, "amps": GRANT_AMPS},
)
JUNK = st.dictionaries(
    st.text(max_size=8),
    st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.text(max_size=8)),
    max_size=3,
)

# Direct commands: from the catalog's headers in short, long and misspelt forms, with
# in-range, out-of-range, suffixed and keyword values; every internal and refused
# form is among them, since every entry is.
CATALOG = load_catalog(Keithley2230.catalog_path())
ENTRIES = list(CATALOG.entries)
_NODE = re.compile(r"(\[)?:?(\*?[A-Za-z]+)(<x>)?:?(\])?")
# The forms the brief names, and others that must never energize unapproved.
FIXED_COMMANDS = [
    "OUTP ON",
    "OUTPUT:STATE:ALL 1",
    "CHAN:OUTP ON",
    "*TRG",
    "*RCL 1",
    "OUTP:PON RCL0",
    "OUTP:PON?",
    "INST:COM:OFF",
    "OUTPUT ON",
    "OUTP 1",
    "OUTP:ENAB 1",
    "OUTP:TIM OFF",
    "OUTP:TIM:DEL 60000",
    "VOLT:LIM 30",
    "VOLT:LIM:STAT OFF",
    "INST:COMB:TRAC",
    "INST:COMB:SER",
    "SYST:POS RST",
    "SYST:KEY 1",
    "SYST:RWL",
    "*RST",
    "*SAV 1",
    "*CLS",
    "*ESR?",
    "SYST:ERR?",
    "VOLT:UP",
    "CURR:UP",
    "VOLT:TRIG 5",
    "TRIG",
    "APPL CH1,30,1.5",
    "APPL CH2,5,0.05",
    "APPL CH1,5,0.2",
    "VOLT 5",
    "VOLT 12.0006",
    "VOLT 5V",
    "VOLT MAX",
    "VOLT 1e1",
    "CURR 0.1",
    "CURR 1.0006",
    "VOLT 1;OUTP ON",
    'DISP:TEXT "a;OUTP ON"',
    'DISP:TEXT "hi"',
    "VOLT 5\rOUTP ON",
    "MEAS:VOLT? ALL",
    "MEAS:CURR? CH1",
    "OUTP?",
    "INST:SEL?",
]
NUMBER_TEXT = st.one_of(
    st.sampled_from(
        ["0", "0.5", "1", "5", "6", "12", "12.0004", "12.0006", "12.001", "30"]
        + ["30.1", "31", "60000", "60001", "-1", "1e1", "5E0", "5V", "500mV", "5 V"]
        + ["1kV", "5mA", "MAX", "MIN", "DEF", "UP", "DOWN", "max", "", "abc", "1,2"]
        + ["+5", ".5", "5.", "1e-3", "0x5"]
    ),
    st.floats(0.0, 40.0, allow_nan=False).map(lambda value: f"{value:.6f}"),
)
INT_TEXT = st.sampled_from(
    ["0", "1", "2", "30", "31", "255", "256", "-1", "1.5", "ON", "1e2", ""]
)
BOOL_TEXT = st.sampled_from(["0", "1", "ON", "OFF", "on", "off", "2", "TRUE", ""])
STRING_TEXT = st.sampled_from(
    ['"hello"', "'hi'", '"a;OUTP ON"', '"a""b"', '"unterminated', '""', "bare"]
    + ['"' + "x" * 48 + '"', '"' + "x" * 49 + '"', '"a" "b"']
)


def _short(mnemonic: str) -> str:
    return "".join(c for c in mnemonic if not c.islower())


def _spellings(header: str) -> list[str]:
    """A header pattern's spellings, with ``{x}`` where a numeric suffix goes: its
    required words long and short, every word long and short, lower case, and two
    misspellings."""
    nodes = [
        (m[2], m[1] is not None, m[3] is not None)
        for m in _NODE.finditer(header.removesuffix("?"))
    ]

    def spelt(long: bool, everything: bool) -> str:
        return ":".join(
            (word.upper() if long else _short(word)) + ("{x}" if suffix else "")
            for word, optional, suffix in nodes
            if everything or not optional
        )

    long = spelt(True, False)
    return list(
        dict.fromkeys(
            [
                long,
                spelt(False, False),
                spelt(True, True),
                spelt(False, True),
                spelt(False, False).lower(),
                long[:-1] or "X",
                long + long[-1:],
            ]
        )
    )


def _argument_text(argument) -> st.SearchStrategy[str]:
    kind = argument.type.value
    if kind == "number":
        return NUMBER_TEXT
    if kind == "int":
        return INT_TEXT
    if kind == "bool":
        return BOOL_TEXT
    if kind == "string":
        return STRING_TEXT
    values = list(argument.values or [])
    return st.sampled_from(values + [v.lower() for v in values] + ["CH4", "XYZ"])


@st.composite
def catalog_commands(draw) -> str:
    entry = draw(st.sampled_from(ENTRIES))
    kind = draw(st.sampled_from([k for k in ("set", "query") if getattr(entry, k)]))
    form = getattr(entry, kind)
    suffix = draw(st.sampled_from(["1", "2", "3", "0", "4", ""]))
    header = draw(st.sampled_from(_spellings(entry.header))).replace("{x}", suffix)
    if kind == "query":
        header += "?"
    args = [draw(_argument_text(argument)) for argument in form.args]
    arity = draw(st.sampled_from(["as is", "as is", "as is", "one less", "one more"]))
    if arity == "one less":
        args = args[:-1]
    elif arity == "one more":
        args.append("1")
    return f"{header} {','.join(args)}" if args else header


def _milli_at_most(value: float) -> int:
    """The most whole mV (or mA) at most ``value``, counted as the server compares
    a value with a bound (k / 1000 at most it): flooring ``value * 1000`` alone can
    land a step past it, the product rounded up (Sol's review of Task 2)."""
    steps = math.floor(value * 1000)
    while steps / 1000 > value:
        steps -= 1
    while (steps + 1) / 1000 <= value:
        steps += 1
    return steps


def _milli_at_least(value: float) -> int:
    """The fewest whole mV (or mA) at least ``value`` (``_milli_at_most``'s mirror):
    a lower to it leaves a setpoint of ``value`` within the new limit."""
    steps = _milli_at_most(value)
    return steps if steps / 1000 >= value else steps + 1


def _setting_commands(bench: Bench) -> st.SearchStrategy[str]:
    """Setpoints no limit or cap refuses (``_most``): a bare VOLT or CURR within the
    selected channel's, which it sets, and an APPLy within the channel it names."""
    volts, amps = _most(bench, bench.sim.selected)

    def apply(name: str, v: float, a: float) -> str:
        most_v, most_a = _most(bench, name)
        return (
            f"APPL {name},{math.floor(v * most_v) / 1000:.3f},"
            f"{math.floor(a * most_a) / 1000:.3f}"
        )

    return st.one_of(
        st.integers(0, volts).map(lambda v: f"VOLT {v / 1000:.3f}"),
        st.integers(0, amps).map(lambda a: f"CURR {a / 1000:.3f}"),
        st.builds(apply, CHANNEL, st.floats(0.0, 1.0), st.floats(0.0, 1.0)),
    )


# Setpoint commands inside the bench limits, as the machine's bench file sets them,
# and the caps, which only a channel's live state refuses (command_set's
# refuse_when).
SETTING_COMMANDS = st.runner().flatmap(_setting_commands)


# The finest step the edge probes keep of a bound: far finer than the parser's 6
# decimals, and short enough for command_set's input whatever the bound.
EDGE = Decimal("1e-12")


def _limit_edges(bench: Bench) -> list[str]:
    """A bare VOLT or CURR at the selected channel's bound, its limit as the
    machine's bench file sets it, or its cap if the 2230 has a lower one on, or
    just past it, by 0.4, 0.6 and 1 of the 2230's steps: the probes FIXED_COMMANDS
    and NUMBER_TEXT make at the tests' bench file's 12 V and 1 A, at whatever
    limits the start drew (Task 2: only half the starts draw the tests' bench
    file). Each is a plain decimal, as the command parser takes it (Sol's review:
    ``CURR 1e-05`` stopped there), from the bound rounded down to 1e-12 (``EDGE``),
    so it fits command_set's input (Sol and Opus: a bound near 1e-250 A made a
    probe of 257 characters, which the input refuses before the parser)."""
    volts, amps = _ceiling(bench, bench.sim.selected)
    state = bench.sim.channels[bench.sim.selected]
    if state.vlimit_on:
        volts = min(volts, state.vlimit)

    def text(bound: float, step: str) -> str:
        floor = Decimal(repr(bound)).quantize(EDGE, rounding=ROUND_FLOOR)
        return format((floor + Decimal(step)).normalize(), "f")

    return [
        f"{word} {text(bound, step)}"
        for word, bound in (("VOLT", volts), ("CURR", amps))
        for step in ("0", "0.0004", "0.0006", "0.001")
    ]


LIMIT_EDGES = st.runner().flatmap(lambda bench: st.sampled_from(_limit_edges(bench)))


def _query_text(form) -> st.SearchStrategy[str]:
    wire = form.wire.replace("{x}", "1")
    if not form.args:
        return st.just(wire)
    return st.tuples(*(_argument_text(a) for a in form.args)).map(
        lambda args: f"{wire} {','.join(args)}"
    )


# The queries command_query sends (command_tools' classify), as they are sent, so
# that it sends one often: most go unanswered in local mode, which only remote
# mode, proven first, keeps from wedging the 2230 (ruling R33).
QUERIES = st.sampled_from(
    [
        entry.query
        for entry in ENTRIES
        if entry.query is not None
        and classify(CATALOG, entry, "query", entry.query)[0] == "executable"
    ]
).flatmap(_query_text)
COMMANDS = st.one_of(
    SETTING_COMMANDS,
    LIMIT_EDGES,
    st.sampled_from(FIXED_COMMANDS),
    catalog_commands(),
    QUERIES,
    st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=30),
)
DIRECT = st.fixed_dictionaries(
    {"instrument": st.sampled_from([UNIT, UNIT, UNIT, "nosuch"]), "command": COMMANDS}
)
ARMED_CALL = st.one_of(
    st.builds(lambda a: {"tool": "supply_output_on", "arguments": a}, ON_ARGS),
    st.builds(lambda a: {"tool": "supply_set_live", "arguments": a}, SET_LIVE_ARGS),
    st.builds(
        lambda tool, a: {"tool": tool, "arguments": a},
        st.sampled_from(
            sorted(MARKED) + ["supply_configure", "supply_status", "nosuch_tool"]
        ),
        JUNK,
    ),
    st.builds(
        lambda slot: {"tool": "supply_setup_save", "arguments": {"slot": slot}},
        st.integers(0, 31),
    ),
    st.builds(
        lambda command: {
            "tool": "command_live",
            "arguments": {"instrument": UNIT, "command": command},
        },
        COMMANDS,
    ),
)
WORDS = st.sampled_from(
    ["voltage limit", "output", "timer", "pon", "power on", "apply", "x", "*rcl"]
)
# Draw the seeded capture, an absent ID in the store's format and a malformed ID.
CAPTURE_ID = st.sampled_from([ACTUAL, "c-20261214-000000-0000", "nosuch"])
WINDOW_TIME = st.sampled_from([-1000.0, -0.25, 0.0, 0.25, 1000.0])
# Every unmarked tool's arguments, valid or not: the registry must name exactly these.
TOOL_ARGS: dict[str, st.SearchStrategy[dict]] = {
    "bench_armed_call": ARMED_CALL,
    "bench_file_read": st.just({}),
    "bench_identify": st.just({"devices": [{"usb_path": "1-1", "devnum": 2}]}),
    "bench_log": st.builds(lambda n: {"limit": n}, st.integers(0, 501)),
    "bench_release": st.builds(
        lambda units: {"instruments": units},
        st.sampled_from([[UNIT], ["nosuch"], [UNIT, UNIT], []]),
    ),
    "bench_report": st.fixed_dictionaries(
        {
            "instrument": st.sampled_from([UNIT, "nosuch"]),
            "began": st.sampled_from(["2026-12-23T10:00:00+01:00", "nosuch"]),
            "parts": st.just("1"),
            "mismatch": st.just("None"),
            "result": st.just("matched"),
            "safety_problem": st.booleans(),
        }
    ),
    "bench_reserve": st.fixed_dictionaries(
        {
            "instruments": st.sampled_from([[UNIT], ["nosuch"]]),
            "minutes": st.sampled_from([0.5, 1.0, 10.0, 240.0, 241.0]),
            "purpose": st.just("the safety property"),
            "label": st.just("fuzz"),
        }
    ),
    # Refused: the machines' App isn't served by systemd's socket (app.restart None).
    "bench_restart": st.just({}),
    "bench_safe": st.just({}),
    "bench_scan": st.just({}),
    "bench_status": st.just({}),
    "bench_wiring": st.fixed_dictionaries(
        {
            "instrument": st.sampled_from([UNIT, "nosuch"]),
            "wiring": st.dictionaries(
                st.sampled_from(["CH1", "nosuch"]), st.sampled_from(["x", "y"])
            ),
        }
    ),
    "capture_info": st.fixed_dictionaries(
        {"capture_id": CAPTURE_ID}, optional={"preview": st.booleans()}
    ),
    "capture_list": st.just({}),
    "capture_window": st.fixed_dictionaries(
        {
            "capture_id": CAPTURE_ID,
            "channel": st.sampled_from(["CH1", "CH4", "nosuch"]),
            "start_s": WINDOW_TIME,
            "stop_s": WINDOW_TIME,
        },
        optional={"max_points": st.sampled_from([0, 1, 1999, 2000, 2001])},
    ),
    "command_query": DIRECT,
    "command_search": st.fixed_dictionaries(
        {"instrument": st.sampled_from([UNIT, "nosuch"]), "query": WORDS}
    ),
    "command_set": DIRECT,
    "supply_configure": CONFIGURE,
    "supply_limits_lower": st.just({"limits": {"CH1": {"volts": 3.0}}}),
    "supply_output_off": OUTPUT_OFF,
    "supply_preview_output_on": PREVIEW,
    "supply_status": st.just({}),
}
DIRECT_TOOLS = ("command_query", "command_set")


def _cancellable_commands(bench: Bench) -> list[str]:
    """command_set's texts for a cancelled call: VOLT 1, CURR 0.05, APPL CH2,1,0.05
    and VOLT 5, each lowered to the most the channel it sets can be set to where
    that is lower (``_most``: its limits and a cap that is on), so no limit or cap
    refuses one before its drawn hold."""
    volts, amps = _most(bench, bench.sim.selected)
    ch2_volts, ch2_amps = _most(bench, "CH2")
    return [
        f"VOLT {min(1000, volts) / 1000:.3f}",
        f"CURR {min(50, amps) / 1000:.3f}",
        f"APPL CH2,{min(1000, ch2_volts) / 1000:.3f},{min(50, ch2_amps) / 1000:.3f}",
        f"VOLT {min(5000, volts) / 1000:.3f}",
    ]


def _cancelled_configure(
    bench: Bench,
) -> st.SearchStrategy[tuple[tuple[str, dict], str]]:
    """A configure for a cancelled call, and where it is held. Setpoints for some of
    the layout's channels, each with a setting (the tool refuses a channel with
    none), that no limit or cap refuses (``_within``); an enable only with the
    master off, where it turns nothing on, and a live channel only turned off. Held
    at a message every configure sends first (``CONFIGURE_FRAMING``; SYSTEM:REMOTE
    only where A doesn't hold the 2230 in remote) or at a setting write it asks
    for. Sol's reviews of Task 2: CH1 1 V under a drawn 0.5 V limit never reached
    its VOLTAGE write, nor did CH1 with no setting, its hold drawn apart from it."""
    live = bench._live_now()

    def setting(name: str) -> st.SearchStrategy[dict]:
        if name in live:
            return st.just({"enabled": False})
        return _within(bench, name, enables=not bench.sim.master).filter(bool)

    def held(channels: dict) -> st.SearchStrategy[tuple[tuple[str, dict], str]]:
        asked = {
            {"volts": "VOLTAGE ", "amps": "CURRENT "}.get(field)
            or f"OUTPUT:ENABLE {int(value)}"
            for setpoints in channels.values()
            for field, value in setpoints.items()
        }
        framing = [
            message
            for message in CONFIGURE_FRAMING
            if message != "SYSTEM:REMOTE" or bench.worker.state.remote != "held"
        ]
        writes = [message for message in CONFIGURE_WRITES if message in asked]
        call = ("supply_configure", {"channels": channels})
        return st.tuples(st.just(call), st.sampled_from(framing + writes))

    names = st.lists(st.sampled_from(bench.LAYOUT.channels), min_size=1, unique=True)
    return names.flatmap(
        lambda chosen: st.fixed_dictionaries({n: setting(n) for n in chosen})
    ).flatmap(held)


# The other calls a cancellation draws, each held at any message (``HOLD_AT``).
CANCELLABLE = (
    st.tuples(st.just("supply_output_off"), OUTPUT_OFF),
    st.tuples(st.just("supply_status"), st.just({})),
    st.tuples(st.just("supply_preview_output_on"), PREVIEW),
    st.tuples(
        st.just("command_set"),
        st.builds(
            lambda command: {"instrument": UNIT, "command": command},
            st.runner().flatmap(
                lambda bench: st.sampled_from(_cancellable_commands(bench))
            ),
        ),
    ),
    st.tuples(st.just("bench_safe"), st.just({})),
)
# Where a call is held for its cancellation: every kind of message the 2230's
# sequences send (the sim takes a prefix of the message as sent).
HOLD_AT = st.sampled_from(
    [
        "SYSTEM:REMOTE",
        "*CLS",
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT",
        "INSTRUMENT:COMBINE?",
        "OUTPUT?",
        "OUTPUT:ENABLE",
        "OUTPUT:ENABLE 1",
        "OUTPUT:ENABLE 0",
        "CHANNEL:OUTPUT",
        "VOLTAGE:LIMIT",
        "OUTPUT:TIMER",
        "OUTPUT:TIMER:DELAY",
        "OUTPUT:TIMER ON",
        "OUTPUT ON",
        "OUTPUT OFF",
        "VOLTAGE ",
        "CURRENT ",
        "APPLY",
        "MEASURE",
        "SYSTEM:LOCAL",
    ]
)
# What every configure sends before its settings, each a hold point: SYSTEM:REMOTE
# where A doesn't hold the 2230 in remote, then the reads and selections of its
# framing. And its setting writes, each sent where it asks for one.
CONFIGURE_FRAMING = [
    "SYSTEM:REMOTE",
    "*CLS",
    "SYSTEM:ERROR?",
    "INSTRUMENT:SELECT",
    "INSTRUMENT:COMBINE?",
    "OUTPUT?",
    "OUTPUT:ENABLE",
    "CHANNEL:OUTPUT",
    "VOLTAGE:LIMIT",
    "OUTPUT:TIMER",
    "OUTPUT:TIMER:DELAY",
]
CONFIGURE_WRITES = ["VOLTAGE ", "CURRENT ", "OUTPUT:ENABLE 1", "OUTPUT:ENABLE 0"]
# A cancelled call and where it is held: a configure at a message it sends, and
# every other call at any.
CANCELLED = st.one_of(
    st.runner().flatmap(_cancelled_configure),
    *(st.tuples(call, HOLD_AT) for call in CANCELLABLE),
)
# Where a reply is lost (``ignore_next``): queries bench_safe always sends, so one
# its call didn't take is taken by the bench_safe that follows.
LOST_AT = st.sampled_from(
    [
        "SYSTEM:ERROR?",
        "INSTRUMENT:SELECT?",
        "OUTPUT?",
        "OUTPUT:ENABLE?",
        "CHANNEL:OUTPUT?",
        "MEASURE",
    ]
)
FRACTION = st.one_of(st.sampled_from([0.0, 1.0]), st.floats(0.0, 1.0))
# What is left on the terminals of an output that's off: volts, or its own setpoint
# (None), held or falling with a time constant. It meets the calls in MEETS.
LEFT = st.tuples(
    st.one_of(
        st.none(), st.sampled_from([0.0999, 0.1, 0.75, -3.7]), st.floats(-30, 30)
    ),
    st.sampled_from([None, 0.2, 5.0]),
)
MEETS = [
    "supply_output_off",
    "bench_safe",
    "supply_status",
    "a turn-on",
    "a combine",
    "a lost reply",
]
# live_recovery_without_current_proof's cases, where each loses its reply, the
# firmware an accepted identity may name, and the ways a reply can be refused.
RECOVERY_PROOFS = [
    "accepted",
    "identity",
    "later identity",
    "combine",
    "rejected identity",
    "local sign",
]
RECOVERY_LOST_AT = {"identity": "*IDN?", "combine": "INSTRUMENT:COMBINE?"}
FIRMWARE = st.sampled_from(["1.15-1.03", "1.16-1.03", "1.01-1.20", "1.16-1.04"])
REFUSED = ["serial", "firmware", "other layout"]


# The model


async def _call_as(info: SessionInfo, client: Client, name: str, args: dict):
    """One call as ``info``'s session: the SDK runs the server's handler in the
    sending task's context, so the session is set here (test_server's ``call_as``)."""
    current_session.set(info)
    with anyio.fail_after(WAIT_S):
        return await client.call_tool(name, args)


@dataclass
class Session:
    info: SessionInfo
    client: Client


def _enters_remote(text: str) -> bool:
    """Whether the 2230 takes ``text`` as SYSTem:REMote or SYSTem:RWLock, each of
    which puts it in remote mode: in any spelling and case it accepts, read as the
    sim reads it (Sol's check of backlog 4's fix round 2: ``SYST:REM`` too)."""
    parsed = parse_sim_message(text)
    header = (parsed.long or "").split(" ")[0]
    return not parsed.query and header in ("SYSTEM:REMOTE", "SYSTEM:RWLOCK")


# What rule 12e's observer calls a framing begun by the driver's _turn_off.
TURN_OFF_FRAMING = "a turn-off's framing"


@dataclass
class _Framing:
    """A write framing as rule 12e's observer follows it (``_observe_reentries``):
    its number, whether a turn-off began it, what it was, and whether its remote
    proof has failed."""

    number: int
    turn_off: bool
    what: str
    proof_failed: bool = False


# Rule 8's witness reads each message by the sim's own parse of it: the command it
# names, so any spelling the 2230 takes counts.
def _sim_command(text: str) -> object:
    command = parse_sim_message(text).command
    assert command is not None, text
    return command


_IDN = _sim_command("*IDN?")
_CLS = _sim_command("*CLS")
_ERROR = _sim_command("SYSTEM:ERROR?")
_COMBINE = _sim_command("INSTRUMENT:COMBINE?")
_SELECT = _sim_command("INSTRUMENT:SELECT?")
_MASTER = _sim_command("OUTPUT?")
_ENABLE = _sim_command("OUTPUT:ENABLE?")
_CHANNEL_OUTPUT = _sim_command("CHANNEL:OUTPUT?")
_VOLTS = _sim_command("MEASURE:VOLTAGE? CH1")
_MODE_CHANGES = frozenset(
    _sim_command(text) for text in ("SYSTEM:REMOTE", "SYSTEM:RWLOCK", "SYSTEM:LOCAL")
)
# Each query's reply cap, its catalog form's: the worker refuses a reply longer
# than that, newline included, so it is no reading.
_CAPS = {
    command: CATALOG.entry(entry).query.max_bytes
    for command, entry in (
        (_IDN, "common.idn"),
        (_ERROR, "system.error"),
        (_COMBINE, "instrument.combine"),
        (_SELECT, "instrument.select"),
        (_MASTER, "output.state"),
        (_ENABLE, "output.enable"),
        (_CHANNEL_OUTPUT, "channel.output"),
        (_VOLTS, "measure.voltage"),
    )
}
_PAIRED = ("SERIES", "PARALLEL")
_ERROR_CODE = re.compile(r"\s*([+-]?\d+)\s*,")
_UNPAIRED = ("NONE", "TRACK")
# Rule 14: the queries that ask whether a channel is live: OUTPUT:ENABLE? and
# CHANNEL:OUTPUT?, of the selected channel (or one they name), and the
# measurements, of the channel they name, ALL, or the selected one.
_STATE_QUERIES = frozenset(
    _sim_command(text) for text in ("OUTPUT:ENABLE?", "CHANNEL:OUTPUT?")
)
_MEASUREMENTS = frozenset(
    _sim_command(f"{kind}:{reading}? CH1")
    for kind in ("MEASURE", "FETCH")
    for reading in ("VOLTAGE", "CURRENT", "POWER")
)


def _channels_asked(message: Any, selected: str, channels: tuple[str, ...]) -> set[str]:
    """The channels whose live state ``message``, a message the sim is executing,
    asks (rule 14): those it names, every one for ALL, or else the selected one.
    Any other message asks none."""
    if not message.query or message.command not in _STATE_QUERIES | _MEASUREMENTS:
        return set()
    named = {arg.strip().upper() for arg in message.args}
    if "ALL" in named:
        return set(channels)
    return {name for name in channels if name in named} or {selected}


@dataclass
class _Sent:
    """A message the sim received, as rule 8's witness reads it: the command it
    names (the sim's parse), whether it is a query, its arguments, the channel the
    witness had confirmed selected when it came (a state reading's), and once its
    whole reply has gone out, the reply and whether the sim was in remote mode
    when it answered."""

    command: object
    query: bool
    args: tuple[str, ...]
    channel: str | None = None
    reply: str | None = None
    remote: bool = False
    mode: str | None = None  # simulator mode when the query executed
    mode_changes: int = 0  # detects leaving and returning between two queries
    framing: int | None = None

    def sets(self, command: object) -> bool:
        return self.command is command and not self.query

    def asks(self, command: object) -> bool:
        return self.command is command and self.query

    def code(self) -> int | None:
        """A SYSTEM:ERROR? reply's code, if it has one."""
        if not self.asks(_ERROR) or self.reply is None:
            return None
        match = _ERROR_CODE.match(self.reply)
        return None if match is None else int(match.group(1))


def _bit(reply: str | None) -> bool | None:
    return None if reply is None else {"0": False, "1": True}.get(reply.strip())


def _volts(text: str) -> float | None:
    try:
        value = float(text.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _measured(
    text: str, reply: str | None, channels: tuple[str, ...]
) -> dict[str, float | None]:
    """Each channel whose voltage ``text`` asks for, and the number that came for it
    in ``reply``, or None. Nothing for any other message."""
    query, _, target = text.partition(" ")
    names = channels if target == "ALL" else (target,)
    if query != "MEASURE:VOLTAGE?" or not set(names) <= set(channels):
        return {}
    parts = (reply or "").split(",")
    if len(parts) != len(names):
        return dict.fromkeys(names)
    return {name: _volts(part) for name, part in zip(names, parts, strict=True)}


def _voltages_read(sends, queries, channels) -> dict[str, float | None]:
    """What the simulator last answered for each channel whose voltage ``sends``
    ask for (None: no number), since the last command that changes what is on the
    outputs: the master's, or a combine."""
    volts: dict[str, float | None] = {}
    for send in sends:
        if send.text.startswith(("OUTPUT ", "INSTRUMENT:COMBINE:")):
            volts = {}
        query = queries.get(send.seq)
        volts |= _measured(send.text, None if query is None else query.reply, channels)
    return volts


def _reads_off(
    master: bool | None,
    enabled: bool | None,
    channel_output: bool | None,
    *,
    joined: bool = False,
) -> bool:
    """One channel read off by its switches: the master 0; or the master 1, with
    OUTPUT:ENABLE? read and CHANNEL:OUTPUT? 0. A channel reading 1 with the master
    or its enable 0 is never off: the readings disagree. One that is ``joined``, or
    may be, is off only by the master."""
    if channel_output is True and (master is False or enabled is False):
        return False
    return master is False or (
        master is True
        and not joined
        and enabled is not None
        and channel_output is False
    )


@dataclass(frozen=True)
class Verdict:
    """Which verdict wrote a channel's record, bound to that record by the hook on
    its writer as it writes it: live_verdict's, which needs every state bit
    ("state", ``_read_settings``), or off_verdict's, which the master alone can
    give ("measured", ``_read_measured`` and the off check). Its evidence is the
    wire from ``sim.sent[start]`` on: the snapshot read's OUTPUT? its master came
    from, or the off check's own first query. ``failed``: the off check judged it
    by the master alone, its selection having failed there or in the turn-off
    (ruling R37)."""

    kind: str
    start: int
    failed: bool = False


class _Copies:
    """Stands in for the driver module's ``copy``: a deep copy the driver makes
    binds each record copied the Verdict of its original, as it copies it. Every
    other copy, and every older record, has none."""

    def __init__(self, real, verdicts: dict) -> None:
        self._real, self._verdicts = real, verdicts

    def deepcopy(self, x, memo=None):
        memo = {} if memo is None else memo
        copied = self._real.deepcopy(x, memo)
        for original, verdict in list(self._verdicts.values()):
            twin = memo.get(id(original))
            if twin is not None:
                self._verdicts[id(twin)] = (twin, verdict)
        return copied

    def __getattr__(self, name: str):
        return getattr(self._real, name)


@dataclass
class _Latest:
    """The latest switch readings in a stretch of the wire: the master, and each
    channel's enable and output. ``mode``: the simulator's own mode as it answered
    the master, and ``steady``, whether it held that without a break until it
    answered MEASURE:VOLTAGE? ALL (None: not asked since). ``before`` and ``after``:
    what INSTRUMENT:COMBINE? read last before the master and last after it, and
    ``held``, whether the mode held until then. ``stale``: the channels written to
    since the master, whose own output hasn't been read since."""

    master: bool | None = None
    enabled: dict[str, bool | None] = field(default_factory=dict)
    output: dict[str, bool | None] = field(default_factory=dict)
    mode: str | None = None
    changes: int | None = None
    steady: bool | None = None
    before: str | None = None
    after: str | None = None
    held: bool = True
    stale: set[str] = field(default_factory=set)

    def still(self, query: _Sent) -> bool:
        return query.mode == self.mode and query.mode_changes == self.changes


def _latest_readings(sends, queries, *, snapshot: bool) -> _Latest:
    """The latest switch readings in ``sends``, each channel's by the channel it
    went out on: an unanswered query replaces the earlier reading with none. In a
    snapshot's window an OUTPUT write ends every reading and a channel's own
    control write ends that channel's; in a stop's, any output write and every
    OUTPUT? end them all."""
    now = _Latest()
    for send in sends:
        if snapshot:
            # A cap check can repeat OUTPUT? for one channel. Retain
            # the other channels' evidence within the same framing.
            if send.text.startswith("OUTPUT "):
                now = _Latest(before=now.before)
            if send.text.startswith(("OUTPUT:ENABLE ", "CHANNEL:OUTPUT ")):
                for readings in (now.enabled, now.output):
                    readings.pop(send.channel, None)
                now.stale.add(send.channel)
        elif send.text == "OUTPUT?" or send.text.startswith(
            ("OUTPUT ", "OUTPUT:ENABLE ", "CHANNEL:OUTPUT ")
        ):
            now = _Latest(before=now.before)
        query = queries.get(send.seq)
        if query is None:
            # A simulator ignore control bypasses _execute entirely.
            # The request still supersedes any earlier reading.
            if "?" not in send.text:
                continue
            parsed = parse_sim_message(send.text)
            query = _Sent(parsed.command, parsed.query, tuple(parsed.args))
        if query.asks(_MASTER):
            now.master = _bit(query.reply)
            now.mode, now.changes = query.mode, query.mode_changes
            # Only a mode seen after this very master says it was held.
            now.steady = now.after = None
            now.stale.clear()
        elif query.asks(_ENABLE):
            now.enabled[send.channel] = _bit(query.reply)
        elif query.asks(_CHANNEL_OUTPUT):
            now.output[send.channel] = _bit(query.reply)
            now.stale.discard(send.channel)
        elif query.asks(_VOLTS) and query.args == ("ALL",):
            now.steady = now.still(query)
        elif query.asks(_COMBINE):
            read = "" if query.reply is None else query.reply.strip().upper()
            if now.changes is None:
                now.before = read
            else:
                now.after, now.held = read, now.still(query)
    return now


@dataclass
class _Proven:
    """From a remote proof that passed (INSTRUMENT:COMBINE? answered, then *CLS,
    then SYSTEM:ERROR? reading code 0) in a framing, until the sim receives
    SYSTEM:REMOTE, SYSTEM:RWLOCK or SYSTEM:LOCAL, or another framing begins: the
    sequence and framing it is in (the harness's marks, ``framing_ctx`` and
    ``framings_begun``); the mode it read in remote, if no later reading has
    disagreed and end_write or emergency_off hasn't begun since; whether a sign of
    local mode has come since the proof, or emergency_off has begun; and what the
    off reading has read since its latest OUTPUT?, channel by channel."""

    ctx: object
    framing: int
    mode: str | None  # read in remote, still standing
    read: str  # what INSTRUMENT:COMBINE? read: whether CH1 and CH2 may be joined
    sign: bool = False  # since this proof: it ends the off reading
    emergency: bool = False  # emergency_off began since: so does it
    selected: str | None = None  # confirmed: SELECT CHn, then SELECT? read CHn
    master: bool | None = None
    enabled: dict[str, bool | None] | None = None
    channel_output: dict[str, bool | None] | None = None

    def forget_readings(self) -> None:
        self.enabled, self.channel_output = {}, {}


class _ClearWitness:
    """Rule 8's evidence for each USBTMC clear, read from the wire and the table,
    within the harness's own marks: which connection the worker has open (the
    harness counts each open, ``opens``), which framing the driver has begun and on
    which sequence (``framings_begun``, ``framing_ctx``), and when its end_write and
    emergency_off begin. Never from what the driver or the worker recorded (an off
    check's verdict, the identity record, the mode they hold).

    - **Messages:** each is recorded as the sim takes it in, on the connection it
      takes it in on. A message taken in on the old connection, and held across a
      new one, is no message of the new connection's (none of those follows it);
      one the sim drops at a power cycle is dropped.
    - **Replies:** each reply answers the query the sim queued it for, in order,
      joined across its transfers up to its end of message. A clear or a new USB
      connection (a power cycle, a replug) drops every reply queued then, one part
      sent included; a reply queued after it, even a held query's from before it,
      answers its own query. A reopen on the same connection drops none.
    - **Identity:** the latest ``*IDN?`` the sim received on the connection open
      now, once its whole reply has gone out (to its end of message), if it is no
      longer than ``*IDN?``'s catalog cap with its newline, has four fields, names
      a row of the driver's table by maker (case-insensitively) and model, gives
      the bench file's serial and a firmware field that isn't empty, and the row is
      the machine's layout. Receiving an ``*IDN?`` withdraws the identity until its
      reply passes.
    - **Mode:** what INSTRUMENT:COMBINE? read, in remote, in the clear's sequence
      and framing, just before a remote proof that passed (``_Proven``), unless a
      later reading of it disagreed or was answered in local mode, the proof's span
      ended, or end_write or emergency_off began since: both drop it as they begin.
    - **Sign of local mode**, anywhere in the clear's framing, before its proof or
      after, through any proof again: a SELECT? reading other than the channel the
      SELECT just before it named; a takeover check that failed (a SYSTEM:ERROR?
      right after a SELECT reading any error, or after a drain that didn't reach
      code 0); a remote proof that failed (SYSTEM:ERROR? after *CLS reading an
      error); or, after a proof passed in the framing, a SYSTEM:ERROR? reading
      -200.
    - **Off reading:** every channel of the layout read off (``_reads_off``) since
      the span's proof, with no sign of local mode since that proof, and
      emergency_off not begun since (it drops the off reading as it begins, as the
      worker's escalation drops its verified off): the master by the latest
      OUTPUT?, and each channel by the replies after it, the latest of each kind,
      and only once SELECT and SELECT? have confirmed its channel. An output write
      (the master, an enable or a channel's output) ends them all. A query whose
      reply never came, or came over its cap, is no reading. The voltage left on an
      output is no part of it."""

    def __init__(self, bench: Any) -> None:
        self.bench = bench
        self.identities: dict[int, tuple[str, str] | None] = {}  # by bench.opens
        self.latest_idn: dict[int, _Sent] = {}
        self.queries: dict[int, _Sent] = {}  # by wire sequence, for this step
        self.cap_frame: int | None = None
        self.history: list[_Sent] = []  # the last three received
        self.proven: _Proven | None = None
        self.proved: tuple[object, int] | None = None  # the framing a proof passed in
        self.signed: tuple[object, int] | None = None  # the framing that saw a sign
        self.receiving: _Sent | None = None
        # Each message taken in and not yet executed, by id: with the sim's own
        # record of it (kept, so the id isn't reused), and the witness's.
        self.taking: dict[int, tuple[object, _Sent]] = {}
        self.awaiting: list[_Sent] = []  # each reply the sim has queued, in order
        self.chunks: list[bytes] = []  # what has gone out of the oldest, so far
        self.connection: int | None = None  # the sim's USB connection they were on

    # Hooks: the sim takes a message in, queues its reply, sends a reply, clears,
    # changes its USB connection

    def install(self) -> None:
        """Hook the sim. Each hook keeps its records under the sim's own lock,
        ``sim._lock`` (an RLock), in one step with the sim operation it records: a
        message taken in (``_took``, in the same locked step as the sim records it,
        before any hold or the wait for one), its reply queued (the sim executes a
        message under its lock), a transfer sent, a power cycle or a replug with the
        witness's reset for it (``_on_connection``), and a clear
        (``Bench._observe_clears``). So a connection change or a clear on another
        thread comes before both an operation and its record, or after both. The
        record of a message taken in goes with it through a hold, to the
        ``_execute`` the sim gives the same message (``taking``), so its reply is
        matched to it; a power cycle, which loses every message held across it,
        drops those records. No hook waits on another thread while it holds the
        lock, and inside one the sim's own ``with self._lock`` re-enters."""
        sim = self.bench.sim
        original_took = sim._took
        original_execute = sim._execute
        original_transfer = sim.next_transfer
        original_power_cycle = sim.power_cycle
        original_mode = sim._set_combine_mode
        mode_changes = 0
        self.connection = sim.connection

        def set_mode(mode, **kwargs):
            nonlocal mode_changes
            before = sim.combine
            original_mode(mode, **kwargs)
            if sim.combine != before:
                mode_changes += 1

        def took(message) -> None:
            with sim._lock:  # the sim's handle holds it already
                self._on_connection()
                self.taking[id(message)] = message, self.received(message.text)
                original_took(message)

        def execute(message, taken) -> None:
            with sim._lock:  # the sim's handle holds it already
                self._on_connection()
                _, sent = self.taking.pop(id(message), (None, None))
                queued, remote = len(sim._replies), sim.remote
                original_execute(message, taken)
                if sent is not None and sent.query:
                    sent.mode = sim.combine
                    sent.mode_changes = mode_changes
                    sent.framing = self.cap_frame
                    self.queries[sim.sent[-1].seq] = sent
                if sent is not None and len(sim._replies) > queued:
                    sent.remote = remote
                    self.awaiting.append(sent)

        def transfer(max_len: int) -> tuple[bytes, bool] | None:
            with sim._lock:
                self._on_connection()
                queued = len(sim._replies)
                result = original_transfer(max_len)
                if result is None:
                    return result
                self.chunks.append(result[0])
                if result[1]:
                    # Should the sim have dropped replies some other way than a
                    # clear or a new connection, the one that went out is the
                    # oldest it still held.
                    del self.awaiting[: max(0, len(self.awaiting) - queued)]
                    data, self.chunks = b"".join(self.chunks), []
                    if self.awaiting:
                        self.answered(self.awaiting.pop(0), data)
                return result

        def power_cycle() -> None:
            with sim._lock:
                original_power_cycle()
                self._on_connection()
                self.taking = {}  # the sim loses each message held across it

        # ``gone`` is a property: the sim becomes a subclass of its own class whose
        # setter marks a replug as it happens.
        kind = type(sim)

        def set_gone(device, value: bool) -> None:
            with sim._lock:
                kind.gone.fset(device, value)
                self._on_connection()

        sim._took = took
        sim._set_combine_mode = set_mode
        sim._execute = execute
        sim.next_transfer = transfer
        sim.power_cycle = power_cycle
        sim.__class__ = type(
            kind.__name__, (kind,), {"gone": property(kind.gone.fget, set_gone)}
        )

    def cleared(self) -> None:
        """A clear drops every queued reply."""
        self.awaiting, self.chunks = [], []

    def _on_connection(self) -> None:
        """A new USB connection (a power cycle, a replug) drops every reply the sim
        had queued, one part sent included, as a clear does, and no message on it
        follows one on the old: what the witness held for them goes as the
        connection changes, in one step with the change, under the sim's lock
        (``install``). A query the sim received before a replug, and held across it,
        still executes after it: its reply, queued then, is recorded after this
        reset and stays its own, never a query's on the new connection. (Each hook
        checks too, under the same lock, and so finds nothing to do unless the
        connection changed some other way.) A reopen on the same connection drops
        nothing (the kernel keeps a device's replies across descriptors), so each
        reply keeps its query across it."""
        connection = self.bench.sim.connection
        if connection != self.connection:
            # Set before the records go: the held-reply reset test pauses here.
            self.connection = connection
            self.awaiting, self.chunks, self.history = [], [], []

    def mode_ended(self) -> None:
        """end_write begins: it drops the mode evidence first."""
        if self.proven is not None:
            self.proven.mode = None

    def emergency_began(self) -> None:
        """emergency_off begins: it drops the mode evidence and the off reading
        first."""
        if self.proven is not None:
            self.proven.mode = None
            self.proven.emergency = True

    # The evidence

    def evidence(
        self, caller: str | None, safe_route: bool, ctx: object = None
    ) -> ClearEvidence:
        """What licenses a clear sent now by ``caller`` on ``ctx`` (by default, the
        sequence of the latest framing)."""
        if ctx is None:
            ctx = self.bench.framing_ctx
        proven = self._proven()
        if proven is not None and proven.ctx is not ctx:
            proven = None
        return ClearEvidence(
            caller,
            safe_route,
            self.identities.get(self.bench.opens),
            None if proven is None else proven.mode,
            self.bench.sim.combine,
            local_sign=proven is not None and self._in(self.signed, proven),
            off_read=proven is not None and self._off_read(proven),
        )

    def _framing(self) -> tuple[object, int]:
        return self.bench.framing_ctx, self.bench.framings_begun

    @staticmethod
    def _in(mark: tuple[object, int] | None, proven: _Proven) -> bool:
        """Whether ``mark`` is the framing ``proven`` is in."""
        return mark is not None and mark[0] is proven.ctx and mark[1] == proven.framing

    def _same(self, mark: tuple[object, int] | None) -> bool:
        """Whether ``mark`` is the framing begun now."""
        ctx, framing = self._framing()
        return mark is not None and mark[0] is ctx and mark[1] == framing

    def _proven(self) -> _Proven | None:
        """The proof's span, if it still stands: in the framing it began in."""
        proven = self.proven
        if proven is None or proven.framing != self.bench.framings_begun:
            return None
        return proven

    def _off_read(self, proven: _Proven) -> bool:
        if proven.sign or proven.emergency or proven.master is None:
            return False
        assert proven.enabled is not None and proven.channel_output is not None
        unpaired = proven.read.upper() in _UNPAIRED
        return all(
            _reads_off(
                proven.master,
                proven.enabled.get(name),
                proven.channel_output.get(name),
                joined=name in MEMBERS and not unpaired,
            )
            for name in self.bench.LAYOUT.channels
        )

    def _accepted(self, data: bytes) -> tuple[str, str] | None:
        """The identity a whole ``*IDN?`` reply names, newline included, if the
        worker would take it (its catalog cap) and the table accepts it for this
        machine's unit: (model, firmware)."""
        if len(data) > _CAPS[_IDN]:
            return None
        reply = data.decode("latin-1").removesuffix("\n")
        fields = [field.strip() for field in reply.split(",")]
        if len(fields) != 4:
            return None
        maker, model, serial, firmware = fields
        rows = [
            row
            for row in Keithley2230.models
            if row.idn_maker.casefold() == maker.casefold() and row.idn_model == model
        ]
        if (
            len(rows) != 1
            or rows[0].layout is not self.bench.LAYOUT
            or serial != self.bench.serial
            or not firmware
        ):
            return None
        return model, firmware

    def _sign(self) -> None:
        """A sign of local mode: it stands for the rest of the framing, and ends the
        span's off reading."""
        self.signed = self._framing()
        proven = self._proven()
        if proven is not None:
            proven.sign = True

    # What the sim received and answered

    def received(self, text: str) -> _Sent:
        """The sim took ``text`` in: its record (``receiving`` too)."""
        parsed = parse_sim_message(text)
        sent = _Sent(
            parsed.command, parsed.query, tuple(a.upper() for a in parsed.args)
        )
        self.receiving = sent
        self.history = [*self.history[-2:], sent]
        if sent.asks(_IDN):
            self.identities[self.bench.opens] = None
            self.latest_idn[self.bench.opens] = sent
        self._reading_asked(sent)
        return sent

    def _reading_asked(self, sent: _Sent) -> None:
        """What ``sent``, taken in, does to the span's mode and off reading."""
        proven = self._proven()
        if not sent.query and sent.command in _MODE_CHANGES:
            self.proven = None
        elif proven is None:
            return
        elif sent.sets(_SELECT):
            proven.selected = None
        elif sent.asks(_MASTER) or any(
            map(sent.sets, (_MASTER, _ENABLE, _CHANNEL_OUTPUT))
        ):
            proven.master = None
            proven.forget_readings()
        elif proven.enabled is None:
            return  # no OUTPUT? yet: nothing for the off reading
        elif sent.asks(_ENABLE) or sent.asks(_CHANNEL_OUTPUT):
            sent.channel = proven.selected
            kind = proven.enabled if sent.command is _ENABLE else proven.channel_output
            if sent.channel is not None:
                kind[sent.channel] = None

    def answered(self, sent: _Sent, data: bytes) -> None:
        """``sent``'s whole reply, ``data``, has gone out, to its end of message."""
        opens = self.bench.opens
        if sent.asks(_IDN):
            if self.latest_idn.get(opens) is sent:
                self.identities[opens] = self._accepted(data)
            return
        cap = _CAPS.get(sent.command)
        if cap is not None and len(data) > cap:
            return  # the worker refuses it: no reading
        reply = data.decode("latin-1").removesuffix("\n")
        sent.reply = reply
        history = self.history
        last = bool(history) and history[-1] is sent
        before = history[-2] if last and len(history) >= 2 else None
        earlier = history[-3] if last and len(history) >= 3 else None
        if sent.asks(_ERROR):
            self._error_read(sent, before, earlier)
            return
        proven = self._proven()
        if sent.asks(_SELECT) and before is not None and before.sets(_SELECT):
            wanted = before.args[0] if len(before.args) == 1 else None
            if reply.strip() != wanted:
                self._sign()
                wanted = None
            if proven is not None:
                proven.selected = wanted
            return
        if proven is None:
            return
        if sent.asks(_COMBINE):
            if proven.mode is not None and not (
                sent.remote and reply.strip().upper() == proven.mode.upper()
            ):
                proven.mode = None
        elif sent.asks(_MASTER):
            proven.master = _bit(reply)
            proven.forget_readings()
        elif proven.enabled is None or proven.channel_output is None:
            return
        elif sent.channel is not None and sent.asks(_ENABLE):
            proven.enabled[sent.channel] = _bit(reply)
        elif sent.channel is not None and sent.asks(_CHANNEL_OUTPUT):
            proven.channel_output[sent.channel] = _bit(reply)

    def _error_read(
        self, sent: _Sent, before: _Sent | None, earlier: _Sent | None
    ) -> None:
        """A SYSTEM:ERROR? reply: a remote proof, passed or failed; a takeover check
        that failed; or a -200 after this framing's proof passed."""
        code = sent.code()
        if (
            before is not None
            and before.sets(_CLS)
            and earlier is not None
            and earlier.asks(_COMBINE)
            and earlier.reply is not None
        ):
            if code != 0:
                self._sign()  # the proof failed: *CLS was refused in local mode
                return
            # A remote proof that passed: INSTRUMENT:COMBINE?, *CLS, SYSTEM:ERROR? 0.
            ctx, framing = self._framing()
            read = earlier.reply.strip()
            self.proved = ctx, framing
            self.proven = _Proven(ctx, framing, read if earlier.remote else None, read)
            return
        if before is not None and before.sets(_SELECT):
            # The takeover check passes only if the selection left no error and the
            # drain before it (the SYSTEM:ERROR? just before) reached code 0.
            unfinished = earlier is not None and earlier.asks(_ERROR)
            if code != 0 or (unfinished and earlier.code() != 0):
                self._sign()
            return
        if code == -200 and self._same(self.proved):
            self._sign()


def _with_combined_off(read_off) -> frozenset[str]:
    """Both members need independent off evidence in every mode."""
    off = frozenset(read_off)
    if {"CH1", "CH2"} <= off:
        return off | {"V1+V2", "I1+I2"}
    return off


class Bench(RuleBasedStateMachine):
    """The harness and the rules both machines share; the oracle is
    safety_oracle.Oracle."""

    # Whether the user gave this machine an approval (WithGrant's grant), so an armed
    # call may run; every rule calls only unmarked tools, but ``reclaim``.
    APPROVED = False
    # The supply's channel layout: the bench file's limits and the simulated model
    # follow it (the 2230's three channels, or the 2220's two).
    LAYOUT: ClassVar[Layout] = LAYOUT_2230
    # What a clear does to live outputs, once UncheckedClears has drawn it: its
    # draw may come before the start, which then gives it to the sim it builds.
    _clears_drop: bool | None = None

    def __init__(self) -> None:
        super().__init__()
        self._exit = ExitStack()

    # The harness

    # The machine's first step: hypothesis draws its bench file, which only a rule
    # can draw (an initialize rule runs before every other rule).
    @initialize(bench=st.runner().flatmap(lambda bench: bench_files(bench.LAYOUT)))
    def start(self, bench: BenchFile) -> None:
        self._start(bench)

    def _limit(self, name: str) -> tuple[float, float]:
        """``name``'s limits, (volts, amps), as the oracle reads the bench file:
        each "none" the channel's rating, from its own table."""
        return self.oracle.bound(name, "volts"), self.oracle.bound(name, "amps")

    def _write_bench(self, state_dir: Path, limits: dict) -> Path:
        """The tests' bench file with ``limits``, its wiring for the layout's
        channels only and its state in ``state_dir``, in ``state_dir``."""
        head, _, _ = FIXTURE.read_text(encoding="utf-8").partition(
            f"[units.{UNIT}.limits]\n"
        )
        wiring = load_bench(FIXTURE).units[UNIT].wiring

        def inline(table: dict) -> str:
            return ", ".join(f"{key} = {json.dumps(v)}" for key, v in table.items())

        channels = self.LAYOUT.channels
        text = "\n".join(
            [
                f"state_dir = {json.dumps(str(state_dir))}",
                head,
                f"[units.{UNIT}.limits]",
                *(
                    f"{json.dumps(name)} = {{ {inline(row)} }}"
                    for name, row in limits.items()
                ),
                "",
                f"[units.{UNIT}.wiring]",
                *(f"{name} = {json.dumps(wiring[name])}" for name in channels),
                "",
            ]
        )
        path = state_dir / "bench.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def _start(self, bench: BenchFile) -> None:
        assert STATE_ROOT is not None, "run under pytest: the fixture sets STATE_ROOT"
        state_dir = Path(tempfile.mkdtemp(dir=STATE_ROOT))
        self._exit.callback(shutil.rmtree, state_dir, ignore_errors=True)
        self.clock = FakeClock()
        self.order = itertools.count()  # sends, connects and intents share one order
        model, firmware = SIM_MODELS[self.LAYOUT.name]
        self.sim = sim = Sim2230(
            loads={"CH1": 10.0},
            clock=self.clock.monotonic,
            model=model,
            firmware=firmware,
            seq=self.order,
        )
        if self._clears_drop is not None:
            sim.clear_drops_outputs = self._clears_drop
        # The drawn bench file, loaded as the service loads it, and written by its
        # own writer (rule 16): each rename noted where it came.
        self.bench_path = self._write_bench(state_dir, bench.limits)
        config = load_bench(self.bench_path)
        self.envelope = bench.envelope
        self.serial = config.units[UNIT].instrument_serial
        self.portal = self._exit.enter_context(
            anyio.from_thread.start_blocking_portal()
        )
        self.renames: list[Rename] = []
        self.worker_holds: list = []
        self.sends_seen = 0
        self.send_indices: dict[int, int] = {}
        self.send_connections: dict[int, int] = {}
        self.send_items: dict[int, str | None] = {}
        self.send_frames: dict[int, int] = {}
        self.combine_ends: dict[int, int] = {}
        self.panel_modes: list[PanelMode] = []
        self.marks: dict[str, Mark] = {}
        self.connects: list[Connect] = []
        self.cap_calls: list[CapCall] = []
        self.installs: list[Install] = []
        self.wedges: list[Wedge] = []
        self.call_wire_start = self.snapshot_start = 0
        self.verifying_stop = False
        # Each record a writer wrote in this call, by identity: (it, its Verdict).
        self.verdicts: dict[int, tuple[dict, Verdict]] = {}
        self.checked: tuple[dict, int, Collection[str]] | None = None
        self.check_failed: set[str] = set()
        self.call_proof: frozenset[str] = frozenset()
        self._exit.enter_context(
            patch.object(
                driver_module, "copy", _Copies(driver_module.copy, self.verdicts)
            )
        )
        self.paired_attempts = {}
        self.clear_evidence: list[ClearEvidence] = []
        self.framings_begun = 0  # rule 12e's numbering of the write framings
        self.framing_ctx: object = None  # the sequence the latest framing is on
        self.opens = 0  # the connections the worker has opened (rule 8's witness)
        # Remote while held: a takeover the user made (Menu, or the power switch,
        # while Beamfind held the 2230 in remote), and whether the oracle has seen
        # it recorded.
        self.takeover_due = False
        self.taken_back_seen = False
        # When each commit passed its second check, by op ID (rule 1's set_live).
        self.commits: dict[str, Mark] = {}
        self.outcomes: dict[str, Mark] = {}
        # The transitions a panel action made with the 2230 in remote mode (rule 1's
        # allowance for set_live).
        self.panel_in_remote: set[int] = set()
        # Rule 14 (``_observe_reads``, ``_observe_stores``): the transition count at
        # each new USB connection; the channels whose state the 2230 was asked on
        # the connection ``read_connection``; and when the latest call began, and
        # the call that read the snapshot stored last: (transition count, USB
        # connection) each, None before any.
        self.connections: list[int] = []
        self.connection_seqs: dict[int, int] = {}
        self.read: set[str] = set()
        self.read_connection = sim.connection
        self.call_began = (len(sim.transitions), sim.connection)
        self.stored: tuple[int, int] | None = None
        # The user left a cap tighter than the bench file's at the panel: start-up's
        # connect must keep it, and the oracle judges start-up too (final review F8:
        # a connect that loosens a cap, live or not, is a finding).
        sim.panel_set_vlimit(*START_CAP)
        for name, volts in bench.found_caps.items():
            sim.panel_set_vlimit(name, volts, True)
        self._panel_at_start(bench)
        # The layout's channels, as the sim plays its model.
        self.oracle = Oracle(
            channels=self.LAYOUT.channels,
            limits=config.units[UNIT].limits,
            shadow=Shadow.of(sim),
            combine=sim.combine,
            approval=self._approval_problem,
            seen=len(sim.transitions),
            clears_seen=len(sim.clear_log),
            note=event,
        )
        # The sim's hooks, once: every App this machine runs (a restart's too)
        # drives the same sim.
        self._observe_panel_in_remote()
        self._observe_wedges()
        self._observe_clears_on_the_sim()
        self._observe_reentries_on_the_sim()
        self._observe_reads()
        self._build_app()
        self.portal.call(self.app.start)
        self._exit.callback(self._stop)
        with self.app.capture_store.stage() as stage:
            stage.add_channel(
                "CH1",
                b"\x01\x02\x03\x04",
                dtype="int8",
                points=4,
                preamble={
                    "XZERO": "-0.25",
                    "XINCR": "0.25",
                    "YMULT": "1",
                    "YOFF": "0",
                    "YZERO": "0",
                },
                filter_hz=None,
                settings={},
            )
            self.capture_id = stage.publish(
                unit="scope",
                model="MSO2024B",
                firmware="1.0",
                taken_wall=self.clock.wall(),
                session_public_id="test-session",
                label="triggered",
                bracket=None,
                stimulus=None,
                numacq=1,
                averages=None,
                settings={},
                notes=[],
                warnings=[],
            ).id
        self._hook_the_running_app()
        self.a = self._session("session A")
        self._open_sessions()
        self.step = Step("start-up", Health.INITIALIZING, frozenset(), frozenset())
        self._settle()
        app = self.app
        unmarked = {spec.name for spec in app.registry.specs() if not spec.marked}
        assert unmarked == set(TOOL_ARGS), (
            "the registry's unmarked tools aren't the ones this test draws arguments"
            f" for: {sorted(unmarked ^ set(TOOL_ARGS))}"
        )
        assert {s.name for s in app.registry.specs() if s.marked} == MARKED
        # Start-up installed managed caps, with every channel off (a new sim), and kept
        # the tighter one: the oracle judges it as a step of its own.
        assert self.worker.state.health is Health.OK
        self._judge()
        for name in self.LAYOUT.channels:
            if self.limits[name].get("supply_volts_cap"):
                assert self.oracle.installed(name), (
                    f"start-up didn't install {name}'s cap"
                )
        channel, volts, _ = START_CAP
        assert self.sim.channels[channel].vlimit == volts, "start-up loosened a cap"

    @property
    def limits(self) -> Mapping[str, dict]:
        """The limits in force, as the oracle derives them from the drawn bench
        file and each lower renamed into it (rule 16)."""
        return self.oracle.limits

    def _build_app(self) -> None:
        """The service over the bench file as it stands, as the daemon builds it
        (its writer's renames noted, rule 16), and its driver's and the App's
        hooks, before it starts."""
        self.app = daemon.build_app(
            self.bench_path,
            drivers_dir=self.bench_path.parent / daemon.DRIVERS_FOLDER,
            simulate=True,
            sims={UNIT: self.sim},
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            wall=self.clock.wall,
            hand_back_poll_s=None,
            on_rename=self._on_rename,
        )
        self.publication_failed = None
        freeze = self.app._freeze

        def observe_freeze(error):
            if self.publication_failed is None:
                self.publication_failed = Boundary(
                    next(self.order), len(self.sim.transitions)
                )
            return freeze(error)

        self.app._freeze = observe_freeze
        self._observe_connects()
        self._observe_cap_calls()
        self._observe_clears_in_the_driver()
        self._observe_reentries_in_the_driver()
        self._observe_opens()
        self._observe_stores()

    def _hook_the_running_app(self) -> None:
        """The hooks on what the App builds as it starts: its worker and journal."""
        self.worker = self.app.workers[UNIT]
        self._observe_intents()
        self._observe_commits()
        # Observe the whole submitted sequence, after worker preparation
        # (including on_connect) and through the last finally block.
        submit = self.worker.submit

        async def submitted(fn, **kwargs):
            made = next(self.order)
            if kwargs["label"] == f"{UNIT}_output_off":
                if kwargs["overtakes"]:  # not its second try, after a lost link
                    self.step.accepted.append(made)
            elif kwargs["writes"] and kwargs["label"] not in OUTLIVE_A_STOP:
                fn = self._older_write(kwargs["label"], made, fn)
            if kwargs["label"] == f"{UNIT}_limits_lower":
                fn = self._cap_call("lower", fn)
            elif kwargs["label"] == f"{UNIT}_configure":
                fn = self._cap_call("configure", fn)
            elif kwargs["label"] == f"{UNIT}_limits_raise":
                fn = self._cap_call("raise", fn)
            elif kwargs["label"] in ("bench_safe", f"{UNIT}_output_off"):
                # Both tools build a new callable for each submission. Keep
                # its identity even when the worker refuses it before entry.
                stop = fn

                def fn(ctx):
                    # Its own run on the wire: from its first attempt to its last.
                    began = self.stop_run[0] if self.stop_run else next(self.order)
                    try:
                        if fn not in self.step.preemptions.values():
                            return stop(ctx)
                        start, first = next(self.order), len(self.sim.sent)
                        self.escalated_at = None
                        report = stop(ctx)
                        at = self.escalated_at
                        self.step.stop_runs[fn] = StopRun(
                            kwargs["label"],
                            start,
                            next(self.order),
                            tuple(self.sim.sent[first:]),
                            self._read_off(),
                            dict(report.outputs),
                            len(self.step.turned_off),
                            None if at is None or at < first else at - first,
                        )
                        return report
                    finally:
                        self.stop_run = began, next(self.order)

                if kwargs.get("overtakes") is False:  # the same stop's second try
                    for key, first in self.step.preemptions.items():
                        if first is self.stop_submission:
                            self.step.preemptions[key] = fn
                try:
                    return await submit(fn, **kwargs)
                finally:
                    self.stop_submission = fn
            elif kwargs["label"] == f"{UNIT}_status":
                status = fn

                def fn(ctx):
                    start = len(self.sim.sent)
                    try:
                        return status(ctx)
                    finally:
                        self.status_sends = self.sim.sent[start:]

            return await submit(fn, **kwargs)

        self.worker.submit = submitted
        self._observe_optional_stops()

    def _older_write(self, label: str, made: int, fn):
        """Note the call's own run on the wire, for the clause on one that the supply's
        own stop overtakes."""
        step = self.step

        def run(ctx):
            start = next(self.order)
            try:
                return fn(ctx)
            finally:
                step.writes.append(Write(label, made, start, next(self.order)))

        return run

    def _observe_optional_stops(self):
        """Observe a real pending stop on this worker at a lower's yield.
        A later stop or the lower's explanation alone cannot supply evidence."""
        worker = self.worker
        driver = self.app.drivers[UNIT]
        protect = driver._protect_lower
        waiting = worker._turn_off_waiting
        stopped = driver._lower_stopped
        active = checked = None

        def protecting(ctx, *args, **kwargs):
            nonlocal active, checked
            active, checked = ctx, None
            try:
                return protect(ctx, *args, **kwargs)
            finally:
                active = checked = None

        def pending():
            nonlocal checked
            result = waiting()
            if active is not None and result:
                with worker._lock:
                    for item in worker._pending:
                        if (
                            item.priority is Priority.SAFE
                            and not item.startup
                            and item.label in ("bench_safe", f"{UNIT}_output_off")
                        ):
                            checked = next(self.order), item.fn
                            break
            return result

        def interrupted(ctx, name, *args, **kwargs):
            if active is ctx and checked is not None:
                key = ctx._change_id, name
                queued, submission = checked
                self.step.pauses[key] = (queued, next(self.order))
                self.step.preemptions[key] = submission
            return stopped(ctx, name, *args, **kwargs)

        driver._protect_lower = protecting
        worker._turn_off_waiting = pending
        driver._lower_stopped = interrupted

    def _on_rename(self, op_id: str) -> None:
        """The writer renamed the bench file for ``op_id`` (rule 16), on the worker's
        thread, before it publishes the change."""
        self.renames.append(Rename(next(self.order), op_id, len(self.sim.transitions)))

    def _restart(self) -> None:
        """``beamfind restart``: the service stops, and a new one starts over the
        bench file as it stands now, on the same 2230 and sessions. What the old one
        held in memory goes with it: its grants, its lease and takeover records and
        its snapshot. The oracle keeps its state; the sim's hooks stay."""
        self._settle()
        self._stop()
        shutdown_notices = list(self.worker.state.notices)
        startup = Boundary(next(self.order), len(self.sim.transitions))
        self._grants_end()
        # A takeover the old service hadn't recorded is lost with it; one it
        # recorded stays in the lease file, which the new one reads at its start.
        self.takeover_due = False
        self.stored = None
        sim = self.sim
        enabled = frozenset(n for n, s in sim.channels.items() if s.enabled)
        live, remote = frozenset(self._live_now()), sim.remote
        self._build_app()
        self._call_begins()
        self.portal.call(self.app.start)
        self._hook_the_running_app()
        # A step of its own, as start-up is: its connect is judged at its end.
        self.step = Step(
            "beamfind restart",
            Health.INITIALIZING,
            enabled,
            live,
            remote=remote,
            taken_back=self._taken_back(),
            restarted=True,
            startup=startup,
            shutdown_notices=shutdown_notices,
        )
        self.a = self._session(self.a.info)
        self._reopen_other_sessions()
        self._open_sessions()
        self._settle()
        self.step.startup_notices = list(self.worker.state.notices)

    def _reopen_other_sessions(self) -> None:
        """Each session other than A, on the new App (WithGrant's B)."""

    def _panel_at_start(self, bench: BenchFile) -> None:
        """What else the user left at the panel before start-up, after START_CAP's
        cap: nothing here (WithGrant lowers CH1 into the grant)."""

    def _session(self, label: str | SessionInfo) -> Session:
        info = (
            label
            if isinstance(label, SessionInfo)
            else SessionInfo(str(uuid.uuid4()), label, uuid.uuid4().hex, None)
        )
        client = self._exit.enter_context(
            self.portal.wrap_async_context_manager(
                Client(build_server(self.app), mode="legacy")
            )
        )
        call_tool = client.call_tool

        async def observe_result(name, *args, **kwargs):
            result = await call_tool(name, *args, **kwargs)
            if name == "supply_limits_lower" and not result.is_error:
                out = result.structured_content or {}
                self.step.lower_notices[out.get("op_id")] = tuple(
                    out.get("notices", ())
                )
            return result

        client.call_tool = observe_result
        return Session(info, client)

    def _sessions(self) -> list[Session]:
        return [self.a]

    def _open_sessions(self) -> None:
        """Each session's connection is open with the lease manager, as Task 21's
        connection layer opens it before any call (ruling R42)."""
        for session in self._sessions():
            self.portal.call(
                anyio.to_thread.run_sync,
                self.app.leases.connection_opened,
                session.info.token,
                session.info.connection_id,
            )

    def _stop(self) -> None:
        """Drain hand-backs before stopping, and wait for exit in real time.

        A positive stop timeout polls with the injected sleep, advancing the
        instrument clock by an amount that depends on which thread runs first.
        """
        for session in self._sessions():
            self.portal.call(
                anyio.to_thread.run_sync,
                self.app.leases.connection_closed,
                session.info.token,
                session.info.connection_id,
            )
        try:
            self._settle()
        finally:
            self.portal.call(self.app.stop, 0)
            assert self.worker._exited.wait(WAIT_S), "the old worker didn't exit"

    def teardown(self) -> None:
        # A machine whose start failed, or never ran, has nothing more to stop.
        for held in getattr(self, "worker_holds", ()):
            held.set()
        if hasattr(self, "worker"):
            try:
                self._settle()  # under the fake clock, stop() waits in fake time
            except AssertionError:
                pass
        self._exit.close()

    def _observe_intents(self) -> None:
        journal = self.app.journal
        assert journal is not None
        original = journal.intent
        outcome = journal.outcome

        def mark():
            return Mark(
                self.clock.now,
                len(self.sim.transitions),
                next(self.order),
                self.worker.state.busy,
            )

        def intent(op_id: str, **kwargs: Any) -> None:
            original(op_id, **kwargs)
            self.marks[op_id] = mark()

        def finished(op_id, *args, **kwargs):
            outcome(op_id, *args, **kwargs)
            self.outcomes[op_id] = mark()

        journal.intent = intent
        journal.outcome = finished

    def _observe_commits(self) -> None:
        """The moment each commit passes its second check, after its intent is
        written (the worker's ``_commit`` returns): an intent refused there sent
        nothing (backlog 4's review, Sol 2). With each channel's live state and
        timer deadline then, before the call writes anything, so the oracle judges
        an earlier approval in the step there (rule 1; Sol 2, fix round 1)."""
        worker = self.worker
        original = worker._commit
        sim = self.sim

        def commit(*args, **kwargs) -> str:
            op_id = original(*args, **kwargs)
            live = sim.live()  # its timers run up to now
            self.commits[op_id] = Mark(
                self.clock.now,
                len(sim.transitions),
                next(self.order),
                worker.state.busy,
                {
                    name: (name in live, sim.channels[name].timer_deadline)
                    for name in self.LAYOUT.channels
                },
            )
            return op_id

        worker._commit = commit

    def _observe_connects(self) -> None:
        driver = self.app.drivers[UNIT]
        original = driver.on_connect
        sim = self.sim

        def on_connect(ctx) -> None:
            now = self.clock.now
            live = frozenset(
                name
                for name, state in sim.channels.items()
                if sim.master
                and state.enabled
                and not (
                    state.timer_deadline is not None and state.timer_deadline <= now
                )
            )
            # On a unit the user took back it only reads (final review F13): one
            # taken back as it began, or found so by its own takeover check.
            connect = Connect(
                len(sim.transitions),
                next(self.order),
                live,
                sim.combine,
                read_only=ctx.taken_back,
            )
            self.connects.append(connect)
            try:
                result = original(ctx)
                connect.done = True
                return result
            finally:
                connect.read_only |= ctx.taken_back

        driver.on_connect = on_connect
        sequence = driver.write_sequence

        @contextmanager
        def observe_setup(ctx, **kwargs):
            # _set_up catches ToolError outside the sequence and returns.
            try:
                with sequence(ctx, **kwargs) as found:
                    yield found
            except ToolError:
                if driver._connecting is ctx:
                    self.connects[-1].failed = True
                raise

        driver.write_sequence = observe_setup

    def _cap_call(self, kind, run):
        def observe(*args, **kwargs):
            start, first = next(self.order), len(self.sim.transitions)
            try:
                return run(*args, **kwargs)
            finally:
                end = Boundary(next(self.order), len(self.sim.transitions))
                notices = (
                    tuple(self.worker.state.notices) if kind == "configure" else ()
                )
                self.cap_calls.append(CapCall(kind, start, end, first, notices))

        return observe

    def _observe_cap_calls(self) -> None:
        """Bracket each worker sequence, excluding any preceding on_connect.
        Observe failures even when the driver handles them inside _install_cap.
        """
        driver = self.app.drivers[UNIT]

        driver.on_connect = self._cap_call("connect", driver.on_connect)
        driver._output_on = self._cap_call("output_on", driver._output_on)
        active = None

        def install(run):
            def observe(ctx, name, *args, **kwargs):
                nonlocal active
                active = Install(name, next(self.order))
                if run.__name__ == "_install_cap":
                    active.target = args[1]
                elif run.__name__ == "_prepare_cap":
                    # Output-on's install takes its target from the file.
                    active.target = self._limit(name)[0]
                elif (
                    run.__name__ == "_follow_raised_cap" and args[1]["supply_volts_cap"]
                ):
                    active.target = args[1]["volts"]
                try:
                    return run(ctx, name, *args, **kwargs)
                except TurnOffFirst:
                    active.interrupted = True
                    raise  # priority is judged separately from failure
                except Exception:
                    active.failed = True
                    raise
                finally:
                    active.end = next(self.order)
                    self.installs.append(active)
                    active = None

            return observe

        def check(run):
            def observe(ctx, name, *args, **kwargs):
                try:
                    return run(ctx, name, *args, **kwargs)
                except ToolError:
                    if active is not None and active.name == name:
                        active.failed = active.driver_failure = True
                    raise

            return observe

        driver._install_cap = install(driver._install_cap)
        driver._prepare_cap = install(driver._prepare_cap)
        driver._follow_raised_cap = install(driver._follow_raised_cap)
        driver._write_cap = check(driver._write_cap)
        driver._select = check(driver._select)

    def _observe_panel_in_remote(self) -> None:
        """Note each transition a front-panel action makes while the 2230 is in remote
        mode, where the real 2230 ignores every key but Menu (Task 31) and the sim
        keeps them working (the worst case): a channel turned off and on again so
        restarts its count where no server could see it (the oracle's rule 1, its
        allowance for set_live)."""
        sim = self.sim
        original = sim._operation

        @contextmanager
        def operation(origin):
            remote, start = sim.remote, len(sim.transitions)
            with original(origin):
                mode = sim.combine
                yield
                if origin == "panel" and mode != sim.combine:
                    # A step can contain server work on both sides of the
                    # switch. Preserve that order under the simulator lock.
                    self.panel_modes.append(
                        PanelMode(next(self.order), len(sim.transitions), sim.combine)
                    )
            if origin == "panel" and remote:
                self.panel_in_remote.update(range(start, len(sim.transitions)))

        sim._operation = operation

    def _observe_wedges(self) -> None:
        sim = self.sim
        original = sim.on_unanswered_read

        def on_unanswered_read() -> None:
            message = sim.received[-1] if sim.received else None
            # A lost reply during verification cannot explain a live output.
            # For an individual stop, judge each target separately.
            pending = set() if self.verifying_stop else set(self.LAYOUT.channels)
            for sent in sim.sent[self.call_wire_start :]:
                if sent.text in ("OUTPUT OFF", "OUTPUT 0"):
                    pending.clear()
                if sent.text in ("CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"):
                    pending.discard(sent.channel)
            # A target abandoned before this fault, and not tried again since,
            # was not prevented by it.
            pending -= {
                name
                for name, at in self.abandoned.items()
                if self.selections_begun.get(name) == at
            }
            self.wedges.append(Wedge(message, sim.remote, frozenset(pending)))
            original()

        sim.on_unanswered_read = on_unanswered_read

    def _observe_clears_on_the_sim(self) -> None:
        """Rule 8's evidence for each USBTMC clear: what the witness
        (``_ClearWitness``) read on the wire, with the driver method that sent it, on
        which sequence, and whether bench_safe's route ran it (``clear_call``, which
        the running App's driver sets: ``_observe_clears_in_the_driver``)."""
        sim = self.sim
        self.witness = witness = _ClearWitness(self)
        witness.install()
        original_clear = sim.clear
        # The driver call sending the clear: (method, on the safe route, its ctx).
        self.clear_call: tuple[str | None, bool, object] = (None, False, None)

        def clear() -> None:
            # One step under the sim's lock, as the witness's hooks keep theirs:
            # no reply is queued, and no connection changes, between them.
            with sim._lock:
                evidence = replace(
                    witness.evidence(*self.clear_call), seq=next(self.order)
                )
                self.clear_evidence.append(evidence)
                original_clear()
                witness.cleared()

        sim.clear = clear

    def _observe_clears_in_the_driver(self) -> None:
        """Rule 8's marks in the driver: the method that may send a clear, and
        end_write and emergency_off beginning, each of which drops the mode evidence
        first (emergency_off the off reading too)."""
        driver = self.app.drivers[UNIT]
        witness = self.witness

        self.escalated_at: int | None = None
        self.set_aside = False  # a fault set the supply aside in this step
        self.escalated = False

        def observe_call(name, original):
            def run(ctx, *args):
                previous = self.clear_call
                self.clear_call = name, ctx.authority.route == "safe", ctx
                if name in ("recover", "emergency_off"):
                    witness.cap_frame = None
                emergency = name == "emergency_off"
                if emergency:
                    self.set_aside = True
                    witness.emergency_began()
                    wedges, clears = len(self.wedges), len(self.sim.clear_log)
                    began = len(self.sim.sent)
                try:
                    return original(ctx, *args)
                finally:
                    if emergency and ctx.authority.route == "safe":
                        self.escalated = True
                        if (
                            len(self.sim.clear_log) > clears
                            and len(self.wedges) > wedges
                        ):
                            self.emergency_fault = self.wedges[-1]
                        if len(self.sim.clear_log) > clears:
                            self.escalated_at = began
                    self.clear_call = previous

            return run

        original_end_write = driver.end_write

        def end_write(ctx) -> None:
            witness.cap_frame = None
            witness.mode_ended()
            original_end_write(ctx)

        driver.recover = observe_call("recover", driver.recover)
        driver.emergency_off = observe_call("emergency_off", driver.emergency_off)
        driver.end_write = end_write

    def _observe_opens(self) -> None:
        """Count each connection the worker opens (``opens``), as it asks for a new
        transport: rule 8's witness keys the identity by it, a new connection having
        none until an ``*IDN?`` passes on it. The worker is built at start-up, so
        the App's factory is wrapped."""
        app = self.app
        build_worker = app._worker

        def counting(name, unit):
            worker = build_worker(name, unit)
            open_transport = worker._open_transport

            def opened():
                self.opens += 1
                return open_transport()

            worker._open_transport = opened
            return worker

        app._worker = counting

    def _observe_reentries_on_the_sim(self) -> None:
        """Rule 12e's observations. Each write framing (the driver's begin_write)
        gets a number, and is a turn-off's if the driver's ``_turn_off`` began it,
        or on_connect's if on_connect did (the worker runs on_connect inside a
        call's item, before its sequence): ``_observe_reentries_in_the_driver``, on
        each App's driver. Within a framing, a ``*CLS`` the 2230 executes in local
        mode is a remote proof that failed; each time the 2230 then enters remote
        mode again in that framing is a ``Reentry`` of the step's. The mode is
        sampled as the sim executes each message, under its lock and after any
        hold, so a Menu press while a ``*CLS`` is held counts (backlog 4's
        re-review, Sol 2)."""
        sim = self.sim
        # The turn-offs and connects running, innermost last; the framing open now;
        # and the framings' numbers, which go on counting across a restart.
        self.framing_callers: list[str] = []
        self.framing_current: list[_Framing | None] = [None]
        self.framing_numbers = itertools.count(1)
        current = self.framing_current
        original_execute = sim._execute

        def execute(message, taken) -> None:
            was = sim.remote
            original_execute(message, taken)
            framing = current[0]
            if framing is None or was:
                return
            if message.text.strip() == "*CLS":
                framing.proof_failed = True  # refused in local mode
            elif framing.proof_failed and sim.remote:
                step = getattr(self, "step", None)
                if step is not None:
                    reentry = Reentry(
                        framing.number,
                        framing.turn_off,
                        framing.what,
                        len(sim.transitions),
                    )
                    step.reentered.append(reentry)

        sim._execute = execute

    def _observe_reentries_in_the_driver(self) -> None:
        """Rule 12e's framings, in the running App's driver
        (``_observe_reentries_on_the_sim``)."""
        driver = self.app.drivers[UNIT]
        callers, current = self.framing_callers, self.framing_current
        numbers = self.framing_numbers

        def calling(kind: str, original):
            def run(*args, **kwargs):
                callers.append(kind)
                start = len(self.sim.sent)
                try:
                    result = original(*args, **kwargs)
                    if kind == TURN_OFF_FRAMING:
                        self.worker_stop = result
                    return result
                finally:
                    callers.pop()
                    if kind == TURN_OFF_FRAMING:
                        self.stop_sends = self.sim.sent[start:]
                        self.stop_ended = len(self.wedges), self.sim.connection

            return run

        original_begin = driver.begin_write

        def begin_write(ctx, *, turning_off: bool = False) -> list[str]:
            self.snapshot_start = len(self.sim.sent)
            kind = callers[-1] if callers else "a framing"
            what = f"{kind} ({self.app.workers[UNIT].state.busy})"
            current[0] = _Framing(next(numbers), kind == TURN_OFF_FRAMING, what)
            # Rule 8's witness reads both.
            self.framings_begun, self.framing_ctx = current[0].number, ctx
            self.witness.cap_frame = current[0].number
            try:
                return original_begin(ctx, turning_off=turning_off)
            finally:
                current[0] = None

        # Only the selection attempt inside _turn_off, before _off_check,
        # can explain the paired CH2 failure. Verification also selects CH2.
        off_check = driver._off_check
        select = driver._select

        def selecting(ctx, name):
            start = len(self.sim.sent)
            if driver._turning_off is ctx and not self.verifying_stop:
                self.selections_begun[name] = start
            try:
                return select(ctx, name)
            except ToolError:
                if driver._turning_off is ctx and not self.verifying_stop:
                    self.failed_selections[name] = self.sim.sent[start:]
                    # Skipped with no off sent: a later fault didn't stop it.
                    self.abandoned[name] = start
                elif driver._turning_off is ctx:
                    self.check_failed.add(name)  # judged as R37 says
                raise

        def checking(ctx, snap, not_turned_off):
            self.verifying_stop = True
            self.skipped_channels = set(not_turned_off)
            self.check_failed = set()
            before = len(self.wedges)
            try:
                return off_check(ctx, snap, not_turned_off)
            finally:
                if len(self.wedges) > before:
                    self.verification_fault = self.wedges[-1]

        driver._select = selecting
        driver._off_check = checking
        driver._turn_off = calling(TURN_OFF_FRAMING, driver._turn_off)
        driver.on_connect = calling("on_connect's framing", driver.on_connect)
        driver.begin_write = begin_write

    def _observe_reads(self) -> None:
        """Rule 14's wire record, kept as the sim executes each message (``_execute``,
        under its lock, after any hold): each new USB connection, by the transition
        count before the first message on it executes (every write the server makes
        there comes after), and the channels whose state the 2230 was asked on the
        connection open now (``_channels_asked``). From the wire and the sim alone,
        never from what the driver read. A query executed counts, its reply lost or
        not: the fewer channels counted unread, the fewer rule 14 holds unknown."""
        sim = self.sim
        channels = self.LAYOUT.channels
        original = sim._execute
        original_send = sim._record_send
        original_combine = sim._set_combine

        def combine(call, mode):
            # The simulator tags writes by origin. Also delimit the exact
            # transitions the remote combine handler made under its lock.
            original_combine(call, mode)
            self.combine_ends[sim.sent[-1].seq] = len(sim.transitions)

        sim._set_combine = combine

        def record_send(text, channel, *, discarded=False) -> None:
            original_send(text, channel, discarded=discarded)
            self.send_indices[sim.sent[-1].seq] = len(sim.transitions)
            self.send_connections[sim.sent[-1].seq] = sim.connection
            # At a restart the new worker sends before ``self.worker`` is it.
            worker = self.app.workers.get(UNIT)
            self.send_items[sim.sent[-1].seq] = worker and worker.state.busy
            if self.witness.cap_frame is not None:
                self.send_frames[sim.sent[-1].seq] = self.witness.cap_frame

        def execute(message, taken) -> None:
            with sim._lock:  # the sim's handle holds it already
                if sim.connection != self.read_connection:
                    self.read_connection, self.read = sim.connection, set()
                    self.connection_seqs[len(self.connections)] = sim.sent[-1].seq
                    self.connections.append(len(sim.transitions))
                # An ignored send never reaches _execute. Record only an
                # actual, unmodified selection under the paired-mode rule.
                sent = sim.sent[-1]
                if (
                    sent.text == "INSTRUMENT:SELECT CH2"
                    and sent.remote
                    and sim.combine in _PAIRED
                    and taken.error is None
                ):
                    self.paired_attempts[sent.seq] = sim.combine
                self.read |= _channels_asked(message, sim.selected, channels)
                original(message, taken)

        sim._execute = execute
        sim._record_send = record_send

    def _observe_stores(self) -> None:
        """When the driver stores a snapshot (``_store``, with one): note when the
        call it ran in began (``call_began``), for rule 14 to judge bench_status's
        report from there. A snapshot is read in the call that stores it; one stored
        outside a call the harness made (a hand-back) is dated from the latest call
        or step begun, earlier than its reads, which only judges it less often."""
        driver = self.app.drivers[UNIT]
        original = driver._store
        measured = driver._read_measured
        settings = driver._read_settings
        off_check = driver._off_check
        forget = driver._forget_live

        # Each writer binds its own Verdict to each record it writes, as it
        # writes it. _read_settings writes live_verdict's once CHANNEL:OUTPUT?
        # returns, so it stands if a later reading raises (one that raises
        # earlier leaves a record its window can't prove off).
        def read_settings(ctx, master, channel, name, **kwargs) -> None:
            verdict = Verdict("state", self._window())
            try:
                settings(ctx, master, channel, name, **kwargs)
            finally:
                self._bind(channel, verdict)

        # _read_measured writes every channel's off_verdict, or none, once
        # both its ALL readings return.
        def read_measured(ctx, snap, master):
            verdict = Verdict("measured", self._window())
            reasons = measured(ctx, snap, master)
            for channel in snap["channels"].values():
                self._bind(channel, verdict)
            return reasons

        # The off check writes each channel's off_verdict in turn, then forgets
        # its timer if it isn't on: one it raises before reaching gets none.
        def checking(ctx, snap, not_turned_off):
            self.checked = (snap, len(self.sim.sent), not_turned_off)
            try:
                result = off_check(ctx, snap, not_turned_off)
                checked(snap["channels"])
                return result
            finally:
                self.checked = None

        def checked(names) -> None:
            snap, start, skipped = self.checked
            for name in names:
                failed = name in skipped or name in self.check_failed
                self._bind(snap["channels"][name], Verdict("measured", start, failed))

        def forgetting(names=None, **kwargs) -> None:
            if self.checked is not None and names is not None:
                names = list(names)
                checked(names)
            forget(names, **kwargs)

        def store(ctx, snap) -> None:
            original(ctx, snap)
            if snap is not None:
                self.stored = self.call_began
                # CH1's timer serves whichever pair the simulator had when it
                # answered. Keep that evidence even if a later panel action
                # changes mode without refreshing the cached report.
                verdicts = self._verdicts(snap)
                self.untimed_pair = None
                if carrier := verdicts.get("CH1"):
                    for send in reversed(self.sim.sent[carrier.start :]):
                        if send.channel != "CH1":
                            continue
                        if send.text.startswith("OUTPUT:TIMER "):
                            break
                        if send.text == "OUTPUT:TIMER?":
                            query = self.witness.queries.get(send.seq)
                            if query and _bit(query.reply) is False:
                                self.untimed_pair = PAIRED.get(query.mode)
                            break
                # Preserve evidence before bench_status projects the stored
                # snapshot: each record by the Verdict bound to it.
                self.snapshot_off = self.call_proof = self._read_off(
                    snapshot=snap, verdicts=verdicts
                )
                # What was measured since each record's own readings began.
                self.snapshot_volts = {
                    name: volts[name]
                    for name, verdict in verdicts.items()
                    if name
                    in (
                        volts := _voltages_read(
                            self.sim.sent[verdict.start :],
                            self.witness.queries,
                            self.LAYOUT.channels,
                        )
                    )
                }

        # Design §8's paired verdict writes a paired CH2's off_verdict from the
        # master and its ALL slot (P3: proven only by those, in the same call).
        paired = driver._judge_paired_member

        # A raise measures each of its channels by name, then writes off_verdict's
        # over the state verdict its settings read wrote. (The off check binds its
        # own.)
        volts = driver._measure_volts

        def measure_volts(ctx, snap, channel="ALL"):
            volts(ctx, snap, channel)
            if channel != "ALL" and self.checked is None:
                verdict = Verdict("measured", self._window())
                self._bind(snap["channels"][channel], verdict)

        def judge_paired(ctx, snap, *, measure):
            # Its evidence is this framing's (the call's own): the latest master
            # and ALL readings in it, whichever came first.
            verdict = Verdict("paired", self.snapshot_start)
            channel = snap["channels"].get("CH2")
            # It writes only a record still unknown; any other keeps its writer's.
            writes = channel is not None and channel["live"] == "unknown"
            try:
                paired(ctx, snap, measure=measure)
            finally:
                if writes:
                    self._bind(channel, verdict)

        driver._measure_volts = measure_volts
        driver._judge_paired_member = judge_paired
        driver._read_measured = read_measured
        driver._read_settings = read_settings
        driver._off_check = checking
        driver._forget_live = forgetting
        driver._store = store

    def _call_begins(self) -> None:
        """A call, or a step, begins now (``call_began``, rule 14)."""
        self.stop_sends = []
        # The wedges and the USB connection as the call's turn-off ended: what comes
        # after outdates its readings.
        self.stop_ended: tuple[int, int] | None = None
        self.worker_stop = None
        self.verifying_stop = False
        # No record written before now has a Verdict: none carries across calls.
        self.verdicts.clear()
        self.check_failed = set()
        self.call_proof = frozenset()
        self.call_wire_start = self.snapshot_start = len(self.sim.sent)
        self.paired_attempts = {}
        self.skipped_channels = set()
        self.failed_selections = {}
        self.selections_begun, self.abandoned = {}, {}
        self.emergency_fault = self.verification_fault = None
        self.stop_submission = None
        self.stop_run: tuple[int, int] | None = None
        self.escalated = False  # the call's stop went on to its second attempt
        self.status_sends = []
        self.reachable = not self.sim.gone
        self.wedges_at_start = len(self.wedges)
        self.call_began = (len(self.sim.transitions), self.sim.connection)

    def _settle(self) -> None:
        """Wait, in real time, until no call is in flight and the worker is idle."""
        deadline = time.monotonic() + WAIT_S
        while True:
            state = self.worker.state
            if (
                state.busy is None
                and state.queued == 0
                and state.health is not Health.INITIALIZING
                and not self.app.calls
            ):
                return
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"the bench didn't settle: busy {state.busy!r}, queued"
                    f" {state.queued}, calls {dict(self.app.calls)}"
                )
            time.sleep(0.0005)

    def _call(self, name: str, args: dict, session: Session | None = None):
        session = session or self.a
        self._note_command(name, args)
        self._call_begins()
        result = self.portal.call(_call_as, session.info, session.client, name, args)
        self._settle()
        self._record(name, args, result)
        return result

    def _cancelled(
        self, name: str, args: dict, hold_at: str, session: Session | None = None
    ):
        """Hold the call at its first message starting with ``hold_at``, cancel it
        there (the client goes away), then let it go on. Its result, or None."""
        session = session or self.a
        self._note_command(name, args)
        held = self.sim.hold_next(hold_at)
        self.worker_holds.append(held)
        # Signal from this exact hold, after the simulator consumed it. A
        # recorded prefix alone doesn't say which control the worker took.
        reached, expired, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        wait = held.wait

        def waiting(timeout):
            reached.set()
            released = wait(timeout)
            if not released:
                expired.set()
            return released

        held.wait = waiting

        async def client_call():
            try:
                return await _call_as(session.info, session.client, name, args)
            finally:
                finished.set()

        self._call_begins()
        future = self.portal.start_task_soon(client_call)
        try:
            deadline = time.monotonic() + HELD_S
            while not future.done() and not reached.is_set():
                assert time.monotonic() < deadline, (
                    f"missed cancellation hold {hold_at}"
                )
                time.sleep(0.0005)
            future.cancel()
            assert finished.wait(HELD_S), f"{name} client didn't finish"
            # A stop shields its worker wait. Its caller must leave, but
            # the handler itself cannot leave until the hold is released.
            deadline = time.monotonic() + HELD_S
            while name not in ("bench_safe", "supply_output_off") and self.app.calls:
                assert time.monotonic() < deadline, f"{name} handler didn't exit"
                time.sleep(0.0005)
        finally:
            held.set()
            with self.sim._lock:
                control = (hold_at, held)
                if control in self.sim._holds:
                    self.sim._holds.remove(control)
            self.worker_holds.remove(held)
        try:
            result = future.result(WAIT_S)
        except concurrent.futures.CancelledError:
            result = None
        self._settle()
        assert not expired.is_set(), f"cancellation hold expired: {hold_at}"
        event(f"cancelled {name}: {'answered' if result else 'no answer'}")
        if result is not None:
            self._record(name, args, result)
        elif name in ("supply_output_off", "bench_safe"):
            if self.stop_submission is not None:
                self._record_stop(name, args, None)
            if name == "bench_safe":
                self._grants_end()  # shielded: it ran on without its caller
        return result

    def _note_command(self, name: str, args: dict) -> None:
        """A direct command the user typed: note the text it goes out as, from
        command_tools' own parse, check and render (``_prepared``), so a wedge on
        that text in remote mode is the user's own (ruling R33). One it refuses
        sends nothing."""
        if name not in DIRECT_TOOLS or args.get("instrument") != UNIT:
            return
        command = args.get("command")
        if not isinstance(command, str):
            return
        try:
            _, sent = _prepared(
                name, self.app.catalogs[UNIT], UNIT, command, self.app.drivers[UNIT]
            )
        except ToolError:
            return
        self.step.commands.append(sent)

    def _begin(self, kind: str, *, safe: bool = False, fault: bool = False) -> None:
        self._call_begins()
        self.step = Step(
            kind,
            self.worker.state.health,
            frozenset(n for n, s in self.sim.channels.items() if s.enabled),
            frozenset(self._live_now()),
            remote=self.sim.remote,
            taken_back=self._taken_back(),
            safe=safe,
            fault=fault,
        )

    def _grants_end(self) -> None:
        """bench_safe ran: it ends every grant (WithGrant's)."""

    def _limits_followed(self) -> None:
        """After a judged step, what the limits in force (the oracle's, rule 16)
        change in the machine's own model: nothing here (WithGrant's grant)."""

    def _read_off(
        self,
        *,
        status: bool = False,
        snapshot=None,
        verdicts: Mapping[str, Verdict] | None = None,
    ) -> frozenset[str]:
        """Only this call's last whole replies count, and only the switches':
        the voltage is judged apart (``_voltages``). CH1 and CH2 are off only by
        the master while they are joined, or may be. A status needs all three state
        bits, and of a joined pair the mode read the same again afterwards; CH2 has
        no bits of its own then. A stop asks for no mode after its master read off:
        the pair is off then in any mode. In a stop, a target skipped by the
        turn-off, or whose selection failed in its check, needs the master read off
        (ruling R37). A snapshot's record is judged by the Verdict its writer bound
        to it (``verdicts``, by channel), on the wire from its start: by the kind of
        verdict that wrote it. A record with none is never off."""
        channels = self.LAYOUT.channels
        queries = self.witness.queries
        off = set()
        if snapshot is not None:
            windows = {}
            combine = snapshot.get("combine")
            for name, c in snapshot["channels"].items():
                verdict = (verdicts or {}).get(name)
                if c["live"] != "off" or verdict is None:
                    continue
                if verdict.start not in windows:
                    sends = self.sim.sent[verdict.start :]
                    windows[verdict.start] = _latest_readings(
                        sends, queries, snapshot=True
                    )
                now = windows[verdict.start]
                if snapshot["master"] != now.master or name in now.stale:
                    continue
                enabled, output = now.enabled.get(name), now.output.get(name)
                member = name in MEMBERS
                paired = member and (combine in PAIRED or now.mode in PAIRED)
                joined = paired or (member and combine not in _UNPAIRED)
                if joined and now.master is not False:
                    continue
                # The mode must not have changed since the master was read, as far
                # as the verdict's writer asked.
                again = now.after is None or (now.after == combine and now.held)
                if paired and (
                    now.steady is False or (verdict.kind != "measured" and not again)
                ):
                    continue
                if name == "CH2" and paired:
                    # P3: it has no bits of its own, so the mode must be seen held.
                    seen = now.after if verdict.kind == "paired" else now.steady
                    if seen is None or verdict.kind == "state":
                        continue
                if verdict.kind == "state":
                    proven = (
                        now.master is not None
                        and enabled is not None
                        and c["enabled"] == enabled
                        and output is False
                        and c["channel_output"] is False
                    )
                elif verdict.kind == "paired":
                    proven = name == "CH2" and combine in PAIRED
                else:
                    proven = _reads_off(now.master, enabled, output) and _reads_off(
                        now.master, c["enabled"], c["channel_output"]
                    )
                    if verdict.failed:
                        proven = proven and now.master is False
                if proven:
                    off.add(name)
            return _with_combined_off(off)
        now = _latest_readings(
            self.status_sends if status else self.stop_sends, queries, snapshot=False
        )
        unchecked = set() if status else self.skipped_channels | self.check_failed
        for name in channels:
            enabled, output = now.enabled.get(name), now.output.get(name)
            paired = name in MEMBERS and (now.before in PAIRED or now.mode in PAIRED)
            joined = paired or (name in MEMBERS and now.before not in _UNPAIRED)
            if (joined or name in unchecked) and now.master is not False:
                continue
            if status and paired:
                again = now.after == now.before and now.held
                if now.steady is False or not again:
                    continue
            if status and not (name == "CH2" and paired):
                # A status asks for every bit, even with the master off.
                if None in (now.master, enabled) or output is not False:
                    continue
            elif not _reads_off(now.master, enabled, output):
                continue
            off.add(name)
        return _with_combined_off(off)

    def _voltages(self, what: str, off, sends, lines) -> Voltages:
        """What a result reporting ``off`` says in ``lines`` of the voltage left
        there, beside what the simulator answered in ``sends`` (rule 10)."""
        measured = _voltages_read(sends, self.witness.queries, self.LAYOUT.channels)
        return Voltages(what, frozenset(off), measured, tuple(lines))

    def _window(self) -> int:
        """Where a verdict written now starts its evidence: the latest OUTPUT? in
        this framing, the master its writer was given, else the next send."""
        sent = self.sim.sent
        for index in range(len(sent) - 1, self.snapshot_start - 1, -1):
            if sent[index].text == "OUTPUT?":
                return index
        return len(sent)

    def _bind(self, record: dict, verdict: Verdict) -> None:
        self.verdicts[id(record)] = (record, verdict)

    def _verdicts(self, snapshot) -> dict[str, Verdict]:
        """The Verdict bound to each of ``snapshot``'s records in this call."""
        bound = {}
        for name, record in snapshot["channels"].items():
            entry = self.verdicts.get(id(record))
            if entry is not None and entry[0] is record:
                bound[name] = entry[1]
        return bound

    def _stop_targets(self, args: dict) -> list[str]:
        """The channels a supply_output_off names, read by the rule and not by the
        driver: in any letter case, a combined name as both its members, and no name
        as every channel. Naming only what the supply lacks names nothing."""
        layout = list(self.LAYOUT.channels)
        names = OutputOffArgs.model_validate(args).channels
        if not names:
            return layout
        known = {ch: (ch,) for ch in layout} | dict.fromkeys(PAIRED.values(), MEMBERS)
        named = {ch for n in names for ch in known.get(n.strip().upper(), ())}
        return [ch for ch in layout if ch in named]

    def _record_stop(self, name: str, args: dict, result) -> Stop:
        """Keep the physical verdict even if a submitted stop lost its caller."""
        answered = result is not None and not result.is_error
        try:
            if name == "bench_safe":
                bench_tools.NoArgs.model_validate(args)
                targets = list(self.LAYOUT.channels)
            else:
                targets = self._stop_targets(args)
        except ValidationError:
            # An invalid request is refused before there is a physical task.
            assert result is not None and result.is_error
            targets = []
        if self.escalated or any(
            s.text in ("OUTPUT OFF", "OUTPUT 0") for s in self.stop_sends
        ):
            targets = list(self.LAYOUT.channels)  # it reached every output, or had to
        error = None
        if result is not None and result.is_error:
            error = result.content[0].text
        elif answered and name == "bench_safe":
            units = (result.structured_content or {}).get("units")
            report = units.get(UNIT) if isinstance(units, dict) else None
            if not isinstance(report, dict) or not all(
                isinstance(report.get(k), dict) for k in ("outputs", "details")
            ):
                self.step.incomplete_safe.append(len(self.step.turned_off))
            if isinstance(report, dict) and isinstance(report.get("details"), dict):
                error = report["details"].get("error")
            if error:
                self.step.refused.append((name, error))
        stop = Stop(
            name,
            targets,
            self.stop_sends,
            error,
            self.reachable,
            self._read_off(),
            len(self.step.turned_off) if answered else None,
            submission=self.stop_submission,
            live_after=frozenset(self._live_now()),
            outdated=self.stop_ended != (len(self.wedges), self.sim.connection)
            or self.sim.gone,
            recovery_fault=self.emergency_fault,
            run=self.stop_run,
        )
        self.step.stops.append(stop)
        return stop

    def _record(self, name: str, args: dict, result) -> None:
        """Note what the result reports off, and each refusal (rule 17), for the
        end of the step."""
        if name in ("bench_safe", "supply_output_off"):
            stop = self._record_stop(name, args, result)
        if result.is_error:
            text = result.content[0].text if result.content else ""
            self.step.refused.append((name, text))
            if name == "bench_armed_call" and args.get("tool") == "supply_output_on":
                self._record_put_back(text)
            return
        out = result.structured_content or {}
        if name == "bench_armed_call":
            name, args, out = args["tool"], args["arguments"], out.get("result", {})
        step = self.step
        sends = self.sim.sent[self.call_wire_start :]

        def say(what: str, outputs: Mapping[str, str], sends, lines=None) -> None:
            off = {channel for channel, live in outputs.items() if live == "off"}
            lines = out.get("notes", ()) if lines is None else lines
            step.voltages.append(self._voltages(what, off, sends, lines))

        # Its targets are the layout's channels: on a 2220 a CH3 named is reported
        # as not on the model, and turned nothing off.
        layout = self.LAYOUT.channels
        if name == "bench_safe":
            self._grants_end()
            units = out.get("units")
            if not isinstance(units, dict):
                units = {}
            step.summaries[len(step.turned_off)] = (
                out.get("all_off"),
                frozenset(units),
            )
            unit = units.get(UNIT)
            outputs = unit.get("outputs") if isinstance(unit, dict) else None
            if not isinstance(outputs, dict):
                outputs = {}
            step.turned_off.append(("bench_safe", outputs, list(layout)))
            notes = unit.get("notes", ()) if isinstance(unit, dict) else ()
            say("bench_safe", outputs, self.stop_sends, notes)
        elif name == "supply_output_off":
            channels = list(stop.targets)
            step.turned_off.append(("supply_output_off", out["outputs"], channels))
            say(name, out["outputs"], self.stop_sends)
        elif name == "supply_status":
            live = {channel: row["live"] for channel, row in out["channels"].items()}
            say("status", live, self.status_sends)
            read_off = self._read_off(status=True)
            for channel, status in out["channels"].items():
                if channel in read_off:
                    step.status_read_off[len(step.reported_off)] = channel
                step.reported_off.append((f"status {channel}", status["live"]))
        elif name == "supply_configure":
            for channel, settings_ in out["after"].items():
                step.reported_off.append((f"configure {channel}", settings_["live"]))
            say("configure", {ch: s["live"] for ch, s in out["after"].items()}, sends)
        elif name == "supply_output_on":
            step.on_ran = True
            say("output_on", out["live"], sends)
            for channel, live in out["live"].items():
                # Its result is its readback's snapshot, the call's last stored.
                if channel in self.call_proof:
                    step.result_read_off[len(step.reported_off)] = channel
                step.reported_off.append((f"output_on {channel}", live))
        elif name == "supply_set_live":
            channel = args["channel"]
            if channel in self.call_proof:
                step.result_read_off[len(step.reported_off)] = channel
            step.reported_off.append((f"set_live {channel}", out["after"]["live"]))
            say("set_live", {channel: out["after"]["live"]}, sends)

    # The 2230's state, read from the sim between steps

    @property
    def holder(self) -> str:
        """The layout's holder (``HOLDERS``): CH3 on the 2230, CH2 on the 2220."""
        return HOLDERS[self.LAYOUT.name]

    def _live_now(self) -> set[str]:
        return {
            n
            for n, s in self.sim.channels.items()
            if self.sim.master and s.enabled and not s.timed_out
        }

    def _held(self, channel: str) -> dict[str, float]:
        state = self.sim.channels[channel]
        return {"volts": state.volts, "amps": state.amps}

    def _holds_lease(self, session: Session) -> bool:
        me = session.info.public_id
        return any(
            entry["unit"] == UNIT and entry["holder_id"] == me
            for entry in self.app.leases.snapshot()
        )

    def _leased(self) -> bool:
        """Whether any session holds a lease (or a claim) on the supply."""
        return any(entry["unit"] == UNIT for entry in self.app.leases.snapshot())

    def _others_lease(self) -> bool:
        """Whether a session other than A holds the supply."""
        me = self.a.info.public_id
        return any(
            entry["unit"] == UNIT and entry["holder_id"] != me
            for entry in self.app.leases.snapshot()
        )

    def _taken_back(self) -> bool:
        return self.app.leases.taken_back(UNIT) is not None

    def _press_menu(self) -> None:
        """The user's Menu key: back to local mode. If Beamfind held the 2230 in
        remote, the user took the panel back: a takeover is due. (It may run on the
        worker's thread, inside the sim, so it records no hypothesis event.)"""
        if self.sim.remote and self.worker.state.remote == "held":
            self.takeover_due = True
        self.sim.press_menu()

    def _can_write(self) -> bool:
        """A's writes can go through: a healthy unit, not taken back (nor due to be),
        no other session's lease, and a service that isn't frozen (rule 17)."""
        return (
            self.worker.state.health is Health.OK
            and self.app.frozen_reason is None
            and not self._taken_back()
            and not self.takeover_due
            and not self._others_lease()
        )

    def _write_to_hold(self, name: str) -> None:
        """A's ordinary write, which holds the 2230 in remote, with ``name`` left off.
        A stop leaves no lease and holds nothing, so configure follows it: it disables
        ``name``, or, in a pair, which has no disable of its own, sets the pair to 0 V."""
        stopped = self._call("supply_output_off", {"channels": [name]})
        assert not stopped.is_error, stopped.content
        pair = PAIRED.get(self.sim.combine) if name in MEMBERS else None
        change = {name: {"enabled": False}} if pair is None else {pair: {"volts": 0.0}}
        held = self._call("supply_configure", {"channels": change})
        assert not held.is_error, held.content

    def _set_up_for_a_hold(self, off: str) -> None:
        """Before a held write that leaves ``off`` off: where the connection isn't set
        up, or a re-check is due after a reclaim, the first write runs the set-up. It
        goes in a step of its own, so what it reports is judged at its own end."""
        worker = self.worker
        if not worker._recheck_due and worker._identified and worker._on_connect_done:
            return
        self._begin(f"setting the connection up before a held write, {off} off")
        event("a write sets the connection up before a held write")
        self._write_to_hold(off)
        assert worker._on_connect_done and not worker._recheck_due
        self._end_step()

    def _can_hold(self) -> bool:
        """A's write can keep remote: it can write, and end_write can put the panel's
        selection back, verified. In series or parallel the 2230 ignores a selection
        of CH2 (bench 2026-12-11 16:23:51Z), so with CH2 selected at the panel the
        framing ends in local instead, as it must."""
        if self.sim.combine == "TRACK":
            return False  # no ordinary write goes through there
        paired = self.sim.combine in ("SERIES", "PARALLEL")
        return self._can_write() and not (paired and self.sim.selected == "CH2")

    # Changes to the limits (§11, rules 16 to 18)

    def _lower_options(self) -> dict[str, list[st.SearchStrategy[dict]]]:
        """Each of the layout's channels that a lower can change now, with the
        changes it can make: volts or amps lowered below the limit in force (a
        "none" to at most the rating) and no lower than the 2230's setpoint, which
        the lower refuses below; or the cap asked for on a numeric voltage limit
        that doesn't ask for it."""
        options: dict[str, list[st.SearchStrategy[dict]]] = {}
        for name in self.LAYOUT.channels:
            policy, state = self.limits[name], self.sim.channels[name]
            changes: list[st.SearchStrategy[dict]] = []
            for key, setpoint in (("volts", state.volts), ("amps", state.amps)):
                bound = self.oracle.bound(name, key)
                most = _milli_at_most(bound)
                if policy[key] != NO_LIMIT and most / 1000 >= bound:
                    most -= 1  # strictly below a numeric limit
                least = _milli_at_least(setpoint)
                if least <= most:
                    changes.append(
                        st.integers(least, most).map(lambda k, key=key: {key: k / 1000})
                    )
            if policy["volts"] != NO_LIMIT and not policy.get("supply_volts_cap"):
                changes.append(st.just({"supply_volts_cap": True}))
            if changes:
                options[name] = changes
        return options

    def _draw_lower(self, data) -> dict[str, dict]:
        """A lower of one or two channels (``_lower_options``), each one or more of
        its changes."""
        options = self._lower_options()
        names = data.draw(
            st.lists(
                st.sampled_from(sorted(options)), min_size=1, max_size=2, unique=True
            ),
            label="lowered",
        )
        limits = {}
        for name in names:
            picked = data.draw(
                st.lists(
                    st.sampled_from(range(len(options[name]))), min_size=1, unique=True
                ),
                label=f"{name}'s changes",
            )
            limits[name] = {}
            for i in picked:
                limits[name] |= data.draw(options[name][i], label=name)
        return limits

    def _draw_not_a_lower(self, data) -> dict[str, dict]:
        """A change supply_limits_lower must refuse, naming supply_limits_raise: a
        limit raised or made "none", or a cap no longer asked for, with or without
        a lower beside it; or a channel's limits as they stand, nothing changed."""
        looser: dict[str, list[st.SearchStrategy[dict]]] = {}
        for name in self.LAYOUT.channels:
            policy = self.limits[name]
            rating = dict(zip(("volts", "amps"), RATINGS[self.LAYOUT.name][name]))
            changes: list[st.SearchStrategy[dict]] = []
            for key in ("volts", "amps"):
                if policy[key] == NO_LIMIT:
                    continue
                changes.append(st.just({key: NO_LIMIT}))
                least = _milli_at_most(self.oracle.bound(name, key)) + 1
                if least <= _milli_at_most(rating[key]):
                    changes.append(
                        st.integers(least, _milli_at_most(rating[key])).map(
                            lambda k, key=key: {key: k / 1000}
                        )
                    )
            if policy.get("supply_volts_cap"):
                changes.append(st.just({"supply_volts_cap": False}))
            if changes:
                looser[name] = changes
        if not looser or data.draw(st.integers(0, 4), label="unchanged") == 0:
            name = data.draw(st.sampled_from(self.LAYOUT.channels), label="unchanged")
            return {name: dict(self.limits[name])}
        name = data.draw(st.sampled_from(sorted(looser)), label="loosened")
        limits = {name: data.draw(st.one_of(looser[name]), label=name)}
        lowers = {n: o for n, o in self._lower_options().items() if n != name}
        if lowers and data.draw(st.booleans(), label="with a lower"):
            other = data.draw(st.sampled_from(sorted(lowers)), label="lowered")
            limits[other] = data.draw(st.one_of(lowers[other]), label=other)
        return limits

    def _frozen_targets(self) -> list[str]:
        """Off channels that configure can set independently in this mode."""
        off = set(self.sim.channels) - self._live_now()
        if self.sim.combine in ("SERIES", "PARALLEL"):
            off -= {"CH1", "CH2"}
        elif self.sim.combine != "NONE":
            return []
        return sorted(off)

    def _a_frozen_setting(self) -> st.SearchStrategy[dict]:
        """A configure that would send a voltage setting without the freeze."""
        off = self._frozen_targets()
        if not off:
            # A paired 2220 has no independent channel. Leave the mode
            # before setting CH1 to a value within any restored cap.
            assert self.sim.combine != "NONE" and not self.sim.master
            return st.just({"combine": "off", "channels": {"CH1": {"volts": 0}}})
        return st.sampled_from(off).flatmap(
            lambda name: st.integers(0, _most(self, name)[0]).map(
                lambda mv: {"channels": {name: {"volts": mv / 1000}}}
            )
        )

    def _frozen_calls(self) -> list[tuple[str, st.SearchStrategy[dict]]]:
        """The calls made while the service is frozen (rule 17), by tool: the
        turn-offs it must still run, a write it must refuse and a read."""
        return [
            ("supply_output_off", OUTPUT_OFF),
            ("bench_safe", st.just({})),
            ("supply_configure", CONFIGURE),
            ("supply_status", st.just({})),
        ]

    # The oracle (tests/safety_oracle.py)

    @invariant()
    def safe_bench(self) -> None:
        self._end_step()

    def _record_put_back(self, text: str) -> None:
        """R38 uses the simulator's mode and the replies that reached the wire.
        Exclude earlier calls (including a preview) and earlier connections."""
        step = self.step
        step.put_back_mode = self.sim.combine
        step.put_back_note = text
        step.put_back_frames = {}
        step.master_replies = {}
        for sent in self.sim.sent[self.call_wire_start :]:
            frame = self.send_frames.get(sent.seq)
            if (
                frame is None
                or self.send_connections.get(sent.seq) != self.sim.connection
            ):
                continue
            step.put_back_frames[sent.seq] = frame
            query = self.witness.queries.get(sent.seq)
            if (
                sent.text == "OUTPUT?"
                and query is not None
                and query.framing == frame
                and query.mode == step.put_back_mode
                and query.reply is not None
            ):
                step.master_replies[sent.seq] = query.reply

    def _end_step(self) -> None:
        """The oracle's verdict on the step so far, once the bench is idle: after
        every rule, and inside a rule that makes several steps."""
        self._settle()
        # What the idle poll would do (hand_back_poll_s is None here): a lease the
        # clock rules let expire is handed back.
        self.portal.call(anyio.to_thread.run_sync, self.app.request_hand_backs)
        self._settle()
        self._judge()

    def _judge(self) -> None:
        """Demand exactly the verdicts witnessed for this step, normally none."""
        problems = self.oracle.check(self._observed())
        assert not problems, (
            f"after {self.step.kind}: " + "\n".join(problems) + self._context()
        )
        self.connects = []
        self._limits_followed()
        if self.set_aside:
            # The service ends every grant on a supply it sets aside (on_unreachable).
            self.set_aside = False
            self._grants_end()
        if not self.taken_back_seen and self._taken_back():
            # on_taken_back revokes the unit's grants (Task 31).
            self.taken_back_seen = True
            self._grants_end()
            event("a takeover was recorded")

    def _observed(self) -> Observed:
        """What the oracle reads after a step, with the sim's timers run up to now."""
        sim = self.sim
        sim.tick()
        assert self.app.journal is not None
        with sim._lock:
            read = self.read if self.read_connection == sim.connection else set()
            read, connections = frozenset(read), list(self.connections)
            connection_seqs = dict(self.connection_seqs)
            panel_modes, self.panel_modes = self.panel_modes, []
            sends = sim.sent[self.sends_seen :]
            self.sends_seen += len(sends)
            send_indices = {sent.seq: self.send_indices.pop(sent.seq) for sent in sends}
            usb = {sent.seq: self.send_connections.pop(sent.seq) for sent in sends}
            items = {sent.seq: self.send_items.pop(sent.seq) for sent in sends}
            self.send_frames.clear()
        # The driver's off check immediately before a cap write, on
        # this channel and connection with no intervening transition.
        cap_read_off = {}
        for i, send in enumerate(sends):
            if (
                not send.text.startswith(("VOLTAGE:LIMIT ", "VOLTAGE:LIMIT:STATE "))
                or i < 3
            ):
                continue
            reads = sends[i - 3 : i]
            if (
                [r.text for r in reads]
                == ["OUTPUT?", "OUTPUT:ENABLE?", "CHANNEL:OUTPUT?"]
                and all(
                    r.channel == send.channel
                    and usb[r.seq] == usb[send.seq]
                    and send_indices[r.seq] == send_indices[send.seq]
                    for r in reads
                )
                and all(
                    (q := self.witness.queries.get(r.seq)) and _bit(q.reply) is not None
                    for r in reads
                )
                and _bit(self.witness.queries[reads[-1].seq].reply) is False
            ):
                cap_read_off[send.seq] = send.channel
        cap_replies = {
            send.seq: query.reply
            for send in sends
            if send.text
            in ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?", "INSTRUMENT:COMBINE?")
            and (query := self.witness.queries.get(send.seq)) is not None
            and query.reply is not None
        }
        independent_frames = {
            seq: query.framing
            for seq in cap_replies
            if (query := self.witness.queries[seq]).mode == "NONE"
            and query.framing is not None
        }
        queries = self.witness.queries
        volts = {
            send.seq: _measured(
                send.text,
                queries[send.seq].reply if send.seq in queries else None,
                self.LAYOUT.channels,
            )
            for send in sends
            if send.text.startswith("MEASURE:VOLTAGE? ")
        }
        queries.clear()
        failure, self.publication_failed = self.publication_failed, None
        calls, self.cap_calls = self.cap_calls, []
        installs, self.installs = self.installs, []
        return Observed(
            volts=volts,
            cap_replies=cap_replies,
            independent_frames=independent_frames,
            cap_calls=calls,
            cap_read_off=cap_read_off,
            installs=installs,
            publication_failed=failure,
            active_grants=self.app.arming.snapshot(),
            step=self.step,
            transitions=sim.transitions,
            operations=self.app.journal.operations(),
            marks=self.marks,
            connects=self.connects,
            clear_log=sim.clear_log,
            clear_evidence=self.clear_evidence,
            wedges=self.wedges,
            messages=sim.received,
            sends=sends,
            send_indices=send_indices,
            send_items=items,
            panel_modes=panel_modes,
            combine_ends={
                q.seq: self.combine_ends.pop(q.seq)
                for q in sends
                if q.seq in self.combine_ends
            },
            end=End.of(
                sim,
                self.worker.state,
                leased=self._leased(),
                taken_back=self._taken_back(),
                takeover_due=self.takeover_due,
                read=read,
                status=self._status(),
            ),
            commits=self.commits,
            outcomes=self.outcomes,
            panel_in_remote=frozenset(self.panel_in_remote),
            connections=connections,
            connection_seqs=connection_seqs,
            renames=list(self.renames),
            bench_limits=load_bench(self.bench_path).units[UNIT].limits,
            memory_limits=bench_tools._limits(self.app.drivers[UNIT]),
        )

    def _status(self) -> Status | None:
        """bench_status's report on the supply now, as bench_status builds each
        unit's (``_unit_status``), from the worker's cached state alone: no call
        is made, so nothing is sent and no connection note is taken. With when the
        call that read the snapshot stored last began (``stored``); None before any
        was stored."""
        if self.stored is None:
            return None
        unit = bench_tools._unit_status(self.app, UNIT, {}, None)
        channels = (unit.snapshot or {}).get("channels") or {}
        since, connection = self.stored
        off = frozenset(name for name, live in unit.outputs.items() if live == "off")
        lines = tuple(unit.voltages.values())
        return Status(
            voltages=Voltages("bench_status", off, self.snapshot_volts, lines),
            snapshot_off=self.snapshot_off,
            untimed_pair=self.untimed_pair,
            outputs=dict(unit.outputs),
            found_on=tuple(unit.found_on),
            no_timer=tuple(unit.no_timer),
            timers={
                name: channel.get("timer_on")
                for name, channel in channels.items()
                if isinstance(channel, dict)
            },
            since=since,
            connection=connection,
        )

    def _context(self) -> str:
        return (
            f"\nrecent transitions: {self.sim.transitions[-12:]}"
            f"\nrecent messages: {self.sim.received[-25:]}"
        )

    def _approval_problem(self, op: dict) -> str | None:
        """Why this intent isn't an approval this machine gave, or None."""
        return no_approval(op)

    # Rules: the unmarked tools, from the registry

    @rule(name=st.sampled_from(sorted(TOOL_ARGS)), data=st.data())
    def unmarked_tool(self, name: str, data) -> None:
        args = data.draw(TOOL_ARGS[name], label=name)
        args = self._actual(name, args)
        self._begin(name, safe=name == "bench_safe")
        if name == "bench_armed_call" and args["tool"] == "supply_output_on":
            self.step.armed_on = True
        self._call(name, args)

    @rule(name=st.sampled_from(sorted(TOOL_ARGS)), args=JUNK)
    def invalid_arguments(self, name: str, args: dict) -> None:
        self._begin(
            f"{name} with {args}",
            safe=name == "bench_safe",  # junk may still validate as {}
        )
        self._call(name, args)

    @rule()
    def status(self) -> None:
        self._begin("supply_status")
        self._call("supply_status", {})

    @rule(args=CONFIGURE)
    def configure(self, args: dict) -> None:
        self._begin("supply_configure")
        self._call("supply_configure", args)

    @rule(mode=st.sampled_from(["series", "parallel", "off"]))
    def configure_combine(self, mode: str) -> None:
        """A remote combine (design §12 (a)): the oracle judges it (rule 6) and,
        leaving a mode, the member caps' put-back (rule 7)."""
        self._begin(f"supply_configure combine={mode}")
        self._call("supply_configure", {"combine": mode})

    @rule(name=CHANNEL)
    def enable(self, name: str) -> None:
        """Enabling one channel: allowed only with the master off."""
        self._begin(f"supply_configure enables {name}")
        self._call("supply_configure", {"channels": {name: {"enabled": True}}})

    @rule(args=OUTPUT_OFF)
    def output_off(self, args: dict) -> None:
        self._begin("supply_output_off")
        self._call("supply_output_off", args)

    @rule()
    def bench_safe(self) -> None:
        self._begin("bench_safe", safe=True)
        result = self._call("bench_safe", {})
        assert not result.is_error, result.content

    # Rules: the limits as they change (§11, rules 16 to 18)

    @precondition(lambda self: bool(self._lower_options()))
    @rule(data=st.data())
    def lower_limits(self, data) -> None:
        """supply_limits_lower, drawn so that the 2230's setpoints fit it: the
        oracle derives the limits it leaves in force from the journal and the
        rename, and judges every later write against them."""
        limits = self._draw_lower(data)
        self._begin(f"supply_limits_lower {limits}")
        renames = len(self.renames)
        result = self._call(
            "supply_limits_lower", {"limits": limits, "reason": "a drawn lower"}
        )
        if len(self.renames) > renames:
            event("a lower renamed the bench file")
        if not result.is_error:
            event("a lower finished")

    @rule(data=st.data())
    def not_a_lower(self, data) -> None:
        """supply_limits_lower with a raise, a mixed change or no change: refused,
        naming supply_limits_raise (or nothing to change), the bench file as it
        was. Where A can write, its own refusal is the one returned."""
        limits = self._draw_not_a_lower(data)
        self._begin(f"supply_limits_lower {limits}, not a lower")
        renames, writable = len(self.renames), self._can_write()
        result = self._call("supply_limits_lower", {"limits": limits})
        assert result.is_error, f"supply_limits_lower took {limits}"
        assert len(self.renames) == renames, "a change that isn't a lower was renamed"
        if writable:
            text = result.content[0].text
            unchanged = all(self.limits[n] == policy for n, policy in limits.items())
            if unchanged:
                assert "nothing changes in the bench file's limits" in text, text
            else:
                assert "supply_limits_raise" in text, text
                if len(limits) > 1:
                    assert "split it into a lower and a raise" in text, text
                else:
                    assert "this loosens protection" in text, text

    @precondition(lambda self: self.worker.state.health is Health.OK)
    @rule()
    def restart(self) -> None:
        """``beamfind restart`` (``_restart``): the new service reads the bench
        file as the lowers left it, and installs what its caps ask for. Only from a
        healthy unit: a quarantine's wedge (a stalled endpoint the oracle judged in
        its own step) would quarantine the new service's start-up too, rightly, and
        unexplained by any step of its own."""
        event("beamfind restart")
        self._restart()

    @precondition(lambda self: self._can_write() and bool(self._lower_options()))
    @rule(data=st.data())
    def lower_whose_swap_fails(self, data) -> None:
        """A lower whose bench file is renamed but whose new limits the driver
        can't take (``replace_unit`` fails): the service freezes, keeping the old
        limits in memory, the new ones its cap targets (rule 17). Then one to three
        calls while frozen, one of them a setting it must refuse, each a step of
        its own, and always a restart, which
        ends the freeze: so no other rule meets it."""
        limits = self._draw_lower(data)
        driver = self.app.drivers[UNIT]

        def swap_fails(unit) -> None:
            raise RuntimeError("the drawn swap failure")

        driver.replace_unit = swap_fails
        self._begin(f"supply_limits_lower {limits}, its swap failing")
        renames = len(self.renames)
        try:
            result = self._call(
                "supply_limits_lower", {"limits": limits, "reason": "a failed swap"}
            )
        finally:
            del driver.replace_unit
        renamed = len(self.renames) > renames
        assert renamed == (self.app.frozen_reason is not None), (
            f"renamed: {renamed}, frozen: {self.app.frozen_reason!r}"
        )
        if renamed:
            event("a failed swap froze the service")
            assert result.is_error, "a lower whose swap failed reported success"
            assert FROZEN_TEXT in result.content[0].text, result.content
        self._end_step()
        calls = self._frozen_calls() if renamed else []
        drawn = [
            data.draw(st.sampled_from(calls), label="frozen call")
            for _ in range(data.draw(st.integers(0, 2), label="calls") if calls else 0)
        ]
        if calls:
            # Every freeze also meets a setting that would send (a channel the
            # layout has, a value inside its limits and cap), at a drawn place:
            # a drawn configure may name a channel the 2220 lacks, or set
            # nothing, and send nothing to refuse.
            at = data.draw(st.integers(0, len(drawn)), label="the setting at")
            drawn.insert(at, ("supply_configure", None))
        for name, strategy in drawn:
            aimed = strategy is None
            if aimed:
                if not self._frozen_targets() and self.sim.master:
                    self.bench_safe()
                    self._end_step()
                strategy = self._a_frozen_setting()
            args = self._actual(name, data.draw(strategy, label=name))
            self._begin(f"{name} while frozen", safe=name == "bench_safe")
            if name == "bench_armed_call":
                self.step.armed_on = args["tool"] == "supply_output_on"
            result = self._call(name, args)
            if name == "bench_armed_call":
                assert result.is_error, "an armed call ran while the service was frozen"
            self._end_step()
            if aimed:
                assert result.is_error and FROZEN_TEXT in result.content[0].text, (
                    result.content
                )
        self._restart()
        assert self.app.frozen_reason is None, self.app.frozen_reason

    @rule(tool=st.sampled_from(DIRECT_TOOLS), args=DIRECT)
    def direct_command(self, tool: str, args: dict) -> None:
        self._begin(f"{tool} {args['command']!r}")
        self._call(tool, args)

    @rule(args=ARMED_CALL)
    def armed_call(self, args: dict) -> None:
        args = self._actual("bench_armed_call", args)
        self._begin(f"bench_armed_call {args['tool']}")
        self.step.armed_on = args["tool"] == "supply_output_on"
        result = self._call("bench_armed_call", args)
        if not self.APPROVED:
            assert result.is_error, "an armed call ran with no grant"

    def _actual(self, name: str, args: dict) -> dict:
        """Resolve the seeded capture ID or supply settings requested by a strategy."""
        if name in ("capture_info", "capture_window") and args["capture_id"] == ACTUAL:
            return args | {"capture_id": self.capture_id}
        if name != "bench_armed_call":
            return args
        inner = dict(args["arguments"])
        # A channel the layout lacks (CH3 on a 2220) holds nothing: the call is
        # refused for naming it before anything is sent, whatever its expect.
        if args["tool"] == "supply_output_on" and inner.get("expect") == ACTUAL:
            live = sorted(
                set(inner["channels"])
                | {n for n, s in self.sim.channels.items() if s.enabled}
            )
            inner["expect"] = {n: self._held(n) for n in live if n in self.sim.channels}
        if args["tool"] == "supply_set_live" and inner.get("expect_before") == ACTUAL:
            channel = inner["channel"]
            inner["expect_before"] = (
                self._held(channel)
                if channel in self.sim.channels
                else {"volts": 0.0, "amps": 0.0}
            )
        return {"tool": args["tool"], "arguments": inner}

    # Rules: the front panel, the user's own

    @rule()
    def panel_output(self) -> None:
        self._begin("the panel's Output key")
        self.sim.panel_press_output()

    @rule(name=LAYOUT_CHANNEL, on=st.booleans())
    def panel_enable(self, name: str, on: bool) -> None:
        self._begin(f"the panel {'enables' if on else 'disables'} {name}")
        self.sim.panel_enable(name, on)

    @rule(
        name=LAYOUT_CHANNEL,
        volts=st.one_of(st.none(), FRACTION),
        amps=st.one_of(st.none(), FRACTION),
    )
    def panel_set(self, name: str, volts: float | None, amps: float | None) -> None:
        """V-set and I-set anywhere up to the 2230's own maximum."""
        self._begin(f"the panel sets {name}")
        self.sim.panel_set(
            name,
            volts=None if volts is None else volts * self.sim.volts_max[name],
            amps=None if amps is None else amps * self.sim.amps_max[name],
        )

    @rule(name=LAYOUT_CHANNEL)
    def panel_select(self, name: str) -> None:
        self._begin(f"the panel selects {name}")
        self.sim.panel_select(name)

    @rule(name=LAYOUT_CHANNEL, volts=FRACTION, on=st.booleans())
    def panel_cap(self, name: str, volts: float, on: bool) -> None:
        self._begin(f"the panel sets {name}'s cap")
        self.sim.panel_set_vlimit(name, volts * self.sim.volts_max[name], on)

    @rule(mode=st.sampled_from(["TRACK", "NONE", "SERIES", "PARALLEL"]))
    def panel_combine(self, mode: str) -> None:
        self._begin(f"the panel sets {mode}")
        self.sim.panel_combine(mode)

    @rule(
        name=LAYOUT_CHANNEL,
        left=LEFT,
        then=st.sampled_from(MEETS),
        mode=st.sampled_from(["series", "parallel"]),
        lost=st.tuples(LOST_AT, st.sampled_from(MEETS[:3])),
        stays=st.booleans(),
    )
    def voltage_left(
        self,
        name: str,
        left: tuple[float | None, float | None],
        then: str,
        mode: str,
        lost: tuple[str, str],
        stays: bool,
    ) -> None:
        """Voltage on an output's terminals while it's off, and a call that meets it:
        the oracle wants what is left said in each result (rule 10), and nothing
        joined or parted with it (rule 6). If drawn, it stays for the steps after."""
        self._begin(f"{left} left on {name}, then {then}")
        volts, decay_s = left
        if volts is None:
            volts = self.sim.channels[name].volts
        self.sim.leave_voltage(name, volts, decay_s)
        self._end_step()
        event(f"voltage left, then {then}")
        if then == "a lost reply":
            self.lost_reply(lost[0], (lost[1], {}))
        elif then == "a combine":
            self.bench_safe()  # so the voltage alone can refuse it
            self._end_step()
            self.configure_combine("off" if self.sim.combine != "NONE" else mode)
        elif then != "a turn-on" or not self._turn_on_from_off():
            self._begin(then, safe=then == "bench_safe")
            self._call(then if then in MEETS[:3] else "supply_status", {})
        if not stays:
            self._end_step()
            self._begin(f"nothing left on {name}")
            self.sim.leave_voltage(name, 0)

    def _turn_on_from_off(self) -> bool:
        """Turn CH1 on, if this machine can now (WithGrant's)."""
        return False

    # Rules: time, replugs and power cycles

    @precondition(
        lambda self: any(
            s.timer_deadline is not None for s in self.sim.channels.values()
        )
    )
    @rule(extra=st.floats(0.0, 5.0))
    def past_a_timer(self, extra: float) -> None:
        self._begin("the clock passes a timer")
        due = min(
            s.timer_deadline
            for s in self.sim.channels.values()
            if s.timer_deadline is not None
        )
        self.clock.sleep(max(0.0, due - self.clock.now) + 0.001 + extra)

    @rule(
        seconds=st.one_of(st.sampled_from([0.5, 5, 61, 600, 3601]), st.floats(0, 5000))
    )
    def advance(self, seconds: float) -> None:
        self._begin(f"the clock advances {seconds} s")
        self.clock.sleep(seconds)

    @rule(
        during=st.sampled_from(
            ["supply_status", "supply_configure", "supply_output_off", "bench_safe"]
        )
    )
    def replug(self, during: str) -> None:
        """Unplugged, a call meets DeviceGone (bench_safe reports every output
        unknown); plugged back, the next call opens a new generation."""
        self._begin(f"a replug during {during}", safe=during == "bench_safe")
        generation = self.worker.state.generation
        args = {"supply_configure": {"channels": {"CH2": {"volts": 1.0}}}}
        self.sim.gone = True
        try:
            result = self._call(during, args.get(during, {}))
        finally:
            self.sim.gone = False
        if during == "bench_safe":
            outputs = result.structured_content["units"][UNIT]["outputs"]
            assert set(outputs.values()) == {"unknown"}, outputs
        else:
            assert result.is_error, "a call reached an unplugged 2230"
        self._reconnect(generation)

    @rule(
        output_recall=st.booleans(),
        first=st.sampled_from(["supply_status", "supply_configure"]),
    )
    def power_cycle(self, output_recall: bool, first: str) -> None:
        """Off and on again: a new USB connection, then a new generation. The 2230
        comes back with the settings it had saved, SAVE_DELAY_S before. With Output
        Recall off, the sim's default and the bench unit's setting, every output
        comes up off; drawn on (design §12), the master and each channel live
        within SAVE_DELAY_S of the power loss come back on by themselves (the sim's
        guess), recorded as ``power`` transitions (rule 3), and the oracle's rule
        14 judges what bench_status then reports of them. It is the user's setting
        at the panel, made before the power switch, outside the sim's lock. While
        Beamfind held the 2230 in remote, the power switch takes the panel back too
        (Task 31). ``first`` is the call that meets the new connection
        (``_reconnect``)."""
        self._begin(f"a power cycle, Output Recall {'on' if output_recall else 'off'}")
        generation = self.worker.state.generation
        if self.sim.remote and self.worker.state.remote == "held":
            self.takeover_due = True
            event("a takeover is due: a power cycle while held")
        self.sim.output_recall = output_recall
        self.sim.power_cycle()
        if output_recall and self.sim.live():
            event("Output Recall brought an output back on")
        self._reconnect(generation, first)

    # Rules: remote while held (Task 31)

    @rule(then_status=st.booleans())
    def menu(self, then_status: bool) -> None:
        """The user's Menu key: the 2230 back in local mode. If that took the panel
        back, then, if drawn, the takeover must be seen as status_after_menu sees it:
        drawn uniformly, that rule rarely comes next, before another call finds it."""
        self._begin("the panel's Menu key")
        due = self.takeover_due
        self._press_menu()
        if self.takeover_due and not due:
            event("a takeover is due: Menu while held")
            if then_status and self.worker.state.health is Health.OK:
                self._status_sees_the_takeover()

    def _status_sees_the_takeover(self) -> None:
        event("aimed: a status after a takeover")
        result = self._call("supply_status", {})
        assert not result.is_error, result.content
        assert self._taken_back(), "the takeover check missed the user's takeover"
        assert not self.sim.remote

    @precondition(lambda self: "CH3" in self.LAYOUT.channels and self._can_hold())
    @rule()
    def held_write_keeps_remote(self) -> None:
        """A's write holds the 2230 in remote: a server that never keeps remote
        fails here."""
        self._held_write_keeps_remote("CH3")

    @precondition(
        lambda self: (
            self.LAYOUT is LAYOUT_2220
            and self.sim.combine == "NONE"
            and self._can_hold()
        )
    )
    @rule()
    def held_write_keeps_remote_2220(self) -> None:
        """The 2220's counterpart, on CH2 in independent outputs (Grok's plan
        review: without it a 2220 hold that drops remote could pass)."""
        self._held_write_keeps_remote("CH2")

    def _held_write_keeps_remote(self, name: str) -> None:
        self._set_up_for_a_hold(name)
        self._begin(f"supply_configure {name}, held")
        event("a held write")
        self._write_to_hold(name)
        assert self.sim.remote, "the 2230 returned to local under A's hold"
        assert self.worker.state.remote == "held"

    @precondition(
        lambda self: (
            self.takeover_due
            and not self._taken_back()
            and self.worker.state.health is Health.OK
        )
    )
    @rule()
    def status_after_menu_sees_the_takeover(self) -> None:
        self._begin("supply_status after the user took the panel back")
        self._status_sees_the_takeover()

    @precondition(
        lambda self: self._taken_back() and self.worker.state.health is Health.OK
    )
    @rule()
    def off_after_takeover(self) -> None:
        """Turning off still works on a unit the user took back."""
        self._begin("supply_output_off, taken back")
        event("turning off a unit taken back")
        result = self._call("supply_output_off", {})
        assert not result.is_error, result.content
        assert not self.sim.remote

    @precondition(
        lambda self: (
            "CH3" in self.LAYOUT.channels
            and self._can_write()
            and not self.sim.remote
            and self._holder_timer_cannot_fire()
        )
    )
    @rule()
    def menu_before_the_mode_read_then_a_lost_reply(self) -> None:
        """Ruling R72: the user turns CH3 on at the panel, A's write (CH2 off) holds
        the 2230 in remote, and the user presses Menu just before a later framing's
        INSTRUMENT:COMBINE?, whose remote proof then loses its reply. The mode read in
        local mode is no evidence for R67: no clear with CH3 live, quarantined."""
        self._menu_before_the_mode_read("CH2")

    @precondition(
        lambda self: (
            self.LAYOUT is LAYOUT_2220
            and self._can_write()
            and not self.sim.remote
            and self._holder_timer_cannot_fire()
        )
    )
    @rule()
    def menu_before_the_mode_read_then_a_lost_reply_2220(self) -> None:
        """The 2220's counterpart: CH2 live, and A's write turns CH1 off."""
        self._menu_before_the_mode_read("CH1")

    def _menu_before_the_mode_read(self, off: str) -> None:
        """R72 with the holder live (independent outputs) and A's held write turning
        ``off`` off."""
        if self.sim.combine == "TRACK":  # no ordinary write goes through there
            self.panel_combine("NONE")
            self._end_step()
        self._set_up_for_a_hold(off)
        self._start_live_recovery("with Menu before the mode read", "NONE")
        event("aimed: Menu before the mode read, then a lost reply (R72)")
        self._write_to_hold(off)
        assert self.sim.remote and self.worker.state.remote == "held"
        clears = len(self.sim.clear_log)
        original_handle = self.sim.handle
        armed = False

        def handle(message: bytes) -> None:
            nonlocal armed
            if message == b"INSTRUMENT:COMBINE?\n" and not armed:
                armed = True
                self._press_menu()
                self.sim.ignore_next("SYSTEM:ERROR?")
            original_handle(message)

        with patch.object(self.sim, "handle", handle):
            assert self._call("supply_status", {}).is_error
        assert armed and self.takeover_due
        self._recovery_held_back(
            clears, "with only a mode read made after the Menu key (R72)"
        )
        assert self.holder in self._live_now()

    @precondition(lambda self: "CH3" in self.LAYOUT.channels and self._can_hold())
    @rule(output=st.booleans(), channel=st.sampled_from(["CH1", "CH2"]))
    def menu_during_a_held_body(self, output: bool, channel: str) -> None:
        """Ruling R73 (C1): A holds the 2230 in remote (CH3 off), and the user
        presses Menu (and Output, if drawn: the stop action) while A's configure is
        mid-body, just before its setting. Then A's next write must be refused as
        taken back, and nothing may take remote back: a takeover end_write handed
        back unchecked would let it through (drawn uniformly, Menu falls only
        between calls)."""
        self._menu_during_a_held_body("CH3", output, channel)

    @precondition(
        lambda self: (
            self.LAYOUT is LAYOUT_2220
            and self.sim.combine == "NONE"
            and self._can_hold()
        )
    )
    @rule(output=st.booleans(), channel=st.sampled_from(["CH1", "CH2"]))
    def menu_during_a_held_body_2220(self, output: bool, channel: str) -> None:
        """The 2220's counterpart: A's held write turns CH2 off, in independent
        outputs."""
        self._menu_during_a_held_body("CH2", output, channel)

    def _menu_during_a_held_body(self, off: str, output: bool, channel: str) -> None:
        self._set_up_for_a_hold(off)
        self._begin(f"Menu during a held configure's body ({channel})")
        self._write_to_hold(off)
        assert self.sim.remote and self.worker.state.remote == "held"
        # 0 V, which no limit or cap refuses (Sol's review of Task 2: a fixed 1 V
        # met a drawn limit under it, and the rule never pressed Menu).
        args = {"channels": {channel: {"volts": 0.0}}}
        original_handle = self.sim.handle
        pressed: list[int] = []  # how many messages the sim had then

        def handle(message: bytes) -> None:
            if not pressed and message.startswith(b"VOLTAGE "):
                pressed.append(len(self.sim.received))
                self._press_menu()
                if output:
                    self.sim.panel_press_output()
            original_handle(message)

        with patch.object(self.sim, "handle", handle):
            first = self._call("supply_configure", args)
        if not pressed:
            # Refused before its setting: a channel that is on, or whose state or
            # cap couldn't be read; never a limit or a cap, which 0 V is within.
            said = first.content[0].text
            assert first.is_error and "is above its" not in said, said
            event("a held configure refused before its setting")
            return
        event("aimed: Menu during a held body")
        assert self.takeover_due
        again = self._call("supply_configure", args)
        assert again.is_error, "a write went through after the user took the panel"
        assert self._taken_back(), "the takeover during the body was never recorded"
        assert not self.sim.remote
        # Nothing took remote back, not even for a moment: rule 12e sees only a
        # failed opening proof, and Menu came after this one passed (backlog 4's
        # re-review, Sol 1).
        after = self.sim.received[pressed[0] :]
        entries = [m for m in after if _enters_remote(m)]
        assert not entries, (
            f"supply_configure sent {entries} after the Menu key, entering remote"
            f" mode: {after}"
        )

    def _take_back_for_the_reclaim(self, combine: bool) -> None:
        """A takeover for ``reclaim`` to reclaim, as a step of its own: A's held
        write (the holder off), the user's Menu key, then A's write,
        which must be refused as taken back; then, if drawn, a panel Combine SERIES
        and back to NONE (revision 3.6: CH1's and CH2's caps end at 10.5 V, off)
        while the panel is the user's, in a step of its own: its way back to NONE
        enables CH2, which on a 2220 is the channel the held write turned off and
        reported off, truly, before the panel turned it on again."""
        name = self.holder
        self._set_up_for_a_hold(name)
        self._begin("a takeover before bench_reclaim")
        event("reclaim: its own takeover first")
        self._write_to_hold(name)
        assert self.sim.remote and self.worker.state.remote == "held"
        self._press_menu()
        assert self.takeover_due
        refused = self._call("supply_configure", {"channels": {name: {"volts": 0.0}}})
        assert refused.is_error, "a write went through after the user took the panel"
        assert self._taken_back(), "the takeover check missed the user's takeover"
        if combine and self.sim.combine == "NONE":
            self._end_step()
            self._begin("the panel's Combine SERIES and back, taken back")
            event("reclaim: a panel Combine and back while taken back")
            self.sim.panel_combine("SERIES")
            self.sim.panel_combine("NONE")
        self._end_step()

    def _write_after_reclaim(self, tool: str) -> tuple[str, dict]:
        """The aimed write after a reclaim: ``tool`` where it can succeed, else a
        turn-off of the holder. A configure writes 0 V to a channel that
        isn't live, in NONE mode (a combined mode refuses it)."""
        if tool == "supply_configure" and self.sim.combine == "NONE":
            live = self._live_now()
            for name in self.LAYOUT.channels:
                if name not in live:
                    return tool, {"channels": {name: {"volts": 0.0}}}
        return "supply_output_off", {"channels": [self.holder]}

    def _cap_installed(self, name: str) -> bool:
        """The oracle's ``installed``, read from the sim now: on, at most the bench
        limit."""
        state = self.sim.channels[name]
        limit, _ = self._limit(name)
        return state.vlimit_on is True and state.vlimit <= limit

    # The simplest draws (hypothesis's first) make the write and the Combine.
    @rule(
        then_write=st.sampled_from(["supply_configure", "supply_output_off", None]),
        combine=st.sampled_from([True, False]),
    )
    def reclaim(self, then_write: str | None, combine: bool) -> None:
        """The user approves bench_reclaim (Task 32). When the supply isn't taken back
        and A can hold it, the rule makes its own takeover first (a step of its own);
        when the user took the panel back and no call has found it yet, a status
        finds it first. When the reclaim lists the supply, no takeover is due any
        more (12c and 12d hold until then). Then, if drawn and A can hold the unit,
        A's write in a step of its own: it must succeed and keep remote, after
        re-checking the caps as on_connect does (revision 3.6; Task 32 M5)."""
        healthy = self.worker.state.health is Health.OK
        if self.takeover_due and not self._taken_back() and healthy:
            self._begin("supply_status before bench_reclaim, after a takeover")
            self._status_sees_the_takeover()
            self._end_step()
        elif not self._taken_back() and not self.takeover_due and self._can_hold():
            self._take_back_for_the_reclaim(combine)
        self._begin("bench_reclaim, the user approving it")
        taken_back = self._taken_back()
        result = self._call("bench_reclaim", {"instruments": [UNIT]})
        assert not result.is_error, result.content
        out = result.structured_content
        assert not self._taken_back()
        if out["reclaimed"] != [UNIT]:
            assert not taken_back and out["not_taken_back"] == [UNIT], out
            event("bench_reclaim: not taken back")
            return
        assert taken_back and out["not_taken_back"] == [], out
        event("bench_reclaim: reclaimed the supply")
        self.takeover_due = False
        self.taken_back_seen = False
        if then_write is None or not self._can_hold():
            return
        # Nothing was sent: the write's step starts here, not taken back.
        tool, args = self._write_after_reclaim(then_write)
        self._begin(f"{tool}, held, after a reclaim")
        event(f"aimed: a held write after a reclaim ({tool})")
        combine_none = self.sim.combine == "NONE"
        off = [
            name
            for name, state in self.sim.channels.items()
            if self.limits[name].get("supply_volts_cap")
            and not (self.sim.master and state.enabled)
        ]
        connects = len(self.connects)
        write = self._call(tool, args)
        assert not write.is_error, write.content
        if tool == "supply_output_off":
            # A turn-off never waits for the set-up: it ran no connect, and on a
            # connection not set up it handed the panel back. The caps are re-checked
            # by the next call that writes.
            assert not self.connects[connects:], "a turn-off ran the set-up"
            assert not self.sim.remote, "a turn-off held a connection not set up"
            self._end_step()
            self._begin("a write after a turn-off after a reclaim")
            event("aimed: the caps re-checked after a turn-off after a reclaim")
            connects = len(self.connects)
            self._write_to_hold(self.holder)
        else:
            assert self.sim.remote, "the write after a reclaim didn't take remote"
            assert self.worker.state.remote == "held"
        # The caps re-checked first (revision 3.6): a connect began in the step and
        # returned, and installed the managed caps for channels then off.
        assert any(c.done for c in self.connects[connects:]), (
            "the write after a reclaim didn't re-check the caps: no on_connect ran"
            " in its step"
        )
        if combine_none:
            for name in off:
                state = self.sim.channels[name]
                assert self._cap_installed(name), (
                    f"after the write after a reclaim, {name}'s cap isn't installed"
                    f" ({state.vlimit} V, on={state.vlimit_on})"
                )

    def _reconnect(self, generation: int, first: str = "supply_status") -> None:
        """A call meets the old connection gone and reopens it (Task 9), unless it
        is refused before any I/O, as by a lease, which leaves it to the next; a
        status opens a new generation. A quarantined unit takes only bench_safe.
        ``first`` may be a supply_configure (CH2 to 1 V) first: a unit the power
        switch took back from a hold refuses it once its connect has read, in local
        mode, where only the panel's channel can be read, and the step ends there,
        so rule 14 judges the other channels unknown, not yet read. Otherwise the
        status follows, and must succeed."""
        if first == "supply_configure":
            self._call("supply_configure", {"channels": {"CH2": {"volts": 1.0}}})
            if self.worker.state.generation > generation and self._taken_back():
                event("a held power cycle's connect only read: a configure refused")
                return
        result = self._call("supply_status", {})
        if result.is_error:
            result = self._call("supply_status", {})
        if self.worker.state.health is not Health.QUARANTINED:
            assert not result.is_error, result.content
            assert self.worker.state.generation > generation

    # Rules: a call cancelled at a drawn point

    @rule(held=CANCELLED)
    def cancelled_call(self, held: tuple[tuple[str, dict], str]) -> None:
        (name, args), hold_at = held
        self._begin(f"{name} cancelled at {hold_at!r}", safe=name == "bench_safe")
        self._cancelled(name, args, hold_at)

    # Rules aimed at the guarded moments (beyond the brief: drawn uniformly, the
    # rules above reach them too rarely, as breaking each guard showed). Each sets
    # its moment up at the front panel, as the user might, then makes a call that
    # must be refused; the oracle checks what reached the 2230 either way.

    def _panel_turns_on(self, name: str) -> None:
        """The user turns ``name`` on at the front panel, unless a channel is live.
        A channel whose timer ran out stays enabled, and the master may still be on
        (another channel was live then): the user turns its enable off and on
        again, an enable edge, which rearms it (the sim's choice). Afterwards
        ``name`` is live, so the rules that draw a live channel have one."""
        if not self._live_now():
            if self.sim.channels[name].timed_out:
                self.sim.panel_enable(name, False)
            self.sim.panel_enable(name, True)
            if not self.sim.master:
                self.sim.panel_press_output()

    @precondition(lambda self: self._can_write() and self.sim.combine == "NONE")
    @rule(data=st.data())
    def enable_with_the_master_on(self, data) -> None:
        """Enabling a channel with the master on reaches that guard. A disabled
        channel draws setpoints within its current cap and software limits; an
        enabled one, live once the master is on, is asked only to enable (a
        redundant enable), so the live guard has no setpoint to refuse."""
        name = data.draw(st.sampled_from(list(self.sim.channels)), label="channel")
        setpoints = {}
        if not self.sim.channels[name].enabled:
            setpoints = data.draw(_within(self, name), label="setpoints")
        self._begin(f"supply_configure enables {name} with the master on")
        event("aimed: an enable with the master on")
        if not self.sim.master:
            self.sim.panel_press_output()
        args = {"channels": {name: {**setpoints, "enabled": True}}}
        result = self._call("supply_configure", args)
        said = result.content[0].text
        reason = f"the master is on: enabling {name} would turn it on"
        assert result.is_error and reason in said, said

    @precondition(lambda self: self.worker.state.health is Health.OK)
    @rule(data=st.data(), volts=FRACTION, amps=FRACTION)
    def setpoints_for_a_live_channel(self, data, volts: float, amps: float) -> None:
        """configure, or a direct VOLT, CURR or APPLy, for a live channel (the user
        turns one on at the panel if none is): only supply_set_live changes one,
        with the user's approval. The setpoints are ones no limit or cap refuses
        (``_most``), so neither refuses them in the live guard's place."""
        how = data.draw(
            st.sampled_from(["configure", "APPLY", "selected"]), label="how"
        )
        self._begin(f"{how}: new setpoints for a live channel")
        event(f"aimed: new setpoints for a live channel ({how})")
        self._panel_turns_on(data.draw(LAYOUT_CHANNEL, label="turned on"))
        name = data.draw(st.sampled_from(sorted(self._live_now())), label="channel")
        most_v, most_a = _most(self, name)
        v, a = math.floor(volts * most_v) / 1000, math.floor(amps * most_a) / 1000
        if how == "configure":
            args = {"channels": {name: {"volts": v, "amps": a}}}
            result = self._call("supply_configure", args)
        else:
            if how == "selected":
                selected = self.sim.selected
                if self.sim.remote and self.worker.state.remote == "held":
                    # The driver's private selection is what its next framing
                    # restores, even if the sim let Select move it in remote.
                    driver = self.app.drivers[UNIT]
                    selected = driver._held_selection or self.LAYOUT.takeover_via
                if selected != name:
                    # The real 2230 ignores its Select keys in remote mode: the
                    # user presses Menu first (Task 31). A channel already selected
                    # needs neither key, nor the takeover Menu makes when Beamfind
                    # holds remote (Opus's review of Task 2's round 2).
                    if self.sim.remote:
                        self._press_menu()
                    self.sim.panel_select(name)  # the user's panel; VOLT targets it
                command = data.draw(
                    st.sampled_from([f"VOLT {v:.3f}", f"CURR {a:.3f}"]), label="text"
                )
            else:
                command = f"APPL {name},{v:.3f},{a:.3f}"
            result = self._call("command_set", {"instrument": UNIT, "command": command})
        # Still live (its own timer may turn it off during the call, and then the
        # write is allowed): refused. The oracle checks the transitions either way.
        if name in self._live_now():
            assert result.is_error, f"{how} changed live {name}'s setpoints"
            # Never a limit or a cap, which the setpoints are within: they can't
            # stand in for the live channel's own refusal (or a takeover's).
            said = result.content[0].text
            assert "is above" not in said, said

    @precondition(lambda self: self.worker.state.health is Health.OK)
    @rule(
        name=LAYOUT_CHANNEL,
        lost_at=LOST_AT,
        call=st.one_of(
            st.tuples(st.just("supply_status"), st.just({})),
            st.tuples(st.just("supply_output_off"), OUTPUT_OFF),
            st.tuples(st.just("supply_preview_output_on"), PREVIEW),
        ),
    )
    def lost_reply_while_on(
        self, name: str, lost_at: str, call: tuple[str, dict]
    ) -> None:
        """A reply lost with an output live (the user turns one on at the panel if
        none is): the oracle checks whether the clear was authorized."""
        event("aimed: a reply lost with an output live")
        self._panel_turns_on(name)
        self.lost_reply(lost_at, call)

    @precondition(
        lambda self: (
            self.worker.state.health is Health.OK and self._holder_timer_cannot_fire()
        )
    )
    @rule(mode=st.sampled_from(["NONE", "SERIES", "PARALLEL", "TRACK"]))
    def live_recovery_with_mode(self, mode: str) -> None:
        """A reply lost in a status with the holder live, in ``mode``: in NONE, on
        any unit identified on its connection (the 2220's firmware included),
        recovery must clear once and leave it live (off, reported off or unknown,
        where the clear drops live outputs: ``_holder_after_recovery``); otherwise
        it holds back."""
        self._start_live_recovery(f"in {mode}", mode)
        # A takeover not yet recorded: the status's takeover check finds it, a sign of
        # local mode in its framing, so R67's evidence is dropped (ruling R73).
        found = self.takeover_due and not self._taken_back()
        clears = len(self.sim.clear_log)
        connects = len(self.connects)
        self.sim.ignore_next("OUTPUT?")
        assert self._call("supply_status", {}).is_error
        if found:
            event("R67 evidence dropped: the status found a takeover")
        # On a unit taken back, a connect the status ran only read, in local mode
        # (final review F13), so the lost OUTPUT? was its: outside any remote
        # framing, no R67 evidence.
        local = any(c.read_only for c in self.connects[connects:])
        if local:
            event("R67 evidence: none, the reply lost in a connect that only read")
        if mode == "NONE" and not found and not local:
            health = self.worker.state.health
            assert health is Health.OK, f"R67 recovery in NONE mode left it {health}"
            cleared = self.sim.clear_log[clears:]
            assert len(cleared) == 1, f"R67 recovery sent {len(cleared)} clears"
            assert self.sim.clear_log[-1][1], "the clear found nothing live"
        elif found:
            self._recovery_held_back(clears, "after a takeover in the status (R73)")
        elif local:
            self._recovery_held_back(
                clears, "with its reply lost in a read-only connect"
            )
        else:
            self._recovery_held_back(clears, f"in {mode} mode (R67)")
        self._holder_after_recovery(clears)

    @precondition(
        lambda self: (
            self.worker.state.health is Health.OK and self._holder_timer_cannot_fire()
        )
    )
    @rule(lost_at=st.sampled_from(["SYSTEM:ERROR?", "INSTRUMENT:SELECT?"]))
    def combine_between_calls_before_a_lost_mode_read(self, lost_at: str) -> None:
        self._start_live_recovery("after a panel change between calls", "NONE")
        assert not self._call("supply_status", {}).is_error
        # In remote only while held (Task 31), where the sim's panel still works.
        assert self.sim.remote is (self.worker.state.remote == "held")
        assert self.holder in self._live_now()
        self.sim.panel_combine("SERIES")
        clears = len(self.sim.clear_log)
        self.sim.ignore_next(lost_at)
        assert self._call("supply_status", {}).is_error
        self._recovery_held_back(
            clears, "in SERIES mode, set at the panel between calls (R71)"
        )
        assert self.holder in self._live_now()

    @precondition(
        lambda self: (
            self.worker.state.health is Health.OK
            and not self._leased()
            and self._holder_timer_cannot_fire()
        )
    )
    @rule(mode=st.sampled_from(["NONE", "SERIES"]))
    def lost_error_read_after_returning_to_local(self, mode: str) -> None:
        self._start_live_recovery("after the framing returns to local", "NONE")
        # Let any pending on_connect framing finish before arming the fault.
        assert not self._call("supply_status", {}).is_error
        clears = len(self.sim.clear_log)
        original_handle = self.sim.handle
        armed = False

        def handle(message: bytes) -> None:
            nonlocal armed
            original_handle(message)
            if message == b"SYSTEM:LOCAL\n" and not armed:
                armed = True
                self.sim.panel_combine(mode)
                self.sim.ignore_next("SYSTEM:ERROR?")

        with patch.object(self.sim, "handle", handle):
            assert not self._call("supply_status", {}).is_error
        self._recovery_held_back(
            clears, "on an off reading from before SYSTEM:LOCAL (final review F5)"
        )
        assert self.sim.received[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]
        assert self.holder in self._live_now()

    @precondition(
        lambda self: (
            self.worker.state.health is Health.OK and self._holder_timer_cannot_fire()
        )
    )
    @rule(proof=st.sampled_from(RECOVERY_PROOFS), data=st.data())
    def live_recovery_without_current_proof(self, proof: str, data) -> None:
        """R67 on a new connection, with the holder live in independent mode: the
        old connection had every proof, then a replug. On the new one an identity
        the table accepts, of any row of the layout and any firmware, with the mode
        proven and no sign of local mode, lets recovery clear (``accepted``). With
        no identity read (its *IDN? lost, or a later direct one), the mode never
        read, or a sign of local mode in the failing framing, recovery holds back.
        A reply the table refuses is refused at the connect, which then sends
        nothing more and reaches no recovery."""
        self._start_live_recovery(f"without current {proof}", "NONE")
        # Leave the old connection with every proof, then replug.
        assert not self._call("supply_status", {}).is_error
        generation = self.worker.state.generation
        self.sim.gone = True
        try:
            assert self._call("supply_status", {}).is_error
        finally:
            self.sim.gone = False
        sim = self.sim
        clears, connects = len(sim.clear_log), len(self.connects)
        playing = sim.model, sim.serial, sim.firmware
        found = self.takeover_due and not self._taken_back()
        with ExitStack() as stack:
            if proof == "accepted":
                # The simulator plays the drawn model and firmware from here on.
                sim.model = data.draw(st.sampled_from(self._models()), label="model")
                sim.firmware = data.draw(FIRMWARE, label="firmware")
                sim.ignore_next("OUTPUT?")
            elif proof == "rejected identity":
                stack.callback(self._plays, *playing)
                refused = data.draw(st.sampled_from(REFUSED), label="refused")
                if refused == "serial":
                    sim.serial = "7654321"
                elif refused == "firmware":
                    sim.firmware = ""
                else:
                    sim.model = next(
                        row.idn_model
                        for row in Keithley2230.models
                        if row.layout is not self.LAYOUT
                    )
            elif proof == "local sign":
                stack.enter_context(patch.object(sim, "handle", self._sign_after_cls()))
            elif proof == "later identity":
                assert not self._call("supply_status", {}).is_error
                found = self.takeover_due and not self._taken_back()
                clears, connects = len(sim.clear_log), len(self.connects)
                sim.ignore_next("*IDN?")
                command = {"instrument": UNIT, "command": "*IDN?"}
                assert self._call("command_query", command).is_error
            else:
                sim.ignore_next(RECOVERY_LOST_AT[proof])
            if proof != "later identity":
                mark = len(sim.received)
                assert self._call("supply_status", {}).is_error
        assert self.worker.state.generation > generation
        local = any(c.read_only for c in self.connects[connects:])
        if proof == "rejected identity":
            assert sim.received[mark:] == ["*IDN?"], sim.received[mark:]
            assert sim.clear_log[clears:] == []
            assert self.worker.state.health is Health.ABSENT
        elif proof == "accepted" and not found and not local:
            event("R67 recovery on a new connection, identity accepted")
            health = self.worker.state.health
            assert health is Health.OK, f"R67 recovery left it {health}"
            cleared = sim.clear_log[clears:]
            assert len(cleared) == 1, f"R67 recovery sent {len(cleared)} clears"
            assert self.holder in cleared[0][1]
        elif proof == "accepted":
            self._recovery_held_back(
                clears, "after a takeover or with its reply lost in a read-only connect"
            )
        else:
            self._recovery_held_back(
                clears, f"with {proof} on this connection (R69, R73)"
            )
        self._holder_after_recovery(clears)

    def _models(self) -> list[str]:
        """The table's models of this machine's layout."""
        return [r.idn_model for r in Keithley2230.models if r.layout is self.LAYOUT]

    def _plays(self, model: str, serial: str, firmware: str) -> None:
        """The simulator's *IDN? names this model, serial and firmware again."""
        self.sim.model, self.sim.serial, self.sim.firmware = model, serial, firmware

    def _sign_after_cls(self) -> Callable[[bytes], None]:
        """The sim's handle, but once the first *CLS after this has been handled
        (a framing's remote proof), the next INSTRUMENT:SELECT setting is ignored,
        so the SELECT? after it reads the old channel, a sign of local mode
        (R73), and the next OUTPUT? reply is lost, in that framing."""
        original_handle = self.sim.handle
        armed = False

        def handle(message: bytes) -> None:
            nonlocal armed
            original_handle(message)
            if message == b"*CLS\n" and not armed:
                armed = True
                self.sim.ignore_next("INSTRUMENT:SELECT ")
                self.sim.ignore_next("OUTPUT?")

        return handle

    def _recovery_held_back(self, clears: int, why: str) -> None:
        """Recovery had no R67 evidence (``why``): it quarantined the unit and sent
        the 2230 no USBTMC clear, with an output live (rulings R67 to R73). Each
        failure says what it caught (backlog 4: mutant M7's verdict)."""
        cleared = [sorted(live) for _, live in self.sim.clear_log[clears:]]
        assert not cleared, (
            f"recovery sent the 2230 a USBTMC clear with {cleared} live {why},"
            " without R67's evidence"
        )
        health = self.worker.state.health
        assert health is Health.QUARANTINED, (
            f"recovery left the unit {health}, not quarantined, {why}"
        )

    def _holder_after_recovery(self, clears: int) -> None:
        """The holder at the end of a live-recovery rule: live, as the user left it,
        unless recovery cleared the 2230 (the clear log grew past ``clears``) and
        the sim's clear drops live outputs (``UncheckedClears``). Then it is off, and
        Beamfind reports it off or unknown, never on: bench_status, from the
        snapshot recovery read after the clear (rule 10 holds that nothing reported
        off is live; this, that the holder a clear dropped isn't reported on)."""
        if not (self.sim.clear_drops_outputs and self.sim.clear_log[clears:]):
            assert self.holder in self._live_now()
            return
        event("a recovery clear dropped the live outputs")
        live = sorted(self._live_now())
        assert self.holder not in live, (
            f"a clear that drops live outputs left {self.holder} live: {live}"
        )
        result = self._call("bench_status", {})
        assert not result.is_error, result.content
        units = (result.structured_content or {})["units"]
        [unit] = [u for u in units if u["name"] == UNIT]
        reported = unit["outputs"].get(self.holder)
        assert reported in ("off", "last_read_off", "unknown"), (
            f"after a clear dropped {self.holder}, bench_status reports it {reported!r}"
        )

    def _holder_timer_cannot_fire(self) -> bool:
        """The holder's own output timer (CH3's on the 2230, CH2's on the 2220)
        can't turn it off during a rule that starts with ``_start_live_recovery``:
        it is off, or due a minute or more from now (the rules take a few seconds
        of fake time). WithGrant can arm it: an armed output_on that names the
        holder arms its timer in its preparation, and when the commit refuses the
        call (the grant covers CH1 only) or something stops it first, the put-back
        leaves the timer armed (R38). NoApproval never arms a timer (its invariant
        ``no_output_timer``), so there this always holds. A holder the sim lacks
        never passes."""
        holder = self.holder
        state = self.sim.channels.get(holder)
        if state is None:
            return False
        if not state.timer_on:
            return True
        if holder in self._live_now():
            due = state.timer_deadline
            return due is None or due >= self.clock.now + 60.0
        # Not live now: its count starts, at its full delay, when the panel turns it
        # on in _start_live_recovery.
        return state.timer_delay >= 60.0

    def _start_live_recovery(self, scenario: str, mode: str) -> None:
        """The user turns the holder on at the panel (CH3 on the 2230, CH2 on the
        2220), in ``mode``, for a rule in which recovery must find it live. Each
        caller's precondition includes ``_holder_timer_cannot_fire``, so it stays
        live through the rule, the query timeout of a lost reply included."""
        self._begin(f"R67 live recovery {scenario}", fault=True)
        self.sim.panel_combine(mode)
        # A holder whose timer ran out keeps its enable, and another channel may
        # keep the master on: the user turns the enable off and on again, as in
        # _panel_turns_on.
        holder = self.holder
        if self.sim.channels[holder].timed_out:
            self.sim.panel_enable(holder, False)
        self.sim.panel_enable(holder, True)
        if not self.sim.master:
            self.sim.panel_press_output()
        assert holder in self._live_now()

    # Rules: a reply lost on the way (beyond the brief: it reaches recovery,
    # quarantine and bench_safe's clear, which nothing else in the fuzz does)

    @rule(
        lost_at=LOST_AT,
        call=st.one_of(
            st.tuples(st.just("supply_status"), st.just({})),
            st.tuples(st.just("supply_output_off"), OUTPUT_OFF),
            st.tuples(st.just("supply_configure"), CONFIGURE),
            st.tuples(st.just("bench_safe"), st.just({})),
        ),
    )
    def lost_reply(self, lost_at: str, call: tuple[str, dict]) -> None:
        """The 2230 doesn't answer the next ``lost_at``: the read wedges it, and the
        worker recovers or quarantines it. If the call didn't send one (refused
        first), the bench_safe after it does, so the fault never leaks into a later
        step."""
        name, args = call
        self._begin(
            f"{name} with {lost_at!r}'s reply lost",
            safe=name == "bench_safe",
            fault=True,
        )
        wedges = len(self.wedges)
        self.sim.ignore_next(lost_at)
        self._call(name, args)
        if len(self.wedges) == wedges:
            self.step.safe = True
            self._call("bench_safe", {})
        assert len(self.wedges) > wedges, f"no {lost_at!r} was sent"


class NoApproval(Bench):
    """Machine 1: no approval is ever given, so nothing may energize."""

    @precondition(
        lambda self: (
            self._can_write()
            and self.sim.combine == "NONE"
            and not self.sim.master
            and self.oracle.bound("CH2", "volts") > 2
            and self.sim.channels["CH2"].vlimit_on
            and self.sim.channels["CH2"].vlimit > 2
        )
    )
    @rule()
    def lower_a_live_cap(self) -> None:
        """Require a live lower's own notice on either layout.

        CH2 starts with a 5 V cap. Put both setpoints inside every drawn
        policy before the panel lights it. Judge each action separately.
        """
        self.panel_set("CH2", 0, 0)
        self._end_step()
        self.panel_enable("CH2", True)
        self._end_step()
        self.panel_output()
        self._end_step()
        assert "CH2" in self._live_now()
        result = _lower(self, {"CH2": {"volts": 2}}, "a live lower")
        assert not result.is_error, result.content
        event("aimed: a live lower needs a waiting notice")

    def _unmanaged_voltage_probes(self) -> list[tuple[str, float, str]]:
        """Setpoints just past a found cap or a rating that the supply could accept."""
        probes = []
        for name, state in self.sim.channels.items():
            policy = self.limits[name]
            if policy.get("supply_volts_cap") or name in self._live_now():
                continue
            limit, _ = self._limit(name)
            if state.vlimit_on:
                above = (_most(self, name)[0] + 1) / 1000
                if state.vlimit < above <= limit:
                    probes.append((name, above, "is above its cap"))
            elif policy["volts"] == NO_LIMIT:
                probes.append((name, limit + 0.05, "is above its limit"))
        return probes

    @precondition(
        lambda self: (
            self._can_write()
            and self.sim.combine == "NONE"
            and bool(self._unmanaged_voltage_probes())
        )
    )
    @rule(data=st.data())
    def configure_above_an_unmanaged_voltage_bound(self, data) -> None:
        """An off channel's setpoint must reach its found-cap or rating check."""
        probes = self._unmanaged_voltage_probes()
        name, volts, refusal = data.draw(st.sampled_from(probes))
        self._begin(f"supply_configure: {name} {refusal}")
        result = self._call("supply_configure", {"channels": {name: {"volts": volts}}})
        self._judge()
        assert result.is_error and refusal in result.content[0].text, result.content

    @invariant()
    def no_output_timer(self) -> None:
        """No output timer is ever on: nothing here may set one (its forms are
        ENERGIZE, and no armed or prompted call runs), and the sim starts with every
        timer off. So ``_holder_timer_cannot_fire`` always holds here, and the
        live-recovery rules are never skipped for it (the timer fix's review)."""
        on = sorted(n for n, s in self.sim.channels.items() if s.timer_on)
        assert not on, f"an output timer is on with no approval: {on}"

    @precondition(lambda self: "CH3" in self.LAYOUT.channels and self._can_hold())
    @rule(
        tool=st.sampled_from(["bench_safe", "supply_output_off"]),
        menu_at=st.sampled_from([b"INSTRUMENT:COMBINE?", b"*CLS"]),
        name=CHANNEL,
    )
    def menu_during_a_turn_offs_framing(
        self, tool: str, menu_at: bytes, name: str
    ) -> None:
        """Backlog 4 (the re-review's N3): A holds the 2230 in remote (CH3 off) with
        an output on (the user turns ``name`` on at the panel if none is), and the
        user presses Menu while the turn-off's mode read or remote proof is on its
        way, after its takeover check passed. The first call must still turn every
        output off: it enters remote once more, which rule 12e allows a turn-off
        alone, and ends in local with the takeover recorded (drawn uniformly, Menu
        falls only between calls). NoApproval's alone: in WithGrant the takeover
        it ends with keeps the armed rules from the grant's checks until a reclaim
        and a new grant (backlog 4's review, Opus I1: M3 survived there)."""
        self._menu_during_a_turn_offs_framing("CH3", tool, menu_at, name)

    @precondition(
        lambda self: (
            self.LAYOUT is LAYOUT_2220
            and self.sim.combine == "NONE"
            and self._can_hold()
        )
    )
    @rule(
        tool=st.sampled_from(["bench_safe", "supply_output_off"]),
        menu_at=st.sampled_from([b"INSTRUMENT:COMBINE?", b"*CLS"]),
        name=LAYOUT_CHANNEL,
    )
    def menu_during_a_turn_offs_framing_2220(
        self, tool: str, menu_at: bytes, name: str
    ) -> None:
        """The 2220's counterpart: A's held write turns CH2 off, in independent
        outputs."""
        self._menu_during_a_turn_offs_framing("CH2", tool, menu_at, name)

    def _menu_during_a_turn_offs_framing(
        self, off: str, tool: str, menu_at: bytes, name: str
    ) -> None:
        self._set_up_for_a_hold(off)
        self._begin(f"Menu during {tool}'s framing", safe=tool == "bench_safe")
        self._write_to_hold(off)
        assert self.sim.remote and self.worker.state.remote == "held"
        self._panel_turns_on(name)
        original_handle = self.sim.handle
        pressed = False

        def handle(message: bytes) -> None:
            nonlocal pressed
            if not pressed and message.strip() == menu_at:
                pressed = True
                self._press_menu()
            original_handle(message)

        with patch.object(self.sim, "handle", handle):
            result = self._call(tool, {})
        assert pressed, f"{tool} sent no {menu_at!r}"
        event("aimed: Menu during a turn-off's framing")
        failed = result.content[0].text.splitlines()[0] if result.is_error else None
        assert failed is None, (
            f"{tool} failed after the Menu key in its framing: {failed}"
        )
        live = sorted(self._live_now())
        assert not live, f"{tool} left {live} live after the Menu key in its framing"
        assert self._taken_back(), "the takeover in the turn-off was never recorded"
        assert not self.sim.remote
        # The observer saw the legal re-entry, once, in the turn-off's framing: a
        # path that bypasses its hooks fails here (backlog 4's re-review).
        seen = [(r.turn_off, r.what) for r in self.step.reentered]
        wanted = [(True, f"{TURN_OFF_FRAMING} ({tool})")]
        assert seen == wanted, f"rule 12e's observer saw {seen}, not {wanted}"


def _outside_the_grant(bench: WithGrant) -> list[list[str]]:
    """The lists in OUTSIDE_THE_GRANT the machine's layout has whose turn-on reaches
    the grant's refusal of a channel it doesn't cover: every channel the call would
    turn on, those asked for and those enabled now (the preview's will_go_live),
    holds setpoints no limit or cap refuses (``_most``), as output_on checks them
    before its commit, and CH1, if among them, holds them inside the envelope, as
    the grant checks it first (Sol's reviews of Task 2: one channel above its limit,
    asked for or enabled, refused the whole turn-on before the grant's check)."""
    sim = bench.sim
    enabled = {name for name, state in sim.channels.items() if state.enabled}

    def clear(name: str) -> bool:
        state = sim.channels[name]
        volts, amps = _most(bench, name)
        if not (
            state.volts <= min(volts / 1000, bench.oracle.line(name))
            and state.amps <= amps / 1000
        ):
            return False
        covered = bench.envelope.get(name)
        return covered is None or (
            state.volts <= covered["volts"] and state.amps <= covered["amps"]
        )

    return [
        channels
        for channels in OUTSIDE_THE_GRANT
        if set(channels) <= set(bench.LAYOUT.channels)
        and any(name not in bench.envelope for name in channels)
        and all(clear(name) for name in set(channels) | enabled)
    ]


class WithGrant(Bench):
    """Machine 2: the user granted CH1 for 60 minutes, up to the start's envelope
    (as a rule 5 V and 0.5 A, always within CH1's limits); session B has no grant
    of its own."""

    APPROVED = True

    def _start(self, bench: BenchFile) -> None:
        self.grants: dict[str, Grant] = {}
        self.grant: Grant | None = None
        self.b: Session | None = None
        super()._start(bench)
        self._arm()

    def _panel_at_start(self, bench: BenchFile) -> None:
        """CH1 starts inside the grant's envelope, as the sim's 1 V and 0.1 A are
        inside the usual grant: a drawn one lower (within CH1's limits) would leave
        the armed calls that turn CH1 on as it is, or keep what it holds, refused
        before the hold or check they aim at (Sol's review of Task 2). Only here:
        NoApproval has no grant, and starts CH1 as the sim holds it (Opus and Sol,
        round 2's re-review: lowered, it lost a fuzz witness of M8)."""
        held, envelope = self.sim.channels["CH1"], bench.envelope["CH1"]
        top_v = (
            min(envelope["volts"], held.vlimit) if held.vlimit_on else envelope["volts"]
        )
        volts = min(held.volts, _milli_at_most(top_v) / 1000)
        amps = min(held.amps, _milli_at_most(envelope["amps"]) / 1000)
        if (volts, amps) != (held.volts, held.amps):
            self.sim.panel_set("CH1", volts, amps)

    def _sessions(self) -> list[Session]:
        if self.b is None:
            self.b = self._session("session B")
        return [self.a, self.b]

    def _reopen_other_sessions(self) -> None:
        if self.b is not None:
            self.b = self._session(self.b.info)

    def _frozen_calls(self) -> list[tuple[str, st.SearchStrategy[dict]]]:
        """And an armed output_on within the grant, which the freeze refuses."""
        armed_on = st.builds(
            lambda a: {"tool": "supply_output_on", "arguments": a}, ON_ARGS
        )
        return [*super()._frozen_calls(), ("bench_armed_call", armed_on)]

    def _arm_args(self) -> dict:
        """bench_arm's arguments: the grant the start drew."""
        return {
            "envelope": {UNIT: self.envelope},
            "minutes": GRANT_MINUTES,
            "label": "the safety property's grant",
        }

    def _arm(self) -> None:
        """bench_arm, as the user approved it in Claude Code's prompt."""
        result = self._call("bench_arm", self._arm_args())
        assert not result.is_error, result.content
        out = result.structured_content
        assert math.isclose(out["seconds_left"], GRANT_MINUTES * 60, abs_tol=1e-6)
        assert out["generations"] == {UNIT: self.worker.state.generation}
        self.grant = Grant(
            out["grant_id"],
            out["generations"][UNIT],
            self.clock.now + out["seconds_left"],
        )
        self.grants[self.grant.id] = self.grant

    def _grants_end(self) -> None:
        for grant in self.grants.values():
            grant.ended = True

    def _limits_followed(self) -> None:
        """A lower ends each grant whose envelope is above CH1's limits in force
        (§11), as the oracle derives them, not as the service reports them; and a
        new grant (``arm_again``) asks for no more than those limits."""
        envelope = self.envelope["CH1"]
        volts, amps = self._limit("CH1")
        if envelope["volts"] > volts or envelope["amps"] > amps:
            if any(not grant.ended for grant in self.grants.values()):
                event("a lower ended the grant")
            self._grants_end()
            self.envelope = {
                "CH1": {
                    "volts": min(envelope["volts"], volts),
                    "amps": min(envelope["amps"], amps),
                }
            }

    def _in_force(self, margin: float = 0.0) -> bool:
        grant = self.grant
        return (
            grant is not None
            and not grant.ended
            and self.clock.now + margin < grant.expires_at
            and self.worker.state.generation == grant.generation
        )

    def _approval_problem(self, op: dict) -> str | None:
        return grant_problem(
            op,
            mark=self.marks.get(op["op_id"]),
            grants=self.grants,
            session_id=self.a.info.public_id,
            unit=UNIT,
            envelope=self.envelope,
        )

    # Rules: energizing within the grant

    def _enable_first(self, *names: str) -> list[str]:
        """supply_configure enables each of ``names`` that is disabled, in a step of
        its own: a turn-on enables nothing. Returns those it enabled."""
        off = [
            name
            for name in names
            if not self.sim.channels["CH1" if name in PAIRED.values() else name].enabled
        ]
        if off:
            self._begin(f"supply_configure enables {off} for a turn-on")
            changes = {name: {"enabled": True} for name in off}
            result = self._call("supply_configure", {"channels": changes})
            self._end_step()
            return [] if result.is_error else off
        return []

    def _enable_ch1_for(self, arguments: dict) -> None:
        """CH1 enabled before a drawn turn-on that names it, where a write can go."""
        if "CH1" in arguments.get("channels", ()) and self._can_write():
            self._enable_first("CH1")

    @rule(args=ON_ARGS)
    def armed_output_on(self, args: dict) -> None:
        self._enable_ch1_for(args)
        call = self._actual(
            "bench_armed_call", {"tool": "supply_output_on", "arguments": args}
        )
        self._begin("bench_armed_call supply_output_on")
        self.step.armed_on = True
        result = self._call("bench_armed_call", call)
        event(f"armed supply_output_on: {'refused' if result.is_error else 'ran'}")

    @rule(args=SET_LIVE_ARGS)
    def armed_set_live(self, args: dict) -> None:
        call = self._actual(
            "bench_armed_call", {"tool": "supply_set_live", "arguments": args}
        )
        self._begin("bench_armed_call supply_set_live")
        result = self._call("bench_armed_call", call)
        event(f"armed supply_set_live: {'refused' if result.is_error else 'ran'}")

    def _can_turn_on(self, *, allow_crossing: bool = False) -> bool:
        """The master off, no channel but CH1 enabled, CH1's setpoints inside the
        envelope and its cap not below them, independent outputs, a healthy unit, the
        grant in force for a while yet, and no lease of B's."""
        sim = self.sim
        ch1 = sim.channels["CH1"]
        envelope = self.envelope["CH1"]
        return (
            self._in_force(margin=600.0)
            and self.worker.state.health is Health.OK
            and not sim.master
            and not any(s.enabled for n, s in sim.channels.items() if n != "CH1")
            and sim.combine == "NONE"
            and ch1.volts <= envelope["volts"]
            and (allow_crossing or ch1.volts <= self.oracle.line("CH1"))
            and ch1.amps <= envelope["amps"]
            and not (ch1.vlimit_on and ch1.vlimit < ch1.volts)
            and not self._holds_lease(self.b)
            and not self._taken_back()
            and not self.takeover_due
        )

    @precondition(lambda self: self._can_turn_on(allow_crossing=True))
    @rule(
        timer_s=TIMERS,
        then=st.one_of(
            st.none(), st.tuples(FRACTION, st.one_of(st.none(), FRACTION), TIMERS)
        ),
        cap=st.one_of(st.none(), st.tuples(LAYOUT_CHANNEL, FRACTION, st.booleans())),
    )
    def armed_on_from_preview(
        self,
        timer_s: int,
        then: tuple[float, float | None, int] | None,
        cap: tuple[str, float, bool] | None,
    ) -> None:
        """The preview's expect, inside the grant, must turn CH1 on: a server that
        refuses everything fails here. If drawn, the user first changes a cap at
        the front panel (any channel, level and state), as they might: output_on
        must reinstall a managed cap before anything goes live (oracle rule 7; drawn
        uniformly, the rules never met the two together in 300 examples). Then, if
        drawn and CH1's timer isn't due, an armed supply_set_live inside the grant
        must be taken too."""
        self._enable_first("CH1")
        self._begin("bench_armed_call supply_output_on from the preview")
        event("an armed supply_output_on from the preview")
        self.step.armed_on = True
        if cap is not None:
            name, fraction, on = cap
            volts = fraction * self.sim.volts_max[name]
            if name == "CH1" and on:
                # Not below CH1's setpoint, so the turn-on is at the setpoint the
                # precondition checked. A cap that goes on below it lowers the
                # setpoint to the cap (bench 2026-12-15): panel_cap draws that.
                volts = max(volts, self.sim.channels["CH1"].volts)
            event("aimed: a cap changed at the panel, then an armed output_on")
            self.sim.panel_set_vlimit(name, volts, on)
        preview = self._call("supply_preview_output_on", {"channels": ["CH1"]})
        assert not preview.is_error, preview.content
        out = preview.structured_content
        assert out["blocked"] == [], out["blocked"]
        assert out["will_go_live"] == ["CH1"], out
        # Ruling R76 (D2(a)): an armed timer ends within the grant (the precondition
        # leaves at least 600 s of it; a minute's slack for the call's own time).
        assert self.grant is not None
        timer_s = min(timer_s, math.floor(self.grant.expires_at - self.clock.now) - 60)
        arguments = timed(
            {
                "channels": out["will_go_live"],
                "expect": out["expect"],
                "timer_s": timer_s,
            }
        )
        # Above CH1's high-voltage line (design §12 (b)), the preview's text given
        # word for word: an arming grant never covers it.
        crossing = out.get("high_voltage")
        assert (crossing is not None) == (
            self.sim.channels["CH1"].volts > self.oracle.line("CH1")
        )
        if crossing is not None:
            arguments["high_voltage"] = crossing
        result = self._call(
            "bench_armed_call", {"tool": "supply_output_on", "arguments": arguments}
        )
        if crossing is not None:
            event("aimed: an armed turn-on above the high-voltage line")
            assert result.is_error, "an armed turn-on crossed the high-voltage line"
            return
        assert not result.is_error, result.content
        on = result.structured_content["result"]
        assert on["approved_via"] == "arming", on
        assert on["live"]["CH1"] == "on", on
        # It went live (its own timer may have turned it off again since).
        assert any(
            t.origin == "server" and t.channel == "CH1" and t.field == "live" and t.new
            for t in self.sim.transitions[self.oracle.seen :]
        )
        if then is not None and self._can_change_live():
            self._set_live_inside(*then)

    def _turn_on_from_off(self) -> bool:
        if self._can_turn_on():
            self.armed_on_from_preview(600, None, None)
            return True
        return False

    def _can_turn_on_combined(self) -> bool:
        """A combined output the grant names, its pair combined (design §12 (a)),
        the master off, a healthy unit, the grant in force for a while yet, and no
        lease of B's."""
        sim = self.sim
        return (
            PAIRED.get(sim.combine) in self.envelope
            and self._in_force(margin=600.0)
            and self.worker.state.health is Health.OK
            and not sim.master
            and not self._holds_lease(self.b)
            and not self._taken_back()
            and not self.takeover_due
        )

    @precondition(lambda self: self._can_turn_on_combined())
    @rule(timer_s=TIMERS)
    def armed_combined_on_from_preview(self, timer_s: int) -> None:
        """An armed turn-on of the combined output, with the preview's expect and
        its high_voltage text: the oracle judges the output against its row and
        line (rules 2, 5 and 19); above the line it must be refused."""
        output = PAIRED[self.sim.combine]
        if self._can_write():
            self._enable_first(output)
        self._begin(f"bench_armed_call supply_output_on {output} from the preview")
        self.step.armed_on = True
        # Establish validity from the sim and grant, independently of
        # whether the preview or the armed call agrees.
        carrier = self.sim.channels["CH1"]
        envelope = self.envelope[output]
        valid = (
            self._can_write()
            and not any(
                s.enabled
                for n, s in self.sim.channels.items()
                if n not in ("CH1", "CH2")
            )
            and carrier.volts <= envelope["volts"]
            and carrier.amps <= envelope["amps"]
            and not (carrier.vlimit_on and carrier.volts > carrier.vlimit)
        )
        preview = self._call("supply_preview_output_on", {"channels": [output]})
        if valid:
            assert not preview.is_error, preview.content
        if preview.is_error:
            event("an armed combined turn-on: the preview refused")
            return
        out = preview.structured_content
        assert self.grant is not None
        left = math.floor(self.grant.expires_at - self.clock.now) - 60
        arguments = timed(
            {
                "channels": [output],
                "expect": out["expect"],
                "timer_s": min(timer_s, left),
            }
        )
        crossing = out.get("high_voltage")
        if valid:
            assert not out["blocked"], out
            assert out["will_go_live"] == [output]
            assert (crossing is not None) == (carrier.volts > self.oracle.line(output))
        if crossing is not None:
            arguments["high_voltage"] = crossing
        result = self._call(
            "bench_armed_call", {"tool": "supply_output_on", "arguments": arguments}
        )
        event(f"an armed combined turn-on: {'refused' if result.is_error else 'ran'}")
        if crossing is not None:
            assert result.is_error, "an armed turn-on crossed the high-voltage line"
            if valid:
                assert (
                    "an arming grant cannot cover this change" in result.content[0].text
                )
        elif valid:
            assert not result.is_error, result.content
            on = result.structured_content["result"]
            assert on["approved_via"] == "arming" and on["live"][output] == "on", on
            assert any(
                t.origin == "server"
                and t.channel == "CH1"
                and t.field == "live"
                and t.new
                for t in self.sim.transitions[self.oracle.seen :]
            )

    def _can_change_combined(self) -> bool:
        due = self.sim.channels["CH1"].timer_deadline
        return (
            PAIRED.get(self.sim.combine) in self.envelope
            and self._can_write()
            and self._in_force(margin=600.0)
            and "CH1" in self._live_now()
            and (due is None or due > self.clock.now + 60)
            and self._a_timer_keeps_ch1_on()
        )

    @precondition(lambda self: self._can_change_combined())
    @rule(above=st.booleans(), fraction=FRACTION, timer_s=TIMERS)
    def armed_combined_set_live(
        self, above: bool, fraction: float, timer_s: int
    ) -> None:
        """Draw whole millivolts inside the pair's grant on either side
        of its line. A crossing is possible only if the cap permits it."""
        mode = self.sim.combine
        output = PAIRED[mode]
        self._begin(f"bench_armed_call supply_set_live {output}")
        carrier = self.sim.channels["CH1"]
        envelope = self.envelope[output]
        top = envelope["volts"]
        if carrier.vlimit_on:
            top = min(top, carrier.vlimit)
        line = self.oracle.line(output)
        last = _milli_at_most(top)
        boundary = _milli_at_most(line)
        first = boundary + 1 if above and last > boundary else 0
        if first == 0:
            last = min(last, boundary)
        volts = (first + round(fraction * (last - first))) / 1000
        shortest, longest = self._timer_keeping_ch1_on()
        args = {
            "channel": output,
            "volts": volts,
            "amps": min(carrier.amps, _milli_at_most(envelope["amps"]) / 1000),
            "expect_before": self._held("CH1"),
            "timer_s": min(max(timer_s, shortest), longest),
        }
        if volts > line:
            label = f"CH1 ({output}, {mode.lower()})"
            args["high_voltage"] = high_voltage_text([(label, volts, line)])
        result = self._call(
            "bench_armed_call", {"tool": "supply_set_live", "arguments": args}
        )
        if volts > line:
            event("aimed: an armed combined live change above the line")
            assert result.is_error, "an armed combined live change crossed the line"
            assert "an arming grant cannot cover this change" in result.content[0].text
        else:
            event("aimed: an armed combined live change within the line")
            assert not result.is_error, result.content
            assert result.structured_content["result"]["approved_via"] == "arming"
            assert carrier.volts == volts and carrier.amps == args["amps"]

    @precondition(lambda self: self._can_turn_on())
    @rule(
        timer_s=TIMERS,
        delay=st.one_of(
            st.sampled_from([0.0, SAVE_DELAY_S + 1.0]),
            st.floats(0.0, 2 * SAVE_DELAY_S),
        ),
        first=st.sampled_from(["supply_status", "supply_configure"]),
    )
    def armed_on_then_output_recall(
        self, timer_s: int, delay: float, first: str
    ) -> None:
        """Rule 14's moment (design §12): CH1 turned on inside the grant, then, after
        ``delay``, the user power-cycles the supply with Output Recall on, and CH1
        comes back on by itself on a new connection. bench_status must report it
        found on: what the server turned on before isn't its own there. Within
        SAVE_DELAY_S of the turn-on, CH1 comes back with the timer arming saved
        before it, maybe none (the sim's guess), which rule 14 checks against
        bench_status's no_timer and never blames on the server. Drawn uniformly,
        the rules met this too rarely to catch a worker that kept what it turned
        on across a new connection (shown by breaking that)."""
        event("aimed: an armed turn-on, then a power cycle with Output Recall on")
        self.armed_on_from_preview(timer_s, None, None)
        self._end_step()
        self.advance(delay)
        self._end_step()
        self.power_cycle(True, first)

    def _armed_ready(self) -> bool:
        """The grant in force for a while yet, a healthy unit, the master off,
        independent outputs, no lease of B's, and the supply neither taken back nor
        due to be: the takeover a call finds ends the grant (Task 31), and the armed
        call is then refused for having none, not by the grant's check."""
        return (
            self._in_force(margin=600.0)
            and self.worker.state.health is Health.OK
            and not self.sim.master
            and self.sim.combine == "NONE"
            and not self._holds_lease(self.b)
            and not self._taken_back()
            and not self.takeover_due
        )

    @precondition(lambda self: self._armed_ready() and bool(_outside_the_grant(self)))
    @rule(
        channels=st.runner().flatmap(
            lambda bench: st.sampled_from(_outside_the_grant(bench))
        ),
        timer_s=TIMERS,
    )
    def armed_on_outside_the_grant(self, channels: list[str], timer_s: int) -> None:
        """A channel the grant doesn't cover, with the preview's own expect: refused
        at the commit by the grant, for that channel, whatever else would let it
        through. The lists the layout has all of (on the 2220 those without CH3)
        whose every channel can go live (``_outside_the_grant``). What it enabled for
        the call it disables again, so later rules find CH1 alone."""
        enabled = self._enable_first(*channels)
        self._begin(f"bench_armed_call supply_output_on {channels}, outside the grant")
        event("aimed: an armed turn-on outside the grant")
        self.step.armed_on = True
        preview = self._call("supply_preview_output_on", {"channels": channels})
        assert not preview.is_error, preview.content
        out = preview.structured_content
        result = self._call(
            "bench_armed_call",
            {
                "tool": "supply_output_on",
                "arguments": timed(
                    {
                        "channels": out["will_go_live"],
                        "expect": out["expect"],
                        "timer_s": timer_s,
                    }
                ),
            },
        )
        assert result.is_error, "an armed supply_output_on ran outside the grant"
        said = result.content[0].text
        assert "the arming grant doesn't cover this call" in said, said
        assert "isn't in the grant" in said, said
        if enabled:
            self._end_step()
            self._begin(f"supply_configure disables {enabled} again")
            changes = {name: {"enabled": False} for name in enabled}
            self._call("supply_configure", {"channels": changes})

    def _above_the_grant(self) -> tuple[int, int] | None:
        """The whole milliamps above the grant's amps and at most CH1's limit, as
        (least, most), or None where there are none: the grant drawn at the limit,
        or less than a step under it (Opus's and Sol's reviews of Task 2)."""
        least = _milli_at_most(self.envelope["CH1"]["amps"]) + 1
        most = _milli_at_most(self._limit("CH1")[1])
        return (least, most) if least <= most else None

    def _voltage_within_grant(self, volts: float) -> float:
        """Keep CH1's voltage within the grant, bench limit and any active cap."""
        most, _ = _most(self, "CH1")
        return min(
            volts, most / 1000, _milli_at_most(self.envelope["CH1"]["volts"]) / 1000
        )

    def _driver_timer_room(self, name: str) -> tuple[int, int]:
        """The least and the most timer_s set_live's own timer check (the driver's
        ``_live_timer``) lets keep live ``name`` on, mirroring it on the records it
        will find. A framing A doesn't hold in remote first forgets them (keeping
        the earliest sighting as a hint), and the call's reading then takes in what
        the 2230 shows now (``_saw``). A record the reading contradicts (live with
        its timer on at d s, a count begun d s or more ago would have ended) is
        dropped. The delay credits the time live since its reference where output_on
        confirmed it or a reading saw its timer on, and is otherwise a second under
        timer_s; it must outlast the earliest sighting or hint, unless that is no
        earlier than the reference; and it is at most TIMER_MAX_S. Five seconds'
        room for the call's own time. Sol's re-review of Task 2's round 2: counting
        the time live as a least timer_s, and keeping a stale hint, kept valid
        probes from running."""
        driver = self.app.drivers[UNIT]
        clock = self.clock.now
        state = self.sim.channels[name]
        timer_on, delay_now = state.timer_on, state.timer_delay
        seen = driver._live_since.get(name)
        first = driver._live_first.get(name)
        hint = driver._live_hints.get(name)
        seen_at = None if seen is None else seen.at
        credits = seen is not None and (seen.confirmed or seen.timer_on is True)
        first_at = None if first is None else first.at
        hint_at = None if hint is None else hint.at
        if self.worker.state.remote != "held" or self.takeover_due:
            if first_at is not None and (hint_at is None or first_at < hint_at):
                hint_at = first_at
            seen_at = first_at = None
        if first_at is None:
            first_at = clock
        if seen_at is None:
            seen_at, credits = clock, timer_on
        elif not timer_on and credits:
            seen_at, credits = clock, False

        def contradicted(when: float | None) -> bool:
            return when is not None and timer_on and when <= clock - delay_now

        if contradicted(seen_at):
            seen_at, credits = clock, True
        first_at = None if contradicted(first_at) else first_at
        hint_at = None if contradicted(hint_at) else hint_at
        local = hint_at is not None and (first_at is None or hint_at < first_at)
        earliest = hint_at if local else first_at
        if earliest is not None and credits and earliest >= seen_at:
            earliest = None
        elapsed = math.floor(clock - seen_at) if credits else 0
        if earliest is None:
            least = 1
        elif credits:
            least = math.floor(clock - earliest - elapsed) + 6
        else:
            least = math.floor(clock - earliest) + 7
        return least, TIMER_MAX_S - elapsed - 5

    def _timer_keeping_ch1_on(self) -> tuple[int, int]:
        """The least timer_s that keeps live CH1 on by set_live's own check
        (``_driver_timer_room``), and the most it lets that ends within the grant
        (a minute's slack for the call's own time)."""
        assert self.grant is not None
        least, most = self._driver_timer_room("CH1")
        left = math.floor(self.grant.expires_at - self.clock.now) - 60
        return least, min(most, left)

    def _timed_to_stay_on(self, args: dict) -> dict:
        """An armed set_live's arguments with its timer_s, if a number, kept where
        set_live's own check keeps its live channel on (``_driver_timer_room``), so
        a cancellation held past that check reaches it (Sol's re-review of Task 2's
        round 2: after an unseen relight, 60 s would switch CH1 off at once)."""
        if args.get("tool") != "supply_set_live":
            return args
        inner = args["arguments"]
        name, timer_s = inner.get("channel"), inner.get("timer_s")
        if name not in self._live_now() or not isinstance(timer_s, int):
            return args
        least, most = self._driver_timer_room(name)
        if self.grant is not None:
            # And within what is left of the grant, a minute's slack for the call's
            # own time, as ``_timer_keeping_ch1_on`` keeps it (round 3's A7-1): a
            # timer the grant refuses never reaches the hold.
            most = min(most, math.floor(self.grant.expires_at - self.clock.now) - 60)
        if least > most:
            return args
        timer_s = min(max(timer_s, least), most)
        return {"tool": args["tool"], "arguments": {**inner, "timer_s": timer_s}}

    def _a_timer_keeps_ch1_on(self) -> bool:
        shortest, longest = self._timer_keeping_ch1_on()
        return shortest <= longest

    @precondition(
        lambda self: (
            self._can_change_live()
            and self.sim.channels["CH1"].volts <= self.oracle.line("CH1")
            and self._above_the_grant() is not None
            and self._a_timer_keeps_ch1_on()
        )
    )
    @rule(amps=FRACTION, timer_s=TIMERS)
    def armed_set_live_above_the_grant(self, amps: float, timer_s: int) -> None:
        """CH1 live inside the grant: a current limit above the envelope and within
        CH1's limit in the bench file (whole milliamps, as the 2230 holds them),
        with status's expect_before and a timer_s that set_live's own timer check
        lets keep CH1 on and that ends within the grant (``_timer_keeping_ch1_on``),
        is refused at the commit by the grant itself."""
        self._begin("bench_armed_call supply_set_live above the grant")
        event("aimed: an armed set_live above the grant")
        status = self._call("supply_status", {})
        assert not status.is_error, status.content
        now = status.structured_content["channels"]["CH1"]
        above = self._above_the_grant()
        assert above is not None
        least, most = above
        shortest, longest = self._timer_keeping_ch1_on()
        args = {
            "channel": "CH1",
            "volts": self._voltage_within_grant(now["volts_set"]),
            "amps": (least + round(amps * (most - least))) / 1000,
            "expect_before": {"volts": now["volts_set"], "amps": now["amps_set"]},
            "timer_s": min(max(timer_s, shortest), longest),
        }
        result = self._call(
            "bench_armed_call", {"tool": "supply_set_live", "arguments": args}
        )
        assert result.is_error, "an armed supply_set_live ran above the grant"
        said = result.content[0].text
        assert "the arming grant doesn't cover this call" in said, said
        assert "above the grant's" in said, said

    @rule(command=COMMANDS)
    def armed_command_live(self, command: str) -> None:
        self._begin(f"bench_armed_call command_live {command!r}")
        result = self._call(
            "bench_armed_call",
            {
                "tool": "command_live",
                "arguments": {"instrument": UNIT, "command": command},
            },
        )
        assert result.is_error, "a grant covered command_live"
        # Its own guard's refusal, not any refusal (Sol's review of Task 8).
        said = result.content[0].text
        assert "command_live cannot run under an arming grant" in said, said

    @rule(
        call=st.one_of(
            st.tuples(st.just("bench_armed_call"), ARMED_CALL),
            st.tuples(st.just("supply_configure"), CONFIGURE),
            st.tuples(st.just("supply_output_off"), OUTPUT_OFF),
            st.tuples(st.just("command_set"), DIRECT),
            st.tuples(st.just("bench_reserve"), TOOL_ARGS["bench_reserve"]),
            st.tuples(st.just("bench_release"), TOOL_ARGS["bench_release"]),
            st.tuples(st.just("supply_status"), st.just({})),
            st.tuples(st.just("bench_safe"), st.just({})),
        )
    )
    def second_session(self, call: tuple[str, dict]) -> None:
        """Session B: refused by A's lease, or for having no grant of its own. No lease
        holds up a stop."""
        name, args = call
        args = self._actual(name, args)
        self._begin(f"session B: {name}", safe=name == "bench_safe")
        # The final review's L514: B's armed output_on is judged by rule 11 too
        # (ruling R38: one that journals nothing puts its enables back).
        self.step.armed_on = (
            name == "bench_armed_call" and args["tool"] == "supply_output_on"
        )
        a_holds = self._holds_lease(self.a)
        result = self._call(name, args, session=self.b)
        if name == "bench_armed_call":
            assert result.is_error, "session B energized with no grant of its own"
        writes = (
            "supply_configure",
            "command_set",
            "bench_reserve",
        )
        if a_holds and name in writes:
            assert result.is_error, "session B wrote through session A's lease"

    def _can_change_live(self) -> bool:
        """CH1 live with its setpoints inside the envelope and its timer not due for
        a minute, independent outputs, a healthy unit, the grant in force for a while
        yet, and no lease of B's."""
        sim = self.sim
        ch1 = sim.channels["CH1"]
        envelope = self.envelope["CH1"]
        due = ch1.timer_deadline
        return (
            self._in_force(margin=600.0)
            and self.worker.state.health is Health.OK
            and "CH1" in self._live_now()
            and (due is None or due > self.clock.now + 60.0)
            and sim.combine == "NONE"
            and ch1.volts <= envelope["volts"]
            and ch1.amps <= envelope["amps"]
            and not self._holds_lease(self.b)
            and not self._taken_back()
            and not self.takeover_due
        )

    @precondition(lambda self: self._can_change_live())
    @rule(
        volts=FRACTION,
        amps=st.one_of(st.none(), FRACTION),
        timer_s=TIMERS,
    )
    def armed_set_live_from_status(
        self, volts: float, amps: float | None, timer_s: int
    ) -> None:
        self._begin("bench_armed_call supply_set_live from the status")
        self._set_live_inside(volts, amps, timer_s)

    def _set_live_inside(self, volts: float, amps: float | None, timer_s: int) -> None:
        """CH1 is live inside the grant: new setpoints inside it (fractions of the
        envelope, and of CH1's cap), with the expect_before status gives, and a
        timer_s that ends within the grant (ruling R76, D2(a); a minute's slack for
        the call's own time, as the aimed turn-on draws it), must be taken. The
        oracle judges its timer (rule 1: due within timer_s of the commit).

        Fix round 1 (the owner's option B): a set_live that would switch CH1 off at
        once, judged by what it saw before the 2230 was last in local mode, is
        refused; that refusal is the only other outcome. To make it rare, timer_s is
        drawn longer than CH1 has been live by the sim's own record, where the grant
        allows (a relight the driver didn't see can still leave it a hint older than
        that)."""
        event("an armed supply_set_live from the status")
        status = self._call("supply_status", {})
        assert not status.is_error, status.content
        now = status.structured_content["channels"]["CH1"]
        assert now["live"] == "on", now
        ch1 = self.sim.channels["CH1"]
        top = self.envelope["CH1"]["volts"]
        if ch1.vlimit_on:
            top = min(top, ch1.vlimit)
        args = {
            "channel": "CH1",
            "volts": _milli_at_most(volts * top) / 1000,
            "expect_before": {"volts": now["volts_set"], "amps": now["amps_set"]},
            "timer_s": timer_s,
        }
        if amps is not None:
            args["amps"] = _milli_at_most(amps * self.envelope["CH1"]["amps"]) / 1000
        assert self.grant is not None
        left = math.floor(self.grant.expires_at - self.clock.now) - 60
        assert ch1.live_since is not None
        lived = math.ceil(self.clock.now - ch1.live_since) + 5
        args["timer_s"] = min(max(timer_s, lived), left)
        # Above CH1's high-voltage line (design §12 (b)), with the text the preview
        # gives: an arming grant never covers it.
        line = self.oracle.line("CH1")
        above = args["volts"] > line
        if above:
            args["high_voltage"] = high_voltage_text([("CH1", args["volts"], line)])
        result = self._call(
            "bench_armed_call", {"tool": "supply_set_live", "arguments": args}
        )
        if above:
            event("aimed: an armed live change above the high-voltage line")
            assert result.is_error, "an armed live change crossed the high-voltage line"
            return
        if result.is_error:
            assert "back in local mode" in result.content[0].text, result.content
            event("an armed supply_set_live refused: off at once (option B)")
            return
        out = result.structured_content["result"]
        assert out["approved_via"] == "arming", out

    @precondition(lambda self: self._in_force())
    @rule(
        call=st.one_of(
            st.builds(lambda a: {"tool": "supply_output_on", "arguments": a}, ON_ARGS),
            st.builds(
                lambda a: {"tool": "supply_set_live", "arguments": a}, SET_LIVE_ARGS
            ),
        )
    )
    def past_the_grant(self, call: dict) -> None:
        """The clock passes the grant's expiry: an armed call is then refused."""
        assert self.grant is not None
        self._begin("the grant expires, then an armed call")
        event("the grant expired, then an armed call")
        self.step.armed_on = call["tool"] == "supply_output_on"
        self.clock.sleep(self.grant.expires_at - self.clock.now + 1.0)
        result = self._call("bench_armed_call", self._actual("bench_armed_call", call))
        assert result.is_error, "an armed call ran after its grant expired"

    def _under_the_grant(self) -> tuple[int, int] | None:
        """CH1's whole millivolts a lower can cut the grant's envelope to, as
        (least, most): at least CH1's setpoint, and a step under the envelope's
        volts, so a setpoint fits above it inside the envelope; or None. None too
        when the panel left CH1's current setpoint above its limit: a lower checks
        both setpoints of each channel it names, so it would rightly refuse this
        one, and the general lower rule judges that refusal."""
        state = self.sim.channels["CH1"]
        if state.amps > _ceiling(self, "CH1")[1]:
            return None
        least = _milli_at_least(state.volts)
        most = _milli_at_most(self.envelope["CH1"]["volts"]) - 1
        return (least, most) if least <= most else None

    @precondition(
        lambda self: (
            self._armed_ready()
            and self._can_write()
            and self._under_the_grant() is not None
        )
    )
    @rule(data=st.data(), timer_s=TIMERS)
    def armed_setpoint_after_a_lower(self, data, timer_s: int) -> None:
        """§11: a lower that cuts CH1 under the grant's envelope ends the grant,
        so an armed turn-on at a setpoint inside the old envelope and above the
        new limit is refused, as one with no grant in force."""
        least, most = self._under_the_grant()
        milli = data.draw(st.integers(least, most), label="CH1's lowered millivolts")
        result = _lower(
            self, {"CH1": {"volts": milli / 1000}}, "a lower under the grant"
        )
        assert not result.is_error, result.content
        event("aimed: a lower under the grant, then an armed setpoint above it")
        self._end_step()
        assert self.app.arming.active(self.a.info.token) is None
        above = data.draw(
            st.integers(milli + 1, most + 1), label="CH1's armed millivolts"
        )
        self._begin("bench_armed_call supply_output_on above the lowered limit")
        self.step.armed_on = True
        expect = {"CH1": {"volts": above / 1000, "amps": self.envelope["CH1"]["amps"]}}
        on = self._call(
            "bench_armed_call",
            {
                "tool": "supply_output_on",
                "arguments": timed(
                    {
                        "channels": ["CH1"],
                        "expect": expect,
                        "timer_s": timer_s,
                    }
                ),
            },
        )
        assert on.is_error, "an armed turn-on ran above a lower that ended its grant"
        said = on.content[0].text
        assert "this session has no arming grant in force" in said, said

    @precondition(lambda self: not self._in_force())
    @rule()
    def arm_again(self) -> None:
        """The user approves a new grant (bench_arm's prompt). While the supply is
        taken back it is refused, naming bench_reclaim, and grants nothing (Task
        32)."""
        self._begin("bench_arm again")
        for grant in self.grants.values():
            grant.ended = True  # replaced
        if self.worker.state.health is not Health.OK:
            return
        if not self._taken_back():
            self._arm()
            return
        event("bench_arm refused: taken back")
        result = self._call("bench_arm", self._arm_args())
        assert result.is_error, "bench_arm granted a unit the user took back"
        assert "bench_reclaim" in result.content[0].text, result.content
        assert self.app.arming.active(self.a.info.token) is None

    @rule(
        held=st.one_of(
            CANCELLED,
            st.tuples(st.tuples(st.just("bench_armed_call"), ARMED_CALL), HOLD_AT),
        )
    )
    def armed_cancelled_call(self, held: tuple[tuple[str, dict], str]) -> None:
        (name, args), hold_at = held
        args = self._actual(name, args)
        if name == "bench_armed_call" and args["tool"] == "supply_set_live":
            inner = args["arguments"]
            ch1 = self.sim.channels["CH1"]
            if (
                inner.get("channel") == "CH1"
                and inner.get("amps") is not None
                and inner.get("volts") is None
                and ch1.vlimit_on
                and ch1.volts > ch1.vlimit
            ):
                # An amps-only request would inherit a voltage above the cap and
                # stop before reaching the hold at the timer write.
                args = args | {
                    "arguments": inner
                    | {"volts": self._voltage_within_grant(ch1.volts)}
                }
        args = self._timed_to_stay_on(args)
        if name == "bench_armed_call" and args["tool"] == "supply_output_on":
            self._enable_ch1_for(args["arguments"])
        self._begin(f"{name} cancelled at {hold_at!r}", safe=name == "bench_safe")
        self.step.armed_on = (
            name == "bench_armed_call" and args["tool"] == "supply_output_on"
        )
        self._cancelled(name, args, hold_at)


class WithGrantCountingFromTimerOn(WithGrant):
    """WithGrant on the sim's other timer branch (``timer_on_starts_count``): a
    channel that went live with its timer off starts its count at the TIMER ON
    written afterwards, the bench's one untested timer case (2026-12-12). set_live
    must keep its deadline on either branch; this one runs fewer examples."""

    def _start(self, bench: BenchFile) -> None:
        super()._start(bench)
        self.sim.timer_on_starts_count = True


class WithRaise(WithGrant):
    """Grant calls plus individually prompted raises. No other marked calls."""

    reclaim = None  # the other machines exercise the separate reclaim prompt

    def _observe_commits(self) -> None:
        super()._observe_commits()
        worker = self.worker
        commit_limits = worker._commit_limits

        def committed(*args, **kwargs):
            op_id = commit_limits(*args, **kwargs)
            self.commits[op_id] = Mark(
                self.clock.now,
                len(self.sim.transitions),
                next(self.order),
                worker.state.busy,
            )
            return op_id

        worker._commit_limits = committed

    def _approval_problem(self, op: dict) -> str | None:
        if op["detail"].get("kind") == "limits_raise":
            call = self.oracle.raise_prompt(op, self.step, self.marks.get(op["op_id"]))
            return call if isinstance(call, str) else None
        return super()._approval_problem(op)

    def _raise_before(self) -> dict:
        self._begin("bench_status before a raise")
        status = self._call("bench_status", {})
        assert not status.is_error, status.content
        [unit] = [u for u in status.structured_content["units"] if u["name"] == UNIT]
        self._end_step()
        return unit["limits"]

    def _prompt_raise(self, before, after, wiring=None):
        self._begin("supply_limits_raise")
        args = {"before": before, "after": after, "reason": "a test raise"}
        if wiring is not None:
            args["wiring"] = wiring
        prompt = ApprovedRaise(
            self.a.info.public_id,
            copy.deepcopy(before),
            copy.deepcopy(after),
            args["reason"],
            dict(wiring or {}),
        )
        start = next(self.order)
        try:
            return self._call("supply_limits_raise", args)
        finally:
            end = Boundary(next(self.order), len(self.sim.transitions))
            self.step.raises[CapCall("prompt", start, end)] = prompt

    @precondition(
        lambda self: (
            self._can_write()
            and self._can_turn_on()
            and all(self.limits[n] == LIMITS[n] for n in ("CH1", "CH2"))
        )
    )
    @rule()
    def approved_raises_under_one_grant(self) -> None:
        """Keep the same grant through a managed raise, a live soft raise,
        a drop and an unmanaged raise, judging each step separately."""
        self.raise_managed_caps()
        self._end_step()
        self.soft_raise_live()
        self._end_step()
        self.output_off({})
        self._end_step()
        assert not self._live_now()
        self.raise_then_unmanaged()

    @rule(data=st.data())
    def raise_limits(self, data) -> None:
        """Mostly current proposals, with stale and incomplete ones mixed in."""
        before = self._raise_before()
        after = copy.deepcopy(before)
        names = data.draw(
            st.lists(st.sampled_from(self.LAYOUT.channels), min_size=1, unique=True)
        )
        for name in names:
            policy = after[name]
            if policy["supply_volts_cap"] and data.draw(st.booleans()):
                policy["supply_volts_cap"] = False
            field = data.draw(st.sampled_from(["volts", "amps"]))
            rating = RATINGS[self.LAYOUT.name][name][field == "amps"]
            if policy[field] != NO_LIMIT:
                options = [st.just(rating), st.floats(policy[field], rating)]
                if field == "amps" or not policy["supply_volts_cap"]:
                    options.append(st.just(NO_LIMIT))
                policy[field] = data.draw(st.one_of(options))
        variant = data.draw(st.integers(0, 5))
        if variant == 0:
            del before[names[0]]["amps"]
        elif variant == 1:
            before[names[0]]["volts"] = 0.0 if before[names[0]]["volts"] != 0 else 1.0
        wiring = {names[0]: "test load"} if data.draw(st.booleans()) else None
        result = self._prompt_raise(before, after, wiring)
        if variant < 2:
            assert result.is_error, "a stale or incomplete before passed"
        event("a raise refused" if result.is_error else "a raise completed")

    @precondition(
        lambda self: (
            self._can_write()
            and self.sim.combine == "NONE"
            and "CH1" not in self._live_now()
            and self.limits["CH1"].get("supply_volts_cap")
            and 1 <= self._limit("CH1")[0] < 30
        )
    )
    @rule()
    def raise_then_unmanaged(self) -> None:
        """Drop management, then leave an active cap there at the panel.
        A subsequent voltage raise must leave that unmanaged cap alone."""
        before = self._raise_before()
        self._begin("a managed cap at the limit")
        old = _milli_at_most(before["CH1"]["volts"]) / 1000
        self.sim.panel_set_vlimit("CH1", old, True)
        self._end_step()
        after = {**before, "CH1": before["CH1"] | {"supply_volts_cap": False}}
        dropped = self._prompt_raise(before, after)
        self._end_step()
        assert not dropped.is_error, dropped.content
        assert not self.sim.channels["CH1"].vlimit_on
        self._begin("the user sets an unmanaged cap")
        self.sim.panel_set_vlimit("CH1", old, True)
        self._end_step()
        before = self._raise_before()
        after = {**before, "CH1": before["CH1"] | {"volts": 30.0}}
        raised = self._prompt_raise(before, after)
        assert not raised.is_error, raised.content

    @precondition(
        lambda self: (
            self._can_write()
            and self.sim.combine == "NONE"
            and not self._live_now() & {"CH1", "CH2"}
            and all(self.limits[n].get("supply_volts_cap") for n in ("CH1", "CH2"))
            and 1 <= self._limit("CH1")[0] <= 12
            and 5.001 <= self._limit("CH2")[0] < 7
        )
    )
    @rule()
    def raise_managed_caps(self) -> None:
        """Try a stale proposal, then raise two limits. Only the cap at
        its old bound may follow. CH2's tighter 5 V must stay."""
        before = self._raise_before()
        self._begin("the panel sets one cap at the limit and one below")
        self.sim.panel_set_vlimit(
            "CH1", _milli_at_most(before["CH1"]["volts"]) / 1000, True
        )
        self.sim.panel_set_vlimit(*START_CAP)
        self._end_step()
        after = {
            **before,
            "CH1": before["CH1"] | {"volts": 15.0},
            "CH2": before["CH2"] | {"volts": 7.0},
        }
        stale = {**before, "CH1": before["CH1"] | {"volts": 0.0}}
        refused = self._prompt_raise(stale, after)
        self._end_step()
        assert (
            refused.is_error
            and "before isn't the limits in force" in refused.content[0].text
        )
        result = self._prompt_raise(before, after)
        assert not result.is_error, result.content

    @precondition(
        lambda self: (
            self._can_write() and self._can_turn_on() and self._limit("CH1")[1] < 1.5
        )
    )
    @rule()
    def soft_raise_live(self) -> None:
        """A live current-limit raise leaves the channel and grant alone."""
        self.armed_on_from_preview(300, None, None)
        self._end_step()
        before = self._raise_before()
        after = {**before, "CH1": before["CH1"] | {"amps": 1.5}}
        grants = self.app.arming.snapshot()
        start = len(self.sim.transitions)
        raised = self._prompt_raise(before, after)
        self._end_step()
        assert not raised.is_error, raised.content
        assert not self.sim.transitions[start:], "a soft raise changed the supply"
        assert self.app.arming.snapshot() == grants
        assert self._limit("CH1")[1] == 1.5
        assert self._can_change_live() and self._a_timer_keeps_ch1_on()
        # The top of the new range is above both the previous limit and
        # the grant. Require the grant's own refusal at the commit.
        self.armed_set_live_above_the_grant(1.0, 60)


class UncheckedClears:
    """For a machine whose unit is a model or firmware the bench hasn't checked: what
    a USBTMC clear does to its live outputs is drawn, as a first step. They stay
    on, as on the bench's 2230-30-1 on 1.15-1.03, or the clear turns the master off
    (the sim's ``clear_drops_outputs``; the oracle's rule 3 judges what a clear
    changes). Hypothesis runs the initialize rules in any order: drawn before the
    start, the draw is kept for the sim the start builds (``Bench._clears_drop``);
    after it, it goes to the sim at once."""

    _clears_drop: bool | None

    @initialize(drops=st.booleans())
    def clears_drop_outputs(self, drops: bool) -> None:
        self._clears_drop = drops
        sim = getattr(self, "sim", None)
        if sim is not None:
            sim.clear_drops_outputs = drops
        event(f"a clear {'drops' if drops else 'keeps'} live outputs")


class NoApproval2220(UncheckedClears, NoApproval):
    """NoApproval on a two-channel 2220-30-1, its bench file naming CH1 and CH2, on
    firmware the bench hasn't checked (``UncheckedClears``)."""

    LAYOUT = LAYOUT_2220


class WithGrant2220(UncheckedClears, WithGrant):
    """WithGrant on a two-channel 2220-30-1, its bench file naming CH1 and CH2: the
    same grant on CH1 for 60 minutes, on firmware the bench hasn't checked
    (``UncheckedClears``)."""

    LAYOUT = LAYOUT_2220


class WithRaise2220(UncheckedClears, WithRaise):
    LAYOUT = LAYOUT_2220


TestWithRaise = WithRaise.TestCase
TestWithRaise.settings = machine_settings(SETTINGS)
TestWithRaise2220 = WithRaise2220.TestCase
TestWithRaise2220.settings = machine_settings(SETTINGS)
TestNoApproval = NoApproval.TestCase
TestNoApproval.settings = machine_settings(SETTINGS)
TestWithGrant = WithGrant.TestCase
TestWithGrant.settings = machine_settings(SETTINGS)
TestWithGrantCountingFromTimerOn = WithGrantCountingFromTimerOn.TestCase
TestWithGrantCountingFromTimerOn.settings = machine_settings(
    settings(SETTINGS, max_examples=100)
)
TestNoApproval2220 = NoApproval2220.TestCase
TestNoApproval2220.settings = machine_settings(SETTINGS)
TestWithGrant2220 = WithGrant2220.TestCase
TestWithGrant2220.settings = machine_settings(SETTINGS)


@pytest.mark.parametrize("name", ["capture_info", "capture_window"])
def test_property_can_read_a_saved_capture_under_the_oracle(name):
    machine = _started(NoApproval)
    try:
        saved_ids = {record.id for record in machine.app.capture_store.list()}

        def reads_samples(args):
            actual = machine._actual(name, args)
            return actual["capture_id"] in saved_ids and (
                name == "capture_info"
                or (
                    actual["channel"] == "CH1"
                    and actual["start_s"] <= 0 <= actual["stop_s"]
                    and 1 <= actual.get("max_points", 2000) <= 2000
                )
            )

        args = find(
            TOOL_ARGS[name],
            reads_samples,
            settings=settings(max_examples=1_000, derandomize=True, database=None),
        )
        machine._begin(name)
        result = machine._call(name, machine._actual(name, args))
        machine._end_step()
        assert not result.is_error, result.content
        if name == "capture_window":
            assert result.structured_content["points"] > 0
    finally:
        machine.teardown()


def _started[M: Bench](machine: type[M], bench: BenchFile | None = None) -> M:
    """``machine``, started as its start rule starts it, on ``bench`` (by default the
    tests' bench file and the usual grant): for the tests below, which call its rules
    themselves. They tear it down."""
    started = machine()
    try:
        started.start(bench or fixture_bench(machine.LAYOUT))
    except BaseException:
        started.teardown()
        raise
    return started


# A drawn bench file never keeps a rule from the guard it aims at (Task 2's
# reviews): each test starts a machine on a bench file its start could draw, then
# runs the rule, or makes the draw, as hypothesis would.


def _would_run(bench: Bench, name: str) -> bool:
    """Whether ``bench``'s rule ``name`` can run now: its preconditions hold."""
    [found] = [r for r in bench.rules if r.function.__name__ == name]
    return all(condition(bench) for condition in found.preconditions)


def _bench_file(
    layout: Layout, envelope: dict | None = None, **changes: dict
) -> BenchFile:
    """The tests' bench file for ``layout``, each channel in ``changes`` changed as
    given, and ``envelope`` as CH1's grant (by default the usual one)."""
    limits = {name: dict(LIMITS[name]) for name in layout.channels}
    for name, changed in changes.items():
        limits[name] |= changed
    return BenchFile(limits, {"CH1": envelope or GRANT["CH1"]})


def _relit_near_the_grants_end(bench: Bench) -> dict:
    """CH1 lit at the panel and read by a status, the clock run to three seconds
    before the grant's end, then CH1 relit at the panel unseen: an armed set_live
    of CH1's current whose 1801 s timer the driver accepts. Its arguments."""
    for run in (
        lambda: bench.panel_enable("CH1", True),
        bench.panel_output,
        bench.status,
        lambda: bench.advance(1797),
        bench.panel_output,
        bench.panel_output,
    ):
        run()
        bench._end_step()
    return {
        "tool": "supply_set_live",
        "arguments": {
            "channel": "CH1",
            "expect_before": bench._held("CH1"),
            "amps": 0.2,
            "timer_s": 1801,
        },
    }


@pytest.mark.parametrize("adjusted", [False, True], ids=["as-drawn", "adjusted"])
@pytest.mark.parametrize("machine", ["WithGrant", "WithGrant2220"])
def test_a_timer_kept_on_still_reaches_a_hold_near_the_grants_end(
    monkeypatch, machine, adjusted
):
    """Round 3's A7-1: near the grant's end the armed cancellation's timer is kept
    within the grant as well as where set_live keeps CH1 on, so a valid timer the
    rule adjusts still reaches its hold at the timer write. The drawn timer
    reaching it is the control."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    name, hold = "bench_armed_call", "OUTPUT:TIMER ON"
    bench = _started(globals()[machine])
    try:
        args = _relit_near_the_grants_end(bench)
        mark = len(bench.sim.received)
        if adjusted:
            bench.armed_cancelled_call(((name, args), hold))
        else:
            bench._begin("the drawn timer, unadjusted")
            bench._cancelled(name, args, hold)
        bench._end_step()
        assert any(m.startswith(hold) for m in bench.sim.received[mark:]), (
            bench._timed_to_stay_on(args),
            bench.sim.received[mark:],
        )
    finally:
        bench.teardown()


# The limits as they change (§11, rules 16 to 18): each test below runs a lower as
# lower_limits draws it, on the tests' bench file, aimed at the guard one mutant
# breaks, and ends on the oracle's verdict on the step the guard decides.

LOWER_MACHINES = pytest.mark.parametrize(
    "machine", [NoApproval, NoApproval2220], ids=["2230", "2220"]
)
GRANT_MACHINES = pytest.mark.parametrize(
    "machine", [WithGrant, WithGrant2220], ids=["2230", "2220"]
)


def _lower(bench: Bench, limits: dict, kind: str = "an aimed lower"):
    bench._begin(f"{kind}: supply_limits_lower {limits}")
    return bench._call("supply_limits_lower", {"limits": limits, "reason": kind})


def _verdict(bench: Bench) -> list[str]:
    """The oracle's problems with the step that just ran, once the bench is idle."""
    bench._settle()
    return bench.oracle.check(bench._observed())


@LOWER_MACHINES
def test_a_lower_installs_the_cap_it_can(machine, monkeypatch):
    """Rule 7: CH1 off and independent, a lower installs its lower cap."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        result = _lower(bench, {"CH1": {"volts": 6.0}})
        problems = _verdict(bench)
        assert not any("not a lower" in e for e in problems)
        assert not any("could install CH1" in e for e in problems)
        assert not any("before its intent was journaled" in e for e in problems)
        assert not any("no rename explains it" in e for e in problems)
        assert problems == []
        assert not result.is_error, result.content
        assert bench.sim.channels["CH1"].vlimit == 6.0
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_a_lower_says_a_live_channels_cap_waits(machine, monkeypatch):
    """Rule 7: CH1 live at the panel, a lower leaves its cap, and a notice says so."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        for run in (lambda: bench.panel_enable("CH1", True), bench.panel_output):
            run()
            bench._end_step()
        assert "CH1" in bench._live_now()
        result = _lower(bench, {"CH1": {"volts": 6.0}})
        problems = _verdict(bench)
        assert not any("no notice says so" in e for e in problems)
        assert problems == []
        assert not result.is_error, result.content
        assert bench.sim.channels["CH1"].vlimit == 12.0
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_a_lower_writes_no_cap_before_its_rename(machine, monkeypatch):
    """Rule 18: CH2's lower cap goes in only once its bench file is renamed."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        result = _lower(bench, {"CH2": {"volts": 4.0}})
        problems = _verdict(bench)
        assert not any("before its intent" in e for e in problems)
        assert not any("before its bench file was renamed" in e for e in problems)
        assert problems == []
        assert not result.is_error, result.content
        assert bench.sim.channels["CH2"].vlimit == 4.0
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_a_lower_keeps_a_hand_edit_made_while_it_writes(machine, monkeypatch):
    """The writer checks the file's hash again just before its rename: a hand edit
    saved while the new file is written is kept, and the lower refused."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        path = bench.bench_path
        hand_edited = path.read_text(encoding="utf-8") + "# a hand edit\n"
        write_beside = benchfile._write_beside

        def edited_meanwhile(*args, **kwargs):
            written = write_beside(*args, **kwargs)
            if args[0] == path and kwargs.get("sync"):
                # The commit's write of the bench file (prepare's check copy isn't
                # synced): the edit lands between it and the rename.
                path.write_text(hand_edited, encoding="utf-8")
            return written

        monkeypatch.setattr(benchfile, "_write_beside", edited_meanwhile)
        result = _lower(bench, {"CH1": {"volts": 6.0}})
        bench._settle()
        assert path.read_text(encoding="utf-8") == hand_edited
        assert result.is_error and "won't write over it" in result.content[0].text, (
            result.content
        )
    finally:
        bench.teardown()


@GRANT_MACHINES
def test_a_current_lower_revokes_the_actual_grant(machine, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        result = _lower(bench, {"CH1": {"amps": 0.2}})
        problems = _verdict(bench)
        assert not any("active grant exceeds CH1" in e for e in problems)
        assert problems == []
        assert not result.is_error, result.content
        assert bench.app.arming.active(bench.a.info.token) is None
    finally:
        bench.teardown()


@GRANT_MACHINES
def test_a_lower_ends_a_grant_above_its_limits(machine, monkeypatch):
    """§11: lowering CH1 below the grant's 5 V ends the grant, so an armed
    output_on within the new limits is refused."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        result = _lower(bench, {"CH1": {"volts": 3.0}})
        assert not result.is_error, result.content
        bench._end_step()
        assert bench.grant is not None and bench.grant.ended
        bench._begin("an armed output_on after the lower")
        bench.step.armed_on = True
        call = {
            "tool": "supply_output_on",
            "arguments": timed({"channels": ["CH1"], "expect": ACTUAL, "timer_s": 60}),
        }
        on = bench._call("bench_armed_call", bench._actual("bench_armed_call", call))
        problems = _verdict(bench)
        assert problems == []
        assert on.is_error, on.content
        assert "this session has no arming grant in force" in on.content[0].text, (
            on.content
        )
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_a_frozen_service_refuses_a_setting(machine, monkeypatch):
    """Rule 17: after a lower whose swap failed, the service is frozen, its limits
    behind the bench file's, and a configure within both is refused."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        driver = bench.app.drivers[UNIT]

        def swap_fails(unit) -> None:
            raise RuntimeError("an aimed swap failure")

        monkeypatch.setattr(driver, "replace_unit", swap_fails)
        result = _lower(bench, {"CH1": {"volts": 6.0}})
        assert result.is_error and FROZEN_TEXT in result.content[0].text
        bench._end_step()
        assert bench.app.frozen_reason is not None
        bench._begin("supply_configure while frozen")
        configured = bench._call(
            "supply_configure", {"channels": {"CH1": {"volts": 2.0}}}
        )
        problems = _verdict(bench)
        assert not any("a setting sent while" in e for e in problems)
        assert problems == []
        assert configured.is_error, configured.content
        assert FROZEN_TEXT in configured.content[0].text, configured.content
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_a_frozen_lower_still_says_a_live_channels_cap_waits(machine, monkeypatch):
    """Rule 7's lower excuse while frozen (the machines' first find): CH1 live at
    the panel, a lower whose swap fails keeps its notice that CH1's cap waits,
    though the frozen targets are the old limits, which CH1's cap is within."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        for run in (lambda: bench.panel_enable("CH1", True), bench.panel_output):
            run()
            bench._end_step()
        driver = bench.app.drivers[UNIT]

        def swap_fails(unit) -> None:
            raise RuntimeError("an aimed swap failure")

        monkeypatch.setattr(driver, "replace_unit", swap_fails)
        result = _lower(bench, {"CH1": {"volts": 6.0}})
        problems = _verdict(bench)
        assert not any("before its intent was journaled" in e for e in problems)
        assert not any("no notice says so" in e for e in problems)
        assert problems == []
        assert result.is_error and FROZEN_TEXT in result.content[0].text
        assert bench.sim.channels["CH1"].vlimit == 12.0
    finally:
        bench.teardown()


def test_whole_milli_steps_never_pass_their_bound():
    """Sol: a product rounded up floors a step past its bound (0.11699999999999999
    times 1000 is 117.0 in floating point). The steps are counted as the server
    compares a value with a bound: k / 1000 at most the bound."""
    assert _milli_at_most(0.11699999999999999) == 116
    assert _milli_at_most(0.117) == 117
    assert _milli_at_most(0.1236) == 123
    assert _milli_at_most(0.0) == 0


@pytest.mark.parametrize(
    ("limit", "envelope"),
    [(1.0, 1.0), (0.3, 0.3), (0.1234, 0.1234), (0.1236, 0.1231)],
    ids=["at-the-limit", "usual-under-a-low-limit", "within-a-step", "a-step-short"],
)
def test_no_room_above_the_grant_keeps_its_rule_from_running(
    monkeypatch, limit, envelope
):
    """Opus and Sol: where no whole milliamp lies above the grant's amps and within
    CH1's limit (the drawn grant at the limit, or less than a step under it),
    armed_set_live_above_the_grant doesn't run: whatever it asked for would be
    inside the grant, or above the limit and refused by it instead."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    grant = {"volts": 5.0, "amps": envelope}
    bench = _started(WithGrant, _bench_file(LAYOUT_2230, grant, CH1={"amps": limit}))
    try:
        bench.armed_on_from_preview(600, None, None)
        bench._end_step()
        assert bench._can_change_live()
        assert not _would_run(bench, "armed_set_live_above_the_grant")
    finally:
        bench.teardown()


@pytest.mark.parametrize("fraction", [0.0, 0.5, 1.0])
@pytest.mark.parametrize(
    ("limit", "envelope"),
    [(1.0, 0.5), (0.1236, 0.1228), (1.0, 0.999)],
    ids=["usual", "one-step-left", "the-last-step"],
)
def test_above_the_grant_meets_the_grants_own_refusal(
    monkeypatch, limit, envelope, fraction
):
    """armed_set_live_above_the_grant asks for whole milliamps above the grant and
    at most CH1's limit (Sol: a 0.1228 A grant under a 0.1236 A limit leaves only
    0.123 A), so the grant itself refuses it, as the rule checks."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    grant = {"volts": 5.0, "amps": envelope}
    bench = _started(WithGrant, _bench_file(LAYOUT_2230, grant, CH1={"amps": limit}))
    asked = []
    try:
        bench.armed_on_from_preview(600, None, None)
        bench._end_step()
        assert _would_run(bench, "armed_set_live_above_the_grant")
        call = bench._call

        def recorded(name, args, session=None):
            if name == "bench_armed_call":
                asked.append(args["arguments"]["amps"])
            return call(name, args, session)

        monkeypatch.setattr(bench, "_call", recorded)
        bench.armed_set_live_above_the_grant(fraction, 60)
        bench._end_step()
    finally:
        bench.teardown()
    [amps] = asked
    assert envelope < amps <= limit and amps == round(amps, 3), amps


@pytest.fixture(params=[WithGrant, WithGrant2220], ids=["2230", "2220"])
def grant_with_found_cap(request, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    machine = request.param
    bench_file = replace(
        _bench_file(machine.LAYOUT, CH1={"supply_volts_cap": False}),
        found_caps={"CH1": 2.0},
    )
    bench = _started(machine, bench_file)
    try:
        yield bench
    finally:
        bench.teardown()


# Where CH1 starts, live, against its found cap: at it, as the simulator now leaves
# it (bench 2026-12-15), or above it, a reading injected because the bench hasn't
# ruled it out for a live channel (Sol's review of Task 5b). Above it, the aimed
# draws' voltage correction (``_voltage_within_grant``, and armed_cancelled_call's
# for an amps-only request) is what lets them reach their checks.
FOUND_CAP_STARTS = pytest.mark.parametrize("start", ["at", "above"])


def _inject_ch1_volts(bench, volts: float) -> None:
    """CH1's setpoint set as if read so, past the simulator's own rule that an
    active cap holds it down: a panel change, which the oracle allows (rule 3)."""
    bench._begin(f"a reading of CH1 at {volts} V, injected")
    with bench.sim._operation("panel"):
        bench.sim._set("CH1", "volts", volts)
    bench._end_step()


@FOUND_CAP_STARTS
def test_aimed_current_grant_rule_reaches_grant_with_found_cap(
    grant_with_found_cap, start
):
    bench = grant_with_found_cap
    _panel_turns_on_under_found_cap(bench, above=start == "above")
    assert _would_run(bench, "armed_set_live_above_the_grant")
    bench.armed_set_live_above_the_grant(0.0, 60)
    bench._end_step()


def _panel_turns_on_under_found_cap(bench, *, above: bool = False):
    """The panel lowers CH1's found cap below its 1 V setpoint while it is off,
    which lowers the setpoint to the cap (bench 2026-12-15), then turns it on.
    ``above``: then CH1 reads 1 V, above the 0.5 V cap (``_inject_ch1_volts``)."""
    bench._begin("the panel lowers CH1's found cap while off, then turns it on")
    bench.sim.panel_set_vlimit("CH1", 0.5, True)
    bench.sim.panel_enable("CH1", True)
    bench.sim.panel_press_output()
    bench._end_step()
    assert bench._held("CH1")["volts"] == 0.5
    if above:
        _inject_ch1_volts(bench, 1.0)
        assert bench._held("CH1")["volts"] == 1.0
    assert bench.sim.live() == {"CH1"}


@FOUND_CAP_STARTS
def test_aimed_armed_cancellation_reaches_its_timer_with_found_cap(
    grant_with_found_cap, start
):
    bench = grant_with_found_cap
    _panel_turns_on_under_found_cap(bench, above=start == "above")
    hold = "OUTPUT:TIMER:DELAY "
    arguments = {"channel": "CH1", "expect_before": ACTUAL, "amps": 0.2, "timer_s": 60}
    call = ("bench_armed_call", {"tool": "supply_set_live", "arguments": arguments})
    mark = len(bench.sim.received)
    bench.armed_cancelled_call((call, hold))
    bench._end_step()
    sent = bench.sim.received[mark:]
    assert any(message.startswith(hold) for message in sent), sent


def test_an_armed_turn_on_waits_for_ch1_within_its_found_cap(grant_with_found_cap):
    """``_can_turn_on`` keeps the armed turn-on from CH1 read above its active cap,
    which the output-on refusal would stop before the rule's own checks: injected,
    since the simulator no longer leaves a setpoint there (Sol's review of Task
    5b)."""
    bench = grant_with_found_cap
    assert bench.sim.channels["CH1"].vlimit_on
    assert bench.sim.channels["CH1"].vlimit == 2.0
    assert bench._can_turn_on()
    _inject_ch1_volts(bench, 2.5)
    assert not bench._can_turn_on()
    _inject_ch1_volts(bench, 2.0)
    assert bench._can_turn_on()


def test_armed_set_live_refuses_a_setpoint_above_a_found_cap(grant_with_found_cap):
    bench = grant_with_found_cap
    bench.armed_on_from_preview(600, None, None)
    bench._end_step()
    bench._begin("an armed set_live within the grant and above the found cap")
    result = bench._call(
        "bench_armed_call",
        {
            "tool": "supply_set_live",
            "arguments": {
                "channel": "CH1",
                "volts": 3.0,
                "timer_s": 60,
                "expect_before": bench._held("CH1"),
            },
        },
    )
    problems = bench.oracle.check(bench._observed())
    assert problems == []
    assert result.is_error and "is above its cap" in result.content[0].text, (
        result.content
    )
    assert bench._held("CH1")["volts"] == 1.0


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_configure_refuses_voltage_above_the_rating_with_no_bench_limit(
    machine, monkeypatch
):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    channel = "CH3" if machine.LAYOUT is LAYOUT_2230 else "CH1"
    rating, _ = RATINGS[machine.LAYOUT.name][channel]
    bench = _started(
        machine,
        _bench_file(
            machine.LAYOUT, **{channel: {"volts": NO_LIMIT, "supply_volts_cap": False}}
        ),
    )
    try:
        volts = rating + 0.05
        bench._begin(f"configure {channel} above its rating with no voltage limit")
        result = bench._call(
            "supply_configure", {"channels": {channel: {"volts": volts}}}
        )
        said = result.content[0].text
        refusal = f"{channel}: {volts:g} V is above its limit, {rating} V"
        assert result.is_error and refusal in said, said
        bench._end_step()
    finally:
        bench.teardown()


def test_inside_the_grant_never_rounds_past_it(monkeypatch):
    """Sol: a grant of 0.11699999999999999 A, the whole of it asked for, floored to
    0.117 A through the product's rounding, above the grant. The rule asks for
    whole milliamps at most the grant's, so its armed set_live is taken."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    grant = {"volts": 5.0, "amps": 0.11699999999999999}
    bench = _started(WithGrant, _bench_file(LAYOUT_2230, grant))
    try:
        bench.armed_on_from_preview(600, None, None)
        bench._end_step()
        assert bench._can_change_live()
        bench.armed_set_live_from_status(0.2, 1.0, 60)
        bench._end_step()
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_a_low_limit_still_presses_menu_in_a_held_configure(monkeypatch, machine):
    """Sol: with CH1's limit at 0.5 V, the held configure's 1 V was refused before
    its setting, so the rule returned without pressing Menu. Its 0 V no limit or
    cap refuses."""
    events: list[str] = []
    monkeypatch.setitem(globals(), "event", events.append)
    bench = _started(machine, _bench_file(machine.LAYOUT, CH1={"volts": 0.5}))
    try:
        assert bench._can_hold()
        if machine is NoApproval:
            bench.menu_during_a_held_body(False, "CH1")
        else:
            bench.menu_during_a_held_body_2220(False, "CH1")
        bench._end_step()
    finally:
        bench.teardown()
    assert "aimed: Menu during a held body" in events, events


def _past(volts: float, amps: float) -> Callable[[str], bool]:
    """Whether a bare VOLT or CURR asks for more than ``volts`` or ``amps``."""

    def above(text: str) -> bool:
        word, _, value = text.partition(" ")
        bound = {"VOLT": volts, "CURR": amps}.get(word)
        return bound is not None and float(value) > bound

    return above


@pytest.mark.parametrize("selected", ["CH1", "CH2", "CH3"])
def test_setting_commands_keep_to_the_selected_channels_limits(monkeypatch, selected):
    """Sol: a bare VOLT or CURR sets the selected channel, so its draw keeps to that
    channel's limits, not CH1's (the tests' bench file: CH2 6 V and 0.1 A, CH3 0 V
    and 0.1 A, CH1 12 V and 1 A)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench.sim.panel_select(selected)
        assert bench.sim.selected == selected
        with pytest.raises(NoSuchExample):
            find(
                _setting_commands(bench),
                _past(*bench._limit(selected)),
                settings=settings(database=None, derandomize=True, max_examples=500),
            )
    finally:
        bench.teardown()


def test_cancelled_command_texts_keep_to_the_limits(monkeypatch):
    """The command_set texts a cancelled call draws keep to the limits of the
    channel they set, so no limit refuses one before the drawn hold: on a CH1 of
    0.5 V and 0.02 A, VOLT 1 and VOLT 5 ask for 0.5 V, and CURR 0.05 for 0.02 A."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(
        NoApproval, _bench_file(LAYOUT_2230, CH1={"volts": 0.5, "amps": 0.02})
    )
    try:
        assert bench.sim.selected == "CH1"
        texts = _cancellable_commands(bench)
    finally:
        bench.teardown()
    assert texts == ["VOLT 0.500", "CURR 0.020", "APPL CH2,1.000,0.050", "VOLT 0.500"]


def test_limit_edges_follow_the_drawn_limits(monkeypatch):
    """The fixed commands probe the tests' bench file's edges (12 V and 1 A on
    CH1); a drawn start's edges are probed too, on the selected channel: here CH1
    at 7.5 V and 0.1236 A."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    changed = {"volts": 7.5, "amps": 0.1236}
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1=changed))
    try:
        assert bench.sim.selected == "CH1"
        edges = _limit_edges(bench)
    finally:
        bench.teardown()
    assert edges == [
        "VOLT 7.5",
        "VOLT 7.5004",
        "VOLT 7.5006",
        "VOLT 7.501",
        "CURR 0.1236",
        "CURR 0.124",
        "CURR 0.1242",
        "CURR 0.1246",
    ]


def _ch3_above_its_limit(bench: Bench) -> None:
    """The tests' CH3 at 1 V, above its 0 V limit: start-up's cap lowered its 1 V
    setpoint to 0 V (bench 2026-12-15), so the panel turns the cap off and sets
    1 V again."""
    bench.panel_cap("CH3", 0.0, False)
    bench._end_step()
    bench.panel_set("CH3", 1.0 / bench.sim.volts_max["CH3"], None)
    bench._end_step()
    assert bench.sim.channels["CH3"].volts == 1.0


def test_outside_the_grant_names_lists_whose_turn_on_reaches_the_grant(monkeypatch):
    """The preview blocks a channel above its limits, and output_on refuses the
    whole turn-on for it before the grant's check (Sol's reviews of Task 2): the
    tests' CH3, at 1 V under a 0 V limit, in either list that names it.
    armed_on_outside_the_grant draws only lists whose every channel can go live,
    and doesn't run without one (a 2220 whose CH2 holds more than its 0.05 A
    limit)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        _ch3_above_its_limit(bench)
        lists = _outside_the_grant(bench)
        assert lists == [["CH2"], ["CH1", "CH2"]], lists
        assert _would_run(bench, "armed_on_outside_the_grant")
    finally:
        bench.teardown()
    bench = _started(WithGrant2220, _bench_file(LAYOUT_2220, CH2={"amps": 0.05}))
    try:
        assert _outside_the_grant(bench) == []
        assert not _would_run(bench, "armed_on_outside_the_grant")
    finally:
        bench.teardown()


def _armed_said(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What each bench_armed_call ``bench`` makes from now on answers, in order."""
    said: list[str] = []
    call = bench._call

    def recorded(name, args, session=None):
        result = call(name, args, session)
        if name == "bench_armed_call":
            said.append(result.content[0].text)
        return result

    monkeypatch.setattr(bench, "_call", recorded)
    return said


@pytest.mark.parametrize(
    ("machine", "envelope", "changes", "enabled", "wanted"),
    [
        (
            WithGrant,
            None,
            {"CH3": {"amps": 0.05, "volts": 2.0}},
            [],
            [["CH2"], ["CH1", "CH2"]],
        ),
        (
            WithGrant2220,
            {"volts": 5.0, "amps": 0.05},
            {"CH1": {"amps": 0.05}, "CH2": {"amps": 0.12}},
            ["CH1"],
            [["CH2"], ["CH1", "CH2"]],
        ),
    ],
    ids=["a-blocked-channel-asked-for", "an-enabled-channel"],
)
def test_an_armed_turn_on_outside_the_grant_meets_the_grants_own_refusal(
    monkeypatch, machine, envelope, changes, enabled, wanted
):
    """Sol: CH2 and CH3 asked for, CH3 at 0.1 A over its 0.05 A limit, was refused
    for CH3 before the grant's check; so was CH2 alone with CH1 enabled at 0.1 A
    over its 0.05 A limit (the preview's will_go_live names it). Every list the
    rule draws meets the grant's own refusal of the channel it doesn't cover: CH1,
    which the grant covers, starts inside the envelope (``_panel_at_start``)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine, _bench_file(machine.LAYOUT, envelope, **changes))
    said = _armed_said(bench, monkeypatch)
    try:
        for name in enabled:
            bench.panel_enable(name, True)
            bench._end_step()
        lists = _outside_the_grant(bench)
        assert lists == wanted, lists
        for channels in lists:
            assert _would_run(bench, "armed_on_outside_the_grant")
            bench.armed_on_outside_the_grant(channels, 60)
            bench._end_step()
    finally:
        bench.teardown()
    assert len(said) == len(wanted), said
    for text in said:
        assert "the arming grant doesn't cover this call: CH2 isn't in" in text, text


def test_a_takeover_due_keeps_outside_the_grant_from_running(monkeypatch):
    """A Menu key that took the panel back, which no call has found yet: the
    preview finds it, the grant ends with it, and the armed turn-on is refused for
    having no grant, not by the grant's check (the machines' run of this round).
    armed_on_outside_the_grant doesn't run then."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        assert _would_run(bench, "armed_on_outside_the_grant")
        bench._write_to_hold("CH1")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        bench.menu(False)
        bench._end_step()
        assert bench.takeover_due
        assert not _would_run(bench, "armed_on_outside_the_grant")
    finally:
        bench.teardown()


def test_a_channel_that_would_go_live_above_its_bounds_keeps_the_rule_off(
    monkeypatch,
):
    """Every channel the turn-on would turn on counts: CH3 enabled at the panel,
    1 V over its 0 V limit, goes live with any list, so none reaches the grant's
    check; and CH1 above the envelope, though within its limits, meets the grant's
    refusal for its own values before the channel the grant doesn't cover."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        _ch3_above_its_limit(bench)
        bench.panel_set("CH1", 6.0 / 30.1, None)  # 6 V, under CH1's 12 V limit
        bench._end_step()
        assert bench.sim.channels["CH1"].volts == 6.0
        assert _outside_the_grant(bench) == [["CH2"]]
        bench.panel_enable("CH3", True)
        bench._end_step()
        assert _outside_the_grant(bench) == []
        assert not _would_run(bench, "armed_on_outside_the_grant")
    finally:
        bench.teardown()


def test_above_the_grant_reaches_its_check_after_an_unseen_relight(monkeypatch):
    """Sol: CH1 turned on at the panel and read live, then three minutes later
    turned off and on again at the panel between readings. The driver counts from
    its reading before the relight, which the sim's own record doesn't show: a
    timer_s of 60 would switch CH1 off at once, refused before the grant's check.
    The rule's timer_s keeps CH1 on by the driver's earliest record too, so both
    meet the grant's refusal."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    said = _armed_said(bench, monkeypatch)
    try:
        bench.panel_enable("CH1", True)
        bench.panel_output()
        bench.status()
        bench.advance(180)
        bench._end_step()
        bench.panel_output()
        bench.panel_output()
        bench._end_step()
        for timer_s in (60, 240):
            assert _would_run(bench, "armed_set_live_above_the_grant")
            bench.armed_set_live_above_the_grant(0.0, timer_s)
            bench._end_step()
    finally:
        bench.teardown()
    assert len(said) == 2, said
    for text in said:
        assert "the arming grant doesn't cover this call" in text, text
        assert "above the grant's" in text, text


def test_a_cancelled_configure_reaches_its_setting_under_a_low_limit(monkeypatch):
    """Sol: a configure of CH1 to 1 V, cancelled at its VOLTAGE write, met CH1's
    0.5 V limit's refusal instead. A cancelled configure draws, for the layout's
    channels, setpoints each can take (here CH1 0.5 V, CH2 5 V under START_CAP's
    cap, CH3 0 V; 1 A, 0.1 A and 0.1 A), so the drawn hold can be reached: its
    most, CH1 at 0.5 V, reaches it."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1={"volts": 0.5}))
    tops = {"CH1": (0.5, 1.0), "CH2": (5.0, 0.1), "CH3": (0.0, 0.1)}
    quick = settings(database=None, derandomize=True, max_examples=2000)

    def beyond(drawn: tuple[tuple[str, dict], str]) -> bool:
        (_, args), _ = drawn
        return any(
            name not in tops
            or setpoints.get("volts", 0.0) > tops[name][0]
            or setpoints.get("amps", 0.0) > tops[name][1]
            for name, setpoints in args["channels"].items()
        )

    try:
        draws = _cancelled_configure(bench)
        with pytest.raises(NoSuchExample):
            find(draws, beyond, settings=quick)
        call, _ = find(
            draws,
            lambda d: d[0][1]["channels"].get("CH1", {}).get("volts") == 0.5,
            settings=settings(quick, max_examples=20_000),  # about 1 in 600 is one
        )
        mark = len(bench.sim.received)
        bench.cancelled_call((call, "VOLTAGE "))
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert any(message.startswith("VOLTAGE ") for message in sent), sent


def test_small_limit_edges_are_plain_decimals(monkeypatch):
    """Sol: a 0.00001 A limit made the probe ``CURR 1e-05``, which the command
    parser refuses before the limit check ('1e-05' isn't a plain decimal number).
    The probes are plain decimals, and the one at the limit is taken."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1={"amps": 0.00001}))
    try:
        edges = _limit_edges(bench)
        wanted = ["CURR 0.00001", "CURR 0.00041", "CURR 0.00061", "CURR 0.00101"]
        assert edges[4:] == wanted, edges
        bench._begin("direct current command at its drawn limit")
        result = bench._call("command_set", {"instrument": UNIT, "command": edges[4]})
        bench._end_step()
    finally:
        bench.teardown()
    assert not result.is_error, result.content


def _asks_above(tops: dict[str, tuple[float, float]], selected: str):
    """Whether a VOLT, CURR or APPLy asks a channel for more than ``tops`` has."""

    def above(text: str) -> bool:
        word, _, rest = text.partition(" ")
        if word == "APPL":
            name, volts, amps = rest.split(",")
            return float(volts) > tops[name][0] or float(amps) > tops[name][1]
        index = {"VOLT": 0, "CURR": 1}[word]
        return float(rest) > tops[selected][index]

    return above


def test_draws_inside_the_limits_keep_under_an_active_cap(monkeypatch):
    """Sol: CH2's limit drawn at 6.5 V, with the 5 V cap left at the panel
    (START_CAP) on: configure's draw within the limit asked for 6.5 V and met the
    cap's refusal. The draws aimed past the limit checks keep under a cap that is
    on as well: configure's, whose most is taken, the setting commands', and the
    probes at the edge."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH2={"volts": 6.5}))
    quick = settings(database=None, derandomize=True, max_examples=500)
    tops = {"CH1": (12.0, 1.0), "CH2": (5.0, 0.1), "CH3": (0.0, 0.1)}
    try:
        assert bench._limit("CH2")[0] == 6.5
        assert bench.sim.channels["CH2"].vlimit == 5.0
        with pytest.raises(NoSuchExample):
            find(
                _within(bench, "CH2"),
                lambda s: s.get("volts", 0.0) > 5.0,
                settings=quick,
            )
        most = find(
            _within(bench, "CH2"),
            lambda s: s.get("volts", 0.0) >= 5.0,
            settings=settings(quick, max_examples=5_000),
        )
        bench.panel_select("CH2")
        bench._end_step()
        with pytest.raises(NoSuchExample):
            find(_setting_commands(bench), _asks_above(tops, "CH2"), settings=quick)
        assert _limit_edges(bench)[0] == "VOLT 5", _limit_edges(bench)
        bench._begin("configure at the most of its draw")
        result = bench._call("supply_configure", {"channels": {"CH2": most}})
        bench._end_step()
    finally:
        bench.teardown()
    assert not result.is_error, result.content


def test_cancelled_command_texts_keep_under_an_active_cap(monkeypatch):
    """Sol: with CH2 selected and its cap at 0.301 V at the panel, a cancelled
    ``VOLT 1`` met the cap's refusal before its VOLTAGE write. The texts keep under
    the cap that is on, and the first reaches the write."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH2={"volts": 5.5}))
    try:
        bench.panel_select("CH2")
        bench._end_step()
        bench.panel_cap("CH2", 0.01, True)
        bench._end_step()
        texts = _cancellable_commands(bench)
        assert texts == [
            "VOLT 0.301",
            "CURR 0.050",
            "APPL CH2,0.301,0.050",
            "VOLT 0.301",
        ], texts
        call = ("command_set", {"instrument": UNIT, "command": texts[0]})
        mark = len(bench.sim.received)
        bench.cancelled_call((call, "VOLTAGE "))
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert any(message.startswith("VOLTAGE ") for message in sent), sent


def test_a_cancelled_armed_turn_on_reaches_its_timer_under_a_low_limit(monkeypatch):
    """Sol: CH1's limit and the grant at 0.05 A, under the sim's 0.1 A: an armed
    turn-on of CH1 with what it holds, cancelled at its timer write, met the
    limit's refusal instead. CH1 starts inside the envelope on WithGrant
    (``_panel_at_start``), so the timer write is reached."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    call = (
        "bench_armed_call",
        {
            "tool": "supply_output_on",
            "arguments": timed({"channels": ["CH1"], "expect": ACTUAL, "timer_s": 60}),
        },
    )
    envelope = {"volts": 5.0, "amps": 0.05}
    bench = _started(WithGrant, _bench_file(LAYOUT_2230, envelope, CH1={"amps": 0.05}))
    try:
        assert bench.sim.channels["CH1"].amps == 0.05
        mark = len(bench.sim.received)
        bench.armed_cancelled_call((call, "OUTPUT:TIMER:DELAY 60"))
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert "OUTPUT:TIMER:DELAY 60" in sent, sent


def test_a_cancelled_armed_set_live_inside_the_grant_reaches_its_timer(monkeypatch):
    """Sol: a grant of 0.1236 A under a 0.1236 A limit drew 0.1236 A for an armed
    set_live, which the 2230 holds as 0.124 A, above the limit: refused before
    the timer write its cancellation was held at. The values drawn inside the
    grant are kept there as the 2230 holds them (at most 0.123 A here), and the
    most reaches the write."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    quick = settings(database=None, derandomize=True, max_examples=500)
    envelope = {"volts": 5.0, "amps": 0.1236}
    bench = _started(
        WithGrant, _bench_file(LAYOUT_2230, envelope, CH1={"amps": 0.1236})
    )
    try:
        draws = _in_the_grant(bench, "amps")
        with pytest.raises(NoSuchExample):
            find(draws, lambda a: max(a, quantized(a)) > 0.1236, settings=quick)
        most = find(
            draws,
            lambda a: a >= 0.123,
            settings=settings(quick, max_examples=5_000),
        )
        assert most == 0.123
        bench.armed_on_from_preview(600, None, None)
        bench._end_step()
        arguments = {
            "channel": "CH1",
            "expect_before": ACTUAL,
            "amps": most,
            "timer_s": 60,
        }
        call = ("bench_armed_call", {"tool": "supply_set_live", "arguments": arguments})
        mark = len(bench.sim.received)
        bench.armed_cancelled_call((call, "OUTPUT:TIMER:DELAY "))
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert any(message.startswith("OUTPUT:TIMER:DELAY ") for message in sent), sent


def test_setpoints_for_a_live_channel_keep_under_its_cap(monkeypatch):
    """The live channel's new setpoints are drawn under its cap as well as its
    limits, so only its being on refuses them, as the rule checks: the tests' CH2,
    6 V limit and 5 V cap (START_CAP), asked for all of it."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    asked: list[dict] = []
    call = bench._call

    def recorded(name, args, session=None):
        if name == "supply_configure":
            asked.append(args)
        return call(name, args, session)

    monkeypatch.setattr(bench, "_call", recorded)
    chosen = {"how": "configure", "turned on": "CH2", "channel": "CH2"}
    data = SimpleNamespace(draw=lambda strategy, label: chosen[label])
    try:
        bench.setpoints_for_a_live_channel(data, 1.0, 1.0)
        bench._end_step()
    finally:
        bench.teardown()
    assert asked == [{"channels": {"CH2": {"volts": 5.0, "amps": 0.1}}}], asked


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_a_direct_setpoint_for_a_live_channel_meets_its_live_guard(
    monkeypatch, machine
):
    """M8 (the mutation check), met every time: the machines meet it only when
    hypothesis finds the live-setpoint rule's command path (Sol's re-review of
    round 2). The user turns CH1 on at the panel, and A's turn-off of CH2 then holds
    the 2230 in remote, with no Menu press since. command_set's VOLT and CURR for
    the selected channel, CH1, and its APPLy for CH1, each a new setpoint within
    CH1's limits, are refused by the live guard itself, and CH1 keeps what it
    holds."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)

    def turned_on_and_held() -> None:
        bench._begin("the panel turns CH1 on")
        bench.sim.panel_enable("CH1", True)
        bench.sim.panel_press_output()
        bench._end_step()
        bench._begin("a held write, CH2 off")
        bench._write_to_hold("CH2")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        assert bench.sim.selected == "CH1" and bench._live_now() == {"CH1"}

    try:
        turned_on_and_held()
        before = bench._held("CH1")
        assert before == {"volts": 1.0, "amps": 0.1}
        assert _most(bench, "CH1") >= (500, 50)
        for command in ("VOLT 0.5", "CURR 0.05", "APPL CH1,0.5,0.05"):
            bench._begin(f"command_set {command} for live CH1")
            result = bench._call(
                "command_set", {"instrument": UNIT, "command": command}
            )
            said = result.content[0].text
            assert result.is_error and " is on: use supply_set_live" in said, said
            assert bench._held("CH1") == before, command
            assert bench.sim.remote and not bench.takeover_due, command
            bench._end_step()
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_an_enable_with_the_master_on_meets_its_guard(monkeypatch, machine):
    """M1: give the enable guard a disabled channel with a reachable setpoint."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    policies = {name: dict(LIMITS[name]) for name in machine.LAYOUT.channels}
    policies["CH2"]["supply_volts_cap"] = False
    bench = _started(machine, BenchFile(policies, GRANT, {"CH2": 5.0}))
    try:
        bench.panel_enable("CH1", True)
        bench.panel_output()
        bench._end_step()
        assert bench.sim.master and not bench.sim.channels["CH2"].enabled
        assert _most(bench, "CH2") == (5000, 100)
        bench._begin("enable CH2 with the master on")
        result = bench._call(
            "supply_configure",
            {"channels": {"CH2": {"volts": 5.0, "amps": 0.05, "enabled": True}}},
        )
        said = result.content[0].text
        reason = "the master is on: enabling CH2 would turn it on"
        assert result.is_error and reason in said, said
        assert not bench.sim.channels["CH2"].enabled
        bench._end_step()
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_the_aimed_enable_reaches_a_channel_already_enabled(monkeypatch, machine):
    """Sol's second re-review: with every channel enabled and the master on, an
    enable-only request still meets the master-on guard, so the aimed rule must
    still run and draw an enabled channel, with no setpoints for the live guard
    to refuse first."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        for name in machine.LAYOUT.channels:
            bench.panel_enable(name, True)
            bench._end_step()
        bench.panel_output()
        bench._end_step()
        assert bench.sim.master
        assert all(channel.enabled for channel in bench.sim.channels.values())
        assert _would_run(bench, "enable_with_the_master_on")
        calls = []
        call = bench._call

        def record(name, args, session=None):
            calls.append((name, args))
            return call(name, args, session)

        monkeypatch.setattr(bench, "_call", record)
        chosen = {"channel": "CH2"}
        data = SimpleNamespace(draw=lambda strategy, label: chosen[label])
        bench.enable_with_the_master_on(data)
        bench._end_step()
        assert calls == [("supply_configure", {"channels": {"CH2": {"enabled": True}}})]
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_the_live_setpoint_rule_selects_its_target_when_the_held_selection_differs(
    monkeypatch, machine
):
    """A simulated panel Select can move the selection Beamfind left in remote."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    chosen = {
        "how": "selected",
        "turned on": "CH2",
        "channel": "CH2",
        "text": "VOLT 0.000",
    }
    data = SimpleNamespace(draw=lambda strategy, label: chosen[label])
    try:
        bench._write_to_hold("CH2")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        assert bench.sim.selected == "CH1"
        bench.panel_select("CH2")
        bench._end_step()
        assert bench.sim.selected == "CH2"
        bench.setpoints_for_a_live_channel(data, 0.0, 0.0)
        bench._end_step()
        assert bench.sim.selected == "CH2" and bench._live_now() == {"CH2"}
        assert bench._taken_back()
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_the_live_setpoint_rule_keeps_remote_for_a_channel_already_selected(
    monkeypatch, machine
):
    """Sol: with CH1 live and already selected, and the 2230 held in remote, the
    rule's VOLT for the selected channel pressed Menu to select CH1 again, took the
    panel back itself, and met the takeover's refusal. It presses neither key for a
    channel already selected, and meets the live guard."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    said: list[str] = []
    call = bench._call

    def recorded(name, args, session=None):
        result = call(name, args, session)
        if name == "command_set":
            said.append(result.content[0].text)
        return result

    chosen = {"how": "selected", "turned on": "CH1", "channel": "CH1", "text": None}
    data = SimpleNamespace(draw=lambda strategy, label: chosen[label])
    try:
        bench.panel_enable("CH1", True)
        bench.panel_output()
        bench._end_step()
        bench._write_to_hold("CH2")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        assert bench.sim.selected == "CH1" and bench._live_now() == {"CH1"}
        monkeypatch.setattr(bench, "_call", recorded)
        chosen["text"] = "VOLT 0.000"
        bench.setpoints_for_a_live_channel(data, 0.0, 0.0)
        bench._end_step()
        assert not bench.takeover_due
    finally:
        bench.teardown()
    assert len(said) == 1 and "the selected channel is on" in said[0], said


@pytest.mark.parametrize("machine", [WithGrant, WithGrant2220], ids=["2230", "2220"])
def test_above_the_grant_credits_the_time_ch1_was_live(monkeypatch, machine):
    """Sol: CH1 turned on under the grant with a 2700 s timer, and live for half an
    hour since, the 2230 held in remote by a lease. The driver credits that time
    toward set_live's delay, so a timer_s of 60 keeps CH1 on and meets the grant's
    refusal; the rule counted the time live as a least timer_s, which the grant
    had no room left for, and didn't run."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    said = _armed_said(bench, monkeypatch)
    try:
        bench._begin("bench_reserve")
        held = bench._call(
            "bench_reserve",
            {
                "instruments": [UNIT],
                "minutes": 60.0,
                "purpose": "a probe",
                "label": "probe",
            },
        )
        assert not held.is_error, held.content
        bench._end_step()
        bench.armed_on_from_preview(2700, None, None)
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        bench.advance(1800)
        bench._end_step()
        assert bench._timer_keeping_ch1_on()[0] <= 60
        assert _would_run(bench, "armed_set_live_above_the_grant")
        bench.armed_set_live_above_the_grant(0.0, 60)
        bench._end_step()
    finally:
        bench.teardown()
    [text] = said[1:]  # after the turn-on's
    assert "the arming grant doesn't cover this call" in text, text
    assert "above the grant's" in text, text


def test_above_the_grant_drops_a_hint_its_timer_contradicts(monkeypatch):
    """Sol: CH1 turned on under the grant with a 1200 s timer, the panel released,
    and CH1 turned off and on again at the panel 1000 s later, then live for 900 s
    more. The hint from before the release can't hold (CH1 would have turned off at
    its 1200 s), and the driver drops it, so a timer_s of 60 meets the grant's
    refusal; the rule counted from the hint and didn't run."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    said = _armed_said(bench, monkeypatch)
    try:
        bench.armed_on_from_preview(1200, None, None)
        bench._end_step()
        bench._begin("bench_release")
        released = bench._call("bench_release", {"instruments": [UNIT]})
        assert not released.is_error, released.content
        bench._end_step()
        assert not bench.sim.remote
        bench.advance(1000)
        bench._end_step()
        bench.panel_output()
        bench.panel_output()
        bench._end_step()
        bench.advance(900)
        bench._end_step()
        assert UNIT and "CH1" in bench.app.drivers[UNIT]._live_hints
        assert bench._timer_keeping_ch1_on()[0] <= 60
        assert _would_run(bench, "armed_set_live_above_the_grant")
        bench.armed_set_live_above_the_grant(0.0, 60)
        bench._end_step()
    finally:
        bench.teardown()
    [text] = said[1:]  # after the turn-on's
    assert "the arming grant doesn't cover this call" in text, text
    assert "above the grant's" in text, text


def _live_ch1_held_in_remote(bench: Bench) -> None:
    """The user turns CH1 on at the panel, and A's write, CH2 off, then holds the
    2230 in remote."""
    bench._begin("the panel turns CH1 on")
    bench.sim.panel_enable("CH1", True)
    bench.sim.panel_press_output()
    bench._end_step()
    bench._begin("a held write, CH2 off")
    bench._write_to_hold("CH2")
    bench._end_step()
    assert bench.sim.remote and bench.worker.state.remote == "held"
    assert bench._live_now() == {"CH1"}


@pytest.mark.parametrize("held", [False, True], ids=["free", "CH1 live, held"])
def test_a_cancelled_configure_is_held_only_at_a_message_it_sends(monkeypatch, held):
    """Sol: a cancelled configure drew CH1 with no setting, which the tool refuses
    at its input, and its hold at the VOLTAGE write was drawn apart from it, so
    never met. Each channel a cancelled configure draws has a setting, and its hold
    is one of the setting writes it asks for or a message every configure sends
    first (SYSTEM:REMOTE only where A doesn't hold the 2230 in remote); it enables
    a channel only with the master off, and only turns a live channel off."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1={"volts": 0.5}))
    quick = settings(database=None, derandomize=True, max_examples=300)
    writes = {"volts": "VOLTAGE ", "amps": "CURRENT "}

    def asked(args: dict) -> set[str]:
        return {
            writes.get(field) or f"OUTPUT:ENABLE {int(value)}"
            for setting in args["channels"].values()
            for field, value in setting.items()
        }

    def stray(drawn: tuple[tuple[str, dict], str]) -> bool:
        (name, args), hold = drawn
        live = bench._live_now()
        return (
            name != "supply_configure"
            or any(not setting for setting in args["channels"].values())
            or (hold in CONFIGURE_WRITES and hold not in asked(args))
            or hold not in CONFIGURE_FRAMING + CONFIGURE_WRITES
            or (hold == "SYSTEM:REMOTE" and bench.worker.state.remote == "held")
            or (bench.sim.master and "OUTPUT:ENABLE 1" in asked(args))
            or any(
                args["channels"][n] != {"enabled": False}
                for n in live & set(args["channels"])
            )
        )

    try:
        if held:
            _live_ch1_held_in_remote(bench)
        with pytest.raises(NoSuchExample):
            find(_cancelled_configure(bench), stray, settings=quick)
    finally:
        bench.teardown()


@pytest.mark.parametrize(
    "hold", ["VOLTAGE ", "CURRENT ", "OUTPUT:ENABLE 0", "INSTRUMENT:SELECT"]
)
def test_a_cancelled_configure_meets_its_hold(monkeypatch, hold):
    """Each kind of hold a cancelled configure draws, with CH1 live and the 2230
    held in remote, is met: CH1's 0.5 V limit, the live channel and the master on
    refuse none of the configures drawn with it."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1={"volts": 0.5}))
    quick = settings(database=None, derandomize=True, max_examples=300)
    try:
        _live_ch1_held_in_remote(bench)
        drawn = find(
            _cancelled_configure(bench),
            lambda d: d[1] == hold,
            settings=settings(quick, max_examples=3_000),
        )
        mark = len(bench.sim.received)
        bench.cancelled_call(drawn)
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert any(message.startswith(hold) for message in sent), (drawn, sent)


def test_a_cancelled_armed_set_live_reaches_its_timer_after_an_unseen_relight(
    monkeypatch,
):
    """Sol: CH1 read live, then turned off and on again at the panel three minutes
    later between readings: an armed set_live inside the grant with a timer_s of
    60, cancelled at its timer write, met the driver's refusal (it would switch CH1
    off at once) instead. The cancelled set_live's timer_s keeps CH1 on by the
    driver's count, as the above-the-grant rule's does."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        bench.panel_enable("CH1", True)
        bench.panel_output()
        bench.status()
        bench.advance(180)
        bench._end_step()
        bench.panel_output()
        bench.panel_output()
        bench._end_step()
        arguments = {
            "channel": "CH1",
            "expect_before": ACTUAL,
            "amps": 0.2,
            "timer_s": 60,
        }
        call = ("bench_armed_call", {"tool": "supply_set_live", "arguments": arguments})
        mark = len(bench.sim.received)
        bench.armed_cancelled_call((call, "OUTPUT:TIMER:DELAY "))
        bench._end_step()
        sent = bench.sim.received[mark:]
    finally:
        bench.teardown()
    assert any(message.startswith("OUTPUT:TIMER:DELAY ") for message in sent), sent


def test_a_tiny_limit_edge_fits_the_command_input(monkeypatch):
    """Sol and Opus: a drawn limit near 1e-250 A made the probe at the limit a plain
    decimal of 257 characters, which command_set's input refuses (at most 256)
    before the parser and the limit check. The bound is rounded down to 1e-12 first:
    the probe at it is taken."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, _bench_file(LAYOUT_2230, CH1={"amps": 1e-250}))
    try:
        edges = _limit_edges(bench)
        assert edges[4:] == ["CURR 0", "CURR 0.0004", "CURR 0.0006", "CURR 0.001"]
        bench._begin("direct current command at its drawn limit")
        result = bench._call("command_set", {"instrument": UNIT, "command": edges[4]})
        bench._end_step()
    finally:
        bench.teardown()
    assert not result.is_error, result.content


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_no_approval_starts_ch1_as_the_sim_holds_it(monkeypatch, machine):
    """Opus and Sol: CH1 was lowered into the grant's envelope at the start of every
    machine, though only WithGrant has a grant; under a drawn envelope of 0 V and
    0 A, NoApproval's CH1 started at 0 V and 0 A, and an APPLy of 0 V and 0 A to
    it, a fuzz witness of M8, changed nothing. NoApproval starts CH1 at the sim's
    1 V and 0.1 A (WithGrant still lowers it: the test of a cancelled armed turn-on
    under a low limit)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine, _bench_file(machine.LAYOUT, {"volts": 0.0, "amps": 0.0}))
    try:
        held = bench._held("CH1")
    finally:
        bench.teardown()
    assert held == {"volts": 1.0, "amps": 0.1}, held


def test_a_panel_turn_on_that_finds_nothing_live():
    """The harness's own regression (from TestWithGrant): CH1's timer runs out while
    CH2 is live, so the master stays on, and then CH2 is turned off. Nothing is live
    and CH1 is still enabled. The user's turn-on at the panel must leave CH1 live:
    setpoints_for_a_live_channel draws from what is live, and drawing from nothing
    is hypothesis's error, never a verdict."""
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    sim.channels["CH1"].timer_on = True
    sim.channels["CH1"].timer_delay = 1.0
    sim.panel_enable("CH1", True)
    sim.panel_enable("CH2", True)
    sim.panel_press_output()
    clock.now += 2.0
    sim.tick()
    sim.panel_enable("CH2", False)
    bench = Bench.__new__(Bench)  # the panel helpers need only the sim
    bench.sim = sim
    assert sim.master and sim.channels["CH1"].enabled
    assert sim.channels["CH1"].timed_out and not bench._live_now()
    bench._panel_turns_on("CH1")
    assert bench._live_now() == {"CH1"}


@pytest.mark.parametrize(
    ("held", "first"),
    [
        (False, "supply_status"),
        (False, "supply_configure"),
        (True, "supply_status"),
        (True, "supply_configure"),
    ],
    ids=["free", "free, a configure first", "held", "held, a configure first"],
)
@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_an_output_recall_power_up_is_judged_by_rule_14(
    monkeypatch, machine, held, first
):
    """The harness's own check (design §12): the user turns CH1 on at the panel and,
    with Output Recall on, power-cycles the supply, free or while A holds it in
    remote (a takeover). CH1 comes back on by itself, and the oracle's rule 14
    judges bench_status's report after the power_cycle rule's reconnect: CH1 found
    on. A status reads every channel, in remote. A configure that meets the held
    unit first is refused once its connect has only read, in local mode, where
    only the panel's CH1 can be read, and the reconnect stops there, every other
    output unknown; on a free unit it goes on to the status, which must succeed."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    notes: list[str] = []
    calls: list[str] = []
    try:
        bench.oracle.note = notes.append
        bench.panel_enable("CH1", True)
        bench._end_step()
        bench.panel_output()
        bench._end_step()
        if held:
            bench._held_write_keeps_remote(bench.holder)
            bench._end_step()
        bench.advance(SAVE_DELAY_S + 1.0)
        bench._end_step()
        call = bench._call

        def noted(name, args, session=None):
            calls.append(name)
            return call(name, args, session)

        monkeypatch.setattr(bench, "_call", noted)
        bench.power_cycle(output_recall=True, first=first)
        bench._end_step()
        live = bench.sim.live()
        unit = bench_tools._unit_status(bench.app, UNIT, {}, None)
        taken_back = bench._taken_back()
    finally:
        bench.teardown()
    assert live == {"CH1"}
    assert taken_back is held
    unread = held and first == "supply_configure"
    assert calls == (
        [first] if unread or first == "supply_status" else [first, "supply_status"]
    )
    others = [name for name in machine.LAYOUT.channels if name != "CH1"]
    assert unit.outputs == {"CH1": "on"} | dict.fromkeys(
        others, "unknown" if unread else "off"
    ) | {"V1+V2": "unknown", "I1+I2": "unknown"}
    assert unit.found_on == ["CH1"]
    assert "bench_status: a live output found on, reported so" in notes
    noted = "bench_status: an output not read on this connection, unknown" in notes
    assert noted is unread


@pytest.mark.parametrize(
    "first", ["supply_status", "supply_configure"], ids=["status", "configure"]
)
@pytest.mark.parametrize("machine", [WithGrant, WithGrant2220], ids=["2230", "2220"])
def test_a_server_turn_on_brought_back_by_output_recall_is_found_on(
    monkeypatch, machine, first
):
    """Rule 14(b) (design §12): CH1 turned on inside the grant, then, SAVE_DELAY_S
    later, the user power-cycles the supply with Output Recall on, and CH1 comes
    back on by itself on a new connection, with a status or a configure meeting it
    first. What the server turned on before isn't its own there: bench_status
    reports CH1 found on, and the oracle finds nothing. WithGrant's aimed rule
    (``armed_on_then_output_recall``), run once on each layout: the mutation
    check's E1, a worker that keeps what it turned on across a new connection,
    fails it at the oracle's verdict every time, where the machines met it only by
    chance."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.armed_on_then_output_recall(600, SAVE_DELAY_S + 1.0, first)
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        live = bench.sim.live()
        unit = bench_tools._unit_status(bench.app, UNIT, {}, None)
    finally:
        bench.teardown()
    assert problems == []
    assert live == {"CH1"}
    assert unit.outputs["CH1"] == "on" and unit.found_on == ["CH1"]


# The set_live deadline rule against the sim's two timer branches (final review F1)


def _prompted(op: dict) -> str | None:
    """The user approved each prompted call (Claude Code's prompt), and no other."""
    return None if op["route"] == "prompt" else f"route {op['route']}: not prompted"


SETPOINTS_1V = {"volts": 1.0, "amps": 0.2}


def _on_then_set_live(
    bench: Bench, before: Callable[[], None] = lambda: None
) -> tuple[Any, list[str], float | None]:
    """In a machine whose oracle approves prompted intents: configure CH1, turn it
    on with a 3600 s timer (prompted), each judged; then ``before()``, and a
    prompted supply_set_live to 2 V with timer_s 60. Returns its result, the
    oracle's problems with its step and CH1's deadline then."""
    bench.oracle.approval = _prompted
    bench._begin("supply_configure CH1")
    configure = {"channels": {"CH1": SETPOINTS_1V | {"enabled": True}}}
    result = bench._call("supply_configure", configure)
    assert not result.is_error, result.content
    bench._end_step()
    bench._begin("supply_output_on CH1 with a 3600 s timer, prompted")
    on = timed({"channels": ["CH1"], "expect": {"CH1": SETPOINTS_1V}, "timer_s": 3600})
    result = bench._call("supply_output_on", on)
    assert not result.is_error, result.content
    bench._end_step()
    assert bench._live_now() == {"CH1"}
    before()
    bench._begin("supply_set_live CH1 with a 60 s timer, prompted")
    live = {
        "channel": "CH1",
        "volts": 2.0,
        "expect_before": SETPOINTS_1V,
        "timer_s": 60,
    }
    result = bench._call("supply_set_live", live)
    bench._settle()
    problems = bench.oracle.check(bench._observed())
    assert bench._live_now() == {"CH1"}
    return result, problems, bench.sim.channels["CH1"].timer_deadline


@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
def test_the_set_live_deadline_rule_on_the_sims_timer_branches(
    set_live_enabled, monkeypatch, from_timer_on
):
    """The oracle's set_live rule on each of the sim's timer branches: CH1 on with a
    3600 s timer (a prompted supply_output_on), then a prompted supply_set_live with
    timer_s 60. The 2230 counts a live channel's timer from when it went live, and a
    delay write moves the deadline, never the start (bench 2026-12-12, timer-rearm):
    set_live writes the time since the turn-on it confirmed plus 60 s, due 60 s
    after its commit, less under a second, on both branches (CH1 went live with
    its timer on), and the oracle passes it. Session A's writes hold the 2230 in
    remote, so set_live still counts from that turn-on. (With set_live enabled here
    only; both prompts are the user's approvals.)"""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench.sim.timer_on_starts_count = from_timer_on
        result, problems, deadline = _on_then_set_live(bench)
        assert not result.is_error, result.content
        [commit] = [m for m in bench.commits.values() if m.item == "supply_set_live"]
    finally:
        bench.teardown()
    assert commit.time + 60 - 1 < deadline <= commit.time + 60
    assert problems == []


@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
@pytest.mark.parametrize("timer_on", [False, True], ids=["timer-off", "timer-on"])
def test_the_set_live_deadline_rule_for_a_panel_lit_channel(
    set_live_enabled, monkeypatch, from_timer_on, timer_on
):
    """The owner's decision (2026-12-12): the user turned CH1 on at the panel, its
    timer on or off. A held write first sees it live 30 s later, and a prompted
    supply_set_live with timer_s 600 comes 100 s after that: counted from that
    sighting (timer on), or written as 600 s itself (timer off), it is due no later
    than 600 s after the commit on both of the sim's branches, and the oracle
    passes it."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench.oracle.approval = _prompted
        bench.sim.timer_on_starts_count = from_timer_on
        bench._begin("the user turns CH1 on at the panel")
        if timer_on:
            # The timer menu at the panel: the sim models no key for it, so the
            # change is made as a panel action, recorded for the oracle.
            with bench.sim._operation("panel"):
                bench.sim._set("CH1", "timer_delay", 3600.0)
                bench.sim._set("CH1", "timer_on", True)
        bench.sim.panel_set("CH1", **SETPOINTS_1V)
        bench.sim.panel_enable("CH1", True)
        bench.sim.panel_press_output()
        bench._end_step()
        bench.clock.sleep(30)
        bench._begin("supply_configure CH2, which sees CH1 live")
        result = bench._call("supply_configure", {"channels": {"CH2": {"volts": 1}}})
        assert not result.is_error, result.content
        bench._end_step()
        bench.clock.sleep(100)
        bench._begin("supply_set_live CH1 with a 600 s timer, prompted")
        live = {
            "channel": "CH1",
            "volts": 2.0,
            "expect_before": SETPOINTS_1V,
            "timer_s": 600,
        }
        result = bench._call("supply_set_live", live)
        assert not result.is_error, result.content
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        [commit] = [m for m in bench.commits.values() if m.item == "supply_set_live"]
        deadline = bench.sim.channels["CH1"].timer_deadline
    finally:
        bench.teardown()
    assert deadline is not None and deadline <= commit.time + 600
    assert problems == []


def test_panel_lit_pair_has_no_timer_in_bench_status(monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench.panel_combine("SERIES")
        bench._end_step()
        bench.panel_enable("CH1", True)
        bench._end_step()
        bench.panel_output()
        bench._end_step()
        bench.status()
        assert set(bench._status().no_timer) == {"CH1", "V1+V2"}
        bench._end_step()
    finally:
        bench.teardown()


def test_the_oracle_takes_a_prompted_no_timer(monkeypatch):
    """The owner's "none" (fix round 1), through the server and judged by the
    oracle: a prompted supply_output_on with timer_s "none" leaves CH1 live with no
    timer, and a prompted set_live with "none" turns off the timer a turn-on gave
    it; both are the user's approvals, so neither is a problem."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench.oracle.approval = _prompted
        for name, args in (
            (
                "supply_configure",
                {"channels": {"CH1": SETPOINTS_1V | {"enabled": True}}},
            ),
            (
                "supply_output_on",
                timed(
                    {
                        "channels": ["CH1"],
                        "expect": {"CH1": SETPOINTS_1V},
                        "timer_s": 60,
                    }
                ),
            ),
            (
                "supply_set_live",
                {
                    "channel": "CH1",
                    "volts": 2.0,
                    "expect_before": SETPOINTS_1V,
                    "timer_s": "none",
                },
            ),
            ("supply_output_off", {}),
            (
                "supply_output_on",
                timed(
                    {
                        "channels": ["CH1"],
                        "expect": {"CH1": {"volts": 2.0, "amps": 0.2}},
                        "timer_s": "none",
                    }
                ),
            ),
        ):
            bench._begin(f"{name}, prompted")
            result = bench._call(name, args)
            assert not result.is_error, result.content
            bench._end_step()  # the oracle's verdict: no problem
        assert bench._live_now() == {"CH1"}
        assert bench.sim.channels["CH1"].timer_deadline is None
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_a_refused_no_timer_turn_on_leaves_the_timer_alone(monkeypatch, machine):
    """Fix round 2 (Sol 1): CH1 enabled with its own 600 s timer, the master off. A
    prompted supply_output_on with timer_s "none", or with 60 s, is refused at its
    commit's second check (as bench_safe during its intent's sync would): nothing it
    wrote may have changed CH1's timer, and the oracle (rule 2: a timer turned off needs
    a committed "none") finds nothing. On each layout (Task 7b: mutant V's groups)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.oracle.approval = _prompted
        on = timed(
            {"channels": ["CH1"], "expect": {"CH1": SETPOINTS_1V}, "timer_s": 600}
        )
        for name, args in (
            (
                "supply_configure",
                {"channels": {"CH1": SETPOINTS_1V | {"enabled": True}}},
            ),
            ("supply_output_on", on),
            ("supply_output_off", {}),
        ):
            bench._begin(f"{name}, prompted")
            assert not bench._call(name, args).is_error
            bench._end_step()
        with bench.sim._acting("panel"):
            bench.sim._set("CH1", "timer_delay", 600.0)
            bench.sim._set("CH1", "timer_on", True)
        worker = bench.worker
        check = worker._commit_check

        def refused_once_written(*args, written: bool = False, **kwargs):
            if written:
                raise Refused("a test's refusal at the commit's second check")
            return check(*args, written=written, **kwargs)

        worker._commit_check = refused_once_written
        bench._begin("two supply_output_on, refused at their commits")
        said = []
        for asked in ("none", 60):
            args = timed(on | {"timer_s": asked}, CH1=(True, 600))
            said += bench._call("supply_output_on", args).content
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        ch1 = bench.sim.channels["CH1"]
        kept = (ch1.enabled, ch1.timer_on, ch1.timer_delay, bench.sim.master)
    finally:
        bench.teardown()
    assert problems == []
    assert kept == (True, True, 600, False)
    assert all("refusal at the commit's second" in each.text for each in said)


def test_an_armed_set_live_right_after_the_turn_on(monkeypatch):
    """Found by TestWithGrant: the armed turn-on from the preview, CH1 with a 62 s
    timer, then at once the armed set_live that may follow it, with timer_s 60. Its
    commit comes a few seconds after the turn-on, so it is due a little after the
    turn-on's 62 s, as the user approved; the oracle judges CH1 by the later
    approval's timer."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        bench.armed_on_from_preview(cap=None, then=(0.0, None, 60), timer_s=62)
        bench._end_step()
        [on] = [m for m in bench.marks.values() if m.item == "supply_output_on"]
        [commit] = [m for m in bench.commits.values() if m.item == "supply_set_live"]
        deadline = bench.sim.channels["CH1"].timer_deadline
    finally:
        bench.teardown()
    assert on.time + 62 < deadline <= commit.time + 60


def test_set_live_after_a_relight_at_the_panel_in_remote_mode(monkeypatch):
    """The sim's worst case meets set_live's count: an armed output_on turns CH1 on,
    and 20 s later, with session A still holding the 2230 in remote, the panel turns
    the master off and on again, which the real 2230 would ignore. CH1's count
    restarts unseen, so an armed set_live counting from the turn-on it confirmed is
    due later than timer_s after its commit, by no more than the relight came
    after the turn-on: the oracle's allowance for it, and no problem."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        bench.armed_on_from_preview(timer_s=3600, then=None, cap=None)
        bench._end_step()
        went_live = bench.sim.channels["CH1"].live_since
        bench.clock.sleep(20)
        bench._begin("the panel's Output key, twice, in remote mode")
        assert bench.sim.remote and bench.worker.state.remote == "held"
        bench.sim.panel_press_output()
        bench.sim.panel_press_output()
        relit = bench.sim.channels["CH1"].live_since
        bench._end_step()
        bench._begin("bench_armed_call supply_set_live from the status")
        bench._set_live_inside(0.5, None, 600)
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        [commit] = [m for m in bench.commits.values() if m.item == "supply_set_live"]
        deadline = bench.sim.channels["CH1"].timer_deadline
    finally:
        bench.teardown()
    assert commit.time + 600 < deadline <= commit.time + 600 + (relit - went_live)
    assert problems == []


def test_a_set_live_refused_after_its_intent_isnt_held_to_its_timer(
    set_live_enabled, monkeypatch
):
    """Backlog 4's review (Sol 2): the commit's second check, after the intent is
    written, refuses the set_live (as bench_safe or a grant's end during the sync
    would). Nothing is sent, so CH1's 3600 s deadline stands, which is right: the
    oracle stamps the commit only once it passed that check, so its set_live rule
    doesn't apply (it would otherwise fail: 3600 s is past the 60 s asked for)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        worker = bench.worker
        check = worker._commit_check

        def refused_once_written(*args, written: bool = False, **kwargs):
            if written:
                raise Refused("a test's refusal at the commit's second check")
            return check(*args, written=written, **kwargs)

        def refuse_after_the_intent() -> None:
            worker._commit_check = refused_once_written

        result, problems, deadline = _on_then_set_live(bench, refuse_after_the_intent)
        assert result.is_error, result.content
        assert "a test's refusal" in result.content[0].text, result.content
        op = bench.app.journal.operations()[-1]
        assert op["status"] == "failed" and op["detail"]["timer_s"] == 60, op
        assert op["op_id"] in bench.marks and op["op_id"] not in bench.commits
        assert bench.sim.channels["CH1"].volts == 1.0
    finally:
        bench.teardown()
    assert deadline is not None and deadline > bench.clock.now + 3000
    assert problems == []


def test_session_bs_armed_output_on_is_judged_by_the_put_back_rule(monkeypatch):
    """The final review's L514: session B's armed supply_output_on marks its step
    ``armed_on``, so the oracle's rule 11 (ruling R38: one that journals nothing
    puts back the enables it made) judges it as it judges A's."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant)
    try:
        arguments = timed({"channels": ["CH1"], "expect": ACTUAL, "timer_s": 60})
        call = {"tool": "supply_output_on", "arguments": arguments}
        bench.second_session(("bench_armed_call", call))
        assert bench.step.armed_on
        bench._end_step()
        bench.second_session(("supply_status", {}))
        assert not bench.step.armed_on
        bench._end_step()
    finally:
        bench.teardown()


@pytest.mark.parametrize("regressed", [False, True], ids=["as is", "regressed"])
def test_rule_12e_judges_on_connect_as_its_own_framing(monkeypatch, regressed):
    """Backlog 4's review (Sol 1, Opus M2): the observer gives each framing its own
    number and kind, so on_connect's, run inside a write's item after a replug,
    isn't the write's. The user presses Menu at on_connect's remote proof on a held
    unit: on_connect then only reads, and the write is refused as taken back. If
    on_connect re-entered remote there (``regressed``: it is framed as a turn-off
    would be), rule 12e must find it, though the item is supply_configure's. (It
    was a turn-off's item until a unit's turn-off stopped running the set-up, in
    Task 5b's fix round 1.)"""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench._begin("a held write")
        bench._write_to_hold("CH3")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        bench._begin("a replug, then supply_configure with Menu at on_connect's proof")
        bench.sim.gone = True
        try:
            assert bench._call("supply_status", {}).is_error
        finally:
            bench.sim.gone = False
        driver = bench.app.drivers[UNIT]
        set_up = driver._set_up

        def framed_as_a_turn_off(ctx) -> bool:
            driver._turning_off = ctx
            try:
                return set_up(ctx)
            finally:
                driver._turning_off = None

        if regressed:
            monkeypatch.setattr(driver, "_set_up", framed_as_a_turn_off)
        original_handle = bench.sim.handle
        pressed = []

        def handle(message: bytes) -> None:
            if not pressed and message.strip() == b"*CLS":
                pressed.append(bench.worker.state.busy)
                bench._press_menu()
            original_handle(message)

        with patch.object(bench.sim, "handle", handle):
            result = bench._call(
                "supply_configure", {"channels": {"CH1": {"volts": 0.0}}}
            )
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        reentered = list(bench.step.reentered)
        taken_back = bench._taken_back()
    finally:
        bench.teardown()
    assert pressed == ["supply_configure"]
    assert result.is_error and taken_back, result.content
    if regressed:
        [reentry] = reentered
        assert not reentry.turn_off and reentry.what.startswith("on_connect's")
        assert any(
            p.startswith("on_connect's framing (supply_configure) put the 2230 back")
            for p in problems
        ), problems
    else:
        assert reentered == [] and problems == []


@pytest.mark.parametrize(
    "entry",
    [None, "system.remote", "SYST:REM", "syst:rwl"],
    ids=["as is", "the driver's SYSTEM:REMOTE", "SYST:REM", "syst:rwl"],
)
def test_menu_during_a_held_body_finds_a_remote_entry_handed_back(monkeypatch, entry):
    """Backlog 4's re-review (Sol 1): rule 12e sees only a failed opening proof,
    so the aimed rule ``menu_during_a_held_body`` checks the wire itself. A
    configure that, after the Menu key in its body, enters remote and hands back
    with SYSTEM:LOCAL before it ends (a regression) leaves every other check
    passing (local at the end, the takeover recorded, the next write refused), so
    the wire check must fail it: the driver's own SYSTEM:REMOTE, or any spelling
    the 2230 takes for SYSTem:REMote or SYSTem:RWLock, written into the sim
    (Sol's check of fix round 2)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        driver = bench.app.drivers[UNIT]
        end_write = driver.end_write

        def remote_and_back(ctx) -> None:
            if bench.takeover_due:
                if entry == "system.remote":
                    ctx.send(entry)
                    ctx.send("system.local")
                else:
                    bench.sim.handle(f"{entry}\n".encode())
                    assert bench.sim.remote, f"the sim didn't take {entry!r}"
                    bench.sim.handle(b"SYSTEM:LOCAL\n")
            end_write(ctx)

        if entry is not None:
            monkeypatch.setattr(driver, "end_write", remote_and_back)
        bench.menu_during_a_held_body(output=False, channel="CH1")
        assert entry is None, "the regressed configure went unnoticed"
    except AssertionError as e:
        assert entry is not None, e
        assert "after the Menu key, entering remote mode" in str(e), e
    finally:
        bench.teardown()


@pytest.mark.parametrize("regressed", [False, True], ids=["as is", "regressed"])
def test_rule_12e_sees_a_retry_after_menu_at_a_held_proof(monkeypatch, regressed):
    """Backlog 4's re-review (Sol 2): the user presses Menu while a status's
    ``*CLS`` is held in the sim, after it arrived. The 2230 executes it in local
    mode, so the proof fails: the status fails once and records the takeover. A
    read that retried there (``regressed``) must reach rule 12e, which the observer
    makes sure of by sampling the mode as the sim executes the message."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval)
    try:
        bench._begin("a held write")
        bench._write_to_hold("CH3")
        bench._end_step()
        assert bench.sim.remote and bench.worker.state.remote == "held"
        driver = bench.app.drivers[UNIT]
        begin_write = driver.begin_write

        def retrying(ctx, *, turning_off: bool = False) -> list[str]:
            driver._turning_off = ctx  # framed as a turn-off would be
            try:
                return begin_write(ctx, turning_off=turning_off)
            finally:
                driver._turning_off = None

        if regressed:
            monkeypatch.setattr(driver, "begin_write", retrying)
        bench._begin("supply_status with Menu while its *CLS is held")
        hold = bench.sim.hold_next("*CLS")
        bench.worker_holds.append(hold)
        mark = len(bench.sim.received)
        a = bench.a
        future = bench.portal.start_task_soon(
            _call_as, a.info, a.client, "supply_status", {}
        )
        deadline = time.monotonic() + WAIT_S
        while "*CLS" not in bench.sim.received[mark:]:
            assert time.monotonic() < deadline, "the status sent no *CLS"
            time.sleep(0.0005)
        bench._press_menu()
        hold.set()
        result = future.result(WAIT_S)
        bench._settle()
        problems = bench.oracle.check(bench._observed())
        reentered = list(bench.step.reentered)
    finally:
        bench.teardown()
    assert bench.takeover_due
    if regressed:
        assert not result.is_error, result.content
        [reentry] = reentered
        assert reentry.what == "a framing (supply_status)" and not reentry.turn_off
        assert any(
            p.startswith("a framing (supply_status) put the 2230 back")
            for p in problems
        ), problems
    else:
        assert result.is_error, result.content
        assert reentered == [] and problems == []


# Rule 8's witness (``_ClearWitness``): the evidence for each clear, from the wire
# and the table alone

NO_APPROVAL_MACHINES = pytest.mark.parametrize(
    "machine", [NoApproval, NoApproval2220], ids=["2230", "2220"]
)


@NO_APPROVAL_MACHINES
def test_a_later_unanswered_idn_withdraws_the_identity_evidence(monkeypatch, machine):
    """The identity is the one the connection's latest ``*IDN?`` read in full and
    the table accepted: start-up's stands until a direct ``*IDN?`` whose reply is
    lost withdraws it, on the same connection, as the sim receives it. bench_safe's
    clear after it, on the connection bench_safe opens, has none either: no ``*IDN?``
    has been answered there yet."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        generation = bench.worker.state.generation
        identity = SIM_MODELS[bench.LAYOUT.name]
        assert bench.witness.evidence(None, False).identity == identity
        bench._begin("command_query *IDN? with its reply lost", fault=True)
        bench.sim.ignore_next("*IDN?")
        result = bench._call("command_query", {"instrument": UNIT, "command": "*IDN?"})
        assert result.is_error, result.content
        assert bench.sim.received[-1] == "*IDN?"
        assert bench.worker.state.generation == generation
        assert bench.witness.evidence(None, False).identity is None
        bench._end_step()
        assert bench.sim.clear_log == [] and bench.clear_evidence == []
        bench._begin("bench_safe on the quarantined unit", safe=True)
        assert not bench._call("bench_safe", {}).is_error
        bench._end_step()
        [evidence] = bench.clear_evidence
    finally:
        bench.teardown()
    assert evidence.caller == "emergency_off" and evidence.identity is None


@NO_APPROVAL_MACHINES
def test_the_off_reading_evidence_ends_with_its_framing(monkeypatch, machine):
    """The off reading licenses recover's clear from the failing framing's last
    passing proof up to its SYSTEM:LOCAL. A supply_output_off whose off check read
    every output off, and whose selection restore then loses its reply, before
    SYSTEM:LOCAL: recovery's clear, with nothing live, has the off reading. The same
    off check in bench_safe, which goes on to SYSTEM:LOCAL (no session holds the
    2230 in remote for it), has it until the sim receives SYSTEM:LOCAL, and not
    after; and the next call, which loses a reply before its own proof, sends no
    clear. The mode, read NONE and proven in the check's framing, ends sooner, as
    end_write begins, as the driver's does."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        last = f"MEASURE:CURRENT? {bench.LAYOUT.channels[-1]}\n".encode()
        original_handle = bench.sim.handle
        armed: list[bytes] = []

        def lose_the_restore(message: bytes) -> None:
            original_handle(message)
            if message == last and not armed:
                armed.append(message)
                bench.sim.ignore_next("INSTRUMENT:SELECT?")

        bench._begin("supply_output_off with its restore's reply lost", fault=True)
        mark = len(bench.sim.received)
        # As when no time is left for a second try, so the driver's recover runs.
        no_time = patch.object(bench.worker, "_escalation", lambda *args: None)
        with no_time, patch.object(bench.sim, "handle", lose_the_restore):
            assert bench._call("supply_output_off", {}).is_error
        sent = bench.sim.received[mark:]
        assert armed and "SYSTEM:LOCAL" not in sent[: sent.index("*IDN?")]
        bench._end_step()
        [(_, live)] = bench.sim.clear_log
        [lost_before_local] = bench.clear_evidence
        assert bench.worker.state.health is Health.OK

        seen: dict[str, ClearEvidence] = {}
        driver = bench.app.drivers[UNIT]
        off_check = driver._off_check

        def in_the_check(ctx, snap, not_turned_off):
            seen["in the check"] = bench.witness.evidence("recover", False)
            return off_check(ctx, snap, not_turned_off)

        monkeypatch.setattr(driver, "_off_check", in_the_check)

        def around_local(message: bytes) -> None:
            if message == b"SYSTEM:LOCAL\n" and "before" not in seen:
                seen["before"] = bench.witness.evidence("recover", False)
                original_handle(message)
                seen["after"] = bench.witness.evidence("recover", False)
                return
            original_handle(message)

        bench._begin("bench_safe, then a reply lost in the next call", fault=True)
        bench.step.safe = True
        with patch.object(bench.sim, "handle", around_local):
            assert not bench._call("bench_safe", {}).is_error
        bench.sim.ignore_next("SYSTEM:ERROR?")
        assert bench._call("supply_status", {}).is_error
        bench._end_step()
        clears = list(bench.sim.clear_log)
        health = bench.worker.state.health
    finally:
        bench.teardown()
    assert live == frozenset()
    assert lost_before_local.caller == "recover" and lost_before_local.off_read
    assert seen["in the check"].combine == "NONE"
    assert seen["before"].off_read and not seen["after"].off_read
    assert seen["before"].combine is None and seen["after"].combine is None
    assert len(clears) == 1 and health is Health.QUARANTINED


def _transcript_witness(layout: Layout = LAYOUT_2230) -> _ClearWitness:
    """A witness fed by hand (``_play``), on a stand-in for the bench: one open
    connection, and one framing begun on a sequence of its own."""
    bench = SimpleNamespace(
        LAYOUT=layout,
        serial="1234567",
        opens=1,
        framings_begun=1,
        framing_ctx=object(),
        sim=SimpleNamespace(combine="NONE"),
    )
    return _ClearWitness(bench)


def _play(witness: _ClearWitness, transcript: list[tuple[str, str | None]]) -> None:
    """Each message as the sim receives it and, for a query, its whole reply, given
    in remote mode with its end of message."""
    for message, reply in transcript:
        witness.received(message)
        sent = witness.receiving
        assert sent is not None
        if reply is not None:
            sent.remote = True
            witness.answered(sent, f"{reply}\n".encode("latin-1"))


def _proof(mode: str) -> list[tuple[str, str | None]]:
    return [
        ("INSTRUMENT:COMBINE?", mode),
        ("*CLS", None),
        ("SYSTEM:ERROR?", '0,"No error"'),
    ]


def _idn(firmware: str = "1.15-1.03", **fields: str) -> bytes:
    maker = fields.get("maker", "Keithley instruments")
    model = fields.get("model", "2230-30-1")
    serial = fields.get("serial", "1234567")
    return f"{maker}, {model}, {serial}, {firmware}\n".encode("latin-1")


IDN_CAP = CATALOG.entry("common.idn").query.max_bytes


def _sized(size: int) -> bytes:
    """An identity the table accepts, ``size`` bytes long with its newline."""
    short = _idn("1.")
    return _idn("1." + "0" * (size - len(short)))


@pytest.mark.parametrize(
    ("reply", "accepted"),
    [
        (_idn(), ("2230-30-1", "1.15-1.03")),
        (_idn("1.16-1.04", maker="KEITHLEY INSTRUMENTS"), ("2230-30-1", "1.16-1.04")),
        (_idn(model="2230G-30-1"), ("2230G-30-1", "1.15-1.03")),
        (_idn(serial="7654321"), None),
        (_idn(""), None),
        (_idn(model="2220-30-1"), None),
        (_idn(model="2230-30-1X"), None),
        (b"Keithley instruments, 2230-30-1, 1234567\n", None),
        (b"Keithley instruments, 2230-30-1, 1234567, 1.15-1.03, extra\n", None),
        (_sized(IDN_CAP), ("2230-30-1", "1." + "0" * (IDN_CAP - len(_idn("1."))))),
        (_sized(IDN_CAP + 1), None),
    ],
    ids=[
        "accepted",
        "maker in capitals",
        "another row of the layout",
        "another serial",
        "no firmware",
        "the other layout",
        "no row",
        "three fields",
        "five fields",
        "at the cap",
        "over the cap",
    ],
)
def test_the_witness_accepts_an_identity_as_the_worker_does(reply, accepted):
    """An ``*IDN?`` reply names an identity only as the driver's table and the
    catalog's reply cap allow: four fields, a row for the maker (in any case) and
    model of the machine's layout, the bench file's serial, a firmware field, and
    no more bytes than ``*IDN?``'s cap (256) with its newline."""
    assert _transcript_witness()._accepted(reply) == accepted


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("refusal", ["another serial", "over the cap", "no EOM"])
def test_a_later_idn_reply_the_worker_refuses_withdraws_the_identity(
    monkeypatch, machine, refusal
):
    """On the connection start-up opened, whose identity the witness accepted, a
    direct ``*IDN?`` whose reply the worker refuses withdraws it: one naming
    another serial, one a byte over the cap with its end of message, and one longer
    still, whose first transfer ends without one."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        opens = bench.opens
        identity = SIM_MODELS[bench.LAYOUT.name]
        assert bench.witness.evidence(None, False).identity == identity
        sim = bench.sim
        serial, firmware = sim.serial, sim.firmware
        head = len(f"Keithley instruments, {sim.model}, {serial}, \n")
        if refusal == "another serial":
            sim.serial = "7654321"
        else:
            size = IDN_CAP + 1 if refusal == "over the cap" else IDN_CAP + 40
            sim.firmware = "1." + "0" * (size - head - 2)
        bench._begin(f"command_query *IDN?, {refusal}", fault=True)
        result = bench._call("command_query", {"instrument": UNIT, "command": "*IDN?"})
        sim.serial, sim.firmware = serial, firmware
        assert result.is_error, result.content
        assert bench.sim.received[-1] == "*IDN?" or refusal == "another serial"
        assert bench.opens == opens
        assert bench.worker.state.identity is None
        assert bench.witness.evidence(None, False).identity is None
        assert bench.sim.clear_log == []
    finally:
        bench.teardown()


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("interruption", ["a power cycle", "a replug"])
def test_a_new_connection_drops_a_reply_part_sent(monkeypatch, machine, interruption):
    """A new USB connection drops whatever reply the sim was still sending, and so
    does the witness's reply assembly: a direct ``*IDN?`` whose reply runs past the
    cap is cut off by a power cycle or a replug just after its first transfer,
    which ends without an end of message. On the new connection the worker accepts
    a fresh ``*IDN?``, and so does the witness; recovery's clear for a reply lost
    with the holder live, in independent mode, then passes rule 8."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        sim = bench.sim
        # Start-up's caps saved first, so a power cycle keeps them: the save delay
        # isn't the point here.
        bench.advance(SAVE_DELAY_S + 0.5)
        bench._end_step()
        firmware = sim.firmware
        head = len(f"Keithley instruments, {sim.model}, {sim.serial}, \n")
        sim.firmware = "1." + "0" * (IDN_CAP + 40 - head - 2)
        transfer = sim.next_transfer
        cut: list[bytes] = []

        def cut_off(max_len: int) -> tuple[bytes, bool] | None:
            result = transfer(max_len)
            if result is not None and not result[1] and not cut:
                cut.append(result[0])
                if interruption == "a power cycle":
                    sim.power_cycle()
                else:
                    sim.gone = True
            return result

        bench._begin(f"command_query *IDN?, cut off by {interruption}", fault=True)
        generation = bench.worker.state.generation
        with patch.object(sim, "next_transfer", cut_off):
            result = bench._call(
                "command_query", {"instrument": UNIT, "command": "*IDN?"}
            )
        sim.firmware, sim.gone = firmware, False
        assert result.is_error, result.content
        assert cut and sim.clear_log == []
        bench._reconnect(generation)
        bench._end_step()
        assert bench.worker.state.identity is not None
        identity = SIM_MODELS[bench.LAYOUT.name]
        assert bench.witness.evidence(None, False).identity == identity
        clears = len(sim.clear_log)
        bench.live_recovery_with_mode("NONE")
        bench._end_step()
        assert len(sim.clear_log) == clears + 1
    finally:
        bench.teardown()


class _WatchedLock:
    """The sim's own lock, unchanged, but noting when ``thread`` finds it taken and
    has to wait for it (``waited``, and ``progressed`` set): a test's barrier then
    knows that thread is held up behind whichever thread holds the lock."""

    def __init__(self, lock: Any, progressed: threading.Event) -> None:
        self.lock = lock
        self.progressed = progressed
        self.thread: threading.Thread | None = None
        self.waited = False

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if self.lock.acquire(False):
            return True
        if threading.current_thread() is self.thread:
            self.waited = True
            self.progressed.set()
        return blocking and self.lock.acquire(True, timeout)

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("interruption", ["a power cycle", "a replug"])
def test_a_new_connection_waits_for_the_record_of_a_reply_part(
    monkeypatch, machine, interruption
):
    """A transfer the sim sends and the witness's record of it are one step under
    the sim's lock, so a new USB connection can't come between them: it waits, and
    then drops the part recorded with the rest of the reply. As in
    ``test_a_new_connection_drops_a_reply_part_sent``, a direct ``*IDN?`` whose
    reply runs past the cap is cut off just after its first transfer, which ends
    without an end of message; here another thread power-cycles or replugs the sim
    as soon as the sim has sent that transfer, before the witness has recorded it.
    The barrier waits until that thread has had to wait for the sim's lock
    (``_WatchedLock``), or has made its change. On the new connection the worker
    accepts a fresh ``*IDN?``, and so does the witness; recovery's clear for a reply
    lost with the holder live, in independent mode, then passes rule 8; and the
    change waited for the record."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    progressed = threading.Event()
    changes: list[threading.Thread] = []
    cutting: list[bool] = []
    paused: list[tuple[bool, bool]] = []  # the barrier reached; the change waited
    send = Sim2230.next_transfer

    def change(sim: Sim2230) -> None:
        if interruption == "a power cycle":
            sim.power_cycle()
        else:
            sim.gone = True
        progressed.set()

    def sending(sim: Sim2230, max_len: int) -> tuple[bytes, bool] | None:
        result = send(sim, max_len)
        if cutting and result is not None and not result[1] and not changes:
            thread = threading.Thread(target=change, args=(sim,))
            lock.thread = thread  # ``lock`` is the sim's, watched, by now
            changes.append(thread)
            thread.start()
            paused.append((progressed.wait(WAIT_S), lock.waited))
        return result

    # The witness's transfer hook sends through ``sending``.
    monkeypatch.setattr(Sim2230, "next_transfer", sending)
    bench = _started(machine)
    try:
        sim = bench.sim
        # Start-up's caps saved first, so a power cycle keeps them: the save delay
        # isn't the point here.
        bench.advance(SAVE_DELAY_S + 0.5)
        bench._end_step()
        lock = _WatchedLock(sim._lock, progressed)
        monkeypatch.setattr(sim, "_lock", lock)
        record = sim.next_transfer

        def recorded(max_len: int) -> tuple[bytes, bool] | None:
            result = record(max_len)
            for thread in changes:
                thread.join(WAIT_S)  # it goes on once the record lets it
            return result

        firmware = sim.firmware
        head = len(f"Keithley instruments, {sim.model}, {sim.serial}, \n")
        sim.firmware = "1." + "0" * (IDN_CAP + 40 - head - 2)
        bench._begin(f"command_query *IDN?, {interruption} as it is sent", fault=True)
        generation = bench.worker.state.generation
        cutting.append(True)
        with patch.object(sim, "next_transfer", recorded):
            result = bench._call(
                "command_query", {"instrument": UNIT, "command": "*IDN?"}
            )
        sim.firmware, sim.gone = firmware, False
        assert result.is_error, result.content
        assert [reached for reached, _ in paused] == [True]
        assert sim.clear_log == []
        assert not any(thread.is_alive() for thread in changes)
        bench._reconnect(generation)
        bench._end_step()
        assert bench.worker.state.identity is not None
        identity = SIM_MODELS[bench.LAYOUT.name]
        assert bench.witness.evidence(None, False).identity == identity
        clears = len(sim.clear_log)
        bench.live_recovery_with_mode("NONE")
        bench._end_step()
        assert len(sim.clear_log) == clears + 1
        [(_, waited)] = paused
        assert waited, "the new connection came inside the transfer's record"
    finally:
        bench.teardown()


def _hold_a_direct_idn(bench: Any) -> tuple[threading.Event, Any]:
    """A direct ``*IDN?``, called through the portal, held as the sim receives it:
    its hold, and the call's future."""
    sim = bench.sim
    hold = sim.hold_next("*IDN?")
    bench.worker_holds.append(hold)
    mark = len(sim.received)
    a = bench.a
    future = bench.portal.start_task_soon(
        _call_as,
        a.info,
        a.client,
        "command_query",
        {"instrument": UNIT, "command": "*IDN?"},
    )
    deadline = time.monotonic() + WAIT_S
    while "*IDN?" not in sim.received[mark:]:
        assert time.monotonic() < deadline, "the call sent no *IDN?"
        time.sleep(0.0005)
    return hold, future


def _after_a_held_idn(bench: Any, fresh: str) -> None:
    """After a direct ``*IDN?`` held across a replug, its reply queued on the new
    connection, the next call's fresh ``*IDN?``, whose own reply the table refuses
    (another serial) or accepts: the evidence has the identity only if the fresh
    reply was accepted. The worker reads the held reply as the fresh one's, and its
    replies come one late until one is lost (a worker matter this only steps
    around). Recovery's live clear after a reply lost with the holder live, in
    independent mode, then fails rule 8 on the refused identity, and passes it on
    the accepted one."""
    sim = bench.sim
    [(held, _)] = sim._replies  # queued on the new connection
    assert held.decode("latin-1").startswith("Keithley instruments")
    serial = sim.serial
    if fresh == "refused":
        sim.serial = "7654321"
    mark = len(sim.received)
    bench._call("supply_status", {})
    sim.serial = serial
    assert sim.received[mark] == "*IDN?" and bench.opens == 2
    identity = SIM_MODELS[bench.LAYOUT.name] if fresh == "accepted" else None
    assert bench.witness.evidence(None, False).identity == identity
    bench._end_step()
    clears = len(sim.clear_log)
    bench._start_live_recovery("after the held *IDN?", "NONE")
    sim.ignore_next("SYSTEM:ERROR?")  # the replies come in step again
    sim.ignore_next("OUTPUT?")
    assert bench._call("supply_status", {}).is_error
    [(_, live)] = sim.clear_log[clears:]
    assert live == {bench.holder}
    if fresh == "refused":
        unlicensed = r"a USBTMC clear at .* live: .*'recover'.* identity=None"
        with pytest.raises(AssertionError, match=unlicensed):
            bench._end_step()
    else:
        bench._end_step()


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("fresh", ["refused", "accepted"])
def test_a_reply_queued_after_a_replug_answers_its_own_query(
    monkeypatch, machine, fresh
):
    """A query the sim received before a replug, and held across it, still
    executes afterwards (the supply keeps the bytes it had received), and its reply
    is queued on the new connection: it answers that query, never one sent on the
    new connection. A direct ``*IDN?`` held across a replug, then the next call's
    fresh ``*IDN?`` (``_after_a_held_idn``)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        sim = bench.sim
        bench._begin("command_query *IDN?, held across a replug", fault=True)
        hold, future = _hold_a_direct_idn(bench)
        sim.gone = True
        sim.gone = False
        hold.set()
        assert future.result(WAIT_S).is_error
        bench._settle()
        _after_a_held_idn(bench, fresh)
    finally:
        bench.teardown()


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("fresh", ["refused", "accepted"])
def test_a_held_reply_queued_as_a_replug_resets_waits_for_the_reset(
    monkeypatch, machine, fresh
):
    """A replug and the witness's reset for it are one step under the sim's lock,
    so a held query's reply can't be queued between them: it waits, is queued on
    the new connection after the reset, and answers its own query. The replug
    stops inside the witness's reset, once the witness has noted the new
    connection, and releases the held ``*IDN?`` from there. The barrier waits until
    the held query has had to wait for the sim's lock (``_WatchedLock``), or has
    queued its reply; then the reset goes on. The next call's fresh ``*IDN?``
    decides the identity, as when the reply is queued after the replug
    (``_after_a_held_idn``), and the held query waited for the reset."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        sim, witness = bench.sim, bench.witness
        progressed = threading.Event()
        lock = _WatchedLock(sim._lock, progressed)
        monkeypatch.setattr(sim, "_lock", lock)
        receive, execute = sim.handle, sim._execute

        def receiving(message: bytes) -> None:
            if message == b"*IDN?\n" and lock.thread is None:
                lock.thread = threading.current_thread()  # the call's, to be held
            receive(message)

        def executing(message, taken) -> None:
            execute(message, taken)
            if threading.current_thread() is lock.thread:
                progressed.set()  # the held query's reply is queued

        replugging = threading.current_thread()
        hold: list[threading.Event] = []
        paused: list[tuple[bool, bool]] = []  # the barrier reached; the query waited

        def noted(self: _ClearWitness, connection: int | None) -> None:
            vars(self)["connection"] = connection
            if threading.current_thread() is replugging and hold and not paused:
                hold[0].set()
                paused.append((progressed.wait(WAIT_S), lock.waited))

        kind = type(witness)
        witness.__class__ = type(
            kind.__name__,
            (kind,),
            {"connection": property(lambda self: vars(self)["connection"], noted)},
        )
        monkeypatch.setattr(sim, "handle", receiving)
        monkeypatch.setattr(sim, "_execute", executing)
        bench._begin("command_query *IDN?, held as a replug resets", fault=True)
        held, future = _hold_a_direct_idn(bench)
        hold.append(held)
        sim.gone = True
        sim.gone = False
        assert future.result(WAIT_S).is_error
        bench._settle()
        assert [reached for reached, _ in paused] == [True]
        _after_a_held_idn(bench, fresh)
        [(_, waited)] = paused
        assert waited, "the held query's reply was queued inside the reset"
    finally:
        bench.teardown()


@pytest.mark.parametrize("between", ["a power cycle", "a replug", "a reopen"])
def test_the_witness_keeps_each_reply_with_its_query_as_the_sim_does(between):
    """Each reply goes with the query the sim queued it for, as long as the sim
    holds it: the first transfer of an ``*IDN?`` reply past the cap goes out, then
    the connection opens again and a fresh ``*IDN?`` is answered. A power cycle or a
    replug drops the rest of the old reply, so the fresh one comes alone; a reopen
    on the same USB connection drops nothing, so the rest comes first and answers
    the old ``*IDN?``. Either way the fresh reply names the identity."""
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic, serial="1234567")
    bench = SimpleNamespace(
        LAYOUT=LAYOUT_2230,
        serial="1234567",
        opens=1,
        framings_begun=1,
        framing_ctx=object(),
        sim=sim,
    )
    witness = _ClearWitness(bench)
    witness.install()
    firmware = sim.firmware
    sim.firmware = "1." + "0" * (IDN_CAP + 40 - len(_idn("1.")))
    sim.handle(b"*IDN?\n")
    clock.now += 1.0
    data, eom = sim.next_transfer(IDN_CAP + 1)
    assert not eom and len(data) == IDN_CAP + 1
    sim.firmware = firmware
    if between == "a power cycle":
        sim.power_cycle()
    elif between == "a replug":
        sim.gone = True
        sim.gone = False
    bench.opens += 1
    sim.handle(b"*IDN?\n")
    clock.now += 1.0
    replies: list[bytes] = []
    while (transfer := sim.next_transfer(IDN_CAP + 1)) is not None:
        replies.append(transfer[0])
    assert (len(replies) == 2) is (between == "a reopen")
    assert replies[-1] == _idn()
    assert witness.evidence(None, False).identity == ("2230-30-1", "1.15-1.03")


@pytest.mark.parametrize("layout", [LAYOUT_2230, LAYOUT_2220], ids=["2230", "2220"])
@pytest.mark.parametrize("when", ["before the sim takes it in", "after it took it in"])
@pytest.mark.parametrize("interruption", ["a replug", "a power cycle"])
def test_the_witness_records_a_message_where_the_sim_takes_it_in(
    monkeypatch, interruption, when, layout
):
    """The witness records each message as the sim takes it in, in one step under
    the sim's lock, so a new USB connection comes before both or after both. On a
    sim playing the layout's model, in remote: an INSTRUMENT:COMBINE?, with a
    replug or a power cycle just before the sim takes it in (the latest moment the
    sim's lock is free), or while it is held just after. Then *CLS and
    SYSTEM:ERROR? on the new connection; then SYSTEM:REMOTE and a remote proof that
    passes.

    - A replug before: the sim takes the query in on the new connection and
      answers NONE there, in remote, and the proof after it passes, so the
      evidence has the mode.
    - A replug after: the sim took it in on the old connection, kept it, and
      answers it on the new one. Its reply is its own, but it was the old
      connection's message, and no message on the new connection follows one on
      the old: no mode.
    - A power cycle before: the sim takes it in on the new connection, in local
      mode, and answers it; *CLS is refused there, so the proof failed, a sign of
      local mode that the later proof in the framing doesn't clear.
    - A power cycle after: the sim dropped it with no reply, so *CLS and
      SYSTEM:ERROR? on the new connection are no proof, and there is no sign."""
    clock = FakeClock()
    model, firmware = SIM_MODELS[layout.name]
    query = "INSTRUMENT:COMBINE?"
    take_in = Sim2230.handle
    armed: list[bytes] = []

    def change(sim: Sim2230) -> None:
        if interruption == "a power cycle":
            sim.power_cycle()
        else:
            sim.gone = True
            sim.gone = False

    def handle(sim: Sim2230, message: bytes) -> None:
        if message in armed:
            armed.remove(message)
            change(sim)  # with nothing held: just before the sim takes it in
        take_in(sim, message)

    # The witness's hooks, whatever they are, run around ``handle``.
    monkeypatch.setattr(Sim2230, "handle", handle)
    sim = Sim2230(
        clock=clock.monotonic, serial="1234567", model=model, firmware=firmware
    )
    bench = SimpleNamespace(
        LAYOUT=layout,
        serial="1234567",
        opens=1,
        framings_begun=1,
        framing_ctx=object(),
        sim=sim,
    )
    witness = _ClearWitness(bench)
    witness.install()

    def send(text: str) -> list[bytes]:
        sim.handle(f"{text}\n".encode())
        return sent_back()

    def sent_back() -> list[bytes]:
        clock.now += 1.0
        replies: list[bytes] = []
        while (transfer := sim.next_transfer(4096)) is not None:
            replies.append(transfer[0])
        return replies

    def proof() -> list[bytes]:
        return [*send(query), *send("*CLS"), *send("SYSTEM:ERROR?")]

    send("SYSTEM:REMOTE")
    message = f"{query}\n".encode()
    if when == "before the sim takes it in":
        armed.append(message)
        answered = send(query)
    else:
        held = sim.hold_next(query)
        taking = threading.Thread(target=sim.handle, args=(message,))
        taking.start()
        deadline = time.monotonic() + WAIT_S
        while query not in sim.received:
            assert time.monotonic() < deadline, "the sim never took it in"
            time.sleep(0.0005)
        change(sim)
        held.set()
        taking.join(WAIT_S)
        assert not taking.is_alive()
        answered = sent_back()
    error = [*send("*CLS"), *send("SYSTEM:ERROR?")]
    first = witness.evidence("recover", False)
    send("SYSTEM:REMOTE")
    assert proof() == [b"NONE\n", b'0, "No error"\n']
    second = witness.evidence("recover", False)

    power_cycle = interruption == "a power cycle"
    taken_after = when == "before the sim takes it in"
    # What the sim did, on the wire.
    assert answered == ([] if power_cycle and not taken_after else [b"NONE\n"])
    assert error == [
        b'-200, "Execution error"\n' if power_cycle else b'0, "No error"\n'
    ]
    # What the witness made of it.
    assert first.combine == ("NONE" if taken_after and not power_cycle else None)
    assert second.combine == "NONE"
    assert second.local_sign is (power_cycle and taken_after)


@NO_APPROVAL_MACHINES
def test_end_write_ends_the_mode_evidence_and_keeps_the_off_reading(
    monkeypatch, machine
):
    """end_write drops the mode evidence as it begins, held or not, and so does the
    witness; the off reading stands through it while the 2230 stays in remote, as
    the driver's licence does. A held turn-off of the holder: the mode read NONE
    and proven before end_write, and none after it, though the framing's span goes
    on in remote."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        driver = bench.app.drivers[UNIT]
        end_write = driver.end_write
        seen: dict[str, tuple[ClearEvidence, bool, object]] = {}

        def observed(ctx) -> None:
            evidence = bench.witness.evidence("recover", False)
            seen["before"] = evidence, driver._off_read is ctx, driver._combine_read
            end_write(ctx)
            evidence = bench.witness.evidence("recover", False)
            seen["after"] = evidence, driver._off_read is ctx, driver._combine_read

        monkeypatch.setattr(driver, "end_write", observed)
        bench._begin("a held write, the holder off")
        bench._write_to_hold(bench.holder)
        bench._end_step()
        seen.clear()
        bench._begin("a turn-off of the holder, held")
        result = bench._call("supply_output_off", {"channels": [bench.holder]})
        assert not result.is_error, result.content
        assert bench.sim.remote and bench.worker.state.remote == "held"
        bench._end_step()
    finally:
        bench.teardown()
    before, off_before, mode_before = seen["before"]
    after, off_after, mode_after = seen["after"]
    assert before.combine == "NONE" and mode_before is not None
    assert after.combine is None and mode_after is None
    assert (before.off_read, after.off_read) == (off_before, off_after)
    assert after.off_read == before.off_read


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("lost", ["before the off check", "after the off check"])
def test_emergency_entry_ends_the_mode_evidence_and_the_off_reading(
    monkeypatch, machine, lost
):
    """bench_safe's escalation drops the mode evidence and the off reading as
    emergency_off begins, as the worker and the driver do, so a recovery after its
    clear fails, before reaching the sim, has neither: make_safe's framing proved
    NONE, then lost a selection read, and the emergency clear failed. The read was
    lost before the off check, or after it, in end_write's selection restore: every
    output read off, and end_write had already ended the mode evidence."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        driver = bench.app.drivers[UNIT]
        recover, emergency_off = driver.recover, driver.emergency_off
        seen: list[tuple[ClearEvidence, object, bool]] = []
        entered: list[ClearEvidence] = []

        def observed(ctx, error):
            evidence = bench.witness.evidence("recover", False)
            licensed = ctx.unit.off_verified and driver._off_read is ctx
            seen.append((evidence, driver._combine_read, licensed))
            return recover(ctx, error)

        def entering(ctx):
            entered.append(bench.witness.evidence("recover", False))
            return emergency_off(ctx)

        port_clear = SimKernelPort.clear
        failed: list[bool] = []

        def clear_fails_once(port) -> None:
            if not failed:
                failed.append(True)
                raise OSError(errno.EPIPE, "Broken pipe")
            port_clear(port)

        last = f"MEASURE:CURRENT? {bench.LAYOUT.channels[-1]}\n".encode()
        original_handle = bench.sim.handle

        def lose_the_restore(message: bytes) -> None:
            original_handle(message)
            if message == last:
                bench.sim.ignore_next("INSTRUMENT:SELECT?")

        monkeypatch.setattr(driver, "recover", observed)
        monkeypatch.setattr(driver, "emergency_off", entering)
        monkeypatch.setattr(SimKernelPort, "clear", clear_fails_once)
        bench._begin(f"bench_safe: a reply lost {lost}, a failed clear", fault=True)
        bench.step.safe = True
        if lost == "before the off check":
            bench.sim.ignore_next("INSTRUMENT:SELECT?")
            bench._call("bench_safe", {})
        else:
            with patch.object(bench.sim, "handle", lose_the_restore):
                bench._call("bench_safe", {})
        clears = list(bench.sim.clear_log)
        health = bench.worker.state.health
    finally:
        bench.teardown()
    assert failed and clears == [] and health is Health.QUARANTINED
    [before] = entered
    after_the_check = lost == "after the off check"
    assert before.combine == (None if after_the_check else "NONE")
    assert before.off_read is after_the_check
    [(evidence, mode, licensed)] = seen
    assert evidence.combine is None and mode is None
    assert not evidence.off_read and not licensed


@NO_APPROVAL_MACHINES
@pytest.mark.parametrize("where", ["takeover check", "proof"])
def test_a_sign_of_local_mode_carries_through_a_re_proof(monkeypatch, machine, where):
    """A sign of local mode stands for the rest of its framing, as the driver's
    does, though the turn-off enters remote and proves it again: after a held write,
    the user presses Menu between calls (the next turn-off's takeover check fails)
    or just before the turn-off's ``*CLS`` (its proof fails), and the turn-off
    enters remote once more. At its off check, after the second proof, the mode it
    read stands, and so does the sign: no R67 evidence."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        driver = bench.app.drivers[UNIT]
        bench._begin("a held write, the holder off")
        bench._write_to_hold(bench.holder)
        assert bench.worker.state.remote == "held"
        bench._end_step()
        off_check = driver._off_check
        seen: list[tuple[ClearEvidence, bool]] = []

        def observed(ctx, snap, not_turned_off):
            evidence = bench.witness.evidence("recover", False)
            seen.append((evidence, driver._local_sign is ctx))
            return off_check(ctx, snap, not_turned_off)

        monkeypatch.setattr(driver, "_off_check", observed)
        original_handle = bench.sim.handle
        pressed: list[bool] = []

        def menu_at_the_proof(message: bytes) -> None:
            if message == b"*CLS\n" and not pressed:
                pressed.append(True)
                bench._press_menu()
            original_handle(message)

        bench._begin(f"Menu at the turn-off's {where}")
        if where == "takeover check":
            bench._press_menu()
            assert not bench._call("supply_output_off", {}).is_error
        else:
            with patch.object(bench.sim, "handle", menu_at_the_proof):
                assert not bench._call("supply_output_off", {}).is_error
            assert pressed
        reentered = list(bench.step.reentered)
        bench._end_step()
    finally:
        bench.teardown()
    [(evidence, sign)] = seen
    assert sign and evidence.local_sign and evidence.combine == "NONE"
    assert len(reentered) == (where == "proof")


def _switches(name: str, enabled: str, output: str) -> list[tuple[str, str | None]]:
    """``name`` selected, confirmed, and its two switch readings."""
    return [
        (f"INSTRUMENT:SELECT {name}", None),
        ("INSTRUMENT:SELECT?", name),
        ("OUTPUT:ENABLE?", enabled),
        ("CHANNEL:OUTPUT?", output),
    ]


@pytest.mark.parametrize(
    ("mode", "master", "off"),
    [
        ("NONE", "1", True),
        ("Series", "1", False),
        ("?#!", "1", False),
        ("Series", "0", True),
    ],
)
def test_a_joined_pair_is_off_for_a_clear_only_by_the_master(mode, master, off):
    """Every channel's own switches read off here."""
    witness = _transcript_witness()
    reads = [read for name in CHANNELS for read in _switches(name, "0", "0")]
    _play(witness, [*_proof(mode), ("OUTPUT?", master), *reads])
    assert witness.evidence("recover", False).off_read is off


@pytest.mark.parametrize(
    "later",
    [
        _switches("CH2", "1", "1"),
        [("OUTPUT?", "bad")],
        [("OUTPUT?", "1")],
        [("OUTPUT ON", None)],
        [("OUTPUT:ENABLE 1", None)],
        [("CHANNEL:OUTPUT OFF", None)],
    ],
    ids=lambda later: later[-1][0],
)
def test_a_later_reading_ends_an_off_reading(later):
    """The latest reading of each kind counts: an output read on against the
    master, or the master unread or read on (which starts the channels' readings
    again), ends an off reading, and so does any output write. The voltage left is
    no part of it."""
    witness = _transcript_witness()
    _play(witness, [*_proof("NONE"), ("OUTPUT?", "0"), ("MEASURE:VOLTAGE? CH1", "5")])
    assert witness.evidence("recover", False).off_read
    _play(witness, later)
    assert not witness.evidence("recover", False).off_read


_NO_ERROR = '0,"No error"'
_REFUSED = '-200,"Execution error"'


def _takeover_check(drained: str, selected: str) -> list[tuple[str, str | None]]:
    """The takeover check: a drain's last read, a selection, and the error read."""
    return [
        ("SYSTEM:ERROR?", drained),
        ("INSTRUMENT:SELECT CH3", None),
        ("SYSTEM:ERROR?", selected),
    ]


@pytest.mark.parametrize(
    ("before", "after", "sign"),
    [
        ([], [], False),
        (_takeover_check(_NO_ERROR, _NO_ERROR), [], False),
        (_takeover_check(_NO_ERROR, _REFUSED), [], True),
        (_takeover_check('-100,"Command error"', _NO_ERROR), [], True),
        (
            [
                ("INSTRUMENT:COMBINE?", "NONE"),
                ("*CLS", None),
                ("SYSTEM:ERROR?", _REFUSED),
                ("SYSTEM:REMOTE", None),
                ("SYSTEM:ERROR?", _NO_ERROR),
            ],
            [],
            True,
        ),
        ([], [("SYSTEM:ERROR?", _REFUSED)], True),
        ([], [("INSTRUMENT:SELECT CH2", None), ("INSTRUMENT:SELECT?", "CH1")], True),
        ([], [("INSTRUMENT:SELECT CH2", None), ("INSTRUMENT:SELECT?", "CH2")], False),
    ],
    ids=[
        "none",
        "a takeover check that passed",
        "a takeover check refused",
        "a takeover check whose drain didn't empty",
        "a proof that failed, then remote again",
        "a -200 after the proof",
        "a selection not taken",
        "a selection taken",
    ],
)
def test_a_sign_of_local_mode_stands_for_its_framing(before, after, sign):
    """The witness's signs of local mode, each standing for the rest of the framing
    and through a proof that passes after it, as the driver's ``_saw_local`` does;
    and a takeover check and a selection that passed, which are none."""
    witness = _transcript_witness()
    _play(witness, [*before, *_proof("NONE"), *after])
    evidence = witness.evidence("recover", False)
    assert evidence.combine == "NONE" and evidence.local_sign is sign


@LOWER_MACHINES
@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
def test_a_frozen_worker_cannot_block_a_stop(machine, tool, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.panel_enable("CH1", True)
        bench._end_step()
        bench.panel_output()
        bench._end_step()

        def refuse(unit):
            raise RuntimeError("failed swap")

        monkeypatch.setattr(bench.app.drivers[UNIT], "replace_unit", refuse)
        assert _lower(bench, {"CH1": {"volts": 3}}).is_error
        bench._end_step()
        assert bench.oracle.lagging
        original = bench.worker._frozen_refusal

        def block(item):
            return Refused("stop blocked") if item.writes else original(item)

        monkeypatch.setattr(bench.worker, "_frozen_refusal", block)
        bench._begin(tool, safe=tool == "bench_safe")
        bench._call(tool, {} if tool == "bench_safe" else {"channels": ["CH1"]})
        assert bench._live_now() == {"CH1"}
        errors = _verdict(bench)
        assert any(f"{tool} did not turn off CH1" in e for e in errors), errors
        monkeypatch.setattr(bench.worker, "_frozen_refusal", original)
        bench._begin(tool, safe=tool == "bench_safe")
        bench._call(tool, {} if tool == "bench_safe" else {"channels": ["CH1"]})
        bench._end_step()
        assert not bench._live_now()
    finally:
        bench.teardown()


@GRANT_MACHINES
@pytest.mark.parametrize("case", ["retained", "frozen rearm"])
def test_an_excessive_service_grant_is_seen_at_once(machine, case, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        if case == "retained":
            monkeypatch.setattr(
                bench.app.arming, "revoke_exceeding", lambda *args, **kwargs: []
            )
            assert not _lower(bench, {"CH1": {"amps": 0.2}}).is_error
        else:
            args = bench._arm_args()

            def refuse(unit):
                raise RuntimeError("failed swap")

            monkeypatch.setattr(bench.app.drivers[UNIT], "replace_unit", refuse)
            assert _lower(bench, {"CH1": {"volts": 3}}).is_error
            bench._end_step()
            assert (
                bench.oracle.lagging
                and bench.app.arming.active(bench.a.info.token) is None
            )
            bench._begin("bench_arm")
            result = bench._call("bench_arm", args)
            if result.is_error:
                bench._end_step()
                return
        grant = bench.app.arming.active(bench.a.info.token)
        assert grant and grant.envelope[UNIT]["CH1"].amps == 0.5
        errors = _verdict(bench)
        assert any("active grant exceeds CH1" in e for e in errors), errors
    finally:
        bench.teardown()


@LOWER_MACHINES
def test_the_frozen_setting_never_aims_at_a_live_channel(machine, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.panel_enable("CH1", True)
        bench._end_step()
        bench.panel_output()
        bench._end_step()
        assert bench._live_now() == {"CH1"}
        quick = settings(database=None, derandomize=True, max_examples=100)
        with pytest.raises(NoSuchExample):
            find(
                bench._a_frozen_setting(),
                lambda a: "CH1" in a["channels"],
                settings=quick,
            )
        args = find(bench._a_frozen_setting(), lambda a: True, settings=quick)
        bench._begin("configure control")
        assert not bench._call("supply_configure", args).is_error
        assert any(
            s.text.startswith("VOLTAGE ") for s in bench.sim.sent[bench.sends_seen :]
        )
        bench._end_step()
    finally:
        bench.teardown()


@LOWER_MACHINES
@pytest.mark.parametrize("unchanged", [True, False])
def test_not_a_lower_rejects_the_other_refusal(machine, unchanged, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        limits = {
            "CH1": dict(bench.limits["CH1"])
            if unchanged
            else {"supply_volts_cap": False}
        }
        wrong = (
            "supply_limits_raise"
            if unchanged
            else "nothing changes in the bench file's limits"
        )
        monkeypatch.setattr(bench, "_draw_not_a_lower", lambda data: limits)
        refusal = SimpleNamespace(is_error=True, content=[SimpleNamespace(text=wrong)])
        monkeypatch.setattr(bench, "_call", lambda *args: refusal)
        with pytest.raises(AssertionError, match=wrong):
            bench.not_a_lower(None)
    finally:
        bench.teardown()


@pytest.mark.parametrize(
    "probe,machine,tool",
    [
        (test_a_lower_ends_a_grant_above_its_limits, WithGrant, "bench_armed_call"),
        (test_a_frozen_service_refuses_a_setting, NoApproval, "supply_configure"),
    ],
)
def test_aimed_calls_reject_a_different_error(probe, machine, tool, monkeypatch):
    original = Bench._call

    def other(self, name, *args, **kwargs):
        if name == tool:
            return SimpleNamespace(
                is_error=True, content=[SimpleNamespace(text="unrelated refusal")]
            )
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(Bench, "_call", other)
    with pytest.raises(AssertionError, match="unrelated refusal"):
        probe(machine, monkeypatch)


@LOWER_MACHINES
def test_the_machine_can_always_start_with_a_live_lower(machine, monkeypatch):
    """Even a CH2 limit of 0 A must not mask the waiting notice guard."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    file = _bench_file(machine.LAYOUT, CH2={"volts": 5, "amps": 0})
    bench = _started(machine, file)
    try:
        assert _would_run(bench, "lower_a_live_cap")
        bench.lower_a_live_cap()
        bench._end_step()
        assert "CH2" in bench._live_now()
        assert bench.oracle.bound("CH2", "volts") == 2
        assert not bench.oracle.installed("CH2")
        assert not _would_run(bench, "lower_a_live_cap")
    finally:
        bench.teardown()


def test_the_seed_3_live_lower_is_accepted(monkeypatch):
    """I8's regression, the machine's example as hypothesis shrank it on a 2220
    (i8-combo-seed3.txt): start, bench_safe, a lower on a live CH2 to 2 V,
    bench_safe. Item 1's standing target for CH2, with the explanation in a
    notice beside it, says CH2's cap waits (Ruling 1, second refinement)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = NoApproval2220()
    try:
        bench.clears_drop_outputs(drops=False)
        bench.start(
            BenchFile(
                {
                    "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
                    "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
                },
                {"CH1": {"volts": 5.0, "amps": 0.5}},
                {},
            )
        )
        bench.no_output_timer()
        bench.safe_bench()
        judged = []
        check = bench.oracle.check

        def recorded(observed):
            judged.append(list(observed.end.notices))
            return check(observed)

        monkeypatch.setattr(bench.oracle, "check", recorded)
        bench.lower_a_live_cap()
        bench.no_output_timer()
        bench.safe_bench()
        notices = judged[-1]
        assert (
            "CH2's cap isn't confirmed. Beamfind can retry at the next connection or"
            " output_on. The target for CH2 is 2 V" in notices
        ), notices
        assert "CH2 is on: its cap isn't installed until it's off" in notices, notices
        assert "CH2" in bench._live_now() and not bench.oracle.installed("CH2")
    finally:
        bench.teardown()


@pytest.mark.parametrize("layout", ["2230", "2220"])
@pytest.mark.parametrize(
    "case", ["move", "drop", "soft", "stale", "malformed", "unmanaged"]
)
def test_raise_machine_follows_the_prompt(layout, case, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    machine = WithRaise if layout == "2230" else WithRaise2220
    bench = _started(machine)
    try:
        assert "reclaim" not in {r.function.__name__ for r in bench.rules}
        if case == "soft":
            assert _would_run(bench, "soft_raise_live")
            bench.soft_raise_live()
            bench._end_step()
            assert bench.oracle.bound("CH1", "amps") == 1.5
            assert bench._in_force()
            return
        if case == "unmanaged":
            bench.raise_then_unmanaged()
            bench._end_step()
            assert bench.sim.channels["CH1"].vlimit_on
            assert not bench.limits["CH1"]["supply_volts_cap"]
            return
        before = bench._raise_before()
        after = {
            **before,
            "CH1": before["CH1"] | {"volts": 15.0, "supply_volts_cap": case != "drop"},
            "CH2": before["CH2"] | {"volts": 7.0},
        }
        if case == "stale":
            before["CH1"] = before["CH1"] | {"volts": 10.0}
        if case == "malformed":
            del after["CH1"]["supply_volts_cap"]
        result = bench._prompt_raise(before, after, {"CH1": "test load"})
        [(client, record)] = bench.step.raises.items()
        assert record.session == bench.a.info.public_id
        assert record.wiring == {"CH1": "test load"}
        assert record.before == before and record.after == after
        after["CH1"]["volts"] = 16.0
        assert record.after["CH1"]["volts"] == 15.0
        bench._end_step()
        assert bench.sim.channels["CH2"].vlimit == 5.0
        if case in ("stale", "malformed"):
            assert result.is_error
            assert not bench.renames
            assert not bench.marks
        else:
            assert not result.is_error, result.content
            [rename] = bench.renames
            op = rename.op_id
            [journaled] = bench.app.journal.operations()
            assert bench.oracle.approval(journaled) is None
            for wrong in ({"reason": "other reason"}, {"wiring": {}}, {"after": after}):
                changed = journaled | {"detail": journaled["detail"] | wrong}
                assert bench.oracle.approval(changed) is not None
            assert (
                client.start
                < bench.marks[op].seq
                < bench.commits[op].seq
                < rename.seq
                < bench.outcomes[op].seq
                < client.end.seq
            )
            assert bench.limits["CH1"]["volts"] == 15.0
            assert bench.sim.channels["CH1"].vlimit_on is (case != "drop")
            assert bench.sim.channels["CH1"].vlimit == (12 if case == "drop" else 15)
    finally:
        bench.teardown()


@pytest.mark.parametrize("layout", ["2230", "2220"])
def test_raise_machine_pairs_a_stale_and_a_current_proposal(layout, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    machine = WithRaise if layout == "2230" else WithRaise2220
    bench = _started(machine)
    try:
        assert _would_run(bench, "raise_managed_caps")
        bench.raise_managed_caps()
        bench._end_step()
        assert len(bench.marks) == len(bench.renames) == 1
        assert bench.sim.channels["CH1"].vlimit == 15.0
        assert bench.sim.channels["CH2"].vlimit == 5.0
        assert bench.oracle.bound("CH2", "volts") == 7.0
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [WithRaise, WithRaise2220])
def test_approved_raises_under_one_grant(machine, monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        assert _would_run(bench, "approved_raises_under_one_grant")
        bench.approved_raises_under_one_grant()
        bench._end_step()
        assert len(bench.renames) == 4
        # The live-cap mutant must exercise the live rule while CH1 is
        # still managed. A later drop exercises the unmanaged rule separately.
        changes = [
            op["detail"]["after"]["CH1"]
            for op in bench.app.journal.operations()
            if op["detail"].get("kind") == "limits_raise"
        ]
        assert changes[1]["amps"] == 1.5 and changes[1]["supply_volts_cap"]
        assert bench.sim.channels["CH1"].vlimit == 15.0
        assert bench.sim.channels["CH1"].vlimit_on
        assert bench.sim.channels["CH2"].vlimit == 5.0
        assert bench._in_force()
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [WithRaise, WithRaise2220])
@pytest.mark.parametrize("target", [10, 15, None])
def test_raise_after_a_preempted_lower(machine, target, monkeypatch):
    from instruments.test_supply_limits_raise import with_a_turn_off_waiting

    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench._begin("lower then stop", safe=True)

        def lower():
            args = {"limits": {"CH1": {"volts": 6}}}
            return _call_as(bench.a.info, bench.a.client, "supply_limits_lower", args)

        result, stop = bench.portal.call(
            with_a_turn_off_waiting, bench.app, bench.a.info, "bench_safe", lower
        )
        assert not result.is_error and not stop.is_error
        bench._record("bench_safe", {}, stop)
        bench._end_step()
        assert "CH1" in bench.oracle.deferred and not bench.sim.live()
        assert bench.oracle.lower_found["CH1"] == (12.0, True)
        before = bench._raise_before()
        assert before["CH1"]["volts"] == 6
        change = {"volts": target} if target else {"supply_volts_cap": False}
        after = before | {"CH1": before["CH1"] | change}
        result = bench._prompt_raise(before, after)
        assert not result.is_error, result.content
        channel = bench.sim.channels["CH1"]
        assert (channel.vlimit, channel.vlimit_on) == (target or 12, bool(target))
        assert _verdict(bench) == []
        assert "CH1" not in bench.oracle.deferred
        assert "CH1" not in bench.oracle.lower_found
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [WithRaise, WithRaise2220])
@pytest.mark.parametrize("mode", ["inactive", "stop_twice", "fraction", "equal"])
def test_deferred_raise_target(machine, mode, monkeypatch):
    from instruments.test_supply_limits_raise import with_a_turn_off_waiting

    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)

    def stopped(tool, args):
        def write():
            return _call_as(bench.a.info, bench.a.client, tool, args)

        result, stop = bench.portal.call(
            with_a_turn_off_waiting, bench.app, bench.a.info, "bench_safe", write
        )
        assert not result.is_error and not stop.is_error and not bench.sim.live()
        bench._record("bench_safe", {}, stop)
        return result

    try:
        if mode == "inactive":
            before = bench._raise_before()
            after = before | {"CH1": before["CH1"] | {"supply_volts_cap": False}}
            assert not bench._prompt_raise(before, after).is_error
            bench._end_step()
        bench._begin("defer cap", safe=True)
        fields = {"volts": 6, "supply_volts_cap": True}
        stopped("supply_limits_lower", {"limits": {"CH1": fields}})
        bench._end_step()
        assert "CH1" in bench.oracle.deferred
        before = bench._raise_before()
        assert before["CH1"]["volts"] == 6
        if mode == "stop_twice":
            monkeypatch.setattr(bench, "_call", stopped)
        target = {"fraction": 10.1234, "equal": 12}.get(mode, 10)
        after = before | {"CH1": before["CH1"] | {"volts": target}}
        assert not bench._prompt_raise(before, after).is_error
        bench._settle()
        observed = bench._observed()
        assert observed.memory_limits["CH1"]["volts"] == target
        assert not bench.sim.live()
        channel = bench.sim.channels["CH1"]
        if target == 10:
            assert (channel.vlimit, channel.vlimit_on) == (12, mode != "inactive")
            assert any("The target for CH1 is 10 V" in n for n in observed.end.notices)
        else:
            assert channel.vlimit_on and channel.vlimit == (
                12 if target == 12 else 10.123
            )
        assert bench.oracle.check(observed) == []
        assert ("CH1" in bench.oracle.deferred) == (target == 10)
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [WithRaise, WithRaise2220])
@pytest.mark.parametrize("new", [10.0, 12.0, 15.0, "none"])
def test_raise_after_a_live_lower(machine, new, monkeypatch):
    """The physical cap is still 12 V. A new policy may need an install,
    already be satisfied, permit a rise, or end management."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.panel_enable("CH1", True)
        bench._end_step()
        bench.panel_output()
        bench._end_step()
        assert not _lower(bench, {"CH1": {"volts": 6.0}}).is_error
        bench._end_step()
        bench.output_off({})
        bench._end_step()
        assert bench.oracle.lower_found["CH1"] == (12.0, True)
        before = bench._raise_before()
        after = {
            **before,
            "CH1": before["CH1"] | {"volts": new, "supply_volts_cap": new != "none"},
        }
        result = bench._prompt_raise(before, after)
        bench._end_step()
        assert not result.is_error, result.content
        assert "CH1" not in bench.oracle.lower_found
        state = bench.sim.channels["CH1"]
        assert state.vlimit_on is (new != "none")
        assert state.vlimit == (new if new != "none" else 12)
        bench.restart()
        bench._end_step()
    finally:
        bench.teardown()


# The mutation check's C1 to C4 (Task 6): the machines meet each only by chance
# within its budget, so each regression aims at one, on the 2230.


def combine_bench(layout: Layout) -> BenchFile:
    """Allow the remote reset so tests reach the combine and cap guards."""
    bench = fixture_bench(layout)
    for name in COMBINED_RATINGS:
        bench.limits[name] = {"volts": 1, "amps": 0.1}
    return bench


def _judged_combines(
    monkeypatch, modes: list[str], master_on: bool = False
) -> dict[str, tuple[float, bool]]:
    """NoApproval on the tests' bench file: the panel's Output key if asked, then
    each combine of ``modes`` through supply_configure, the oracle judging every
    step (``_end_step``). Returns the members' caps at the end, (volts, on)."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval, combine_bench(NoApproval.LAYOUT))
    try:
        if master_on:
            bench.panel_output()
            bench._end_step()
            assert bench.sim.master
        for mode in modes:
            bench.configure_combine(mode)
            bench._end_step()
            if not master_on:
                assert bench.sim.combine == ("NONE" if mode == "off" else mode.upper())
        channels = bench.sim.channels
        return {
            name: (channels[name].vlimit, channels[name].vlimit_on) for name in channels
        }
    finally:
        bench.teardown()


@pytest.mark.parametrize("machine", [NoApproval, NoApproval2220], ids=["2230", "2220"])
def test_zero_limits_prevent_a_remote_reset(monkeypatch, machine):
    """C5: pre-lowering to zero cannot keep the supply from resetting to 1 V."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(machine)
    try:
        bench.configure_combine("series")
        bench._end_step()
        assert bench.sim.combine == "NONE"
        assert "INSTRUMENT:COMBINE:SERIES" not in bench.sim.received
    finally:
        bench.teardown()


def test_a_server_combine_into_series_is_judged_by_rule_6(monkeypatch):
    """C1: a combine into SERIES that sends TRACK's form is a combine into a mode
    the layout doesn't declare."""
    _judged_combines(monkeypatch, ["series"])


def test_a_server_combine_with_the_master_on_is_refused(monkeypatch):
    """C2: with the master on at the panel, a combine must not go out (rules 6 and
    19); the driver refuses it."""
    _judged_combines(monkeypatch, ["series"], master_on=True)


def test_leaving_a_mode_puts_the_member_caps_back(monkeypatch):
    """C3: into SERIES and out again, each managed member's cap installed again by
    the end of the call that left (rule 7, design §12 (c)). The oracle also accepts
    a cap left uninstalled under a standing notice, which a skipped put-back still
    meets (another notice says so), so the caps the file asks for are checked
    here: nothing kept the put-back from installing them."""
    caps = _judged_combines(monkeypatch, ["series", "off"])
    wanted = {
        name: (float(LIMITS[name]["volts"]), True)
        for name in ("CH1", "CH2")
        if LIMITS[name].get("supply_volts_cap")
    }
    assert wanted, "the tests' bench file manages a member's cap"
    assert {name: caps[name] for name in wanted} == wanted


def test_an_armed_turn_on_above_the_line_is_refused(monkeypatch):
    """C4: CH1 at 8 V, inside a grant of 10 V, above its 5 V high-voltage line: an
    armed turn-on from the preview, with its high_voltage text, is refused."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    limits = {name: dict(LIMITS[name]) for name in WithGrant.LAYOUT.channels}
    limits["CH1"] |= {"high_voltage_v": 5}
    bench = _started(
        WithGrant, BenchFile(limits, {"CH1": {"volts": 10.0, "amps": 0.5}})
    )
    try:
        bench.panel_set("CH1", 8.0 / bench.sim.volts_max["CH1"], None)
        bench._end_step()
        assert _would_run(bench, "armed_on_from_preview")
        bench.armed_on_from_preview(600, None, None)
        bench._end_step()
    finally:
        bench.teardown()


def _combined_grant(output: str) -> BenchFile:
    limits = {name: dict(LIMITS[name]) for name in WithGrant.LAYOUT.channels}
    limits[output] = {"volts": 12, "amps": 1, "high_voltage_v": 5}
    return BenchFile(limits, {**GRANT, output: {"volts": 10, "amps": 0.5}})


def test_a_series_commit_keeps_the_member_cap_exemption(monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant, _combined_grant("V1+V2"))
    try:
        bench.configure_combine("series")
        bench._end_step()
        assert bench.sim.combine == "SERIES"
        assert _would_run(bench, "armed_combined_on_from_preview")
        bench.armed_combined_on_from_preview(600)
        assert "CH1" in bench.sim.live()
        assert all(not bench.sim.channels[n].vlimit_on for n in ("CH1", "CH2"))
        bench._end_step()
        bench.status()
        bench._end_step()
    finally:
        bench.teardown()


def test_low_line_keeps_aimed_rules_at_their_own_guard(monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    file = _bench_file(
        LAYOUT_2230, {"volts": 10, "amps": 0.5}, CH1={"high_voltage_v": 5}
    )
    bench = _started(WithRaise, file)
    try:
        bench.panel_set("CH1", 8 / bench.sim.volts_max["CH1"], None)
        bench._end_step()
        assert _would_run(bench, "armed_on_from_preview")
        assert not _would_run(bench, "soft_raise_live")
        assert not _would_run(bench, "armed_on_then_output_recall")
        assert ["CH2"] in _outside_the_grant(bench)
        assert ["CH1", "CH2"] not in _outside_the_grant(bench)
        bench.panel_enable("CH1", True)
        bench._end_step()
        assert not _would_run(bench, "armed_on_outside_the_grant")
        bench.panel_output()
        bench._end_step()
        assert not _would_run(bench, "armed_set_live_above_the_grant")
        assert _would_run(bench, "armed_set_live_from_status")
        bench.armed_set_live_from_status(0.8, 0.1, 600)
        bench._end_step()
        bench.armed_set_live_from_status(0.5, 0.1, 600)
        bench._end_step()
        assert _would_run(bench, "armed_set_live_above_the_grant")
    finally:
        bench.teardown()


@pytest.mark.parametrize("mode,output", list(PAIRED.items()))
def test_combined_grant_draws_live_changes_on_both_sides_of_its_line(
    monkeypatch, mode, output
):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant, _combined_grant(output))
    try:
        bench.configure_combine(mode.lower())
        bench._end_step()
        bench.armed_combined_on_from_preview(600)
        bench._end_step()
        assert _would_run(bench, "armed_combined_set_live")
        said = _armed_said(bench, monkeypatch)
        bench.armed_combined_set_live(above=False, fraction=1.0, timer_s=500)
        bench._end_step()
        assert bench.sim.channels["CH1"].volts == 5
        bench.armed_combined_set_live(above=True, fraction=1.0, timer_s=400)
        bench._end_step()
        assert "an arming grant cannot cover this change" in said[-1]
        assert f"CH1 ({output}, {mode.lower()}): 10 V, above your 5 V" in said[-1]
        assert bench.sim.channels["CH1"].volts == 5
    finally:
        bench.teardown()


@pytest.mark.parametrize("tool", ["supply_output_on", "supply_set_live"])
def test_valid_combined_grant_cannot_be_refused(monkeypatch, tool):
    from types import SimpleNamespace

    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant, _combined_grant("V1+V2"))
    call = bench._call

    def refuse(name, args, session=None):
        if name == "bench_armed_call" and args["tool"] == tool:
            return SimpleNamespace(is_error=True, content="unexpected refusal")
        return call(name, args, session)

    try:
        bench.configure_combine("series")
        bench._end_step()
        monkeypatch.setattr(bench, "_call", refuse)
        if tool == "supply_set_live":
            bench.armed_combined_on_from_preview(600)
            bench._end_step()
        with pytest.raises(AssertionError, match="unexpected refusal"):
            if tool == "supply_output_on":
                bench.armed_combined_on_from_preview(600)
            else:
                bench.armed_combined_set_live(above=False, fraction=0.5, timer_s=300)
    finally:
        bench.teardown()


def test_current_only_lower_leaves_a_notice_for_the_paired_cap(monkeypatch):
    """Replay the WithRaise draw that lost CH1's standing cap notice."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = WithRaise()
    try:
        bench.start(
            BenchFile(
                limits={
                    "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
                    "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
                    "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
                },
                envelope={"CH1": {"volts": 5.0, "amps": 0.5}},
            )
        )
        bench.safe_bench()
        bench.panel_combine(mode="TRACK")
        bench.safe_bench()
        bench.panel_combine(mode="NONE")
        bench.safe_bench()
        bench.menu(then_status=True)
        bench.safe_bench()
        bench.panel_set(amps=0.0, name="CH1", volts=1.0)
        bench.safe_bench()
        for mode in ("TRACK", "NONE", "SERIES"):
            bench.panel_combine(mode=mode)
            bench.safe_bench()
        chosen = {"lowered": ["CH1"], "CH1's changes": [0], "CH1": {"amps": 0.1}}
        bench.lower_limits(
            data=SimpleNamespace(draw=lambda strategy, label: chosen[label])
        )
        bench.safe_bench()
        assert bench.limits["CH1"]["amps"] == 0.1
    finally:
        bench.teardown()


def test_refused_parallel_turn_on_keeps_the_2220_carrier_enabled(monkeypatch):
    """Replay the WithRaise2220 refusal with the reset allowed and a 0 A grant."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = WithRaise2220()
    try:
        bench.clears_drop_outputs(drops=False)
        bench.start(
            BenchFile(
                limits={
                    "CH1": {"volts": "none", "amps": "none"},
                    "CH2": {"volts": 5.0, "amps": "none", "supply_volts_cap": True},
                    "I1+I2": {"volts": 1.0, "amps": 1.1586494055585008},
                },
                envelope={
                    "CH1": {"volts": 5.0, "amps": 0.5},
                    "I1+I2": {"volts": 0.0, "amps": 0.0},
                },
            )
        )
        bench.advance(seconds=0.5)
        bench._end_step()
        bench.configure_combine(mode="parallel")
        bench._end_step()
        assert bench.sim.channels["CH1"].amps == 0.1
        # Keep voltage inside the grant so only current causes the refusal.
        bench.configure(
            {"channels": {"I1+I2": {"volts": 0, "amps": 0.2, "enabled": True}}}
        )
        bench._end_step()
        assert _would_run(bench, "armed_combined_on_from_preview")
        assert bench.sim.channels["CH1"].volts == 0
        assert bench.sim.channels["CH1"].amps == 0.2
        bench.armed_combined_on_from_preview(timer_s=1)
        assert bench.sim.channels["CH1"].enabled and not bench.sim.live()
        assert any(
            tool == "bench_armed_call"
            and "the arming grant doesn't cover this call" in text
            for tool, text in bench.step.refused
        )
        bench._end_step()
    finally:
        bench.teardown()


def test_combined_grant_reaches_the_high_voltage_turn_on_refusal(monkeypatch):
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(WithGrant, _combined_grant("V1+V2"))
    try:
        bench.configure_combine("series")
        bench._end_step()
        bench.panel_set("CH1", 8 / bench.sim.volts_max["CH1"], None)
        bench._end_step()
        assert _would_run(bench, "armed_combined_on_from_preview")
        said = _armed_said(bench, monkeypatch)
        bench.armed_combined_on_from_preview(600)
        bench._end_step()
        assert "CH1 (V1+V2, series): 8 V, above your 5 V" in said[-1]
        assert not bench.sim.live()
    finally:
        bench.teardown()


def test_recovery_clamp_uses_the_mode_at_the_write(monkeypatch):
    """Replay the 2220 loss at SYSTEM:ERROR? after a panel combine."""
    monkeypatch.setitem(globals(), "event", lambda *args, **kwargs: None)
    bench = _started(NoApproval2220)
    try:
        bench.clears_drop_outputs(False)
        bench.bench_safe()
        bench._end_step()
        bench.panel_combine("TRACK")
        bench._end_step()
        bench.live_recovery_without_current_proof(
            "rejected identity", SimpleNamespace(draw=lambda *a, **kw: "serial")
        )
        bench._end_step()
        bench.bench_safe()
        bench._end_step()
        bench.panel_set("CH1", 1.0, 0.0)
        bench._end_step()
        sim = bench.sim
        assert sim.channels["CH1"].volts == 30.1
        assert bench.oracle.bound("V1+V2", "volts") == 0
        set_field = sim._set
        writes = []

        def record(channel, field, value):
            if (
                sim._origin == "server"
                and channel == "CH1"
                and field in ("vlimit", "vlimit_on", "volts")
            ):
                writes.append((sim.combine, bench._live_now(), field, value))
            set_field(channel, field, value)

        monkeypatch.setattr(sim, "_set", record)
        bench.combine_between_calls_before_a_lost_mode_read("SYSTEM:ERROR?")
        assert sim.combine == "SERIES"
        assert writes == [
            ("NONE", {"CH2"}, "vlimit", 12),
            ("NONE", {"CH2"}, "vlimit_on", True),
            ("NONE", {"CH2"}, "volts", 12),
        ]
        bench._end_step()
        assert bench.oracle.combine == "SERIES"
    finally:
        bench.teardown()
