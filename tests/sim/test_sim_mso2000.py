"""SimMSO2000, the simulated Tektronix MSO/DPO2000 scope.

Each test cites where its behaviour comes from:
- "bench 2026-12-13 HH:MMZ": a run of the 2026-12-13 bench session, by the time its
  experiment started (docs/Instruments.md, the scope's 2026-12-13 entries; the
  reports are in the git-ignored research/bench-results/);
- "bench 2026-12-09": the earlier exploration runs (Instruments);
- "p. 2-108": the programmer manual (077-0738-00), for what the bench hasn't shown.
  Those behaviours are also in SIM_ASSUMPTIONS, marked not yet settled.

The sim is reached as the server reaches the real scope: through a SimKernelPort
that waits on the same fake clock, or a SimKernelPort with no sleep where a test
needs a read to time out at once.
"""

import ast
import inspect
import itertools
import json
import math
import os
import re
import signal
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from conftest import ASSUMPTIONS, INTERNAL, FakeClock, sim_assumptions

from beamfind.sim import tek_mso2000
from beamfind.sim._tek_mso2000_screen import COLOURS, DIVISION, HIGH, TOP
from beamfind.sim._tek_mso2000_wire import COMMON, TABLE
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import (
    Signal,
    SimEvent,
    SimMSO2000,
    SimNotModelled,
    simulator,
)
from beamfind.transports.base import DeviceGone
from beamfind.transports.usbtmc import EOM

SIM_ASSUMPTIONS = sim_assumptions("tek_mso2000")

NO_EVENTS = '0,"No events to report - queue empty"'
POWER_ON = '401,"Power on"'
BENCH = Path(__file__).resolve().parents[2] / "research" / "bench-results"
# A USB identity as Beamfind's re-authorization would pass it.
USB = {"usb_path": "1-8.1", "vid": "0699", "pid": "03a4", "serial": "C000000"}


class Scope:
    """A SimMSO2000 on a fake clock, through a simulated port that waits as the
    kernel's does. Headers are off unless ``headers_off=False``."""

    def __init__(self, headers_off: bool = True, **kwargs) -> None:
        self.clock = FakeClock()
        self.sim = SimMSO2000(clock=self.clock.monotonic, **kwargs)
        self.port = self.reopen()
        if headers_off:
            self.send("HEADER OFF")

    def reopen(self) -> SimKernelPort:
        self.port = SimKernelPort(
            self.sim, clock=self.clock.monotonic, sleep=self.clock.sleep
        )
        return self.port

    def send(self, text: str) -> None:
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

    def events(self) -> tuple[str, str]:
        """*ESR? then ALLEV?, as the bench script and the driver read them."""
        return self.ask("*ESR?"), self.ask("ALLEV?")

    def idle(self) -> bool:
        """Nothing is queued for the host, ready or coming."""
        return self.sim.next_transfer(65536) is None and not self.sim.reply_pending()


@pytest.fixture
def scope() -> Scope:
    return Scope()


def kinds(sim: SimMSO2000, kind: str) -> list[SimEvent]:
    return [event for event in sim.log if event.kind == kind]


# --- Identity -------------------------------------------------------------------


def test_identity_defaults_to_the_bench_scope_with_a_placeholder_serial(scope):
    # Bench 2026-12-13 12:52Z: the reply ends with a space before its LF.
    assert scope.ask("*IDN?") == "TEKTRONIX,MSO2024B,C000000,CF:91.1CT FV:v1.56 "


def test_identity_comes_from_the_arguments():
    scope = Scope(model="DPO2012B", firmware="v1.20", serial="C000000", channels=2)
    scope.events()
    assert scope.ask("*IDN?") == "TEKTRONIX,DPO2012B,C000000,CF:91.1CT FV:v1.20 "
    # The family's x01x models are 100 MHz scopes, so that is full bandwidth.
    assert scope.ask("CH1:BANdwidth?") == "100.0000E+6"
    scope.send("SELect:CH3 ON")  # a 2-channel model has no CH3
    assert scope.idle()
    assert scope.events() == ("32", '113,"Undefined header; SELect:CH3"')


@pytest.mark.parametrize(
    ("model", "bandwidth"),
    [
        ("MSO2004B", "70.0000E+6"),
        ("DPO2014", "100.0000E+6"),
        ("MSO2024", "200.0000E+6"),
    ],
)
def test_full_bandwidth_follows_the_model_number(model, bandwidth):
    assert Scope(model=model).ask("CH1:BANdwidth?") == bandwidth


# --- Headers, spellings and recognition -----------------------------------------


def test_replies_carry_a_header_until_header_off():
    # The bench always sent HEADer OFF first, so a new sim starts with headers on
    # (SIM_ASSUMPTIONS); a headed reply is in the short form the learn string uses.
    scope = Scope(headers_off=False)
    assert scope.ask("SELect:CH1?") == ":SEL:CH1 0"
    assert scope.ask("*IDN?").startswith("TEKTRONIX,")  # common commands: never
    assert scope.ask("*ESR?") == "128"
    assert scope.ask("ALLEv?") == f":ALLE {POWER_ON}"
    scope.send("HEADer OFF")
    assert scope.ask("SELect:CH1?") == "0"
    assert scope.ask("HEADer?") == "0"  # bench 2026-12-13 12:52Z
    scope.send("HEAD 1")
    assert scope.ask("HEADER?") == ":HEAD 1"
    scope.send("HEADER 0")
    assert scope.ask("HEADer?") == "0"


# Bench 2026-12-13 12:52Z, the passive read: each query as the bench script spelt it,
# and the scope's reply. The sim starts in the state the scope was found in, except
# that it is stopped with no record (SIM_ASSUMPTIONS).
FOUND = {
    "LOCk?": "NON",
    "ACQuire:MODe?": "SAM",
    "ACQuire:NUMAVg?": "16",
    "ACQuire:STOPAfter?": "RUNST",
    "HORizontal:SCAle?": "40.0000E-3",
    "HORizontal:RECOrdlength?": "125000",
    "HORizontal:DELay:MODe?": "1",
    "HORizontal:DELay:TIMe?": "0.0E+0",
    "TRIGger:A:TYPe?": "EDG",
    "TRIGger:A:MODe?": "AUTO",
    "TRIGger:A:EDGE:SOUrce?": "LINE",
    "TRIGger:A:EDGE:SLOpe?": "RIS",
    "TRIGger:A:HOLDoff:TIMe?": "20.0000E-9",
    "SELect:CH1?": "0",
    "CH1:SCAle?": "500.0000E-3",
    "CH1:OFFSet?": "0.0E+0",
    "CH1:COUPling?": "DC",
    "CH1:BANdwidth?": "200.0000E+6",
    "CH1:PRObe:GAIN?": "1.0000",
    "CH1:PRObe:ID:TYPE?": '"No Probe Detected"',
    "TRIGger:A:LEVel:CH1?": "0.0E+0",
    "SELect:CH2?": "0",
    "CH2:SCAle?": "2.0000E-3",
    "CH2:COUPling?": "AC",
    "CH2:BANdwidth?": "20.0000E+6",
    "SELect:CH3?": "0",
    "CH3:SCAle?": "2.0000",
    "TRIGger:A:LEVel:CH3?": "1.4400",
    "SELect:CH4?": "1",
    "CH4:SCAle?": "5.0000",
    "TRIGger:A:LEVel:CH4?": "200.0000E-3",
    "DATa:SOUrce?": "CH4",
    "DATa:COMPosition:AVAILable?": "COMPOSITE_YT,COMPOSITE_ENV",
    "DATa:COMPosition?": "COMPOSITE_YT",
    "DATa:RESOlution?": "FULL",
    "DATa:ENCdg?": "RIB",
    "DATa:WIDth?": "1",
    "DATa:STARt?": "1",
    "DATa:STOP?": "1250000",
    "WFMOutpre:RECOrdlength?": "125000",
    "WFMOutpre:FILTERFreq?": "200000000",
    # Bench 2026-12-13 13:33Z.
    "SAVe:IMAGe:FILEFormat?": "PNG",
    "HARDCopy:INKSaver?": "1",
}


@pytest.mark.parametrize(("query", "reply"), FOUND.items())
def test_a_new_sim_answers_as_the_bench_scope_did(scope, query, reply):
    assert scope.ask(query) == reply


@pytest.mark.parametrize(
    ("command", "query", "reply"),
    [
        # Each set as the bench script spelt it; the reply in the scope's short form
        # (bench 2026-12-13: SEQ, AVE and FALL were sent; their replies follow the
        # short words the bench read, SAM, RUNST and RIS).
        ("ACQuire:STATE RUN", "ACQuire:STATE?", "1"),
        ("ACQuire:STATE STOP", "ACQuire:STATE?", "0"),
        ("ACQuire:MODe AVErage", "ACQuire:MODe?", "AVE"),
        ("ACQuire:NUMAVg 4", "ACQuire:NUMAVg?", "4"),
        ("ACQuire:STOPAfter SEQuence", "ACQuire:STOPAfter?", "SEQ"),
        ("TRIGger:A:EDGE:SLOpe FALL", "TRIGger:A:EDGE:SLOpe?", "FALL"),
        ("TRIGger:A:MODe NORMal", "TRIGger:A:MODe?", "NORM"),
        ("TRIGger:A:EDGE:SOUrce CH1", "TRIGger:A:EDGE:SOUrce?", "CH1"),
        ("TRIGger:A:LEVel:CH1 4.5", "TRIGger:A:LEVel:CH1?", "2.4600"),
        ("SELect:CH1 ON", "SELect:CH1?", "1"),
        ("HORizontal:DELay:MODe OFF", "HORizontal:DELay:MODe?", "0"),
        ("HORizontal:SCAle 1.000000E-03", "HORizontal:SCAle?", "1.0000E-3"),
        ("CH1:SCAle 1.000000E+00", "CH1:SCAle?", "1.0000"),
        ("CH1:BANdwidth TWEnty", "CH1:BANdwidth?", "20.0000E+6"),
        ("CH2:BANdwidth FULl", "CH2:BANdwidth?", "200.0000E+6"),
        ("CH1:COUPling AC", "CH1:COUPling?", "AC"),
        ("DATa:ENCdg RIBinary", "DATa:ENCdg?", "RIB"),
        ("DATa:WIDth 2", "DATa:WIDth?", "2"),
        ("DATa:STOP 125000", "DATa:STOP?", "125000"),
        ("HARDCopy:INKSaver OFF", "HARDCopy:INKSaver?", "0"),
        ("SAVe:IMAGe:FILEFormat BMP", "SAVe:IMAGe:FILEFormat?", "BMP"),
    ],
)
def test_settings_read_back_in_the_scopes_spellings(scope, command, query, reply):
    scope.events()
    scope.send(command)
    assert scope.ask(query) == reply
    assert scope.events() == ("0", NO_EVENTS)


def test_record_length_reads_the_actual_length(scope):
    # Bench 2026-12-13: 100000 nominal read 125000 at 40 ms/div (12:52Z) and 1 ms/div,
    # 1000000 read 1250000 at 1 ms/div (13:06Z), and a 10 us/div record had 100000
    # points (12:55Z, the force run's WFMOutpre:WFId?).
    assert scope.ask("HORizontal:RECOrdlength?") == "125000"
    scope.send("HORizontal:SCAle 1.000000E-03")
    scope.send("HORizontal:RECOrdlength 1000000")
    assert scope.ask("HORizontal:RECOrdlength?") == "1250000"
    scope.send("HORizontal:RECOrdlength 100000")
    scope.send("HORizontal:SCAle 1.0E-5")
    assert scope.ask("HORizontal:RECOrdlength?") == "100000"


def test_each_header_in_its_short_or_long_form_and_no_other(scope):
    scope.events()
    for query in (
        "HOR:RECO?",
        "HORIZONTAL:RECORDLENGTH?",
        "horizontal:recordlength?",
        ":HORizontal:RECOrdlength?",
    ):
        assert scope.ask(query) == "125000", query
    # A misspelt header, or one between the two forms, isn't recognised: no reply,
    # and event 113 (SIM_ASSUMPTIONS).
    for query in ("HORizontal:RECOrdlengt?", "HORIZ:RECO?", "HOR:RECORD?"):
        scope.send(query)
        assert scope.idle(), query
        esr, allev = scope.events()
        assert esr == "32" and allev.startswith("113,"), (query, allev)


def test_a_set_of_a_query_only_header_is_not_allowed(scope):
    scope.events()
    scope.send("ACQuire:NUMACq 5")
    assert scope.events() == (
        "32",
        '100,"Command error; Command not allowed; ACQuire:NUMACq "',
    )


def test_settings_round_as_the_manual_says(scope):
    # p. 2-108: the scale keeps three significant digits (truncated); the bench saw
    # 5 V/div as the most at 1x (2026-12-09). Time/div steps 1, 2, 4.
    scope.send("CH1:SCAle 1.2345")
    assert scope.ask("CH1:SCAle?") == "1.2300"
    scope.send("CH4:SCAle 10")
    assert scope.ask("CH4:SCAle?") == "5.0000"
    scope.send("HORizontal:SCAle 3.0E-3")
    assert scope.ask("HORizontal:SCAle?") == "4.0000E-3"


def test_lock_reads_and_unlock_releases(scope):
    scope.events()
    assert scope.ask("LOCk?") == "NON"  # bench 2026-12-13 12:52Z
    scope.sim.lock = "ALL"  # as another controller's LOCk ALL would leave it
    assert scope.ask("LOCk?") == "ALL"
    scope.send("UNLock ALL")
    assert scope.ask("LOCk?") == "NON"
    assert scope.events() == ("0", NO_EVENTS)


def test_lock_all_and_lock_none_set_the_lock(scope):
    # The set form takes ALL or NONe (SIM_ASSUMPTIONS, the panel lock); the bench has
    # read only NON.
    scope.events()
    scope.send("LOCk ALL")
    assert scope.ask("LOCk?") == "ALL"
    scope.send("LOCK NONE")
    assert scope.ask("LOCk?") == "NON"
    scope.send("LOC ALL")
    scope.send("LOCk NON")
    assert scope.ask("LOCk?") == "NON"
    assert scope.events() == ("0", NO_EVENTS)
    scope.send("LOCk SOME")
    assert scope.events() == ("32", '141,"Invalid enumeration; LOCk"')


def test_the_simulator_defines_each_method_once():
    # A second def of a name silently replaces the first: the acquisition's own
    # _start once replaced the DATa:STARt? handler. Property setters reuse their
    # getter's name, and are the only exception.
    module = Path(tek_mso2000.__file__).read_text()
    [cls] = [
        node
        for node in ast.parse(module).body
        if isinstance(node, ast.ClassDef) and node.name == "SimMSO2000"
    ]
    names = [
        node.name
        for node in cls.body
        if isinstance(node, ast.FunctionDef)
        and not any(
            isinstance(d, ast.Attribute) and d.attr == "setter"
            for d in node.decorator_list
        )
    ]
    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)


def test_every_handler_in_the_command_tables_is_a_method():
    # A handler names a SimMSO2000 method; a name that resolves to an attribute
    # instead (the lock's mutex once shadowed _lock) breaks only at run time.
    commands = [*COMMON.values(), *TABLE]
    names = {
        handler[0]
        for command in commands
        for handler in (command.set, command.query)
        if handler is not None
    }
    assert names
    sim = SimMSO2000()  # on an instance, where an attribute would shadow a method
    for name in sorted(names):
        assert inspect.ismethod(getattr(sim, name, None)), name


@pytest.mark.parametrize("sign", [-1, 1])
def test_trigger_level_tracks_the_source_scale_and_restore(scope, sign):
    # Bench 2026-12-19. Negative half steps use the same rounding guess.
    scope.port.set_timeout(30000)
    scope.send("TRIG:A:EDGE:SOU CH1")
    for scale, level, expected in [(0.1, 2.5, 0.492), (1, 0.5, 0.52), (5, 1.4, 1.4)]:
        scope.send(f"CH1:SCA {scale};:TRIG:A:LEV:CH1 {sign * level}")
        assert float(scope.ask("TRIG:A:LEV:CH1?")) == sign * expected
    learn = scope.ask("SET?")
    scope.send("CH1:SCA 2")
    assert float(scope.ask("TRIG:A:LEV:CH1?")) == sign * 1.44
    scope.send(learn)
    assert float(scope.ask("TRIG:A:LEV:CH1?")) == sign * 1.4


def test_trigger_limits_follow_screen_centre(scope):
    # Guess from p. 2-102. Centre is 1 V minus two 0.1 V divisions.
    scope.send("CH1:SCA 0.1;OFFS 1;POS 2;:TRIG:A:LEV:CH1 10")
    assert float(scope.ask("TRIG:A:LEV:CH1?")) == 1.292
    scope.send("TRIG:A:LEV:CH1 -10")
    assert float(scope.ask("TRIG:A:LEV:CH1?")) == 0.308


@pytest.mark.parametrize(
    "offset,position,low,high",
    [
        (0.001, 0, -0.488, 0.492),
        (-0.001, 0, -0.492, 0.488),
        (0, 0.01, -0.492, 0.488),
        (0, -0.01, -0.488, 0.492),
    ],
)
def test_shifted_trigger_limits_stay_on_grid_when_rewritten(
    scope, offset, position, low, high
):
    scope.send(f"CH1:SCA 0.1;OFFS {offset};POS {position}")
    for requested, limit in [(10, high), (-10, low)]:
        scope.send(f"TRIG:A:LEV:CH1 {requested}")
        edge = scope.ask("TRIG:A:LEV:CH1?")
        scope.send(f"TRIG:A:LEV:CH1 {edge}")
        assert float(edge) == float(scope.ask("TRIG:A:LEV:CH1?")) == limit


# --- Events ---------------------------------------------------------------------


def test_power_on_event_then_an_empty_queue(scope):
    # Bench 2026-12-13 12:52Z: *ESR? 128 and ALLEv? 401 at the start, then empty.
    assert scope.events() == ("128", POWER_ON)
    assert scope.events() == ("0", NO_EVENTS)


def test_allev_returns_what_esr_has_summarized(scope):
    # p. 3-5 (the bench always read *ESR? first): events after the last *ESR? wait
    # for the next one.
    scope.events()
    scope.send("NOT:A:HEADER")
    assert scope.ask("ALLEv?") == '1,"No events to report - new events pending *ESR?"'
    assert scope.ask("*ESR?") == "32"
    assert scope.ask("ALLEv?") == '113,"Undefined header; NOT:A:HEADER"'
    assert scope.ask("ALLEv?") == NO_EVENTS


