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
from pathlib import Path
from types import SimpleNamespace

import pytest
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
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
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


@pytest.mark.parametrize("row", TEK_ROWS, ids=lambda row: row.idn_model)
async def test_every_row_identifies(tmp_path, row):
    async with rig(tmp_path, model=row.idn_model) as r:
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
    ("reply", "state"),
    [
        ("ARMED", "armed"),
        ("READY", "ready"),
        ("TRIG", "triggered"),
        ("TRIGGER", "triggered"),
        ("AUTO", "auto"),
        ("SAVE", "saved"),
        ("SAV", "saved"),
        ("TRIGGER:STATE READY", "ready"),
        (":TRIG:STATE TRIG", "triggered"),
        ("RUNNING", "unknown"),
        ("", "unknown"),
        (":ACQ:STATE READY", "unknown"),
        ("9.91E37", "unknown"),
    ],
)
def test_trigger_state_reads_its_words_and_nothing_else(unit_config, reply, state):
    ctx = FakeCtx({"trigger.state": reply})
    assert driver(unit_config).trigger_state(ctx) == state
    assert ctx.sent == [("query", "trigger.state", None)]  # one query, no retry


@pytest.mark.parametrize(
    ("reply", "limit"),
    [
        ("20.0000E+6", "20mhz"),
        ("200.0000E+6", "full"),
        ("100.0000E+6", 100e6),  # neither: reported as the number
        ("20.00001E+6", 20_000_010.0),  # near a preset, but not it: the number
        ("200.0001E+6", None),  # above this model's full bandwidth
        ("20E+6", "20mhz"),
        ("9.9100E+37", None),
        ("TWE", None),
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
    timebase = d.timebase_get(FakeCtx(replies))
    assert timebase.seconds_per_div is None and timebase.delay_s is None
    assert d.trigger_get(FakeCtx(replies)).holdoff_s is None


@pytest.mark.parametrize(
    ("actual", "nominal"),
    [
        ("100000", 100_000),  # 10 us/div (bench, WFId)
        ("125000", 100_000),  # 1 to 40 ms/div (bench)
        ("1000000", 1_000_000),
        ("1250000", 1_000_000),  # bench, 1 ms/div
        ("500000", None),  # no nominal setting produces this length
        ("1.25E+6", None),
        ("0", None),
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
    async with rig(tmp_path, model="DPO2012B") as r:
        assert sorted(r.sim.channels) == ["CH1", "CH2"]
        for hook, args in (
            ("channel_get", ("CH3",)),
            ("channel_set", ("CH3", ChannelChange(enabled=True))),
            ("channel_on", ("CH3",)),
        ):
            with pytest.raises(ToolError, match="CH1 and CH2"):
                await r.call(hook, *args)
            assert r.sent == [], hook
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


def test_read_errors_parses_the_queue(unit_config):
    d = driver(unit_config)
    ctx = FakeCtx(
        {
            "common.esr": "52",
            "events.all": (
                '2244,"Source waveform is not active; WFMOutpre:XZEro?",'
                '420,"Query UNTERMINATED"'
            ),
        }
    )
    assert d.read_errors(ctx) == [
        "2244 Source waveform is not active; WFMOutpre:XZEro?",
        "420 Query UNTERMINATED",
    ]
    empty = FakeCtx(
        {"common.esr": "0", "events.all": '0,"No events to report - queue empty"'}
    )
    assert d.read_errors(empty) == []
    # A reply that can't be parsed is ambiguous I/O: nothing more is sent.
    odd = FakeCtx({"common.esr": "0", "events.all": "garbage"})
    with pytest.raises(AmbiguousIO, match="ALLEv\\? read 'garbage'"):
        d.read_errors(odd)


# --- The waveform transfer ---------------------------------------------------------------


async def test_waveform_read_refuses_an_off_channel_without_transfer(tmp_path):
    async with rig(tmp_path) as r:
        r.sim.acquire()
        assert r.sim.channels["CH1"].on is False
        with pytest.raises(ToolError, match="CH1 is off"):
            await r.call("waveform_read", "CH1", width=1)
        assert r.sent == ["SELect:CH1?"]
        only_the_hook(r)
        assert r.health is Health.OK
        assert not [e for e in r.sim.log if e.kind == "hang"]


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
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        # Where the marker went up and came down among the messages sent, and how
        # long it was set for.
        marks: list[tuple[str, int, float | None]] = []
        busy, cleared = r.journal.busy, r.journal.busy_cleared

        def marked(unit, until_wall, reason):
            marks.append(("busy", len(r.received), until_wall - r.clock.wall()))
            busy(unit, until_wall, reason)

        def unmarked(unit):
            marks.append(("cleared", len(r.received), None))
            cleared(unit)

        r.journal.busy, r.journal.busy_cleared = marked, unmarked
        raw = await r.call("waveform_read", "CH1", width=2)
        records = [
            record
            for record in r.journal.recent_audit(200)
            if record["type"] in ("busy", "busy_cleared")
        ]
        (_, up, seconds), (_, down, _) = marks
        inside = r.received[up:down]
    assert [record["type"] for record in records] == ["busy", "busy_cleared"]
    assert "CH1" in records[0]["reason"]
    # The last SELect check and the transfer, and nothing else, inside it.
    assert inside == ["SELect:CH1?", "WAVFrm?"]
    # Long enough for the record at the bench's own pace: about 0.6 s to the first
    # byte, then 505 kB/s at width 2 (bench 2026-12-13).
    assert seconds >= 0.6 + len(raw.codes) / 505e3


@pytest.mark.parametrize(
    ("off_after", "waveform_queries_sent"),
    [
        ("SELect:CH1?", 0),  # the first check read 1, then the panel turned it off
        ("DATa:STARt 1", 0),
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
    # Unknown is never off: a SELect:CH1? reply in neither form refuses, saying the
    # state couldn't be read, at the first check and at each re-check, and nothing
    # more is asked about the record.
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


def test_rails_and_the_8_bit_top_are_never_valid(unit_config):
    d = driver(unit_config)
    one = RawWaveform(
        "CH1",
        preamble(NR_PT="4"),
        bytes([0x80, 0x7F, 0x00, 0x7E]),
        1,
        None,
    )
    assert d.to_waveform(one).valid.tolist() == [False, False, True, True]
    # In Sample the data has 8 bits and a 2-byte code's low byte is zero (Prog
    # 2-59), so the top 8-bit code, 0x7F00, is clipped too.
    two = RawWaveform(
        "CH1",
        preamble(BYT_NR="2", BIT_NR="16", NR_PT="5"),
        b"\x80\x00\x7f\x00\x7f\xff\x7e\x00\x00\x00",
        2,
        None,
    )
    assert d.to_waveform(two).valid.tolist() == [False, False, False, True, True]
    assert d.to_waveform(two).provenance["rails"] == [-32768, 32512]


def test_averaged_points_clip_at_the_8_bit_top_too(unit_config):
    # Average's SINGULAR_YT is 16-bit data (Prog 2-126), but it averages 8-bit
    # samples scaled by 256, so it can't go above 0x7F00 and reaches it only when
    # every sample sat at the top. Where averaged data clips is settled by neither
    # the manual nor the bench, so the stricter guess: 0x7F00 and up are clipped,
    # as at width 1. The codes below it are readings, 0x7EFF included.
    fields = preamble(
        BYT_NR="2",
        BIT_NR="16",
        NR_PT="6",
        COMPOSITION="SINGULAR_YT",
        WFID='"Ch1, DC coupling, 6 points, Average mode"',
    )
    raw = RawWaveform(
        "CH1", fields, bytes.fromhex("7eff 7f00 7ffe 7fff 8000 8001"), 2, None
    )
    wf = driver(unit_config).to_waveform(raw)
    assert wf.codes.tolist() == [32511, 32512, 32766, 32767, -32768, -32767]
    assert wf.valid.tolist() == [True, False, False, False, False, True]
    assert wf.provenance["rails"] == [-32768, 32512]
    assert wf.provenance["bits"] == 16
    # At one byte a point, the 8-bit rails, as in Sample.
    one = RawWaveform(
        "CH1",
        preamble(NR_PT="3", COMPOSITION="SINGULAR_YT"),
        bytes([0x80, 0x7F, 0x7E]),
        1,
        None,
    )
    assert driver(unit_config).to_waveform(one).valid.tolist() == [False, False, True]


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

        # A form with no query of its own, or one the bench hasn't verified, reads
        # nothing.
        force = parse(CATALOG, "DATa:WIDth 2")
        assert await r.call("direct_snapshot", force) == {}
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


@pytest.mark.parametrize(
    ("hook", "text"),
    [
        ("before_query", "CH3:SCAle?"),
        ("before_query", "TRIGger:A:LEVel:CH4?"),
        ("direct_snapshot", "CH3:SCAle 1.0"),
        ("direct_snapshot", "SELect:CH4 ON"),
        ("direct_snapshot", "TRIGger:A:EDGE:SOUrce CH3"),
    ],
)
async def test_a_direct_command_naming_a_channel_the_model_lacks_is_refused(
    tmp_path, hook, text
):
    # A 2-channel model has no CH3 or CH4: a direct command naming one, by its
    # header or its argument, is refused before anything is sent for it.
    async with rig(tmp_path, model="DPO2012B") as r:
        parsed = parse(CATALOG, text)
        with pytest.raises(ToolError, match="CH1 and CH2"):
            await r.call(hook, parsed)
        assert r.sent == []
        only_the_hook(r)
        # CH2 is the model's own.
        await r.call(
            hook, parse(CATALOG, text.replace("CH3", "CH2").replace("CH4", "CH2"))
        )


def test_outputs_inventory_names_probe_comp(unit_config):
    [output] = driver(unit_config).outputs_inventory()
    assert "PROBE COMP" in output
    assert "1 kHz" in output and "5 V" in output


@pytest.mark.parametrize(
    ("wire", "reply", "hook", "field", "unread"),
    [
        ("SELect:CH1?", b"0\x85", "channel_get", "enabled", None),
        ("CH1:COUPling?", b"DC\xa0", "channel_get", "coupling", None),
        ("CH1:PRObe:ID:TYPE?", b'"bad\x00probe"', "channel_get", "probe_type", None),
        ("HORizontal:DELay:MODe?", b"\x1c0", "timebase_get", "delay_on", None),
        ("TRIGger:STATE?", b":TRIG:STATE \x85SAV", "trigger_state", None, "unknown"),
        ("ACQuire:STATE?", b"0\xa0", "running", None, None),
        ("ACQuire:NUMACq?", b"0\x85", "acquisition_counter", None, None),
    ],
)
async def test_stray_bytes_cannot_turn_a_bad_read_into_a_setting(
    tmp_path, wire, reply, hook, field, unread
):
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda text: (lambda _: reply + b"\n") if text == wire else None
        value = await r.call(hook, *(["CH1"] if hook == "channel_get" else []))
        assert (getattr(value, field) if field else value) == unread
        if wire == "SELect:CH1?":
            with pytest.raises(ToolError, match="whether CH1 is on"):
                await r.call("channel_on", "CH1")


@pytest.mark.parametrize(
    ("wire", "reply", "field"),
    [
        ("CH1:PRObe:GAIN?", b"1E-310", "probe_ratio"),
        ("CH1:OFFSet?", b"-1E-999", "offset_v"),
    ],
)
async def test_unrepresentable_channel_reading_is_not_read(
    tmp_path, wire, reply, field
):
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda text: (lambda _: reply + b"\n") if text == wire else None
        channel = await r.call("channel_get", "CH1")
        assert getattr(channel, field) is None
        assert channel.volts_per_div is not None


async def test_sentinel_in_whole_number_form_is_not_a_count(tmp_path):
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda text: (
            (lambda _: b"991" + b"0" * 35 + b"\n")
            if text == "HORizontal:RECOrdlength?"
            else None
        )
        timebase = await r.call("timebase_get")
        assert timebase.record_length_actual is None
        assert timebase.record_length_nominal is None


@pytest.mark.parametrize(
    "token", [b"TEKTRONIX", b"MSO2024B", SERIAL.encode(), b"CF:91.1CT", b"FV:v1.56"]
)
async def test_identity_does_not_discard_stray_bytes(tmp_path, token):
    async with rig(tmp_path, initialize=False) as r:
        r.tap.rewrite = lambda wire: (
            (lambda reply: reply.replace(token, token + b"\x85"))
            if wire == "*IDN?"
            else None
        )
        with pytest.raises(ToolError):
            await r.call("running")
        assert r.received and set(r.received) == {"*IDN?"}
        assert r.worker.state.identity is None


@pytest.mark.parametrize("reply", [b"NON\x85", b"LOC\xa0NONE", b"LOC\x1cNONE"])
async def test_lock_with_stray_spacing_is_unknown(tmp_path, reply):
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda wire: (
            (lambda _: reply + b"\n") if wire == "LOCk?" else None
        )
        assert await r.call("panel_lock_state") == "unknown"


@pytest.mark.parametrize(
    "wire,bad",
    [
        ("DATa:SOUrce?", b"CH1\x85"),
        ("DATa:COMPosition:AVAILable?", b"COMPOSITE_ENV,\x85COMPOSITE_YT"),
        ("DATa:COMPosition:AVAILable?", b"COMPOSITE_ENV\x85,COMPOSITE_YT"),
        ("DATa:COMPosition?", b"COMPOSITE_YT\x1c"),
    ],
)
async def test_stray_bytes_refuse_a_transfer_before_record_queries(tmp_path, wire, bad):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: (lambda _: bad + b"\n") if text == wire else None
        with pytest.raises(ToolError):
            await r.call("waveform_read", "CH1", width=1)
        assert r.sent[-1] == wire and not waveform_queries(r.sent)


async def test_direct_snapshot_does_not_strip_corruption(tmp_path):
    async with rig(tmp_path) as r:
        parsed = parse(CATALOG, "SELect:CH2 ON")
        r.tap.rewrite = lambda text: (
            (lambda _: b"0\x85\n") if text == "SELect:CH2?" else None
        )
        assert await r.call("direct_snapshot", parsed) == {"SELect:CH2?": "0\x85"}


async def test_stray_control_in_learn_string_refuses_first_change(tmp_path):
    async with rig(tmp_path) as r:
        r.epoch = 1
        r.tap.rewrite = lambda text: (
            (lambda _: b"*RST;\x85:CH1:SCA 1\n") if text == "SET?" else None
        )
        with pytest.raises(ToolError, match="SET"):
            await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        assert r.sent == ["SET?"] and r.kept == 0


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
    "wire,bad,hook,field",
    [
        ("ACQuire:NUMAVg?", b"3", "acquisition_get", "averages"),
        ("TRIGger:A:HOLDoff:TIMe?", b"0", "trigger_get", "holdoff_s"),
        ("HORizontal:SCAle?", b"101", "timebase_get", "seconds_per_div"),
        (
            "HORizontal:RECOrdlength?",
            b"1250001",
            "timebase_get",
            "record_length_nominal",
        ),
    ],
)
async def test_impossible_setting_is_not_a_readback(tmp_path, wire, bad, hook, field):
    async with rig(tmp_path) as r:
        r.tap.rewrite = lambda text: (lambda _: bad + b"\n") if text == wire else None
        assert getattr(await r.call(hook), field) is None


async def test_timebase_hook_rejects_impossible_scale_before_writes(tmp_path):
    async with rig(tmp_path) as r:
        with pytest.raises(ToolError, match="seconds_per_div"):
            await r.call(
                "timebase_set", TimebaseChange(seconds_per_div=1e-9, delay_s=1)
            )
        assert r.sent == []


@pytest.mark.parametrize("reply", [b"12500", b"500000", b"1000001", b"garbled"])
async def test_only_a_supported_record_length_can_set_data_stop(tmp_path, reply):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: (
            (lambda _: reply + b"\n") if text == "WFMOutpre:RECOrdlength?" else None
        )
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
