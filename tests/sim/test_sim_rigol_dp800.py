"""The simulated Rigol DP800, against what its programming guide says and against the
guesses made where the guide says nothing (``SIM_ASSUMPTIONS``)."""

import re
from decimal import Decimal

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_dp800 import OPTIONS, SimRigolDP800
from beamfind.transports.base import DeviceGone

NO_ERROR = '0,"No error"'
UNKNOWN = '-113,"Undefined header; keyword cannot be found"'
CONFLICT = '-221,"Settings conflict"'
OUT_OF_RANGE = '-222,"Data out of range"'
BAD_VALUE = '-224,"Illegal parameter value"'


class Supply:
    def __init__(self, model="DP832", **kwargs):
        self.clock = FakeClock()
        self.sim = SimRigolDP800(model, clock=self.clock.monotonic, **kwargs)
        self.reopen()

    def reopen(self):
        self.port = SimKernelPort(self.sim, self.clock.monotonic, self.clock.sleep)

    def write(self, text):
        self.port.write(text.encode("ascii") + b"\n")

    def read(self):
        return self.port.read(256).decode("ascii").removesuffix("\n")

    def ask(self, text):
        self.write(text)
        return self.read()

    def error_after(self, text):
        self.write(text)
        return self.ask(":SYST:ERR?")

    def send(self, *texts):
        for text in texts:
            assert self.error_after(text) == NO_ERROR, text

    def on(self):
        """The channels that read on."""
        return [n for n in self.sim.names if self.ask(f":OUTP? {n}") == "ON"]

    def changes(self, setting):
        return [
            (e.origin, e.channel, e.new)
            for e in self.sim.log
            if e.kind == "change" and e.detail == setting
        ]


@pytest.mark.parametrize(
    "model,fitted,reply",
    [
        ("DP832", (), "0,0,0,0,0,0"),
        ("DP821", ("DP8-LAN",), "0,0,0,DP8-LAN,0,0"),
        ("DP822", ("DP8-TRIGGER", "DP8-ACCURACY"), "DP8-ACCURACY,0,0,0,0,DP8-TRIGGER"),
        *((model, (), ",".join(OPTIONS)) for model in ("DP832A", "DP822A", "DP821A")),
        *((m + a, (), None) for m in ("DP831", "DP813", "DP811") for a in ("", "A")),
    ],
)
def test_identity_and_options(model, fitted, reply):
    supply = Supply(model, options=fitted)
    assert supply.ask("*IDN?") == f"RIGOL TECHNOLOGIES,{model},1234567,00.01.17"
    if reply is None:
        for query in ("*OPT?", ":SYST:ERR?", ":OUTP? CH1", ":MEAS:ALL? CH1"):
            supply.write(query)
            with pytest.raises(TimeoutError):
                supply.read()
            supply.port.clear()
        return
    assert supply.ask("*OPT?") == reply
    if "DP8-TRIGGER" in reply:
        assert supply.ask(":TRIG:IN? D3") == "D3,OFF"
    else:
        assert supply.error_after(":TRIG:IN? D3") == UNKNOWN


