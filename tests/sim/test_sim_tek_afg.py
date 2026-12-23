"""SimTekAFG, the simulated Tektronix AFG2021 generator.

Each test cites where its behaviour comes from:
- "run 1" to "run 4": the bench runs of 2026-12-13 (docs/Instruments.md, the
  AFG2021 section);
- "2026-12-09": the earlier exploration run;
- "p. 2-55": the programmer manual (077-0587-01), for what the bench hasn't shown.
  Those behaviours are also in SIM_ASSUMPTIONS, marked not yet settled.

The sim is reached as the server reaches the real generator: through a
SimKernelPort that waits on the same fake clock.
"""

import errno
import struct

import pytest
from conftest import ASSUMPTIONS, INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_afg import (
    SimEvent,
    SimTekAFG,
    TriggerOut,
    shown_at_load,
)
from beamfind.transports.base import DeviceGone
from beamfind.transports.usbtmc import EOM

SIM_ASSUMPTIONS = sim_assumptions("tek_afg")

IDN = "TEKTRONIX,AFG2021,1234567,SCPI:99.0 FV:1.1.9"
STATE = (
    "OUTPut1?",
    "OUTPut1:IMPedance?",
    "SOURce1:FUNCtion?",
    "SOURce1:FREQuency?",
    "SOURce1:VOLTage:UNIT?",
    "SOURce1:VOLTage?",
    "SOURce1:VOLTage:OFFSet?",
    "SOURce1:VOLTage:HIGH?",
    "SOURce1:VOLTage:LOW?",
    "SOURce1:VOLTage:LIMit:HIGH?",
    "SOURce1:VOLTage:LIMit:LOW?",
    "SOURce1:PHASe?",
    "SOURce1:FREQuency:MODE?",
    "SOURce1:AM:STATe?",
    "SOURce1:FM:STATe?",
    "SOURce1:BURSt:STATe?",
    "SOURce1:COMBine:FEED?",
)
# The baseline most of run 1's steps started from.
BASELINE = (
    "OUTPut1:IMPedance 50",
    "SOURce1:FUNCtion SINusoid",
    "SOURce1:FREQuency 1000",
    "SOURce1:VOLTage:LIMit:HIGH 5",
    "SOURce1:VOLTage:LIMit:LOW -5",
    "SOURce1:VOLTage:UNIT VPP",
    "SOURce1:VOLTage 1",
    "SOURce1:VOLTage:OFFSet 0",
)


class AFG:
    """A SimTekAFG on a fake clock, through a simulated port that waits as the
    kernel's does."""

    def __init__(self, **kwargs) -> None:
        self.clock = FakeClock()
        self.sim = SimTekAFG(clock=self.clock.monotonic, **kwargs)
        self.port = self.reopen()

    def reopen(self) -> SimKernelPort:
        self.port = SimKernelPort(
            self.sim, clock=self.clock.monotonic, sleep=self.clock.sleep
        )
        return self.port

    def send(self, *texts: str) -> None:
        for text in texts:
            self.port.write(text.encode("latin-1") + b"\n")

    def read(self) -> bytes:
        """One whole reply, read until its EOM transfer."""
        chunks = []
        while True:
            chunks.append(self.port.read(65536))
            if self.port.transfer_attributes() & EOM:
                return b"".join(chunks)

    def ask(self, text: str) -> str:
        self.send(text)
        return self.read().decode("latin-1").removesuffix("\n")

    def errors(self) -> list[str]:
        """*ESR?, then the error queue up to "No error", as the bench read them."""
        found = [self.ask("*ESR?")]
        while (error := self.ask("SYSTem:ERRor?")) != '0,"No error"':
            found.append(error)
        return found

    def state(self) -> dict[str, str]:
        return {query: self.ask(query) for query in STATE}

    def resync(self) -> int:
        """Run 1's resync: *IDN? with no read request, its reply collected by a raw
        read, until a raw read finds nothing. How many replies it collected."""
        collected = 0
        while True:
            self.send("*IDN?")
            # Let the raw read wait for a short reply to reach the endpoint.
            self.clock.sleep(0.010)
            assert not self.sim.reply_pending()
            transfer = self.sim.raw_transfer(65536)
            if transfer is None:
                return collected
            assert transfer == ((IDN + "\n").encode(), True)
            collected += 1

    def idle(self) -> bool:
        """Nothing is queued for the host, ready or coming."""
        sim = self.sim
        return sim.raw_transfer(65536) is None and not sim.reply_pending()


@pytest.fixture
def afg() -> AFG:
    afg = AFG()
    afg.errors()  # the power-on event
    return afg


def refused(code: int, unit: str) -> str:
    texts = {
        -222: "Data out of range; parameter out of range",
        -221: "Settings conflict; ",
    }
    return f'{code},"{texts[code]} - {unit}"'


def test_identity_and_power_on_error():
    # Run 1: the reply has no space before its LF, and the generator powers up
    # with ESR 128 and -500 queued.
    afg = AFG()
    afg.send("*IDN?")
    assert afg.read() == (IDN + "\n").encode()
    assert afg.errors() == ["128", '-500,"Power on"']
    assert afg.errors() == ["0"]
    assert afg.ask("*OPT?") == "0"
    assert afg.ask("SYSTem:VERSion?") == "1999.0"
    # Run 1's framing: no terminator, CR LF, a leading colon, a continued path and
    # lower case; two queries after *IDN? in one message give the first and -440.
    afg.port.write(b"*IDN?")
    assert afg.read() == (IDN + "\n").encode()
    afg.port.write(b"SOURce1:FREQuency 1000;FREQuency?\r\n")
    assert afg.read() == b"1.000000000E3\n"
    assert afg.ask("sour1:freq?") == "1.000000000E3"
    assert afg.ask("SOURce1:FREQuency 2000;:SOURce1:FREQuency?") == "2.000000000E3"
    assert afg.ask("*IDN?;*OPT?") == IDN
    assert afg.errors() == [
        "4",
        '-440,"Query UNTERMINATED after indefinite response;  - *OPT?"',
    ]
    # An unread reply is dropped by the next message, which goes on.
    afg.send("*IDN?")
    assert afg.ask("OUTPut1?") == "0"
    assert afg.errors() == ["4", '-410,"Query INTERRUPTED"']


@pytest.mark.parametrize("first,reply", [("OUTP1?", "0"), ("*OPC?", "1")])
def test_compound_query_stops_at_the_second_query(afg, first, reply):
    # Extend run 1's *IDN?;*OPT? result to other first queries.
    assert afg.ask(f"{first};*OPT?;:OUTP1 ON") == reply
    assert afg.errors() == [
        "4",
        '-440,"Query UNTERMINATED after indefinite response;  - *OPT?"',
    ]
    assert not afg.sim.real_output().on


def test_second_query_cannot_mask_a_missing_first_reply(afg):
    afg.send("SOURce1:FOOBar?;*OPT?")
    assert afg.port.read_stb() == 0
    assert afg.errors() == [
        "36",
        '-113,"Undefined header; unrecognized command - SOURce1:FOOBar?"',
        '-440,"Query UNTERMINATED after indefinite response;  - *OPT?"',
    ]


@pytest.mark.parametrize(
    "write",
    [
        "SOURce1:VOLTage 50",
        "SOURce1:VOLTage 0.0001",
        "SOURce1:FREQuency 1E9",
        "SOURce1:FREQuency 25E6",
        "SOURce1:FREQuency -5",
        "SOURce1:VOLTage:OFFSet 20",
        "SOURce1:PHASe 10",
        "OUTPut1:IMPedance 0",
        "SOURce1:VOLTage:LIMit:HIGH 20",
    ],
)
def test_out_of_range_writes_are_refused_and_change_nothing(afg, write):
    # Run 1, the out-of-range steps, each from the baseline.
    afg.send(*BASELINE)
    before = afg.state()
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert afg.state() == before
    assert afg.sim.log[-1].kind == "refused"
    # An undefined header alike: -113 names the header and a space.
    afg.send("SOURce1:FOOBar 1")
    assert afg.errors() == [
        "32",
        '-113,"Undefined header; unrecognized command - SOURce1:FOOBar "',
    ]
    assert afg.state() == before


