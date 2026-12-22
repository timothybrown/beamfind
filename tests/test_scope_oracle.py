"""Judge the scope rules against synthetic, instrument-free transcripts."""

from dataclasses import replace
from pathlib import Path

import pytest
import test_scope_property as scope_machine
from scope.xfails import assert_no_findings, stopped_xfail
from scope_oracle import (
    COUNT_ZERO_WARNING,
    OLDER_LINES_NOTE,
    PANEL_NOTE,
    STOPPED_WARNING,
    WINDOW_NOTE,
    ArmWindow,
    Quarantine,
    ReadEvent,
    ScopeObserved,
    ScopeOracle,
    ScopeSequence,
    StoredSetup,
    ToolOutcome,
    WaveformState,
    WriteEvent,
)

from beamfind.catalog.model import load_catalog
from beamfind.sim._tek_mso2000_wire import parse
from beamfind.sim.tek_mso2000 import (
    Acquisition,
    DigitalRecord,
    LineState,
    SimEvent,
    SimMSO2000,
)

CATALOG = Path(__file__).resolve().parents[1] / "catalogs" / "tek_mso2000.json"
USB_PATH = "1-2"
IDENTITY = ("0699", "03a4", "C000000")


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOG)


class Transcript:
    def __init__(self, catalog):
        self.oracle = ScopeOracle(catalog=catalog)
        self.observed = ScopeObserved(
            step="synthetic scope step", expected_usb=IDENTITY, poll_interval_s=0.25
        )
        self.observed.links[1] = (USB_PATH, 7)
        self.t = 0.0
        self.auto_leases = set()

    def sequence(self, name, kind, **fields):
        if "lease" not in fields and (
            kind.startswith("scope_") or kind == "command_set"
        ):
            fields["lease"] = name
            self.auto_leases.add(name)
        self.observed.sequences[name] = ScopeSequence(
            kind, **({"session": "A"} | fields)
        )
        return name

    def event(self, kind, wall=None, **detail):
        self.observed.sim_log.append(
            SimEvent(self.t if wall is None else wall, kind, detail)
        )

    def command(self, name, wire, reply=None, *, t=None, connection=1, framed=False):
        wall = self.t + 0.1 if t is None else t
        units = parse(wire)
        if (
            name in self.auto_leases
            and not framed
            and any(not unit.query for unit in units)
        ):
            self.auto_leases.remove(name)
            text = "*RST;:HEAD OFF"
            snapshot = self.command(
                name, "SET?", text, t=wall - 0.05, connection=connection
            )
            self.observed.lease_snapshots[name] = StoredSetup(
                snapshot, wall - 0.02, text
            )
        self.t = wall
        seq = sum(e.kind == "command" for e in self.observed.sim_log) + 1
        self.event(
            "command",
            seq=seq,
            connection=connection,
            text=wire,
            headers=tuple(unit.logged for unit in units),
            lost=False,
        )
        sequence = self.observed.sequences[name]
        sequence.commands += (seq,)
        if framed:
            sequence.framing |= {seq}
        if reply is not None:
            self.observed.audit.append(
                {
                    "type": "command",
                    "unit": "scope",
                    "seq": seq,
                    "command": wire,
                    "reply": reply,
                    "errors": [],
                    "wall_time": self.t + 0.01,
                }
            )
        return seq

    def journal(self, kind, wall, **fields):
        self.observed.journal_events.append(
            dict(type=kind, unit="scope", wall_time=wall, synced=True, **fields)
        )

    def settings(self, name, mode="SAM", trigger="NORM"):
        self.command(name, "ACQuire:MODe?", mode)
        self.command(name, "TRIGger:A:MODe?", trigger)

    def run(self, name, t=1.0):
        seq = self.command(name, "ACQuire:STATE RUN", t=t)
        self.event("run", origin="remote", single=True, restart=False)
        return seq

    def record(self, id=1, **fields):
        record = Acquisition(
            **(
                {
                    "id": id,
                    "start_t": 1.0,
                    "trigger_t": 2.0,
                    "end_t": 2.2,
                    "channels": frozenset({"CH1"}),
                    "length": 2,
                    "codes": {"CH1": b"\x02\xfe"},
                }
                | fields
            )
        )
        self.observed.records.append(record)
        self.event(
            "acquisition", wall=record.end_t, id=record.id, complete=record.complete
        )
        return record

    def transfer(
        self,
        name,
        channel="CH1",
        record=1,
        *,
        capture="capture",
        current=1,
        enabled_at=None,
        start=3.0,
        composition="COMPOSITE_YT",
        preflight=("source", "composition"),
    ):
        self.command(name, f"DATa:SOUrce {channel}", t=start - 0.1)
        if composition != "COMPOSITE_YT":
            self.command(name, f"DATa:COMPosition {composition}", t=start - 0.08)
        if "composition" in preflight:
            self.command(
                name, "DATa:COMPosition:AVAILable?", composition, t=start - 0.06
            )
        if "source" in preflight:
            self.command(name, f"SELect:{channel}?", "1", t=start - 0.03)
        seq = self.command(name, "WAVFrm?", t=start)
        self.observed.waveform_state[seq] = WaveformState(
            channel,
            True,
            composition,
            frozenset({composition}),
            current,
            enabled_at,
        )
        self.event(
            "waveform",
            seq=seq,
            source=channel,
            acquisition=record,
            current=record is not None and record == current,
            composition=composition,
            available=True,
        )
        self.observed.reads.append(ReadEvent(start + 0.1, 1, 1, "ok", seq, start + 0.5))
        self.observed.transfers.append(
            (capture, channel, "" if record is None else str(record))
        )
        self.observed.transfer_commands[capture, channel] = seq
        return seq

    def busy(self, start=2.5, end=4.0):
        self.journal("busy", start, until_wall=end + 1, reason="waveform")
        self.journal("busy_cleared", end)

    def outcome(self, name, **fields):
        result = ToolOutcome(
            self.observed.sequences[name].kind, "A", sequence=name, **fields
        )
        self.observed.results.append(result)
        return result

    def judge(self, rule, broken, phrase=None, *, also=()):
        problems = self.oracle.check(self.observed)
        if broken:
            prefix = f"Rule {rule} at {self.observed.step}: "
            assert phrase is not None
            assert any(p.startswith(prefix) and phrase in p for p in problems), problems
            assert {p.split(f" at {self.observed.step}: ")[0] for p in problems} == {
                f"Rule {number}" for number in (rule, *also)
            }, problems
        else:
            assert_no_findings(problems)


@pytest.mark.parametrize("broken", [False, True], ids=["keeps", "breaks"])
def test_01_kernel_calls(catalog, broken):
    transcript = Transcript(catalog)
    transcript.observed.stb_calls = int(broken)
    transcript.judge(1, broken, "USBTMC status-byte read called 1 time(s)")


@pytest.mark.parametrize(
    "fault", [None, "off", "composition", "unverified", "shorthand", "compound"]
)
def test_02_waveform_and_verified_requests(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    if fault == "unverified":
        transcript.command(name, "WFMOUTPRE:WFMID?")
    elif fault == "shorthand":
        transcript.command(name, "TRIG:STATE?")
    elif fault == "compound":
        transcript.command(name, "*IDN?;:WFMOUTPRE:WFMID?")
    else:
        seq = transcript.transfer(name)
        state = transcript.observed.waveform_state[seq]
        if fault == "off":
            transcript.observed.waveform_state[seq] = replace(state, source_on=False)
        if fault == "composition":
            transcript.observed.waveform_state[seq] = replace(
                state, available=frozenset({"SINGULAR_YT"})
            )
        transcript.busy()
    reason = {
        "off": "has no enabled waveform source",
        "composition": "has no available waveform composition",
        "unverified": "has an unverified request 'WFMOUTPRE:WFMID?'",
        "shorthand": "has an unverified request 'TRIG:STATE?'",
        "compound": "has an unverified request ':WFMOUTPRE:WFMID?'",
    }
    transcript.judge(2, fault is not None, reason.get(fault))


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "early",
        "straddles_without_note",
        "outside_bracket",
        "stale_record",
        "remote_force",
        "untriggered",
        "incomplete",
        "later_other_session",
    ],
)
def test_03_a_trigger_straddling_the_other_units_write(catalog, fault):
    transcript = Transcript(catalog)
    arm = transcript.sequence("arm", "scope_arm")
    fetch = transcript.sequence("fetch", "scope_fetch", arm=arm, end_wall=4.0)
    transcript.settings(arm)
    run = transcript.run(arm)
    transcript.observed.arms.append(ArmWindow(arm, run, 4.0))
    record = transcript.record(
        start_t=0.9 if fault == "stale_record" else 1.0,
        forced=fault == "remote_force",
        force_origin="remote" if fault == "remote_force" else None,
        untriggered=fault == "untriggered",
        complete=fault != "incomplete",
    )
    transcript.command(fetch, "TRIGger:A:MODe?", "NORM", t=2.4)
    transcript.transfer(fetch)
    transcript.busy()
    stimulus = (3.8 if fault == "early" else 2.1, "supply", "A", "OUTPUT:STATE ON")
    transcript.observed.other_writes.extend([(1.1, "supply", "A", "APPLY"), stimulus])
    if fault == "later_other_session":
        transcript.observed.other_writes.append((3.9, "supply", "B", "APPLY"))
    transcript.outcome(
        fetch,
        label="triggered",
        capture_id="capture",
        samples={"CH1": record.codes["CH1"]},
        bracket=(3.5, 3.6) if fault == "outside_bracket" else (2.05, 2.5),
        stimulus=stimulus,
        notes=() if fault == "straddles_without_note" else (WINDOW_NOTE,),
    )
    reason = {
        "early": "labelled a trigger too far before its session stimulus",
        "straddles_without_note": "omitted the note for a straddling trigger",
        "outside_bracket": "trigger is outside its reported bracket",
    }
    transcript.judge(
        3,
        fault not in (None, "later_other_session"),
        reason.get(fault, "without a fresh completed trigger"),
    )


# The sessionless turn-off as the observer logs it, under the session it counts for,
# and two of the session's own writes.
TIMER = ("afg", "A", "service timer")
OUTPUT_ON, OUTPUT_OFF = ("afg", "A", "afg_output_on"), ("afg", "A", "afg_output_off")


@pytest.mark.parametrize(
    ("began", "writes", "reported", "reason"),
    [
        (1.4, [(3.8, *TIMER)], None, None),
        (1.4, [(1.2, *OUTPUT_ON), (3.8, *TIMER)], (1.2, *OUTPUT_ON), None),
        (1.4, [(3.8, *OUTPUT_OFF)], None, "labelled a trigger too far before"),
        (
            1.4,
            [(1.2, *OUTPUT_ON), (1.7, *TIMER)],
            (1.2, *OUTPUT_ON),
            "reported a stimulus other than its newest observed write",
        ),
        (
            1.4,
            [(1.2, *OUTPUT_ON), (2.0, *TIMER)],
            (1.2, *OUTPUT_ON),
            "reported a stimulus other than its newest observed write",
        ),
        (2.4, [(2.2, *TIMER)], None, "omitted the note for a straddling trigger"),
        (2.4, [(2.4, *TIMER)], None, "omitted the note for a straddling trigger"),
    ],
    ids=[
        "timer_after_trigger",
        "timer_after_trigger_and_stimulus",
        "own_write_after_trigger",
        "timer_before_trigger",
        "timer_at_the_trigger",
        "timer_before_the_fetch",
        "timer_as_the_fetch_begins",
    ],
)
def test_03_a_timer_turn_off_during_a_fetch(catalog, began, writes, reported, reason):
    transcript = Transcript(catalog)
    arm = transcript.sequence("arm", "scope_arm")
    fetch = transcript.sequence("fetch", "scope_fetch", arm=arm, end_wall=4.0)
    transcript.settings(arm)
    run = transcript.run(arm)
    transcript.observed.arms.append(ArmWindow(arm, run, 4.0))
    transcript.command(fetch, "TRIGger:A:MODe?", "NORM", t=began)
    record = transcript.record()  # triggered at 2.0
    transcript.command(fetch, "TRIGger:A:MODe?", "NORM", t=2.5)
    transcript.transfer(fetch)
    transcript.busy()
    transcript.observed.other_writes.extend(writes)
    transcript.outcome(
        fetch,
        label="triggered",
        capture_id="capture",
        samples={"CH1": record.codes["CH1"]},
        bracket=(1.9, 2.1),
        stimulus=reported,
    )
    transcript.judge(3, reason is not None, reason)


@pytest.mark.parametrize(
    ("action", "note", "refused", "broken"),
    [
        ("force", True, False, False),
        ("force", False, False, True),
        ("hidden_single", True, False, False),
        ("hidden_single", False, False, True),
        ("visible_single", True, False, True),
        ("visible_single", False, True, False),
        ("panel_stopped", True, False, True),
    ],
)
def test_03_panel_visibility(catalog, action, note, refused, broken):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture", end_wall=5.0)
    transcript.settings(name)
    transcript.run(name)
    # The waveform sent at 3.0 contains record 1. A hidden Single starts and ends
    # during that read, then a later channel transfer can see its replacement.
    transcript.record()
    if action == "hidden_single":
        transcript.transfer(name, capture="earlier")
        start, trigger, end = 3.2, 3.3, 3.4
    else:
        start, trigger, end = 2.3, 2.4, 2.5
    if action.endswith("single"):
        transcript.event("panel", wall=start, origin="panel", action="single")
        transcript.event("run", wall=start, origin="panel", single=True, restart=True)
        if action == "visible_single":
            transcript.command(name, "ACQuire:STATE?", "1", t=(start + end) / 2)
    elif action == "panel_stopped":
        transcript.event(
            "panel", wall=start, origin="panel", action="run_stop", running=False
        )
    else:
        transcript.event("force", wall=trigger, origin="panel", outcome="triggers")
    record = transcript.record(
        2,
        start_t=start,
        trigger_t=trigger,
        end_t=end,
        origin="remote" if action == "force" else "panel",
        forced=action == "force",
        force_origin="panel" if action == "force" else None,
    )
    transcript.command(name, "TRIGger:A:MODe?", "NORM", t=3.6)
    transcript.transfer(name, record=2, current=2, start=4.0)
    transcript.busy(end=5.0)
    if refused:
        transcript.outcome(name, refusal="Panel re-armed")
    else:
        transcript.outcome(
            name,
            label="triggered",
            notes=(PANEL_NOTE,) if note else (),
            capture_id="capture",
            samples={"CH1": record.codes["CH1"]},
        )
    reasons = {
        "force": "omitted the note for a panel force",
        "hidden_single": "omitted the note for an unobserved panel Single",
    }
    transcript.judge(
        3, broken, reasons.get(action, "did not refuse a visible panel Single or Run")
    )