@pytest.mark.parametrize(
    "model,fitted,channel,tops,lowest_levels",
    [
        ("DP832", (), 1, "32.00 3.200 33.00 3.300", "0.01 0.001"),
        ("DP832", (), 3, "5.30 3.200 5.50 3.300", "0.01 0.001"),
        ("DP832", OPTIONS[:1], 2, "32.000 3.200 33.000 3.300", "0.001 0.001"),
        ("DP832A", (), 3, "5.300 3.200 5.500 3.300", "0.001 0.001"),
        ("DP822", (), 1, "21.00 5.30 22.00 5.50", "0.01 0.01"),
        ("DP822", (), 2, "5.30 16.40 5.50 16.80", "0.01 0.01"),
        ("DP822", OPTIONS[:1], 1, "21.000 5.300 22.000 5.5000", "0.001 0.0001"),
        ("DP822A", (), 1, "21.000 5.300 22.000 5.5000", "0.001 0.0001"),
        ("DP822A", (), 2, "5.300 16.400 5.500 16.800", "0.001 0.001"),
        ("DP821", (), 1, "63.00 1.050 66.00 1.100", "0.01 0.010"),
        ("DP821", (), 2, "8.40 10.50 8.80 11.00", "0.01 0.01"),
        ("DP821A", (), 1, "63.000 1.0500 66.000 1.1000", "0.001 0.0001"),
        ("DP821A", (), 2, "8.400 10.500 8.800 11.000", "0.001 0.001"),
    ],
)
def test_a_value_is_kept_to_the_step_or_refused(
    model, fitted, channel, tops, lowest_levels
):
    supply = Supply(model, options=fitted)
    lows = [None, None, *map(Decimal, lowest_levels.split())]
    for form, top, low in zip(
        (
            (f":SOUR{channel}:VOLT", ""),
            (f":SOUR{channel}:CURR", ""),
            (":OUTP:OVP:VAL", f"CH{channel}"),
            (":OUTP:OCP:VAL", f"CH{channel}"),
        ),
        tops.split(),
        lows,
        strict=True,
    ):
        header, name = form
        step = Decimal(1).scaleb(Decimal(top).as_tuple().exponent)
        comma = name and name + ","

        def kept(value, header=header, name=name, comma=comma):
            supply.send(f"{header} {comma}{value}")
            return supply.ask(f"{header}? {name}".rstrip())

        if low is not None:
            assert supply.ask(f"{header}? {name}") == top  # the factory's level
            assert Decimal(kept(low)) == low
            assert Decimal(kept(low * Decimal("1.5"))) == 2 * low
        assert kept(Decimal(top) - step * Decimal("0.9")) == top  # always up
        below = -step if low is None else low * Decimal("0.4")
        for value in (Decimal(top) + step, Decimal(top) + step / 10, below, "1E30"):
            assert supply.error_after(f"{header} {comma}{value}") == OUT_OF_RANGE
        assert supply.ask(f"{header}? {name}".rstrip()) == top


def test_switches_setpoints_and_readings_belong_to_one_channel():
    supply = Supply()
    supply.send(":INST:NSEL 2", ":OUTPUT:STATE CH1,ON")
    assert supply.on() == ["CH1"] and supply.ask(":OUTP?") == "OFF"
    # With no channel named it's the selected one, whatever the guide's tables say.
    supply.send(":OUTP ON", ":VOLT 3", ":SOUR:CURR 500mA", ":SOUR1:VOLT 5")
    assert supply.on() == ["CH1", "CH2"]
    assert [supply.ask(f":SOUR{n}:VOLT?") for n in "123"] == ["5.00", "3.00", "0.00"]
    assert [supply.ask(f":SOUR{n}:CURR?") for n in "12"] == ["3.000", "0.500"]
    supply.sim.set_load("CH1", 10)
    for amps, reading, mode in (
        ("1", "5.0000,0.5000,2.500", "CV"),
        ("0.5", "5.0000,0.5000,2.500", "UR"),
        ("0.4", "4.0000,0.4000,1.600", "CC"),
    ):
        supply.send(f":SOUR1:CURR {amps}")
        assert supply.ask(":MEAS:ALL? CH1") == reading
        assert supply.ask(":OUTP:CVCC? CH1") == mode
    for bad in ("CH1,0", "CH1,FALSE", "CH4,OFF", "CH1, OFF", "ALL,OFF", "CH1"):
        assert supply.error_after(f":OUTP {bad}") == BAD_VALUE
    assert Supply("DP821").error_after(":INST:NSEL 3") == BAD_VALUE
    supply.send(":OUTP CH1,OFF")
    assert supply.on() == ["CH2"]
    assert supply.ask(":MEAS:ALL? CH1") == "0.0000,0.0000,0.000"

    # A key toggles, in remote too, and leaves the supply there. Back is another key.
    assert supply.sim.remote
    supply.sim.panel_output_key("CH1")
    supply.sim.panel_output_key("CH2")
    assert supply.sim.remote and supply.on() == ["CH1"]
    supply.write(":SYST:LOC")
    assert not supply.sim.remote
    supply.sim.shut_off("CH1")
    assert supply.on() == [] and supply.changes("output") == [
        ("server", "CH1", True),
        ("server", "CH2", True),
        ("server", "CH1", False),
        ("panel", "CH1", True),
        ("panel", "CH2", False),
        ("supply", "CH1", False),
    ]


