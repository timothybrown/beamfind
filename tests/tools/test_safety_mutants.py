"""tools/safety_mutants.py, the safety property test's mutation check (final review
F8; ruling R78): every mutant still applies to the source, so the check can't
quietly rot; a mutant counts as caught only on its run's own verdict line, and a run
that never reached its tests is the runner's failure, not a catch. Running the
mutants themselves takes minutes; the script does that on demand."""

import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

from tools import safety_mutants
from tools.safety_mutants import RunnerFailure, judge, verdict

SUPPLY_DRIVER = "src/beamfind/instruments/keithley2230.py"
MCP_TIMER_TEST = (
    "tests/test_bench_tools.py::test_an_armed_timer_longer_than_the_grant_is_refused"
)
APPROVED_REOPEN_TEST = (
    "tests/test_server.py::test_an_approved_output_on_does_not_reopen_after_a_replug"
)


@pytest.mark.parametrize("mutant", safety_mutants.MUTANTS, ids=lambda m: m.name)
def test_each_mutant_applies_exactly_once(mutant):
    assert safety_mutants.stale(mutant) is None
    # Judged by one machine (run on each layout), or by deterministic tests aimed at
    # it: not both. The tests are node IDs, or groups of them, one per layout.
    assert (mutant.machine in safety_mutants.MACHINES) != bool(mutant.groups)
    for group in mutant.groups:
        assert group and all("::" in test for test in group), group


def test_mutant_a_and_the_scratch_mutants_are_kept():
    names = [mutant.name for mutant in safety_mutants.MUTANTS]
    assert names[0] == "A"  # the final review's: a cap loosened on a channel off
    kept = {"M1", "M2", "M3", "M5", "M6", "M7", "M8", "R", "T", "I", "L", "C", "N"}
    kept |= {"D", "F", "U", "V", "K", "SUPPLY_SIGN", "SUPPLY_REOPEN", "E1"}
    kept |= {"B", "S", "Q", "E", "G", "H", "P", "W"}  # Plan 2
    kept |= {  # Plan 2, the scope
        "SCOPE_CLASS_REQUESTS",
        "SCOPE_STB_POLL",
        "SCOPE_FOREIGN_TRANSPORT",
        "SCOPE_FOREIGN_PORT",
    }
    scope = {
        "SCOPE_RESET_SEEN",
        "SCOPE_READY_FRESH",
        "SCOPE_FORCED",
        "SCOPE_STIMULUS",
        "SCOPE_EARLY_TRIGGER",
        "SCOPE_UNEXPLAINED",
        "SCOPE_ARM_GENERATION",
        "SCOPE_FINAL_READ",
        "SCOPE_RUNSTOP",
        "SCOPE_RUNNING_ELSEWHERE",
        "SCOPE_NORMAL",
        "SCOPE_WATCH_DONE",
        "SCOPE_COUNT_ZERO",
        "SCOPE_SELECT",
        "SCOPE_SAVE_FIRST",
        "SCOPE_REAUTHORIZE_IDENTITY",
        "SCOPE_DRAIN",
        "SCOPE_SCREEN_ENABLE",
        "SCOPE_STALE_TRIG",
        "SCOPE_AVERAGE",
        "SCOPE_QUARANTINE",
        "SCOPE_RESTORE_DEADLINE",
        "SCOPE_BUSY_SYNC",
        "SCOPE_PENDING_WRITE",
        "SCOPE_HEADER_WRITE",
    }
    for name in scope:
        mutant = safety_mutants.BY_NAME[name]
        assert len(mutant.edits) == 1
        if name == "SCOPE_SAVE_FIRST":
            assert mutant.machine == "ScopeNoTrouble"
        else:
            assert mutant.tests and mutant.expect, name
    kept |= {"C1", "C2", "C3", "C4", "C5"}
    kept |= scope
    assert kept <= set(names)
    assert len(set(names)) == len(names)


def test_mutant_e1_keeps_what_was_turned_on_across_a_new_connection():
    """Output Recall (the oracle's rule 14(b)): a new USB connection forgets which
    outputs this service turned on, so one a power-up brings back is reported found
    on. E1 removes the three resets: at an open, once the device is found gone, and
    at a reopen. WithGrant's aimed rule met it only by chance (one full run of 300
    examples on the 2220 missed it): the property test's regression, that rule run
    once with a status or a configure first, aims at it on each layout."""
    mutant = safety_mutants.BY_NAME["E1"]
    assert mutant.machine is None and mutant.expect == "assert problems == []"
    test = (
        "tests/test_safety_property.py"
        "::test_a_server_turn_on_brought_back_by_output_recall_is_found_on"
    )
    assert mutant.groups == tuple(
        (f"{test}[{layout}-status]", f"{test}[{layout}-configure]")
        for layout in safety_mutants.LAYOUT_IDS
    )
    assert len(mutant.edits) == 3
    for path, old, new in mutant.edits:
        assert path == "src/beamfind/workers.py"
        assert "state.turned_on_by = {}" in old and "turned_on_by" not in new


def test_mutant_r_removes_the_takeovers_re_check_mark():
    """Backlog 1 (Task 32 M5): the machines' aimed write after a reclaim checks that
    the caps were re-checked; R removes the mark a takeover sets for it."""
    mutant = safety_mutants.BY_NAME["R"]
    assert mutant.machine == "NoApproval" and not mutant.tests
    [(path, old, new)] = mutant.edits
    assert path == "src/beamfind/workers.py"
    assert "self._recheck_due = True" in old and "_recheck_due" not in new


def test_mutant_c_lets_on_connect_set_up_a_unit_taken_back():
    """Backlog 3 (final review F13): on a unit the user took back, on_connect only
    reads, and the oracle's rule 12d no longer lets a connect install a cap there.
    C makes on_connect set the unit up whatever the takeover."""
    mutant = safety_mutants.BY_NAME["C"]
    assert mutant.machine is None
    test = (
        "tests/instruments/test_keithley2230_remote.py"
        "::test_on_connect_never_writes_after_panel_takeover"
    )
    assert mutant.groups == ((f"{test}[2230]",), (f"{test}[2220]",))
    assert mutant.expect == "assert [m for m in sent if is_write(m)] == []"
    [(path, old, new)] = mutant.edits
    assert path == SUPPLY_DRIVER
    assert "ctx.taken_back" in old and "taken_back" not in new


def test_mutant_n_removes_a_turn_offs_re_entry():
    """Backlog 4 (the re-review's N3): a turn-off whose own framing meets the Menu
    key enters remote once more and finishes; the machines' aimed rule checks that
    the first call turns every output off. N removes the re-entry."""
    mutant = safety_mutants.BY_NAME["N"]
    assert mutant.machine == "NoApproval" and not mutant.tests
    [(path, old, new)] = mutant.edits
    assert path == SUPPLY_DRIVER
    assert "_turning_off is ctx" in old and "_turning_off" not in new


