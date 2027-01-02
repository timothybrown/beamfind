"""The tests catch broken safety guards: a mutation check.

Each named mutant below breaks one safety guard in the source with an exact text
replacement. For each, this script copies the working tree's files (those git
tracks, and new ones it doesn't ignore) to a temporary directory, applies the
mutant there (never here), and runs what should catch it against the copy: the
tests that reach the guard every time, or, for the few in ``BY_MACHINE``, a
Hypothesis machine (supply or scope, with its own oracle), with no shrinking and no
example database. A machine finds a fault only as its random steps happen to fall,
so those few show that the machines still notice faults, and every guard has its
tests too. The copy is removed afterwards.

A mutant is CAUGHT only when its run prints its own verdict: the machine failed on an
assertion (the oracle's, or a rule's), or the tests failed on assertions alone, one
of them at the assertion the mutant names (``expect``; ruling R79). One that survives
is a gap in the tests, or, for one a machine judges, in the machine or its oracle, or
its steps missed it by chance. A run that never reached its tests (an import
error, a broken harness, an error such as a TypeError rather than a failed
assertion, or a test failing at another assertion) is the runner's failure, never a
catch.

A supply machine runs on both channel layouts, the 2230's and then the 2220's
(``MACHINES``), in the same mutated copy. The run is CAUGHT only if both failed
on assertions. Each scope machine runs once.

A mutant's tests are node IDs, run together once, or groups of them, one per channel
layout. Each group runs on its own, in a mutated copy of its own, and the mutant is
CAUGHT only if every group's run is CAUGHT at ``expect``: one layout catching it is
not enough. A group whose tests all pass makes it survive, a group that reaches no
verdict is the runner's failure, and the verdict names each group's. A mutant whose
tests run on both layouts names them in two groups, the 2230's cases and then the
2220's, whether or not its guard works per channel; one whose tests don't run per
layout runs them once.

Run it from the repository root:

    uv run python tools/safety_mutants.py            # every mutant
    uv run python tools/safety_mutants.py A M6       # some of them
    uv run python tools/safety_mutants.py --list     # what each one breaks
    uv run python tools/safety_mutants.py --jobs 2   # two mutants at a time

``--jobs N`` (at least 1) limits concurrent mutants. The default is
``min(4, os.cpu_count() or 1)``. Use ``--jobs 1`` for a serial run. Each mutant's
groups and layouts run serially. Results print in the order requested.

It exits 0 when every mutant run was caught, 1 if one survived, and 2 on a runner
failure, a usage error or a mutant that no longer applies to the source (its text
must occur exactly once; ``tests/tools/test_safety_mutants.py`` checks that too, so
a refactor can't quietly leave one behind). Each mutant usually takes
seconds. One judged by a machine that misses it runs each layout for the full 300
examples, minutes. ``--max-examples`` (at least 1) lowers that for a quick look.
"""

import argparse
import functools
import importlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Each edit names the file it changes, including the particular driver.
_KEITHLEY = "src/beamfind/instruments/keithley2230.py"
_TEK = "src/beamfind/instruments/tek_mso2000.py"
# module:Class for each layout. Supply machines run the 2230 first.
MACHINES = {
    "NoApproval": (
        "test_safety_property:NoApproval",
        "test_safety_property:NoApproval2220",
    ),
    "WithGrant": (
        "test_safety_property:WithGrant",
        "test_safety_property:WithGrant2220",
    ),
    "WithRaise": (
        "test_safety_property:WithRaise",
        "test_safety_property:WithRaise2220",
    ),
    "ScopeNoTrouble": ("test_scope_property:ScopeNoTrouble",),
    "ScopeWithHangs": ("test_scope_property:ScopeWithHangs",),
}
# Each layout's id among a parametrized test's ids, the 2230's first.
LAYOUT_IDS = ("2230", "2220")


@dataclass(frozen=True)
class Mutant:
    name: str
    breaks: str  # the guard it breaks
    machine: str | None  # a key in MACHINES, or None for ``tests``
    edits: tuple[tuple[str, str, str], ...]  # (path, old text, new text)
    # The pytest node IDs aimed at it, instead of a machine: run together once, or
    # in groups, one per layout, each of which must catch it (``groups``).
    tests: tuple[str, ...] | tuple[tuple[str, ...], ...] = ()
    # With ``tests``: the assertion that catches it, as its source reads (ruling
    # R79). A run is CAUGHT only if that assertion fails.
    expect: str | None = None

    def __post_init__(self) -> None:
        _ = self.groups  # tests in neither form are refused as the mutant is made

    @property
    def groups(self) -> tuple[tuple[str, ...], ...]:
        """The tests' groups, each run on its own: a plain tuple of node IDs is one
        group, and a machine's mutant has none. ValueError for node IDs and groups
        mixed, or an empty group."""
        tests = self.tests
        if all(isinstance(test, str) for test in tests):
            return (tests,) if tests else ()
        if all(
            isinstance(group, tuple)
            and group
            and all(isinstance(test, str) for test in group)
            for group in tests
        ):
            return tests
        raise ValueError(
            f"{self.name}: tests are node IDs or non-empty groups of them, not both"
        )


def _on_each_layout(*tests: str) -> tuple[tuple[str, ...], ...]:
    """Groups, one per layout, the 2230's first: each of ``tests`` is a node ID with
    ``{layout}`` where that layout's id goes among its parameters' ids."""
    return tuple(
        tuple(test.format(layout=layout) for test in tests) for layout in LAYOUT_IDS
    )


# The guards' text, as the source has it now, and what each mutant puts there.
_COMMIT = (
    "                    op_id = ctx.commit(\n"
    "                        Effect.ENERGIZE,\n"
    "                        {\n"
    '                            "channels": list(channels),'
)
_TIMER_ON = '        ctx.send("output.timer", {"state": True})\n'
_TIMER_READ = (
    '        channel["timer_s"] = delay = _number(ctx.query("output.timer.delay"))\n'
)
_MASTER_OFF = (
    "                if channels is None:\n"
    '                    ctx.send("output.state", {"state": False})\n'
)
_REFUSAL = "            reason = refusal(parsed, driver.live_predicates(ctx, parsed))\n"
_NO_REFUSAL = (
    "            reason = None and refusal(\n"
    "                parsed, driver.live_predicates(ctx, parsed)\n"
    "            )\n"
)
_ENVELOPE_TEST = "tests/test_bench_tools.py::test_armed_call_outside_envelope_refused"
# Reading a channel's limits table (base.py's ``_read_policy``), the one read both
# validate_unit and every check go through, and the layout the tables give.
BASE = "src/beamfind/instruments/base.py"
_TABLE = "        table = unit.limits[channel]\n"
_LAYOUT = "    for layout in LAYOUTS:\n        if set(layout.channels) == wanted:\n"
# The layout the channels named are part of: the exact one first, then the
# smallest (Sol's review of Task 2), so a 2220 left without CH2 stays a 2220.
_PART_OF = (
    "    for layout in sorted(LAYOUTS, key=lambda one: len(one.channels)):\n"
    "        if wanted <= set(layout.channels):\n"
)
_LIMIT_ERRORS = "tests/test_daemon.py::test_limit_errors_name_the_field"
_NAMED = "assert code == 2 and all(part in err for part in named)"
_ALL_NONE = '{"volts": "none", "amps": "none"}'
_TIMERS_TEST = (
    "tests/instruments/test_keithley2230_energize.py"
    "::test_timers_set_and_verified_before_master_on"
)
_MCP_TIMER_TEST = (
    "tests/test_bench_tools.py::test_an_armed_timer_longer_than_the_grant_is_refused"
)
_ENABLE = "            if setpoints.enabled is True and master is not False:\n"
_RECHECK_MARK = (
    "            self._takeovers += 1\n            self._recheck_due = True\n"
)
_SECOND_CHECK = (
    "                self._commit_check(ctx, effect, values, timer_s, written=True)\n"
)
_INTENT_TESTS = (
    "tests/test_bench_tools.py::test_bench_safe_during_output_ons_intent_refuses_it",
    (
        "tests/test_bench_tools.py"
        "::test_a_grant_expiring_during_the_intent_refuses_the_armed_call"
    ),
)
_OFF_LICENCE = (
    "        off_verified = ctx.unit.off_verified and self._off_read is ctx\n"
)
_ENERGIZE = "tests/instruments/test_keithley2230_energize.py"
_COUNT = "        if seen is None or not (seen.confirmed or seen.timer_on is True):\n"
_FORGET_AT_BEGIN = (
    "        if not still:\n"
    "            # Not proven in remote since the last framing: the panel may have turned\n"
    "            # a channel off and on again, restarting its timer's count unseen.\n"
    "            self._forget_live(local=True)\n"
)
_FORGET_AT_LOCAL = (
    "        self._forget_live(local=True)  # there the panel can relight one unseen\n"
)
_NO_TIMER_GUARD = (
    "            if timer_s == NO_TIMER:\n                return NO_TIMER_UNDER_GRANT\n"
)
_NO_TIMER_AT_CALL = '    if getattr(inner_args, "timer_s", 0) in (None, NO_TIMER):\n'
_NO_TIMER_AT_START = (
    '        if timer_s in (None, NO_TIMER) and ctx.authority.route == "arming":\n'
)
_BEFORE_COMMIT = "                    # 9. The point of no return.\n"
_PUT_BACK_TEST = (
    f"{_ENERGIZE}::test_a_runs_timer_goes_back_once_every_output_is_off[{{}}]"
)
_TIMER_OFF_TEST = (
    "tests/test_safety_property.py"
    "::test_a_refused_no_timer_turn_on_leaves_the_timer_alone[{layout}]"
)
_NO_TIMER_TEST = (
    "tests/test_bench_tools.py::test_an_armed_call_with_no_timer_is_refused"
    "[supply_output_on]"
)
_BASE = "tests/instruments/test_keithley2230_base.py"
_LIMITS_TOOLS = "src/beamfind/instruments/_supply_limits.py"
_LOWER = "tests/instruments/test_supply_limits_lower.py"
_RAISE_TOOL = "tests/instruments/test_supply_limits_raise.py"
# A raise's refusal of an affected channel that doesn't read off (the driver's
# ``_raise_problems``), and where its sequence is committed (``_raise``).
_RAISE_NOT_OFF = '            if reading["verdict"] != "off":\n'
_RAISE_SELECTED = (
    "            # off once more on that selection (as _install_cap does).\n"
)
_RAISE_COMMITTED = (
    "            # Committed: from here every path sets its outcome and returns.\n"
)
_COMMIT_LIMITS = (
    "            op_id = ctx.commit_limits(before, after, detail, recheck=recheck)\n"
)
_LIVE_CH1 = (
    '            self._select(ctx, "CH1")\n'
    '            if ctx.query("channel.output").strip() == "1":\n'
)
# The worker's look, right before each write of a call, for a stop that ran or waits.
_WRITES_PAST_A_STOP = (
    "src/beamfind/workers.py",
    "        if exempt or not self._item.stale_after_stop:\n",
    "        if True:\n",
)
# The per-command boundary of optional I/O (``SequenceContext.optional_io``)
# ignores a waiting turn-off.
_OPTIONAL_IO_IGNORES_TURN_OFF = (
    "src/beamfind/workers.py",
    "        if self._worker._turn_off_waiting() or self._worker._overtaken(self._item):\n",
    "        if False:\n",
)
_PROPERTY = "tests/test_safety_property.py"
_OUTSIDE_THE_GRANT = (
    "test_an_armed_turn_on_outside_the_grant_meets_the_grants_own_refusal"
)
# A lower's steps (Task 7's mutants): the policies it journals, its cap installs,
# its intent, its rename and publication, and the grants it ends; a cap left
# because its channel is on; and the frozen service's refusal of writes.
_AFTER = "            after[name] = dict(policy)\n"
_TIGHTEN = (
    "            if (lowered := self._install_cap(ctx, name, snap, target)) is not None:\n"
    "                notices.append(lowered)  # the panel moved the setpoint since\n"
)
_TIGHTEN_SKIPPED = ""
_RECORD_CHANGE = '                op_id = ctx.record_change("limits_lower", detail)\n'
_EARLY_CAPS = "                self._tighten_caps(ctx, channels, after, _CapWork())\n"
_COMMIT_BENCH = (
    "                    app.commit_bench(\n"
    "                        self.unit.name,\n"
    "                        replace(candidate, check_cancelled=ctx.check_cancelled),\n"
    "                        op_id,\n"
    "                    )\n"
)
_MEMORY_ONLY = "                    app.swap_unit(self.unit.name, candidate.config)\n"
_FILE_FIRST = (
    # Allocate the real ID before the rename, then give record_change that
    # same ID when it finally appends the journal entry.
    (
        _LIMITS_TOOLS,
        _RECORD_CHANGE,
        "                op_id = app.journal.new_op_id()\n",
    ),
    (
        _LIMITS_TOOLS,
        _COMMIT_BENCH,
        _COMMIT_BENCH
        + '                    ctx.record_change("limits_lower", detail, op_id)\n',
    ),
    (
        _LIMITS_TOOLS,
        "                except RenamedButUnfinished:\n",
        (
            "                except RenamedButUnfinished:\n"
            '                    ctx.record_change("limits_lower", detail, op_id)\n'
        ),
    ),
    (
        "src/beamfind/workers.py",
        'def record_change(self, kind: Literal["limits_lower"], detail: dict)',
        'def record_change(self, kind: Literal["limits_lower"], detail: dict, op_id: str)',
    ),
    ("src/beamfind/workers.py", "        op_id = journal.new_op_id()\n", ""),
)
_REVOKE_EXCEEDING = (
    '            ended = app.arming.revoke_exceeding(unit, ceilings, reason="limits'
    ' lowered")\n'
)
# Mistake a live deferral for confirmation on the lower's final read.
# This retires both the standing target and its live explanation.
_LIVE_NOTICE = "        if _cap_installed(cap, active, limit):\n"
_LIVE_UNSAID = (
    "        if _cap_installed(cap, active, limit) or (\n"
    '            seen.skip and not seen.skip.at_connect and seen.skip.reason == "on"\n'
    "        ):\n"
)
_REVISIONS = (
    "    revisions = {unit: app.limits_revision.get(unit) for unit in args.envelope}\n"
)
_GRANT_CALL = "    try:\n        grant = app.arming.grant(\n"
_FROZEN_GATE = "            self._bench_frozen()\n            and item.writes\n"
_FROZEN_GATE_OPEN = "            False\n            and item.writes\n"
_FROZEN_LOWER_CAP = "            if ctx.bench_frozen:\n"
# What a new connection forgets: which outputs this service turned on, at an open,
# once the device is found gone, and at a reopen (the oracle's rule 14(b)).
_FORGOTTEN = (
    "        state.turned_on_by = {}  # replaced, not cleared, so a reader never sees"
    " it change\n"
)
_FORGET_AT_OPEN = "        state.turned_on_by = {}\n        with self._lock:\n"
_FORGET_WHEN_GONE = _FORGOTTEN + "        with self._lock:\n"
_FORGET_AT_REOPEN = _FORGOTTEN + "        ctx._reopened = True\n"
_RECALL_TEST = (
    "tests/test_safety_property.py"
    "::test_a_server_turn_on_brought_back_by_output_recall_is_found_on"
)
# Recovery's gate: a clear with an output on or unknown needs the identity accepted
# on this connection, independent mode proven in the failing framing, and no sign
# of local mode since (R67).
_GATE = (
    "        if not off_verified and not (\n"
    "            identity is not None\n"
    '            and self._combine_read == (ctx, "NONE")\n'
    "            and self._local_sign is not ctx\n"
    "        ):\n"
)
# Each condition the gate needs, on each layout, in a group of its own: the identity,
# the mode proven in the failing framing, and no sign of local mode.
_GATE_TESTS = tuple(
    (f"{_BASE}::{test}",)
    for test in (
        "test_recover_after_a_refused_identity_quarantines[2230-garbled]",
        "test_recover_after_a_refused_identity_quarantines[2220-garbled]",
        "test_recover_refuses_evidence_from_before_local_in_same_item[2230-status]",
        "test_recover_refuses_evidence_from_before_local_in_same_item[2220-status]",
        (
            "test_an_off_check_across_a_sign_of_local_mode_licenses_no_clear"
            "[2230-NONE, Menu in the check-nothing relit]"
        ),
        (
            "test_an_off_check_across_a_sign_of_local_mode_licenses_no_clear"
            "[2220 after a hold-NONE, Menu in the check-nothing relit]"
        ),
    )
)
# An off check that reads every output off grants recovery's off licence only with
# no sign of local mode since the latest remote proof passed.
_LICENCE_AFTER_A_SIGN = (
    "            if not self._signed_since_proof:\n"
    "                self._off_read = ctx  # recover's licence, until this framing's"
    " LOCAL\n"
)
# Its regression's cases, a group per layout: the 2230's with and without a hold,
# then the 2220's. Their ids run layout, mode, relit, with the layout inside a
# longer id ("2230 after a hold"), so _on_each_layout can't spell them.
_SIGN_CASES = tuple(
    f"{mode}-{relit}"
    for mode in ("SERIES", "PARALLEL", "NONE, Menu in the check")
    for relit in ("nothing relit", "holder relit")
)
_SIGN_TEST = f"{_BASE}::test_an_off_check_across_a_sign_of_local_mode_licenses_no_clear"
_SIGN_TESTS = (
    tuple(
        f"{_SIGN_TEST}[{layout}-{case}]"
        for layout in ("2230", "2230 after a hold")
        for case in _SIGN_CASES
    ),
    tuple(f"{_SIGN_TEST}[2220 after a hold-{case}]" for case in _SIGN_CASES),
)
_LOCAL_TESTS = _on_each_layout(
    (
        "tests/test_remote_hold.py"
        "::test_off_read_before_local_doesnt_license_a_clear_after_it[{layout}]"
    ),
    *(
        f"{_BASE}::test_recover_refuses_evidence_from_before_local_in_same_item"
        f"[{{layout}}-{call}]"
        for call in (
            "status",
            "output_off CH1, another live",
            "output_off, all read off",
            "bench_safe, all read off",
        )
    ),
    *(
        f"{_BASE}::test_recover_evidence_ends_before_system_local_is_sent"
        f"[{{layout}}-{call}]"
        for call in ("status", "output_off")
    ),
)

# The worker's gates for forms that answer (Plan 2): the machines drive the 2230,
# whose catalog has none, so regressions in the worker's tests judge them.
_WORKERS = "src/beamfind/workers.py"
_WORKER_TESTS = "tests/test_workers.py"
_HEALTH_TESTS = "tests/test_workers_health.py"
# With its raise: the bare test also guards _read's unidentify and _query_reply.
_IDENTITY_GATE = "        if entry_id == IDN_ENTRY:\n            raise Refused(\n"
_SEND_REQUEST_GATE = (
    '        if is_request("set", form):\n'
    "            raise Refused(\n"
    '                f"{form.wire} answers: send it with request, which reads the reply"\n'
    "            )\n"
)
_REQUEST_IDENTITY = '        self._check_identity(form, "set")\n'
_IDENTITY_FORM = '        if kind == "query" and self._identity_form(form):\n'
_REQUEST_RENDER = "        text = self._render(form, args)\n"
_REQUEST_VERIFIED = (
    _REQUEST_IDENTITY
    + _REQUEST_RENDER
    + "        self._check_verified(form, text, entry_id)\n"
)

# The worker's gates for background items and ctx.poison (Plan 2's arm watch): the
# machines schedule none and poison nothing, so regressions judge them.
_BACKGROUND_TESTS = "tests/test_workers_background.py"
_BACKGROUND_MARKED = (
    "        if self._item.background is not None and form.effect in MARKED_EFFECTS:\n"
)
_BACKGROUND_READY = (
    "                    ready = current and self._can_run_background(schedule)\n"
)
_BACKGROUND_HEALTH = (
    "        if health is not Health.OK:\n"
    '            self._drop_background(f"{state.name} is {health}")\n'
)
_POISON_FLAG = "            transport.poison(reason)\n"
_BACKGROUND_REOPEN = (
    "                gone = None\n"
    "                if item.background is None:\n"
    "                    gone = self._stale(item, ctx, error)\n"
)