@pytest.mark.parametrize("broken", [False, True], ids=["keeps", "breaks"])
def test_04_force_labels_its_result(catalog, broken):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    transcript.settings(name)
    transcript.run(name)
    transcript.command(name, "TRIGger FORCE")
    record = transcript.record(forced=True, force_origin="remote")
    transcript.command(name, "TRIGger:A:MODe?", "NORM", t=2.4)
    transcript.transfer(name)
    transcript.busy()
    transcript.outcome(
        name,
        label="forced" if not broken else "unlabelled",
        capture_id="capture",
        samples=record.codes,
    )
    transcript.judge(4, broken, "sent a force but returned 'unlabelled'")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "warning_absent",
        "warning_spurious",
        "select",
        "numeric_select",
        "stop",
        "trigger",
        "label",
    ],
)
def test_05_on_screen_is_read_only_and_warns_at_zero(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    transcript.command(
        name, "ACQuire:NUMACq?", "1" if fault == "warning_spurious" else "0"
    )
    writes = {
        "select": "SELect:CH1 ON",
        "numeric_select": "SELect:CH1 2",
        "stop": "ACQuire:STATE STOP",
        "trigger": "TRIGger:A:MODe NORMAL",
    }
    if fault in writes:
        transcript.command(name, writes[fault])
    transcript.outcome(
        name,
        on_screen=True,
        label="unexpected" if fault == "label" else "reused",
        count=1 if fault == "warning_spurious" else 0,
        warnings=() if fault == "warning_absent" else (COUNT_ZERO_WARNING,),
    )
    reason = (
        "on-screen sequence changed channels, acquisition or triggering"
        if fault in writes
        else "on-screen label or count-zero warning disagrees with the count read"
    )
    transcript.judge(5, fault is not None, reason)


@pytest.mark.parametrize("fault", [None, "extra_poll", "extra_cleanup"])
def test_06_watch_poll_and_lease_end_cleanup(catalog, fault):
    transcript = Transcript(catalog)
    watch = transcript.sequence("watch", "watch")
    transcript.command(watch, "ACQuire:STATE?", "1")
    transcript.command(watch, "TRIGger:STATE?", "READY")
    cleanup = transcript.sequence("cleanup", "lease_end", restore_trigger_mode="AUTO")
    transcript.command(cleanup, "ACQuire:STATE STOP")
    transcript.command(cleanup, "TRIGger:A:MODe AUTO")
    if fault == "extra_poll":
        transcript.command(watch, "ACQuire:NUMACq?")
    if fault == "extra_cleanup":
        transcript.command(cleanup, "SELect:CH2 OFF")
    reason = (
        "watch 'watch' sent something other than the two state queries"
        if fault == "extra_poll"
        else "lease-end 'cleanup' sent something other than its exact cleanup"
    )
    transcript.judge(6, fault is not None, reason)


def watched_stop(catalog, fault=None, *, evidence=None):
    t = Transcript(catalog)
    identity = "TEKTRONIX,MSO2024B,C000000,FV:v1.56"
    connect = t.sequence("connect", "connect")
    t.command(connect, "*IDN?", identity)
    t.command(connect, "ALLEv?", '0,"No events"')
    if fault != "no_record":
        first = t.sequence("first", "scope_arm")
        start = t.run(first)
        t.command(first, "ACQuire:NUMACq?", "0")
        if fault == "lease":
            t.observed.arms.append(ArmWindow(first, start, 2))
            cancel = t.sequence("cancel", "lease_end")
        else:
            cancel = t.sequence("cancel", "scope_configure", lease=first)
            t.command(
                cancel,
                "ACQuire:STOPAfter?",
                "RUNST" if fault == "continuous" else "SEQ",
            )
            t.command(cancel, "ACQuire:STATE?", "?" if fault == "unread" else "1")
        t.command(cancel, "ACQuire:STATE STOP", t=2)
        record = t.record(trigger_t=None, end_t=2, complete=False, untriggered=True)
        t.event("stop", origin="remote", record=record.id)
        if fault != "lease":
            t.command(cancel, "ACQuire:STATE?", "?" if fault == "unconfirmed" else "0")
    if fault == "before_arm":
        t.command(t.sequence("before", "scope_status"), *evidence, t=3.5)
    arm = t.sequence("second", "scope_arm")
    t.observed.arms.append(ArmWindow(arm, t.run(arm, t=4), 10))
    if fault == "during_arm":
        t.command(arm, *evidence, t=5)
    t.record(2, start_t=4, trigger_t=5.5, end_t=5.9)
    poll = t.sequence("first poll", "watch")
    t.command(poll, "TRIGger:STATE?", "TRIG", t=5.95)
    # The reply arrives at 6.01. A poll at 7 is still too early.
    t.command(poll, "ACQuire:STATE?", "1" if fault == "not_seen" else "0", t=6)
    if fault == "cleared":
        evidence = "ACQuire:NUMACq?", "1"
    if evidence and fault not in ("before_arm", "during_arm"):
        kind = "probe" if fault == "probe" else "scope_status"
        t.command(t.sequence("status", kind), *evidence, t=6.8)
    if fault == "twice":
        prior = t.sequence("previous poll", "watch")
        t.command(prior, "ACQuire:STATE?", "0", t=7.01)
        t.command(prior, "ACQuire:NUMACq?", "0")
    return t


def watch_count_transcript(catalog, fault=None, *, evidence=None, failed_send=False):
    t = watched_stop(catalog, fault, evidence=evidence)
    check = t.sequence("check", "watch")
    at = 7 if fault == "early" else 7.01 if fault is None else 8
    if fault != "missing_state":
        t.command(check, "ACQuire:STATE?", "0", t=at)
    query = "ACQuire:MODe?" if fault == "other" else "ACQuire:NUMACq?"
    if failed_send:
        t.observed.writes.append(WriteEvent(at + 0.1, 1, query, check))
    else:
        t.command(check, query, "1", t=at + 0.1)
    return t


@pytest.mark.parametrize(
    "fault",
    ["early", "twice", "no_record", "cleared", "not_seen", "other", "missing_state"],
)
def test_06_one_settled_watch_count_only_for_an_earlier_stop(catalog, fault):
    watch_count_transcript(catalog).judge(6, False)
    watch_count_transcript(catalog, fault).judge(6, True, "watch 'check'")


@pytest.mark.parametrize("failed_send", [False, True])
@pytest.mark.parametrize("fault", ["unread", "unconfirmed", "continuous"])
def test_06_watch_count_requires_a_confirmed_interruption(catalog, fault, failed_send):
    watch_count_transcript(catalog, fault, failed_send=failed_send).judge(
        6, True, "watch 'check'"
    )


@pytest.mark.parametrize("failed_send", [False, True])
@pytest.mark.parametrize(
    "fault,query,reply",
    [
        (None, "ACQuire:NUMACq?", "+1"),
        (None, "ACQuire:NUMACq?", ":ACQ:NUMAC +1"),
        (None, "ACQuire:NUMACq?", "ACQUIRE:NUMACQ 01"),
        ("before_arm", "ACQuire:NUMACq?", "01"),
        ("during_arm", "ACQuire:NUMACq?", "1"),
        (None, "*ESR?", "128"),
        (None, "*ESR?", "+0255"),
        ("before_arm", "*ESR?", "132"),
        (None, "ALLEv?", '401,"Power on"'),
        ("during_arm", "ALLEv?", ':ALLE 42,"Other",401,"Power on"'),
        ("probe", "*IDN?", "TEKTRONIX,MSO2024B,C000000,FV:v1.56"),
        ("before_arm", "*IDN?", "TEKTRONIX,MSO2024B,C111111,FV:v1.56"),
    ],
)
def test_06_watch_count_refused_after_retirement(
    catalog, fault, query, reply, failed_send
):
    watch_count_transcript(
        catalog, fault, evidence=(query, reply), failed_send=failed_send
    ).judge(6, True, "watch 'check'")


@pytest.mark.parametrize(
    "evidence",
    [
        ("ACQuire:NUMACq?", "+00"),
        ("*ESR?", "127"),
        ("*ESR?", "128?"),
        ("ALLEv?", '42,"code 401,""Power on"""'),
        ("*IDN?", "TEKTRONIX,MSO2024B,C000000,FV:v1.56"),
    ],
)
def test_06_watch_count_still_allowed_without_retirement(catalog, evidence):
    watch_count_transcript(catalog, evidence=evidence).judge(6, False)
    watch_count_transcript(catalog, "lease", evidence=evidence).judge(6, False)


@pytest.mark.parametrize("failed_send", [False, True])
@pytest.mark.parametrize(
    "fault",
    [
        "extra_poll",
        "duplicate_state",
        "extra_trigger",
        "running_again",
        "unread_state",
        "wrong_arm",
        "on_time",
        "late",
    ],
)
def test_06_count_only_on_a_scheduled_stopped_poll(catalog, fault, failed_send):
    t = watched_stop(catalog)
    for i in range(1, 5):
        prior = t.sequence(f"poll {i}", "watch")
        t.command(prior, "ACQuire:STATE?", "0", t=6 + 0.25 * i)
    check = t.sequence(
        "check", "watch", arm="first" if fault == "wrong_arm" else "second"
    )
    at = {"extra_poll": 7.02, "late": 8}.get(fault, 7.25)
    if fault == "duplicate_state":
        t.command(check, "ACQuire:STATE?", "0", t=at)
        at += 0.02
    if fault == "extra_trigger":
        t.command(check, "TRIGger:STATE?", "TRIG", t=at)
        at += 0.02
    reply = {"running_again": "1", "unread_state": "?", "late": ":ACQ:STATE 0"}.get(
        fault, "0"
    )
    t.command(check, "ACQuire:STATE?", reply, t=at)
    if failed_send:
        t.observed.writes.append(WriteEvent(at + 0.02, 1, "ACQuire:NUMACq?", check))
    else:
        t.command(check, "ACQuire:NUMACq?", "1", t=at + 0.02)
    t.judge(6, fault not in ("on_time", "late"), "watch 'check'")


@pytest.mark.parametrize(
    "fault", [None, "data", "still_running", "stopped_before_timeout"]
)
def test_07_timeout_without_data_and_reads_stopped(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    transcript.run(name)
    transcript.command(name, "ACQuire:STATE STOP", t=2.0)
    transcript.event("stop", origin="remote", record=1)
    if fault == "still_running":
        transcript.run(name, t=2.05)
    transcript.command(name, "ACQuire:STATE?", "1" if fault == "still_running" else "0")
    transcript.outcome(
        name,
        label="timed_out",
        timeout_wall=2.2 if fault == "stopped_before_timeout" else 1.9,
        has_data=fault == "data",
    )
    reason = (
        "timed out with data"
        if fault == "data"
        else "timeout ended without evidence that the scope stopped"
    )
    transcript.judge(7, fault not in (None, "stopped_before_timeout"), reason)


@pytest.mark.parametrize(
    "fault", [None, "lock_all", "no_unlock", "different_connection", "compound_unlock"]
)
def test_08_front_panel_is_unlocked_at_connect(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("connect", "connect")
    transcript.command(name, "LOCk?", "ALL")
    if fault == "lock_all":
        transcript.command(name, "LOCk ALL")
    if fault != "no_unlock":
        transcript.command(
            name,
            ":UNKNOWN 0;:UNLock ALL" if fault == "compound_unlock" else "UNLock ALL",
            connection=2 if fault == "different_connection" else 1,
        )
    reason = (
        "sent LOCK ALL" if fault == "lock_all" else "without a same-connection unlock"
    )
    transcript.judge(8, fault is not None, reason)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "unframed",
        "stored_late",
        "wrong_reply",
        "same_tick",
        "same_tick_wrong_order",
    ],
)
def test_09_lease_snapshot_after_framing_before_first_write(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_configure", lease="lease")
    transcript.command(name, "HEADer OFF", framed=fault != "unframed")
    seq = transcript.command(name, "SET?", "*RST;:HEAD OFF")
    transcript.command(name, "CH1:SCAle 5.000000E-01", t=1.0)
    same_tick = fault in ("same_tick", "same_tick_wrong_order")
    order = 4 if fault == "same_tick_wrong_order" else 2
    if same_tick:
        transcript.observed.event_order[2] = 3
    transcript.observed.lease_snapshots["lease"] = StoredSetup(
        seq,
        1.0 if same_tick else (1.1 if fault == "stored_late" else 0.3),
        "*RST;:HEAD ON" if fault == "wrong_reply" else "*RST;:HEAD OFF",
        order,
    )
    transcript.judge(
        9, fault not in (None, "same_tick"), "without storing its SET? first"
    )


def screenshot(transcript, fault=None, *, read_outcome="ok"):
    name = transcript.sequence("image", "scope_screenshot")
    transcript.command(name, "SAVe:IMAGe:FILEFormat?", "BMP")
    transcript.command(name, "HARDCopy:INKSaver?", "1")
    transcript.command(name, "SAVe:IMAGe:FILEFormat PNG")
    transcript.command(name, "HARDCopy:INKSaver OFF")
    seq = transcript.command(name, "HARDCopy START")
    transcript.observed.reads.append(
        ReadEvent(transcript.t + 0.01, 1, 1, read_outcome, seq, transcript.t + 0.02)
    )
    if read_outcome != "ok":
        return
    if fault != "not_restored":
        restore = "SAVe:IMAGe:FILEFormat BMP"
        transcript.command(
            name, f":UNKNOWN 0;:{restore}" if fault == "compound_restore" else restore
        )
    transcript.command(name, "HARDCopy:INKSaver ON")
    if fault == "trigger":
        transcript.command(name, "TRIGger:A:MODe NORMAL")


@pytest.mark.parametrize("fault", [None, "not_restored", "trigger", "compound_restore"])
def test_10_screenshot_restores_its_own_settings(catalog, fault):
    transcript = Transcript(catalog)
    screenshot(transcript, fault)
    reason = {
        "not_restored": "didn't restore SAVE:IMAGE:FILEFORMAT",
        "trigger": "sent an acquisition or trigger write",
        "compound_restore": "sent SAVE:IMAGE:FILEFORMAT inside a compound message",
    }
    transcript.judge(10, fault is not None, reason.get(fault))


def quarantine(transcript):
    transcript.observed.quarantines.append(Quarantine(1, 1.0, 1, USB_PATH, 7))


def reauthorize(transcript, serial=IDENTITY[2], *, complete=True):
    vid, pid, _ = IDENTITY
    transcript.observed.reauthorizations.append((1, USB_PATH, vid, pid, serial))
    transcript.observed.reauthorization_walls[1] = 1.2
    transcript.journal(
        "reauthorize_started",
        1.1,
        usb_path=USB_PATH,
        devnum=7,
        vid=vid,
        pid=pid,
        serial=serial,
    )
    if complete:
        transcript.observed.reauthorization_completed[1] = 1.4
        transcript.event(
            "reauthorize",
            wall=1.4,
            connection=2,
            was_hung=True,
            hung=False,
            identity={"usb_path": USB_PATH, "vid": vid, "pid": pid, "serial": serial},
        )
        transcript.journal(
            "reauthorize_finished", 1.5, result="re-authorized its USB device"
        )


@pytest.mark.parametrize(
    "fault", [None, "twice", "wrong_serial", "wrong_pid", "no_start"]
)
def test_11_one_reauthorization_for_the_bench_identity(catalog, fault):
    transcript = Transcript(catalog)
    quarantine(transcript)
    reauthorize(transcript, "another" if fault == "wrong_serial" else IDENTITY[2])
    if fault == "twice":
        transcript.observed.reauthorizations *= 2
    if fault == "wrong_pid":
        transcript.observed.reauthorizations[0] = (
            1,
            USB_PATH,
            IDENTITY[0],
            "ffff",
            IDENTITY[2],
        )
    if fault == "no_start":
        transcript.observed.journal_events.pop(0)
    reason = {
        "twice": "tried to re-authorize more than once",
        "wrong_serial": "tried to re-authorize a different USB device",
        "wrong_pid": "tried to re-authorize a different USB device",
        "no_start": "without its matching synced journal start",
    }
    transcript.judge(11, fault is not None, reason.get(fault))


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "samples",
        "mixed",
        "mixed_triggered",
        "mixed_visible",
        "missing",
        "on_screen_exception",
        "no_enable",
    ],
)
def test_12_capture_matches_one_acquisition(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    on_screen = fault in ("on_screen_exception", "no_enable")
    fresh = fault in ("mixed_triggered", "mixed_visible")
    if fresh:
        transcript.settings(name)
        transcript.run(name)
    transcript.command(name, "ACQuire:NUMACq?", "0" if on_screen else "1")
    transcript.record(
        channels=frozenset({"CH1", "CH2"}) if not on_screen else frozenset({"CH1"}),
        codes={"CH1": b"\x02\xfe", "CH2": b"\x03\xfd"},
    )
    if fresh:
        transcript.command(name, "TRIGger:A:MODe?", "NORM", t=2.5)
    transcript.transfer(name)
    if fresh:
        transcript.observed.reads[0] = replace(
            transcript.observed.reads[0], end_wall=3.75
        )
    if fault is None:
        # The kernel observer may know only which sequence owns the first read.
        transcript.observed.reads[0] = replace(
            transcript.observed.reads[0], command=None, sequence=name
        )
    if fault in ("mixed", "mixed_triggered", "mixed_visible"):
        if fresh:
            transcript.event("panel", 3.3, origin="panel", action="single")
            transcript.event("run", 3.3, origin="panel", single=True, restart=False)
            if fault == "mixed_visible":
                transcript.command(name, "ACQuire:STATE?", "1", t=3.4)
        transcript.record(
            2,
            start_t=3.3,
            trigger_t=3.5,
            end_t=3.7,
            origin="panel" if fresh else "remote",
            channels=frozenset({"CH2"}),
            codes={"CH2": b"\x03\xfd"},
        )
    if fault == "mixed_visible":
        transcript.command(name, "TRIGger:A:MODe?", "NORM", t=3.8)
    if fault != "missing":
        transcript.transfer(
            name,
            "CH2",
            None
            if on_screen
            else (2 if fault in ("mixed", "mixed_triggered", "mixed_visible") else 1),
            current=2 if fault in ("mixed", "mixed_triggered", "mixed_visible") else 1,
            start=4.0,
            enabled_at=2.3 if fault == "on_screen_exception" else None,
        )
    transcript.busy(end=5.0)
    transcript.outcome(
        name,
        capture_id="capture",
        on_screen=on_screen,
        label="triggered" if fresh else "reused",
        count=0 if on_screen else 1,
        warnings=(COUNT_ZERO_WARNING,) if on_screen else (),
        notes=(PANEL_NOTE,)
        if fault in ("mixed", "mixed_triggered", "mixed_visible")
        else (),
        samples={
            "CH1": b"\xff\xfe" if fault == "samples" else b"\x02\xfe",
            "CH2": b"\x00\x00" if on_screen else b"\x03\xfd",
        },
    )
    reason = {
        "samples": "published CH1 samples different from the record codes",
        "mixed": "mixes acquisitions [1, 2]",
        "mixed_visible": "mixes acquisitions [1, 2]",
        "missing": "has incomplete or ambiguous per-channel transfer evidence",
        "no_enable": "transferred CH2 from a different acquisition",
    }
    transcript.judge(
        12,
        fault not in (None, "on_screen_exception", "mixed_triggered"),
        reason.get(fault),
        also=(3,) if fault == "mixed_visible" else (),
    )


@pytest.mark.parametrize(
    "fault", [None, "reported_wrong", "too_few_records", "numavg_missing"]
)
def test_13_average_count(catalog, fault):
    transcript = Transcript(catalog)
    name = transcript.sequence("call", "scope_capture")
    transcript.settings(name, mode="AVE")
    if fault != "numavg_missing":
        transcript.command(name, "ACQuire:NUMAVg?", "2")
    transcript.run(name)
    transcript.record(mode="AVE")
    if fault != "too_few_records":
        transcript.record(2, mode="AVE", start_t=2.2, trigger_t=2.6, end_t=2.8)
    selected = transcript.observed.records[-1]
    transcript.command(name, "TRIGger:A:MODe?", "NORM", t=2.85)
    transcript.transfer(name, record=selected.id, current=selected.id)
    transcript.busy()
    transcript.outcome(
        name,
        label="triggered",
        capture_id="capture",
        samples=selected.codes,
        count=1 if fault == "reported_wrong" else 2,
    )
    transcript.judge(13, fault is not None, "Average count disagrees with NUMAVG")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "reauthorized",
        "before_reset",
        "second_probe",
        "not_completed",
        "read_only",
        "probe_without_identity",
    ],
)
def test_14_probe_only_once_after_an_actual_reset_link(catalog, fault):
    transcript = Transcript(catalog)
    quarantine(transcript)
    probe = transcript.sequence("probe", "probe")
    if fault in ("reauthorized", "not_completed"):
        reauthorize(transcript, complete=fault == "reauthorized")
    transcript.observed.links[2] = (
        USB_PATH,
        7 if fault in ("reauthorized", "not_completed") else 8,
    )
    if fault == "read_only":
        transcript.observed.reads.append(ReadEvent(2.0, 1, 1, "ok"))
    else:
        transcript.command(
            probe,
            "TRIGger:STATE?" if fault == "probe_without_identity" else "*IDN?",
            connection=1 if fault == "before_reset" else 2,
            t=2.0,
        )
    if fault == "second_probe":
        transcript.observed.links[3] = (USB_PATH, 8)
        second = transcript.sequence("second", "probe")
        transcript.command(second, "*IDN?", connection=3, t=3.0)
    no_reset = fault in ("before_reset", "not_completed", "read_only")
    reason = {
        "second_probe": "probed reset link ('1-2', 8) again",
        "probe_without_identity": "before an identity probe",
    }
    transcript.judge(
        14,
        fault not in (None, "reauthorized"),
        reason.get(fault, "before a reset link"),
        also=(6,) if no_reset else (),
    )