def test_levels_are_held_open_circuit_and_shown_at_the_load_setting(afg):
    # Run 1, the limits and side-effects steps: 1 Vpp and +/-5 V limits set at
    # 50 ohms are 2 Vpp and +/-10 V open circuit.
    afg.send(*BASELINE)
    levels = (
        "OUTPut1:IMPedance?",
        "SOURce1:VOLTage?",
        "SOURce1:VOLTage:HIGH?",
        "SOURce1:VOLTage:LOW?",
        "SOURce1:VOLTage:LIMit:HIGH?",
        "SOURce1:VOLTage:LIMit:LOW?",
    )
    shown = {
        "50": ("50E0", "1.000E0", "500E-3", "-500E-3", "5.000E0", "-5.000E0"),
        "INFinity": (
            "99.0E36",
            "2.000E0",
            "1.000E0",
            "-1.000E0",
            "10.00E0",
            "-10.00E0",
        ),
        "1000": ("1.00E3", "1.905E0", "953E-3", "-953E-3", "9.524E0", "-9.524E0"),
    }
    for load in ("INFinity", "50", "1000", "INFinity", "50"):
        afg.send(f"OUTPut1:IMPedance {load}")
        assert tuple(afg.ask(q) for q in levels) == shown[load], load
    # A level written at High Z is the same open-circuit level at 50 ohms.
    afg.send("OUTPut1:IMPedance INFinity", "SOURce1:VOLTage 2")
    afg.send("OUTPut1:IMPedance 50")
    assert afg.ask("SOURce1:VOLTage?") == "1.000E0"
    assert afg.errors() == ["0"]
    # The real output doesn't move with the load setting: it is open-circuit.
    afg.send("OUTPut1 ON")
    real = afg.sim.real_output()
    afg.send("OUTPut1:IMPedance 1000")
    assert afg.sim.real_output() == real
    assert (real.high, real.low) == (1.0, -1.0)
    assert shown_at_load(real.high, 50) == 0.5
    assert shown_at_load(real.high, float("inf")) == 1.0


def test_the_last_unit_writer_wins_and_replies_follow_it(afg):
    # Run 1: VOLTage? replies in the current unit, and an explicit VPP is taken
    # as Vpp whatever the unit.
    afg.send(*BASELINE, "SOURce1:VOLTage:UNIT VRMS")
    assert afg.ask("SOURce1:VOLTage?") == "353.6E-3"
    afg.send("SOURce1:VOLTage 1VPP")
    assert afg.ask("SOURce1:VOLTage?") == "353.6E-3"
    afg.send("SOURce1:VOLTage:UNIT DBM")
    assert afg.ask("SOURce1:VOLTage?") == "3.979E0"
    # Run 3: the panel's unit shows remotely, and a remote unit takes over again.
    afg.send("SOURce1:VOLTage:UNIT VPP")
    assert afg.sim.panel_set_amplitude(1.5)
    assert afg.ask("SOURce1:VOLTage?") == "1.500E0"
    assert afg.sim.panel_set_unit("VRMS")
    assert afg.ask("SOURce1:VOLTage:UNIT?") == "VRMS"
    assert afg.ask("SOURce1:VOLTage?") == "530.3E-3"
    afg.send("SOURce1:VOLTage:UNIT VPP")
    assert afg.ask("SOURce1:VOLTage?") == "1.500E0"
    # Off sine there is no Vrms or dBm (SIM_ASSUMPTIONS: units).
    afg.send("SOURce1:VOLTage:UNIT VRMS", "SOURce1:FUNCtion SQUare")
    assert afg.ask("SOURce1:VOLTage:UNIT?") == "VPP"
    afg.send("SOURce1:VOLTage:UNIT DBM")
    assert afg.errors() == ["16", refused(-221, "SOURce1:VOLTage:UNIT DBM")]


@pytest.mark.parametrize("unit,value", [("VRMS", 1), ("DBM", 0)])
def test_round_amplitude_converts_before_rounding(afg, unit, value):
    # Run 1 read these units from Vpp. Test the reverse conversion too.
    afg.send(f"VOLT:UNIT {unit}", f"VOLT {value}")
    assert float(afg.ask("VOLT?")) == value
    assert afg.sim.panel_set_amplitude(value)
    assert float(afg.ask("VOLT?")) == value
    assert afg.errors() == ["0"]


def test_peak_readback_at_the_limit_keeps_the_outer_rounding(afg):
    # Run 1 showed +/-953 mV for 1.905 Vpp at 1 kohm. At maximum the
    # corresponding outward rounding is assumed, even past the shown limits.
    afg.send("OUTP1:IMP 1000", "VOLT MAX", "OUTP1 ON")
    assert afg.ask("VOLT?") == "19.05E0"
    assert (afg.ask("VOLT:HIGH?"), afg.ask("VOLT:LOW?")) == ("9.525E0", "-9.525E0")
    assert (afg.ask("VOLT:LIM:HIGH?"), afg.ask("VOLT:LIM:LOW?")) == (
        "9.524E0",
        "-9.524E0",
    )
    real = afg.sim.real_output()
    assert (real.high, real.low) == (10, -10)
    afg.send("VOLT:UNIT VRMS")
    assert afg.ask("VOLT? MAX") == "6.734E0"
    assert afg.ask("VOLT?") == afg.ask("VOLT? MAX")


@pytest.mark.parametrize(
    "write", ["VOLT 9999DBM", "*SAV 1E999", "DATA:DEF EMEM,1E999", "AM:STAT 1E999"]
)
def test_conversion_overflow_refuses_the_write(afg, write):
    # Extend run 1's -222 refusal to values too large to convert.
    afg.send("OUTP1 ON")
    before = afg.sim.real_output()
    edit = afg.sim.edit
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert afg.sim.real_output() == before
    assert afg.sim.edit == edit
    assert not afg.sim.saved


def test_panel_refuses_dbm_overflow(afg):
    afg.send("VOLT:UNIT DBM", "OUTP1 ON")
    before = afg.sim.real_output()
    assert not afg.sim.panel_set_amplitude(9999)
    assert afg.sim.real_output() == before


def test_phase_replies_in_radians(afg):
    # Run 1: 90 degrees reads back as radians; 10 rad is beyond 2 pi.
    afg.send(*BASELINE, "SOURce1:PHASe 90DEG")
    assert afg.ask("SOURce1:PHASe?") == "1.57080"
    afg.send("SOURce1:PHASe -0.5")
    assert afg.ask("SOURce1:PHASe?") == "-0.50000"
    afg.send("SOURce1:PHASe 10")
    assert afg.errors() == ["16", refused(-222, "SOURce1:PHASe 10")]
    assert afg.ask("SOURce1:PHASe?") == "-0.50000"
    # p. 2-56: no phase for pulse, noise or DC.
    afg.send("SOURce1:FUNCtion PULSe", "SOURce1:PHASe 0")
    assert afg.errors() == ["16", refused(-221, "SOURce1:PHASe 0")]


@pytest.mark.parametrize(
    "command,minimum,maximum",
    [
        ("FUNC:RAMP:SYMM", 0, 100),
        ("AM:DEPT", 0, 120),
        ("FM:DEV", 0, 1e7),
        ("PM:DEV", 0, 3.14159),
        ("PWM:DEV:DCYC", 0, 50),
        ("PULS:DEL", 0, 1000),
        ("PULS:PER", 528.8e-9, 1000),
        ("PULS:TRAN:LEAD", 18e-9, 607e-9),
        ("PULS:TRAN:TRA", 18e-9, 607e-9),
        ("PULS:WIDT", 30e-9, 971.2e-9),
        ("SWE:HTIM", 0, 300),
        ("SWE:RTIM", 0, 300),
        ("SWE:TIME", 1e-3, 300),
        ("BURS:NCYC", 1, 1e6),
        ("BURS:TDEL", 0, 85),
        ("TRIG:TIM", 1e-6, 500),
    ],
)
def test_numeric_setting_extrema(afg, command, minimum, maximum):
    # Assume the keywords select the feasible endpoints. Pulse extrema
    # account for run 1's 1 us period, 500 ns width and two 18 ns edges.
    for word, expected in (("MINimum", minimum), ("MAXimum", maximum)):
        afg.send(f"{command} {word}")
        assert afg.errors() == ["0"]
        assert float(afg.ask(f"{command}?")) == pytest.approx(expected)


