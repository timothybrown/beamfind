"""The Keithley 2220/2230 probe against simulated supplies.

``Fake2230`` behaves as the bench notes say the 2230 does: settings are refused with
-200 until ``SYSTEM:REMOTE``, an unanswered query wedges it until a USBTMC clear, and
per-channel queries read the selected channel. It answers every query it doesn't know
with ``0``. Its default identity is the tests' bench file's 2230 on the bench-checked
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
from beamfind.catalog.scpi import render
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


def test_the_plan_sets_only_what_can_be_written_back(cat, plan):
    """The set forms the driver uses, each written back from its own query's reply.
    The channel enables are only read, and the master is only ever written OFF."""
    sets = [i for i in plan if i.kind == "set"]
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
    for item in sets:
        entry = cat.entry(item.entry_id)
        assert item.form is entry.set
        assert item.read_first == render(entry.query, {})
        if item.entry_id not in ("output.state", "instrument.select"):
            assert item.value is None  # whatever that query has just read
    [master] = [i for i in sets if i.entry_id == "output.state"]
    assert (master.wire, master.value) == ("OUTPUT OFF", False)


def test_the_plan_covers_every_query(cat, plan):
    """Each query the catalog lets it send, on every channel. The spellings that may
    wedge the supply run last."""
    queries = [i for i in plan if i.kind == "query"]
    assert {i.entry_id for i in queries} == {
        e.id
        for e in cat.entries
        if e.query is not None and e.refused is None and e.query.refused is None
    }
    wires = {i.wire for i in queries}
    assert "*TST?" not in wires
    for x in (1, 2, 3):
        assert f"MEASURE:VOLTAGE? CH{x}" in wires
        assert f"STATUS:QUESTIONABLE:INSTRUMENT:ISUMMARY{x}:ENABLE?" in wires
    for wire in ("VOLTAGE?", "OUTPUT:ENABLE?"):  # read on the selected channel
        assert {i.channel for i in queries if i.wire == wire} == set(CHANNELS)
    doubtful = {
        "STATUS:OPERATION:INSTRUMENT:ENABLE?",
        "VOLTAGE:LEVEL:TRIGGERED?",
        "SYSTEM:MODULE?",
        "DISPLAY?",
    }
    first = next(n for n, i in enumerate(plan) if i.wire in doubtful)
    assert {i.wire for i in plan[first:]} == doubtful


def test_the_plan_rejects_a_non_channel_infix(cat):
    data = cat.model_dump()
    slot = {
        "id": "example.slot",
        "header": "SLOT<x>?",
        "page": "example",
        "group": "Example",
        "description": "Read a slot by index.",
        "pattern": "SLOT<x>",
        "infixes": {"x": [1, 3]},
        "query": {"wire": "SLOT{x}?", "effect": "PASSIVE", "reply": "line"},
    }
    data["entries"].append(slot)
    with pytest.raises(ValueError, match="example.slot.*channel infix"):
        probe.plan_probe(type(cat).model_validate(data), LAYOUT_2220)


def same_value(read: str, written: str) -> bool:
    """Whether a written argument is the value a query read."""
    names = {"ON": "1", "OFF": "0", "ENABLED": "1", "DISABLED": "0"}
    a, b = names.get(read.upper(), read), names.get(written.upper(), written)
    try:
        return float(a) == float(b)
    except ValueError:
        return a == b


# A whole run


@pytest.fixture(scope="module")
def whole(plan):
    """One run of the whole plan, on a supply with CH2 selected and CH1's timer on:
    the supply, what it held before, and the report."""
    transport, dev, clock = rig(selected="CH2")
    dev.channels["CH1"]["OUTPUT:TIMER?"] = "1"
    before = json.dumps((dev.channels, dev.output, dev.unit), sort_keys=True)
    report, _ = run(transport, clock, plan)
    assert report["complete"], report["stopped"]
    return dev, before, report


def test_a_whole_run_leaves_the_supply_as_it_was(cat, whole):
    """Every setting is written back at the value just read. The only output command
    is the master's OFF, and after each write that could energize an output, both
    readings of the outputs come next."""
    dev, before, report = whole
    assert {r["outcome"] for r in report["items"]} == {"answered"}
    sent = dev.sent()
    enabling = {
        e.set.wire for e in cat.entries if e.set and e.set.effect >= Effect.ENERGIZE
    }
    for n, (channel, text) in enumerate(dev.log):
        header, _, value = text.partition(" ")
        if header in SET_OF:
            read = dev.channels[channel][SET_OF[header]]
            assert header not in ("CHANNEL:OUTPUT", "OUTPUT:ENABLE"), text
            assert same_value(read, value), (channel, text, read)
        elif header == "OUTPUT":
            assert value == "OFF"
        elif "?" not in header:
            assert header in ("SYSTEM:REMOTE", "SYSTEM:LOCAL", "INSTRUMENT:SELECT")
        if header in enabling:
            assert sent[n + 1 : n + 3] == ["OUTPUT?", "MEASURE:VOLTAGE? ALL"], text
    assert "OUTPUT:TIMER ON" in sent and "VOLTAGE 10" in sent
    for record in report["items"]:  # the report has the text that was verified
        assert record["wire"] in sent
    after = json.dumps((dev.channels, dev.output, dev.unit), sort_keys=True)
    assert after == before and dev.errors == []


def test_a_whole_run_reads_each_channel_selected_and_restores_the_selection(
    plan, whole
):
    dev, _, report = whole
    assert {(i.channel, i.wire) for i in plan if i.channel and i.kind == "query"} <= (
        set(dev.log)
    )
    asked = confirmed = None
    for actual, text in dev.log:
        if text.startswith("INSTRUMENT:SELECT "):
            asked, confirmed = text.partition(" ")[2], None
        elif text == "INSTRUMENT:SELECT?":
            confirmed = asked  # by its own reading, never by the one at the start
        elif text.partition(" ")[0] in (*SET_OF, *SET_OF.values()):
            assert confirmed == actual, text
    assert report["original_selection"] == dev.selected == "CH2"
    assert dev.sent()[-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"] and not dev.remote


# What it refuses to send


@pytest.mark.parametrize(
    ("wire", "says"),
    [
        ("OUTPUT ON", "only ever written OFF"),
        (":SOUR:OUTP:STAT:ALL 1", "only ever written OFF"),
        ("CHANNEL:OUTPUT OFF", "never written"),
        ("OUTPUT:ENABLE 1", "never written"),
        ("*IDN?;:OUTP ON", "one message unit only"),
        ("OUTPUT\tOFF", "printable ASCII"),
        ("INSTRUMENT:COMBINE:SERIES", "never combines"),
        ("VOLTAGE 31", "voltage range"),
        ("*RST", "catalog allows"),
    ],
)
def test_send_refuses(wire, says):
    """The last line of defence, whatever asked for it: nothing is sent."""
    transport, dev, clock = rig()
    with pytest.raises(probe._Stop, match=f"refused to send.*{says}"):
        make_run(transport, clock)._send(wire)
    assert dev.sent() == []


def test_send_refuses_another_supplys_commands():
    """CH3 on a 2220, and anything but *IDN? before the identity is accepted."""
    transport, dev, clock = rig()
    two = make_run(
        transport, clock, identity=probe.Identity(USB_SERIAL, SERIAL, LAYOUT_2220)
    )
    with pytest.raises(probe._Stop, match="CH3 is outside the two-channel layout"):
        two._send("MEASURE:VOLTAGE? CH3")
    two.identity_accepted = False
    with pytest.raises(probe._Stop, match="identity hasn't been accepted"):
        two._send("SYSTEM:REMOTE")
    two.in_remote = True
    two._hand_back()  # doesn't even try
    assert "local_failed" not in two.result
    assert dev.sent() == []


def test_a_run_skips_items_that_arent_their_entrys(cat, plan):
    """A query filed under another entry, a voltage written back as a limit and, on a
    2220, a third channel's register."""
    [query] = pick(plan, "VOLTAGE?", channel="CH1")
    misfiled = probe.ProbeItem("common.idn", "query", "OUTPUT?", "TEXT")
    as_limit = probe.ProbeItem(
        "source.voltage", "set", "VOLTAGE <as VOLTAGE? reads>", "", "VOLTAGE?",
        "CH1", cat.entry("voltage.limit").set, "volts",
    )  # fmt: skip
    third = pick(plan, "STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?")
    transport, dev, clock = rig(idn=IDN.replace("2230-30-1", "2220-30-1"))
    dev.measure_all = "0.000, 0.000"
    report, _ = run(
        transport,
        clock,
        [query, misfiled, as_limit, *third],
        identity=probe.Identity(USB_SERIAL, SERIAL, LAYOUT_2220),
    )
    assert report["complete"], report["stopped"]
    first, *forged = [r["outcome"] for r in report["items"]]
    assert first == "answered"
    assert all(o.startswith("skipped: not allowed") for o in forged), forged
    assert third[0].wire not in dev.sent()
    assert not any(t.startswith("VOLTAGE") for _, t in dev.writes())