@pytest.mark.parametrize("ready", [0, 64, 128])
def test_event_overflow_counts_pending_and_ready_together(scope, ready):
    # Prog p. 3-4. Read the two parts separately if *ESR? split them.
    scope.events()
    for i in range(140):
        if i == ready:
            scope.ask("*ESR?")
        scope.send(f"BAD{i}")
    parts = [scope.ask("ALLEv?")] if ready else []
    if ready < 128:
        parts.append(scope.events()[1])
    expected = [f'113,"Undefined header; BAD{i}"' for i in range(127)]
    assert ",".join(parts) == ",".join([*expected, '350,"Queue Overflow"'])
    assert scope.events()[1] == NO_EVENTS
    scope.send("BAD")
    assert scope.events()[1] == '113,"Undefined header; BAD"'


def test_a_new_message_interrupts_an_unread_reply(scope):
    # Bench 2026-12-13 13:13Z (and a SET? read in one transfer, 2026-12-09): the
    # unread part of a reply is dropped, and event 410 queued.
    scope.events()
    scope.send("*IDN?")
    scope.send("HEADer?")
    assert scope.read() == b"0\n"
    assert scope.events() == ("4", '410,"Query INTERRUPTED"')


# --- Setups ---------------------------------------------------------------------


def resolve(learn: str) -> list[str]:
    """Each unit's full header path, by Tek's rule: a header without a leading
    colon continues the previous one's path; ``*RST`` has none of its own."""
    paths, prefix = [], []
    for unit in learn.split(";"):
        header = unit.split(" ", 1)[0]
        if header.startswith("*"):
            paths.append(":" + header)
            continue
        if header.startswith(":"):
            words = header[1:].split(":")
        else:
            words = prefix + header.split(":")
        prefix = words[:-1]
        paths.append(":" + ":".join(words))
    return paths


def test_set_is_a_short_form_learn_string(scope):
    # Bench 2026-12-13 13:06Z: it starts *RST;:ACQ:STOPA ...;STATE ...;, in short
    # form, carries :HEAD, :LOC and :ALI, and takes 2.9 to 3.21 s (the sim takes
    # the slowest, rounded up).
    start = scope.clock.monotonic()
    learn = scope.ask("SET?")
    assert scope.clock.monotonic() - start >= 3.22
    assert learn.startswith("*RST;:ACQ:STOPA RUNST;STATE 0;MOD SAM;NUME INFI;NUMAV 16;")
    paths = resolve(learn)
    assert {":HEAD", ":LOC", ":ALI", ":ACQ:STATE"} <= set(paths)
    assert ";:HEAD 0;:LOC NON;" in learn and ";:ALI 0;" in learn
    assert ";:CH3:POS -2.0000;:CH4:POS -60.0000E-3;:CH1:SCA " in learn
    assert ":SET" not in learn


def test_a_headed_set_query_is_not_modelled(scope):
    # The bench read SET? only with headers off (SIM_ASSUMPTIONS).
    scope.send("HEADER ON")
    with pytest.raises(SimNotModelled, match="SET"):
        scope.send("SET?")


@pytest.mark.skipif(not BENCH.is_dir(), reason="research/bench-results/ is absent")
def test_the_learn_strings_headers_are_the_bench_scopes():
    report = json.loads((BENCH / "scope-bench-2026-12-12.json").read_text())
    bench_headers = report["experiments"]["learn_string"]["read_stopped"]["headers"]
    paths = resolve(Scope().ask("SET?"))
    assert set(paths) <= set(bench_headers)
    # Their order decides what clips: a channel's gain comes before its offset.
    channels = [path for path in paths if path.startswith(":CH")]
    assert channels == [path for path in bench_headers if path in set(channels)]


LABELS = [f":CH{n}:LAB" for n in (1, 2, 3, 4)]


def test_the_learn_string_carries_the_labels_after_the_scales(scope):
    # Bench 2026-12-12 (SET?'s headers in order): the four channels' labels come
    # after the channels' scales and before :TRIG:A:MOD, in double quotes (bench
    # 2026-12-13: :CH1:LAB ""), a quote inside one doubled as CH<x>:LABel takes it.
    scope.send('CH1:LAB "Vout 1?";:CH2:LAB "say ""hi"""')
    learn = scope.ask("SET?")
    paths = resolve(learn)
    at = [paths.index(label) for label in LABELS]
    assert at == list(range(at[0], at[0] + 4))
    assert paths[at[0] - 1] == ":CH4:YUN" and paths[at[-1] + 1] == ":TRIG:A:MOD"
    assert ':CH1:LAB "Vout 1?";:CH2:LAB "say ""hi""";:CH3:LAB "";:CH4:LAB "";' in learn
    assert paths.count(":CH1:LAB") == 1


@pytest.mark.skipif(not BENCH.is_dir(), reason="research/bench-results/ is absent")
def test_the_learn_strings_labels_sit_where_the_bench_scopes_do():
    # Each label has the same headers of the sim's before it as the bench's has.
    report = json.loads((BENCH / "scope-bench-2026-12-12.json").read_text())
    bench = report["experiments"]["learn_string"]["read_stopped"]["headers"]
    paths = resolve(Scope().ask("SET?"))
    shared = [path for path in bench if path in set(paths)]
    for label in LABELS:
        assert set(shared[: shared.index(label)]) == set(paths[: paths.index(label)])


def test_a_labelled_setup_comes_back_with_its_labels(scope):
    scope.send('CH1:LAB "Vout 1?";:CH3:LAB "a;b"')
    learn = scope.ask("SET?")
    scope.send('CH1:LAB "CLK 2?";:CH3:LAB ""')
    scope.send(learn)
    scope.port.set_timeout(30000)
    assert scope.ask("CH1:LAB?") == '"Vout 1?"'
    assert scope.ask("CH3:LAB?") == '"a;b"'


def moved_labels(learn: str, where: str, label: str = "Vout") -> str:
    """The learn string with labels of its own (CH1's ``label``, the others empty)
    put ``where``: the bench's place, first after *RST, between the offsets and
    the positions, last, or nowhere."""
    units = [u for u in split_units(learn) if not re.match(r":CH\d:LAB ", u)]
    labels = [f':CH1:LAB "{label}"'] + [f':CH{n}:LAB ""' for n in (2, 3, 4)]
    at = {
        "bench": units.index(next(u for u in units if u.startswith(":TRIG:A:MOD"))),
        "first": 1,
        "between": units.index(next(u for u in units if u.startswith(":CH1:POS"))),
        "last": len(units),
    }
    if where == "none":
        return ";".join(units)
    return ";".join(units[: at[where]] + labels + units[at[where] :])


def split_units(learn: str) -> list[str]:
    """The message's units, a ; inside double quotes kept."""
    return re.findall(r'(?:[^;"]|"(?:[^"]|"")*")+', learn)


WHERE = ["bench", "first", "between", "last", "none"]


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("offset", [1, 2, 25])
def test_a_saved_offset_clips_at_the_reset_scale_wherever_labels_sit(
    scope, where, offset
):
    # CH2 at 1 V/div takes an offset up to 25 V (Prog 2-102, 2-105), the reset
    # input scale only 1 V. OFFS comes before SCA (bench 2026-12-19 and 2026-12-22).
    scope.send(f"CH2:SCA 1;OFFS {offset}")
    text = moved_labels(scope.ask("SET?"), where)
    scope.send("*RST")
    scope.port.set_timeout(30000)
    scope.events()
    scope.send(text)
    ch = scope.sim.channels["CH2"]
    assert scope.events() == ("0", NO_EVENTS)
    assert (ch.scale, ch.offset) == (1, 1)
    assert scope.sim.channels["CH1"].label == ("" if where == "none" else "Vout")


@pytest.mark.parametrize(
    "where",
    [
        "between",  # Labels interrupt the saved settings just after the offsets.
        "none",  # The damaged offset still clips when labels are absent.
    ],
)
def test_a_saved_offset_clips_without_an_event_wherever_labels_sit(scope, where):
    # CH1 at 200 mV/div takes an offset of 1 V at most (Prog 2-102, 2-105).
    scope.send("CH1:SCA 0.2;OFFS 1")
    learn = scope.ask("SET?")
    assert ":CH1:OFFS 1.0000;" in learn
    text = moved_labels(learn.replace(":CH1:OFFS 1.0000;", ":CH1:OFFS 2;"), where)
    scope.port.set_timeout(30000)
    scope.events()
    scope.send(text)
    assert scope.events() == ("0", NO_EVENTS)
    assert scope.sim.channels["CH1"].offset == 1


@pytest.mark.parametrize(
    "byte",
    [
        "\x00",  # Lowest byte.
        "\t",  # Tab inside the quotes.
        "\n",  # Embedded line break before the message terminator.
        "\x7f",  # First byte above printable ASCII.
        "\x80",  # First non-ASCII byte.
        "é",  # Printable Latin-1 outside ASCII.
    ],
)
def test_a_label_holding_a_byte_outside_printable_ascii_is_refused(scope, byte):
    # The bench never set a label: the stricter guess refuses any byte outside
    # printable ASCII, with 151, leaving the label and dropping the units after it.
    scope.send('CH1:LAB "keep"')
    scope.events()
    scope.send(f'CH1:LAB "x{byte}y";:CH2:SCA 1')
    code, events = scope.events()
    assert code != "0" and events.startswith('151,"Invalid string data; ')
    assert scope.sim.channels["CH1"].label == "keep"
    assert scope.sim.channels["CH2"].scale != 1


@pytest.mark.parametrize(
    "label",
    [
        " ",  # First printable byte.
        "~",  # Last printable byte.
        "a;b",  # A quoted semicolon stays in the label.
        "",  # Empty string with both quotes present.
    ],
)
def test_a_printable_label_is_taken(scope, label):
    scope.events()
    scope.send(f'CH1:LAB "{label}"')
    assert scope.events() == ("0", NO_EVENTS)
    assert scope.ask("CH1:LAB?") == f'"{label}"'


LABEL_ERRORS = [
    ("CH1:LAB", 109),  # Missing argument.
    ('CH1:LAB "a","b"', 108),  # Second string on a write.
    ('CH1:LAB? "x"', 108),  # Argument on a query.
    ("CH1:LAB Vout", 104),  # Bare word.
    ("CH1:LAB 'Vout'", 104),  # Single quotes.
    ('CH1:LAB "a\x01"', 151),  # Control byte in a quoted string.
]


@pytest.mark.parametrize(("command", "code"), LABEL_ERRORS)
def test_a_malformed_label_queues_the_code_the_assumptions_give(scope, command, code):
    scope.events()
    scope.send(command)
    assert scope.events()[1].startswith(f"{code},")
    entry = next(a for a in SIM_ASSUMPTIONS if a.startswith("Labels:"))
    assert re.search(rf"\b{code}\b", entry), code


def test_the_labels_entry_names_what_would_settle_it():
    entry = next(a for a in SIM_ASSUMPTIONS if a.startswith("Labels:"))
    for point in ("*RST", "outside printable ASCII", "offset", "To settle"):
        assert point in entry, point


def test_learn_string_with_a_leading_set_is_refused_whole(scope):
    # Bench 2026-12-13 13:06Z: event 100, ESR 32, nothing applied, and the scope
    # answers at once.
    scope.events()
    learn = scope.ask("SET?")
    scope.send("CH1:SCAle 2.0")
    scope.send(":SET " + learn)
    start = scope.clock.monotonic()
    assert scope.ask("*IDN?").startswith("TEKTRONIX,")
    assert scope.clock.monotonic() == start
    assert scope.ask("CH1:SCAle?") == "2.0000"
    assert scope.events() == (
        "32",
        '100,"Command error; Command not allowed; :SET "',
    )


def test_restore_applies_then_answers_nothing_for_10_74_s_and_keeps_the_record(scope):
    # Bench 2026-12-13 13:30Z: a learn string carrying STATE 0, sent back as read,
    # leaves the scope stopped with the same record, count and settings, with no
    # events; nothing answers for 10.4 to 10.7 s (the sim takes the slowest the
    # bench saw, 10.74 s, bench 2026-12-13 13:06Z). The lock released by its
    # :LOC NON is the sim's (SIM_ASSUMPTIONS, the panel lock): the bench's scope
    # was never locked before a restore.
    scope.events()
    record = scope.sim.acquire()
    numacq = scope.ask("ACQuire:NUMACq?")
    learn = scope.ask("SET?")
    scope.send("CH1:SCAle 2.0")
    scope.sim.lock = "ALL"
    scope.send(learn)
    scope.port.set_timeout(30000)
    start = scope.clock.monotonic()
    assert scope.ask("*IDN?").startswith("TEKTRONIX,")
    assert scope.clock.monotonic() - start == pytest.approx(10.74, abs=0.02)
    assert scope.ask("CH1:SCAle?") == "500.0000E-3"
    assert scope.ask("LOCk?") == "NON"
    assert scope.ask("ACQuire:STATE?") == "0"
    assert scope.ask("ACQuire:NUMACq?") == numacq
    assert scope.sim.record is record
    assert scope.events() == ("0", NO_EVENTS)


def test_a_restore_into_running_takes_the_setup_it_restores(scope):
    # The learn string carries STATE 1 just after its *RST, before the settings it
    # restores. A run begun there would take the *RST's Auto at 40 ms/div and roll;
    # it begins once the whole string has applied, so a scope saved running in
    # Normal at 1 ms/div on the line comes back triggering that way (bench
    # 2026-12-13 13:06Z: one saved while running came back running and
    # triggering).
    setup(scope, source="LINE")
    scope.send("ACQuire:STOPAfter RUNSTop")
    run(scope)
    scope.clock.sleep(3.0)
    assert int(scope.ask("ACQuire:NUMACq?")) >= 6
    learn = scope.ask("SET?")
    assert ";STATE 1;" in learn and ":TRIG:A:MOD NORM;" in learn
    scope.send(learn)
    restore = scope.clock.monotonic()
    scope.port.set_timeout(30000)
    assert scope.ask("*IDN?").startswith("TEKTRONIX,")  # after the silence
    scope.clock.sleep(4.0)
    after = [e.detail for e in kinds(scope.sim, "acquisition") if e.t > restore]
    assert len(after) >= 6
    assert not any(d["untriggered"] for d in after)
    assert scope.ask("TRIGger:STATE?") != "AUTO"
    assert int(scope.ask("ACQuire:NUMACq?")) >= 6
    assert kinds(scope.sim, "run")[-1].detail["restart"] is True


def test_a_restore_that_stops_cuts_the_record_where_its_state_0_is(scope):
    # Only a restore's STATE 1 waits for the rest of it. STATE 0 stops the scope
    # where it stands in the string, so the record cut short there carries the
    # settings it was being acquired with, not the ones the string goes on to set.
    setup(scope)
    scope.send("CH1:SCAle 1.0")
    learn = scope.ask("SET?").removeprefix("*RST;")
    assert ";STATE 0;" in learn
    scope.send("CH1:SCAle 2.0")
    run(scope)
    scope.clock.sleep(2.0)
    scope.send(learn)
    record = scope.sim.record
    assert not record.complete and record.settings["CH1"].scale == 2.0
    assert scope.sim.channels["CH1"].scale == 1.0
    assert not scope.sim.running


def test_a_held_run_doesnt_outlive_a_message_that_fails(scope):
    # A restore's RUN waits for the end of its message. When the sim can't finish
    # the message (here a headed SET?, which it doesn't model), the RUN is never
    # applied, and the next message doesn't apply it either.
    with pytest.raises(SimNotModelled):
        scope.send("*RST;:ACQuire:STATE RUN;:HEADer 1;SET?")
    assert not scope.sim.running
    scope.send("HEADer OFF")
    assert not scope.sim.running
    assert not kinds(scope.sim, "run")


def test_a_restore_cancels_a_zeroing_still_to_come(scope):
    # Bench 2026-12-13 13:30Z: CH1's V/div was changed 0.08 s before the restore was
    # sent, and NUMACq still read 1 after it.
    setup(scope)
    scope.sim.acquire()
    learn = scope.ask("SET?")
    scope.send("CH1:SCAle 2.0")
    scope.clock.sleep(0.08)
    scope.send(learn)
    scope.port.set_timeout(30000)
    assert scope.ask("ACQuire:NUMACq?") == "1"


def test_a_restored_label_holding_a_question_mark_reads_back(scope):
    # CH<x>:LABel takes a quoted string (Prog 2-101), and the scope's SET? writes
    # it in double quotes (bench 2026-12-13: :CH1:LAB ""). A ? inside the quotes is
    # the label's, not a query: the restore sets it, asks nothing and queues no
    # event, and the label reads back as it was sent.
    scope.events()
    learn = scope.ask("SET?")
    scope.send(f'{learn};:CH1:LAB "Vout?";:CH2:LAB "say ""hi?"" now"')
    scope.port.set_timeout(30000)
    assert scope.ask("*IDN?").startswith("TEKTRONIX,")
    assert scope.ask("CH1:LABel?") == '"Vout?"'
    assert scope.ask("CH2:LAB?") == '"say ""hi?"" now"'
    assert scope.sim.channels["CH1"].label == "Vout?"
    assert scope.sim.channels["CH2"].label == 'say "hi?" now'
    assert scope.events() == ("0", NO_EVENTS)
    # *RST clears it, as it resets the modelled settings.
    scope.send("*RST")
    assert scope.ask("CH1:LAB?") == '""'


def test_restore_without_the_rst_is_silent_for_8_74_s(scope):
    # Bench 2026-12-13 13:30Z: 8.74 s with the *RST dropped.
    learn = scope.ask("SET?").removeprefix("*RST;")
    scope.send(learn)
    scope.port.set_timeout(30000)
    start = scope.clock.monotonic()
    scope.ask("*IDN?")
    assert scope.clock.monotonic() - start == pytest.approx(8.74, abs=0.02)


