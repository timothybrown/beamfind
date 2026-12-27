"""A random play with the Korad's rig: Claude, a person at the bench and the line, each by
chance. It only plays. The supply check and the rig judge it (``korad_rig``)."""

import random
import typing
from functools import partial

from supply_check import KORADS

from beamfind.sim.korad_ka import NOTHING, BadLine, Load, Sides
from tests.instruments.korad_rig import BENCH

BATTERY = Load(0.5, 12.1)
# Setup refuses a supply that says its name only once, so none is in use.
SIDES = {
    name: typing.get_args(kind) or (False, True)
    for name, kind in typing.get_type_hints(Sides).items()
    if name != "name_once"
}


def any_supply(rnd):
    """One of the models, with any side, and at times no limits but its ratings."""
    how = {"model": rnd.choice([*KORADS]), "serial": rnd.choice(["1234567", None])}
    how["sides"] = Sides(**{name: rnd.choice(kinds) for name, kinds in SIDES.items()})
    if rnd.random() < 0.6:
        none = 'volts = "none", amps = "none"'
        how["bench"] = BENCH.replace("volts = 14, amps = 2", none)
    return how


class Player:
    # What a stop by the other session comes behind, and how.
    behind = ("STATUS?", "IOUT1?", "VSET1?", "ISET1?", "OUT1")
    places = ("at once", "pause", "silence")

    def __init__(self, r, rnd, line):
        self.r, self.rnd, self.sim = r, rnd, r.sim
        self.own, chance = r.sim.name, random.Random(rnd.random())
        if line == "bad":
            strays = {"strays": 0.1, "stray_bytes": b"\0\x37\x51", "burst": 4}
            self.sim.line = BadLine(lost=0.02, late=0.02, dropped=0.03, **strays)
            r.clean, r.loses = False, lambda: chance.random() < 0.004
        self.volts = partial(rnd.uniform, 0, 32)
        self.amps = partial(rnd.uniform, 0, float(r.sim.tops["amps"]) + 0.2)
        self.calls = {
            self.turn_on: 5,
            self.change: 3,
            lambda: r.call("psu_status", full=rnd.random() < 0.3): 3,
            self.configure: 4,
            lambda: r.call("psu_output_off"): 3,
            lambda: r.call("bench_safe"): 1,
            lambda: r.call("bench_status"): 1,
            lambda: r.wait(rnd.choice([1, 25, 65])): 3,
        }
        stranger = self.own.replace("1234567", "7654321").replace("V2.0", "V1.3")
        loads = [NOTHING, Load(10), Load(0.0), BATTERY]
        self.acts = {
            self.sim.panel_output: 2,
            lambda: self.sim.panel_knob("volts", round(rnd.uniform(0, 15), 2)): 1,
            lambda: self.sim.connect(rnd.choice(loads)): 2,
            lambda: self.sim.panel_protection("ocp"): 0.7,  # also clears its trip
            self.sim.switch_off: 0.5,
            self.sim.switch_on: 1.5,
            lambda: setattr(self.sim, "gone", True): 0.5,
            lambda: setattr(self.sim, "gone", False): 1.5,
            lambda: r.plug_in(stranger): 0.7,
            lambda: r.plug_in(self.own): 1.5,
        }

    async def play(self, moves=40):
        for _ in range(moves):
            if self.rnd.random() < 0.3:
                self.rnd.choices([*self.acts], [*self.acts.values()])[0]()
                self.r.log.note("tick")
            else:
                await self.call()

    async def call(self):
        """One call, and at times a stop by the other session in the middle of it."""
        r, rnd, stops = self.r, self.rnd, []
        if rnd.random() < 0.3:
            stop = rnd.choice(["psu_output_off", "bench_safe"])
            behind, place = rnd.choice(self.behind), rnd.choice(self.places)
            # The third ISET1? is an ON's last look.
            behind = [behind] * rnd.choice([1, 2, 3])
            stops = r.stop_behind(stop, *behind, place=place)
        await rnd.choices([*self.calls], [*self.calls.values()])[0]()
        for _, stopped in stops:
            await stopped
        r.behind, r.in_pause, r.in_silence = [], None, None

    async def turn_on(self):
        given = {"channels": ["CH1"], "timer_s": self.rnd.choice([30.0, 60.0, "none"])}
        found = await self.r.call("psu_preview_output_on", **given)
        if given := found.data.get("arguments"):
            await self.r.call("psu_output_on", **given)

    async def change(self):
        names = "volts", "amps"
        now = dict(zip(names, map(float, self.sim.setpoints), strict=True))
        wanted = {self.rnd.choice(names): self.rnd.choice([0.2, 1.5, 3.3])}
        given = {"channel": "CH1", "expect_before": now, "timer_s": 60.0, **wanted}
        await self.r.call("psu_set_live", **given)

    async def configure(self):
        given = {"channel": "CH1", "volts": self.volts(), "amps": self.amps()}
        await self.r.call("psu_configure", **given)

    async def end(self):
        """All is well again. With a battery connected, or after a trip that nobody cleared,
        it would never read off."""
        self.sim.line, self.r.loses = BadLine(), lambda: False
        self.r.plug_in(self.own)
        if self.sim._tripped:
            self.sim.switch_off()
        self.sim.switch_on()
        self.sim.connect(NOTHING)
        await self.r.wait(2)
        for _ in range(2):  # the first may still meet what the line did before
            await self.r.call("psu_output_off")
        assert not self.sim.on
