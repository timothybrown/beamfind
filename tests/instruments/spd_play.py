"""A random play with the rig of the SPD3303X and the SPD1000X: Claude, a person at the bench and the USB link, each
by chance. It only plays. The supply check and the rig judge it (``spd_rig``)."""

from functools import partial

from beamfind.sim.korad_ka import NOTHING, Load
from beamfind.sim.siglent_spd import MODELS, Sides
from tests.instruments import korad_play
from tests.instruments.korad_play import BATTERY
from tests.instruments.spd_rig import BENCH, ONE

# A supply that ignores OUTPut with a line feed can't be used, and nor can one that never
# measures CH1, so neither is here.
SIDES = {
    "too_soon": ("half", "taken"),
    "same_again": ("nothing", "acts"),
    "series": (0x0C, 0x00),
    "after_trip": ("on", "off"),
    "digits": (1, 4),
}


def any_supply(rnd, series):
    """One of the models, with any side, and at times no limits but its ratings."""
    how = {"model": rnd.choice([name for name in MODELS if name.startswith(series)])}
    how["sides"] = Sides(**{name: rnd.choice(kinds) for name, kinds in SIDES.items()})
    if rnd.random() < 0.5:
        none = 'volts = "none", amps = "none"'
        bench = ONE if series == "SPD1" else BENCH
        how["bench"] = bench.replace("volts = 14, amps = 2", none)
    return how


class Player(korad_play.Player):
    behind = (
        "SYSTem:STATus?",
        "OUTPut CH1,ON",
        "OUTPut CH2,ON",
        "MEASure:CURRent? CH1",
    )
    behind += ("MEASure:CURRent? CH2", "CH1:VOLTage?", "CH1:CURRent?", "CH2:CURRent?")
    places = ("at once", "pause")

    def __init__(self, r, rnd, link):
        self.r, self.rnd, self.sim = r, rnd, r.sim
        self.names = [name for name in self.sim.names if name != "CH3"]
        self.two = len(self.names) > 1
        self.behind = [text for text in self.behind if "CH2" not in text or self.two]
        if link == "bad":
            r.spoils = lambda text: rnd.choices(
                [None, "lose", "odd"], [0.97, 0.015, 0.015]
            )[0]
        self.output = partial(rnd.choice, self.names)
        self.calls = {
            self.turn_on: 5,
            self.change: 3,
            lambda: r.call("psu_status", full=rnd.random() < 0.3): 3,
            self.configure: 4,
            lambda: r.call("psu_output_off"): 2,
            lambda: r.call("psu_output_off", channels=[self.output()]): 2,
            lambda: r.call("bench_safe"): 1,
            lambda: r.call("bench_status"): 1,
            lambda: r.wait(rnd.choice([1, 25, 65])): 3,
        }
        rail = Load(100, 1.2)  # the other output, through the board
        loads = [NOTHING, Load(10), Load(0.0), BATTERY, rail]
        any_output = partial(rnd.choice, self.sim.names)

        def join():
            self.sim.panel_mode(rnd.choice(["series", "parallel"]))

        def part():
            self.sim.panel_mode("independent")

        self.acts = {
            lambda: self.sim.panel_output(any_output()): 3,
            self.sim.panel_all: 0.7,
            lambda: self.sim.panel_set(self.output(), volts=rnd.uniform(0, 15)): 1,
            lambda: self.sim.connect(self.output(), rnd.choice(loads)): 2,
            self.trip: 1.5,
            lambda: self.sim.panel_set(self.output(), trips_at=None): 1,
            join: 0.5,
            part: 3,
            lambda: self.sim.panel_timer(self.output(), (3, 1, 20), (4, 1, 30)): 0.4,
            lambda: self.sim.panel_timer(self.output()): 2,
            self.sim.panel_lock: 0.4,
            lambda: self.sim.mains(False): 0.4,
            lambda: self.sim.mains(True): 1.5,
            lambda: setattr(self.sim, "gone", True): 0.5,
            lambda: setattr(self.sim, "gone", False): 1.5,
            lambda: setattr(self.sim, "serial", "7654321"): 0.3,
            lambda: setattr(self.sim, "serial", "1234567"): 1.5,
        }
        if not self.two:  # it has a Vsense key in place of these
            del self.acts[join], self.acts[part], self.acts[self.sim.panel_all]
            self.acts[self.sim.panel_sense] = 1

    def trip(self):
        """What makes it trip, now or at the next turn-on."""
        output = self.output()
        self.sim.connect(output, Load(5))
        self.sim.panel_set(output, trips_at=0.1)

    async def turn_on(self):
        orders = [["CH1"], ["CH2"], ["CH1", "CH2"], ["CH2", "CH1"]]
        named = self.rnd.choice(orders if self.two else orders[:1])
        given = {"channels": named, "timer_s": self.rnd.choice([30.0, 60.0, "none"])}
        found = await self.r.call("psu_preview_output_on", **given)
        if given := found.data.get("arguments"):
            await self.r.call("psu_output_on", **given)

    async def change(self):
        """Mostly of an output that's on."""
        live = [output for output in self.names if output in self.sim.live()]
        names, output = ("volts", "amps"), self.rnd.choice(live or self.names)
        now = dict(zip(names, map(float, self.sim.setpoints(output)), strict=True))
        wanted = {self.rnd.choice(names): self.rnd.choice([0.2, 1.5, 3.3])}
        given = {"channel": output, "expect_before": now, "timer_s": 60.0, **wanted}
        await self.r.call("psu_set_live", **given)

    async def configure(self):
        """At times above the limits, or above the ratings if there are none."""
        volts, amps = self.rnd.uniform(0, 16), self.rnd.uniform(0, 2.2)
        volts *= self.rnd.choice([1, 1, 2])
        given = {"channel": self.output(), "volts": volts, "amps": amps}
        await self.r.call("psu_configure", **given)

    async def end(self):
        """All is well again. With a battery connected it would never read off, and one that
        an OFF left on couldn't be mended, but by its key."""
        self.r.spoils = lambda text: None
        self.sim.serial, self.sim.gone = "1234567", False
        self.sim.mains(True)
        for name in self.names:
            self.sim.connect(name, NOTHING)
        self.r.log.note("tick")
        await self.r.wait(2)
        for _ in range(2):  # the first may still meet what the link did before
            found = await self.r.call("psu_output_off")
        assert not self.sim.live() and "unknown" not in str(found.data["outputs"])
