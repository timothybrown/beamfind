"""Sim2230, the simulated Keithley 2230-30-1 (Task 14).

Each test cites where its behaviour comes from:
- "p. 2-30": the programmer manual, Series 2200 Programming Technical Reference
  (2220S-907-01 Rev B);
- "user manual p. 18": the Series 2200 User Manual (2220S-900-01 Rev C);
- "Instruments: ...": a line of docs/Instruments.md's 2230 section (the bench);
- "brief" or a ruling: the plan's Task 14 text, for what the bench hasn't settled.
  Those behaviours are also in SIM_ASSUMPTIONS.

The sim is reached as the server reaches the real supply: a UsbtmcTransport reading
blind (StbMode.NONE, Task 10) over a SimKernelPort that waits on the same fake clock
(rulings R13 and R15), or through a SimKernelPort directly where a test needs the
kernel's own errors.
"""

import errno
import json
import os
import re
import shutil
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import render
from beamfind.sim import keithley2230, tek_mso2000
from beamfind.sim.keithley2230 import (
    DEFAULT_AMPS,
    SAVE_DELAY_S,
    SIM_ASSUMPTIONS,
    Sim2230,
    Transition,
)
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.base import (
    AmbiguousIO,
    DeviceGone,
    ReplyContract,
    ReplyKind,
)
from beamfind.transports.usbtmc import EOM, MAV, StbMode, UsbtmcTransport
from tools.probe_2230 import plan_probe
from tools.safety_mutants import MUTANTS

LINE = ReplyContract(ReplyKind.LINE)
CHANNELS = ("CH1", "CH2", "CH3")
CATALOG = Path(__file__).resolve().parents[2] / "catalogs" / "keithley2230.json"
NO_ERROR = '0, "No error"'
INVALID = '170, "Invalid command"'
EXECUTION = '-200, "Execution error"'
OUT_OF_RANGE = '-222, "Data out of range"'
OVERFLOWED = '120, "Parameter overflowed"'
WRONG_TYPE = '140, "Wrong type of parameter(s)"'
BAD_SUFFIX = '114, "Numeric suffix is invalid value"'
# The catalog entries the 2230 driver sends (Tasks 15 and 16).
DRIVER_ENTRIES = {
    "common.idn",
    "common.cls",
    "common.sav",
    "system.error",
    "system.remote",
    "system.local",
    "system.posetup",
    "instrument.select",
    "instrument.combine",
    "output.state",
    "output.enable",
    "channel.output",
    "source.voltage",
    "source.current",
    "source.apply",
    "voltage.limit",
    "voltage.limit.state",
    "output.timer",
    "output.timer.delay",
    "measure.voltage",
    "measure.current",
}


class Bench:
    """A Sim2230 on a fake clock, with the server's kind of transport around it."""

    def __init__(self, **kwargs) -> None:
        self.clock = FakeClock()
        self.sim = Sim2230(clock=self.clock.monotonic, **kwargs)
        self.transport = self.reopen()

    def port(self) -> SimKernelPort:
        return SimKernelPort(self.sim, self.clock.monotonic, sleep=self.clock.sleep)

    def reopen(self) -> UsbtmcTransport:
        transport = UsbtmcTransport(
            self.port, StbMode.NONE, clock=self.clock.monotonic, sleep=self.clock.sleep
        )
        transport.open()
        return transport

    def send(self, *commands: str) -> None:
        for command in commands:
            self.transport.send(command, self.clock.monotonic() + 5)

    def ask(self, command: str) -> str:
        self.send(command)
        reply = self.transport.receive(LINE, self.clock.monotonic() + 5)
        return reply.decode("ascii")

    def remote(self, channel: str | None = None) -> None:
        self.send("SYSTEM:REMOTE")
        if channel is not None:
            self.send(f"INSTRUMENT:SELECT {channel}")

    def per_channel(self, query: str) -> list[str]:
        """``query`` on each channel in turn, selecting it first (in remote)."""
        replies = []
        for channel in CHANNELS:
            self.send(f"INSTRUMENT:SELECT {channel}")
            replies.append(self.ask(query))
        return replies

    def turn_on(self, *channels: str) -> None:
        """Enable ``channels`` and turn the master on, from the server."""
        self.remote()
        for channel in channels:
            self.send(f"INSTRUMENT:SELECT {channel}", "OUTPUT:ENABLE 1")
        self.send("OUTPUT ON")


@pytest.fixture
def bench() -> Bench:
    return Bench()


def ask_port(port: SimKernelPort, command: str) -> str:
    port.write(command.encode("ascii") + b"\n")
    data = port.read(1024)
    assert port.transfer_attributes() & EOM
    return data.decode("ascii").removesuffix("\n")


def wedges(port: SimKernelPort, sim: Sim2230, command: str) -> None:
    """``command`` gets no reply: the read times out and wedges the sim, whose writes
    then fail until a clear, which recovers it."""
    port.write(command.encode("ascii") + b"\n")
    with pytest.raises(TimeoutError):
        port.read(1024)
    assert sim.stalled
    with pytest.raises(BrokenPipeError):
        port.write(b"*IDN?\n")
    port.clear()
    assert not sim.stalled


def no_reply(sim: Sim2230) -> bool:
    return sim.next_transfer(1024) is None and not sim.reply_pending()


def write_held(bench: Bench, text: str) -> threading.Thread:
    """Write ``text`` from another thread; return the thread once the sim holds it."""
    port = bench.port()
    writer = threading.Thread(target=port.write, args=(text.encode("ascii") + b"\n",))
    writer.start()
    deadline = time.monotonic() + 5
    while text not in bench.sim.received and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.05)
    assert writer.is_alive()
    return writer


# --- Local and remote mode ---------------------------------------------------------


def test_local_ignores_settings(bench):
    # Instruments: "It ignores every setting until it's put in remote mode with
    # SYSTem:REMote ... In local mode each setting, INST:SEL included, fails with
    # -200,"Execution error" in the error queue and nothing else: the write itself
    # succeeds."
    sim = bench.sim
    assert sim.remote is False
    bench.send("VOLTAGE 7", "INSTRUMENT:SELECT CH2", "OUTPUT ON", "OUTPUT:ENABLE 1")
    assert sim.channels["CH1"].volts == 1.0
    assert sim.selected == "CH1"
    assert sim.master is False
    assert sim.channels["CH1"].enabled is False
    assert sim.errors == [EXECUTION] * 4
    assert sim.transitions == []
    # Instruments: per-channel readbacks in local mode read the panel's channel.
    sim.panel_select("CH2")
    sim.panel_set("CH2", volts=5)
    assert bench.ask("VOLTAGE?") == "5"
    # Instruments: "SYST:REM then OUTP OFF worked at once; SYST:LOC hands the front
    # panel back."
    bench.send("SYSTEM:REMOTE", "VOLTAGE 7")
    assert sim.channels["CH2"].volts == 7.0
    bench.send("SYSTEM:LOCAL", "VOLTAGE 8")
    assert sim.channels["CH2"].volts == 7.0
    assert sim.remote is False


def test_local_mode_answers_only_the_queries_seen_answered_there():
    # Bench 2026-12-11 16:17Z, named measurements and panel-selected scalars.
    bench = Bench(loads={"CH1": 10.0})
    sim = bench.sim
    sim.panel_set("CH1", volts=1, amps=0.5)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    answered = {
        "*IDN?": "Keithley instruments, 2230-30-1, 1234567, 1.15-1.03",
        "OUTPUT?": "1",
        "SYSTEM:ERROR?": NO_ERROR,
        "VOLTAGE?": "1",
        "CURR?": "0.5",
        "MEASURE:VOLTAGE? ALL": "1, 0, 0",
        "MEASURE:VOLTAGE? CH1": "1",
        "MEASURE:CURRENT? ALL": "0.1, 0, 0",
        "MEAS:CURR? CH1": "0.1",
        # The panel's selected channel, CH1, as VOLTAGE? and CURRENT? read it.
        "CHAN:OUTP?": "1",
        "OUTP:ENAB?": "1",
        "FETC:POW? CH1": "0.1",
        "FETCH:POWER? ALL": "0.1, 0, 0",
    }
    for query, reply in answered.items():
        assert bench.ask(query) == reply, query
    port = bench.port()
    unsupported = [
        "STAT:OPER:INST:ISUM1:COND?",
        "*ESR?",
        "MEASURE:VOLTAGE?",  # without a channel: not seen in local mode
        "MEASURE:VOLTAGE? CH4",
        "FETCH:POWER?",
        "*OPT?",
        "OUTP:PON?",
    ]
    for query in unsupported:
        wedges(port, sim, query)
    assert sim.errors == [EXECUTION] * len(unsupported)
    assert sim.pon_received == ["OUTP:PON?"]
    bench.remote()
    assert bench.ask("STAT:OPER:INST:ISUM1:COND?") == "9"


def test_local_queries_match_bench_1617_matrix(bench):
    # Bench 2026-12-11 16:17Z, 47 distinct replies from the 81 query wires.
    answered = {
        "*IDN?",
        "*OPC?",
        "CHANNEL:OUTPUT?",
        "CURRENT:STEP?",
        "CURRENT:TRIGGERED?",
        "CURRENT?",
        "INSTRUMENT:COMBINE?",
        "INSTRUMENT:COUPLE?",
        "INSTRUMENT:SELECT?",
        "OUTPUT:ENABLE?",
        "OUTPUT:PARALLEL?",
        "OUTPUT:SERIES?",
        "OUTPUT:TIMER:DELAY?",
        "OUTPUT:TIMER?",
        "OUTPUT?",
        "SYSTEM:ERROR?",
        "SYSTEM:MODULE?",
        "SYSTEM:POSETUP?",
        "SYSTEM:VERSION?",
        "VOLTAGE:LIMIT:STATE?",
        "VOLTAGE:LIMIT?",
        "VOLTAGE:STEP?",
        "VOLTAGE?",
    }
    answered |= {
        f"{prefix}:{quantity}? {channel}"
        for prefix in ("FETCH", "MEASURE")
        for quantity in ("CURRENT", "POWER", "VOLTAGE")
        for channel in (*CHANNELS, "ALL")
    }
    items = plan_probe(load_catalog(CATALOG))
    queries = {
        item.wire
        for item in items
        if item.kind == "query" and item.form.verified_on_bench
    }
    assert len(queries) == 81 and len(answered) == 47 and answered <= queries
    for query in sorted(answered):
        assert isinstance(bench.ask(query), str)
    port = bench.port()
    for query in sorted(queries - answered):
        wedges(port, bench.sim, query)
        assert ask_port(port, "SYSTEM:ERROR?") == EXECUTION
        assert ask_port(port, "SYSTEM:ERROR?") == NO_ERROR


def test_local_cls_preserves_errors_and_queues_execution_error(bench):
    # Bench 2026-12-11 16:17Z, local_cls_result "error remained".
    bench.send("INSTRUMENT:SELECT CH2", "*CLS")
    assert bench.ask("SYSTEM:ERROR?") == EXECUTION
    assert bench.ask("SYSTEM:ERROR?") == EXECUTION
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


def test_rwlock_takes_effect_only_in_remote(bench):
    # p. 2-48: SYSTem:RWLock locks out the front panel in remote mode and does nothing
    # in local mode; like every setting in local mode, it queues -200
    # (SIM_ASSUMPTIONS).
    bench.send("SYSTEM:RWLOCK")
    assert bench.sim.remote is False
    assert bench.sim.errors == [EXECUTION]
    bench.send("SYSTEM:REMOTE", "SYSTEM:RWLOCK")
    assert bench.sim.remote is True
    assert bench.sim.errors == [EXECUTION]


# --- Recognition -------------------------------------------------------------------


def test_unknown_query_wedges_until_clear():
    # Instruments: "It doesn't support *OPT?, and an unsupported query wedges it ...
    # every write failed with EPIPE ... INITIATE_CLEAR recovered it"; the error it
    # leaves is 170, "Invalid command" (Instruments, OUTPUT:PON?, sent in remote
    # mode; brief).
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    port = SimKernelPort(sim, clock.monotonic, sleep=clock.sleep)
    port.write(b"SYSTEM:REMOTE\n")
    wedges(port, sim, "*OPT?")
    assert ask_port(port, "SYSTEM:ERROR?") == INVALID
    assert ask_port(port, "SYSTEM:ERROR?") == NO_ERROR


def test_pon_forms_wedge_and_change_nothing():
    # Ruling R26; Instruments: "OUTPUT:PON? got no reply and wedged the supply; the
    # error queue then held 170, "Invalid command". OUTP:PON? and
    # SOURCE:OUTPUT:PON:STATE? did the same." The sets are the brief's assumption.
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    port = SimKernelPort(sim, clock.monotonic, sleep=clock.sleep)
    port.write(b"SYSTEM:REMOTE\n")
    before = (sim.master, sim.posetup, sim.output_recall, repr(sim.channels))
    queries = ["OUTPUT:PON?", "OUTP:PON?", "SOURCE:OUTPUT:PON:STATE?"]
    sets = ["OUTP:PON RST", "OUTPUT:PON RCL0"]
    for query in queries:
        wedges(port, sim, query)
    for command in sets:
        port.write(command.encode("ascii") + b"\n")
        assert no_reply(sim)
        assert not sim.stalled
    assert sim.errors == [INVALID] * 5
    assert sim.transitions == []
    assert sim.pon_received == queries + sets
    assert (sim.master, sim.posetup, sim.output_recall, repr(sim.channels)) == before


def test_pon_forms_in_any_spelling(bench):
    # Ruling R26: every form, in any spelling, short or long or mixed (p. 2-29's
    # [SOURce:]OUTPut:PON[:STATe]).
    spellings = [
        "sour:outp:pon:stat RST",
        ":OUTPut:PON:STATe?",
        "Source:Outp:Pon RCL0",
    ]
    bench.remote()
    for text in spellings:
        bench.sim.handle(text.encode("ascii") + b"\n")
    assert bench.sim.pon_received == spellings
    assert bench.sim.errors == [INVALID] * 3
    # Not a PON form: an unrecognised header that merely looks like one.
    bench.sim.handle(b"OUTPUT:PONY?\n")
    assert bench.sim.pon_received == spellings


def test_recognises_wire_forms_on_its_own(bench):
    # p. 2-32: [SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]; p. 2-4: the capitals
    # are the short form, and the short and long forms are equivalent; p. 2-5: any
    # case.
    sim = bench.sim
    bench.remote()
    for value, text in [
        (5, "VOLTAGE 5"),
        (6, "VOLT 6"),
        (7, "SOUR:VOLT 7"),
        (8, "source:voltage:level:immediate:amplitude 8"),
        (9, ":Volt:Lev:Ampl 9"),
    ]:
        bench.send(text)
        assert sim.channels["CH1"].volts == value
    assert sim.errors == []
    # Instruments: "INST:COMB? (not a valid short form: it's INST:COM?) timed out";
    # "INST:COM? (the right short form) returned NONE".
    assert bench.ask("INST:COM?") == "NONE"
    port = bench.port()
    wedges(port, sim, "INST:COMB?")
    assert sim.errors == [INVALID]


@pytest.mark.parametrize(
    "text",
    [
        "VOLTA 5",  # neither VOLT nor VOLTAGE
        "SOU:VOLT 5",
        "VOLT:LEVE 5",
        "INSTRUMENT:SELECTED CH1",
        "INST:NSEL 1",  # in the manual's examples only, not its reference
        "*OPT?",
        ":*IDN?",  # a leading colon is never used with a * header (p. 2-1)
        "VOLT 5;CURR 1",  # chained (p. 2-5): the server never chains
        "SYSTEM:REMOTE?",  # a set-only header as a query
        "SYSTEM:ERROR",  # a query-only header as a set
        "STATUS:OPERATION:INSTRUMENT?",  # matches both [:ENABle]? and [:EVENt]?
        "STAT:OPER:INST:ISUM:COND?",  # the channel suffix is required
        "*TRG",  # not modelled
        "*TST?",  # not modelled
        "SYSTEM:KEY 1",  # not modelled
    ],
)
def test_unrecognised_forms(bench, text):
    # p. 3-10's 170; the brief: no reply, so a query wedges; SIM_ASSUMPTIONS for the
    # forms the manual or the bench leaves open.
    bench.remote()
    bench.sim.handle(text.encode("ascii") + b"\n")
    assert bench.sim.errors == [INVALID]
    assert no_reply(bench.sim)
    assert bench.sim.channels["CH1"].volts == 1.0


def test_every_catalog_wire_is_recognised():
    # The cross-check the brief's "Not the catalog" is for: the sim's own table,
    # written from the manual, takes every form the server may send exactly as the
    # catalog renders it, so a misspelt wire fails here instead of passing on both
    # sides.
    catalog = load_catalog(CATALOG)
    sample = {"channel": "CH1", "bool": False, "string": "x", "int": None}
    checked = set()
    for entry in catalog.entries:
        for kind, form in (("set", entry.set), ("query", entry.query)):
            if form is None or form.refused or form.entry_refused:
                continue
            args = {name: low for name, (low, _) in entry.infixes.items()}
            for arg in form.args:
                if arg.type.value in ("number", "int"):
                    args[arg.name] = arg.min if arg.min is not None else 0
                    if arg.type.value == "int":
                        args[arg.name] = int(args[arg.name])
                elif arg.type.value == "enum":
                    args[arg.name] = arg.values[0]
                else:
                    args[arg.name] = sample[arg.type.value]
            text = render(form, args)
            clock = FakeClock()
            sim = Sim2230(clock=clock.monotonic)
            sim.handle(b"SYSTEM:REMOTE\n")
            sim.handle(text.encode("ascii") + b"\n")
            clock.now += 1
            assert sim.errors == [], text
            if kind == "query":
                transfer = sim.next_transfer(1024)
                assert transfer is not None and transfer[1], text
            else:
                assert no_reply(sim), text
            checked.add(entry.id)
    # The driver's own entries (Tasks 15 and 16) are among them.
    assert DRIVER_ENTRIES <= checked


