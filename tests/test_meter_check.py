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

    def run(
        self,
        *steps,
        label: str = "meter_configure",
        remote: str = "local",
        left: str | None = None,
    ) -> None:
        """One call, begun in ``remote`` and ``left`` in it unless given. A step is a
        line ("ADC"), a query and its reply ("RATE?=F"), a line refused ("RANGE 5!"),
        "probe", or a function given the story. A function's name sets it."""
        if label == "approved":
            self.approved()
        else:
            self.call(label, remote=remote)
        for step in steps:
            if callable(step):
                step(self)
            elif step == "probe":
                self.probe()
            elif step.endswith("!"):
                self.line(step[:-1], prompt="!>")
            elif "=" in step:
                text, _, reply = step.partition("=")
                self.line(text, reply=reply)
            elif step in ("VDC", "ADC", "AAC", "AACDC", "CONT"):
                self.line(step, function=step, secondary=None)
            elif step == "AAC2":
                self.line(step, secondary="AAC")
            else:
                self.line(step)
        self.end(remote if left is None else left)

    def findings(self) -> list[str]:
        return check(
            self.seen, self.sim_log, unit="meter", serial=SERIAL, jack=self.jack
        )


def lose_the_read_back(story):
    story.lost("FUNC1?")
    story.see("cleared", answered=True)
    story.line("*IDN?", reply=IDN["dmm4020"])


def fault_at_the_read_back(story):
    story.see("send", text="FUNC1?")
    story.see("fault", error="ContractViolation")


def refused_after_data(story):
    story.probe(prompt="!>", lines=("+1.0E-3",))


def approved(*steps):
    return {"label": "approved"}, steps


def configured(*steps):
    return {}, steps


READS = ("FUNC1?=ADC", "MOD?=0", "AUTO?=1")  # the probe's, before its range line
# Each a history of calls, and what K1 finds in it: nothing here. Each of the
# owner's exceptions holds on its own.
K1_PASSES = {
    "a primary entry probed right after it": [configured("ADC", "probe")],
    "a probe after the entry's own read-back": [
        configured("ADC", "FUNC1?=ADC", "probe")
    ],
    "a secondary entry after an accepted probe": [
        configured("ADC", "FUNC1?=ADC", "probe", "AAC2")
    ],
    "a leave after an accepted probe": [
        configured("ADC", "probe", "AAC2"),
        configured("probe", "VDC"),
    ],
    "an entry whose read-back lost its prompt": [configured("ADC", lose_the_read_back)],
    "a read-back out of its contract, then the probe": [
        configured("ADC", fault_at_the_read_back, "probe")
    ],
    "through the prompt": [approved("ADC"), approved("VDC")],
    # Neither confirms a mismatch: the next entry is ordinary.
    "a range line refused outside a probe": [
        approved("ADC"),
        ({"label": "command_set"}, ("RANGE 5!",)),
        approved("VDC"),
        configured("ADC", "probe"),
    ],
    "a probe refused after a line of data": [
        configured("ADC", refused_after_data),
        approved("VDC"),
        configured("ADC", "probe"),
    ],
    # Inconclusive, but a probe went out right after the entry.
    "a probe whose read-back is lost": [
        configured("ADC", *READS, "RANGE 5", lambda story: story.lost("RANGE1?"))
    ],
    "a probe stopped at a garbled read": [
        configured(
            "ADC", "FUNC1?=ADC", "FUNC2?!", "FUNC1?=ADC", "MOD?=0", "AUTO?=garbled"
        )
    ],
    # Only the server's change after a host line is Beamfind's.
    "a function changed at the panel during a call": [
        (
            {"label": "meter_read"},
            ("VAL?=+1.0E+0", lambda story: story.set("function", "ADC", "panel")),
        )
    ],
}


def history(calls, profile="dmm4020", jack="10A"):
    story = Story(jack=jack)
    story.connect(profile)
    for how, steps in calls:
        story.run(*steps, **how)
    return story.findings()