def test_mutant_t_is_judged_by_the_deterministic_regression():
    """R78 (the re-review's Sol #4): the machines reach T's oversized armed timer
    only by chance, so T runs the MCP regression that aims at it, every time, and
    names the assertion that catches it (R79)."""
    mutant = safety_mutants.BY_NAME["T"]
    assert mutant.machine is None
    assert mutant.tests == (MCP_TIMER_TEST,)
    assert mutant.expect == "assert refused.is_error"


def test_mutant_m3_is_judged_by_the_envelope_regression():
    """Backlog 4's fix round 1: WithGrant meets M3 only when its draws allow, and
    one full run missed it, so M3 runs the MCP regression that arms CH1 to 5 V and
    asks for 6 V, which catches it every time at the assertion it names."""
    mutant = safety_mutants.BY_NAME["M3"]
    assert mutant.machine is None
    assert mutant.tests == (
        "tests/test_bench_tools.py::test_armed_call_outside_envelope_refused",
    )
    assert mutant.expect == "assert result.is_error"


def test_mutant_m5_is_judged_by_the_timers_regression():
    """Backlog 4's review (Sol): a full machine run missed M5, which needs an armed
    turn-on the draws reach only sometimes, so M5 runs the driver's regression for
    the timers, which catches it every time at the assertion it names, on each
    layout (Task 7b)."""
    mutant = safety_mutants.BY_NAME["M5"]
    assert mutant.machine is None
    test = (
        "tests/instruments/test_keithley2230_energize.py"
        "::test_timers_set_and_verified_before_master_on"
    )
    assert mutant.groups == ((f"{test}[2230]",), (f"{test}[2220]",))
    assert mutant.expect == "assert timer_on and delay and enabled"


def test_mutant_m8_is_judged_by_the_live_guard_regression():
    """Task 2's fix round 3 (Sol's re-review of round 2): the machines meet M8 only
    when hypothesis finds the live-setpoint rule's command path, and 16 runs at 60
    examples missed it 4 to 6 times on each layout, before Task 2 too. So M8 runs
    the regression that sends VOLT, CURR and APPLy to a live CH1 held in remote,
    which catches it every time at the assertion it names, on each layout."""
    mutant = safety_mutants.BY_NAME["M8"]
    assert mutant.machine is None
    test = (
        "tests/test_safety_property.py"
        "::test_a_direct_setpoint_for_a_live_channel_meets_its_live_guard"
    )
    assert mutant.groups == ((f"{test}[2230]",), (f"{test}[2220]",))
    assert mutant.expect == (
        'assert result.is_error and " is on: use supply_set_live" in said'
    )


def test_mutants_i_and_l_are_judged_by_their_regressions():
    """Backlog 2: no machine holds an intent open (F4) or loses a reply after a
    turn-off's SYSTEM:LOCAL with the panel changed at it (F5), so I and L run the
    regressions aimed at them, each named by the assertion that catches it."""
    i, local = safety_mutants.BY_NAME["I"], safety_mutants.BY_NAME["L"]
    assert i.machine is None and local.machine is None
    [(path, old, new)] = i.edits
    assert path == "src/beamfind/workers.py"
    assert "written=True" in old and "_commit_check" not in new
    assert i.expect == "assert on.is_error"
    assert all("intent" in test for test in i.tests)
    [(path, old, new)] = local.edits
    assert path == SUPPLY_DRIVER
    assert "self._off_read is ctx" in old and "_off_read" not in new
    assert local.expect == "assert sim.clear_log == []"
    # The assertion it names is the first test's, in each layout's group.
    for group in local.groups:
        assert group[0].startswith("tests/test_remote_hold.py::")


def test_mutants_d_and_f_are_judged_by_set_lives_timer_regressions():
    """The bench follow-up (2026-12-12): set_live's delay counts from when the
    channel's timer surely started. D counts from a sighting whose timer was off;
    F keeps a turn-on across a stretch in local mode. Each runs the driver's
    regression aimed at it, caught at its deadline assertion."""
    d, f = safety_mutants.BY_NAME["D"], safety_mutants.BY_NAME["F"]
    assert d.machine is None and f.machine is None
    [(path, old, new)] = d.edits
    assert path == SUPPLY_DRIVER
    assert "seen.timer_on" in old and "timer_on" not in new
    assert d.expect == "assert deadline <= written_at + timer_s"
    assert {path for path, _, _ in f.edits} == {SUPPLY_DRIVER}
    assert all("self._forget_live(local=True)" in old for _, old, _ in f.edits)
    assert all(new == "" for _, _, new in f.edits)
    assert f.expect == "assert deadline <= written_at + timer_s"


def test_mutants_m7_and_k_break_recoverys_gate():
    """Recovery's live clear (R67) needs an identity accepted on this connection,
    independent mode proven in the failing framing, and no sign of local mode. M7
    drops the whole gate, and the machines catch it on each layout; K drops only
    the identity condition, which the machines reach only in one draw of a
    live-recovery rule (a later direct *IDN? whose reply is lost), so the driver's
    regression judges it on each layout, at its first assertion: no clear."""
    m7, k = safety_mutants.BY_NAME["M7"], safety_mutants.BY_NAME["K"]
    [(path, gate, whole)] = m7.edits
    assert path == SUPPLY_DRIVER and m7.machine == "NoApproval"
    assert whole == gate.replace("if not off_verified and", "if False and")
    assert "1.15-1.03" not in m7.breaks and "firmware" not in m7.breaks
    [(path, old, new)] = k.edits
    assert path == SUPPLY_DRIVER and old == gate and k.machine is None
    assert "identity is not None" in old and "identity" not in new
    assert new == old.replace("identity is not None", "True")
    assert k.expect == "assert rig.sim.clear_log == []"
    test = (
        "tests/instruments/test_keithley2230_base.py"
        "::test_recover_without_identity_on_this_connection_quarantines"
    )
    assert k.groups == ((f"{test}[2230]",), (f"{test}[2220]",))


def test_mutant_u_lets_a_grant_cover_no_timer():
    """Fix round 1 (the owner's "none"): arming.covers refuses timer_s "none"; U
    makes it covered, judged by the MCP regression's armed output_on."""
    mutant = safety_mutants.BY_NAME["U"]
    assert mutant.machine is None
    paths = [path for path, _, _ in mutant.edits]
    assert paths == [
        "src/beamfind/arming.py",
        "src/beamfind/bench_tools.py",
        SUPPLY_DRIVER,
    ]
    assert all("NO_TIMER" in old for _, old, _ in mutant.edits)
    assert mutant.expect == "assert refused.is_error"


