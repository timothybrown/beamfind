"""The Tek MSO/DPO2000 family: its model table, identity, read-backs and hooks
(plan Task 14).

The family runs as the server runs it, through the class's conformance rig
(``tests/scope/conformance.py``): a real InstrumentWorker over a UsbtmcTransport
reading blind, around a SimKernelPort and ``SimMSO2000`` on one fake clock. The
simulated scope starts with headers on, as a new one does, and the family's
``on_connect`` turns them off as each connection opens.

Each test cites where its behaviour comes from: the brief, the bench
(``docs/Instruments.md``, 2026-12-13) or the programmer manual (Prog, 077-0738-00).
"""

import dataclasses
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from scope.bench import accept_unsnapped_gain
from scope.conformance import CHECKS, SERIAL, run_conformance, scope_rig

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import ParsedCommand, parse
from beamfind.instruments.base import (
    DriverServices,
    Identity,
    ToolError,
    check_driver,
)
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.tek_mso2000 import TEK_ROWS, TekMSO2000Family
from beamfind.scope.driver import ScopeModelRow
from beamfind.scope.summary import channel_summary
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    RawDigital,
    RawWaveform,
    TimebaseChange,
    TriggerChange,
)
from beamfind.sim.tek_mso2000 import Signal, SimMSO2000
from beamfind.transports.base import AmbiguousIO
from beamfind.workers import Health

pytestmark = pytest.mark.anyio

FAMILY = TekMSO2000Family
CATALOG = load_catalog(FAMILY.catalog_path())


def make_sim(*, clock, serial, model="MSO2024B", firmware="v1.56", **options):
    """The family's simulated scope, as a new one starts (headers on): each
    connection's on_connect turns them off."""
    # The row's channels; a model outside the table, by Tek's naming, its
    # seventh character (MDO3024: 4).
    rows = [row for row in TEK_ROWS if row.idn_model == model]
    channels = rows[0].analog_channels if rows else int(model[6])
    sim = SimMSO2000(
        model=model,
        firmware=firmware,
        serial=serial,
        channels=channels,
        clock=clock,
        **options,
    )
    return sim


def channel_off(sim, ch: str) -> None:
    """Turn ``ch`` off at the simulated scope's front panel."""
    sim.turn(f"SELect:{ch}", "OFF")


def add_to_learn_string(text: str, unit: str) -> str:
    """``text``, a learn string, with ``unit`` as one more message unit after it,
    after a semicolon."""
    return f"{text};{unit}"


def rig(tmp_path, **options):
    return scope_rig(FAMILY, make_sim, tmp_path, **options)


# The worker's error read at the end of every call (collect_errors).
ERROR_READ = ["*ESR?", "ALLEv?"]
# What the class's sequence wrapper sends first in every sequence (design 9).
HEADER_OFF = "HEADer OFF"


def only_the_hook(r) -> None:
    """The whole last call (``r.traffic``) was the sequence's HEADer OFF, the
    hook's own messages (``r.sent``) and then exactly the worker's error read:
    nothing the count of the hook's messages leaves out."""
    assert r.traffic == [HEADER_OFF, *r.sent, *ERROR_READ], r.traffic


def waveform_queries(messages: list[str]) -> list[str]:
    """The messages that can go unanswered: the WFMOutpre queries and WAVFrm?."""
    return [
        m for m in messages if m.upper().startswith(("WFMO", "WAVF", ":WFMO", ":WAVF"))
    ]


# --- The class's conformance suite ----------------------------------------------------


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(
        FAMILY,
        make_sim,
        tmp_path=tmp_path,
        only=check,
        channel_off=channel_off,
        error_read=ERROR_READ,
        learn_add=add_to_learn_string,
    )


# --- The model table and identity ------------------------------------------------------

# Prog Table 1-2, p. 1-4.
PIDS = {
    "DPO2002B": "0399",
    "MSO2002B": "039A",
    "DPO2004B": "039B",
    "MSO2004B": "039C",
    "DPO2012B": "039D",
    "MSO2012B": "039E",
    "DPO2014B": "039F",
    "MSO2014B": "03A0",
    "DPO2022B": "03A1",
    "MSO2022B": "03A2",
    "DPO2024B": "03A3",
    "MSO2024B": "03A4",
    "DPO2012": "0372",
    "DPO2014": "0373",
    "DPO2024": "0374",
    "MSO2012": "0376",
    "MSO2014": "0377",
    "MSO2024": "0378",
}


def test_the_table():
    check_driver(FAMILY)
    assert FAMILY.models is TEK_ROWS
    assert [row.idn_model for row in TEK_ROWS] == list(PIDS)
    bandwidths = {"0": 70e6, "1": 100e6, "2": 200e6}
    for row in TEK_ROWS:
        name = row.idn_model
        assert isinstance(row, ScopeModelRow)
        assert row.idn_maker == "TEKTRONIX"
        assert row.pid == PIDS[name]
        digits = name[3:7]
        assert row.analog_channels == int(digits[3])
        assert row.bandwidth_hz == bandwidths[digits[2]]
        assert row.record_lengths == (100_000, 1_000_000)
        assert row.digital_channels == (16 if name.startswith("MSO") else 0)
        assert row.seconds_per_div == (2e-9, 100.0)
        assert row.name_seen is (name == "MSO2024B")
        expected = frozenset({"v1.56"}) if name == "MSO2024B" else frozenset()
        assert row.bench_checked == expected
    assert FAMILY.vid == "0699"
    assert FAMILY.model == "tek_mso2000"
    assert FAMILY.catalog_file == "tek_mso2000.json"
    assert len(FAMILY.pids()) == 18


def test_the_package_loads_it():
    assert load_drivers(None)["tek_mso2000"] is FAMILY


@pytest.mark.parametrize(
    "model",
    [
        "DPO2002B",  # Two-channel DPO B, untested notice
        "DPO2004B",  # Four-channel DPO B
        "MSO2012B",  # Two-channel MSO B
        "MSO2024B",  # Four-channel MSO B, bench firmware
        "DPO2012",  # Two-channel DPO
        "DPO2024",  # Four-channel DPO
        "MSO2012",  # Two-channel MSO
        "MSO2014",  # Four-channel MSO
    ],
)
async def test_every_row_identifies(tmp_path, model):
    [row] = [row for row in TEK_ROWS if row.idn_model == model]
    async with rig(tmp_path, model=model) as r:
        assert r.health is Health.OK, r.worker.state.health_reason
        identity = r.worker.state.identity
        assert identity.row is row
        assert identity.firmware == "v1.56"
        assert identity.bench_checked is (row.idn_model == "MSO2024B")


async def test_model_outside_table_refused_nothing_written(tmp_path):
    # An MDO is another family (design 6): refused at identity, nothing written.
    async with rig(tmp_path, model="MDO3024", initialize=False) as r:
        with pytest.raises(ToolError, match="'MDO3024' isn't one this driver lists"):
            await r.call("channel_get", "CH1")
        assert r.worker.state.identity is None
        assert r.received and set(r.received) == {"*IDN?"}


def test_firmware_is_the_fv_token():
    assert FAMILY.parse_firmware("CF:91.1CT FV:v1.56") == "v1.56"
    # Every bench *IDN? reply ended with a space before its LF.
    assert FAMILY.parse_firmware("CF:91.1CT FV:v1.56 ") == "v1.56"
    for field in ("CF:91.1CT", "", "FV:", "CF:91.1CT FV:v1.56 FV:v1.57", "v1.56"):
        assert FAMILY.parse_firmware(field) is None, field


async def test_firmware_without_fv_refused(tmp_path):
    async with rig(tmp_path, initialize=False) as r:

        def no_fv(text: str):
            if text.strip() == "*IDN?":
                return lambda reply: reply.replace(b"FV:v1.56", b"v1.56")
            return None

        r.tap.rewrite = no_fv
        with pytest.raises(ToolError, match="doesn't read as a firmware version"):
            await r.call("channel_get", "CH1")
        assert r.received and set(r.received) == {"*IDN?"}
        assert r.worker.state.identity is None


def test_the_untested_notice_names_the_checked_combination():
    [mso] = [row for row in TEK_ROWS if row.idn_model == "MSO2024B"]
    [dpo] = [row for row in TEK_ROWS if row.idn_model == "DPO2002B"]
    assert FAMILY.untested(Identity(mso, SERIAL, "v1.56")) is None
    notice = FAMILY.untested(Identity(dpo, SERIAL, "v1.56"))
    assert "Tek MSO/DPO2000" in notice
    assert "an MSO2024B on firmware v1.56" in notice
    assert "model DPO2002B on firmware v1.56" in notice
    assert FAMILY.untested(Identity(mso, SERIAL, "v1.60")) is not None


# --- Read-backs in the scope's own spellings -------------------------------------------


class FakeCtx:
    """Stands in for a SequenceContext: each query answers the reply given for its
    entry, and every command is recorded."""

    def __init__(self, replies: dict[str, str], model: str = "MSO2024B") -> None:
        [row] = [row for row in TEK_ROWS if row.idn_model == model]
        self.unit = SimpleNamespace(
            name="scope", identity=Identity(row, SERIAL, "v1.56")
        )
        self.replies = replies
        self.sent: list[tuple[str, str, dict | None]] = []

    @property
    def wrote(self) -> bool:
        """As the worker's: whether one of the call's writes was sent."""
        return any(kind == "send" for kind, _, _ in self.sent)

    def query(self, entry_id, args=None, *, deadline_s=None) -> str:
        self.sent.append(("query", entry_id, args))
        return self.replies[entry_id]

    def send(self, entry_id, args=None) -> None:
        self.sent.append(("send", entry_id, args))

    def poison(self, reason: str):
        """As the worker's: nothing more is sent, and AmbiguousIO is raised."""
        self.sent.append(("poison", reason, None))
        raise AmbiguousIO("read", "", reason)