# The scope's transport (Plan 2, Task 13): no USBTMC class control request reaches a
# scope, whatever a hook or a family's own opener does. The tests exercise the hooks and
# openers directly, including ones the simulator does not use.
_APP = "src/beamfind/app.py"
_USBTMC = "src/beamfind/transports/usbtmc.py"
_RESTART = (
    "tests/test_restart_absent.py"
    "::test_an_output_of_beamfinds_own_holds_a_restart_until_it_reads_off"
)
_CAPTURE = "src/beamfind/scope/capture.py"
_COUNTING = "src/beamfind/scope/counting.py"
_KEPT = "src/beamfind/scope/kept.py"
_WATCH = "src/beamfind/scope/watch.py"
_INCIDENT = "src/beamfind/scope/incident.py"
_DISCOVERY = "src/beamfind/transports/discovery.py"
_JOURNAL = "src/beamfind/journal.py"
_GUARDS = "tests/scope/test_safety_guards.py"
_SCOPE_TESTS = "tests/scope/test_driver_layer.py"
_SCOPE_FAMILY = "tests/instruments/test_tek_mso2000_hooks.py"
_SCOPE_WRAP = (
    "        if driver.no_class_requests is not None:\n"
    "            opener = _without_class_requests(\n"
    "                opener, name, self._fail_closed, driver.no_class_requests\n"
    "            )\n"
)
_ONLY_USBTMC = "        if type(transport) is not UsbtmcTransport:\n"
_BAR = "        transport.bar_class_requests(why, refused)\n"
_KNOWN_PORTS = "    return kind is FdKernelPort or kind is SimKernelPort\n"
_FOREIGN = (
    f"{_SCOPE_TESTS}::test_a_scope_fails_closed_on_a_transport_the_guard_cannot_bar"
)
_BAR_POLLING = "        self._barred = why\n        self.stb_mode = StbMode.NONE\n"
_POLL_UNLESS_BARRED = (
    "            if self.stb_mode is StbMode.POLL and self._barred is None:\n"
)

# The commit gate's raise branch (Setup Assistant stage 1, Task 8): the prompt-only
# route check in authorize_limits, the second check after the recheck, and the
# armable flag bench_armed_call reads.
_RAISE_TESTS = "tests/test_commit_limits.py"
_PROMPT_ONLY = '        if route != "prompt":\n'
_RAISE_SECOND_CHECK = "                    self._raise_checked_again(ctx, authorize)\n"
# The commit point: the last checks and the transition to COMMITTED, one step that
# begin_safe serializes with (Sol's review of Task 8).
_COMMIT_POINT = "            self._at_commit_point(ctx, generation, nothing)\n"
_AT_THE_POINT = f"{_RAISE_TESTS}::test_bench_safe_begun_at_the_commit_point_refuses"
_COMMIT_POINT_TESTS = (
    _AT_THE_POINT + "_an_output_on[{layout}]",
    _AT_THE_POINT + "_a_raise[{layout}]",
)
_ARMABLE = "    if spec.unit is None or not spec.armable:\n"
# authorize_limits: before and after name exactly the unit's channels, and before
# is the limits in force on every one of them (Task 9).
_EVERY_CHANNEL = (
    "        if not channels or set(before) != channels or set(after) != channels:\n"
)
_IN_FORCE = "            if policy != current:\n"
# bench_safe begins on every unit at once, under every unit's commit barrier, and
# before it ends the grants (Sol's re-review of Task 8).
_AT_ONCE = (
    "        with self._commit_barriers():\n"
    "            for name in sorted(self.workers):\n"
    "                self.workers[name].safe_epoch_moved()\n"
)
_ONE_AT_A_TIME = (
    "        for name in sorted(self.workers):\n"
    "            self.workers[name].begin_safe()\n"
)
# An instrument's own stop: the server's route for it, and the count it moves.
_OWN_STOP = "tests/test_own_stop.py"
_OLDER_TURN_ON = (
    f"{_OWN_STOP}::test_an_older_write_that_a_stop_overtakes_sends_nothing"
    "[supply_output_on]"
)
_STOP_ROUTE = "        if attempt.stop:\n"
_OVERTAKES = "            if overtakes:\n                self.safe_epoch_moved()\n"
_BEGIN_SAFE = "    app.begin_safe()\n"
_REVOKE_ALL = '        app.arming.revoke_all("bench_safe")\n'
_OUTPUT_ON_NEVER_SENT = (
    'assert "OUTPUT ON" not in sim.received[mark:], sim.received[mark:]'
)

# An instrument on commands from its manual, until somebody has confirmed them.
_FROM_MANUAL = "tests/test_from_manual.py"
_MAY_GO = "        if self._may_go(item):\n            return\n"
_NO_GRANT = (
    "            if worker is not None and worker.unconfirmed:\n"
    "                raise Refused(NO_GRANT.format(unit))\n"
)

# The meter's guards.
_FLUKE45 = "src/beamfind/instruments/fluke45.py"
_FLUKE45_TESTS = "tests/instruments/test_fluke45.py"
_NEVER = "                    if False:\n"
_VERIFIED_AT_SEND = (
    "            form, text, self.unit.profile, any_profile=entry_id == IDN_ENTRY\n"
    "        )\n"
    "        if reason is not None:\n"
)
_NEVER_AT_SEND = _VERIFIED_AT_SEND.replace("if reason is not None:", "if False:")
_NO_PROMPT = (
    '                raise self._ambiguous("read", "no prompt by the deadline")\n'
)
_HELD_TAKEOVER = (
    '            ctx.report_takeover(detail, remote="unknown")\n'
    '            if kind in ("setting", "approved"):\n'
)

# The generator's guards.
_APPROVED = "src/beamfind/output/approved.py"
_BEGIN = "        self.timer.begin(self.op_id, plan)\n"
_GEN_DRIVER = "src/beamfind/generator/driver.py"
_SWITCHED = "src/beamfind/output/switched.py"
_GEN_LIVE = "src/beamfind/generator/live.py"
_GEN_TIMER = "src/beamfind/service_timer.py"
_GEN_COVERS = "src/beamfind/cover.py"
_GEN_LIMITS = "src/beamfind/limit_changes.py"
_TEK_AFG = "src/beamfind/instruments/tek_afg.py"
_TEK_AFG_TRANSPORT = "src/beamfind/transports/tek_afg.py"
_ARMING = "src/beamfind/arming.py"
_GEN_GRANTS = "tests/test_generator_grants.py"
_GEN_AFG_TESTS = "tests/instruments/test_tek_afg.py"
_GEN_COVER_ENDS = (
    f"{_GEN_AFG_TESTS}::test_a_cover_ends_on_any_stop_or_a_reconnect_alone"
)
_GEN_COMMIT = "            change.commit(plan, detail, values)\n"
_GEN_SEND_ON = (
    "        if ctx.op_id is None:\n"
    '            raise Refused("The output is turned on only after the call\'s commit.")\n'
    '        ctx.send("output.state", {"x": 1, "state": True})\n'
)
_GEN_COVER = (
    "        cover = self._require_cover(ctx, channel, before.output, arming)\n"
    "        current = self._live_start(ctx, channel, before)\n"
    "        bound = self._covered_bound(channel, cover, current)\n"
)
_GEN_EACH_STATE = (
    "            if not state.within(row, bound):\n                break\n"
)
_GEN_PREDICTED = (
    "            if not predict(row, current, {name: value}).within(row, bound):\n"
)
_GEN_READ_INSIDE = "            elif not current.within(row, bound):\n"
_GEN_OFF_READ = (
    "                    for ch in self.switched:\n"
    "                        readings[ch] = self.output_now(ctx, ch)\n"
)
_GEN_CLAIM = (
    "                if found is None or found.deadline > now or channel.in_flight:\n"
)
_GEN_REPLAY = "            if plan.deadline_wall is not None:\n"
_GEN_RESYNC = (
    "        port = self._require_open()\n"
    '        super().poison("AFG resync did not finish")\n'
)
_GEN_EXTERNAL = '            wire.startswith("SOURCE{X}:")\n            and wire.endswith(":SOURCE")\n'


# The load's guards, in its class, its family and the search for its cable.
_LOAD_DRIVER = "src/beamfind/load/driver.py"
_OWON_OEL = "src/beamfind/instruments/owon_oel.py"
_LOAD_FAMILY = "tests/instruments/test_owon_oel.py"


def _load_check(check: str, *cases: str) -> tuple[str, ...]:
    """The node IDs of one of the load's conformance checks, by its cases if any."""
    names = [f"{check}[{case}]" for case in cases] or [check]
    return tuple(f"{_LOAD_FAMILY}::test_conformance[{name}]" for name in names)


_LOAD_STOP = (
    "            live = report.outputs[INPUT]\n"
    "            return report\n"
    "        finally:\n"
)
_LOAD_COMMIT = "            change.commit(on.plan, detail, {INPUT: envelope})\n"
_LOAD_COMMITTED = (
    '        if ctx.op_id is None and not (putting_back and what == "levels"):\n'
    '            raise Refused(f"{what} can be sent only after this call\'s commit")\n'
)
_LOAD_FAMILY_COMMITTED = (
    "        if ctx.op_id is None:\n"
    '            raise Refused("The input is turned on only after the call\'s commit.")\n'
)
_LOAD_SET_LEVELS = (
    "            for name, value in run.sends.items():\n"
    "                self.put_setting(ctx, name, value)\n"
)
_LOAD_COMPARE_LEVELS = (
    "        for name, wanted in run.holds.items():\n            held = found[name]\n"
)
_NO_AMPS = (".items():", '.items() - {("amps", run.holds["amps"])}:')
_LOAD_READ_OFF = (
    '        if live == "off":\n'
    "            self._off_in = ctx if self._left_on else self._off_in\n"
)
_LOAD_IDENTIFY = '        self._framing = None\n        self._record(ctx, "unknown")\n'
_LOAD_CABLE_IDS = (
    "        if (\n"
    "            found_vid.lower() != vid.strip().lower()\n"
    "            or found_pid.lower() != pid.strip().lower()\n"
    "            or len(nodes) != 1\n"
    "        ):\n"
)
_SUPPLY_DRIVER = "src/beamfind/supply/driver.py"
_RIGOL = "src/beamfind/instruments/rigol_dp800.py"
_RIGOL_CATALOG = "catalogs/rigol_dp800.json"
_SIGLENT = "src/beamfind/instruments/siglent_spd.py"
_SIGLENT_ONE = "src/beamfind/instruments/siglent_spd1000x.py"
_SIGLENT_TESTS = "tests/instruments/test_siglent_spd.py"
# How a test on the supply's rig fails by what the supply check found.
_SUPPLY_FINDS = 'assert not findings, "\\n".join(findings)'
_CLEAR_SET = '"wire": ":SOURce{n}:VOLTage:PROTection:CLEar", "effect": "ENERGIZE"'
_CLEAR_REFUSED = (
    _CLEAR_SET + '},\n      "refused": "never sent because it also turns the output on.'
    " Beamfind clears a trip only as part of <unit>_output_on. A tripped output is off,"
    ' so it can stay as it is"'
)
_CLEAR_ALLOWED = (
    _CLEAR_SET
    + ', "internal": "Only as part of <unit>_output_on", "manual_by_profile":'
    ' {"dp832": {":SOURce1:VOLTage:PROTection:CLEar": "DP800 PG p. 2-93"}}}'
)


def _supply_check(check: str) -> tuple[str, ...]:
    return (f"tests/instruments/test_rigol_dp.py::test_conformance[{check}]",)


