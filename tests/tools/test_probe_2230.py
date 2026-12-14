"""The Keithley 2220/2230 probe against simulated supplies.

``Fake2230`` behaves as the bench notes say the 2230 does: settings are refused with
-200 until ``SYSTEM:REMOTE``, an unanswered query wedges it until a USBTMC clear, and
per-channel queries read the selected channel. It answers every query it doesn't know
with ``0``. Its default identity is the example bench file's 2230 on the bench-checked
firmware, and the command line takes its unit from a bench file written in tmp_path.
"""

import functools
import json
import re
import sys
from pathlib import Path

import pytest
from conftest import FakeClock, ScriptedDevice

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.config import load_bench
from beamfind.daemon import DEFAULT_CONFIG
from beamfind.effects import Effect
from beamfind.instruments.keithley2230 import LAYOUT_2220, Keithley2230
from beamfind.sim.keithley2230 import Sim2230
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.base import DeviceGone
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from tools import probe_2230 as probe

REPO = Path(__file__).resolve().parents[2]
CATALOG = REPO / "catalogs" / "keithley2230.json"
# The behavioural tests' bench file: the shipped example's supply, with a voltage
# cap asked for on every channel.
FIXTURE = REPO / "tests" / "fixtures" / "bench.toml"

# The tests' bench file's 2230, on the firmware the driver's table says the bench
# checked.
UNIT = load_bench(FIXTURE).units["supply"]
USB_SERIAL, SERIAL = UNIT.usb_serial, UNIT.instrument_serial
CHECKED = frozenset().union(*(row.bench_checked for row in Keithley2230.models))
FIRMWARE = min(CHECKED)
IDN = f"Keithley instruments, 2230-30-1, {SERIAL}, {FIRMWARE}"
IDENTITY = probe.Identity(usb_serial=USB_SERIAL, serial=SERIAL)
OTHER_SERIAL = "other-serial"
NEAR_MISS_SERIAL = "1234568"
CAPS = {
    "usb488_interface_capabilities": 4,
    "usb488_device_capabilities": 15,
    "interrupt_in": True,
}
CHANNELS = ("CH1", "CH2", "CH3")
# The setpoints bench run 2 found, and the enables it left behind.
CHANNEL_STATE = {
    "CH1": {"VOLTAGE?": "10.000", "CURRENT?": "1.000", "CHANNEL:OUTPUT?": "1"},
    "CH2": {"VOLTAGE?": "5.000", "CURRENT?": "0.010", "CHANNEL:OUTPUT?": "1"},
    "CH3": {"VOLTAGE?": "5.000", "CURRENT?": "0.300", "CHANNEL:OUTPUT?": "0"},
}
CHANNEL_DEFAULTS = {
    "VOLTAGE:STEP?": "0.100",
    "CURRENT:STEP?": "0.010",
    "CURRENT:TRIGGERED?": "0.000",
    "VOLTAGE:LEVEL:TRIGGERED?": "0.000",
    "VOLTAGE:LIMIT?": "30.000",
    "VOLTAGE:LIMIT:STATE?": "0",
    "OUTPUT:TIMER?": "0",
    "OUTPUT:TIMER:DELAY?": "60.000",
}
UNIT_REPLIES = {
    "INSTRUMENT:COMBINE?": "NONE",
    "INSTRUMENT:COUPLE?": "CH1",
    "SYSTEM:POSETUP?": "RST",
    "SYSTEM:VERSION?": "1991.0",
    "SYSTEM:MODULE?": "2230-30-1",
    "DISPLAY:TEXT?": '""',
    "*OPC?": "1",
}
# Each channel's set header, by the query that reads it back.
SET_OF = {
    "VOLTAGE": "VOLTAGE?",
    "CURRENT": "CURRENT?",
    "CHANNEL:OUTPUT": "CHANNEL:OUTPUT?",
    "OUTPUT:ENABLE": "OUTPUT:ENABLE?",
    "VOLTAGE:LIMIT": "VOLTAGE:LIMIT?",
    "VOLTAGE:LIMIT:STATE": "VOLTAGE:LIMIT:STATE?",
    "OUTPUT:TIMER": "OUTPUT:TIMER?",
    "OUTPUT:TIMER:DELAY": "OUTPUT:TIMER:DELAY?",
}


class Fake2230(ScriptedDevice):
    """A simulated 2230 for the probe: remote mode, a selected channel, settings per
    channel, an error queue, and the wedge.

    ``log`` holds ``(selected channel, message)`` for every message and ``"<clear>"``
    for every USBTMC clear. ``unanswered`` holds messages that get no reply;
    ``errors_on`` maps a message to the error it queues; ``on_message`` and
    ``on_clear`` let a test change it as the probe runs.
    """

    def __init__(self, clock, idn=IDN, output="0", selected="CH1", measure_delay=0.6):
        super().__init__({}, clock=clock)
        self.idn = idn
        self.output = output
        self.selected = selected
        self.measure_delay = measure_delay
        self.remote = False
        self.errors: list[str] = []
        self.unanswered: set[str] = set()
        self.errors_on: dict[str, str] = {}
        self.ignore_select: set[str] = set()
        self.clear_fails = False
        self.on_message = None
        self.on_clear = None
        self.log: list[tuple[str, str]] = []
        self.channels = {
            ch: CHANNEL_DEFAULTS
            | CHANNEL_STATE[ch]
            | {
                "OUTPUT:ENABLE?": "Enabled"
                if CHANNEL_STATE[ch]["CHANNEL:OUTPUT?"] == "1"
                else "Disabled"
            }
            for ch in CHANNELS
        }
        self.unit = dict(UNIT_REPLIES)
        self.volts = {ch: 0.0 for ch in CHANNELS}  # what MEASURE:VOLTAGE? reads
        self.measure_all: str | None = None  # replaces MEASURE:VOLTAGE? ALL's reply

    def handle(self, message: bytes) -> None:
        text = message.decode("ascii").removesuffix("\n")
        self.log.append((self.selected, text))
        if self.on_message is not None:
            self.on_message(self, text)
        reply = self._respond(text)
        delay = self.measure_delay if text.startswith("MEASURE:") else 0.0
        self.script[message] = (
            [] if reply is None else [(reply.encode() + b"\n", True, delay)]
        )
        super().handle(message)

    def clear(self) -> None:
        self.log.append((self.selected, "<clear>"))
        if self.clear_fails:
            raise OSError(5, "Input/output error")
        super().clear()
        if self.on_clear is not None:
            self.on_clear(self)

    def _respond(self, text: str) -> str | None:
        if text in self.unanswered:
            return None
        if text in self.errors_on:
            self.errors.append(self.errors_on[text])
        header, _, value = text.partition(" ")
        if "?" in header:
            if header == "SYSTEM:ERROR?":
                return self.errors.pop(0) if self.errors else '0,"No error"'
            if header == "*IDN?":
                return self.idn
            if header == "OUTPUT?":
                return self.output
            if header == "INSTRUMENT:SELECT?":
                return self.selected
            if header in self.channels[self.selected]:
                return self.channels[self.selected][header]
            if header == "MEASURE:VOLTAGE?":
                if value == "ALL":
                    if self.measure_all is not None:
                        return self.measure_all
                    return ", ".join(f"{self.volts[ch]:.3f}" for ch in CHANNELS)
                return f"{self.volts[value]:.3f}"
            if header.startswith(("MEASURE:", "FETCH:")):
                return "0.000, 0.000, 0.000" if value == "ALL" else "0.000"
            return self.unit.get(header, "0")
        if header == "SYSTEM:REMOTE":
            self.remote = True
        elif header == "SYSTEM:LOCAL":
            self.remote = False
        elif not self.remote:
            self.errors.append('-200,"Execution error"')
        elif header == "INSTRUMENT:SELECT":
            if value not in self.ignore_select:
                self.selected = value
        elif header == "OUTPUT":
            self.output = "1" if value in ("ON", "1") else "0"
        return None

    def sent(self) -> list[str]:
        return [text for _, text in self.log]

    def writes(self) -> list[tuple[str, str]]:
        """Every message that isn't a query, with the channel selected when it came."""
        return [(ch, t) for ch, t in self.log if "?" not in t and t != "<clear>"]


@pytest.fixture(scope="module")
def cat():
    return catalog()


@pytest.fixture(scope="module")
def plan(cat):
    return probe.plan_probe(cat)


