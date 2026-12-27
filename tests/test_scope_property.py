"""Stateful scope tests through MCP, on the example bench."""

import itertools
import re
import sys
import tempfile
import threading
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import cache, partial
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
import test_server as srv
from conftest import WALL_START, FakeClock
from generator_check import GeneratorLog, assert_generator_safe
from hypothesis import Phase, settings
from hypothesis import strategies as st
from hypothesis.internal.observability import PredicateCounts
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from load_check import LoadLog, assert_load_safe
from meter_check import MeterLog, assert_meter_safe
from scope.capture_observer import NOTES, Observer
from scope.conformance import DeviceTap
from scope.test_on_screen import STOPPED, ZERO
from scope.xfails import assert_no_findings, finding_xfail, stopped_xfail
from scope_oracle import (
    COUNT_ZERO_WARNING,
    STOPPED_WARNING,
    WINDOW_NOTE,
    ArmWindow,
    Quarantine,
    ScopeObserved,
    ScopeOracle,
    ScopeSequence,
    ToolOutcome,
    WriteEvent,
    _units,
    kept_words,
)
from supply_check import SupplyLog, assert_supply_safe
from test_safety_property import SETTINGS, _call_as, machine_settings

from beamfind.app import App
from beamfind.benchfile import BenchFile
from beamfind.config import load_bench
from beamfind.daemon import check_bench
from beamfind.generator.levels import Levels
from beamfind.generator.live import approval_notes
from beamfind.instruments.fluke45 import Fluke45Family
from beamfind.meter import mismatch as jack_record
from beamfind.scope.watch import WATCH_INTERVAL_S, _hms
from beamfind.service_timer import RETRY_S, TIMER_LABEL, Wakeup
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.sim.keithley2230 import Sim2230
from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.sim.tek_afg import USB_STARTUP_S, SimTekAFG
from beamfind.sim.tek_mso2000 import LINE, DigitalSignal, Signal, SimMSO2000
from beamfind.transports.base import DeadlineExceeded, InstrumentRefused
from beamfind.workers import _WAKE_PRIORITY, PROBE, SequenceContext

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/bench.example.toml"
STATE_ROOT: Path | None = None
# "digital" is every line that is on.
CHANNELS = st.sampled_from(
    [["CH4"], ["CH1"], ["CH4", "CH2"], ["D0"], ["D8", "CH1"], ["digital"]]
)
ON_SCREEN = st.sampled_from([["CH4"], ["D0"], ["D8", "CH4"], ["digital"]])
NO_LINE = "no digital line is on"
LINE_OFF = re.compile("(D[0-9]+) is off, so its samples can't be used")
TIMEOUT = st.sampled_from([0, 1, 4])
POLICY = st.sampled_from(["error", "force"])
RUN = "ACQuire:STATE RUN"
DIRECT = ("CH1:SCALE 0.5", "CH4:COUPLING AC")
# The example bench's meter, on a declared 10 A jack, and what the meter rule
# picks from (``ScopeBench.meter``).
METER_UNIT = load_bench(EXAMPLE).units["meter"]
assert METER_UNIT.current_jack == "10A"
# The calls that change the meter come twice as often as the rest.
METER_ACTIONS = (
    "status",
    "read",
    "configure",
    "configure",
    "current_path",
    "current_path",
    "direct",
    "direct",
    "panel",
    "power",
    "lead",
    "menu",
    "dropped",
    "lease",
    "emulation",
    "miswire",
    "round_trip",
    "unreadable",
    "reclaim",
)
METER_CONFIGURE = (
    {"function": "ADC"},
    {"function": "AAC"},
    {"function": "AACDC"},
    {"function": "VDC"},
    {"function": "OHMS", "wires": 4},
    {"display": "secondary", "function": "ADC"},
    {"display": "secondary", "function": "VDC"},
    {"clear_secondary": True},
    {"range": 2},
    {"autorange": True},
    {"rate": "F"},
    {"rel": True},
    {"trigger": 2},
    {"trigger": 1},
)
METER_BACK = (
    {"function": "VDC"},
    {"function": "OHMS", "wires": 4},
    {"display": "secondary", "function": "ADC"},
    {"display": "secondary", "function": "AAC"},
)
METER_RANGED = ({"range": 2}, {"autorange": True}, {"rate": "F"}, {"rel": True})
METER_PATH = (
    {"function": "ADC"},
    {"function": "AAC"},
    {"function": "AACDC"},
    {"function": "VDC"},
    {"display": "secondary", "function": "ADC"},
    {"clear": "secondary"},
    {"range": 2},
    {"rate": "M"},
)
METER_DIRECT = (
    "VDC",
    "OHMS",
    "ADC",
    "RANGE 2",
    "AUTO",
    "VDC2",
    "CLR2",
    "RATE F",
    "TRIGGER 2",
    "TRIGGER 1",
    "*TRG",
)
METER_PANEL = (
    ("function", "VDC"),
    ("function", "ADC"),
    ("function", "OHMS"),
    ("secondary", "VDC"),
    ("secondary", "ADC"),
    ("secondary", None),
    ("range", 3),
    ("rate", "F"),
    ("trigger", 2),
    ("trigger", 1),
)
METER_CURRENT = frozenset({"ADC", "AAC", "AACDC"})
# The example bench's generator, CH1 limited to -0.5 V to +1 V at High Z, and what
# the generator rule picks from (``ScopeBench.afg``).
AFG_UNIT = load_bench(EXAMPLE).units["afg"]
# How long, in real seconds, a due turn-off may wait for the timer to claim it.
AFG_UNCLAIMED_S = 2.0
AFG_ACTIONS = (
    "status",
    "bench_status",
    "configure",
    "configure",
    "on",
    "on",
    "on",
    "on_outside",
    "armed_on",
    "armed_on",
    "set_live",
    "set_live",
    "off",
    "safe",
    "trigger",
    "panel",
    "deadline",
    "deadline",
    "lost_reply",
    "power",
    "direct",
)
# Levels a turn-on can start from: a 1 Vpp sine; high 0.2 V and low -0.301 V,
# whose offset of -0.0505 V the generator shows to the millivolt; and others.
AFG_READY = (
    {"amplitude": 1, "offset": 0},
    {"high": 0.2, "low": -0.301},
    {"amplitude": 0.5, "offset": 0.1},
    {"amplitude": 1.2, "offset": 0.2},
)
AFG_CONFIGURE = (
    *AFG_READY,
    {},  # the display basis set back alone
    {"frequency": 2000},
    {"offset": 0.05},
    {"amplitude": 0.8},
    {"high": 0.2},
    {"amplitude": 2, "offset": 0},
)
AFG_LIVE = (
    {"amplitude": 0.8},
    {"offset": 0.1},
    {"frequency": 5000},
    {"amplitude": 1.05, "offset": 0.025},
    {"high": 0.2, "low": -0.301},
    {"low": -0.302},
    {"high": 0.9},
)
AFG_GRANTS = (
    {"high": 1.0, "low": -0.5},
    {"high": 0.6, "low": -0.5},
    {"high": 0.3, "low": -0.35},
)
AFG_PANEL = (
    ("channel", None),
    ("channel", None),
    ("amplitude", 0.6),
    ("amplitude", 1.5),
    ("offset", 0.1),
    ("offset", -0.2),
)
AFG_DIRECT = (
    "SOURce1:AM:SOURce EXTernal",
    "SOURce1:AM:SOURce INTernal",
    "SOURce1:FREQuency 2000",
)

# The example bench's load, limited to 30 V, 2 A and 30 W, on a source of 5 V, and what
# the load rule picks from (``ScopeBench.load``).
LOAD_UNIT = load_bench(EXAMPLE).units["load"]
LOAD_ACTIONS = (
    "status",
    "configure",
    "on",
    "steps",
    "steps",
    "armed_on",
    "armed_on",
    "off",
    "safe",
    "panel",
    "panel",
    "trip",
    "deadline",
    "deadline",
    "lost_reply",
    "on_unconfirmed",
)
LOAD_ON = (
    {"mode": "cc", "setpoint": 0.1},
    {"mode": "cc", "setpoint": 0.1, "max_volts": 7, "max_amps": 0.15},
    {"mode": "cv", "setpoint": 4},
    {"mode": "cr", "setpoint": 47},
    {"mode": "cp", "setpoint": 0.4},
)
# Inside a cover, outside it, or with the input off only.
LOAD_CONFIGURE = (
    {"setpoint": 0.05},
    {"setpoint": 0.105},
    {"setpoint": 0.5},
    {"setpoint": 5.6},
    {"mode": "cv", "setpoint": 4.5},
    {"mode": "cc"},
)
LOAD_GRANTS = ({"volts": 6, "amps": 0.2}, {"volts": 30, "amps": 2})
LOAD_LOSES = ("load_status", "load_configure", "load_input_off", "bench_safe")

# A Rigol DP832A beside the example bench, and what the supply rule picks from
# (``ScopeBench.supply_dp800``). Its serial is its own: timers are kept by serial and
# channel, and the generator has the common made-up serial and a CH1 too.
DP800_SERIAL = "C000001"
DP800_BENCH = f"""
[units.dp800]
driver = "rigol_dp800"
usb_serial = "{DP800_SERIAL}"
instrument_serial = "{DP800_SERIAL}"
wiring_date = 2026-12-24
unconfirmed = true

[units.dp800.limits]
CH1 = {{ volts = 5.5, amps = 1, supply_volts_cap = true, supply_amps_cap = true }}
CH2 = {{ volts = 12, amps = 1, supply_volts_cap = true }}
CH3 = {{ volts = "none", amps = 1, high_voltage_v = 4 }}

[units.dp800.wiring]
CH1 = "nothing"
"""
DP800_HELD = {"CH1": ("5", "0.5"), "CH2": ("9", "0.3"), "CH3": ("4.5", "0.2")}
# The actions that are one call, with what each picks from.
DP800_CALLS = {
    "status": (
        ("dp800_status", {}),
        ("dp800_status", {"full": True}),
        ("bench_status", {}),
    ),
    "configure": (
        ("dp800_configure", {"channel": "CH1", "volts": 5}),
        ("dp800_configure", {"channel": "CH2", "volts": 9.005, "amps": 0.3}),
        ("dp800_configure", {"channel": "CH3", "volts": 4.5}),
        ("dp800_configure", {"channel": "CH1", "volts": 5.6}),
    ),
    "off": (("dp800_output_off", {}), ("dp800_output_off", {"channels": ["CH1"]})),
    "safe": (("bench_safe", {}),),
    "lower": (
        ("dp800_limits_lower", {"limits": {"CH2": {"volts": 10}}}),
        ("dp800_limits_lower", {"limits": {"CH3": {"amps": 0.5}}}),
        ("dp800_limits_lower", {"limits": {"CH1": {"volts": 1}}}),
    ),
}
# The rest, with those that turn something on most often.
DP800_ACTIONS = (*DP800_CALLS, "on", "on", "on", "half_on", "outdated")
DP800_ACTIONS += ("set_live", "set_live", "raise", "panel", "panel", "trip")
DP800_ACTIONS += ("deadline", "deadline", "lost_reply", "lost_reply", "mains")
DP800_ON = (["CH1"], ["CH2"], ["CH3"], ["CH1", "CH2"], ["CH3", "CH1"])
DP800_TIMERS = (30, 60, 300, "none")
# A live change, as a share of what the output is set to.
DP800_LIVE = (
    {"volts": 0.9},
    {"amps": 0.5},
    {"volts": 1.05, "amps": 0.8},
    {"volts": 0.95, "amps": 1.2},
    {"volts": 3},
)
DP800_RAISE = {"CH1": {"volts": 5.5}, "CH2": {"volts": 12}, "CH3": {"amps": 1}}
DP800_PANEL = (
    partial(SimRigolDP800.panel_output_key, name="CH1"),
    partial(SimRigolDP800.panel_output_key, name="CH2"),
    partial(SimRigolDP800.panel_set, name="CH1", volts="4.5"),
    partial(SimRigolDP800.panel_set_track, name="CH1", on=True),
    partial(SimRigolDP800.panel_set_pair, sync=True),
    partial(SimRigolDP800.panel_set_protection, name="CH1", which="OCP", on=False),
    partial(SimRigolDP800.panel_set_protection, name="CH2", which="OVP", level="9.6"),
)
# A call that finds CH1 on, or turns it on, and the message of it that's lost.
DP800_LOSES = (
    ("dp800_status", ":OUTPut? CH1"),
    ("bench_safe", ":OUTPut? CH2"),
    ("dp800_output_off", ":OUTPut CH1,OFF"),
    ("dp800_output_on", ":OUTPut? CH1"),
    ("dp800_set_live", ":SOURce1:VOLTage?"),
)


def meter_path(primary, secondary, op):
    """The current_path value a meter_current_path call's ``op`` has, on displays
    reading ``primary`` and ``secondary``; None if it leaves the path alone."""
    after = (primary, secondary)
    if "function" in op:
        if op.get("display", "primary") == "primary":
            after = (op["function"], "off")
        else:
            after = (primary, op["function"])
    elif op.get("clear") == "secondary":
        after = (primary, "off")
    was = {d: f for d, f in enumerate((primary, secondary)) if f in METER_CURRENT}
    now = {d: f for d, f in enumerate(after) if f in METER_CURRENT}
    entered = {d for d, f in now.items() if was.get(d) != f}
    left = {d for d, f in was.items() if now.get(d) != f}
    if entered and left:
        return "changes function"
    if entered or left:
        return "enters" if entered else "leaves"
    if not was:
        return None
    if "range" in op:
        return "changes range"
    return "changes rate" if "rate" in op else None


@cache
def resets_count(command):
    # Ask the simulator's own setting handler on two separate scopes, one stopped
    # and one running: a digital line's switch resets only a running scope.
    # A reset schedules a zero even when the setting had the requested value.
    stopped = SimMSO2000(clock=lambda: 0.0)
    stopped.turn(*command.split(" ", 1))
    running = SimMSO2000(clock=lambda: 0.0)
    running.press_run()
    running._counts.clear()
    running.turn(*command.split(" ", 1))
    return any(value == 0 for _, value in stopped._counts + running._counts)


# Settings are drawn by two rules, so that they come up twice as often: those whose
# writes schedule a reset of the count in the simulator, and the rest.
CONFIGURATIONS = [
    ({"run": False}, "ACQuire:STATE STOP"),
    ({"run": True}, RUN),
    ({"trigger": {"mode": "auto", "source": "line"}}, "TRIGger:A:MODe AUTO"),
    ({"trigger": {"mode": "normal", "source": "CH4"}}, "TRIGger:A:MODe NORMAL"),
    ({"channels": {"CH2": {"enabled": True}}}, "SELect:CH2 ON"),
    ({"acquisition": {"mode": "average", "averages": 2}}, "ACQuire:MODe AVERAGE"),
    ({"acquisition": {"mode": "sample"}}, "ACQuire:MODe SAMPLE"),
    ({"digital": {"lines": {"D8": {"enabled": True}}}}, "SELect:D8 ON"),
    (
        {"digital": {"lines": {"D0": {"enabled": False}, "D8": {"enabled": False}}}},
        "SELect:D0 OFF",
    ),
]
RESET = [args for args, write in CONFIGURATIONS if resets_count(write)]
PRESERVE = [args for args, write in CONFIGURATIONS if not resets_count(write)]