@pytest.mark.parametrize(
    ("query", "reply", "unwritten"),
    [
        ("VOLTAGE:LIMIT?", "30.100", ["VOLTAGE:LIMIT"]),  # MAX, p. 2-35
        ("OUTPUT:TIMER?", "Maybe", ["OUTPUT:TIMER"]),
        ("VOLTAGE?", "an error", ["VOLTAGE"]),
        ("INSTRUMENT:COMBINE?", "Series", [*SET_OF, "OUTPUT"]),
    ],
)
def test_a_reading_it_cant_trust_is_never_written_back(plan, query, reply, unwritten):
    items = [i for i in plan if i.channel == "CH1" or i.entry_id == "output.state"]
    transport, dev, clock = rig()
    if reply == "an error":
        dev.errors_on[query] = '-113,"Undefined header"'
    else:
        (dev.unit if query in dev.unit else dev.channels["CH1"])[query] = reply
    report, _ = run(transport, clock, items)
    assert report["complete"], report["stopped"]
    written = {text.split(" ")[0] for _, text in dev.writes()}
    assert not written & set(unwritten)
    assert ("CURRENT" in written) == (len(unwritten) == 1)  # the others go on


# A run: preconditions


@pytest.mark.parametrize(
    ("change", "says", "sent"),
    [
        ({"idn": IDN.replace(SERIAL, OTHER_SERIAL)}, "identity", 1),
        ({"idn": IDN.replace(FIRMWARE, "")}, "identity", 1),
        ({"idn": IDN.replace("2230-30-1", "2230G-30-6")}, "not listed", 1),
        ({"idn": IDN.replace("Keithley instruments", "TEKTRONIX")}, "not listed", 1),
        ({"idn": IDN.replace("2230-30-1", "2220-30-1")}, "layout", 1),
        ({"layout": LAYOUT_2220}, "layout", 1),  # a 2230 where a 2220 should be
        ({"output": "1"}, probe.OUTPUTS_ON, 2),
        ({"unanswered": {"OUTPUT?"}}, probe.UNCERTAIN, 2),
        ({"volts": {"CH1": 0.0, "CH2": 5.0, "CH3": 0.0}}, "CH2", 3),
        ({"volts": {"CH1": 0.0, "CH2": 0.0, "CH3": -0.051}}, "CH3", 3),
        ({"measure_all": "0.000, 0.000"}, probe.UNCERTAIN, 3),
    ],
)
def test_it_never_starts_on_the_wrong_supply_or_with_an_output_on(
    plan, change, says, sent
):
    """It stops before it takes the supply's panel, and says no item ran."""
    change = dict(change)
    layout = change.pop("layout", IDENTITY.layout)
    transport, dev, clock = rig()
    for name, value in change.items():
        setattr(dev, name, value)
    identity = probe.Identity(USB_SERIAL, SERIAL, layout)
    report, _ = run(transport, clock, plan, identity=identity)
    assert says in report["stopped"]
    assert dev.sent() == ["*IDN?", "OUTPUT?", "MEASURE:VOLTAGE? ALL"][:sent]
    assert [r["outcome"] for r in report["items"]] == ["not run"] * len(plan)


