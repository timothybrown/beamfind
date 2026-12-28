"""A random play with the OWON SPE's rig: Claude, a person at the bench and the line, each by
chance. It only plays. The supply check and the rig judge it (``spe_rig``)."""

import typing
from functools import partial

from beamfind.sim.korad_ka import NOTHING, Load
from beamfind.sim.owon_spe import MODELS, Sides
from tests.instruments import korad_play
from tests.instruments.korad_play import BATTERY
from tests.instruments.spe_rig import BENCH, CAPS

SIDES = {
    name: typing.get_args(kind) or (True, False)
    for name, kind in typing.get_type_hints(Sides).items()
}


def any_supply(rnd):
    """One of the models, with any side, with or without its shutoffs asked for, and at times
    no limits but its ratings."""
    how = {"model": rnd.choice([*MODELS])}
    how["sides"] = Sides(**{name: rnd.choice(kinds) for name, kinds in SIDES.items()})
    none = BENCH.replace("volts = 14, amps = 2", 'volts = "none", amps = "none"')
    return how | {"bench": rnd.choice([BENCH, CAPS, CAPS, none])}


class Player(korad_play.Player):
    behind = (
        "OUTPut?",
        "MEASure:ALL:INFO?",
        "CURRent?",
        "CURRent:LIMit?",
        "OUTPut ON",
        "VOLTage?",
    )
    places = ("at once", "pause")

    def __init__(self, r, rnd, line):
        self.r, self.rnd, self.sim = r, rnd, r.sim
        self.own = r.sim.name
        if line == "bad":
            r.clean = False
            r.spoils = lambda asked: rnd.choices(
                [None, "lost", "garbled"], [0.97, 0.015, 0.015]
            )[0]
        self.volts, self.amps = (
            partial(rnd.uniform, 0, 16),
            partial(rnd.uniform, 0, 2.2),
        )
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
        stranger = self.own.replace("1234567", "7654321")
        loads = [NOTHING, NOTHING, Load(10), Load(2), Load(0.0), BATTERY]
        panel = self.sim.panel_set
        self.acts = {
            self.sim.panel_output: 2,
            lambda: panel(volts=round(rnd.uniform(0, 15), 2)): 1,
            lambda: panel(ovp=rnd.choice([3, 14, 20])): 1,
            lambda: panel(ocp=rnd.choice([0.5, 2, 5])): 1,
            lambda: self.sim.connect(rnd.choice(loads)): 2,
            lambda: self.sim.shut_off(rnd.choice(["otp", "other"])): 0.3,
            self.sim.switch_off: 0.7,
            self.sim.switch_on: 2,
            lambda: setattr(self.sim, "gone", True): 0.5,
            lambda: setattr(self.sim, "gone", False): 1.5,
            lambda: r.plug_in(stranger): 0.5,
            lambda: r.plug_in(self.own): 1.5,
        }

    async def change(self):
        """Not while the volts still rise: a trip of its own between a look and the setting
        behind it is nobody's fault, and the check has no excuse for it."""
        await self.r.wait(2)
        await super().change()

    async def end(self):
        """All is well again. With a battery connected it would never read off."""
        self.r.spoils = lambda asked: None
        self.r.plug_in(self.own)
        self.sim.switch_on()
        self.sim.connect(NOTHING)
        await self.r.wait(3)
        for _ in range(2):  # the first may still meet what the line did before
            found = await self.r.call("psu_output_off")
        assert not self.sim.on and found.data["outputs"] == {"CH1": "off"}, found.text