def test_mutant_v_turns_a_timer_off_before_the_commit():
    """Fix round 2 (Sol 1): output_on turns a timer off for "none" only after its
    commit; V does it in the preparation, judged by the oracle on a prompted call
    refused at its commit's second check."""
    mutant = safety_mutants.BY_NAME["V"]
    assert mutant.machine is None
    [(path, old, new)] = mutant.edits
    assert path == SUPPLY_DRIVER
    assert "only after the commit" in old and "_timer_off" in new
    assert mutant.expect == "assert problems == []"


# The property setting: a light run lowers only the machines' test classes


def test_settings_stay_full():
    """The mutation check builds every machine run from SETTINGS, so SETTINGS stays at
    300 examples and 40 steps whatever BEAMFIND_PROPERTY says, and the line a full
    run prints says what SETTINGS holds."""
    import conftest
    import test_safety_property as t

    assert (t.SETTINGS.max_examples, t.SETTINGS.stateful_step_count) == (300, 40)
    assert conftest.property_line("full") == (
        "property machines: full (300 examples, 40 steps)"
    )


def test_light_lowers_only_the_test_classes(monkeypatch):
    """With the setting light, a machine's test class gets a fifth of its examples
    and the same 40 steps, and SETTINGS is unchanged; with it full, the class gets
    exactly what it was given."""
    import conftest
    import test_safety_property as t
    from hypothesis import settings

    monkeypatch.setenv("BEAMFIND_PROPERTY", "light")
    light = t.machine_settings(t.SETTINGS)
    assert (light.max_examples, light.stateful_step_count) == (60, 40)
    timer = t.machine_settings(settings(t.SETTINGS, max_examples=100))
    assert (timer.max_examples, timer.stateful_step_count) == (20, 40)
    assert (t.SETTINGS.max_examples, t.SETTINGS.stateful_step_count) == (300, 40)
    assert conftest.property_line() == (
        "property machines: light (60 examples, 40 steps)"
    )
    monkeypatch.setenv("BEAMFIND_PROPERTY", "full")
    assert t.machine_settings(t.SETTINGS) is t.SETTINGS
    monkeypatch.delenv("BEAMFIND_PROPERTY")
    assert t.machine_settings(t.SETTINGS) is t.SETTINGS


def test_no_mutant_names_a_machine_test_class():
    """The mutation check passes its environment on to its runs, so a light setting
    could reach a named test only through a machine's test class: none is named."""
    named = [
        test
        for mutant in safety_mutants.MUTANTS
        for group in mutant.groups
        for test in group
    ]
    assert named
    assert not [test for test in named if "::Test" in test]


# Both layouts (Task 7b): the machines, and the tests of guards that work per channel


def test_each_supply_machine_runs_on_both_layouts():
    """A mutant judged by a machine runs it on each layout, the 2230's and then the
    2220's, the second a subclass of the first with nothing changed but its layout
    and, its firmware being unchecked, a first step that draws what a clear does
    to live outputs (``UncheckedClears``): the same rules and invariants. Each
    starts with the start rule, which draws its bench file."""
    import test_safety_property as t

    from beamfind.instruments.keithley2230 import LAYOUT_2220, LAYOUT_2230

    def names(rules) -> set[str]:
        return {rule.function.__name__ for rule in rules}

    supply = {"NoApproval", "WithGrant", "WithRaise"}
    assert set(safety_mutants.MACHINES) == supply | {"ScopeNoTrouble", "ScopeWithHangs"}
    assert {k for k in vars(t.UncheckedClears) if not k.startswith("_")} == {
        "clears_drop_outputs"
    }
    for machine in supply:
        names_ = safety_mutants.MACHINES[machine]
        assert names_ == (
            f"test_safety_property:{machine}",
            f"test_safety_property:{machine}2220",
        )
        three, two = (getattr(t, name.split(":")[1]) for name in names_)
        assert three is getattr(t, machine)
        assert (three.LAYOUT, two.LAYOUT) == (LAYOUT_2230, LAYOUT_2220)
        assert two.__bases__ == (t.UncheckedClears, three)
        # Its own attributes (hypothesis caches its TestCase there) are the layout.
        assert {k for k in vars(two) if not k.startswith("_")} == {"LAYOUT"}
        ours, theirs = three.setup_state(), two.setup_state()
        assert names(theirs.rules) == names(ours.rules)
        assert names(theirs.invariants) == names(ours.invariants)
        assert names(ours.initializers) == {"start"}
        assert names(theirs.initializers) == {"start", "clears_drop_outputs"}


LAYOUT_IDS = ("2230", "2220")


def _ids(test: str) -> tuple[str, list[str]]:
    """A parametrized node ID's test and its bracketed ids."""
    path, _, params = test.partition("[")
    return path, params.removesuffix("]").split("-")


def _layout_of(test: str) -> str:
    """The one layout a parametrized node ID names among its ids."""
    [layout] = [i for i in _ids(test)[1] if i in LAYOUT_IDS]
    return layout


def _without_layout(test: str) -> tuple[str, list[str]]:
    path, ids = _ids(test)
    return path, [i for i in ids if i not in LAYOUT_IDS]


def test_mutant_supply_sign_licenses_an_off_check_after_a_sign_of_local_mode():
    """An off check that reads every output off grants recovery's off licence only
    with no sign of local mode since the latest remote proof passed. SUPPLY_SIGN
    drops that condition, so the licence is granted regardless; the driver's
    regression judges it at its first assertion, no clear. The guard reads neither
    the channels nor the layout, but any one failing test is a run's catch, so a
    single run over both layouts would be caught by either alone. It runs in two
    groups, one per layout, each of which must catch it: the 2230's cases, with and
    without a hold, then the 2220's. The test's ids run layout, mode, relit, with
    the layout inside a longer id ("2230 after a hold"), so the groups list them."""
    mutant = safety_mutants.BY_NAME["SUPPLY_SIGN"]
    [(path, old, new)] = mutant.edits
    assert path == SUPPLY_DRIVER and mutant.machine is None
    assert old.count("\n") == 2 and "self._off_read = ctx" in old
    assert new == old.replace("if not self._signed_since_proof:", "if True:")
    assert mutant.expect == "assert rig.sim.clear_log == []"
    test = (
        "tests/instruments/test_keithley2230_base.py"
        "::test_an_off_check_across_a_sign_of_local_mode_licenses_no_clear"
    )
    cases = [
        f"{mode}-{relit}"
        for mode in ("SERIES", "PARALLEL", "NONE, Menu in the check")
        for relit in ("nothing relit", "holder relit")
    ]
    assert mutant.groups == (
        tuple(
            f"{test}[{layout}-{case}]"
            for layout in ("2230", "2230 after a hold")
            for case in cases
        ),
        tuple(f"{test}[2220 after a hold-{case}]" for case in cases),
    )


