"""A supply that nobody has, on the simulated DP832. It takes the DP800's commands, and
lacks what a supply can be without:

- its over-current shutoff trips at the amps that are set, so it has no level;
- its over-voltage shutoff can't be switched off, and has a lowest level of its own;
- it has no command that clears a trip, and its switch reads on after one;
- it can't be set to less than 2 mA, and never says its watts."""

from dataclasses import replace
from decimal import Decimal
from functools import partial

from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.supply.hooks import Lacking, SupplyHooks, SupplyWords
from beamfind.supply.types import Trip
from tests.instruments import test_rigol_dp as rigol
from tests.supply.conformance import A_CLEAR

LOWEST = {"ovp": Decimal("0.5"), "amps": Decimal("0.002")}


class SimMadeUp(SimRigolDP800):
    """``claims`` has each output that a trip turned off and that still reads on. An OFF or
    its key ends that."""

    def __init__(self, **how):
        self.claims = set()
        super().__init__("DP832", **how)
        self.model = "MADE-UP"

    def _factory(self):
        super()._factory()
        for channel in self._channels.values():
            channel.ovp_on = True

    def _checked(self, name, quantity, value):
        if value < LOWEST.get(quantity, 0):
            raise ValueError(f"{name} doesn't take {value} for {quantity}")
        return super()._checked(name, quantity, value)

    def _over(self, name, volts, amps):
        channel = self._channels[name]
        over = super()._over(name, volts, amps) - {"OCP"}
        limited = channel.ocp_on and amps >= float(channel.amps)
        return over | {"OCP"} if limited else over

    def _trip(self):
        on = {name for name, channel in self._channels.items() if channel.output}
        super()._trip()
        self.claims |= {name for name in on if not self._channels[name].output}

    def _switch_one(self, name, on):
        self.claims.discard(name)
        super()._switch_one(name, on)

    def _q_switch(self, args, setting):
        name = args[0] if args else self.selected
        said = super()._q_switch(args, setting)
        return "ON" if setting == "output" and name in self.claims else said


_FIGURES = {row.idn_model: row for row in RigolDP800.models}
_ROW = _FIGURES["DP832"]


class MadeUpSupply(RigolDP800):
    model = "made_up_supply"
    models = (
        replace(
            _ROW,
            idn_model="MADE-UP",
            figures=((6, *_ROW.figures[0][1:]), *_ROW.figures[1:]),
            tolerance=None,
        ),
        _FIGURES["DP821"],
        _FIGURES["DP831A"],
    )
    family_label = "Made-up"
    local_key = "Local"
    identity_sequence = IdentitySequence()
    words = SupplyWords(
        comes_on="After your Yes, power comes on within a second.",
        follows="comes on a second later",
        raise_volts="turn {output}'s OVP knob up",
        raise_any="turn that output's OVP knob up",
        stays_off="Its fan may still be starting.",
        within_reach="knobs",
    )
    no_level = Lacking(("amps",), "it trips at the amps that are set")
    no_clear = "Turn {output} off, find the cause, and hold {output}'s Reset key."
    trip_reads_on = True

    def rated(self, output):
        rated = super().rated(output)
        volts = rated.shutoffs["volts"]._replace(lowest=LOWEST["ovp"])
        return rated._replace(shutoffs={"volts": volts}, lowest_amps=LOWEST["amps"])

    def read_measured(self, ctx, output, on):
        return replace(super().read_measured(ctx, output, on), watts=None)

    def read_trips(self, ctx, output):
        at, found = {"channel": output}, {}
        level = self._ask(ctx, "output.ovp.level", r"(\d+\.\d+)", at)
        for quantity, name in (("volts", "ovp"), ("amps", "ocp")):
            volts = quantity == "volts"
            on = "on" if volts else self._switch(ctx, "output.ocp.state", at)
            tripped = self._ask(ctx, f"output.{name}.tripped", "YES|NO", at)
            its_own = float(level[1]) if volts and level else None
            found[quantity] = Trip(its_own, on, tripped and tripped[0] == "YES")
        return found

    def write_trip(self, ctx, output, quantity, level):
        ctx.send("output.ovp.level", {"channel": output, quantity: level})

    clear_trip = SupplyHooks.clear_trip


class NoLevels(MadeUpSupply):
    """Its over-voltage shutoff has no level either."""

    model = "no_levels_supply"
    identity_sequence = IdentitySequence()
    no_level = Lacking(("volts", "amps"), "each trips at what is set")
    write_trip = SupplyHooks.write_trip

    def read_trips(self, ctx, output):
        trips = super().read_trips(ctx, output)
        return {quantity: trip._replace(level=None) for quantity, trip in trips.items()}


class Unreadable(MadeUpSupply):
    """It has shutoffs, and no command for them, nor one that gives its keys back."""

    model = "unreadable_supply"
    identity_sequence = IdentitySequence()
    no_level, no_clear, trip_reads_on = Lacking(), None, False
    unreadable = Lacking(("volts", "amps"), "it has no command for them")
    read_trips, write_trip = SupplyHooks.read_trips, SupplyHooks.write_trip
    local_key, keys_return = None, "Its keys come back a minute after that."

    def release_panel(self, ctx):
        """Nothing, since no command does that."""