def driver(unit_config) -> TekMSO2000Family:
    """The family's driver, with fake services: lease epoch 0 (no lease), so
    ``before_write`` saves nothing."""
    built = FAMILY(
        unit_config(
            name="scope",
            driver="tek_mso2000",
            usb_serial=SERIAL,
            instrument_serial=SERIAL,
            limits={},
            wiring={},
        )
    )
    built.attach(
        DriverServices(
            wall=lambda: 1.0,
            state_dir=Path("/nonexistent/beamfind-state"),
            holds_lease=lambda unit, session: False,
            lease_epoch=lambda unit: 0,
            taken_back=lambda unit: False,
            setup_kept=lambda unit: 0,
            mark_setup_kept=lambda unit, epoch, setup_id: None,
            stimulus_snapshot=lambda session, unit, since_wall: ([], None),
            last_write_elsewhere=lambda session, unit, since_wall: None,
            running_elsewhere=lambda session, unit: [],
            schedule_background=lambda *args, **kwargs: None,
            cancel_background=lambda key: None,
            background_scheduled=lambda key: False,
        )
    )
    return built


# What the scope read on the bench with headers off (2026-12-13), and what each
# reads as. Every one is short where the manual has a short form.
BENCH_REPLIES = {
    "acquire.mode": ("SAM", "sample"),
    "acquire.stopafter": ("RUNST", "runstop"),
    "trigger.type": ("EDG", "edge"),
    "trigger.mode": ("AUTO", "auto"),
    "trigger.source": ("LINE", "line"),
    "trigger.slope": ("RIS", "rising"),
    "lock": ("NON", "unlocked"),
    "acquire.state": ("0", False),
    "horizontal.delay_mode": ("1", True),
    "trigger.state": ("SAV", "saved"),
}


async def test_readbacks_accept_the_bench_spellings_only(tmp_path, unit_config):
    async with rig(tmp_path) as r:
        acquisition = await r.call("acquisition_get")
        trigger = await r.call("trigger_get")
        timebase = await r.call("timebase_get")
        read = {
            "acquire.mode": acquisition.mode,
            "acquire.stopafter": await r.call("stop_after"),
            "trigger.type": trigger.type,
            "trigger.mode": trigger.mode,
            "trigger.source": trigger.source,
            "trigger.slope": trigger.slope,
            "lock": await r.call("panel_lock_state"),
            "acquire.state": acquisition.running,
            "horizontal.delay_mode": timebase.delay_on,
            "trigger.state": await r.call("trigger_state"),
        }
        audit = r.journal.recent_audit(500)
    wires = {entry_id: CATALOG.entry(entry_id).query.wire for entry_id in BENCH_REPLIES}
    replies = {row["command"]: row["reply"] for row in audit if row.get("reply")}
    for entry_id, (bench, meaning) in BENCH_REPLIES.items():
        # The sim answers as the bench did, in the short form; the driver reads it.
        assert replies[wires[entry_id]] == bench, entry_id
        assert read[entry_id] == meaning, entry_id

    # The long forms read the same; anything else is "not read", never a guess.
    d = driver(unit_config)
    long_forms = {
        "acquire.mode": ("SAMPLE", "AVERAGE", "AVE"),
        "acquire.stopafter": ("RUNSTOP", "SEQUENCE", "SEQ"),
        "trigger.slope": ("RISE", "FALL"),
        "trigger.mode": ("NORMAL", "NORM"),
    }
    expect = {
        "SAMPLE": "sample",
        "AVERAGE": "average",
        "AVE": "average",
        "RUNSTOP": "runstop",
        "SEQUENCE": "sequence",
        "SEQ": "sequence",
        "RISE": "rising",
        "FALL": "falling",
        "NORMAL": "normal",
        "NORM": "normal",
    }
    readers = {
        "acquire.mode": lambda ctx: d.acquisition_get(ctx).mode,
        "acquire.stopafter": d.stop_after,
        "trigger.slope": lambda ctx: d.trigger_get(ctx).slope,
        "trigger.mode": lambda ctx: d.trigger_get(ctx).mode,
    }
    # An edge trigger, so its slope is read.
    base = {entry: "?" for entry in CATALOG_ENTRIES_READ} | {"trigger.type": "EDG"}
    for entry_id, spellings in long_forms.items():
        for spelling in spellings:
            ctx = FakeCtx(base | {entry_id: spelling})
            assert readers[entry_id](ctx) == expect[spelling], spelling
        for wrong in ("SAMP", "RISING", "SEQU", "1", "", ":ACQ:MOD SAM", "NORMALLY"):
            ctx = FakeCtx(base | {entry_id: wrong})
            assert readers[entry_id](ctx) is None, (entry_id, wrong)


# Every query the getters send, so a FakeCtx can answer each.
CATALOG_ENTRIES_READ = (
    "acquire.mode",
    "acquire.numavg",
    "acquire.numacq",
    "acquire.state",
    "acquire.stopafter",
    "trigger.type",
    "trigger.mode",
    "trigger.source",
    "trigger.slope",
    "trigger.level",
    "trigger.digital_level",
    "logic.class",
    "logic.function",
    "logic.digital",
    "logic.channel",
    "logic.when",
    "logic.deltatime",
    "logic.clock_source",
    "logic.clock_edge",
    "trigger.holdoff",
    "trigger.state",
    "select",
    "channel.scale",
    "channel.offset",
    "channel.coupling",
    "channel.gain",
    "channel.probe_type",
    "channel.bandwidth",
    "horizontal.scale",
    "horizontal.delay_mode",
    "horizontal.delay",
    "horizontal.record",
    "lock",
)


@pytest.mark.parametrize(
    ("state", "replies"),
    [
        ("armed", ("ARMED",)),  # Armed on the bench
        ("ready", ("READY", "TRIGGER:STATE READY")),  # Bare and long header
        ("triggered", ("TRIG", "TRIGGER", ":TRIG:STATE TRIG")),  # Short header
        ("auto", ("AUTO",)),  # Auto on the bench
        ("saved", ("SAV", "SAVE")),  # Short and long words
        # Unknown word, empty reply, wrong header and numeric sentinel
        ("unknown", ("RUNNING", "", ":ACQ:STATE READY", "9.91E37")),
    ],
)
def test_trigger_state_reads_its_words_and_nothing_else(unit_config, state, replies):
    d = driver(unit_config)
    for reply in replies:
        ctx = FakeCtx({"trigger.state": reply})
        assert d.trigger_state(ctx) == state, reply
        assert ctx.sent == [("query", "trigger.state", None)], reply


@pytest.mark.parametrize(
    ("reply", "limit"),
    [
        ("20.0000E+6", "20mhz"),  # Bench preset
        ("200.0000E+6", "full"),  # This model's upper limit
        ("100.0000E+6", 100e6),  # Full on a different model
        ("20.00001E+6", 20_000_010.0),  # Just above a preset
        ("TWE", None),  # A setting word in place of a frequency
    ],
)
def test_bandwidth_reads_as_its_limit_or_the_number(unit_config, reply, limit):
    # CH<x>:BANdwidth? reads a frequency (bench: 20.0000E+6); the MSO2024B's full
    # bandwidth is 200 MHz.
    ctx = FakeCtx(
        {entry: "?" for entry in CATALOG_ENTRIES_READ} | {"channel.bandwidth": reply}
    )
    assert driver(unit_config).channel_get(ctx, "CH1").bandwidth_limit == limit


EDGE_QUERIES = {"trigger.source", "trigger.slope", "trigger.level"}


@pytest.mark.parametrize("type_reply", ["VID", "PULS", "LOG", "BUS", "?"])
def test_edge_settings_are_reported_only_for_an_edge_trigger(unit_config, type_reply):
    # A scope left on a video (or any other) trigger still holds its edge source,
    # slope and level, but they aren't the active trigger's: they read as not
    # applying, and aren't asked for. Nor when the type can't be read.
    replies = {entry: "?" for entry in CATALOG_ENTRIES_READ} | {
        "trigger.type": type_reply,
        "trigger.mode": "NORM",
        "trigger.source": "CH1",
        "trigger.slope": "RIS",
        "trigger.level": "250.0000E-3",
        "trigger.holdoff": "20.0000E-9",
    }
    ctx = FakeCtx(replies)
    value = driver(unit_config).trigger_get(ctx)
    assert (value.source, value.slope, value.level_v) == (None, None, None)
    assert value.mode == "normal"
    assert value.holdoff_s == pytest.approx(20e-9)
    assert not EDGE_QUERIES & {entry for _, entry, _ in ctx.sent}
    edge = driver(unit_config).trigger_get(FakeCtx(replies | {"trigger.type": "EDG"}))
    assert (edge.type, edge.source, edge.slope) == ("edge", "CH1", "rising")
    assert edge.level_v == pytest.approx(0.25)


@pytest.mark.parametrize(
    "change",
    [
        TriggerChange(source="CH2"),
        TriggerChange(slope="falling"),
        TriggerChange(level_v=0.5),
    ],
)
def test_edge_settings_are_refused_on_another_trigger_type(unit_config, change):
    # Writing an edge setting while the trigger is video would leave the active
    # trigger as it was: refused, nothing written. Setting the type to edge with it
    # is the way.
    ctx = FakeCtx(
        {entry: "?" for entry in CATALOG_ENTRIES_READ}
        | {
            "trigger.type": "VID",
            "trigger.source": "CH1",
        }
    )
    with pytest.raises(ToolError, match="the trigger type is video"):
        driver(unit_config).trigger_set(ctx, change)
    assert [kind for kind, _, _ in ctx.sent] == ["query"] * len(ctx.sent)
    with_type = dataclasses.replace(change, type="edge")
    ctx = FakeCtx(
        {entry: "?" for entry in CATALOG_ENTRIES_READ}
        | {
            "trigger.type": "VID",
            "trigger.source": "CH1",
        }
    )
    driver(unit_config).trigger_set(ctx, with_type)
    assert ("send", "trigger.type", {"type": "EDGe"}) in ctx.sent