@pytest.mark.parametrize(
    "which,source,level,over",
    [("OVP", "VOLT", "5", "5.01"), ("OCP", "CURR", "0.5", "5.01")],
)
def test_a_trip_blocks_an_on_until_it_is_cleared(which, source, level, over):
    supply = Supply()
    supply.sim.set_load("CH1", 10)
    protection, tripped = f":OUTP:{which}", f":OUTP:{which}:QUES? CH1"
    supply.send(":SOUR1:VOLT 5", f"{protection}:VAL CH1,{level}")
    supply.send(f"{protection} CH1,ON", ":OUTP CH1,ON", ":OUTP CH3,ON")
    assert supply.on() == ["CH1", "CH3"]  # at the level isn't over it
    assert supply.ask(tripped) == "NO"
    supply.send(f":SOUR1:VOLT {over}")
    assert supply.on() == ["CH3"] and supply.ask(tripped) == "YES"
    other = "OCP" if which == "OVP" else "OVP"
    assert supply.ask(f":OUTP:{other}:QUES? CH1") == "NO"
    assert supply.changes("output")[-1] == ("supply", "CH1", False)
    # Neither an ON, a key nor turning the protection off gets past it.
    assert supply.ask(f"{protection}? CH1") == "ON"
    supply.send(":OUTP CH1,ON", f"{protection} CH1,OFF", ":OUTP CH1,ON")
    supply.sim.panel_output_key("CH1")
    assert supply.on() == ["CH3"] and supply.ask(f"{protection}? CH1") == "OFF"

    # With the cause still there, the spelling that also turns on is refused and the
    # other lets the output trip again.
    supply.send(f"{protection} CH1,ON")
    assert supply.error_after(f":SOUR1:{source}:PROT:CLE") == CONFLICT
    assert supply.ask(tripped) == "YES"
    supply.send(f"{protection}:CLEAR CH1")
    assert supply.ask(tripped) == "NO" and supply.on() == ["CH3"]
    supply.send(":OUTP CH1,ON")
    assert supply.on() == ["CH3"] and supply.ask(tripped) == "YES"

    supply.send(":SOUR1:VOLT 4", f":SOUR1:{source}:PROT:CLE")
    assert supply.on() == ["CH1", "CH3"] and supply.ask(tripped) == "NO"
    assert supply.changes("output")[-1] == ("server", "CH1", True)
    supply.send(f":SOUR2:{source}:PROT:CLE")  # turns on one that never tripped
    assert supply.on() == ["CH1", "CH2", "CH3"]

    supply.sim.label_only_clear = True
    supply.send(f":SOUR1:VOLT {over}", ":SOUR1:VOLT 4", f"{protection}:CLEAR CH1")
    supply.send(":OUTP CH1,ON")
    assert supply.ask(tripped) == "NO" and supply.on() == ["CH2", "CH3"]