@pytest.mark.parametrize(
    ("left_out", "silence"),
    [(None, 8.74), (r":CH\d:LAB ", 8.74), (":CH1:SCA ", 0.0), (":TRIG:A:MOD ", 0.0)],
)
def test_without_the_rst_only_every_header_but_the_labels_brings_the_silence(
    scope, left_out, silence
):
    # SIM_ASSUMPTIONS (Restore details): the shorter silence needs every header of
    # the sim's learn string; the labels, which a learn string may hold anywhere
    # or not at all, aren't needed.
    units = split_units(scope.ask("SET?").removeprefix("*RST;"))
    if left_out is not None:
        units = [u for u in units if not re.match(left_out, u)]
    scope.send(";".join(units))
    scope.port.set_timeout(30000)
    start = scope.clock.monotonic()
    scope.ask("*IDN?")
    assert scope.clock.monotonic() - start == pytest.approx(silence, abs=0.02)


def test_a_restore_sent_unforced_comes_back_running(scope):
    # Bench 2026-12-13 13:06Z: a setup saved while running came back running.
    scope.send("ACQuire:STATE RUN")
    learn = scope.ask("SET?")
    assert ";STATE 1;" in learn
    scope.send("ACQuire:STATE STOP")
    scope.send(learn)
    scope.port.set_timeout(30000)
    assert scope.ask("ACQuire:STATE?") == "1"


def test_the_silence_hides_a_reply_from_a_short_read(scope):
    # Why the restore's next query needs a long deadline: a 5 s read times out,
    # leaving the reply late, and the read after it finds the late reply and hangs
    # the scope, as a drain read did on the bench (2026-12-13 13:36Z).
    learn = scope.ask("SET?")
    scope.send(learn)
    scope.send("*IDN?")
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    scope.port.set_timeout(15000)
    assert scope.port.read(65536) == b""
    assert scope.sim.stalled


# --- Screenshots ----------------------------------------------------------------


def png_chunks(png: bytes) -> list[tuple[bytes, bytes]]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, i = [], 8
    while i < len(png):
        (length,) = struct.unpack(">I", png[i : i + 4])
        kind, data = png[i + 4 : i + 8], png[i + 8 : i + 8 + length]
        (crc,) = struct.unpack(">I", png[i + 8 + length : i + 12 + length])
        assert zlib.crc32(kind + data) == crc, kind
        chunks.append((kind, data))
        i += 12 + length
    return chunks


def test_hardcopy_start_answers_a_bare_png_and_a_newline(scope):
    # Bench 2026-12-13 13:33Z: a PNG of 480 x 234, 8-bit RGB, no block header, a
    # trailing LF; up to 1.7 s (bench 2026-12-09).
    scope.events()
    assert scope.ask("SAVe:IMAGe:FILEFormat?") == "PNG"
    scope.send("HARDCopy:INKSaver OFF")
    start = scope.clock.monotonic()
    scope.send("HARDCopy START")
    reply = scope.read()
    assert scope.clock.monotonic() - start >= 1.7
    assert reply.endswith(b"\n")
    chunks = png_chunks(reply[:-1])
    kinds_seen = [kind for kind, _ in chunks]
    assert kinds_seen[0] == b"IHDR" and kinds_seen[-1] == b"IEND"
    width, height, depth, colour = struct.unpack(">IIBB", chunks[0][1][:10])
    assert (width, height, depth, colour) == (480, 234, 8, 2)
    pixels = zlib.decompress(b"".join(d for k, d in chunks if k == b"IDAT"))
    assert len(pixels) == 234 * (1 + 480 * 3)
    assert scope.events() == ("0", NO_EVENTS)


def test_a_screenshot_shows_the_record_of_each_channel_thats_on(scope):
    """A newcomer's first picture is the demo's: it mustn't show another signal."""
    for name, position in (("CH1", 2.0), ("CH2", 1.0), ("CH3", 0.0)):
        state = scope.sim.channels[name]
        state.on, state.scale, state.offset = True, 0.5, 0.0
        state.position = position
        scope.sim.signals[name] = Signal("sine", 0.5, 25.0)  # one division up and down
    scope.sim.channels["CH4"].on = False
    scope.sim.acquire()
    scope.sim.channels["CH2"].position = -2.0  # a stopped trace moves on the screen
    scope.sim.channels["CH3"].on = False
    scope.sim.signals["CH1"] = Signal()  # after the record: not in the picture
    scope.send("HARDCopy START")
    chunks = png_chunks(scope.read()[:-1])
    data = zlib.decompress(b"".join(d for k, d in chunks if k == b"IDAT"))
    rows = np.frombuffer(data, np.uint8).reshape(234, 1 + 480 * 3)[:, 1:]
    trace = rows.reshape(234, 480, 3)[TOP : TOP + HIGH]  # without the scales below
    for name, centre in (("CH1", 2), ("CH2", 6)):  # divisions from the top
        found = np.flatnonzero((trace == COLOURS[name]).all(axis=2).any(axis=1))
        assert found[0] == pytest.approx((centre - 1) * DIVISION, abs=2)
        assert found[-1] == pytest.approx((centre + 1) * DIVISION, abs=2)
    assert not (trace == COLOURS["CH3"]).all(axis=2).any()


@pytest.mark.parametrize("query", ["HARDCopy:INKSaver?", "SAVe:IMAGe:FILEFormat?"])
def test_screenshot_settings_answer_at_once(scope, query):
    # Only HARDCopy START waits for the picture; its settings answer as other
    # queries do (bench 2026-12-13 13:33Z: 14 to 52 ms).
    scope.send(query)
    assert scope.sim.next_transfer(65536) is not None


@pytest.mark.parametrize("fmt", ["BMP", "TIFf"])
def test_hardcopy_in_bmp_or_tiff_is_not_modelled(scope, fmt):
    scope.send(f"SAVe:IMAGe:FILEFormat {fmt}")
    with pytest.raises(SimNotModelled, match="HARDCopy START"):
        scope.send("HARDCopy START")
    assert kinds(scope.sim, "not_modelled")


# --- Waveforms ------------------------------------------------------------------


def test_wfmoutpre_on_a_channel_that_is_on_replies(scope):
    # CH4 is on (bench 2026-12-13 12:52Z); at 40 ms/div the first point is 5
    # divisions before the trigger.
    assert scope.ask("WFMOutpre:XZEro?") == "-200.0000E-3"


@pytest.mark.parametrize(
    ("query", "seconds"),
    [
        # The slowest the bench saw (2026-12-13 12:52Z to 13:41Z): 0.28 s for a
        # WFMOutpre query (0.13 to 0.28 s) and for the compositions (0.03 to
        # 0.28 s); the sim waits just over each.
        ("WFMOutpre:XZEro?", 0.29),
        ("WFMOutpre:RECOrdlength?", 0.29),
        ("WFMOutpre?", 0.29),
        ("DATa:COMPosition:AVAILable?", 0.28),
    ],
)
def test_waveform_queries_answer_as_slowly_as_the_bench(scope, query, seconds):
    scope.send(query)
    assert not scope.idle()
    scope.clock.sleep(seconds - 0.01)
    assert scope.sim.next_transfer(65536) is None
    scope.clock.sleep(0.01)
    assert scope.sim.next_transfer(65536) is not None


def test_yoff_follows_the_channels_position(scope):
    # Bench 2026-12-13 13:06Z: with CH3 at -2 divisions and CH4 at -0.06 (the learn
    # string's :CH3:POS and :CH4:POS), YOFf read -50.0000 and -1.5000 at width 1:
    # the position in digitizing levels, 25 a division (6400 at width 2, by the
    # same rule as YMUlt's).
    assert scope.ask("CH3:POSition?") == "-2.0000"
    assert scope.ask("CH4:POSition?") == "-60.0000E-3"
    assert scope.ask("WFMOutpre:YOFf?") == "-1.5000"  # DATa:SOUrce CH4
    scope.send("SELect:CH3 ON")
    scope.send("DATa:SOUrce CH3")
    assert scope.ask("WFMOutpre:YOFf?") == "-50.0000"
    scope.send("DATa:WIDth 2")
    assert scope.ask("WFMOutpre:YOFf?") == "-12.8000E+3"
    scope.send("CH3:POSition 1.3")
    scope.send("DATa:WIDth 1")
    assert scope.ask("CH3:POSition?") == "1.3000"
    assert scope.ask("WFMOutpre:YOFf?") == "32.5000"


def test_position_is_held_to_four_divisions(scope):
    # p. 2-103: from -4 to 4 divisions.
    scope.send("CH1:POSition 7")
    assert scope.ask("CH1:POSition?") == "4.0000"
    scope.send("CH1:POS -9")
    assert scope.ask("CH1:POS?") == "-4.0000"


def test_filter_frequency_is_filtervus_not_the_channels_bandwidth(scope):
    # Bench 2026-12-13 13:06Z and 13:41Z: CH2, limited to 20 MHz, read
    # WFMOutpre:FILTERFreq? 200000000, the learn string's :FILTERV:FREQ.
    assert scope.ask("CH2:BANdwidth?") == "20.0000E+6"
    scope.send("SELect:CH2 ON")
    scope.send("DATa:SOUrce CH2")
    assert scope.ask("WFMOutpre:FILTERFreq?") == "200000000"
    assert Scope(model="MSO2014B").ask("WFMOutpre:FILTERFreq?") == "100000000"


def test_waveform_with_an_unavailable_composition_replies(scope):
    # Bench 2026-12-13 13:13Z: SINGULAR_YT in Sample replied, with no hang and no
    # event of its own.
    scope.events()
    scope.send("SELect:CH1 ON")
    scope.send("DATa:SOUrce CH1")
    assert scope.ask("DATa:COMPosition:AVAILable?") == "COMPOSITE_YT,COMPOSITE_ENV"
    scope.send("DATa:COMPosition SINGULAR_YT")
    scope.send("DATa:STOP 125000")
    scope.send("WAVFrm?")
    reply = scope.read()
    preamble, _, block = reply.partition(b";#")
    fields = preamble.decode("latin-1").split(";")
    assert len(fields) == 19
    assert fields[16] == "SINGULAR_YT"
    digits = int(block[:1])
    assert int(block[1 : 1 + digits]) == 125000
    assert len(block) == 1 + digits + 125000 + 1 and block.endswith(b"\n")
    assert not scope.sim.stalled
    assert scope.events() == ("0", NO_EVENTS)
    [served] = kinds(scope.sim, "waveform")
    assert served.detail["source"] == "CH1" and served.detail["available"] is False


def fetch_timed(scope: Scope, size: int = 65536) -> tuple[bytes, list[float]]:
    """WAVFrm? read in transfers of ``size`` bytes: the reply, and when each read
    returned, from the write."""
    scope.port.set_timeout(30000)
    start = scope.clock.monotonic()
    scope.send("WAVFrm?")
    chunks, times = [], []
    while True:
        chunks.append(scope.port.read(size))
        times.append(scope.clock.monotonic() - start)
        if scope.port.transfer_attributes() & EOM:
            return b"".join(chunks), times