@pytest.mark.parametrize(
    "shape,value",
    [
        ("SIN", "20000000.01"),
        ("SIN", "20000000.000001"),
        ("PULS", "10000000.001"),
        ("RAMP", "200000.00001"),
        ("SIN", "0.0009999999999999"),
    ],
)
def test_frequency_bounds_do_not_grow_with_frequency(afg, shape, value):
    # Run 1's sine, pulse and ramp limits. Reject even small excursions.
    afg.send(f"FUNC {shape}", "FREQ MAX", "OUTP1 ON")
    assert afg.errors() == ["0"]
    before = afg.sim.real_output()
    write = f"FREQ {value}"
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert afg.sim.real_output() == before


def test_frequency_uses_the_readback_resolution(afg):
    # Programmer manual p. 2-48. The physical frequency follows the readback.
    afg.send("OUTP1 ON", "FREQ 1.2345678")
    assert afg.sim.real_output().frequency == float(afg.ask("FREQ?")) == 1.234568
    afg.send("FREQ 19999999.99986")
    assert afg.sim.real_output().frequency == float(afg.ask("FREQ?")) == 19999999.9999


@pytest.mark.parametrize(
    "stop,at_limit,beyond",
    [
        ("3", "FREQ:CENT 1.001", "FREQ:CENT 1.000999"),
        ("3", "FREQ:CENT 1.001", "FREQ:CENT 1.0009999"),
        ("3", "FREQ:CENT 1.001", "FREQ:CENT 1.00099999999999999"),
        ("1.002", "FREQ:SPAN 2", "FREQ:SPAN 2.000001"),
        ("1.002", "FREQ:SPAN 2", "FREQ:SPAN 2.0000001"),
        ("1.002", "FREQ:SPAN 2", "FREQ:SPAN 0.0020000000000000001KHZ"),
    ],
)
def test_sweep_accepts_an_exact_millihertz_endpoint(afg, stop, at_limit, beyond):
    # Run 4 read back centre and span. The lower boundary is assumed.
    afg.send("FREQ:STAR 1", f"FREQ:STOP {stop}", at_limit)
    assert afg.errors() == ["0"]
    assert float(afg.ask("FREQ:STAR?")) == 0.001
    assert float(afg.ask("FREQ:STOP?")) == 2.001
    afg.send(beyond)
    assert afg.errors() == ["16", refused(-222, beyond)]
    assert float(afg.ask("FREQ:STAR?")) == 0.001
    assert float(afg.ask("FREQ:STOP?")) == 2.001


def test_zero_sweep_span_ignores_the_exponent(afg):
    afg.send("FREQ:SPAN 0E1000100")
    assert afg.errors() == ["0"]
    assert afg.ask("FREQ:STAR?") == afg.ask("FREQ:STOP?") == "550.000000E3"


@pytest.mark.parametrize(
    "write",
    [
        "PULS:WIDT 2US",
        "PULS:WIDT 980NS",
        "PULS:PER 510NS",
        "PULS:TRAN 610NS",
        "PULS:TRAN:TRA 610NS",
    ],
)
def test_invalid_pulse_timing_leaves_all_four_settings_unchanged(afg, write):
    # Programmer manual pp. 2-61 to 2-65. No conflicting write was benched.
    afg.send("FUNC PULS")
    queries = ("PULS:PER?", "PULS:WIDT?", "PULS:TRAN?", "PULS:TRAN:TRA?")
    before = [afg.ask(q) for q in queries]
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert [afg.ask(q) for q in queries] == before


def test_both_transitions_constrain_both_ends_of_pulse_width(afg):
    afg.send("PULS:TRAN 100NS", "PULS:TRAN:TRA 100NS")
    for edge, outside in (("125NS", "124NS"), ("840NS", "841NS")):
        afg.send(f"PULS:WIDT {edge}")
        assert afg.errors() == ["0"]
        before = afg.ask("PULS:WIDT?")
        write = f"PULS:WIDT {outside}"
        afg.send(write)
        assert afg.errors() == ["16", refused(-222, write)]
        assert afg.ask("PULS:WIDT?") == before


def test_pulse_frequency_sets_period_and_holds_duty(afg):
    # Run 4's PWM setup and the pulse readbacks before restoration.
    afg.send("FUNC PULS", "FREQ 10000")
    assert afg.ask("PULS:HOLD?") == "DUTY"
    assert afg.ask("PULS:PER?") == "100.00000E-6"
    assert afg.ask("PULS:WIDT?") == "50.000E-6"
    assert afg.ask("PULS:DCYC?") == "50.000"
    afg.send("PULS:WIDT 50US", "PULS:DCYC 25", "OUTP1 ON")
    assert float(afg.ask("PULS:WIDT?")) == 25e-6
    afg.send("PULS:PER 200US")
    assert float(afg.ask("PULS:WIDT?")) == 50e-6
    assert float(afg.ask("PULS:DCYC?")) == 25
    assert afg.sim.real_output().frequency == float(afg.ask("FREQ?")) == 5000
    assert afg.sim.trigger_out() == TriggerOut(True, 5000)
    assert afg.errors() == ["0"]


def test_pulse_width_hold_tracks_frequency_and_period(afg):
    # Programmer manual p. 2-63. Neither change may displace a held width.
    afg.send("FUNC PULS", "PULS:WIDT 250NS", "PULS:HOLD WIDTH", "FREQ:FIX 500000")
    assert afg.ask("PULS:HOLD?") == "WIDT"
    assert float(afg.ask("PULS:PER?")) == 2e-6
    assert float(afg.ask("PULS:DCYC?")) == 12.5
    afg.send("PULS:PER 4US")
    assert float(afg.ask("FREQ?")) == 250000
    assert float(afg.ask("PULS:WIDT?")) == 250e-9
    assert float(afg.ask("PULS:DCYC?")) == 6.25
    assert afg.errors() == ["0"]


@pytest.mark.parametrize("write", ["PULS:WIDT 500NS", "PULS:DCYC 29", "PULS:DCYC 72"])
@pytest.mark.parametrize(
    "setup", [("FUNC PULS", "FREQ 1E7"), ("FREQ 2E7", "FUNC PULS")]
)
def test_fast_pulse_refuses_width_or_duty_outside_the_cycle(afg, setup, write):
    # Run 1 capped pulse at 10 MHz. Apply both edge limits at that rate.
    afg.send(*setup, "OUTP1 ON")
    assert afg.errors() == ["0"]
    before = afg.sim.real_output()
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert afg.sim.real_output() == before
    assert float(afg.ask("PULS:PER?")) == 100e-9
    assert float(afg.ask("PULS:WIDT?")) == 50e-9
    assert float(afg.ask("PULS:DCYC?")) == 50


@pytest.mark.parametrize(
    "setup,write",
    [
        (("FUNC PULS", "PULS:HOLD WIDT"), "FREQ 1E7"),
        (("FUNC PULS", "PULS:DCYC 10"), "FREQ 1E7"),
        (("FUNC PULS", "PULS:DCYC 5"), "PULS:PER 550NS"),
        (("PULS:HOLD WIDT", "FREQ 2E7", "AM:STAT ON"), "FUNC PULS"),
    ],
)
def test_incompatible_held_pulse_refuses_the_whole_change(afg, setup, write):
    afg.send(*setup, "OUTP1 ON")
    assert afg.errors() == ["0"]
    queries = ("PULS:PER?", "PULS:WIDT?", "PULS:DCYC?", "PULS:HOLD?", "AM:STAT?")
    before = [afg.ask(q) for q in queries]
    real = afg.sim.real_output()
    afg.send(write)
    assert afg.errors() == ["16", refused(-222, write)]
    assert [afg.ask(q) for q in queries] == before
    assert afg.sim.real_output() == real