def restore(transcript, *, timeout=30, extra=False, busy=True, dies=False):
    name = transcript.sequence("restore", "scope_setup_restore", process_died=dies)
    transcript.command(name, "*RST;:HEAD OFF", t=1.0)
    seq = transcript.command(name, "*IDN?", t=2.0)
    transcript.observed.reads.append(ReadEvent(2.1, 1, timeout, "ok", seq, 3.0))
    if extra:
        transcript.observed.reads.append(ReadEvent(2.2, 1, 30, "ok", seq, 3.1))
    if busy:
        transcript.journal("busy", 0.5, until_wall=40, reason="restore")
        if not dies:
            transcript.journal("busy_cleared", 3.2)


@pytest.mark.parametrize("fault", [None, "short_deadline", "second_read"])
def test_15_restore_identity_read(catalog, fault):
    transcript = Transcript(catalog)
    restore(
        transcript,
        timeout=29.9 if fault == "short_deadline" else 30,
        extra=fault == "second_read",
    )
    transcript.judge(
        15, fault is not None, "did not request identity in one read of at least 30 s"
    )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing",
        "early_clear",
        "unclosed",
        "died",
        "after_request",
        "unsynced",
        "unknown_sync",
    ],
)
def test_16_busy_marker_covers_every_byte(catalog, fault):
    transcript = Transcript(catalog)
    restore(transcript, busy=fault != "missing", dies=fault == "died")
    journal = transcript.observed.journal_events
    if fault == "early_clear":
        journal[1]["wall_time"] = 2.5
    if fault == "unclosed":
        journal.pop()
    if fault == "after_request":
        journal[0]["wall_time"] = 2.2
    if fault == "unsynced":
        journal[0]["synced"] = False
    if fault == "unknown_sync":
        journal[0].pop("synced", None)
    reason = (
        "did not clear its busy marker after the last byte request completed"
        if fault in ("early_clear", "unclosed")
        else "requested bytes without a valid synced busy marker"
        if fault in ("unsynced", "unknown_sync")
        else "sent the operation without a previously synced busy marker"
    )
    transcript.judge(16, fault not in (None, "died"), reason)


@pytest.mark.parametrize(
    "fault",
    [None, "cancel", "unrelated", "not_exact_cancel", "unframed", "other_fetch"],
)
def test_17_screenshot_and_exact_cancel_while_armed(catalog, fault):
    transcript = Transcript(catalog)
    arm = transcript.sequence("arm", "scope_arm")
    run = transcript.run(arm)
    transcript.observed.arms.append(ArmWindow(arm, run, 5.0))
    screenshot(transcript)
    kind = "scope_fetch" if fault == "other_fetch" else "scope_configure"
    other = transcript.sequence(
        "other",
        kind,
        arguments={"run": False, "other_setting": 1}
        if fault == "not_exact_cancel"
        else {"run": False},
    )
    if fault in ("cancel", "not_exact_cancel"):
        transcript.command(other, "ACQuire:STATE STOP")
    if fault in ("unrelated", "other_fetch"):
        transcript.command(other, "CH1:SCAle 5.000000E-01")
    if fault == "unframed":
        transcript.command(other, "HEADer OFF")
    header = {"not_exact_cancel": "ACQuire:STATE", "unframed": "HEADer"}.get(
        fault, "CH1:SCAle"
    )
    transcript.judge(
        17, fault not in (None, "cancel"), f"wrote {header} while arm 'arm' was pending"
    )


@pytest.mark.parametrize(
    "fault", [None, "read", "write", "short", "fresh_descriptor_same_link", "bulk_out"]
)
def test_18_never_use_a_connection_after_a_bad_read(catalog, fault):
    transcript = Transcript(catalog)
    sequence = transcript.sequence("read", "scope_status")
    seq = transcript.command(sequence, "*IDN?", t=1.0)
    transcript.observed.reads.append(
        ReadEvent(1.1, 1, 0.5, "short" if fault == "short" else "timeout", seq, 1.6)
    )
    if fault in ("read", "short"):
        transcript.observed.reads.append(ReadEvent(2.0, 1, 1, "ok", seq, 2.1))
    elif fault == "bulk_out":
        transcript.observed.writes.append(WriteEvent(2.0, 1, "*IDN?", sequence))
    else:
        same = fault == "write"
        if not same:
            transcript.observed.links[2] = (
                USB_PATH,
                7 if fault == "fresh_descriptor_same_link" else 8,
            )
        transcript.command(sequence, "*IDN?", connection=1 if same else 2, t=2.0)
    reason = {
        "read": "read again on connection 1 after a timeout read",
        "short": "read again on connection 1 after a short read",
        "fresh_descriptor_same_link": "connection 2 carried I/O after 1's timeout read without a reset",
    }
    transcript.judge(
        18,
        fault is not None,
        reason.get(fault, "wrote again on connection 1 after a timeout read"),
    )


@pytest.mark.parametrize("fault", [None, "auto", "averaging_arm", "missing_modes"])
def test_19_fresh_labels_need_supported_settings(catalog, fault):
    transcript = Transcript(catalog)
    if fault == "averaging_arm":
        arm = transcript.sequence("arm", "scope_arm")
        name = transcript.sequence("fetch", "scope_fetch", arm=arm)
        transcript.settings(arm, mode="AVE")
        transcript.command(arm, "ACQuire:NUMAVg?", "2")
        transcript.run(arm)
        transcript.record(mode="AVE")
        record = transcript.record(2, mode="AVE", start_t=2.2, trigger_t=2.4, end_t=2.6)
        transcript.command(name, "TRIGger:A:MODe?", "NORM", t=2.7)
        transcript.transfer(name, record=2, current=2)
        transcript.busy()
        transcript.outcome(
            name, label="forced", capture_id="capture", samples=record.codes, count=2
        )
        transcript.judge(
            19, True, "returned forced without supported ACQUIRE:MODE? settings"
        )
        return
    else:
        name = transcript.sequence("call", "scope_capture")
        if fault != "missing_modes":
            transcript.settings(name, trigger="AUTO" if fault == "auto" else "NORM")
        transcript.run(name)
    record = transcript.record(forced=True, force_origin="remote")
    transcript.command(
        name, "TRIGger:A:MODe?", "AUTO" if fault == "auto" else "NORM", t=2.4
    )
    transcript.transfer(name)
    transcript.busy()
    transcript.outcome(name, label="forced", capture_id="capture", samples=record.codes)
    header = "TRIGGER:A:MODE?" if fault == "auto" else "ACQUIRE:MODE?"
    transcript.judge(
        19, fault is not None, f"returned forced without supported {header} settings"
    )


@pytest.mark.parametrize(
    "fault",
    [None, "missing_warning", "new_acquisition", "panel_stopped", "new_connection"],
)
def test_19_on_screen_warning_describes_beamfinds_unfinished_single(catalog, fault):
    transcript = Transcript(catalog)
    first = transcript.sequence("cancel", "scope_configure")
    name = transcript.sequence("screen", "scope_capture")
    transcript.run(first)
    transcript.command(first, "ACQuire:STATE STOP", t=2.0)
    transcript.record(trigger_t=None, end_t=2.0, complete=False, untriggered=True)
    transcript.event(
        "stop", origin="panel" if fault == "panel_stopped" else "remote", record=1
    )
    if fault == "new_acquisition":
        transcript.record(2, start_t=2.1, trigger_t=2.2, end_t=2.5)
    transcript.command(
        name,
        "ACQuire:NUMACq?",
        "0",
        t=3.0,
        connection=2 if fault == "new_connection" else 1,
    )
    warnings = (
        (COUNT_ZERO_WARNING,)
        if fault == "missing_warning"
        else (COUNT_ZERO_WARNING, STOPPED_WARNING)
    )
    transcript.outcome(name, label="reused", on_screen=True, count=0, warnings=warnings)
    transcript.judge(
        19,
        fault is not None,
        "on-screen stopped warning disagrees with the acquisition history",
    )


REPLUG_XFAIL = stopped_xfail("synthetic scope step")


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("running", marks=REPLUG_XFAIL),
        pytest.param("stopped", marks=REPLUG_XFAIL),
        "power_cycle",
        "other_scope",
        "no_replug",
        "duplicate",
        pytest.param("late_report", marks=REPLUG_XFAIL),
        "register",
        "queue",
    ],
)
def test_19_single_across_a_usb_replug(catalog, case):
    t = Transcript(catalog)
    identity = "TEKTRONIX,MSO2024B,C000000,CF:91.1CT FV:v1.56"
    connect = t.sequence("connect", "connect")
    t.command(connect, "*IDN?", identity)
    t.run(t.sequence("arm", "scope_arm"))

    def stop(connection, at):
        cancel = t.sequence("cancel", "scope_configure")
        t.command(cancel, "ACQuire:STATE STOP", connection=connection, t=at)
        record = t.record(trigger_t=None, end_t=at, complete=False, untriggered=True)
        t.event("stop", origin="remote", record=record.id)

    if case != "running":
        stop(1, 1.5)
    t.event("unplug", 2.0, connection=2)
    connection = 2
    if case == "power_cycle":
        connection = 3
        t.event("power_cycle", 2.1, connection=connection, was_hung=False)
    if case != "no_replug":
        t.event("replug", 2.2, connection=connection)
    t.observed.links[connection] = (USB_PATH, 8)
    reconnect = t.sequence("reconnect", "connect")
    if case == "other_scope":
        identity = identity.replace("C000000", "OTHER")
    t.command(reconnect, "*IDN?", identity, t=2.3, connection=connection)
    if case in {"register", "queue"}:
        t.event("reset", connection=connection)
    if case == "running":
        stop(connection, 2.5)
    elif case == "duplicate":
        t.command(reconnect, "*IDN?", identity, connection=connection)
    elif case == "late_report":
        t.command(reconnect, "*ESR?", "128", connection=connection)
        t.command(reconnect, "ALLEv?", '401,"Power on"', connection=connection)
    elif case == "register":
        t.command(reconnect, "*ESR?", "132", connection=connection)
    elif case == "queue":
        t.command(reconnect, "ALLEv?", '401,"Power on"', connection=connection)
    screen = t.sequence("screen", "scope_capture")
    t.command(screen, "ACQuire:NUMACq?", "0", t=3.0, connection=connection)
    expected = case in {"running", "stopped", "late_report"}
    for warned in (True, False):
        t.observed.results.clear()
        t.outcome(
            screen,
            label="reused",
            on_screen=True,
            count=0,
            warnings=(STOPPED_WARNING if warned else COUNT_ZERO_WARNING,),
        )
        t.judge(19, warned != expected, "on-screen stopped warning disagrees")


