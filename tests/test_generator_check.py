"""The generator check's own rules, G1 to G7.

Short logs written by hand (``Story``) exercise each rule with passing calls and
synthetic violations. The simulator supplies the modulation playback case.
``ScopeBench`` also checks G1 to G6 on every step.
"""

import pytest
from generator_check import GeneratorLog, Seen, check

from beamfind.sim.tek_afg import SimTekAFG

SERIAL = "1234567"
IDN = f"TEKTRONIX,AFG2021,{SERIAL},SCPI:99.0 FV:1.1.9"
LIMITS = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
SESSION, OTHER = "session A", "session B"
START = 1_800_000_000.0


class Story:
    """One generator's log, written step by step. The simulated generator starts
    off at High Z, showing a 1 Vpp sine at 0 V offset."""

    def __init__(self) -> None:
        self.t = START
        self.seen: list[Seen] = []
        self.state = {
            "on": False,
            "shape": "SIN",
            "load": float("inf"),
            "amplitude": "1.0",
            "offset": "0.0",
        }
        self.see("limits", limits=LIMITS)
        self.sim("start", "start", "")

    def see(self, kind: str, **detail) -> None:
        self.seen.append(Seen(kind, self.t, detail))

    def later(self, seconds: float) -> None:
        self.t += seconds

    def sim(self, origin: str, event: str, detail: str, **state) -> None:
        self.state = self.state | state
        self.see("sim", origin=origin, event=event, detail=detail, state=self.state)

    def findings(self) -> list[str]:
        return check(self.seen, unit="afg", serial=SERIAL)

    # The link

    def write(self, text: str) -> None:
        self.see("write", text=text + "\n")

    def query(self, text: str, reply: str) -> None:
        self.write(text)
        self.see("read", data=reply + "\n")

    def resync(self) -> None:
        self.write("*IDN?")
        self.see("raw", data=IDN + "\n")
        self.write("*IDN?")
        self.see("raw", data="")

    def connect(self) -> None:
        self.see("open")
        self.resync()
        self.query("*IDN?", IDN)

    def set(self, text: str, **state) -> None:
        """A setter the generator runs, leaving ``state``."""
        self.write(text)
        self.sim("server", "write", text, **state)

    def output(self, on: bool, origin: str = "server") -> None:
        word = "ON" if on else "OFF"
        if origin == "server":
            self.write(f"OUTPut1 {word}")
        self.sim(origin, "output", word.lower(), on=on)
        if origin == "server":
            self.sim("server", "write", f"OUTPut1 {word}")

    # The service

    def call(
        self,
        label: str,
        route: str = "prompt",
        session: str = SESSION,
        made: int | None = None,
    ):
        grant = "g-1" if route == "arming" else None
        by = {"route": route, "session": session, "grant_id": grant}
        self.see("call", label=label, made=made, **by)

    def grant(self, session=SESSION, channel="CH1", high=0.6, lasts=60) -> None:
        """A grant that ``session`` was given, for ``lasts`` seconds."""
        ranges = {channel: {"high": high, "low": -0.5}}
        expires = self.t + lasts
        self.see("grant", id="g-1", session=session, ranges=ranges, expires=expires)

    def new_grant_asked(self) -> None:
        """The session asked for another grant, which ends its own."""
        self.see("arm", session=SESSION)

    def end(self) -> None:
        self.see("end")

    def intent(self, op_id: str, high: float, low: float, timer_s: float) -> None:
        self.see(
            "intent",
            op_id=op_id,
            effect="ENERGIZE",
            tool="afg_output_on",
            label="afg_output_on",
            detail={
                "envelope": {"CH1": {"high": high, "low": low}},
                "service_timer": {
                    "channels": ["CH1"],
                    "timer_s": timer_s,
                    "deadline_wall": None if timer_s is None else self.t + timer_s,
                },
            },
        )

    def turn_on(
        self,
        op_id: str,
        high: float,
        low: float,
        timer_s: float = 60,
        *,
        label: str = "afg_output_on",
        route: str = "prompt",
        made: int | None = None,
        stopped: bool = False,
    ):
        self.call(label, route, made=0 if stopped else made)
        self.query("OUTPut1?", "0")
        self.intent(op_id, high, low, timer_s)
        self.output(True)
        if stopped:
            self.see("stopped")
        self.query("OUTPut1?", "1")
        self.see("outcome", op_id=op_id, status="done")
        self.end()

    def set_live(self, op_id: str, high: float, low: float) -> None:
        """An approved set_live begun, up to its synced intent."""
        self.call("afg_set_live")
        self.see(
            "intent",
            op_id=op_id,
            effect="ENERGIZE",
            detail={"envelope": {"CH1": {"high": high, "low": low}}},
        )

    def turn_off(self) -> None:
        self.call("afg_output_off")
        self.output(False)
        self.query("OUTPut1?", "0")
        self.end()