def test_it_starts_on_any_firmware_after_old_errors(plan):
    """The maker's name may be in capitals. Errors from before the run are recorded
    as such."""
    idn = f"KEITHLEY INSTRUMENTS, 2230-30-1, {SERIAL}, 2.0-2.0"
    transport, dev, clock = rig(idn=idn)
    dev.errors = ['-200,"Execution error"'] * 3
    dev.volts["CH3"] = 0.05  # the most that counts as off
    report, _ = run(transport, clock, plan[:1])
    assert report["complete"], report["stopped"]
    assert report["identity"]["firmware"] == "2.0-2.0"
    assert report["errors_before"] == ['-200,"Execution error"'] * 3


def test_a_misframed_identity_does_not_supply_a_serial(plan):
    """Its fields aren't an identity's, so none is blanked as a serial number."""
    reply = "A, B, stale, C, D"
    transport, dev, clock = rig(idn=reply)
    report, _ = run(transport, clock, plan)
    assert dev.sent() == ["*IDN?"]
    assert report["identity"]["reply"] == reply


@pytest.mark.parametrize(
    ("measure_delay", "never_set", "mode"),
    [(0.6, False, "POLL"), (0.6, True, "NONE"), (0.0, False, "NONE")],
    ids=["set later", "never set", "set at once"],
)
def test_the_status_byte_is_trusted_only_once_seen_to_change(
    plan, measure_delay, never_set, mode
):
    transport, dev, clock = rig(measure_delay=measure_delay)
    if never_set:
        dev.stb = lambda: 0
    report, _ = run(transport, clock, plan[:1])
    assert report["status_byte"]["mode"] == mode