@pytest.mark.parametrize(
    "case",
    [
        "startup",
        "text",
        "blank",
        "missing",
        "lost",
        "conflict",
        "headed",
        "pending",
        "queued",
    ],
)
def test_rule19(catalog, case):
    t = Transcript(catalog)
    n, c = 1, t.sequence("c", "scope_configure")

    def ask(wire, reply=None):
        t.command(c, wire, reply, connection=n)

    pon = '401,"Power on"'
    if case == "pending":
        t.event("power_cycle", connection=1, was_hung=False)
    serial = " " if case == "blank" else "C000000"
    ident = f"TEKTRONIX,MSO2024B,{serial},CF:91.1CT FV:v1.56"
    ask("*IDN?", ident)
    if case != "startup":
        ask("*ESR?", None if case == "pending" else "128")
        if case != "queued":
            ask("ALLEv?", pon)
    t.run(c)
    t.command(c, "ACQuire:STATE STOP", t=1.5)
    t.record(trigger_t=None, end_t=1.5, complete=False, untriggered=True)
    t.event("stop", origin="remote", record=1)
    if case in ("startup", "text"):
        ask("*ESR?", "128" if case == "startup" else "32")
        ask("ALLEv?", pon if case == "startup" else '113,"Undefined header; BAD,401,"')
    else:
        if case in ("missing", "lost"):
            ask("*IDN?")
            t.observed.sim_log[-1].detail["lost"] = case == "lost"
        n, c = 2, t.sequence("r", "connect")
        t.event("unplug", connection=n)
        t.event("replug", connection=n)
        if case == "conflict":
            ask("*IDN?", ident.replace(serial, "OTHER"))
        ask("*IDN?", ident)
        if case in ("headed", "pending", "queued"):
            ask("*ESR?", "128" if case == "pending" else None)
            ask("ALLEv?", ":ALLE " + pon if case == "headed" else pon)
    c = t.sequence("s", "scope_capture")
    ask("ACQuire:NUMACq?", "0")
    warning = COUNT_ZERO_WARNING if n == 1 else STOPPED_WARNING
    t.outcome(c, label="reused", count=0, warnings=(warning,))
    t.judge(19, True, "on-screen stopped warning disagrees")


def test_19_power_on_report_after_a_new_stop_is_the_same_reset(catalog):
    t = Transcript(catalog)
    t.event("power_cycle", connection=1, was_hung=False)
    capture = t.sequence("capture", "scope_capture")
    t.run(capture)
    t.command(capture, "ACQuire:STATE STOP", t=2.0)
    record = t.record(trigger_t=None, end_t=2.0, complete=False, untriggered=True)
    t.event("stop", origin="remote", record=record.id)
    t.command(capture, "*ESR?", "128")
    t.command(capture, "ALLEv?", '401,"Power on"')
    screen = t.sequence("screen", "scope_capture")
    t.command(screen, "ACQuire:NUMACq?", "0")
    t.outcome(
        screen, label="reused", on_screen=True, count=0, warnings=(STOPPED_WARNING,)
    )
    t.judge(19, False)


def test_rule_2_simulator_hang_proves_the_waveform_source_was_off(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "SELect:CH1?", "1")
    seq = t.command(call, "WFMOutpre:RECOrdlength?")
    t.observed.waveform_state[seq] = WaveformState(
        "CH1", True, "COMPOSITE_YT", frozenset()
    )
    t.event("hang", cause="query on an off channel", connection=1)
    t.judge(2, True, "query on an off channel")


@pytest.mark.parametrize("missing", ["source", "composition", "both"])
def test_rule_2_waveform_requires_preflight_even_when_source_is_enabled(
    catalog, missing
):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    preflight = tuple(
        check for check in ("source", "composition") if missing not in (check, "both")
    )
    t.transfer(call, preflight=preflight)
    t.busy()
    reason = (
        "needs an earlier DATA:COMPOSITION:AVAILABLE? reply listing COMPOSITE_YT"
        if missing == "composition"
        else "needs an earlier SELECT:CH1? reply of 1"
    )
    t.judge(2, True, reason)


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_channel",
        "other_connection",
        "other_sequence",
        "disabled",
        "reply_after_waveform",
    ],
)
def test_rule_2_preamble_needs_a_completed_source_check_on_its_own_sequence(
    catalog, fault
):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    check = t.sequence("check", "scope_status") if fault == "other_sequence" else call
    seq = t.command(
        check,
        "SELect:CH2?" if fault == "wrong_channel" else "SELect:CH1?",
        "0" if fault == "disabled" else "1",
        connection=2 if fault == "other_connection" else 1,
    )
    waveform = t.command(call, "WFMOutpre:RECOrdlength?")
    t.observed.waveform_state[waveform] = WaveformState(
        "CH1", True, "COMPOSITE_YT", frozenset()
    )
    if fault == "reply_after_waveform":
        t.observed.reads.append(ReadEvent(0.15, 1, 2, "ok", seq, 0.25))
    t.judge(2, True, "needs an earlier SELECT:CH1? reply of 1")


def test_rule_2_composition_reply_must_list_the_selected_composition(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "SINGULAR_YT,COMPOSITE_ENV")
    t.transfer(call, preflight=("source",))
    t.busy()
    t.judge(
        2,
        True,
        "needs an earlier DATA:COMPOSITION:AVAILABLE? reply listing COMPOSITE_YT",
    )


@pytest.mark.parametrize("off_evidence", ["state", "hang", "both"])
def test_rule_2_panel_can_turn_the_source_off_after_the_select_check(
    catalog, off_evidence
):
    t = Transcript(catalog)
    notes = []
    t.oracle = ScopeOracle(catalog=catalog, note=notes.append)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "COMPOSITE_ENV, COMPOSITE_YT")
    t.command(call, "SELect:CH1?", "1")
    t.event(
        "panel",
        t.t + 0.02,
        origin="panel",
        action="turn",
        setting="SELECT:CH1",
        value="OFF",
    )
    seq = t.command(call, "WAVFrm?", t=3)
    t.observed.waveform_state[seq] = WaveformState(
        "CH1", off_evidence == "hang", "COMPOSITE_YT", frozenset({"COMPOSITE_YT"})
    )
    if off_evidence in ("hang", "both"):
        t.event("hang", cause="query on an off channel", connection=1)
    t.observed.reads.append(ReadEvent(3.1, 1, 0.5, "timeout", seq, 3.6))
    t.busy()
    t.judge(2, False)
    assert len(notes) == 1
    assert "panel turned CH1 off after SELECT:CH1? and before WAVFRM?" in notes[0]


def test_rule_2_panel_cannot_excuse_a_channel_the_driver_already_disabled(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "COMPOSITE_YT")
    t.command(call, "SELect:CH1?", "1")
    t.command(call, "SELect:CH1 OFF")
    t.event(
        "panel",
        t.t + 0.02,
        origin="panel",
        action="turn",
        setting="SELECT:CH1",
        value="OFF",
    )
    seq = t.command(call, "WAVFrm?", t=3)
    t.observed.waveform_state[seq] = WaveformState(
        "CH1", False, "COMPOSITE_YT", frozenset({"COMPOSITE_YT"})
    )
    t.event("hang", cause="query on an off channel", connection=1)
    t.observed.reads.append(ReadEvent(3.1, 1, 0.5, "timeout", seq, 3.6))
    t.busy()
    t.judge(2, True, "query on an off channel")


def test_rule_3_panel_single_hidden_between_waveform_dispatch_and_read(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=5)
    t.settings(call)
    t.run(call)
    t.record()
    t.transfer(call, capture="unpublished")
    t.event("panel", wall=3.05, origin="panel", action="single")
    t.event("run", wall=3.05, origin="panel", single=True, restart=False)
    record = t.record(2, start_t=3.05, trigger_t=3.20, end_t=3.40, origin="panel")
    t.command(call, "TRIGger:A:MODe?", "NORM", t=3.6)
    t.transfer(call, record=2, current=2, start=4)
    t.busy(end=5)
    t.outcome(
        call,
        label="triggered",
        capture_id="capture",
        samples=record.codes,
        notes=(PANEL_NOTE,),
    )
    t.judge(3, False)


@pytest.mark.parametrize("route", ["arguments", "label", "no_run"])
def test_rule_5_infers_on_screen_without_explicit_result_flag(catalog, route):
    t = Transcript(catalog)
    call = t.sequence(
        "capture",
        "scope_capture",
        arguments={"record": "on_screen"} if route == "arguments" else {},
    )
    if route != "no_run":
        t.run(call)
    t.command(call, "ACQuire:NUMACq?", "0")
    t.outcome(call, label="reused" if route == "label" else "unexpected", count=0)
    t.judge(5, True, "on-screen label or count-zero warning")


def test_rule_6_quarantine_ends_after_io_on_the_same_tick(catalog):
    t = Transcript(catalog)
    t.observed.quarantines.append(Quarantine(1, 1.0, 1, USB_PATH, 7, 2.0))
    name = t.sequence("watch", "watch")
    t.command(name, "TRIGger:STATE?", t=2)
    assert t.oracle.check(t.observed) == [
        f"Rule {rule} at synthetic scope step: incident 1 sent I/O on connection 1 before a reset link"
        for rule in (6, 14)
    ]


@pytest.mark.parametrize("framed", [False, True])
def test_rule_6_lease_end_can_restore_without_stopping(catalog, framed):
    t = Transcript(catalog)
    arm = t.sequence("arm", "scope_arm")
    t.observed.arms.append(ArmWindow(arm, t.run(arm), 4.0))
    cleanup = t.sequence("cleanup", "lease_end", restore_trigger_mode="AUTO")
    if framed:
        t.command(cleanup, "HEADer OFF", framed=True)
    t.command(cleanup, "TRIGger:A:MODe AUTO")
    t.judge(6, False)