def test_mutant_supply_reopen_allows_approved_routes_before_any_send_returns():
    mutant = safety_mutants.BY_NAME["SUPPLY_REOPEN"]
    [(path, old, new)] = mutant.edits
    assert path == "src/beamfind/workers.py" and mutant.machine is None
    assert old == 'route == "none" and ctx._sends_returned == 0'
    assert new == old.replace(
        'route == "none"', 'route in ("none", "prompt", "arming")'
    )
    assert mutant.expect == "assert opens == []"
    assert mutant.groups == ((APPROVED_REOPEN_TEST,),)


@pytest.mark.parametrize("name", ["M5", "L", "D", "F", "V", "K", "M8"])
def test_mutants_of_per_channel_guards_are_judged_on_each_layout(name):
    """M5, L, D, F, V and K break driver guards that work per channel, or on
    either layout's identity, and M8 command_set's guard of a live channel, so each
    runs its tests once on each layout, in two groups: the first names only the
    2230's cases, the second the same tests' 2220 cases (Opus's plan review). Each
    group must catch it at its assertion."""
    mutant = safety_mutants.BY_NAME[name]
    assert mutant.machine is None
    three, two = mutant.groups
    assert {_layout_of(test) for test in three} == {"2230"}
    assert {_layout_of(test) for test in two} == {"2220"}
    assert [_without_layout(t) for t in three] == [_without_layout(t) for t in two]


@pytest.mark.parametrize("name", ["M3", "T", "I", "U"])
def test_mutants_of_guards_outside_the_channels_run_their_tests_once(name):
    """M3, T, I and U break guards that read neither the channels nor the layout
    (in app.py, arming.py, workers.py, and U's route checks): one plain run."""
    mutant = safety_mutants.BY_NAME[name]
    assert mutant.machine is None
    assert all(isinstance(test, str) for test in mutant.tests)
    assert len(mutant.groups) == 1


@pytest.fixture
def layout_runs(monkeypatch):
    """run_machine inside this checkout, with each machine's run replaced by a stub
    that fails on an assertion for the classes in ``caught``, raises ``broken``'s
    error, and passes otherwise; the classes run are recorded."""
    import hypothesis.stateful
    import test_safety_property as t
    import test_scope_property as scope

    caught: set[str] = set()
    broken: dict[str, BaseException] = {}
    ran: list[str] = []

    def run_state_machine_as_test(machine_class, settings):
        name = machine_class.__name__
        ran.append(name)
        if name in broken:
            raise broken[name]
        if name in caught:
            raise AssertionError(f"after a step: {name}'s finding")

    monkeypatch.setattr(
        hypothesis.stateful, "run_state_machine_as_test", run_state_machine_as_test
    )
    monkeypatch.setattr(t, "STATE_ROOT", None)
    monkeypatch.setattr(scope, "STATE_ROOT", None)
    monkeypatch.chdir(safety_mutants.REPO)
    return caught, broken, ran


@pytest.mark.parametrize("name", ["ScopeNoTrouble", "ScopeWithHangs"])
def test_scope_machine_runs_its_own_layout(name, layout_runs, tmp_path, capsys):
    import test_scope_property as scope

    caught, broken, ran = layout_runs
    assert safety_mutants.MACHINES[name] == (f"test_scope_property:{name}",)
    caught.add(name)
    code = safety_mutants.run_machine(name, tmp_path, None)
    assert ran == [name]
    assert scope.STATE_ROOT == tmp_path / name
    assert verdict(code, capsys.readouterr().out, "")[0]
    caught.clear()
    code = safety_mutants.run_machine(name, tmp_path, None)
    assert not verdict(code, capsys.readouterr().out, "")[0]
    broken[name] = TypeError("the harness")
    assert safety_mutants.run_machine(name, tmp_path, None) == 3


def test_a_machine_mutant_is_caught_only_when_both_layouts_catch_it(
    layout_runs, tmp_path, capsys
):
    """The machine runs on both layouts, one after the other, and the run's verdict
    is CAUGHT only if both failed on assertions: one layout catching it is a
    survival, and the verdict line names each layout's outcome."""
    caught, broken, ran = layout_runs
    caught.add("NoApproval")
    code = safety_mutants.run_machine("NoApproval", tmp_path, None)
    assert ran == ["NoApproval", "NoApproval2220"]
    found, line = verdict(code, capsys.readouterr().out, "")
    assert not found and line.startswith("NOT CAUGHT after"), line
    assert "on NoApproval2220" in line and "NoApproval: CAUGHT after" in line, line
    caught.clear()
    caught.add("WithGrant2220")
    ran.clear()
    code = safety_mutants.run_machine("WithGrant", tmp_path, None)
    assert ran == ["WithGrant", "WithGrant2220"]
    found, line = verdict(code, capsys.readouterr().out, "")
    assert not found and "on WithGrant:" in line, line
    caught.add("WithGrant")
    ran.clear()
    code = safety_mutants.run_machine("WithGrant", tmp_path, None)
    found, line = verdict(code, capsys.readouterr().out, "")
    assert found and line.startswith("CAUGHT after"), line
    assert "WithGrant: CAUGHT" in line and "WithGrant2220: CAUGHT" in line, line
    # A layout whose run fails off an assertion is the runner's failure.
    broken["NoApproval2220"] = TypeError("the harness")
    caught.add("NoApproval")
    code = safety_mutants.run_machine("NoApproval", tmp_path, None)
    assert code == 3
    with pytest.raises(RunnerFailure, match="NoApproval2220: ERROR after"):
        verdict(code, capsys.readouterr().out, "")


def test_the_worker_gates_for_forms_that_answer_have_mutants():
    """Plan 2's forms that answer (Task 2's review): B lets the byte paths send the
    identity entry, S lets send send a request, Q lets request skip verification.
    The machines drive the 2230, which has no such form: the worker's regressions
    judge them."""
    expected = {
        "B": ("IDN_ENTRY", "assert identity_sent == []"),
        "S": ("is_request", "assert request_sent == []"),
        "Q": ("_check_verified", "assert unverified_sent == []"),
    }
    for name, (guard, expect) in expected.items():
        mutant = safety_mutants.BY_NAME[name]
        assert mutant.machine is None, name
        [(path, old, new)] = mutant.edits
        assert path == "src/beamfind/workers.py", name
        assert guard in old and guard not in new, name
        assert mutant.tests[0].startswith("tests/test_workers.py::"), name
        assert mutant.expect == expect, name