# A run: what may go wrong


def test_after_a_clear_it_checks_the_outputs_and_takes_remote_again(plan):
    """A query with no reply wedges the supply. It isn't tried again on the other
    channels."""
    wire = "VOLTAGE:LEVEL:TRIGGERED?"
    items = [i for i in plan if i.wire == wire] + pick(plan, "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add(wire)
    report, _ = run(transport, clock, items)
    assert report["complete"]
    assert [r["outcome"].split(":")[0] for r in report["items"]] == [
        *("inconclusive", "skipped", "skipped"),
        "answered",
    ]
    sent = dev.sent()
    assert sent.count(wire) == sent.count("<clear>") == 1
    after = sent[sent.index(wire) + 1 :]
    assert after[:6] == [
        "<clear>",
        "*IDN?",
        "OUTPUT?",
        "MEASURE:VOLTAGE? ALL",
        "SYSTEM:REMOTE",
        "SYSTEM:ERROR?",
    ]


SAFE = ["SYSTEM:REMOTE", "OUTPUT OFF", "OUTPUT?", "SYSTEM:LOCAL"]


@pytest.mark.parametrize(
    ("change", "then"),
    [
        (lambda d: d.unanswered.add("*IDN?"), ["*IDN?"]),
        (lambda d: setattr(d, "idn", IDN.replace(SERIAL, OTHER_SERIAL)), ["*IDN?"]),
        (lambda d: d.unanswered.add("OUTPUT?"), ["*IDN?", "OUTPUT?"]),
        (lambda d: setattr(d, "output", "1"), ["*IDN?", "OUTPUT?", *SAFE]),
        ("the clear fails", []),
    ],
    ids=["no identity", "another supply", "no OUTPUT?", "output on", "clear fails"],
)
def test_it_stops_when_a_clear_leaves_the_outputs_uncertain(plan, change, then):
    items = pick(plan, "SYSTEM:VERSION?", "*OPC?")
    transport, dev, clock = rig()
    dev.unanswered.add("SYSTEM:VERSION?")
    if change == "the clear fails":
        dev.clear_fails = True
    else:
        dev.on_clear = change
    report, _ = run(transport, clock, items)
    assert probe.UNCERTAIN in report["stopped"]
    sent = dev.sent()
    assert sent[sent.index("SYSTEM:VERSION?") + 1 :] == ["<clear>", *then]


@pytest.mark.parametrize(
    ("at", "change", "last"),
    [
        (
            "VOLTAGE:LIMIT:STATE OFF",
            lambda d: d.unanswered.add("OUTPUT?"),
            "OUTPUT?",
        ),
        (
            "VOLTAGE:LIMIT 30",
            lambda d: d.unanswered.add("MEASURE:VOLTAGE? ALL"),
            "MEASURE:VOLTAGE? ALL",
        ),
        ("*OPC?", lambda d: setattr(d, "gone", True), "*OPC?"),
    ],
    ids=["no OUTPUT?", "no voltages", "unplugged"],
)
def test_it_never_clears_with_the_outputs_unknown(plan, at, change, last):
    """After a write that could energize an output, or once unplugged, no reply means
    stop: nothing more is sent."""
    transport, dev, clock = rig()
    dev.on_message = lambda d, text: change(d) if text == at else None
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert "<clear>" not in dev.sent()
    assert dev.sent()[-1] == last


@pytest.mark.parametrize(
    ("at", "time", "change", "read"),
    [
        ("VOLTAGE:LIMIT 30", 1, {"output": "1"}, ["OUTPUT?"]),
        (
            *("VOLTAGE:LIMIT 30", 1, {"volts": 9.999}),
            ["OUTPUT?", "MEASURE:VOLTAGE? ALL"],
        ),
        ("MEASURE:VOLTAGE? CH1", 1, {"volts": 0.2}, []),
        # The second reading of all three is the status byte's check.
        ("MEASURE:VOLTAGE? ALL", 2, {"volts": 1.0}, []),
    ],
    ids=["master on", "channel lit", "measured", "at the status byte"],
)
def test_an_output_that_comes_on_is_turned_off(plan, at, time, change, read):
    """It turns the master off, reads it back and returns the panel before it reports
    the stop."""
    transport, dev, clock = rig()
    told = []

    def light(d, text):
        if text == at and d.sent().count(at) == time:
            d.output = change.get("output", "0")
            d.volts["CH1"] = change.get("volts", 0.0)

    def callback(record):
        if record["event"] == "stopped":
            told.append(dev.sent()[-1])

    dev.on_message = light
    report, _ = run(transport, clock, plan, callback)
    assert probe.UNCERTAIN in report["stopped"]
    assert dev.sent()[-len(read) - 5 :] == [at, *read, *SAFE]
    assert dev.output == "0"
    assert told == ["SYSTEM:LOCAL"]
    unreached = [r for r in report["items"] if r["outcome"] == "not run"]
    assert unreached and len(report["summary"]["not run"]) == len(unreached)


def test_only_a_clean_expected_reply_counts_as_answered(plan):
    transport, dev, clock = rig()
    dev.errors_on["SYSTEM:VERSION?"] = '-113,"Undefined header"'
    dev.unit["SYSTEM:POSETUP?"] = "MAYBE"
    dev.channels["CH1"]["VOLTAGE?"] = "1.0E+01"
    items = pick(plan, "SYSTEM:VERSION?", "SYSTEM:POSETUP?", "*OPC?")
    items += pick(plan, "VOLTAGE?", channel="CH1")
    report, _ = run(transport, clock, items)
    assert [r["outcome"] for r in report["items"]] == [
        "firmware error -113",
        "unexpected reply",
        "answered",
        "unexpected reply",
    ]


def test_a_channel_that_cant_be_selected_is_skipped(plan):
    transport, dev, clock = rig()
    dev.ignore_select.add("CH2")
    report, _ = run(transport, clock, plan)
    assert report["complete"]
    for record in report["items"]:
        skipped = record["outcome"].startswith("skipped")
        assert skipped == (record["channel"] == "CH2"), record
    assert dev.sent().count("INSTRUMENT:SELECT CH2") == 1  # tried once


def test_a_selection_that_moves_on_its_write_back_is_made_again(plan):
    """The write-back of CH1's selection lands on CH2: nothing is then read or
    written there. Nor is CH1 read before the probe has selected it itself, though it
    was selected already."""
    transport, dev, clock = rig()

    def misbehave(d, text):
        if text == "INSTRUMENT:SELECT CH1":
            astray = d.sent().count(text) == 2
            d.ignore_select = {"CH1"} if astray else set()
            d.selected = "CH2" if astray else d.selected

    dev.on_message = misbehave
    report, _ = run(transport, clock, [i for i in plan if i.channel == "CH1"])
    sent = dev.sent()
    assert sent.index("INSTRUMENT:SELECT CH1") < sent.index("VOLTAGE?")
    assert outcome(report, "INSTRUMENT:SELECT CH1", "CH1") == "changed"
    for actual, text in dev.log:
        if text.split(" ")[0] in (*SET_OF, *SET_OF.values()):
            assert actual == "CH1", text


# The command line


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


def bench_file(
    tmp_path, *others: str, usb_serial=USB_SERIAL, two_channels=False
) -> Path:
    """The tests' bench file, plus each of ``others``: a copy of its unit named
    ``name`` (``name:driver``, else keithley2230) with the serials OTHER_SERIAL."""
    bench = FIXTURE.read_text(encoding="utf-8")
    supply = bench.replace(
        f'usb_serial = "{USB_SERIAL}"', f'usb_serial = "{usb_serial}"'
    )
    if two_channels:
        supply = re.sub(r"^CH3 = .*\n", "", supply, flags=re.MULTILINE)
    parts = [f'state_dir = "{tmp_path / "state"}"\n', supply]
    for other in others:
        name, _, driver = other.partition(":")
        part = bench.replace("[units.supply", f"[units.{name}")
        part = part.replace(f'"{USB_SERIAL}"', f'"{OTHER_SERIAL}"')
        part = part.replace(f'"{SERIAL}"', f'"{OTHER_SERIAL}"')
        if driver:
            part = part.replace('driver = "keithley2230"', f'driver = "{driver}"')
        parts.append(part)
    path = tmp_path / "bench.toml"
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


NODE = DeviceNode(Path("/dev/usbtmc1"), "1-8.4", "05e6", "2230", USB_SERIAL)


@pytest.mark.parametrize("reply", ["0.000, 0.000", "0.000, OFF, 0.000", ""])
def test_unreadable_voltages_stop(plan, reply):
    transport, dev, clock = rig()
    dev.measure_all = reply
    report, _ = run(transport, clock, plan)
    assert probe.UNCERTAIN in report["stopped"]
    assert dev.sent() == ["*IDN?", "OUTPUT?", "MEASURE:VOLTAGE? ALL"]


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


def test_a_dry_run_opens_nothing(monkeypatch, capsys, tmp_path):
    """It needs a bench file only for an instrument it names, whose layout it then
    shows."""
    assert probe.DEFAULT_CONFIG == DEFAULT_CONFIG  # the service's

    def opened(*args, **kwargs):
        raise AssertionError("the dry run opened something")

    for name in ("open_usbtmc", "find_usbtmc", "interface_caps"):
        monkeypatch.setattr(probe, name, opened)
    monkeypatch.setattr(probe, "DEFAULT_CONFIG", tmp_path / "bench.toml")
    assert probe.main(["--dry-run", "--firmware", "9.99-9.99"]) == 0
    out = capsys.readouterr().out
    assert "three-channel plan" in out and "ISUMMARY3" in out
    assert "VOLTAGE <as VOLTAGE? reads>" in out and "*TST?" not in out
    assert "Report firmware annotation: 9.99-9.99" in out
    bench_file(tmp_path, two_channels=True)
    assert probe.main(["--dry-run", "--unit", "supply"]) == 0
    out = capsys.readouterr().out
    assert "two-channel plan" in out and "MEASURE:VOLTAGE? CH2" in out
    assert "CH3" not in out and "ISUMMARY3" not in out


def test_it_opens_the_supply_named(monkeypatch, capsys, tmp_path):
    """Of two, the one with that USB serial number. *IDN? must then name it."""
    dev = simulated_bench(monkeypatch)
    dev.idn = IDN.replace(SERIAL, OTHER_SERIAL)
    found = []
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: found.append(a) or NODE)
    argv = ["--config", str(bench_file(tmp_path, "spare")), "--firmware", "9.99-9.99"]
    argv += ["--report", str(tmp_path / "probe.json")]
    assert probe.main([*argv, "--unit", "spare", "--keep-serials"]) == 0
    assert found == [("05e6", ("2230", "2220"), OTHER_SERIAL)]
    report = json.loads(capsys.readouterr().out)
    assert report["identity"]["serial"] == OTHER_SERIAL
    # What the supply reported, beside what the person says it runs.
    assert report["identity"]["firmware"] == FIRMWARE
    assert report["firmware_override"] == "9.99-9.99"
    assert probe.main([*argv, "--unit", "supply"]) == 1
    assert "wrong identity" in json.loads(capsys.readouterr().out)["stopped"]
    assert dev.sent()[-1] == "*IDN?"