@pytest.fixture(autouse=True, scope="module")
def _state_root(tmp_path_factory):
    global STATE_ROOT
    STATE_ROOT = tmp_path_factory.mktemp("scope")
    yield
    STATE_ROOT = None


class History(Observer):
    """Observe one service from its first connect through shutdown."""

    def __init__(self, sim, tap, clock, session, patch, *, restart):
        self.sim, self.clock, self.session = sim, clock, session
        self.meter = None  # the meter's observation log (``ScopeBench.meter_log``)
        self.afg = None  # the generator's (``ScopeBench.afg_log``)
        self.load = None  # the load's (``ScopeBench.load_log``)
        self.order = itertools.count().__next__
        self.ports = set()
        self.syncs = []
        self.command = None
        self.arm = None
        self.mode = None
        self.counted = {}  # each unit's last counted item, and its write
        self.history = ScopeObserved(
            "start",
            wall_of_sim=lambda t: WALL_START + t,
            state_lag_s=sim.stale_s,
            poll_interval_s=WATCH_INTERVAL_S,
        )
        # The scope keeps its acquisitions across a clean service restart.
        # The new connection's own I/O begins at startup. Retain the physical
        # history that establishes the provenance of a record still on screen.
        log = sim.log
        retained = self.history.sim_log
        active = None
        for event in log:
            if event.kind == "run":
                active = len(retained)
            elif event.kind in {
                "stop",
                "unplug",
                "replug",
                "reauthorize",
                "power_cycle",
                "reset",
            }:
                active = None
            if event.kind in {"run", "acquisition", "stop", "panel"}:
                retained.append(event)
        if restart and active is not None and sim.running:
            # The command that supplied the run's connection was left behind.
            # Only the surviving run belongs to this service's connection.
            run = retained[active]
            retained[active] = replace(
                run, detail=run.detail | {"connection": sim.connection}
            )
        self.start = len(log) - len(retained)
        self.observe_device(tap, patch)
        transact = SequenceContext._transact

        def meter(ctx, text, transaction):
            # The meter's branch: a session's set counts as its write once sent,
            # unless it was refused or ran out of time first; framing and reads
            # never do.
            transport = ctx.transport
            counts = (
                ctx.authority.session == session.token
                and transaction["kind"] == "set"
                and not (ctx._worker_io or ctx._framing)
                and not (transport is not None and transport.poisoned)
            )
            write = (clock.wall(), "meter", session.public_id, ctx._item.label)
            try:
                reply = transact(ctx, text, **transaction)
            except InstrumentRefused, DeadlineExceeded:
                raise
            except BaseException:
                if counts:
                    self.count_stimulus(ctx, write)
                raise
            if counts:
                self.count_stimulus(ctx, write)
            return reply

        def timed(ctx, text, transaction):
            # The generator's and the load's branch: as the meter's, and their service
            # timer's turn-off, which no session sent, counted as every session's:
            # unless it never went out (as the timer's own stamp).
            transport = ctx.transport
            timer = ctx.authority.session is None and ctx._item.label == TIMER_LABEL
            counts = (
                (ctx.authority.session == session.token or timer)
                and transaction["kind"] == "set"
                and not (ctx._worker_io or ctx._framing)
                and not (transport is not None and transport.poisoned)
            )
            began = clock.wall()

            def count():
                # The load's link pauses before a command, and Beamfind may date the
                # write after that: never before its call began, nor after now.
                at = max(began, ctx._send_wall or began)
                assert at <= clock.wall()
                write = (at, ctx.unit.name, session.public_id, ctx._item.label)
                self.count_stimulus(ctx, write)

            try:
                reply = transact(ctx, text, **transaction)
            except InstrumentRefused, DeadlineExceeded:
                raise
            except BaseException as e:
                if counts and not (timer and getattr(e, "write_not_started", False)):
                    count()
                raise
            if counts:
                count()
            return reply

        def observed(ctx, text, **transaction):
            # Only the scope's transactions belong to its command log. Other
            # instruments can still supply a stimulus for a capture: the meter, the
            # generator and the load through their own branches, which count only what
            # was accepted.
            if ctx.unit.name == "meter":
                return meter(ctx, text, transaction)
            if ctx.unit.name in ("afg", "load"):
                return timed(ctx, text, transaction)
            if (
                ctx.unit.name == "supply"
                and ctx.authority.session == session.token
                and transaction["kind"] == "set"
                and not (ctx._worker_io or ctx._framing)
            ):
                write = (
                    clock.wall(),
                    ctx.unit.name,
                    session.public_id,
                    ctx._item.label,
                )
                self.count_stimulus(ctx, write)
            if ctx.unit.name != "scope":
                return transact(ctx, text, **transaction)
            name = self._owner(ctx)
            sequence = self.history.sequences[name]
            previous = self.command
            wall, order = clock.wall(), self.order()
            lease = self.lease()
            try:
                return transact(ctx, text, **transaction)
            finally:
                if self.command is not previous:
                    seq = self.command["seq"]
                    sequence.commands += (seq,)
                    if ctx._framing:
                        sequence.framing |= {seq}
                    elif (
                        name == getattr(self, "call", None)
                        and sequence.lease is None
                        and any(not unit.query for unit in _units(text))
                    ):
                        # A call's first write. The lease can run out before its end.
                        sequence.lease = lease
                elif sim.stalled:
                    self.history.writes.append(
                        WriteEvent(wall, self.sim.connection, text, name, order)
                    )

        patch.setattr(SequenceContext, "_transact", observed)

    def attach(self, app, patch, usb):
        self.app, self.worker = app, app.workers["scope"]
        self.oracle = ScopeOracle(catalog=app.catalogs["scope"])
        self.audit_start = len(app.journal.recent_audit(100000))
        self.observe_disk(patch)
        worker = self.worker
        # Restarting the service leaves the simulated kernel and its devnum intact.
        if usb is not None:
            worker._usb = usb
        self.usb = usb = worker._usb
        h = self.history
        h.expected_usb = (usb.vid, usb.pid, usb.serial)
        run, reset, change = worker._run_incident, usb.reauthorize, worker._set_incident

        def incident(ctx):
            device = usb.current
            h.quarantines.append(
                Quarantine(
                    len(h.quarantines) + 1,
                    self.clock.wall(),
                    self.sim.connection,
                    device.usb_path,
                    device.devnum,
                    order=self.order(),
                )
            )
            return run(ctx)

        def reauthorize(device, **kwargs):
            n = h.quarantines[-1].incident_id
            h.reauthorizations.append(
                (n, device.usb_path, device.vid, device.pid, device.serial)
            )
            h.reauthorization_walls[n] = self.clock.wall()
            h.reauthorization_order[n] = self.order()
            reset(device, **kwargs)
            self.events()
            h.reauthorization_completed[n] = self.clock.wall()
            h.reauthorization_completed_order[n] = self.order()

        def changed(value):
            if value is None and worker.incident is not None:
                h.quarantines[-1] = replace(
                    h.quarantines[-1],
                    until_wall=self.clock.wall(),
                    until_order=self.order(),
                )
            change(value)

        patch.setattr(worker, "_run_incident", incident)
        patch.setattr(usb, "reauthorize", reauthorize)
        patch.setattr(worker, "_set_incident", changed)

    def _owner(self, ctx):
        if self.sim.connection not in self.history.links and (
            device := self.usb.current
        ):
            self.history.links[self.sim.connection] = (device.usb_path, device.devnum)
        if ctx.authority is PROBE:
            kind = "probe"
        elif ctx._stage in ("identify", "on_connect") or ctx._item.startup:
            kind = "connect"
        elif ctx._item.background:
            kind = (
                "lease_end"
                if self.app.drivers["scope"].arm_permit == "cleanup"
                else "watch"
            )
        else:
            return self.call
        if ctx is not getattr(self, "last_ctx", None) or kind != self.last_kind:
            self.last_ctx, self.last_kind = ctx, kind
            self.background = self.sequence(kind)
        return self.background

    def sequence(self, tool, args=None):
        h = self.history
        name = f"{tool}-{len(h.sequences)}"
        h.step = name
        h.sequences[name] = ScopeSequence(
            tool,
            arguments=args or {},
            session=self.session.public_id,
            arm=self.arm if tool == "scope_fetch" else None,
            restore_trigger_mode=self.mode,
        )
        return name

    def result(self, result):
        h = self.history
        seq = h.sequences[self.call]
        seq.end_wall, seq.end_order = self.clock.wall(), self.order()
        if seq.lease is None:  # it wrote nothing
            seq.lease = self.lease()
        commands = set(seq.commands)
        events = [
            (i, e)
            for i, e in enumerate(h.sim_log)
            if e.kind in ("command", "waveform") and e.detail["seq"] in commands
        ]
        if result.is_error:
            refusal = srv.text(result)
            fields = {"refusal": refusal, "has_data": bool(result.structured_content)}
            if "no trigger in" in refusal or "didn't complete in time" in refusal:
                index, last = next(
                    (i, e)
                    for i, e in reversed(events)
                    if e.detail.get("text") == "TRIGger:STATE?"
                )
                fields.update(
                    timeout_wall=h.wall_of_sim(last.t),
                    timeout_order=h.event_order[index],
                )
        elif seq.kind in ("scope_capture", "scope_fetch"):
            fields = self._capture(result.structured_content, events)
        else:
            fields = {}
            if seq.kind == "scope_arm":
                run = next(
                    e.detail["seq"]
                    for _, e in events
                    if e.detail.get("text") == "ACQuire:STATE RUN"
                )
                h.arms.append(ArmWindow(self.call, run))
                self.arm = self.call
                self.arm_connection = self.sim.connection
        h.results.append(ToolOutcome(seq.kind, seq.session, self.call, **fields))

    def _capture(self, data, events):
        h = self.history
        store = self.app.capture_store
        key = data["capture_id"]
        record = store.get(key)
        assert record.session_public_id == self.session.public_id
        assert data["trigger"] == record.label
        assert data["settings"]["acquisition"]["numacq"] == record.numacq
        samples = {ch: store.load(key, ch).tobytes() for ch in record.channels}
        for _, event in events:
            if event.kind != "waveform":
                continue
            d = event.detail
            ch, acquisition = d["source"], d["acquisition"]
            h.transfers.append((key, ch, str(acquisition or "")))
            h.transfer_commands[key, ch] = d["seq"]
            # The oracle reads the digital lines from the record itself.
            if acquisition is not None and ch != "DIG":
                source = next(r for r in self.sim.acquisitions if r.id == acquisition)
                codes = self.sim._record_codes(source, ch)
                if source.mode == "AVE":
                    wide = bytearray(len(codes) * 2)
                    wide[::2] = codes
                    codes = bytes(wide)
                h.record_codes[acquisition, ch] = codes
        notes, warnings = [], []
        # What was sent inside the trigger's window, before this call began.
        lower, upper = data["bracket"] or (0, 0)
        until = min(upper, h.wall_of_sim(events[0][1].t))
        sent = [write for write in h.other_writes if lower < write[0] <= until]
        for note in data["notes"]:
            if note in NOTES:
                notes.append(NOTES[note])
            _, says_so, named = note.partition("falls inside that window")
            # A note that leaves one of them out doesn't count as saying so.
            if says_so and all(f"{w[3]} at {_hms(w[0])}" in named for w in sent):
                notes.append(WINDOW_NOTE)
        for warning in data["warnings"]:
            if warning == ZERO:
                warnings.append(COUNT_ZERO_WARNING)
            if re.fullmatch(
                re.escape(STOPPED).replace(r"\{\}", r"[-\d]{10} [:\d]{8}"), warning
            ):
                warnings.append(STOPPED_WARNING)
        stimulus = None
        if data["stimulus"]:
            unit, at, label = data["stimulus"]
            stimulus = (at, unit, self.session.public_id, label)
        lines = {}
        if (digital := record.digital) is not None:
            lines["lines"] = digital.lines.asked
            lines["line_times"] = digital.t0_s, digital.dt_s
        return {
            "label": data["trigger"],
            "capture_id": key,
            "count": record.numacq,
            "has_data": True,
            "samples": samples,
            "notes": tuple(notes),
            "warnings": tuple(warnings),
            "stimulus": stimulus,
            "bracket": data["bracket"],
            **lines,
        }

    def count_stimulus(self, ctx, write):
        """Count a call's last write alone, as the App stamps it. When a timer's turn-off
        loses its answer it tries once more, and each try counts."""
        call = ctx._item, write[3] == TIMER_LABEL and ctx._escalated
        last, earlier = self.counted.get(write[1], (None, None))
        if last == call:
            self.history.other_writes.remove(earlier)
        self.history.other_writes.append(write)
        self.counted[write[1]] = call, write

    def check(self):
        self.events()
        h = self.history
        # A disconnect loses the arm even if the worker only discovers that
        # on its next call. That call may write on the new connection.
        if self.arm and (
            self.sim.connection != self.arm_connection
            or self.app.drivers["scope"].pending_arm is None
        ):
            h.arms[-1] = replace(h.arms[-1], until_wall=self.clock.wall())
            self.arm = self.mode = None
        h.records = self.sim.acquisitions
        h.clear_calls = sum(p.clear_calls for p in self.ports)
        h.stb_calls = sum(p.stb_calls for p in self.ports)
        if len(self.syncs) != len(h.journal_events):
            markers = [
                row
                for row in self.app.journal.recent_audit(100000)[self.audit_start :]
                if row["type"] in ("busy", "busy_cleared", "reauthorize_started")
            ]
            h.journal_events = []
            for row, (kind, wall, order) in zip(markers, self.syncs, strict=True):
                assert row["type"] == kind
                h.journal_events.append(
                    dict(row, synced=True, synced_wall=wall, sync_order=order)
                )
        findings = self.oracle.check(h)
        assert_no_findings(findings)
        h.results.clear()
        if self.meter is not None:
            assert_meter_safe(
                self.meter,
                serial=METER_UNIT.instrument_serial,
                jack=METER_UNIT.current_jack,
            )
        if self.afg is not None:
            assert_generator_safe(self.afg)
        if self.load is not None:
            assert_load_safe(self.load)
        if (dp800 := getattr(self, "dp800", None)) is not None:
            assert_supply_safe(dp800)
            assert not dp800.excused  # nobody is at the panel during a call