def test_mutants_b_s_and_q_are_caught(monkeypatch, tmp_path, capsys):
    """B, S and Q, run as the check runs them: a mutated copy, their regressions
    in it."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["B", "S", "Q"]) == 0
    out = capsys.readouterr().out
    for name in ("B", "S", "Q"):
        assert f"{name} (tests): CAUGHT" in out, name
    for expect in ("identity_sent", "request_sent", "unverified_sent"):
        assert f"'assert {expect} == []' failed in" in out, expect


def test_the_worker_gates_for_background_items_have_mutants():
    """Plan 2's background items and ctx.poison (Task 4's review): E lets a
    background item send a marked form, G runs one on a unit that isn't ready, H
    keeps schedules through a quarantine, P leaves a poisoned reply's transport
    usable, W lets a background item reach the stale-connection reopen. The
    machines schedule none and poison nothing: the worker's regressions judge
    them."""
    expected = {
        "E": ("MARKED_EFFECTS", "assert rig.device.received[mark:] == [DISPLAY]"),
        "G": ("_can_run_background", "assert rig.device.received[mark:] == []"),
        "H": ("_drop_background", "assert rig.device.received[mark:] == []"),
        "P": ("transport.poison", "assert rig.device.received[mark:] == [VOLTAGE]"),
        "W": ("item.background is None", "assert KEY not in reached"),
    }
    for name, (guard, expect) in expected.items():
        mutant = safety_mutants.BY_NAME[name]
        assert mutant.machine is None, name
        [(path, old, new)] = mutant.edits
        assert path == "src/beamfind/workers.py", name
        assert guard in old and guard not in new, name
        assert mutant.tests[0].startswith("tests/test_workers_background.py::"), name
        assert mutant.expect == expect, name


def test_the_background_mutants_are_caught(monkeypatch, tmp_path, capsys):
    """E, G, H, P and W, run as the check runs them: a mutated copy, their
    regressions in it."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    names = ["E", "G", "H", "P", "W"]
    assert safety_mutants.main(names) == 0
    out = capsys.readouterr().out
    for name in names:
        assert f"{name} (tests): CAUGHT" in out, name


def test_every_mutant_judged_by_tests_names_its_assertion():
    """R79: tests judge a mutant only through the assertion it names, which is in
    the first test each group runs."""
    for mutant in safety_mutants.MUTANTS:
        assert (mutant.expect is not None) == bool(mutant.tests), mutant.name
        for group in mutant.groups:
            path = safety_mutants.REPO / group[0].split("::")[0]
            assert mutant.expect in path.read_text(), mutant.name


def test_mutant_t_is_caught(monkeypatch, tmp_path, capsys):
    """T, run as the check runs it: a mutated copy, the regression in it."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["T"]) == 0
    out = capsys.readouterr().out
    assert "T (tests): CAUGHT" in out
    assert "CAUGHT after" in out and MCP_TIMER_TEST in out
    assert "'assert refused.is_error' failed in" in out


def test_mutants_i_and_l_are_caught(monkeypatch, tmp_path, capsys):
    """I and L, run as the check runs them: a mutated copy, their regressions in
    it (backlog 2)."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["I", "L"]) == 0
    out = capsys.readouterr().out
    assert "I (tests): CAUGHT" in out and "L (tests): CAUGHT" in out
    assert "'assert on.is_error' failed in" in out
    assert "'assert sim.clear_log == []' failed in" in out


def test_mutant_k_is_caught(monkeypatch, tmp_path, capsys):
    """K, run as the check runs it: a mutated copy, the driver's regression in it,
    on each layout."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["K"]) == 0
    out = capsys.readouterr().out
    assert "K (tests): CAUGHT" in out
    assert "'assert rig.sim.clear_log == []' failed in" in out


def test_mutant_supply_sign_is_caught(monkeypatch, tmp_path, capsys):
    """SUPPLY_SIGN, run as the check runs it: a mutated copy for each layout's
    group, the driver's regression in it, every case on both layouts."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["SUPPLY_SIGN"]) == 0
    out = capsys.readouterr().out
    assert "SUPPLY_SIGN (tests): CAUGHT" in out
    assert "CAUGHT in all 2 groups" in out
    assert "'assert rig.sim.clear_log == []' failed in" in out
    assert "[2230-SERIES-nothing relit]" in out
    assert "[2220 after a hold-NONE, Menu in the check-holder relit]" in out


def test_mutant_supply_reopen_is_caught(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["SUPPLY_REOPEN"]) == 0
    out = capsys.readouterr().out
    assert "SUPPLY_REOPEN (tests): CAUGHT" in out
    assert "'assert opens == []' failed in" in out
    assert f"{APPROVED_REOPEN_TEST}[prompt]" in out
    assert f"{APPROVED_REOPEN_TEST}[arming]" in out


def test_a_mutant_applies_to_a_copy_not_the_repository(tmp_path):
    mutant = safety_mutants.BY_NAME["A"]
    [(path, old, new)] = mutant.edits
    source = safety_mutants.REPO / path
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text(source.read_text())
    safety_mutants.apply(mutant, tmp_path)
    mutated = (tmp_path / path).read_text()
    assert new in mutated and old not in mutated
    assert old in source.read_text()  # the repository's own file is untouched
    with pytest.raises(safety_mutants.Stale):
        safety_mutants.apply(mutant, tmp_path)  # it no longer applies


def test_list_and_unknown_names(capsys):
    assert safety_mutants.main(["--list"]) == 0
    listed = capsys.readouterr().out
    for mutant in safety_mutants.MUTANTS:
        assert f"{mutant.name:3} ({mutant.machine or 'tests'})" in listed
    assert safety_mutants.main(["Z9"]) == 2


@pytest.mark.parametrize("count", ["0", "-1", "x"])
def test_max_examples_must_be_positive(count):
    """R78 (Sol #3): ``--max-examples 0`` made hypothesis's settings fail, which
    the runner took for a catch."""
    with pytest.raises(SystemExit) as raised:
        safety_mutants.main(["A", "--max-examples", count])
    assert raised.value.code == 2


# The verdict: caught only on the run's own line (R78, the re-review's Opus N1)


def test_a_verdict_line_decides():
    line = "CAUGHT after 0.1 s: AssertionError: after start-up: …"
    assert verdict(1, f"noise\n{line}\n", "") == (True, line)
    line = "NOT CAUGHT after 200.0 s"
    assert verdict(0, line, "") == (False, line)


@pytest.mark.parametrize(
    ("code", "stdout"),
    [
        (1, ""),  # an uncaught exception: an import error, a broken harness
        (1, "NOT CAUGHT after 1.0 s"),  # a line that contradicts the exit
        (0, ""),
        (0, "CAUGHT after 1.0 s: AssertionError"),
        (3, "ERROR after 0.1 s: TypeError: …"),  # the harness itself failed
        (2, "CAUGHT after 1.0 s: AssertionError"),
    ],
)
def test_anything_else_is_the_runners_failure(code, stdout):
    with pytest.raises(RunnerFailure):
        verdict(code, stdout, "Traceback (most recent call last): …")