@pytest.mark.parametrize(
    ("others", "driver", "unit", "says"),
    [
        (["spare"], "keithley2230", None, "2 units with driver keithley2230"),
        ([], "keithley2230", "nosuch", "no unit 'nosuch'"),
        (["meter:dmm4020"], "keithley2230", "meter", "has driver 'dmm4020'"),
        ([], "dmm4020", None, "no unit with driver keithley2230"),
        (None, None, None, "bench.toml"),  # no file
    ],
)
def test_it_refuses_when_the_supply_isnt_clear(
    monkeypatch, capsys, tmp_path, others, driver, unit, says
):
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: pytest.fail("it looked"))
    path = tmp_path / "bench.toml"
    if others is not None:
        text = bench_file(tmp_path, *others).read_text()
        path.write_text(text.replace('"keithley2230"', f'"{driver}"'))
    argv = ["--config", str(path)] + (["--unit", unit] if unit else [])
    assert probe.main(argv) == 1
    err = capsys.readouterr().err
    assert says in err and str(path) in err


def test_it_says_which_supply_is_missing(monkeypatch, capsys, tmp_path):
    config = str(bench_file(tmp_path, usb_serial="7654321"))
    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: None)
    assert probe.main(["--config", config, "--keep-serials"]) == 1
    err = capsys.readouterr().err
    assert "not found" in err and "7654321" in err

    def gone(node):
        raise DeviceGone("gone")

    monkeypatch.setattr(probe, "find_usbtmc", lambda *a: NODE)
    monkeypatch.setattr(probe, "interface_caps", gone)
    assert probe.main(["--config", config]) == 1