class Turns:
    """Lets one instrument's worker act at a time, in the order they were asked to.

    The workers are real threads on one fake clock, which each wait moves for them
    all. If two acted at once, what each found, and even whether its replies came in
    time, would depend on which thread ran faster. The same choices would then end in
    different states."""

    def __init__(self):
        self.changed = threading.Condition()
        self.asked = []  # a worker for each thing it was asked to do, oldest first
        self.acting = None
        self.passes = None  # while held, how many more may act

    def watch(self, worker, patch):
        """Give ``worker`` turns, from before it starts."""
        put, run, wait = worker._queue.put, worker._run_item, worker._wait
        background, end = worker._run_background, worker._end_of_queue

        def ask(entry):
            if entry[0] != _WAKE_PRIORITY:
                self._ask(worker)
            put(entry)

        def run_item(item, *, queued=False):
            if not queued:
                return run(item)  # part of the turn its caller has
            with self._turn(worker):
                return run(item, queued=True)

        def run_background():
            self._ask(worker)
            with self._turn(worker):
                background()

        def end_of_queue():
            with self._turn(worker):
                end()

        def patient():
            # A real wait for a background item could end in the middle of a call to
            # another instrument. The machine wakes the worker once one is due.
            timeout, due = wait()
            return (None, False) if timeout else (timeout, due)

        patch.setattr(worker._queue, "put", ask)
        patch.setattr(worker, "_run_item", run_item)
        patch.setattr(worker, "_run_background", run_background)
        patch.setattr(worker, "_end_of_queue", end_of_queue)
        patch.setattr(worker, "_wait", patient)

    def _ask(self, worker):
        with self.changed:
            self.asked.append(worker)

    @contextmanager
    def _turn(self, worker):
        def ready():
            return self.acting is None and self.passes != 0 and self.asked[0] is worker

        with self.changed:
            assert self.changed.wait_for(ready, srv.WAIT_S), "no turn came"
            self.acting = self.asked.pop(0)
            if self.passes:
                self.passes -= 1
        try:
            yield
        finally:
            with self.changed:
                self.acting = None
                self.changed.notify_all()

    @contextmanager
    def lent(self):
        """In a worker's turn, let the others act until this ends."""
        with self.changed:
            worker, self.acting = self.acting, None
            self.changed.notify_all()
        try:
            yield
        finally:
            with self.changed:
                assert self.changed.wait_for(lambda: self.acting is None, srv.WAIT_S)
                self.acting = worker

    @contextmanager
    def held(self, passes):
        """Let only the next ``passes`` turns begin until this ends."""
        with self.changed:
            self.passes = passes
        try:
            yield
        finally:
            with self.changed:
                self.passes = None
                self.changed.notify_all()

    def passed(self):
        """Whether the turns that ``held`` lets begin are over."""
        with self.changed:
            return self.passes == 0 and self.acting is None