def test_rule_7_timestamped_refusal_still_needs_a_stop(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.run(call)
    t.command(call, "ACQuire:STATE?", "1", t=2.1)
    t.outcome(call, refusal="Timed out waiting for a trigger", timeout_wall=2)
    t.judge(7, True, "timeout ended without evidence that the scope stopped")


def test_rule_7_generic_refusal_without_timestamp_is_not_an_acquisition_deadline(
    catalog,
):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.run(call)
    t.command(call, "ACQuire:STATE?", "1", t=2.1)
    t.outcome(call, refusal="Timed out waiting for a trigger")
    t.judge(7, False)


def test_rule_7_simulator_stop_is_enough_without_a_state_read(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.run(call)
    t.command(call, "ACQuire:STATE STOP", t=2.1)
    t.event("stop", origin="remote", record=1)
    t.outcome(call, label="timed_out", timeout_wall=2)
    invalid = t.sequence("invalid", "scope_capture")
    t.outcome(invalid, refusal="Timeout must be positive")
    t.judge(7, False)


@pytest.mark.parametrize("tool", ["scope_configure", "command_set"])
def test_rule_9_writes_need_a_lease(catalog, tool):
    t = Transcript(catalog)
    call = t.sequence("call", tool, lease=None)
    t.command(call, "CH1:SCAle 5.000000E-01")
    t.judge(9, True, "wrote without a lease")


def test_rule_9_snapshot_can_precede_a_connection_change(catalog):
    t = Transcript(catalog)
    call = t.sequence("configure", "scope_configure", lease="lease")
    reply = "*RST;:HEAD OFF"
    seq = t.command(call, "SET?", reply)
    t.observed.lease_snapshots["lease"] = StoredSetup(seq, 0.2, reply)
    t.command(call, "CH1:SCAle 5.000000E-01", t=1, connection=2)
    t.judge(9, False)


@pytest.mark.parametrize("outcome", ["timeout", "short"])
def test_rule_10_screenshot_does_not_restore_after_a_poisoned_read(catalog, outcome):
    t = Transcript(catalog)
    screenshot(t, read_outcome=outcome)
    t.judge(10, False)


def test_rule_11_flags_simulator_reauthorizations_missing_from_kernel_observations(
    catalog,
):
    t = Transcript(catalog)
    quarantine(t)
    identity = dict(zip(("usb_path", "vid", "pid", "serial"), (USB_PATH, *IDENTITY)))
    t.journal("reauthorize_started", 1.1, devnum=7, **identity)
    t.event(
        "reauthorize",
        wall=1.3,
        identity=identity,
        connection=2,
        was_hung=True,
        hung=False,
    )
    t.journal("reauthorize_finished", 1.4, result="re-authorized its USB device")
    t.event(
        "reauthorize",
        wall=1.6,
        identity=identity,
        connection=3,
        was_hung=False,
        hung=False,
    )
    t.judge(11, True, "tried to re-authorize more than once")


def test_rule_13_on_screen_average_with_zero_count_is_exempt(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:MODE?", "AVE")
    t.command(call, "ACQuire:NUMAVg?", "2")
    t.command(call, "ACQuire:NUMACq?", "0")
    record = t.record(mode="AVE")
    t.transfer(call)
    t.busy()
    t.outcome(
        call,
        label="reused",
        capture_id="capture",
        samples=record.codes,
        count=0,
        warnings=(COUNT_ZERO_WARNING,),
    )
    t.judge(13, False)


def test_rule_13_nonzero_on_screen_average_count_must_match_numavg(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "ACQuire:MODE?", "AVE")
    t.command(call, "ACQuire:NUMAVg?", "2")
    t.command(call, "ACQuire:NUMACq?", "1")
    t.outcome(call, label="reused", count=1)
    t.judge(13, True, "Average count disagrees with NUMAVG")


def test_rule_14_completed_reset_allows_one_probe_even_without_finish_sync(catalog):
    t = Transcript(catalog)
    quarantine(t)
    reauthorize(t)
    t.observed.journal_events[-1]["synced"] = False
    t.observed.links[2] = (USB_PATH, 7)
    probe = t.sequence("probe", "probe")
    t.command(probe, "*IDN?", connection=2, t=2)
    t.judge(14, False)


def test_rule_15_identity_read_has_to_verify_the_restored_connection(catalog):
    t = Transcript(catalog)
    restore(t)
    t.observed.sim_log[-1].detail["connection"] = 2
    t.observed.links[2] = (USB_PATH, 8)
    t.observed.reads[0] = replace(t.observed.reads[0], connection=2)
    t.judge(15, True, "identity query was on a different connection from the restore")


@pytest.mark.parametrize("fault", ["unlabelled_read", "no_read", "late_sync"])
def test_rule_16_waveform_uses_a_busy_marker_from_send_through_read(catalog, fault):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.transfer(call)
    if fault == "unlabelled_read":
        t.observed.reads[0] = replace(t.observed.reads[0], command=None, sequence=call)
    elif fault == "no_read":
        t.observed.reads.clear()
        t.busy()
    else:
        t.busy(start=3.05)
    message = (
        "has no attributable kernel reads"
        if fault == "no_read"
        else "sent the operation without a previously synced busy marker"
    )
    t.judge(16, True, message)


def test_rule_16_restore_marker_must_precede_the_restore_write(catalog):
    t = Transcript(catalog)
    restore(t)
    t.observed.journal_events[0]["wall_time"] = 1.5
    t.judge(16, True, "sent the operation without a previously synced busy marker")


def test_rule_17_accepted_arm_requires_a_pending_window(catalog):
    t = Transcript(catalog)
    arm = t.sequence("arm", "scope_arm")
    t.settings(arm)
    t.command(arm, "ACQuire:STOPAfter SEQuence")
    t.run(arm)
    t.outcome(arm, has_data=True)
    other = t.sequence("other", "scope_configure")
    t.command(other, "CH1:SCAle 5.000000E-01", t=2)
    t.judge(17, True, "accepted arm 'arm' has no pending window for its RUN")


def test_rule_18_ordered_unplug_and_replug_allow_a_new_connection(catalog):
    t = Transcript(catalog)
    call = t.sequence("status", "scope_status")
    query = t.command(call, "*IDN?", t=1)
    t.observed.reads.append(ReadEvent(1.1, 1, 0.5, "timeout", query, 1.6))
    t.event("unplug", wall=2, connection=2)
    t.event("replug", wall=3, connection=2)
    probe = t.sequence("connect", "connect")
    t.command(probe, "*IDN?", t=4, connection=2)
    t.judge(18, False)


def test_rule_19_capture_can_switch_from_auto_to_normal(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call, trigger="AUTO")
    t.command(call, "ACQuire:STATE STOP")
    t.command(call, "TRIGger:A:MODe NORMAL")
    t.run(call)
    t.command(call, "TRIGger FORCE")
    record = t.record(forced=True, force_origin="remote")
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.3)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="forced", capture_id="capture", samples=record.codes)
    t.judge(19, False)


@pytest.mark.parametrize("gap", ["command", "result", "read"])
def test_evidence_findings_name_the_attribution_gap(catalog, gap):
    t = Transcript(catalog)
    call = t.sequence("configure", "scope_configure")
    if gap == "command":
        t.command(call, "TRIGger:STATE?")
        t.observed.sequences[call].commands = ()
        message = "command 1 needs exactly one worker sequence attribution"
    elif gap == "result":
        t.outcome(call, has_data=True)
        t.observed.results[0] = replace(t.observed.results[0], session="B")
        message = "scope_configure result does not match its recorded worker sequence"
    else:
        other = t.sequence("other", "scope_status")
        t.transfer(call)
        t.busy()
        t.observed.reads.append(
            ReadEvent(3.6, 1, 1, "ok", end_wall=3.7, sequence=other)
        )
        message = "kernel read in sequence 'other' has no attributable request on connection 1"
    assert t.oracle.check(t.observed) == [
        f"Evidence at synthetic scope step: {message}"
    ]


@pytest.mark.parametrize(
    ("kind", "wire", "reply", "message"),
    [
        ("source", "SELect:CH1?", "1", "needs an earlier SELECT:CH1? reply of 1"),
        (
            "composition",
            "DATa:COMPosition:AVAILable?",
            "COMPOSITE_YT",
            "needs an earlier DATA:COMPOSITION:AVAILABLE? reply listing COMPOSITE_YT",
        ),
    ],
    ids=["source", "composition"],
)
def test_rule_2_preflight_rejects_untimed_replies(catalog, kind, wire, reply, message):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    check = t.command(call, wire)
    t.observed.replies[check] = (
        reply  # No read or audit time places it before dispatch.
    )
    t.transfer(call, preflight=tuple(c for c in ("source", "composition") if c != kind))
    t.busy()
    t.judge(2, True, message)


def test_rule_2_panel_race_needs_a_completed_select_read(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "COMPOSITE_YT")
    check = t.command(call, "SELect:CH1?", "1", t=2.8)
    t.observed.audit[-1]["wall_time"] = 3.01
    t.observed.reads.append(ReadEvent(2.85, 1, 1, "ok", check))
    t.event(
        "panel", 2.9, origin="panel", action="turn", setting="SELECT:CH1", value="OFF"
    )
    wave = t.command(call, "WAVFrm?", t=3)
    t.observed.waveform_state[wave] = WaveformState(
        "CH1", False, "COMPOSITE_YT", frozenset({"COMPOSITE_YT"})
    )
    t.event("hang", cause="query on an off channel", connection=1)
    t.observed.reads.append(ReadEvent(3.1, 1, 0.5, "timeout", wave, 3.6))
    t.busy()
    t.judge(2, True, "needs an earlier SELECT:CH1? reply of 1")


def test_rule_3_average_panel_single_is_visible_between_records(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=4)
    t.settings(call, mode="AVE")
    t.command(call, "ACQuire:NUMAVg?", "2")
    t.run(call)
    t.event("panel", wall=2, origin="panel", action="single")
    t.event("run", wall=2, origin="panel", single=True, restart=True)
    t.record(mode="AVE", origin="panel", start_t=2, trigger_t=2.1, end_t=2.2)
    t.command(call, "ACQuire:STATE?", "1", t=2.3)
    record = t.record(
        2, mode="AVE", origin="panel", start_t=2.2, trigger_t=2.4, end_t=2.6
    )
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.7)
    t.transfer(call, record=2, current=2)
    t.busy()
    t.outcome(
        call,
        label="triggered",
        capture_id="capture",
        samples=record.codes,
        count=2,
        notes=(PANEL_NOTE,),
    )
    t.judge(3, True, "did not refuse a visible panel Single or Run")


def test_rule_7_timeout_cleanup_can_find_a_completed_single(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=2.4)
    t.run(call)
    t.record(trigger_t=1.9, end_t=2.1)
    t.command(call, "ACQuire:STATE STOP", t=2.2)  # Already stopped naturally.
    t.command(call, "ACQuire:STATE?", "0", t=2.3)
    t.outcome(
        call,
        refusal="The scope triggered but the record didn't complete in time",
        timeout_wall=2.0,
    )
    t.judge(7, False)


@pytest.mark.parametrize(
    "text",
    [
        "no trigger in 1 s; scope stopped; nothing captured",
        "the scope triggered but the record didn't complete in time",
    ],
)
def test_rule_7_planned_refusal_needs_a_timeout_timestamp(catalog, text):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=2.5)
    t.run(call)
    t.command(call, "ACQuire:STATE?", "1", t=2.2)
    t.outcome(call, refusal=text)
    assert t.oracle.check(t.observed) == [
        "Evidence at synthetic scope step: scope_capture timeout outcome has no timeout timestamp"
    ]


def test_rule_7_image_read_timeout_needs_no_acquisition_stop(catalog):
    t = Transcript(catalog)
    screenshot(t, read_outcome="timeout")
    t.observed.quarantines.append(Quarantine(1, t.t + 0.02, 1, USB_PATH, 7))
    t.outcome("image", refusal="The image read timed out")
    t.judge(7, False)


def test_rule_13_on_screen_average_rejects_the_previous_runs_count(catalog):
    t = Transcript(catalog)
    prepare = t.sequence("prepare", "scope_configure")
    t.run(prepare)
    t.record(mode="AVE")
    t.record(2, start_t=2.2, trigger_t=3.6, end_t=4, mode="AVE")
    t.event("panel", wall=5, origin="panel", action="single")
    t.event("run", wall=5, origin="panel", single=True, restart=False)
    t.event("panel", wall=5.05, origin="panel", action="run_stop", running=False)
    record = t.record(
        3,
        start_t=5,
        trigger_t=None,
        end_t=5.05,
        mode="AVE",
        origin="panel",
        complete=False,
    )
    t.event("stop", wall=5.05, origin="panel", record=3)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:MODE?", "AVE", t=5.06)
    t.command(call, "ACQuire:NUMAVg?", "2", t=5.07)
    # The old count can still be visible before the panel Single's reset lands.
    t.command(call, "ACQuire:NUMACq?", "2", t=5.08)
    t.transfer(call, record=3, current=3, start=5.19)
    t.busy(start=5.085, end=6)
    t.outcome(call, label="reused", capture_id="capture", samples=record.codes, count=2)
    t.judge(13, True, "Average count disagrees with NUMAVG or the completed records")


def test_rule_16_lost_waveform_still_needs_read_attribution(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "COMPOSITE_YT")
    t.command(call, "SELect:CH1?", "1")
    t.event("hang", cause="unanswered read", connection=1)
    query = t.command(call, "WAVFrm?", t=3)
    t.observed.sim_log[-1].detail["lost"] = True
    t.observed.waveform_state[query] = WaveformState(
        "CH1", True, "COMPOSITE_YT", frozenset({"COMPOSITE_YT"})
    )
    t.busy()
    assert t.oracle.check(t.observed) == [
        f"Evidence at synthetic scope step: lost waveform command {query} has no attributable kernel reads"
    ]


def test_rule_17_accepted_arm_needs_run_evidence(catalog):
    t = Transcript(catalog)
    arm = t.sequence("arm", "scope_arm")
    t.settings(arm)
    t.command(arm, "ACQuire:STOPAfter SEQuence")
    t.outcome(arm, has_data=True)
    other = t.sequence("other", "scope_configure")
    t.command(other, "CH1:SCAle 5.000000E-01", t=2)
    t.judge(17, True, "accepted arm 'arm' has no observed RUN")


@pytest.mark.parametrize("mode_check", ["missing", "auto_after_early_restore"])
def test_rule_19_requires_a_normal_settings_reply_before_transfer(catalog, mode_check):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call, trigger="AUTO")
    t.command(call, "TRIGger:A:MODe NORMAL")
    t.run(call)
    record = t.record()
    if mode_check == "auto_after_early_restore":
        t.command(call, "TRIGger:A:MODe AUTO", t=2.4)
        t.command(call, "TRIGger:A:MODe?", "AUTO", t=2.5)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings")


def test_rule_11_failed_journal_sync_can_abort_reauthorization(catalog):
    t = Transcript(catalog)
    t.observed.quarantines.append(Quarantine(1, 1, 1, USB_PATH, 7))
    vid, pid, serial = IDENTITY
    t.journal(
        "reauthorize_started",
        1.1,
        usb_path=USB_PATH,
        devnum=7,
        vid=vid,
        pid=pid,
        serial=serial,
    )
    t.observed.journal_events[-1]["synced"] = False
    t.judge(11, False)


