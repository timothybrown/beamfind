"""SimMSO2000, the simulated Tektronix MSO/DPO2000 scope: its core.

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

import inspect
import itertools
import json
import os
import re
import signal
import struct
import zlib
from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock

from beamfind.sim import tek_mso2000
from beamfind.sim._tek_mso2000_wire import COMMON, TABLE
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import (
    SIM_ASSUMPTIONS,
    SimEvent,
    SimMSO2000,
    SimNotModelled,
    simulator,
)
from beamfind.transports.base import DeviceGone
from beamfind.transports.usbtmc import EOM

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
        ("TRIGger:A:LEVel:CH1 4.5", "TRIGger:A:LEVel:CH1?", "4.5000"),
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
    assert learn.startswith("*RST;:ACQ:STOPA RUNST;STATE 0;MOD SAM;NUMAV 16;")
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
    bench_headers = set(
        report["experiments"]["learn_string"]["read_stopped"]["headers"]
    )
    learn = Scope().ask("SET?")
    assert set(resolve(learn)) <= bench_headers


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


def test_restore_without_the_rst_is_silent_for_8_74_s(scope):
    # Bench 2026-12-13 13:30Z: 8.74 s with the *RST dropped.
    learn = scope.ask("SET?").removeprefix("*RST;")
    scope.send(learn)
    scope.port.set_timeout(30000)
    start = scope.clock.monotonic()
    scope.ask("*IDN?")
    assert scope.clock.monotonic() - start == pytest.approx(8.74, abs=0.02)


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
    # own process SIGKILL; the message has taken effect by then.
    kills = []
    scope = Scope(kill_after="SELect:CH1")

    def kill(pid: int, sig: int) -> None:
        kills.append((pid, sig, scope.sim.channels["CH1"].on))

    monkeypatch.setattr(tek_mso2000.os, "kill", kill)
    scope.send("SELect:CH2 ON")
    assert kills == []
    scope.send("SELect:CH1 ON")
    assert kills == [(os.getpid(), signal.SIGKILL, True)]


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
    "Reply spellings:": "2026-12-13 12:52Z",
    "Headers on:": None,
    "Recognition:": None,
    "Arguments:": None,
    "Rounding:": None,
    "Record length:": None,
    "Messages:": None,
    "Events:": "2026-12-13 12:52Z, 13:06Z, 13:10Z and 13:13Z",
    "Event details:": None,
    "Interrupted replies:": "2026-12-09 and 2026-12-13 13:13Z",
    "A reply still coming": None,
    "SET?:": "2026-12-13 13:06Z",
    "Restore:": "2026-12-13 13:06Z and 13:30Z",
    "Restore details:": None,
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
    "Acquisition:": None,
    "Timing:": None,
}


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
    ):
        assert not re.search(r"C0(?!00000)\d{5}", path.read_text()), path
