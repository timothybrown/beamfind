"""The meter check's own rules, K2 to K6, each failing on one synthetic violation.

Each test writes a short story in both logs by hand (``Story``): a connection and
calls that pass, then the one step that breaks the rule, and the finding it gives.
The passing case of every rule is also what the ordinary meter tests check: the
conformance rig and the meter's App tests run the check over their own logs.
"""

from meter_check import Seen, check

from beamfind.sim.fluke45 import SimEvent

SERIAL = "1234567"
IDN = {
    "dmm4020": f"TEKTRONIX, DMM4020, {SERIAL}, 2.5 D2.0",
    "fluke45": f"FLUKE, 45, {SERIAL}, 1.0 D1.0",
}


class Story:
    """Both logs of one meter, written step by step."""

    def __init__(self) -> None:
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

    def findings(self) -> list[str]:
        return check(self.seen, self.sim_log, unit="meter", serial=SERIAL)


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