def test_a_sentinel_is_never_a_reading(unit_config):
    # 9.9E37 and 9.91E37 are the scope's "no value" (design 6); a read-back holding
    # one is "not read".
    replies = {entry: "9.9100E+37" for entry in CATALOG_ENTRIES_READ}
    d = driver(unit_config)
    channel = d.channel_get(FakeCtx(replies), "CH1")
    assert channel.volts_per_div is None and channel.offset_v is None
    assert channel.probe_ratio is None
    assert channel.bandwidth_limit is None
    timebase = d.timebase_get(FakeCtx(replies))
    assert timebase.seconds_per_div is None and timebase.delay_s is None
    assert d.trigger_get(FakeCtx(replies)).holdoff_s is None


@pytest.mark.parametrize(
    ("actual", "nominal"),
    [
        ("1000000", 1_000_000),  # The other three lengths follow the sim below
        ("1.25E+6", None),  # Supported value in the wrong numeric form
        ("0", None),  # Empty record
    ],
)
def test_record_length_actual_and_nominal(unit_config, actual, nominal):
    ctx = FakeCtx(
        {entry: "?" for entry in CATALOG_ENTRIES_READ} | {"horizontal.record": actual}
    )
    timebase = driver(unit_config).timebase_get(ctx)
    assert timebase.record_length_nominal == nominal
    assert timebase.record_length_actual == (None if nominal is None else int(actual))


async def test_record_length_follows_the_sim(tmp_path):
    async with rig(tmp_path) as r:
        # A new sim: 40 ms/div, 100k nominal, 125,000 taken.
        first = await r.call("timebase_get")
        assert (first.record_length_nominal, first.record_length_actual) == (
            100_000,
            125_000,
        )
        one_m = await r.call(
            "timebase_set",
            TimebaseChange(seconds_per_div=1e-3, record_length_nominal=1_000_000),
        )
        assert (one_m.record_length_nominal, one_m.record_length_actual) == (
            1_000_000,
            1_250_000,
        )
        fast = await r.call(
            "timebase_set",
            TimebaseChange(seconds_per_div=10e-6, record_length_nominal=100_000),
        )
        assert (fast.record_length_nominal, fast.record_length_actual) == (
            100_000,
            100_000,
        )
        with pytest.raises(ToolError, match="100000 or 1000000"):
            await r.call("timebase_set", TimebaseChange(record_length_nominal=200_000))


async def test_scale_readback_rounds(tmp_path):
    # CH<x>:SCAle keeps three significant digits (Prog 2-108 to 2-109).
    async with rig(tmp_path) as r:
        result = await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.1234))
        assert result.volts_per_div == pytest.approx(0.123)
        assert r.sim.channels["CH1"].scale == pytest.approx(0.123)


async def test_setters_write_only_the_fields_given(tmp_path):
    # Family evidence: it pins the exact CH2 offset command, a wire form.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH2", ChannelChange(offset_v=0.25))
        writes = [m for m in r.sent if "?" not in m]
        only_the_hook(r)
        assert writes == ["CH2:OFFSet 2.500000E-01"]


async def test_probe_ratio_is_one_over_the_gain(tmp_path):
    # Tek gives the probe's gain, output over input: a 10x probe reads 0.1
    # (Prog 2-105).
    async with rig(tmp_path) as r:
        result = await r.call("channel_set", "CH1", ChannelChange(probe_ratio=10.0))
        assert result.probe_ratio == pytest.approx(10.0)
        assert r.sim.channels["CH1"].gain == pytest.approx(0.1)


async def test_probe_ratio_refused_unless_no_probe(tmp_path):
    # Only "No Probe Detected" has been seen (bench); any other probe is taken to set
    # its own ratio (Claude's call).
    async with rig(tmp_path) as r:
        assert await r.call("probe_ratio_settable", "CH1") is True
        r.sim.channels["CH1"].probe_type = "TPP0101"
        assert await r.call("probe_ratio_settable", "CH1") is False
        with pytest.raises(ToolError, match="sets its own"):
            await r.call(
                "channel_set",
                "CH1",
                ChannelChange(volts_per_div=1.0, probe_ratio=10.0),
            )
        assert all("?" in m for m in r.sent), "nothing written"
        only_the_hook(r)
        assert r.sim.channels["CH1"].gain == 1.0


async def test_an_unreadable_probe_type_refuses_the_ratio_saying_so(tmp_path):
    # A probe type that can't be read isn't a probe that sets its own ratio: the
    # refusal says it couldn't be read, and nothing is written.
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda text: (
            (lambda reply: b"?GARBLED?\n") if text == "CH1:PRObe:ID:TYPE?" else None
        )
        with pytest.raises(ToolError, match="couldn't read CH1's probe type"):
            await r.call(
                "channel_set",
                "CH1",
                ChannelChange(volts_per_div=1.0, probe_ratio=10.0),
            )
        sent = r.sent
        only_the_hook(r)
        assert "CH1:PRObe:ID:TYPE?" in sent
        assert all("?" in m for m in sent), "nothing written"


async def test_a_two_channel_model_refuses_ch3(tmp_path):
    # A real two-channel model's refusal, in its own words; the conformance check
    # holds every channel-taking hook to refusing before any I/O.
    async with rig(tmp_path, model="DPO2012B") as r:
        assert sorted(r.sim.channels) == ["CH1", "CH2"]
        with pytest.raises(ToolError, match="CH1 and CH2"):
            await r.call("channel_set", "CH3", ChannelChange(enabled=True))
        assert r.sent == []
        only_the_hook(r)


# --- Acquisition ------------------------------------------------------------------------


