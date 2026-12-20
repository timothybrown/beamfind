"""The meter check's own rules, K1 to K6, each failing on one synthetic violation.

Each test writes a short story in both logs by hand (``Story``): a connection and
calls that pass, then the one step that breaks the rule, and the finding it gives.
The passing case of every rule is also what the ordinary meter tests check: the
conformance rig and the meter's App tests run the check over their own logs.
"""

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
        self.state = {"function": "VDC", "secondary": None, "modifiers": 0, "esr": 0}

    def event(self, kind: str, origin: str = "server", **detail) -> None:
        self.sim_log.append(SimEvent(len(self.sim_log), origin, kind, detail))

    def see(self, kind: str, **detail) -> None:
        self.seen.append(Seen(kind, len(self.sim_log), detail))

    def set(self, field: str, new, origin: str = "server") -> None:
        old = self.state.get(field)
        self.state[field] = new
        self.event("set", origin, field=field, old=old, new=new)

    def line(self, text: str, *, prompt: str = "=>", reply: str | None = None, **sets):
        """The host sends ``text``; the meter runs it, making ``sets``, and answers."""
        self.see("send", text=text)
        self.event("line", text=text)
        if prompt == "=>":
            for field, new in sets.items():
                self.set(field, new)
        self.event("prompt", prompt=prompt, reply=reply)
        self.see("reply", prompt=prompt, text=reply)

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

    def probe(self, function: str = "ADC", *, prompt: str = "=>") -> None:
        code = {"ADC": "5", "AAC": "3"}[function]
        self.line(f"RANGE {code}", prompt=prompt)
        if prompt == "=>":
            self.line("RANGE1?", reply=code)
            self.line("AUTO")

    def findings(self) -> list[str]:
        return check(
            self.seen, self.sim_log, unit="meter", serial=SERIAL, jack=self.jack
        )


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
    # Through the prompt, nothing else is needed.
    story.approved()
    story.line("VDC", function="VDC")
    story.end()
    assert story.findings() == []
    # A relay crossing the simulated meter makes by itself, which it logs after a
    # later line it receives, is no change of Beamfind's.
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

    def secondary_without_probe(story):
        story.call("meter_configure")
        story.line("ADC", function="ADC")
        story.probe()
        story.end()
        story.call("meter_configure")
        story.line("AAC2", secondary="AAC")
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
    assert broken(secondary_without_probe) == [
        (
            "K1: AAC entered on the secondary unmarked: no accepted probe came"
            " before it in the call"
        )
    ]
    assert broken(fluke45_range) == [
        (
            "K1: RANGE 2 sent unmarked on the Fluke 45 profile with ADC/None on"
            " the displays"
        )
    ]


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


def test_k5_no_setter_after_a_takeover_while_held_until_reclaim():
    story = Story()
    story.connect()
    story.call("meter_configure")
    story.line("REMS")
    story.line("RATE F")
    story.end(remote="held")
    story.set("rate", "S", "panel")  # after the local key
    story.call("meter_configure", remote="held")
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
        (
            "K5: TRIGGER 2 sent after a takeover (rate changed at the panel at t=9"
            " while held)"
        )
    ]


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