def shutoff(sim, output, quantity, *, on, level=None):
    """What the panel has: a level for the volts, at the most for off, and a switch for
    the amps."""
    if quantity == "amps":
        rigol.shutoff(sim, output, quantity, on=on)
    else:
        most = 5.5 if output == "CH3" else 33
        rigol.shutoff(sim, output, quantity, on=True, level=level if on else most)


def trip(sim):
    """Trip CH1's over-voltage shutoff, and leave it at 5.5 V. CH1 reads on after that."""
    rigol.trip(sim)
    assert sim.claims == {"CH1"}


def overload(sim):
    shutoff(sim, "CH1", "amps", on=True)
    sim.set_load("CH1", 5)


PROMPTS = (
    (  # CH1's own is as loose as it goes, and CH2's was set tighter than asked.
        {
            "CH1": (5, 0.5, ("volts", 33, True), ("amps", None, True)),
            "CH2": (11, 0.2, ("volts", 11.2, True), ("amps", None, False)),
        },
        {"channels": ["CH1", "CH2"], "timer_s": 60.0},
        """
Beamfind is untested on this supply. Stay within reach of its knobs.
After your Yes, power comes on within a second.
Beamfind tries to turn CH1 and CH2 off within 60 s of switching them on. CH1 and CH2 \
stay on if Beamfind, the computer or USB fails.
CH1's over-voltage shutoff goes from 33 V to 5.5 V. How exact that is isn't known.
CH1's over-current shutoff is on. It has no level of its own, since it trips at the amps \
that are set.
CH2's over-voltage shutoff stays at 11.2 V, tighter than your limit. How exact that is \
isn't known.
If one doesn't come on, the others stay on without it.
CH1 comes on at 5 V, limited to 0.5 A. CH2 comes on a second later, at 11 V, limited to \
0.2 A.
""",
    ),
)

ADAPTER = replace(
    rigol.ADAPTER,
    family=MadeUpSupply,
    make_sim=SimMadeUp,
    bench=rigol.BENCH.replace('"rigol_dp800"', '"made_up_supply"'),
    said_of_that="Power-on setting: LAST.",
    cannot_switch="",  # it has no trigger outputs
    movers={
        name: mover
        for name, mover in rigol.MOVERS.items()
        if not name.startswith("Trigger input")
    },
    restarts=rigol.ADAPTER.restarts[1:],  # no trigger input holds an output on
    late=(":DELAY?",),
    shutoff=shutoff,
    trip=trip,
    overload=overload,
    no_load=lambda sim: (
        shutoff(sim, "CH1", "amps", on=False),
        sim.set_load("CH1", None),
    ),
    caps="supply_volts_cap = true",
    sets={"volts": [":OUTPut:OVP:VALue CH1,5.5"], "amps": []},
    loosen=(
        partial(shutoff, output="CH1", quantity="volts", on=True, level=6),
        ":OUTPut:OVP:VALue CH1,5.5",
        "shutoff goes from 6 V to 5.5 V",
    ),
    amps_changed=(
        partial(shutoff, output="CH1", quantity="amps", on=True),
        "over-current shutoff on",
    ),
    gives={"volts": 5.0, "amps": 0.5, "watts": None},
    asked=(
        ("CH1", "volts", 6.0, "6"),
        ("CH1", "volts", 6.0004, None),
        ("CH2", "volts", 12.005, "12"),
        ("CH2", "volts", 12.0059, None),
        ("CH3", "volts", 1.2349, "1.23"),
        ("CH3", "volts", 5.001, None),
        ("CH1", "amps", 2.0, "2"),
        ("CH1", "amps", 0.002, "0.002"),
        ("CH1", "amps", 0.0019, None),
        ("CH1", "amps", 0.0, None),
    ),
    rounded={12.005: "12.00", 1.2349: "1.23", 4.0009: "4.00"},
    prompts=PROMPTS,
    tighter="stays at 5.3 V, tighter than your limit",
    at_shutoff=(
        ("CH1", 5.49, 1, None, None),
        ("CH1", 5.5, 0.5, None, "5.49 V, a step below the over-voltage shutoff"),
        ("CH1", 5, 1.1, None, "The most is 1 A, its limit"),
        ("CH1", 5, 0.5, ("volts", 5), "or turn CH1's OVP knob up."),
        ("CH1", 5, 0.5, ("volts", 5.01), None),
        ("CH1", 5, 0.5, ("amps", None), None),
    ),
    too_much=(
        ({"volts": 5.5}, "The most is 5.49 V"),
        ({"amps": 1.001}, "The most is 1 A"),
    ),
    no_amps_cap=(
        {"amps": 2, "supply_amps_cap": True},
        "can't set the supply's over-current shutoff, since it trips at the amps",
    ),
    too_low=({"volts": 0.49}, "The lowest is 0.5 V"),
    raises=({"volts": 5.8}, ("5.8", "5.7"), "volts 5.5 V → 5.8 V"),
    raise_any="turn that output's OVP knob up",
    stays_off="Its fan may still be starting.",
    # Its shutoff for amps isn't one that the bench file can ask for.
    excused={"an_output_is_on_only_if_it_reads_on": 3},
    lacks=frozenset({A_CLEAR}),
    reads_after_trip="on",
)