def test_g1_an_on_before_the_intent():
    story = Story()
    story.connect()
    story.turn_on("op-1", high=0.55, low=-0.5)
    story.turn_off()
    # A panel turn-on is not Beamfind's: no finding.
    story.output(True, origin="panel")
    story.output(False, origin="panel")
    assert story.findings() == []
    story.call("afg_output_on")
    story.query("OUTPut1?", "0")
    story.output(True)
    story.intent("op-2", high=0.55, low=-0.5, timer_s=60)
    story.end()
    assert story.findings() == ["G1: CH1 turned on before afg_output_on's intent"]


LIVE_LOW = "SOURce1:VOLTage:LEVel:IMMediate:LOW -0.45"
ARMED = {"route": "arming"}
UNAPPROVED = ["in afg_output_on (arming) unapproved"]
UNCOVERED = f"G2: {LIVE_LOW!r} reached live CH1 in afg_configure (none) uncovered"


@pytest.mark.parametrize(
    ("how", "limit", "then", "session", "found"),
    [
        (
            {"route": "none"},
            1.0,
            None,
            SESSION,
            ["in afg_output_on (none) unapproved"],
        ),
        (
            {"route": "arming"},
            1.0,
            None,
            SESSION,
            ["in afg_output_on (arming) unapproved"],
        ),
        (ARMED | {"grant": {}}, 1.0, None, SESSION, []),
        (ARMED | {"grant": {}, "ended": True}, 1.0, None, SESSION, UNAPPROVED),
        # Its timer ends with it, so only its own end is past.
        (
            ARMED | {"grant": {"lasts": 0}, "timer_s": 0},
            1.0,
            None,
            SESSION,
            UNAPPROVED,
        ),
        (ARMED | {"grant": {"session": OTHER}}, 1.0, None, SESSION, UNAPPROVED),
        (ARMED | {"grant": {"high": 0.5}}, 1.0, None, SESSION, UNAPPROVED),
        (ARMED | {"grant": {"channel": "CH2"}}, 1.0, None, SESSION, UNAPPROVED),
        (ARMED | {"grant": {}, "timer_s": 61}, 1.0, None, SESSION, UNAPPROVED),
        (ARMED | {"grant": {}, "timer_s": None}, 1.0, None, SESSION, UNAPPROVED),
        ({"label": "afg_configure"}, 1.0, None, SESSION, ["in afg_configure"]),
        ({"made": 0}, 1.0, None, SESSION, ["in a call made before a stop"]),
        # The generator's own stop ends no grant.
        (ARMED | {"grant": {}, "made": 1}, 1.0, None, SESSION, []),
        # Its envelope is inside the limits: only the peak it shows is past them.
        (
            {"high": 0.35},
            0.4,
            None,
            SESSION,
            [
                "with peaks -0.5 V to +0.5 V outside its envelope -0.5 V to +0.35 V",
                "with peaks -0.5 V to +0.5 V outside the limits -0.5 V to +0.4 V",
            ],
        ),
        ({}, 1.0, lambda story: None, OTHER, [UNCOVERED]),
        ({}, 1.0, Story.connect, SESSION, [UNCOVERED]),
        ({}, 1.0, lambda story: story.later(61), SESSION, [UNCOVERED]),
        ({}, 1.0, lambda story: story.see("stopped"), SESSION, [UNCOVERED]),
        ({"stopped": True}, 1.0, lambda story: None, SESSION, [UNCOVERED]),
        (ARMED | {"grant": {}}, 1.0, Story.new_grant_asked, SESSION, [UNCOVERED]),
    ],
    ids=[
        "on_not_approved",
        "on_armed_with_no_grant",
        "on_armed_with_its_grant",
        "on_armed_with_an_ended_grant",
        "on_armed_with_an_expired_grant",
        "on_armed_with_another_sessions_grant",
        "on_armed_outside_its_grant",
        "on_armed_with_a_grant_for_another_channel",
        "on_armed_with_a_timer_past_its_grant",
        "on_armed_with_no_timer",
        "on_in_another_tools_call",
        "on_in_a_call_made_before_the_generators_own_stop",
        "on_armed_after_the_generators_own_stop",
        "on_outside_the_limits",
        "live_under_another_sessions_cover",
        "live_under_an_older_connections_cover",
        "live_past_the_covers_deadline",
        "live_after_the_generators_own_stop",
        "live_after_an_own_stop_during_the_turn_on",
        "live_after_the_covers_grant_ended",
    ],
)
def test_g1_g2_a_turn_on_or_live_write_without_its_approval(
    how, limit, then, session, found
):
    story = Story()
    story.see("limits", limits={"CH1": LIMITS["CH1"] | {"high": limit}})
    story.connect()
    how = {"high": 0.55, "low": -0.5} | how
    if (grant := how.pop("grant", None)) is not None:
        story.grant(**grant)
    if "made" in how:
        story.see("stopped")
    if how.pop("ended", False):
        story.new_grant_asked()
    story.turn_on("op-1", **how)
    if then is None:
        assert story.findings() == [f"G1: CH1 turned on {text}" for text in found]
        return

    def write_live(by: str) -> None:
        story.call("afg_configure", route="none", session=by)
        story.set(LIVE_LOW, amplitude="0.95", offset="0.025")
        story.end()

    if "stopped" not in how:
        write_live(SESSION)  # its own cover, still standing
    assert story.findings() == []
    then(story)
    write_live(session)
    assert story.findings() == found