def test_it_runs_on_a_2220(monkeypatch, capsys, tmp_path):
    """And never asks it about a third channel. Its report is a new file in the
    working directory unless it is given one."""
    clock = FakeClock()
    sim = Sim2230(model="2220-30-1", firmware="1.01-1.20", clock=clock.monotonic)
    node = DeviceNode(NODE.path, NODE.usb_path, "05e6", "2220", USB_SERIAL)
    simulated_bench(monkeypatch, sim, node=node, clock=clock)
    opened = []
    opener = probe.open_usbtmc
    monkeypatch.setattr(
        probe, "open_usbtmc", lambda *args: opened.append(args) or opener(*args)
    )
    monkeypatch.chdir(tmp_path)
    code = probe.main(["--config", str(bench_file(tmp_path, two_channels=True))])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report["stopped"]
    assert opened == [("05e6", ("2230", "2220"), USB_SERIAL, StbMode.NONE)]
    assert report["complete"]
    assert report["identity"]["model"] == "2220-30-1"
    assert report["channels"] == ["CH1", "CH2"]
    assert "MEASURE:VOLTAGE? CH2" in sim.received
    assert all("CH3" not in wire and "ISUMMARY3" not in wire for wire in sim.received)
    [path] = tmp_path.glob("probe-2230-*.json")
    assert re.fullmatch(r"probe-2230-\d{8}T\d{6}Z\.json", path.name)
    assert json.loads(path.read_text()) == report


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