def rig(**kwargs):
    """An open transport, opened with StbMode.NONE, on a simulated port around a
    Fake2230, all on one fake clock."""
    clock = FakeClock()
    dev = Fake2230(clock.monotonic, **kwargs)
    transport = UsbtmcTransport(
        lambda: SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    transport.open()
    return transport, dev, clock


@functools.cache
def catalog():
    return load_catalog(CATALOG)


def run(transport, clock, items, callback=None, **kwargs):
    events = []
    report = probe.run_probe(
        transport,
        items,
        CAPS,
        callback or events.append,
        clock=clock.monotonic,
        sleep=clock.sleep,
        catalog=catalog(),
        **{"identity": IDENTITY} | kwargs,
    )
    json.dumps(report)  # the report is JSON
    return report, events


def make_run(transport, clock, *, identity=IDENTITY):
    """A probe run with an accepted identity, for testing the wire check."""
    run = probe._Run(
        transport,
        CAPS,
        lambda record: None,
        clock.monotonic,
        clock.sleep,
        catalog(),
        identity,
        redact=probe._SerialRedactor(keep_serials=False),
    )
    run.identity_accepted = True
    return run


def pick(plan, *wires, channel=None):
    """The plan's items with these wires, in that order."""
    found = []
    for wire in wires:
        matches = [i for i in plan if i.wire == wire and i.channel == channel]
        assert len(matches) == 1, wire
        found.append(matches[0])
    return found


def outcome(report, wire, channel=None):
    [record] = [
        r for r in report["items"] if r["wire"] == wire and r["channel"] == channel
    ]
    return record["outcome"]


# The plan: what the probe may send


def test_plan_rejects_a_non_channel_infix(cat):
    data = cat.model_dump()
    data["entries"].append(
        {
            "id": "example.slot",
            "header": "SLOT<x>?",
            "page": "example",
            "group": "Example",
            "description": "Read a slot by index.",
            "pattern": "SLOT<x>",
            "infixes": {"x": [1, 3]},
            "query": {"wire": "SLOT{x}?", "effect": "PASSIVE", "reply": "line"},
        }
    )
    catalog_with_slots = type(cat).model_validate(data)
    with pytest.raises(ValueError, match="example.slot.*channel infix"):
        probe.plan_probe(catalog_with_slots, LAYOUT_2220)


def test_plan_excludes_self_test_and_energizing_sets(cat, plan):
    wires = [i.wire for i in plan]
    for wire in ("*TST?", "SYSTEM:KEY?", "OUTPUT 1", "OUTPUT ON"):
        assert wire not in wires
    assert "*TST?" not in {i.read_first for i in plan}
    sets = [i for i in plan if i.kind == "set"]
    # Exactly the set forms the driver uses that can be written back unchanged,
    # less the channel enables, which are only read (ruling R24).
    assert {i.entry_id for i in sets} == {
        "instrument.select",
        "source.voltage",
        "source.current",
        "voltage.limit",
        "voltage.limit.state",
        "output.timer",
        "output.timer.delay",
        "output.state",
    }
    # Nothing of OUTPut:PON: fw 1.15-1.03 doesn't implement it, and each of its
    # queries wedged the 2230 (ruling R26).
    assert "output.pon" not in {i.entry_id for i in plan}
    assert not any(i.wire.startswith("OUTPUT:PON") for i in plan)
    heads = {i.wire.split(" ")[0] for i in sets}
    for head in (
        "*RCL",
        "*SAV",
        "*RST",
        "*TRG",
        "TRIGGER",
        "SYSTEM:POSETUP",
        "APPLY",
        "INSTRUMENT:COMBINE:OFF",
        "INSTRUMENT:COMBINE:PARALLEL",
        "INSTRUMENT:COMBINE:SERIES",
        "INSTRUMENT:COMBINE:TRACK",
        "OUTPUT:SERIES",
        "OUTPUT:PARALLEL",
    ):
        assert head not in heads
    # The master switch is only ever written OFF, and only when it reads off.
    [master] = [i for i in sets if i.entry_id == "output.state"]
    assert (master.wire, master.value, master.read_first) == (
        "OUTPUT OFF",
        False,
        "OUTPUT?",
    )
    # Each set reads its own query first; all but the master switch and the
    # selection write back whatever that query has just read.
    for item in sets:
        assert item.read_first == render(cat.entry(item.entry_id).query, {})
        if item.entry_id not in ("output.state", "instrument.select"):
            assert item.value is None


def test_plan_uses_concrete_channels_and_infixes(plan):
    wires = {i.wire for i in plan if i.kind == "query"}
    assert "MEASURE:VOLTAGE? CH1" in wires
    assert "STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?" in wires
    for head in ("MEASURE:VOLTAGE?", "MEASURE:CURRENT?", "FETCH:POWER?"):
        for channel in ("CH1", "CH2", "CH3", "ALL"):
            assert f"{head} {channel}" in wires
    for x in (1, 2, 3):
        assert f"STATUS:QUESTIONABLE:INSTRUMENT:ISUMMARY{x}:ENABLE?" in wires
    assert not any("{" in w for w in wires)
    # Queries that read the selected channel run once on each channel.
    for wire in ("VOLTAGE?", "CURRENT?", "OUTPUT:ENABLE?", "OUTPUT:TIMER:DELAY?"):
        assert {i.channel for i in plan if i.wire == wire} == set(CHANNELS)
    assert {i.channel for i in plan if i.wire == "OUTPUT?"} == {None}


def test_plan_covers_every_sendable_query(cat, plan):
    sendable = {
        e.id
        for e in cat.entries
        if e.query is not None and e.refused is None and e.query.refused is None
    }
    assert {i.entry_id for i in plan if i.kind == "query"} == sendable


def test_doubtful_spellings_run_last(plan):
    doubtful = {
        "STATUS:OPERATION:INSTRUMENT:ENABLE?",
        "VOLTAGE:LEVEL:TRIGGERED?",
        "SYSTEM:MODULE?",
        "DISPLAY?",
    }
    flags = [i.wire in doubtful for i in plan]
    first = flags.index(True)
    assert all(flags[first:])
    assert {i.wire for i in plan[first:]} == doubtful


def test_set_items_are_rendered(cat, plan):
    sets = [i for i in plan if i.kind == "set"]
    for item in sets:
        form = cat.entry(item.entry_id).set
        assert item.form is form
        if item.value is not None:
            assert item.wire == render(form, {item.arg: item.value})
    assert [i.wire for i in sets if i.entry_id == "output.state"] == ["OUTPUT OFF"]
    assert [i.wire for i in sets if i.entry_id == "instrument.select"] == [
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT CH2",
        "INSTRUMENT:SELECT CH3",
    ]

    # The others render the value read at run time, exactly as the driver would:
    # numbers in fixed decimal, booleans as ON/OFF.
    transport, dev, clock = rig()
    report, _ = run(transport, clock, plan)
    assert report["complete"]
    written = [t for _, t in dev.writes()]
    for wire in (
        "VOLTAGE 10",
        "VOLTAGE 5",
        "CURRENT 1",
        "CURRENT 0.01",
        "CURRENT 0.3",
        "VOLTAGE:LIMIT 30",
        "VOLTAGE:LIMIT:STATE OFF",
        "OUTPUT:TIMER OFF",
        "OUTPUT:TIMER:DELAY 60",
        "OUTPUT OFF",
    ):
        assert wire in written
    for record in report["items"]:
        if record["kind"] == "set":
            item = next(i for i in sets if i.entry_id == record["entry_id"])
            assert record["outcome"] == "answered", record
            assert record["wire"] in written
            assert record["wire"].startswith(item.form.wire + " ")


def test_control_wires_match_catalog(cat):
    """The probe's own reads and writes are the catalog's wires, as the driver's are."""
    assert probe.IDN_Q == render(cat.entry("common.idn").query, {})
    assert probe.OUTPUT_Q == render(cat.entry("output.state").query, {})
    assert probe.OUTPUT_OFF == render(cat.entry("output.state").set, {"state": False})
    assert probe.ERROR_Q == render(cat.entry("system.error").query, {})
    assert probe.REMOTE == render(cat.entry("system.remote").set, {})
    assert probe.LOCAL == render(cat.entry("system.local").set, {})
    assert probe.SELECT_Q == render(cat.entry("instrument.select").query, {})
    assert probe.COMBINE_Q == render(cat.entry("instrument.combine").query, {})
    assert probe.MEASURE_ALL == render(
        cat.entry("measure.voltage").query, {"channel": "ALL"}
    )
    for channel in CHANNELS:
        assert probe.select(channel) == render(
            cat.entry("instrument.select").set, {"channel": channel}
        )


@pytest.mark.parametrize(
    "expect,reply,good",
    [
        ("NR2", "10.000", True),
        ("NR2", "0", True),
        ("NR2", "1.0E+01", False),
        ("NR2", "Enabled", False),
        ("NR1", "16", True),
        ("NR1", "1.5", False),
        ("0|1", "1", True),
        ("0|1", "ON", False),
        ("CH1|CH2|CH3", "CH2", True),
        ("CH1|CH2|CH3", "CH4", False),
        ("NR2,NR2,NR2", "9.97077, 0.00205158, 0", True),
        ("NR2,NR2,NR2", "9.97077, 0.00205158", False),
        ("ERROR", '-200,"Execution error"', True),
        ("TEXT", "anything at all", True),
    ],
)
def test_expect(expect, reply, good):
    assert probe.matches(expect, reply) is good


def test_dry_run_opens_nothing(monkeypatch, capsys):
    """It needs no bench file: it reads none, and opens nothing."""

    def opened(*args, **kwargs):
        raise AssertionError("the dry run opened something")

    for name in ("open_usbtmc", "find_usbtmc", "interface_caps", "load_bench"):
        monkeypatch.setattr(probe, name, opened)
    assert probe.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    for text in (
        "MEASURE:VOLTAGE? CH1",
        "OUTPUT OFF",
        "INSTRUMENT:SELECT CH2",
        "VOLTAGE <as VOLTAGE? reads>",
        "NR2",
        "clear",
        probe.UNCERTAIN,
        "<the unit's instrument_serial>",
        "the bench file's layout",
        "three-channel plan",
        "channels must match the bench file's layout; else stop, nothing more sent",
    ):
        assert text in out
    assert "*TST?" not in out
    assert "R24" not in out


def test_dry_run_names_the_firmware_asked_for(capsys):
    assert probe.main(["--dry-run", "--firmware", "9.99-9.99"]) == 0
    assert "Report firmware annotation: 9.99-9.99" in capsys.readouterr().out


def test_dry_run_uses_the_bench_layout(monkeypatch, capsys, tmp_path):
    nothing_opened(monkeypatch)
    config = bench_file(tmp_path, two_channels=True)
    assert probe.main(["--dry-run", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "two-channel plan" in out
    assert "MEASURE:VOLTAGE? CH2" in out
    assert "CH3" not in out
    assert "ISUMMARY3" not in out


def test_dry_run_reads_the_default_bench_file_for_a_named_unit(
    monkeypatch, capsys, tmp_path
):
    """``--unit`` names a unit in the bench file, so a dry run with it reads the
    default bench file and shows that unit's plan, here a 2220's."""
    nothing_opened(monkeypatch)
    monkeypatch.setattr(
        probe, "DEFAULT_CONFIG", bench_file(tmp_path, two_channels=True)
    )
    assert probe.main(["--dry-run", "--unit", "supply"]) == 0
    out = capsys.readouterr().out
    assert "two-channel plan" in out
    assert "MEASURE:VOLTAGE? CH2" in out
    assert "CH3" not in out
    assert "ISUMMARY3" not in out


# A run: preconditions


def test_refuses_when_output_on(plan):
    transport, dev, clock = rig(output="1")
    report, _ = run(transport, clock, plan)
    assert probe.OUTPUTS_ON in report["stopped"]
    assert not report["complete"]
    assert dev.sent() == ["*IDN?", "OUTPUT?"]


@pytest.mark.parametrize(
    "idn",
    [
        f"Keithley instruments, 2230-30-1, {OTHER_SERIAL}, {FIRMWARE}",
        f"Keithley instruments, 2230-30-1, {NEAR_MISS_SERIAL}, {FIRMWARE}",
        f"Keithley instruments, 2230-30-1, {SERIAL}, ",
        f"Keithley instruments, 2231A-30-3, {SERIAL}, {FIRMWARE}",
        f"Tektronix, 2230-30-1, {SERIAL}, {FIRMWARE}",
        f"Keithley instruments, 2230-30-1, {SERIAL}",
    ],
)
def test_wrong_identity_stops(plan, idn):
    transport, dev, clock = rig(idn=idn)
    report, _ = run(transport, clock, plan)
    assert "identity" in report["stopped"]
    assert dev.sent() == ["*IDN?"]


@pytest.mark.parametrize(
    "reply",
    ["0.000, 0.000, 0.000", "0.000, 0.000, 0.000, 0.000", "A, B, stale, C, D"],
)
def test_misframed_identity_does_not_supply_a_serial(plan, reply):
    transport, dev, clock = rig(idn=reply)
    report, events = run(transport, clock, plan)
    assert dev.sent() == ["*IDN?"]
    assert report["identity"]["matches"] is False
    assert report["identity"]["reply"] == reply
    assert events[0]["reply"] == reply


def test_identity_finds_the_model_in_the_drivers_table(plan):
    """The maker compares case-insensitively, as the driver's identity check does."""
    idn = IDN.replace("Keithley instruments", "KEITHLEY INSTRUMENTS")
    transport, _dev, clock = rig(idn=idn)
    report, _ = run(transport, clock, plan[:1])
    assert report["identity"]["matches"] is True
    assert report["complete"]


@pytest.mark.parametrize("firmware", [FIRMWARE, "2.0-2.0", "3.0-3.0"])
def test_identity_accepts_any_firmware_it_is_given(plan, firmware):
    idn = f"Keithley instruments, 2230-30-1, {SERIAL}, {firmware}"
    transport, _, clock = rig(idn=idn)
    report, _ = run(transport, clock, plan[:1])
    assert report["complete"], report["stopped"]
    assert report["identity"]["matches"] is True
    assert report["identity"]["firmware"] == firmware


def test_the_probe_refuses_a_model_outside_the_table(plan):
    model = "2230G-30-6"
    transport, dev, clock = rig(idn=IDN.replace("2230-30-1", model))
    report, _ = run(transport, clock, plan)
    assert dev.sent() == ["*IDN?"]
    assert report["identity"]["matches"] is False
    assert not report["complete"]
    assert model in report["stopped"]
    assert "not listed" in report["stopped"]


def test_the_probe_refuses_a_layout_mismatch(plan):
    transport, dev, clock = rig(idn=IDN.replace("2230-30-1", "2220-30-1"))
    report, _ = run(transport, clock, plan)
    assert dev.sent() == ["*IDN?"]
    assert report["identity"]["matches"] is False
    assert not report["complete"]
    assert "layout" in report["stopped"]
    assert "2220-30-1" in report["stopped"]


def test_unanswered_precondition_stops_without_clearing(plan):
    transport, dev, clock = rig()
    dev.unanswered.add("OUTPUT?")
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert dev.sent() == ["*IDN?", "OUTPUT?"]  # no clear, nothing more


def test_old_errors_are_drained_and_recorded(plan):
    transport, dev, clock = rig()
    dev.errors = ['-200,"Execution error"'] * 3
    report, _ = run(transport, clock, plan)
    assert report["errors_before"] == ['-200,"Execution error"'] * 3
    assert report["complete"]


# A run: the status byte


def test_status_byte_poll(plan):
    transport, _, clock = rig()
    report, _ = run(transport, clock, plan[:1])
    stb = report["status_byte"]
    assert stb["mode"] == "POLL"
    assert stb["interrupt_in"] is True
    assert stb["measure"]["first_poll_mav"] is False
    assert stb["measure"]["mav_seen"] is True
    assert stb["measure"]["mav_after_read"] is False


def test_status_byte_none_when_mav_never_sets(plan):
    transport, dev, clock = rig()
    dev.stb = lambda: 0
    report, _ = run(transport, clock, plan[:1])
    assert report["status_byte"]["mode"] == "NONE"
    assert report["complete"]


def test_status_byte_none_when_reply_is_at_once(plan):
    transport, _, clock = rig(measure_delay=0.0)
    report, _ = run(transport, clock, plan[:1])
    assert report["status_byte"]["mode"] == "NONE"  # MAV was set at the first poll


# A run: items


def test_inconclusive_item_is_cleared_and_rechecked(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")
    report, _ = run(transport, clock, items)
    assert outcome(report, "SYSTEM:VERSION?") == "inconclusive"
    assert outcome(report, "*OPC?") == "answered"
    sent = dev.sent()
    assert sent.count("<clear>") == 1
    after = sent[sent.index("SYSTEM:VERSION?") + 1 :]
    assert after[:7] == [
        "<clear>",
        "*IDN?",
        "OUTPUT?",
        "MEASURE:VOLTAGE? ALL",
        "SYSTEM:REMOTE",
        "SYSTEM:ERROR?",
        "*OPC?",
    ]
    assert report["recoveries"][0]["after"] == "SYSTEM:VERSION?"
    assert report["recoveries"][0]["output"] == "0"
    assert report["recoveries"][0]["volts"] == [0.0, 0.0, 0.0]
    assert report["complete"]


def test_the_probe_sends_nothing_after_a_post_clear_identity_mismatch(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")
    dev.on_clear = lambda d: setattr(d, "idn", IDN.replace(SERIAL, OTHER_SERIAL))
    report, _ = run(transport, clock, items)
    assert not report["complete"]
    assert probe.UNCERTAIN in report["stopped"]
    assert report["recoveries"][0]["cleared"]
    sent = dev.sent()
    assert sent[sent.index("<clear>") + 1 :] == ["*IDN?"]
    assert not report["local"]


@pytest.mark.parametrize("fault", ["output unanswered", "idn unanswered", "output on"])
def test_stops_when_output_uncertain_after_clear(plan, fault):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")

    def after_clear(d):
        if fault == "output unanswered":
            d.unanswered.add("OUTPUT?")
        elif fault == "idn unanswered":
            d.unanswered.add("*IDN?")
        else:
            d.output = "1"

    dev.on_clear = after_clear
    report, _ = run(transport, clock, items)
    assert probe.UNCERTAIN in report["stopped"]
    assert not report["complete"]
    sent = dev.sent()
    assert sent.count("<clear>") == 1
    assert "*OPC?" not in sent
    tail = sent[sent.index("<clear>") + 1 :]
    if fault == "output on":
        # Read as on: it is turned off (in remote, or the 2230 ignores it) and read
        # again, then the panel goes back to the user.
        assert tail == [
            "*IDN?",
            "OUTPUT?",
            "SYSTEM:REMOTE",
            "OUTPUT OFF",
            "OUTPUT?",
            "SYSTEM:LOCAL",
        ]
        assert dev.output == "0"
    elif fault == "output unanswered":
        assert tail == ["*IDN?", "OUTPUT?"]  # wedged again: nothing more is sent
    else:
        assert tail == ["*IDN?"]


def test_stops_when_clear_fails(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")
    dev.clear_fails = True
    report, _ = run(transport, clock, items)
    assert probe.UNCERTAIN in report["stopped"]
    assert dev.sent()[-2:] == ["SYSTEM:VERSION?", "<clear>"]


def test_firmware_error_is_the_items(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.errors_on["SYSTEM:VERSION?"] = '-113,"Undefined header"'
    report, _ = run(transport, clock, items)
    assert outcome(report, "SYSTEM:VERSION?") == "firmware error -113"
    assert outcome(report, "*OPC?") == "answered"
    assert {"after": "SYSTEM:VERSION?", "error": '-113,"Undefined header"'} in (
        report["errors"]
    )
    assert dev.sent().count("<clear>") == 0


def test_unexpected_reply(plan):
    items = pick(plan, "SYSTEM:POSETUP?")
    transport, dev, clock = rig()
    dev.unit["SYSTEM:POSETUP?"] = "MAYBE"
    report, _ = run(transport, clock, items)
    [record] = report["items"]
    assert (record["outcome"], record["reply"]) == ("unexpected reply", "MAYBE")


def test_inconclusive_per_channel_query_is_not_repeated(plan):
    items = [i for i in plan if i.wire == "VOLTAGE:LEVEL:TRIGGERED?"]
    transport, dev, clock = rig()
    dev.unanswered.add("VOLTAGE:LEVEL:TRIGGERED?")
    report, _ = run(transport, clock, items)
    assert outcome(report, "VOLTAGE:LEVEL:TRIGGERED?", "CH1") == "inconclusive"
    for channel in ("CH2", "CH3"):
        assert outcome(report, "VOLTAGE:LEVEL:TRIGGERED?", channel).startswith(
            "skipped"
        )
    assert dev.sent().count("VOLTAGE:LEVEL:TRIGGERED?") == 1
    assert dev.sent().count("<clear>") == 1


# A run: channel selection


def test_selection_confirmed_before_per_channel_items(plan):
    transport, dev, clock = rig()
    report, _ = run(transport, clock, plan)
    assert report["complete"]
    queries = {
        (i.channel, i.wire) for i in plan if i.channel is not None and i.kind == "query"
    }
    selected, confirmed = None, False
    seen = set()
    for actual, text in dev.log:
        header = text.split(" ")[0]
        if header == "INSTRUMENT:SELECT":
            selected, confirmed = text.split(" ")[1], False
        elif text == "INSTRUMENT:SELECT?":
            confirmed = selected is not None and actual == selected
        elif text == "<clear>":
            confirmed = False
        elif any(text == wire for _, wire in queries) or header in SET_OF:
            # Read or written only on the channel last selected and confirmed.
            assert confirmed and actual == selected, (selected, text)
            seen.add((selected, text))
    assert queries <= seen
    for channel in CHANNELS:
        assert (
            channel,
            f"VOLTAGE {float(CHANNEL_STATE[channel]['VOLTAGE?']):g}",
        ) in seen


def test_unconfirmed_selection_skips_that_channel(plan):
    transport, dev, clock = rig()
    dev.ignore_select.add("CH2")
    report, _ = run(transport, clock, plan)
    for record in report["items"]:
        if record["channel"] == "CH2":
            assert record["outcome"].startswith("skipped"), record
    sent = dev.sent()
    assert sent.count("INSTRUMENT:SELECT CH2") == 1  # tried once, then left alone
    n = sent.index("INSTRUMENT:SELECT CH2")
    nxt = next(
        i for i in range(n + 1, len(sent)) if sent[i].startswith("INSTRUMENT:SELECT ")
    )
    assert set(sent[n + 1 : nxt]) <= {"INSTRUMENT:SELECT?", "SYSTEM:ERROR?"}
    assert report["selections"][-1]["confirmed"] is True
    assert {"channel": "CH2", "reply": "CH1", "confirmed": False} in [
        {k: s[k] for k in ("channel", "reply", "confirmed")}
        for s in report["selections"]
    ]
    assert report["complete"]


def test_restores_selection_and_local(plan):
    transport, dev, clock = rig(selected="CH2")
    report, _ = run(transport, clock, plan)
    assert report["original_selection"] == "CH2"
    assert report["restored_selection"] == {"channel": "CH2", "confirmed": True}
    assert dev.sent()[-5:] == [
        "INSTRUMENT:SELECT CH2",
        "INSTRUMENT:SELECT?",
        "SYSTEM:ERROR?",
        "SYSTEM:LOCAL",
        "SYSTEM:ERROR?",
    ]
    assert (dev.selected, dev.remote) == ("CH2", False)
    assert report["local"] is True
    assert report["complete"]


# A run: what it writes


def test_every_write_leaves_the_supply_as_it_was(plan):
    transport, dev, clock = rig()
    before = json.dumps(dev.channels, sort_keys=True), dev.output, dict(dev.unit)
    report, _ = run(transport, clock, plan)
    assert report["complete"]
    for channel, text in dev.writes():
        header, _, value = text.partition(" ")
        if header in ("SYSTEM:REMOTE", "SYSTEM:LOCAL"):
            assert not value
        elif header == "INSTRUMENT:SELECT":
            assert value in CHANNELS
        elif header == "OUTPUT":
            assert value == "OFF"
        else:
            # A write-back: the value the selected channel's query reads.
            read = dev.channels[channel][SET_OF[header]]
            assert same_value(read, value), (channel, text, read)
    assert (json.dumps(dev.channels, sort_keys=True), dev.output, dev.unit) == before
    assert dev.output == "0"
    assert dev.errors == []


def same_value(read: str, written: str) -> bool:
    """Whether a written argument is the value a query read."""
    names = {"ON": "1", "OFF": "0", "ENABLED": "1", "DISABLED": "0"}
    a, b = names.get(read.upper(), read), names.get(written.upper(), written)
    try:
        return float(a) == float(b)
    except ValueError:
        return a == b


def test_run_refuses_items_outside_the_allowlist(cat):
    """run_probe checks its own allowlist, whatever list it is given."""
    master = cat.entry("output.state")
    items = [
        probe.ProbeItem("common.tst", "query", "*TST?", "NR1"),
        probe.ProbeItem(
            "output.state", "set", "OUTPUT ON", "", "OUTPUT?", None, master.set,
            "state", True,
        ),
        probe.ProbeItem(
            "source.apply", "set", "APPLY CH1,5,1", "", "VOLTAGE?", "CH1",
            cat.entry("source.apply").set, "channel", "CH1",
        ),
        probe.ProbeItem(
            "source.voltage", "set", "VOLTAGE <as VOLTAGE? reads>", "", "VOLTAGE?",
            None, cat.entry("source.voltage").set, "volts",
        ),
        probe.ProbeItem(
            "channel.output", "set", "CHANNEL:OUTPUT <as CHANNEL:OUTPUT? reads>", "",
            "CHANNEL:OUTPUT?", "CH1", cat.entry("channel.output").set, "state",
        ),
        probe.ProbeItem(
            "output.enable", "set", "OUTPUT:ENABLE 1", "", "OUTPUT:ENABLE?", "CH1",
            cat.entry("output.enable").set, "enable", 1,
        ),
        # Review round 1 (R25): compound, misfiled or mismatched items.
        probe.ProbeItem("common.idn", "query", "*RST;*IDN?", "TEXT"),
        probe.ProbeItem("common.idn", "query", "OUTPUT?", "TEXT"),
        probe.ProbeItem("common.idn", "query", "*IDN?\t", "TEXT"),
        probe.ProbeItem(
            "source.voltage", "set", "VOLTAGE <as CURRENT? reads>", "", "CURRENT?",
            "CH1", cat.entry("source.voltage").set, "volts",
        ),
        probe.ProbeItem(
            "source.voltage", "set", "VOLTAGE <as VOLTAGE? reads>", "", "VOLTAGE?",
            "CH1", cat.entry("source.current").set, "amps",
        ),
        probe.ProbeItem(
            "instrument.select", "set", "INSTRUMENT:SELECT CH2", "",
            "INSTRUMENT:SELECT?", "CH1", cat.entry("instrument.select").set,
            "channel", "CH1",
        ),
    ]  # fmt: skip
    transport, dev, clock = rig()
    report, _ = run(transport, clock, items)
    for record in report["items"]:
        assert record["outcome"].startswith("skipped: not allowed"), record
    assert not {"*TST?", "OUTPUT ON", "APPLY CH1,5,1", "*RST;*IDN?"} & set(dev.sent())
    assert not {"CURRENT?", "VOLTAGE?", "INSTRUMENT:SELECT CH2"} & set(dev.sent())
    assert not any(t.startswith("VOLTAGE ") for _, t in dev.writes())
    assert not any(
        t.startswith(("CHANNEL:OUTPUT ", "OUTPUT:ENABLE ")) for t in dev.sent()
    )


# Ruling R24: output enables are only read, and nothing sends ON or 1 to an
# output-control form.

OUTPUT_CONTROL = ("output.state", "channel.output", "output.enable")


def test_plan_has_no_output_enable_writes(plan):
    planned_sets = [i for i in plan if i.kind == "set"]
    assert not [i for i in planned_sets if i.entry_id in OUTPUT_CONTROL[1:]]
    for item in planned_sets:
        if item.value is not None:  # an exact wire; the others render at run time
            assert probe.output_control_refusal(item.wire) is None


@pytest.mark.parametrize(
    "enables",
    [
        {"CH1": "1", "CH2": "1", "CH3": "0"},  # as bench run 2 left them
        {"CH1": "1", "CH2": "1", "CH3": "1"},
        {"CH1": "0", "CH2": "0", "CH3": "0"},
    ],
)
def test_run_never_writes_output_enables(cat, plan, enables):
    """Across the whole planned and executed run, no output-control set is sent but
    the master's OFF, and no channel enable is written, whatever the enables read."""
    transport, dev, clock = rig()
    for channel, state in enables.items():
        dev.channels[channel]["CHANNEL:OUTPUT?"] = state
        dev.channels[channel]["OUTPUT:ENABLE?"] = (
            "Enabled" if state == "1" else "Disabled"
        )
    report, _ = run(transport, clock, plan)
    assert report["complete"]
    sent = [t for t in dev.sent() if t != "<clear>"]
    output_sets = []
    for text in sent:
        parsed = parse(cat, text)  # every sent text parses to its catalog form
        if parsed.kind == "set" and parsed.entry.id in OUTPUT_CONTROL:
            output_sets.append((parsed.entry.id, parsed.args))
    assert output_sets == [("output.state", {"state": False})]
    # The enables were read on every channel, and left as found.
    for wire in ("CHANNEL:OUTPUT?", "OUTPUT:ENABLE?"):
        for channel in CHANNELS:
            assert outcome(report, wire, channel) == "answered"
    assert dev.output == "0"


@pytest.mark.parametrize(
    "wire",
    [
        "OUTPUT ON",
        "OUTPUT 1",
        "OUTP ON",
        ":SOUR:OUTP:STAT:ALL 1",
        "OUTPUT",
        "CHANNEL:OUTPUT ON",
        "CHANNEL:OUTPUT OFF",
        "CHAN:OUTP 0",
        "OUTPUT:ENABLE 1",
        "OUTPUT:ENABLE 0",
        "sour:outp:enab 1",
        "CHAN:OUTP?;:CHAN:OUTP 1",
        "*IDN?;:OUTP ON",
        "OUTPUT\tON",
        "OUTPUT\tOFF",
    ],
)
def test_output_control_refusal(wire):
    assert probe.output_control_refusal(wire) is not None


@pytest.mark.parametrize(
    "wire",
    [
        "OUTPUT OFF",
        "OUTP OFF",
        "OUTPUT?",
        "CHANNEL:OUTPUT?",
        "OUTPUT:ENABLE?",
        "OUTPUT:TIMER ON",
        "OUTPUT:PON RST",
    ],
)
def test_output_control_allowed(wire):
    assert probe.output_control_refusal(wire) is None


@pytest.mark.parametrize("wire", ["OUTPUT ON", "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 1"])
def test_send_refuses_output_control(wire):
    """The last line of defence: the run's own send refuses them, sending nothing."""
    transport, dev, clock = rig()
    run = make_run(transport, clock)
    with pytest.raises(probe._Stop, match="never written|only ever written OFF"):
        run._send(wire)
    assert dev.sent() == []


def test_out_of_range_readback_is_not_written_back(plan):
    items = [i for i in plan if i.channel == "CH1"]
    transport, dev, clock = rig()
    dev.channels["CH1"]["VOLTAGE:LIMIT?"] = "30.100"  # MAX, p. 2-35
    report, _ = run(transport, clock, items)
    [record] = [
        r
        for r in report["items"]
        if r["entry_id"] == "voltage.limit" and r["kind"] == "set"
    ]
    assert record["outcome"].startswith("skipped")
    assert "30.1" in record["outcome"]
    assert not any(t.startswith("VOLTAGE:LIMIT ") for _, t in dev.writes())
    assert report["complete"]


def test_set_waits_for_a_clean_read_of_its_query(plan):
    items = [i for i in plan if i.channel == "CH1"]
    transport, dev, clock = rig()
    dev.errors_on["VOLTAGE?"] = '-113,"Undefined header"'
    report, _ = run(transport, clock, items)
    assert outcome(report, "VOLTAGE?", "CH1") == "firmware error -113"
    assert outcome(report, "VOLTAGE <as VOLTAGE? reads>", "CH1").startswith("skipped")
    assert not any(t.startswith("VOLTAGE ") for _, t in dev.writes())
    assert outcome(report, "CURRENT 1", "CH1") == "answered"


def test_unparsable_readback_is_not_written_back(plan):
    items = [i for i in plan if i.channel == "CH1"]
    transport, dev, clock = rig()
    dev.channels["CH1"]["OUTPUT:TIMER?"] = "Maybe"
    report, _ = run(transport, clock, items)
    [record] = [
        r
        for r in report["items"]
        if r["entry_id"] == "output.timer" and r["kind"] == "set"
    ]
    assert record["outcome"].startswith("skipped")
    assert not any(t.startswith("OUTPUT:TIMER ") for _, t in dev.writes())


def test_writes_need_combine_none(plan):
    transport, dev, clock = rig()
    dev.unit["INSTRUMENT:COMBINE?"] = "Series"
    report, _ = run(transport, clock, plan)
    for record in report["items"]:
        if record["kind"] == "set":
            assert record["outcome"].startswith("skipped"), record
    heads = {t.split(" ")[0] for _, t in dev.writes()}
    assert heads <= {"SYSTEM:REMOTE", "SYSTEM:LOCAL", "INSTRUMENT:SELECT"}


def test_output_read_after_every_energizing_write(cat, plan):
    transport, dev, clock = rig()
    run(transport, clock, plan)
    sent = dev.sent()
    for n, text in enumerate(sent):
        header = text.split(" ")[0]
        entries = [e for e in cat.entries if e.set is not None and e.set.wire == header]
        if entries and entries[0].set.effect >= Effect.ENERGIZE:
            assert sent[n + 1 : n + 3] == ["OUTPUT?", "MEASURE:VOLTAGE? ALL"], text


def test_no_clear_while_output_unknown_after_a_write(plan):
    """A write-back of an energize-class form leaves the output unknown until OUTPUT?
    reads 0 again, so no reply there means stop, never clear."""
    transport, dev, clock = rig()

    def wedge_after_write(d, text):
        if text.startswith("VOLTAGE:LIMIT:STATE "):
            d.unanswered.add("OUTPUT?")

    dev.on_message = wedge_after_write
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    sent = dev.sent()
    assert "<clear>" not in sent
    assert sent[-2].startswith("VOLTAGE:LIMIT:STATE ") and sent[-1] == "OUTPUT?"


def test_output_on_after_a_write_is_turned_off(plan):
    transport, dev, clock = rig()

    def switch_on(d, text):
        if text == "VOLTAGE:LIMIT 30":
            d.output = "1"

    dev.on_message = switch_on
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    sent = dev.sent()
    n = sent.index("VOLTAGE:LIMIT 30")
    assert sent[n + 1 :] == [
        "OUTPUT?",
        "SYSTEM:REMOTE",
        "OUTPUT OFF",
        "OUTPUT?",
        "SYSTEM:LOCAL",
    ]
    assert dev.output == "0"


def test_unplugged_mid_run_stops(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()

    def unplug(d, text):
        if text == "SYSTEM:VERSION?":
            d.gone = True

    dev.on_message = unplug
    report, _ = run(transport, clock, items)
    assert probe.UNCERTAIN in report["stopped"]
    assert "<clear>" not in dev.sent()


# The command line


def bench_file(
    tmp_path, *others: str, usb_serial=USB_SERIAL, two_channels=False
) -> Path:
    """The tests' bench file, plus each of ``others``: a copy of its unit named
    ``name`` (``name:driver``, else keithley2230) with the serials OTHER_SERIAL."""
    example = FIXTURE.read_text(encoding="utf-8")
    supply = example.replace(
        f'usb_serial = "{USB_SERIAL}"', f'usb_serial = "{usb_serial}"'
    )
    if two_channels:
        supply = re.sub(r"^CH3 = .*\n", "", supply, flags=re.MULTILINE)
    parts = [f'state_dir = "{tmp_path / "state"}"\n', supply]
    for other in others:
        name, _, driver = other.partition(":")
        part = example.replace("[units.supply", f"[units.{name}")
        part = part.replace(f'"{USB_SERIAL}"', f'"{OTHER_SERIAL}"')
        part = part.replace(f'"{SERIAL}"', f'"{OTHER_SERIAL}"')
        if driver:
            part = part.replace('driver = "keithley2230"', f'driver = "{driver}"')
        parts.append(part)
    path = tmp_path / "bench.toml"
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


def nothing_opened(monkeypatch):
    def opened(*args, **kwargs):
        raise AssertionError("the probe opened something")

    for name in ("open_usbtmc", "find_usbtmc", "interface_caps"):
        monkeypatch.setattr(probe, name, opened)


def test_main_runs_and_prints_the_report(monkeypatch, capsys, tmp_path):
    dev = Fake2230(FakeClock().monotonic, measure_delay=0.0)
    node = DeviceNode(Path("/dev/usbtmc1"), "1-8.4", "05e6", "2230", USB_SERIAL)
    calls = []

    def find(vid, pids, serial):
        calls.append(("find", vid, pids, serial))
        return node

    def opener(vid, pids, serial, stb_mode):
        calls.append(("open", vid, pids, serial, stb_mode))
        return UsbtmcTransport(
            lambda: SimKernelPort(dev), stb_mode, usb_path=node.usb_path
        )

    monkeypatch.setattr(probe, "find_usbtmc", find)
    monkeypatch.setattr(probe, "interface_caps", lambda n: dict(CAPS))
    monkeypatch.setattr(probe, "open_usbtmc", opener)
    config = bench_file(tmp_path)
    assert (
        probe.main(["--config", str(config), "--report", str(tmp_path / "p.json")]) == 0
    )
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["identity"]["serial"] == "<serial>"
    assert report["capabilities"] == CAPS
    assert report["complete"]
    assert ("find", "05e6", ("2230", "2220"), USB_SERIAL) in calls
    assert ("open", "05e6", ("2230", "2220"), USB_SERIAL, StbMode.NONE) in calls
    assert err  # progress, one JSON line per record
    for line in err.splitlines():
        json.loads(line)


@pytest.mark.parametrize("keep_serials", [False, True], ids=["default", "keep"])
def test_main_reports_a_missing_supply(monkeypatch, capsys, tmp_path, keep_serials):
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: None)
    args = ["--config", str(bench_file(tmp_path, usb_serial="7654321"))]
    if keep_serials:
        args.append("--keep-serials")
    assert probe.main(args) == 1
    error = capsys.readouterr().err
    assert "not found" in error
    assert ("7654321" in error) is keep_serials
    if not keep_serials:
        assert "<serial>" in error


def test_main_reports_a_gone_node(monkeypatch, capsys, tmp_path):
    node = DeviceNode(Path("/dev/usbtmc1"), "1-8.4", "05e6", "2230", USB_SERIAL)
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: node)

    def gone(n):
        raise DeviceGone("gone")

    monkeypatch.setattr(probe, "interface_caps", gone)
    assert probe.main(["--config", str(bench_file(tmp_path))]) == 1


# The command line: which 2230 (the identity check is a safety gate)


def test_main_reads_the_services_bench_file_by_default():
    assert probe.DEFAULT_CONFIG == DEFAULT_CONFIG


def test_main_probes_the_unit_named(monkeypatch, capsys, tmp_path):
    """--unit picks one of several 2230s: the probe looks for its USB serial, and
    *IDN? must name its instrument serial."""
    dev = simulated_bench(monkeypatch)
    dev.idn = f"Keithley instruments, 2230-30-1, {OTHER_SERIAL}, {FIRMWARE}"
    found = []
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: found.append(a) or NODE)
    config = bench_file(tmp_path, "spare")
    path = tmp_path / "probe.json"
    argv = [
        "--config",
        str(config),
        "--unit",
        "spare",
        "--report",
        str(path),
        "--keep-serials",
    ]
    assert probe.main(argv) == 0
    assert found == [("05e6", ("2230", "2220"), OTHER_SERIAL)]
    report = json.loads(capsys.readouterr().out)
    assert report["complete"]
    assert report["identity"]["serial"] == OTHER_SERIAL
    # Named, the other 2230 is refused by its identity: *IDN? doesn't name it.
    argv = ["--config", str(config), "--unit", "supply", "--report", str(path)]
    assert probe.main(argv) == 1
    assert "wrong identity" in json.loads(capsys.readouterr().out)["stopped"]
    assert dev.sent()[-1] == "*IDN?"


@pytest.mark.parametrize(
    ("others", "unit", "message"),
    [
        (["spare"], None, "2 units with driver keithley2230 (spare, supply): name one"),
        ([], "nosuch", "no unit 'nosuch'"),
        (["meter:dmm4020"], "meter", "unit 'meter' has driver 'dmm4020'"),
    ],
    ids=["two-2230s", "unknown-unit", "other-driver"],
)
def test_main_refuses_an_unclear_unit(
    monkeypatch, capsys, tmp_path, others, unit, message
):
    nothing_opened(monkeypatch)
    config = bench_file(tmp_path, *others)
    argv = ["--config", str(config)] + (["--unit", unit] if unit else [])
    assert probe.main(argv) == 1
    err = capsys.readouterr().err
    assert message in err
    assert str(config) in err


def test_main_refuses_a_bench_file_without_a_2230(monkeypatch, capsys, tmp_path):
    nothing_opened(monkeypatch)
    config = bench_file(tmp_path)
    config.write_text(
        config.read_text().replace('driver = "keithley2230"', 'driver = "dmm4020"')
    )
    assert probe.main(["--config", str(config)]) == 1
    assert "no unit with driver keithley2230" in capsys.readouterr().err


def test_main_refuses_a_missing_bench_file(monkeypatch, capsys, tmp_path):
    nothing_opened(monkeypatch)
    missing = tmp_path / "no-bench.toml"
    assert probe.main(["--config", str(missing)]) == 1
    assert str(missing) in capsys.readouterr().err


def test_main_firmware_option(monkeypatch, capsys, tmp_path):
    """The report retains both the firmware read and the operator's annotation."""
    dev = simulated_bench(monkeypatch)
    config, report = str(bench_file(tmp_path)), str(tmp_path / "probe.json")
    argv = ["--config", config, "--firmware", "9.99-9.99", "--report", report]
    assert probe.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["complete"]
    assert result["identity"]["firmware"] == FIRMWARE
    assert result["firmware_override"] == "9.99-9.99"
    assert "*IDN?" in dev.sent()


# Review round 1: every sent text is one catalog form (R25.1)


@pytest.mark.parametrize(
    "wire",
    [
        "*IDN?;:OUTP ON",
        "CHAN:OUTP?;:CHAN:OUTP 1",
        "*RST;*IDN?",
        "OUTPUT\tOFF",
        "OUTPUT  OFF",
        " OUTPUT OFF",
        "OUTPUT OFF ",
        "OUTPUT OFF\n",
        "*IDN?\r",
        "*RST",
        "*TST?",
        "SYSTEM:KEY 1",
        "VOLTAGE 31",
        "VOLT:LIM MAX",
        "INSTRUMENT:COMBINE:SERIES",
        "NOT:A:COMMAND?",
        'DISPLAY:TEXT "a b"',
        "MEAS:VOLT?",
        "OUTPUT:PON?",  # R26
        "OUTPUT:PON RST",
    ],
)
def test_send_refuses_what_isnt_one_catalog_form(wire):
    transport, dev, clock = rig()
    with pytest.raises(probe._Stop, match="refused to send"):
        make_run(transport, clock)._send(wire)
    assert dev.sent() == []


@pytest.mark.parametrize(
    "wire",
    [
        "*IDN?",
        "OUTPUT?",
        "OUTPUT OFF",
        "SYSTEM:ERROR?",
        "SYSTEM:REMOTE",
        "SYSTEM:LOCAL",
        "INSTRUMENT:SELECT CH3",
        "MEASURE:VOLTAGE? ALL",
        "VOLTAGE 10",
    ],
)
def test_send_allows_catalog_forms(wire):
    transport, dev, clock = rig()
    make_run(transport, clock)._send(wire)
    assert dev.sent() == [wire]


def test_send_refuses_ch3_with_a_2220_identity():
    transport, dev, clock = rig()
    identity = probe.Identity(USB_SERIAL, SERIAL, LAYOUT_2220)
    run = make_run(transport, clock, identity=identity)
    with pytest.raises(probe._Stop, match="CH3 is outside the two-channel layout"):
        run._send("MEASURE:VOLTAGE? CH3")
    assert dev.sent() == []


def test_send_refuses_remote_without_accepted_identity():
    transport, dev, clock = rig()
    run = make_run(transport, clock)
    run.identity_accepted = False
    with pytest.raises(probe._Stop, match="identity hasn't been accepted"):
        run._send("SYSTEM:REMOTE")
    assert dev.sent() == []


def test_hand_back_does_not_attempt_local_without_accepted_identity():
    transport, dev, clock = rig()
    run = make_run(transport, clock)
    run.identity_accepted = False
    run.in_remote = True
    run._hand_back()
    assert dev.sent() == []
    assert not run.result["local"]
    # If hand-back calls _send anyway, the send gate records a failed attempt.
    assert "local_failed" not in run.result


# Review round 1: always hand back, always report


class FailingCallback:
    """A report callback that fails on its call number ``after + 1``, and every one
    after it."""

    def __init__(self, after, error):
        self.after = after
        self.error = error
        self.records = []

    def __call__(self, record):
        self.records.append(record)
        if len(self.records) > self.after:
            raise self.error


@pytest.mark.parametrize("after", [5, 40])
def test_a_failing_report_callback_is_recorded_not_raised(plan, after):
    transport, dev, clock = rig()
    callback = FailingCallback(after, BrokenPipeError(32, "Broken pipe"))
    report, _ = run(transport, clock, plan, callback)
    assert report["complete"]
    assert len(report["report_failures"]) == 1
    assert "BrokenPipeError" in report["report_failures"][0]
    assert len(callback.records) == after + 1  # not called again once it failed
    assert dev.sent()[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]
    assert not dev.remote


def test_hand_back_records_a_failure_setting_the_write_timeout(monkeypatch):
    transport, dev, clock = rig()
    run = make_run(transport, clock)
    run.in_remote = True

    def fail_timeout(self, ms):
        raise OSError(5, "test timeout setup failure")

    monkeypatch.setattr(SimKernelPort, "set_timeout", fail_timeout)
    run._hand_back()
    assert dev.sent() == []
    assert "test timeout setup failure" in run.result["local_failed"]


@pytest.mark.parametrize("after", [5, 40])
def test_an_interrupt_hands_back_then_reraises(plan, after):
    transport, dev, clock = rig()
    result = {}
    with pytest.raises(KeyboardInterrupt):
        run(
            transport,
            clock,
            plan,
            FailingCallback(after, KeyboardInterrupt()),
            result=result,
        )
    assert dev.sent()[-1] == "SYSTEM:LOCAL"
    assert not dev.remote
    assert "interrupted" in result["stopped"]
    assert not result["complete"]
    assert len(result["items"]) == len(plan)
    assert result["summary"]["not run"]
    json.dumps(result)


def test_a_stop_hands_back_before_reporting(plan):
    transport, dev, clock = rig()
    seen = {}

    def callback(record):
        if record["event"] == "stopped":
            seen["sent"] = list(dev.sent())

    def switch_on(d, text):
        if text == "VOLTAGE:LIMIT 30":
            d.output = "1"

    dev.on_message = switch_on
    report, _ = run(transport, clock, plan, callback)
    assert probe.UNCERTAIN in report["stopped"]
    assert seen["sent"][-1] == "SYSTEM:LOCAL"


def test_a_probe_fault_returns_the_report(plan, monkeypatch):
    def broken(argument, reply):
        raise RuntimeError("a fault in the probe")

    monkeypatch.setattr(probe, "_value_read", broken)
    transport, dev, clock = rig()
    report, _ = run(transport, clock, plan)
    assert "probe fault" in report["stopped"]
    assert "RuntimeError: a fault in the probe" in report["traceback"]
    assert not report["complete"]
    assert dev.sent()[-1] == "SYSTEM:LOCAL"
    assert len(report["items"]) == len(plan)


def test_unreached_items_are_recorded_as_not_run(plan):
    transport, dev, clock = rig()

    def switch_on(d, text):
        if text == "VOLTAGE:LIMIT 30":
            d.output = "1"

    dev.on_message = switch_on
    report, _ = run(transport, clock, plan)
    records = report["items"]
    assert len(records) == len(plan)
    assert [(r["wire"], r["channel"]) for r in records[-3:]] == [
        ("VOLTAGE:LEVEL:TRIGGERED?", ch) for ch in CHANNELS
    ]
    n = next(i for i, r in enumerate(records) if r["outcome"] == "stopped")
    assert all(r["outcome"] == "not run" for r in records[n + 1 :])
    assert len(report["summary"]["not run"]) == len(records) - n - 1


def test_a_stop_before_the_items_records_them_all_as_not_run(plan):
    transport, _, clock = rig(output="1")
    report, _ = run(transport, clock, plan)
    assert [r["outcome"] for r in report["items"]] == ["not run"] * len(plan)


# Review round 1: a selection write-back that doesn't read back is forgotten (R25.5)


def test_selection_write_back_that_does_not_read_back_is_forgotten(plan):
    items = [i for i in plan if i.channel == "CH1"]
    transport, dev, clock = rig()
    count = {"n": 0}

    def misbehave(d, text):
        if text == "INSTRUMENT:SELECT CH1":
            count["n"] += 1
            if count["n"] == 2:  # the write-back: the 2230 lands on CH2 instead
                d.ignore_select.add("CH1")
                d.selected = "CH2"
            else:
                d.ignore_select.discard("CH1")

    dev.on_message = misbehave
    report, _ = run(transport, clock, items)
    assert outcome(report, "INSTRUMENT:SELECT CH1", "CH1") == "changed"
    assert dev.sent().count("INSTRUMENT:SELECT CH1") >= 3  # selected again
    for actual, text in dev.log:
        header = text.split(" ")[0]
        if header in SET_OF or header in SET_OF.values():
            assert actual == "CH1", text  # nothing read or written on CH2


# Review round 1: a channel lit while the master reads off (R25.7)


def test_channel_live_at_the_start_refuses(plan):
    transport, dev, clock = rig()
    dev.volts["CH2"] = 5.0
    report, _ = run(transport, clock, plan)
    assert probe.OUTPUTS_ON in report["stopped"]
    assert "CH2" in report["stopped"] and "5" in report["stopped"]
    assert dev.sent() == ["*IDN?", "OUTPUT?", "MEASURE:VOLTAGE? ALL"]


@pytest.mark.parametrize("volts,stops", [(0.05, False), (0.051, True), (-0.06, True)])
def test_off_threshold(plan, volts, stops):
    assert probe.PROBE_OFF_VOLTS == 0.05
    transport, dev, clock = rig()
    dev.volts["CH3"] = volts
    report, _ = run(transport, clock, plan[:1])
    assert bool(report["stopped"]) is stops
    assert "<clear>" not in dev.sent()


def test_channel_lit_after_a_write_is_an_alarm(plan):
    transport, dev, clock = rig()

    def light(d, text):
        if text == "VOLTAGE:LIMIT 30":
            d.volts["CH1"] = 9.999  # the master stays off

    dev.on_message = light
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert "CH1" in report["stopped"] and "9.999" in report["stopped"]
    sent = dev.sent()
    assert "<clear>" not in sent
    n = sent.index("VOLTAGE:LIMIT 30")
    assert sent[n + 1 :] == [
        "OUTPUT?",
        "MEASURE:VOLTAGE? ALL",
        "SYSTEM:REMOTE",
        "OUTPUT OFF",
        "OUTPUT?",
        "SYSTEM:LOCAL",
    ]


def test_a_measure_item_above_the_threshold_is_an_alarm(plan):
    items = pick(plan, "MEASURE:VOLTAGE? CH3", "*OPC?")
    transport, dev, clock = rig()

    def light(d, text):
        if text == "MEASURE:VOLTAGE? CH3":
            d.volts["CH3"] = 0.2

    dev.on_message = light
    report, _ = run(transport, clock, items)
    assert probe.UNCERTAIN in report["stopped"]
    assert "CH3" in report["stopped"]
    assert "*OPC?" not in dev.sent() and "<clear>" not in dev.sent()


def test_no_reply_to_the_voltage_check_after_a_write_stops_without_clearing(plan):
    transport, dev, clock = rig()

    def wedge(d, text):
        if text == "VOLTAGE:LIMIT 30":
            d.unanswered.add("MEASURE:VOLTAGE? ALL")

    dev.on_message = wedge
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert "<clear>" not in dev.sent()
    assert dev.sent()[-1] == "MEASURE:VOLTAGE? ALL"


@pytest.mark.parametrize("reply", ["0.000, 0.000", "0.000, OFF, 0.000", ""])
def test_unreadable_voltages_stop(plan, reply):
    transport, dev, clock = rig()
    dev.measure_all = reply
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert dev.sent() == ["*IDN?", "OUTPUT?", "MEASURE:VOLTAGE? ALL"]


# Review round 1: the command line writes the report to a file and survives a
# broken pipe


NODE = DeviceNode(Path("/dev/usbtmc1"), "1-8.4", "05e6", "2230", USB_SERIAL)


def simulated_bench(monkeypatch, dev=None, *, node=NODE, clock=None):
    clock = clock or FakeClock()
    if dev is None:
        dev = Fake2230(clock.monotonic, measure_delay=0.0)
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: node)
    monkeypatch.setattr(probe, "interface_caps", lambda n: dict(CAPS))
    monkeypatch.setattr(
        probe,
        "open_usbtmc",
        lambda vid, pids, serial, mode: UsbtmcTransport(
            lambda: SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep),
            mode,
            clock=clock.monotonic,
            sleep=clock.sleep,
            usb_path=node.usb_path,
        ),
    )
    monkeypatch.setattr(
        probe,
        "run_probe",
        functools.partial(probe.run_probe, clock=clock.monotonic, sleep=clock.sleep),
    )
    return dev


def test_the_probe_runs_on_a_2220(monkeypatch, capsys, tmp_path):
    clock = FakeClock()
    sim = Sim2230(model="2220-30-1", firmware="1.01-1.20", clock=clock.monotonic)
    node = DeviceNode(NODE.path, NODE.usb_path, "05e6", "2220", USB_SERIAL)
    simulated_bench(monkeypatch, sim, node=node, clock=clock)
    config = bench_file(tmp_path, two_channels=True)
    path = tmp_path / "probe.json"
    code = probe.main(["--config", str(config), "--report", str(path)])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report["stopped"]
    assert report["complete"]
    assert report["identity"]["model"] == "2220-30-1"
    assert report["identity"]["firmware"] == "1.01-1.20"
    assert report["channels"] == ["CH1", "CH2"]
    assert report["volts_at_start"] == [0.0, 0.0]
    assert "MEASURE:VOLTAGE? CH2" in sim.received
    assert all("CH3" not in wire and "ISUMMARY3" not in wire for wire in sim.received)
    assert all(
        "CH3" not in str(item) and "ISUMMARY3" not in item["wire"]
        for item in report["items"]
    )
    [measure] = [i for i in report["items"] if i["wire"] == "MEASURE:VOLTAGE? ALL"]
    assert measure["expect"] == "NR2,NR2"
    assert measure["outcome"] == "answered"
    [selection] = [i for i in report["items"] if i["wire"] == "INSTRUMENT:SELECT?"]
    assert selection["expect"] == "CH1|CH2"


def test_the_probe_refuses_a_2230_on_a_two_channel_bench(monkeypatch, capsys, tmp_path):
    dev = simulated_bench(monkeypatch)
    config = bench_file(tmp_path, two_channels=True)
    path = tmp_path / "probe.json"
    assert probe.main(["--config", str(config), "--report", str(path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert dev.sent() == ["*IDN?"]
    assert report["identity"]["matches"] is False
    assert (
        "2230-30-1's layout has CH1, CH2, CH3; the bench file names CH1, CH2"
        in (report["stopped"])
    )


@pytest.mark.parametrize(
    "scenario", ["success", "identity-refused", "near-miss", "cleared"]
)
@pytest.mark.parametrize("keep_serials", [False, True], ids=["default", "keep"])
def test_the_probe_blanks_serials_by_default(
    monkeypatch, capsys, tmp_path, scenario, keep_serials
):
    usb_serial = "7654321"
    dev = simulated_bench(monkeypatch)
    detail = f'-113,"test detail for {SERIAL} on USB {usb_serial}"'
    dev.errors.append(detail)
    refused_serial = {
        "identity-refused": OTHER_SERIAL,
        "near-miss": NEAR_MISS_SERIAL,
    }.get(scenario)
    if refused_serial is not None:
        dev.idn = IDN.replace(SERIAL, refused_serial)
    if scenario == "cleared":
        dev.unanswered.add("SYSTEM:VERSION?")
        dev.on_clear = lambda d: d.errors.append(detail)
    config = bench_file(tmp_path, usb_serial=usb_serial)
    path = tmp_path / "probe.json"
    args = ["--config", str(config), "--report", str(path)]
    if keep_serials:
        args.append("--keep-serials")
    assert probe.main(args) == (1 if refused_serial is not None else 0)
    out, err = capsys.readouterr()
    saved = path.read_text()
    report = json.loads(out)
    events = [json.loads(line) for line in err.splitlines()]
    assert json.loads(saved) == report
    if refused_serial is not None:
        assert "wrong identity" in report["stopped"]
        serials = (SERIAL, usb_serial, refused_serial)
    else:
        assert report["complete"]
        serials = (SERIAL, usb_serial)
    if scenario == "cleared":
        assert report["recoveries"][0]["cleared"]
        assert any(e["event"] == "recovery" for e in events)
    for sink, record in (("file", saved), ("stdout", out), ("stderr", err)):
        for serial in serials:
            assert (serial in record) is keep_serials, f"{sink}: {serial}"
        if not keep_serials:
            assert "<serial>" in record


def test_the_probe_refuses_injected_ch3_items_on_a_2220(
    monkeypatch, capsys, tmp_path, plan
):
    wires = ("MEASURE:VOLTAGE? CH3", "STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?")
    items = pick(plan, *wires) + pick(plan, "VOLTAGE?", channel="CH3")
    monkeypatch.setattr(probe, "plan_probe", lambda *args, **kwargs: items)
    clock = FakeClock()
    sim = Sim2230(model="2220-30-1", clock=clock.monotonic)
    node = DeviceNode(NODE.path, NODE.usb_path, "05e6", "2220", USB_SERIAL)
    simulated_bench(monkeypatch, sim, node=node, clock=clock)
    config = bench_file(tmp_path, two_channels=True)
    path = tmp_path / "probe.json"
    code = probe.main(["--config", str(config), "--report", str(path)])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report["stopped"]
    assert report["complete"]
    for item in items:
        assert outcome(report, item.wire, item.channel).startswith(
            "skipped: not allowed"
        )
    assert all("CH3" not in wire and "ISUMMARY3" not in wire for wire in sim.received)
    assert "VOLTAGE?" not in sim.received


def test_main_writes_the_report_to_a_file(monkeypatch, capsys, tmp_path):
    simulated_bench(monkeypatch)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")  # not the report's
    path = tmp_path / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 0
    )
    out, err = capsys.readouterr()
    assert json.loads(path.read_text()) == json.loads(out)
    assert json.loads(out)["report_file"] == str(path)
    assert str(path) in err


def test_main_shows_the_home_directory_as_a_tilde(monkeypatch, capsys, tmp_path):
    """The report is for sharing on a public issue, so the home directory, which
    names the user, is ``~`` in the report file, on stdout and in the progress."""
    simulated_bench(monkeypatch)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 0
    )
    out, err = capsys.readouterr()
    written = path.read_text()
    assert json.loads(written)["report_file"] == "~/probe.json"
    assert json.loads(out)["report_file"] == "~/probe.json"
    assert "~/probe.json" in err
    for text in (written, out, err):
        assert str(tmp_path) not in text


def test_main_shows_the_home_directory_as_a_tilde_in_a_traceback(
    monkeypatch, capsys, tmp_path
):
    """A fault in the probe puts its traceback in the report, and the traceback's
    file paths lie under the home directory."""
    simulated_bench(monkeypatch)

    def broken(argument, reply):
        raise RuntimeError("a fault in the probe")

    monkeypatch.setattr(probe, "_value_read", broken)
    monkeypatch.setattr(Path, "home", lambda: REPO)
    path = tmp_path / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 1
    )
    out, err = capsys.readouterr()
    written = path.read_text()
    assert "~/tools/probe_2230.py" in json.loads(written)["traceback"]
    for text in (written, out, err):
        assert str(REPO) not in text


def test_main_shows_the_home_directory_as_a_tilde_before_punctuation(
    monkeypatch, capsys, tmp_path
):
    """The home directory is ``~`` wherever it appears in a shareable string,
    whatever follows it: here a fault's message ends a sentence with it (Sol's
    re-review of the fix wave)."""
    simulated_bench(monkeypatch)
    home = tmp_path / "bench-user"
    monkeypatch.setattr(Path, "home", lambda: home)
    path = tmp_path / "probe.json"

    def broken(argument, reply):
        raise RuntimeError(f"Cannot read the home directory {home}.")

    monkeypatch.setattr(probe, "_value_read", broken)
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 1
    )
    out, err = capsys.readouterr()
    shared = {"file": path.read_text(), "stdout": out, "progress": err}
    leaked = [sink for sink, content in shared.items() if str(home) in content]
    assert leaked == [], f"home path exposed in {leaked}"
    assert "Cannot read the home directory ~." in json.loads(out)["traceback"]


def test_main_shows_a_report_path_reaching_the_home_directory_as_a_tilde(
    monkeypatch, capsys, tmp_path
):
    """A report path given in a form that isn't normalised, here through ``..``,
    still reaches the home directory: it is shown as ``~`` too (Sol's re-review
    of the fix wave)."""
    simulated_bench(monkeypatch)
    home = tmp_path / "bench-user"
    home.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    path = other / ".." / home.name / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 0
    )
    out, err = capsys.readouterr()
    written = next(
        item["path"]
        for line in err.splitlines()
        if (item := json.loads(line))["event"] == "report_written"
    )
    shown = [
        json.loads(path.read_text())["report_file"],
        json.loads(out)["report_file"],
        written,
    ]
    assert shown == ["~/probe.json"] * 3


def test_main_shows_a_linked_report_path_without_the_serial_it_links_to(
    monkeypatch, capsys, tmp_path
):
    """A report path given through a link is shown as typed: the file it links
    to, in the home directory and named for the serial, never brings the serial
    back into the shareable outputs (Sol's check of the follow-up round)."""
    simulated_bench(monkeypatch)
    home = tmp_path / "synthetic-home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    destination = home / f"{SERIAL}.json"
    alias = tmp_path / "report.json"
    alias.symlink_to(destination)
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(alias)]) == 0
    )
    out, err = capsys.readouterr()
    shown = {
        "file": json.loads(destination.read_text())["report_file"],
        "stdout": json.loads(out)["report_file"],
        "progress": next(
            item["path"]
            for line in err.splitlines()
            if (item := json.loads(line))["event"] == "report_written"
        ),
    }
    leaked = [sink for sink, path in shown.items() if SERIAL in path]
    assert leaked == [], f"serial reintroduced in {leaked}"