def test_tracking_copies_the_volts_and_sync_the_switch():
    supply = Supply()

    def volts():
        return [supply.ask(f":SOUR{n}:VOLT?") for n in "123"]

    supply.sim.panel_set_track("CH2", True)
    assert [supply.ask(f":OUTP:TRAC? CH{n}") for n in "123"] == ["ON", "ON", "NONE"]
    supply.send(":SOUR1:VOLT 5", ":SOUR1:CURR 1", ":OUTP:OVP:VAL CH1,6")
    supply.send(":OUTP:OVP CH1,ON", ":OUTP CH1,ON", ":SOUR3:VOLT 1")
    assert volts() == ["5.00", "5.00", "1.00"] and supply.on() == ["CH1"]
    assert supply.ask(":SOUR2:CURR?") == "3.000"
    assert supply.ask(":OUTP:OVP:VAL? CH2") == "33.00"
    assert supply.ask(":OUTP:OVP? CH2") == "OFF"

    # One way only. The partner is live and moves, and writing the same value counts.
    supply.send(":OUTP CH1,OFF", ":OUTP CH2,ON")
    supply.sim.panel_set_pair(track_together=False)
    supply.sim.panel_set_track("CH1", False)
    supply.sim.panel_set_track("CH2", False)
    assert supply.ask(":SYST:TRACKM?") == "INDE"
    supply.send(":SOUR2:VOLT 7")
    assert volts() == ["5.00", "7.00", "1.00"]
    supply.sim.panel_set_track("CH1", True)
    supply.send(":SOUR1:VOLT 5")
    assert volts() == ["5.00", "5.00", "1.00"]
    assert supply.sim.measured("CH2") == (5.0, 0.0)
    assert supply.changes("volts")[-1] == ("server", "CH2", Decimal("5.00"))

    # The partner takes no volts of its own, and with sync no switch either.
    supply.send(":SOUR2:VOLT 7", ":SOUR2:CURR 2", ":OUTP CH2,OFF")
    assert volts() == ["5.00", "5.00", "1.00"] and supply.on() == []
    assert supply.ask(":SOUR2:CURR?") == "2.000"
    supply.sim.panel_set_pair(sync=True)
    supply.send(":OUTP CH2,ON")
    supply.sim.panel_output_key("CH2")
    assert supply.on() == []
    supply.send(":OUTP CH1,ON", ":OUTP CH2,OFF")
    assert supply.on() == ["CH1", "CH2"]
    supply.send(":OUTP CH1,OFF")
    assert supply.on() == []
    with pytest.raises(ValueError):
        supply.sim.panel_set("CH2", volts="7")

    supply.sim.panel_set_pair(sync=False)
    supply.sim.panel_set_track("CH1", False)
    supply.send(":OUTP CH2,ON")
    supply.sim.panel_set_pair(sync=True)
    assert supply.ask(":SYST:ONOFFS?") == "ON"
    supply.send(":OUTP CH1,OFF")
    assert supply.on() == ["CH2"]  # it was off already: nothing to copy
    supply.send(":OUTP CH2,OFF", ":OUTP CH3,ON", ":OUTP CH1,ON")
    assert supply.on() == ["CH1", "CH2", "CH3"]
    supply.send(":SOUR1:VOLT 7")
    assert supply.on() == ["CH3"]  # CH1 trips, and CH2 goes with it
    supply.send(":OUTP CH1,ON")
    assert supply.on() == ["CH3"]  # the trip blocks it, so there's nothing to copy

    without = Supply("DP822A")
    assert without.ask(":OUTP:TRAC? CH1") == "NONE"
    assert without.error_after(":SYST:ONOFFS?") == UNKNOWN