def interrupt_hand_back(dev, wire):
    if wire == "SYSTEM:LOCAL":
        raise KeyboardInterrupt("the second")


@pytest.mark.parametrize(
    ("trouble", "code", "stopped"),
    [
        ("Ctrl-C", 130, "interrupted: KeyboardInterrupt('the first')"),
        ("Ctrl-C twice", 130, "interrupted: KeyboardInterrupt('the first')"),
        ("a fault", 1, "probe fault: RuntimeError"),
        ("nobody reads its progress", 0, None),
    ],
)
def test_whatever_happens_it_hands_the_panel_back_and_writes_the_report(
    monkeypatch, tmp_path, trouble, code, stopped
):
    dev = simulated_bench(monkeypatch)

    def broken(argument, reply):
        raise RuntimeError("a fault in the probe")

    if trouble == "a fault":
        monkeypatch.setattr(probe, "_value_read", broken)
    elif trouble == "nobody reads its progress":
        for name in ("stdout", "stderr"):
            stream = BrokenStream(BrokenPipeError(32, "Broken pipe"))
            monkeypatch.setattr(sys, name, stream)
    else:
        stream = BrokenStream(KeyboardInterrupt("the first"), after=10, once=True)
        monkeypatch.setattr(sys, "stderr", stream)
        if trouble == "Ctrl-C twice":
            dev.on_message = interrupt_hand_back
    path = tmp_path / "probe.json"
    argv = ["--config", str(bench_file(tmp_path)), "--report", str(path)]
    assert probe.main(argv) == code
    report = json.loads(path.read_text())
    assert report["complete"] == (stopped is None)
    assert stopped is None or stopped in report["stopped"]
    assert [t for t in dev.sent() if t != "SYSTEM:ERROR?"][-1] == "SYSTEM:LOCAL"
    assert dev.remote == (trouble == "Ctrl-C twice")  # it broke off the command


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
    assert dev.sent()[-1] == "OUTPUT?"  # nothing more, not even LOCAL