@pytest.mark.parametrize(
    ("record", "width", "seconds"),
    [
        # Bench 2026-12-13: 125000 points in 0.79 s (13:29Z, 0.75 to 0.96 s in all),
        # 1.25M points in 2.73 to 2.76 s at width 1 and 4.95 s at width 2 (13:06Z).
        # The sim's first byte comes after 0.57 s and the rest at 570 kB/s.
        (100_000, 1, 0.79),
        (1_000_000, 1, 2.76),
        (1_000_000, 2, 4.96),
    ],
)
def test_waveform_split_and_paced(scope, record, width, seconds):
    scope.send("HORizontal:SCAle 1.0E-3")
    scope.send(f"HORizontal:RECOrdlength {record}")
    scope.send(f"DATa:WIDth {width}")
    scope.send("DATa:STOP 1250000")
    scope.sim.acquire()
    reply, times = fetch_timed(scope)
    actual = round(record * 1.25)
    assert reply.endswith(b"\n") and len(reply) > actual * width
    assert times[-1] == pytest.approx(seconds, abs=0.02)
    # Split at the reader's size: every transfer but the last is full, and each
    # comes about 65536 / 570000 s after the one before it.
    assert len(times) == -(-len(reply) // 65536)
    assert times[0] == pytest.approx(0.57 + 65536 / 570e3, abs=0.02)
    gaps = [b - a for a, b in itertools.pairwise(times[:-1])]
    assert all(g == pytest.approx(65536 / 570e3, abs=0.011) for g in gaps)


def test_a_waveform_read_cut_short_leaves_a_late_reply(scope):
    # A read that gives up while the waveform is still coming leaves it late, and
    # the read after it hangs the scope (bench 2026-12-13 13:36Z, as for any reply).
    scope.sim.acquire()
    scope.port.set_timeout(500)
    scope.send("WAVFrm?")
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    scope.port.set_timeout(5000)
    assert scope.port.read(65536) == b""
    assert scope.sim.stalled


# --- Hangs and recovery ---------------------------------------------------------


def test_wfmoutpre_on_an_off_channel_hangs_until_reauthorized(scope):
    # Bench 2026-12-13 13:10Z: no reply; the next *IDN? was written but its read
    # timed out, and after 20 s of waiting the next write timed out (-110).
    # Re-authorizing the device recovered it with the settings intact, and the
    # queue then held 2244 and 420, ESR 20.
    scope.events()
    scope.send("DATa:SOUrce CH2")  # CH2 is off
    scope.send("WFMOutpre:XZEro?")
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    assert scope.sim.stalled
    scope.send("*IDN?")  # taken, and dropped
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    scope.clock.sleep(20)
    with pytest.raises(TimeoutError):
        scope.send("*IDN?")
    old, connection = scope.port, scope.sim.connection
    scope.sim.reauthorize(USB)
    assert scope.sim.connection == connection + 1
    assert not scope.sim.stalled
    with pytest.raises(DeviceGone):
        old.write(b"*IDN?\n")
    scope.reopen()
    scope.send("HEADER OFF")
    assert scope.ask("DATa:SOUrce?") == "CH2"
    events = '2244,"Source waveform is not active; WFMOutpre:XZEro?",'
    events += '420,"Query UNTERMINATED"'
    assert scope.events() == ("20", events)
    [hang] = kinds(scope.sim, "hang")
    assert hang.detail["cause"] == "query on an off channel"
    [reauthorization] = kinds(scope.sim, "reauthorize")
    assert reauthorization.detail["identity"] == USB
    assert reauthorization.detail["was_hung"] is True
    assert reauthorization.detail["hung"] is False


def test_waveform_on_an_off_channel_hangs_too(scope):
    scope.send("DATa:SOUrce CH1")  # CH1 is off
    scope.send("WAVFrm?")
    assert scope.sim.stalled


def test_a_read_after_a_timed_out_read_hangs(scope):
    # Bench 2026-12-13 13:36Z: a read timed out; the next read got a zero-length
    # transfer as the kernel threw the late reply away (wrong bTag), and from then
    # on nothing worked until a re-authorization. The event queue stayed empty.
    scope.events()
    scope.port.set_timeout(1000)
    scope.send("SET?")  # 3.22 s to answer
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    assert not scope.sim.stalled
    scope.port.set_timeout(15000)
    assert scope.port.read(65536) == b""
    assert scope.sim.stalled
    assert kinds(scope.sim, "hang")[0].detail["cause"] == "late reply discarded"
    scope.send("*IDN?")  # taken; its read times out, and the next write too
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    with pytest.raises(TimeoutError):
        scope.send("*IDN?")
    scope.sim.reauthorize(USB)
    scope.reopen()
    scope.send("HEADER OFF")
    assert scope.events() == ("0", NO_EVENTS)


def test_a_read_with_nothing_coming_hangs(scope):
    scope.events()
    with pytest.raises(TimeoutError):
        scope.port.read(65536)
    assert scope.sim.stalled
    scope.sim.reauthorize(USB)
    scope.reopen()
    scope.send("HEADER OFF")
    assert scope.events() == ("4", '420,"Query UNTERMINATED"')


def test_a_hang_outlasts_waiting_and_a_replug(scope):
    scope.send("DATa:SOUrce CH1")
    scope.send("WFMOutpre:XZEro?")
    assert scope.sim.stalled
    scope.clock.sleep(60)
    scope.sim.gone = True
    scope.sim.gone = False
    assert scope.sim.stalled
    scope.reopen()
    scope.send("*IDN?")  # the one write a hung scope takes
    assert scope.sim.next_transfer(65536) is None
    with pytest.raises(TimeoutError):
        scope.send("*IDN?")


def test_a_hung_scope_takes_one_write_then_times_writes_out(scope):
    # Bench 2026-12-13 13:10Z and 13:36Z: after the hang, the next write went
    # through and only its read timed out; every write after it timed out
    # ("Unable to send data, error -110"), through a reopen, until the device was
    # re-authorized. The message taken is dropped (SIM_ASSUMPTIONS).
    scope.send("DATa:SOUrce CH1")  # CH1 is off
    scope.send("WFMOutpre:XZEro?")
    assert scope.sim.stalled
    scope.send("SELect:CH1 ON")
    assert kinds(scope.sim, "command")[-1].detail["lost"] is True
    assert not scope.sim.channels["CH1"].on
    for _ in range(2):
        scope.reopen()
        scope.port.set_timeout(2000)
        start = scope.clock.monotonic()
        with pytest.raises(TimeoutError):
            scope.send("*IDN?")
        assert scope.clock.monotonic() - start == pytest.approx(2.0)
    assert kinds(scope.sim, "command")[-1].detail["text"] == "SELect:CH1 ON"
    scope.sim.reauthorize(USB)
    scope.reopen()
    scope.send("HEADER OFF")
    assert scope.ask("SELect:CH1?") == "0"


def test_a_reauthorization_that_doesnt_recover_needs_a_power_cycle():
    scope = Scope(reauthorize_recovers=False)
    scope.send("CH1:SCAle 2.0")
    scope.send("DATa:SOUrce CH1")
    scope.send("WFMOutpre:XZEro?")
    connection = scope.sim.connection
    scope.sim.reauthorize(USB)
    assert scope.sim.connection == connection + 1  # it re-enumerated
    assert scope.sim.stalled  # but stayed silent
    scope.reopen()
    scope.send("*IDN?")  # the one write a hung scope takes; nothing answers it
    assert scope.sim.next_transfer(65536) is None
    with pytest.raises(TimeoutError):
        scope.send("*IDN?")
    [reauthorization] = kinds(scope.sim, "reauthorize")
    assert reauthorization.detail["hung"] is True
    scope.sim.power_cycle()
    assert not scope.sim.stalled
    scope.reopen()
    scope.send("HEADER OFF")
    assert scope.ask("CH1:SCAle?") == "2.0000"
    assert scope.events() == ("128", POWER_ON)


def test_a_clear_hangs_the_scope_until_a_power_cycle(scope):
    # Bench 2026-12-09: a clear sent while the scope was busy timed out and left it
    # dead until a power cycle. The sim does that for every clear (SIM_ASSUMPTIONS).
    with pytest.raises(TimeoutError):
        scope.port.clear()
    assert scope.sim.stalled
    with pytest.raises(BrokenPipeError):  # the endpoint stalled (-32)
        scope.send("*IDN?")
    scope.sim.reauthorize(USB)
    assert scope.sim.stalled
    scope.sim.power_cycle()
    assert not scope.sim.stalled
    assert [e.kind for e in scope.sim.log if e.kind in ("clear", "hang")] == [
        "clear",
        "hang",
    ]


def test_a_status_byte_read_hangs_it_too(scope):
    with pytest.raises(TimeoutError):
        scope.port.read_stb()
    assert scope.sim.stalled
    scope.sim.reauthorize(USB)
    assert scope.sim.stalled


# --- Power cycles and re-authorizations -----------------------------------------


def test_power_cycle_keeps_settings_and_drops_the_acquisition(scope):
    # Bench 2026-12-09: no acquisition survives a power cycle, the settings do.
    scope.events()
    scope.sim.acquire()
    scope.send("CH1:SCAle 2.0")
    old, connection = scope.port, scope.sim.connection
    scope.sim.power_cycle()
    assert scope.sim.connection == connection + 1
    with pytest.raises(DeviceGone):
        old.write(b"*IDN?\n")
    scope.reopen()
    assert scope.ask("SELect:CH4?") == ":SEL:CH4 1"  # headers come back on
    scope.send("HEADER OFF")
    assert scope.ask("CH1:SCAle?") == "2.0000"
    assert scope.sim.record is None
    assert scope.ask("ACQuire:NUMACq?") == "0"
    assert scope.events() == ("128", POWER_ON)
    assert kinds(scope.sim, "power_cycle")


def test_reauthorize_keeps_settings_and_the_acquisition(scope):
    record = scope.sim.acquire()
    scope.send("CH1:SCAle 2.0")
    scope.sim.reauthorize(USB)
    scope.reopen()
    assert scope.ask("CH1:SCAle?") == "2.0000"  # and HEADer stayed off
    assert scope.sim.record is record
    assert scope.ask("ACQuire:NUMACq?") == "1"


# --- Acquisition ----------------------------------------------------------------
#
# A timeline is the bench's: [seconds after the RUN, ACQ:STATE?, TRIG:STATE?,
# NUMACq?], read every 20 to 70 ms. The sim's timings, the slowest the bench saw
# (SIM_ASSUMPTIONS): NUMACq drops 0.46 s after the RUN (1.0 s after a setting
# change); TRIGger:STATE? shows the previous state for 1.4 s; READY comes 5
# divisions and 1.5 s after the RUN; a trigger gives TRIG and 5 more divisions; a
# force in READY triggers 0.27 s later; NUMACq counts an acquisition 0.67 s after it
# ends; after a stop the last state shows for 0.3 s before SAV.

SINE = Signal("sine", amplitude_v=1.0, freq_hz=1000.0)


def setup(scope, *, tdiv="1.0E-3", source="CH1", mode="NORMal", acq="SAMple"):
    """The bench script's setup for a Single, left stopped: Sample (or ``acq``), CH1
    on at 500 mV/div, an edge trigger on ``source`` rising at 4.5 V (CH1 carries
    nothing unless a test gives it a signal), STOPAfter SEQuence. Then it waits
    out the zeroing its own writes cause."""
    for command in (
        "ACQuire:STATE STOP",
        f"ACQuire:MODe {acq}",
        "HORizontal:RECOrdlength 100000",
        f"HORizontal:SCAle {tdiv}",
        "SELect:CH1 ON",
        "TRIGger:A:TYPe EDGe",
        f"TRIGger:A:EDGE:SOUrce {source}",
        "TRIGger:A:EDGE:SLOpe RISe",
        "TRIGger:A:LEVel:CH1 4.5",
        f"TRIGger:A:MODe {mode}",
        "ACQuire:STOPAfter SEQuence",
    ):
        scope.send(command)
    scope.clock.sleep(1.1)


def run(scope) -> float:
    scope.send("ACQuire:STATE RUN")
    return scope.clock.monotonic()


def row(scope) -> tuple[str, str, str]:
    """ACQ:STATE?, TRIG:STATE? and NUMACq?, as the bench's timelines read them."""
    return (
        scope.ask("ACQuire:STATE?"),
        scope.ask("TRIGger:STATE?"),
        scope.ask("ACQuire:NUMACq?"),
    )


def row_at(scope, start: float, seconds: float) -> tuple[str, str, str]:
    scope.clock.sleep(max(0.0, start + seconds - scope.clock.monotonic()))
    return row(scope)


def next_line_edge(t: float) -> float:
    """The line's first rising zero crossing after ``t``: a 60 Hz sine, phase 0 at
    every whole cycle of the sim's clock."""
    return (math.floor(t * 60) + 1) / 60


def fetch(scope, source: str = "CH1") -> tuple[list[str], bytes]:
    """WAVFrm? of ``source`` over the whole record: its preamble's fields and its
    codes."""
    scope.send(f"DATa:SOUrce {source}")
    scope.send("DATa:STOP 1250000")
    scope.port.set_timeout(30000)
    scope.send("WAVFrm?")
    reply = scope.read()
    preamble, _, block = reply.partition(b";#")
    digits = int(block[:1])
    size = int(block[1 : 1 + digits])
    data = block[1 + digits : 1 + digits + size]
    assert block[1 + digits + size :] == b"\n"
    return preamble.decode("latin-1").split(";"), data


def test_single_reset_then_count_lag(scope):
    # Bench 2026-12-13 13:29Z, a line-triggered Single at 1 ms/div: [0.108, 1, SAV,
    # 1], [0.172, 1, SAV, 0], [0.792, 0, SAV, 0], and 1 half a second later. The
    # count drops before the end (as late as 0.46 s after the RUN, 13:30Z); when
    # ACQ:STATE first reads 0 the count still reads 0, and 1 half a second later.
    # The sim counts 0.67 s after the end, later than the bench ever did (within
    # about 0.53 to 0.62 s of the end, 13:29Z).
    setup(scope, source="LINE")
    scope.sim.acquire()
    start = run(scope)
    assert row_at(scope, start, 0.45) == ("1", "SAV", "1")
    assert row_at(scope, start, 0.47) == ("1", "SAV", "0")
    ready = start + 5e-3 + 1.5
    trigger = next_line_edge(ready)
    end = trigger + 5e-3
    assert row_at(scope, start, end - start - 0.002) == ("1", "TRIG", "0")
    assert row_at(scope, start, end - start + 0.002) == ("0", "TRIG", "0")
    assert row_at(scope, start, end - start + 0.66)[::2] == ("0", "0")
    assert row_at(scope, start, end - start + 0.68)[::2] == ("0", "1")
    record = scope.sim.record
    assert record.trigger_t == pytest.approx(trigger)
    assert record.end_t == pytest.approx(end)
    assert record.start_t == pytest.approx(start)
    assert record.complete and not record.forced and not record.untriggered
    assert record.channels == frozenset({"CH1", "CH4"})


@pytest.mark.parametrize("gap", [0.001, 0.02, 0.05, 0.07, 0.4])
def test_a_late_count_lands_after_the_next_run_before_its_zeroing(gap):
    # Bench 2026-12-13 13:30Z, line-triggered Singles at 0.1 s/div: one ended
    # reading count 0, the script saw it within a poll (20 to 70 ms) and sent the
    # next RUN 1 ms later, and that run read [0.115, 1, SAV, 0], [0.179, 1, SAV, 1],
    # [0.458, 1, SAV, 0]: the late count landed after the RUN, then the RUN's
    # zeroing took it to 0. The sim lands a count still to come at most 0.17 s
    # after a RUN, however soon after the end the RUN comes, and zeroes 0.46 s
    # after it. (TRIG:STATE? isn't compared: the sim's stale state is the TRIG it
    # still shows within 0.3 s of the end.)
    scope = Scope()
    setup(scope, tdiv="0.1", source="LINE")
    start = run(scope)
    end = next_line_edge(start + 0.5 + 1.5) + 0.5
    assert row_at(scope, end, gap)[::2] == ("0", "0")
    rerun = run(scope)
    assert row_at(scope, rerun, 0.115)[::2] == ("1", "0")
    assert row_at(scope, rerun, 0.179)[::2] == ("1", "1")
    assert row_at(scope, rerun, 0.47)[::2] == ("1", "0")
    assert row_at(scope, rerun, 1.0)[::2] == ("1", "0")


@pytest.mark.parametrize("count,delay", [(16, 0), (4, 0.5)])
def test_average_count_and_rearm_at_one_mhz(scope, count, delay):
    # Bench 2026-12-19 at 400 ns/div. Poll more often to catch short READYs.
    setup(scope, tdiv="4e-7", acq="AVErage")
    scope.send(f"ACQ:NUMAV {count};:HOR:DEL:TIM {delay};:TRIG:A:LEV:CH1 0")
    scope.sim.signals["CH1"] = Signal("sine", 1, 1e6)
    start = run(scope)
    seen = []
    for i in range(1, 501):
        state, trigger, n = row_at(scope, start, i / 100)
        if int(n):
            seen.append((state, trigger, int(n)))
        if state == "0":
            break
    assert seen[-1][::2] == ("0", count)
    assert ("1", "ARMED", 5 if not delay else 1) in seen
    assert {n for _, _, n in seen} == set(range(1, count + 1))
    assert ("READY" in {trig for _, trig, _ in seen}) == bool(delay)
    ends = [r.end_t for r in scope.sim.acquisitions]
    for a, b in itertools.pairwise(ends):
        assert b - a == pytest.approx(0.65 if delay else 0.06, abs=0.005)


@pytest.mark.parametrize("setting", ["ACQ:MOD AVE", "ACQ:NUMAV 8"])
def test_acquisition_change_restarts_a_waiting_single(scope, setting):
    # Bench 2026-12-19, owner's panel Single at 1 s/div.
    setup(scope, tdiv="1", acq="AVE" if "NUMAV" in setting else "SAM")
    scope.send("ACQ:NUMAV 4")
    scope.sim.press_single()
    scope.clock.sleep(7)
    assert row(scope) == ("1", "READY", "0")
    scope.send(setting)
    start = scope.clock.monotonic()
    assert row_at(scope, start, 0.8) == ("1", "READY", "0")
    assert row_at(scope, start, 2) == ("1", "ARMED", "0")
    assert row_at(scope, start, 6.6) == ("1", "READY", "0")


@pytest.mark.parametrize("mode,width", [("SAM", 1), ("SAM", 2), ("AVE", 2)])
def test_negative_clip_is_distinct_from_missing_data(scope, mode, width):
    # Bench 2026-12-19. Average is approximated by the high byte alone.
    setup(scope, acq=mode)
    scope.sim.signals["CH1"] = Signal("dc", -10)
    scope.sim.acquire()
    scope.send(f"DAT:WID {width}")
    if mode == "AVE":
        assert scope.ask("DAT:COMP:AVAIL?") == "SINGULAR_YT"
        scope.send("DAT:COMP SINGULAR_YT")
    _, data = fetch(scope)
    assert data == (b"\x81" + bytes(width - 1)) * 125000


def test_an_average_single_counts_each_acquisition(scope):
    # Bench 2026-12-13 12:52Z and 2026-12-19. Count each completed acquisition.
    setup(scope, source="LINE", acq="AVErage")
    scope.send("ACQuire:NUMAVg 4")
    start = run(scope)
    scope.clock.sleep(3.5)
    acquisitions = [e for e in kinds(scope.sim, "acquisition") if e.t > start]
    assert len(acquisitions) == 4
    ends = [e.detail["end_t"] for e in acquisitions]
    gaps = [b - a for a, b in itertools.pairwise(ends)]
    assert all(0.07 - 1e-9 <= g <= 0.07 + 1 / 60 + 1e-9 for g in gaps), gaps
    assert row(scope) == ("0", "SAV", "4")
    assert scope.sim.record.id == acquisitions[-1].detail["id"]
    # The first count is visible during the first re-arm.
    scope.send("ACQuire:NUMAVg 16")
    start = run(scope)
    first = next_line_edge(start + 1.505) + 5e-3
    assert row_at(scope, first, 0.01) == ("1", "ARMED", "1")


def test_forced_average_shows_only_a_slow_refill(scope):
    setup(scope, tdiv="0.04", acq="AVE")
    start = run(scope)
    assert row_at(scope, start, 1.8) == ("1", "READY", "0")
    scope.send("TRIGger FORCe")
    end = scope.clock.monotonic() + scope.sim.force_lag_s + 0.2
    assert row_at(scope, end, 0.01) == ("1", "TRIG", "1")
    assert row_at(scope, end, 0.15) == ("1", "ARMED", "1")
    assert row_at(scope, end, 0.3) == ("1", "TRIG", "1")


@pytest.mark.parametrize("stale_s", [None, 0.4])
def test_trigger_state_stale_window_then_armed_then_ready(stale_s):
    # Bench 2026-12-13 13:30Z, nothing to trigger on at 0.1 s/div, after a completed
    # Single: [0.079, 1, SAV, 1], [0.35, 1, SAV, 0], [1.249, 1, ARMED, 0], [1.899, 1,
    # READY, 0]. The previous state shows until ARMED comes, at 1.249 to 1.416 s,
    # and the real READY up to 1.899 s after the RUN at 0.1 s/div. The sim shows the
    # previous state for stale_s (1.4 s; a test may set less), READY after 0.5 +
    # 1.5 s.
    scope = Scope() if stale_s is None else Scope(stale_s=stale_s)
    window = stale_s or 1.4
    setup(scope, tdiv="0.1")
    start = run(scope)
    assert row_at(scope, start, 0.05)[:2] == ("1", "SAV")
    assert row_at(scope, start, window - 0.01)[:2] == ("1", "SAV")
    assert row_at(scope, start, window + 0.01) == ("1", "ARMED", "0")
    assert row_at(scope, start, 1.99) == ("1", "ARMED", "0")
    assert row_at(scope, start, 2.01) == ("1", "READY", "0")
    assert row_at(scope, start, 6.0) == ("1", "READY", "0")  # it waits
    assert not [e for e in kinds(scope.sim, "acquisition") if e.t > start]


def test_stale_ready_after_stop_in_ready(scope):
    # Bench 2026-12-13 13:06Z: a Single stopped in READY reads STATE 0, TRIG:STATE?
    # READY and NUMACq 0. Bench 13:30Z: the next RUN then showed the stale READY,
    # then ARMED, then the real READY ([0.085, READY], [0.231, ARMED], [1.581,
    # READY] at 0.1 s/div), the RUN coming straight after the STOP. The sim's stale
    # READY lasts its 1.4 s; it shows only if the RUN comes within the 0.3 s the
    # sim shows the last state once stopped, else the stale state is SAV.
    setup(scope, tdiv="0.1")
    start = run(scope)
    assert row_at(scope, start, 2.1) == ("1", "READY", "0")
    scope.send("ACQuire:STATE STOP")
    assert row(scope) == ("0", "READY", "0")
    start = run(scope)
    assert row_at(scope, start, 0.05) == ("1", "READY", "0")
    assert row_at(scope, start, 1.41) == ("1", "ARMED", "0")
    assert row_at(scope, start, 2.01) == ("1", "READY", "0")
    scope.send("ACQuire:STATE STOP")
    stop = scope.clock.monotonic()
    assert row_at(scope, stop, 0.31)[:2] == ("0", "SAV")
    start = run(scope)
    assert row_at(scope, start, 0.05)[:2] == ("1", "SAV")


def test_trigger_state_reads_sav_a_moment_after_a_stop(scope):
    # Bench 2026-12-13: after a remote STOP in READY, READY read within about 70 ms
    # (13:06Z, 13:30Z); after a panel Run/Stop stop, SAV at once (16:20Z); after a
    # Single's end the last state showed for 0.06 to 0.27 s ([0.802, 0, TRIG, 1],
    # [0.939, 0, SAV, 1], 16:18Z). The sim shows the last state for 0.3 s after any
    # stop, the longest of these.
    setup(scope, tdiv="0.1")
    start = run(scope)
    scope.clock.sleep(2.1)
    scope.send("ACQuire:STATE STOP")
    stop = scope.clock.monotonic()
    assert row_at(scope, stop, 0.29)[:2] == ("0", "READY")
    assert row_at(scope, stop, 0.31)[:2] == ("0", "SAV")
    assert start < stop


def test_stop_in_ready_preserves_the_previous_record_by_default(scope):
    # Bench 2026-12-19. A plausible trace can survive a Single with count zero.
    setup(scope, tdiv="0.1")
    old = scope.sim.acquire()
    before = fetch(scope)
    assert row_at(scope, run(scope), 2.1) == ("1", "READY", "0")
    scope.send("ACQuire:STATE STOP")
    assert row(scope) == ("0", "READY", "0")
    assert scope.ask("DATa:COMPosition:AVAILable?") == "COMPOSITE_YT"
    assert scope.sim.record is old and fetch(scope) == before
    interrupted = scope.sim.acquisitions[-1]
    assert not interrupted.complete and not interrupted.displayed
    assert kinds(scope.sim, "stop")[-1].detail["record"] == interrupted.id


def test_stop_in_ready_leaves_a_new_incomplete_record():
    scope = Scope(keep_ready_record=False)
    # Bench 2026-12-13 13:06Z: after a Single stopped in READY, WAVFrm? returned
    # data that wasn't the previous record's, its first codes -128 (the sim's are
    # all -128), with DATa:COMPosition:AVAILable? listing COMPOSITE_YT alone. The
    # preamble gave the placeholder's own times, not the settings (2026-12-22).
    setup(scope, tdiv="0.1")
    scope.sim.signals["CH1"] = Signal("dc", amplitude_v=0.5)
    old = scope.sim.acquire()
    _, before = fetch(scope)
    start = run(scope)
    scope.clock.sleep(2.1)
    scope.send("ACQuire:STATE STOP")
    record = scope.sim.record
    assert record is not old and record.id == old.id + 1
    assert not record.complete and record.trigger_t is None and record.untriggered
    assert record.start_t == pytest.approx(start)
    assert scope.ask("DATa:COMPosition:AVAILable?") == "COMPOSITE_YT"
    fields, data = fetch(scope)
    assert data == b"\x80" * 100000 and data != before
    assert fields[5] == (
        '"Ch1, DC coupling, 500.0mV/div, 10.00us/div, 100000 points, Sample mode"'
    )
    [stop] = kinds(scope.sim, "stop")
    assert stop.detail == {"origin": "remote", "record": record.id}


def test_auto_single_waits_without_trigger_at_1ms(scope):
    # Bench 2026-12-13 12:55Z: a Single in Auto at 1 ms/div with nothing on the
    # trigger source: [0.714, 1, ARMED], [1.033, 1, READY], still waiting after 5 s.
    setup(scope, mode="AUTO")
    start = run(scope)
    assert row_at(scope, start, 1.51) == ("1", "READY", "0")
    assert row_at(scope, start, 5.2) == ("1", "READY", "0")
    assert not [e for e in kinds(scope.sim, "acquisition") if e.t > start]


def test_roll_single_completes_untriggered(scope):
    # Bench 2026-12-13 12:55Z: in Auto at 40 ms/div the running scope rolls
    # (TRIG:STATE? AUTO), and a Single completes in about 1 s with no trigger:
    # [0.075, 1, AUTO], [1.055, 0, AUTO]. The sim's roll Single takes 10 divisions
    # and 0.66 s.
    setup(scope, tdiv="40.0E-3", mode="AUTO")
    scope.send("ACQuire:STOPAfter RUNSTop")
    start = run(scope)
    assert row_at(scope, start, 1.41)[:2] == ("1", "AUTO")
    scope.send("ACQuire:STATE STOP")
    scope.send("ACQuire:STOPAfter SEQuence")
    start = run(scope)
    assert row_at(scope, start, 1.05)[:2] == ("1", "AUTO")
    assert row_at(scope, start, 1.07)[:2] == ("0", "AUTO")
    record = scope.sim.record
    assert record.complete and record.untriggered and record.trigger_t is None
    assert not record.forced
    assert record.end_t == pytest.approx(start + 1.06)
    assert row_at(scope, record.end_t, 0.68)[2] == "1"
    assert kinds(scope.sim, "acquisition")[-1].detail["untriggered"] is True


def test_force_in_ready_and_latched_in_armed(scope):
    # Bench 2026-12-13 13:29Z: TRIGger FORCe sent in READY at 1 ms/div completed
    # the Single within 0.15 s ([0.058, 1, READY, 0], [0.145, 0, READY, 0]), and the
    # count reached 1 later; 16:18Z, at 0.1 s/div, TRIG came by 0.268 s. The sim
    # triggers 0.27 s after the force, so it is slower at 1 ms/div. Its TRIG then
    # lasts the 5 ms post-trigger fill and shows once stopped, where the bench read
    # READY: a TRIG that short fell between its 20 to 70 ms polls, and once stopped
    # TRIG:STATE? means nothing (the sim shows its last state; SIM_ASSUMPTIONS).
    # Bench 13:06Z: sent while ARMED at 0.2 s/div (0.949 s after the RUN), it acted
    # when the fill ended ([1.918, 1, TRIG], [3.188, 0, TRIG]). No event either time.
    scope.events()
    setup(scope)
    start = run(scope)
    scope.clock.sleep(1.6)
    scope.send("TRIGger FORCe")
    force = scope.clock.monotonic()
    assert row_at(scope, force, 0.26) == ("1", "READY", "0")
    assert row_at(scope, force, 0.28) == ("0", "TRIG", "0")
    assert row_at(scope, force, 0.95) == ("0", "SAV", "1")
    record = scope.sim.record
    assert record.forced and record.force_origin == "remote"
    assert record.trigger_t == pytest.approx(force + 0.27)
    assert record.start_t == pytest.approx(start)
    # Latched in ARMED: the sim's fill ends at 2.5 s, the bench's by 1.918 s.
    setup(scope, tdiv="0.2")
    start = run(scope)
    scope.clock.sleep(0.949)
    scope.send("TRIGger FORCe")
    assert row_at(scope, start, 2.49) == ("1", "ARMED", "0")
    assert row_at(scope, start, 2.51) == ("1", "TRIG", "0")
    assert row_at(scope, start, 3.49)[:2] == ("1", "TRIG")
    assert row_at(scope, start, 3.51)[:2] == ("0", "TRIG")
    assert scope.sim.record.forced
    assert scope.sim.record.trigger_t == pytest.approx(start + 2.5)
    # Elsewhere it does nothing: stopped, or once triggered.
    count = len(kinds(scope.sim, "acquisition"))
    scope.send("TRIGger FORCe")
    scope.clock.sleep(1.0)
    assert len(kinds(scope.sim, "acquisition")) == count
    outcomes = [e.detail["outcome"] for e in kinds(scope.sim, "force")]
    assert outcomes == ["triggers", "latched", "ignored"]
    assert scope.events() == ("0", NO_EVENTS)


def test_average_counts_each_force_and_completes_at_numavg(scope):
    # Bench 2026-12-13 13:29Z, Average 4 with nothing to trigger on, a force every
    # 0.46 s: [0.415, 1, TRIG, 1], [0.88, 1, TRIG, 2], [1.346, 1, TRIG, 3], [1.802,
    # 0, TRIG, 4]. Each force adds one acquisition; the Single ends at the fourth;
    # TRIG still shows while waiting for another force.
    setup(scope, acq="AVErage")
    scope.send("ACQuire:NUMAVg 4")
    start = run(scope)
    scope.clock.sleep(1.6)
    seen = []
    for _ in range(4):
        scope.send("TRIGger FORCe")
        force = scope.clock.monotonic()
        seen.append(row_at(scope, force, 0.46))
    assert seen == [
        ("1", "TRIG", "1"),
        ("1", "TRIG", "2"),
        ("1", "TRIG", "3"),
        ("0", "TRIG", "4"),
    ]
    acquisitions = [e for e in kinds(scope.sim, "acquisition") if e.t > start]
    assert len(acquisitions) == 4
    assert all(e.detail["forced"] for e in acquisitions)


def test_average_with_a_continuous_source_completes_quickly(scope):
    # A continuous source triggers every acquisition at once: 16 averages at 1
    # ms/div take the first fill and then about 0.07 s each (bench 2026-12-13
    # 12:52Z: 1.9 to 2.0 s on the line).
    setup(scope, acq="AVErage")
    scope.sim.signals["CH1"] = SINE
    scope.send("TRIGger:A:LEVel:CH1 0.5")
    scope.clock.sleep(1.1)
    start = run(scope)
    scope.clock.sleep(3.5)
    acquisitions = [e for e in kinds(scope.sim, "acquisition") if e.t > start]
    assert len(acquisitions) == 16
    assert acquisitions[-1].detail["end_t"] - start < 1.51 + 16 * 0.075
    assert not any(e.detail["forced"] for e in acquisitions)
    assert row(scope) == ("0", "SAV", "16")


@pytest.mark.parametrize(
    "change",
    [
        # Bench 2026-12-13 13:29Z, each alone while stopped:
        "TRIGger:A:MODe AUTO",
        "TRIGger:A:EDGE:SLOpe FALL",
        "SELect:CH2 ON",
        "CH1:SCAle 1.0",
        "HORizontal:SCAle 2.0E-3",
        "ACQuire:MODe AVErage",  # 2026-12-22, within about a second
        # The sim's, not yet settled on the bench:
        "TRIGger:A:LEVel:CH1 1.0",
        "CH1:OFFSet 0.1",
        "CH1:COUPling AC",
        "CH1:POSition 1.0",
    ],
)
def test_stopped_changes_zero_count_and_keep_record(scope, change):
    # Bench 2026-12-13 13:29Z: each change zeroed NUMACq with the scope still
    # stopped and the record kept, anywhere from 0.05 to 1.0 s after the write; one
    # read straight after a V/div change still showed 1. The sim takes the 1.0 s.
    setup(scope)
    record = scope.sim.acquire()
    _, before = fetch(scope)
    scope.send(change)
    change_t = scope.clock.monotonic()
    assert scope.ask("ACQuire:NUMACq?") == "1"
    assert row_at(scope, change_t, 0.99)[2] == "1"
    scope.clock.sleep(0.01)
    assert row(scope) == ("0", "SAV", "0")
    assert scope.sim.record is record
    assert fetch(scope)[1] == before


def test_data_writes_keep_count(scope):
    # Bench 2026-12-13 13:29Z: a fetch, the DATa writes and HEADer OFF leave the
    # count alone.
    setup(scope)
    scope.sim.acquire()
    for command in (
        "DATa:SOUrce CH1",
        "DATa:COMPosition COMPOSITE_YT",
        "DATa:RESOlution FULL",
        "DATa:ENCdg RIBinary",
        "DATa:WIDth 1",
        "DATa:STARt 1",
        "DATa:STOP 125000",
        "HEADer OFF",
    ):
        scope.send(command)
    fetch(scope)
    scope.clock.sleep(1.5)
    assert row(scope) == ("0", "SAV", "1")


# The bench's preambles, as WAVFrm? sent them: CH1 before and after its V/div was
# doubled while stopped (2026-12-13 13:29Z, the same both times), and CH2 turned on
# after a record of CH1 (13:41Z).
BENCH_CH1_PREAMBLE = (
    '1;8;BIN;RI;MSB;"Ch1, DC coupling, 500.0mV/div, 1.000ms/div, 125000 points,'
    ' Sample mode";125000;Y;"s";80.0000E-9;-5.0000E-3;0;"V";20.0000E-3;0.0E+0;'
    "0.0E+0;COMPOSITE_YT;125000;200000000"
)
BENCH_CH2_WFID = (
    '"Ch2, AC coupling, 2.000mV/div, 1.000ms/div, 125000 points, Sample mode"'
)
BENCH_CH2_PREAMBLE = (
    f'1;8;BIN;RI;MSB;{BENCH_CH2_WFID};125000;Y;"s";80.0000E-9;-5.0000E-3;0;"V";'
    "80.0000E-6;0.0E+0;0.0E+0;COMPOSITE_YT;125000;200000000"
)


def test_preamble_describes_the_record(scope):
    # Bench 2026-12-13 13:29Z: after V/div or time/div was doubled while stopped,
    # WAVFrm? returned the same data and the same preamble as before: it describes
    # the record as acquired. The sim's matches the bench's, character for character.
    setup(scope, source="LINE")
    run(scope)
    scope.clock.sleep(2.5)
    fields, data = fetch(scope)
    assert ";".join(fields) == BENCH_CH1_PREAMBLE
    scope.send("CH1:SCAle 1.0")
    scope.send("HORizontal:SCAle 2.0E-3")
    scope.clock.sleep(0.5)
    assert scope.ask("CH1:SCAle?") == "1.0000"
    after, again = fetch(scope)
    assert ";".join(after) == BENCH_CH1_PREAMBLE
    assert again == data
    assert scope.ask("WFMOutpre:YMUlt?") == "20.0000E-3"
    assert scope.ask("WFMOutpre:XINcr?") == "80.0000E-9"


def test_channel_turned_on_later_returns_old_data(scope):
    # Bench 2026-12-13 13:41Z: CH2 turned on after a record of CH1 left the scope
    # stopped with NUMACq 0, and its WAVFrm? came back with a preamble of CH2's
    # settings now. The data is CH2's from the last record it was in, zeros if none.
    setup(scope, source="LINE")
    scope.send("SELect:CH4 OFF")
    run(scope)
    scope.clock.sleep(3.0)
    assert scope.sim.record.channels == frozenset({"CH1"})
    assert row(scope)[::2] == ("0", "1")
    scope.send("SELect:CH2 ON")
    scope.clock.sleep(1.0)
    assert row(scope)[::2] == ("0", "0")
    scope.send("DATa:SOUrce CH2")
    assert scope.ask("WFMOutpre:WFId?") == BENCH_CH2_WFID
    fields, data = fetch(scope, "CH2")
    assert ";".join(fields) == BENCH_CH2_PREAMBLE
    assert data == bytes(125000)
    assert kinds(scope.sim, "waveform")[-1].detail["acquisition"] is None
    # CH2 in an earlier record: its data from that one.
    scope.sim.signals["CH2"] = Signal("dc", amplitude_v=4e-3)
    scope.send("CH2:COUPling DC")
    run(scope)
    scope.clock.sleep(2.0)
    _, then = fetch(scope, "CH2")
    earlier = scope.sim.record
    scope.send("SELect:CH2 OFF")
    run(scope)
    scope.clock.sleep(2.0)
    assert "CH2" not in scope.sim.record.channels
    scope.send("SELect:CH2 ON")
    assert fetch(scope, "CH2")[1] == then
    served = kinds(scope.sim, "waveform")[-1].detail
    assert served["acquisition"] == earlier.id and served["current"] is False


def test_panel_single_mid_wait_restarts_the_record(scope):
    # Bench 2026-12-13 16:18Z: Single pressed while a Single waited in READY at
    # 0.1 s/div re-armed it, READY then ARMED (0.3 to 0.65 s) then READY, with the
    # count staying 0 and no event. The sim's stale READY lasts its 1.4 s.
    scope.events()
    setup(scope, tdiv="0.1")
    start = run(scope)
    assert row_at(scope, start, 2.1) == ("1", "READY", "0")
    scope.sim.press_single()
    press = scope.clock.monotonic()
    assert row_at(scope, press, 1.39) == ("1", "READY", "0")
    assert row_at(scope, press, 1.41) == ("1", "ARMED", "0")
    assert row_at(scope, press, 2.01) == ("1", "READY", "0")
    assert scope.events() == ("0", NO_EVENTS)
    [panel] = kinds(scope.sim, "panel")
    assert panel.detail == {"action": "single", "origin": "panel"}
    runs = kinds(scope.sim, "run")
    assert runs[-1].detail["origin"] == "panel" and runs[-1].detail["restart"]


def test_panel_force_is_a_remote_force(scope):
    # Bench 2026-12-13 16:18Z: Force Trig pressed while waiting in READY gave
    # READY, TRIG, then STATE 0 with the count reaching 1, the same WFId as a
    # remote force, and no event; the remote force beside it read [0.268, 1, TRIG],
    # [0.802, 0, TRIG, 1], [0.939, 0, SAV, 1].
    scope.events()
    setup(scope, tdiv="0.1")
    start = run(scope)
    scope.clock.sleep(2.1)
    scope.sim.press_force()
    press = scope.clock.monotonic()
    assert row_at(scope, press, 0.26)[:2] == ("1", "READY")
    assert row_at(scope, press, 0.28)[:2] == ("1", "TRIG")
    assert row_at(scope, press, 0.78)[:2] == ("0", "TRIG")
    assert row_at(scope, press, 1.45) == ("0", "SAV", "1")
    record = scope.sim.record
    assert record.forced and record.force_origin == "panel"
    assert record.start_t == pytest.approx(start)
    scope.send("DATa:SOUrce CH1")
    assert scope.ask("WFMOutpre:WFId?") == (
        '"Ch1, DC coupling, 500.0mV/div, 100.0ms/div, 125000 points, Sample mode"'
    )
    assert scope.events() == ("0", NO_EVENTS)
    assert [e.detail for e in kinds(scope.sim, "force")] == [
        {"origin": "panel", "outcome": "triggers"}
    ]


def test_panel_single_while_stopped_starts_a_single(scope):
    # Bench 2026-12-13 16:20Z: [5.626, 1, SAV, 0], [6.169, 1, ARMED, 0], [6.823,
    # 1, READY, 0] after the press, at 0.1 s/div.
    scope.events()
    setup(scope, tdiv="0.1")
    scope.send("ACQuire:STOPAfter RUNSTop")
    scope.sim.press_single()
    press = scope.clock.monotonic()
    assert row_at(scope, press, 0.05) == ("1", "SAV", "0")
    assert row_at(scope, press, 1.41) == ("1", "ARMED", "0")
    assert row_at(scope, press, 2.01) == ("1", "READY", "0")
    assert scope.ask("ACQuire:STOPAfter?") == "SEQ"
    assert scope.events() == ("0", NO_EVENTS)


def test_panel_run_stop(scope):
    # Bench 2026-12-13 16:20Z: Run/Stop pressed twice, run then stop: [5.726, 1,
    # SAV], [6.209, 1, ARMED], [6.851, 1, READY], [7.531, 0, SAV]. It is one
    # button: press_run() presses it, running a stopped scope and stopping a
    # running one; press_stop() presses it only while the scope runs.
    scope.events()
    setup(scope, tdiv="0.1")
    scope.sim.press_stop()  # stopped already: no press
    assert row(scope)[0] == "0" and not kinds(scope.sim, "panel")
    scope.sim.press_run()
    press = scope.clock.monotonic()
    assert row_at(scope, press, 2.01)[:2] == ("1", "READY")
    assert scope.ask("ACQuire:STOPAfter?") == "RUNST"
    scope.sim.press_stop()
    assert row(scope)[0] == "0"
    assert row_at(scope, press, 2.5)[:2] == ("0", "SAV")
    scope.sim.press_run()
    assert row(scope)[0] == "1"
    scope.sim.press_run()
    assert row(scope)[0] == "0"
    assert scope.events() == ("0", NO_EVENTS)
    actions = [e.detail for e in kinds(scope.sim, "panel")]
    assert actions == [
        {"action": "run_stop", "origin": "panel", "running": running}
        for running in (True, False, True, False)
    ]
    assert [e.detail["origin"] for e in kinds(scope.sim, "stop")] == ["panel"] * 2


def test_turn_acts_as_the_write_would(scope):
    # A knob turned at the panel changes the setting as its write would, zeroing
    # the count while stopped, with no command and no event.
    scope.events()
    setup(scope)
    record = scope.sim.acquire()
    commands = len(kinds(scope.sim, "command"))
    scope.sim.turn("CH1:SCAle", "1.0")
    assert len(kinds(scope.sim, "command")) == commands
    assert scope.ask("CH1:SCAle?") == "1.0000"
    scope.clock.sleep(1.0)
    assert row(scope) == ("0", "SAV", "0")
    assert scope.sim.record is record
    [panel] = kinds(scope.sim, "panel")
    assert panel.detail == {
        "action": "turn",
        "origin": "panel",
        "setting": "CH1:SCALE",
        "value": "1.0",
    }
    assert scope.events() == ("0", NO_EVENTS)
    for setting, value in (("CH9:SCAle", "1.0"), ("ACQuire:NUMACq", "3")):
        with pytest.raises(ValueError):
            scope.sim.turn(setting, value)


def test_a_change_during_a_running_single_restarts_it(scope):
    # Not yet settled on the bench: a change that would zero the count while
    # stopped restarts a running acquisition, the count zeroing 1.0 s later.
    setup(scope, tdiv="0.1")
    scope.sim.acquire()
    start = run(scope)
    assert row_at(scope, start, 2.1) == ("1", "READY", "0")
    scope.send("CH1:SCAle 1.0")
    change = scope.clock.monotonic()
    assert row_at(scope, change, 1.41) == ("1", "ARMED", "0")
    assert row_at(scope, change, 2.01) == ("1", "READY", "0")
    assert kinds(scope.sim, "run")[-1].detail == {
        "origin": "remote",
        "single": True,
        "restart": True,
    }


def test_a_triggered_single_records_the_crossing(scope):
    # The trigger is the source's first crossing of the level with the slope after
    # READY; the record's codes cross the level at the trigger point, 5 divisions
    # in. The codes decode to volts with the preamble: (code - YOFf) * YMUlt + YZEro.
    setup(scope)
    scope.sim.signals["CH1"] = SINE
    scope.send("TRIGger:A:LEVel:CH1 0.5")
    scope.clock.sleep(1.1)
    start = run(scope)
    scope.clock.sleep(2.0)
    record = scope.sim.record
    ready = start + 1.505
    phase = math.asin(0.5) / (2 * math.pi)  # the rising crossing, in cycles
    expected = (math.ceil(ready * 1000 - phase) + phase) / 1000
    assert record.trigger_t == pytest.approx(expected, abs=1e-9)
    fields, data = fetch(scope)
    y_mult, y_off, y_zero = (float(fields[i]) for i in (13, 14, 15))
    codes = struct.unpack(f"{len(data)}b", data)
    volts = [(c - y_off) * y_mult + y_zero for c in codes]
    middle = len(volts) // 2
    assert volts[middle] == pytest.approx(0.5, abs=0.05)
    assert volts[middle + 500] > volts[middle] > volts[middle - 500]  # rising
    assert max(volts) == pytest.approx(1.0, abs=0.05)
    assert min(volts) == pytest.approx(-1.0, abs=0.05)


def test_codes_follow_the_position_and_decode_to_volts(scope):
    # A steady 1 V at 500 mV/div, 2 divisions below the centre: codes near 0, and
    # YOFf -50 brings them back to 1 V.
    setup(scope)
    scope.send("CH1:POSition -2.0")
    scope.sim.signals["CH1"] = Signal("dc", amplitude_v=1.0)
    scope.sim.acquire()
    fields, data = fetch(scope)
    assert fields[14] == "-50.0000"
    codes = set(struct.unpack(f"{len(data)}b", data))
    assert codes <= {-1, 0, 1}
    volts = {(c - float(fields[14])) * float(fields[13]) for c in codes}
    assert all(v == pytest.approx(1.0, abs=0.025) for v in volts)


def test_codes_are_deterministic_and_differ_between_records():
    def record_codes(seed: int) -> tuple[bytes, bytes]:
        scope = Scope(seed=seed)
        setup(scope)
        scope.sim.signals["CH1"] = SINE
        scope.send("TRIGger:A:LEVel:CH1 0.5")
        out = []
        for _ in range(2):
            run(scope)
            scope.clock.sleep(2.0)
            out.append(fetch(scope)[1])
        return out[0], out[1]

    first, second = record_codes(0)
    assert record_codes(0) == (first, second)
    assert first != second
    assert record_codes(1)[0] != first


@pytest.mark.parametrize("single", [True, False])
def test_usb_replug_preserves_acquisition(scope, single):
    # Bench 2026-12-19. READY survives, or a continuous count advances.
    setup(scope, source="CH1" if single else "LINE")
    if not single:
        scope.send("ACQ:STOPA RUNST")
    before = row_at(scope, run(scope), 4)
    scope.sim.gone = True
    scope.clock.sleep(3)
    scope.sim.gone = False
    scope.reopen()
    after = row(scope)
    if single:
        assert before == after == ("1", "READY", "0")
    else:
        assert after[0] == "1" and int(after[2]) > int(before[2]) > 0


def test_panel_stop_during_a_ten_second_run_keeps_the_trace(scope):
    # Bench 2026-12-19. Stop about halfway into the fourth record.
    setup(scope, source="LINE", tdiv="1")
    scope.sim.press_run()
    scope.clock.sleep(36.7)
    last = scope.sim.record
    scope.sim.press_stop()
    assert scope.sim.record is last and last.complete
    assert scope.ask("ACQuire:NUMACq?") == "3"
    _, data = fetch(scope)
    assert len(data) == 125000 and b"\x80" not in data


def test_continuous_running_counts_each_acquisition_and_stop_keeps_it(scope):
    # Bench 2026-12-13 12:52Z: running (STOPAfter RUNSTop) counted acquisitions
    # (14 in one second in Average 16), and stopping kept the count.
    setup(scope, source="LINE")
    scope.send("ACQuire:STOPAfter RUNSTop")
    start = run(scope)
    scope.clock.sleep(4.0)
    assert int(scope.ask("ACQuire:NUMACq?")) >= 10
    scope.send("ACQuire:STATE STOP")
    scope.clock.sleep(1.0)
    done = [e for e in kinds(scope.sim, "acquisition") if e.detail["complete"]]
    assert int(scope.ask("ACQuire:NUMACq?")) == len(done)
    assert scope.sim.record.complete and scope.sim.record.id == done[-1].detail["id"]
    assert all(e.detail["origin"] == "remote" for e in kinds(scope.sim, "run"))
    assert start < scope.clock.monotonic()


def test_auto_running_at_a_fast_timebase_triggers_itself(scope):
    # Running in Auto with nothing to trigger on, the scope triggers itself (the
    # sim after 0.1 s in READY): TRIG:STATE? AUTO, and the records are untriggered.
    setup(scope, mode="AUTO")
    scope.send("ACQuire:STOPAfter RUNSTop")
    start = run(scope)
    scope.clock.sleep(2.0)
    acquisitions = [e for e in kinds(scope.sim, "acquisition") if e.t > start]
    assert acquisitions
    assert all(e.detail["untriggered"] for e in acquisitions)


def test_a_signal_set_while_waiting_triggers_after_it_is_set(scope):
    # A test sets a signal at a moment of the sim's clock: nothing before it saw
    # the signal, however long since the sim last heard from the host.
    setup(scope)
    scope.send("TRIGger:A:LEVel:CH1 0.5")
    scope.clock.sleep(1.0)
    start = run(scope)
    scope.clock.sleep(3.0)
    scope.sim.signals["CH1"] = SINE
    scope.clock.sleep(0.5)
    record = scope.sim.record
    assert start + 3.0 < record.trigger_t <= start + 3.001
    assert record.complete and not record.forced


def test_acquisitions_are_logged_with_their_times(scope):
    setup(scope, source="LINE")
    start = run(scope)
    scope.clock.sleep(2.0)
    [event] = [e for e in kinds(scope.sim, "acquisition") if e.t > start]
    record = scope.sim.record
    assert event.t == record.end_t
    assert event.detail == {
        "id": record.id,
        "start_t": record.start_t,
        "trigger_t": record.trigger_t,
        "end_t": record.end_t,
        "forced": False,
        "force_origin": None,
        "untriggered": False,
        "complete": True,
        "origin": "remote",
        "channels": ["CH1", "CH4"],
        "mode": "SAM",
    }
    assert kinds(scope.sim, "run")[-1].detail == {
        "origin": "remote",
        "single": True,
        "restart": False,
    }


# --- The log --------------------------------------------------------------------


def test_the_log_has_every_command_with_its_sequence_connection_and_time(scope):
    scope.clock.sleep(1.5)
    scope.send("SELect:CH1?")
    scope.read()
    scope.sim.reauthorize(USB)
    scope.reopen()
    scope.send("CH1:SCA 1.0")
    commands = kinds(scope.sim, "command")
    assert [c.detail["seq"] for c in commands] == [1, 2, 3]
    assert [c.detail["text"] for c in commands] == [
        "HEADER OFF",
        "SELect:CH1?",
        "CH1:SCA 1.0",
    ]
    assert [c.detail["headers"] for c in commands] == [
        ("HEADER",),
        ("SELECT:CH1?",),
        ("CH1:SCALE",),
    ]
    assert [c.detail["connection"] for c in commands] == [0, 0, 1]
    assert commands[1].t == scope.clock.monotonic()


# --- The driver's hook ----------------------------------------------------------


def scope_unit(unit_config):
    return unit_config(
        name="scope",
        driver="tek_mso2000",
        usb_serial="C000000",
        instrument_serial="C000000",
        limits={},
        wiring={},
    )


def test_the_hook_takes_the_serial_from_the_bench_file(unit_config, monkeypatch):
    monkeypatch.delenv("BEAMFIND_SIM_MODEL", raising=False)
    monkeypatch.delenv("BEAMFIND_SIM_FIRMWARE", raising=False)
    sim = simulator(scope_unit(unit_config), None, None, None)
    assert isinstance(sim, SimMSO2000)
    assert (sim.model, sim.firmware, sim.serial) == ("MSO2024B", "v1.56", "C000000")
    assert sim.channel_count == 4


def test_stall_after_makes_the_next_message_sleep(monkeypatch):
    # Test-only, as for the 2230's sim: after a message starting with stall_after
    # (as sent, or in the long form), the next handle call sleeps 60 s of real time.
    sleeps = []
    monkeypatch.setattr(tek_mso2000.time, "sleep", sleeps.append)
    scope = Scope(stall_after="ACQUIRE:STATE")
    scope.send("ACQ:STATE RUN")
    assert sleeps == []
    scope.send("*ESR?")
    assert sleeps == [60]
    scope.read()
    scope.send("*ESR?")
    assert sleeps == [60]


def test_kill_after_kills_the_process_after_the_message(monkeypatch):
    # Test-only: after handling a message starting with kill_after, the sim sends its
    # own process SIGKILL; the message has taken effect by then. If the kill
    # returns before the process dies (macOS), the thread waits there, holding the
    # sim's lock, so nothing more reaches the scope.
    kills = []
    scope = Scope(kill_after="SELect:CH1")

    def kill(pid: int, sig: int) -> None:
        kills.append((pid, sig, scope.sim.channels["CH1"].on))

    def pause() -> None:
        # Another thread must find the lock taken while SIGKILL is pending.
        with ThreadPoolExecutor(max_workers=1) as other:
            held = not other.submit(scope.sim._mutex.acquire, False).result()
        kills.append(("pause", held))
        raise ProcessDied

    monkeypatch.setattr(tek_mso2000.os, "kill", kill)
    monkeypatch.setattr(tek_mso2000.signal, "pause", pause)
    scope.send("SELect:CH2 ON")
    assert kills == []
    with pytest.raises(ProcessDied):
        scope.send("SELect:CH1 ON")
    assert kills == [(os.getpid(), signal.SIGKILL, True), ("pause", True)]


class ProcessDied(Exception):
    """Stop the simulated scope where the process would die."""


def test_the_hook_takes_model_and_firmware_from_the_environment(
    unit_config, monkeypatch, tmp_path
):
    monkeypatch.setenv("BEAMFIND_SIM_MODEL", "DPO2002B")
    monkeypatch.setenv("BEAMFIND_SIM_FIRMWARE", "v1.20")
    state_file = tmp_path / "scope.json"
    sim = simulator(scope_unit(unit_config), state_file, None, None)
    assert (sim.model, sim.firmware, sim.channel_count) == ("DPO2002B", "v1.20", 2)
    sim.handle(b"*IDN?\n")
    assert not state_file.exists()  # the state file is ignored


# --- SIM_ASSUMPTIONS ------------------------------------------------------------

# Each SIM_ASSUMPTIONS entry, by its opening words, and the bench runs that settled it,
# as its "Settled on the bench (...)" names them (None: not yet settled).
SETTLED_BY = {
    "Identity:": "2026-12-13 12:52Z",
    "Other models:": None,
    "Units:": "2026-12-29",
    "Invert:": "2026-12-29",
    "A change of the unit": "2026-12-29",
    "Reply spellings:": "2026-12-13 12:52Z",
    "Headers on:": None,
    "Recognition:": None,
    "Arguments:": None,
    "Rounding:": None,
    "Channel limits:": None,
    "Saved channels:": None,
    "Record length:": None,
    "Digital settings:": "2026-12-21",
    "Digital defaults:": None,
    "Digital timebase:": None,
    "Digital transfer:": "2026-12-21 and 2026-12-22",
    "Digital safety:": None,
    "Digital samples:": None,
    "Messages:": None,
    "Events:": "2026-12-13 12:52Z, 13:06Z, 13:10Z and 13:13Z",
    "Event details:": None,
    "Interrupted replies:": "2026-12-09 and 2026-12-13 13:13Z",
    "A reply still coming": None,
    "SET?:": "2026-12-13 13:06Z",
    "Digital setup:": "2026-12-21",
    "Digital replay:": None,
    "Restore:": "2026-12-13 13:06Z and 13:30Z",
    "Restore details:": None,
    "Labels:": None,
    "Screenshots:": "2026-12-09 and 2026-12-13 13:33Z",
    "Screenshot details:": None,
    "WFMOutpre on an off channel:": "2026-12-13 13:10Z",
    "Other queries on an off channel:": None,
    "A late reply:": "2026-12-13 13:36Z",
    "An unanswered read:": None,
    "Recovery:": "2026-12-13 13:10Z and 13:36Z",
    "Hung writes:": "2026-12-13 13:10Z and 13:36Z",
    "Hang details:": None,
    "A clear:": None,
    "An unavailable composition:": "2026-12-13 13:13Z",
    "Waveform replies:": None,
    "Transfer times:": "2026-12-13 13:06Z, 13:13Z and 13:29Z",
    "Transfer pacing:": None,
    "Power cycle:": "2026-12-09",
    "Power-cycle details:": None,
    "A new sim:": None,
    "The panel lock:": None,
    "Counting:": None,
    "Trigger states:": None,
    "Auto and roll:": "2026-12-13 12:55Z",
    "Forces:": "2026-12-13 13:06Z and 13:29Z",
    "Stopped changes:": "2026-12-13 12:53Z, 13:29Z and 13:30Z, and 2026-12-22",
    "Stop in READY:": None,
    "No recording:": "2026-12-22",
    "No recording, guesses:": None,
    "USB replug:": "2026-12-19",
    "Records as acquired:": "2026-12-13 13:29Z and 13:41Z, and 2026-12-23",
    "Panel presses:": "2026-12-13 16:18Z and 16:20Z",
    "Acquisition timing:": None,
    "Triggering:": None,
    "Logic settings:": "2026-12-21 and 2026-12-22",
    "Logic firing:": "2026-12-22 and 2026-12-23",
    "Logic triggering:": None,
    "Other changes:": None,
    "Stops and runs:": None,
    "Record data:": None,
    "Panel details:": None,
    "Timing:": None,
}


@pytest.mark.parametrize("delay,observed", [(5, 1.38), (0, 5.99)])
def test_remote_single_fill_covers_december_19_observations(scope, delay, observed):
    # 1 s/div, trigger at the left edge or in the centre. The sim uses the
    # slowest observed overhead, so both readings fit inside its fill budget.
    setup(scope, tdiv="1")
    scope.send(f"HOR:DEL:TIM {delay}")
    start = run(scope)
    pre = 5 - delay
    assert pre <= observed <= pre + scope.sim.fill_s
    assert row_at(scope, start, pre + scope.sim.fill_s - 0.01)[1] == "ARMED"
    assert row_at(scope, start, pre + scope.sim.fill_s + 0.01)[1] == "READY"
    timing = next(a for a in SIM_ASSUMPTIONS if a.startswith("Acquisition timing:"))
    assert "2026-12-19" in timing and f"{observed} s" in timing


def test_sim_assumptions_name_what_settles_them():
    # Plan 1's rule, reused: each entry says once whether the bench has settled it,
    # a settled one names the dated bench runs that did, as SETTLED_BY has them, and
    # none names anything internal.
    found = {}
    for assumption in SIM_ASSUMPTIONS:
        keys = [key for key in SETTLED_BY if assumption.startswith(key)]
        assert len(keys) == 1, assumption
        settled = re.findall(r"Settled on the bench \(([^)]*)\)\.", assumption)
        assert assumption.count("Settled on the bench") == len(settled), assumption
        unsettled = assumption.count("Not yet settled on the bench")
        assert len(settled) + unsettled == 1, assumption
        assert not INTERNAL.search(assumption), assumption
        assert keys[0] not in found, assumption  # each opening once
        found[keys[0]] = settled[0] if settled else None
    assert found == SETTLED_BY


def test_no_real_serial_anywhere():
    sim = Path(__file__).resolve().parents[2] / "src/beamfind/sim"
    for path in (
        Path(__file__),
        sim / "tek_mso2000.py",
        sim / "_tek_mso2000_wire.py",
        ASSUMPTIONS / "tek_mso2000.txt",
    ):
        assert not re.search(r"C0(?!00000)\d{5}", path.read_text()), path


def test_gain_preserves_input_scale_on_both_channels(scope):
    # Bench 2026-12-19, changing the ratio in both directions.
    scope.send("CH1:PRO:GAIN 0.1")
    assert float(scope.ask("CH1:SCA?")) == 5
    scope.send("CH3:PRO:GAIN 0.1;:CH3:SCA 1;:CH3:PRO:GAIN 1")
    assert float(scope.ask("CH3:SCA?")) == 0.1


@pytest.mark.parametrize(
    "gain,accepted",
    [("3.571429E-01", 0.5), ("0.29", 0.2), ("1e-8", 0.0001), ("15", 10)],
)
def test_gain_snaps_without_an_event(scope, gain, accepted):
    # Bench 2026-12-19 saw 2.8x become 2x. The extreme ratios are guesses.
    scope.events()
    scope.send(f"CH1:PRO:GAIN {gain}")
    assert float(scope.ask("CH1:PRO:GAIN?")) == accepted
    assert scope.events() == ("0", NO_EVENTS)


def test_reset_uses_the_input_scale_from_the_restore_experiment(scope):
    # Bench 2026-12-19. The found settings on December 13 were not a reset.
    scope.port.set_timeout(30000)
    scope.send("*RST")
    assert float(scope.ask("CH1:SCA?")) == 0.1


def test_restore_applies_offset_after_probe_gain_and_before_scale(scope):
    # Bench 2026-12-19. The offset hits the reset band's limit at the saved gain.
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("CH1:PRO:GAIN 0.5;:CH1:SCA 1;:CH1:OFFS 20")
    assert float(scope.ask("CH1:OFFS?")) == 20
    learn = scope.ask("SET?")
    scope.send("CH1:PRO:GAIN 1;:CH1:SCA 0.1;:CH1:OFFS 0")
    scope.send(learn)
    assert float(scope.ask("CH1:PRO:GAIN?")) == 0.5
    assert float(scope.ask("CH1:SCA?")) == 1
    assert float(scope.ask("CH1:OFFS?")) == 2
    assert scope.events() == ("0", NO_EVENTS)
    paths = resolve(learn)
    order = [paths.index(f":CH1:{node}") for node in ("PRO:GAIN", "OFFS", "POS", "SCA")]
    assert order == sorted(order)


def test_gain_and_scale_keep_input_settings_within_limits(scope):
    # SIM_ASSUMPTIONS, input limits from pp. 2-102, 2-105.
    ch = scope.sim.channels["CH2"]
    scope.send("CH2:PRO:GAIN 0.1")
    assert ch.scale == 0.02
    scope.send("CH2:SCA 50")
    scope.send("CH2:OFFS -250")
    assert (ch.scale, ch.offset) == (50, -250)
    scope.sim.turn("CH2:PRO:GAIN", "1")
    assert (ch.scale, ch.offset) == (5, -25)
    scope.send("CH2:SCA 0.2001")  # truncated to the lower band's endpoint
    assert (ch.scale, ch.offset) == (0.2, -1)
    scope.sim.turn("CH2:PRO:GAIN", "0.1")
    assert (ch.scale, ch.offset) == (2, -10)


@pytest.mark.parametrize(
    "scale,limit,sign",
    [
        (0.2, 1, -1),  # Accept -1 V and refuse -1.00001 V.
        (0.202, 25, -1),  # Accept -25 V and refuse -25.00001 V.
        (0.2, 1, 1),  # Accept +1 V and refuse +1.00001 V.
        (0.202, 25, 1),  # Accept +25 V and refuse +25.00001 V.
    ],
)
def test_sim_refuses_the_first_offset_outside_the_band(scope, scale, limit, sign):
    scope.events()
    scope.send(f"CH1:SCA {scale}")
    scope.send(f"CH1:OFFS {sign * limit}")
    assert scope.events() == ("0", NO_EVENTS)
    scope.send(f"CH1:OFFS {sign * (limit + 0.00001)}")
    assert '222,"Data out of range' in scope.events()[1]
    assert scope.sim.channels["CH1"].offset == sign * limit


def test_gain_preserves_the_input_offset_band(scope):
    scope.send("CH1:SCA 0.4")
    scope.send("CH1:OFFS 20")
    scope.send("CH1:PRO:GAIN 0.5")
    ch = scope.sim.channels["CH1"]
    assert (ch.scale, ch.offset) == (0.8, 40)
    with pytest.raises(ValueError, match="Data out of range"):
        scope.sim.turn("CH1:OFFS", "50.00001")


def test_learn_offsets_clip_before_a_malformed_scale(scope):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("CH2:PRO:GAIN 0.1")
    scope.send("CH2:SCA 3")
    scope.send("CH2:OFFS 20")
    learn = scope.ask("SET?")
    assert learn.index(":CH2:OFFS ") < learn.index(":CH2:SCA ")
    scope.send(learn)
    assert scope.events() == ("0", NO_EVENTS)
    ch = scope.sim.channels["CH2"]
    assert (ch.gain, ch.scale, ch.offset) == (0.1, 3, 10)
    # A failure on CH1 interrupts the restore before CH2's valid scale.
    scope.send(learn.replace(":CH1:SCA 500.0000E-3", ":CH1:SCA bad"))
    assert scope.events()[0] != "0"
    ch = scope.sim.channels["CH2"]
    assert ch.scale == 0.02 and ch.offset == 10
    # A malformed scale fails at its own place after PRO:GAIN and OFFS.
    scope.send(learn.replace(":CH2:SCA 3.0000", ":CH2:SCA bad"))
    assert "104," in scope.events()[1]
    ch = scope.sim.channels["CH2"]
    assert ch.scale == 0.02 and ch.offset == 10


@pytest.mark.parametrize(
    "channel,running,panel",
    [
        ("CH2", False, False),  # Remote change in the low band zeroes the count.
        ("CH2", True, True),  # Panel change restarts once in the low band.
        ("CH1", False, True),  # Panel change rescales the offset and keeps the record.
        ("CH1", True, False),  # Remote change rescales the offset and restarts once.
    ],
)
def test_gain_is_a_vertical_change(scope, channel, running, panel):
    scope.send(f"SEL:{channel} ON")
    if channel == "CH1":
        scope.send("CH1:OFFS 20")
    else:
        scope.send("CH2:SCA 0.01")
    record = scope.sim.acquire()
    if running:
        scope.send("ACQ:STATE RUN")
    runs = len(kinds(scope.sim, "run"))
    if panel:
        scope.sim.turn(f"{channel}:PRO:GAIN", "0.1")
    else:
        scope.send(f"{channel}:PRO:GAIN 0.1")
    ch = scope.sim.channels[channel]
    assert (ch.scale, ch.offset) == ((0.1, 0) if channel == "CH2" else (5, 200))
    # Refuse the next offset outside the new band without another restart.
    with pytest.raises(ValueError, match="Data out of range"):
        scope.sim.turn(
            f"{channel}:OFFS", "10.00001" if channel == "CH2" else "250.00001"
        )
    if running:
        assert len(kinds(scope.sim, "run")) == runs + 1
        assert kinds(scope.sim, "run")[-1].detail["restart"]
    else:
        scope.clock.sleep(scope.sim.zero_lag_s + 0.1)
        assert scope.sim.record is record
        assert scope.ask("ACQ:NUMACQ?") == "0"


def test_only_an_actual_gain_change_restarts_acquisition(scope):
    scope.sim.acquire()
    scope.send("CH1:PRO:GAIN 0.5")
    scope.clock.sleep(scope.sim.zero_lag_s + 0.1)
    assert scope.ask("ACQ:NUMACQ?") == "0"
    scope.send("ACQ:STATE RUN")
    runs = len(kinds(scope.sim, "run"))
    scope.send("CH1:PRO:GAIN 0.5")
    scope.send("CH1:PRO:GAIN 0")
    assert "222," in scope.events()[1]
    assert len(kinds(scope.sim, "run")) == runs


@pytest.mark.parametrize(
    "with_rst,gain,accepted,offset",
    [
        (True, "5.882353E-02", 0.05, 20),  # Positive clip at the reset limit.
        (True, "0.6666667", 0.5, -1.499999),  # Fine negative offset after reset.
        (False, "0.6666667", 0.5, -1.499999),  # Same fine offset without reset.
        (False, "3", 2, 0.25),  # In range at a gain above one.
    ],
)
def test_saved_offset_follows_snapped_gain(scope, with_rst, gain, accepted, offset):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send(f"CH1:PRO:GAIN {gain};:CH1:SCA 0.1;:CH1:OFFS {offset}")
    learn = scope.ask("SET?")
    scope.send("CH1:PRO:GAIN 1;:CH1:SCA 0.01;:CH1:OFFS 0")
    scope.send(learn if with_rst else learn.removeprefix("*RST;"))
    assert scope.events() == ("0", NO_EVENTS)
    ch = scope.sim.channels["CH1"]
    assert ch.gain == accepted
    assert ch.offset == pytest.approx(max(-1 / accepted, min(offset, 1 / accepted)))
    assert ch.scale == 0.1
    scope.send(f"CH1:OFFS {1 / accepted + 0.001}")
    assert "222," in scope.events()[1]


@pytest.mark.parametrize(
    "case",
    [
        "damaged",  # A damaged saved offset clips and replay continues.
        "extra",  # An explicit write fails and drops the following position.
        "query",  # A trailing query sees the restored offset.
        "reset",  # A trailing reset clears the restored offset.
    ],
)
def test_restored_offsets_follow_message_order(scope, case):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("CH1:OFFS 0.5")
    scope.send("CH1:POS 3")
    learn = scope.ask("SET?")
    assert ":CH1:OFFS 500.0000E-3" in learn
    if case == "damaged":
        scope.send(learn.replace(":CH1:OFFS 500.0000E-3", ":CH1:OFFS 500.0000"))
        assert scope.events() == ("0", NO_EVENTS)
        assert scope.sim.channels["CH1"].offset == 1
        assert scope.sim.channels["CH1"].position == 3
    elif case == "extra":
        scope.send(learn + ";:CH1:OFFS 100;:CH1:POS 2")
        assert "222," in scope.events()[1]
        assert scope.sim.channels["CH1"].offset == 0.5
        assert scope.sim.channels["CH1"].position == 3
    elif case == "query":
        assert float(scope.ask(learn + ";:CH1:OFFS?")) == 0.5
        assert scope.events() == ("0", NO_EVENTS)
    else:
        scope.send(learn + ";*RST")
        assert scope.sim.channels["CH1"].offset == 0
        assert scope.events() == ("0", NO_EVENTS)


@pytest.mark.parametrize("with_rst", [True, False])
def test_saved_offset_uses_its_own_band_before_later_settings(scope, with_rst):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("CH1:SCA 0.2")
    scope.send("CH1:OFFS -1")
    scope.send("CH2:OFFS 0.5")
    learn = scope.ask("SET?")
    if not with_rst:
        learn = learn.removeprefix("*RST;")
    scope.send("CH1:OFFS 0")
    scope.send("CH2:OFFS 0")
    scope.send("CH1:SCA 0.5")
    assert ":CH1:OFFS -1.0000" in learn
    scope.send(learn.replace(":CH1:OFFS -1.0000", ":CH1:OFFS -1.00001") + ";:CH1:SCA 1")
    assert scope.events() == ("0", NO_EVENTS)
    assert scope.sim.channels["CH1"].offset == -1
    assert scope.sim.channels["CH2"].offset == 0.5
    assert scope.sim.channels["CH1"].scale == 1
    scope.send(learn + ";:CH1:SCA 1;:CH1:OFFS 2")
    assert scope.events() == ("0", NO_EVENTS)
    assert scope.sim.channels["CH1"].offset == 2


def test_reset_discards_a_pending_restore_run(scope):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("ACQ:STATE RUN")
    learn = scope.ask("SET?")
    scope.send("ACQ:STATE STOP")
    scope.send(learn + ";*RST")
    assert not scope.sim.running
    assert scope.events() == ("0", NO_EVENTS)


def test_bad_saved_scale_cannot_authorize_a_wider_offset(scope):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("CH2:SCA 1")
    scope.send("CH2:OFFS 1.00001")
    scope.send("CH3:OFFS 0.5")
    learn = scope.ask("SET?")
    assert ":CH2:SCA 1.0000" in learn
    scope.send(learn.replace(":CH2:SCA 1.0000", ":CH2:SCA bad"))
    assert "104," in scope.events()[1]
    assert scope.sim.channels["CH2"].offset == 1
    assert scope.sim.channels["CH3"].offset == 0.5


def test_refused_learned_offset_cancels_pending_run(scope):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send("ACQ:STATE RUN")
    learn = scope.ask("SET?")
    scope.send("ACQ:STATE STOP")
    scope.send(learn.replace(":CH1:OFFS 0.0E+0", ":CH1:OFFS bad"))
    assert "104," in scope.events()[1]
    assert not scope.sim.running


# --- Digital lines (bench 2026-12-21, MSO2024B v1.56) ----------------------------


def test_digital_thresholds_share_a_pod_and_round_to_twenty_mv(scope):
    scope.events()
    scope.send("D12:THREshold ECL")
    for command, expected in (
        ("D3:THREshold 25", "20.0000"),
        ("D0:THREshold -25", "-20.0000"),
        ("TRIGger:A:LEVel:D7 2.48", "2.4800"),
        ("TRIGger:A:LOGIc:THReshold:D0 2.51", "2.5200"),
        ("D0:THREshold 0.013", "20.0000E-3"),
        ("D0:THREshold TTL", "1.4000"),
    ):
        scope.send(command)
        for i in range(16):
            value = expected if i < 8 else "-1.3000"
            assert scope.ask(f"D{i}:THREshold?") == value
            assert scope.ask(f"TRIGger:A:LEVel:D{i}?") == value
            assert scope.ask(f"TRIGger:A:LOGIc:THReshold:D{i}?") == value
    assert scope.events() == ("0", NO_EVENTS)


@pytest.mark.parametrize(
    ("before", "message", "pod"),
    [
        # The LOW and SETH aliases were seen only in SET?. A standalone write must
        # not change the pod, even in a message containing a reset.
        ("D12:THRE ECL", "TRIG:A:LOW:D8 5", "-1.3000"),
        ("D12:THRE ECL", "TRIG:A:SETH:THR:D8 5", "-1.3000"),
        ("D12:THRE ECL", "*RST;:TRIG:A:SETH:THR:D8 5", "1.4000"),
        # Nor can one change which headers the setup before it needs. The first
        # setup has no optional SETH group of its own, and the second has one.
        ("DAT:STOP 100", "{setup};:TRIG:A:SETH:THR:D8 5", "1.4000"),
        ("D8:THRE 2;:TRIG:A:TYP LOG", "{setup};:TRIG:A:LOW:D8 5", "2.0000"),
    ],
)
def test_threshold_aliases_are_undefined_outside_a_setup(scope, before, message, pod):
    scope.port.set_timeout(30000)
    scope.events()
    scope.send(before)
    stop = scope.ask("DAT:STOP?")
    scope.send(message.format(setup=scope.ask("SET?")))
    header = message.rpartition(";")[2].removesuffix(" 5")
    assert scope.events() == ("32", f'113,"Undefined header; {header}"')
    assert scope.ask("D15:THRE?") == pod
    if "{setup}" in message:
        assert scope.ask("DAT:STOP?") == stop


def test_headers_of_absent_digital_lines_are_undefined(scope):
    dpo = Scope(model="DPO2012B", channels=2)
    for target, header in (
        (scope, "SELect:D16"),
        (dpo, "D0:THREshold"),
        (dpo, "SELect:D1"),
        (dpo, "TRIGger:A:LEVel:D2"),
        (dpo, "HORizontal:DIGital:RECOrdlength:MAIN"),
    ):
        target.events()
        target.send(header + "?")
        assert target.idle()
        assert target.events() == ("32", f'113,"Undefined header; {header}"')


DIGITAL_PREAMBLE = (
    '4;32;BIN;RP;MSB;"Digital, unknown coupling, 200.0us/div, 125000 points,'
    ' Digital mode";125000;Y;"s";16.0000E-9;-1.0000E-3;0;"State";1.0000;'
    "0.0E+0;0.0E+0;SINGULAR_YT;125000;0"
)


def test_digital_collection_sends_all_sixteen_bits_at_width_four(scope):
    sim = scope.sim
    scope.events()
    scope.send("HORizontal:SCAle 200e-6;:SELect:D8 ON;:DATa:WIDth 2")
    scope.send("DATa:SOUrce DIGital")
    assert scope.ask("DATa:SOUrce?") == "DIG"
    # Selecting the lines sets the width, and no other is taken.
    for width in (1, 2):
        scope.send(f"DATa:WIDth {width}")
        refusal = f'528,"Parameter out of range; DATa:WIDth {width}"'
        assert scope.events() == ("16", refusal)
        assert scope.ask("DATa:WIDth?") == "4"
    assert scope.ask("DATa:COMPosition:AVAILable?") == "SINGULAR_YT"
    scope.send("DATa:COMPosition SINGULAR_YT;ENCdg RPBinary")
    record = sim.acquire()
    fields, data = fetch(scope, "DIG")
    assert ";".join(fields) == DIGITAL_PREAMBLE
    # Each line has its own square wave, whether or not it's on.
    assert len(data) == 4 * 125000
    words = struct.unpack_from(">512I", data)
    assert max(words) < 65536
    traces = [bytes((word >> i) & 1 for word in words) for i in range(16)]
    assert len(set(traces)) == 16 and all(set(t) == {0, 1} for t in traces)
    assert data == sim._record_codes(record, "DIG")
    [event] = kinds(sim, "waveform")
    assert event.detail["source"] == "DIG"
    assert event.detail["acquisition"] == record.id and event.detail["current"]
    scope.send("DATa:SOUrce CH1")
    assert scope.ask("DATa:WIDth?") == "2" and scope.ask("DATa:ENCdg?") == "RPB"


def test_a_digital_record_keeps_the_signals_and_settings_it_was_taken_with(scope):
    sim = scope.sim
    scope.send("SELect:D8 ON")
    sim.acquire()
    scope.send("SELect:D8 OFF;:HORizontal:SCAle 200e-6")
    scope.send("DATa:COMPosition SINGULAR_YT;ENCdg RPBinary;SOUrce DIGital")
    # One pulse per bit at its own sample, taken with every line off.
    for i in range(16):
        sim.set_digital_signal(f"D{i}", ((i, 3.3), (i + 1, 0)))
    scope.send('D0:LABel "DAV"')
    record = sim.acquire()
    scope.send("SELect:D8 ON")
    sim.set_digital_signal("D0", ())
    scope.send('D0:LABel "";:D0:THREshold 4;:HORizontal:SCAle 1e-6')
    assert record.digital.lines["D0"].label == "DAV"
    assert not record.digital.lines["D0"].on
    assert scope.ask("WFMOutpre:RECOrdlength?") == "125000"
    fields, data = fetch(scope, "DIG")
    assert ";".join(fields) == DIGITAL_PREAMBLE
    pulses = struct.pack(">16I", *(1 << i for i in range(16)))
    assert data == pulses + bytes(4 * (125000 - 16))
    # The new signals and threshold are in the next record.
    sim.acquire()
    words = struct.unpack_from(">16I", fetch(scope, "DIG")[1])
    assert words == (0,) * 8 + tuple(1 << i for i in range(8, 16))


@pytest.mark.parametrize(
    ("settings", "command", "unmodelled"),
    [
        ("SOU DIG;COMP SINGULAR_YT;RESO REDU", "WAVFrm?", "REDU"),
        ("SOU DIG", "WAVFrm?", "COMPOSITE_YT"),
        ("SOU DIG;COMP COMPOSITE_ENV", "WAVFrm?", "COMPOSITE_ENV"),
        ("SOU CH1;ENC RPB", "WFMOutpre:BN_Fmt?", "RPB"),
        ("SOU CH1;ENC RPB", "WFMOutpre?", "RPB"),
        ("SOU CH1;ENC RPB", "WAVFrm?", "RPB"),
        ("SOU CH1", "DATa:SOUrce D8", "D8"),
    ],
)
def test_digital_transfer_the_bench_hasnt_shown_is_not_modelled(
    scope, settings, command, unmodelled
):
    scope.send("SELect:CH1 ON;D0 ON;D8 ON;:DATa:" + settings)
    for setting in settings.split(";"):
        header, _, value = setting.partition(" ")
        assert scope.ask(f"DATa:{header}?") == value
    scope.sim.acquire()
    with pytest.raises(SimNotModelled, match=unmodelled):
        scope.send(command)
    assert kinds(scope.sim, "waveform") == []


def test_digital_record_queries_hang_with_every_line_off(scope):
    scope.events()
    scope.send("SELect:D0 ON;:DATa:SOUrce DIGital;COMPosition SINGULAR_YT")
    scope.sim.acquire()
    scope.send("SELect:D0 OFF")
    # The bench always left a line on. Assume a hang even with a saved record.
    for query in (
        "DATa:COMPosition:AVAILable?",
        "WFMOutpre:RECOrdlength?",
        "WFMOutpre?",
        "WAVFrm?",
    ):
        scope.send(query)
        assert scope.sim.stalled and scope.idle()
        scope.sim.reauthorize(USB)
        scope.reopen()
        assert scope.events() == (
            "20",
            f'2244,"Source waveform is not active; {query}",420,"Query UNTERMINATED"',
        )


def assert_d0_pulse_at_trigger(scope):
    fields, data = fetch(scope, "DIG")
    trigger = -float(fields[10]) / float(fields[9])
    assert trigger == pytest.approx(62500, abs=1e-6)
    words = struct.unpack_from(">17I", data, 4 * (round(trigger) - 1))
    assert [word & 1 for word in words] == [0] + [1] * 15 + [0]


def test_digital_edge_trigger_fires_on_the_lines_crossing(scope):
    setup(scope, source="D8", tdiv="200e-6")
    scope.send("SELect:D8 ON;:DATa:COMPosition SINGULAR_YT")
    assert scope.ask("TRIGger:A:EDGE:SOUrce?") == "D8"
    assert scope.ask("TRIGger:A:LEVel?") == "1.4000"
    sim = scope.sim
    sim.set_digital_signal("D8", ((5, 1), (19, 3), (29, 0)))
    for slope, sample, pair in (("RISe", 19, (0, 256)), ("FALL", 29, (256, 0))):
        scope.send(f"TRIGger:A:EDGE:SLOpe {slope}")
        start = run(scope)
        scope.clock.sleep(3)
        assert sim.record.trigger_t == pytest.approx(
            start + 1.501 + sample * 16e-9, abs=1e-10
        )
        data = fetch(scope, "DIG")[1]
        assert (
            tuple(w & 256 for w in struct.unpack_from(">2I", data, 4 * 62499)) == pair
        )
    scope.send("D15:THREshold 4")
    assert row_at(scope, run(scope), 3) == ("1", "READY", "0")
    scope.send("ACQ:STATE STOP")

    # At the default slow timebase assume a digital edge Single waits even
    # in Auto. Its trigger must be a crossing, including on a default input.
    scope.send("SEL:D0 ON;:TRIG:A:EDGE:SOU D0;SLO RIS;:TRIG:A:MOD AUTO")
    scope.send("HOR:SCA 40e-3")
    start = run(scope)
    assert row_at(scope, start, 3) == ("0", "SAV", "1")
    assert sim.record.trigger_t == pytest.approx(start + 1.7 + 5 * 3.2e-6, abs=1e-10)
    scope.send("D0:THRE 4")
    assert row_at(scope, run(scope), 3) == ("1", "READY", "0")


@pytest.mark.parametrize(
    ("trigger", "origin", "state", "pulse", "after"),
    [
        # A force latched in ARMED fires as the fill ends. That instant is
        # sample zero for the script, with half the record still before it.
        ("edge", "remote", "ARMED", 0, 1.501),
        ("logic", "panel", "ARMED", 0, 1.7),
        # READY begins at 1.7 s. A remote force at 1.75 s takes another
        # 0.27 s, or 100000 samples from READY at 3.2 us per sample.
        ("logic", "remote", "READY", 100000, 2.02),
    ],
)
def test_a_force_puts_the_scripts_start_at_the_trigger(
    scope, trigger, origin, state, pulse, after
):
    sim = scope.sim
    if trigger == "edge":
        setup(scope, source="D8", tdiv="200e-6")
        sim.set_digital_signal("D8", ())
    else:
        scope.send("TRIGger:A:TYPe LOGic;:TRIGger:A:LOGIc:INPut:D0 HIGH")
        scope.send("ACQuire:STOPAfter SEQuence")
    scope.send("SELect:D0 ON;:DATa:COMPosition SINGULAR_YT")
    sim.set_digital_signal("D0", ((pulse, 3.3), (pulse + 15, 0)))
    start = run(scope)
    assert row_at(scope, start, 1.45 if state == "ARMED" else 1.75) == ("1", state, "0")
    if origin == "panel":
        sim.press_force()
    else:
        scope.send("TRIGger FORCe")
    assert row_at(scope, start, 3) == ("0", "SAV", "1")
    assert sim.record.forced and sim.record.force_origin == origin
    assert sim.record.trigger_t == pytest.approx(start + after, abs=1e-10)
    assert_d0_pulse_at_trigger(scope)


def test_digital_length_halves_only_at_one_gs_per_second_with_both_pods(scope):
    # The bench read the settings at each combination. Fetching a half record
    # and enabling just one line per pod are inferences.
    for nominal in (100000, 1000000):
        scope.send(f"HORizontal:RECOrdlength {nominal}")
        for scale in (1e-8, 1e-6, 1e-4, 1e-3, 0.04):
            scope.send(f"HORizontal:SCAle {scale}")
            fast = scale <= nominal / 1e10
            length = nominal if fast else nominal * 5 // 4
            for count in (8, 16):
                for i in range(16):
                    scope.send(f"SELect:D{i} {int(i < count)}")
                factor = 2 if fast and count == 16 else 1
                rate = 1e9 if fast else length / (10 * scale)
                assert scope.ask("HORizontal:RECOrdlength?") == str(length)
                assert (
                    float(scope.ask("HORizontal:DIGital:RECOrdlength:MAIN?"))
                    == length / factor
                )
                assert float(
                    scope.ask("HORizontal:DIGital:SAMPLERate:MAIN?")
                ) == pytest.approx(rate / factor)
    for i in range(16):
        scope.send(f"SELect:D{i} {int(i in (0, 8))}")
    scope.send("HOR:SCA 1e-6;RECO 100000;:DAT:SOU DIG;ENC RPB")
    scope.send("DAT:COMP SINGULAR_YT")
    assert scope.ask("HOR:DIG:RECO:MAIN?") == "50.0000E+3"
    assert scope.ask("HOR:DIG:SAMPLER:MAIN?") == "500.0000E+6"
    scope.sim.acquire()
    scope.send("SEL:D8 OFF")
    assert scope.ask("HOR:DIG:RECO:MAIN?") == "100.0000E+3"
    assert scope.ask("HOR:DIG:SAMPLER:MAIN?") == "1.0000E+9"
    assert scope.ask("WFMOutpre:RECOrdlength?") == "50000"
    fields, data = fetch(scope, "DIG")
    assert fields[6] == fields[17] == "50000"
    assert fields[9] == "2.0000E-9" and len(data) == 50000 * 4
    scope.send("HOR:SCA 1e-3;RECO 1000000")
    scope.sim.acquire()
    assert scope.ask("WFMOutpre:RECOrdlength?") == "1250000"
    fields, data = fetch(scope, "DIG")
    assert fields[9] == "8.0000E-9" and len(data) == 5000000


def test_logic_trigger_settings_read_back(scope):
    scope.events()
    scope.send("TRIGger:A:TYPe LOGic")
    assert scope.ask("TRIGger:A:TYPe?") == "LOG"
    logic = "TRIGger:A:LOGIc:"
    for path, value, reply in (
        ("CLAss", "LOGIC", "LOGIC"),
        ("FUNCtion", "AND", "AND"),
        ("INPut:CH4", "X", "X"),
        ("INPut:D0", "HIGH", "HIGH"),
        ("INPut:CLOCk:SOUrce", "NONE", "NON"),
        ("PATtern:WHEn", "TRUe", "TRU"),
        ("PATtern:WHEn", "MOREThan", "MORET"),
        ("PATtern:WHEn", "LESSThan", "LESST"),
    ):
        scope.send(logic + path + " " + value)
        assert scope.ask(logic + path + "?") == reply
    limits = [
        logic + "PATtern:" + path
        for path in ("DELTatime", "WHEn:LESSLimit", "WHEn:MORELimit")
    ]
    assert scope.ask(limits[0] + "?") == "8.0000E-9"
    for header, value, expected in zip(
        limits, ("1e-9", "20", "70e-9"), ("2.0000E-9", "4.0000", "70.0000E-9")
    ):
        scope.send(f"{header} {value}")
        assert [scope.ask(h + "?") for h in limits] == [expected] * 3
    # Bench, 2026-12-22: the limit rounds to a whole ns, and the holdoff has 4 ns steps.
    for value, kept in (
        ("25", "25.0000"),
        ("2.5", "3.0000"),
        ("11.5", "12.0000"),
        ("123.4", "123.0000"),
    ):
        scope.send(f"{limits[0]} {value}e-9")
        assert scope.ask(limits[0] + "?") == f"{kept}E-9"
    for value, step in (("25", "24"), ("125", "124"), ("20", "20")):
        scope.send(f"TRIGger:A:HOLDoff:TIMe {value}e-9")
        assert scope.ask("TRIGger:A:HOLDoff:TIMe?") == f"{step}.0000E-9"
    # A line made the clock keeps its input (bench, 2026-12-21). A write of it then
    # leaves it X, as the bench read it once the clock was gone (2026-12-22). The
    # panel clears the clock instead (user manual p. 68).
    source, line = logic + "INPut:CLOCk:SOUrce", logic + "INPut:D0"
    scope.send(source + " D0")
    assert scope.ask(line + "?") == "HIGH"
    for value in ("X", "LOW"):
        scope.send(f"{line} {value}")
        assert (scope.ask(source + "?"), scope.ask(line + "?")) == ("D0", "X")
    scope.sim.turn(line, "LOW")
    assert (scope.ask(source + "?"), scope.ask(line + "?")) == ("NON", "LOW")
    assert scope.events() == ("0", NO_EVENTS)


def test_logic_trigger_waits_for_a_scripted_sample_even_in_auto(scope):
    sim = scope.sim
    scope.send("SELect:D0 ON;:TRIGger:A:TYPe LOGic;:TRIGger:A:LOGIc:INPut:D0 HIGH")
    scope.send("ACQ:STOPA SEQ;:DAT:COMP SINGULAR_YT")
    sim.set_digital_signal("D0", ((0, 3.3), (15, 0), (12500, 3.3), (12515, 0)))
    start = run(scope)
    assert row_at(scope, start, 1.45) == ("1", "ARMED", "0")
    assert row_at(scope, start, 3) == ("1", "READY", "0")
    assert row_at(scope, start, 6) == ("1", "READY", "0")
    scope.send("ACQ:STATE STOP")

    # A latched panel force wins this Single. The pending event must
    # still fire on the next Single, at the second pulse.
    sim.script_logic_trigger(12500)
    start = run(scope)
    assert row_at(scope, start, 1.45) == ("1", "ARMED", "0")
    sim.press_force()
    assert row_at(scope, start, 3) == ("0", "SAV", "1")
    assert sim.record.forced

    start = run(scope)
    assert row_at(scope, start, 1.72) == ("1", "READY", "0")
    assert row_at(scope, start, 1.75) == ("1", "TRIG", "0")
    assert row_at(scope, start, 3) == ("0", "SAV", "1")
    record = sim.record
    assert record.trigger_t == pytest.approx(start + 1.7 + 12500 * 3.2e-6, abs=1e-10)
    assert_d0_pulse_at_trigger(scope)
    assert not record.forced and not record.untriggered
    # "longer than" and "shorter than" fire as the pattern ends, 15 samples or 48 us
    # after its start (bench, 2026-12-22), and never if it lasted the wrong time.
    late = 15 * 3.2e-6
    for when, limit, fires in (
        ("MOREThan", "40e-6", True),
        ("LESSThan", "60e-6", True),
        ("LESSThan", "40e-6", False),
        ("MOREThan", "60e-6", False),
    ):
        scope.send("ACQ:STATE STOP")
        scope.send(f"TRIGger:A:LOGIc:PATtern:WHEn {when};DELTatime {limit}")
        sim.script_logic_trigger(12500)
        end = ("0", "SAV", "1") if fires else ("1", "READY", "0")
        assert row_at(scope, run(scope), 3) == end, (when, limit)
        if fires:
            assert sim.record.trigger_t - sim.record.start_t == pytest.approx(
                record.trigger_t - record.start_t + late, abs=1e-10
            )
    scope.send("ACQ:STOPA RUNST")
    assert row_at(scope, run(scope), 4) == ("1", "READY", "0")


def test_a_digital_lines_selection_and_label_keep_the_record(scope):
    scope.events()
    scope.send("SELect:CH1 ON")
    assert scope.ask("SELect:CONTROl?") == "CH1"
    scope.send("SELect:D0 ON")
    assert scope.ask("SELect:CONTROl?") == "D0"
    assert row(scope) == ("0", "SAV", "0")
    record = scope.sim.acquire()
    scope.send("DAT:COMP SINGULAR_YT")
    before = fetch(scope, "DIG")
    assert before[0][3:5] == ["RI", "MSB"]
    scope.send("SELect:D0 OFF")
    assert scope.ask("SELect:CONTROl?") == "CH1"
    scope.send("SELect:D0 ON")
    for label in ("A" * 30, "B" * 31, "it's ready"):
        scope.send(f'D0:LABel "{label}"')
        assert scope.ask("D0:LABel?") == f'"{label}"'
    with pytest.raises(ValueError):
        scope.sim.turn("D0:LABel", '"' + "A" * 32 + '"')
    assert fetch(scope, "DIG") == before
    assert scope.sim.record is record and row(scope) == ("0", "SAV", "1")


def digital_setup(scope) -> str:
    """Set the digital lines, a clocked logic trigger and their transfer, all away
    from the defaults, and return SET?."""
    scope.events()
    scope.send('SEL:CH1 ON;D0 ON;D8 ON;:D3:THRE 2;:D0:LAB "it\'s ready"')
    scope.send("TRIG:A:TYP LOG;:TRIG:A:LOGI:INP:D0 LOW;D8 X;CLOC:EDGE FALL;SOU D8")
    scope.send("TRIG:A:LOGI:PAT:WHE MORET;DELT 70e-9")
    assert scope.ask("TRIG:A:LOGI:INP:CLOC:SOU?") == "D8"
    scope.send("DAT:SOU DIG;ENC RPB")
    scope.port.set_timeout(30000)
    return scope.ask("SET?")


def test_set_lists_the_digital_settings_in_the_benchs_order(scope):
    learn = digital_setup(scope)
    paths = resolve(learn)
    values = dict(zip(paths, (part.partition(" ")[2] for part in split_units(learn))))
    for i in range(16):
        for path in (
            f":D{i}:THRE",
            f":TRIG:A:LEV:D{i}",
            f":TRIG:A:LOW:D{i}",
            f":TRIG:A:LOGI:THR:D{i}",
            f":TRIG:A:SETH:THR:D{i}",
        ):
            assert values[path] == ("2.0000" if i < 8 else "1.4000")
    order = [
        ":D0:THRE",
        ":D15:LAB",
        ":HOR:SCA",
        ":SEL:D0",
        ":SEL:CONTRO",
        ":TRIG:A:LEV:D0",
        ":TRIG:A:LOW:D0",
        ":TRIG:A:EDGE:SOU",
        ":TRIG:A:LOGI:CLA",
        ":TRIG:A:LOGI:THR:D0",
        ":TRIG:A:LOGI:INP:CH4",
        ":TRIG:A:LOGI:INP:CLOC:SOU",
        ":TRIG:A:LOGI:INP:D0",
        ":TRIG:A:LOGI:PAT:WHE",
        ":TRIG:A:LOGI:PAT:DELT",
        ":TRIG:A:SETH:THR:D0",
        ":DAT:ENC",
    ]
    assert [p for p in paths if p in order] == order
    assert ";CLOC:SOU D8;EDGE FALL;:TRIG:A:LOGI:INP:D0 LOW;" in learn
    assert ":DAT:ENC RPB;SOU DIG;" in learn


def test_a_setup_replay_restores_the_digital_settings(scope):
    learn = digital_setup(scope)
    scope.send("SEL:D0 OFF;:TRIG:A:TYP EDG;:DAT:SOU CH1;ENC RIB")
    scope.send(learn)
    assert scope.events() == ("0", NO_EVENTS)
    for query, reply in (
        ("SEL:D0?", "1"),
        ("SEL:CONTRO?", "D8"),
        ("D0:LAB?", '"it\'s ready"'),
        ("D7:THRE?", "2.0000"),
        ("TRIG:A:TYP?", "LOG"),
        ("TRIG:A:LOGI:INP:D0?", "LOW"),
        ("TRIG:A:LOGI:PAT:WHE?", "MORET"),
        ("TRIG:A:LOGI:PAT:DELT?", "70.0000E-9"),
        ("TRIG:A:LOGI:INP:CLOC:EDGE?", "FALL"),
        # D8's own X follows the clock in the setup, and doesn't clear it (bench,
        # 2026-12-22).
        ("TRIG:A:LOGI:INP:D8?", "X"),
        ("TRIG:A:LOGI:INP:CLOC:SOU?", "D8"),
        ("DAT:SOU?", "DIG"),
        ("DAT:ENC?", "RPB"),
    ):
        assert scope.ask(query) == reply, query