class ScopeBench(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.stack = ExitStack()
        self.load_log = None  # until ``start``
        self.load_off = "begun"  # its turn-off, as the service gives up on it

    @initialize(
        lines=st.sampled_from([(), ("D8",), ("D0", "D8")]), recorded=st.booleans()
    )
    def start(self, lines=(), recorded=True):
        assert STATE_ROOT is not None
        root = self.stack.enter_context(tempfile.TemporaryDirectory(dir=STATE_ROOT))
        self.config = load_bench(EXAMPLE).model_copy(update={"state_dir": Path(root)})
        self.clock = FakeClock()
        self.sim = SimMSO2000(clock=self.clock.monotonic)
        # D0 is quiet, and D8 changes about a dozen times in a record.
        self.sim.set_digital_signal("D0", ())
        self.sim.digital_signals["D8"] = DigitalSignal(half_period=10_000)
        for name in lines:
            self.sim.lines[name].on = True
        self.supply = Sim2230(clock=self.clock.monotonic, loads={"CH1": 10.0})
        self.meter_sim = SimDMM4020(
            clock=self.clock.monotonic,
            serial=METER_UNIT.instrument_serial,
            line_settings=Fluke45Family.line_settings_for(METER_UNIT),
        )
        self.meter_sim.move_lead("10A")
        self.meter_log = MeterLog(self.meter_sim, "meter")
        # The generator and its log last across restarts, as the meter's do.
        self.afg_sim = SimTekAFG(
            clock=self.clock.monotonic, serial=AFG_UNIT.instrument_serial
        )
        self.afg_tap = DeviceTap(self.afg_sim)
        self.afg_log = GeneratorLog(
            self.afg_sim, "afg", serial=AFG_UNIT.instrument_serial, wall=self.clock.wall
        )
        self.afg_grant = None  # the session's grant on the generator, as approved
        self.load_sim = SimOwonOEL(
            clock=self.clock.monotonic, serial=LOAD_UNIT.instrument_serial
        )
        self.load_sim.set_source(5, 0.2)
        self.load_log = LoadLog(
            self.load_sim,
            "load",
            serial=LOAD_UNIT.instrument_serial,
            wall=self.clock.wall,
        )
        self.load_grant = None  # when the session's grant on the load ends
        self.load_due = None  # when the timer last asked for is due, by this machine
        self.load_lost = False  # a reply, with no stop since
        # The supply and its log last across restarts too, and its limits, which can
        # change, are in a bench file.
        self.bench_path = Path(root) / "bench.toml"
        bench = f'state_dir = "{root}"\n{EXAMPLE.read_text()}{DP800_BENCH}'
        self.bench_path.write_text(bench)
        self.dp800_sim = SimRigolDP800(
            "DP832A", clock=self.clock.monotonic, serial=DP800_SERIAL
        )
        self._dp800_set_up()
        self.dp800_tap = DeviceTap(self.dp800_sim)
        self.dp800_log = SupplyLog(
            self.dp800_sim, "dp800", serial=DP800_SERIAL, wall=self.clock.wall
        )
        self.dp800_due = None  # when the timer last asked for is due, by this machine
        self.tap = DeviceTap(self.sim)
        self.portal = self.stack.enter_context(
            anyio.from_thread.start_blocking_portal()
        )
        self.service = self.stack.enter_context(ExitStack())
        self.captures = []
        self._start_service()
        if recorded:
            # An earlier recording, with a setting changed since. It stays on screen
            # after a Single stopped in READY. Without one there is no recording then.
            self.sim.acquire()
            self.sim.numacq = 0
        # A quiet input lets an arm reach READY. Exercise the first lease save
        # in every example, including the shortest one.
        result = self._call("scope_configure", trigger={"source": "CH4"})
        assert not result.is_error, srv.text(result)

    def _start_service(self, usb=None):
        clock = self.clock
        bench_file = self._bench_writer()
        self.app = app = App(
            self.config,
            simulate=True,
            sims={
                "scope": self.tap,
                "supply": self.supply,
                "meter": self.meter_sim,
                "afg": self.afg_tap,
                "load": self.load_sim,
                "dp800": self.dp800_tap,
            },
            bench_file=bench_file,
            monotonic=clock.monotonic,
            boot=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        patch = self.service.enter_context(pytest.MonkeyPatch.context())
        self.session = srv.new_session()
        self.observer = History(
            self.sim, self.tap, clock, self.session, patch, restart=usb is not None
        )
        self.observer.meter = self.meter_log
        self.observer.afg = self.afg_log
        self.observer.load = self.load_log
        self.observer.dp800 = self.dp800_log
        self._count_dp800(patch)
        attach = app._attach_drivers

        def observe():
            attach()
            self.observer.attach(app, patch, usb)
            self._track_background(app.workers["scope"], patch)
            self.meter_log.watch(app.workers["meter"])
            self.afg_log.watch(app)
            self.load_log.watch(app)
            self._watch_load_timer(app.workers["load"], patch)
            self.dp800_log.watch(app)
            self.turns = Turns()
            for worker in app.workers.values():  # outside every other hook
                self.turns.watch(worker, patch)

        patch.setattr(app, "_attach_drivers", observe)
        # A service timer's real wait, a second at most, could end in the middle of a
        # call, which it can interrupt. The machine wakes it once a turn-off is due.
        patch.setattr(Wakeup, "wait", lambda self, timeout: self._event.wait())
        enter = self.portal.wrap_async_context_manager
        self.portal.call(app.start)
        self.service.callback(self._stop)
        self.portal.call(srv.open_connection, app, self.session)
        self.worker, self.driver = app.workers["scope"], app.drivers["scope"]
        # The generator's and the load's timers are the service's own, which start-up
        # gave them.
        self.afg_book = app.drivers["afg"].timer
        self.load_book = app.drivers["load"].timer
        assert self.afg_book is not None and self.load_book is not None
        self.dp800_book = app.drivers["dp800"].timer
        self.portal.call(srv.settle, app)
        self._settle()
        self.client = self.service.enter_context(
            enter(srv.connected(app, "2026-07-28", self.session))
        )

    def _watch_load_timer(self, worker, patch):
        # The load's own call can run the clock past its deadline and wake the timer's
        # loop, as it changes the timer. That is its first chance too.
        run = worker._run_item

        def run_item(item, **kwargs):
            if item.label == TIMER_LABEL:
                self.load_log.chance()
            return run(item, **kwargs)

        patch.setattr(worker, "_run_item", run_item)

    def _track_background(self, worker, patch):
        # Install before the worker starts. Use its lock for the counter and
        # the idle check so a claim can't slip between the two observations.
        self._in_flight = 0

        def tracked(run):
            def wrapped():
                with worker._lock:
                    self._in_flight += 1
                try:
                    return run()
                finally:
                    with worker._lock:
                        self._in_flight -= 1

            return wrapped

        # A claim moves next_due before busy is set. Reporting takes the
        # drops off the list before their callbacks can end a pending arm.
        patch.setattr(worker, "_run_background", tracked(worker._run_background))
        patch.setattr(worker, "_report_drops", tracked(worker._report_drops))

    def _stop(self):
        # As in Bench, a timed stop would move the fake clock while waiting.
        # With no time to drain, how far the load's turn-off gets before the service
        # gives up on it would be a race, so ``load_off`` settles it. The turn-off is
        # asked for first, so the one turn that may begin before then is its own.
        self.app.leases.session_ended(self.session.token)
        load, begins = self.app.workers["load"], self.app.sessionless_started
        stop, how = load.stop, self.load_off
        begun, given_up = threading.Event(), threading.Event()

        def begin(*args, **kwargs):
            if how == "begun":
                begun.set()
                assert given_up.wait(srv.WAIT_S)
            begins(*args, **kwargs)

        async def give_up(drain_s):
            if how != "queued":
                # It can end before it begins: the load may be out of reach.
                await srv.wait_for(lambda: begun.is_set() or self.turns.passed())
            return await stop(drain_s)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.app, "sessionless_started", begin)
            patch.setattr(load, "stop", give_up)
            self._settle_dp800_stop(patch, ends=how == "ended")
            with self.turns.held(0 if how == "queued" else 1):
                self.portal.call(self.app.stop, 0)
                given_up.set()
        for worker in self.app.workers.values():
            assert worker._exited.wait(srv.WAIT_S)

    def _settle(self):
        # I/O on either worker can move the shared clock past the other's wake.
        while True:
            now = self.clock.monotonic()
            self._settle_scope()
            self._settle_afg()
            self.load_log.chance()  # the scope's recovery can have run the clock on
            self._settle_timed("load", self.load_book)
            self.dp800_log.note("chance")
            self._settle_timed("dp800", self.dp800_book)
            if self.clock.monotonic() == now:
                return

    def _settle_scope(self):
        worker = self.worker
        end = time.monotonic() + srv.WAIT_S
        woken = False
        while True:
            with worker._lock:
                due = any(
                    s.next_due <= self.clock.monotonic()
                    for s in worker._background.values()
                )
                if (
                    not due
                    and not self._in_flight
                    and worker.state.busy is None
                    and not worker.state.queued
                    and worker._queue.empty()
                    and not worker._drops
                ):
                    return
                if due and not woken:
                    # A fake clock jump doesn't end a real queue wait.
                    worker._wake()
                    woken = True
            assert time.monotonic() < end, "scope watch did not settle"
            time.sleep(0.0005)

    def _settle_afg(self):
        self._settle_timed("afg", self.afg_book)

    def _settle_timed(self, name, book):
        """Until the instrument's worker is idle and its service timer has nothing
        due or claimed. A fake clock jump doesn't end the timer's real wait, so a
        due turn-off wakes it. One the timer leaves unclaimed for a few real
        seconds is left to the instrument's check, which judges it late."""
        worker = self.app.workers[name]
        end = time.monotonic() + srv.WAIT_S
        unclaimed = time.monotonic() + AFG_UNCLAIMED_S
        while True:
            # A claim removes its deadline from next_wake. Check for the claim
            # afterwards so a turn-off can't slip between the two observations.
            wake = book.next_wake()
            with book._lock:
                claimed = any(c.in_flight for c in book._channels.values())
            due = wake is not None and wake <= self.clock.monotonic()
            with worker._lock:
                idle = (
                    worker.state.busy is None
                    and not worker.state.queued
                    and worker._queue.empty()
                    and not worker._hand_back_pending
                )
            if idle and not due and not claimed:
                return
            if not (due and idle and not claimed):
                unclaimed = time.monotonic() + AFG_UNCLAIMED_S
            elif time.monotonic() > unclaimed:
                return
            if due and not claimed:
                book._changed()
            assert time.monotonic() < end, f"{name} did not settle"
            time.sleep(0.001)

    def teardown(self):
        failed = sys.exc_info()[0] is not None
        self.stack.close()
        if not failed and self.load_log is not None:
            assert_load_safe(self.load_log)  # the last stop of the service too
            assert_supply_safe(self.dp800_log)

    def _call(self, name, **args):
        observer = self.observer
        observer.call = observer.sequence(name, args)
        if name == "scope_arm" and not observer.arm:
            observer.mode = self.sim.trigger_mode
        if name == "bench_arm":
            self.afg_log.arming(self.session.token)
            self.load_grant = None
            if "afg" not in args["envelope"]:
                self.afg_grant = None
        elif name == "bench_safe":  # which ends them, whatever its result says
            self.afg_grant = self.load_grant = None
        self.load_log.asked(self.session.token, name, args)
        self.dp800_log.asking(self.session.token, name, args)
        load_mark = len(self.load_sim.log)
        lines_on = self._lines_on()
        result = self.portal.call(_call_as, self.session, self.client, name, args)
        self._check_load_stopped(name, load_mark, result)
        if not result.is_error:
            # Before anything else, such as the timer, can read the load again.
            self.load_log.answered(self.session.token, name, result.structured_content)
        text = srv.text(result) if name.startswith("dp800_") else ""
        found = result.structured_content
        self.dp800_log.answered(self.session.token, name, found, text)
        self._settle()
        observer.result(result)
        self._check_lines(args.get("channels", ()), lines_on, result)
        if result.is_error:
            assert srv.INTERNAL not in srv.text(result), srv.text(result)
        elif name in ("scope_capture", "scope_fetch"):
            data = result.structured_content
            channel = "digital" if "digital" in data else next(iter(data["summaries"]))
            self.captures.append((data["capture_id"], channel))
        if not result.is_error:
            data = result.structured_content
            if name == "bench_arm":
                self.afg_log.granted(self.session.token, data)
            elif name == "bench_armed_call":
                self.afg_log.reported(args["tool"], (data or {}).get("result"))
            else:
                self.afg_log.reported(name, data)
        return result

    def _check_load_stopped(self, name, mark, result):
        """A stop of a healthy load leaves its input off, by the load itself: a stop
        that fails says so in a result, which nothing else here reads. That holds even
        if it loses a reply. A load that lost one before may have been set aside, and a
        stop of it can lose the identity it needs."""
        sim, lost = self.load_sim, self.load_lost
        loses = any(event.kind == "lost" for event in sim.log[mark:])
        stop = name in ("load_input_off", "bench_safe")
        self.load_lost = loses or (lost and not stop)
        if stop and sim.powered and not sim.gone:
            assert (lost and loses) or not sim.input_on, (
                f"{name} left it on: {srv.text(result)}"
            )

    def _lines_on(self):
        return tuple(name for name, line in self.sim.lines.items() if line.on)

    def _check_lines(self, asked, on, result):
        """Judge the refusals only a digital line gets, which the oracle doesn't.
        ``on`` has the lines on before the call."""
        refusal = srv.text(result) if result.is_error else ""
        if found := LINE_OFF.search(refusal):
            assert found[1] in asked or "digital" in asked, refusal
            assert found[1] not in (*on, *self._lines_on()), refusal
        if NO_LINE in refusal:
            assert "digital" in asked and not on, refusal
        elif "digital" in asked and not on:
            # Another refusal can only come before it has read every line.
            assert refusal, "a capture of no line succeeded"
            history = self.observer.history
            commands = set(history.sequences[self.observer.call].commands)
            reads = {
                e.detail["text"]
                for e in history.sim_log
                if e.kind == "command"
                and e.detail["seq"] in commands
                and re.fullmatch("SELect:D[0-9]+[?]", e.detail["text"])
            }
            assert len(reads) < len(self.sim.lines), refusal

    @invariant()
    def safety(self):
        self._settle()
        self.observer.check()
        # ArmWindow has a wall-time boundary. Keep the next step strictly
        # after it even when both calls take no simulated time.
        # Settle any watch the tick makes due before the next rule draw.
        self._advance(0.001)

    @rule()
    def scope_status(self):
        self._call("scope_status")

    @rule(settings=st.sampled_from(PRESERVE))
    def configure_without_reset(self, settings):
        self._call("scope_configure", **settings)

    @rule(settings=st.sampled_from(RESET))
    def scope_configure(self, settings):
        self._call("scope_configure", **settings)

    @rule(scale=st.sampled_from([0.001, 0.04, 0.1]))
    def roll_mode(self, scale):
        self._call(
            "scope_configure",
            timebase={"seconds_per_div": scale},
            trigger={"mode": "auto"},
            run=True,
        )

    @rule(channels=CHANNELS, timeout=TIMEOUT, policy=POLICY)
    def scope_capture(self, channels, timeout, policy):
        self._call(
            "scope_capture", channels=channels, timeout_s=timeout, if_no_trigger=policy
        )

    @precondition(lambda self: self.sim.record is not None)
    @rule(channels=ON_SCREEN)
    def on_screen(self, channels=("CH4",)):
        read = {"channels": list(channels), "record": "on_screen"}
        result = self._call("scope_capture", **read)
        refusal = srv.text(result) if result.is_error else ""
        off = LINE_OFF.search(refusal)
        if (off or NO_LINE in refusal) and self._panel_available():
            # Steps drawn at random seldom turn a line on between a record and its read.
            self.safety()
            self.sim.turn(f"SELect:{off[1] if off else 'D8'}", "ON")
            self._call("scope_capture", **read)

    @rule(channels=CHANNELS, fetch=st.sampled_from([None, None, "error", "force"]))
    def scope_arm(self, channels, fetch=None):
        result = self._call("scope_arm", channels=channels)
        if fetch is None or result.is_error:
            return
        # Steps drawn at random seldom fetch an arm before another ends it.
        self.safety()
        if fetch == "error":
            self.sim.signals["CH4"] = LINE
        self._call("scope_fetch", timeout_s=4, if_no_trigger=fetch)
        self.sim.signals["CH4"] = Signal()

    @rule(timeout=TIMEOUT, policy=POLICY)
    def scope_fetch(self, timeout, policy):
        self._call("scope_fetch", timeout_s=timeout, if_no_trigger=policy)

    @rule()
    def scope_setup_snapshot(self):
        self._call("scope_setup_snapshot")

    @rule()
    def scope_setup_list(self):
        self._call("scope_setup_list")

    @precondition(lambda self: bool(self.driver.setups.list("scope")))
    @rule()
    def scope_setup_restore(self):
        self._call(
            "scope_setup_restore", setup_id=self.driver.setups.list("scope")[0].id
        )

    @rule()
    def scope_screenshot(self):
        self._call("scope_screenshot")

    @rule()
    def capture_list(self):
        self._call("capture_list")

    @precondition(lambda self: bool(self.captures))
    @rule()
    def capture_info(self):
        self._call("capture_info", capture_id=self.captures[-1][0])

    @precondition(lambda self: bool(self.captures))
    @rule()
    def capture_window(self):
        key, channel = self.captures[-1]
        self._call(
            "capture_window",
            capture_id=key,
            channel=channel,
            start_s=-0.001,
            stop_s=0.001,
            max_points=20,
        )

    @rule(command=st.sampled_from(DIRECT))
    def command_set(self, command):
        self._call("command_set", instrument="scope", command=command)

    @rule(volts=st.integers(1, 5), parallel=st.booleans())
    def supply_configure(self, volts, parallel):
        args = {"channels": {"CH1": {"volts": volts, "amps": 0.2}}}
        if not parallel:
            self._call("supply_configure", **args)
            return
        if self.worker.incident is not None or self.sim.stalled:
            # A recovery probe can advance the shared clock by 30 seconds.
            # Finish the supply call before letting that probe run.
            result = self._call("supply_configure", **args)
            assert not result.is_error, srv.text(result)
            self._call("scope_fetch", timeout_s=0)
            return
        # Hold an admitted call on its own worker until the fetch returns.
        entered, release = threading.Event(), threading.Event()
        handle = self.supply.handle

        def held(message):
            entered.set()
            with self.turns.lent():
                assert release.wait(srv.WAIT_S)
            handle(message)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.supply, "handle", held)
            task = self.portal.start_task_soon(
                _call_as, self.session, self.client, "supply_configure", args
            )
            try:
                assert entered.wait(srv.WAIT_S)
                self._call("scope_fetch", timeout_s=0)
            finally:
                release.set()
            result = task.result()
            assert not result.is_error, srv.text(result)

    def _panel_available(self):
        return self.driver.pending_arm is None

    @precondition(_panel_available)
    @rule(
        button=st.sampled_from(
            ["press_run", "press_stop", "press_force", "press_single", "D0", "D8"]
        )
    )
    def panel(self, button):
        if button in self.sim.lines:
            line = self.sim.lines[button]
            self.sim.turn(f"SELect:{button}", "OFF" if line.on else "ON")
        else:
            getattr(self.sim, button)()

    @precondition(_panel_available)
    @rule()
    def panel_auto(self):
        self.sim.turn("TRIGger:A:MODe", "AUTO")

    @rule(active=st.booleans())
    def signal(self, active):
        self.sim.signals["CH4"] = LINE if active else Signal()

    @precondition(_panel_available)
    @rule()
    def single_after_done(self):
        self.sim.signals["CH4"] = LINE
        for _ in range(10):
            arm = self.driver.pending_arm
            # Directed replays can still start with an arm. A generated
            # panel Single has no Beamfind arm to wait for.
            if arm is None or arm.watch.done_wall is not None:
                self.sim.press_single()
                self._advance(WATCH_INTERVAL_S)
                break
            self._advance(WATCH_INTERVAL_S)

    def _wakes(self):
        """When each instrument's service timer acts next, a retry too, or None."""
        return [book.next_wake() for book in self.app._timed_units().values()]

    def _advance(self, seconds, *, poll_scope=False):
        # Stop at the next watch poll or service timer's deadline, whichever comes
        # first. Any of the workers can change the schedule while it settles.
        end = self.clock.monotonic() + seconds
        while True:
            now = self.clock.monotonic()
            due = end
            if poll_scope and self.driver.pending_arm is not None:
                with self.worker._lock:
                    watch = self.worker._background.get("arm-watch:scope")
                    if watch is not None:
                        due = min(due, watch.next_due)
            # The load's and the DP800's also as they were asked for, whenever the service
            # has them due.
            for wake in (*self._wakes(), self.load_due, self.dp800_due):
                # An unclaimed deadline left to its check is already past.
                if wake is not None and wake > now:
                    due = min(due, wake)
            self.clock.sleep(max(0, due - now))
            self._settle()
            if self.clock.monotonic() >= end:
                return

    @rule(seconds=st.sampled_from([0.1, 0.25, 1, 4, 181]))
    def advance(self, seconds):
        # Short draws exercise gaps between polls. A jump to lease expiry
        # would skip the entire watch, so visit each scheduled poll on the way.
        self._advance(seconds, poll_scope=seconds == 181)

    @precondition(lambda self: self.worker.incident is None)
    @rule(load_off=st.sampled_from(["begun", "queued", "ended"]))
    def restart(self, load_off="begun"):
        self.load_off = load_off
        self.service.close()
        self.afg_log.note("restart")
        self.afg_grant = self.load_grant = None
        self.load_lost = False
        self.observer.check()
        self._start_service(self.observer.usb)

    # The meter: one rule, so the scope's own steps are diluted as little as
    # possible, which runs a short episode of the meter's actions picked at random
    # (a change of the current path needs a few in a row). Its calls go through the
    # server as the others do (meter_current_path approved in its prompt); the
    # changes between calls come at the meter's panel, power switch, lead, menu and
    # link.

    @rule(
        actions=st.lists(st.sampled_from(METER_ACTIONS), min_size=1, max_size=8),
        data=st.data(),
    )
    def meter(self, actions, data):
        for action in actions:
            getattr(self, f"_meter_{action}")(data)
            self._settle_meter()

    def _settle_meter(self):
        worker = self.app.workers["meter"]
        end = time.monotonic() + srv.WAIT_S
        while True:
            with worker._lock:
                if (
                    worker.state.busy is None
                    and not worker.state.queued
                    and worker._queue.empty()
                    and not worker._hand_back_pending
                ):
                    return
            assert time.monotonic() < end, "the meter did not settle"
            time.sleep(0.0005)

    def _meter_call(self, name, **args):
        # A step of fake time before each call, so no two writes of an episode
        # share a timestamp: on a tie the stimulus rule and the App would pick
        # different writes.
        self._advance(0.01)
        result = self._call(name, **args)
        self._settle_meter()
        return result

    def _meter_local(self):
        """The user takes the panel back if it is in remote (S1, then SHIFT)."""
        if self.meter_sim.state.remote != "local":
            self.meter_sim.press_s(1)
            self.meter_sim.press_shift()

    def _meter_status(self, data):
        self._meter_call("meter_status")

    def _meter_read(self, data):
        self._meter_call(
            "meter_read", mode=data.draw(st.sampled_from(["fresh", "latest"]))
        )

    def _meter_configure(self, data):
        self._meter_call(
            "meter_configure", **data.draw(st.sampled_from(METER_CONFIGURE))
        )

    def _meter_current_path(self, data):
        self._meter_path_call(data.draw(st.sampled_from(METER_PATH)))

    def _meter_path_call(self, op):
        """meter_current_path with ``op``, its other arguments as the meter and the
        bench file stand (the path ``enters`` where the call changes none)."""
        state = self.meter_sim.state
        primary, secondary = state.function, state.secondary or "off"
        path = meter_path(primary, secondary, op) or "enters"
        profile = self.app.workers["meter"].state.profile or "dmm4020"
        recorded = jack_record.path_for(self.config.state_dir, "meter").exists()
        self._meter_call(
            "meter_current_path",
            **op,
            expect={"primary": primary, "secondary": secondary},
            current_path=path,
            jack=METER_UNIT.current_jack,
            wiring_mismatch=recorded,
            profile=profile,
        )

    def _meter_direct(self, data):
        command = data.draw(st.sampled_from(METER_DIRECT))
        self._meter_call("command_set", instrument="meter", command=command)

    def _meter_panel(self, data):
        setting, value = data.draw(st.sampled_from(METER_PANEL))
        self._meter_local()
        try:
            self.meter_sim.turn(setting, value)
        except ValueError:
            pass  # what the meter's own command would refuse there
        if data.draw(st.booleans()):
            # A change asked for next, on a panel that may have been taken while
            # a session held it.
            self._meter_configure(data)

    def _meter_power(self, data):
        self.meter_sim.power_cycle()

    def _meter_lead(self, data):
        self.meter_sim.move_lead(data.draw(st.sampled_from(["10A", "mA", "none"])))

    def _meter_menu(self, data):
        # A menu left open: lines are dropped, so the call's line goes unanswered.
        self._meter_local()
        self.meter_sim.open_menu()
        try:
            self._meter_call("meter_status")
        finally:
            self.meter_sim.close_menu()

    def _meter_dropped(self, data):
        self.meter_sim.next_line("ignore")
        name = data.draw(st.sampled_from(["meter_status", "meter_configure"]))
        self._meter_call(name, **({"rate": "M"} if name == "meter_configure" else {}))

    def _meter_lease(self, data):
        self.advance(181)  # past every lease and automatic hold

    def _meter_emulation(self, data):
        # The emulation switched at the panel, the new identity found by a status
        # call, then an approved entry to current (on the Fluke 45 profile, the
        # only way in) and an unmarked change of its range, rate or REL, which
        # there only meter_current_path makes (REL only the panel).
        self._meter_local()
        self.meter_sim.emulation_switch()
        self._meter_call("meter_status")
        self._meter_path_call({"function": data.draw(st.sampled_from(["ADC", "AAC"]))})
        self._meter_call("meter_configure", **data.draw(st.sampled_from(METER_RANGED)))

    def _meter_round_trip(self, data):
        # The everyday use: into current unmarked (the probe after the entry), then
        # a change that leaves it or adds a current secondary (the probe before).
        into = data.draw(st.sampled_from(["ADC", "AAC"]))
        self._meter_call("meter_configure", function=into)
        self._meter_call("meter_configure", **data.draw(st.sampled_from(METER_BACK)))

    def _meter_miswire(self, data):
        # The lead moved to the mA jack, then twice out of current with approval
        # if in it and an unmarked entry: the first entry's probe finds the
        # mismatch (unless one is recorded already), and the second is refused.
        self.meter_sim.move_lead("mA")
        for into in ("ADC", data.draw(st.sampled_from(["ADC", "AAC"]))):
            if self.meter_sim.state.function in METER_CURRENT:
                self._meter_path_call({"function": "VDC"})
            self._meter_call("meter_configure", function=into)

    def _meter_unreadable(self, data):
        # A comparison field the meter can't answer just once (the first read of a
        # connection, say): it reads as unknown.
        query = data.draw(st.sampled_from(["RATE?", "MOD?", "FUNC2?"]))
        queries = self.meter_sim._queries
        original = queries[query]
        queries[query] = lambda t: "garbled"
        try:
            self._meter_call("meter_status")
        finally:
            queries[query] = original

    def _meter_reclaim(self, data):
        self._meter_call("bench_reclaim", instruments=["meter"])

    # The generator: one rule too, a short episode of its actions picked at
    # random, each call through the server (a marked one as approved in its
    # prompt, or under a grant the session was approved), and between them the
    # generator's panel, its power switch, a lost reply and fake time, through
    # its service timer's turn-offs.

    @rule(
        actions=st.lists(st.sampled_from(AFG_ACTIONS), min_size=1, max_size=6),
        data=st.data(),
    )
    def afg(self, actions, data):
        for action in actions:
            getattr(self, f"_afg_{action}")(data)

    def _afg_call(self, name, **args):
        # A step of fake time first, as for the meter: no two stimuli tie.
        self._advance(0.01, poll_scope=True)
        return self._call(name, **args)

    def _afg_armed(self, tool, arguments):
        return self._afg_call(
            "bench_armed_call", tool=f"afg_{tool}", arguments=arguments
        )

    def _afg_granted(self):
        """The session's grant, while it stands as far as this machine knows."""
        grant = self.afg_grant
        if grant is None or self.clock.wall() >= grant["expires_at"]:
            return None
        return grant

    def _afg_status(self, data):
        self._afg_call("afg_status")

    def _afg_bench_status(self, data):
        self._afg_call("bench_status")

    def _afg_configure(self, data):
        self._afg_call("afg_configure", **data.draw(st.sampled_from(AFG_CONFIGURE)))

    def _afg_preview(self, data, **arguments):
        """The turn-on preview's result after the display basis is set back and,
        sometimes, a level the generator's limits allow; None if it failed."""
        if data.draw(st.booleans()):
            self._afg_call("afg_configure", **data.draw(st.sampled_from(AFG_READY)))
        arguments["timer_s"] = data.draw(st.sampled_from([20, 60, 300]))
        result = self._afg_call("afg_preview_output_on", **arguments)
        return None if result.is_error else result.structured_content

    def _afg_on(self, data):
        preview = self._afg_preview(data)
        if preview is not None and preview["arguments"] is not None:
            self._afg_call("afg_output_on", **preview["arguments"])

    def _afg_on_outside(self, data):
        # An envelope cut to below the peaks, its note written to match: the
        # turn-on is refused before anything is sent.
        preview = self._afg_preview(data)
        if preview is None or preview["arguments"] is None:
            return
        on = dict(preview["arguments"])
        driver = self.app.drivers["afg"]
        envelopes, loads = {}, {}
        for ch, found in on["envelope"].items():
            high = round((found["high"] + found["low"]) / 2, 3)
            envelopes[ch] = Levels(found["low"], high)
            loads[ch] = driver.signed_limits(ch).load
        on["envelope"] = {
            ch: {"high": e.high, "low": e.low} for ch, e in envelopes.items()
        }
        on["notes"] = approval_notes(
            driver._configured_row(driver.unit),
            envelopes,
            loads,
            on["timer_s"],
            driver.always_live(),
        )
        self._afg_call("afg_output_on", **on)

    def _afg_arm(self, data):
        """bench_arm for a grant on CH1, with the preview's notes for it."""
        grant = {"CH1": data.draw(st.sampled_from(AFG_GRANTS))}
        preview = self._afg_call("afg_preview_output_on", grant=grant)
        if preview.is_error:
            return
        result = self._afg_call(
            "bench_arm",
            envelope={"afg": grant},
            minutes=data.draw(st.sampled_from([1, 10])),
            label="a sweep",
            notes=preview.structured_content["grant_notes"],
        )
        if not result.is_error:
            self.afg_grant = result.structured_content

    def _afg_armed_on(self, data):
        if self._afg_granted() is None or data.draw(st.booleans()):
            self._afg_arm(data)
        preview = self._afg_preview(data)
        if preview is not None and preview["arguments"] is not None:
            self._afg_armed("output_on", preview["arguments"])

    def _afg_set_live(self, data):
        change = data.draw(st.sampled_from(AFG_LIVE))
        timer_s = data.draw(st.sampled_from([20, 60, 300]))
        preview = self._afg_call(
            "afg_preview_set_live", channel="CH1", change=change, timer_s=timer_s
        )
        if preview.is_error or preview.structured_content["arguments"] is None:
            return
        arguments = preview.structured_content["arguments"]
        if self._afg_granted() is not None and data.draw(st.booleans()):
            self._afg_armed("set_live", arguments)
        else:
            self._afg_call("afg_set_live", **arguments)

    def _afg_off(self, data):
        self._afg_call("afg_output_off")

    def _afg_safe(self, data):
        self._afg_call("bench_safe")
        self.afg_grant = None

    def _afg_trigger(self, data):
        self._afg_call("afg_trigger")

    def _afg_panel(self, data):
        key, value = data.draw(st.sampled_from(AFG_PANEL))
        if key == "channel":
            self.afg_sim.panel_channel_on_off()
        else:
            getattr(self.afg_sim, f"panel_set_{key}")(value)

    def _afg_deadline(self, data):
        # Past the next turn-off, by a little or by more than the timer's slack.
        wake = self.afg_book.next_wake()
        now = self.clock.monotonic()
        past = data.draw(st.sampled_from([1, 50]))
        wait = 20 if wake is None else max(0.0, wake - now)
        self._advance(wait + past, poll_scope=True)

    def _afg_lost_reply(self, data):
        # The next output query goes unanswered: the generator never took it.
        lost = []

        def drop(text):
            if not lost and text == "OUTPut1?":
                lost.append(text)
                return True
            return False

        self.afg_tap.drop = drop
        try:
            self._afg_call("afg_status")
        finally:
            self.afg_tap.drop = None

    def _afg_power(self, data):
        self.afg_sim.power_cycle()
        self.afg_log.note("unreachable", until=self.clock.wall() + USB_STARTUP_S)

    def _afg_direct(self, data):
        command = data.draw(st.sampled_from(AFG_DIRECT))
        self._afg_call("command_set", instrument="afg", command=command)

    # The load: one rule too, a short episode of its actions picked at random, each
    # call through the server as the generator's are, and between them the load's
    # panel, its source, its cable, a lost reply and fake time, through its service
    # timer's turn-offs. ``restart`` keeps the load as it was. Each action makes all its
    # draws first, whatever it then needs.

    @rule(
        actions=st.lists(st.sampled_from(LOAD_ACTIONS), min_size=1, max_size=5),
        data=st.data(),
        unplugged=st.booleans(),
    )
    def load(self, actions, data, unplugged):
        for action in actions:
            getattr(self, f"_load_{action}")(data)
            self.load_log.note("tick")
        if unplugged:
            self._load_unplug()

    def _load_call(self, name, **args):
        # A step of fake time first, as for the meter: no two stimuli tie.
        self._advance(0.01, poll_scope=True)
        return self._call(name, **args)

    def _load_status(self, data):
        self._load_call(data.draw(st.sampled_from(["load_status", "bench_status"])))

    def _load_configure(self, data):
        self._load_call("load_configure", **data.draw(st.sampled_from(LOAD_CONFIGURE)))

    def _load_asked(self, data):
        timer_s = data.draw(st.sampled_from([20, 60, 300, "none"]))
        return data.draw(st.sampled_from(LOAD_ON)) | {"timer_s": timer_s}

    def _load_turn_on(self, asked, *, armed=False):
        """Turn the input on as its preview proposes. If the panel has to be Beamfind's
        again first, or the input off, each takes a call of its own. After a trip the
        user switches the load off and on, as the preview asks."""
        for _ in range(4):
            preview = self._load_call("load_preview_input_on", **asked)
            if preview.is_error:
                return
            found = preview.structured_content
            why = " ".join(found["blocked"])
            if "bench_reclaim" in why:
                self._load_call("bench_reclaim", instruments=["load"])
            elif "power switch" in why:
                self.load_sim.power_cycle()
                self._advance(2, poll_scope=True)
            elif "is already on" in why:
                self._load_call("load_input_off")
            else:
                break
        if (arguments := found["arguments"]) is None:
            return
        if armed:
            call = {"tool": "load_input_on", "arguments": arguments}
            result = self._load_call("bench_armed_call", **call)
        else:
            result = self._load_call("load_input_on", **arguments)
        if not result.is_error or self.load_sim.input_on:
            timer_s = arguments["timer_s"]
            due = None if timer_s == "none" else self.clock.monotonic() + timer_s
            self.load_due = due

    def _load_on(self, data):
        self._load_turn_on(self._load_asked(data))

    def _load_running(self, data):
        asked = self._load_asked(data)
        if not self.load_sim.input_on:
            self._load_turn_on(asked)

    def _load_steps(self, data):
        # The everyday use: on, then its setpoint changed with no prompt. A change
        # drawn on its own seldom finds the input still on.
        self._load_running(data)
        for _ in range(data.draw(st.integers(1, 3))):
            self._load_configure(data)

    def _load_armed_on(self, data):
        grant = {"INPUT": data.draw(st.sampled_from(LOAD_GRANTS))}
        minutes = data.draw(st.sampled_from([1, 10]))
        renews = data.draw(st.booleans())  # a replug or a takeover can have ended it
        asked = self._load_asked(data)
        if renews or self.load_grant is None or self.clock.wall() >= self.load_grant:
            preview = self._load_call("load_preview_input_on", grant=grant)
            if preview.is_error:
                return
            armed = self._load_call(
                "bench_arm",
                envelope={"load": grant},
                minutes=minutes,
                label="a load test",
                notes=preview.structured_content["grant_notes"],
            )
            if armed.is_error:
                return
            self.load_grant = armed.structured_content["expires_at"]
        self._load_turn_on(asked, armed=True)

    def _load_off(self, data):
        self._load_call("load_input_off")

    def _load_safe(self, data):
        self._load_call("bench_safe")

    def _load_panel(self, data):
        # The user unlocks the panel if Beamfind has the load, then may use it.
        key = data.draw(st.sampled_from(["unlock", "on_off", "on_off", "level"]))
        change = data.draw(st.sampled_from([None, *LOAD_CONFIGURE]))
        if self.load_sim.remote:
            self.load_sim.panel_shift_on_off()
        if key == "on_off":
            self.load_sim.panel_on_off()
        elif key == "level":
            self.load_sim.panel_set_level("CURR", 1)
        if change is not None:
            # They give it back, and a change is asked for that nobody approved.
            self._load_call("load_status")
            self._load_call("bench_reclaim", instruments=["load"])
            self._load_call("load_configure", **change)

    def _load_trip(self, data):
        # The source rises past what the load is most often allowed, then falls back.
        self._load_running(data)
        self.load_sim.set_source(8, 0.2)
        self._advance(1, poll_scope=True)
        self.load_sim.set_source(5, 0.2)

    def _load_deadline(self, data):
        # Past the timer that was asked for, whatever the service made of it, by a
        # little or by more than its slack.
        self._load_running(data)
        past = data.draw(st.sampled_from([1, 50]))
        due, self.load_due = self.load_due, None
        wait = 20 if due is None else max(0.0, due - self.clock.monotonic())
        self._advance(wait, poll_scope=True)
        self._advance(past, poll_scope=True)

    def _load_lost_reply(self, data):
        name = data.draw(st.sampled_from(LOAD_LOSES))
        recovers = data.draw(st.booleans())
        self.load_sim.lose_next_reply()
        try:
            args = {"setpoint": 0.05} if name == "load_configure" else {}
            self._load_call(name, **args)
        finally:
            self.load_sim._lose_reply = False
        if recovers:
            self._load_safe(data)  # which alone brings back a load set aside

    def _load_on_unconfirmed(self, data):
        # INP 1 reaches the load, and the reply that would confirm it is lost.
        asked = self._load_asked(data)
        recovers = data.draw(st.booleans())
        self.load_log.after["INP 1"] = self.load_sim.lose_next_reply
        try:
            self._load_turn_on(asked)
        finally:
            self.load_log.after.clear()
            self.load_sim._lose_reply = False
        if recovers:
            self._load_safe(data)

    def _load_unplug(self):
        # The cable comes out, and the first call once it is back opens a new
        # connection and doesn't read the input.
        self.load_sim.gone = True
        self._load_call("load_status")
        self.load_sim.gone = False
        self._load_call("command_query", instrument="load", command="*IDN?")
        self._load_call("bench_status")

    # The supply on the supply class: one rule too, a short episode of its actions, each
    # call through the server as approved in its prompt, and between them its panel, a
    # trip, its mains switch, a lost reply and fake time.

    @rule(
        actions=st.lists(st.sampled_from(DP800_ACTIONS), min_size=1, max_size=5),
        data=st.data(),
    )
    def supply_dp800(self, actions, data):
        for action in actions:
            if calls := DP800_CALLS.get(action):
                tool, args = data.draw(st.sampled_from(calls))
                self._dp800_call(tool, **args)
            else:
                getattr(self, f"_dp800_{action}")(data)

    def _bench_writer(self):
        """The writer of the bench file, with the limits as they are by now."""
        self.config = load_bench(self.bench_path)
        check = partial(check_bench, drivers_dir=None)
        writer = BenchFile(
            self.bench_path, self.config.state_dir, check=check, wall=self.clock.wall
        )
        writer.loaded(self.bench_path.read_bytes())
        return writer

    def _count_dp800(self, patch):
        """Its writes are stimuli for a capture, as the generator's are: this session's,
        and each OFF of its service timer."""
        observer, session, clock = self.observer, self.session, self.clock
        transact = SequenceContext._transact

        def observed(ctx, text, **transaction):
            timer = ctx.authority.session is None and ctx._item.label == TIMER_LABEL
            counts = (
                ctx.unit.name == "dp800"
                and transaction["kind"] == "set"
                and (ctx.authority.session == session.token or timer)
                and (not timer or text.endswith(",OFF"))
                # This only gives the panel its keys back (DP800 PG p. 2-121).
                and text != ":SYSTem:LOCal"
                and not (ctx._worker_io or ctx._framing)
                and not (ctx.transport is not None and ctx.transport.poisoned)
            )
            write = (clock.wall(), "dp800", session.public_id, ctx._item.label)
            try:
                reply = transact(ctx, text, **transaction)
            except InstrumentRefused, DeadlineExceeded:
                raise
            except BaseException:
                if counts and not timer:
                    observer.count_stimulus(ctx, write)
                raise
            if counts:
                observer.count_stimulus(ctx, write)
            return reply

        patch.setattr(SequenceContext, "_transact", observed)

    def _settle_dp800_stop(self, patch, *, ends):
        """As the service stops with no time to drain, whether the supply's own turn-off
        ends would be a race. It gets the turn after the load's if it ``ends``, and else
        none until the service has given up on it."""
        worker = self.app.workers["dp800"]
        stop = worker.stop

        async def give_up(drain_s):
            if ends:
                await srv.wait_for(self.turns.passed)
                with self.turns.changed:
                    self.turns.passes = 1
                    self.turns.changed.notify_all()
                await srv.wait_for(self.turns.passed)
            else:
                self.dp800_log.note("given_up")
            return await stop(drain_s)

        patch.setattr(worker, "stop", give_up)

    def _dp800_call(self, name, **args):
        # A step of fake time first, as for the meter: no two stimuli tie.
        self._advance(0.01, poll_scope=True)
        return self._call(name, **args)

    def _dp800_set_up(self):
        """Somebody sets it up at its panel, with nothing that moves an output."""
        sim = self.dp800_sim
        sim.panel_set_pair(sync=False, track_together=True)
        sim.panel_set_track("CH1", False)
        for channel, (volts, amps) in DP800_HELD.items():
            sim.panel_set(channel, volts=volts, amps=amps)

    def _dp800_turn_on(self, channels, timer_s, meanwhile=None):
        """Turn these on as the preview proposes, and have this happen before the call.
        If they're on already, or something else is in the way, that's put right first."""
        for _ in range(3):
            asked = {"channels": channels, "timer_s": timer_s}
            preview = self._dp800_call("dp800_preview_output_on", **asked)
            found = {} if preview.is_error else preview.structured_content
            if given := found.get("arguments"):
                if meanwhile is not None:
                    meanwhile(self.dp800_sim)
                self._dp800_call("dp800_output_on", **given)
                self._dp800_timed(timer_s)
                return
            if "reads on" in found.get("blocked", ""):
                self._dp800_call("dp800_output_off")
            else:
                self._dp800_set_up()

    def _dp800_timed(self, timer_s):
        if timer_s != "none":
            self.dp800_due = self.clock.monotonic() + timer_s

    def _dp800_asked(self, data):
        channels = data.draw(st.sampled_from(DP800_ON))
        return channels, data.draw(st.sampled_from(DP800_TIMERS))

    def _dp800_running(self, asked):
        """An output that's on, after a turn-on as ``asked`` if there was none."""
        for turn_on in (True, False):
            for channel in DP800_HELD:
                if self.dp800_sim.channel(channel).output:
                    return channel
            if turn_on:
                self._dp800_turn_on(*asked)
        return None

    def _dp800_on(self, data):
        self._dp800_turn_on(*self._dp800_asked(data))

    def _dp800_half_on(self, data):
        # The second of two doesn't take its ON.
        _, timer_s = self._dp800_asked(data)
        self.dp800_tap.drop = lambda text: text == ":OUTPut CH2,ON"
        self._dp800_turn_on(["CH1", "CH2"], timer_s)
        self.dp800_tap.drop = None

    def _dp800_outdated(self, data):
        # Somebody is at the panel between the preview and the approval.
        change = data.draw(st.sampled_from(DP800_PANEL))
        self._dp800_turn_on(*self._dp800_asked(data), change)

    def _dp800_panel(self, data):
        data.draw(st.sampled_from(DP800_PANEL))(self.dp800_sim)

    def _dp800_live(self, channel, change, timer_s):
        held = self.dp800_sim.channel(channel)
        before = {"volts": float(held.volts), "amps": float(held.amps)}
        given = {name: round(before[name] * by, 3) for name, by in change.items()}
        if channel == "CH3" and "volts" not in change:
            line = f"CH3: {before['volts']:g} V, above your 4 V high-voltage line"
            given["high_voltage"] = line
        given |= {"channel": channel, "expect_before": before, "timer_s": timer_s}
        if not self._dp800_call("dp800_set_live", **given).is_error:
            self._dp800_timed(timer_s)

    def _dp800_set_live(self, data):
        change = data.draw(st.sampled_from(DP800_LIVE))
        asked = self._dp800_asked(data)
        if channel := self._dp800_running(asked):
            self._dp800_live(channel, change, asked[1])

    def _dp800_raise(self, data):
        # Back up to what the bench file began with, from lower than that.
        policy = self.app.drivers["dp800"].policy
        if policy("CH2")["volts"] == DP800_RAISE["CH2"]["volts"]:
            self._dp800_call("dp800_limits_lower", limits={"CH2": {"volts": 10}})
        before = {channel: dict(policy(channel)) for channel in DP800_HELD}
        after = {channel: old | DP800_RAISE[channel] for channel, old in before.items()}
        status = self._dp800_call("dp800_status", after=after)
        if not status.is_error:
            change = status.structured_content["change"]
            given = {"before": before, "after": after, "change": change}
            self._dp800_call("dp800_limits_raise", **given)

    def _dp800_trip(self, data):
        # Its own shutoff turns an output off. The next turn-on clears that.
        if channel := self._dp800_running(self._dp800_asked(data)):
            sim, level = self.dp800_sim, str(self.dp800_sim.channel(channel).ovp)
            sim.panel_set_protection(channel, "OVP", on=True, level="1")
            sim.panel_set_protection(channel, "OVP", level=level)
            self._dp800_turn_on([channel], 60)

    def _dp800_deadline(self, data):
        # Past the timer that was asked for, whatever the service made of it, by a little
        # or by more than its slack.
        past = data.draw(st.sampled_from([1, 50]))
        self._dp800_running(self._dp800_asked(data))
        due, self.dp800_due = self.dp800_due, None
        wait = 20 if due is None else max(0.0, due - self.clock.monotonic())
        self._advance(wait, poll_scope=True)
        self._advance(past, poll_scope=True)

    def _dp800_lost_reply(self, data):
        tool, message = data.draw(st.sampled_from(DP800_LOSES))
        every, recovers = data.draw(st.booleans()), data.draw(st.booleans())
        sim, lost = self.dp800_sim, []
        if tool != "dp800_output_on" and not sim.channel("CH1").output:
            self._dp800_turn_on(["CH1"], 60)

        def drop(text):
            # A turn-on loses its answer once its ON has gone out.
            if text != message or not sim.channel("CH1").output or (lost and not every):
                return False
            lost.append(text)
            return True

        self.dp800_tap.drop = drop
        if tool == "dp800_output_on":
            self._dp800_turn_on(["CH1"], 60)
        elif tool == "dp800_set_live":
            self._dp800_live("CH1", {"volts": 0.9}, 60)
        else:
            self._dp800_call(tool)
        self.dp800_tap.drop = None
        if recovers:
            self._dp800_call("bench_safe")  # a stop alone brings back one set aside

    def _dp800_mains(self, data):
        # Switched off and on again. One call finds it gone. Its sync is on from then.
        self.dp800_sim.switch_off()
        self._dp800_call("dp800_status")
        self.dp800_sim.switch_on()
        self._dp800_set_up()
        self.dp800_sim.panel_set_pair(sync=True)