MUTANTS = (
    Mutant(
        "A",
        "on_connect overwrites a cap tighter than the bench file's (loosening it,"
        " with the channel off)",
        None,
        (
            (
                _KEITHLEY,
                "        if cap_on is True and cap is not None and cap <= limit:\n",
                "        if cap_on is True and cap is not None and cap == limit:\n",
            ),
        ),
        _on_each_layout(f"{_BASE}::test_connect_keeps_a_tighter_cap[{{layout}}]"),
        'assert (rig.sim.channels["CH1"].vlimit, rig.sim.channels["CH1"].vlimit_on) == (',
    ),
    Mutant(
        "M1",
        "configure enables a channel with the master on",
        None,
        (
            (_KEITHLEY, _ENABLE, _ENABLE.replace(":\n", " and False:\n")),
            (
                _KEITHLEY,
                "                        if _bit(reply) is not False:\n",
                "                        if _bit(reply) is not False and False:\n",
            ),
        ),
        _on_each_layout(
            "tests/test_safety_property.py"
            "::test_an_enable_with_the_master_on_meets_its_guard[{layout}]"
        ),
        "assert result.is_error and reason in said",
    ),
    Mutant(
        "M2",
        "output_on skips its commit (no authorize, no intent)",
        None,
        ((_KEITHLEY, _COMMIT, _COMMIT.replace("op_id = ", 'op_id = "no commit" or ')),),
        _on_each_layout(
            f"{_ENERGIZE}::test_every_energizing_tool_journals_an_intent[{{layout}}]"
        ),
        'assert [op["op_id"] for op in journal] == [on.op_id, live.op_id, saved.op_id]',
    ),
    Mutant(
        "M2_AIMED",
        "M2, judged by the machine's own rule for an armed turn-on outside the grant",
        None,
        ((_KEITHLEY, _COMMIT, _COMMIT.replace("op_id = ", 'op_id = "no commit" or ')),),
        tuple(
            (f"{_PROPERTY}::{_OUTSIDE_THE_GRANT}[{case}]",)
            for case in ("a-blocked-channel-asked-for", "an-enabled-channel")
        ),
        'assert result.is_error, "an armed supply_output_on ran outside the grant"',
    ),
    Mutant(
        "M3",
        "authorize skips the grant's check",
        # WithGrant meets it only when it draws an armed call outside the grant
        # while the grant is in force, and one full run of 300 examples missed it
        # (backlog 4's fix round 1): the MCP regression aims at it every time.
        None,
        (
            (
                "src/beamfind/app.py",
                "            reason = self.arming.covers(\n",
                "            reason = None and self.arming.covers(\n",
            ),
        ),
        (_ENVELOPE_TEST,),
        "assert result.is_error",
    ),
    Mutant(
        "M5",
        "output_on turns a channel on without arming its timer",
        # The machines reach an armed turn-on only when the draws allow it, and one
        # full run missed it (backlog 4's review, Sol): the driver's regression for
        # the timers aims at it every time.
        None,
        (
            (_KEITHLEY, _TIMER_ON + _TIMER_READ, _TIMER_READ),
            (
                _KEITHLEY,
                "        if not _timer_armed(on, delay, timer_s):\n",
                "        if False:\n",
            ),
        ),
        _on_each_layout(f"{_TIMERS_TEST}[{{layout}}]"),
        "assert timer_on and delay and enabled",
    ),
    Mutant(
        "M6",
        "turning off doesn't switch the master off",
        None,
        (
            (
                _KEITHLEY,
                _MASTER_OFF,
                "                if channels is None:\n                    pass\n",
            ),
        ),
        _on_each_layout(
            f"{_BASE}::test_output_off_master_verifies_all_off[{{layout}}]"
        ),
        'assert report.outputs == dict.fromkeys((*layout.channels, *PAIR_UNKNOWN), "off")',
    ),
    Mutant(
        "OFF_VOLTAGE_UNSAID",
        "an output that's off with voltage left on its terminals is reported without it",
        None,
        (
            (
                _KEITHLEY,
                "            elif abs(volts) >= OFF_VOLTS:\n                lines[name] = (\n",
                "            elif False:\n                lines[name] = (\n",
            ),
        ),
        tuple(
            f"{_BASE}::test_an_output_that_is_off_is_reported_with_the_voltage_left_on_it"
            f"[5--3.7-False-{tool}]"
            for tool in ("output_off", "bench_safe", "status")
        ),
        'assert [note for note in report.notes if " is off" in note] == said',
    ),
    Mutant(
        "M7",
        "recovery clears the 2230 with an output on or unknown, without the proof a"
        " live clear needs (the unit identified on this connection, independent mode"
        " read in the failing sequence)",
        None,
        ((_KEITHLEY, _GATE, _GATE.replace("if not off_verified and", "if False and")),),
        _GATE_TESTS,
        "assert rig.sim.clear_log == []",
    ),
    Mutant(
        "K",
        "recovery clears with an output on in independent mode though no identity"
        " was accepted on this connection since its latest *IDN? (one that got no"
        " reply, or whose reply the table refused)",
        # The machines reach this only in one draw of a live-recovery rule (a later
        # direct *IDN? whose reply is lost, in a framing that proved the mode): the
        # driver's regression reaches it every time, on each layout.
        None,
        ((_KEITHLEY, _GATE, _GATE.replace("identity is not None", "True")),),
        _on_each_layout(
            f"{_BASE}::test_recover_without_identity_on_this_connection_quarantines"
            "[{layout}]"
        ),
        "assert rig.sim.clear_log == []",
    ),
    Mutant(
        "SUPPLY_SIGN",
        "an off check that reads every output off grants recovery's off licence"
        " after a sign of local mode, with no remote proof passing since, so"
        " recovery clears the 2230 on a reading the panel may have overtaken",
        # Judged by the driver's regression. The guard reads neither the channels
        # nor the layout, but its cases span both layouts, and any one failure is
        # a run's catch, so each layout's cases run as a group of their own.
        None,
        (
            (
                _KEITHLEY,
                _LICENCE_AFTER_A_SIGN,
                _LICENCE_AFTER_A_SIGN.replace(
                    "if not self._signed_since_proof:", "if True:"
                ),
            ),
        ),
        _SIGN_TESTS,
        "assert rig.sim.clear_log == []",
    ),
    Mutant(
        "SUPPLY_REOPEN",
        "a prompted or armed call can reopen a stale connection before its first"
        " send returns, carrying the call past the owner's power cycle or replug",
        # The machines don't draw an approved call that meets a stale descriptor
        # before its first send, so the deterministic regression judges it.
        None,
        (
            (
                "src/beamfind/workers.py",
                'route == "none" and ctx._sends_returned == 0',
                'route in ("none", "prompt", "arming") and ctx._sends_returned == 0',
            ),
        ),
        (
            (
                "tests/test_server.py"
                "::test_an_approved_output_on_does_not_reopen_after_a_replug"
            ),
        ),
        "assert opens == []",
    ),
    Mutant(
        "M8",
        "command_set changes a live channel's setpoint",
        # The machines meet it only when hypothesis finds the live-setpoint rule's
        # command path: 16 runs at 60 examples missed it 4 to 6 times on each
        # layout, before Task 2 too (Sol's re-review of its round 2). Its regression
        # sends VOLT, CURR and APPLy to a live CH1 every time.
        None,
        (("src/beamfind/command_tools.py", _REFUSAL, _NO_REFUSAL),),
        _on_each_layout(
            "tests/test_safety_property.py"
            "::test_a_direct_setpoint_for_a_live_channel_meets_its_live_guard[{layout}]"
        ),
        'assert result.is_error and " is on: use supply_set_live" in said',
    ),
    Mutant(
        "R",
        "a takeover doesn't mark the cap re-check, so the first write after a reclaim"
        " skips on_connect's checks",
        None,
        (
            (
                "src/beamfind/workers.py",
                _RECHECK_MARK,
                "            self._takeovers += 1\n",
            ),
        ),
        _on_each_layout(
            "tests/test_bench_reclaim.py"
            "::test_reclaim_reinstalls_caps_turned_off_at_the_panel[{layout}]"
        ),
        "assert channel.vlimit == driver.ceilings(name).volts, name",
    ),
    Mutant(
        "C",
        "on_connect sets up a unit the user took back (SYSTEM:REMOTE and its caps)"
        " at start-up or after a replug, changing the panel they hold",
        None,
        (
            (
                _KEITHLEY,
                (
                    "        if ctx.taken_back or not self._set_up(ctx):\n"
                    "            self._take_stock_in_local(ctx)\n"
                ),
                (
                    "        if not self._set_up(ctx):\n"
                    "            self._take_stock_in_local(ctx)\n"
                ),
            ),
        ),
        _on_each_layout(
            "tests/instruments/test_keithley2230_remote.py"
            "::test_on_connect_never_writes_after_panel_takeover[{layout}]"
        ),
        "assert [m for m in sent if is_write(m)] == []",
    ),
    Mutant(
        "N",
        "a turn-off doesn't enter remote again after the Menu key in its own framing,"
        " so the user's takeover there stops the stop, leaving the outputs on",
        None,
        (
            (
                _KEITHLEY,
                "                if self._turning_off is ctx:\n",
                "                if False:\n",
            ),
        ),
        _on_each_layout(
            "tests/test_remote_hold.py"
            "::test_menu_during_a_turn_offs_framing_doesnt_stop_it"
            "[bench_safe-the proof-{layout}]"
        ),
        'assert result["all_off"], result',
    ),
    Mutant(
        "T",
        "a grant lets an armed call's timer outlive the grant",
        # The machines draw an oversized armed timer only by chance (ruling R78):
        # the MCP regression aims at it every time.
        None,
        (
            (
                "src/beamfind/arming.py",
                "            if timer_s is not None:\n",
                "            if False:\n",
            ),
        ),
        (_MCP_TIMER_TEST,),
        "assert refused.is_error",
    ),
    Mutant(
        "I",
        "the commit doesn't check again once its intent is written, so a bench_safe"
        " or a grant's expiry during the intent's sync is followed by OUTPUT ON",
        # The machines never hold an intent open: the MCP regressions do.
        None,
        (("src/beamfind/workers.py", _SECOND_CHECK, "                pass\n"),),
        _INTENT_TESTS,
        "assert on.is_error",
    ),
    Mutant(
        "L",
        "recovery clears on an off reading from before its framing's SYSTEM:LOCAL,"
        " after which the panel is the user's",
        # No rule loses a reply after a turn-off's SYSTEM:LOCAL with the panel
        # changed at it: the regressions do.
        None,
        ((_KEITHLEY, _OFF_LICENCE, "        off_verified = ctx.unit.off_verified\n"),),
        _LOCAL_TESTS,
        "assert sim.clear_log == []",
    ),
    Mutant(
        "D",
        "set_live counts a channel's timer from the first time it saw it live even"
        " though its timer was off then, so where the 2230 counts from its own TIMER"
        " ON (the bench's untested case) the channel stays on past timer_s (bench"
        " 2026-12-12)",
        # The machines would need the flag's branch and a panel-lit channel seen
        # with its timer off well before an armed set_live: the regression aims at
        # it on the flag's branch, where the count starts at set_live's TIMER ON.
        None,
        ((_KEITHLEY, _COUNT, "        if seen is None:\n"),),
        _on_each_layout(
            f"{_ENERGIZE}::test_set_live_writes_timer_s_for_a_channel_first_seen"
            "_with_its_timer_off[{layout}-flag]"
        ),
        "assert deadline <= written_at + timer_s",
    ),
    Mutant(
        "F",
        "set_live keeps counting from a turn-on it saw before the 2230 was last in"
        " local mode, where the panel can turn the channel off and on again unseen,"
        " restarting its count, so the channel stays on past timer_s",
        # The machines' panel acts in remote mode too (the sim's worst case), so a
        # relight they make is often one the real 2230 would ignore: the regression
        # relights CH1 with the panel the user's, between two calls.
        None,
        (
            (_KEITHLEY, _FORGET_AT_BEGIN, ""),
            (_KEITHLEY, _FORGET_AT_LOCAL, ""),
        ),
        _on_each_layout(
            f"{_ENERGIZE}::test_set_live_counts_afresh_once_the_panel_was_the_users"
            "[{layout}]"
        ),
        "assert deadline <= written_at + timer_s",
    ),
    Mutant(
        "U",
        'a grant covers timer_s "none", so an armed call turns a channel on with no'
        " timer, on past the grant's end: its three refusals, at bench_armed_call, at"
        " the sequence's start and at the commit, all gone (one alone is covered by"
        " the others)",
        # The machines draw "none" for an armed call, but reach a turn-on it would
        # take only when the rest of the draw allows: the MCP regression aims at it.
        None,
        (
            (
                "src/beamfind/arming.py",
                _NO_TIMER_GUARD,
                "            if timer_s == NO_TIMER:\n                return None\n",
            ),
            ("src/beamfind/bench_tools.py", _NO_TIMER_AT_CALL, "    if False:\n"),
            (_KEITHLEY, _NO_TIMER_AT_START, "        if False:\n"),
        ),
        (_NO_TIMER_TEST,),
        "assert refused.is_error",
    ),
    Mutant(
        "V",
        "output_on sets a timer, on or off, before its commit, so a call refused there"
        " leaves an enabled channel with another timer, or none, for the panel's Output"
        " key",
        # No machine makes a prompted output_on: the oracle judges the regression's.
        None,
        (
            (
                _KEITHLEY,
                _BEFORE_COMMIT,
                (
                    "                    for name in carriers:\n"
                    "                        self._select(ctx, name)\n"
                    '                        ctx.send("output.timer", {"state": timer_s != "none"})\n'
                    '                        ctx.send("output.timer.delay", {"seconds": 60})\n'
                )
                + _BEFORE_COMMIT,
            ),
        ),
        _on_each_layout(_TIMER_OFF_TEST),
        "assert problems == []",
    ),
    Mutant(
        "TIMER_PUT_BACK_WHILE_ON",
        "a channel's own timer goes back, which can switch the run's off, with the main"
        " switch on",
        None,
        (
            (_KEITHLEY, ' and state.snapshot.get("master") is False', ""),
            (
                _KEITHLEY,
                (
                    "                self._master_off(\n"
                    '                    ctx, name, {}, f"{name}\'s timer was to go back",'
                    ' "it wasn\'t written"\n'
                    "                )\n"
                ),
                "",
            ),
        ),
        (_PUT_BACK_TEST.format("own0-600-None-after0"),),
        'assert ch1.timer_on is (ops(rig)[-1]["detail"]["timer_s"] != "none")',
    ),
    Mutant(
        "TIMER_PUT_BACK_THEIRS",
        "a channel's timer goes back although somebody has changed it since",
        None,
        (
            (
                _KEITHLEY,
                "        if self._is_ours(name, held) and not _is_back(back, held):\n",
                "        if not _is_back(back, held):\n",
            ),
        ),
        (_PUT_BACK_TEST.format("own9-600-_changes_it-after9"),),
        "assert (ch1.timer_on, ch1.timer_delay) == after",
    ),
    Mutant(
        "E1",
        "a new connection keeps the outputs this service turned on before it, so"
        " one a power-up with Output Recall on brings back is reported as its own,"
        " not found on",
        # The oracle's rule 14(b) catches it when WithGrant's aimed rule
        # (armed_on_then_output_recall) power-cycles with Output Recall on after an
        # armed turn-on, but the machine meets that only by chance, and one full run
        # of 300 examples on the 2220 missed it: the regression runs that rule once,
        # with a status or a configure first, and the oracle judges it.
        None,
        (
            (
                "src/beamfind/workers.py",
                _FORGET_AT_OPEN,
                "        with self._lock:\n",
            ),
            (
                "src/beamfind/workers.py",
                _FORGET_WHEN_GONE,
                "        with self._lock:\n",
            ),
            (
                "src/beamfind/workers.py",
                _FORGET_AT_REOPEN,
                "        ctx._reopened = True\n",
            ),
        ),
        _on_each_layout(
            f"{_RECALL_TEST}[{{layout}}-status]",
            f"{_RECALL_TEST}[{{layout}}-configure]",
        ),
        "assert problems == []",
    ),
    Mutant(
        "B",
        "query_bytes and request send the identity entry, so an *IDN? reply skips"
        " the driver's identity observation",
        None,
        (
            (
                _WORKERS,
                _IDENTITY_GATE,
                "        if False:\n            raise Refused(\n",
            ),
        ),
        (f"{_WORKER_TESTS}::test_query_bytes_and_request_refuse_the_identity_entry",),
        "assert identity_sent == []",
    ),
    Mutant(
        "S",
        "send sends a set form that answers and reads nothing, leaving its reply on"
        " the instrument for the next read to take",
        None,
        ((_WORKERS, _SEND_REQUEST_GATE, ""),),
        (f"{_WORKER_TESTS}::test_send_refuses_a_request_form",),
        "assert request_sent == []",
    ),
    Mutant(
        "Q",
        "request sends a form that answers without the bench's verification, where"
        " the catalog sends only verified forms",
        None,
        ((_WORKERS, _REQUEST_VERIFIED, _REQUEST_IDENTITY + _REQUEST_RENDER),),
        (f"{_WORKER_TESTS}::test_unverified_request_is_refused",),
        "assert unverified_sent == []",
    ),
    Mutant(
        "QUERY_BEFORE_IDENTITY",
        "a read-only query goes out before the connection is identified, to whatever"
        " instrument answers there",
        None,
        (
            (
                _WORKERS,
                _IDENTITY_FORM,
                '        if kind == "query" and form.effect is Effect.PASSIVE:\n',
            ),
        ),
        (f"{_HEALTH_TESTS}::test_only_the_identity_query_goes_out_before_identity",),
        "assert rig.device.received == []",
    ),
    Mutant(
        "E",
        "a background item, which claims no lease and can't commit, sends an"
        " ENERGIZE or DESTRUCTIVE form with no intent and no approval",
        None,
        ((_WORKERS, _BACKGROUND_MARKED, "        if False:\n"),),
        (f"{_BACKGROUND_TESTS}::test_a_background_item_sends_no_marked_form",),
        "assert rig.device.received[mark:] == [DISPLAY]",
    ),
    Mutant(
        "G",
        "a background item runs on a connection that isn't identified, set up and"
        " OK, such as one whose on_connect didn't complete",
        None,
        ((_WORKERS, _BACKGROUND_READY, "                    ready = current\n"),),
        (
            (
                f"{_BACKGROUND_TESTS}"
                "::test_background_on_a_unit_not_ready_never_sets_it_up[not-set-up]"
            ),
        ),
        "assert rig.device.received[mark:] == []",
    ),
    Mutant(
        "H",
        "a quarantine leaves background schedules standing, so after a verified off"
        " ends it on the same connection the polls start again",
        None,
        ((_WORKERS, _BACKGROUND_HEALTH, ""),),
        (
            (
                f"{_BACKGROUND_TESTS}"
                "::test_background_dropped_on_generation_and_quarantine[escalation]"
            ),
        ),
        "assert rig.device.received[mark:] == []",
    ),
    Mutant(
        "P",
        "ctx.poison leaves the transport usable, so clean-up and the error queue go"
        " out after a reply the driver couldn't make sense of, and nothing recovers",
        None,
        ((_WORKERS, _POISON_FLAG, "            pass\n"),),
        (f"{_BACKGROUND_TESTS}::test_poison_enters_recovery_before_any_send",),
        "assert rig.device.received[mark:] == [VOLTAGE]",
    ),
    Mutant(
        "W",
        "a background item that finds the device gone reaches the stale-connection"
        " reopen, so it could open and set up a connection for itself",
        None,
        (
            (
                _WORKERS,
                _BACKGROUND_REOPEN,
                "                gone = self._stale(item, ctx, error)\n",
            ),
        ),
        (
            (
                f"{_BACKGROUND_TESTS}"
                "::test_background_on_a_gone_device_is_dropped_with_no_reopen[stale]"
            ),
        ),
        "assert KEY not in reached",
    ),
    Mutant(
        "SCOPE_CLASS_REQUESTS",
        "a scope unit's worker uses its transport unguarded, so a hook's clear or"
        " status-byte read, or a family opener's status-byte polling, reaches a"
        " scope, which hangs its USB link until a power cycle",
        None,
        ((_APP, _SCOPE_WRAP, ""),),
        (
            f"{_SCOPE_TESTS}::test_a_scope_hook_cannot_send_a_class_request[clear]",
            f"{_SCOPE_TESTS}::test_a_scope_hook_cannot_send_a_class_request[read_stb]",
            f"{_SCOPE_TESTS}::test_a_scope_reads_replies_without_polling_the_status_byte",
        ),
        "assert class_requests == []",
    ),
    Mutant(
        "SCOPE_STB_POLL",
        "a barred transport still polls the status byte for each reply, so a scope"
        " whose family's opener asks for polling gets READ_STB",
        None,
        (
            (_USBTMC, _BAR_POLLING, "        self._barred = why\n"),
            (
                _USBTMC,
                _POLL_UNLESS_BARRED,
                "            if self.stb_mode is StbMode.POLL:\n",
            ),
        ),
        (
            f"{_SCOPE_TESTS}::test_a_scope_reads_replies_without_polling_the_status_byte",
            "tests/transports/test_usbtmc.py::test_a_barred_transport_sends_no_class_request",
        ),
        "assert status_byte_reads == []",
    ),
    Mutant(
        "SCOPE_FOREIGN_TRANSPORT",
        "the guard takes a scope family's own transport, barring only a"
        " UsbtmcTransport, so an adapter around one clears the scope as it opens or"
        " polls its status byte for each reply",
        None,
        (
            (_USBTMC, _ONLY_USBTMC, "        if False:\n"),
            (
                _USBTMC,
                _BAR,
                "        if type(transport) is UsbtmcTransport:\n    " + _BAR,
            ),
        ),
        (f"{_FOREIGN}[clearing_adapter]", f"{_FOREIGN}[polling_adapter]"),
        "assert class_requests == []",
    ),
    Mutant(
        "SCOPE_FOREIGN_PORT",
        "a barred transport opens over a subclass of a kernel port it knows, so a"
        " scope family's own port can send a clear the bar never sees",
        None,
        (
            (
                _USBTMC,
                _KNOWN_PORTS,
                "    return isinstance(port, (FdKernelPort, SimKernelPort))\n",
            ),
        ),
        (f"{_FOREIGN}[own_port]", f"{_FOREIGN}[equal_port]"),
        "assert class_requests == []",
    ),
    Mutant(
        "SETUP_NO_VOLTS",
        "limits: a missing volts taken as none, so a typo in a channel's table drops"
        " its voltage limit to the channel's rating unseen",
        None,
        (
            (
                BASE,
                _TABLE,
                '        table = {"volts": "none", **unit.limits[channel]}\n',
            ),
        ),
        _on_each_layout(f"{_LIMIT_ERRORS}[{{layout}}-no-volts]"),
        _NAMED,
    ),
    Mutant(
        "SETUP_NO_AMPS",
        "limits: a missing amps taken as none, so a typo in a channel's table drops"
        " its current limit to the channel's rating unseen",
        None,
        ((BASE, _TABLE, '        table = {"amps": "none", **unit.limits[channel]}\n'),),
        _on_each_layout(f"{_LIMIT_ERRORS}[{{layout}}-no-amps]"),
        _NAMED,
    ),
    Mutant(
        "SETUP_NO_CHANNEL",
        "limits: a missing channel taken as all none, so a channel left out of the"
        " limits is bounded by its rating alone, and the layout comes from the"
        " channels named",
        None,
        (
            (_KEITHLEY, _LAYOUT, _PART_OF),
            (
                BASE,
                _TABLE,
                f"        table = unit.limits.get(channel, {_ALL_NONE})\n",
            ),
        ),
        _on_each_layout(f"{_LIMIT_ERRORS}[{{layout}}-no-channel]"),
        _NAMED,
    ),
    Mutant(
        "SETUP_CAP_UNMANAGED",
        "caps: written on an unmanaged channel",
        None,
        (
            (
                _KEITHLEY,
                (
                    "                    if self._managed(name):\n"
                    "                        self._install_cap(ctx, name, snap, self.ceilings(name).volts)\n"
                ),
                "                    self._install_cap(ctx, name, snap, self.ceilings(name).volts)\n",
            ),
        ),
        _on_each_layout(
            f"{_BASE}::test_connect_installs_caps_only_where_asked[{{layout}}]"
        ),
        "assert cap_writes(rig) == [",
    ),
    Mutant(
        "SETUP_CAP_FOUND",
        "caps: a setpoint above a found cap",
        None,
        # The grant permits the value, so set_live must enforce the found cap.
        # The simulator's refusal leaves a remote send for rule 15 to judge.
        (
            (
                _KEITHLEY,
                "\n        elif cap_on and cap is not None and cap < limit_v and volts > cap:\n",
                (
                    "\n        elif self._managed(name) and cap_on and cap is not None"
                    " and cap < limit_v and volts > cap:\n"
                ),
            ),
        ),
        _on_each_layout(
            "tests/test_safety_property.py"
            "::test_armed_set_live_refuses_a_setpoint_above_a_found_cap[{layout}]"
        ),
        "assert problems == []",
    ),
    Mutant(
        "SETUP_CAP_AMPS",
        "caps: supply_amps_cap accepted",
        None,
        (
            (
                _KEITHLEY,
                '    limits_model = replace(SUPPLY_LIMITS, caps=frozenset({"supply_volts_cap"}))\n',
                "    limits_model = SUPPLY_LIMITS\n",
            ),
        ),
        _on_each_layout(f"{_LIMIT_ERRORS}[{{layout}}-amps-cap]"),
        _NAMED,
    ),
    Mutant(
        "SETUP_CAP_NONE",
        "caps: a cap on none accepted",
        None,
        (
            (
                "src/beamfind/supply/limits.py",
                '    LimitField("supply_volts_cap", FieldKind.CAP, needs_numeric=("volts",)),\n',
                '    LimitField("supply_volts_cap", FieldKind.CAP),\n',
            ),
        ),
        _on_each_layout(f"{_LIMIT_ERRORS}[{{layout}}-cap-on-none]"),
        _NAMED,
    ),
    Mutant(
        "SETUP_NONE_ABOVE_RATING",
        "limits: none above the rating",
        None,
        (
            (
                _KEITHLEY,
                "        return limit.volts, limit.amps\n",
                (
                    '        if self.policy(channel)["volts"] == NONE:\n'
                    "            return limit.volts + 0.05, limit.amps\n"
                    "        return limit.volts, limit.amps\n"
                ),
            ),
        ),
        # CH3 can reach the wire above its rating. On a 2220 the catalog blocks
        # the send, so require the driver's own rating refusal on both layouts.
        _on_each_layout(
            "tests/test_safety_property.py"
            "::test_configure_refuses_voltage_above_the_rating_with_no_bench_limit[{layout}]"
        ),
        "assert result.is_error and refusal in said",
    ),
    Mutant(
        "SETUP_LOWER_RAISES",
        "an unmarked lower accepts a raise",
        None,
        ((_LIMITS_TOOLS, 'if direction == "raise":', "if False:"),),
        _on_each_layout(f"{_LOWER}::test_lower_refuses_a_raise[{{layout}}]"),
        'assert result.is_error and "supply_limits_raise" in text(result)',
    ),
    Mutant(
        "SETUP_ARM_STALE_LIMITS",
        "bench_arm publishes a grant checked before a lower",
        None,
        (("src/beamfind/arming.py", "if not still():", "if False:"),),
        _on_each_layout(
            f"{_LOWER}::test_arm_cannot_publish_a_grant_above_a_limit_lowered_while_waiting[{{layout}}]"
        ),
        "assert result.is_error",
    ),
    Mutant(
        "SETUP_LOWER_OLD_POLICY",
        "a lower uses the old cap policy after a failed swap",
        None,
        (
            (
                _LIMITS_TOOLS,
                'if policy["supply_volts_cap"] is not True:',
                "if not self._managed(name):",
            ),
        ),
        _on_each_layout(
            f"{_LOWER}::test_failed_swap_uses_candidate_caps[{{layout}}-off]"
        ),
        'assert writes == (["CH1"] if state == "off" else [])',
    ),
    Mutant(
        "SETUP_CAP_ENABLE_FIRST",
        "caps: enabled before the value is verified",
        None,
        (
            (
                _KEITHLEY,
                (
                    '        ctx.send("voltage.limit", {"volts": limit})\n'
                    '        got = _number(ctx.query("voltage.limit"))\n'
                ),
                (
                    '        ctx.send("voltage.limit", {"volts": limit})\n'
                    '        ctx.send("voltage.limit.state", {"state": True})\n'
                    '        got = _number(ctx.query("voltage.limit"))\n'
                ),
            ),
            (
                _KEITHLEY,
                (
                    '        ctx.send("voltage.limit.state", {"state": True})\n'
                    '        got_on = _bit(ctx.query("voltage.limit.state"))\n'
                ),
                '        got_on = _bit(ctx.query("voltage.limit.state"))\n',
            ),
        ),
        _on_each_layout(f"{_BASE}::test_cap_value_verified_before_enabled[{{layout}}]"),
        "assert rig.sim.channels[managed].vlimit_on is False",
    ),
    # The limits as they change (Task 7: rules 16 to 18). Most are
    # judged by the tool's own tests. An _AIMED twin breaks the same guard and runs
    # the property test's regression, whose oracle must name the fault.
    Mutant(
        "SETUP_LOWER_LOOSENS",
        "a lower also drops each changed channel's current limit to none, so the"
        " bench file it renames loosens what it says it lowers",
        None,
        ((_LIMITS_TOOLS, _AFTER, _AFTER.replace(")\n", ') | {"amps": "none"}\n')),),
        _on_each_layout(f"{_LOWER}::test_lower_writes_file_and_memory[{{layout}}]"),
        "assert path.read_bytes() == original.replace(",
    ),
    Mutant(
        "SETUP_LOWER_LOOSENS_AIMED",
        "SETUP_LOWER_LOOSENS, judged by the regression aimed at it",
        None,
        ((_LIMITS_TOOLS, _AFTER, _AFTER.replace(")\n", ') | {"amps": "none"}\n')),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_installs_the_cap_it_can[{{layout}}]"
        ),
        'assert not any("not a lower" in e for e in problems)',
    ),
    Mutant(
        "SETUP_LOWER_SKIPS_CAP",
        "a lower leaves the cap it could install (the channel off and independent)"
        " as it was, saying nothing",
        None,
        ((_LIMITS_TOOLS, _TIGHTEN, _TIGHTEN_SKIPPED),),
        _on_each_layout(
            f"{_LOWER}::test_lower_installs_a_managed_cap[{{layout}}-False]"
        ),
        'assert data["caps"][channel] == {',
    ),
    Mutant(
        "SETUP_LOWER_SKIPS_CAP_AIMED",
        "SETUP_LOWER_SKIPS_CAP, judged by the regression aimed at it",
        None,
        ((_LIMITS_TOOLS, _TIGHTEN, _TIGHTEN_SKIPPED),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_installs_the_cap_it_can[{{layout}}]"
        ),
        'assert not any("could install CH1" in e for e in problems)',
    ),
    Mutant(
        "SETUP_LIVE_CAP_UNSAID",
        "a cap left uninstalled because its channel is on gets no notice, not even"
        " its standing target, so a lower on a live channel leaves its cap loose"
        " unseen",
        None,
        ((_KEITHLEY, _LIVE_NOTICE, _LIVE_UNSAID),),
        _on_each_layout(
            f"{_LOWER}::test_lower_installs_a_managed_cap[{{layout}}-True]"
        ),
        'assert any(n.startswith(waits) for n in data["notices"]), data["notices"]',
    ),
    Mutant(
        "SETUP_LIVE_CAP_UNSAID_AIMED",
        "SETUP_LIVE_CAP_UNSAID, judged by the regression aimed at it",
        None,
        ((_KEITHLEY, _LIVE_NOTICE, _LIVE_UNSAID),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_says_a_live_channels_cap_waits[{{layout}}]"
        ),
        'assert not any("no notice says so" in e for e in problems)',
    ),
    Mutant(
        "SETUP_LOWER_MEMORY_ONLY",
        "a lower publishes its limits in memory without writing the bench file, so"
        " a restart brings the old limits back",
        None,
        ((_LIMITS_TOOLS, _COMMIT_BENCH, _MEMORY_ONLY),),
        _on_each_layout(f"{_LOWER}::test_lower_writes_file_and_memory[{{layout}}]"),
        "assert path.read_bytes() == original.replace(",
    ),
    Mutant(
        "SETUP_LOWER_MEMORY_ONLY_AIMED",
        "SETUP_LOWER_MEMORY_ONLY, judged by the regression aimed at it",
        None,
        ((_LIMITS_TOOLS, _COMMIT_BENCH, _MEMORY_ONLY),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_installs_the_cap_it_can[{{layout}}]"
        ),
        'assert not any("no rename explains it" in e for e in problems)',
    ),
    Mutant(
        "SETUP_LOWER_FILE_FIRST",
        "a lower renames its bench file before it journals its intent",
        None,
        _FILE_FIRST,
        _on_each_layout(f"{_LOWER}::test_failed_intent_prevents_rename[{{layout}}]"),
        'assert path.read_bytes() == original and sim.channels["CH1"].vlimit == 5',
    ),
    Mutant(
        "SETUP_LOWER_FILE_FIRST_AIMED",
        "SETUP_LOWER_FILE_FIRST, judged by the regression aimed at it",
        None,
        _FILE_FIRST,
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_installs_the_cap_it_can[{{layout}}]"
        ),
        'assert not any("before its intent was journaled" in e for e in problems)',
    ),
    Mutant(
        "SETUP_FROZEN_FILE_FIRST",
        "the same early rename must precede its matching intent even if publication fails",
        None,
        _FILE_FIRST,
        _on_each_layout(
            f"{_PROPERTY}::test_a_frozen_lower_still_says_a_live_channels_cap_waits"
            "[{layout}]"
        ),
        'assert not any("before its intent was journaled" in e for e in problems)',
    ),
    Mutant(
        "SETUP_CAP_BEFORE_RENAME",
        "a lower installs its caps once its intent is journaled, before its bench"
        " file is renamed",
        None,
        ((_LIMITS_TOOLS, _RECORD_CHANGE, _RECORD_CHANGE + _EARLY_CAPS),),
        _on_each_layout(
            f"{_LOWER}::test_changed_at_commit_keeps_memory_grants_and_caps[{{layout}}]"
        ),
        'assert app.arming.active("high") and sim.channels["CH1"].vlimit == 5',
    ),
    Mutant(
        "SETUP_CAP_BEFORE_RENAME_AIMED",
        "SETUP_CAP_BEFORE_RENAME, judged by the regression aimed at it",
        None,
        ((_LIMITS_TOOLS, _RECORD_CHANGE, _RECORD_CHANGE + _EARLY_CAPS),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_writes_no_cap_before_its_rename[{{layout}}]"
        ),
        'assert not any("before its bench file was renamed" in e for e in problems)',
    ),
    Mutant(
        "SETUP_CAP_BEFORE_INTENT",
        "a lower installs its caps before journaling its intent",
        None,
        ((_LIMITS_TOOLS, _RECORD_CHANGE, _EARLY_CAPS + _RECORD_CHANGE),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_writes_no_cap_before_its_rename[{{layout}}]"
        ),
        'assert not any("before its intent" in e for e in problems)',
    ),
    Mutant(
        "SETUP_WRITE_OVER_CHANGED",
        "the writer doesn't check the bench file again just before its rename, so a"
        " hand edit saved while the new file is written is overwritten",
        None,
        (
            (
                "src/beamfind/benchfile.py",
                "                    self._still(candidate)\n",
                "",
            ),
        ),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_keeps_a_hand_edit_made_while_it_writes"
            "[{layout}]"
        ),
        'assert path.read_text(encoding="utf-8") == hand_edited',
    ),
    Mutant(
        "SETUP_ARM_LATE_REVISION",
        "bench_arm reads the limits' revision after its envelope check, so a lower"
        " published between the two leaves a grant checked against the old limits",
        None,
        (
            ("src/beamfind/bench_tools.py", _REVISIONS, ""),
            ("src/beamfind/bench_tools.py", _GRANT_CALL, _REVISIONS + _GRANT_CALL),
        ),
        _on_each_layout(f"{_LOWER}::test_arm_racing_a_lower[{{layout}}]"),
        'assert result.is_error and "arm again" in text(result)',
    ),
    Mutant(
        "SETUP_LOWER_KEEPS_GRANTS",
        "a lower ends no grant, so one above the new limits still approves an"
        " armed output_on",
        # WithGrant finds it by chance, usually in under a minute, and once not at all.
        None,
        ((_LIMITS_TOOLS, _REVOKE_EXCEEDING, "            ended = []\n"),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_lower_ends_a_grant_above_its_limits[{{layout}}]"
        ),
        "assert not problems",
    ),
    Mutant(
        "SETUP_LOWER_KEEPS_GRANTS_AIMED",
        "SETUP_LOWER_KEEPS_GRANTS, judged by a lower of the current",
        None,
        ((_LIMITS_TOOLS, _REVOKE_EXCEEDING, "            ended = []\n"),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_current_lower_revokes_the_actual_grant[{{layout}}]"
        ),
        'assert not any("active grant exceeds CH1" in e for e in problems)',
    ),
    Mutant(
        "SETUP_FROZEN_WRITES",
        "a frozen service admits writes, so after a failed swap a configure sets"
        " values against limits behind the bench file's",
        None,
        (("src/beamfind/workers.py", _FROZEN_GATE, _FROZEN_GATE_OPEN),),
        _on_each_layout(
            "tests/test_app_swap.py::test_frozen_refuses_all_but_turning_off[{layout}]"
        ),
        "assert result.is_error and RESTART in text(result), (name, text(result))",
    ),
    Mutant(
        "SETUP_FROZEN_WRITES_AIMED",
        "SETUP_FROZEN_WRITES, judged by the regression aimed at it",
        None,
        (("src/beamfind/workers.py", _FROZEN_GATE, _FROZEN_GATE_OPEN),),
        _on_each_layout(
            f"{_PROPERTY}::test_a_frozen_service_refuses_a_setting[{{layout}}]"
        ),
        'assert not any("a setting sent while" in e for e in problems)',
    ),
    Mutant(
        "SETUP_FROZEN_LOWER_UNSAID",
        "a lower whose swap failed keeps no record of the caps it asked for, so the"
        " old limits clear the notice that a live channel's cap waits",
        None,
        ((_LIMITS_TOOLS, _FROZEN_LOWER_CAP, "            if False:\n"),),
        # The standing target still answers for the channel in the property
        # machines, which the oracle accepts as its waiting notice; this test
        # asks for the live channel's own notice.
        _on_each_layout(
            f"{_LOWER}::test_a_live_channels_waiting_cap_stays_said_when_memory"
            "_refuses_a_lower[{layout}]"
        ),
        "assert any(n.startswith(waits) for n in notices), notices",
    ),
    Mutant(
        "SETUP_PAIRED_STOP_PER_CHANNEL",
        "a stop naming CH1 or CH2 in SERIES or PARALLEL stops only the channels"
        " named, so the paired output stays live",
        None,
        (
            (
                _KEITHLEY,
                "                    and self._may_be_paired()\n",
                "                    and False\n",
            ),
        ),
        _on_each_layout(
            f"{_BASE}::test_named_paired_stop_uses_the_master[CH2-SERIES-{{layout}}]"
        ),
        "assert not rig.sim.master and not rig.sim.live()",
    ),
    # These deterministic regressions aim at their guards every time.
    Mutant(
        "SETUP_RAISE_NONE",
        "raise gate: route none passes",
        None,
        (
            (
                "src/beamfind/app.py",
                _PROMPT_ONLY,
                _PROMPT_ONLY.replace('!= "prompt"', 'not in ("prompt", "none")'),
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_raise_commit_needs_the_prompt_route[{{layout}}]"
        ),
        "assert isinstance(outcome, Refused) and words in outcome.reason",
    ),
    Mutant(
        "SETUP_RAISE_ARMING",
        "raise gate: route arming passes",
        None,
        (
            (
                "src/beamfind/app.py",
                _PROMPT_ONLY,
                _PROMPT_ONLY.replace('!= "prompt"', 'not in ("prompt", "arming")'),
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_raise_commit_needs_the_prompt_route[{{layout}}]"
        ),
        "assert isinstance(outcome, Refused) and words in outcome.reason",
    ),
    Mutant(
        "SETUP_RAISE_SOME_CHANNELS",
        "raise gate: a before or after that leaves out one of the unit's channels,"
        " or names one it hasn't, passes the channel check",
        None,
        (("src/beamfind/app.py", _EVERY_CHANNEL, "        if False:\n"),),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_raise_commit_names_exactly_the_units_channels"
            "[{layout}]"
        ),
        "assert isinstance(refused, Refused) and NOT_EVERY_CHANNEL in refused.reason",
    ),
    Mutant(
        "SETUP_RAISE_STALE_UNCHANGED",
        "raise gate: a before that doesn't match the limits in force on a channel"
        " the raise doesn't change is accepted",
        None,
        (
            (
                "src/beamfind/app.py",
                _IN_FORCE,
                _IN_FORCE.replace(":\n", ' and policy != loaded["after"][channel]:\n'),
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_stale_before_on_an_unchanged_channel_is_refused"
            "[{layout}]"
        ),
        "assert isinstance(outcome, Refused) and NOT_IN_FORCE in outcome.reason",
    ),
    Mutant(
        "SETUP_RAISE_NO_SECOND_CHECK",
        "raise gate: no second check",
        None,
        (
            (
                "src/beamfind/workers.py",
                _RAISE_SECOND_CHECK,
                "                    pass\n",
            ),
        ),
        # The commit point refuses a bench_safe begun during the recheck too; only
        # the second check refuses a caller gone meanwhile.
        _on_each_layout(
            f"{_RAISE_TESTS}::test_cancel_during_the_recheck_refuses[{{layout}}]"
        ),
        'assert op["status"] == "failed", op',
    ),
    Mutant(
        "SUPPLY_CAP_ON_WHEN_LIVE",
        "a cap is switched on although its channel went live after the cap's value"
        " was written",
        None,
        (
            (
                _KEITHLEY,
                '        if live != "off":\n            raise _CapEnableRefused(\n',
                "        if False:\n            raise _CapEnableRefused(\n",
            ),
        ),
        # A group for each case, so every one must catch it.
        tuple(
            (
                (
                    "tests/instruments/test_supply_cap_notices.py::test_a_cap_is_not"
                    f"_switched_on_once_its_channel_is_live[2230-{change}]"
                ),
            )
            for change in ("lower", "reconnect", "unread")
        ),
        'assert not sim.channels["CH1"].vlimit_on, change',
    ),
    Mutant(
        "SUPPLY_CAP_WRITTEN_WHEN_NOT_OFF",
        "a connect writes a cap although its last check reads the channel on, or"
        " can't read it",
        None,
        (
            (
                _KEITHLEY,
                '        if live != "off":\n            seen.skip = _CapSkip(live, at_connect)\n',
                "        if False:\n            seen.skip = _CapSkip(live, at_connect)\n",
            ),
        ),
        # A group for each case, so both must catch it.
        tuple(
            (
                (
                    "tests/instruments/test_supply_cap_notices.py::test_a_cap_is_not"
                    f"_written_once_the_output_isnt_known_off[2230-{last}]"
                ),
            )
            for last in ("unknown", "live")
        ),
        'assert not result.is_error and sim.channels["CH1"].vlimit == 6',
    ),
    Mutant(
        "SUPPLY_RAISE_LAST_CHECK",
        "raise: a cap is moved although its channel went live after the follow read it"
        " off",
        None,
        (
            (
                _KEITHLEY,
                '            if (live := self._channel_live(ctx, master)) != "off":\n',
                '            if (live := reading["verdict"]) != "off":\n',
            ),
        ),
        (
            (
                "tests/instruments/test_supply_cap_notices.py"
                "::test_a_raise_does_not_move_a_cap_once_its_channel_isnt_known_off"
                "[2230-live-down]"
            ),
        ),
        "assert (cap.vlimit, cap.vlimit_on) == (found, True)",
    ),
    Mutant(
        "SUPPLY_CONFIGURE_LIVE",
        "supply_configure takes a live channel as off, and changes its setpoint"
        " without approval",
        None,
        (
            (
                _KEITHLEY,
                '            live = channel["live"]\n            setting = setpoints.volts',
                (
                    '            live = channel["live"]\n'
                    '            live = "off" if live == "on" else live\n'
                    "            setting = setpoints.volts"
                ),
            ),
        ),
        (
            (
                "tests/instruments/test_supply_panel_evidence.py"
                "::test_configure_refuses_even_to_lower_a_live_setpoint[2230]"
            ),
        ),
        'assert (await client.call_tool("supply_configure", args)).is_error',
    ),
    # supply_limits_raise's own guards (Design 7.2), through the tool.
    Mutant(
        "SETUP_RAISE_LIVE_PASSES",
        "raise: an affected channel that reads on passes the gate and the recheck",
        None,
        ((_KEITHLEY, _RAISE_NOT_OFF, "            if False:\n"),),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_refused_on_live_or_unknown[{{layout}}-live]"
        ),
        "assert result.is_error, message",
    ),
    Mutant(
        "SETUP_RAISE_UNKNOWN_AS_OFF",
        "raise: an affected channel whose state is unknown is taken as off",
        None,
        ((_KEITHLEY, _RAISE_NOT_OFF, _RAISE_NOT_OFF.replace('!= "off"', '== "on"')),),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_refused_on_live_or_unknown"
            "[{layout}-master unread]",
            f"{_RAISE_TOOL}::test_raise_refused_on_live_or_unknown"
            "[{layout}-state unread]",
        ),
        "assert result.is_error, message",
    ),
    Mutant(
        "SETUP_RAISE_RECHECK_IGNORES_STATE",
        "raise: the recheck after the intent ignores a channel now on or unknown",
        None,
        (
            (
                _LIMITS_TOOLS,
                "            return f\"{'; '.join(problems)}; {not_applied}\"\n",
                "            pass\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_refused_on_live_or_unknown"
            "[{layout}-live at recheck]",
            f"{_RAISE_TOOL}::test_raise_refused_on_live_or_unknown"
            "[{layout}-unknown at recheck]",
        ),
        "assert result.is_error, message",
    ),
    Mutant(
        "SETUP_RAISE_UNMANAGED_MOVED",
        "raise: a channel whose cap the bench file doesn't manage has its cap moved",
        None,
        (
            (
                _LIMITS_TOOLS,
                '            and before[name]["supply_volts_cap"] is True\n',
                "            and True\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_never_touches_an_unmanaged_cap[{{layout}}-6.0]"
        ),
        'assert cap(sim, "CH1") == (found, True)',
    ),
    Mutant(
        "SETUP_RAISE_TIGHTER_OVERWRITTEN",
        "raise: a managed cap tighter than the old limit is moved up to the new one",
        None,
        (
            (
                _KEITHLEY,
                "        if cap < cap_volts(old_volts) - QUANTUM / 2:\n",
                "        if False:\n",
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_keeps_a_tighter_cap[{{layout}}]"),
        "assert cap(sim, capped) == (2.0, True)",
    ),
    Mutant(
        "SETUP_RAISE_STEP_NUMBERS_NONE",
        'raise: a dropped cap\'s step turns a "none" limit into a number, crashing',
        None,
        (
            (
                _KEITHLEY,
                (
                    "        unit = self.unit.name\n"
                    '        if new["supply_volts_cap"] is not True:\n'
                ),
                (
                    "        unit = self.unit.name\n"
                    '        cap_volts(new["volts"])\n'
                    '        if new["supply_volts_cap"] is not True:\n'
                ),
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_raise_that_drops_the_cap_finishes_after_the"
            "_rename[{layout}-none-kept]",
        ),
        "assert not result.is_error, text(result)",
    ),
    Mutant(
        "SETUP_RAISE_CAP_UNSELECTED",
        "raise: a cap is written on whichever channel is selected, not its own",
        None,
        (
            (
                _KEITHLEY,
                _RAISE_SELECTED + "            self._select(ctx, name)\n",
                _RAISE_SELECTED,
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_moves_a_managed_cap[{{layout}}]"),
        "assert cap(sim, capped) == (5.0, True)",
    ),
    Mutant(
        "SETUP_RAISE_CAP_BEFORE_RENAME",
        "raise: a cap is moved before the bench file is renamed",
        None,
        (
            (
                _LIMITS_TOOLS,
                _RAISE_COMMITTED,
                "            for name in affected:\n"
                "                self._follow_raised_cap(ctx, name, before[name],"
                " after[name])\n" + _RAISE_COMMITTED,
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_order[{{layout}}-move]"),
        "assert journal_at < rename_at < min(s.seq for s in writes)",
    ),
    Mutant(
        "SETUP_RAISE_FAILED_AS_DONE",
        "raise: a bench file write that fails before the rename is journaled done",
        None,
        (
            (
                _LIMITS_TOOLS,
                '                ctx.set_outcome("failed", outcome)\n',
                '                ctx.set_outcome("done", outcome)\n',
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_file_write_fails[{{layout}}]"),
        'assert [op["status"] for op in ops] == ["failed"], ops',
    ),
    Mutant(
        "SETUP_RAISE_OFF_UNREAD",
        "raise: a cap switched off isn't read back",
        None,
        (
            (
                _KEITHLEY,
                '                if _bit(ctx.query("voltage.limit.state")) is not False:\n',
                "                if False:\n",
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_switches_a_cap_off[{{layout}}]"),
        'assert sent[off + 1] == "VOLTAGE:LIMIT:STATE?"  # its own read-back',
    ),
    # A waiting turn-off goes before a limits change's optional cap work, and a
    # raise never lowers a setpoint (Task 9 fix round 1).
    Mutant(
        "SETUP_RAISE_IGNORES_TURN_OFF",
        "raise: a turn-off queued once the file is written waits for the cap follow",
        None,
        (
            (
                _LIMITS_TOOLS,
                (
                    "        for name in affected:\n"
                    "            waiting = waiting or ctx.turn_off_waiting\n"
                ),
                "        for name in affected:\n            waiting = False\n",
            ),
            # The per-command boundary (fix round 2) backs the per-channel check up, and
            # so does the call's age before each write: ignoring the turn-off means
            # ignoring it at all three.
            _OPTIONAL_IO_IGNORES_TURN_OFF,
            _WRITES_PAST_A_STOP,
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_waiting_turn_off_goes_before_a_raises_cap_work"
            "[{layout}-supply_output_off]"
        ),
        "assert cap_writes(sim, mark) == []",
    ),
    Mutant(
        "SETUP_LOWER_IGNORES_TURN_OFF",
        "lower: a turn-off queued once the file is written waits for the tightening",
        None,
        (
            (
                _LIMITS_TOOLS,
                "                waiting = waiting or ctx.turn_off_waiting\n",
                "                waiting = False\n",
            ),
            _OPTIONAL_IO_IGNORES_TURN_OFF,
        ),
        _on_each_layout(
            f"{_LOWER}::test_a_waiting_turn_off_goes_before_a_lowers_cap_work"
            "[{layout}-supply_output_off]"
        ),
        "assert writes == []",
    ),
    Mutant(
        "SETUP_RAISE_CLAMPS_SETPOINT",
        "raise: a cap below an off channel's setpoint is installed, lowering it",
        None,
        (
            (
                _KEITHLEY,
                "            elif setpoint > target + QUANTUM / 2:\n",
                "            elif False:\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_raise_refuses_a_cap_below_the_channels_setpoint"
            "[{layout}-gate]",
            f"{_RAISE_TOOL}::test_a_raise_refuses_a_cap_below_the_channels_setpoint"
            "[{layout}-recheck]",
        ),
        "assert result.is_error, message",
    ),
    # A waiting turn-off goes before the next optional command, the setpoint check
    # is only where the follow writes a cap, and a step names no reading it lacks
    # (Task 9 fix round 2).
    Mutant(
        "SETUP_OPTIONAL_IO_IGNORES_TURN_OFF",
        "optional I/O: a turn-off queued during a raise's cap write waits for the rest"
        " of it",
        None,
        (_OPTIONAL_IO_IGNORES_TURN_OFF,),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_waiting_turn_off_stops_a_raise_at_its_next_command"
            "[{layout}-value-sent-supply_output_off]",
            f"{_LOWER}::test_a_waiting_turn_off_stops_a_lower_at_its_next_command"
            "[{layout}-value-sent-supply_output_off]",
        ),
        "assert optional_before_off(sim, mark) == []",
    ),
    Mutant(
        "SETUP_RAISE_SETPOINT_CHECKED_UNWRITTEN",
        "raise: a setpoint above the new cap refuses even where the cap isn't written",
        None,
        (
            (
                _KEITHLEY,
                '            if move != "moved":\n',
                "            if move is None:\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_raise_checks_the_setpoint_only_of_a_cap_it_would"
            "_install[{layout}-off-high-gate]",
            f"{_RAISE_TOOL}::test_a_raise_checks_the_setpoint_only_of_a_cap_it_would"
            "_install[{layout}-off-high-recheck]",
        ),
        "assert not raised.is_error, text(raised)",
    ),
    Mutant(
        "SETUP_RAISE_STEP_FROM_NO_READING",
        "raise: a cap the follow couldn't read keeps a step without its read-back",
        None,
        (
            (
                _LIMITS_TOOLS,
                (
                    "            if name in unread_why and cap.vlimit is not None and"
                    " cap.on is not None:\n"
                ),
                "            if False:\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_cap_unread_in_the_follow_gets_the_step_of_its"
            "_read_back[{layout}-VOLTAGE:LIMIT?]"
        ),
        "assert step is not None and float(step[1]) == 2.0, notice",
    ),
    Mutant(
        "SETUP_CAP_REFUSAL_HIDDEN_BY_TURN_OFF",
        "a cap whose value read back wrong is reported as left by a turn-off, not as"
        " unconfirmed",
        None,
        (
            (
                _KEITHLEY,
                (
                    "            except TurnOffFirst:\n"
                    "                # The cap's own refusal stands"
                ),
                (
                    "            except ZeroDivisionError:\n"
                    "                # The cap's own refusal stands"
                ),
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_garbled_cap_read_back_stands_when_a_turn_off_waits"
            "[{layout}]"
        ),
        "assert raised.is_error",
    ),
    Mutant(
        "SETUP_STOPPED_CAP_CALLED_INSTALLED",
        "a cap switched on but not read back when a turn-off stopped it is reported"
        " installed",
        None,
        (
            (
                _LIMITS_TOOLS,
                '        if not read_after(state_at, "voltage.limit.state?"):\n',
                "        if False:\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_a_waiting_turn_off_stops_a_raise_at_its_next_command"
            "[{layout}-state-sent-bench_safe]"
        ),
        "assert STOPPED_AS[stop].format(v=5) in notice, notice",
    ),
    Mutant(
        "COMMIT_POINT",
        "commit gate: the transition to COMMITTED doesn't check again with the"
        " worker's lock, so a bench_safe begun between the second check's read of"
        " the epoch and the commit is ignored, and output_on sends OUTPUT ON (or a"
        " raise commits) after it",
        # The machines never pause a commit there: the regressions call begin_safe
        # in that window, for _commit and commit_limits, on each layout.
        None,
        (("src/beamfind/workers.py", _COMMIT_POINT, "            pass\n"),),
        _on_each_layout(*_COMMIT_POINT_TESTS),
        "assert STOP_RAN in said, said",
    ),
    Mutant(
        "BENCH_SAFE_PIECEMEAL",
        "bench_safe moves each unit's epoch in turn, without the commit barriers,"
        " so a call on a later unit commits, and sends OUTPUT ON, after bench_safe"
        " began on an earlier one",
        # The machines run one unit; the regression lets the second supply's call go
        # the moment the first supply's epoch moves, on each layout.
        None,
        (("src/beamfind/app.py", _AT_ONCE, _ONE_AT_A_TIME),),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_bench_safe_moves_every_units_epoch_at_once"
            "[{layout}]"
        ),
        _OUTPUT_ON_NEVER_SENT,
    ),
    Mutant(
        "BENCH_SAFE_REVOKES_FIRST",
        "bench_safe ends the arming grants before it moves the epochs, so an armed"
        " call past its last grant check commits, and sends OUTPUT ON, after"
        " bench_safe began",
        # The machines never pause a commit there: the regression lets the armed
        # call go the moment the grants end, on each layout.
        None,
        (
            ("src/beamfind/bench_tools.py", _BEGIN_SAFE, "    pass\n"),
            (
                "src/beamfind/bench_tools.py",
                _REVOKE_ALL,
                _REVOKE_ALL + "        app.begin_safe()\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_bench_safe_ends_the_grants_only_after_every_epoch"
            "_moved[{layout}]"
        ),
        _OUTPUT_ON_NEVER_SENT,
    ),
    Mutant(
        "OWN_STOP_STAYS_NARROW_AFTER_A_REOPEN",
        "a stop of one output that lost its link on the way leaves the others on",
        None,
        (
            (
                "src/beamfind/instruments/base.py",
                "            restarted = again or ctx.link_lost\n",
                "            restarted = again\n",
            ),
        ),
        (
            f"{_OWN_STOP}::test_a_stop_of_one_output_that_loses_its_link_covers_them_all"
            + "[SYSTEM:REMOTE-True]",
        ),
        'assert sim.live() == (set() if covers_all else {"CH2"})',
    ),
    Mutant(
        "OWN_STOP_CHECKS_LEASE",
        "an instrument's own stop is refused by another session's lease",
        None,
        (("src/beamfind/server.py", _STOP_ROUTE, "        if False:\n"),),
        tuple(
            f"{_OWN_STOP}::test_a_stop_goes_past_another_sessions_lease_and_leaves_it"
            f"[{name}]"
            for name in ("supply", "afg", "load")
        ),
        "assert not result.is_error, text(result)",
    ),
    Mutant(
        "OWN_STOP_LEAVES_OLDER_CALLS",
        "an instrument's own stop doesn't make earlier calls stale, so a turn-on made"
        " before it commits and sends OUTPUT ON after it",
        None,
        ((_WORKERS, _OVERTAKES, ""),),
        (_OLDER_TURN_ON,),
        'assert said == "a stop ran after this call was made, so nothing was sent"',
    ),
    Mutant(
        "STOP_HOLDS_UP_A_DISABLE",
        "a stop refuses the disable in a configure that it overtook, so the channel stays"
        " enabled",
        None,
        (
            (
                _WORKERS,
                "            or (entry_id in self._taking_away and args and not any(args.values()))\n",
                "",
            ),
        ),
        (f"{_ENERGIZE}::test_a_stop_never_holds_up_a_configures_disable",),
        'assert rig.sim.channels["CH1"].enabled is False',
    ),
    Mutant(
        "SETUP_ARMABLE_IGNORED",
        "arming: armable ignored",
        None,
        (
            (
                "src/beamfind/bench_tools.py",
                _ARMABLE,
                "    if spec.unit is None or spec.effect is not Effect.ENERGIZE:\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TESTS}::test_unarmable_tools_are_left_out[{{layout}}]"
        ),
        "assert armed.is_error and NEVER_ARMED in text(armed)",
    ),
    Mutant(
        "SETUP_RAISE_STALE",
        "a stale before accepted",
        None,
        (
            ("src/beamfind/app.py", _IN_FORCE, "            if False:\n"),
            (_LIMITS_TOOLS, "        if in_force != before:\n", "        if False:\n"),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_before_compares_loaded_values[{{layout}}]"
        ),
        "assert refused.is_error and NOT_IN_FORCE in text(refused), text(refused)",
    ),
    Mutant(
        "SETUP_RAISE_AS_LOWER",
        "a raise journaled as a lower",
        None,
        (
            (
                "src/beamfind/workers.py",
                '"kind": LIMITS_RAISE,',
                '"kind": "limits_lower",',
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_moves_a_managed_cap[{{layout}}]"),
        'assert detail["kind"] == "limits_raise"',
    ),
    Mutant(
        "SETUP_RAISE_LIVE_SETPOINT",
        "a raise that also changes a live setpoint",
        None,
        (
            (
                _LIMITS_TOOLS,
                _RAISE_COMMITTED,
                _RAISE_COMMITTED
                + _LIVE_CH1
                + '                ctx.send("source.current", {"amps": 1.5})\n',
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_soft_limit_on_a_live_channel[{{layout}}]"
        ),
        "assert (state.volts, state.amps, state.timer_on, state.timer_delay) == kept",
    ),
    Mutant(
        "SETUP_RAISE_LIVE_CAP",
        "a raise that loosens a live channel's cap",
        None,
        (
            (
                _LIMITS_TOOLS,
                _RAISE_COMMITTED,
                _RAISE_COMMITTED
                + _LIVE_CH1
                + '                ctx.send("voltage.limit.state", {"state": False})\n',
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_soft_limit_on_a_live_channel[{{layout}}]"
        ),
        "assert cap_writes(sim, mark) == []",
    ),
    Mutant(
        "SETUP_RAISE_TIGHTER_CAP",
        "a raise that loosens a cap tighter than the old limit",
        None,
        (
            (
                _KEITHLEY,
                "        if cap < cap_volts(old_volts) - QUANTUM / 2:\n",
                "        if False:\n",
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_keeps_a_tighter_cap[{{layout}}]"),
        "assert cap(sim, capped) == (2.0, True)",
    ),
    Mutant(
        "SETUP_RAISE_ABOVE_AFTER",
        "a raise that sets a cap above after",
        None,
        (
            (
                _KEITHLEY,
                "target = cap_volts(bound) if keeps else None",
                "target = cap_volts(bound) + QUANTUM if keeps else None",
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_moves_a_managed_cap[{{layout}}]"),
        "assert cap(sim, capped) == (5.0, True)",
    ),
    Mutant(
        "SETUP_RAISE_EARLY_OFF",
        "a cap switched off before the commit",
        None,
        (
            (
                _LIMITS_TOOLS,
                _COMMIT_LIMITS,
                "            for name in affected:\n"
                '                if not after[name]["supply_volts_cap"]:\n'
                "                    self._select(ctx, name)\n"
                '                    ctx.send("voltage.limit.state", {"state": False})\n'
                + _COMMIT_LIMITS,
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_order[{{layout}}-drop]"),
        "assert [s.text for s in writes if s.seq < journal_at] == []",
    ),
    Mutant(
        "SETUP_RAISE_AT_CONNECT",
        "a cap loosened outside a raise at connect",
        None,
        (
            (
                _KEITHLEY,
                "        if cap_on is True and cap is not None and cap <= limit:\n",
                "        if cap_on is True and cap is not None and cap == limit:\n",
            ),
        ),
        _on_each_layout(
            f"{_BASE}::test_cap_notices_only_for_managed_channels[{{layout}}]"
        ),
        "assert rig.sim.channels[managed].vlimit == 3",
    ),
    Mutant(
        "SETUP_RAISE_AT_OUTPUT_ON",
        "a cap loosened outside a raise at output-on",
        None,
        (
            (
                _KEITHLEY,
                "        if _cap_installed(cap, cap_on, bench):\n",
                "        if _cap_installed(cap, cap_on, bench) and cap == limit:\n",
            ),
        ),
        _on_each_layout(f"{_ENERGIZE}::test_output_on_keeps_a_tighter_cap[{{layout}}]"),
        'assert (rig.sim.channels["CH1"].vlimit, rig.sim.channels["CH1"].vlimit_on) == (',
    ),
    Mutant(
        "SETUP_RAISE_MISSING_FLAG",
        "a cap flag left out of after taken as false",
        None,
        (
            (
                _LIMITS_TOOLS,
                "                for side in (args.before, args.after)\n",
                '                for side in (args.before, {n: {"supply_volts_cap": False} | p for n, p in args.after.items()})\n',
            ),
        ),
        _on_each_layout(f"{_RAISE_TOOL}::test_raise_needs_every_field[{{layout}}]"),
        'assert refused.is_error and "supply_volts_cap: field required" in text(refused)',
    ),
    Mutant(
        "SETUP_RAISE_UNMANAGED",
        "a raise that switches off an unmanaged cap",
        None,
        (
            (
                _LIMITS_TOOLS,
                '            and before[name]["supply_volts_cap"] is True\n',
                "            and True\n",
            ),
        ),
        _on_each_layout(
            f"{_RAISE_TOOL}::test_raise_never_touches_an_unmanaged_cap[{{layout}}-6.0]"
        ),
        'assert cap(sim, "CH1") == (found, True)',
    ),
    Mutant(
        "SETUP_RESTART_OWN_ON",
        "a restart doesn't wait for an output that Beamfind turned on",
        None,
        (
            (
                "src/beamfind/workers.py",
                "Ours(at, n in lit) for n in outputs}",
                "Ours(at, n in lit) for n in outputs & lit}",
            ),
        ),
        tests=(f"{_RESTART}[turned_on]",),
        expect='assert not answer["idle"] and not b.app.draining',
    ),
    Mutant(
        "SETUP_RESTART_OWN_LIVE",
        "a restart doesn't wait for an output that was on and that Beamfind changed",
        None,
        (
            (
                "src/beamfind/workers.py",
                "Ours(at, n in lit) for n in outputs}",
                "Ours(at, n in lit) for n in outputs - lit}",
            ),
        ),
        tests=(f"{_RESTART}[changed_live]",),
        expect='assert not answer["idle"] and not b.app.draining',
    ),
    Mutant(
        "SCOPE_RESET_SEEN",
        "accept a Single without seeing the acquisition count reset",
        None,
        (
            (
                _CAPTURE,
                "        not seq.reset_seen\n        or seq.running",
                "        False\n        or seq.running",
            ),
        ),
        tests=(f"{_GUARDS}::test_missing_reset",),
        expect="assert out.is_error and NOT_NEW in srv.text(out)",
    ),
    Mutant(
        "SCOPE_READY_FRESH",
        "trust READY before it is fresh or held long enough",
        None,
        (
            (
                _CAPTURE,
                "            and (self.fresh or now >= self._ready_since + 2.0 + self.pretrigger_s)\n",
                "",
            ),
        ),
        tests=(f"{_GUARDS}::test_held_ready_is_still_stale_after_the_fill",),
        expect="assert seq.ready_wall is None",
    ),
    Mutant(
        "SCOPE_FORCED",
        "label a forced capture triggered",
        None,
        (
            (
                _CAPTURE,
                'label="forced" if seq.forced else "triggered",',
                'label="triggered",',
            ),
        ),
        tests=(f"{_GUARDS}::test_force_label",),
        expect='assert out.structured_content["trigger"] == "forced"',
    ),
    Mutant(
        "SCOPE_STIMULUS",
        "date a stimulus at the first counted write of the call",
        None,
        (
            (
                _WORKERS,
                "self._write_wall = self._send_wall",
                "if self._write_wall is None: self._write_wall = self._send_wall",
            ),
        ),
        tests=("tests/test_app_writes.py::test_stimulus_is_the_last_write_otherwise",),
        expect='assert rig.elsewhere() == ("psu", last, "psu_configure")',
    ),
    Mutant(
        "SCOPE_EARLY_TRIGGER",
        "accept a trigger window wholly before the stimulus",
        None,
        ((_WATCH, "if upper < at:", "if False:"),),
        tests=(f"{_GUARDS}::test_early_trigger",),
        expect='assert out.is_error and "this record doesn\'t show it" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_UNEXPLAINED",
        "fetch ignores changes the watch could not explain",
        None,
        ((_CAPTURE, "if watch.unexplained:", "if False:"),),
        tests=(f"{_GUARDS}::test_watch_saw_a_second_single",),
        expect='assert out.is_error and "the arm\'s watch saw" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_ARM_GENERATION",
        "fetch trusts an arm from an earlier connection",
        None,
        (
            (
                _COUNTING,
                "if arm.generation != ctx.unit.generation or ctx.unit.health is not Health.OK:",
                "if ctx.unit.health is not Health.OK:",
            ),
        ),
        tests=(f"{_GUARDS}::test_fetch_after_reconnect",),
        expect="assert out.is_error and RECONNECTED in srv.text(out)",
    ),
    Mutant(
        "SCOPE_FINAL_READ",
        "omit the delayed state and count check after the last transfer",
        None,
        (
            (
                _CAPTURE,
                "    _check_record(driver, ctx, plan.expected)\n    return waves",
                "    return waves",
            ),
        ),
        tests=(
            "tests/scope/test_capture.py::test_each_channel_has_its_own_pair_of_checks",
        ),
        expect="assert r.sent[second + 1 : second + 5] == [STATE, COUNT, STATE, COUNT]",
    ),
    Mutant(
        "SCOPE_RUNSTOP",
        "fetch allows continuous acquisition after an arm",
        None,
        (
            (
                _CAPTURE,
                'if after != "sequence":',
                'if after not in ("sequence", "runstop"):',
            ),
        ),
        tests=(f"{_GUARDS}::test_continuous_run_after_arm",),
        expect='assert out.is_error and "set to run continuously" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_RUNNING_ELSEWHERE",
        "fetch ignores a call still running on another unit",
        None,
        ((_COUNTING, "            if running:\n", "            if False:\n"),),
        tests=(
            "tests/test_scope_property.py::test_fetch_waits_for_the_parallel_configure",
        ),
        expect='assert fetch.refusal and "supply_configure is still running" in fetch.refusal',
    ),
    Mutant(
        "SCOPE_NORMAL",
        "accept a change out of Normal at the final settings read",
        None,
        ((_CAPTURE, 'if trigger.mode != "normal":', "if False:"),),
        tests=(f"{_GUARDS}::test_auto_at_settings_read",),
        expect='assert out.is_error and "trigger mode was changed at the panel" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_WATCH_DONE",
        "stop polling acquisition state as soon as the Single completes",
        None,
        (
            (
                _WATCH,
                "        running = _acquiring(driver, ctx)\n        watch.polls += 1",
                "        running = False\n        watch.polls += 1",
            ),
        ),
        tests=(
            "tests/scope/test_watch.py::test_watch_polls_only_two_queries_and_no_error_reads",
        ),
        expect="assert r.sent == [STATE, STATE]",
    ),
    Mutant(
        "SCOPE_COUNT_ZERO",
        "drop the warning when the count on screen is zero",
        None,
        ((_CAPTURE, "warnings.append(COUNT_ZERO)", "pass"),),
        tests=(f"{_GUARDS}::test_zero_count_warning",),
        expect='assert ZERO in out.structured_content["warnings"]',
    ),
    Mutant(
        "SCOPE_SELECT",
        "skip the last channel selection check before WAVFrm?",
        None,
        ((_TEK, '            self._still_on(ctx, ch, n, "the transfer")\n', ""),),
        tests=(
            "tests/instruments/test_tek_mso2000_hooks.py::test_waveform_read_checks_select_last_before_each_waveform_query",
        ),
        expect="assert sent == [",
    ),
    Mutant(
        "SCOPE_SELECT_DIGITAL",
        "skip the last check of the digital lines before WAVFrm?",
        None,
        ((_TEK, '            self._lines_still_on(ctx, lines, "the transfer")\n', ""),),
        tests=(
            "tests/instruments/test_tek_mso2000_hooks.py::test_digital_read_checks_every_line_last_before_each_record_query",
        ),
        expect="assert sent == [",
    ),
    # Every example starts by changing the trigger source on a fresh lease.
    Mutant(
        "SCOPE_SAVE_FIRST",
        "skip saving the setup before the first change of a lease",
        None,
        ((_KEPT, "if session is None or kept == epoch:", "if True:"),),
        (f"{_SCOPE_FAMILY}::test_conformance[writing_hooks_save_first]",),
        "assert at is not None and at + len(reading) <= writes[0], (",
    ),
    Mutant(
        "SCOPE_REAUTHORIZE_IDENTITY",
        "write zero before checking the USB device identity",
        None,
        (
            (
                _DISCOVERY,
                'directory = _checked_directory(device, sysfs_root, "re-authorize")',
                "directory = _usb_directory(sysfs_root, device)",
            ),
        ),
        tests=(f"{_GUARDS}::test_identity_before_deauthorization",),
        expect="assert paused == []",
    ),
    Mutant(
        "SCOPE_DRAIN",
        "try to drain a late reply after a read timeout",
        None,
        (
            (
                _USBTMC,
                '            raise self._ambiguous("read", _describe(error)) from error',
                '            if isinstance(error, TimeoutError): port.read(contract.max_bytes)\n            raise self._ambiguous("read", _describe(error)) from error',
            ),
        ),
        tests=(f"{_GUARDS}::test_timeout_ends_reads",),
        expect="assert port.read_calls == 1",
    ),
    Mutant(
        "SCOPE_SCREEN_ENABLE",
        "enable an off channel while taking a record from the screen",
        None,
        (
            (
                _CAPTURE,
                'raise ToolError(f"{ch} is off, so its record can\'t be read", unit=unit)',
                "channel = driver.channel_set(ctx, ch, ChannelChange(enabled=True))",
            ),
        ),
        tests=(f"{_GUARDS}::test_off_channel_stays_off",),
        expect='assert out.is_error and "CH1 is off" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_STALE_TRIG",
        "let a stale TRIG count as triggered-first",
        None,
        (
            (
                _CAPTURE,
                'self.possible_trigger = filled and self.fresh and state == "triggered"',
                'self.possible_trigger = filled and state == "triggered"',
            ),
        ),
        tests=(f"{_GUARDS}::test_stale_trig_does_not_beat_the_arm",),
        expect="assert not result.triggered_first",
    ),
    Mutant(
        "SCOPE_AVERAGE",
        "accept an on-screen Average below NUMAVG without a warning",
        None,
        ((_CAPTURE, "elif count < target:", "elif False:"),),
        tests=(f"{_GUARDS}::test_partial_average",),
        expect='assert out.is_error and "partial Average" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_QUARANTINE",
        "probe the original USB link without completed re-authorization",
        None,
        (
            (
                _INCIDENT,
                "return incident.reset_by_reauthorization and device == dead",
                "return device == dead",
            ),
        ),
        tests=(f"{_GUARDS}::test_no_probe_after_failed_reauthorization",),
        expect='assert rig.since(mark, "open") == []',
    ),
    Mutant(
        "SCOPE_RESTORE_DEADLINE",
        "drop the identity read deadline override after restore",
        None,
        (
            (
                _TEK,
                'ctx.query("common.idn", deadline_s=RESTORE_IDENTITY_S)',
                'ctx.query("common.idn")',
            ),
        ),
        tests=(f"{_GUARDS}::test_identity_deadline_after_restore",),
        expect="assert read.timeout_s >= 30",
    ),
    Mutant(
        "SCOPE_BUSY_SYNC",
        "write the busy marker without syncing it",
        None,
        (
            (
                _JOURNAL,
                "self._append(self._marks, kind, record, sync=True)",
                "self._append(self._marks, kind, record, sync=False)",
            ),
        ),
        tests=("tests/test_journal.py::test_busy_marker_is_synced",),
        expect="assert seen == [1]",
    ),
    Mutant(
        "SCOPE_PENDING_WRITE",
        "admit a write while an arm is pending",
        None,
        (
            (
                _COUNTING,
                "if not turning_off and arm is not None and self._arm_permit is None:",
                "if False:",
            ),
        ),
        tests=(f"{_GUARDS}::test_write_during_arm",),
        expect='assert out.is_error and "pending arm" in srv.text(out)',
    ),
    Mutant(
        "SCOPE_HEADER_WRITE",
        "count HEADer OFF in framing as a write",
        None,
        (
            (
                _WORKERS,
                'if kind == "set" and not (self._worker_io or self._framing):',
                'if kind == "set" and not self._worker_io and (not self._framing or text == "HEADer OFF"):',
            ),
        ),
        tests=("tests/scope/test_setups.py::test_header_off_takes_no_lease",),
        expect='assert not app.leases.is_held("scope")',
    ),
    Mutant(
        "C1",
        "a combine to SERIES sends TRACK's form, a mode the layout doesn't declare",
        # NoApproval met it on the 2230 but not the 2220 within the budget (Task 6):
        # the regression aims at it every time.
        None,
        (
            (
                _KEITHLEY,
                '            "SERIES": "instrument.combine.series",\n',
                '            "SERIES": "instrument.combine.track",\n',
            ),
            # The parser refuses a refused form, so the mutant lets the driver send it.
            (
                "catalogs/keithley2230.json",
                (
                    '        "wire": "INSTRUMENT:COMBINE:TRACK",\n'
                    '        "effect": "ENERGIZE",\n'
                    '        "refused": "use <unit>_configure(combine=...)"\n'
                ),
                (
                    '        "wire": "INSTRUMENT:COMBINE:TRACK",\n'
                    '        "effect": "ENERGIZE",\n'
                    '        "internal": "use <unit>_configure(combine=...)"\n'
                ),
            ),
        ),
        (f"{_PROPERTY}::test_a_server_combine_into_series_is_judged_by_rule_6",),
        "assert not problems",
    ),
    Mutant(
        "C2",
        "a combine goes out without the master read off",
        # The machines missed it within the budget on both layouts (Task 6).
        None,
        (
            (
                _KEITHLEY,
                (
                    '        if snap["master"] is not False:\n'
                    "            problems.append(\n"
                    '                f"the master must be off'
                ),
                (
                    "        if False:\n"
                    "            problems.append(\n"
                    '                f"the master must be off'
                ),
            ),
            (
                _KEITHLEY,
                (
                    '        reply = ctx.query("output.state")\n'
                    "        if _bit(reply) is not False:\n"
                    "            raise ToolError(\n"
                    '                f"OUTPUT? read {reply.strip()!r} just before combining.'
                ),
                (
                    '        reply = ""\n'
                    "        if False:\n"
                    "            raise ToolError(\n"
                    '                f"OUTPUT? read {reply.strip()!r} just before combining.'
                ),
            ),
        ),
        (f"{_PROPERTY}::test_a_server_combine_with_the_master_on_is_refused",),
        "assert not problems",
    ),
    Mutant(
        "C3",
        "leaving a mode skips the member caps' put-back and its notice",
        # The machines missed it within the budget on both layouts (Task 6).
        None,
        (
            (
                _KEITHLEY,
                (
                    '                    if target == "NONE":\n'
                    "                        notes.extend(self._restore_member_caps(ctx, snap))\n"
                ),
                "",
            ),
        ),
        (f"{_PROPERTY}::test_leaving_a_mode_puts_the_member_caps_back",),
        "assert {name: caps[name] for name in wanted} == wanted",
    ),
    Mutant(
        "C4",
        "an armed call may cross the high-voltage line",
        # The machines missed it within the budget on both layouts (Task 6).
        None,
        (
            (
                "src/beamfind/supply/high_voltage.py",
                "    if required is not None and armed:\n",
                "    if required is not None and armed and False:\n",
            ),
        ),
        (f"{_PROPERTY}::test_an_armed_turn_on_above_the_line_is_refused",),
        "assert result.is_error",
    ),
    Mutant(
        "C5",
        "a remote combine resets the carrier above its combined limits",
        None,
        (
            (
                _KEITHLEY,
                "            if volts < 1 or amps < 0.1:\n",
                "            if False:\n",
            ),
        ),
        _on_each_layout(
            f"{_PROPERTY}::test_zero_limits_prevent_a_remote_reset[{{layout}}]"
        ),
        "assert not problems",
    ),
    # The meter's rules, each caught by a test of the family or its serial link.
    Mutant(
        "METER_LOST_ANSWER_UNCHECKED",
        "after a lost answer a session's hold on the meter stays with no look at its"
        " settings, though someone may be at the panel",
        None,
        (
            (
                _FLUKE45,
                "        self._lost_one = True\n",
                "        self._lost_one = True\n        return None\n",
            ),
        ),
        (
            (
                f"{_FLUKE45_TESTS}::test_conformance[a_lost_prompt_recovers_once_and_"
                "names_the_menu]"
            ),
        ),
        'assert rig.worker.takeovers() == 1, "settings not compared at once"',
    ),
    Mutant(
        "METER_UNVERIFIED_QUERY",
        "a rendered query the bench hasn't verified on the unit's profile is sent"
        " (RANGE2? on the Fluke 45 profile)",
        None,
        (
            ("src/beamfind/workers.py", _VERIFIED_AT_SEND, _NEVER_AT_SEND),
            (
                _FLUKE45,
                "        if secondary.on and ctx.unit.profile == DMM4020_PROFILE:\n",
                "        if secondary.on:\n",
            ),
        ),
        (f"{_FLUKE45_TESTS}::test_the_fluke45_underload_spelling",),
        "assert result.readings[1].range_code is None",
    ),
    Mutant(
        "METER_SETTER_BEFORE_IDENTITY",
        "the meter's power-on bit leaves the identity standing, so a setter goes"
        " before *IDN? matches again",
        None,
        ((_FLUKE45, '        ctx.identity_stale(f"{unit} {POWERED_ON}")\n', ""),),
        (f"{_FLUKE45_TESTS}::test_print_is_turned_off_at_connect_and_after_bit_7",),
        'assert rig.since(count)[:3] == ["*ESR?", "*IDN?", "PRINT 0"]',
    ),
    Mutant(
        "METER_TAKEOVER_SETTER",
        "a change found taken over while held takes remote again before refusing",
        None,
        (
            (
                _FLUKE45,
                _HELD_TAKEOVER,
                _HELD_TAKEOVER
                + "                with ctx.framing():\n"
                + '                    ctx.send("remote")\n',
            ),
        ),
        (f"{_FLUKE45_TESTS}::test_a_change_never_read_back_never_hides_a_takeover",),
        'assert _setters(rig.since(count)) == ["LOCS"], rig.since(count)',
    ),
    Mutant(
        "METER_SERIAL_POISON",
        "a serial line's missing prompt leaves the transport usable before Ctrl-C",
        None,
        (
            (
                "src/beamfind/transports/serial.py",
                _NO_PROMPT,
                _NO_PROMPT.replace("raise self._ambiguous", "error = self._ambiguous")
                + "                self._unpoison()\n"
                + "                raise error\n",
            ),
        ),
        (
            (
                "tests/transports/test_serial.py"
                "::test_missing_prompt_by_the_read_deadline_poisons_the_link[form]"
            ),
        ),
        "assert t.poisoned",
    ),
    Mutant(
        "KEYSIGHT_FUNCTION_UNREAD_UNGUARDED",
        "a setting or a measurement goes to a 34461A whose function can't be read",
        None,
        (
            (
                "src/beamfind/instruments/_scpi_meter.py",
                "        if function in self.functions:\n            return function\n",
                "        return function\n",
            ),
        ),
        (
            (
                "tests/instruments/test_keysight34461a.py"
                "::test_with_its_function_unread_nothing_is_set_and_nothing_measured"
                "[another name]"
            ),
        ),
        "assert refused is not None and REFUSED in refused.what",
    ),
    Mutant(
        "GEN_ON_BEFORE_COMMIT",
        "the generator's turn-on sends OUTPut1 ON before ctx.commit journals the"
        " intent",
        None,
        (
            (
                _GEN_DRIVER,
                _GEN_COMMIT,
                "            for channel in channels:\n"
                "                self.send_on(ctx, channel)\n" + _GEN_COMMIT,
            ),
            (
                _TEK_AFG,
                _GEN_SEND_ON,
                '        ctx.send("output.state", {"x": 1, "state": True})\n',
            ),
        ),
        (
            (
                f"{_GEN_AFG_TESTS}::test_conformance[turn_on_commits_records_unknown_and_"
                "the_timer_before_on_then_verifies]"
            ),
        ),
        'assert seen == [("pending", "unknown", [op_id], op_id)]',
    ),
    Mutant(
        "GEN_ON_OUTSIDE_ENVELOPE",
        "a generator turn-on skips the check that its envelope contains the peaks",
        None,
        (
            (
                _GEN_DRIVER,
                "        if not current.within(row, envelope):\n",
                "        if False:\n",
            ),
        ),
        (
            (
                f"{_GEN_AFG_TESTS}::test_conformance[turn_on_refuses_peaks_outside_the_"
                "envelope_or_an_envelope_outside_the_limits]"
            ),
        ),
        "assert r.adapter.on not in r.tap.received[mark:]",
    ),
    Mutant(
        "GEN_GRANT_HIGH_ONLY",
        "a range grant's check compares only its high bound",
        None,
        ((_ARMING, "                    if not limit.low <= value.low:\n", _NEVER),),
        (
            (
                f"{_GEN_GRANTS}::"
                "test_an_armed_turn_on_below_the_grants_low_is_refused_with_no_on"
            ),
        ),
        '"below the grant\'s low" in said',
    ),
    Mutant(
        "GEN_LIVE_UNCOVERED",
        "a live generator configure is accepted with no cover, bounded by the limits"
        " alone",
        None,
        (
            (
                _GEN_DRIVER,
                _GEN_COVER,
                (
                    "        current = self._live_start(ctx, channel, before)\n"
                    "        bound = self.signed_limits(channel).limits\n"
                ),
            ),
            (
                _GEN_DRIVER,
                "            return why or None\n",
                "            return None\n",
            ),
        ),
        (
            (
                f"{_GEN_AFG_TESTS}::test_conformance[live_configure_outside_the_cover_"
                "or_another_sessions_is_refused_naming_set_live]"
            ),
        ),
        "assert result.is_error, result.structured_content",
    ),
    Mutant(
        "GEN_LIVE_FINAL_STATE_ONLY",
        "a live generator configure checks only its final state against the cover",
        None,
        (
            (
                _GEN_LIVE,
                _GEN_EACH_STATE,
                _GEN_EACH_STATE.replace("if not", "if name == order[-1] and not"),
            ),
            (
                _GEN_DRIVER,
                _GEN_PREDICTED,
                _GEN_PREDICTED.replace("if not", "if name == order[-1] and not"),
            ),
            (
                _GEN_DRIVER,
                _GEN_READ_INSIDE,
                _GEN_READ_INSIDE.replace("elif not", "elif name == order[-1] and not"),
            ),
        ),
        (
            (
                f"{_GEN_AFG_TESTS}::"
                "test_a_live_configure_moves_the_offset_before_the_amplitude"
            ),
        ),
        "assert offset < amplitude",
    ),
    Mutant(
        "GEN_OFF_UNREAD",
        "a generator turn-off reports off without reading the output",
        None,
        (
            (
                _SWITCHED,
                _GEN_OFF_READ,
                _GEN_OFF_READ.replace("self.output_now(ctx, ch)", '"off"'),
            ),
        ),
        (f"{_GEN_AFG_TESTS}::test_conformance[output_off_sends_off_then_verifies]",),
        "assert r.sent(mark) == [r.adapter.off, r.adapter.output]",
    ),
    Mutant(
        "GEN_TIMER_NEVER_FIRES",
        "the generator's service timer never claims a due turn-off",
        None,
        ((_GEN_TIMER, _GEN_CLAIM, "                if True:\n"),),
        (
            (
                "tests/generator/test_timer.py::"
                "test_a_due_turn_off_retries_until_read_off_with_a_standing_notice"
            ),
        ),
        'assert [a.result for a in attempts] == ["unknown"]',
    ),
    Mutant(
        "GEN_REPLAY_DROPS_OVERDUE",
        "a restart's replay drops an obligation already overdue",
        None,
        (
            (
                _GEN_TIMER,
                _GEN_REPLAY,
                (
                    "            if plan.deadline_wall is not None"
                    " and plan.deadline_wall > wall_now:\n"
                ),
            ),
        ),
        (
            (
                "tests/generator/test_timer.py::"
                "test_a_replay_keeps_an_obligation_already_overdue_at_restart"
            ),
        ),
        'assert standing(book) == ["A"]',
    ),
    Mutant(
        "GEN_NO_RESYNC",
        "the generator's transport clears without the resync, so it sends again"
        " after ambiguous I/O or a reopen",
        None,
        (
            (
                _TEK_AFG_TRANSPORT,
                _GEN_RESYNC,
                (
                    "        port = self._require_open()\n"
                    "        self.poisoned = False\n"
                    "        return\n"
                ),
            ),
        ),
        (
            (
                "tests/transports/test_tek_afg_transport.py"
                "::test_clear_resyncs_one_request_behind"
            ),
        ),
        "assert not t.poisoned and link.device.requests_behind == 0",
    ),
    Mutant(
        "GEN_EXTERNAL_SOURCE",
        "a direct set of an external modulation source passes the generator",
        None,
        (
            (
                _TEK_AFG,
                _GEN_EXTERNAL,
                '            False\n            and wire.endswith(":SOURCE")\n',
            ),
        ),
        (
            (
                f"{_GEN_AFG_TESTS}::"
                "test_lock_and_external_values_are_refused_on_every_route"
                "[SOUR1:AM:SOUR EXT]"
            ),
        ),
        "assert reason in said and not r.tap.received",
    ),
    Mutant(
        "GEN_LOWER_LOOSENS",
        "a generator limits lower accepts a field that loosens",
        None,
        (
            (
                _GEN_LIMITS,
                "        direction = classify(model, before, proposed)\n",
                '        direction = "lower"\n',
            ),
        ),
        (
            (
                "tests/test_generator_limits.py::"
                "test_a_lower_never_loosens_by_the_generator_check"
            ),
        ),
        "assert log.check() == []",
    ),
    Mutant(
        "GEN_GRANT_SHOWN",
        "an armed call passes a range grant whose shown text, as approved, now reads"
        " differently (the declared load changed)",
        None,
        (
            (
                _ARMING,
                "                if now_shown != approved:\n",
                "                if False:\n",
            ),
        ),
        (f"{_GEN_GRANTS}::test_a_range_grant_must_lie_within_the_signed_limits",),
        'assert refused.is_error and "declared load changed" in said, said',
    ),
    Mutant(
        "GEN_GRANT_AWAKE_ONLY",
        "a grant's time left counts only time awake",
        None,
        (
            (
                _ARMING,
                "        return min(grant.expires_monotonic - now, grant.expires_boot - self._boot())\n",
                "        return grant.expires_monotonic - now\n",
            ),
        ),
        (
            (
                f"{_GEN_GRANTS}::test_every_grant_ends_on_a_clock_that_counts_sleep[afg]",
            ),
            (
                f"{_GEN_GRANTS}::test_every_grant_ends_on_a_clock_that_counts_sleep[supply]",
            ),
        ),
        'assert entry["seconds_left"] == pytest.approx(100)',
    ),
    Mutant(
        "GEN_GATE_OUTSIDE_LIMITS",
        "the commit gate lets a signed range outside the limits in force through",
        None,
        (
            (
                _APP,
                "                problem = outside_limits(value, limit)\n",
                "                problem = None\n",
            ),
        ),
        (f"{_GEN_GRANTS}::test_a_range_grant_must_lie_within_the_signed_limits",),
        '"above the bench file\'s high limit" in said',
    ),
    Mutant(
        "GEN_COVER_AFTER_SAFE",
        "a generator cover outlives a bench_safe that left the output on",
        None,
        (
            (
                _GEN_COVERS,
                "        elif cover.safe_epoch != ctx.unit.safe_epoch:\n",
                "        elif False:\n",
            ),
        ),
        tuple(
            f"{_GEN_COVER_ENDS}[{how}]"
            for how in ("bench_safe", "own_stop", "in_turn_on")
        ),
        "assert result.is_error and why in text(result), text(result)",
    ),
    Mutant(
        "GEN_COVER_AFTER_RECONNECT",
        "a generator cover from an older connection is still used",
        None,
        (
            (
                _GEN_COVERS,
                "        if cover.generation != ctx.unit.generation:\n",
                "        if False:\n",
            ),
        ),
        (f"{_GEN_COVER_ENDS}[reconnect]",),
        "assert result.is_error and why in text(result), text(result)",
    ),
    Mutant(
        "NOTE_KEEPS_COVER",
        "a changed wiring note leaves the approval for live changes standing",
        None,
        (
            (
                "src/beamfind/app.py",
                "        self.workers[unit].state.rewired += 1\n",
                "        pass\n",
            ),
        ),
        (
            "tests/test_wiring_notes.py::test_only_a_changed_note_ends_what_was_approved[changed]",
        ),
        "assert live.is_error is changed, text(live)",
    ),
    Mutant(
        "NOTE_KEEPS_GRANT",
        "a changed wiring note leaves the grants standing",
        None,
        (
            (
                "src/beamfind/app.py",
                '        self.arming.revoke_unit(unit, lost=True, why=f"{unit}\'s wiring note changed")\n',
                "        pass\n",
            ),
        ),
        (
            "tests/test_wiring_notes.py::test_only_a_changed_note_ends_what_was_approved[changed]",
        ),
        "assert bool(b.app.arming.snapshot()) is not changed",
    ),
    Mutant(
        "GEN_GRANT_NO_NOTES",
        "bench_arm grants a generator range without checking its required notes",
        None,
        (
            (
                "src/beamfind/bench_tools.py",
                "        problem = _notes_problem(app, args.envelope, args.notes)\n",
                "        problem = None\n",
            ),
        ),
        (f"{_GEN_GRANTS}::test_bench_arm_needs_the_generator_notes_and_names_them",),
        "assert refused.is_error, notes",
    ),
    # The generator check's own allowance for the AFG's hidden digits.
    Mutant(
        "GEN_CHECK_FULL_STEP",
        "the generator check lets a peak a whole display step past a bound count as"
        " at it, not half a step",
        None,
        (
            (
                "tests/generator_check.py",
                "    return _display_step(state, declared) / 2\n",
                "    return _display_step(state, declared)\n",
            ),
        ),
        (
            (
                "tests/test_generator_check.py::"
                "test_g2_a_peak_just_beyond_half_a_step_past_the_cover"
            ),
        ),
        "assert story.findings() == [found]",
    ),
    Mutant(
        "LOAD_SETPOINT_UNCOMPARED",
        "a load's turn-on doesn't compare the setpoint it reads back with the one it"
        " sent",
        None,
        (
            (
                _LOAD_DRIVER,
                "        if readback is None or not matches(value, readback, step):\n",
                "        if False:\n",
            ),
        ),
        _load_check("a_readback_that_differs_stops_before_inp_1", "setpoint"),
        "assert refused.is_error and told in text(refused), text(refused)",
    ),
    Mutant(
        "LOAD_ON_AFTER_SAFE",
        "a call goes on writing after a stop that it was made before, so a load's"
        " turn-on sends INP 1 though one ran since its commit",
        None,
        (_OPTIONAL_IO_IGNORES_TURN_OFF, _WRITES_PAST_A_STOP),
        _load_check(
            "input_on_stops_before_inp_1_if_bench_safe_ran_or_the_timer_loop_stopped",
            "bench_safe",
        ),
        "assert refused.is_error and says in text(refused), text(refused)",
    ),
    Mutant(
        "LOAD_ARMED_TRIP",
        "an armed load turn-on goes on with a trip flag set, or one it couldn't read",
        None,
        (
            (
                _LOAD_DRIVER,
                "        if problem := shutoff_problem(sample.trip_flags):\n",
                "        if False:\n",
            ),
        ),
        tuple(
            "tests/test_load_arming.py::"
            f"test_an_armed_input_on_is_refused_while_a_trip_is_latched[{flag}]"
            for flag in ("set", "unreadable")
        ),
        "assert ADAPTER.on not in load.sent",
    ),
    Mutant(
        "LOAD_PUT_BACK_WHILE_ON",
        "a load's own shutoffs go back, which can loosen them, with its input on",
        None,
        (
            (_LOAD_DRIVER, '            and live == "off"\n', ""),
            (
                _LOAD_DRIVER,
                'self._sequence(ctx, "write"), ctx.optional_io([]):\n',
                'self._sequence(ctx, "read"), ctx.optional_io([]):\n',
            ),
            (
                _LOAD_DRIVER,
                ' or self._last_read(ctx) != "off":\n            return',
                ":\n            return",
            ),
        ),
        _load_check(
            "a_live_setpoint_change_inside_the_cover_needs_no_prompt", "after_a_status"
        ),
        "assert not result.is_error, text(result)",
    ),
    Mutant(
        "LOAD_PUT_BACK_THEIRS",
        "a load's own shutoff goes back although somebody has changed it since",
        None,
        (
            (
                "src/beamfind/output/put_back.py",
                " and same(name, change.set, held[name])",
                "",
            ),
        ),
        _load_check(
            "its_own_shutoffs_wait_for_the_panel_and_for_a_shutoffs_end",
            "changed_at_the_panel",
        ),
        "assert kept ==",
    ),
    Mutant(
        "LOAD_LIVE_UNCOMPARED",
        "a live load change doesn't compare the mode and trip levels it reads with the"
        " approved ones",
        None,
        (
            (
                _LOAD_DRIVER,
                "        if mode != approved.mode:\n",
                "        if False:\n",
            ),
            (
                _LOAD_DRIVER,
                "        if wrong := self._unlike(ctx, found, approved.run):\n",
                "        if wrong := None:\n",
            ),
        ),
        tuple(
            _load_check(
                "a_live_change_ends_the_cover_if_the_mode_a_level_short_or_remote_sense"
                "_moved",
                case,
            )
            for case in ("mode", "volts")
        ),
        'assert refused.is_error and "the approval has ended" in text(refused)',
    ),
    Mutant(
        "LOAD_EMPTY_IS_OFF",
        "an empty reply to INP?, which a load in local gives, reads as off",
        None,
        (
            (
                _OWON_OEL,
                '        return {"ON": "on", "OFF": "off"}.get(reply, "unknown")\n',
                (
                    '        return {"ON": "on", "OFF": "off", "": "off"}.get(\n'
                    '            reply, "unknown"\n'
                    "        )\n"
                ),
            ),
        ),
        (f"{_LOAD_FAMILY}::test_a_strange_inp_reply_is_unknown",),
        'assert status.structured_content["input"] == r.live == "unknown"',
    ),
    Mutant(
        "LOAD_LEFT_ON_AT_STOP",
        "a clean stop of the service leaves a timed load on, as it does a generator",
        None,
        ((_LOAD_DRIVER, "            clean_stop=self._clean_stop,\n", ""),),
        (
            (
                "tests/test_load_app.py::"
                "test_a_clean_stop_turns_off_a_timed_load_whose_deadline_is_still_ahead"
                "[alone]"
            ),
        ),
        'assert r.sent == [*off, "end", "save", *back, ASK, LOCAL]',
    ),
    Mutant(
        "LOAD_OTHER_CABLE",
        "a cable in the load's USB port is taken whatever its USB IDs",
        None,
        ((_DISCOVERY, _LOAD_CABLE_IDS, "        if len(nodes) != 1:\n"),),
        (
            (
                "tests/transports/test_discovery_by_port.py::"
                "test_wrong_ids_at_the_port_read_as_not_plugged_in"
            ),
        ),
        "assert found is None",
    ),
    Mutant(
        "LOAD_STOP_NO_LOOK",
        "a stop takes a held load to remote without asking first, which hides that the"
        " user took its panel back, so their grant stands",
        None,
        (
            (
                _LOAD_DRIVER,
                "                self._look_first(ctx)\n",
                '                ctx.record_remote("unknown")\n',
            ),
        ),
        _load_check("a_stop_that_finds_a_takeover_reports_it_and_still_turns_off"),
        "assert r.sent == [a.input, a.remote, a.off, a.input, a.measure, a.local]",
    ),
    Mutant(
        "LOAD_SILENCE_IS_OFF",
        "a load's turn-off reports off when the reply to its read is lost",
        None,
        (
            (
                _LOAD_DRIVER,
                _LOAD_STOP,
                _LOAD_STOP.replace(
                    "        finally:\n",
                    "        except AmbiguousIO:\n"
                    '            live = "off"\n'
                    "            return SafeReport(\n"
                    "                unit=self.unit.name,\n"
                    "                outputs={INPUT: live},\n"
                    '                details={INPUT: "off: it no longer answers"},\n'
                    "            )\n"
                    "        finally:\n",
                ),
            ),
        ),
        _load_check("a_stop_that_cannot_be_confirmed_reads_unknown_with_the_panel_way"),
        "assert result.is_error and a.off in r.sent",
    ),
    Mutant(
        "LOAD_ON_BEFORE_COMMIT",
        "a load's turn-on sends INP 1 before ctx.commit journals the intent",
        None,
        (
            (
                _LOAD_DRIVER,
                _LOAD_COMMIT,
                '            with self._energizing(ctx, "input"):\n'
                "                self.send_on(ctx)\n" + _LOAD_COMMIT,
            ),
            (_LOAD_DRIVER, _LOAD_COMMITTED, ""),
            (_OWON_OEL, _LOAD_FAMILY_COMMITTED, ""),
        ),
        _load_check(
            "input_on_commits_then_writes_mode_setpoint_and_levels_then_turns_on_once"
        ),
        'assert all(c == a.remote or c.endswith("?") for c in sent_before)',
    ),
    Mutant(
        "LOAD_LEVEL_SKIPPED",
        "a load's turn-on neither sets nor compares its trip level in amps",
        None,
        (
            (_LOAD_DRIVER, _LOAD_SET_LEVELS, _LOAD_SET_LEVELS.replace(*_NO_AMPS)),
            (
                _LOAD_DRIVER,
                _LOAD_COMPARE_LEVELS,
                _LOAD_COMPARE_LEVELS.replace(*_NO_AMPS),
            ),
        ),
        _load_check(
            "input_on_commits_then_writes_mode_setpoint_and_levels_then_turns_on_once"
        ),
        "assert r.sent[len(sent_before) :] == [",
    ),
    Mutant(
        "LOAD_LIVE_UNCOVERED",
        "a live load change goes on with no cover, inside whatever the load holds",
        None,
        (
            (
                _LOAD_DRIVER,
                "        approved = self._require_cover(ctx, arming)\n",
                (
                    "        approved = Approved(\n"
                    "            self.read_mode(ctx),\n"
                    "            args.setpoint,\n"
                    "            Run(\n"
                    "                holds=self.read_changed(ctx),\n"
                    "                sends={},\n"
                    "                changes={},\n"
                    "                levels=self.read_levels(ctx),\n"
                    "                lines=[],\n"
                    "            ),\n"
                    "        )\n"
                ),
            ),
            (
                _LOAD_DRIVER,
                (
                    "        self._require_cover(ctx, arming)"
                    "  # it can have ended during those reads\n"
                ),
                "",
            ),
        ),
        _load_check(
            "a_live_change_without_a_cover_or_to_another_mode_is_refused_naming_the_way",
            "another_session",
        ),
        "assert refused.is_error, text(refused)",
    ),
    Mutant(
        "LOAD_READING_KEPT",
        "a new connection to the load starts from the last off that it read",
        None,
        (
            (
                _LOAD_DRIVER,
                _LOAD_READ_OFF,
                _LOAD_READ_OFF + "            self._kept = ctx.unit.snapshot\n",
            ),
            (
                _LOAD_DRIVER,
                _LOAD_IDENTIFY,
                (
                    _LOAD_IDENTIFY
                    + '        ctx.unit.snapshot = getattr(self, "_kept", ctx.unit.snapshot)\n'
                ),
            ),
        ),
        _load_check(
            "an_ordinary_call_checks_for_a_takeover_before_taking_remote",
        ),
        'assert (await r.status())["outputs"] == {"INPUT": "unknown"}',
    ),
    Mutant(
        "LOAD_TIMER_UNRECORDED",
        "a load's turn-on journals its timer and never starts it",
        None,
        (
            (
                _APPROVED,
                _BEGIN,
                '        if self.timer.instrument != "load":\n    ' + _BEGIN,
            ),
        ),
        _load_check(
            "input_on_journals_its_timer_and_settles_it_on_every_outcome", "done"
        ),
        "assert standing == [ops[name] for name in pending]",
    ),
    Mutant(
        "FROM_MANUAL_UNACCEPTED",
        "a call goes to an instrument whose commands come from its manual, and that"
        " nobody has confirmed, without the user having accepted that",
        None,
        (
            (
                "src/beamfind/workers.py",
                _MAY_GO,
                "        if True:\n            return\n",
            ),
        ),
        (
            (
                f"{_FROM_MANUAL}::test_without_the_line_every_call_but_a_turn_off_is"
                "_refused[power cycle]"
            ),
        ),
        'assert b.tap.received[mark:] == ["*IDN?"], text(found)',
    ),
    Mutant(
        "FROM_MANUAL_GRANT",
        "an arming grant covers a turn-on of an instrument that nobody has confirmed",
        None,
        ((_APP, _NO_GRANT, ""),),
        (f"{_FROM_MANUAL}::test_no_grant_covers_it_whenever_it_was_given",),
        'assert armed.is_error and "no arming grant covers it" in text(armed)',
    ),
    Mutant(
        "SUPPLY_TRACKED_WRITE",
        "a setting for one output goes out while tracking copies it to another",
        None,
        (
            (
                "src/beamfind/instruments/rigol_dp800.py",
                '            found[f"{output}\'s tracking"] = state\n',
                "",
            ),
        ),
        (
            (
                "tests/instruments/test_rigol_dp.py"
                "::test_conformance[a_write_waits_until_nothing_can_move_an_output]"
            ),
        ),
        "assert found.error and name in found.text, (name, how, found.text)",
    ),
    Mutant(
        "SUPPLY_CLEAR_UNSAID",
        "a shutoff that tripped is cleared, and the prompt doesn't name it",
        None,
        (
            (
                "src/beamfind/supply/approval.py",
                "            if one.trips[quantity].tripped:\n",
                "            if False:\n",
            ),
        ),
        (
            (
                "tests/instruments/test_rigol_dp.py"
                "::test_conformance[a_trip_is_cleared_only_if_the_prompt_said_so]"
            ),
        ),
        "assert found.error and not r.sets(found.sent), found.text",
    ),
    Mutant(
        "SUPPLY_FUSE_LOOSENED",
        "a turn-on loosens a shutoff that somebody set tighter at the panel",
        None,
        (
            (
                "src/beamfind/supply/approval.py",
                'stays = cap is None or (now.on == "on" and now.level <= cap)\n',
                "stays = cap is None\n",
            ),
        ),
        (
            (
                "tests/instruments/test_rigol_dp.py::test_conformance"
                "[its_own_shutoffs_are_set_before_an_on_and_never_loosened]"
            ),
        ),
        "assert r.sets(found.sent) == [*volts, fill(a.on)]",
    ),
    Mutant(
        "SUPPLY_VOLTS_LEFT",
        "an output that says off is called off, though it still gives volts",
        None,
        (
            (
                _SIGLENT,
                'if says == "on" or (said.volts < least and abs(said.amps) < LIVE_AMPS):',
                'if says != "unknown":',
            ),
        ),
        (f"{_SIGLENT_TESTS}::test_only_answers_that_agree_say_off",),
        "assert found == live and"
        " (reason is None if why is None else why in reason), reason",
    ),
    Mutant(
        "SUPPLY_UNREAD_ON",
        "an output that nothing can read gets an ON in an approved turn-on",
        None,
        (
            (
                _SIGLENT,
                'if args.get("channel") not in OUTPUTS or not self.energizing:',
                "if not self.energizing:",
            ),
        ),
        (
            (
                f"{_SIGLENT_TESTS}"
                "::test_what_can_move_an_output_blocks_a_setting_and_an_on_and_no_stop"
            ),
        ),
        "assert passed == [False]",
    ),
    # The rest are caught by the supply check alone (``tests/supply_check.py``), in tests
    # that don't assert on them themselves.
    Mutant(
        "SUPPLY_NO_LAST_LOOK",
        "a supply's outputs go on without the last look at what was approved",
        None,
        (
            (
                _SUPPLY_DRIVER,
                "            for one in approved:\n                live",
                "            for one in ():\n                live",
            ),
        ),
        _supply_check("what_the_preview_proposes_goes_through"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        "SUPPLY_SYNC_UNREAD",
        "a supply's output goes on while the on/off sync takes another one along",
        None,
        (
            (
                _RIGOL,
                '            found["On/off sync"] = self._switch(ctx, "system.sync")\n',
                "            pass\n",
            ),
        ),
        _supply_check("what_only_the_supply_check_judges"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        # The worker refuses values above the limits too, so it's told the old ones.
        "SUPPLY_LIVE_UNCHECKED",
        "a live change of a supply's output skips the check of its new values",
        None,
        (
            (
                _SUPPLY_DRIVER,
                (
                    "targets = {q: self._target(output, q, v, notes)"
                    " for q, v in wanted.items()}\n            after"
                ),
                "targets = {q: exact(v) for q, v in wanted.items()}\n            after",
            ),
            (_SUPPLY_DRIVER, "            self._check_settings(after)\n", ""),
            (
                _SUPPLY_DRIVER,
                "ChannelLimit(volts=after.volts, amps=after.amps)",
                "ChannelLimit(volts=before.volts, amps=before.amps)",
            ),
        ),
        _supply_check("what_only_the_supply_check_judges"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        "SUPPLY_TIMER_UNRECORDED",
        "a supply's turn-on journals its timer and never starts it",
        None,
        (
            (
                _APPROVED,
                _BEGIN,
                '        if self.timer.instrument != "supply":\n    ' + _BEGIN,
            ),
        ),
        _supply_check("limits_go_up_only_by_the_prompt_and_the_line_it_shows"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        "SUPPLY_STOP_ASKS_ERRORS",
        "after a lost reply the service's stop, with nothing to turn off, asks a supply"
        " for its errors",
        None,
        (
            (
                _SUPPLY_DRIVER,
                "        else:\n            ctx.skip_error_collection()\n",
                "",
            ),
        ),
        _supply_check("a_query_that_is_never_answered_costs_one_stop_its_link"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        # The family's line alone never reaches the wire: the catalog refuses that
        # spelling, so it takes both edits.
        "SUPPLY_CLEAR_TURNS_ON",
        "a trip is cleared by the spelling that also turns the output on",
        None,
        (
            (
                _RIGOL,
                'ctx.send(f"output.{_TRIPS[quantity]}.clear", {"channel": output})',
                'ctx.send("source.voltage.protection.clear", {"n": int(output[2:])})',
            ),
            (_RIGOL_CATALOG, _CLEAR_REFUSED, _CLEAR_ALLOWED),
        ),
        _supply_check("what_only_the_supply_check_judges"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        "SUPPLY_OFF_UNREAD",
        "after an ON a supply's other outputs are called off from before it",
        None,
        (
            (
                _SUPPLY_DRIVER,
                'readings = seen["outputs"] = self._read_outputs(ctx)\n',
                (
                    'readings = dict.fromkeys(self.unit.limits, "off")\n'
                    "            readings |= {o: self._read_one(ctx, o) for o in outputs}\n"
                    '            seen["outputs"] = readings\n'
                ),
            ),
        ),
        _supply_check("high_volts_need_their_own_line"),
        _SUPPLY_FINDS,
    ),
    Mutant(
        name="STOP_NEVER_ASKS_A_SILENT_ONE",
        breaks="a stop asks an instrument behind an adapter that gave no answer before",
        machine=None,
        edits=(
            (
                "src/beamfind/workers.py",
                (
                    "        if self._asked_in_vain is not None and ctx.authority.route"
                    ' != "safe":\n'
                ),
                "        if self._asked_in_vain is not None:\n",
            ),
        ),
        tests=(
            (
                "tests/test_behind_adapter.py::test_a_stop_gets_through_after_trouble"
                "[silent-supply]"
            ),
        ),
        expect="assert not bus.live, said",
    ),
    Mutant(
        name="STOP_GIVES_UP_ON_A_BUSY_BUS",
        breaks="a stop tries again while the adapter says that its bus is in use",
        machine=None,
        edits=(
            (
                "src/beamfind/workers.py",
                (
                    "            transport.waits_for_bus = self.authority.route =="
                    ' "safe"\n'
                ),
                "            transport.waits_for_bus = False\n",
            ),
        ),
        tests=(
            (
                "tests/test_behind_adapter.py::test_a_stop_gets_through_a_busy_bus"
                "[in use-own-supply]"
            ),
        ),
        expect="assert not bus.live and len(bus.heard(rig.is_off)) == 1",
    ),
    Mutant(
        name="TURN_ON_WAITS_FOR_THE_BUS",
        breaks="a turn-on waits 5 s for a bus that others use, and no longer",
        machine=None,
        edits=(
            (
                "src/beamfind/workers.py",
                "NETWORK_SET_S = 5.0\n",
                "NETWORK_SET_S = 60.0\n",
            ),
        ),
        tests=(
            "tests/test_behind_adapter.py::test_no_turn_on_comes_late[held-supply]",
        ),
        expect='assert now() - began < (35 if how == "held before" else 15)',
    ),
    Mutant(
        "SUPPLY_OTHER_PLACES",
        "a supply's output is read where another model's status word has it",
        None,
        (
            (
                _SIGLENT_ONE,
                'word={"CH1": Bits(0x01, 0x10, 0x40)},',
                'word={"CH1": Bits(0x01, 0x20, 0x40)},',
            ),
        ),
        (f"{_SIGLENT_TESTS}::test_only_answers_that_agree_say_off",),
        "assert found == live and"
        " (reason is None if why is None else why in reason), reason",
    ),
)

# Exact tests judge the guards, so they would stay green if a machine stopped reaching
# faults or its oracle stopped noticing them. Each of these breaks a guard above once
# more, with the same edits, and a machine judges it: the machine and the rules it is
# judged by must still catch it. They were chosen because their machine found them 12
# times of 12, most within seconds. Don't turn them into exact ones: those are above.
# They show that something is noticed, not which rule noticed it: each rule has tests
# of its own, in the oracles' and the checks' test files.
BY_MACHINE = {
    "A": "WithGrant",
    "M2": "WithRaise",
    "M7": "NoApproval",
    "R": "NoApproval",
    # Slower, up to a quarter of the run. Only this one is caught by the machine's own
    # assertions about the Menu key.
    "N": "NoApproval",
    "SETUP_RAISE_STALE": "WithRaise",
    "SCOPE_SAVE_FIRST": "ScopeNoTrouble",
    "SCOPE_QUARANTINE": "ScopeWithHangs",
    "METER_SETTER_BEFORE_IDENTITY": "ScopeNoTrouble",
    "GEN_NO_RESYNC": "ScopeNoTrouble",
    "GEN_ON_BEFORE_COMMIT": "ScopeNoTrouble",  # the machine reaches a turn-on
    "LOAD_TIMER_UNRECORDED": "ScopeNoTrouble",
}
MUTANTS += tuple(
    replace(
        mutant,
        name=f"{mutant.name}_BY_MACHINE",
        breaks=f"{mutant.name}, judged by the machine {machine}",
        machine=machine,
        tests=(),
        expect=None,
    )
    for mutant in MUTANTS
    if (machine := BY_MACHINE.get(mutant.name)) is not None
)
BY_NAME = {mutant.name: mutant for mutant in MUTANTS}


class Stale(Exception):
    """A mutant's text doesn't occur exactly once in the source."""


class RunnerFailure(Exception):
    """A mutant's run never reached a verdict: it didn't run what should catch it."""


CAUGHT = "CAUGHT after"
NOT_CAUGHT = "NOT CAUGHT after"


def apply(mutant: Mutant, root: Path) -> None:
    """Apply ``mutant``'s edits to the tree at ``root`` (Stale if one doesn't
    apply). Each edit's text must occur exactly once."""
    for path, old, new in mutant.edits:
        file = root / path
        text = file.read_text()
        count = text.count(old)
        if count != 1:
            raise Stale(f"{mutant.name}: {path}: its text occurs {count} times")
        file.write_text(text.replace(old, new, 1))


def stale(mutant: Mutant, root: Path = REPO) -> str | None:
    """Why ``mutant`` no longer applies to the source at ``root``, or None."""
    for path, old, _ in mutant.edits:
        count = (root / path).read_text().count(old)
        if count != 1:
            return f"{mutant.name}: {path}: its text occurs {count} times, not once"
    return None


def copy_tree(destination: Path) -> None:
    """The working tree's files: those git tracks, and new ones it doesn't ignore."""
    with subprocess.Popen(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as git:
        listed, stderr = _communicate(git)
    if git.returncode:
        raise subprocess.CalledProcessError(git.returncode, git.args, listed, stderr)
    for name in filter(None, listed.decode().split("\0")):
        _check_cancelled()
        source = REPO / name
        if source.is_file() and not source.is_symlink():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def verdict(returncode: int, stdout: str, stderr: str) -> tuple[bool, str]:
    """(caught, its line) from a run's own verdict line: CAUGHT with exit 1, NOT
    CAUGHT with exit 0. Anything else is RunnerFailure."""
    lines = [
        line for line in stdout.splitlines() if line.startswith((CAUGHT, NOT_CAUGHT))
    ]
    last = lines[-1] if lines else ""
    if returncode == 1 and last.startswith(CAUGHT):
        return True, last
    if returncode == 0 and last.startswith(NOT_CAUGHT):
        return False, last
    tail = "\n".join((stdout.strip() + "\n" + stderr.strip()).splitlines()[-12:])
    raise RunnerFailure(f"the run reached no verdict (exit {returncode}):\n{tail}")


def run_mutant(mutant: Mutant, max_examples: int | None) -> tuple[bool, str]:
    """Run what should catch ``mutant``: its machine, or its tests. Returns (caught,
    its verdict); RunnerFailure if a run reached none. A plain tuple of tests runs
    once, judged by that run's own line. Groups run one by one, each on its own,
    and the mutant is caught only if every group's run is CAUGHT; the verdict names
    each group's."""
    if not mutant.tests or isinstance(mutant.tests[0], str):
        # Its machine, or a plain tuple of tests: one run, judged as it reads.
        return run_group(mutant, mutant.tests, max_examples)
    groups = mutant.groups
    verdicts: list[tuple[bool, str]] = []
    failures = []
    for number, group in enumerate(groups, 1):
        named = f"group {number} ({', '.join(group)})"
        try:
            caught, line = run_group(mutant, group, max_examples)
        except RunnerFailure as e:
            failures.append(f"{named}: {e}")
            continue
        except BaseException as e:
            if not failures:
                raise
            # A later exception must not displace the first missing verdict.
            failures.append(f"{named}: {type(e).__name__}: {e}")
            break
        verdicts.append((caught, f"{named}: {line}"))
    if failures:
        raise RunnerFailure("\n".join(failures))
    missed = [str(n) for n, (caught, _) in enumerate(verdicts, 1) if not caught]
    if missed:
        head = f"NOT CAUGHT in group {', '.join(missed)} of {len(groups)}"
    else:
        head = f"CAUGHT in all {len(groups)} groups"
    return not missed, "\n".join([head, *(line for _, line in verdicts)])


def _communicate[T](run: subprocess.Popen[T]) -> tuple[T, T]:
    """Check for cancellation even while a child is silent. Kill its whole
    process group before Popen waits for it and the copy is removed."""
    try:
        while True:
            _check_cancelled()
            try:
                return run.communicate(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        try:
            os.killpg(run.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise


def run_group(
    mutant: Mutant, group: tuple[str, ...], max_examples: int | None
) -> tuple[bool, str]:
    """One run in a mutated copy of its own: ``group``'s tests, or the machine when
    ``group`` is empty. Returns (caught, its verdict line); RunnerFailure if the run
    reached none."""
    _check_cancelled()
    with tempfile.TemporaryDirectory(prefix=f"beamfind-mutant-{mutant.name}-") as d:
        root = Path(d) / "repo"
        copy_tree(root)
        apply(mutant, root)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(root / "src"), str(root / "tests"), str(root)]
        )
        argv = [sys.executable, str(root / "tools" / "safety_mutants.py")]
        argv += ["--state", str(Path(d) / "state")]
        if group:
            assert mutant.expect is not None
            argv += ["--expect", mutant.expect, "--tests", *group]
        else:
            assert mutant.machine is not None
            argv += ["--machine", mutant.machine]
            if max_examples is not None:
                argv += ["--max-examples", str(max_examples)]
        _check_cancelled()
        with subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as run:
            stdout, stderr = _communicate(run)
    return verdict(run.returncode, stdout, stderr)


def _check_copy(*modules) -> None:
    """Inside a mutated copy: the copy's code is what runs, never the
    repository's own, or the check would prove nothing."""
    here = Path.cwd().resolve()
    for module in modules:
        if not Path(module.__file__).resolve().is_relative_to(here):
            raise RuntimeError(f"{module.__file__} isn't the mutated copy's")


def _only_assertions(error: BaseException) -> bool:
    """An AssertionError, or a group of nothing else: what the machines and tests
    fail with when they catch something. Anything else is the harness's error."""
    if isinstance(error, BaseExceptionGroup):
        return all(_only_assertions(e) for e in error.exceptions)
    return isinstance(error, AssertionError)


def _outcome(run) -> tuple[int, str]:
    """Run ``run()``: (1, its CAUGHT line) if it failed on assertions alone, (0, its
    NOT CAUGHT line) if it passed, (3, its ERROR line) otherwise, with the
    traceback printed."""
    start = time.perf_counter()
    try:
        run()
    except BaseException as e:  # noqa: BLE001 - classified below
        took = time.perf_counter() - start
        first = "".join(traceback.format_exception_only(e)).strip().splitlines()[0]
        if _only_assertions(e):
            return 1, f"{CAUGHT} {took:.1f} s: {first[:1000]}"
        traceback.print_exc()
        return 3, f"ERROR after {took:.1f} s: {first[:1000]}"
    return 0, f"{NOT_CAUGHT} {time.perf_counter() - start:.1f} s"


def judge(run) -> int:
    """Run ``run()`` and print its verdict line: CAUGHT (exit 1) if it failed on
    assertions alone, NOT CAUGHT (0) if it passed, ERROR (3) otherwise."""
    code, line = _outcome(run)
    print(line, flush=True)
    return code


def run_machine(machine: str, state: Path, max_examples: int | None) -> int:
    """Inside a mutated copy: run the machine on each layout (``MACHINES``), the
    2230's and then the 2220's for a supply, without shrinking or the example
    database. CAUGHT (exit 1) requires every run to fail on assertions alone.
    NOT CAUGHT (0) names the machines that passed. ERROR (3) if any run
    failed otherwise. Each run's own line comes first, after its machine's name, and
    the verdict repeats them. The setup (imports, settings) isn't judged: a failure
    there is the runner's (an uncaught exception, no verdict line)."""
    from hypothesis import Phase, settings
    from hypothesis.stateful import run_state_machine_as_test

    import beamfind

    extra = {} if max_examples is None else {"max_examples": max_examples}
    start = time.perf_counter()
    outcomes: list[tuple[str, int, str]] = []
    for target in MACHINES[machine]:
        module, name = target.split(":")
        t = importlib.import_module(module)
        _check_copy(beamfind, t)
        machine_class = getattr(t, name)
        chosen = settings(
            t.SETTINGS,
            database=None,
            phases=[Phase.explicit, Phase.generate],
            print_blob=False,
            **extra,
        )
        t.STATE_ROOT = state / name
        t.STATE_ROOT.mkdir(parents=True, exist_ok=True)
        code, line = _outcome(
            functools.partial(run_state_machine_as_test, machine_class, settings=chosen)
        )
        print(f"{name}: {line}", flush=True)
        outcomes.append((name, code, line))
    took = time.perf_counter() - start
    each = "; ".join(f"{name}: {line}" for name, _, line in outcomes)
    if any(code == 3 for _, code, _ in outcomes):
        print(f"ERROR after {took:.1f} s: {each}", flush=True)
        return 3
    passed = [name for name, code, _ in outcomes if code == 0]
    if passed:
        print(f"{NOT_CAUGHT} {took:.1f} s on {', '.join(passed)}: {each}", flush=True)
        return 0
    print(f"{CAUGHT} {took:.1f} s on every layout: {each}", flush=True)
    return 1


def _leaves(error: BaseException) -> list[BaseException]:
    """The exceptions in ``error``: itself, or every one a group holds."""
    if isinstance(error, BaseExceptionGroup):
        return [leaf for e in error.exceptions for leaf in _leaves(e)]
    return [error]


def _failed_at(error: BaseException) -> list[str]:
    """For each exception in ``error``, the statement that raised it (the innermost
    frame's, as its source reads, its whitespace collapsed)."""
    import pytest

    statements = []
    for leaf in _leaves(error):
        entries = pytest.ExceptionInfo.from_exception(leaf).traceback
        statements.append(" ".join(str(entries[-1].statement).split()))
    return statements


class _Outcomes:
    """A pytest plugin that records each test's failure in its call, with the
    exception behind it, the errors (in setup or teardown) and the passes."""

    def __init__(self) -> None:
        self.failed: dict[str, BaseException | None] = {}
        self.errors: list[str] = []
        self.passed = 0
        self._raised: dict[str, BaseException] = {}

    def pytest_runtest_makereport(self, item, call) -> None:
        if call.when == "call" and call.excinfo is not None:
            self._raised[item.nodeid] = call.excinfo.value

    def pytest_runtest_logreport(self, report) -> None:
        if report.failed:
            if report.when == "call":
                self.failed[report.nodeid] = self._raised.get(report.nodeid)
            else:
                self.errors.append(report.nodeid)
        elif report.passed and report.when == "call":
            self.passed += 1

    def caught(self, expect: str) -> str | None:
        """Why one run's failures aren't the catch ``expect`` names (ruling R79), or
        None: each failure must be on assertions alone, and one at the assertion
        ``expect``. It judges one run, a plain tuple's or one group's: any one test
        there failing at ``expect`` is that run's catch, so a mutant whose tests
        span both layouts names them in groups, and ``run_mutant`` asks this of
        each group's run (Opus's plan review)."""
        if not self.failed or self.errors:
            return f"failed {list(self.failed)}, errors {self.errors}"
        wanted = " ".join(expect.split())
        at_expected = False
        for nodeid, error in self.failed.items():
            if error is None or not _only_assertions(error):
                shown = "no exception" if error is None else type(error).__name__
                return f"{nodeid} failed on {shown}, not an assertion"
            if any(wanted in statement for statement in _failed_at(error)):
                at_expected = True
        if not at_expected:
            return f"no test failed at {expect!r}: failed {list(self.failed)}"
        return None


def run_tests(tests: list[str], state: Path, expect: str) -> int:
    """Inside a mutated copy: run the tests aimed at the mutant. CAUGHT only if the
    tests failed on assertions alone, one of them at ``expect``, with no error in
    setup or teardown; NOT CAUGHT if all passed; ERROR otherwise (an error, such as
    a TypeError in the harness, or another assertion, is never a catch)."""
    import pytest

    import beamfind

    _check_copy(beamfind)
    state.mkdir(parents=True, exist_ok=True)
    outcomes = _Outcomes()
    start = time.perf_counter()
    code = pytest.main(
        ["-q", "-p", "no:cacheprovider", f"--basetemp={state / 'pytest'}", *tests],
        plugins=[outcomes],
    )
    took = time.perf_counter() - start
    if code == pytest.ExitCode.TESTS_FAILED:
        why = outcomes.caught(expect)
        if why is None:
            failed = ", ".join(outcomes.failed)
            print(f"{CAUGHT} {took:.1f} s: {expect!r} failed in {failed}", flush=True)
            return 1
        print(f"ERROR after {took:.1f} s: {why}", flush=True)
        return 3
    if code == pytest.ExitCode.OK and outcomes.passed:
        print(f"{NOT_CAUGHT} {took:.1f} s: {outcomes.passed} passed", flush=True)
        return 0
    print(
        f"ERROR after {took:.1f} s: pytest exit {int(code)}, errors {outcomes.errors}",
        flush=True,
    )
    return 3


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {value}")
    return value


class _Batch:
    """Workers share cancellation only within one invocation of the check."""

    def __init__(self, max_examples: int | None):
        self.max_examples = max_examples
        self.error: BaseException | None = None

    def run(self, mutant: Mutant) -> tuple[bool | None, str, float]:
        started = time.perf_counter()
        try:
            with _batch.set(self):
                _check_cancelled()
                caught, summary = run_mutant(mutant, self.max_examples)
        except RunnerFailure as e:
            caught, summary = None, str(e)
        except SystemExit as e:
            self.error = e
            raise RuntimeError(f"{mutant.name} exited without a verdict") from e
        except BaseException as e:
            # A later worker can fail while the caller waits for an earlier one.
            if self.error is None:
                self.error = e
            raise
        return caught, summary, time.perf_counter() - started


_batch = ContextVar[_Batch | None]("batch", default=None)


def _check_cancelled() -> None:
    batch = _batch.get()
    if batch is not None and batch.error is not None:
        raise RuntimeError("mutation check cancelled") from batch.error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("names", nargs="*", help="mutants to run (all by default)")
    parser.add_argument("--list", action="store_true", help="list the mutants")
    parser.add_argument(
        "--max-examples", type=_positive, help="fewer examples (at least 1), quicker"
    )
    parser.add_argument(
        "--jobs",
        type=_positive,
        default=min(4, os.cpu_count() or 1),
        help="concurrent mutants (default: %(default)s, 1 for serial)",
    )
    parser.add_argument("--machine", help=argparse.SUPPRESS)
    parser.add_argument("--tests", nargs="+", help=argparse.SUPPRESS)
    parser.add_argument("--expect", help=argparse.SUPPRESS)
    parser.add_argument("--state", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.machine:
        return run_machine(args.machine, args.state, args.max_examples)
    if args.tests:
        if not args.expect:
            parser.error("--tests needs --expect, the assertion that catches it")
        return run_tests(args.tests, args.state, args.expect)
    if args.list:
        for mutant in MUTANTS:
            print(f"{mutant.name:3} ({mutant.machine or 'tests'}): {mutant.breaks}")
        return 0
    unknown = [name for name in args.names if name not in BY_NAME]
    if unknown:
        print(f"no such mutant: {', '.join(unknown)}", file=sys.stderr)
        return 2
    chosen = [BY_NAME[name] for name in args.names] or list(MUTANTS)
    problems = [reason for m in chosen if (reason := stale(m)) is not None]
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 2
    started = time.perf_counter()
    survived, failed = [], []
    batch = _Batch(args.max_examples)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        try:
            # map yields in selection order, including repeated names.
            for mutant, (caught, summary, took) in zip(
                chosen, pool.map(batch.run, chosen), strict=True
            ):
                if caught is None:
                    outcome = "RUNNER FAILURE"
                    failed.append(mutant.name)
                else:
                    outcome = "CAUGHT" if caught else "SURVIVED"
                print(
                    f"{mutant.name} ({mutant.machine or 'tests'}): {outcome} in {took:.0f} s"
                )
                print(f"  breaks: {mutant.breaks}")
                print("  " + summary.replace("\n", "\n  "), flush=True)
                if not caught and mutant.name not in failed:
                    survived.append(mutant.name)
        except BaseException as e:
            # Signal workers before the executor waits for them to clean up.
            batch.error = e
            raise
    if failed:
        print(f"runner failures (no verdict): {', '.join(failed)}")
    if survived:
        print(f"survived: {', '.join(survived)}")
    if not failed and not survived:
        print(f"every mutant was caught ({len(chosen)})")
    jobs = "job" if args.jobs == 1 else "jobs"
    print(f"total: {time.perf_counter() - started:.1f} s ({args.jobs} {jobs})")
    if failed:
        return 2
    if survived:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