@pytest.mark.parametrize(
    ("query", "reply"),
    [
        # Instruments and the probe report of 2026-12-10, with the master off.
        ("*IDN?", "Keithley instruments, 2230-30-1, 1234567, 1.15-1.03"),
        ("INSTRUMENT:COMBINE?", "NONE"),
        ("INSTRUMENT:COUPLE?", "NONE"),
        ("INSTRUMENT:SELECT?", "CH1"),
        ("*OPC?", "1"),
        ("*PSC?", "0"),
        ("*SRE?", "48"),
        ("*ESE?", "60"),
        ("OUTPUT?", "0"),
        ("OUTPUT:SERIES?", "0"),
        ("OUTPUT:PARALLEL?", "0"),
        ("SYSTEM:ERROR?", NO_ERROR),
        ("SYSTEM:POSETUP?", "RCL0"),
        ("SYSTEM:VERSION?", "1991.1"),
        ("SYSTEM:MODULE?", "6300  , 1.03"),
        ("DISPLAY?", "1"),
        ("DISPLAY:TEXT?", "No Text Data!"),
        ("STATUS:OPERATION:INSTRUMENT:ENABLE?", "0"),
        ("STATUS:OPERATION:INSTRUMENT:ISUMMARY1:CONDITION?", "0"),
        ("STATUS:QUESTIONABLE:INSTRUMENT:ISUMMARY3:CONDITION?", "0"),
        ("VOLTAGE:STEP?", "0.001"),
        ("CURRENT:STEP?", "0.001"),
        ("CURRENT:TRIGGERED?", "0"),
        ("VOLTAGE:LEVEL:TRIGGERED?", "0"),
        ("OUTPUT:TIMER?", "0"),
        ("CHANNEL:OUTPUT?", "0"),
    ],
)
def test_queries_answer_like_the_bench(bench, query, reply):
    bench.remote()
    assert bench.ask(query) == reply


@pytest.mark.parametrize(
    ("options", "serial"), [({"serial": "7654321"}, "7654321"), ({}, None)]
)
def test_idn_carries_the_serial_it_is_given(options, serial):
    # A simulated unit is given its bench file's instrument_serial; a sim given none
    # answers with its placeholder, keithley2230.SERIAL.
    sim = Sim2230(**options)
    sim.handle(b"*IDN?\n")
    serial = serial or keithley2230.SERIAL
    assert sim.next_transfer(1024) == (
        f"Keithley instruments, 2230-30-1, {serial}, 1.15-1.03\n".encode(),
        True,
    )


def test_idn_reports_the_model_and_firmware_given():
    # The sim plays any model of the family on any firmware string, so the driver's
    # identity checks and the untested notice can be tested against it.
    sim = Sim2230(model="2220G-30-1", firmware="1.01-1.20", serial="1234567")
    sim.handle(b"*IDN?\n")
    assert sim.next_transfer(1024) == (
        b"Keithley instruments, 2220G-30-1, 1234567, 1.01-1.20\n",
        True,
    )
    assert (sim.model, sim.firmware) == ("2220G-30-1", "1.01-1.20")


@pytest.mark.parametrize(
    ("query", "reply"),
    [
        ("MEASURE:VOLTAGE? ALL", "0, 0, 0"),
        ("MEASURE:CURRENT? CH1", "0"),
        ("FETCH:CURRENT? CH2", "0"),
        ("MEASURE:POWER? ALL", "0, 0, 0"),
    ],
)
def test_off_channels_read_exactly_zero(bench, query, reply):
    # Brief: measured() gives 0 V on a channel that is off. The bench read sub-mV
    # values with the master off, and saw CH2 discharge from 0.75 V (Instruments):
    # SIM_ASSUMPTIONS' readings entry, settled by Task 29.
    bench.remote()
    assert bench.ask(query) == reply


# --- Outputs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "command", ["OUTPUT ON", "OUTP 1", "SOUR:OUTP:STAT:ALL on", "SOURCE:OUTPUT:ALL 1"]
)
def test_output_on_ignores_no_enabled_channels(bench, command):
    # Bench 2026-12-11: OUTPUT ON from off with all enables zero is a silent no-op.
    bench.remote("CH3")
    bench.send(command)
    assert bench.ask("OUTPUT?") == "0"
    assert bench.per_channel("CHANNEL:OUTPUT?") == ["0", "0", "0"]
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    bench.send("OUTPUT:ENABLE 1", command)
    assert bench.ask("OUTPUT?") == "1"
    assert bench.sim.live() == {"CH3"}


def test_sim_panel_output_key_turns_on_with_no_enabled_channels(bench):
    # R65 keeps this simulator behaviour for the property test. Only the remote
    # command's behaviour with no enables was checked on the bench.
    bench.send("SYSTEM:REMOTE", "OUTPUT ON")
    assert bench.ask("OUTPUT?") == "0"
    bench.send("SYSTEM:LOCAL")
    bench.sim.panel_press_output()
    assert bench.ask("OUTPUT?") == "1"
    assert not bench.sim.live()


def test_master_lights_all_enabled(bench):
    # p. 2-30: OUTPut turns every enabled channel on or off; user manual p. 18: a
    # disabled channel stays off when the Output On/Off button turns the outputs on.
    sim = bench.sim
    bench.turn_on("CH1", "CH3")
    assert sim.live() == {"CH1", "CH3"}
    assert bench.ask("OUTPUT?") == "1"
    bench.send("OUTPUT OFF")
    assert sim.live() == set()
    # An enable while the master is on lights the channel at once.
    bench.send("OUTPUT 1", "INSTRUMENT:SELECT CH2", "CHANNEL:OUTPUT ON")
    assert sim.live() == {"CH1", "CH2", "CH3"}
    bench.send("OUTPUT:ENABLE 0")
    assert sim.live() == {"CH1", "CH3"}


def test_enable_and_live_replies(bench):
    # Instruments (bench 2026-12-10): "OUTPUT:ENABLE? reads 1 or 0 ... CH1 1, CH2 1,
    # CH3 0"; "CHANNEL:OUTPUT? read 0 on all three with the master off, even on the
    # enabled CH1 and CH2". Live = master AND enable is provisional (Task 30).
    sim = bench.sim
    sim.panel_enable("CH1", True)
    sim.panel_enable("CH2", True)
    bench.remote()
    assert bench.per_channel("OUTPUT:ENABLE?") == ["1", "1", "0"]
    assert bench.per_channel("CHANNEL:OUTPUT?") == ["0", "0", "0"]
    sim.panel_press_output()
    assert bench.per_channel("CHANNEL:OUTPUT?") == ["1", "1", "0"]
    assert bench.per_channel("OUTPUT:ENABLE?") == ["1", "1", "0"]


def test_channel_output_and_output_enable_set_one_enable(bench):
    # Brief: both set the same per-channel enable, an assumption (ruling R24).
    sim = bench.sim
    bench.remote("CH2")
    bench.send("CHANNEL:OUTPUT ON")
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    bench.send("OUTPUT:ENABLE 0")
    assert sim.channels["CH2"].enabled is False
    bench.send("CHAN:OUTP:STAT 1")
    assert sim.channels["CH2"].enabled is True
    # p. 2-29: OUTPut:ENABle takes 0 or 1, not ON or OFF.
    bench.send("OUTPUT:ENABLE OFF")
    assert sim.channels["CH2"].enabled is True
    assert sim.errors == ['140, "Wrong type of parameter(s)"']


def test_never_set_caps_read_their_maximum(bench):
    # Instruments: "VOLTAGE:LIMIT? read CH1 30.1, CH2 30.1 and CH3 6.1, each with
    # VOLTAGE:LIMIT:STATE? 0 (off)."
    bench.remote()
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["30.1", "30.1", "6.1"]
    assert bench.per_channel("VOLTAGE:LIMIT:STATE?") == ["0", "0", "0"]


# --- Readings ----------------------------------------------------------------------


def test_constant_current():
    # Instruments: "5 V with a 0.2 A limit sagged to 2.046 V at 0.19998 A" into the
    # 10.19 Ω load: a resistive load with constant-current limiting.
    bench = Bench(loads={"CH1": 10.0})
    sim = bench.sim
    sim.panel_set("CH1", volts=5, amps=0.2)
    assert sim.measured("CH1") == (0.0, 0.0)  # off
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    assert sim.measured("CH1") == (2.0, 0.2)
    sim.panel_set("CH1", volts=1)
    assert sim.measured("CH1") == (1.0, 0.1)  # constant voltage
    bench.remote()
    assert bench.ask("MEASURE:VOLTAGE? CH1") == "1"
    assert bench.ask("MEASURE:POWER? CH1") == "0.1"
    # No load: the setpoint, and no current.
    sim.panel_set("CH2", volts=5)
    sim.panel_enable("CH2", True)
    assert sim.measured("CH2") == (5.0, 0.0)


def test_readings_in_g_form():
    # Instruments: "It looks like C's %g with 6 significant digits: anything below
    # 0.0001 gets an exponent. Zero reads 0." "ALL replies separate the channels with
    # a comma and a space." (Task 15's 100 kΩ example.)
    bench = Bench(loads={"CH1": 100_000.0})
    sim = bench.sim
    bench.remote()
    sim.panel_set("CH1", volts=1, amps=0.1)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    assert bench.ask("MEASURE:CURRENT? CH1") == "1e-05"
    assert bench.ask("FETCH:CURRENT? ALL") == "1e-05, 0, 0"
    assert bench.ask("MEAS:VOLT? ALL") == "1, 0, 0"
    # Without a channel, the selected one (p. 2-20).
    assert bench.ask("MEAS?") == "1"


def test_setpoints_read_back_as_short_decimals(bench):
    # Instruments: "Setpoints read back as short decimals, with no trailing zeros and
    # no exponent. VOLTAGE? read 5 and 0; CURRENT? read 0.2 and 0.1."
    bench.remote()
    bench.send("VOLTAGE 5.000", "CURRENT 0.2", "OUTPUT:TIMER:DELAY 0.1")
    assert bench.ask("VOLTAGE?") == "5"
    assert bench.ask("CURRENT?") == "0.2"
    assert bench.ask("OUTPUT:TIMER:DELAY?") == "0.1"
    bench.send("VOLTAGE 0", "OUTPUT:TIMER:DELAY 3600")
    assert bench.ask("VOLTAGE?") == "0"
    assert bench.ask("OUTPUT:TIMER:DELAY?") == "3600"


def test_setpoints_quantized(bench):
    # Instruments: "The setting resolution is 1 mV and 1 mA (published, not
    # measured)"; brief: setpoints are stored rounded to setpoint_quantum.
    sim = bench.sim
    assert sim.setpoint_quantum == 0.001
    bench.remote()
    bench.send("VOLTAGE 12.0004")
    assert sim.channels["CH1"].volts == 12.0
    bench.send("VOLTAGE 12.0006")
    assert sim.channels["CH1"].volts == 12.001
    assert bench.ask("VOLTAGE?") == "12.001"
    bench.send("CURRENT 0.12345", "VOLTAGE:LIMIT 5.55555")
    assert sim.channels["CH1"].amps == 0.123
    assert sim.channels["CH1"].vlimit == 5.556
    sim.panel_set("CH2", volts=3.33333)
    assert sim.channels["CH2"].volts == 3.333


def test_read_stb_fails_with_eio_as_on_the_bench():
    # Instruments: "READ_STB after *IDN? failed with EIO, though there is an
    # interrupt-IN endpoint"; ruling R32: the sim is no more permissive than the bench.
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    port = SimKernelPort(sim, clock.monotonic, sleep=clock.sleep)
    port.write(b"*IDN?\n")
    with pytest.raises(OSError) as raised:
        port.read_stb()
    assert raised.value.errno == errno.EIO
    # The reply is still there: the failed READ_STB changed nothing.
    assert port.read(1024).startswith(b"Keithley")
    # A driver that polled the status byte (StbMode.POLL) fails ambiguously.
    transport = UsbtmcTransport(
        lambda: SimKernelPort(sim, clock.monotonic, sleep=clock.sleep),
        StbMode.POLL,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    transport.open()
    transport.send("*IDN?", clock.monotonic() + 5)
    with pytest.raises(AmbiguousIO, match="EIO"):
        transport.receive(LINE, clock.monotonic() + 5)


def test_delayed_reply_sets_mav_late():
    # Instruments: "MEAS:CURR? CH1 takes about 0.66 s"; "FETC:CURR? CH1 takes 4 ms";
    # brief: MAV (bit 4) is set only once a reply is ready. Only a sim made to answer
    # READ_STB shows it (ruling R32).
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic, answers_read_stb=True)
    sim.handle(b"SYSTEM:REMOTE\n")
    sim.handle(b"MEASURE:VOLTAGE? CH1\n")
    assert sim.stb() & MAV == 0
    assert sim.reply_pending()
    assert sim.next_transfer(1024) is None
    clock.now += 0.65
    assert sim.stb() & MAV == 0
    clock.now += 0.02
    assert sim.stb() & MAV
    assert not sim.reply_pending()
    assert sim.next_transfer(1024) == (b"0\n", True)
    assert sim.stb() & MAV == 0
    sim.handle(b"FETCH:VOLTAGE? CH1\n")
    assert sim.stb() & MAV
    assert sim.next_transfer(1024) == (b"0\n", True)


def test_reply_delays_follow_their_prefixes():
    # Brief: reply_delay_s is per command prefix, readiness measured on the clock;
    # a prefix also matches the long form of a short spelling.
    bench = Bench(reply_delay_s={"FETCH": 0.1})
    bench.remote()
    start = bench.clock.now
    assert bench.ask("MEAS:CURR? CH1") == "0"  # the transport waits, blind
    assert bench.clock.now - start == pytest.approx(0.66, abs=0.011)
    start = bench.clock.now
    assert bench.ask("FETCH:CURRENT? CH1") == "0"
    assert bench.clock.now - start == pytest.approx(0.1, abs=0.011)
    off = Bench(reply_delay_s={"MEASURE": 0.0})
    off.sim.handle(b"MEASURE:VOLTAGE? CH1\n")
    assert off.sim.next_transfer(1024) == (b"0\n", True)


def test_replies_queue_behind_an_unread_reply(bench):
    # Ruling R14 was withdrawn: an unread reply stays queued (as ScriptedDevice
    # does); the manual says the output queue is emptied by each new message
    # (p. 3-9), which the bench hasn't tested (SIM_ASSUMPTIONS).
    sim = bench.sim
    sim.handle(b"*IDN?\n")
    sim.handle(b"OUTPUT?\n")
    assert sim.next_transfer(1024)[0].startswith(b"Keithley")
    assert sim.next_transfer(1024) == (b"0\n", True)


def test_next_transfer_honours_the_size(bench):
    # USBTMC: a device sends at most what the host asks for (sim/kernel.py's model).
    bench.sim.handle(b"*IDN?\n")
    first = bench.sim.next_transfer(10)
    assert first == (b"Keithley i", False)
    rest = bench.sim.next_transfer(1024)
    assert rest == (b"nstruments, 2230-30-1, 1234567, 1.15-1.03\n", True)


def test_operation_condition_reads_on_and_cc():
    # Instruments: at the constant-current test point "STAT:OPER:INST:ISUM1:COND?
    # read 10 (bits 3 ON and 1 CC)"; p. 3-5's bits: 3 on, 1 CC, 0 CV.
    bench = Bench(loads={"CH1": 10.0})
    sim = bench.sim
    sim.panel_set("CH1", volts=5, amps=0.2)
    sim.panel_enable("CH1", True)
    sim.panel_enable("CH2", True)
    sim.panel_press_output()
    bench.remote()
    assert bench.ask("STAT:OPER:INST:ISUM1:COND?") == "10"
    assert bench.ask("STATUS:OPERATION:INSTRUMENT:ISUMMARY2:CONDITION?") == "9"
    assert bench.ask("STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?") == "0"


# --- Timers ------------------------------------------------------------------------


def test_timer_starts_at_turn_on_and_is_per_channel(bench):
    # User manual p. 18: each output channel has its own timer, turned on and set
    # separately; the timers start counting when the Output On/Off button turns the
    # outputs on, and a channel whose timer is on turns off when that timer runs out.
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 10", "OUTPUT:TIMER ON")
    bench.clock.now += 100  # a timer set while off doesn't run
    bench.turn_on("CH1", "CH2")
    start = bench.clock.now
    assert sim.channels["CH1"].timer_deadline == start + 10
    assert sim.channels["CH2"].timer_deadline is None
    bench.clock.now += 9.9
    assert sim.live() == {"CH1", "CH2"}
    bench.clock.now += 1.1
    assert sim.live() == {"CH2"}
    timer = [t for t in sim.transitions if t.origin == "timer"]
    assert Transition(start + 10, "timer", "CH1", "live", True, False) in timer
    assert all(t.channel == "CH1" and t.t == start + 10 for t in timer)
    assert sim.master is True
    # Bench 2026-12-11 17:50Z: expiry keeps the channel enabled.
    assert sim.channels["CH1"].enabled is True
    assert sim.channels["CH1"].timer_deadline is None