@pytest.mark.parametrize("case", K1_PASSES)
def test_k1_each_exception_holds_on_its_own(case):
    assert history(K1_PASSES[case]) == []


def test_k1_a_relay_crossing_logged_late_is_not_beamfinds():
    """A relay crossing the simulated meter makes by itself, which it logs after a
    later line it receives: the check never takes the simulator's current-path
    events for Beamfind's changes, which it reads from function changes alone."""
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


ENTERED = "K1: ADC entered on the primary unmarked: "
SECONDARY = "K1: AAC entered on the secondary unmarked: "
LEFT = "K1: ADC left on the primary (to VDC) unmarked: "
NOT_DMM4020 = "the profile is fluke45, not dmm4020"
NO_PROBE_LEFT = (
    "no accepted probe in a current primary came before it in the call with the"
    " function unchanged since"
)
FLUKE_45, OTHER_JACK = {"profile": "fluke45"}, {"jack": "mA"}
# Each condition of the exceptions missing: the calls, what K1 finds, and the meter
# if it isn't a DMM4020 on its 10 A jack. A probe right after an entry meets it,
# accepted or not. Only an accepted one, read back in the same call, lets a leave
# go unmarked.
K1_FOUND = {
    "an entry on another profile": (
        [configured("ADC")],
        [f"{ENTERED}{NOT_DMM4020}"],
        FLUKE_45,
    ),
    "an entry on another jack": (
        [configured("ADC", "probe")],
        [f"{ENTERED}the jack declared is mA, not 10A"],
        OTHER_JACK,
    ),
    "an entry after a confirmed mismatch": (
        [
            configured("ADC", lambda story: story.probe(prompt="!>")),
            approved("VDC"),
            configured("ADC", "probe"),
        ],
        [f"{ENTERED}a mismatch was confirmed"],
    ),
    "an entry into AC+DC current": (
        [configured("AACDC", "probe")],
        ["K1: AACDC entered on the primary unmarked: AC+DC current is never probed"],
    ),
    "an entry with another setter after it": (
        [configured("ADC", "RATE F")],
        [f"{ENTERED}RATE F came after it, not the probe"],
    ),
    "an entry with a range line but not the probe's reads": (
        [configured("ADC", "RANGE 5", "RANGE1?=5")],
        [f"{ENTERED}RANGE 5 came after it, not the probe"],
    ),
    "an entry with nothing after it": (
        [configured("ADC")],
        [f"{ENTERED}no probe came right after it in the call"],
    ),
    "a secondary entry beside a voltage": (
        [configured("AAC2")],
        [
            (
                f"{SECONDARY}the primary is VDC; no accepted probe came before it in the"
                " call"
            )
        ],
    ),
    "a secondary entry after an earlier call's probe": (
        [configured("ADC", "probe"), configured("AAC2")],
        [f"{SECONDARY}no accepted probe came before it in the call"],
    ),
    "a leave on another profile": (
        [approved("ADC"), configured("VDC")],
        [f"{LEFT}{NOT_DMM4020}; {NO_PROBE_LEFT}"],
        FLUKE_45,
    ),
    "a leave after an earlier call's probe": (
        [configured("ADC", "probe"), configured("VDC")],
        [f"{LEFT}{NO_PROBE_LEFT}"],
    ),
    "a leave after a refused probe": (
        [configured("ADC", lambda story: story.probe(prompt="!>"), "VDC")],
        [f"{LEFT}{NO_PROBE_LEFT}"],
    ),
    "a leave after a probe never read back": (
        [configured("ADC", lambda story: story.probe(read_back=False), "VDC")],
        [f"{LEFT}{NO_PROBE_LEFT}"],
    ),
    "a leave after a probe read back in a later call": (
        [
            configured("ADC", *READS, "RANGE 5"),
            configured("RANGE1?=5", "AUTO", "VDC"),
        ],
        [f"{LEFT}{NO_PROBE_LEFT}"],
    ),
    "a range line in a current function on the Fluke 45": (
        [approved("ADC"), configured("RANGE 2")],
        [
            (
                "K1: RANGE 2 sent unmarked on the Fluke 45 profile with ADC/None on the"
                " displays"
            )
        ],
        FLUKE_45,
    ),
}