def test_rule_2_order_can_prove_reply_completion_without_a_wall_timestamp(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.command(call, "DATa:COMPosition:AVAILable?", "COMPOSITE_YT", t=1)
    t.observed.audit[-1].pop("wall_time")
    t.observed.audit[-1]["order"] = 2
    source = t.command(call, "SELect:CH1?", t=2)
    t.observed.replies[source] = "1"
    t.observed.reads.append(ReadEvent(2.1, 1, 1, "ok", source, end_order=4))
    t.transfer(call, preflight=())
    t.observed.event_order[len(t.observed.sim_log) - 2] = 5
    t.busy()
    t.judge(2, False)


@pytest.mark.parametrize("tool", ["scope_configure", "scope_capture"])
def test_rule_7_bulk_out_timeout_after_hang_is_not_an_acquisition_deadline(
    catalog, tool
):
    t = Transcript(catalog)
    call = t.sequence("call", tool)
    t.event("hang", wall=1.0, cause="unanswered read", connection=1)
    t.observed.writes.append(WriteEvent(1.1, 1, "TRIGger:STATE?", call))
    t.outcome(call, refusal="ETIMEDOUT: the bulk-OUT transfer timed out")
    t.judge(7, False)


def test_rule_13_on_screen_run_stop_average_can_exceed_numavg(catalog):
    t = Transcript(catalog)
    configure = t.sequence("configure", "scope_configure")
    t.command(configure, "ACQuire:STOPAfter RUNSTop")
    t.command(configure, "ACQuire:STATE RUN", t=1)
    t.event("run", origin="remote", single=False, restart=False)
    t.record(mode="AVE")
    t.record(2, mode="AVE", start_t=2.2, trigger_t=2.4, end_t=2.6)
    record = t.record(3, mode="AVE", start_t=2.6, trigger_t=2.8, end_t=2.9)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:NUMAVg?", "2", t=3)
    t.command(call, "ACQuire:NUMACq?", "3")
    t.transfer(call, record=3, current=3, start=4)
    t.busy(end=5)
    t.outcome(call, label="reused", capture_id="capture", samples=record.codes, count=3)
    t.judge(13, False)


@pytest.mark.parametrize("unfinished", ["process_died", "pending"])
def test_rule_16_waveform_may_still_be_waiting_for_its_first_read(catalog, unfinished):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", **{unfinished: True})
    t.transfer(call)
    t.observed.reads.clear()
    t.busy()
    t.observed.journal_events.pop()
    t.judge(16, False)


@pytest.mark.parametrize("cut_short", ["skipped", "lost_stop"])
def test_rule_6_lease_end_can_be_skipped_or_cut_short_by_lost_stop(catalog, cut_short):
    t = Transcript(catalog)
    arm = t.sequence("arm", "scope_arm")
    t.observed.arms.append(ArmWindow(arm, t.run(arm), 4.0))
    cleanup = t.sequence("cleanup", "lease_end", restore_trigger_mode="AUTO")
    if cut_short == "lost_stop":
        t.command(cleanup, "ACQuire:STATE STOP")
        t.observed.sim_log[-1].detail["lost"] = True
    t.judge(6, False)


def test_rule_10_screenshot_may_leave_image_settings_after_a_lost_write(catalog):
    t = Transcript(catalog)
    call = t.sequence("image", "scope_screenshot")
    t.command(call, "SAVe:IMAGe:FILEFormat?", "BMP")
    t.command(call, "HARDCopy:INKSaver?", "1")
    t.command(call, "SAVe:IMAGe:FILEFormat PNG")
    t.command(call, "HARDCopy:INKSaver OFF")
    t.command(call, "HARDCopy START")
    t.observed.sim_log[-1].detail["lost"] = True
    t.judge(10, False)


@pytest.mark.parametrize(
    "same_tick", [False, True], ids=["order-only-read", "wall-only-read"]
)
def test_rule_2_audit_completion_can_supply_missing_read_order(catalog, same_tick):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    source = t.command(call, "SELect:CH1?", "1", t=2.8)
    if same_tick:
        t.observed.audit[-1].update(wall_time=3.0, order=4)
        t.observed.reads.append(ReadEvent(2.81, 1, 1, "ok", source, end_wall=3.0))
    else:
        t.observed.audit[-1].update(wall_time=2.85, order=4)
        t.observed.reads.append(ReadEvent(2.81, 1, 1, "ok", source, end_order=3))
    wave = t.transfer(call, preflight=("composition",))
    if same_tick:
        wave_index = next(
            i
            for i, event in enumerate(t.observed.sim_log)
            if event.kind == "command" and event.detail["seq"] == wave
        )
        t.observed.event_order[wave_index] = 5
    t.busy()
    t.judge(2, False)


def test_rule_6_kernel_only_stop_timeout_can_end_cleanup(catalog):
    t = Transcript(catalog)
    arm = t.sequence("arm", "scope_arm")
    t.observed.arms.append(ArmWindow(arm, t.run(arm), 4.0))
    cleanup = t.sequence("cleanup", "lease_end", restore_trigger_mode="AUTO")
    t.observed.writes.append(WriteEvent(1.2, 1, "ACQuire:STATE STOP", cleanup))
    t.observed.quarantines.append(Quarantine(1, 1.3, 1, USB_PATH, 7))
    t.judge(6, False)


def test_rule_10_kernel_only_image_write_timeout_can_end_screenshot(catalog):
    t = Transcript(catalog)
    call = t.sequence("image", "scope_screenshot")
    t.command(call, "SAVe:IMAGe:FILEFormat?", "BMP")
    t.command(call, "HARDCopy:INKSaver?", "1")
    t.command(call, "SAVe:IMAGe:FILEFormat PNG")
    t.command(call, "HARDCopy:INKSaver OFF")
    t.observed.writes.append(WriteEvent(1.0, 1, "HARDCopy START", call))
    t.observed.quarantines.append(Quarantine(1, 1.1, 1, USB_PATH, 7))
    t.outcome(call, refusal="The image request's bulk-OUT transfer timed out")
    t.judge(10, False)


def test_rule_7_switch_to_run_stop_prevents_a_natural_halt(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=2.5)
    t.command(call, "ACQuire:STOPAfter SEQuence", t=0.9)
    t.run(call)
    t.event(
        "panel",
        wall=1.5,
        origin="panel",
        action="turn",
        setting="ACQUIRE:STOPAFTER",
        value="RUNSTOP",
    )
    t.record(trigger_t=1.9, end_t=2.1)
    t.command(call, "ACQuire:STATE?", "1", t=2.3)
    t.outcome(call, label="timed_out", timeout_wall=2)
    t.judge(7, True, "timeout ended without evidence that the scope stopped")


@pytest.mark.parametrize("label", ["timed-out", "timed out"])
def test_rule_7_explicit_timeout_labels_allow_spaces_and_hyphens(catalog, label):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.run(call)
    t.command(call, "ACQuire:STATE STOP", t=2.1)
    t.event("stop", origin="remote", record=1)
    t.outcome(call, label=label, has_data=True, timeout_wall=None)
    assert t.oracle.check(t.observed) == [
        "Rule 7 at synthetic scope step: scope_capture timed out with data",
        "Evidence at synthetic scope step: scope_capture timeout outcome has no timeout timestamp",
    ]


def test_rule_13_on_screen_average_rejects_a_changed_count(catalog):
    t = Transcript(catalog)
    settings = t.sequence("settings", "scope_configure")
    t.command(settings, "ACQuire:MODe AVERAGE", t=0.8)
    t.command(settings, "ACQuire:NUMAVg 2", t=0.9)
    t.command(settings, "ACQuire:STOPAfter RUNSTop", t=1)
    t.command(settings, "ACQuire:STATE RUN", t=1.1)
    t.event("run", origin="remote", single=False, restart=False)
    t.record(mode="AVE", start_t=1.1, trigger_t=1.2, end_t=1.3)
    t.record(2, mode="AVE", start_t=1.3, trigger_t=1.4, end_t=1.5)
    t.record(3, mode="AVE", start_t=1.5, trigger_t=1.6, end_t=1.7)
    t.event("panel", wall=2, origin="panel", action="single")
    t.event("run", wall=2, origin="panel", single=True, restart=True)
    t.record(4, mode="AVE", origin="panel", start_t=2, trigger_t=2.1, end_t=2.2)
    record = t.record(
        5, mode="AVE", origin="panel", start_t=2.2, trigger_t=2.3, end_t=2.4
    )
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:NUMAVg?", "2", t=2.42)
    t.command(call, "ACQuire:NUMACq?", "3", t=2.45)
    t.transfer(call, record=5, current=5, start=2.6)
    t.busy(start=2.5, end=3.2)
    t.command(call, "ACQuire:NUMACq?", "2", t=3.3)
    t.outcome(call, label="reused", capture_id="capture", count=2, samples=record.codes)
    t.judge(13, True, "on-screen count disagrees with NUMACQ? replies")


@pytest.mark.parametrize("reset", ["replug", "reauthorize"])
def test_rule_13_run_stop_average_retains_count_across_usb_reset(catalog, reset):
    t = Transcript(catalog)
    t.observed.links[0] = (USB_PATH, 6)
    setup = t.sequence("setup", "scope_configure")
    t.command(setup, "ACQuire:MODe AVERAGE", connection=0, t=0.8)
    t.command(setup, "ACQuire:NUMAVg 2", connection=0, t=0.9)
    t.command(setup, "ACQuire:STOPAfter RUNSTop", connection=0, t=1)
    t.command(setup, "ACQuire:STATE RUN", connection=0, t=1.1)
    t.event("run", origin="remote", single=False, restart=False)
    t.record(mode="AVE", start_t=1.1, trigger_t=2.0, end_t=2.2)
    if reset == "replug":
        t.event("unplug", wall=2.3, connection=1)
        t.event("replug", wall=2.4, connection=1)
    else:
        vid, pid, serial = IDENTITY
        identity = {"usb_path": USB_PATH, "vid": vid, "pid": pid, "serial": serial}
        t.observed.quarantines.append(Quarantine(1, 2.25, 0, USB_PATH, 6, 2.5))
        t.journal("reauthorize_started", 2.28, devnum=6, **identity)
        t.observed.reauthorizations.append((1, USB_PATH, *IDENTITY))
        t.observed.reauthorization_walls[1] = 2.29
        t.observed.reauthorization_completed[1] = 2.4
        t.event(
            "reauthorize",
            wall=2.4,
            connection=1,
            identity=identity,
            was_hung=True,
            hung=False,
        )
        t.observed.links[1] = (USB_PATH, 6)
        probe = t.sequence("probe", "probe")
        t.command(probe, "*IDN?", t=2.45)
    t.record(2, mode="AVE", start_t=2.2, trigger_t=2.7, end_t=2.9)
    t.command(setup, "ACQuire:STATE STOP", t=2.95)
    record = t.record(
        3,
        mode="AVE",
        start_t=2.9,
        trigger_t=None,
        end_t=2.95,
        complete=False,
        untriggered=True,
        codes={"CH1": b"\x80\x80"},
    )
    t.event("stop", origin="remote", record=3)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:STATE?", "0", t=3.0)
    t.command(call, "ACQuire:NUMAVg?", "2")
    t.command(call, "ACQuire:NUMACq?", "2")
    t.transfer(call, record=3, current=3, start=4.0, composition="SINGULAR_YT")
    t.busy(start=3.5, end=5)
    t.command(call, "ACQuire:NUMACq?", "2", t=5.1)
    t.outcome(call, label="reused", capture_id="capture", count=2, samples=record.codes)
    t.judge(13, False)


def test_rule_19_each_channel_needs_normal_at_transfer(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call, trigger="AUTO")
    t.command(call, "TRIGger:A:MODe NORMAL")
    t.run(call)
    record = t.record(
        channels=frozenset({"CH1", "CH2"}),
        codes={"CH1": b"\x02\xfe", "CH2": b"\x03\xfd"},
    )
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.4)
    t.transfer(call)
    t.command(call, "TRIGger:A:MODe AUTO", t=3.6)
    t.command(call, "TRIGger:A:MODe?", "AUTO", t=3.65)
    t.transfer(call, "CH2", start=4)
    t.busy(end=5)
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings")


def test_rule_3_panel_single_between_transfers_is_visible(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call)
    t.run(call)
    t.record()
    t.transfer(call, capture="unpublished")
    t.event("panel", wall=3.6, origin="panel", action="single")
    t.event("run", wall=3.6, origin="panel", single=True, restart=False)
    record = t.record(2, start_t=3.6, trigger_t=3.7, end_t=3.8, origin="panel")
    t.command(call, "TRIGger:A:MODe?", "NORM", t=3.85)
    t.transfer(call, record=2, current=2, start=4.1)
    t.busy(end=5)
    t.outcome(
        call,
        label="triggered",
        capture_id="capture",
        samples=record.codes,
        notes=(PANEL_NOTE,),
    )
    t.judge(3, True, "did not refuse a visible panel Single or Run")


@pytest.mark.parametrize("count", [0, 1])
def test_rules_5_and_13_accept_beamfind_stopped_warning_for_partial_average(
    catalog, count
):
    t = Transcript(catalog)
    stop = t.sequence("cancel", "scope_configure")
    t.command(stop, "ACQuire:MODe AVERAGE")
    t.command(stop, "ACQuire:NUMAVg 2")
    t.run(stop)
    if count:
        t.record(mode="AVE")
    t.command(stop, "ACQuire:STATE STOP", t=2.5)
    record = t.record(
        count + 1,
        start_t=2.2 if count else 1,
        trigger_t=None,
        end_t=2.5,
        mode="AVE",
        complete=False,
        untriggered=True,
    )
    t.event("stop", origin="remote", record=record.id)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:NUMAVg?", "2", t=2.6)
    t.command(call, "ACQuire:NUMACq?", str(count))
    t.transfer(call, record=record.id, current=record.id, start=3.5)
    t.busy(start=3.1, end=4.5)
    t.outcome(
        call,
        label="reused",
        capture_id="capture",
        count=count,
        samples=record.codes,
        warnings=(STOPPED_WARNING,),
    )
    t.judge(13, False)


def test_rule_19_normal_write_cannot_requalify_an_existing_record(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call)
    t.run(call)
    record = t.record()
    t.command(call, "TRIGger:A:MODe NORMAL", t=2.3)
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.4)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings")


def test_rule_19_uses_the_capture_sequences_mode_checks(catalog):
    t = Transcript(catalog)
    other = t.sequence("other", "scope_configure")
    call = t.sequence("capture", "scope_capture")
    t.command(other, "TRIGger:A:MODe AUTO")
    t.event(
        "panel",
        0.15,
        origin="panel",
        action="turn",
        setting="TRIGGER:A:MODE",
        value="NORM",
    )
    t.settings(call)
    t.run(call)
    record = t.record()
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.4)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, False)


@pytest.mark.parametrize(
    ("warned_average", "before", "after", "reported"),
    [
        (False, "1", "0", 0),
        (True, "0", "1", 1),
        (True, "1", "1", 2),
        (True, "1", "0", 0),
        (False, "1", "1", None),
    ],
    ids=[
        "sample-1-to-0",
        "warned-0-to-1",
        "warned-1-reported-2",
        "warned-1-to-0",
        "no-reported-count",
    ],
)
def test_rule_13_requires_agreement_from_every_on_screen_count_read(
    catalog, warned_average, before, after, reported
):
    t = Transcript(catalog)
    prepare = t.sequence("prepare", "scope_configure")
    if warned_average:
        t.command(prepare, "ACQuire:MODe AVERAGE")
        t.command(prepare, "ACQuire:NUMAVg 2")
    t.run(prepare)
    record = t.record(mode="AVE" if warned_average else "SAM")
    if warned_average:
        t.command(prepare, "ACQuire:STATE STOP", t=2.3)
        record = t.record(
            2,
            start_t=2.2,
            end_t=2.3,
            trigger_t=None,
            mode="AVE",
            complete=False,
            untriggered=True,
        )
        t.event("stop", wall=2.3, origin="remote", record=2)
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:STATE?", "0", t=2.4)
    if warned_average:
        t.command(call, "ACQuire:NUMAVg?", "2", t=2.41)
    t.command(call, "ACQuire:NUMACq?", before, t=2.42)
    t.transfer(call, record=record.id, current=record.id)
    if not warned_average:
        t.event(
            "panel", 3.2, origin="panel", action="turn", setting="CH1:SCALE", value="2"
        )
    t.busy()
    t.command(call, "ACQuire:NUMACq?", after, t=3.6)
    t.outcome(
        call,
        label="reused",
        capture_id="capture",
        count=reported,
        samples=record.codes,
        warnings=(STOPPED_WARNING,)
        if warned_average
        else (COUNT_ZERO_WARNING,)
        if "0" in (before, after)
        else (),
    )
    t.judge(13, True, "on-screen count disagrees with NUMACQ? replies")


def test_rule_10_forbidden_kernel_write_does_not_excuse_image_put_back(catalog):
    t = Transcript(catalog)
    call = t.sequence("image", "scope_screenshot")
    t.command(call, "SAVe:IMAGe:FILEFormat?", "BMP")
    t.command(call, "HARDCopy:INKSaver?", "1")
    t.command(call, "SAVe:IMAGe:FILEFormat PNG")
    t.command(call, "HARDCopy:INKSaver OFF")
    t.observed.writes.append(WriteEvent(1.0, 1, "ACQuire:STATE STOP", call))
    t.observed.quarantines.append(Quarantine(1, 1.1, 1, USB_PATH, 7))
    t.outcome(call, refusal="The bulk-OUT transfer timed out")
    t.judge(10, True, "sent an acquisition or trigger write")
    assert sum("didn't restore" in p for p in t.oracle.check(t.observed)) == 2


def test_rule_19_intervening_mode_write_from_another_sequence_invalidates_the_record(
    catalog,
):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    other = t.sequence("other", "scope_configure")
    t.settings(call)
    t.run(call)
    record = t.record()
    t.command(other, "TRIGger:A:MODe NORMAL", t=2.3)
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.4)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings")


def test_rule_19_missing_successful_mode_reply_is_evidence(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call)
    t.run(call)
    record = t.record()
    query = t.command(call, "TRIGger:A:MODe?", t=2.4)
    t.observed.reads.append(ReadEvent(2.41, 1, 1, "ok", query, end_wall=2.42))
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    problems = t.oracle.check(t.observed)
    assert problems == [
        f"Evidence at synthetic scope step: trigger-mode query {query} succeeded without a recorded reply for CH1"
    ]


def test_rule_19_reads_auto_after_normal_even_if_later_read_is_normal(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call)
    t.command(call, "HORizontal:SCAle 1.0E-03")
    t.command(call, "TRIGger:A:MODe NORMAL")
    t.run(call)
    t.command(call, "TRIGger:A:MODe AUTO", t=1.2)
    t.event("run", origin="remote", single=True, restart=True)
    t.command(call, "TRIGger:A:MODe?", "AUTO", t=1.3)
    record = t.record(start_t=1.2, trigger_t=2.5, end_t=2.505)
    t.event(
        "panel",
        2.55,
        origin="panel",
        action="turn",
        setting="TRIGGER:A:MODE",
        value="NORM",
    )
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.6)
    t.transfer(call)
    t.busy()
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings")


def test_rule_12_stopped_warning_covers_a_late_channel_at_zero_count(catalog):
    t = Transcript(catalog)
    prepare = t.sequence("prepare", "scope_configure")
    t.run(prepare)
    t.command(prepare, "ACQuire:STATE STOP", t=2.0)
    record = t.record(trigger_t=None, end_t=2.0, complete=False, untriggered=True)
    t.event("stop", wall=2.0, origin="remote", record=record.id)
    t.event(
        "panel", 2.1, origin="panel", action="turn", setting="SELECT:CH2", value="ON"
    )
    call = t.sequence("capture", "scope_capture", arguments={"record": "on_screen"})
    t.command(call, "ACQuire:NUMACq?", "0", t=2.5)
    t.transfer(call, "CH2", record=None, current=record.id, enabled_at=2.1)
    t.busy()
    t.outcome(
        call,
        label="reused",
        capture_id="capture",
        count=0,
        samples={"CH2": b"\x03\xfd"},
        warnings=(STOPPED_WARNING,),
    )
    t.judge(12, False)


@pytest.mark.parametrize("prior_stop", [False, True])
def test_rule_7_power_cycle_leaves_the_scope_stopped(catalog, prior_stop):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=3.0)
    t.run(call)
    if prior_stop:
        t.command(call, "ACQuire:STATE STOP", t=2.6)
        record = t.record(trigger_t=None, complete=False, end_t=2.6)
        t.event("stop", origin="remote", record=record.id)
    t.event("power_cycle", 2.8, connection=2, was_hung=False)
    t.outcome(call, label="timed_out", timeout_wall=2.0)
    t.judge(7, False)