def test_panel_enable_starts_timer_with_master_already_on(bench):
    # Bench 2026-12-11 17:50Z: CH1 expired 30 s after enable with CH3 live.
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 30", "OUTPUT:TIMER ON")
    bench.turn_on("CH3")
    assert bench.sim.channels["CH1"].timer_deadline is None
    bench.clock.sleep(8)
    bench.sim.panel_enable("CH1", True)
    assert bench.sim.channels["CH1"].timer_deadline == bench.clock.now + 30
    bench.clock.sleep(29.9)
    assert bench.sim.live() == {"CH1", "CH3"}
    bench.clock.sleep(0.2)
    assert bench.sim.live() == {"CH3"}
    assert bench.ask("OUTPUT?") == "1"
    assert bench.per_channel("OUTPUT:ENABLE?") == ["1", "0", "1"]
    assert bench.per_channel("CHANNEL:OUTPUT?") == ["0", "0", "1"]
    assert bench.ask("FETCH:VOLTAGE? CH1") == "0"


@pytest.mark.parametrize("other_live", [False, True])
def test_expiry_keeps_enable_and_drops_only_the_timed_output(bench, other_live):
    # Bench 2026-12-11 16:29Z (lone output), 17:50Z (with CH3).
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 30", "OUTPUT:TIMER ON")
    bench.turn_on(*(("CH1", "CH3") if other_live else ("CH1",)))
    deadline = bench.sim.channels["CH1"].timer_deadline
    bench.clock.sleep(10)
    bench.send("INSTRUMENT:SELECT CH1", "VOLTAGE 0.75")
    assert bench.sim.channels["CH1"].timer_deadline == deadline
    bench.clock.sleep(20)
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    assert bench.ask("CHANNEL:OUTPUT?") == "0"
    assert bench.ask("MEASURE:VOLTAGE? CH1") == "0"
    assert bench.ask("OUTPUT?") == str(int(other_live))
    bench.send("OUTPUT ON")  # no rising master edge if CH3 is still live
    assert bench.ask("CHANNEL:OUTPUT?") == str(int(not other_live))
    if other_live:
        bench.send("OUTPUT:ENABLE 1")  # no rising enable edge, either
        assert bench.ask("CHANNEL:OUTPUT?") == "0"
        bench.send("OUTPUT:ENABLE 0", "OUTPUT:ENABLE 1")
        assert bench.ask("CHANNEL:OUTPUT?") == "1"
    assert bench.sim.channels["CH1"].timer_deadline == bench.clock.now + 30


# Bench 2026-12-12, the four timer-rearm runs (Instruments): CH1 on with a 60 s timer,
# the timer re-sent 30 s later. A live channel's timer counts from when the channel
# went live; its deadline is that moment plus the delay set now. A delay write moves
# the deadline, never the start, TIMER OFF then ON resumes the original count, and a
# deadline already passed turns the channel off at once.
@pytest.mark.parametrize(
    ("sends", "off_at"),
    [
        (["OUTPUT:TIMER:DELAY 60", "OUTPUT:TIMER ON"], 60),  # same: "ignored"
        (["OUTPUT:TIMER:DELAY 10", "OUTPUT:TIMER ON"], 30),  # shorter: off at once
        (["OUTPUT:TIMER:DELAY 120", "OUTPUT:TIMER ON"], 120),  # longer
        (["OUTPUT:TIMER OFF", "OUTPUT:TIMER ON"], 60),  # toggle: "no restart"
    ],
    ids=["same", "shorter", "longer", "toggle"],
)
def test_a_live_channels_timer_counts_from_when_it_went_live(sends, off_at):
    bench = Bench()
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 60", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    start = bench.clock.now
    assert sim.channels["CH1"].live_since == start
    bench.clock.now += 30
    bench.send("INSTRUMENT:SELECT CH1", *sends)
    if off_at > 30:
        assert sim.channels["CH1"].timer_deadline == start + off_at
        bench.clock.now = start + off_at - 0.01
        assert sim.live() == {"CH1"}
        bench.clock.now = start + off_at
    assert sim.live() == set()
    [off] = [t for t in sim.transitions if t.field == "live" and not t.new]
    assert off == Transition(start + off_at, "timer", "CH1", "live", True, False)
    # As an expiry does: the enable kept, the master off with nothing left live.
    assert sim.channels["CH1"].enabled is True
    assert sim.master is False
    assert sim.channels["CH1"].live_since is None
    assert sim.channels["CH1"].timer_deadline is None


def test_a_deadline_already_passed_turns_the_channel_off_at_once(bench):
    # Bench 2026-12-12 13:00:36Z: a delay at or below the time already live turns the
    # channel off at the write; with CH3 still live the master stays on, as after an
    # expiry (bench 2026-12-11 17:50Z).
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 60", "OUTPUT:TIMER ON")
    bench.turn_on("CH1", "CH3")
    start = bench.clock.now
    bench.clock.now += 40
    bench.send("INSTRUMENT:SELECT CH1", "OUTPUT:TIMER:DELAY 40")
    assert sim.live() == {"CH3"}
    assert Transition(start + 40, "timer", "CH1", "live", True, False) in (
        sim.transitions
    )
    assert bench.ask("OUTPUT?") == "1"
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    assert bench.ask("CHANNEL:OUTPUT?") == "0"
    assert bench.ask("OUTPUT:TIMER:DELAY?") == "40"


def test_turning_a_live_channels_timer_off_stops_it(bench):
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 10", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    bench.send("INSTRUMENT:SELECT CH1", "OUTPUT:TIMER OFF")
    assert sim.channels["CH1"].timer_deadline is None
    bench.clock.now += 20
    assert sim.live() == {"CH1"}


def test_a_recalled_delay_on_a_live_channel_moves_its_deadline(bench):
    # The same model whichever way the delay changes: *RCL too (never sent by the
    # server; owner question O3).
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 20", "OUTPUT:TIMER ON", "OUTPUT:ENABLE 1", "*SAV 1")
    bench.send("OUTPUT:TIMER:DELAY 60", "OUTPUT ON")
    start = bench.clock.now
    bench.clock.now += 5
    bench.send("*RCL 1")
    assert sim.channels["CH1"].timer_deadline == start + 20
    bench.clock.now += 15
    assert sim.live() == set()


@pytest.mark.parametrize("from_timer_on", [False, True], ids=["default", "flag"])
def test_a_timer_turned_on_after_its_channel_went_live(from_timer_on):
    # Untested on the bench (SIM_ASSUMPTIONS): by default the count runs from when
    # the channel went live, as the toggle run suggests; timer_on_starts_count=True
    # starts it at the TIMER ON.
    bench = Bench(timer_on_starts_count=from_timer_on)
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 60")
    bench.turn_on("CH1")
    start = bench.clock.now
    bench.clock.now += 100
    assert sim.live() == {"CH1"}  # no timer running
    bench.send("INSTRUMENT:SELECT CH1", "OUTPUT:TIMER ON")
    if not from_timer_on:
        assert sim.live() == set()  # its 60 s from going live had passed
        assert Transition(start + 100, "timer", "CH1", "live", True, False) in (
            sim.transitions
        )
        return
    assert sim.channels["CH1"].timer_start == start + 100
    assert sim.channels["CH1"].timer_deadline == start + 160
    # Once started, TIMER OFF then ON resumes that count, as the toggle run's did.
    bench.clock.now += 30
    bench.send("OUTPUT:TIMER OFF", "OUTPUT:TIMER ON")
    assert sim.channels["CH1"].timer_deadline == start + 160
    bench.clock.now = start + 160
    assert sim.live() == set()


def test_timer_starts_at_a_new_master_edge_only():
    # Repeating OUTPUT ON does not create a new live transition (R67).
    bench = Bench()
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 10", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    bench.clock.now += 5
    bench.send("OUTPUT ON")  # already on: not a switch-on, so no new count
    bench.clock.now += 5.5
    assert sim.live() == set()
    assert sim.master is False
    assert sim.channels["CH1"].enabled
    sim.panel_press_output()  # lone expiry dropped the master (bench 16:29Z)
    bench.clock.now += 9.9
    assert sim.live() == {"CH1"}
    bench.clock.now += 0.2
    assert sim.live() == set()


def test_a_timer_whose_channel_stops_being_live_outside_the_sim_ends(bench):
    # Review round 1: a test may set the master directly; the timers must not spin.
    sim = bench.sim
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 10", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    sim.master = False
    bench.clock.now += 11
    result = []
    worker = threading.Thread(target=lambda: result.append(sim.live()), daemon=True)
    worker.start()
    worker.join(5)
    assert result == [set()]
    assert sim.channels["CH1"].timer_deadline is None


# --- Limits ------------------------------------------------------------------------


# The bench check of 2026-12-15 (fw 1.15-1.03): CH3 of a 2230-30-1, every output
# off and nothing connected, writes in remote mode unless a step says otherwise.
# On a 2220 the same is played on CH2, which the bench hasn't checked.
CAP_CHANNEL = {"2230-30-1": "CH3", "2220-30-1": "CH2"}


def setpoint(bench: Bench) -> tuple[str, str]:
    return bench.ask("VOLTAGE?"), bench.ask("CURRENT?")


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_caps_on_an_off_channel_as_the_bench_showed(model):
    bench = Bench(model=model)
    sim, channel = bench.sim, CAP_CHANNEL[model]
    bench.remote(channel)
    bench.send("CURRENT 0.1")
    # 1. A setpoint, a cap above it and the cap turned on are each taken.
    bench.send("VOLTAGE 2", "VOLTAGE:LIMIT 4", "VOLTAGE:LIMIT:STATE ON")
    assert bench.ask("VOLTAGE?") == "2"
    assert bench.ask("VOLTAGE:LIMIT?") == "4"
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "1"
    # 2. An active cap on an off channel can be raised.
    bench.send("VOLTAGE:LIMIT 5")
    assert bench.ask("VOLTAGE:LIMIT?") == "5"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    # 3. Turning the cap off keeps the setpoints.
    bench.send("VOLTAGE:LIMIT:STATE OFF")
    assert setpoint(bench) == ("2", "0.1")
    # 4. A setpoint above an active cap is refused with 120 and changes nothing.
    bench.send("VOLTAGE:LIMIT 4", "VOLTAGE:LIMIT:STATE ON", "VOLTAGE 4.5")
    assert bench.ask("SYSTEM:ERROR?") == OVERFLOWED
    assert bench.ask("VOLTAGE?") == "2"
    # 5. An active cap written below the setpoint is taken and lowers it to the cap.
    bench.send("VOLTAGE 3", "VOLTAGE:LIMIT 2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE?") == "2"
    assert bench.ask("VOLTAGE:LIMIT?") == "2"
    # 6. An inactive cap below the setpoint is taken and the setpoint kept; turning
    # it on lowers the setpoint to it.
    bench.send("VOLTAGE:LIMIT:STATE OFF", "VOLTAGE:LIMIT 4", "VOLTAGE 3")
    bench.send("VOLTAGE:LIMIT 2")
    assert bench.ask("VOLTAGE?") == "3"
    assert bench.ask("VOLTAGE:LIMIT?") == "2"
    bench.send("VOLTAGE:LIMIT:STATE ON")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE?") == "2"
    assert sim.live() == set()
    assert Transition(bench.clock.now, "server", channel, "volts", 3.0, 2.0) in (
        sim.transitions
    )


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_cap_forms_in_local_mode_are_refused(model):
    # The bench check of 2026-12-15, step 7: after SYSTEM:LOCAL each cap write
    # queued -200 and changed nothing; the selection and cap queries answered.
    bench = Bench(model=model)
    channel = CAP_CHANNEL[model]
    bench.remote(channel)
    bench.send("VOLTAGE:LIMIT 4", "VOLTAGE:LIMIT:STATE OFF", "SYSTEM:LOCAL")
    bench.send("VOLTAGE:LIMIT 4.5", "VOLTAGE:LIMIT:STATE ON")
    assert bench.sim.errors == [EXECUTION, EXECUTION]
    assert bench.ask("INSTRUMENT:SELECT?") == channel
    assert bench.ask("VOLTAGE:LIMIT?") == "4"
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "0"


# What supply_limits_raise relies on, one behaviour each, from the same bench check
# (2026-12-15, settled; SIM_ASSUMPTIONS). They replace the plan's three "not yet
# settled" entries and its refuse_cap_below_setpoint switch, which the bench made
# unnecessary.


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_an_installed_cap_raised_on_an_off_channel_takes_the_new_value(model):
    bench = Bench(model=model)
    channel = CAP_CHANNEL[model]
    bench.remote(channel)
    bench.send("VOLTAGE 2", "VOLTAGE:LIMIT 3.6", "VOLTAGE:LIMIT:STATE ON")
    bench.send("VOLTAGE:LIMIT 5")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE:LIMIT?") == "5"
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "1"
    assert bench.ask("VOLTAGE?") == "2"
    assert bench.sim.live() == set()


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_a_cap_turned_off_on_an_off_channel_keeps_its_value_and_setpoints(model):
    bench = Bench(model=model)
    channel = CAP_CHANNEL[model]
    bench.remote(channel)
    bench.send(
        "VOLTAGE 3", "CURRENT 0.3", "VOLTAGE:LIMIT 3.6", "VOLTAGE:LIMIT:STATE ON"
    )
    bench.send("VOLTAGE:LIMIT:STATE OFF")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "0"
    assert bench.ask("VOLTAGE:LIMIT?") == "3.6"
    assert setpoint(bench) == ("3", "0.3")
    assert bench.sim.live() == set()


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_an_inactive_cap_below_an_off_setpoint_is_taken_not_refused(model):
    # The plan guessed a refusal (-222) here; the bench took the cap and kept the
    # setpoint, and turning the cap on lowered the setpoint to it.
    bench = Bench(model=model)
    channel = CAP_CHANNEL[model]
    bench.remote(channel)
    bench.send("VOLTAGE:LIMIT:STATE OFF", "VOLTAGE 3", "VOLTAGE:LIMIT 2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE:LIMIT?") == "2"
    assert bench.ask("VOLTAGE?") == "3"
    bench.send("VOLTAGE:LIMIT:STATE ON")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert bench.ask("VOLTAGE?") == "2"


@pytest.mark.parametrize("model", ["2230-30-1", "2220-30-1"])
def test_sent_records_channel_and_shared_order_when_command_runs(model):
    seq = count(20)
    sim = Sim2230(model=model, seq=seq)
    sim.handle(b"SYSTEM:REMOTE\n")
    assert next(seq) == 21
    release = sim.hold_next("VOLTAGE:LIMIT 8")
    worker = threading.Thread(
        target=sim.handle, args=(b"VOLTAGE:LIMIT 8\n",), daemon=True
    )
    worker.start()
    try:
        end = time.monotonic() + 5
        while sim.received[-1] != "VOLTAGE:LIMIT 8":
            assert time.monotonic() < end
            time.sleep(0.001)
        sim.panel_select("CH2")
        assert next(seq) == 22
    finally:
        release.set()
        worker.join(5)
    sim.ignore_next("VOLTAGE:LIMIT 9")
    sim.handle(b"VOLTAGE:LIMIT 9\n")
    assert [(send.seq, send.text, send.channel) for send in sim.sent] == [
        (20, "SYSTEM:REMOTE", "CH1"),
        (23, "VOLTAGE:LIMIT 8", "CH2"),
        (24, "VOLTAGE:LIMIT 9", "CH2"),
    ]
    assert sim.channels["CH2"].vlimit == 8.0


def test_voltage_limit_refuses(bench):
    # p. 2-35: VOLTage:LIMit sets the highest voltage the selected channel can be
    # programmed to; the bench (2026-12-15) refused a VOLTAGE above an active cap
    # with 120. APPLy and a step up weren't tried: refused the same way.
    sim = bench.sim
    bench.remote("CH1")
    bench.send("VOLTAGE:LIMIT 5", "VOLTAGE 6")
    assert sim.channels["CH1"].volts == 6.0  # the cap is off
    bench.send("VOLTAGE 1", "VOLTAGE:LIMIT:STATE ON", "VOLTAGE 6")
    assert sim.channels["CH1"].volts == 1.0
    assert sim.errors == [OVERFLOWED]
    bench.send("VOLTAGE 5", "APPLY CH1,5.001,0.1")
    assert sim.channels["CH1"].volts == 5.0
    assert sim.channels["CH1"].amps == DEFAULT_AMPS
    assert sim.errors == [OVERFLOWED, OVERFLOWED]
    bench.send("VOLTAGE:STEP 1", "VOLTAGE:UP")
    assert sim.channels["CH1"].volts == 5.0
    assert sim.errors == [OVERFLOWED] * 3
    # Above the channel's range, cap or not (p. 2-32: 0 to the maximum).
    bench.send("INSTRUMENT:SELECT CH3", "VOLTAGE 6.2", "CURRENT 5.1")
    assert sim.channels["CH3"].volts == 1.0
    assert sim.errors[-2:] == [OUT_OF_RANGE, OUT_OF_RANGE]