def test_main_redacts_a_report_write_failure(monkeypatch, capsys, tmp_path):
    simulated_bench(monkeypatch)
    usb_serial = "7654321"
    config = bench_file(tmp_path, usb_serial=usb_serial)
    path = tmp_path / f"{SERIAL}.json"

    def fail_write(self, text):
        assert self == path
        raise OSError(5, f"test detail for USB {usb_serial}")

    monkeypatch.setattr(Path, "write_text", fail_write)
    assert probe.main(["--config", str(config), "--report", str(path)]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["complete"]
    assert "couldn't write the report to" in err
    assert "test detail for USB <serial>" in err
    assert SERIAL not in err and usb_serial not in err


def test_main_default_report_file_is_in_the_working_directory(
    monkeypatch, capsys, tmp_path
):
    simulated_bench(monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert probe.main(["--config", str(bench_file(tmp_path))]) == 0
    [path] = tmp_path.glob("probe-2230-*.json")
    assert re.fullmatch(r"probe-2230-\d{8}T\d{6}Z\.json", path.name)
    assert json.loads(path.read_text())["complete"]


class BrokenStream:
    """A stream that fails once ``after`` writes have gone through: on every write
    from then on, or with ``once`` on that write only (one Ctrl-C)."""

    def __init__(self, error, after=0, once=False):
        self.error = error
        self.after = after
        self.once = once
        self.written = []
        self.raised = 0

    def write(self, text):
        if len(self.written) >= self.after and not (self.once and self.raised):
            self.raised += 1
            raise self.error
        self.written.append(text)
        return len(text)

    def flush(self):
        pass


def test_main_survives_a_broken_stderr(monkeypatch, tmp_path):
    dev = simulated_bench(monkeypatch)
    monkeypatch.setattr(sys, "stderr", BrokenStream(BrokenPipeError(32, "Broken pipe")))
    monkeypatch.setattr(sys, "stdout", BrokenStream(BrokenPipeError(32, "Broken pipe")))
    path = tmp_path / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)]) == 0
    )
    report = json.loads(path.read_text())
    assert report["complete"]
    assert report["report_failures"]
    assert dev.sent()[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]