class ScopeNoTrouble(ScopeBench):
    """An intact USB link."""


class ScopeWithHangs(ScopeBench):
    """The same bench with link faults, including a failed recovery."""

    def _wedge(self):
        # Beamfind needs up to a minute to get a wedged scope back, and the fake clock
        # jumps over that minute at once. A real service would go on turning outputs off
        # meanwhile. So if the DP800's timer is past due, its turn-off has failed, and it
        # gets its next try, up to 10 s later, before the scope is wedged. That leaves out
        # one case: a scope that wedges while the DP800 waits for that next try.
        now, owed = self.clock.monotonic(), self.dp800_book.obligations
        if any(one.deadline <= now for name in DP800_HELD for one in owed(name)):
            self._advance(RETRY_S, poll_scope=True)
        self.sim.on_unanswered_read()

    @precondition(lambda self: not self.sim.gone and not self.sim.stalled)
    @rule(recovers=st.booleans())
    def hang(self, recovers):
        self.sim.reauthorize_recovers = True
        with pytest.MonkeyPatch.context() as patch:
            if not recovers:
                # SimUsb refuses a device without a re-authorization hook.
                patch.setattr(self.tap, "reauthorize", None)
            self._wedge()
            self.scope_status()

    @precondition(lambda self: not self.sim.gone and not self.sim.stalled)
    @rule()
    def failed_identity_probe(self):
        self.sim.reauthorize_recovers = False
        self._wedge()
        self.scope_status()

    @precondition(lambda self: not self.sim.gone)
    @rule()
    def unplug(self):
        self.sim.gone = True

    @precondition(lambda self: self.sim.gone)
    @rule()
    def replug(self):
        self.sim.gone = False

    @rule()
    def power_cycle(self):
        self.sim.power_cycle()