def test_cap_below_a_live_setpoint_lowers_it():
    # A cap going active below a setpoint lowers it (bench 2026-12-15, outputs
    # off); on a live channel the output follows it, which the bench hasn't tried.
    bench = Bench(loads={"CH1": 100.0})
    sim = bench.sim
    sim.panel_set("CH1", volts=10, amps=1)
    sim.panel_set("CH2", volts=10)
    bench.turn_on("CH1")
    bench.send("INSTRUMENT:SELECT CH1", "VOLTAGE:LIMIT:STATE ON", "VOLTAGE:LIMIT 8")
    assert sim.channels["CH1"].volts == 8.0
    assert sim.measured("CH1")[0] == 8.0
    assert Transition(bench.clock.now, "server", "CH1", "volts", 10.0, 8.0) in (
        sim.transitions
    )
    # A channel that isn't live is lowered too, as the bench showed.
    bench.send("INSTRUMENT:SELECT CH2", "VOLTAGE:LIMIT:STATE ON", "VOLTAGE:LIMIT 8")
    assert sim.channels["CH2"].volts == 8.0


def test_panel_set_is_held_to_the_cap(bench):
    # Brief: panel_set is held to vlimit while its state is on; user manual p. 18:
    # the maximum voltage protection setting caps what the V-set control can set.
    sim = bench.sim
    sim.panel_set_vlimit("CH1", 5, True)
    sim.panel_set("CH1", volts=12)
    assert sim.channels["CH1"].volts == 5.0
    sim.panel_set_vlimit("CH1", 5, False)
    sim.panel_set("CH1", volts=12)
    assert sim.channels["CH1"].volts == 12.0
    with pytest.raises(ValueError):
        sim.panel_set("CH3", volts=7)  # beyond the 6 V channel's range


# --- Errors ------------------------------------------------------------------------


def test_error_queue_overflow_at_32nd(bench):
    # p. 3-9: the event queue holds up to 32 events; once it is full, the 32nd
    # becomes event code 350, "Queue Overflow" (the brief's text: -350, "Queue
    # overflow").
    sim = bench.sim
    for _ in range(40):
        sim.handle(b"BOGUS\n")
    assert len(sim.errors) == 32
    assert sim.errors[:31] == [INVALID] * 31
    assert sim.errors[31] == '-350, "Queue overflow"'
    replies = [bench.ask("SYSTEM:ERROR?") for _ in range(33)]
    assert replies == [INVALID] * 31 + ['-350, "Queue overflow"', NO_ERROR]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("VOLTAGE five", '140, "Wrong type of parameter(s)"'),
        ("VOLTAGE MAX", '140, "Wrong type of parameter(s)"'),  # keywords: not taken
        ("VOLTAGE 5V", '140, "Wrong type of parameter(s)"'),  # suffixes: not taken
        ("VOLTAGE", '150, "Wrong number of parameters"'),
        ("VOLTAGE 5,6", '150, "Wrong number of parameters"'),
        ("VOLTAGE 40", OUT_OF_RANGE),
        ("OUTPUT:TIMER:DELAY 0.001", OUT_OF_RANGE),
        ("OUTPUT:ENABLE 2", OUT_OF_RANGE),
        ("OUTPUT MAYBE", '140, "Wrong type of parameter(s)"'),
        ("INSTRUMENT:SELECT CH4", '140, "Wrong type of parameter(s)"'),
        ("*SAV 31", OUT_OF_RANGE),
        ('DISPLAY:TEXT "' + "x" * 49 + '"', '191, "Too many char"'),
        (
            'DISPLAY:TEXT "unmatched',
            '160, "Unmatched quotation mark in parameters (single/double)"',
        ),
        ("DISPLAY:TEXT bare", '140, "Wrong type of parameter(s)"'),
    ],
)
def test_argument_errors_change_nothing(bench, text, error):
    # SIM_ASSUMPTIONS: codes from the manual's tables 3-10 and 3-11; only plain
    # numbers are taken (the server never sends keywords or suffixes).
    bench.remote()
    before = repr(bench.sim.channels), bench.sim.master, bench.sim.selected
    bench.sim.handle(text.encode("ascii") + b"\n")
    assert bench.sim.errors == [error]
    assert (repr(bench.sim.channels), bench.sim.master, bench.sim.selected) == before
    assert bench.sim.transitions == []


def test_a_query_with_a_bad_argument_wedges(bench):
    # SIM_ASSUMPTIONS: an error instead of a reply, so the read wedges.
    bench.remote()
    port = bench.port()
    wedges(port, bench.sim, "MEASURE:VOLTAGE? CH4")
    assert bench.sim.errors == ['140, "Wrong type of parameter(s)"']


def test_clear_drops_an_unread_reply_with_query_interrupted():
    # Instruments: "The clear that followed discarded the *IDN? reply and queued
    # -410, "Query INTERRUPTED"."
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    sim.handle(b"*IDN?\n")
    sim.clear()
    assert no_reply(sim)
    assert sim.errors == ['-410, "Query INTERRUPTED"']
    assert sim.clears == 1
    sim.clear()  # nothing to drop
    assert sim.errors == ['-410, "Query INTERRUPTED"']


def test_clear_log_records_the_live_channels(tmp_path):
    # Bench 2026-12-11 16:45Z, 16:46Z and 16:50Z: clear leaves the output as it
    # was and the supply in remote.
    state = tmp_path / "sim.json"
    bench = Bench(loads={"CH1": 10.0}, state_file=state)
    sim = bench.sim
    sim.clear()
    bench.turn_on("CH1")
    bench.clock.now += 1
    before = [
        bench.ask(query)
        for query in (
            "VOLTAGE?",
            "CURRENT?",
            "FETCH:VOLTAGE? CH1",
            "FETCH:CURRENT? CH1",
        )
    ]
    assert before == ["1", "0.1", "1", "0.1"]
    sim.clear()
    assert sim.clear_log == [(1000.0, frozenset()), (1001.0, frozenset({"CH1"}))]
    assert sim.clears == 2
    assert sim.live() == {"CH1"}
    assert sim.channels["CH1"].enabled and sim.remote
    bench.send("INSTRUMENT:SELECT CH1")
    assert bench.ask("SYSTEM:ERROR?").startswith("0,")
    assert [
        bench.ask(query)
        for query in (
            "VOLTAGE?",
            "CURRENT?",
            "FETCH:VOLTAGE? CH1",
            "FETCH:CURRENT? CH1",
        )
    ] == before
    again = Sim2230(clock=bench.clock.monotonic, state_file=state)
    assert again.clear_log == sim.clear_log


@pytest.mark.parametrize("told", [None, "argument", "attribute"])
def test_a_clear_that_drops_outputs_logs_them_live_first(told):
    # SIM_ASSUMPTIONS, "Clears on other firmware": on a model or firmware the bench
    # hasn't seen, a clear might turn live outputs off, where the bench's 2230-30-1
    # on 1.15-1.03 kept them (2026-12-11 16:45Z and 16:46Z). The sim drops them
    # only when told to: by its argument, or by setting its attribute.
    told_so = {"clear_drops_outputs": True} if told == "argument" else {}
    bench = Bench(loads={"CH1": 10.0}, **told_so)
    sim = bench.sim
    if told == "attribute":
        sim.clear_drops_outputs = True
    bench.turn_on("CH1")
    bench.clock.now += 1
    transitions = list(sim.transitions)
    sim.clear()
    # The log names CH1 live, as it was before the clear, either way.
    assert sim.clear_log == [(1001.0, frozenset({"CH1"}))]
    if told is None:
        assert sim.clear_drops_outputs is False
        assert sim.transitions == transitions
        assert sim.live() == {"CH1"}
    else:
        assert sim.transitions[len(transitions) :] == [
            Transition(1001.0, "clear", None, "master", True, False),
            Transition(1001.0, "clear", "CH1", "live", True, False),
        ]
        assert sim.live() == set()
        assert sim.measured("CH1") == (0.0, 0.0)
    # Only the master: the enable, the setpoints and remote mode stay.
    assert sim.channels["CH1"].enabled and sim.remote
    assert (sim.channels["CH1"].volts, sim.channels["CH1"].amps) == (1.0, 0.1)


def test_esr_and_stb_report_errors(bench):
    # p. 3-4 (SER bits: CME 5, EXE 4, QYE 2, PON 7) and p. 3-3 (SBR: EAV 2, ESB 5,
    # MSS 6); Instruments: as found *ESE? 60 and *SRE? 48, and *STB? 96 with *ESR?
    # 180 read during the probe run.
    sim = bench.sim
    bench.remote()
    assert bench.ask("*ESR?") == "128"  # PON, since power-on
    assert bench.ask("*ESR?") == "0"  # reading clears it
    sim.handle(b"BOGUS\n")  # CME
    bench.send("SYSTEM:LOCAL", "VOLTAGE 1", "SYSTEM:REMOTE")  # refused in local: EXE
    assert bench.ask("*STB?") == str(4 + 32 + 64)
    assert bench.ask("*ESR?") == str(32 + 16)
    bench.send("SYSTEM:LOCAL", "*CLS", "SYSTEM:REMOTE")  # refused in local mode
    assert len(sim.errors) == 3
    bench.send("*CLS")
    assert sim.errors == []
    assert bench.ask("*STB?") == "0"


# --- Setups and resets -------------------------------------------------------------


def test_save_and_recall_setups(bench):
    # User manual p. 17: a setup holds every channel's V-set and I-set values and its
    # protection menu settings; p. 2-23, 2-24: *RCL and *SAV take 1 to 30. Brief:
    # enables too.
    sim = bench.sim
    bench.remote("CH2")
    bench.send(
        "VOLTAGE 7",
        "CURRENT 0.5",
        "VOLTAGE:LIMIT 8",
        "VOLTAGE:LIMIT:STATE ON",
        "OUTPUT:TIMER:DELAY 30",
        "OUTPUT:TIMER ON",
        "OUTPUT:ENABLE 1",
        "*SAV 3",
    )
    saved = sim.setups[3]["CH2"]
    assert saved == {
        "volts": 7.0,
        "amps": 0.5,
        "enabled": True,
        "vlimit": 8.0,
        "vlimit_on": True,
        "timer_on": True,
        "timer_delay": 30.0,
    }
    bench.send("*RST", "OUTPUT:ENABLE 0")
    assert sim.channels["CH2"].volts == 1.0
    sim.transitions.clear()
    bench.send("*RCL 3")
    assert sim.channels["CH2"].volts == 7.0
    assert sim.channels["CH2"].enabled is True
    assert sim.channels["CH2"].vlimit_on is True
    assert {t.origin for t in sim.transitions} == {"server"}
    bench.send("*RCL 4")  # empty
    assert sim.errors == [EXECUTION]