@pytest.mark.parametrize("end,ends_on", [("ON", True), ("OFF", False), ("LAST", True)])
def test_a_delayer_and_a_timer_go_on_by_themselves(end, ends_on):
    supply = Supply()
    sim, clock = supply.sim, supply.clock
    sim.reply_delay_s = 0
    sim.panel_set_program("CH1", "delayer", True, [(False, 2), (True, 3)], cycles=None)
    supply.send(":INST:NSEL 1", ":OUTP CH1,ON", ":OUTP CH1,OFF")
    assert supply.ask(":DELAY?") == "ON" and supply.on() == []
    clock.sleep(2)
    assert supply.on() == ["CH1"]  # after an OFF
    supply.send(":OUTP CH1,OFF")
    clock.sleep(100_000)
    assert supply.changes("output")[-2:] == [
        ("supply", "CH1", False),
        ("supply", "CH1", True),
    ]
    assert supply.error_after(":TIME ON") == CONFLICT
    supply.send(":DELAY OFF", ":OUTP CH1,OFF")
    sim.panel_set_program("CH1", "delayer", False, [(False, 1), (True, 1)], end=end)
    supply.send(":DELAY ON")
    clock.sleep(1.5)
    assert supply.on() == ["CH1"]
    if ends_on:
        supply.send(":OUTP CH1,OFF")  # halfway through the last group
    clock.sleep(10)
    assert supply.on() == ["CH1"] * ends_on and supply.ask(":DELAY?") == "OFF"

    groups = [("5", "1", 2), ("9", "1", 3)]
    last = "OFF" if end == "OFF" else "LAST"
    sim.panel_set_program("CH2", "timer", True, groups, end=last)
    assert supply.ask(":TIME?") == "OFF"  # CH1's, which is still selected
    supply.send(":INST:NSEL 2", ":SOUR2:VOLT 1")
    assert supply.ask(":TIME?") == "ON" and sim.measured("CH2")[0] == 0
    supply.send(":OUTP CH2,ON")
    assert supply.ask(":SOUR2:VOLT?") == "1.00" and sim.measured("CH2")[0] == 5
    clock.sleep(2)
    supply.send(":SOUR2:VOLT 3")
    assert sim.measured("CH2")[0] == 9
    supply.send(":OUTP CH2,OFF", ":OUTP CH2,ON")
    assert sim.measured("CH2")[0] == 5  # from the first group again
    clock.sleep(5)
    assert supply.ask(":TIME?") == "OFF" and supply.ask(":SOUR2:VOLT?") == "3.00"
    assert sim.measured("CH2")[0] == (0 if last == "OFF" else 9)
    supply.send(":SOUR2:VOLT 3", ":OUTP CH2,ON")
    assert sim.measured("CH2")[0] == 3
    supply.send(":OUTP:OVP:VAL CH2,4", ":OUTP:OVP CH2,ON", ":TIME ON")
    assert supply.ask(":OUTP:OVP:QUES? CH2") == "YES"  # tripped by the timer's volts


@pytest.mark.parametrize(
    "kind,response,wire,expected",
    [
        ("RISE", "ON", (True, False, True), (True, False, True)),
        ("FALL", "ALTER", (True, False, True, False), (False, True, True, False)),
        ("HIGH", "ON", (True, False, True), (True, True, True)),
        ("LOW", "OFF", (True, False), (False, False)),
    ],
)
def test_a_trigger_input_switches_an_output(kind, response, wire, expected):
    supply = Supply(options=("DP8-TRIGGER",))
    sim = supply.sim
    sim.panel_set_trigger_input(
        "D1", True, channels=("CH2", "CH3"), type=kind, response=response
    )
    assert supply.ask(":TRIG:IN? D1") == "D1,ON"
    for unnamed in (":TRIG:IN?", ":TRIG:IN OFF"):
        assert supply.error_after(unnamed) == BAD_VALUE
    for high, reads in zip(wire, expected, strict=True):
        sim.drive_line("D1", high)
        assert supply.on() == (["CH2", "CH3"] if reads else [])
        if response == "ALTER":
            continue  # the next falling edge turns them off
        # An OFF holds unless a level that turns on is still there.
        supply.send(":OUTP CH2,OFF", ":OUTP CH3,OFF")
        held = kind == "HIGH" and high
        assert supply.on() == (["CH2", "CH3"] if held else [])
    supply.send(":OUTP CH2,ON")
    assert ("CH2" in supply.on()) is (kind != "LOW")  # held off
    supply.send(":TRIG:IN D1,OFF", ":OUTP CH2,OFF", ":OUTP CH3,OFF")
    sim.drive_line("D1", not high)
    sim.drive_line("D1", high)
    assert supply.on() == []

    # The bus trigger moves the levels, and turns the outputs on.
    sim.set_bus_trigger("CH3", "2", "0.2", delay_s=3, coupled=("CH3",))
    assert supply.error_after("*TRG") == '-211,"Trigger ignored"'
    supply.send(":INIT" if kind == "RISE" else ":TRIG:IN:IMME", "*TRG", ":INST:NSEL 2")
    assert supply.on() == []
    supply.clock.sleep(3)
    assert supply.on() == ["CH1", "CH3"] and supply.ask(":SOUR3:VOLT?") == "2.00"

    # CH1 is held on. An OFF brings CH2 on with it, which trips and takes CH1 along.
    supply.send(":SOUR2:VOLT 2", ":OUTP:OVP:VAL CH2,1", ":OUTP:OVP CH2,ON")
    sim.panel_set_trigger_input("D2", True, type="LOW", response="ON")
    sim.panel_set_pair(sync=True)
    supply.write(":OUTP CH1,OFF")
    assert [sim.channel(name).output for name in sim.names] == [True, False, True]
    assert supply.ask(":OUTP? CH1") == "ON"
    sim.panel_set_trigger_input("D3", True, type="LOW", response="OFF")
    assert supply.ask(":OUTP? CH1") == "ON"  # the two disagree