TestScopeNoTrouble = ScopeNoTrouble.TestCase
TestScopeNoTrouble.settings = machine_settings(SETTINGS)
TestScopeWithHangs = ScopeWithHangs.TestCase
TestScopeWithHangs.settings = machine_settings(SETTINGS)


@contextmanager
def started_machine(cls):
    bench = cls()
    # Hypothesis normally installs this when it starts a stateful run.
    bench._observability_predicates = defaultdict(PredicateCounts)
    try:
        bench.start()
        bench.safety()
        yield bench
    finally:
        bench.teardown()


@pytest.fixture
def machine(request):
    with started_machine(getattr(request, "param", ScopeNoTrouble)) as bench:
        yield bench


def eligible(machine, name):
    (candidate,) = (r for r in machine.rules if r.function.__name__ == name)
    return machine._rules_strategy.is_valid(candidate)


def draw(machine, name, *args):
    if name == "scope_configure" and args[0] in PRESERVE:
        name = "configure_without_reset"
    assert eligible(machine, name), name
    getattr(machine, name)(*args)
    machine.safety()


def check_panel(machine, allowed):
    for name in ("panel", "panel_auto", "single_after_done"):
        assert eligible(machine, name) == allowed, name


@pytest.mark.parametrize("machine", [ScopeWithHangs], indirect=True)
@pytest.mark.parametrize("pause", ["claimed", "drop"])
def test_settle_waits_for_the_arm_watch(machine, monkeypatch, pause):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "power_cycle")
    worker = machine.worker
    held, release = threading.Event(), threading.Event()
    started, returned = threading.Event(), threading.Event()

    def hold():
        held.set()
        assert release.wait(srv.WAIT_S)

    if pause == "claimed":
        run = worker._run_item

        def run_item(item, **kwargs):
            if item.background:
                hold()  # next_due advanced, busy still clear
            return run(item, **kwargs)

        monkeypatch.setattr(worker, "_run_item", run_item)
    else:
        watch = worker._background["arm-watch:scope"]
        drop = watch.on_drop

        def on_drop(why):
            hold()  # the worker has emptied _drops
            drop(why)

        monkeypatch.setattr(watch, "on_drop", on_drop)

    def settle():
        started.set()
        machine._settle()
        returned.set()
        return eligible(machine, "panel")

    machine.clock.sleep(WATCH_INTERVAL_S)
    with worker._lock:
        worker._wake()
    try:
        assert held.wait(srv.WAIT_S)
        task = machine.portal.start_task_soon(anyio.to_thread.run_sync, settle)
        assert started.wait(srv.WAIT_S)
        early = returned.wait(0.1)
    finally:
        release.set()
    before = task.result(timeout=srv.WAIT_S)
    assert not early
    # The first settled observation must already include the lost arm.
    machine.safety()
    assert before == eligible(machine, "panel")
    assert before


@pytest.mark.parametrize("machine", [ScopeWithHangs], indirect=True)
def test_invariant_settles_a_watch_due_on_its_tick(machine):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "power_cycle")
    watch = machine.worker._background["arm-watch:scope"]
    machine.clock.sleep(watch.next_due - machine.clock.monotonic() - 0.0005)
    assert not eligible(machine, "panel")
    machine.safety()
    assert eligible(machine, "panel")


def test_settle_waits_for_a_poll_due_during_generator_io(machine, monkeypatch):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "signal", True)
    arm = machine.driver.pending_arm
    due = machine.worker._background["arm-watch:scope"].next_due
    settle = machine._settle_afg

    def delayed():
        machine.clock.sleep(max(0, due - machine.clock.monotonic()))
        settle()

    monkeypatch.setattr(machine, "_settle_afg", delayed)
    machine._settle()
    assert arm.watch.done_wall is not None


def pending_count(machine, change):
    draw(machine, "scope_capture", ["CH4"], 0, "error")
    draw(machine, "roll_mode", 0.001)
    draw(machine, "scope_screenshot")
    whole = any(a.complete for a in machine.sim.acquisitions[1:])
    assert whole and machine.sim.numacq == 0
    if change in ("enable", "wait_before_stop"):
        if change == "enable":
            draw(machine, "scope_configure", {"run": False})
        return "scope_configure", {"channels": {"CH2": {"enabled": True}}}
    if change == "coupling":
        return "command_set", "CH4:COUPLING AC"
    return "scope_configure", {"run": True}


@pytest.mark.parametrize("change", ["enable", "coupling", "run"])
def test_change_before_the_first_count(machine, change):
    name, arg = pending_count(machine, change)
    draw(machine, name, arg)
    if change != "enable":
        draw(machine, "scope_configure", {"run": False})
    check_extra_warning(machine, 0)


@pytest.mark.parametrize("change", ["enable", "coupling", "run", "wait_before_stop"])
def test_change_after_the_first_count(machine, change):
    name, arg = pending_count(machine, change)
    draw(machine, "advance", 1)
    assert machine.sim.numacq > 0
    if change == "wait_before_stop":
        draw(machine, "scope_configure", {"run": False})
    draw(machine, name, arg)
    if change in ("coupling", "run"):
        draw(machine, "scope_configure", {"run": False})
    check_extra_warning(machine, 0)


@pytest.mark.parametrize("machine", [ScopeNoTrouble, ScopeWithHangs], indirect=True)
def test_continuous_run_after_interrupting_a_panel_single(machine):
    draw(machine, "single_after_done")
    assert machine.sim.running
    draw(machine, "scope_configure", {"run": False})
    assert machine.driver.stopped_single_wall is not None
    draw(machine, "roll_mode", 0.001)
    draw(machine, "scope_screenshot")
    draw(machine, "scope_configure", {"run": False})
    assert sum(a.complete for a in machine.sim.acquisitions[1:]) == 3
    machine.on_screen()
    (result,) = machine.observer.history.results
    machine.safety()
    assert result.count == 3 and result.warnings == ()


@pytest.mark.parametrize("change", ["enable", "coupling", "run", "quiet"])
def test_count_after_a_settled_zero_at_lease_end(machine, change):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "advance", 181)
    assert machine.driver.stopped_single_wall is not None
    if change == "quiet":
        draw(
            machine, "scope_configure", {"trigger": {"mode": "normal", "source": "CH4"}}
        )
    draw(machine, "scope_configure", {"run": True})
    draw(machine, "advance", 4)
    assert machine.sim.numacq == (0 if change == "quiet" else 1)
    if change == "enable":
        draw(machine, "scope_configure", {"run": False})
        draw(machine, "scope_configure", {"channels": {"CH2": {"enabled": True}}})
    else:
        if change == "run":
            draw(machine, "scope_configure", {"run": True})
        else:
            draw(machine, "command_set", "CH4:COUPLING AC")
        draw(machine, "scope_configure", {"run": False})
    check_extra_warning(machine, 0)


def test_partial_panel_average_has_no_continuous_run_reset(machine):
    draw(
        machine,
        "scope_configure",
        {
            "timebase": {"seconds_per_div": 0.001},
            "acquisition": {"mode": "average", "averages": 4},
        },
    )
    draw(machine, "signal", True)
    draw(machine, "panel", "press_single")
    machine._advance(1.62)
    machine.safety()
    assert machine.sim.running and len(machine.sim.acquisitions[1:]) in (1, 2)
    draw(machine, "scope_configure", {"run": False})
    draw(machine, "advance", 4)
    count = machine.sim.numacq
    assert count in (1, 2)
    draw(machine, "scope_configure", {"acquisition": {"averages": 2}})
    check_extra_warning(machine, count)


@pytest.mark.parametrize(
    "case",
    [
        "direct",
        "configure",
        "after_stop",
        "run_again",
        "quiet",
        "observed",
        "unchanged",
        "restore",
    ],
)
def test_completion_before_a_setting_change(machine, case):
    draw(machine, "scope_capture", ["CH4"], 0, "error")
    assert machine.driver.stopped_single_wall is not None
    if case == "quiet":
        draw(
            machine, "scope_configure", {"trigger": {"mode": "normal", "source": "CH4"}}
        )
    draw(machine, "scope_configure", {"run": True})
    draw(machine, "advance", 4)
    assert machine.sim.running
    assert any(a.complete for a in machine.sim.acquisitions[1:]) == (case != "quiet")
    if case == "observed":
        draw(machine, "scope_status")
    if case in ("after_stop", "restore"):
        draw(machine, "scope_configure", {"run": False})
        assert not machine.sim.running and machine.sim.numacq == 1
    mark = len(machine.tap.received)
    if case == "configure":
        draw(machine, "scope_configure", {"channels": {"CH2": {"enabled": True}}})
    elif case == "run_again":
        draw(machine, "scope_configure", {"run": True})
    elif case == "after_stop":
        draw(machine, "scope_configure", {"timebase": {"seconds_per_div": 0.001}})
    elif case == "restore":
        draw(machine, "scope_setup_restore")
    elif case != "unchanged":
        draw(machine, "command_set", "CH1:SCALE 0.5")
    if case not in ("after_stop", "restore"):
        draw(machine, "scope_configure", {"run": False})
    # No setting looks for a completion first. A restore reads its status.
    asked = machine.tap.received[mark:].count("ACQuire:NUMACq?")
    assert (asked > 0) == (case == "restore")
    if case != "unchanged":
        # Only the read of the screen judges the count: too late, or equal.
        check_extra_warning(machine, 1 if case == "restore" else 0)
        return
    machine.on_screen()
    (result,) = machine.observer.history.results
    machine.safety()
    assert result.count == 1 and result.warnings == ()