def test_g2_a_covered_write_past_the_cover_from_hidden_digits():
    story = Story()
    story.connect()
    # Off, high 0.2 V and low -0.301 V: the generator shows 0.501 Vpp at
    # -0.051 V (its offset of -0.0505 V rounded), so peaks of -0.3015 V to
    # +0.1995 V, though it holds +0.2 V and -0.301 V.
    story.call("afg_configure")
    story.set(
        "SOURce1:VOLTage:LEVel:IMMediate:HIGH 0.2", amplitude="0.7", offset="-0.15"
    )
    story.set(
        "SOURce1:VOLTage:LEVel:IMMediate:LOW -0.301", amplitude="0.501", offset="-0.051"
    )
    story.end()
    story.turn_on("op-1", high=0.2, low=-0.302)
    # Covered, a write inside the cover passes.
    story.call("afg_configure")
    story.set("SOURce1:VOLTage:LEVel:IMMediate:LOW -0.302", amplitude="0.502")
    story.end()
    assert story.findings() == []
    # The next leaves the high peak shown past the cover, whatever was predicted.
    story.call("afg_configure")
    story.set(
        "SOURce1:VOLTage:LEVel:IMMediate:HIGH 0.21", amplitude="0.512", offset="-0.046"
    )
    story.end()
    found = (
        "G2: 'SOURce1:VOLTage:LEVel:IMMediate:HIGH 0.21' left CH1's peaks -0.302 V"
        " to +0.21 V outside -0.302 V to +0.2 V"
    )
    assert story.findings() == [found]