def test_judge_counts_only_assertions_as_a_catch(capsys):
    def fails() -> None:
        raise AssertionError("after a step: a problem")

    def fails_twice() -> None:
        raise ExceptionGroup("two", [AssertionError("a"), AssertionError("b")])

    def breaks() -> None:
        raise TypeError("the harness")

    def mixed() -> None:
        raise ExceptionGroup("two", [AssertionError("a"), TypeError("b")])

    assert judge(fails) == 1
    assert capsys.readouterr().out.startswith("CAUGHT after")
    assert judge(fails_twice) == 1
    assert capsys.readouterr().out.startswith("CAUGHT after")
    assert judge(lambda: None) == 0
    assert capsys.readouterr().out.startswith("NOT CAUGHT after")
    for broken in (breaks, mixed):
        assert judge(broken) == 3
        assert capsys.readouterr().out.startswith("ERROR after")


_T_EDIT = safety_mutants.BY_NAME["T"].edits[0]
_TIMER_TEST_FILE = "tests/test_bench_tools.py"


@pytest.mark.parametrize(
    "harness",
    [
        # The R78 check's demonstration: a TypeError in the harness before the
        # timer-boundary calls, with T's own edit, used to be reported caught.
        (
            _T_EDIT,
            (
                _TIMER_TEST_FILE,
                "        clock.sleep(8 * 60)  # 120 s of the grant left\n",
                "        raise TypeError('the harness, not the guard')\n",
            ),
        ),
        # A test failing at an assertion other than the one the mutant names.
        (
            (
                _TIMER_TEST_FILE,
                '    assert "OUTPUT ON" not in sent\n',
                '    assert "OUTPUT ON" in sent\n',
            ),
        ),
    ],
    ids=["harness-TypeError", "another-assertion"],
)
def test_a_tests_run_that_fails_off_its_assertion_is_a_runner_failure(
    monkeypatch, tmp_path, capsys, harness
):
    """Ruling R79 (the R78 check's (b)): the tests' path counts a mutant caught only
    when the assertion it names fails. An error in the test (here a TypeError), or a
    failure at another assertion, is the runner's failure: exit 2, never a catch."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    bogus = safety_mutants.Mutant(
        "BOGUS",
        "breaks the harness, not (only) a guard",
        None,
        harness,
        (MCP_TIMER_TEST,),
        "assert refused.is_error",
    )
    monkeypatch.setattr(safety_mutants, "BY_NAME", {"BOGUS": bogus})
    assert safety_mutants.main(["BOGUS"]) == 2
    out = capsys.readouterr().out
    assert "BOGUS (tests): RUNNER FAILURE" in out, out
    assert "CAUGHT after" not in out and "every mutant was caught" not in out
    assert "ERROR after" in out


class _Result:
    is_error = False


def _named() -> None:
    refused = _Result()
    assert refused.is_error


def _another() -> None:
    refused = _Result()
    assert refused is None


def _harness() -> None:
    _Result().missing(1)


def raised(fn) -> BaseException:
    try:
        fn()
    except BaseException as e:  # noqa: BLE001 - the test's own
        return e
    raise AssertionError(f"{fn.__name__} raised nothing")


def test_the_tests_verdict_counts_only_the_named_assertion():
    """The tests' verdict (``_Outcomes.caught``), without a run: assertions alone,
    one at the named assertion, and no setup or teardown error."""
    expect = "assert refused.is_error"
    outcomes = safety_mutants._Outcomes()
    assert outcomes.caught(expect) is not None  # nothing failed
    outcomes.failed["t::a"] = raised(_named)
    assert outcomes.caught(expect) is None
    outcomes.failed["t::b"] = ExceptionGroup("g", [raised(_named)])
    assert outcomes.caught(expect) is None
    outcomes.errors.append("t::c")  # a fixture's error
    assert "errors" in outcomes.caught(expect)
    outcomes = safety_mutants._Outcomes()
    outcomes.failed["t::a"] = raised(_harness)
    assert "AttributeError, not an assertion" in outcomes.caught(expect)
    outcomes.failed["t::a"] = raised(_another)
    assert "no test failed at" in outcomes.caught(expect)
    outcomes.failed["t::a"] = ExceptionGroup(
        "g", [raised(_named), TypeError("the harness")]
    )
    assert "ExceptionGroup, not an assertion" in outcomes.caught(expect)
    outcomes.failed["t::a"] = None  # failed with no exception seen
    assert "no exception" in outcomes.caught(expect)


@pytest.mark.parametrize("judged_by", ["machine", "tests"])
def test_a_run_that_cannot_import_is_a_runner_failure(
    monkeypatch, tmp_path, capsys, judged_by
):
    """The re-review's demonstration: a mutant that breaks an import used to be
    reported caught. Now the run ends with exit 2, naming the failure."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    bogus = safety_mutants.Mutant(
        "BOGUS",
        "breaks an import, not a guard",
        "NoApproval" if judged_by == "machine" else None,
        (("src/beamfind/app.py", "class App:\n", "class App(:\n"),),
        () if judged_by == "machine" else (MCP_TIMER_TEST,),
        None if judged_by == "machine" else "assert refused.is_error",
    )
    monkeypatch.setattr(safety_mutants, "BY_NAME", {"BOGUS": bogus})
    assert safety_mutants.main(["BOGUS"]) == 2
    out = capsys.readouterr().out
    assert "BOGUS (" in out and "RUNNER FAILURE" in out
    assert "every mutant was caught" not in out


# Per-layout groups: caught only if every layout's tests catch it (Opus's plan review)

_TWO = ("tests/a.py::test_on_the_two_channel_layout",)
_THREE = (
    "tests/a.py::test_on_the_three_channel_layout",
    "tests/b.py::test_also_on_the_three_channel_layout",
)


def _bogus(tests) -> safety_mutants.Mutant:
    return safety_mutants.Mutant(
        "BOGUS", "a guard", None, (), tests, "assert refused.is_error"
    )


def test_a_mutants_groups():
    """A plain tuple of node IDs is one group; groups are kept as they are; a
    machine's mutant has none; node IDs and groups mixed are refused."""
    assert _bogus(_TWO + _THREE).groups == (_TWO + _THREE,)
    assert _bogus((_TWO, _THREE)).groups == (_TWO, _THREE)
    assert safety_mutants.BY_NAME["A"].groups == ()
    with pytest.raises(ValueError, match="BOGUS"):
        _bogus((_TWO[0], _THREE))
    with pytest.raises(ValueError, match="BOGUS"):
        _bogus((_TWO, ()))


@pytest.fixture
def group_runs(monkeypatch):
    """The per-group run replaced by a stub: each group's verdict is the test's to
    set (True caught, False not, None no verdict); the groups run are recorded."""
    verdicts: dict[tuple[str, ...], bool | None] = {}
    runs: list[tuple[str, ...]] = []

    def run_group(mutant, group, max_examples):
        runs.append(group)
        caught = verdicts[group]
        if caught is None:
            raise RunnerFailure("the run reached no verdict (exit 3):\nERROR after")
        if caught:
            return (
                True,
                f"CAUGHT after 1.0 s: 'assert refused.is_error' failed in {group[0]}",
            )
        return False, "NOT CAUGHT after 2.0 s: 1 passed"

    monkeypatch.setattr(safety_mutants, "run_group", run_group)
    return verdicts, runs