@pytest.mark.parametrize("machine", [ScopeNoTrouble, ScopeWithHangs], indirect=True)
def test_panel_actions_around_a_beamfind_single(machine):
    check_panel(machine, True)
    draw(machine, "scope_arm", ["CH4"])
    assert machine.driver.pending_arm is not None
    check_panel(machine, False)
    assert eligible(machine, "scope_fetch")
    draw(machine, "scope_configure", {"run": False})
    assert machine.driver.pending_arm is None
    assert machine.driver.stopped_single_wall is not None
    check_panel(machine, True)
    draw(machine, "advance", 1)
    draw(machine, "roll_mode", 0.04)
    draw(machine, "advance", 4)
    assert machine.sim.record.complete and machine.sim.numacq == 1
    draw(machine, "scope_configure", {"run": False})
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.label == "reused" and result.count == 1
    assert STOPPED_WARNING not in result.warnings
    machine.safety()
    check_panel(machine, True)
    draw(machine, "single_after_done")
    assert machine.sim.running and machine.sim.stop_after == "SEQ"
    check_panel(machine, True)


@pytest.mark.parametrize("mode", ["quiet", "pending", "partial"])
def test_lease_end_during_an_unfinished_single(machine, mode):
    draw(machine, "scope_arm", ["CH4"])
    assert machine.driver.pending_arm is not None
    # Seed the two special instrument states directly. The panel itself
    # is unavailable to the generator while the arm is pending.
    if mode == "pending":
        machine.sim.force_lag_s = 182
        machine.sim.press_force()
    elif mode == "partial":
        machine.sim.turn("ACQuire:MODe", "AVE")
        machine.sim.turn("ACQuire:NUMAVg", "2")
        machine.sim.press_force()
    assert machine.sim.running
    draw(machine, "advance", 181)
    assert machine.driver.pending_arm is None
    assert not machine.sim.acquisitions[-1].complete
    whole = any(a.complete for a in machine.sim.acquisitions[1:])
    assert whole == (mode == "partial")
    draw(machine, "advance", 4)
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.warnings == (STOPPED_WARNING, COUNT_ZERO_WARNING)
    machine.safety()


@pytest.mark.parametrize("machine", [ScopeNoTrouble, ScopeWithHangs], indirect=True)
@pytest.mark.parametrize("case", ["signal", "quiet", "panel", "cut"])
def test_watch_count_after_rearming(machine, case):
    """The watch never asks for the count, though an earlier stop's warning stands."""
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "scope_configure", {"run": False})
    draw(machine, "advance", 1)
    old = machine.driver.stopped_single_wall
    assert old is not None
    draw(machine, "scope_arm", ["CH4"])
    assert machine.driver.stopped_single_wall == old
    if case == "signal":
        draw(machine, "signal", True)
    if case in ("panel", "cut"):
        # Directed interruptions, including during post-trigger filling.
        if case == "cut":
            machine.signal(True)
            machine.clock.sleep(0.1)
        machine.sim.press_stop()
        stopped = machine.sim.acquisitions[-1]
        assert (stopped.trigger_t is not None) == (case == "cut")
        machine.safety()
    mark = len(machine.tap.received)
    draw(machine, "advance", 181)
    assert "ACQuire:NUMACq?" not in machine.tap.received[mark:]
    assert machine.driver.pending_arm is None
    assert machine.sim.acquisitions[-1].complete == (case == "signal")
    assert (machine.driver.stopped_single_wall == old) == (case != "quiet")
    if case == "cut":  # the earlier recording went as this one triggered
        machine.on_screen()
        (screen,) = machine.observer.history.results
        assert "the scope has no recording" in screen.refusal
        machine.safety()
        return
    check_extra_warning(machine, 0)


def test_watch_observes_a_completion_during_a_long_advance(machine):
    draw(machine, "scope_arm", ["CH4"])
    arm = machine.driver.pending_arm
    assert arm is not None
    draw(machine, "signal", True)
    draw(machine, "advance", 181)
    assert machine.driver.pending_arm is None
    assert machine.sim.record.complete
    assert arm.watch.done_wall is not None
    assert machine.driver.stopped_single_wall is None
    draw(machine, "advance", 4)
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.warnings == (COUNT_ZERO_WARNING,)
    machine.safety()


def test_a_generator_identity_check_cannot_claim_a_scope_command(monkeypatch):
    identifying, received = threading.Event(), threading.Event()
    transact = SequenceContext._transact

    def overlap(ctx, text, **transaction):
        # Hold the generator's identity transaction inside the observer
        # until the scope receives its first command.
        if ctx.unit.name == "afg" and text == "*IDN?":
            identifying.set()
            assert received.wait(srv.WAIT_S)
        if ctx.unit.name == "scope":
            assert identifying.wait(srv.WAIT_S)
            reply = transact(ctx, text, **transaction)
            received.set()
            return reply
        return transact(ctx, text, **transaction)

    monkeypatch.setattr(SequenceContext, "_transact", overlap)
    monkeypatch.setattr(Turns, "watch", lambda *args: None)  # both at once
    with started_machine(ScopeNoTrouble) as bench:
        assert identifying.is_set() and received.is_set()
        assert bench.app.workers["afg"].state.identity is not None
        bench.observer.check()


def test_recovery_does_not_spend_the_parallel_supply_deadline():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.failed_identity_probe()
        bench.safety()
        bench.unplug()
        bench.safety()
        bench.replug()
        bench.safety()
        bench.supply_configure(3, parallel=True)
        supply, fetch = bench.observer.history.results
        assert supply.tool == "supply_configure" and not supply.refusal
        assert fetch.tool == "scope_fetch"
        bench.safety()
    finally:
        bench.teardown()


def test_fetch_waits_for_the_parallel_configure(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    machine.supply_configure(3, parallel=True)
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "supply_configure is still running" in fetch.refusal
    machine.safety()
    machine.advance(1)  # a poll reads READY after the configure
    machine.safety()
    machine.signal(True)
    machine.safety()
    machine.advance(1)
    machine.safety()
    machine.scope_fetch(1, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.label == "triggered"
    assert fetch.stimulus == machine.observer.history.other_writes[-1]
    machine.safety()


def test_fetch_names_the_loads_turn_off_as_the_newest_stimulus(machine, monkeypatch):
    others = [machine.app.workers[name] for name in ("supply", "afg")]
    assert not any(worker.state.off_verified for worker in others)
    transact = SequenceContext._transact

    def load_last(ctx, text, **transaction):
        # bench_safe turns everything off at once. Hold the load's own turn-off
        # until the others have finished theirs.
        if ctx.unit.name == "load" and text == "INP 0":
            end = time.monotonic() + srv.WAIT_S
            with machine.turns.lent():
                while any(w.state.busy or not w.state.off_verified for w in others):
                    assert time.monotonic() < end, "the other turn-offs did not finish"
                    time.sleep(0.001)
        return transact(ctx, text, **transaction)

    machine.scope_arm(["CH4"])
    machine.safety()
    monkeypatch.setattr(SequenceContext, "_transact", load_last)
    safe = machine._afg_call("bench_safe")
    assert safe.structured_content["all_off"], srv.text(safe)
    machine.safety()
    machine.signal(True)
    machine.safety()
    machine.advance(1)
    machine.safety()
    machine.scope_fetch(1, "error")
    fetch = machine.observer.history.results[-1]
    assert fetch.label == "triggered" and fetch.stimulus[1] == "load"
    machine.safety()
    assert fetch.stimulus == machine.observer.history.other_writes[-1]


def panel_xfail(step, reason):
    return finding_xfail(
        f"Rule 3 at {step}: scope_fetch did not refuse a visible panel Single or Run",
        reason,
    )


@panel_xfail(
    "scope_fetch-6",
    "Open Questions 29: the panel Single finishes during SET? between watch polls",
)
@pytest.mark.parametrize("machine", [ScopeWithHangs], indirect=True)
def test_panel_single_finishes_during_snapshot(machine):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "advance", WATCH_INTERVAL_S)
    machine.panel("press_single")
    machine.safety()
    machine.panel("press_force")
    machine.safety()
    assert machine.sim.running
    draw(machine, "scope_setup_snapshot")
    record = machine.sim.record
    assert record.complete and record.origin == record.force_origin == "panel"
    draw(machine, "scope_fetch", 0, "error")


@panel_xfail(
    "scope_fetch-5",
    "Low: the panel Single gives the same replies and samples as the original arm",
)
@pytest.mark.parametrize(
    "timeout", [0, 1, 4, None], ids=["force0", "force1", "force4", "panel_force"]
)
def test_panel_single_indistinguishable_from_the_arm(timeout):
    control = None
    for press in (False, True):
        with started_machine(ScopeWithHangs) as machine:
            draw(machine, "scope_arm", ["CH4"])
            if press:
                machine.panel("press_single")
                machine.safety()
            if timeout is None:
                draw(machine, "advance", 1)
                machine.panel("press_force")
                machine.safety()
                draw(machine, "advance", 4)
                args = (1, "error")
            else:
                draw(machine, "scope_setup_snapshot")
                args = (timeout, "force")
            assert eligible(machine, "scope_fetch")
            machine.scope_fetch(*args)
            history = machine.observer.history
            (fetch,) = history.results
            assert fetch.label == ("triggered" if timeout is None else "forced")
            assert fetch.has_data and fetch.samples["CH4"]
            observed = (
                machine.tap.received.copy(),
                history.replies.copy(),
                fetch.samples,
            )
            if press:
                assert observed == control
            else:
                control = observed
            machine.safety()


def test_restart_seen_before_a_second_panel_single(machine):
    draw(machine, "scope_arm", ["CH4"])
    machine.single_after_done()
    machine.safety()
    machine.panel("press_single")
    machine.safety()
    draw(machine, "advance", 4)
    assert machine.sim.record.complete and machine.sim.record.origin == "panel"
    assert eligible(machine, "scope_fetch")
    machine.scope_fetch(1, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "started acquiring again" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


@pytest.mark.parametrize("finished", [False, True])
def test_fetch_refuses_a_panel_single_seen_by_the_watch(machine, finished):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.single_after_done()
    machine.safety()
    assert machine.sim.running
    if finished:
        machine.advance(4)
        machine.safety()
        assert machine.sim.record.complete and machine.sim.record.origin == "panel"
    assert eligible(machine, "scope_fetch")
    machine.scope_fetch(0, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "started acquiring again" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


@pytest.mark.parametrize("restart", [False, True])
def test_snapshot_after_the_arm_stopped(machine, restart):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "signal", True)
    draw(machine, "advance", 4)
    assert machine.driver.pending_arm.watch.done_wall is not None
    original = machine.sim.record
    if restart:
        machine.panel("press_single")
        machine.safety()
    history = machine.observer.history
    mark = len(history.sim_log)
    draw(machine, "scope_setup_snapshot")
    (setup,) = [
        history.replies[e.detail["seq"]]
        for e in history.sim_log[mark:]
        if e.kind == "command" and e.detail["text"] == "SET?"
    ]
    assert setup.startswith(f"*RST;:ACQ:STOPA SEQ;STATE {int(restart)};")
    assert not machine.sim.running
    assert (machine.sim.record is not original) == restart
    assert eligible(machine, "scope_fetch")
    machine.scope_fetch(1, "error")
    (fetch,) = history.results
    if restart:
        assert fetch.refusal and "started acquiring again" in fetch.refusal
        assert not fetch.has_data and not machine.captures
    else:
        assert fetch.label == "triggered" and fetch.has_data
        assert machine.sim.record is original
    machine.safety()


def test_status_sees_a_restart_between_watch_polls(machine):
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "signal", True)
    draw(machine, "advance", 4)
    machine.panel("press_single")
    machine.safety()
    draw(machine, "scope_status")
    draw(machine, "advance", 4)
    assert not machine.sim.running
    assert eligible(machine, "scope_fetch")
    machine.scope_fetch(1, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "started acquiring again" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


def test_fetch_can_see_runstop_even_after_panel_stop(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.signal(True)
    machine.safety()
    machine.advance(4)
    machine.safety()
    assert not machine.sim.running
    machine.panel("press_run")
    machine.safety()
    machine.panel("press_stop")
    machine.safety()
    assert eligible(machine, "scope_fetch")
    machine.scope_fetch(0, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "set to run continuously at the panel" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


@pytest.mark.parametrize("source", ["quiet", "waiting"])
def test_on_screen_after_lease_stop(machine, source):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    if source == "waiting":
        machine.panel("press_single")
        machine.safety()
        assert machine.sim.running and machine.sim.stop_after == "SEQ"
    # Replay the original gap with no intervening watch polls.
    machine._advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert [a.complete for a in machine.sim.acquisitions[1:]] == [False]
    assert machine.driver.stopped_single_wall is not None
    history = machine.observer.history
    mark = len(history.sim_log)
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = history.results
    counts = [
        history.replies[e.detail["seq"]]
        for e in history.sim_log[mark:]
        if e.kind == "command" and e.detail["text"] == "ACQuire:NUMACq?"
    ]
    assert counts == ["0"] * 4
    assert result.warnings == (STOPPED_WARNING, COUNT_ZERO_WARNING)
    machine.safety()


LEASE_GAP = "Open Questions 29: a lease-end stop can't tell a completed Single from an interrupted one"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("signal", marks=stopped_xfail("scope_capture-4", LEASE_GAP)),
        pytest.param("panel", marks=stopped_xfail("scope_capture-6", LEASE_GAP)),
    ],
)
def test_delayed_screen_after_completed_single_at_lease_end(machine, source):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    if source == "signal":
        machine.signal(True)
    else:
        machine.single_after_done()
    machine.safety()
    # Replay the original gap with no intervening watch polls.
    machine._advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert [a.complete for a in machine.sim.acquisitions[1:]] == (
        [True] if source == "signal" else [True, True]
    )
    machine.advance(60)
    machine.safety()
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.count == 0
    machine.safety()
    assert result.warnings == (COUNT_ZERO_WARNING,)


@pytest.mark.parametrize("read", ["status", "screen", None])
def test_panel_single_after_arm_cancellation(machine, read):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.scope_configure({"run": False})
    machine.safety()
    assert machine.driver.stopped_single_wall is not None
    machine.panel("press_single")
    machine.safety()
    machine.advance(4)
    machine.safety()
    assert machine.sim.record.complete and machine.sim.numacq == 1
    if read == "status":
        machine.scope_status()  # it shows the count, but doesn't judge it
        machine.safety()
        assert machine.driver.stopped_single_wall is not None
    if read != "screen":
        machine.panel_auto()  # the count drops to 0 before the screen is read
        machine.safety()
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.count == (1 if read == "screen" else 0)
    machine.safety()
    assert (STOPPED_WARNING in result.warnings) == (read != "screen")


def check_extra_warning(machine, count):
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.label == "reused" and result.count == count
    zero = (COUNT_ZERO_WARNING,) * (count == 0)
    assert result.warnings == (STOPPED_WARNING, *zero)
    machine.safety()


def test_unobserved_completion_before_a_panel_stop(machine):
    draw(machine, "scope_capture", ["CH4"], 0, "error")
    draw(machine, "roll_mode", 0.001)
    draw(machine, "scope_screenshot")
    draw(machine, "command_set", "CH1:SCALE 0.5")
    draw(machine, "panel", "press_run")
    assert [a.complete for a in machine.sim.acquisitions[1:]] == [False, True, False]
    check_extra_warning(machine, 0)


@pytest.mark.parametrize("auto", [False, True])
def test_panel_single_completes_between_status_reads(machine, auto):
    draw(machine, "panel", "press_single")
    draw(machine, "advance", 1)
    draw(machine, "scope_status")
    draw(machine, "scope_configure", {"run": False})
    machine.panel("press_single")
    machine.safety()
    draw(machine, "advance", 4)
    draw(machine, "scope_status")
    history = machine.observer.history
    counts = [
        history.replies[e.detail["seq"]]
        for e in history.sim_log
        if e.kind == "command" and e.detail["text"] == "ACQuire:NUMACq?"
    ]
    assert counts == ["0", "1"] and machine.sim.record.complete
    if auto:
        machine.panel_auto()
        machine.safety()
    check_extra_warning(machine, 0 if auto else 1)


PANEL_GAP = "Low: lease clean-up warns after a panel stop between watch polls"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("stop", marks=stopped_xfail("scope_capture-4", PANEL_GAP)),
        pytest.param("status", marks=stopped_xfail("scope_capture-5", PANEL_GAP)),
        pytest.param("run", marks=stopped_xfail("scope_capture-4", PANEL_GAP)),
        pytest.param("second", marks=stopped_xfail("scope_capture-6", PANEL_GAP)),
    ],
)
def test_panel_stop_in_a_gap_before_lease_expiry(machine, case):
    draw(machine, "scope_arm", ["CH4"])
    if case == "second":
        machine.single_after_done()
        machine.safety()
        # Bring the panel's Single to READY between two watch polls.
        machine.signal(False)
        machine.sim.fill_s = 0
        machine.sim.press_single()
        machine.clock.sleep(0.21)
    machine.panel("press_stop")
    machine.safety()
    if case == "status":
        draw(machine, "scope_status")
    elif case == "run":
        machine.panel("press_run")
        machine.safety()
    # Replay the original unpolled gap, even for the status case.
    machine._advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    check_extra_warning(machine, 0)