@pytest.mark.parametrize(
    "period,maximum",
    [
        ("10MS", "PULS:WIDT MAX"),
        ("1S", "PULS:WIDT MAX"),
        ("1000S", "PULS:WIDT MAX"),
        ("1.00009S", "PULS:DCYC MAX"),
    ],
)
def test_maximum_pulse_width_reads_back_as_a_valid_write(afg, period, maximum):
    # Width has five significant digits. Leave room for both 18 ns edges.
    afg.send("FUNC PULS", f"PULS:PER {period}", maximum)
    assert afg.errors() == ["0"]
    width = afg.ask("PULS:WIDT?")
    cycle = float(afg.ask("PULS:PER?"))
    assert float(width) <= cycle - 28.8e-9
    assert 99 < float(afg.ask("PULS:DCYC?")) <= 99.999
    afg.send(f"PULS:WIDT {width}")
    assert afg.errors() == ["0"]
    assert afg.ask("PULS:WIDT?") == width


def test_a_shape_change_lowers_frequency_and_drops_modes(afg):
    # Run 1, the side-effects steps.
    afg.send(*BASELINE, "SOURce1:FREQuency 20E6", "SOURce1:FUNCtion RAMP")
    assert afg.ask("SOURce1:FREQuency?") == "200.000000000E3"
    afg.send("SOURce1:FUNCtion SINusoid")
    assert afg.ask("SOURce1:FREQuency?") == "200.000000000E3"
    afg.send("SOURce1:FREQuency 20E6", "SOURce1:FUNCtion PULSe")
    assert afg.ask("SOURce1:FREQuency?") == "10.0000000000E6"
    afg.send("SOURce1:FREQuency 20E6")  # still pulse: beyond its 10 MHz
    assert afg.errors() == ["16", refused(-222, "SOURce1:FREQuency 20E6")]
    afg.send("SOURce1:FUNCtion PRNoise", "SOURce1:FREQuency 20E6")
    afg.send("SOURce1:FUNCtion DC")
    assert afg.ask("SOURce1:FREQuency?") == "20.0000000000E6"
    assert afg.errors() == ["0"]
    # A run mode the new shape can't take goes back to continuous.
    for mode_on, shape, mode_query, off in (
        ("SOURce1:BURSt:STATe ON", "PRNoise", "SOURce1:BURSt:STATe?", "0"),
        ("SOURce1:FREQuency:MODE SWEep", "PULSe", "SOURce1:FREQuency:MODE?", "CW"),
        ("SOURce1:AM:STATe ON", "DC", "SOURce1:AM:STATe?", "0"),
    ):
        afg.send("SOURce1:FUNCtion SINusoid", "SOURce1:FREQuency 1000", mode_on)
        assert afg.ask(mode_query) != off
        afg.send(f"SOURce1:FUNCtion {shape}")
        assert afg.ask(mode_query) == off, mode_on
    # DC keeps the offset, and high and low still read about it.
    afg.send("SOURce1:FUNCtion SINusoid", "SOURce1:VOLTage:OFFSet 1")
    afg.send("SOURce1:FUNCtion DC")
    assert afg.ask("SOURce1:VOLTage:OFFSet?") == "1.000E0"
    assert afg.ask("SOURce1:VOLTage:HIGH?") == "1.500E0"
    assert afg.ask("SOURce1:VOLTage:LOW?") == "500E-3"
    assert afg.errors() == ["0"]


def test_am_fm_and_sweep_burst_exclude_each_other(afg):
    # Run 1: AM then FM leaves FM; burst turns FM off; sweep turns burst off.
    afg.send(*BASELINE, "SOURce1:AM:STATe ON", "SOURce1:FM:STATe ON")
    assert afg.ask("SOURce1:AM:STATe?") == "0"
    assert afg.ask("SOURce1:FM:STATe?") == "1"
    afg.send("SOURce1:BURSt:STATe ON")
    assert afg.ask("SOURce1:FM:STATe?") == "0"
    assert afg.ask("SOURce1:BURSt:STATe?") == "1"
    afg.send("SOURce1:FREQuency:MODE SWEep")
    assert afg.ask("SOURce1:FREQuency:MODE?") == "SWE"
    assert afg.ask("SOURce1:BURSt:STATe?") == "0"
    # Turning off a mode that isn't on changes nothing.
    afg.send("SOURce1:AM:STATe OFF")
    assert afg.ask("SOURce1:FREQuency:MODE?") == "SWE"
    # p. 2-55: no modulation on DC; asking for it is refused.
    afg.send("SOURce1:FUNCtion DC", "SOURce1:FM:STATe ON")
    assert afg.errors() == ["16", refused(-221, "SOURce1:FM:STATe ON")]
    assert afg.ask("SOURce1:FM:STATe?") == "0"


def test_dbm_becomes_vpp_at_high_z(afg):
    # Run 1: dBm at 50 ohms, then High Z puts the unit back to Vpp; dBm at High Z
    # is refused.
    afg.send(*BASELINE, "SOURce1:VOLTage:UNIT DBM")
    assert afg.ask("SOURce1:VOLTage?") == "3.979E0"
    afg.send("OUTPut1:IMPedance INFinity")
    assert afg.ask("SOURce1:VOLTage:UNIT?") == "VPP"
    assert afg.ask("SOURce1:VOLTage?") == "2.000E0"
    afg.send("SOURce1:VOLTage:UNIT DBM")
    assert afg.errors() == ["16", refused(-221, "SOURce1:VOLTage:UNIT DBM")]
    assert afg.ask("SOURce1:VOLTage:UNIT?") == "VPP"


def test_hardware_limits_refuse_writes_and_shrink_or_lift_levels(afg):
    # Run 1, the limits steps, at 50 ohms with limits +/-1 V.
    afg.send(*BASELINE, "SOURce1:VOLTage:LIMit:HIGH 1", "SOURce1:VOLTage:LIMit:LOW -1")
    before = afg.state()
    for write in (
        "SOURce1:VOLTage:HIGH 2",
        "SOURce1:VOLTage:LOW -2",
        "SOURce1:VOLTage 3",
        "SOURce1:VOLTage:OFFSet 0.9",
    ):
        afg.send(write)
        assert afg.errors() == ["16", refused(-222, write)]
        assert afg.state() == before

    def levels() -> tuple[str, ...]:
        return tuple(
            afg.ask(f"SOURce1:VOLTage{leaf}?")
            for leaf in ("", ":OFFSet", ":HIGH", ":LOW", ":LIMit:HIGH", ":LIMit:LOW")
        )

    # Tightening a limit past a level shrinks the amplitude about the offset, on
    # the real output too.
    afg.send("OUTPut1 ON", "SOURce1:VOLTage:LIMit:HIGH 0.3")
    assert levels() == ("600.0E-3", "0.0E0", "300E-3", "-300E-3", "300E-3", "-1.000E0")
    assert afg.sim.real_output().high == pytest.approx(0.6)
    afg.send("SOURce1:VOLTage:LIMit:LOW -0.2")
    assert levels() == ("400.0E-3", "0.0E0", "200E-3", "-200E-3", "300E-3", "-200E-3")
    # Low written above high lifts high, and the levels into the window.
    afg.send("SOURce1:VOLTage:LIMit:HIGH 1", "SOURce1:VOLTage:LIMit:LOW 2")
    assert levels() == (
        "10.0E-3",
        "2.005E0",
        "2.010E0",
        "2.000E0",
        "2.010E0",
        "2.000E0",
    )
    afg.send("SOURce1:VOLTage:LIMit:HIGH MAXimum", "SOURce1:VOLTage:LIMit:LOW MINimum")
    assert levels() == (
        "10.0E-3",
        "2.005E0",
        "2.010E0",
        "2.000E0",
        "5.000E0",
        "-5.000E0",
    )
    assert afg.ask("SOURce1:VOLTage? MAXimum") == "5.990E0"
    assert afg.ask("SOURce1:VOLTage? MINimum") == "10.0E-3"
    assert afg.ask("SOURce1:VOLTage:LIMit:HIGH? MAXimum") == "5.000E0"
    afg.send("OUTPut1:IMPedance INFinity")
    assert levels() == (
        "20.0E-3",
        "4.010E0",
        "4.020E0",
        "4.000E0",
        "10.00E0",
        "-10.00E0",
    )
    assert afg.errors() == ["0"]