def test_main_interrupted_writes_the_report(monkeypatch, tmp_path):
    dev = simulated_bench(monkeypatch)
    stderr = BrokenStream(KeyboardInterrupt(), after=10, once=True)
    monkeypatch.setattr(sys, "stderr", stderr)
    path = tmp_path / "probe.json"
    assert (
        probe.main(["--config", str(bench_file(tmp_path)), "--report", str(path)])
        == 130
    )
    report = json.loads(path.read_text())
    assert "interrupted" in report["stopped"]
    assert dev.sent()[-1] == "SYSTEM:LOCAL"
    assert not dev.remote


@pytest.mark.parametrize("keep_serials", [False, True], ids=["default", "keep"])
def test_main_redacts_the_report_after_a_second_interrupt(
    monkeypatch, capsys, tmp_path, keep_serials
):
    dev = simulated_bench(monkeypatch)
    usb_serial = "7654321"
    stderr = BrokenStream(KeyboardInterrupt("first interrupt"), after=10, once=True)
    monkeypatch.setattr(sys, "stderr", stderr)

    def interrupt_hand_back(d, wire):
        if wire == "SYSTEM:LOCAL":
            raise KeyboardInterrupt("second interrupt")

    dev.on_message = interrupt_hand_back
    path = tmp_path / f"{SERIAL}-{usb_serial}.json"
    config = bench_file(tmp_path, usb_serial=usb_serial)
    args = ["--config", str(config), "--report", str(path)]
    if keep_serials:
        args.append("--keep-serials")
    assert probe.main(args) == 130
    assert stderr.raised == 1
    assert dev.sent()[-1] == "SYSTEM:LOCAL"
    out = capsys.readouterr().out
    saved = path.read_text()
    report = json.loads(out)
    assert "first interrupt" in report["stopped"]
    assert json.loads(saved) == report
    for sink, record in (
        ("file", saved),
        ("stdout", out),
        ("stderr", "".join(stderr.written)),
    ):
        for serial in (SERIAL, usb_serial):
            assert (serial in record) is keep_serials, f"{sink}: {serial}"