async def test_run_stop_and_single_send_the_stopafter_pair(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("arm_single")
        assert r.sent == ["ACQuire:STOPAfter SEQUENCE", "ACQuire:STATE RUN"]
        only_the_hook(r)
        assert await r.call("stop_after") == "sequence"
        assert await r.call("running") is True
        await r.call("stop")
        assert r.sent == ["ACQuire:STATE STOP"]
        only_the_hook(r)
        assert await r.call("running") is False
        await r.call("run")
        assert r.sent == ["ACQuire:STOPAfter RUNSTOP", "ACQuire:STATE RUN"]
        only_the_hook(r)
        assert await r.call("stop_after") == "runstop"


async def test_acquisition_reads_the_counter_and_averages(tmp_path):
    async with rig(tmp_path) as r:
        r.sim.acquire()
        settings = await r.call("acquisition_get")
        assert settings == AcquisitionSettings(
            mode="sample", averages=16, numacq=1, running=False
        )
        assert await r.call("acquisition_counter") == 1
        with pytest.raises(ToolError, match="2, 4, 8"):
            await r.call("acquisition_set", AcquisitionChange(averages=3))


async def test_panel_lock_is_read_and_released(tmp_path):
    async with rig(tmp_path) as r:
        assert await r.call("panel_lock_state") == "unlocked"
        r.sim.lock = "ALL"
        assert await r.call("panel_lock_state") == "locked"
        await r.call("panel_release")
        assert r.sent == ["UNLock ALL"]
        only_the_hook(r)
        assert r.sim.lock == "NON"


async def test_read_errors_reads_esr_then_the_queue(tmp_path):
    async with rig(tmp_path, initialize=False) as r:
        # The power-on event a new sim holds (bench: 401 "Power on"), read in the
        # first call, before the worker's own read at its end.
        errors = await r.call("read_errors")
        assert r.received[-4:] == ["*ESR?", "ALLEv?", "*ESR?", "ALLEv?"]
        assert errors == ["401 Power on"]
        assert await r.call("read_errors") == []


# --- The waveform transfer ---------------------------------------------------------------


def _ordering_problems(messages: list[str], ch: str) -> list[str]:
    """Oracle rule 2 (tests/scope_oracle.py), on the messages of one sequence: each
    waveform query needs an earlier SELECT:CH<n>? (here, the latest one before it,
    which read 1), and WAVFrm? an earlier composition check."""
    messages = [m.upper() for m in messages]
    problems = []
    for i, message in enumerate(messages):
        if message in waveform_queries([message]):
            if f"SELECT:{ch}?" not in messages[:i]:
                problems.append(f"{message} without a SELECT:{ch}? before it")
            if message.startswith("WAVF") and (
                "DATA:COMPOSITION:AVAILABLE?" not in messages[:i]
            ):
                problems.append(f"{message} without a composition check")
    return problems


async def test_waveform_read_checks_select_last_before_each_waveform_query(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        raw = await r.call("waveform_read", "CH1", width=1)
        sent = r.sent
        only_the_hook(r)
    assert sent == [
        "SELect:CH1?",
        "DATa:SOUrce CH1",
        "DATa:SOUrce?",
        "ACQuire:MODe?",
        "DATa:COMPosition:AVAILable?",
        "DATa:COMPosition COMPOSITE_YT",
        "DATa:COMPosition?",
        "DATa:RESOlution FULL",
        "DATa:ENCdg RIBINARY",
        "DATa:WIDth 1",
        "DATa:STARt 1",
        "SELect:CH1?",
        "WFMOutpre:RECOrdlength?",
        "SELect:CH1?",
        "WFMOutpre:FILTERFreq?",
        "DATa:STOP 125000",
        "SELect:CH1?",
        "WAVFrm?",
    ]
    assert _ordering_problems(sent, "CH1") == []
    assert raw.filter_hz == 200e6
    assert len(raw.codes) == 125_000


async def test_waveform_read_is_marked_busy(tmp_path):
    # The conformance check holds the marker to the last on-check and the
    # transfer; this is the family's own allowance for the transfer's time.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        # How long each marker was set for.
        held: list[float] = []
        busy = r.journal.busy

        def marked(unit, until_wall, reason):
            held.append(until_wall - r.clock.wall())
            busy(unit, until_wall, reason)

        r.journal.busy = marked
        raw = await r.call("waveform_read", "CH1", width=2)
    [seconds] = held
    # Long enough for the record at the bench's own pace: about 0.6 s to the first
    # byte, then 505 kB/s at width 2 (bench 2026-12-13).
    assert seconds >= 0.6 + len(raw.codes) / 505e3


@pytest.mark.parametrize(
    ("off_after", "waveform_queries_sent"),
    [
        ("SELect:CH1?", 0),  # the first check read 1, then the panel turned it off
        ("WFMOutpre:RECOrdlength?", 1),
        ("DATa:STOP 125000", 2),  # inside the busy marker, just before WAVFrm?
    ],
)
async def test_waveform_read_rechecks_select_before_each_hazardous_query(
    tmp_path, off_after, waveform_queries_sent
):
    # The panel stays live, so CH1 can go off at any moment: the check just before
    # each query that can go unanswered sees it, and nothing more follows. (A
    # channel turned off after the last check is the race that remains; Task 6
    # recovers its hang.)
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        turned = False

        def after(text: str) -> None:
            nonlocal turned
            if text == off_after and not turned:
                turned = True
                r.sim.turn("SELect:CH1", "OFF")

        r.tap.after = after
        with pytest.raises(ToolError, match="CH1 was turned off"):
            await r.call("waveform_read", "CH1", width=1)
        sent = r.sent
        only_the_hook(r)
        assert sent[-1] == "SELect:CH1?"
        assert len(waveform_queries(sent)) == waveform_queries_sent
        assert "WAVFrm?" not in sent
        assert not [e for e in r.sim.log if e.kind == "hang"]
        assert r.health is Health.OK


@pytest.mark.parametrize("garbled_check", [1, 2, 3, 4])
async def test_an_unreadable_select_is_refused_not_reported_off(
    tmp_path, garbled_check
):
    # Family evidence: unknown is never off, on the family's own SELect wire. A
    # SELect:CH1? reply in neither form refuses, saying the state couldn't be read,
    # at the first check and at each re-check, and nothing more is asked about the
    # record.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        checks = 0

        def garble(text: str):
            nonlocal checks
            if text == "SELect:CH1?":
                checks += 1
                if checks == garbled_check:
                    return lambda reply: b"?GARBLED?\n"
            return None

        r.tap.rewrite = garble
        with pytest.raises(ToolError, match="couldn't read whether CH1 is on"):
            await r.call("waveform_read", "CH1", width=1)
        sent = r.sent
        only_the_hook(r)
        assert sent[-1] == "SELect:CH1?"
        assert len(waveform_queries(sent)) == max(0, garbled_check - 2)
        assert "WAVFrm?" not in sent
        assert r.sim.channels["CH1"].on
        assert r.health is Health.OK


async def test_channel_on_refuses_an_unreadable_reply(tmp_path):
    # channel_on answers bool, and unknown is never off: a SELect:CH1? reply in
    # neither form raises, as the read's own checks do.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.tap.rewrite = lambda text: (
            (lambda reply: b"?GARBLED?\n") if text == "SELect:CH1?" else None
        )
        with pytest.raises(ToolError, match="couldn't read whether CH1 is on"):
            await r.call("channel_on", "CH1")
        r.tap.rewrite = None
        assert await r.call("channel_on", "CH1") is True
        assert r.health is Health.OK


async def test_rejected_source_set_refuses(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        # The scope doesn't take the DATa:SOUrce write: it still names CH4.
        r.tap.drop = lambda text: text.startswith("DATa:SOUrce ")
        with pytest.raises(ToolError, match="DATa:SOUrce read 'CH4'"):
            await r.call("waveform_read", "CH1", width=1)
        sent = r.sent
        only_the_hook(r)
        assert sent[-1] == "DATa:SOUrce?"
        assert waveform_queries(sent) == []


async def test_an_unavailable_composition_is_refused(tmp_path):
    # Average needs SINGULAR_YT (Prog 2-126, B-2); one the scope doesn't list is
    # refused before any transfer.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()

        def rewrite(text):
            if text == "DATa:COMPosition:AVAILable?":
                return lambda reply: b"COMPOSITE_ENV\n"
            return None

        r.tap.rewrite = rewrite
        with pytest.raises(ToolError, match="COMPOSITE_YT"):
            await r.call("waveform_read", "CH1", width=1)
        sent = r.sent
        only_the_hook(r)
        assert sent[-1] == "DATa:COMPosition:AVAILable?"
        assert waveform_queries(sent) == []


async def test_average_mode_reads_singular_yt(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        await r.call("acquisition_set", AcquisitionChange(mode="average", averages=4))
        r.sim.acquire()
        raw = await r.call("waveform_read", "CH1", width=2)
        assert "DATa:COMPosition SINGULAR_YT" in r.sent
        only_the_hook(r)
        assert raw.preamble["COMPOSITION"] == "SINGULAR_YT"


async def test_a_composition_write_that_didnt_take_is_refused(tmp_path):
    # In Average the scope lists only SINGULAR_YT. If the composition write doesn't
    # take, the old COMPOSITE_YT stays, which the scope doesn't offer now: the
    # read-back shows it, and nothing is transferred.
    async with rig(tmp_path) as r:
        await r.call("acquisition_set", AcquisitionChange(mode="average"))
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.drop = lambda text: text == "DATa:COMPosition SINGULAR_YT"
        with pytest.raises(ToolError, match="DATa:COMPosition read 'COMPOSITE_YT'"):
            await r.call("waveform_read", "CH1", width=2)
        sent = r.sent
        only_the_hook(r)
        assert sent[-1] == "DATa:COMPosition?"
        assert waveform_queries(sent) == []
        assert r.health is Health.OK


async def test_a_transfer_shorter_than_the_record_is_refused(tmp_path):
    # A DATa:STOP write that doesn't take leaves the last one (125000) standing: the
    # block agrees with its own preamble, but it is a slice of a 1,250,000-point
    # record, so it is refused rather than passed off as the whole record.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        small = await r.call("waveform_read", "CH1", width=1)
        assert len(small.codes) == 125_000
        await r.call("timebase_set", TimebaseChange(record_length_nominal=1_000_000))
        r.sim.acquire()
        r.tap.drop = lambda text: text == "DATa:STOP 1250000"
        with pytest.raises(ToolError, match="125000 of the record's 1250000 points"):
            await r.call("waveform_read", "CH1", width=1)
        assert r.health is Health.OK


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("NR_PT", b"125001", "125001 points of 1 bytes but carries 125000"),
        ("BYT_NR", b"2", "125000 points of 2 bytes but carries 125000"),
    ],
)
async def test_waveform_block_length_checked(tmp_path, field, value, problem):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        index = FIELDS.index(field)

        def rewrite(text):
            if text != "WAVFrm?":
                return None

            def change(reply: bytes) -> bytes:
                head, block = reply.split(b";#", 1)
                parts = head.split(b";")
                parts[index] = value
                return b";".join(parts) + b";#" + block

            return change

        r.tap.rewrite = rewrite
        # A preamble that disagrees with its own block is a reply in the wrong
        # form: ambiguous I/O, so nothing more is sent, the error read included.
        with pytest.raises(AmbiguousIO, match=problem):
            await r.call("waveform_read", "CH1", width=1)
        assert r.received[-1] == "WAVFrm?"
        assert r.health is Health.QUARANTINED


FIELDS = (
    "BYT_NR",
    "BIT_NR",
    "ENCDG",
    "BN_FMT",
    "BYT_OR",
    "WFID",
    "NR_PT",
    "PT_FMT",
    "XUNIT",
    "XINCR",
    "XZERO",
    "PT_OFF",
    "YUNIT",
    "YMULT",
    "YOFF",
    "YZERO",
    "COMPOSITION",
    "RECORDLENGTH",
    "FILTERFREQ",
)


def preamble(**changes: str) -> dict[str, str]:
    return {
        "BYT_NR": "1",
        "BIT_NR": "8",
        "ENCDG": "BIN",
        "BN_FMT": "RI",
        "BYT_OR": "MSB",
        "WFID": '"Ch1, DC coupling, 500.0mV/div; odd, 4 points, Sample mode"',
        "NR_PT": "4",
        "PT_FMT": "Y",
        "XUNIT": '"s"',
        "XINCR": "1.0000E-6",
        "XZERO": "-5.0000E-3",
        "PT_OFF": "0",
        "YUNIT": '"V"',
        "YMULT": "20.0000E-3",
        "YOFF": "0.0E+0",
        "YZERO": "0.0E+0",
        "COMPOSITION": "COMPOSITE_YT",
        "RECORDLENGTH": "4",
        "FILTERFREQ": "200000000",
    } | changes


def preamble_bytes(**changes: str) -> bytes:
    fields = preamble(**changes)
    return ";".join(fields[name] for name in FIELDS).encode("latin-1")


# A reply in the wrong form (no block, a block cut short or padded, a preamble
# that isn't numbers or disagrees with its own block) is ambiguous I/O
# (AmbiguousIO, through ctx.poison); a well-formed one that isn't what was asked
# for (another width) is refused with the scope left in service (ToolError).
@pytest.mark.parametrize(
    ("reply", "error", "problem"),
    [
        pytest.param(
            preamble_bytes(NR_PT="100000", RECORDLENGTH="100000")
            + b";#6100000"
            + b"\x01\x02;\x22" * 25_000,
            None,
            None,
            id="full-record-with-semicolon-and-quote-in-block",
        ),
        (preamble_bytes() + b";#15\x01\x02\x03\x04", AmbiguousIO, "declares 5 bytes"),
        (
            preamble_bytes() + b";#14\x01\x02\x03",
            AmbiguousIO,
            "declares 4 bytes but carries 3",
        ),
        (
            preamble_bytes(NR_PT="5") + b";#14\x01\x02\x03\x04",
            AmbiguousIO,
            "5 points of 1 bytes but carries 4",
        ),
        (
            preamble_bytes(BYT_NR="one") + b";#14\x01\x02\x03\x04",
            AmbiguousIO,
            "BYT_NR",
        ),
        (
            preamble_bytes() + b";14\x01\x02\x03\x04",
            AmbiguousIO,
            "no definite-length block",
        ),
        (
            preamble_bytes() + b";#0\x01\x02\x03\x04",
            AmbiguousIO,
            "no definite-length block",
        ),
        (b"1;8;BIN", AmbiguousIO, "ends inside its preamble"),
        (
            preamble_bytes(BYT_NR="2", NR_PT="2") + b";#14\x01\x02\x03\x04",
            ToolError,
            "2 bytes a point",
        ),
    ],
)
def test_the_transfer_is_split_and_checked(unit_config, reply, error, problem):
    d = driver(unit_config)

    class Ctx(FakeCtx):
        def query_bytes(self, entry_id, args=None, *, deadline_s=None):
            return reply

        def busy(self, seconds, reason):
            from contextlib import nullcontext

            return nullcontext()

    ctx = Ctx(
        {
            "select": "1",
            "data.source": "CH1",
            "acquire.mode": "SAM",
            "data.available": "COMPOSITE_YT,COMPOSITE_ENV",
            "data.composition": "COMPOSITE_YT",
            "wfm.record": "100000",
            "wfm.filter": "200000000",
        }
    )
    if error is None:
        raw = d.waveform_read(ctx, "CH1", width=1)
        assert raw.codes == b"\x01\x02;\x22" * 25_000
        assert raw.preamble["WFID"].startswith('"Ch1, DC coupling, 500.0mV/div; odd')
        assert raw.preamble["FILTERFREQ"] == "200000000"
    else:
        with pytest.raises(error, match=problem):
            d.waveform_read(ctx, "CH1", width=1)
        poisoned = [step for step in ctx.sent if step[0] == "poison"]
        assert len(poisoned) == (error is AmbiguousIO)
        assert ctx.sent[-1][0] == "poison" or error is ToolError


@pytest.mark.parametrize(("length", "refused"), [(1_250_000, False), (1_250_001, True)])
async def test_a_record_length_past_the_largest_is_refused(tmp_path, length, refused):
    # The longest record the scope takes is 1,250,000 points for the 1M setting
    # (bench): a length read past 1.25 times the row's largest isn't believed, and
    # nothing more is sent for the record.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: (
            (lambda reply: f"{length}\n".encode())
            if text == "WFMOutpre:RECOrdlength?"
            else None
        )
        if refused:
            with pytest.raises(ToolError, match="record length"):
                await r.call("waveform_read", "CH1", width=1)
            sent = r.sent
            only_the_hook(r)
            assert sent[-1] == "WFMOutpre:RECOrdlength?"
        else:
            # Believed, then the preamble's 125,000 points don't match it.
            with pytest.raises(ToolError, match="of the record's 1250000 points"):
                await r.call("waveform_read", "CH1", width=1)
            assert "WAVFrm?" in r.sent
            only_the_hook(r)
        assert r.health is Health.OK