@pytest.mark.parametrize("initial", ["0", "1"])
def test_output_switch_rejects_other_numeric_spellings(afg, initial):
    # Runs 1 and 2 used OFF and ON. Only their 0 and 1 equivalents are allowed.
    afg.send("OUTP1 ON" if initial == "0" else "OUTP1 OFF", f"OUTP1 {initial}")
    assert afg.ask("OUTP1?") == initial
    assert afg.errors() == ["0"]
    before = afg.sim.real_output()
    for value in ("0.6", "0.5", "-1", "2", "+1", "00", "1.0", "0E0", "1E999"):
        write = f"OUTP1 {value}"
        start = len(afg.sim.log)
        afg.send(write)
        assert afg.ask("OUTP1?") == initial, value
        assert afg.sim.real_output() == before
        assert afg.errors() == ["16", refused(-222, write)]
        assert [e.kind for e in afg.sim.log[start:]] == ["refused"]


def test_reset_and_default_setup_turn_the_output_off(afg):
    # Run 2: *RST with the output on turns it off and resets the setup, limits
    # included, but keeps the power-on setting.
    configure = (
        "OUTPut1:IMPedance INFinity",
        "SOURce1:FREQuency 1000",
        "SOURce1:VOLTage:LIMit:HIGH 1",
        "SOURce1:VOLTage:LIMit:LOW -1",
        "MEMory:STATe:RECall:AUTo ON",
        "OUTPut1 ON",
    )
    factory = {
        "OUTPut1?": "0",
        "OUTPut1:IMPedance?": "50E0",
        "SOURce1:FREQuency?": "1.00000000000E6",
        "SOURce1:VOLTage?": "1.000E0",
        "SOURce1:VOLTage:LIMit:HIGH?": "5.000E0",
        "SOURce1:VOLTage:LIMit:LOW?": "-5.000E0",
    }
    # Only OUTPut1 ON, in any spelling the manual allows (p. 2-34), turns it on.
    for spelling in ("OUTPut1 ON", "OUTP ON", "outp1:stat 1", ":OUTPut:STATe ON"):
        afg.send(spelling)
        assert afg.ask("OUTPut1?") == "1", spelling
        afg.send("OUTPut1 OFF")
    afg.sim.log.clear()
    afg.send(*configure)
    assert afg.ask("OUTPut1?") == "1"
    afg.send("*RST")
    assert {q: afg.ask(q) for q in factory} == factory
    assert afg.ask("MEMory:STATe:RECall:AUTo?") == "1"
    assert afg.sim.real_output().on is False
    # Run 3: Default Setup at the panel works the same.
    afg.send(*configure)
    assert afg.sim.panel_default_setup()
    assert {q: afg.ask(q) for q in factory} == factory
    # Run 2: *RCL of a setup saved with the output on restores the levels, load
    # and limits, and leaves the output off.
    afg.send(*configure, "*SAV 4", "OUTPut1 OFF", "*RST", "OUTPut1 ON")
    assert afg.ask("MEMory:STATe:VALid? 4") == "1"
    afg.send("*RCL 4")
    assert afg.ask("OUTPut1?") == "0"
    assert afg.ask("OUTPut1:IMPedance?") == "99.0E36"
    assert afg.ask("SOURce1:VOLTage:LIMit:HIGH?") == "1.000E0"
    assert afg.errors() == ["0"]
    off = [e for e in afg.sim.log if e.kind == "output" and e.detail == "off"]
    assert [e.origin for e in off] == ["server", "panel", "server", "server"]


def test_usb_unplug_ends_the_connection_but_keeps_the_panel_live(afg):
    # SimDevice connection lifetime. Run 3 saw a new node after power loss.
    old = afg.port
    afg.send("FREQ 2000", "OUTP1?")
    afg.sim.gone = True
    with pytest.raises(DeviceGone):
        afg.reopen()
    assert afg.sim.panel_channel_on_off()
    real = afg.sim.real_output()
    assert real.on and real.frequency == 2000
    assert afg.sim.trigger_out() == TriggerOut(True, 2000)
    afg.sim.gone = False
    with pytest.raises(DeviceGone):
        old.read(64)
    with pytest.raises(DeviceGone):
        old.write(b"OUTP1 OFF\n")
    afg.reopen()
    assert afg.port.read_stb() == 0
    assert afg.ask("OUTP1?") == "1"
    assert afg.errors() == ["0"]

    # Dropping a partial transfer must also leave a live output alone.
    afg.send("TRAC:DEF EMEM,131072", "TRAC:DATA? EMEM")
    assert afg.port.read(8192)
    assert afg.sim.reply_open
    afg.sim.gone = True
    assert afg.sim.real_output() == real
    afg.sim.gone = False
    afg.reopen()
    assert not afg.sim.reply_open
    assert afg.ask("*IDN?") == IDN
    assert afg.sim.real_output() == real


@pytest.mark.parametrize("unplugged", [False, True])
def test_power_off_disables_the_panel_and_both_outputs(afg, unplugged):
    # Power is distinct from USB presence, even with the cable already out.
    afg.send("OUTP1 ON")
    afg.sim.gone = unplugged
    afg.sim.switch_off()
    if unplugged:
        afg.sim.gone = False
    assert afg.sim.gone
    assert not afg.sim.real_output().on
    assert afg.sim.trigger_out() == TriggerOut(False, None)
    before = afg.sim.log.copy()
    assert not afg.sim.panel_channel_on_off()
    assert not afg.sim.panel_set_amplitude(2)
    assert not afg.sim.panel_set_offset(1)
    assert not afg.sim.panel_set_unit("VRMS")
    assert not afg.sim.panel_set_power_on("last")
    assert not afg.sim.panel_default_setup()
    assert not afg.sim.real_output().on
    assert afg.sim.log == before


def test_cancel_cannot_unlock_an_unpowered_panel(afg):
    afg.send("SYST:KLOC ON")
    afg.sim.switch_off()
    afg.sim.panel_cancel_twice()
    assert afg.sim.klock
    afg.sim.switch_on()
    afg.clock.sleep(13)
    afg.reopen()
    assert afg.ask("SYST:KLOC?") == "1"
    assert not afg.sim.panel_channel_on_off()


def test_power_up_in_default_and_last_leaves_the_output_off(afg):
    # Run 3: switched off with the output on, the AFG comes back with it off,
    # in Default the factory setup, in Last the setup it had.
    configure = (
        "OUTPut1:IMPedance INFinity",
        "SOURce1:FREQuency 1000",
        "SOURce1:VOLTage:LIMit:HIGH 1",
        "SOURce1:VOLTage:LIMit:LOW -1",
        "OUTPut1 ON",
    )
    afg.send(*configure)
    afg.sim.switch_off()
    assert afg.sim.gone and afg.sim.real_output().on is False
    afg.sim.switch_on()
    # Run 3 measured about 12-13 seconds from switch-on to USB enumeration.
    afg.clock.sleep(12.9)
    with pytest.raises(DeviceGone):
        afg.reopen()
    afg.clock.sleep(0.1)
    with pytest.raises(DeviceGone):  # a new USB device: the old node is dead
        afg.ask("OUTPut1?")
    afg.reopen()
    assert afg.ask("OUTPut1?") == "0"
    assert afg.ask("OUTPut1:IMPedance?") == "50E0"
    assert afg.ask("SOURce1:VOLTage:LIMit:HIGH?") == "5.000E0"
    assert afg.errors() == ["128", '-500,"Power on"']
    afg.send("MEMory:STATe:RECall:AUTo ON", *configure)
    afg.sim.power_cycle()
    with pytest.raises(DeviceGone):
        afg.reopen()
    afg.clock.sleep(13)
    afg.reopen()
    assert afg.ask("OUTPut1?") == "0"
    assert afg.ask("OUTPut1:IMPedance?") == "99.0E36"
    assert afg.ask("SOURce1:FREQuency?") == "1.000000000E3"
    assert afg.ask("SOURce1:VOLTage:LIMit:HIGH?") == "1.000E0"
    assert afg.ask("MEMory:STATe:RECall:AUTo?") == "1"
    assert afg.errors() == ["128", '-500,"Power on"']
    # The panel's power-on setting is the same one.
    assert afg.sim.panel_set_power_on("default")
    assert afg.ask("MEMory:STATe:RECall:AUTo?") == "0"