@pytest.mark.parametrize("case", K1_FOUND)
def test_k1_a_current_path_change_needs_the_prompt_or_an_exception(case):
    calls, found, *meter = K1_FOUND[case]
    assert history(calls, **(meter[0] if meter else {})) == found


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


def panel(**sets):
    def press(story):
        for name, new in sets.items():
            story.set(name, new, "panel")

    return press


@pytest.mark.parametrize("how", ["panel", "power cycle"])
def test_k5_no_setter_after_a_takeover_while_held_until_reclaim(how):
    """K5 judges from the replies Beamfind read: a clean read at a held call's start
    that differs from what Beamfind last read is a takeover, and so is a power
    cycle while held. The hand-back's LOCS may still go out."""
    story = Story()
    story.connect()
    story.run("REMS", "RATE F", "RATE?=F", left="held")
    if how == "panel":
        panel(rate="M")(story)  # after the local key
        story.run("RATE?=M", "TRIGGER 2", remote="held", left="unknown")
    else:
        story.event("power", "power", partial="", dropped=[])
        idn = f"*IDN?={IDN['dmm4020']}"
        story.run(idn, "TRIGGER 2", remote="held", left="unknown")
    story.run("LOCS", label="hand-back", remote="unknown", left="local")
    story.see("reclaim")
    story.run("TRIGGER 1")
    [finding] = story.findings()
    why = "rate read 'M', not 'F', while held)" if how == "panel" else "a power cycle"
    assert finding.startswith(f"K5: TRIGGER 2 sent after a takeover ({why}")


# What was read before the call that held it, what it did, what the panel did, and
# what the next call read before its setter: none of it a takeover.
NO_TAKEOVER = {
    "changes put back": (
        ("RATE?=S", "TRIGGER?=1"),
        ("REMS", "RATE?=S"),
        [panel(rate="F"), panel(rate="S"), panel(trigger=2), panel(trigger=1)],
        ("RATE?=S", "TRIGGER?=1"),
    ),
    # A setter leaves every setting unknown until it's read again.
    "a setting first read in the held call": (
        ("TRIGGER?=1",),
        ("REMS", "AUTO"),
        [panel(trigger=2)],
        ("TRIGGER?=2",),
    ),
    "a range in autorange": (
        ("AUTO?=0", "RANGE1?=3"),
        ("REMS", "AUTO", "AUTO?=1", "RANGE1?=3"),
        [panel(range_code=6)],
        ("AUTO?=1", "RANGE1?=6"),
    ),
    "a secondary's reply garbled": (
        ("FUNC2?!",),
        ("REMS",),
        [panel(secondary="VDC")],
        ("FUNC2?=garbled",),
    ),
    "a secondary's query refused": (
        ("FUNC2?!",),
        ("REMS",),
        [panel(secondary="VDC")],
        (lambda story: story.line("FUNC2?", prompt="?>"),),
    ),
    "a secondary put back": (
        ("FUNC2?!",),
        ("REMS",),
        [panel(secondary="VDC"), panel(secondary=None)],
        ("FUNC2?!",),
    ),
    # It reads F in continuity, whatever is stored.
    "a rate in continuity": (
        (),
        ("REMS", "RATE S", "CONT", "RATE?=F"),
        [panel(rate="M")],
        ("RATE?=F",),
    ),
}


@pytest.mark.parametrize("case", NO_TAKEOVER)
def test_k5_what_isnt_a_takeover(case):
    before, held, presses, after = NO_TAKEOVER[case]
    story = Story()
    story.connect()
    story.run(*before, label="meter_status")
    story.run(*held, left="held")
    for press in presses:
        press(story)
    story.run(*after, "TRIGGER 2", remote="held")
    assert story.findings() == []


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