async def test_waveform_volts_match_the_sim_signal(tmp_path):
    async with rig(tmp_path) as r:
        r.sim.signals["CH3"] = Signal("dc", amplitude_v=0.6)
        r.sim.signals["CH2"] = Signal("sine", amplitude_v=1.0, freq_hz=1e3)
        # CH3 at an offset and a position, so YOFF and YZERO are both nonzero and
        # a decode that swaps them is far off.
        await r.call(
            "channel_set",
            "CH3",
            ChannelChange(enabled=True, volts_per_div=0.5, offset_v=0.4),
        )
        r.sim.turn("CH3:POSition", "-2")
        await r.call(
            "channel_set",
            "CH2",
            ChannelChange(enabled=True, volts_per_div=0.5, offset_v=0.0),
        )
        await r.call("timebase_set", TimebaseChange(seconds_per_div=1e-3))
        r.sim.acquire()
        dc = r.driver.to_waveform(await r.call("waveform_read", "CH3", width=1))
        sine = r.driver.to_waveform(await r.call("waveform_read", "CH2", width=1))
    assert dc.y_off != 0 and dc.y_zero == pytest.approx(0.4)
    # 25 levels a division: one level is 20 mV at 0.5 V/div, and the sim's noise is
    # one level.
    assert dc.valid.all()
    assert dc.volts().mean() == pytest.approx(0.6, abs=0.02)
    assert dc.volts().max() - dc.volts().min() <= 0.041
    assert sine.volts().max() == pytest.approx(1.0, abs=0.05)
    assert sine.volts().min() == pytest.approx(-1.0, abs=0.05)
    # 125,000 points over ten divisions of 1 ms, the trigger mid-record.
    assert sine.dt == pytest.approx(10e-3 / 125_000)
    assert sine.t0 == pytest.approx(-5e-3)
    assert sine.provenance["composition"] == "COMPOSITE_YT"


async def test_a_clipped_average_reads_as_clipped_at_either_width(tmp_path):
    # 10 V on CH1 at 0.5 V a division is far off the screen: every point is
    # clipped, at either width, in Average as in Sample.
    async with rig(tmp_path) as r:
        r.sim.signals["CH1"] = Signal("dc", amplitude_v=10.0)
        await r.call(
            "channel_set", "CH1", ChannelChange(enabled=True, volts_per_div=0.5)
        )
        await r.call("acquisition_set", AcquisitionChange(mode="average", averages=4))
        r.sim.acquire()
        for width in (1, 2):
            raw = await r.call("waveform_read", "CH1", width=width)
            wf = r.driver.to_waveform(raw)
            assert wf.provenance["composition"] == "SINGULAR_YT"
            assert not wf.valid.any(), width


async def test_width2_decodes_big_endian(tmp_path, unit_config):
    async with rig(tmp_path) as r:
        r.sim.signals["CH1"] = Signal("sine", amplitude_v=1.0, freq_hz=1e3)
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        one = r.driver.to_waveform(await r.call("waveform_read", "CH1", width=1))
        two = r.driver.to_waveform(await r.call("waveform_read", "CH1", width=2))
    assert two.codes.dtype.itemsize == 2
    assert (two.codes == one.codes.astype("i2") * 256).all()
    assert two.volts() == pytest.approx(one.volts())

    # RIBinary sends the most significant byte first (Prog 2-127).
    raw = RawWaveform(
        "CH1",
        preamble(BYT_NR="2", BIT_NR="16", NR_PT="3"),
        b"\x01\x00\xff\x00\x00\x01",
        2,
        None,
    )
    wf = driver(unit_config).to_waveform(raw)
    assert wf.codes.tolist() == [256, -256, 1]


@pytest.mark.parametrize(
    "composition,width,rail",
    [
        ("COMPOSITE_YT", 1, 127),
        ("COMPOSITE_YT", 2, 32512),
        ("SINGULAR_YT", 2, 32257),
        ("SINGULAR_YT", 1, 126),
    ],
)
def test_clip_bands(unit_config, composition, width, rail):
    # Bench 2026-12-19. Include the signed extremes and both inner neighbours.
    limit = 1 << (8 * width - 1)
    codes = [-limit, -rail, -rail + 1, rail - 1, rail, limit - 1]
    fields = preamble(
        BYT_NR=str(width), BIT_NR=str(8 * width), NR_PT="6", COMPOSITION=composition
    )
    data = b"".join(c.to_bytes(width, "big", signed=True) for c in codes)
    wf = driver(unit_config).to_waveform(RawWaveform("CH1", fields, data, width, None))
    assert wf.codes.tolist() == codes
    assert wf.valid.tolist() == [False, False, True, True, False, False]
    assert wf.provenance["rails"] == [-rail, rail]
    assert channel_summary(wf).clipped == 4


def test_sample_summary_excludes_the_flat_trough(unit_config):
    # Bench 2026-12-19 at 0.2 V/div, with 21 points at -127 between two at -126.
    fields = preamble(NR_PT="23", YMULT="8.0E-3")
    data = bytes([130, *([129] * 21), 130])
    wf = driver(unit_config).to_waveform(RawWaveform("CH1", fields, data, 1, None))
    stats = channel_summary(wf)
    assert stats.min == pytest.approx(-1.008)
    assert stats.clipped == 21


@pytest.mark.parametrize(
    ("composition", "width", "bits"),
    [
        ("COMPOSITE_YT", 1, 8),
        ("COMPOSITE_YT", 2, 8),
        ("SINGULAR_YT", 1, 8),
        ("SINGULAR_YT", 2, 16),
    ],
)
def test_the_provenance_says_how_many_bits_a_code_carries(
    unit_config, composition, width, bits
):
    # Sample's 8-bit data at 2 bytes sits in the high byte (Prog 2-59); BIT_NR
    # still says 16, so the provenance says what the codes carry: the high
    # ``bits`` of each code, the rest zero.
    fields = preamble(
        BYT_NR=str(width), BIT_NR=str(8 * width), NR_PT="1", COMPOSITION=composition
    )
    raw = RawWaveform("CH1", fields, bytes(width), width, None)
    assert driver(unit_config).to_waveform(raw).provenance["bits"] == bits