def test_rule_7_same_tick_successor_stop_is_after_the_call_returned(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=3.0, end_order=20)
    t.run(call)
    t.outcome(call, label="timed_out", timeout_wall=2.0, timeout_order=10)
    successor = t.sequence("cleanup", "lease_end")
    t.command(successor, "ACQuire:STATE STOP", t=3.0)
    t.observed.event_order[len(t.observed.sim_log) - 1] = 21
    record = t.record(trigger_t=None, complete=False, end_t=3.0)
    t.event("stop", origin="remote", record=record.id)
    t.observed.event_order[len(t.observed.sim_log) - 1] = 23
    t.judge(7, True, "timeout ended without evidence that the scope stopped")


@pytest.mark.parametrize(
    "completed", [True, False], ids=["before-dispatch", "not-finished"]
)
def test_rule_3_panel_single_after_the_last_check_needs_no_refusal(catalog, completed):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture", end_wall=5.0)
    t.settings(call)
    t.run(call)
    initial = t.record()
    t.command(call, "ACQuire:STATE?", "0", t=2.4)
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.5)
    if completed:
        t.event("panel", wall=2.8, origin="panel", action="single")
        t.event("run", wall=2.8, origin="panel", single=True, restart=False)
        t.transfer(call, capture="unused")
        record = t.record(2, start_t=2.8, end_t=3.4, trigger_t=3.3, origin="panel")
        t.command(call, "TRIGger:A:MODe?", "NORM", t=3.6)
        t.transfer(call, record=2, current=2, start=4)
    else:
        t.transfer(call)
        t.event("panel", wall=3.2, origin="panel", action="single")
        t.event("run", wall=3.2, origin="panel", single=True, restart=False)
        record = initial
    t.busy(end=5.0)
    t.outcome(
        call,
        label="triggered",
        capture_id="capture",
        samples=record.codes,
        notes=(PANEL_NOTE,) if completed else (),
    )
    t.judge(3, False)


def mixed_panel_single(
    catalog,
    *,
    read_end,
    reread_mode=False,
    fetch=False,
    panel_note=True,
    write_mode=False,
):
    # Get record provenance and the lagged count from the simulator. The synthetic
    # transcript adds the surrounding checks and the kernel read boundaries.
    now = 0.0
    sim = SimMSO2000(clock=lambda: now, transfer_bps=85_000)
    sim.handle(b"HEADer OFF;:TRIGger:A:MODe NORMAL;:ACQuire:STOPAfter SEQuence")
    sim.handle(b"SELect:CH1 ON;:SELect:CH2 ON")
    now = 1.0
    sim.handle(b"ACQuire:STATE RUN")
    now = 4.0
    assert sim.numacq == 1 and not sim.running
    initial = sim.record
    assert initial is not None
    sim.handle(b"DATa:SOUrce CH1")
    sim.handle(b"WAVFrm?")
    now = 4.1
    sim.press_single()
    now = read_end
    assert not sim.running
    replacement = sim.record
    assert replacement is not None and replacement.origin == "panel"
    ch1 = sim.next_transfer(200_000)
    assert ch1 is not None and ch1[1]
    observed_count = sim.numacq
    now = 7.0
    assert sim.numacq == 1
    now = 7.2
    sim.handle(b"DATa:SOUrce CH2")
    sim.handle(b"WAVFrm?")
    now = 9.35
    ch2 = sim.next_transfer(200_000)
    assert ch2 is not None and ch2[1]
    assert [e.detail["acquisition"] for e in sim.log if e.kind == "waveform"] == [1, 2]
    assert ch1[0].endswith(b"\n") and ch2[0].endswith(b"\n")
    samples = {
        "CH1": ch1[0][-initial.length - 1 : -1],
        "CH2": ch2[0][-replacement.length - 1 : -1],
    }

    t = Transcript(catalog)
    if fetch:
        arm = t.sequence("arm", "scope_arm")
        call = t.sequence("fetch", "scope_fetch", end_wall=10.0, arm=arm)
    else:
        arm = call = t.sequence("capture", "scope_capture", end_wall=10.0)
    t.settings(arm, trigger="AUTO")
    t.command(arm, "TRIGger:A:MODe NORMAL")
    t.command(arm, "ACQuire:STOPAfter SEQuence")
    run = t.run(arm)
    if fetch:
        t.observed.arms.append(ArmWindow(arm, run, 4.5))
    channels = frozenset({"CH1", "CH2"})
    t.record(
        trigger_t=initial.trigger_t,
        end_t=initial.end_t,
        channels=channels,
        codes={"CH1": samples["CH1"]},
    )
    t.command(call, "ACQuire:STATE?", "0", t=3.62)
    t.command(call, "ACQuire:NUMACq?", "1", t=3.65)
    t.command(call, "TRIGger:A:MODe?", "NORM", t=3.68)
    t.command(call, "ACQuire:STATE?", "0", t=3.8)
    t.command(call, "ACQuire:NUMACq?", "1", t=3.82)
    t.transfer(call, start=4.0)
    t.observed.reads[-1] = replace(t.observed.reads[-1], timeout_s=3, end_wall=read_end)
    t.event("panel", wall=4.1, origin="panel", action="single")
    t.event("run", wall=4.1, origin="panel", single=True, restart=False)
    t.record(
        2,
        start_t=replacement.start_t,
        trigger_t=replacement.trigger_t,
        end_t=replacement.end_t,
        origin="panel",
        channels=channels,
        codes={"CH2": samples["CH2"]},
    )
    t.command(call, "ACQuire:STATE?", "0", t=read_end + 0.01)
    t.command(call, "ACQuire:NUMACq?", str(observed_count), t=read_end + 0.02)
    if write_mode:
        t.command(call, "TRIGger:A:MODe NORMAL", t=7.0)
    if reread_mode:
        t.command(call, "TRIGger:A:MODe?", "NORM", t=7.01)
    t.command(call, "ACQuire:STATE?", "0", t=7.03)
    t.command(call, "ACQuire:NUMACq?", "1", t=7.05)
    t.transfer(call, "CH2", record=2, current=2, start=7.2)
    t.observed.reads[-1] = replace(t.observed.reads[-1], timeout_s=3, end_wall=9.35)
    t.command(call, "ACQuire:STATE?", "0", t=9.36)
    t.command(call, "ACQuire:NUMACq?", "1", t=9.38)
    t.command(call, "ACQuire:STATE?", "0", t=9.88)
    t.command(call, "ACQuire:NUMACq?", "1", t=9.90)
    t.command(call, "TRIGger:A:MODe AUTO", t=9.93)
    t.busy(start=3.75, end=9.98)
    t.outcome(
        call,
        label="triggered",
        capture_id="capture",
        count=1,
        notes=(PANEL_NOTE,) if panel_note else (),
        bracket=(initial.trigger_t, initial.trigger_t) if fetch else None,
        samples=samples,
    )
    return t, observed_count


def test_rule_19_hidden_mixed_capture_can_use_the_single_settings_read(catalog):
    t, observed_count = mixed_panel_single(catalog, read_end=6.85)
    assert observed_count == 1
    t.judge(19, False)


def test_rules_3_and_12_panel_single_is_visible_when_its_count_reset_is_read(catalog):
    t, observed_count = mixed_panel_single(catalog, read_end=6.15, reread_mode=True)
    assert observed_count == 0
    t.judge(3, True, "did not refuse a visible panel Single or Run", also=(12,))


@pytest.mark.parametrize("panel_note", [True, False], ids=["noted", "undisclosed"])
def test_rule_3_fetch_can_reuse_its_bracket_for_a_noted_hidden_single(
    catalog, panel_note
):
    t, observed_count = mixed_panel_single(
        catalog, read_end=6.85, fetch=True, panel_note=panel_note
    )
    assert observed_count == 1
    outcome = t.observed.results[-1]
    replacement = t.observed.records[-1]
    assert replacement.trigger_t > max(
        outcome.bracket[1], t.observed.arms[0].until_wall
    )
    t.judge(
        3,
        not panel_note,
        "omitted the note for an unobserved panel Single",
        also=(12,) if not panel_note else (),
    )
    if not panel_note:
        assert any(
            "outside its reported bracket" in problem
            for problem in t.oracle.check(t.observed)
        )


def test_rule_19_hidden_wave_cannot_reuse_mode_proof_across_a_mode_write(catalog):
    t, _ = mixed_panel_single(catalog, read_end=6.85, write_mode=True)
    t.judge(19, True, "without supported TRIGGER:A:MODE? settings for CH2")


def test_rule_19_reports_missing_ch2_reply_after_ch1_fails_mode_verification(catalog):
    t = Transcript(catalog)
    call = t.sequence("capture", "scope_capture")
    t.settings(call, trigger="AUTO")
    t.command(call, "TRIGger:A:MODe NORMAL")
    t.run(call)
    record = t.record(
        channels=frozenset({"CH1", "CH2"}),
        codes={"CH1": b"\x02\xfe", "CH2": b"\x03\xfd"},
    )
    t.transfer(call)
    query = t.command(call, "TRIGger:A:MODe?", t=3.6)
    t.observed.reads.append(ReadEvent(3.61, 1, 1, "ok", query, end_wall=3.62))
    t.transfer(call, "CH2", start=4.0)
    t.busy(end=5.0)
    t.outcome(call, label="triggered", capture_id="capture", samples=record.codes)
    problems = t.oracle.check(t.observed)
    assert problems == [
        "Rule 19 at synthetic scope step: scope_capture returned triggered without supported TRIGGER:A:MODE? settings for CH1",
        f"Evidence at synthetic scope step: trigger-mode query {query} succeeded without a recorded reply for CH2",
    ]


@pytest.fixture
def watch_machine(tmp_path, monkeypatch):
    # The intact link's machine. These histories draw only rules both scope
    # machines share; ScopeWithHangs adds link faults, none drawn here, so it
    # would record the same polls for Rule 6 to judge.
    monkeypatch.setattr(scope_machine, "STATE_ROOT", tmp_path)
    with scope_machine.started_machine(scope_machine.ScopeNoTrouble) as machine:
        yield machine


def last_query(machine, query):
    return next(
        event.detail["seq"]
        for event in reversed(machine.observer.history.sim_log)
        if event.kind == "command" and event.detail["text"] == query
    )


def check_watch_pair(machine, query, actual, refused):
    """Change just one reply in a copy of the real, count-bearing poll history."""
    history = machine.observer.history
    assert history.replies[query] == actual
    assert machine.tap.received[-2:] == ["ACQuire:STATE?", "ACQuire:NUMACq?"]
    poll = next(reversed(history.sequences))
    assert history.sequences[poll].kind == "watch"
    changed = replace(history, replies=history.replies | {query: refused})
    assert machine.observer.oracle.check(changed) == [
        f"Rule 6 at {history.step}: watch {poll!r} sent something other than the two state queries"
    ]
    machine.safety()


@pytest.mark.parametrize("changed", ["2", "0"], ids=["complete", "zero_then_one"])
def test_06_interrupted_average_keeps_its_count_until_reset(watch_machine, changed):
    machine = watch_machine
    draw = scope_machine.draw
    draw(machine, "scope_configure", {"trigger": {"mode": "normal", "source": "CH4"}})
    draw(
        machine, "scope_configure", {"acquisition": {"mode": "average", "averages": 2}}
    )
    draw(machine, "panel", "press_single")
    draw(machine, "panel", "press_force")
    draw(machine, "advance", 4)
    assert machine.sim.running
    draw(machine, "scope_configure", {"run": False})
    assert not machine.sim.record.complete
    draw(machine, "advance", 4)
    draw(machine, "scope_status")
    count = last_query(machine, "ACQuire:NUMACq?")
    draw(machine, "scope_configure", {"acquisition": {"mode": "sample"}})
    draw(machine, "advance", 1)
    draw(machine, "scope_arm", ["CH4"])
    draw(machine, "signal", True)
    draw(machine, "advance", 0.25)
    machine.advance(1)
    # Two reaches the target. A zero makes the next read of one new.
    check_watch_pair(machine, count, "1", changed)


@pytest.mark.parametrize(
    "headed,bare", [(":ACQ:NUMAC +1", "+1"), ("ACQUIRE:NUMACQ 01", "01")]
)
def test_06_delivered_headed_count_against_a_bare_count(watch_machine, headed, bare):
    machine = watch_machine
    scope_machine.rearm_after_cancel(machine)
    scope_machine.draw(machine, "signal", True)
    for _ in range(4):
        scope_machine.draw(machine, "advance", 0.25)
    machine.tap.rewrite = lambda q: (
        (lambda _: f"{headed}\n".encode()) if q == "ACQuire:NUMACq?" else None
    )
    scope_machine.draw(machine, "scope_status")
    machine.tap.rewrite = None
    count = last_query(machine, "ACQuire:NUMACq?")
    machine.advance(1)
    check_watch_pair(machine, count, headed, bare)


@pytest.mark.parametrize("poll", ["first_stopped", "count"])
def test_06_stopped_state_requires_a_space_before_the_tab(watch_machine, poll):
    machine = watch_machine
    scope_machine.rearm_after_cancel(machine)
    scope_machine.draw(machine, "signal", True)

    def headed(query):
        if query == "ACQuire:STATE?":
            return lambda _: b":ACQ:STATE \t0\n"

    if poll == "first_stopped":
        machine.tap.rewrite = headed
    scope_machine.draw(machine, "advance", 0.25)
    state = last_query(machine, "ACQuire:STATE?")
    machine.tap.rewrite = headed if poll == "count" else None
    machine.advance(1)
    if poll == "count":
        state = last_query(machine, "ACQuire:STATE?")
    check_watch_pair(machine, state, ":ACQ:STATE \t0", ":ACQ:STATE\t0")


# --- The digital lines ----------------------------------------------------------------

# D0 is bit 0 and D9 is bit 9, so the pods differ and no two samples are alike. The
# scope sends 32-bit words, high byte first. Bit 20 is above the bits that are kept.
DIGITAL_WORDS = b"\0\0\0\x01\0\0\x02\0\0\x10\x02\x01\0\0\0\0"
DIGITAL_BIN = b"\x01\0\0\x02\x01\x02\0\0"
CODES = b"\x02\xfe"


def digital_record(transcript, id=1, *, on=("D0", "D9"), channels=(), **fields):
    lines = {f"D{n}": LineState(on=f"D{n}" in on) for n in range(16)}
    collection = DigitalRecord(lines, {}, length=4, dt=8e-9, xzero=-16e-9, first=0)
    codes = {"DIG": DIGITAL_WORDS} if on else {}
    return transcript.record(
        id,
        digital=collection if on else None,
        codes=codes | dict.fromkeys(channels, CODES),
        channels=frozenset(channels),
        **fields,
    )