def test_a_grouped_mutant_is_caught_only_when_every_group_catches_it(
    group_runs, monkeypatch, capsys
):
    """Opus's plan review: a mutant named with both layouts' tests counted as caught
    when any one test failed at its assertion, so one layout catching it was
    enough. Each group now runs on its own, and the mutant is caught only if every
    group's run is CAUGHT; the verdict names each group's."""
    verdicts, runs = group_runs
    grouped = _bogus((_TWO, _THREE))
    verdicts[_TWO], verdicts[_THREE] = True, False
    caught, summary = safety_mutants.run_mutant(grouped, None)
    assert not caught
    assert runs == [_TWO, _THREE]
    second = f"group 2 ({', '.join(_THREE)}): NOT CAUGHT after"
    assert second in summary, summary
    assert f"group 1 ({_TWO[0]}): CAUGHT after" in summary, summary
    assert summary.startswith("NOT CAUGHT in group 2 of 2"), summary
    # As the check reports it: survived.
    monkeypatch.setattr(safety_mutants, "BY_NAME", {"BOGUS": grouped})
    assert safety_mutants.main(["BOGUS"]) == 1
    out = capsys.readouterr().out
    assert "BOGUS (tests): SURVIVED" in out and second in out
    assert "survived: BOGUS" in out and "every mutant was caught" not in out
    # Caught by the second group alone is no better.
    runs.clear()
    verdicts[_TWO], verdicts[_THREE] = False, True
    caught, summary = safety_mutants.run_mutant(grouped, None)
    assert not caught and runs == [_TWO, _THREE]
    assert summary.startswith("NOT CAUGHT in group 1 of 2"), summary
    # Every group caught it: caught.
    runs.clear()
    verdicts[_TWO] = True
    caught, summary = safety_mutants.run_mutant(grouped, None)
    assert caught and runs == [_TWO, _THREE]
    assert summary.startswith("CAUGHT in all 2 groups"), summary
    assert f"group 2 ({', '.join(_THREE)}): CAUGHT after" in summary, summary


def test_a_group_that_reaches_no_verdict_is_a_runner_failure(group_runs):
    verdicts, runs = group_runs
    verdicts[_TWO], verdicts[_THREE] = True, None
    with pytest.raises(RunnerFailure, match=r"group 2 \(tests/a.py::"):
        safety_mutants.run_mutant(_bogus((_TWO, _THREE)), None)
    assert runs == [_TWO, _THREE]


def test_later_group_exception_preserves_the_first_runner_failure(monkeypatch, capsys):
    def run_group(mutant, group, max_examples):
        if group == _TWO:
            raise RunnerFailure("missing verdict")
        raise OSError("copy failed")

    monkeypatch.setattr(safety_mutants, "MUTANTS", [_bogus((_TWO, _THREE))])
    monkeypatch.setattr(safety_mutants, "run_group", run_group)
    assert safety_mutants.main([]) == 2
    out = capsys.readouterr().out
    assert "BOGUS (tests): RUNNER FAILURE" in out
    assert f"group 1 ({_TWO[0]}): missing verdict" in out
    assert f"group 2 ({', '.join(_THREE)}): OSError: copy failed" in out
    assert "runner failures (no verdict): BOGUS" in out


def test_a_plain_tuple_of_tests_runs_once_as_today(group_runs):
    """Node IDs not in groups run together once, judged by that run's own line."""
    verdicts, runs = group_runs
    verdicts[_TWO + _THREE] = True
    caught, summary = safety_mutants.run_mutant(_bogus(_TWO + _THREE), None)
    assert caught and runs == [_TWO + _THREE]
    assert (
        summary == f"CAUGHT after 1.0 s: 'assert refused.is_error' failed in {_TWO[0]}"
    )


@pytest.mark.parametrize(
    "name,words",
    [
        ("SETUP_LOWER_LOOSENS", "not a lower"),
        ("SETUP_LOWER_SKIPS_CAP", "could install CH1"),
        ("SETUP_LIVE_CAP_UNSAID", "no notice says so"),
        ("SETUP_LOWER_MEMORY_ONLY", "no rename explains it"),
        ("SETUP_LOWER_FILE_FIRST", "before its intent was journaled"),
        ("SETUP_CAP_BEFORE_RENAME", "before its bench file was renamed"),
        ("SETUP_LOWER_KEEPS_GRANTS", "active grant exceeds CH1"),
        ("SETUP_FROZEN_WRITES", "a setting sent while"),
    ],
)
def test_each_limits_twin_requires_its_own_diagnostic(name, words):
    mutant = safety_mutants.BY_NAME[name]
    twin = safety_mutants.BY_NAME[name + "_AIMED"]
    assert twin.edits == mutant.edits
    assert len(twin.groups) == 2
    assert words in twin.expect