# The report, which a person may share


@pytest.mark.parametrize("keep_serials", [False, True], ids=["default", "keep"])
@pytest.mark.parametrize("found", [SERIAL, NEAR_MISS_SERIAL], ids=["ours", "another"])
def test_serial_numbers_are_blanked_unless_asked_for(
    monkeypatch, capsys, tmp_path, found, keep_serials
):
    """In the file, on stdout and in the progress: the bench file's two, the one the
    supply gives and the one in the name of the file a link leads to."""
    usb_serial = "7654321"
    dev = simulated_bench(monkeypatch)
    dev.idn = IDN.replace(SERIAL, found)
    dev.errors.append(f'-113,"test detail for {SERIAL} on USB {usb_serial}"')
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")  # not the report's
    path = tmp_path / "report.json"
    path.symlink_to(tmp_path / f"{SERIAL}.json")
    config = bench_file(tmp_path, usb_serial=usb_serial)
    argv = ["--config", str(config), "--report", str(path)]
    code = probe.main(argv + ["--keep-serials"] * keep_serials)
    assert code == (0 if found == SERIAL else 1)
    out, err = capsys.readouterr()
    assert json.loads(out)["report_file"] == str(path)
    for sink in (path.read_text(), out, err):
        for serial in {SERIAL, usb_serial, found}:
            assert (serial in sink) is keep_serials, serial
        assert keep_serials or "<serial>" in sink


def test_a_report_that_cant_be_written_shows_no_serial_number(
    monkeypatch, capsys, tmp_path
):
    simulated_bench(monkeypatch)
    path = tmp_path / "missing" / f"{SERIAL}.json"
    argv = ["--config", str(bench_file(tmp_path)), "--report", str(path)]
    assert probe.main(argv) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["complete"]
    assert "couldn't write the report to" in err
    assert SERIAL not in err


def test_the_home_directory_is_shown_as_a_tilde(monkeypatch, capsys, tmp_path):
    """It names the person. It can be in the report's own path, however that is
    given, and anywhere in a fault's traceback."""
    simulated_bench(monkeypatch)
    home = tmp_path / "bench-user"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    def broken(argument, reply):
        raise RuntimeError(f"Cannot read the home directory {home}.")

    monkeypatch.setattr(probe, "_value_read", broken)
    (tmp_path / "other").mkdir()
    path = tmp_path / "other" / ".." / home.name / "probe.json"
    argv = ["--config", str(bench_file(tmp_path)), "--report", str(path)]
    assert probe.main(argv) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["report_file"] == "~/probe.json"
    assert "Cannot read the home directory ~." in report["traceback"]
    for sink in (path.read_text(), out, err):
        assert home.name not in sink