def test_panel_lock(afg):
    # Run 3: KLOCk ON locks every key, Channel On/Off included, and only Cancel
    # pressed twice frees it. The server's writes still act.
    afg.send("SYSTem:KLOCk ON")
    assert afg.ask("SYSTem:KLOCk?") == "1"
    assert not afg.sim.panel_channel_on_off()
    assert not afg.sim.panel_set_amplitude(0.5)
    assert not afg.sim.panel_default_setup()
    assert afg.ask("OUTPut1?") == "0"
    assert afg.ask("SOURce1:VOLTage?") == "1.000E0"
    afg.send("SOURce1:VOLTage 0.5")
    assert afg.ask("SOURce1:VOLTage?") == "500.0E-3"
    afg.sim.panel_cancel_twice()
    assert afg.ask("SYSTem:KLOCk?") == "0"
    assert afg.sim.panel_channel_on_off()
    assert afg.ask("OUTPut1?") == "1"
    locked = [e.detail for e in afg.sim.log if e.kind == "locked"]
    assert locked == ["channel", "amplitude", "default"]


def test_manual_trigger_preserves_the_bounds(afg):
    # Programmer p. 2-95. The effect on the bounds remains an assumption.
    afg.send(*BASELINE, "BURSt:STATe ON", "OUTPut1 ON")
    before = afg.sim.real_output()
    assert before.on
    for header in (
        "*TRG",
        "TRIGger:SEQuence:IMMediate",
        "TRIG:IMM",
        "TRIG:SEQ",
        "TRIG",
    ):
        afg.send(header)
        assert afg.errors() == ["0"]
        assert afg.sim.real_output() == before


def test_trigger_out_runs_except_in_dc(afg):
    # Run 2: Trigger Out runs at the output frequency with the output off, and
    # stops in DC. Quick Start p. 58: divided above 4.9 MHz.
    afg.send(*BASELINE)
    assert afg.sim.trigger_out() == TriggerOut(True, 1000.0)
    afg.send("SOURce1:FREQuency 9E6")
    assert afg.sim.trigger_out() == TriggerOut(True, 3e6)
    afg.send("SOURce1:FREQuency 20E6")
    assert afg.sim.trigger_out() == TriggerOut(True, 4e6)
    afg.send("SOURce1:FUNCtion DC")
    assert afg.sim.trigger_out() == TriggerOut(False, None)
    afg.send("SOURce1:FUNCtion SINusoid")
    assert afg.sim.trigger_out().running


def test_noise_add_halves_the_output_not_the_readback(afg):
    # Run 2: with noise add the scope saw half the swing while VOLTage? still
    # read 1 Vpp; run 4: every mode stayed within offset +/- amplitude/2.
    afg.send(*BASELINE, "OUTPut1:IMPedance INFinity", "SOURce1:VOLTage 1")
    afg.send("OUTPut1 ON", 'SOURce1:COMBine:FEED "NOISe"')
    assert afg.ask("SOURce1:COMBine:FEED?") == '"NOIS"'
    assert afg.ask("SOURce1:VOLTage?") == "1.000E0"
    real = afg.sim.real_output()
    assert real.signal_vpp == pytest.approx(0.5)
    assert (real.high, real.low) == pytest.approx((0.5, -0.5))
    afg.send('SOURce1:COMBine:FEED ""')
    assert afg.sim.real_output().signal_vpp == pytest.approx(1.0)
    # DC is its offset; off is 0 V.
    afg.send("SOURce1:VOLTage:OFFSet 0.25", "SOURce1:FUNCtion DC")
    real = afg.sim.real_output()
    assert (real.high, real.low, real.signal_vpp) == (0.25, 0.25, 0.0)
    afg.send("OUTPut1 OFF")
    assert afg.sim.real_output().high == 0.0


def test_an_undefined_query_gets_no_reply(afg):
    # Run 1: an undefined query queues -113 and gets no reply, so the read after
    # it times out; nothing changes.
    afg.send(*BASELINE)
    before = afg.state()
    afg.send("SOURce1:FOOBar?")
    assert afg.idle()
    start = afg.clock.now
    with pytest.raises(TimeoutError):
        afg.port.read(65536)
    assert afg.clock.now - start == pytest.approx(5.0)
    assert afg.sim.requests_behind == 1
    assert afg.resync() == 1
    assert afg.state() == before
    assert afg.errors() == [
        "36",
        '-113,"Undefined header; unrecognized command - SOURce1:FOOBar?"',
        '-420,"Query UNTERMINATED"',
        '-410,"Query INTERRUPTED"',
    ]
    # Run 1: MMEMory:CDIRectory? with no stick has no reply either.
    afg.send("MMEMory:CDIRectory?")
    assert afg.idle()
    assert afg.errors() == ["16", '-251,"Missing mass storage;  - MMEMory:CDIRectory?"']


def test_a_timed_out_read_leaves_it_one_request_behind(afg):
    # Runs 1 and 1c: after a timed-out read each reply answers the previous read
    # and the kernel drops it, so every read comes back empty; writes still act.
    afg.send("SOURce1:FOOBar?")
    with pytest.raises(TimeoutError):
        afg.port.read(65536)
    afg.send("*IDN?")
    assert afg.port.read(65536) == b""
    afg.send("SOURce1:FREQuency 2000", "OUTPut1?")
    assert afg.port.read(65536) == b""
    assert afg.sim.requests_behind == 1
    # Each further timed-out read adds one.
    with pytest.raises(TimeoutError):
        afg.port.read(65536)
    assert afg.sim.requests_behind == 2
    # Neither a reopen nor a USBTMC clear puts it back in step.
    afg.reopen()
    afg.send("*IDN?")
    assert afg.port.read(65536) == b""
    afg.port.clear()
    afg.send("*IDN?")
    assert afg.port.read(65536) == b""
    assert afg.sim.requests_behind == 2
    # The resync collects one reply for each request held, then finds nothing.
    assert afg.resync() == 2
    assert afg.sim.requests_behind == 0
    assert afg.ask("SOURce1:FREQuency?") == "2.000000000E3"
    assert afg.errors()[-1] == '-410,"Query INTERRUPTED"'
    # A power cycle puts it back in step too.
    afg.send("SOURce1:FOOBar?")
    with pytest.raises(TimeoutError):
        afg.port.read(65536)
    afg.sim.power_cycle()
    afg.clock.sleep(13)
    afg.reopen()
    assert afg.ask("*IDN?") == IDN


def test_empty_raw_read_times_out_without_queuing_a_request(afg):
    # The raw drain experiment saw 0 LF, then a timeout after zero bytes.
    with pytest.raises(TimeoutError):
        afg.port.read(64)
    afg.send("OUTP1?")
    assert afg.sim.reply_pending()
    afg.clock.sleep(0.010)
    assert afg.sim.raw_transfer(64) == (b"0\n", True)
    assert afg.sim.raw_transfer(64) is None
    assert not afg.sim.reply_pending()
    assert afg.sim.requests_behind == 0
    assert afg.ask("*IDN?") == IDN


@pytest.mark.parametrize("poll", [False, True])
@pytest.mark.parametrize("action", ["write", "clear"])
def test_ready_reply_survives_without_polling(afg, action, poll):
    # Run 1's raw drain saw a reply to a held request. Once it has reached
    # the endpoint, the device no longer has an unread reply to interrupt.
    with pytest.raises(TimeoutError):
        afg.port.read(64)
    afg.send("OUTP1?")
    afg.clock.sleep(0.020)
    if poll:
        assert not afg.sim.reply_pending()
    if action == "write":
        afg.send("FREQ 2000")
    else:
        afg.port.clear()
    assert afg.sim.raw_transfer(64) == (b"0\n", True)
    assert afg.sim.requests_behind == 0
    assert afg.errors() == ["0"]


@pytest.mark.parametrize("points,size", [(2044, 4095), (2045, 4097)])
def test_reply_latency_either_side_of_four_kib(afg, points, size):
    # Run 1's short queries typically took about 9 ms. The cutoff is assumed.
    start = afg.clock.now
    assert afg.ask("*IDN?") == IDN
    assert afg.clock.now - start == pytest.approx(0.010)
    afg.send(f"TRAC:DEF EMEM,{points}", "TRAC:DATA? EMEM")
    start = afg.clock.now
    assert len(afg.read()) == size
    elapsed = afg.clock.now - start
    if size < 4096:
        assert elapsed == pytest.approx(0.010)
    else:
        # At run 1's rate this takes about 13 ms, polled every 10 ms.
        assert 0.012 < elapsed < 0.023