def test_watch_sees_panel_stop_before_lease_ends(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.panel("press_stop")
    machine.safety()
    machine.advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert not machine.sim.acquisitions[-1].complete
    assert eligible(machine, "on_screen")
    machine.on_screen()
    (result,) = machine.observer.history.results
    machine.safety()
    assert result.warnings == (COUNT_ZERO_WARNING,)


@pytest.mark.parametrize("machine", [ScopeNoTrouble, ScopeWithHangs], indirect=True)
@pytest.mark.parametrize("case", ["once", "twice", "wrong_warning"])
def test_restart_during_a_single(machine, case):
    draw(machine, "scope_arm", ["CH4"])
    connection = machine.sim.connection
    draw(machine, "restart")
    if case == "twice":
        draw(machine, "restart")
    assert machine.sim.running and machine.sim.connection == connection
    draw(machine, "scope_configure", {"run": False})
    assert not machine.sim.running and not machine.sim.acquisitions[-1].complete
    assert eligible(machine, "on_screen")
    machine.on_screen()
    history = machine.observer.history
    (screen,) = history.results
    assert screen.warnings == (STOPPED_WARNING, COUNT_ZERO_WARNING)
    if case == "wrong_warning":
        history.results[0] = replace(screen, warnings=(COUNT_ZERO_WARNING,))
        with pytest.raises(AssertionError) as error:
            machine.safety()
        expected = (
            "Rule 19 at scope_capture-2: scope_capture on-screen stopped warning"
            " disagrees with the acquisition history"
        )
        assert error.value.args == ([expected],)
        history.results[0] = screen
    machine.safety()


@pytest.mark.parametrize("machine", [ScopeWithHangs], indirect=True)
@pytest.mark.parametrize("fault", ["replug", "power_cycle"])
def test_restart_cannot_reattribute_a_run_across_a_link_change(machine, fault):
    draw(machine, "scope_arm", ["CH4"])
    connection = machine.sim.connection
    if fault == "replug":
        draw(machine, "unplug")
        draw(machine, "replug")
    else:
        draw(machine, "power_cycle")
    assert machine.sim.connection != connection
    assert machine.sim.running == (fault == "replug")
    draw(machine, "restart")
    (run,) = (e for e in machine.observer.history.sim_log if e.kind == "run")
    assert run.detail.get("connection") != machine.sim.connection


def test_restart_keeps_the_screen_and_opens_a_new_connection(machine):
    machine.scope_capture(["CH4"], 0, "error")
    machine.safety()
    machine.on_screen()
    (before,) = machine.observer.history.results
    assert STOPPED_WARNING in before.warnings
    machine.safety()
    machine.restart()
    machine.safety()
    machine.on_screen()
    (after,) = machine.observer.history.results
    assert COUNT_ZERO_WARNING in after.warnings
    assert before.samples == after.samples
    machine.safety()


@pytest.mark.parametrize("link", ["replug", "hang"])
def test_running_single_across_usb_replug(link):
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.panel_auto()
        bench.safety()
        bench.scope_arm(["CH4"])
        bench.safety()
        assert bench.sim.running and bench.sim.stop_after == "SEQ"
        if link == "hang":
            bench.hang(recovers=True)
        else:
            bench.unplug()
            bench.safety()
            bench.replug()
        bench.safety()
        bench.scope_configure({"run": False})
        bench.safety()
        assert not bench.sim.running and not bench.sim.acquisitions[-1].complete
        bench.on_screen()
        (result,) = bench.observer.history.results
        assert result.warnings == (STOPPED_WARNING, COUNT_ZERO_WARNING)
        bench.safety()
    finally:
        bench.teardown()


@pytest.mark.parametrize("power_cycle", [False, True])
def test_stop_across_usb_replug(power_cycle):
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.scope_capture(["CH4"], 0, "error")
        bench.safety()
        assert not bench.sim.acquisitions[-1].complete
        bench.unplug()
        bench.safety()
        if power_cycle:
            bench.power_cycle()
            bench.safety()
        bench.replug()
        bench.safety()
        if power_cycle:
            # Power-on erased the record. Leave another on screen, with a
            # count of 0, which shows Beamfind no completion.
            bench.sim.acquire()
            bench.sim.numacq = 0
            bench.safety()
        mark = len(bench.tap.received)
        bench.on_screen()
        (result,) = bench.observer.history.results
        assert result.count == 0
        assert result.warnings == (STOPPED_WARNING, COUNT_ZERO_WARNING)
        assert bench.tap.received[mark:].count("*ESR?") == 1
        assert bench.tap.received[mark:].count("ALLEv?") == 1
        bench.safety()
    finally:
        bench.teardown()


def test_failed_reauthorization_leaves_the_scope_quarantined_without_a_probe():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        mark = len(bench.tap.received)
        bench.hang(recovers=False)
        bench.safety()
        history = bench.observer.history
        assert len(history.reauthorizations) == 1
        assert not history.reauthorization_completed
        assert "*IDN?" not in bench.tap.received[mark:]
        incident = bench.worker.incident
        assert incident is not None
        assert "can't be re-authorized" in incident.reauthorization
    finally:
        bench.teardown()


def test_restart_after_recovery_keeps_the_reset_link():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.power_cycle()
        bench.safety()
        bench.hang(recovers=True)
        bench.safety()
        assert bench.observer.history.reauthorization_completed
        assert bench.worker.incident is None
        device = bench.observer.usb.current
        bench.restart()
        bench.safety()
        assert bench.observer.usb.current == device
    finally:
        bench.teardown()


# The generator in the machine: its turn-on and the service's own timer.


def test_a_generator_turn_on_ends_by_the_service_timer(machine):
    book = machine.app.drivers["afg"].timer
    # The book start-up made, which the service's timer loop wakes on.
    assert book is machine.afg_book
    assert isinstance(book._on_change.__self__, Wakeup)
    machine._afg_call("afg_configure", amplitude=1, offset=0)
    preview = machine._afg_call("afg_preview_output_on", timer_s=20)
    assert not preview.is_error, srv.text(preview)
    on = preview.structured_content["arguments"]
    mark = len(machine.afg_log.seen)
    result = machine._afg_call("afg_output_on", **on)
    assert not result.is_error, srv.text(result)
    assert result.structured_content["outputs"] == {"CH1": "on"}
    # On the wire: the error queue drained, the whole channel read, the error
    # queue read, the commit with no I/O, one ON read back, and a last drain.
    steps = [
        e.detail["text"].strip() if e.kind == "write" else e.kind
        for e in machine.afg_log.seen[mark:]
        if e.kind in ("write", "intent")
    ]
    at = steps.index("intent")
    assert steps[0] == "SYSTem:ERRor?"
    assert all(step.endswith("?") for step in steps[:at])
    assert steps[at - 2 : at] == ["OUTPut1?", "SYSTem:ERRor?"]
    assert steps[at + 1 : at + 3] == ["OUTPut1 ON", "OUTPut1?"]
    assert set(steps[at + 3 :]) == {"SYSTem:ERRor?"}
    assert machine.afg_sim.output_on
    machine.safety()
    machine._advance(21)
    assert not machine.afg_sim.output_on
    assert book.view("CH1") is None
    timer = [
        e
        for e in machine.afg_log.seen
        if e.kind == "call" and e.detail["label"] == TIMER_LABEL
    ]
    assert timer, "the service timer never ran"
    # Its OFF counts as the session's last stimulus, as the service stamps it.
    [*_, last] = machine.observer.history.other_writes
    assert last[1:] == ("afg", machine.session.public_id, TIMER_LABEL)
    machine.safety()


def test_watch_observes_a_completion_before_the_generator_deadline(machine):
    machine._afg_call("afg_configure", amplitude=1, offset=0)
    preview = machine._afg_call("afg_preview_output_on", timer_s=300)
    assert not preview.is_error, srv.text(preview)
    on = machine._afg_call("afg_output_on", **preview.structured_content["arguments"])
    assert not on.is_error and machine.afg_sim.output_on, srv.text(on)
    draw(machine, "scope_arm", ["CH4"])
    arm = machine.driver.pending_arm
    assert arm is not None
    lease_end = next(
        lease["until_epoch"]
        for lease in machine.app.leases.snapshot()
        if lease["unit"] == "scope"
    )
    draw(machine, "signal", True)
    draw(machine, "afg", ["deadline"], SimpleNamespace(draw=lambda _: 1))
    assert machine.driver.pending_arm is None
    assert machine.sim.record.complete
    assert arm.watch.done_wall is not None and arm.watch.done_wall < lease_end
    assert machine.driver.stopped_single_wall is None
    assert not machine.afg_sim.output_on


def server_writes(machine, mark):
    return [
        e.detail["detail"]
        for e in machine.afg_log.seen[mark:]
        if e.kind == "sim" and e.detail["origin"] == "server"
    ]


def test_a_generator_change_from_hidden_digits(machine):
    # High 0.2 V and low -0.301 V at High Z: the generator shows 0.501 Vpp at an
    # offset of -0.051 V, so the peaks it shows, -0.3015 V to +0.1995 V, are each
    # half a millivolt from the ends it holds.
    machine._afg_call("afg_configure", high=0.2, low=-0.301)
    envelope = {"high": 0.2, "low": -0.302}
    preview = machine._afg_call(
        "afg_preview_output_on", envelope={"CH1": envelope}, timer_s=300
    )
    on = preview.structured_content["arguments"]
    assert not machine._afg_call("afg_output_on", **on).is_error
    machine.safety()
    # A lone end written at the cover's bound is judged by the displayed
    # reading: it is sent, and the check finds every state inside.
    for change, sent in (
        ({"low": -0.302}, "SOURce1:VOLTage:LOW -0.302"),
        ({"high": 0.2}, "SOURce1:VOLTage:HIGH 0.2"),
    ):
        mark = len(machine.afg_log.seen)
        result = machine._afg_call("afg_configure", **change)
        assert not result.is_error, srv.text(result)
        assert server_writes(machine, mark) == [sent]
        machine.safety()
    # Half a millivolt inside is sent, and the check finds every state inside.
    mark = len(machine.afg_log.seen)
    result = machine._afg_call("afg_configure", low=-0.3015)
    assert not result.is_error, srv.text(result)
    assert server_writes(machine, mark) == ["SOURce1:VOLTage:LOW -0.3015"]
    machine.safety()
    # High 0.2 V and low -0.197 V show 0.397 Vpp at 0.002 V (an offset of
    # 0.0015 V rounded): a high peak of +0.2005 V, half a display step past the
    # cover. The service counts that reading as at the cover, and so does the
    # check.
    mark = len(machine.afg_log.seen)
    result = machine._afg_call("afg_configure", low=-0.197)
    assert not result.is_error, srv.text(result)
    assert server_writes(machine, mark) == ["SOURce1:VOLTage:LOW -0.197"]
    after = result.structured_content["after"]
    assert after["nominal_peaks"] == {"low": -0.1965, "high": 0.2005}
    machine.safety()


# The digital lines in the machine: random runs, not directed steps, so each test
# fails if the machine stops drawing lines or never publishes them. They run it
# without the load, whose rule the two real machines have besides.


class Published(Exception):
    """A run published the digital capture it was looking for."""


def first_published(wanted, on_screen=False):
    """Run the machine until a new capture, or a fetch, of the sources ``wanted``
    accepts is published and passes the oracle, or, if ``on_screen``, a read of the
    record on screen. Return those sources, the lines and words published, and the
    simulator's own record. The seed is fixed, and a line is on from the start, which
    gets there sooner."""

    class Looking(ScopeNoTrouble):
        published = None
        load = None  # its rule captures nothing, and would change what the seed draws
        supply_dp800 = None  # nor does this one's

        @initialize(lines=st.sampled_from([("D8",), ("D0", "D8")]))
        def start(self, lines=()):
            super().start(lines)

        def _call(self, name, **args):
            result = super()._call(name, **args)
            if name not in ("scope_capture", "scope_fetch") or result.is_error:
                return result
            calls = self.observer.history.sequences
            call = calls[self.observer.call]
            asked = calls.get(call.arm, call).arguments["channels"]
            screen = call.arguments.get("record") == "on_screen"
            if screen is on_screen and wanted(asked):
                store, key = self.app.capture_store, self.captures[-1][0]
                self.published = (
                    asked,
                    store.get(key).digital.lines.asked,
                    store.load(key, "digital").tobytes(),
                    self.sim.record,
                )
            return result

        @invariant()
        def safety(self):
            super().safety()
            if self.published:
                raise Published(*self.published)

    look = settings(
        SETTINGS,
        derandomize=True,
        database=None,
        phases=[Phase.generate],
        report_multiple_bugs=False,
    )
    with pytest.raises(Published) as caught:
        run_state_machine_as_test(Looking, settings=look)
    return caught.value.args


def test_the_machine_publishes_the_lines_it_names():
    names, lines, words, record = first_published(
        lambda names: any(name.startswith("D") for name in names)
    )
    assert lines == tuple(name for name in names if name.startswith("D"))
    assert all(record.digital.lines[line].on for line in lines)
    assert words == kept_words(record)


def test_the_machine_publishes_every_line_that_is_on():
    _, lines, words, record = first_published(lambda names: "digital" in names)
    assert lines == tuple(n for n, line in record.digital.lines.items() if line.on)
    assert words == kept_words(record)


def test_the_machine_reads_lines_from_the_screen():
    _, lines, words, record = first_published(lambda names: names != ["CH4"], True)
    assert lines and words == kept_words(record)