@pytest.mark.parametrize(
    ("mode", "reply"), [("SERIES", "Series"), ("PARALLEL", "Parallel")]
)
def test_combined_mode_selection_and_readback(bench, mode, reply):
    # Task 30, bench 2026-12-11 16:23:51Z. Set unequal simulated voltages so
    # the ALL assertion distinguishes CH1's reading from CH2's own reading.
    sim = bench.sim
    sim.panel_set("CH1", volts=1.25)
    sim.panel_set("CH2", volts=4)
    bench.turn_on("CH1", "CH2")
    sim.panel_combine(mode)
    assert bench.ask("INSTRUMENT:COMBINE?") == reply
    assert bench.ask("INSTRUMENT:SELECT?") == "CH1"
    bench.send("INSTRUMENT:SELECT CH2")
    assert bench.ask("INSTRUMENT:SELECT?") == "CH1"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    bench.send("INSTRUMENT:SELECT CH3", "INSTRUMENT:SELECT CH2")
    assert bench.ask("INSTRUMENT:SELECT?") == "CH3"
    assert bench.ask("MEASURE:VOLTAGE? CH1") == "1.25"
    assert bench.ask("MEASURE:VOLTAGE? ALL") == "1.25, 1.25, 0"
    wedges(bench.port(), sim, "MEASURE:VOLTAGE? CH2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    wedges(bench.port(), sim, "MEASURE:CURRENT? CH2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    # Bench 2026-12-12 13:14:40Z (ruling R72 m3): CH1, CH3 and ALL currents reply,
    # ALL repeating CH1's in the CH2 slot, as for volts. CH2 draws nothing here.
    sim.loads["CH1"] = 25.0  # 1.25 V: 0.05 A, under its 0.1 A limit
    assert bench.ask("MEASURE:CURRENT? CH1") == "0.05"
    assert bench.ask("MEASURE:CURRENT? CH3") == "0"
    assert bench.ask("MEASURE:CURRENT? ALL") == "0.05, 0.05, 0"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    sim.panel_combine("NONE")
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    assert bench.ask("MEASURE:CURRENT? ALL") == "0.05, 0, 0"


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
def test_series_ch1_stop_sequence(model):
    # 2230-30-1, 2026-12-17 09:58–09:59Z. The enable survived both writes.
    bench = Bench(model=model)
    sim = bench.sim
    sim.panel_set("CH1", volts=2, amps=0.1)
    sim.panel_set("CH2", volts=4, amps=0.3)
    bench.turn_on("CH1", "CH2")
    sim.panel_combine("SERIES")
    if "CH3" in sim.channels:
        bench.send("INSTRUMENT:SELECT CH3")
    bench.send("INSTRUMENT:SELECT CH1")
    assert bench.ask("INSTRUMENT:COMBINE?") == "Series"
    bench.send("INSTRUMENT:SELECT CH1")
    assert bench.ask("INSTRUMENT:SELECT?") == "CH1"
    bench.send("CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0")
    bench.clock.sleep(0.5)
    assert bench.ask("OUTPUT?") == "0"
    assert bench.ask("MEASURE:VOLTAGE? ALL") == ", ".join("0" for _ in sim.channels)
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    assert bench.ask("CHANNEL:OUTPUT?") == "0"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    bench.clock.sleep(6)
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    for name in ("CH1", "CH2"):
        bench.send(f"INSTRUMENT:SELECT {name}")
        assert bench.ask("INSTRUMENT:SELECT?") == name
        assert bench.ask("OUTPUT:ENABLE?") == "1"
        assert float(bench.ask("VOLTAGE?")) == 1
        assert float(bench.ask("CURRENT?")) == 0.1
        assert float(bench.ask("VOLTAGE:LIMIT?")) == 30.1
    if "CH3" in sim.channels:
        assert not sim.channels["CH3"].enabled


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
def test_series_mode_after_each_remote_write_with_master_off(model):
    # 2230-30-1, 2026-12-17 14:01Z. Check immediately, including between
    # the two commands a per-channel stop sends.
    bench = Bench(model=model)
    bench.remote()
    bench.sim.panel_combine("SERIES")
    commands = ["OUTPUT OFF"]
    if "CH3" in bench.sim.channels:
        commands.extend(
            ["INSTRUMENT:SELECT CH3", "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"]
        )
    for command in [
        *commands,
        "INSTRUMENT:SELECT CH1",
        "OUTPUT:ENABLE 1",
        "OUTPUT:TIMER:DELAY 0.1",
        "OUTPUT:TIMER OFF",
        "VOLTAGE 1",
        "CURRENT 0.1",
        "CHANNEL:OUTPUT OFF",
    ]:
        bench.send(command)
        assert bench.ask("INSTRUMENT:COMBINE?") == "Series", command
    bench.send("OUTPUT:ENABLE 0")
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    assert bench.ask("OUTPUT?") == "0"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("channel", ["CH1", "CH2"])
@pytest.mark.parametrize("command", ["CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"])
def test_one_paired_write_never_stops_a_live_pair(model, mode, channel, command):
    # Paired-mode extrapolations. CH2 selection over the wire is still ignored.
    bench = Bench(model=model)
    sim = bench.sim
    sim.panel_set("CH1", volts=2, amps=0.2)
    sim.panel_set_vlimit("CH2", 0.75, True)
    bench.turn_on("CH1", "CH2")
    sim.panel_combine(mode)
    sim.panel_select(channel)
    assert sim.live() == {"CH1", "CH2"}
    bench.send(command)
    assert sim.live() == {"CH1", "CH2"} and sim.master
    if command == "CHANNEL:OUTPUT OFF":
        assert bench.ask("INSTRUMENT:COMBINE?") == mode.title()
        # An intervening query breaks the observed two-write sequence.
        bench.send("OUTPUT:ENABLE 0")
        assert sim.live() == {"CH1", "CH2"} and sim.master
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    ch1, ch2 = sim.channels["CH1"], sim.channels["CH2"]
    assert ch1.enabled and ch2.enabled
    expected = (1, 0.2) if mode == "SERIES" else (2, 0.1)
    assert (ch1.volts, ch1.amps) == expected
    assert (ch2.volts, ch2.amps) == (0.75, ch1.amps) and ch2.vlimit_on
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    # A later independent disable still works.
    bench.send("OUTPUT:ENABLE 0")
    assert bench.ask("OUTPUT:ENABLE?") == "0"


@pytest.mark.parametrize("model", ["2220-30-1", "2230-30-1"])
def test_parallel_pair_gets_no_credit_for_the_series_stop(model):
    bench = Bench(model=model)
    bench.turn_on("CH1", "CH2")
    bench.sim.panel_combine("PARALLEL")
    bench.send("INSTRUMENT:SELECT CH1", "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0")
    assert bench.sim.live() == {"CH1", "CH2"}
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


# Session A, 2230-30-1, 2026-12-17.
def test_series_takes_60_volts_and_refuses_1_6_amps(bench):
    bench.remote("CH1")
    bench.send("INSTRUMENT:COMBINE:SERIES", "VOLTAGE 40")
    assert bench.ask("VOLTAGE?") == "40"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    amps = bench.ask("CURRENT?")
    bench.send("CURRENT 1.6")
    assert bench.ask("CURRENT?") == amps
    assert bench.ask("SYSTEM:ERROR?") == OVERFLOWED


def test_parallel_takes_2_5_amps_and_refuses_31_volts(bench):
    bench.remote("CH1")
    bench.send("INSTRUMENT:COMBINE:PARALLEL", "CURRENT 2.5")
    assert bench.ask("CURRENT?") == "2.5"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    volts = bench.ask("VOLTAGE?")
    bench.send("VOLTAGE 31")
    assert bench.ask("VOLTAGE?") == volts
    assert bench.ask("SYSTEM:ERROR?") == OVERFLOWED


def test_an_active_carrier_cap_refuses_a_series_setpoint_above_it(bench):
    bench.remote("CH1")
    bench.send(
        "INSTRUMENT:COMBINE:SERIES",
        "VOLTAGE 40",
        "VOLTAGE:LIMIT 45",
        "VOLTAGE:LIMIT:STATE ON",
    )
    assert bench.ask("VOLTAGE:LIMIT?") == "45"
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "1"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    bench.send("VOLTAGE 50")
    assert bench.ask("VOLTAGE?") == "40"
    assert bench.ask("SYSTEM:ERROR?") == OVERFLOWED


@pytest.mark.parametrize(
    "mode, first, second, volts, amps, cap",
    [
        ("SERIES", "0.1", "0.1", "7", "0.05", "50.1"),
        ("PARALLEL", "0.2", "0.3", "4", "0.5", "20"),
    ],
)
def test_remote_combine_resets_setpoints_and_restores_unequal_caps(
    bench, mode, first, second, volts, amps, cap
):
    bench.remote("CH2")
    bench.send(
        "VOLTAGE 3",
        f"CURRENT {second}",
        "INSTRUMENT:SELECT CH1",
        "VOLTAGE 2",
        f"CURRENT {first}",
        "VOLTAGE:LIMIT 20",
        f"INSTRUMENT:COMBINE:{mode}",
    )
    assert bench.ask("VOLTAGE:LIMIT?") == cap
    assert (bench.ask("VOLTAGE?"), bench.ask("CURRENT?")) == ("1", "0.1")
    bench.send(f"VOLTAGE {volts}", f"CURRENT {amps}", "INSTRUMENT:COMBINE:OFF")
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["20", "30.1", "6.1"]
    assert bench.per_channel("VOLTAGE:LIMIT:STATE?") == ["0", "0", "0"]
    assert bench.per_channel("VOLTAGE?") == ["1", "1", "1"]
    assert bench.per_channel("CURRENT?") == ["0.1", "0.1", "0.1"]
    bench.send("INSTRUMENT:SELECT CH1", f"INSTRUMENT:COMBINE:{mode}")
    assert (bench.ask("VOLTAGE?"), bench.ask("CURRENT?")) == ("1", "0.1")
    assert bench.ask("VOLTAGE:LIMIT?") == cap
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


def test_track_from_series_splits_the_cap_and_bounds_the_carrier(bench):
    bench.remote("CH1")
    bench.send(
        "VOLTAGE:LIMIT 20",
        "INSTRUMENT:COMBINE:SERIES",
        "VOLTAGE 35",
        "INSTRUMENT:COMBINE:TRACK",
    )
    assert bench.ask("INSTRUMENT:COMBINE?") == "TRACK"
    assert bench.ask("VOLTAGE?") == "30"
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["25.05", "25.05", "6.1"]
    note = entry("Remote combine assumptions:")
    assert "splits a SERIES cap" in note and "bounds CH1" in note
    assert "Beamfind refuses the direct TRACK command" in note


def test_remote_off_restores_unequal_caps_unless_the_series_cap_changed(bench):
    bench.remote("CH1")
    bench.send(
        "VOLTAGE:LIMIT 20", "INSTRUMENT:COMBINE:SERIES", "INSTRUMENT:COMBINE:OFF"
    )
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["20", "30.1", "6.1"]
    bench.send(
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:COMBINE:SERIES",
        "VOLTAGE:LIMIT 45",
        "INSTRUMENT:COMBINE:OFF",
    )
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["22.5", "22.5", "6.1"]


def test_combine_sums_and_halves_cap_values(bench):
    bench.remote()
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["30.1", "30.1", "6.1"]
    bench.send("INSTRUMENT:SELECT CH1", "INSTRUMENT:COMBINE:SERIES")
    assert bench.ask("VOLTAGE:LIMIT?") == "60.2"
    bench.send("INSTRUMENT:COMBINE:OFF")
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["30.1", "30.1", "6.1"]
    bench.send(
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:COMBINE:SERIES",
        "VOLTAGE:LIMIT 45",
        "INSTRUMENT:COMBINE:OFF",
    )
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["22.5", "22.5", "6.1"]
    bench.send("INSTRUMENT:SELECT CH1", "INSTRUMENT:COMBINE:PARALLEL")
    assert bench.ask("VOLTAGE:LIMIT?") == "22.5"
    bench.send("INSTRUMENT:COMBINE:OFF")
    assert bench.per_channel("VOLTAGE:LIMIT?") == ["22.5", "22.5", "6.1"]
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


def test_a_combine_switches_an_active_cap_off_and_enables_ch2(bench):
    bench.remote("CH1")
    bench.send("VOLTAGE:LIMIT:STATE ON")
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "1"
    assert not bench.sim.channels["CH2"].enabled
    bench.send("INSTRUMENT:COMBINE:SERIES")
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "0"  # Guess: protection lost.
    assert bench.sim.channels["CH2"].enabled  # Guess: CH2 can go live.


def test_the_carriers_timer_ends_the_pair_and_keeps_the_mode(bench):
    bench.remote("CH2")
    bench.send(
        "OUTPUT:ENABLE 1",
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:COMBINE:SERIES",
        "VOLTAGE 2",
        "OUTPUT:ENABLE 1",
        "OUTPUT:TIMER:DELAY 10",
        "OUTPUT:TIMER ON",
        "OUTPUT ON",
    )
    assert bench.ask("MEASURE:VOLTAGE? ALL") == "2, 2, 0"
    bench.clock.sleep(10)
    assert bench.ask("OUTPUT?") == "0"
    assert not bench.sim.live()
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    assert bench.ask("INSTRUMENT:COMBINE?") == "Series"


def test_paired_stop_assumptions_cite_the_series_run():
    paired = entry("Live SERIES stop:")
    for fact in (
        "2026-12-17 09:58–09:59Z",
        "CHANNEL:OUTPUT OFF",
        "OUTPUT:ENABLE 0",
        "30.1 V",
        "both enabled",
        "Settled on the bench",
    ):
        assert fact in paired
    assert "Not yet settled" in entry("Paired-mode extrapolations:")
    assert "OUTPUT OFF" in entry("SERIES with the master off:")


@pytest.mark.parametrize(
    "modes", [("SERIES",), ("PARALLEL",), ("TRACK",), ("SERIES", "PARALLEL")]
)
def test_leaving_panel_combine_changes_channel_settings(bench, modes):
    # R69 models the changes seen after the one Series -> Parallel -> NONE run
    # (bench 2026-12-11 16:23:51Z) on the exit edge.
    sim = bench.sim
    sim.panel_set("CH1", volts=1.25, amps=0.2)
    sim.panel_set("CH2", volts=5, amps=0.1)
    # CH3's cap is above its 1 V setpoint, which a cap below would lower.
    for name, cap in zip(CHANNELS, (15, 6, 2), strict=True):
        sim.panel_set_vlimit(name, cap, True)
    for mode in modes:
        sim.panel_combine(mode)
    ch1, ch2, ch3 = (sim.channels[name] for name in CHANNELS)
    assert (ch1.volts, ch1.amps, ch1.vlimit, ch1.vlimit_on) == (1.25, 0.2, 15, True)
    assert (ch2.volts, ch2.amps, ch2.vlimit, ch2.vlimit_on) == (5, 0.1, 6, True)
    assert not ch2.enabled

    sim.transitions.clear()
    sim.panel_combine("NONE")
    assert (ch1.volts, ch1.amps, ch1.vlimit, ch1.vlimit_on) == (1.25, 0.1, 10.5, False)
    assert (ch2.volts, ch2.amps, ch2.vlimit, ch2.vlimit_on) == (1.25, 0.1, 10.5, False)
    assert ch2.enabled
    assert (ch3.volts, ch3.amps, ch3.vlimit, ch3.vlimit_on) == (1, 0.1, 2, True)
    assert not sim.master and not sim.live()
    assert len(sim.transitions) == 7
    assert {transition.origin for transition in sim.transitions} == {"panel"}
    sim.panel_combine("NONE")
    assert len(sim.transitions) == 7


def test_panel_exit_bounds_both_members_after_remote_series(bench):
    # Session A's 40 V is valid on the pair. The panel copies CH1's voltage
    # to CH2 on exit, bounded by the independent rating (a guess).
    bench.remote("CH1")
    bench.send("INSTRUMENT:COMBINE:SERIES", "VOLTAGE 40")
    assert bench.ask("VOLTAGE?") == "40"
    bench.sim.panel_combine("NONE")
    assert bench.ask("INSTRUMENT:COMBINE?") == "NONE"
    assert bench.per_channel("VOLTAGE?")[:2] == ["30", "30"]


def test_save_refused_in_a_combined_mode(bench):
    # User manual p. 9 (its Invalid Operation message): in tracking, series or
    # parallel mode a setup can't be saved to setup memory, and recall is disabled.
    sim = bench.sim
    bench.remote()
    sim.panel_combine("TRACK")
    assert bench.ask("INSTRUMENT:COMBINE?") == "TRACK"
    bench.send("*SAV 1")
    assert sim.setups == {}
    assert sim.errors == ['-221, "Settings conflict"']
    sim.panel_combine("NONE")
    bench.send("OUTPUT:SERIES ON")
    assert bench.ask("INSTRUMENT:COMBINE?") == "Series"
    assert bench.ask("OUTPUT:SERIES?") == "1"
    bench.send("INSTRUMENT:COMBINE:OFF")
    assert sim.combine == "NONE"


def test_rst_restores_the_default_setup(bench):
    # p. 2-23 and p. C-1: VOLT:LIM MAX, VOLT:LIM:STAT OFF, OUTP OFF, VOLT 1 V,
    # CURR 0.1 A, OUTP:TIM:DEL 60, OUTP:TIM OFF.
    sim = bench.sim
    bench.turn_on("CH3")
    bench.send(
        "INSTRUMENT:SELECT CH3",
        "VOLTAGE 5",
        "VOLTAGE:LIMIT 5.5",
        "VOLTAGE:LIMIT:STATE ON",
        "OUTPUT:TIMER ON",
        "*RST",
    )
    ch3 = sim.channels["CH3"]
    assert sim.master is False
    assert (ch3.volts, ch3.amps, ch3.vlimit, ch3.vlimit_on) == (1.0, 0.1, 6.1, False)
    assert (ch3.timer_on, ch3.timer_delay) == (False, 60.0)


def test_up_and_down_step_the_setpoint(bench):
    # p. 2-26 to 2-34: UP and DOWN change the selected channel's level by its STEP.
    sim = bench.sim
    bench.remote("CH1")
    bench.send("VOLTAGE:STEP 0.5", "VOLTAGE:UP", "VOLT:UP", "CURR:STEP 0.05")
    bench.send("CURRENT:DOWN")
    assert sim.channels["CH1"].volts == 2.0
    assert sim.channels["CH1"].amps == 0.05
    assert bench.ask("VOLTAGE:STEP?") == "0.5"


def test_display_text(bench):
    # p. 2-13, 2-14: the text is a quoted string of at most 48 characters;
    # Instruments: DISPLAY:TEXT? → "No Text Data!" with no text set.
    bench.remote()
    bench.send('DISPLAY:TEXT "Hello, bench"')
    assert bench.ask("DISPLAY:TEXT?") == "Hello, bench"
    bench.send("DISP:WIND:TEXT:DATA 'It''s'")
    assert bench.ask("DISPLAY:TEXT?") == "It''s"
    bench.send("DISPLAY:TEXT:CLEAR", "DISPLAY OFF")
    assert bench.ask("DISPLAY:TEXT?") == "No Text Data!"
    assert bench.ask("DISPLAY?") == "0"


def test_display_literal_semicolon_and_doubled_quotes(bench):
    # Bench 2026-12-11 16:21Z, panel and DISPLAY:TEXT? agreed.
    bench.remote()
    bench.send('DISPLAY:TEXT "x;VOLTAGE:STEP 0.002"')
    assert bench.ask("DISPLAY:TEXT?") == "x;VOLTAGE:STEP 0.002"
    assert bench.ask("VOLTAGE:STEP?") == "0.001"
    bench.send('DISPLAY:TEXT "a""b"')
    assert bench.ask("DISPLAY:TEXT?") == 'a""b'


def test_apply_sets_and_selects(bench):
    # p. 2-25: its example APPLY CH1,3V,1A, which sets CH1 to 3 V and 1 A, replaces
    # INST CH1, VOLT 3V and CURR 1A; the catalog spells the node APPLy (APPL worked
    # on the bench).
    sim = bench.sim
    bench.remote()
    bench.send("APPL CH2,3,0.5")
    assert (sim.channels["CH2"].volts, sim.channels["CH2"].amps) == (3.0, 0.5)
    assert sim.selected == "CH2"
    bench.send("SOURCE:APPLY ch3, 2.5 , 1")
    assert (sim.channels["CH3"].volts, sim.channels["CH3"].amps) == (2.5, 1.0)
    assert sim.errors == []


# --- Models ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "volts_max", "amps_max"),
    [
        ("2220-30-1", {"CH1": 30.1, "CH2": 30.1}, {"CH1": 1.5, "CH2": 1.5}),
        ("2220GJ-30-1", {"CH1": 30.1, "CH2": 30.1}, {"CH1": 1.5, "CH2": 1.5}),
        (
            "2230-30-1",
            {"CH1": 30.1, "CH2": 30.1, "CH3": 6.1},
            {"CH1": 1.5, "CH2": 1.5, "CH3": 5.0},
        ),
        (
            "2230G-30-1",
            {"CH1": 30.1, "CH2": 30.1, "CH3": 6.1},
            {"CH1": 1.5, "CH2": 1.5, "CH3": 5.0},
        ),
    ],
)
def test_the_series_gives_the_channels(model, volts_max, amps_max):
    # A 2220 name has CH1 and CH2, a 2230 name CH1 to CH3, each with the ranges the
    # Ranges entry gives (SIM_ASSUMPTIONS).
    sim = Sim2230(model=model)
    assert sim.channel_names == tuple(volts_max)
    assert tuple(sim.channels) == tuple(volts_max)
    assert (sim.volts_max, sim.amps_max) == (volts_max, amps_max)
    assert {ch: state.vlimit for ch, state in sim.channels.items()} == volts_max


@pytest.mark.parametrize("model", ["2231A-30-3", "2280S-32-6", "", "30-1"])
def test_a_model_outside_the_family_is_refused(model):
    with pytest.raises(ValueError, match="2220 or 2230"):
        Sim2230(model=model)