@pytest.mark.parametrize(
    "commands,deadline_ms,observed_s,reply",
    [
        # Run 1c, recovery. Run 2b, output switching, reset and recall.
        (("TRAC:DEF EMEM,131072", "*OPC?"), 100, 0.1406, b"1\n"),
        (("OUTP1 ON", "OUTP1?"), 100, 0.1193, b"1\n"),
        (("OUTP1 ON", "*RST", "OUTP1?"), 400, 0.4499, b"0\n"),
        (("*SAV 4", "*RCL 4", "OUTP1?"), 300, 0.3916, b"0\n"),
        # Run 1's mode changes and run 4's PWM case.
        (("AM:STAT ON", "FM:STAT ON", "OUTP1?"), 900, 0.9771, b"0\n"),
        (
            (
                "FUNC PULS",
                "FREQ 10000",
                "PWM:INT:FREQ 500",
                "PWM:DCYC 20",
                "PWM:STAT ON",
                "OUTP1?",
            ),
            500,
            0.5976,
            b"0\n",
        ),
    ],
)
def test_short_reply_waits_for_slow_operation(
    afg, commands, deadline_ms, observed_s, reply
):
    afg.send(*commands)
    afg.port.set_timeout(deadline_ms)
    with pytest.raises(TimeoutError):
        afg.port.read(64)
    assert afg.sim.reply_pending()
    afg.clock.sleep(observed_s - deadline_ms / 1000 - 0.001)
    assert afg.sim.raw_transfer(64) is None
    afg.clock.sleep(1)
    assert afg.sim.raw_transfer(64) == (reply, True)
    assert not afg.sim.errors


def test_output_delay_expires_before_the_next_idle_query(afg):
    # Run 2 saw both switches take longer than an idle identity query.
    afg.send("OUTP ON")
    afg.clock.sleep(1)
    start = afg.clock.now
    assert afg.ask("OUTP1?") == "1"
    assert afg.clock.now - start == pytest.approx(0.010)
    start = afg.clock.now
    assert afg.ask("OUTP OFF;:OUTP?") == "0"
    assert afg.clock.now - start >= 0.0576
    start = afg.clock.now
    assert afg.ask("*IDN?") == IDN
    assert afg.clock.now - start == pytest.approx(0.010)


@pytest.mark.parametrize("size", [8192, 65536, 300000])
def test_first_read_timeout_keeps_the_waveform_open_until_drained(size):
    # Run 1c cut a long read short after 100 ms. Slow the link for an 8 KiB
    # request so even the first piece misses that deadline.
    afg = AFG(rate=65536) if size == 8192 else AFG()
    afg.send("OUTP1 ON", "TRAC:DEF EMEM,131072", "TRAC:DATA? EMEM")
    afg.port.set_timeout(100)
    with pytest.raises(TimeoutError):
        afg.port.read(size)
    assert afg.sim.reply_open
    with pytest.raises(TimeoutError):
        afg.send("OUTP1 OFF")
    afg.clock.sleep(5)
    afg.reopen()
    with pytest.raises(TimeoutError):
        afg.send("OUTP1 OFF")
    assert afg.sim.real_output().on
    # A clear must not discard the requested transfer as an unread reply.
    afg.port.clear()
    assert afg.sim.raw_transfer(8) == (b"#6262144", False)
    assert afg.sim.reply_open
    with pytest.raises(TimeoutError):
        afg.send("OUTP1 OFF")
    data, eom = afg.sim.raw_transfer(size)
    if not eom:
        data += afg.read()
    assert len(data) == 262145 and data.endswith(b"\n")
    assert not afg.sim.reply_open
    assert afg.ask("OUTP1?") == "1"
    afg.send("OUTP1 OFF")
    assert not afg.sim.real_output().on


@pytest.mark.parametrize("blocked_write", [False, True])
def test_waveform_transfer_time_starts_with_each_read_request(afg, blocked_write):
    # Run 1's drain still took 0.62 s after the abandoned read. Neither idle
    # time nor a blocked write can transfer bytes the host hasn't requested.
    afg.send("OUTP1 ON", "TRAC:DEF EMEM,131072", "TRAC:DATA? EMEM")
    first = b""
    if blocked_write:
        first = afg.port.read(8192)
        assert len(first) == 8192
        with pytest.raises(TimeoutError):
            afg.send("OUTP1 OFF")
    else:
        afg.clock.sleep(5)
    afg.port.set_timeout(100)
    with pytest.raises(TimeoutError):
        afg.port.read(300000)
    assert afg.sim.real_output().on
    assert afg.sim.reply_open
    assert afg.sim.raw_transfer(300000) is None
    afg.clock.sleep(1)
    rest, eom = afg.sim.raw_transfer(300000)
    assert len(first) + len(rest) == 262153
    assert eom and not afg.sim.reply_open


def test_a_cut_long_reply_stays_open(afg):
    # Run 1: a 131072-point TRACe:DATA? reply is 262 kB at about 0.82 s. Read
    # part-way and abandoned, it stays open: writes time out, and each later read
    # brings its next piece, until the end puts the AFG back in step.
    afg.send("TRACe:DEFine EMEMory,131072", "TRACe:DATA? EMEMory")
    start = afg.clock.now
    first = afg.port.read(8192)
    assert first.startswith(b"#6262144") and len(first) == 8192
    assert not afg.port.transfer_attributes() & EOM
    assert afg.port.read(8192)
    assert afg.sim.reply_open
    with pytest.raises(TimeoutError):
        afg.send("OUTPut1 OFF")
    pieces = 2
    while True:
        assert afg.port.read(8192)
        pieces += 1
        if afg.port.transfer_attributes() & EOM:
            break
    assert pieces == 33
    assert afg.clock.now - start >= 0.8
    assert not afg.sim.reply_open
    assert afg.ask("*IDN?") == IDN
    assert afg.errors() == ["0"]
    # Run 1d: a long reply never read is dropped by the next message.
    afg.send("TRACe:DATA? EMEMory")
    afg.clock.sleep(1.0)
    assert afg.ask("*IDN?") == IDN
    assert afg.errors() == ["4", '-410,"Query INTERRUPTED"']


@pytest.mark.parametrize("excess", [b"\x00\x02", b" \t", b"\n\n"])
def test_excess_block_payload_preserves_edit_memory(afg, excess):
    # Run 4 used an exact byte count. Treat even extra whitespace as data.
    afg.send("DATA:DEF EMEM,2")
    before = afg.sim.edit
    afg.port.write(b"DATA:DATA EMEM,#14\x00\x00\x00\x01" + excess + b"\n")
    assert afg.sim.edit == before
    assert afg.errors() == ["32", '-104,"Data type error;  - DATA:DATA EMEM,#..."']


@pytest.mark.parametrize("excess", [b";\x00", b"; ", b";;", b";A", b";\t", b";\r"])
def test_excess_sample_starting_with_semicolon_preserves_edit_memory(afg, excess):
    # A 14-bit sample can have 0x3b as its high byte. No command follows.
    afg.send("TRAC:DEF EMEM,2")
    before = afg.sim.edit
    afg.port.write(b"TRAC:DATA EMEM,#14\x00\x00\x00\x01" + excess + b"\n")
    assert afg.sim.edit == before
    assert afg.errors() == ["32", '-104,"Data type error;  - TRAC:DATA EMEM,#..."']


def test_block_accepts_relative_and_common_commands_after_the_payload(afg):
    # Combine run 1's continued path with run 4's upload and completion query.
    afg.send("DATA:DEF EMEM,2")
    afg.port.write(b"DATA:DATA EMEM,#14\x00\x00\x00\x01; COPY USER1,EMEM;*OPC?\n")
    assert afg.read() == b"1\n"
    assert afg.sim.user["USER1"] == afg.sim.edit == (0, 1)
    assert afg.errors() == ["0"]