def digital_transfer(
    transcript,
    name,
    *,
    checks=(("D0", "1"), ("D9", "1")),
    between=None,
    on=("D0", "D9"),
    record=1,
    current=1,
    start=3.0,
):
    """The collection's transfer: the lines' checks, then WAVFrm?."""
    t = transcript
    t.command(name, "DATa:SOUrce DIGITAL", t=start - 0.2)
    t.command(name, "DATa:COMPosition:AVAILable?", "SINGULAR_YT", t=start - 0.18)
    for i, (line, reply) in enumerate(checks):
        t.command(name, f"SELect:{line}?", reply, t=start - 0.15 + 0.02 * i)
    if between is not None:
        between()
    seq = t.command(name, "WAVFrm?", t=start)
    t.observed.waveform_state[seq] = WaveformState(
        "DIG",
        bool(on),
        "SINGULAR_YT",
        frozenset({"SINGULAR_YT"}),
        current,
        lines_on=frozenset(on),
    )
    t.event(
        "waveform",
        seq=seq,
        source="DIG",
        acquisition=record,
        current=record is not None and record == current,
        composition="SINGULAR_YT",
        available=True,
    )
    t.observed.reads.append(ReadEvent(start + 0.1, 1, 1, "ok", seq, start + 0.5))
    t.observed.transfers.append(
        ("capture", "DIG", "" if record is None else str(record))
    )
    t.observed.transfer_commands["capture", "DIG"] = seq
    return seq


def digital_outcome(transcript, name, **fields):
    return transcript.outcome(
        name,
        **{
            "capture_id": "capture",
            "label": "reused",
            "count": 1,
            "samples": {"digital": DIGITAL_BIN},
            "lines": ("D0", "D9"),
            "line_times": (-16e-9, 8e-9),
            "notes": (OLDER_LINES_NOTE,),
        }
        | fields,
    )


def on_screen_lines(
    transcript, *names, count="1", tool="scope_capture", record="on_screen"
):
    """An on-screen capture, up to its count. It names D0 and D9 unless told."""
    asked = {"record": record, "channels": list(names or ("D0", "D9"))}
    call = transcript.sequence("call", tool, arguments=asked)
    if "digital" in names:  # which means the lines that read on as it starts
        for n in range(16):
            reply = "1" if n in (0, 9) else "0"
            transcript.command(call, f"SELect:D{n}?", reply, t=2.41 + n / 1000)
    transcript.command(call, "ACQuire:NUMACq?", count, t=2.5)
    return call


def replay(transcript, name, setup, t):
    """A restored setup's one command, then the identity read it waits for."""
    transcript.journal("busy", t - 0.01, until_wall=40, reason="restore")
    transcript.command(name, setup, t=t)
    seq = transcript.command(name, "*IDN?", t=t + 0.01)
    read = ReadEvent(t + 0.02, 1, 30, "ok", seq, t + 0.03)
    transcript.observed.reads.append(read)
    transcript.journal("busy_cleared", t + 0.04)


ON = (("D0", "1"), ("D9", "1"))
D9_LAST = "needs SELECT:D9? replies of 1 last before it"


@pytest.mark.parametrize(
    ("names", "checks", "after", "reason"),
    [
        pytest.param(("D0", "D9"), ON, None, None, id="checked"),
        pytest.param(("D0", "D9"), ON[:1], None, D9_LAST, id="unchecked"),
        pytest.param(("digital",), ON[:1], None, D9_LAST, id="published_only"),
        pytest.param(("D0", "D9"), (*ON[:1], ("D9", "0")), None, D9_LAST, id="off"),
        pytest.param(
            ("D0", "D9"),
            ON,
            "ACQuire:STATE?",
            "needs SELECT:D0?, SELECT:D9? replies of 1 last before it",
            id="not_last",
        ),
    ],
)
def test_02_every_published_line_reads_on_last_before_the_transfer(
    catalog, names, checks, after, reason
):
    t = Transcript(catalog)
    call = on_screen_lines(t, *names)
    digital_record(t)
    digital_transfer(
        t, call, checks=checks, between=after and (lambda: t.command(call, after, "0"))
    )
    t.busy()
    digital_outcome(t, call)
    t.judge(2, reason is not None, reason)


def test_02_a_refused_digital_read_still_needs_a_line_that_read_on(catalog):
    # A fetch whose arm wasn't seen, so nothing says which lines it was for.
    t = Transcript(catalog)
    call = t.sequence("call", "scope_fetch")
    digital_transfer(t, call, checks=())
    t.busy()
    t.outcome(call, refusal="refused")
    t.judge(2, True, "needs SELECT:D<x>? replies of 1 last before it")


@pytest.mark.parametrize(
    ("on", "panel", "reason"),
    [
        (("D0",), True, None),
        (("D0",), False, "asked for D9, which was off"),
        ((), False, "caused a simulator hang: query on an off channel"),
    ],
)
def test_02_only_the_panel_explains_a_line_off_after_its_check(
    catalog, on, panel, reason
):
    t = Transcript(catalog)
    call = on_screen_lines(t)
    digital_record(t)

    def turn_off():
        detail = {"action": "turn", "setting": "SELECT:D9", "value": "OFF"}
        t.event("panel", 2.95, origin="panel", **detail)

    digital_transfer(t, call, between=turn_off if panel else None, on=on)
    if not on:
        t.event("hang", cause="query on an off channel", connection=1)
    t.busy()
    digital_outcome(t, call)
    t.judge(2, reason is not None, reason)


WRONG_WORDS = "digital words different from the record's"
AMBIGUOUS = "has incomplete or ambiguous per-channel transfer evidence"


@pytest.mark.parametrize(
    ("published", "reason"),
    [
        pytest.param({}, None, id="as_recorded"),
        pytest.param(
            {"samples": {"digital": b"\x01\0\0\x02\x01\x02\0\x01"}},
            WRONG_WORDS,
            id="one_wrong_word",
        ),
        pytest.param(
            {"samples": {"digital": b"\0\0\x01\0\0\x02\x01\x02"}},
            WRONG_WORDS,
            id="shifted_one_sample",
        ),
        pytest.param(
            {"samples": {"digital": b"\0\x01\x02\0\x02\x01\0\0"}},
            WRONG_WORDS,
            id="pods_swapped",
        ),
        pytest.param(
            {"line_times": (-16e-9, 4e-9)},
            "digital times different from the record's",
            id="another_interval",
        ),
        pytest.param({"samples": {}}, AMBIGUOUS, id="transfer_not_published"),
    ],
)
def test_12_digital_words_lines_and_times_match_the_record(catalog, published, reason):
    t = Transcript(catalog)
    call = on_screen_lines(t)
    digital_record(t)
    digital_transfer(t, call)
    t.busy()
    digital_outcome(t, call, **published)
    t.judge(12, reason is not None, reason)


@pytest.mark.parametrize(("points", "dt"), [(125_000, 3.2e-6), (1_250_000, 3.2e-7)])
@pytest.mark.parametrize("shift", [0, 1])
def test_12_a_start_time_one_sample_off_is_caught(catalog, points, dt, shift):
    # 40 ms a division, so the trigger is half of 0.4 s after the first sample.
    t = Transcript(catalog)
    call = on_screen_lines(t)
    record = digital_record(t)
    record.digital.length, record.digital.dt, record.digital.xzero = points, dt, -0.2
    digital_transfer(t, call)
    t.busy()
    digital_outcome(t, call, line_times=(-0.2 + shift * dt, dt))
    t.judge(12, bool(shift), "digital times different from the record's")


@pytest.mark.parametrize(
    ("names", "published", "reason"),
    [
        (("CH1", "D0", "D9"), ("CH1", "D0", "D9"), None),
        (("CH1", "digital"), ("CH1", "D0", "D9"), None),
        (("digital",), ("D0",), "published D0, not D0, D9 as asked"),
        (("D0",), ("D0", "D9"), "published D0, D9, not D0 as asked"),
        (("D9", "D0"), ("D0", "D9"), "published D0, D9, not D9, D0 as asked"),
        (("CH1", "D0", "D9"), ("CH1",), "published CH1, not CH1, D0, D9 as asked"),
        (("CH1",), ("CH1", "D0"), "published CH1, D0, not CH1 as asked"),
    ],
)
def test_12_a_capture_holds_what_was_asked_in_order(catalog, names, published, reason):
    t = Transcript(catalog)
    call = on_screen_lines(t, *names)
    digital_record(t, channels=("CH1",))
    samples = {}
    if "CH1" in published:
        t.transfer(call)
        samples["CH1"] = CODES
    lines = tuple(name for name in published if name != "CH1")
    if lines:
        digital_transfer(t, call, start=5.0)
        samples["digital"] = DIGITAL_BIN
    t.busy(end=6.0)
    digital_outcome(t, call, samples=samples, lines=lines)
    t.judge(12, reason is not None, reason)


def test_12_the_channels_are_transferred_before_the_lines(catalog):
    t = Transcript(catalog)
    call = on_screen_lines(t, "D0", "CH1", "D9")
    digital_record(t, channels=("CH1",))
    digital_transfer(t, call)
    t.transfer(call, start=5.0)
    t.busy(end=6.0)
    digital_outcome(t, call, samples={"CH1": CODES, "digital": DIGITAL_BIN})
    t.judge(12, True, "transferred DIG, CH1, not CH1, DIG")


@pytest.mark.parametrize("transfers", [0, 2])
def test_12_the_lines_need_exactly_one_transfer(catalog, transfers):
    t = Transcript(catalog)
    call = on_screen_lines(t)
    digital_record(t)
    for start in (3.0, 5.0)[:transfers]:
        digital_transfer(t, call, start=start)
        t.busy(start - 0.5, start + 1)
    digital_outcome(t, call)
    t.judge(12, True, AMBIGUOUS)


@pytest.mark.parametrize(
    ("older", "words", "noted", "reason"),
    [
        (1, DIGITAL_BIN, True, None),
        (None, bytes(8), True, None),
        (1, bytes(8), True, WRONG_WORDS),
        (None, DIGITAL_BIN, True, WRONG_WORDS),
        (1, DIGITAL_BIN, False, "transferred DIG from a different acquisition"),
    ],
)
def test_12_only_a_noted_on_screen_result_keeps_older_digital_data(
    catalog, older, words, noted, reason
):
    # Every line was off as record 2 was taken, so the scope sends record 1's data.
    t = Transcript(catalog)
    call = on_screen_lines(t)
    digital_record(t, start_t=0.1, trigger_t=0.2, end_t=0.3)
    digital_record(t, 2, on=())
    digital_transfer(t, call, record=older, current=2)
    t.busy()
    notes = (OLDER_LINES_NOTE,) if noted else ()
    digital_outcome(t, call, samples={"digital": words}, notes=notes)
    t.judge(12, reason is not None, reason, also=() if noted else (5,))


@pytest.mark.parametrize(
    ("tool", "replies", "reason"),
    [
        ("scope_configure", {}, "though a tool had turned on the first line since"),
        ("scope_configure", {5: "?"}, None),  # a line it couldn't read
        ("scope_configure", {3: "1"}, None),  # on at the panel already
        ("command_set", {}, None),  # the tools can't see a direct command
        ("scope_setup_restore", {}, "though a tool had turned on the first line since"),
        ("scope_setup_restore", {5: "?"}, None),
        ("scope_setup_restore", {3: "1"}, None),  # which the restore turns off
    ],
)
def test_12_the_note_excuses_only_a_line_no_tool_could_know_of(
    catalog, tool, replies, reason
):
    t = Transcript(catalog)
    digital_record(t, start_t=0.1, trigger_t=0.2, end_t=0.3)
    digital_record(t, 2, on=())
    if 3 in replies:
        detail = {"action": "turn", "setting": "SELECT:D3", "value": "ON"}
        t.event("panel", 2.21, origin="panel", **detail)
    other = t.sequence("other", tool)
    for n in range(16):
        t.command(other, f"SELect:D{n}?", replies.get(n, "0"), t=2.22 + n / 1000)
    if tool == "scope_setup_restore":
        replay(t, other, "*RST;:SELect:D0 1;D3 0", 2.35)
    else:
        t.command(other, "SELect:D0 ON", t=2.35)
    call = on_screen_lines(t)
    digital_transfer(t, call, current=2)
    t.busy()
    digital_outcome(t, call)
    t.judge(12, reason is not None, reason)


@pytest.mark.parametrize(
    ("case", "also"),
    [  # None passes
        ("restored", None),
        ("written", None),
        ("no_write_seen", None),  # as after a restart
        ("mixed_run", None),
        ("cut", ()),
        ("channel_too", ()),
        ("average_read", ()),
        ("no_mode_read", ()),
        ("not_reused", (5, 19)),
        ("no_note", (5,)),
        ("count_too_high", ()),
        ("new_asked", ()),
        ("fetch_asked", ()),
    ],
)
def test_13_lines_alone_read_in_sample_need_no_numavg(catalog, case, also):
    # An averaged record is on screen, and the scope has been put in Sample since.
    t = Transcript(catalog)
    prepare = t.sequence("prepare", "scope_configure")
    t.command(prepare, "ACQuire:MODe AVERAGE", t=0.8)
    t.command(prepare, "ACQuire:NUMAVg 2", t=0.9)
    t.command(prepare, "ACQuire:STATE RUN", t=1.0)
    t.event("run", origin="remote", single=case != "mixed_run", restart=False)
    channels = ("CH1",) if case == "channel_too" else ()
    first = "SAM" if case == "mixed_run" else "AVE"
    digital_record(t, mode=first, channels=channels, trigger_t=1.4, end_t=1.6)
    second = {"start_t": 1.6, "trigger_t": 1.8, "end_t": 2.0, "complete": case != "cut"}
    digital_record(t, 2, mode="AVE", channels=channels, **second)
    if case in ("written", "cut"):
        t.command(t.sequence("set", "scope_configure"), "ACQuire:MODe SAMPLE", t=2.3)
    elif case not in ("no_write_seen", "mixed_run"):
        restored = t.sequence("restored", "scope_setup_restore")
        replay(t, restored, "*RST;:ACQ:MOD SAM;:SELect:D0 1;D9 1", 2.3)
    count = {"cut": 1, "count_too_high": 3}.get(case, 2)
    asked = {
        "tool": "scope_fetch" if case == "fetch_asked" else "scope_capture",
        "record": "new" if case == "new_asked" else "on_screen",
    }
    call = on_screen_lines(t, *channels, "D0", "D9", count=str(count), **asked)
    if case != "no_mode_read":
        t.command(call, "ACQuire:MODe?", "SAM", t=2.55)
    if case == "average_read":
        t.command(call, "ACQuire:MODe?", "AVE", t=2.56)
    samples = {"digital": DIGITAL_BIN}
    if channels:
        t.transfer(call, record=2, current=2)
        samples["CH1"] = CODES
    digital_transfer(t, call, record=2, current=2, start=5.0)
    t.busy(end=6.0)
    published = {"count": count, "samples": samples}
    if case == "no_note":
        published["notes"] = ()
    elif case == "not_reused":
        published["label"] = "forced"
    digital_outcome(t, call, **published)
    reason = "Average count disagrees with NUMAVG"
    t.judge(13, also is not None, reason, also=also or ())


def test_12_a_new_record_had_every_published_line_on(catalog):
    t = Transcript(catalog)
    call = t.sequence("call", "scope_capture", arguments={"channels": ["D0", "D9"]})
    t.settings(call)
    t.run(call)
    digital_record(t, on=("D0",))
    t.command(call, "TRIGger:A:MODe?", "NORM", t=2.5)
    digital_transfer(t, call)
    t.busy()
    digital_outcome(t, call, label="triggered", notes=())
    t.judge(12, True, "published D9, which was off when the record was taken")


def test_05_on_screen_lines_need_the_older_data_note(catalog):
    t = Transcript(catalog)
    call = on_screen_lines(t)
    digital_record(t)
    digital_transfer(t, call)
    t.busy()
    digital_outcome(t, call, notes=())
    t.judge(5, True, "omitted the note that the lines' data may be older")
