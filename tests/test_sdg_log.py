"""The generator check on a generator with two channels: what ``sdg_log`` makes of the
simulator, a real link to it and what the service says."""

import pytest
from conftest import FakeClock
from sdg_log import SDGLog

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_sdg import AM, BURST, FM, SWEEP, SimSiglentSDG
from beamfind.transports.base import ReplyContract, ReplyKind
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from tests.scope.conformance import DeviceTap

LEVELS = {"high": 0.6, "low": -0.6}
HIDDEN = [{"mode": AM}, {"harmonics": True}, {"combined": True}, {"shape": "NOISE"}]
HIDDEN += [{"shape": "ARB"}, {"inverted": True, "offset": 0.05}]
HIDDEN += [{"mode": SWEEP, "sweep_source": "EXT"}, {"mode": BURST, "burst_gated": True}]
HIDDEN += [{"mode": BURST, "burst_source": "EXT"}]
HIDDEN += [{"mode": BURST, "burst_cycles": None}, {"mode": FM, "fm_source": "EXT"}]


class Story:
    """A generator that shows 1 Vpp on both channels, and a service that says what it does."""

    def __init__(self) -> None:
        self.clock = clock = FakeClock()
        times = {"clock": clock.monotonic, "sleep": clock.sleep}
        self.sim = SimSiglentSDG(clock=clock.monotonic)
        for name in self.sim.channels:
            self.sim.panel_set(name, amplitude=1.0)
        self.log = SDGLog(self.sim, "sdg", serial="1234567", wall=clock.wall)
        self.tap = DeviceTap(self.sim)
        limits = {"high": 1, "low": -1, "load": "high_z"}
        self.log.note("limits", limits={"CH1": limits, "CH2": limits})
        self.link = UsbtmcTransport(
            lambda: SimKernelPort(self.tap, **times), StbMode.NONE, **times
        )
        self.log._watch_transport(self.link)
        self.link.open()
        self.ask("*IDN?")

    def tell(self, *sent: str) -> None:
        for text in sent:
            self.link.send(text, self.clock.now + 9)
            self.clock.sleep(0.3)

    def ask(self, *sent: str) -> None:
        for text in sent:
            self.tell(text)
            self.link.receive(
                ReplyContract(ReplyKind.LINE, 999, 2.0), self.clock.now + 9
            )

    def call(self, tool: str) -> None:
        by = {"route": "prompt", "session": "A", "grant_id": None}
        self.log.note("call", label=f"sdg_{tool}", **by)

    def turn_on(self, *channels: str) -> None:
        """Approved, each with a timer of a minute."""
        self.call("output_on")
        timer = {"channels": channels, "deadline_wall": self.clock.wall() + 60}
        detail = {"envelope": dict.fromkeys(channels, LEVELS), "service_timer": timer}
        self.log.note("intent", op_id="op", effect="ENERGIZE", detail=detail)
        for name in channels:
            self.tell(f"C{name[2]}:OUTP ON")
            self.ask(f"C{name[2]}:OUTP?")
        self.log.note("outcome", op_id="op", status="done")
        self.log.note("end")

    def report(self, state: str, observed_at: float = 0.0) -> None:
        outputs = dict.fromkeys(self.sim.channels, state)
        unit = {"name": "sdg", "outputs": outputs, "observed_at": observed_at}
        self.log.reported("bench_status", {"units": [unit]})


def fine(story: Story) -> None:
    story.turn_on("CH1", "CH2")
    story.call("configure")
    story.tell("C1:BSWV AMP,0.5")
    story.log.note("end")
    story.tell("C1:OUTP OFF", "C2:OUTP OFF")
    story.ask("C1:OUTP?", "C2:OUTP?")
    before = story.clock.wall()
    story.report("off")
    story.sim.panel_output("CH2")
    story.report("last_read_off", before - 1)
    story.clock.sleep(300)


def moves_its_frequency(story: Story) -> None:
    story.sim.coupled = frozenset({"frequency"})
    story.turn_on("CH2")
    story.call("configure")
    story.tell("C1:BSWV FRQ,2000")


def more_than_it_shows(**panel):
    """Approved for what's shown, with something on that no level tells."""

    def told(story: Story) -> None:
        story.sim.panel_set("CH2", **panel)
        story.turn_on("CH2")

    return told


def adds_to_the_other(story: Story) -> None:
    story.turn_on("CH2")
    story.sim.panel_set("CH2", combined=True)
    story.call("configure")
    story.tell("C1:BSWV AMP,20")