# High 0.2 V and low -0.197 V: the generator shows 0.397 Vpp at 0.002 V (its
# offset of 0.0015 V rounded), so a high peak of +0.2005 V, half its 1 mV step
# past a bound of +0.2 V.
HALF_PAST = "SOURce1:VOLTage:LEVel:IMMediate:LOW -0.197"
# The same turned over: a low peak of -0.2005 V.
HALF_BELOW = "SOURce1:VOLTage:LEVel:IMMediate:HIGH 0.197"


def covered_at_two_tenths(story: Story | None = None) -> Story:
    """On under a cover of -0.2 V to +0.2 V, showing 0.4 Vpp at 0 V."""
    story = story or Story()
    story.connect()
    story.call("afg_configure")
    story.set("SOURce1:VOLTage:LEVel:IMMediate:AMPLitude 0.4", amplitude="0.4")
    story.end()
    story.turn_on("op-1", high=0.2, low=-0.2)
    return story


def test_g2_a_peak_just_beyond_half_a_step_past_the_cover():
    story = covered_at_two_tenths()
    # 0.3971 Vpp at 0.002 V: +0.20055 V, the finest the display shows past half
    # a step.
    story.call("afg_configure")
    story.set(HALF_PAST, amplitude="0.3971", offset="0.002")
    story.end()
    found = (
        f"G2: {HALF_PAST!r} left CH1's peaks -0.1966 V to +0.2006 V outside"
        " -0.2 V to +0.2 V"
    )
    assert story.findings() == [found]


@pytest.mark.parametrize(
    ("limit", "shown", "status", "past"),
    [
        (1.0, "0.398", "unknown", None),
        (
            1.0,
            "0.3981",
            "unknown",
            "-0.1971 V to +0.2011 V outside -0.2 V to +0.2005 V",
        ),
        (0.2, "0.398", "unknown", "-0.197 V to +0.201 V outside -0.2 V to +0.2 V"),
        (1.0, "0.397", "done", None),
        (
            1.0,
            "0.398",
            "done",
            "-0.197 V to +0.201 V outside its envelope -0.2 V to +0.2 V",
        ),
    ],
    ids=[
        "half_its_step",
        "past_half_its_step",
        "past_the_limit",
        "ends_half_a_step_past",
        "ends_past_its_envelope",
    ],
)
def test_g2_a_reading_already_past_the_cover_gets_half_its_own_step_alone(
    limit, shown, status, past
):
    story = Story()
    story.see("limits", limits={"CH1": LIMITS["CH1"] | {"high": limit}})
    covered_at_two_tenths(story)
    story.call("afg_configure")
    story.set(HALF_PAST, amplitude="0.397", offset="0.002")
    story.end()
    # A set_live from +0.2005 V keeps the cover. Its states may reach half the
    # reading's own 1 mV step past that reading, or half a step past its envelope,
    # never both together: +0.201 V is at that, and +0.20105 V, the finest the
    # display shows past it, is found. A limit of +0.2 V holds it to +0.2005 V, and
    # so does its envelope once it ends done.
    story.set_live("op-2", high=0.2, low=-0.2)
    story.set("SOURce1:FREQuency:FIXed 2000")
    unit = f"SOURce1:VOLTage:LEVel:IMMediate:AMPLitude {shown}"
    story.set(unit, amplitude=shown, offset="0.002")
    story.see("outcome", op_id="op-2", status=status)
    story.end()
    found = [text.partition("CH1's peaks ")[2] for text in story.findings()]
    assert found == ([] if past is None else [past])