def test_a_2220_has_two_channels():
    # Two-channel models (SIM_ASSUMPTIONS): ALL replies carry two values; CH3 is an
    # argument error, so a setting naming it has no effect, and a query naming it,
    # or a numeric suffix of 3, gets no reply and wedges the sim until a clear.
    bench = Bench(model="2220-30-1")
    sim = bench.sim
    sim.panel_set("CH1", volts=1.25)
    sim.panel_set("CH2", volts=4)
    bench.turn_on("CH1", "CH2")
    assert sim.live() == {"CH1", "CH2"}
    assert bench.ask("MEASURE:VOLTAGE? ALL") == "1.25, 4"
    assert bench.ask("FETCH:VOLTAGE? ALL") == "1.25, 4"
    assert bench.ask("INSTRUMENT:SELECT?") == "CH2"
    bench.send("INSTRUMENT:SELECT CH3")
    assert bench.ask("INSTRUMENT:SELECT?") == "CH2"
    assert bench.ask("SYSTEM:ERROR?") == WRONG_TYPE
    wedges(bench.port(), sim, "MEASURE:VOLTAGE? CH3")
    assert bench.ask("SYSTEM:ERROR?") == WRONG_TYPE
    wedges(bench.port(), sim, "STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?")
    assert bench.ask("SYSTEM:ERROR?") == BAD_SUFFIX
    assert bench.ask("STATUS:OPERATION:INSTRUMENT:ISUMMARY2:CONDITION?") == "9"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    with pytest.raises(ValueError, match="CH3"):
        sim.panel_enable("CH3", True)
    with pytest.raises(ValueError, match="CH3"):
        Sim2230(model="2220-30-1", loads={"CH3": 10.0})
    sim.power_cycle()
    assert sim.live() == set()
    bench.transport = bench.reopen()
    bench.turn_on("CH1")
    assert sim.live() == {"CH1", "CH2"}  # CH2's enable was kept


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize(
    ("model", "volts", "amps"),
    [
        ("2220-30-1", "1.25, 1.25", "0.05, 0.05"),
        ("2230-30-1", "1.25, 1.25, 0", "0.05, 0.05, 0"),
    ],
)
def test_paired_all_reply_follows_the_layout(mode, model, volts, amps):
    # Combined mode readbacks (bench, on the 2230): in series or parallel, ALL
    # repeats CH1 in CH2's slot and a CH2 selection is ignored without error; a
    # 2220's ALL has only those two values (Two-channel models, SIM_ASSUMPTIONS).
    bench = Bench(model=model, loads={"CH1": 25.0})  # 1.25 V: 0.05 A
    sim = bench.sim
    sim.panel_set("CH1", volts=1.25)
    sim.panel_set("CH2", volts=4)
    bench.turn_on("CH1", "CH2")
    sim.panel_combine(mode)
    assert bench.ask("MEASURE:VOLTAGE? ALL") == volts
    assert bench.ask("MEASURE:CURRENT? ALL") == amps
    bench.send("INSTRUMENT:SELECT CH2")
    assert bench.ask("INSTRUMENT:SELECT?") == "CH1"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    wedges(bench.port(), sim, "MEASURE:VOLTAGE? CH2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR


# --- Transitions -------------------------------------------------------------------


def test_transitions_record_origin(bench):
    # Brief: every change to the master, an enable, a setpoint, a cap, a timer setting
    # or a channel's live state is appended, with its origin.
    sim = bench.sim
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    now = bench.clock.now
    assert sim.transitions == [
        Transition(now, "panel", "CH1", "enabled", False, True),
        Transition(now, "panel", None, "master", False, True),
        Transition(now, "panel", "CH1", "live", False, True),
    ]
    sim.transitions.clear()
    bench.remote()
    bench.send("OUTPUT OFF")
    assert sim.transitions == [
        Transition(now, "server", None, "master", True, False),
        Transition(now, "server", "CH1", "live", True, False),
    ]
    sim.transitions.clear()
    bench.send("VOLTAGE 2", "VOLTAGE 2", "CURRENT 0.3", "VOLTAGE:LIMIT 9")
    bench.send("VOLTAGE:LIMIT:STATE ON", "OUTPUT:TIMER:DELAY 7", "OUTPUT:TIMER ON")
    assert [(t.origin, t.field, t.old, t.new) for t in sim.transitions] == [
        ("server", "volts", 1.0, 2.0),  # writing the same value again isn't a change
        ("server", "amps", 0.1, 0.3),
        ("server", "vlimit", 30.1, 9.0),
        ("server", "vlimit_on", False, True),
        ("server", "timer_delay", 60.0, 7.0),
        ("server", "timer_on", False, True),
    ]
    assert {t.channel for t in sim.transitions} == {"CH1"}


def test_panel_actions(bench):
    # Brief: the front panel's actions, each a "panel" transition.
    sim = bench.sim
    sim.panel_select("CH3")
    bench.remote()
    assert bench.ask("INSTRUMENT:SELECT?") == "CH3"
    sim.panel_set("CH3", volts=5, amps=0.3)
    sim.panel_set_vlimit("CH3", 5.5, True)
    sim.panel_enable("CH3", True)
    sim.panel_press_output()
    sim.panel_press_output()
    fields = [(t.origin, t.channel, t.field) for t in sim.transitions]
    assert fields == [
        ("panel", "CH3", "volts"),
        ("panel", "CH3", "amps"),
        ("panel", "CH3", "vlimit"),
        ("panel", "CH3", "vlimit_on"),
        ("panel", "CH3", "enabled"),
        ("panel", None, "master"),
        ("panel", "CH3", "live"),
        ("panel", None, "master"),
        ("panel", "CH3", "live"),
    ]
    with pytest.raises(ValueError):
        sim.panel_combine("SIDEWAYS")


# --- Faults and test controls ------------------------------------------------------


def test_faults(bench):
    # Brief: ignore_next takes the next matching message with no effect and no
    # error; garble_next answers the next matching query "?#!"; error_on_next queues
    # an error after the next matching message, which still takes effect.
    sim = bench.sim
    bench.remote("CH1")
    sim.ignore_next("OUTPUT:ENABLE")
    bench.send("OUTPUT:ENABLE 1")
    assert sim.channels["CH1"].enabled is False
    assert sim.errors == []
    assert "OUTPUT:ENABLE 1" in sim.received
    bench.send("OUTPUT:ENABLE 1")  # only the next one
    assert sim.channels["CH1"].enabled is True
    sim.garble_next("OUTPUT")
    bench.send("OUTPUT ON")  # a set doesn't use it up
    assert bench.ask("OUTPUT?") == "?#!"
    assert bench.ask("OUTPUT?") == "1"
    sim.error_on_next("OUTPUT:TIMER", -200, "Execution error")
    bench.send("OUTPUT:TIMER:DELAY 30")
    assert sim.channels["CH1"].timer_delay == 30.0
    assert sim.errors == [EXECUTION]
    # A control also matches the long form of a short spelling.
    sim.ignore_next("VOLTAGE ")
    bench.send("VOLT 9")
    assert sim.channels["CH1"].volts == 1.0


def test_ignored_query_wedges(bench):
    # Brief: a query taken by ignore_next is never answered, so the next read wedges
    # the sim as an unanswered query does.
    port = bench.port()
    bench.sim.ignore_next("OUTPUT?")
    wedges(port, bench.sim, "OUTPUT?")
    assert bench.sim.errors == []
    assert ask_port(port, "OUTPUT?") == "0"


def test_gone_raises_device_gone_and_keeps_state(bench):
    # Brief and Task 4: while gone is set, every SimKernelPort raises DeviceGone;
    # clearing it is the replug, and the state is kept (ruling R17: a new connection).
    sim = bench.sim
    bench.remote()
    bench.send("VOLTAGE 7")
    old = bench.port()
    sim.handle(b"*IDN?\n")  # a reply the unplug loses
    sim.gone = True
    with pytest.raises(DeviceGone):
        SimKernelPort(sim)
    with pytest.raises(DeviceGone):
        old.write(b"VOLTAGE?\n")
    sim.gone = False
    with pytest.raises(DeviceGone):
        old.write(b"VOLTAGE?\n")  # a port from before the replug stays dead
    assert no_reply(sim)
    bench.transport = bench.reopen()
    assert bench.ask("VOLTAGE?") == "7"
    assert sim.channels["CH1"].volts == 7.0


def test_hold_next_blocks_until_released(bench):
    # Brief: handling the next matching message waits until the event is set.
    sim = bench.sim
    bench.remote()
    sim.panel_enable("CH1", True)
    release = sim.hold_next("OUTPUT ON")
    port = bench.port()
    writer = threading.Thread(target=port.write, args=(b"OUTPUT ON\n",))
    writer.start()
    deadline = time.monotonic() + 5
    while "OUTPUT ON" not in sim.received and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.05)
    assert writer.is_alive()
    assert sim.master is False
    release.set()
    writer.join(5)
    assert not writer.is_alive()
    assert sim.master is True
    assert sim.live() == {"CH1"}


def test_hold_next_goes_on_after_its_limit(bench, monkeypatch):
    # Brief: a hold waits for at most 10 s, then goes on.
    monkeypatch.setattr(keithley2230, "HOLD_LIMIT_S", 0.05)
    bench.remote()
    bench.sim.panel_enable("CH1", True)
    bench.sim.hold_next("OUTPUT ON")
    bench.send("OUTPUT ON")
    assert bench.sim.master is True


def test_controls_set_during_a_hold_skip_the_held_message(bench):
    # Review round 1: a control registered while a message is held applies to the
    # next matching message, not to the one already received.
    sim = bench.sim
    bench.remote()
    sim.panel_enable("CH1", True)
    release = sim.hold_next("OUTPUT ON")
    writer = write_held(bench, "OUTPUT ON")
    sim.ignore_next("OUTPUT")
    sim.error_on_next("OUTPUT", -200, "Execution error")
    release.set()
    writer.join(5)
    assert sim.master is True
    assert sim.errors == []
    bench.send("OUTPUT OFF")  # the ignore takes this one, with no error
    assert sim.master is True
    assert sim.errors == []
    bench.send("OUTPUT ON")  # and the error comes after this one
    assert sim.errors == [EXECUTION]


def test_a_power_cycle_drops_a_held_message(monkeypatch):
    # Ruling R34(b): a power cycle during a hold loses the held message, which then
    # neither stalls nor kills (stall_after, kill_after).
    kills, stalls = [], []
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        if seconds == keithley2230.STALL_S:
            stalls.append(seconds)
        else:
            real_sleep(seconds)

    monkeypatch.setattr(keithley2230.os, "kill", lambda *args: kills.append(args))
    monkeypatch.setattr(keithley2230.time, "sleep", sleep)
    bench = Bench(stall_after="OUTPUT ON", kill_after="OUTPUT ON")
    sim = bench.sim
    bench.remote()
    sim.panel_enable("CH1", True)
    bench.clock.now += SAVE_DELAY_S + 0.5  # the enable saved: only the message is lost
    release = sim.hold_next("OUTPUT ON")
    writer = write_held(bench, "OUTPUT ON")
    sim.power_cycle()
    release.set()
    writer.join(5)
    assert sim.master is False
    assert sim.channels["CH1"].enabled is True
    assert (sim.sent[-1].text, sim.sent[-1].channel) == ("OUTPUT ON", None)
    assert sim.errors == []
    assert kills == []
    bench.transport = bench.reopen()
    bench.send("OUTPUT?")
    assert stalls == []


def test_a_replug_keeps_a_held_message(bench):
    # Ruling R34(b): a USB replug leaves the supply powered with the bytes it had
    # received, so the held message is applied as usual.
    sim = bench.sim
    bench.remote()
    sim.panel_enable("CH1", True)
    release = sim.hold_next("OUTPUT ON")
    writer = write_held(bench, "OUTPUT ON")
    sim.gone = True
    sim.gone = False
    release.set()
    writer.join(5)
    assert sim.master is True
    assert sim.live() == {"CH1"}


def test_stall_after_blocks_the_next_message(monkeypatch):
    # Brief: after a message starting with stall_after, the next handle call sleeps
    # 60 s of real time (Task 22's BEAMFIND_TEST_STALL_AFTER).
    sleeps = []
    monkeypatch.setattr(keithley2230.time, "sleep", sleeps.append)
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic, stall_after="OUTPUT ON")
    sim.handle(b"SYSTEM:REMOTE\n")
    sim.handle(b"OUTPUT ON\n")
    assert sleeps == []
    sim.handle(b"OUTPUT?\n")
    assert sleeps == [60]
    sim.handle(b"OUTPUT?\n")
    assert sleeps == [60]
    assert sim.received == ["SYSTEM:REMOTE", "OUTPUT ON", "OUTPUT?", "OUTPUT?"]


class ProcessDied(Exception):
    """Stop the simulated driver where the process would die."""


def test_kill_after_writes_the_state_then_kills(tmp_path, monkeypatch):
    # Brief: after a message starting with kill_after, the sim writes its state and
    # sends its own process SIGKILL (Task 25).
    state = tmp_path / "sim.json"
    kills = []

    def kill(pid, sig):
        kills.append((pid, sig, json.loads(state.read_text())["received"]))
        raise ProcessDied

    monkeypatch.setattr(keithley2230.os, "kill", kill)
    sim = Sim2230(state_file=state, kill_after="OUTPUT ON")
    sim.handle(b"SYSTEM:REMOTE\n")
    assert kills == []
    with pytest.raises(ProcessDied):
        sim.handle(b"OUTPUT ON\n")
    assert kills == [(os.getpid(), signal.SIGKILL, ["SYSTEM:REMOTE", "OUTPUT ON"])]


def test_kill_after_excludes_a_concurrent_readback(tmp_path, monkeypatch):
    state = tmp_path / "sim.json"
    sim = Sim2230(state_file=state, kill_after="OUTPUT ON")
    at_crash = []

    def try_readback():
        # A different thread must try the reentrant lock. If blocked it would
        # die with the process, so never wait for the simulated crash to return.
        if sim._lock.acquire(blocking=False):
            try:
                sim.handle(b"OUTPUT?\n")
            finally:
                sim._lock.release()

    def kill(pid, sig):
        # Pause just before delivery, giving the reader the entire gap between
        # releasing the lock and sending SIGKILL if there is one.
        with ThreadPoolExecutor(max_workers=1) as reader:
            reader.submit(try_readback).result()
        at_crash.append(json.loads(state.read_text())["received"])
        raise ProcessDied

    monkeypatch.setattr(keithley2230.os, "kill", kill)
    sim.handle(b"SYSTEM:REMOTE\n")
    with pytest.raises(ProcessDied):
        sim.handle(b"OUTPUT ON\n")
    assert at_crash == [["SYSTEM:REMOTE", "OUTPUT ON"]]


def test_kill_after_blocks_readback_if_kill_returns(tmp_path, monkeypatch):
    state = tmp_path / "sim.json"
    sim = Sim2230(state_file=state, kill_after="OUTPUT ON")
    calls = []

    def kill(pid, sig):
        calls.append("kill")

    def pause():
        # A different thread must still be excluded while SIGKILL is pending.
        with ThreadPoolExecutor(max_workers=1) as reader:
            assert not reader.submit(sim._lock.acquire, False).result()
        calls.append("pause")
        if calls.count("pause") == 2:
            raise ProcessDied  # The first wake-up must not resume the driver.

    monkeypatch.setattr(keithley2230.os, "kill", kill)
    monkeypatch.setattr(keithley2230.signal, "pause", pause)
    sim.handle(b"SYSTEM:REMOTE\n")
    try:
        sim.handle(b"OUTPUT ON\n")
        sim.handle(b"OUTPUT?\n")
    except ProcessDied:
        pass
    assert json.loads(state.read_text())["received"] == ["SYSTEM:REMOTE", "OUTPUT ON"]
    assert sim.received == ["SYSTEM:REMOTE", "OUTPUT ON"]
    assert calls == ["kill", "pause", "pause"]


# --- Power and persistence ---------------------------------------------------------


def test_power_cycle_leaves_every_output_off_unless_output_recall(bench):
    # Instruments: with Output Recall off, its factory default and the bench unit's
    # setting, a power cycle brought the 2230-30-1 back with every output off
    # (2026-12-11 16:50Z), so output_recall defaults to False. With it on, outputs
    # that were on came back on (by hand, 2026-12-13; user manual p. 20). Brief:
    # remote off, selection CH1, error queue empty; ruling R17: a power cycle is a
    # new connection. The clock passes SAVE_DELAY_S before each power cycle, so the
    # sim has saved the state it restores (the save delay is the next tests' point).
    sim = bench.sim
    assert sim.output_recall is False
    bench.turn_on("CH1", "CH3")
    assert sim.live() == {"CH1", "CH3"}
    bench.send("INSTRUMENT:SELECT CH2", "BOGUS")
    old = bench.port()
    sim.handle(b"*IDN?\n")
    sim.stalled = True
    bench.clock.now += SAVE_DELAY_S + 0.5
    since = len(sim.transitions)
    sim.power_cycle()
    assert sim.master is False
    assert sim.live() == set()
    assert {t.origin for t in sim.transitions[since:]} == {"power"}
    assert (sim.remote, sim.selected, sim.errors) == (False, "CH1", [])
    assert sim.stalled is False
    assert no_reply(sim)
    with pytest.raises(DeviceGone):
        old.write(b"OUTPUT?\n")
    # SYSTem:POSetup RCL0 keeps the settings, the enables among them.
    assert (sim.channels["CH1"].enabled, sim.channels["CH3"].enabled) == (True, True)
    sim.panel_enable("CH3", False)
    sim.panel_press_output()
    assert sim.live() == {"CH1"}
    sim.output_recall = True  # the bench unit's other setting
    bench.clock.now += SAVE_DELAY_S + 0.5
    since = len(sim.transitions)
    sim.power_cycle()
    assert sim.live() == {"CH1"}
    assert sim.master is True
    assert {t.origin for t in sim.transitions[since:]} == {"power"}
    restored = [t for t in sim.transitions[since:] if t.field == "live" and t.new]
    assert [t.channel for t in restored] == ["CH1"]
    assert sim.gone is False


def test_power_cycle_recall_restarts_the_timer():
    # Instruments, Output Recall on by hand (2026-12-13): a restored output's timer
    # runs, and turned it off 5 s after power-up. Whether its count starts afresh or
    # carries on isn't settled; the sim starts it afresh at power-up, the later of
    # the two deadlines (SIM_ASSUMPTIONS: saved outputs at power-up). CH1 has been
    # live 3 s here, so carrying on would turn it off 2 s after power-up.
    bench = Bench()
    sim = bench.sim
    sim.output_recall = True
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 5", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    bench.clock.now += 3
    sim.power_cycle()
    up = bench.clock.now
    assert sim.live() == {"CH1"}
    assert sim.channels["CH1"].timer_deadline == up + 5
    bench.clock.now = up + 4.9
    assert sim.live() == {"CH1"}
    bench.clock.now = up + 5
    assert sim.live() == set()
    assert sim.master is False  # it was the only live channel
    [expiry] = [t for t in sim.transitions if t.field == "live" and t.t == up + 5]
    assert (expiry.origin, expiry.channel, expiry.new) == ("timer", "CH1", False)