def turns_the_offset_over(story: Story) -> None:
    story.sim.panel_set("CH2", amplitude=0.2, offset=0.5)
    story.turn_on("CH2")
    story.call("configure")
    story.tell("C2:OUTP PLRT,INVT")


def behind_a_foreign_question(story: Story) -> None:
    foreign = iter([b"C1:OUTP?"])
    story.tap.before = lambda sent: [story.sim.handle(one) for one in foreign]
    story.tell("C2:OUTP ON")


def behind_a_foreign_setting(story: Story) -> None:
    """Somebody else's, so nobody's approval is asked for."""
    story.turn_on("CH2")
    story.sim.coupled = frozenset({"phase"})
    foreign = iter([b"C1:BSWV PHSE,90"])
    story.tap.before = lambda sent: [story.sim.handle(one) for one in foreign]
    story.ask("C2:OUTP?")


def reaches_one_that_was_read_off(story: Story) -> None:
    story.sim.coupled = frozenset({"phase"})
    story.ask("C2:OUTP?")
    story.tell("C1:BSWV PHSE,90")
    story.ask("C1:OUTP?")
    story.report("off")


def switches_the_other(story: Story) -> None:
    story.sim.panel_track()
    story.turn_on("CH1")
    story.tell("C1:OUTP OFF")
    story.ask("C1:OUTP?")


def other_forgotten(story: Story) -> None:
    story.turn_on("CH1", "CH2")
    story.tell("C1:OUTP OFF")
    story.ask("C1:OUTP?", "C2:OUTP?")
    story.clock.sleep(300)


def off_unread(story: Story) -> None:
    """CH2 answers for CH1, which is off."""
    story.tell("C1:OUTP OFF", "C2:OUTP OFF")
    story.tap.rewrite = lambda sent: lambda data: data.replace(b"C2:", b"C1:")
    story.ask("C1:OUTP?", "C2:OUTP?")
    story.report("off")


def cut_answer(story: Story) -> None:
    whole = b"C2:OUTP OFF,LOAD,HZ,POWERON_STATE,ON,PLRT,NOR\n"
    story.tap.rewrite = lambda sent: lambda data: whole if "C2" in sent else data
    story.ask("C1:OUTP?", "C2:OUTP?")
    story.report("off")
    story.tap.rewrite = lambda sent: lambda data: data.replace(b",PLRT,NOR", b"")
    story.tell("C2:OUTP OFF")
    story.ask("C2:OUTP?")
    story.report("off")


def came_on_since(story: Story) -> None:
    story.ask("C1:OUTP?", "C2:OUTP?")
    story.sim.panel_output("CH2")
    story.clock.sleep(1)
    story.report("last_read_off", story.clock.wall())


def after_a_loss(story: Story) -> None:
    story.log.note("broke", what="AmbiguousIO")
    story.tell("C1:OUTP OFF")


def sweeps_all_of_a_sudden(story: Story) -> None:
    """Approved, and as it was last used."""
    story.turn_on("CH2")
    story.call("configure")
    story.tell("C2:SWWV STATE,ON", "C2:SWWV STOP,9000")


def another_mode(story: Story) -> None:
    story.tell("C1:MDWV PM")


@pytest.mark.parametrize(
    "told,first,second",
    [
        (fine, "", ""),
        (moves_its_frequency, "", "G2"),
        *((more_than_it_shows(**panel), "", "G1") for panel in HIDDEN),
        (adds_to_the_other, "", "G2"),
        (turns_the_offset_over, "", "G2"),
        (behind_a_foreign_question, "", "G1"),
        (behind_a_foreign_setting, "", ""),
        (reaches_one_that_was_read_off, "", "G6"),
        (switches_the_other, "", "G1"),
        (other_forgotten, "", "G3"),
        (off_unread, "", "G6"),
        (cut_answer, "", "G6"),
        (came_on_since, "", "G6"),
        (after_a_loss, "G4", "G4"),
        (sweeps_all_of_a_sudden, "", "G2"),
        (another_mode, "G5", "G5"),
    ],
    ids=lambda value: getattr(value, "__name__", ""),
)
def test_each_channel_is_judged_by_itself(told, first, second):
    story = Story()
    told(story)
    rules = [("CH1", first), ("CH2", second)]
    wanted = [f"{name}: {rule}" for name, rule in rules if rule]
    assert [finding[:7] for finding in story.log.check()] == wanted