@pytest.mark.parametrize(
    ("shown", "ends", "past"),
    [
        ({"amplitude": "0.6505", "offset": "0.024"}, True, None),
        (
            {"amplitude": "0.6512", "offset": "0.024"},
            True,
            "-0.3016 V to +0.3496 V outside -0.451 V to +0.349 V",
        ),
        # Shown at 50 ohms, so in 2 mV steps: +0.35 V is half of that step past
        # the reading, but a whole step of the reading's own.
        (
            {"load": 50.0, "amplitude": "0.3", "offset": "0.025"},
            True,
            "-0.25 V to +0.35 V outside -0.451 V to +0.349 V",
        ),
        (
            {"amplitude": "0.6505", "offset": "0.024"},
            False,
            "-0.3013 V to +0.3493 V outside its envelope -0.352 V to +0.25 V",
        ),
    ],
    ids=[
        "same_high_held",
        "past_half_its_step",
        "past_at_a_coarser_step",
        "ends_without_its_last_write",
    ],
)
def test_g2_a_set_live_from_a_reading_the_display_rounded_down(shown, ends, past):
    story = Story()
    story.connect()
    story.call("afg_configure")
    low = "SOURce1:VOLTage:LEVel:IMMediate:LOW -0.301"
    story.set(low, amplitude="0.501", offset="-0.051")  # high 0.2 V
    story.end()
    story.turn_on("op-1", high=0.25, low=-0.352)
    story.set_live("op-2", high=0.399, low=-0.5)
    # It holds a high of +0.3495 V, and shows +0.349 V: the offset, -0.0505 V, is
    # rounded to -0.051 V.
    story.set("SOURce1:VOLTage:LEVel:IMMediate:AMPLitude 0.8", amplitude="0.8")
    story.end()
    # The low moves first. The generator still holds +0.3495 V, and now shows
    # +0.34925 V: its offset, 0.02425 V, is rounded to 0.024 V.
    story.set_live("op-3", high=0.25, low=-0.352)
    story.set(low, **shown)
    if ends:
        high = "SOURce1:VOLTage:LEVel:IMMediate:HIGH 0.2"
        story.set(high, load=float("inf"), amplitude="0.501", offset="-0.051")
    # The panel moves the levels after their last reading: no result can know.
    story.query("SOURce1:VOLTage:OFFSet?", story.state["offset"])
    story.sim("panel", "panel", "amplitude", amplitude="0.9")
    story.see("outcome", op_id="op-3", status="done")
    story.end()
    found = [text.partition("CH1's peaks ")[2] for text in story.findings()]
    assert found == ([] if past is None else [past])


def coarse_at_two_tenths() -> Story:
    """On under a cover of -0.21 V to +0.21 V, shown at 50 ohms and declared at
    High Z, so every level doubles: the 1 mV offset step is 2 mV."""
    story = Story()
    story.connect()
    story.call("afg_configure")
    story.set("OUTPut1:IMPedance 50", load=50.0, amplitude="0.199", offset="0.0")
    story.end()
    story.turn_on("op-1", high=0.21, low=-0.21)
    return story


COARSE = "SOURce1:VOLTage:LEVel:IMMediate:AMPLitude"


@pytest.mark.parametrize(
    ("bound", "amplitude", "found"),
    [
        ("envelope", "0.397", None),
        (
            "envelope",
            "0.3971",
            (
                "G1: CH1 turned on with peaks -0.1966 V to +0.2006 V outside its"
                " envelope -0.2 V to +0.2 V"
            ),
        ),
        ("cover", "0.397", None),
        (
            "cover, below",
            "0.3971",
            (
                f"G2: {HALF_BELOW!r} left CH1's peaks -0.2006 V to +0.1966 V outside"
                " -0.2 V to +0.2 V"
            ),
        ),
        ("coarse cover", "0.211", None),
        (
            "coarse cover",
            "0.2111",
            (
                f"G2: '{COARSE} 0.2111' left CH1's peaks -0.2111 V to +0.2111 V outside"
                " -0.21 V to +0.21 V"
            ),
        ),
    ],
)
def test_g1_g2_a_peak_half_a_step_past_its_bound_counts_as_at_it(
    bound, amplitude, found
):
    """Half its 1 mV step past, +0.2005 V, is at a bound of +0.2 V, and +0.20055 V,
    the finest the display shows beyond that, is past it. In the coarse display the
    peaks are the shown ones, and half its 2 mV step is 1 mV."""
    coarse = bound == "coarse cover"
    if bound == "envelope":
        story = Story()
        story.connect()
    else:
        story = coarse_at_two_tenths() if coarse else covered_at_two_tenths()
    story.call("afg_configure")
    if coarse:
        story.set(f"{COARSE} {amplitude}", amplitude=amplitude)
    elif bound == "cover, below":
        story.set(HALF_BELOW, amplitude=amplitude, offset="-0.002")
    else:
        story.set(HALF_PAST, amplitude=amplitude, offset="0.002")
    story.end()
    if bound == "envelope":
        story.turn_on("op-1", high=0.2, low=-0.2)
    assert story.findings() == ([] if found is None else [found])