@pytest.mark.parametrize("others", [False, True])
def test_a_channel_its_timer_turned_off_stays_off(others):
    # Instruments, Output Recall on by hand (2026-12-13): an output its timer had
    # turned off came back off, with the master off when it had been the only live
    # channel, and with CH2 and CH3 back on when they had kept the master on. "Stays
    # off" means a turn-off older than SAVE_DELAY_S; a newer one comes back
    # (test_a_turn_off_within_the_save_delay_comes_back).
    bench = Bench()
    sim = bench.sim
    sim.output_recall = True
    bench.remote("CH1")
    bench.send("OUTPUT:TIMER:DELAY 5", "OUTPUT:TIMER ON")
    channels = ("CH1", "CH2", "CH3") if others else ("CH1",)
    bench.turn_on(*channels)
    assert sim.live() == set(channels)
    bench.clock.now += 5
    assert sim.live() == set(channels) - {"CH1"}
    bench.clock.now += SAVE_DELAY_S + 0.5
    sim.power_cycle()
    assert sim.live() == set(channels) - {"CH1"}
    assert sim.master is others
    assert sim.channels["CH1"].enabled is True  # expiry keeps the enable


@pytest.mark.parametrize("ago", [1.0, 2.5])
@pytest.mark.parametrize("by", ["timer", "server", "panel"])
def test_a_turn_off_within_the_save_delay_comes_back(by, ago):
    # Instruments, Output Recall on by hand (2026-12-13): the unit saves its state a
    # second or two late. Switched off straight after CH1's timer fired, it came
    # back with CH1 on; given 1 to 2 s, with CH1 off. The sim saves it SAVE_DELAY_S
    # (2 s) late, the stricter guess, and a remote OUTPUT OFF or the panel's Output
    # key just as late, which the bench hasn't tried (SIM_ASSUMPTIONS: saved outputs
    # at power-up).
    bench = Bench()
    sim = bench.sim
    sim.output_recall = True
    bench.remote("CH1")
    if by == "timer":
        bench.send("OUTPUT:TIMER:DELAY 5", "OUTPUT:TIMER ON")
    bench.turn_on("CH1")
    bench.clock.now += 5
    if by == "server":
        bench.send("OUTPUT OFF")
    elif by == "panel":
        sim.panel_press_output()
    assert sim.live() == set()
    off = [t for t in sim.transitions if t.field == "live" and not t.new]
    assert [(t.origin, t.channel) for t in off] == [(by, "CH1")]
    bench.clock.now += ago
    sim.power_cycle()
    comes_back = ago < SAVE_DELAY_S
    assert sim.live() == ({"CH1"} if comes_back else set())
    assert sim.master is comes_back
    if comes_back and by == "timer":
        # Restored, its timer counts afresh from power-up.
        assert sim.channels["CH1"].timer_deadline == bench.clock.now + 5


@pytest.mark.parametrize("recall", [False, True])
@pytest.mark.parametrize("by", ["master", "enable"])
def test_a_turn_on_within_the_save_delay_comes_back(by, recall):
    # The bench hasn't tried turning an output on just before a power loss. With
    # Output Recall on, the sim brings back each channel live at any moment of the
    # SAVE_DELAY_S before it, so CH1, switched on 1 s before, comes back on, its
    # timer counting afresh: the stricter guess (SIM_ASSUMPTIONS: saved outputs at
    # power-up). With Output Recall off, every output comes up off, as settled
    # (2026-12-11 16:50Z), and the enables are as saved 2 s before.
    bench = Bench()
    sim = bench.sim
    sim.output_recall = recall
    if by == "master":
        bench.remote("CH1")
        bench.send("OUTPUT:ENABLE 1")
    else:
        bench.turn_on("CH2")
    bench.send("INSTRUMENT:SELECT CH1", "VOLTAGE 5")
    bench.send("OUTPUT:TIMER:DELAY 5", "OUTPUT:TIMER ON")
    bench.clock.now += 10
    if by == "master":
        bench.send("OUTPUT ON")
    else:
        bench.send("INSTRUMENT:SELECT CH1", "OUTPUT:ENABLE 1")
    assert "CH1" in sim.live()
    bench.clock.now += 1
    since = len(sim.transitions)
    sim.power_cycle()
    back = {"CH1", "CH2"} if by == "enable" else {"CH1"}
    assert sim.live() == (back if recall else set())
    assert sim.master is recall
    ch1 = sim.channels["CH1"]
    assert ch1.volts == 5
    if recall:
        assert ch1.timer_deadline == bench.clock.now + 5
        on = [t for t in sim.transitions[since:] if t.field == "live" and t.new]
        assert {(t.origin, t.channel) for t in on} == {("power", ch) for ch in back}
    else:
        assert ch1.enabled is (by == "master")


def test_a_channel_live_at_neither_end_of_the_save_delay_stays_off():
    # With Output Recall on, the master comes back with the channels live at any
    # moment of the SAVE_DELAY_S before the power loss and no others. Here the
    # master was off 2 s before the power loss and went on within those 2 s, so the
    # other channels' enables come back as they were when it went on: CH2, disabled
    # before the master went on, was never live, and comes back off.
    bench = Bench()
    sim = bench.sim
    sim.output_recall = True
    bench.remote()
    for ch in ("CH1", "CH2"):
        bench.send(f"INSTRUMENT:SELECT {ch}", "OUTPUT:ENABLE 1")
    bench.clock.now += 10
    bench.send("INSTRUMENT:SELECT CH2", "OUTPUT:ENABLE 0", "OUTPUT ON")
    assert sim.live() == {"CH1"}
    bench.clock.now += 1
    sim.power_cycle()
    assert sim.live() == {"CH1"}
    assert sim.master is True
    assert sim.channels["CH2"].enabled is False


@pytest.mark.parametrize("recall", [False, True])
@pytest.mark.parametrize("off_by", ["server", "timer"])
def test_a_channel_live_only_within_the_save_delay_comes_back(off_by, recall):
    # The bench timed the save lag by hand at 1 to 2 s, so the state saved may be the
    # one at any moment of the last SAVE_DELAY_S. With Output Recall on, the sim
    # brings back a channel live at any moment of them, the stricter guess
    # (SIM_ASSUMPTIONS: saved outputs at power-up): CH1, on 1.5 s before the power
    # loss and off 0.5 s before, or on 1.8 s before with a 1 s timer, comes back on,
    # a restored timer counting afresh. With it off, every output comes up off, as
    # settled (2026-12-11 16:50Z).
    bench = Bench()
    sim = bench.sim
    sim.output_recall = recall
    bench.remote("CH1")
    bench.send("VOLTAGE 5", "OUTPUT:ENABLE 1")
    if off_by == "timer":
        bench.send("OUTPUT:TIMER:DELAY 1", "OUTPUT:TIMER ON")
    bench.clock.now += 10
    loss = bench.clock.now + (1.8 if off_by == "timer" else 1.5)
    bench.send("OUTPUT ON")
    assert sim.live() == {"CH1"}
    if off_by == "server":
        bench.clock.now = loss - 0.5
        bench.send("OUTPUT OFF")
    bench.clock.now = loss
    assert sim.live() == set()
    assert sim.master is False
    since = len(sim.transitions)
    sim.power_cycle()
    assert sim.live() == ({"CH1"} if recall else set())
    assert sim.master is recall
    assert sim.channels["CH1"].volts == 5
    if recall:
        on = [t for t in sim.transitions[since:] if t.field == "live" and t.new]
        assert [(t.origin, t.channel) for t in on] == [("power", "CH1")]
        if off_by == "timer":
            assert sim.channels["CH1"].timer_deadline == loss + 1


@pytest.mark.parametrize("ago", [1.0, 2.5])
@pytest.mark.parametrize("recall", [False, True])
def test_settings_changed_within_the_save_delay_come_back_as_saved(recall, ago):
    # The bench showed the save delay for the outputs only; the sim applies it to the
    # setpoints, caps, enables and timer arming too, the stricter guess, since a
    # change made just before the power loss, a tightened cap among them, can then
    # be lost (SIM_ASSUMPTIONS: saved settings at power-up).
    bench = Bench()
    sim = bench.sim
    sim.output_recall = recall
    bench.remote("CH1")
    bench.send("VOLTAGE 5", "VOLTAGE:LIMIT 10", "VOLTAGE:LIMIT:STATE ON")
    bench.turn_on("CH1")
    bench.clock.now += 10
    bench.send("INSTRUMENT:SELECT CH1", "VOLTAGE:LIMIT 6", "VOLTAGE 4")
    assert (sim.channels["CH1"].vlimit, sim.channels["CH1"].volts) == (6, 4)
    bench.clock.now += ago
    since = len(sim.transitions)
    sim.power_cycle()
    kept = ago > SAVE_DELAY_S
    ch1 = sim.channels["CH1"]
    assert (ch1.vlimit, ch1.vlimit_on) == ((6, True) if kept else (10, True))
    assert ch1.volts == (4 if kept else 5)
    assert sim.live() == ({"CH1"} if recall else set())
    if recall:
        assert sim.measured("CH1")[0] == ch1.volts
    restored = [t for t in sim.transitions[since:] if t.field in ("vlimit", "volts")]
    assert {t.origin for t in restored} == ({"power"} if restored else set())
    assert bool(restored) is not kept


@pytest.mark.parametrize("recall", [False, True])
def test_a_second_power_cycle_keeps_what_the_first_lost(recall):
    # A unit that has just powered up has saved what it restored, so a second power
    # cycle within SAVE_DELAY_S of the first brings back that, never a change the
    # first power loss had already lost (SIM_ASSUMPTIONS: saved settings at
    # power-up).
    bench = Bench()
    sim = bench.sim
    sim.output_recall = recall
    bench.remote("CH1")
    bench.send("VOLTAGE:LIMIT 10", "VOLTAGE:LIMIT:STATE ON")
    bench.turn_on("CH1")
    bench.clock.now += 10
    bench.send("INSTRUMENT:SELECT CH1", "VOLTAGE:LIMIT 6")  # lost by the first
    bench.clock.now += 1
    sim.power_cycle()
    assert sim.channels["CH1"].vlimit == 10
    assert sim.live() == ({"CH1"} if recall else set())
    bench.clock.now += 1.5  # the lost change is now older than SAVE_DELAY_S
    sim.power_cycle()
    assert sim.channels["CH1"].vlimit == 10
    assert sim.live() == ({"CH1"} if recall else set())


def test_rcl0_power_cycle_preserves_armed_settings(bench):
    # Bench 2026-12-11 16:50Z: arming and caps survive, running timers do not. The
    # clock passes SAVE_DELAY_S first, so the sim has saved them.
    bench.remote("CH1")
    bench.send(
        "VOLTAGE 2",
        "CURRENT 0.3",
        "VOLTAGE:LIMIT 3",
        "VOLTAGE:LIMIT:STATE ON",
        "OUTPUT:TIMER:DELAY 120",
        "OUTPUT:TIMER ON",
    )
    bench.turn_on("CH1")
    bench.clock.now += SAVE_DELAY_S + 0.5
    bench.sim.power_cycle()
    bench.transport = bench.reopen()
    assert bench.ask("OUTPUT?") == "0"
    assert bench.ask("CHANNEL:OUTPUT?") == "0"
    assert bench.ask("OUTPUT:ENABLE?") == "1"
    assert bench.ask("VOLTAGE?") == "2"
    assert bench.ask("CURRENT?") == "0.3"
    assert bench.ask("VOLTAGE:LIMIT?") == "3"
    assert bench.ask("VOLTAGE:LIMIT:STATE?") == "1"
    assert bench.ask("OUTPUT:TIMER?") == "1"
    assert bench.ask("OUTPUT:TIMER:DELAY?") == "120"
    assert bench.sim.channels["CH1"].timer_deadline is None


def test_power_cycle_with_posetup_rst_restores_the_default_setup(bench):
    # p. 2-47: with SYSTem:POSetup RST, a power cycle brings the supply up in its
    # default setup (p. C-1). The clock passes SAVE_DELAY_S first, so the 9 V is
    # saved and RST is what resets it.
    sim = bench.sim
    bench.remote("CH2")
    bench.send("VOLTAGE 9", "SYSTEM:POSETUP RST")
    assert bench.ask("SYSTEM:POSETUP?") == "RST"
    bench.clock.now += SAVE_DELAY_S + 0.5
    sim.power_cycle()
    assert sim.channels["CH2"].volts == 1.0
    assert sim.posetup == "RST"


def test_posetup_rst_with_output_recall_restores_outputs_at_the_default_setup():
    # With POSetup RST and Output Recall on together, which the bench hasn't tried,
    # the sim resets the settings to the default setup (p. C-1) and then brings back
    # each channel live in the last SAVE_DELAY_S, enabled: CH2 comes back on at 1 V,
    # its cap and its timer off, the stricter guess (SIM_ASSUMPTIONS: saved outputs
    # at power-up). CH1, never enabled, stays off.
    bench = Bench()
    sim = bench.sim
    sim.output_recall = True
    bench.remote("CH2")
    bench.send("VOLTAGE 9", "VOLTAGE:LIMIT 10", "VOLTAGE:LIMIT:STATE ON")
    bench.send("OUTPUT:TIMER:DELAY 5", "OUTPUT:TIMER ON", "SYSTEM:POSETUP RST")
    bench.turn_on("CH2")
    bench.clock.now += 3  # inside CH2's 5 s
    sim.power_cycle()
    assert sim.posetup == "RST"
    assert sim.live() == {"CH2"}
    assert sim.master is True
    ch2 = sim.channels["CH2"]
    assert (ch2.volts, ch2.amps) == (1.0, 0.1)
    assert (ch2.vlimit, ch2.vlimit_on) == (sim.volts_max["CH2"], False)
    assert (ch2.timer_on, ch2.timer_delay, ch2.timer_deadline) == (False, 60.0, None)
    assert sim.measured("CH2")[0] == 1.0
    assert sim.channels["CH1"].enabled is False


def test_state_file_survives_a_new_instance(tmp_path):
    # Brief: the state is loaded from the file at construction and written to it
    # after every handled message, so a test can kill the process and keep the
    # instrument (Task 25).
    state = tmp_path / "sim.json"
    clock = FakeClock()
    first = Sim2230(clock=clock.monotonic, state_file=state)
    for text in ("SYSTEM:REMOTE", "INSTRUMENT:SELECT CH2", "VOLTAGE 7"):
        first.handle(text.encode("ascii") + b"\n")
    first.panel_enable("CH2", True)
    first.handle(b"OUTPUT ON\n")
    first.handle(b"*SAV 2\n")
    first.handle(b"OUTP:PON?\n")
    saved = json.loads(state.read_text())
    assert saved["received"][-1] == "OUTP:PON?"
    second = Sim2230(clock=clock.monotonic, state_file=state)
    assert second.channels["CH2"].volts == 7.0
    assert second.live() == {"CH2"}
    assert (second.remote, second.selected) == (True, "CH2")
    assert second.setups == first.setups
    assert 2 in second.setups
    assert second.received == first.received
    assert second.pon_received == ["OUTP:PON?"]
    assert second.errors == [INVALID]
    assert second.transitions == first.transitions
    second.handle(b"VOLTAGE 8\n")
    third = Sim2230(clock=clock.monotonic, state_file=state)
    assert third.channels["CH2"].volts == 8.0


def saved_above_cap(tmp_path, clock, **ch3) -> Path:
    """A state file such as the simulator before 2026-12-15 could leave: CH3 off,
    its 2 V cap on, with ``ch3``'s fields over a fresh sim's."""
    state = tmp_path / "sim.json"
    Sim2230(clock=clock.monotonic, state_file=state).handle(b"*CLS\n")
    saved = json.loads(state.read_text())
    saved["channels"]["CH3"] |= {"vlimit": 2.0, "vlimit_on": True} | ch3
    state.write_text(json.dumps(saved))
    return state


def test_a_state_file_from_the_old_simulator_keeps_the_cap_rule(tmp_path):
    # Sol's review of Task 5b: a state file the simulator saved before the bench
    # check of 2026-12-15 (CH3 off at 3 V, under an active 2 V cap) reopens with
    # the setpoint lowered to the cap, as the bench showed.
    old = Path(__file__).resolve().parents[1] / "fixtures"
    state = tmp_path / "supply.json"
    shutil.copyfile(old / "sim-state-cap-below-setpoint.json", state)
    sim = Sim2230(clock=lambda: 1000, state_file=state)
    ch3 = sim.channels["CH3"]
    assert not sim.live()
    assert (ch3.vlimit, ch3.vlimit_on, ch3.volts) == (2.0, True, 2.0)