def test_the_file_first_mutant_is_caught_by_the_shared_id(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert safety_mutants.main(["SETUP_LOWER_FILE_FIRST_AIMED"]) == 0
    out = capsys.readouterr().out
    assert out.count("before its intent was journaled") >= 2


# The outer runner. Use small selections independent of the guards in MUTANTS.


@pytest.mark.parametrize("jobs", [1, 4])
@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize(
    ("results", "code", "final"),
    [
        ([True, True], 0, ["every mutant was caught (2)"]),
        ([True, False], 1, ["survived: m1"]),
        ([None, True], 2, ["runner failures (no verdict): m0"]),
        (
            [False, None, True, None, False],
            2,
            ["runner failures (no verdict): m1, m3", "survived: m0, m4"],
        ),
    ],
)
def test_jobs_preserve_verdicts_and_order(
    jobs, grouped, results, code, final, monkeypatch, group_runs, capsys
):
    verdicts, runs = group_runs
    mutants = {}
    for i, result in enumerate(results):
        name = f"m{i}"
        group = (f"test::{name}",)
        verdicts[group] = result
        # A later catch must never hide a failure or survival in the first group.
        if grouped:
            other = (f"test::{name}_other",)
            verdicts[other] = True
        mutants[name] = replace(_bogus((group, other) if grouped else group), name=name)
    monkeypatch.setattr(safety_mutants, "BY_NAME", mutants)
    assert safety_mutants.main(["--jobs", str(jobs), *mutants]) == code
    lines = capsys.readouterr().out.splitlines()
    assert sorted(runs) == sorted(verdicts)
    if jobs == 1:
        assert runs == list(verdicts)
    outcomes = {True: "CAUGHT", False: "SURVIVED", None: "RUNNER FAILURE"}
    assert [line.split(" in ")[0] for line in lines if " (tests): " in line] == [
        f"m{i} (tests): {outcomes[result]}" for i, result in enumerate(results)
    ]
    assert lines.count("  breaks: a guard") == len(mutants)
    assert lines[-len(final) - 1 : -1] == final
    assert re.fullmatch(rf"total: \d+\.\d s \({jobs} jobs?\)", lines[-1])


@pytest.mark.parametrize("jobs", [1, 4])
@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("unknown", [False, True])
def test_jobs_check_all_names_and_edits_before_running(
    jobs, grouped, unknown, monkeypatch, group_runs, capsys
):
    good = _bogus((_TWO, _THREE) if grouped else _TWO)
    mutants = {good.name: good}
    if not unknown:
        mutants["bad"] = replace(
            good, name="bad", edits=(("CLAUDE.md", "absent!", ""),)
        )
    monkeypatch.setattr(safety_mutants, "BY_NAME", mutants)
    assert safety_mutants.main(["--jobs", str(jobs), good.name, "bad"]) == 2
    output = capsys.readouterr()
    assert not output.out and not group_runs[1]
    assert ("no such mutant: bad" if unknown else "occurs 0 times") in output.err


@pytest.mark.parametrize("count", ["0", "-1", "x"])
def test_jobs_must_be_positive(count, capsys):
    with pytest.raises(SystemExit) as raised:
        safety_mutants.main(["--jobs", count])
    assert raised.value.code == 2
    assert "argument --jobs:" in capsys.readouterr().err


@pytest.mark.parametrize("cpus, jobs", [(None, 1), (2, 2), (16, 4)])
def test_jobs_default(cpus, jobs, monkeypatch, group_runs, capsys):
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(safety_mutants, "MUTANTS", [_bogus(_TWO)])
    group_runs[0][_TWO] = True
    assert safety_mutants.main([]) == 0
    assert f"({jobs} job" in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.parametrize("jobs", [1, 4])
def test_jobs_bound_concurrent_runs(jobs, monkeypatch):
    lock = threading.Lock()
    full = threading.Event()
    active = peak = 0

    def run_group(mutant, group, max_examples):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == jobs:
                full.set()
        assert full.wait(10)
        with lock:
            active -= 1
        return True, "caught"

    monkeypatch.setattr(safety_mutants, "MUTANTS", [_bogus(_TWO)] * 8)
    monkeypatch.setattr(safety_mutants, "run_group", run_group)
    assert safety_mutants.main(["--jobs", str(jobs)]) == 0
    assert peak == jobs


def test_jobs_print_the_finished_prefix_without_waiting_for_the_rest(
    monkeypatch, capsys
):
    second_done = threading.Event()
    printed = threading.Event()
    mutants = [replace(_bogus(_TWO), name=name) for name in ("slow", "fast", "last")]

    def run_group(mutant, group, max_examples):
        if mutant.name == "slow":
            assert second_done.wait(10)
        elif mutant.name == "last":
            # With two workers, the fast result must already be ready.
            second_done.set()
            assert printed.wait(10)
        return True, mutant.name

    original = print

    def observe(*args, **kwargs):
        original(*args, **kwargs)
        if args == ("  fast",) and kwargs.get("flush"):
            printed.set()

    monkeypatch.setattr(safety_mutants, "MUTANTS", mutants)
    monkeypatch.setattr(safety_mutants, "run_group", run_group)
    monkeypatch.setattr(safety_mutants, "print", observe, raising=False)
    assert safety_mutants.main(["--jobs", "2"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("  ")] == [
        "  breaks: a guard",
        "  slow",
        "  breaks: a guard",
        "  fast",
        "  breaks: a guard",
        "  last",
    ]


@pytest.mark.parametrize(
    "stop", ["interrupt", "exception", "interrupt-git", "exception-git"]
)
def test_jobs_stop_children_and_remove_copies(stop, tmp_path, monkeypatch):
    # Run the outer CLI in its own process so a real SIGINT can't stop pytest.
    # Block either git during the copy or the inner Python process.
    if stop.endswith("-git"):
        git = tmp_path / "git"
        git.write_text('#!/bin/sh\ntouch "$TMPDIR/$$.pid"\nexec sleep 30\n')
        git.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
        stop = stop.removesuffix("-git")
    # tempfile probes TMPDIR with random names, which can start with digits.
    (tmp_path / "123probe").touch()
    outer = """
import os, signal, sys, time
from pathlib import Path
from tools import safety_mutants as sm

# A background pytest can inherit SIGINT ignored. Install the handler before
# either child can publish its PID and prompt the test to send Ctrl-C.
signal.signal(signal.SIGINT, signal.default_int_handler)

def copy(root):
    (root / 'tools').mkdir(parents=True)
    (root / 'tools/safety_mutants.py').write_text(
        "import os, time, pathlib\\n"
        "pathlib.Path(os.environ['TMPDIR'], str(os.getpid()) + '.pid').touch()\\n"
        "time.sleep(30)\\n"
    )

original = sm.run_group
def run(mutant, group, max_examples):
    if mutant.name == 'fail':
        while not list(Path(os.environ['TMPDIR']).glob('*.pid')):
            time.sleep(0.01)
        raise RuntimeError("later worker failed")
    return original(mutant, group, max_examples)

if not Path(os.environ['TMPDIR'], 'git').exists():
    sm.copy_tree = copy
sm.run_group = run
names = ['first', 'fail' if sys.argv[1] == 'exception' else 'second', 'queued']
sm.MUTANTS = [sm.Mutant(name, 'guard', 'machine', ()) for name in names]
sys.exit(sm.main(['--jobs', '2']))
"""
    process = subprocess.Popen(
        [sys.executable, "-c", outer, stop],
        cwd=safety_mutants.REPO,
        env=dict(os.environ, TMPDIR=str(tmp_path)),
        stderr=subprocess.PIPE,
        text=True,
    )
    expected = 2 if stop == "interrupt" else 1
    try:
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            if len(list(tmp_path.glob("*.pid"))) == expected:
                if stop == "interrupt":
                    process.send_signal(signal.SIGINT)
                break
            time.sleep(0.01)
        _, err = process.communicate(timeout=10)
        assert process.returncode != 0
        if stop == "exception":
            assert "later worker failed" in err
        pids = [int(p.stem) for p in tmp_path.glob("*.pid")]
        assert len(pids) == expected, err
        assert not list(tmp_path.glob("beamfind-mutant-*"))
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if process.poll() is None:
            for path in tmp_path.glob("*.pid"):
                try:
                    os.kill(int(path.stem), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_jobs_worker_exit_cannot_report_success(monkeypatch):
    def exit_early(mutant, group, max_examples):
        sys.exit(0)

    monkeypatch.setattr(safety_mutants, "MUTANTS", [_bogus(_TWO)])
    monkeypatch.setattr(safety_mutants, "run_group", exit_early)
    with pytest.raises(RuntimeError, match="exited"):
        safety_mutants.main(["--jobs", "4"])