@pytest.mark.parametrize(
    "text",
    [
        ":FOO?",
        ":OUTP:TIME:STAT? P30V",
        ":OUTPU? CH1",
        "OUTP? CH1",
        ":OUTP? CH1\r",
        ":OUTP CH1,OFF;:OUTP? CH1",
    ],
)
def test_a_query_it_does_not_know_costs_the_link(text):
    supply = Supply()
    supply.send(":OUTP CH1,ON")
    supply.write(text)
    assert supply.sim.log[-1].kind == "refused"
    with pytest.raises(TimeoutError):
        supply.read()
    with pytest.raises(BrokenPipeError):
        supply.write(":OUTP CH1,OFF")
    supply.reopen()
    supply.sim.recovers_by = "nothing"
    supply.port.clear()
    with pytest.raises(BrokenPipeError):
        supply.write(":OUTP CH1,OFF")
    supply.sim.recovers_by = "clear"
    supply.port.clear()
    assert supply.on() == ["CH1"]  # a clear leaves the output on, and the errors
    first, second = supply.ask(":SYST:ERR?"), supply.ask(":SYST:ERR?")
    assert first in (UNKNOWN, BAD_VALUE) and second.startswith("-420")
    errors = [e.detail for e in supply.sim.log if e.kind == "error"]
    assert errors[-1] == "-420"
    assert supply.ask(":SYST:ERR?") == NO_ERROR

    # An unread reply comes first, even through a new descriptor.
    supply.write(":OUTP? CH1")
    supply.clock.sleep(1)
    supply.reopen()
    assert supply.ask(":OUTP? CH2") == "ON"
    assert supply.read() == "OFF"
    assert supply.ask(":SYST:ERR?").startswith("-410")
    supply.write(":OUTP? CH1")
    supply.port.clear()
    assert supply.ask(":OUTP? CH2") == "OFF"
    for _ in range(25):
        supply.write(":FOO 1")
    codes = [supply.ask(":SYST:ERR?").split(",")[0] for _ in range(21)]
    assert codes == ["-113"] * 19 + ["-350", "0"]

    # A clear that does nothing leaves a late reply late.
    supply.sim.recovers_by = "nothing"
    supply.port.set_timeout(100)
    supply.write(":OUTP? CH1")
    with pytest.raises(TimeoutError):
        supply.read()
    supply.port.clear()
    supply.clock.sleep(1)
    assert supply.read() == ""

    supply.sim.recovers_by = "reopen"
    supply.write(":OUTP? CH1")
    with pytest.raises(TimeoutError):
        supply.read()
    supply.reopen()
    assert supply.ask(":OUTP? CH2") == "OFF"
    supply.write(text)
    with pytest.raises(TimeoutError):
        supply.read()
    supply.reopen()
    assert supply.on() == ["CH1"]


