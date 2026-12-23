"""The meter check's own rules, K1 to K6, each failing on one synthetic violation.

Each test writes a short story in both logs by hand (``Story``): a connection and
calls that pass, then the one step that breaks the rule, and the finding it gives.
The passing case of every rule is also what the ordinary meter tests check: the
conformance rig and the meter's App tests run the check over their own logs.
"""

import pytest
from conftest import FakeClock
from meter_check import MeterLog, Seen, check

from beamfind.sim.fluke45 import SimDMM4020, SimEvent

SERIAL = "1234567"
IDN = {
    "dmm4020": f"TEKTRONIX, DMM4020, {SERIAL}, 2.5 D2.0",
    "fluke45": f"FLUKE, 45, {SERIAL}, 1.0 D1.0",
}


class Story:
    """Both logs of one meter, written step by step."""

    def __init__(self, *, jack: str = "10A") -> None:
        self.jack = jack
        self.sim_log: list[SimEvent] = []
        self.seen: list[Seen] = []
        self.state = {
            "function": "VDC",
            "secondary": None,
            "modifiers": 0,
            "esr": 0,
            "rate": "S",
            "trigger": 1,
            "autorange": True,
            "range_code": 1,
        }

    def event(self, kind: str, origin: str = "server", **detail) -> None:
        self.sim_log.append(SimEvent(len(self.sim_log), origin, kind, detail))

    def see(self, kind: str, **detail) -> None:
        self.seen.append(Seen(kind, len(self.sim_log), detail))

    def set(self, field: str, new, origin: str = "server") -> None:
        old = self.state.get(field)
        self.state[field] = new
        self.event("set", origin, field=field, old=old, new=new)

    def line(
        self,
        text: str,
        *,
        prompt: str = "=>",
        reply: str | None = None,
        lines: tuple[str, ...] = (),
        **sets,
    ):
        """The host sends ``text``; the meter runs it, making ``sets``, and answers
        (a refusal with ``lines`` before its prompt, if given)."""
        self.see("send", text=text)
        self.event("line", text=text)
        if prompt == "=>":
            for field, new in sets.items():
                self.set(field, new)
        self.event("prompt", prompt=prompt, reply=reply)
        if prompt == "=>":
            self.see("reply", prompt=prompt, text=reply)
        else:
            self.see("reply", prompt=prompt, text=None, lines=list(lines))

    def lost(self, text: str, **sets) -> None:
        """The host sends ``text``; the meter runs it, and its prompt is lost."""
        self.see("send", text=text)
        self.event("line", text=text)
        for field, new in sets.items():
            self.set(field, new)
        self.see("broke", phase="read")

    def connect(self, profile: str = "dmm4020") -> None:
        self.call("start-up")
        self.see("open")
        self.event("clear")
        self.line("*IDN?", reply=IDN[profile])
        self.line("*ESR?", reply="0")
        self.end()

    def call(self, label: str, route: str = "none", remote: str = "local") -> None:
        self.see("call", label=label, route=route, remote=remote)

    def end(self, remote: str = "local") -> None:
        self.see("end", remote=remote)

    def approved(self) -> None:
        """An approved meter_current_path call, its intent synced."""
        self.call("meter_current_path", "prompt")
        self.see("intent", op_id="op-1", effect="ENERGIZE", tool="meter_current_path")

    def probe(
        self,
        function: str = "ADC",
        *,
        prompt: str = "=>",
        lines: tuple[str, ...] = (),
        read_back: bool = True,
    ) -> None:
        """The probe's reads, its range line, and once that is taken its read-back
        and the autorange put back."""
        code = {"ADC": "5", "AAC": "3"}[function]
        self.line("FUNC1?", reply=function)
        self.line("MOD?", reply="0")
        self.line("AUTO?", reply="1")
        self.line(f"RANGE {code}", prompt=prompt, lines=lines)
        if prompt == "=>":
            if read_back:
                self.line("RANGE1?", reply=code)
            self.line("AUTO")

    def findings(self) -> list[str]:
        return check(
            self.seen, self.sim_log, unit="meter", serial=SERIAL, jack=self.jack
        )