def test_a_composition_it_doesnt_read_is_refused(unit_config):
    # COMPOSITE_ENV is min/max pairs (Prog 2-126), which waveform_read never asks
    # for: its codes aren't one point each.
    raw = RawWaveform(
        "CH1", preamble(COMPOSITION="COMPOSITE_ENV"), b"\x01\x02\x03\x04", 1, None
    )
    with pytest.raises(ToolError, match="COMPOSITION"):
        driver(unit_config).to_waveform(raw)


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("ENCDG", "BIN\x85", "ENCDG"),
        ("COMPOSITION", "COMPOSITE_YT\xa0", "COMPOSITION"),
        ("YMULT", "9.9100E+37", "YMULT"),
        ("XINCR", "0.0E+0", "XINCR"),
        ("PT_OFF", "1", "PT_OFF"),
        ("ENCDG", "ASC", "ENCDG"),
        ("BN_FMT", "RP", "BN_FMT"),
        ("YUNIT", '"A"', "YUNIT"),
        ("NR_PT", "5", "NR_PT"),
    ],
)
def test_to_waveform_refuses_a_preamble_it_cant_read(
    unit_config, field, value, problem
):
    changed = preamble(**{field: value})
    raw = RawWaveform("CH1", changed, b"\x01\x02\x03\x04", 1, None)
    with pytest.raises(ToolError, match=problem):
        driver(unit_config).to_waveform(raw)


# --- Direct commands -------------------------------------------------------------------


async def test_direct_snapshot_reads_one_setting(tmp_path):
    # Design 11: a direct set reads back only what it sets, through its own query.
    async with rig(tmp_path) as r:
        parsed = parse(CATALOG, "CH2:SCAle 1.0")
        snapshot = await r.call("direct_snapshot", parsed)
        assert r.sent == ["CH2:SCAle?"]
        only_the_hook(r)
        assert list(snapshot) == ["CH2:SCAle?"]
        assert float(snapshot["CH2:SCAle?"]) == r.sim.channels["CH2"].scale

        level = parse(CATALOG, "TRIGger:A:LEVel:CH3 0.5")
        assert list(await r.call("direct_snapshot", level)) == ["TRIGger:A:LEVel:CH3?"]
        assert r.sent == ["TRIGger:A:LEVel:CH3?"]
        only_the_hook(r)

        width = parse(CATALOG, "DATa:WIDth 2")
        assert await r.call("direct_snapshot", width) == {"DATa:WIDth?": "1"}
        assert r.sent == ["DATa:WIDth?"]
        only_the_hook(r)

        # A form with no query of its own, or one the bench hasn't verified, reads
        # nothing.
        start = parse(CATALOG, "DATa:STARt 1")
        assert await r.call("direct_snapshot", start) == {}
        assert r.sent == []
        only_the_hook(r)
        entry = CATALOG.entry("channel.scale")
        unverified = dataclasses.replace(
            parsed,
            entry=entry.model_copy(
                update={
                    "query": entry.query.model_copy(update={"verified_on_bench": None})
                }
            ),
        )
        assert isinstance(unverified, ParsedCommand)
        assert await r.call("direct_snapshot", unverified) == {}
        assert r.sent == []
        only_the_hook(r)


async def test_a_direct_command_naming_a_channel_the_model_lacks_is_refused(
    tmp_path,
):
    # A 2-channel model has no CH3: a direct command naming one, here by its
    # argument, is refused in the model's own words before anything is sent for it.
    # The conformance check holds every form, by header or argument, to the same.
    async with rig(tmp_path, model="DPO2012B") as r:
        parsed = parse(CATALOG, "TRIGger:A:EDGE:SOUrce CH3")
        with pytest.raises(ToolError, match="CH1 and CH2"):
            await r.call("direct_snapshot", parsed)
        assert r.sent == []
        only_the_hook(r)
        # CH2 is the model's own.
        await r.call("direct_snapshot", parse(CATALOG, "TRIGger:A:EDGE:SOUrce CH2"))


def test_outputs_inventory_names_probe_comp(unit_config):
    [output] = driver(unit_config).outputs_inventory()
    assert "PROBE COMP" in output
    assert "1 kHz" in output and "5 V" in output


def replace_reply(wire: str, reply: bytes):
    """Change just one query's reply at the simulated scope."""
    return lambda text: (lambda _: reply + b"\n") if text == wire else None


async def test_stray_bytes_cannot_turn_a_bad_read_into_a_setting(tmp_path):
    async with rig(tmp_path) as r:
        # An unreadable switch cannot confirm that the channel is off.
        r.tap.rewrite = replace_reply("SELect:CH1?", b"0\x85")
        assert (await r.call("channel_get", "CH1")).enabled is None
        with pytest.raises(ToolError, match="whether CH1 is on"):
            await r.call("channel_on", "CH1")

        r.tap.rewrite = replace_reply("CH1:COUPling?", b"DC\xa0")
        assert (await r.call("channel_get", "CH1")).coupling is None
        r.tap.rewrite = replace_reply("CH1:PRObe:ID:TYPE?", b'"bad\x00probe"')
        assert (await r.call("channel_get", "CH1")).probe_type is None
        r.tap.rewrite = replace_reply("HORizontal:DELay:MODe?", b"\x1c0")
        assert (await r.call("timebase_get")).delay_on is None
        r.tap.rewrite = replace_reply("TRIGger:STATE?", b":TRIG:STATE \x85SAV")
        assert await r.call("trigger_state") == "unknown"
        r.tap.rewrite = replace_reply("ACQuire:STATE?", b"0\xa0")
        assert await r.call("running") is None
        r.tap.rewrite = replace_reply("ACQuire:NUMACq?", b"0\x85")
        assert await r.call("acquisition_counter") is None

        # A bad gain or offset leaves the scale readable.
        for wire, reply, field in [
            ("CH1:PRObe:GAIN?", b"1E-310", "probe_ratio"),  # Reciprocal overflows
            ("CH1:OFFSet?", b"-1E-999", "offset_v"),  # Underflows to zero
        ]:
            r.tap.rewrite = replace_reply(wire, reply)
            channel = await r.call("channel_get", "CH1")
            assert getattr(channel, field) is None, field
            assert channel.volts_per_div is not None, field

        # The sentinel written as an integer still isn't a count.
        r.tap.rewrite = replace_reply("HORizontal:RECOrdlength?", b"991" + b"0" * 35)
        timebase = await r.call("timebase_get")
        assert timebase.record_length_actual is None
        assert timebase.record_length_nominal is None

        # Stray spacing after a bare word or between a header and its word.
        for reply in (b"NON\x85", b"LOC\xa0NONE", b"LOC\x1cNONE"):
            r.tap.rewrite = replace_reply("LOCk?", reply)
            assert await r.call("panel_lock_state") == "unknown", reply

        # A direct snapshot preserves the bytes it read.
        parsed = parse(CATALOG, "SELect:CH2 ON")
        r.tap.rewrite = replace_reply("SELect:CH2?", b"0\x85")
        assert await r.call("direct_snapshot", parsed) == {"SELect:CH2?": "0\x85"}

        # A corrupt learn string must stop the first change of the lease.
        r.epoch = 1
        r.tap.rewrite = replace_reply("SET?", b"*RST;\x85:CH1:SCA 1")
        with pytest.raises(ToolError, match="SET"):
            await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        assert r.sent == ["SET?"] and r.kept == 0


async def test_identity_does_not_discard_stray_bytes(tmp_path):
    # Start a new connection for each field and each firmware token.
    for token in (
        b"TEKTRONIX",
        b"MSO2024B",
        SERIAL.encode(),
        b"CF:91.1CT",
        b"FV:v1.56",
    ):
        async with rig(tmp_path, initialize=False) as r:
            r.tap.rewrite = lambda wire, token=token: (
                (lambda reply: reply.replace(token, token + b"\x85"))
                if wire == "*IDN?"
                else None
            )
            with pytest.raises(ToolError):
                await r.call("running")
            assert r.received and set(r.received) == {"*IDN?"}, token
            assert r.worker.state.identity is None, token