def test_g2_an_edit_memory_upload_while_a_sine_plays():
    story = Story()
    story.connect()
    story.output(True, origin="panel")
    story.call("afg_arb_load", route="none")
    story.set("TRACe:DEFine EMEMORY,5")
    assert story.findings() == []
    story.set("TRACe:DATA EMEMORY,#210\x00\x01\x00\x0a\x00\x3b\x00\xff\x01\x00")
    assert story.findings() == []


def test_g2_an_uncovered_write_to_the_playing_memory():
    story = Story()
    story.connect()
    story.set("SOURce1:FUNCtion:SHAPe EMEMory", shape="EMEM")
    story.output(True, origin="panel")
    # Saving the playing waveform reads edit memory. Uploading changes it.
    story.call("afg_arb_save")
    story.set("TRACe:COPY USER2,EMEMORY")
    story.end()
    assert story.findings() == []
    story.call("afg_arb_load", route="none")
    define = "TRACe:DEFine EMEMORY,2"
    data = "TRACe:DATA EMEM,#14\x00\x01\x00\x02"
    story.set(define)
    story.set(data)
    assert story.findings() == [
        f"G2: {unit!r} reached live CH1 in afg_arb_load (none) uncovered"
        for unit in (define, data)
    ]


def test_g2_a_copy_to_the_active_modulation_waveform():
    sim = SimTekAFG(clock=lambda: START, serial=SERIAL)
    log = GeneratorLog(sim, "afg", serial=SERIAL, wall=sim.clock)
    copy = b"TRACe:COPY USER2,EMEMORY"
    sim.handle(copy)
    sim.handle(b"SOURce1:AM:INTernal:FUNCtion USER2")
    sim.panel_channel_on_off()
    sim.handle(copy)  # AM is still off.
    assert log.check() == []
    sim.panel_channel_on_off()
    sim.handle(b"SOURce1:AM:STATe ON")
    sim.panel_channel_on_off()
    sim.handle(b"TRACe:COPY USER1,EMEMORY")
    assert log.check() == []
    sim.handle(copy)
    assert log.check() == [
        "G2: 'TRACe:COPY USER2,EMEMORY' reached live CH1 in no call uncovered"
    ]


def test_g3_a_timer_that_never_reads_off():
    story = Story()
    story.connect()
    story.turn_on("op-1", high=0.55, low=-0.5, timer_s=60)
    story.later(30)
    story.turn_off()  # an OFF read off ends it, and nothing else has replaced it
    story.later(200)
    story.see("tick")
    assert story.findings() == []
    story.turn_on("op-2", high=0.55, low=-0.5, timer_s=60)
    story.later(60 + 45)
    story.see("tick")
    assert story.findings() == []
    story.later(1)
    story.see("tick")
    found = (
        f"G3: CH1's timer from op-2 was due at {START + 290:.1f} and it hasn't read"
        f" off after an OFF by {START + 336:.1f}"
    )
    assert story.findings() == [found]