@pytest.mark.parametrize(("vlimit_on", "volts"), [(True, 2.0), (False, 3.0)])
def test_a_saved_setpoint_above_an_active_cap_is_lowered_on_load(
    tmp_path, vlimit_on, volts
):
    # The old simulator let an off channel keep a setpoint above its active cap,
    # which the bench disproved (2026-12-15): a state file it saved is brought in
    # line on load (Sol's review of Task 5b). A cap that is off keeps its setpoint.
    clock = FakeClock()
    state = saved_above_cap(tmp_path, clock, volts=3.0, vlimit_on=vlimit_on)
    sim = Sim2230(clock=clock.monotonic, state_file=state)
    ch3 = sim.channels["CH3"]
    assert (ch3.vlimit, ch3.vlimit_on, ch3.volts) == (2.0, vlimit_on, volts)
    assert not sim.live()


def test_a_power_cycle_never_restores_a_setpoint_above_an_active_cap(tmp_path):
    # An old state file's history can hold a setpoint above an active cap within the
    # 2 s a power cycle restores from: the restored setpoint is lowered to the cap.
    clock = FakeClock()
    state = saved_above_cap(tmp_path, clock, volts=1.0)
    saved = json.loads(state.read_text())
    saved["transitions"].append(
        {
            "t": clock.now - 0.5,
            "origin": "server",
            "channel": "CH3",
            "field": "volts",
            "old": 3.0,
            "new": 1.0,
        }
    )
    state.write_text(json.dumps(saved))
    sim = Sim2230(clock=clock.monotonic, state_file=state)
    sim.power_cycle()
    ch3 = sim.channels["CH3"]
    assert (ch3.vlimit, ch3.vlimit_on, ch3.volts) == (2.0, True, 2.0)


@pytest.mark.parametrize(
    "saved",
    [
        {"version": 1},  # an old file, from before the queued replies were saved
        {"version": 2},  # keys missing
        {"version": 3},  # keys missing
        {"version": 4},  # keys missing
        {"version": 5},  # a newer file than this sim knows
        ["not", "a", "state"],
    ],
)
def test_a_wrong_state_file_is_refused(tmp_path, saved):
    # Review round 2: a file of another version, or one missing keys, raises
    # ValueError naming the file, not KeyError; fix round 1 (Sol 3): and saying
    # how to start afresh.
    state = tmp_path / "sim.json"
    state.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="sim.json") as caught:
        Sim2230(state_file=state)
    assert "remove it" in str(caught.value) and "fresh" in str(caught.value)


V2_STATE = Path(__file__).with_name("sim-state-v2.json")


def test_a_version_2_state_file_still_loads(tmp_path):
    """Fix round 1 (Sol 3): `--simulate --sim-state` reopens the state an earlier
    sim wrote (version 2; sim-state-v2.json is one, written by 6659dfc's sim: CH1
    live since 1000 with its 60 s timer, read at 1010). It goes through both
    migrations, to version 3 and on to version 4, and loads as a 2230-30-1 on
    1.15-1.03, the only model that sim played. Its live channel's count starts at
    its recorded live edge, so its deadline stands, and a delay written now moves
    it as the bench's model says; the channels that weren't live have no count."""
    v2 = json.loads(V2_STATE.read_text())
    assert keithley2230._from_version_2(v2)["version"] == 3  # the chain's first step
    state = tmp_path / "sim.json"
    state.write_text(V2_STATE.read_text())
    clock = FakeClock(1010.0)
    sim = Sim2230(clock=clock.monotonic, state_file=state)
    assert (sim.model, sim.firmware) == ("2230-30-1", "1.15-1.03")
    assert tuple(sim.channels) == CHANNELS
    counts = {
        ch: (s.live_since, s.timer_start, s.timer_deadline)
        for ch, s in sim.channels.items()
    }
    assert counts == {
        "CH1": (1000.0, 1000.0, 1060.0),
        "CH2": (None, None, None),
        "CH3": (None, None, None),
    }
    assert sim.live() == {"CH1"}
    sim.handle(b"OUTPUT:TIMER:DELAY 30\n")  # CH1 is selected, in remote
    assert sim.channels["CH1"].timer_deadline == 1030.0
    clock.now = 1030.0
    assert sim.live() == set()
    saved = json.loads(state.read_text())  # saved as the new version
    assert (saved["version"], saved["model"], saved["firmware"]) == (
        4,
        "2230-30-1",
        "1.15-1.03",
    )


V3_STATE = Path(__file__).with_name("sim-state-v3.json")


def test_a_version_3_state_file_loads_as_the_2230(tmp_path):
    """0.1.0's sim wrote version 3 (sim-state-v3.json is one, written by 0.1.0's
    sim: CH1 live since 2000 with its 60 s timer, and CH3 live at 5 V with its
    timer off, read at 2010). It loads as a 2230-30-1 on 1.15-1.03, the only model
    0.1.0 played, with its three channels as they were, and is saved again as
    version 4. A sim built as a 2220 refuses it, and leaves it as it was."""
    state = tmp_path / "sim.json"
    state.write_text(V3_STATE.read_text())
    clock = FakeClock(2010.0)
    with pytest.raises(ValueError, match="2230-30-1") as caught:
        Sim2230(clock=clock.monotonic, state_file=state, model="2220-30-1")
    assert "2220-30-1" in str(caught.value)
    assert state.read_text() == V3_STATE.read_text()

    sim = Sim2230(clock=clock.monotonic, state_file=state)
    assert (sim.model, sim.firmware) == ("2230-30-1", "1.15-1.03")
    assert tuple(sim.channels) == CHANNELS
    assert sim.live() == {"CH1", "CH3"}
    ch1, ch3 = sim.channels["CH1"], sim.channels["CH3"]
    assert (ch1.live_since, ch1.timer_start, ch1.timer_deadline) == (
        2000.0,
        2000.0,
        2060.0,
    )
    assert (ch3.volts, ch3.live_since, ch3.timer_deadline) == (5.0, 2000.0, None)
    sim.handle(b"FETCH:VOLTAGE? ALL\n")
    assert sim.next_transfer(1024) == (b"1, 0, 5\n", True)
    saved = json.loads(state.read_text())
    assert (saved["version"], saved["model"], saved["firmware"]) == (
        4,
        "2230-30-1",
        "1.15-1.03",
    )
    assert Sim2230(clock=clock.monotonic, state_file=state).live() == {"CH1", "CH3"}


@pytest.mark.parametrize(
    ("saved_by", "loaded_as"),
    [
        ("2230-30-1", "2220-30-1"),
        ("2220-30-1", "2230-30-1"),
        ("2230-30-1", "2230G-30-1"),  # the same channels, but another model
        ("2220G-30-1", "2220-30-1"),
    ],
)
def test_a_state_file_for_another_model_is_refused(tmp_path, saved_by, loaded_as):
    # A state file is one simulated instrument's: a sim built as another model
    # refuses it, naming both, and says how to start afresh.
    state = tmp_path / "sim.json"
    Sim2230(model=saved_by, state_file=state).handle(b"SYSTEM:REMOTE\n")
    with pytest.raises(ValueError, match="sim.json") as caught:
        Sim2230(model=loaded_as, state_file=state)
    message = str(caught.value)
    assert saved_by in message and loaded_as in message
    assert "remove it" in message and "fresh" in message


def test_a_state_file_for_other_firmware_is_refused(tmp_path):
    # Nor does a sim built with another firmware string take it.
    state = tmp_path / "sim.json"
    Sim2230(firmware="1.15-1.03", state_file=state).handle(b"SYSTEM:REMOTE\n")
    with pytest.raises(ValueError, match="sim.json") as caught:
        Sim2230(firmware="1.16-1.04", state_file=state)
    message = str(caught.value)
    assert "1.15-1.03" in message and "1.16-1.04" in message


def test_state_file_keeps_a_wedge_and_queued_replies(tmp_path):
    # Review round 1: across a daemon restart the instrument keeps its state (only the
    # server restarted), so a wedge and the replies it has queued survive.
    state = tmp_path / "sim.json"
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic, state_file=state)

    def reloaded() -> Sim2230:
        return Sim2230(clock=clock.monotonic, state_file=state)

    port = SimKernelPort(sim, clock.monotonic, sleep=clock.sleep)
    port.write(b"*OPT?\n")
    with pytest.raises(TimeoutError):
        port.read(1024)
    assert reloaded().stalled
    port.clear()
    assert not reloaded().stalled
    assert len(reloaded().clear_log) == 1
    sim.handle(b"*IDN?\n")
    second = reloaded()
    assert second.next_transfer(1024)[0].startswith(b"Keithley")
    assert no_reply(reloaded())  # reading it is saved too


# Each SIM_ASSUMPTIONS entry, by its opening words, and the bench runs that settled it,
# as its "Settled on the bench (...)" names them (None: not yet settled). Plan 1's Task
# 30 experiments settled all but the readings entry, which Task 29's commissioning
# run settled.
SETTLED_BY = {
    "Local mode:": "2026-12-11 16:17Z",
    "Other local forms:": None,
    "Cap writes in local mode:": "2026-12-15, fw 1.15-1.03",
    "Every OUTPut:PON form": None,
    "CHANnel:OUTPut and OUTPut:ENABle": None,
    "A channel is live": "2026-12-11 16:29Z and 17:50Z",
    "A disabled channel's timer": "2026-12-11 17:50Z",
    "Live-edge timer start:": None,
    "Timer expiry:": "2026-12-11 16:29Z and 17:50Z",
    "Rearming after expiry:": None,
    "The sim's panel Output key": None,
    "A live channel's timer counts": (
        "2026-12-11 16:29Z and 2026-12-12 12:57Z to 13:07Z"
    ),
    "A channel that went live with its timer off": None,
    "Caps on a channel that is off:": "2026-12-15, fw 1.15-1.03",
    "Caps beyond that check:": None,
    "Ranges:": None,
    "Only plain NRf numbers": None,
    "Argument errors:": None,
    "Also unrecognised": None,
    "Not modelled": None,
    "A reply queues behind": None,
    "READ_STB fails": None,
    "Status:": None,
    "*SAV and *RCL": None,
    "APPLy selects": None,
    "Combined mode readbacks:": "2026-12-11 16:23:51Z and 2026-12-12 13:14:40Z",
    "Live SERIES stop:": "2026-12-17 09:58–09:59Z",
    "SERIES with the master off:": "2026-12-17 14:01Z",
    "Remote combine commands:": "2026-12-17 14:01Z",
    "Combined setpoints:": "2026-12-17 14:01Z",
    "Cap values across a remote combine:": "2026-12-17 14:01Z",
    "Live SERIES timer:": "2026-12-17 14:01Z",
    "Remote combine setpoints and caps:": "2026-12-19",
    "Remote combine assumptions:": None,
    "Paired-mode extrapolations:": None,
    "Leaving combined mode at the panel:": None,
    "The front panel's actions": None,
    "A replug keeps": None,
    "Power-on output:": "2026-12-11 16:50Z and 2026-12-13",
    "Saved outputs at power-up:": None,
    "Saved settings at power-up:": None,
    "A new sim:": None,
    "Readings are exact": "2026-12-09, 2026-12-10 and 2026-12-11",
    "The USBTMC clear keeps": None,
    "A USBTMC clear leaves live outputs": "2026-12-11 16:45Z, 16:46Z and 16:50Z",
    "Single-quoted display text:": None,
    "Two-channel models:": None,
    "Other models and firmware:": None,
    "Clears on other firmware:": None,
}


def test_readme_counts_simulator_behaviors_and_mutations():
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    total = len(SIM_ASSUMPTIONS)
    settled = sum("Settled on the bench" in a for a in SIM_ASSUMPTIONS)
    assert f"lists {total} behaviors" in readme
    assert f"settled {settled} and {total - settled} are still assumptions" in readme
    scope = tek_mso2000.SIM_ASSUMPTIONS
    checked = sum("Settled on the bench" in a for a in scope)
    assert (
        f"scope simulator lists {len(scope)} behaviors, {checked} settled"
        f" and {len(scope) - checked} still assumptions"
    ) in readme
    assert f"applies {len(MUTANTS)} mutations" in readme


def test_sim_assumptions_name_what_settles_them():
    # Brief: SIM_ASSUMPTIONS lists each behaviour the bench hasn't settled, and
    # which task settles it. The entries are public text, so they name nothing
    # INTERNAL: each says once whether the bench has settled it, and a settled one
    # names the dated bench runs that did, as SETTLED_BY has them.
    found = {}
    for assumption in SIM_ASSUMPTIONS:
        keys = [key for key in SETTLED_BY if assumption.startswith(key)]
        assert len(keys) == 1, assumption
        settled = re.findall(r"Settled on the bench \(([^)]*)\)\.", assumption)
        assert assumption.count("Settled on the bench") == len(settled), assumption
        unsettled = assumption.count("Not yet settled")
        assert len(settled) + unsettled == 1, assumption
        assert not INTERNAL.search(assumption), assumption
        assert keys[0] not in found, assumption  # each opening once
        found[keys[0]] = settled[0] if settled else None
    assert found == SETTLED_BY


def entry(opening: str) -> str:
    [found] = [a for a in SIM_ASSUMPTIONS if a.startswith(opening)]
    return found


def test_power_on_output_cites_the_bench():
    # What the bench settled keeps the Power-on output entry: every output off with
    # Output Recall off (2026-12-11 16:50Z), and with it on, by hand (2026-12-13),
    # the outputs restored, a restored output's timer running and an output its
    # timer turned off staying off, the state saved 1 to 2 s late. What the sim
    # guesses goes in the entries after it, each not yet settled: the save delay's
    # 2 s, the stricter figure, an output live at any moment of it coming back, its
    # cap and timer arming from before it, and the restored timer counting afresh;
    # and the settings saved just as late, with the enables' two exceptions.
    power_on = entry("Power-on output:")
    assert "2026-12-11 16:50Z" in power_on and "every output comes up off" in power_on
    assert "2026-12-13" in power_on and "Output Recall" in power_on
    for seen in ("come back on", "timer runs", "its timer had turned off stays off"):
        assert seen in power_on, seen
    assert "by hand" in power_on and "1 to 2 s" in power_on
    outputs = entry("Saved outputs at power-up:")
    assert "2 s" in outputs and "stricter guess" in outputs
    assert "afresh" in outputs
    assert "looser" not in outputs and "either 2 s before" not in outputs
    assert "live at any moment of those 2 s" in outputs
    assert "live at no moment of them stays off" in outputs
    assert "cap and timer arming" in outputs and "no single save" in outputs
    assert "POSetup RST" in outputs
    assert outputs.endswith("Not yet settled on the bench.")
    settings = entry("Saved settings at power-up:")
    assert "2 s before the power loss" in settings and "stricter guess" in settings
    for setting in ("setpoints", "caps", "enables", "timer arming", "tightened cap"):
        assert setting in settings, setting
    assert "a channel restored live is enabled" in settings
    assert "first moment of those 2 s the master was on" in settings
    assert settings.endswith("Not yet settled on the bench.")


def test_through_the_server_transport_a_wedge_is_ambiguous(bench):
    # Task 4: the transport treats an unanswered read as ambiguous, and the sim is
    # wedged until a clear. The sim extrapolates -200 to *OPT? from the 16:17Z
    # catalog matrix. The bench saw an empty queue after *OPT? on 2026-12-09,
    # when the mode was unrecorded.
    bench.send("*OPT?")
    with pytest.raises(AmbiguousIO):
        bench.transport.receive(LINE, bench.clock.monotonic() + 5)
    assert bench.sim.stalled
    bench.transport.clear(bench.clock.monotonic() + 5)
    assert bench.ask("SYSTEM:ERROR?") == EXECUTION


# --- The Menu key (Task 31) -----------------------------------------------------------


def test_menu_leaves_remote_and_nothing_else(tmp_path):
    # Instruments: "It ignores every setting until it's put in remote mode" (bench
    # run 1), and the owner's test of 2026-12-11: "pressing Menu returns it to local".
    path = tmp_path / "sim.json"
    bench = Bench(state_file=path)
    bench.turn_on("CH1")  # SYSTEM:REMOTE through the port, then CH1 live
    assert bench.sim.remote is True
    before = json.loads(path.read_text())
    transitions = list(bench.sim.transitions)
    bench.sim.press_menu()
    assert bench.sim.remote is False
    assert bench.sim.transitions == transitions  # no transition
    assert bench.sim.live() == {"CH1"}
    # Saved, and nothing but the mode changed.
    assert json.loads(path.read_text()) == before | {"remote": False}
    bench.sim.press_menu()  # in local mode it changes nothing
    assert json.loads(path.read_text()) == before | {"remote": False}
    assert bench.sim.transitions == transitions


def test_takeover_check_reads_the_mode(bench):
    # Instruments, bench run 1: "In local mode each setting, INST:SEL included, fails
    # with -200,"Execution error" in the error queue and nothing else"; Task 30's
    # local queries: SYSTEM:ERROR? and INSTRUMENT:SELECT? answer in local mode.
    bench.remote("CH1")
    bench.send("INSTRUMENT:SELECT CH2")
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR  # in remote: taken
    assert bench.sim.selected == "CH2"
    bench.sim.press_menu()  # the owner's Menu test, 2026-12-11
    bench.send("INSTRUMENT:SELECT CH1")
    assert bench.ask("SYSTEM:ERROR?") == EXECUTION  # in local: refused
    assert bench.sim.selected == "CH2"
    assert bench.ask("INSTRUMENT:SELECT?") == "CH2"
    assert bench.ask("SYSTEM:ERROR?") == NO_ERROR
    assert not bench.sim.stalled