async def test_stray_bytes_refuse_a_transfer_before_record_queries(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        for wire, bad in [
            ("DATa:SOUrce?", b"CH1\x85"),  # Source read-back
            # Corruption in the required composition or its neighbour
            ("DATa:COMPosition:AVAILable?", b"COMPOSITE_ENV,\x85COMPOSITE_YT"),
            ("DATa:COMPosition:AVAILable?", b"COMPOSITE_ENV\x85,COMPOSITE_YT"),
            ("DATa:COMPosition?", b"COMPOSITE_YT\x1c"),  # Composition read-back
        ]:
            r.tap.rewrite = replace_reply(wire, bad)
            with pytest.raises(ToolError):
                await r.call("waveform_read", "CH1", width=1)
            assert r.sent[-1] == wire and not waveform_queries(r.sent), bad


async def test_probe_refusal_names_the_detected_probe(tmp_path):
    async with rig(tmp_path) as r:
        r.sim.channels["CH1"].probe_type = "TPP0101"
        with pytest.raises(ToolError, match="TPP0101"):
            await r.call("channel_set", "CH1", ChannelChange(probe_ratio=10))


async def test_trigger_level_readback_belongs_to_the_target_channel(tmp_path):
    async with rig(tmp_path) as r:
        r.sim.trigger_source = "CH1"
        r.sim.channels["CH1"].trigger_level = 0.5
        r.tap.drop = lambda wire: wire.startswith("TRIGger:A:EDGE:SOUrce ")
        result = await r.call(
            "trigger_set", TriggerChange(type="edge", source="CH2", level_v=1)
        )
        assert result.source == "CH1"
        assert result.level_v is None
        assert (await r.call("trigger_get")).level_v == 0.5


@pytest.mark.parametrize(
    ("setting", "timebase"),
    [
        # Counts outside the supported sets
        (
            ("ACQuire:NUMAVg?", b"3", "acquisition_get", "averages"),
            (
                "HORizontal:RECOrdlength?",
                b"1250001",
                "timebase_get",
                "record_length_nominal",
            ),
        ),
        # Times below the holdoff minimum and above the scale maximum
        (
            ("TRIGger:A:HOLDoff:TIMe?", b"0", "trigger_get", "holdoff_s"),
            ("HORizontal:SCAle?", b"101", "timebase_get", "seconds_per_div"),
        ),
    ],
)
async def test_impossible_setting_is_not_a_readback(tmp_path, setting, timebase):
    async with rig(tmp_path) as r:
        for wire, bad, hook, field in (setting, timebase):
            r.tap.rewrite = replace_reply(wire, bad)
            assert getattr(await r.call(hook), field) is None, wire


async def test_timebase_hook_rejects_impossible_scale_before_writes(tmp_path):
    async with rig(tmp_path) as r:
        with pytest.raises(ToolError, match="seconds_per_div"):
            await r.call(
                "timebase_set", TimebaseChange(seconds_per_div=1e-9, delay_s=1)
            )
        assert r.sent == []


@pytest.mark.parametrize(
    "reply",
    [
        b"1000001",  # In range but one point past a supported length
        b"garbled",  # Unreadable count
    ],
)
async def test_only_a_supported_record_length_can_set_data_stop(tmp_path, reply):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = replace_reply("WFMOutpre:RECOrdlength?", reply)
        with pytest.raises(ToolError, match="record length"):
            await r.call("waveform_read", "CH1", width=1)
        assert not any(w.startswith("DATa:STOP ") for w in r.sent)
        assert r.sent[-1] == "WFMOutpre:RECOrdlength?"
        assert r.health is Health.OK


def test_digital_trigger_source_is_limited_by_the_identified_row(unit_config):
    replies = {entry: "?" for entry in CATALOG_ENTRIES_READ}
    ctx = FakeCtx(replies | {"trigger.type": "EDG", "trigger.source": "D15"})
    d = driver(unit_config)
    assert d.trigger_get(ctx).source == "D15"
    identity = ctx.unit.identity
    ctx.unit.identity = dataclasses.replace(
        identity, row=dataclasses.replace(identity.row, digital_channels=8)
    )
    assert d.trigger_get(ctx).source is None
    ctx.replies["trigger.source"] = "D7"
    assert d.trigger_get(ctx).source == "D7"


@pytest.mark.parametrize("set_basis", [False, True])
async def test_channel_set_uses_the_reported_offset_band(tmp_path, set_basis):
    async with rig(tmp_path) as r:
        ch = r.sim.channels["CH1"]
        if set_basis:
            accept_unsnapped_gain(r.tap)
            change = ChannelChange(probe_ratio=11, volts_per_div=2.2001, offset_v=22)
        else:
            ch.gain, ch.scale = 0.09090909, 2.2
            change = ChannelChange(offset_v=22)
        result = await r.call("channel_set", "CH1", change)
        assert "CH1:OFFSet 2.200000E+01" in r.sent
        assert result.offset_v == ch.offset == 0
        with pytest.raises(ToolError, match="probe tip"):
            await r.call("channel_set", "CH1", ChannelChange(offset_v=276))
        assert not any(w.startswith("CH1:OFFSet ") for w in r.sent)
        result = await r.call("channel_set", "CH1", ChannelChange(offset_v=10))
        assert result.offset_v == 10


async def test_waveform_keeps_acquisition_mode_independently_of_width(tmp_path):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        raw = await r.call("waveform_read", "CH1", width=1)
        assert raw.mode == "sample"
        assert dataclasses.replace(raw, width=2).mode == "sample"


# --- The digital record's transfer -------------------------------------------------------

# With no line on, these are taken to hang the scope, as an off channel's did
# (bench 2026-12-13). In the order one read sends them.
RECORD_QUERIES = ["DATa:COMPosition:AVAILable?", "WFMOutpre:RECOrdlength?", "WAVFrm?"]


def record_queries(messages: list[str]) -> list[str]:
    return [message for message in messages if message in RECORD_QUERIES]


async def acquire_lines(r, *lines: str):
    """Turn ``lines`` on, then take one record, which is returned."""
    for line in lines:
        await r.call("line_set", line, enabled=True)
    return r.sim.acquire()


async def test_digital_read_checks_every_line_last_before_each_record_query(tmp_path):
    async with rig(tmp_path) as r:
        record = await acquire_lines(r, "D0", "D8")
        raw = await r.call("digital_read", ["D0", "D8"])
        sent = r.sent
        only_the_hook(r)
        collection = r.sim._record_codes(record, "DIG")
    lines_on = ["SELect:D0?", "SELect:D8?"]
    # The width is only read: DIGital sets it (Prog 2-130).
    assert sent == [
        *lines_on,
        "DATa:SOUrce DIGITAL",
        "DATa:SOUrce?",
        *lines_on,
        "DATa:COMPosition:AVAILable?",
        "DATa:COMPosition SINGULAR_YT",
        "DATa:COMPosition?",
        "DATa:RESOlution FULL",
        "DATa:RESOlution?",
        "DATa:ENCdg RPBINARY",
        "DATa:ENCdg?",
        "DATa:WIDth?",
        "DATa:STARt 1",
        *lines_on,
        "WFMOutpre:RECOrdlength?",
        "DATa:STOP 125000",
        *lines_on,
        "WAVFrm?",
    ]
    assert raw.lines == ("D0", "D8")
    assert raw.record_length == 125_000
    assert raw.data == collection
    assert raw.preamble["WFID"].startswith('"Digital, ')


@pytest.mark.parametrize(
    ("off_after", "asked"),
    [
        (None, 0),  # off from the start
        ("DATa:SOUrce?", 0),
        ("DATa:STARt 1", 1),
        ("DATa:STOP 125000", 2),  # inside the busy marker, just before WAVFrm?
    ],
)
async def test_a_line_that_goes_off_stops_the_digital_read(tmp_path, off_after, asked):
    # D0 stays on, so the scope would still answer: D8 alone decides.
    async with rig(tmp_path) as r:
        await acquire_lines(r, "D0", "D8")
        if off_after is None:
            r.sim.turn("SELect:D8", "OFF")

        def after(text: str) -> None:
            if text == off_after:
                r.sim.turn("SELect:D8", "OFF")

        r.tap.after = after
        with pytest.raises(ToolError, match="D8 read as off before"):
            await r.call("digital_read", ["D0", "D8"])
        only_the_hook(r)
        assert r.sent[-1] == "SELect:D8?"
        assert record_queries(r.sent) == RECORD_QUERIES[:asked]
        assert r.health is Health.OK


@pytest.mark.parametrize(
    ("check", "reply", "asked"),
    [(1, b"?GARBLED?", 0), (2, b"", 0), (3, b"1\x85", 1), (4, b"2", 2)],
)
async def test_a_line_that_cant_be_read_stops_the_digital_read(
    tmp_path, check, reply, asked
):
    # Unknown is neither on nor off.
    async with rig(tmp_path) as r:
        await acquire_lines(r, "D0", "D8")
        checks = 0

        def garble(text: str):
            nonlocal checks
            checks += text == "SELect:D8?"
            if text == "SELect:D8?" and checks == check:
                return lambda _: reply + b"\n"
            return None

        r.tap.rewrite = garble
        with pytest.raises(ToolError, match="couldn't read whether D8 is on"):
            await r.call("digital_read", ["D0", "D8"])
        only_the_hook(r)
        assert r.sent[-1] == "SELect:D8?"
        assert record_queries(r.sent) == RECORD_QUERIES[:asked]
        assert r.health is Health.OK


async def test_digital_read_refuses_lines_the_model_lacks_before_any_io(tmp_path):
    async with rig(tmp_path, model="DPO2024B") as r:
        with pytest.raises(ToolError, match="DPO2024B has no digital line"):
            await r.call("digital_read", ["D0"])
        assert r.sent == []
        only_the_hook(r)
    async with rig(tmp_path) as r:
        # With no line named, nothing would show that any is on.
        for lines in ([], ["D16"], ["D0", "CH1"], ["digital"]):
            with pytest.raises(ToolError, match="digital line"):
                await r.call("digital_read", lines)
            assert r.sent == [], lines


@pytest.mark.parametrize(
    ("query", "reply", "problem"),
    [
        ("DATa:SOUrce?", b"D8", "DATa:SOUrce read 'D8'"),
        ("DATa:SOUrce?", b"DIG\x85", "DATa:SOUrce read"),
        (
            "DATa:COMPosition:AVAILable?",
            b"COMPOSITE_YT,COMPOSITE_ENV",
            "available as SINGULAR_YT",
        ),
        ("DATa:COMPosition?", b"COMPOSITE_YT", "DATa:COMPosition read 'COMPOSITE_YT'"),
        ("DATa:RESOlution?", b"REDU", "DATa:RESOlution read 'REDU'"),
        ("DATa:ENCdg?", b"RIB", "DATa:ENCdg read 'RIB'"),
        ("DATa:WIDth?", b"2", "DATa:WIDth read '2'"),
    ],
)
async def test_digital_read_stops_at_a_setting_that_didnt_hold(
    tmp_path, query, reply, problem
):
    async with rig(tmp_path) as r:
        await acquire_lines(r, "D0")
        r.tap.rewrite = replace_reply(query, reply)
        with pytest.raises(ToolError, match=problem):
            await r.call("digital_read", ["D0"])
        only_the_hook(r)
        assert r.sent[-1] == query
        assert "WAVFrm?" not in r.sent
        assert r.health is Health.OK


async def test_a_halved_digital_record_is_read_whole(tmp_path):
    # With both pods on at 1 us/div the bench's 100k setting became 50k points at
    # 500 MS/s (2026-12-21): a length no analog record has, over a span ten times
    # the screen's.
    async with rig(tmp_path) as r:
        await r.call("timebase_set", TimebaseChange(seconds_per_div=1e-6))
        record = await acquire_lines(r, "D0", "D8")
        raw = await r.call("digital_read", ["D0", "D8"])
        assert "DATa:STOP 50000" in r.sent
        samples = r.driver.to_digital(raw)
        collection = r.sim._record_codes(record, "DIG")
    assert raw.record_length == samples.record_length == samples.points == 50_000
    # The low half of each word, which comes high byte first.
    low = np.frombuffer(collection, dtype=">u2")[1::2]
    assert (np.frombuffer(samples.data, dtype="<u2") == low).all()
    assert (samples.t0_s, samples.dt_s) == (-50e-6, 2e-9)


@pytest.mark.parametrize(
    ("length", "problem", "last"),
    [
        # NR_PT follows DATa:STOP, so only RECORDLENGTH shows a short reading.
        (b"100000", "RECORDLENGTH '125000'", "WAVFrm?"),
        (b"1250000", "125000 of the record's 1250000 points", "WAVFrm?"),
        (b"1250001", "length read '1250001'", "WFMOutpre:RECOrdlength?"),
        (b"0", "length read '0'", "WFMOutpre:RECOrdlength?"),
        (b"125.0E+3", "length read '125.0E", "WFMOutpre:RECOrdlength?"),
        (b"", "length read ''", "WFMOutpre:RECOrdlength?"),
    ],
)
async def test_a_digital_length_the_transfer_doesnt_confirm_is_refused(
    tmp_path, length, problem, last
):
    async with rig(tmp_path) as r:
        await acquire_lines(r, "D0")
        r.tap.rewrite = replace_reply("WFMOutpre:RECOrdlength?", length)
        with pytest.raises(ToolError, match=problem):
            await r.call("digital_read", ["D0"])
        only_the_hook(r)
        assert r.sent[-1] == last
        assert r.health is Health.OK


async def test_a_digital_block_that_disagrees_with_its_preamble_is_ambiguous(tmp_path):
    async with rig(tmp_path) as r:
        record = await acquire_lines(r, "D0")
        record.codes["DIG"] = bytes(4 * 124_999)
        with pytest.raises(AmbiguousIO, match="125000 points of 4 bytes"):
            await r.call("digital_read", ["D0"])
        # Nothing more is sent, the error read included.
        assert r.received[-1] == "WAVFrm?"
        assert r.health is Health.QUARANTINED


def digital_preamble(**changes: str) -> dict[str, str]:
    """A digital record of four points, in the bench's words (2026-12-21)."""
    return (
        preamble(
            BYT_NR="4",
            BIT_NR="32",
            BN_FMT="RP",
            WFID='"Digital, unknown coupling, 200.0us/div, 4 points, Digital mode"',
            XINCR="16.0000E-9",
            XZERO="-1.0000E-3",
            YUNIT='"State"',
            YMULT="1.0000",
            COMPOSITION="SINGULAR_YT",
            FILTERFREQ="0",
        )
        | changes
    )


class DigitalCtx(FakeCtx):
    """Every setting holds, in the scope's long spellings, and ``WAVFrm?``
    answers ``reply``. ``marked`` and ``deadlines`` are the times given."""

    def __init__(self, reply: bytes, points: int = 4) -> None:
        super().__init__(
            {
                "digital.select": "1",
                "data.source": "DIGITAL",
                "data.available": "SINGULAR_YT",
                "data.composition": "SINGULAR_YT",
                "data.resolution": "FULL",
                "data.encoding": "RPBINARY",
                "data.width": "4",
                "wfm.record": str(points),
            }
        )
        self.reply = reply
        self.marked: list[float] = []
        self.deadlines: list[float | None] = []

    def busy(self, seconds, reason):
        self.marked.append(seconds)
        return nullcontext()

    def query_bytes(self, entry_id, args=None, *, deadline_s=None):
        self.sent.append(("query", entry_id, args))
        self.deadlines.append(deadline_s)
        return self.reply


def digital_reply(block: bytes, **changes: str) -> bytes:
    fields = digital_preamble(**changes)
    return ";".join(fields[name] for name in FIELDS).encode("latin-1") + b";" + block


FOUR_WORDS = b"\x00\x00\x01\x01\x00\x00;\x22\x00\x00\x00\x80\x00\x00\x80\x00"


# As for a channel: a reply in the wrong form, or one that disagrees with its own
# block, is ambiguous. A well-formed one that isn't what was asked for is refused.
@pytest.mark.parametrize(
    ("reply", "error", "problem"),
    [
        pytest.param(digital_reply(b"#216" + FOUR_WORDS), None, None, id="whole"),
        (
            digital_reply(b"#216" + FOUR_WORDS, BYT_NR="2", NR_PT="8"),
            ToolError,
            "2 bytes a point",
        ),
        (
            digital_reply(b"#212" + FOUR_WORDS[:12], NR_PT="3"),
            ToolError,
            "3 of the record's 4 points",
        ),
        (
            digital_reply(b"#216" + FOUR_WORDS, WFID='"D8, unknown coupling"'),
            ToolError,
            "Can't confirm the source",
        ),
        (
            digital_reply(b"#216" + FOUR_WORDS, WFID='"Ch1, DC coupling"'),
            ToolError,
            "Can't confirm the source",
        ),
        (
            digital_reply(b"#216" + FOUR_WORDS, COMPOSITION="COMPOSITE_YT"),
            ToolError,
            "COMPOSITION 'COMPOSITE_YT'",
        ),
        (digital_reply(b"1,2,3,4", ENCDG="ASC"), ToolError, "RPBinary"),
        (
            digital_reply(b"#216" + FOUR_WORDS[:-1]),
            AmbiguousIO,
            "declares 16 bytes but carries 15",
        ),
        (digital_reply(FOUR_WORDS), AmbiguousIO, "no definite-length block"),
        (
            digital_reply(b"#216" + FOUR_WORDS, XINCR="fast"),
            AmbiguousIO,
            "XINCR 'fast'",
        ),
        (b"4;32;BIN", AmbiguousIO, "ends inside its preamble"),
        (b"", AmbiguousIO, "ends inside its preamble"),
    ],
)
def test_the_digital_transfer_is_split_and_checked(unit_config, reply, error, problem):
    ctx = DigitalCtx(reply)
    d = driver(unit_config)
    if error is None:
        raw = d.digital_read(ctx, ["D0"])
        assert raw == RawDigital(("D0",), digital_preamble(), FOUR_WORDS, 4)
        return
    with pytest.raises(error, match=problem):
        d.digital_read(ctx, ["D0"])
    assert (ctx.sent[-1][0] == "poison") == (error is AmbiguousIO)


@pytest.mark.parametrize(("points", "seconds"), [(125_000, 6.75), (1_250_000, 40.5)])
def test_the_digital_deadline_is_its_busy_marker(unit_config, points, seconds):
    count = str(points)
    block = f"#{len(str(4 * points))}{4 * points}".encode() + bytes(4 * points)
    reply = digital_reply(block, NR_PT=count, RECORDLENGTH=count)
    ctx = DigitalCtx(reply, points)
    driver(unit_config).digital_read(ctx, ["D0"])
    assert ctx.marked == ctx.deadlines == [pytest.approx(seconds)]


async def test_a_slow_full_digital_record_outlasts_the_catalogs_deadline(tmp_path):
    # At 150 kB/s, 5 MB takes over 30 s, the catalog's deadline for WAVFrm?.
    async with rig(tmp_path, transfer_bps=150e3) as r:
        await r.call(
            "timebase_set",
            TimebaseChange(seconds_per_div=1e-3, record_length_nominal=1_000_000),
        )
        await acquire_lines(r, "D0")
        start = r.clock.monotonic()
        raw = await r.call("digital_read", ["D0"])
        assert r.clock.monotonic() - start > 30
        assert raw.record_length == 1_250_000
        assert r.health is Health.OK


def test_to_digital_keeps_all_sixteen_bits(unit_config):
    # Bit n is line Dn, and the high half holds the analog channels' logic states
    # (Prog 2-131). Only D0 was asked for, but no bit is masked.
    sent = [0x000F0000 | 1 << n for n in range(16)] + [0x0010FFFF]
    raw = RawDigital(
        ("D0",),
        digital_preamble(NR_PT="17", RECORDLENGTH="17"),
        b"".join(word.to_bytes(4, "big") for word in sent),
        17,
    )
    samples = driver(unit_config).to_digital(raw)
    assert samples.data == b"".join(
        (word & 0xFFFF).to_bytes(2, "little") for word in sent
    )
    assert (samples.points, samples.record_length) == (17, 17)
    assert (samples.t0_s, samples.dt_s) == (-1e-3, 16e-9)
    assert samples.raw == raw.preamble


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("BYT_NR", "2"),
        ("BIT_NR", "16"),
        ("ENCDG", "ASC"),
        ("BN_FMT", "RI"),
        ("BYT_OR", "LSB"),
        ("PT_FMT", "ENV"),
        ("XUNIT", '"Hz"'),
        ("PT_OFF", "2"),
        ("NR_PT", "3"),
        ("RECORDLENGTH", "8"),
        ("XINCR", "0.0E+0"),
        ("XINCR", "-16.0000E-9"),
        ("XINCR", "9.9E37"),
        ("XZERO", "9.91E37"),
        ("XZERO", "1E999"),
    ],
)
def test_to_digital_refuses_a_preamble_it_cant_read(unit_config, field, value):
    raw = RawDigital(("D0",), digital_preamble(**{field: value}), FOUR_WORDS, 4)
    with pytest.raises(ToolError, match=field):
        driver(unit_config).to_digital(raw)


def test_to_digital_refuses_bytes_that_arent_the_whole_record(unit_config):
    raw = RawDigital(("D0",), digital_preamble(), FOUR_WORDS[:-4], 4)
    with pytest.raises(ToolError, match="12 bytes"):
        driver(unit_config).to_digital(raw)


async def test_analog_and_digital_reads_follow_each_other(tmp_path):
    # Each sets the source, composition and encoding it needs. The scope sets the
    # digital width, and the analog read its own.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        record = await acquire_lines(r, "D0")
        collection = r.sim._record_codes(record, "DIG")
        for width in (1, 2):
            before = await r.call("waveform_read", "CH1", width=width)
            analog_wire = r.sent
            digital = await r.call("digital_read", ["D0"])
            assert digital.data == collection
            assert await r.call("waveform_read", "CH1", width=width) == before
            assert r.sent == analog_wire
        assert r.health is Health.OK