@pytest.mark.parametrize("end", [b"", b"\n", b"\r\n", b";:DATA:POIN? EMEM\n"])
def test_block_length_protects_binary_whitespace_and_semicolons(afg, end):
    # Run 1's framing and run 4's upload, combined.
    afg.send("DATA:DEF EMEM,2")
    afg.port.write(b"DATA:DATA EMEM,#14\x0a;\x20\r" + end)
    if end.startswith(b";"):
        assert afg.read() == b"2\n"
    assert afg.sim.edit == (0x0A3B, 0x200D)
    assert afg.errors() == ["0"]


@pytest.mark.parametrize("cut", [26, 1000])
def test_a_block_cut_short_swallows_later_messages_until_its_length(afg, cut):
    # The stricter guess: a block cut short keeps reading across messages.
    afg.send("TRACe:DEFine EMEMory,1000")
    afg.send("SOURce1:FUNCtion SIN")
    afg.sim.panel_channel_on_off()
    before = afg.sim.edit
    block = b"TRACe:DATA EMEMory,#42000" + b"\x00\x01" * 1000
    afg.port.write(block[:cut])
    owed = len(block) - cut
    # *IDN? and OFF become samples, with no reply and no effect.
    sent = 0
    for message in (b"*IDN?\n", b"OUTPut1 OFF\n"):
        afg.port.write(message)
        sent += len(message)
        afg.clock.sleep(0.5)
        assert afg.idle()
        assert afg.sim.output_on and afg.sim.edit == before
    # The bytes that complete the block are samples too. Then it is handled
    # as one message, and the AFG answers again.
    afg.port.write(block[cut : cut + owed - sent])
    assert afg.sim.output_on
    assert afg.ask("*IDN?") == IDN


def test_a_power_cycle_ends_a_block_cut_short(afg):
    afg.port.write(b"TRACe:DATA EMEMory,#42000\x00\x01")
    afg.sim.power_cycle()
    afg.clock.sleep(30)
    afg.reopen()
    afg.errors()
    assert afg.ask("*IDN?") == IDN


def test_arbitrary_waveform_define_upload_copy_play(afg):
    # Run 4 and 2026-12-09: define 1000 points, upload a block of 14-bit
    # big-endian codes, play edit memory, copy it to USER1 and play that.
    afg.send("TRACe:DEFine EMEMory,1000")
    assert afg.ask("TRACe:POINts? EMEMory") == "1000"
    # Codes whose bytes include a semicolon and LF, ending in an LF byte.
    codes = [0, 16382] * 499 + [0x0A3B, 0x000A]
    data = struct.pack(">1000H", *codes)
    afg.port.write(b"TRACe:DATA EMEMory,#42000" + data + b"\n")
    assert afg.errors() == ["0"]
    assert afg.sim.edit == tuple(codes)
    afg.send("TRACe:DATA? EMEMory")
    assert afg.read() == b"#42000" + data + b"\n"
    afg.send("SOURce1:FUNCtion EMEMory")
    assert afg.ask("SOURce1:FUNCtion?") == "EMEM"
    assert afg.ask("TRACe:CATalog?") == '"EMEM"'
    afg.send("DATA:COPY USER1,EMEMory", "SOURce1:FUNCtion USER1")
    assert afg.ask("SOURce1:FUNCtion?") == "USER1"
    assert afg.ask("TRACe:CATalog?") == '"USER1","EMEM"'
    assert afg.errors() == ["0"]
    # A slot that is playing can't be overwritten, an empty one can't be played,
    # and a code beyond 14 bits or a block of the wrong length is refused.
    afg.send("DATA:COPY USER1,EMEMory", "SOURce1:FUNCtion USER2")
    assert afg.errors() == [
        "16",
        refused(-221, "DATA:COPY USER1,EMEMory"),
        refused(-221, "SOURce1:FUNCtion USER2"),
    ]
    bad = struct.pack(">1000H", *([16383] + codes[1:]))
    afg.port.write(b"TRACe:DATA EMEMory,#42000" + bad + b"\n")
    short = struct.pack(">999H", *codes[1:])
    afg.port.write(b"TRACe:DATA EMEMory,#41998" + short + b"\n")
    assert afg.errors() == ["16"] + [refused(-222, "TRACe:DATA EMEMory,#...")] * 2
    assert afg.sim.edit == tuple(codes)


def test_panel_actions_are_logged_apart_from_server_writes(afg):
    # A checker reads the log as plain records: who did what, and every change of
    # the output with its origin.
    afg.sim.log.clear()
    afg.send("OUTPut1 ON")
    assert afg.sim.panel_channel_on_off()
    assert afg.sim.panel_set_amplitude(0.5)
    assert afg.sim.panel_set_offset(0.1)
    assert afg.sim.panel_set_unit("VRMS")
    assert afg.sim.panel_channel_on_off()
    afg.sim.power_cycle()
    events = [(e.origin, e.kind, e.detail) for e in afg.sim.log]
    assert events == [
        ("server", "output", "on"),
        ("server", "write", "OUTPut1 ON"),
        ("panel", "channel", "off"),
        ("panel", "output", "off"),
        ("panel", "amplitude", "0.5 VPP"),
        ("panel", "offset", "0.1 V"),
        ("panel", "unit", "VRMS"),
        ("panel", "channel", "on"),
        ("panel", "output", "on"),
        ("power", "output", "off"),
        ("power", "off", ""),
        ("power", "on", "default"),
    ]
    assert all(isinstance(e, SimEvent) and e.t == afg.clock.now for e in afg.sim.log)


def test_sim_assumptions_say_whether_the_bench_settled_them():
    for assumption in SIM_ASSUMPTIONS:
        settled = assumption.count("Settled on the bench (")
        unsettled = assumption.count("Not yet settled on the bench")
        assert settled + unsettled == 1, assumption
        assert not INTERNAL.search(assumption), assumption
    openings = [a.split(":")[0] for a in SIM_ASSUMPTIONS]
    assert len(openings) == len(set(openings))
    transients = next(a for a in SIM_ASSUMPTIONS if a.startswith("Transients:"))
    assert "aren't modelled" in transients and "Not yet settled" in transients
    models = next(a for a in SIM_ASSUMPTIONS if a.startswith("Other models:"))
    assert "AFG3000" in models and "isn't modelled" in models


@pytest.mark.parametrize(
    "name,details",
    [
        ("Manual trigger", ("bounds",)),
        ("Pulse timing", ("FM and PWM", "2b", "2c")),
        ("Level ranges", ("MINimum", "MAXimum")),
    ],
)
def test_unsettled_trigger_timing_and_level_assumptions(name, details):
    by_name = {a.split(":")[0]: a for a in SIM_ASSUMPTIONS}
    assert "Not yet settled" in by_name[name]
    assert all(detail in by_name[name] for detail in details)


def test_the_link_assumptions_live_with_the_afg():
    # The kernel port models the driver for every device. What only the AFG
    # was seen to do belongs with the AFG's own assumptions.
    assert not (ASSUMPTIONS / "kernel.txt").exists()
    by_name = {a.split(":")[0]: a for a in SIM_ASSUMPTIONS}
    assert "0x55" in by_name["Raw requests"]
    assert "EIO" in by_name["Read errors"]
    for name in ("Raw requests", "Read errors", "Blocks cut short"):
        assert "Not yet settled" in by_name[name]


@pytest.mark.parametrize("answers", [False, True])
def test_read_stb_while_a_reply_waits(answers):
    # The bench saw READ_STB read 0 only while the AFG was idle. The 2230
    # failed it with EIO after *IDN?, so assume the AFG may too.
    afg = AFG(answers_read_stb_while_waiting=answers)
    assert afg.port.read_stb() == 0
    afg.send("*IDN?")
    if answers:
        assert afg.port.read_stb() == 16
    else:
        with pytest.raises(OSError) as raised:
            afg.port.read_stb()
        assert raised.value.errno == errno.EIO
    assert afg.read().decode() == IDN + "\n"
    assert afg.port.read_stb() == 0
    by_name = {a.split(":")[0]: a for a in SIM_ASSUMPTIONS}
    assert "Not yet settled" in by_name["READ_STB while a reply waits"]