def test_the_status_byte_checks_voltage_reading_is_checked_too(plan):
    transport, dev, clock = rig()
    count = {"n": 0}

    def light(d, text):
        if text == "MEASURE:VOLTAGE? ALL":
            count["n"] += 1
            if count["n"] == 2:  # the status-byte check's reading
                d.volts["CH1"] = 1.0

    dev.on_message = light
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"] and "CH1" in report["stopped"]
    assert dev.sent()[-4:] == ["SYSTEM:REMOTE", "OUTPUT OFF", "OUTPUT?", "SYSTEM:LOCAL"]
    assert "<clear>" not in dev.sent()
    # Stopped by the status-byte check itself, before any item ran.
    assert [r["outcome"] for r in report["items"]] == ["not run"] * len(plan)


def test_run_refuses_a_set_whose_form_isnt_its_entrys(cat, plan):
    """A forged source.voltage item carrying VOLTAGE:LIMIT's form (same argument
    name) would otherwise write the voltage read back as a limit."""
    [query] = pick(plan, "VOLTAGE?", channel="CH1")
    forged = probe.ProbeItem(
        "source.voltage", "set", "VOLTAGE <as VOLTAGE? reads>", "", "VOLTAGE?",
        "CH1", cat.entry("voltage.limit").set, "volts",
    )  # fmt: skip
    transport, dev, clock = rig()
    report, _ = run(transport, clock, [query, forged])
    assert outcome(report, "VOLTAGE?", "CH1") == "answered"
    assert outcome(report, forged.wire, "CH1").startswith("skipped: not allowed")
    assert not any(t.startswith(("VOLTAGE:LIMIT ", "VOLTAGE ")) for t in dev.sent())


def test_an_interrupt_while_reporting_a_failed_recovery_keeps_its_reason(plan):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")
    dev.on_clear = lambda d: d.unanswered.add("OUTPUT?")

    def callback(record):
        if record["event"] == "recovery":
            raise KeyboardInterrupt

    result = {}
    with pytest.raises(KeyboardInterrupt):
        run(transport, clock, items, callback, result=result)
    assert probe.UNCERTAIN in result["recoveries"][0]["stopped"]
    assert "interrupted" in result["stopped"]
    assert dev.sent()[-1] == "OUTPUT?"  # poisoned: nothing more, not even LOCAL