@pytest.mark.parametrize("last", [False, True])
def test_a_replug_keeps_everything_and_a_power_cycle_what_the_setting_says(last):
    supply = Supply()
    sim, clock = supply.sim, supply.clock
    supply.send(":SOUR1:VOLT 5", ":OUTP:OVP:VAL CH1,4", ":OUTP:OVP CH1,ON")
    supply.send(":SOUR2:VOLT 2", ":INST:NSEL 2", ":OUTP CH1,ON", ":OUTP CH3,ON")
    sim.panel_set_program("CH2", "delayer", True, [(False, 5), (True, 60)], cycles=None)
    sim.panel_set_power_on(last=last)
    old = supply.port
    with pytest.raises(TimeoutError):
        supply.ask(":FOO?")  # which wedges the link
    sim.gone = True
    clock.sleep(6)
    sim.gone = False
    with pytest.raises(DeviceGone):
        old.read(100)
    supply.reopen()
    assert supply.on() == ["CH2", "CH3"] and supply.ask(":SOUR2:VOLT?") == "2.00"
    assert supply.ask(":SYST:POWE?") == ("LAST" if last else "DEFAULT")

    # The power goes while a read waits, for a reply or for nothing.
    waits = []
    supply.port.sleep = lambda seconds: (waits.append(seconds), sim.power_cycle())
    supply.write(":FOO?" if last else ":OUTP? CH1")
    with pytest.raises(DeviceGone):
        supply.read()
    assert len(waits) == 1  # it fails at once
    supply.reopen()
    assert supply.on() == []
    assert supply.changes("output")[-2:] == [
        ("power", "CH2", False),
        ("power", "CH3", False),
    ]
    assert supply.ask(":SYST:ERR?") == NO_ERROR
    expected = ["5.00", "4.00", "ON", "YES", "2", "ON"]
    if not last:
        expected = ["0.00", "33.00", "OFF", "NO", "1", "OFF"]
    asked = (":SOUR1:VOLT?", ":OUTP:OVP:VAL? CH1", ":OUTP:OVP? CH1")
    asked += (":OUTP:OVP:QUES? CH1", ":INST:NSEL?", ":DELAY?")
    assert [supply.ask(query) for query in asked] == expected
    clock.sleep(6)
    assert supply.on() == ["CH2"] * last  # nobody turned it on


# The guide's pages, by chapter.
PAGES = {"1": 13, "2": 158, "3": 6, "4": 18, "5": 12}


@pytest.mark.parametrize(
    "simulator,pages",
    [
        ("rigol_dp800", PAGES),
        ("tek_afg3000", {"1": 6, "2": 104, "3": 20, "4": 4}),
        ("rigol_ds1000z", {"1": 6, "2": 230, "3": 18}),
        ("rigol_dg1000z", {"1": 6, "2": 208, "5": 14}),
        ("korad_ka", {}),  # its sheets have no chapters
        ("siglent_sds", {}),  # nor has its guide
        ("siglent_sds1000xe", {}),  # nor this one
        ("rigol_dho800", {}),  # nor this one
        ("siglent_spd", {}),  # nor its quick start
    ],
)
def test_every_assumption_cites_a_page_or_says_it_is_a_guess(simulator, pages):
    """For each simulator that models what a manual says."""
    assumptions = sim_assumptions(simulator)
    for assumption in assumptions:
        assert "Not yet settled on the bench" in assumption, assumption
        assert not INTERNAL.search(assumption), assumption
        cited = re.findall(r"\b([1-5])-(\d+)", assumption)
        assert cited or re.search(r"\b([Gg]uess|p\. \d)", assumption), assumption
        assert all(1 <= int(page) <= pages[chapter] for chapter, page in cited)
    openings = [assumption.split(":")[0] for assumption in assumptions]
    assert len(openings) == len(set(openings))
    assert all(len(opening) < 40 for opening in openings)