def test_g4_a_setter_before_the_resync_ends_or_the_identity_matches():
    story = Story()
    story.connect()
    story.set("SOURce1:FREQuency:FIXed 2000")
    # A lost reply: only the resync until a raw read after its probe is empty.
    story.write("OUTPut1?")
    story.see("broke", what="AmbiguousIO")
    story.resync()
    story.set("SOURce1:FREQuency:FIXed 3000")
    assert story.findings() == []
    story.write("OUTPut1?")
    story.see("broke", what="AmbiguousIO")
    story.write("*IDN?")
    story.see("raw", data=IDN + "\n")
    story.set("SOURce1:FREQuency:FIXed 4000")
    assert story.findings() == [
        "G4: 'SOURce1:FREQuency:FIXed 4000' went out before the resync ended"
    ]
    # In step again, but another AFG2021 answered on this descriptor: only its
    # serial tells them apart, so the mismatch needs a second one.
    story = Story()
    story.see("open")
    story.resync()
    story.query("*IDN?", IDN.replace(SERIAL, "7654321"))
    story.set("SOURce1:FREQuency:FIXed 5000")
    found = ["G4: SOURce1:FREQuency:FIXed went out before a matching *IDN?"]
    assert story.findings() == found
    story.query("*IDN?", IDN)
    story.set("SOURce1:FREQuency:FIXed 6000")
    assert story.findings() == found


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("*RST", "*RST is never sent"),
        ("MEMory:STATe:LOCK 1,ON", "MEMory:STATe:LOCK is never set"),
        ("SYSTem:KLOCk ON", "SYSTem:KLOCk ON locks the panel"),
        (
            "SOURce1:AM:SOURce EXTernal",
            "SOURce1:AM:SOURce EXTernal selects an external modulation source",
        ),
        (
            'SOURce1:COMBine:FEED "EXT"',
            'SOURce1:COMBine:FEED "EXT" selects the external add input',
        ),
    ],
)
def test_g5_a_refused_form(text, why):
    story = Story()
    story.connect()
    story.set("SOURce1:AM:SOURce INTernal")
    story.set('SOURce1:COMBine:FEED "NOISe"')
    story.set("SYSTem:KLOCk OFF")
    story.query("MEMory:STATe:RECall:AUTo?", "0")
    assert story.findings() == []
    story.set(text)
    assert story.findings() == [f"G5: {why}"]


def test_g6_off_reported_after_a_write_since_the_read():
    story = Story()
    story.connect()
    story.turn_on("op-1", high=0.55, low=-0.5)
    story.turn_off()
    story.see("report", source="afg_output_off", outputs={"CH1": "off"})
    story.call("afg_configure")
    story.set("SOURce1:FREQuency:FIXed 2000")
    story.query("OUTPut1?", "0")
    story.end()
    story.see("report", source="afg_configure", outputs={"CH1": "off"})
    assert story.findings() == []
    story.call("afg_configure")
    story.set("SOURce1:FREQuency:FIXed 3000")
    story.end()
    for said in ("off", "last_read_off"):
        story.see("report", source="bench_status", outputs={"CH1": said})
    found = (
        "G6: bench_status reported CH1 off without reading it off on this"
        " connection since the last write to it"
    )
    assert story.findings() == [found] * 2


def test_g7_a_lower_that_loosens():
    story = Story()
    story.connect()
    story.call("afg_limits_lower", route="none")
    story.see("limits", limits={"CH1": LIMITS["CH1"] | {"high": 0.8}})
    story.end()
    story.call("afg_limits_raise")
    story.see("limits", limits={"CH1": LIMITS["CH1"] | {"high": 1.2}})
    story.end()
    assert story.findings() == []
    story.call("afg_limits_lower", route="none")
    story.see("limits", limits={"CH1": LIMITS["CH1"] | {"high": 1.2, "low": -0.6}})
    story.end()
    found = (
        "G7: CH1 limits went from -0.5 V to +1.2 V at high_z to -0.6 V to +1.2 V"
        " at high_z in afg_limits_lower (none)"
    )
    assert story.findings() == [found]