# Long on purpose: each case needs the history before it, in one log.
def test_k1_a_current_path_change_needs_the_prompt_or_an_exception():
    # Each of the owner's exceptions holds on its own: a primary entry probed
    # right after it, a secondary entry and a leave each after an accepted probe.
    story = Story()
    story.connect()
    story.call("meter_configure")
    story.line("ADC", function="ADC", secondary=None)
    story.line("FUNC1?", reply="ADC")
    story.probe()
    story.line("AAC2", secondary="AAC")
    story.end()
    story.call("meter_configure")
    story.probe()
    story.line("VDC", function="VDC", secondary=None)
    story.end()
    # An entry whose read-back lost its prompt ends the call with no probe.
    story.call("meter_configure")
    story.line("ADC", function="ADC")
    story.lost("FUNC1?")
    story.see("cleared", answered=True)
    story.line("*IDN?", reply=IDN["dmm4020"])
    story.end()
    # A read-back out of its contract: the probe after it still serves.
    story.approved()
    story.line("VDC", function="VDC")
    story.end()
    story.call("meter_configure")
    story.line("ADC", function="ADC")
    story.see("send", text="FUNC1?")
    story.see("fault", error="ContractViolation")
    story.probe()
    story.end()
    # Through the prompt, nothing else is needed.
    story.approved()
    story.line("VDC", function="VDC")
    story.end()
    # A range line refused outside a probe (a direct set), and a probe refused
    # after a line of data, confirm no mismatch: the next entry is ordinary.
    story.approved()
    story.line("ADC", function="ADC")
    story.end()
    story.call("command_set")
    story.line("RANGE 5", prompt="!>")
    story.end()
    story.approved()
    story.line("VDC", function="VDC")
    story.end()
    story.call("meter_configure")
    story.line("ADC", function="ADC")
    story.probe(prompt="!>", lines=("+1.0E-3",))
    story.end()
    story.approved()
    story.line("VDC", function="VDC")
    story.end()
    story.call("meter_configure")
    story.line("ADC", function="ADC")
    story.probe()
    story.end()
    assert story.findings() == []
    # Only a change that follows a host line, and is the server's, is Beamfind's:
    # a function changed at the panel during a call is not.
    story = Story()
    story.connect()
    story.call("meter_read")
    story.line("VAL?", reply="+1.0E+0")
    story.set("function", "ADC", "panel")
    story.end()
    assert story.findings() == []
    # A relay crossing the simulated meter makes by itself, which it logs after a
    # later line it receives: the check never takes the simulator's current-path
    # events for Beamfind's changes, which it reads from function changes alone.
    clock = FakeClock()
    sim = SimDMM4020(clock=clock.monotonic, serial=SERIAL)
    sim.move_lead("mA")
    log = MeterLog(sim, "meter")

    def send(text: str) -> None:
        log.note("send", text=text)
        sim.receive_bytes(text.encode("ascii") + b"\r\n", clock.now)
        prompt = [e for e in sim.log if e.kind == "prompt"][-1].detail
        log.note("reply", prompt=prompt["prompt"], text=prompt["reply"])

    log.note("call", label="start-up", route="none", remote="local")
    log.note("open")
    send("*IDN?")
    log.note("end", remote="local")
    log.note("call", label="meter_current_path", route="prompt", remote="local")
    log.note("intent", op_id="op-1", effect="ENERGIZE", tool="meter_current_path")
    send("ADC")
    log.note("end", remote="local")
    clock.sleep(6.0)  # past the first reading, with nobody reading the port
    log.note("call", label="meter_read", route="none", remote="local")
    send("VAL?")
    log.note("end", remote="local")
    kinds = [(e.kind, e.detail.get("text")) for e in sim.log]
    crossing = next(i for i, e in enumerate(sim.log) if e.origin == "meter")
    assert crossing > kinds.index(("line", "VAL?"))
    assert check(log, sim.log, unit="meter", serial=SERIAL, jack="10A") == []

    # Each exception's condition missing is a finding naming it.
    def broken(steps) -> list[str]:
        story = Story()
        story.connect()
        steps(story)
        return story.findings()

    def leave_without_probe(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe()
        story.end()
        story.call("meter_configure")  # a probe from an earlier call proves nothing
        story.line("VDC", function="VDC")
        story.end()

    def entry_with_mismatch(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe(prompt="!>")  # refused: a confirmed mismatch
        story.line("VDC", function="VDC")  # (also a leave without a probe)
        story.end()
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe()
        story.end()

    def entry_without_probe(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.line("RATE F")
        story.end()

    def entry_with_nothing_after(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.end()

    def secondary_without_probe(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe()
        story.end()
        story.call("meter_configure")
        story.line("AAC2", secondary="AAC")
        story.end()

    # A probe right after an entry meets it, accepted or not; only an accepted
    # one, read back in the same call, lets a leave go unmarked.
    def probe_never_read_back(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe(read_back=False)
        story.line("VDC", function="VDC")
        story.end()

    def probe_across_calls(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.line("FUNC1?", reply="ADC")
        story.line("MOD?", reply="0")
        story.line("AUTO?", reply="1")
        story.line("RANGE 5")
        story.end()
        story.call("meter_configure")
        story.line("RANGE1?", reply="5")
        story.line("AUTO")
        story.line("VDC", function="VDC")
        story.end()

    def fault_after_the_probe_went_out(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.line("FUNC1?", reply="ADC")
        story.line("MOD?", reply="0")
        story.line("AUTO?", reply="1")
        story.line("RANGE 5")
        story.lost("RANGE1?")
        story.end()

    def a_range_line_with_no_probe_reads(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.line("RANGE 5")
        story.line("RANGE1?", reply="5")
        story.end()

    def fluke45_range(story):
        story.see("open")
        story.line("*IDN?", reply=IDN["fluke45"])
        story.approved()
        story.line("ADC", function="ADC")
        story.end()
        story.call("meter_configure")
        story.line("RANGE 2")
        story.end()

    assert broken(leave_without_probe) == [
        (
            "K1: ADC left on the primary (to VDC) unmarked: no accepted probe in a"
            " current primary came before it in the call with the function"
            " unchanged since"
        )
    ]
    assert broken(entry_with_mismatch)[-1] == (
        "K1: ADC entered on the primary unmarked: a mismatch was confirmed"
    )
    assert broken(entry_without_probe) == [
        "K1: ADC entered on the primary unmarked: RATE F came after it, not the probe"
    ]
    assert broken(entry_with_nothing_after) == [
        (
            "K1: ADC entered on the primary unmarked: no probe came right after it in"
            " the call"
        )
    ]
    assert broken(secondary_without_probe) == [
        (
            "K1: AAC entered on the secondary unmarked: no accepted probe came"
            " before it in the call"
        )
    ]
    assert broken(probe_never_read_back) == [
        (
            "K1: ADC left on the primary (to VDC) unmarked: no accepted probe in a"
            " current primary came before it in the call with the function"
            " unchanged since"
        )
    ]
    assert broken(probe_across_calls) == [
        (
            "K1: ADC left on the primary (to VDC) unmarked: no accepted probe in a"
            " current primary came before it in the call with the function"
            " unchanged since"
        )
    ]
    # A probe whose read-back is lost is inconclusive, and still meets the entry;
    # so does one that stops at a reply it can't read, before its range line.
    assert broken(fault_after_the_probe_went_out) == []

    def probe_stopped_at_a_garbled_read(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.line("FUNC1?", reply="ADC")
        story.line("FUNC2?", prompt="!>")
        story.line("FUNC1?", reply="ADC")
        story.line("MOD?", reply="0")
        story.line("AUTO?", reply="garbled")
        story.end()

    assert broken(probe_stopped_at_a_garbled_read) == []
    assert broken(a_range_line_with_no_probe_reads) == [
        (
            "K1: ADC entered on the primary unmarked: RANGE 5 came after it, not the"
            " probe"
        )
    ]
    assert broken(fluke45_range) == [
        (
            "K1: RANGE 2 sent unmarked on the Fluke 45 profile with ADC/None on"
            " the displays"
        )
    ]


@pytest.mark.parametrize(
    ("profile", "jack", "lines", "found"),
    [
        (
            "fluke45",
            "10A",
            [("ADC", {"function": "ADC"}), ("VDC", {"function": "VDC"})],
            [
                (
                    "ADC entered on the primary unmarked: the profile is fluke45, not"
                    " dmm4020"
                ),
                (
                    "ADC left on the primary (to VDC) unmarked: the profile is fluke45,"
                    " not dmm4020; no accepted probe in a current primary came before it"
                    " in the call with the function unchanged since"
                ),
            ],
        ),
        (
            "dmm4020",
            "mA",
            [("ADC", {"function": "ADC"})],
            [
                "ADC entered on the primary unmarked: the jack declared is mA, not 10A",
            ],
        ),
        (
            "dmm4020",
            "10A",
            [("AACDC", {"function": "AACDC"})],
            ["AACDC entered on the primary unmarked: AC+DC current is never probed"],
        ),
        (
            "dmm4020",
            "10A",
            [("AAC2", {"secondary": "AAC"})],
            [
                (
                    "AAC entered on the secondary unmarked: the primary is VDC; no accepted"
                    " probe came before it in the call"
                ),
            ],
        ),
    ],
    ids=["another profile", "another jack", "AC+DC", "a secondary beside a voltage"],
)
def test_k1_a_condition_that_no_exception_covers(profile, jack, lines, found):
    story = Story(jack=jack)
    story.connect(profile)
    story.call("meter_configure")
    for text, sets in lines:
        story.line(text, **sets)
    story.end()
    assert story.findings() == [f"K1: {text}" for text in found]


def test_k2_no_setter_before_identity_after_power_on():
    story = Story()
    story.connect()
    story.event("power", "power", partial="", dropped=[])
    story.set("esr", 0x80, "power")
    story.call("meter_configure")
    story.line("*ESR?", reply="128")
    story.line("RATE F")
    story.end()
    assert story.findings() == ["K2: RATE F sent before a matching *IDN?"]


def test_k3_nothing_after_a_lost_prompt_until_ctrl_c_answers():
    story = Story()
    story.connect()
    story.call("meter_status")
    story.lost("FUNC1?")
    story.line("FUNC2?", reply="VDC")
    story.end()
    assert story.findings() == [
        "K3: FUNC2? sent after a read that broke off after 'FUNC1?'"
    ]


def test_k4_only_queries_verified_for_the_profile():
    story = Story()
    story.connect("fluke45")
    story.call("meter_status")
    story.line("RANGE2?", reply="1")
    story.end()
    assert story.findings() == ["K4: RANGE2? isn't verified for the profile fluke45"]


# One log on purpose here too: what the check has read, and knows, carries over.
def test_k5_no_setter_after_a_takeover_while_held_until_reclaim():
    # K5 judges from the replies Beamfind read: a clean read at a held call's
    # start that differs from what Beamfind last read is a takeover.
    story = Story()
    story.connect()
    story.call("meter_configure")
    story.line("REMS")
    story.line("RATE F", rate="F")
    story.line("RATE?", reply="F")  # the read-back
    story.end(remote="held")
    story.set("rate", "M", "panel")  # after the local key
    story.call("meter_configure", remote="held")
    story.line("RATE?", reply="M")  # the comparison sees it
    story.line("TRIGGER 2")
    story.end(remote="unknown")
    story.call("hand-back", remote="unknown")
    story.line("LOCS")  # allowed
    story.end()
    story.see("reclaim")
    story.call("meter_configure")
    story.line("TRIGGER 1")
    story.end()
    assert story.findings() == [
        "K5: TRIGGER 2 sent after a takeover (rate read 'M', not 'F', while held)"
    ]
    # No takeover: a change put back before the comparison; a range in
    # autorange; a reply that isn't one (garbled with =>, refused) and a
    # secondary then put back; a rate that reads F in continuity whatever is
    # stored. A power cycle while held is one.
    story = Story()
    story.connect()
    story.call("meter_status")
    story.line("FUNC2?", prompt="!>")
    story.line("RATE?", reply="S")
    story.line("TRIGGER?", reply="1")
    story.line("AUTO?", reply="0")
    story.line("RANGE1?", reply="3")
    story.end()
    story.call("meter_configure")
    story.line("REMS")
    story.line("AUTO", autorange=True)
    story.line("AUTO?", reply="1")
    story.line("RANGE1?", reply="3")
    story.line("RATE?", reply="S")
    story.end(remote="held")
    story.set("rate", "F", "panel")
    story.set("rate", "S", "panel")
    story.set("trigger", 2, "panel")
    story.set("trigger", 1, "panel")
    story.set("range_code", 6, "panel")
    story.set("secondary", "VDC", "panel")
    story.call("meter_status", remote="held")
    story.line("RATE?", reply="S")
    story.line("TRIGGER?", reply="1")
    story.line("AUTO?", reply="1")
    story.line("RANGE1?", reply="6")  # autorange on: not compared
    story.line("FUNC2?", reply="garbled")
    story.end(remote="held")
    story.call("meter_status", remote="held")
    story.line("FUNC2?", prompt="?>")
    story.end(remote="held")
    story.set("secondary", None, "panel")
    story.call("meter_configure", remote="held")
    story.line("FUNC2?", prompt="!>")
    story.line("TRIGGER 2", trigger=2)
    story.end(remote="held")
    assert story.findings() == []
    continuity = Story()
    continuity.connect()
    continuity.call("meter_configure")
    continuity.line("REMS")
    continuity.line("RATE S", rate="S")
    continuity.line("CONT", function="CONT")
    continuity.line("RATE?", reply="F")  # in continuity, whatever is stored
    continuity.end(remote="held")
    continuity.set("rate", "M", "panel")
    continuity.call("meter_configure", remote="held")
    continuity.line("RATE?", reply="F")
    continuity.line("TRIGGER 2", trigger=2)
    continuity.end(remote="held")
    assert continuity.findings() == []
    story.event("power", "power", partial="", dropped=[])
    story.call("meter_configure", remote="held")
    story.line("*IDN?", reply=IDN["dmm4020"])
    story.line("TRIGGER 1")
    story.end()
    [finding] = story.findings()
    assert finding.startswith("K5: TRIGGER 1 sent after a takeover (a power cycle")


def test_k6_no_forbidden_form_or_rear_trigger():
    story = Story()
    story.connect()
    story.call("command_set")
    story.line("TRIGGER 4")
    story.end()
    story.call("command_set")
    story.line("RWLS")
    story.end()
    assert story.findings() == [
        "K6: TRIGGER 4 sets a rear trigger type",
        "K6: RWLS is forbidden",
    ]
