"""Probe a Keithley 2220 or 2230 with its outputs off: which of the catalog's queries
its firmware answers in their exact wire forms, whether MAV in its status byte
can be polled, and what it reads back. The driver may send a 2230 query only once a
probe has verified its exact text, because an unanswered query wedges the 2230 until a
USBTMC clear: the catalog's ``verified_on_bench`` records come from runs of this probe.

    uv run python tools/probe_2230.py --dry-run [--config PATH] [--unit NAME]
    uv run python tools/probe_2230.py [--config PATH] [--unit NAME] \\
        [--firmware VERSION] [--keep-serials] [--report PATH] > probe-2230.json

**Which supply.** The unit comes from a bench file: ``--config PATH`` (default
``~/.config/beamfind/bench.toml``, the service's) and ``--unit NAME`` (default: the
file's only unit whose driver is ``keithley2230``; if it has none, or more than one,
the probe refuses and opens nothing). It opens the USBTMC device with the unit's
``usb_serial`` and a USB ID from the driver's table. ``*IDN?`` must name a maker and
model in that table, the unit's ``instrument_serial``, and a firmware version. The
model's channels must match the unit's bench-file limits. ``--firmware VERSION``
adds a report annotation alongside the firmware read from ``*IDN?``. ``--dry-run``
uses the selected unit's layout when given ``--config`` or ``--unit`` (with
``--unit`` alone, from the default bench file) and shows the three-channel plan
otherwise.

A run writes its report as JSON to a file (``--report``; by default
``probe-2230-<UTC time>.json`` in the working directory) and to stdout, and each record
as it is made, one JSON line each, to stderr. A dropped link costs neither the file
nor the clean-up. Serial numbers are blanked as ``<serial>`` unless ``--keep-serials``
is given, and the home directory shows as ``~``. It exits 0 when every item ran, 1
when it stopped, and 130 when interrupted (after handing the panel back if safe, and
with the report written).

**Safety.** Run it with the master output off and the panel left alone.

- It starts only if ``*IDN?`` identifies the supply, ``OUTPUT?`` reads ``0`` and
  ``MEASURE:VOLTAGE? ALL`` reads every channel below ``PROBE_OFF_VOLTS``; otherwise it
  has sent those queries and nothing else.
- Everything it sends is a catalog wire, rendered by ``render`` as the driver renders
  it, and checked before it goes: one message unit, no ``;``, single spaces only, and
  it must ``parse`` to one form the catalog doesn't refuse. Besides queries it writes
  only:
  - ``SYSTEM:REMOTE`` and ``SYSTEM:LOCAL``, and ``INSTRUMENT:SELECT CHn``;
  - each set form of the write-back allowlist, with exactly the value its own query has
    just read on the same, confirmed channel, so nothing changes;
  - ``OUTPUT OFF``: as an item only when ``OUTPUT?`` reads ``0``; and, if ``OUTPUT?``
    ever reads anything else after the start, or a channel measures above
    ``PROBE_OFF_VOLTS``, to turn the outputs off before stopping.
- The run's own allowlist checks each item's channel, channel arguments and channel
  infixes against the supply's layout. Each wire is checked again before it is sent.
- It never sends ON or 1 to an output-control form, and never writes a channel enable
  (``CHANNEL:OUTPUT``, ``OUTPUT:ENABLE``) at all: it only reads them, leaving them as
  found. ``OUTPUT?`` reports only the master, so a channel lit on its own wouldn't
  show. Every send is checked for this (``output_control_refusal``).
- Every per-channel read and write comes after ``INSTRUMENT:SELECT CHn`` and
  ``INSTRUMENT:SELECT?`` reading ``CHn``. Nothing is written back unless
  ``INSTRUMENT:COMBINE?`` read ``NONE``.
- A query with no reply poisons the transport. The probe then clears the supply (USBTMC
  INITIATE_CLEAR), but only while its output is known to be off: ``OUTPUT?`` read ``0``
  and every channel measured below ``PROBE_OFF_VOLTS``, with no write that could
  energize sent since. After each such write it checks both
  before anything else. After a clear, only ``*IDN?`` can be sent until its reply
  matches again. Then ``OUTPUT?`` and the voltages must read as before. If any check
  fails, it stops with "output state uncertain: stop and tell the user".
- Any stop, a fault in the probe, a failing report callback and a Ctrl-C all end with
  ``SYSTEM:LOCAL`` only if identity is accepted, I/O is unambiguous and the supply is
  present and in remote mode.
"""

import argparse
import contextlib
import itertools
import json
import math
import os
import re
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NoReturn, TextIO

from beamfind.catalog.model import (
    ArgType,
    Argument,
    Catalog,
    Entry,
    Form,
    load_catalog,
    match_pattern,
)
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.config import BenchConfig, ConfigError, UnitConfig, load_bench
from beamfind.effects import Effect
from beamfind.instruments.keithley2230 import (
    LAYOUT_2230,
    NO_LAYOUT,
    Keithley2230,
    Layout,
    SupplyRow,
    layout_for,
)
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeviceGone,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.discovery import (
    DiscoveryError,
    find_usbtmc,
    interface_caps,
    open_usbtmc,
)
from beamfind.transports.usbtmc import MAV, POLL_INTERVAL_S, StbMode

CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalogs" / "keithley2230.json"
# The service's bench file, and the driver whose units the probe may take from it.
DEFAULT_CONFIG = Path("~/.config/beamfind/bench.toml")
DRIVER = Keithley2230.model

VID = Keithley2230.vid
PIDS = Keithley2230.pids()
IDN_FIELDS = ("maker", "model", "serial", "firmware")


@dataclass(frozen=True)
class Identity:
    """The USB serial, instrument serial and channel layout from the bench file."""

    usb_serial: str
    serial: str
    layout: Layout = LAYOUT_2230


class _SerialRedactor:
    """Blank serials in records and free text before they leave the probe."""

    def __init__(self, *serials: str, keep_serials: bool):
        self.keep_serials = keep_serials
        self.serials: set[str] = set()
        self.pattern: re.Pattern[str] | None = None
        self.numeric_identities: dict[str, str] = {}
        for serial in serials:
            self.add(serial)

    def add(self, serial: str) -> None:
        if self.keep_serials or not serial or serial in self.serials:
            return
        self.serials.add(serial)
        # A failure can quote a reply or a serial with repr().
        spellings = {text for s in self.serials for text in (s, repr(s)[1:-1])}
        escaped = map(re.escape, sorted(spellings, key=len, reverse=True))
        self.pattern = re.compile("|".join(escaped))

    def learn_idn(self, reply: str) -> None:
        fields = reply.split(",")
        if self.keep_serials or len(fields) != len(IDN_FIELDS):
            return
        maker, model, serial, _ = (part.strip() for part in fields)
        if serial in self.serials:
            return
        if not _NUMBER.fullmatch(serial):
            self.add(serial)
        elif serial.isdecimal() and any(
            maker.casefold() == row.idn_maker.casefold() or model == row.idn_model
            for row in Keithley2230.models
        ):
            # Serial numbers can be all digits. Mask one in an identity reply
            # without teaching the redactor to blank that number in readings.
            fields[2] = fields[2].replace(serial, "<serial>", 1)
            self.numeric_identities[reply] = ",".join(fields)

    def text(self, text: str) -> str:
        for reply, masked in self.numeric_identities.items():
            text = text.replace(reply, masked).replace(
                repr(reply)[1:-1], repr(masked)[1:-1]
            )
        return self.pattern.sub("<serial>", text) if self.pattern else text

    def value(self, value: Any) -> Any:
        if self.pattern is None and not self.numeric_identities:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            record = {k: self.value(v) for k, v in value.items()}
            reply = value.get("reply")
            if (
                "serial" in record
                and isinstance(reply, str)
                and reply in self.numeric_identities
            ):
                record["serial"] = "<serial>"
            return record
        if isinstance(value, (list, tuple)):
            return [self.value(v) for v in value]
        return value


# The probe's own reads and writes, as the catalog renders them (a test checks).
IDN_Q = "*IDN?"
OUTPUT_Q = "OUTPUT?"
OUTPUT_OFF = "OUTPUT OFF"
ERROR_Q = "SYSTEM:ERROR?"
REMOTE = "SYSTEM:REMOTE"
LOCAL = "SYSTEM:LOCAL"
SELECT_Q = "INSTRUMENT:SELECT?"
COMBINE_Q = "INSTRUMENT:COMBINE?"
MEASURE_ALL = "MEASURE:VOLTAGE? ALL"


def select(channel: str) -> str:
    return f"INSTRUMENT:SELECT {channel}"


UNCERTAIN = "output state uncertain: stop and tell the user"
# The probe's "off" (ruling R25): with the master read as off, every channel must
# measure below this, in volts. Stricter than the driver's OFF_VOLTS (0.1 V, Task 15).
PROBE_OFF_VOLTS = 0.05
# One message unit: printable ASCII, a header, then at most one space and its
# arguments, as render() writes them.
_ONE_UNIT = re.compile(r"[!-~]+(?: [!-~]+)?")
# Output control (ruling R24): the master is written only OFF; channel enables never.
_MASTER_PATTERN = "[SOURce:]OUTPut[:STATe][:ALL]"
_ENABLE_PATTERNS = ("[SOURce:]CHANnel:OUTPut[:STATe]", "[SOURce:]OUTPut:ENABle")
OUTPUTS_ON = "outputs must be off"

# Reply contracts: a line of at most 256 bytes within 2 s, or 5 s for MEASURE (the
# catalog's own; items use their form's).
LINE = ReplyContract(ReplyKind.LINE, max_bytes=256, deadline_s=2.0)
MEASURE_LINE = ReplyContract(ReplyKind.LINE, max_bytes=256, deadline_s=5.0)
# The kernel's clear runs on its own 5 s control timeouts; this only gates its start.
CLEAR_DEADLINE_S = 10.0
# Reads of SYSTEM:ERROR? to empty the queue: bench run 1 left over 20 errors queued.
MAX_ERROR_READS = 64

# Entries that act on the selected channel: the manual names INSTrument:SELect for each.
PER_CHANNEL = frozenset(
    {
        "source.voltage",
        "source.current",
        "source.voltage.step",
        "source.current.step",
        "source.current.triggered",
        "source.voltage.level.triggered",
        "channel.output",
        "output.enable",
        "voltage.limit",
        "voltage.limit.state",
        "output.timer",
        "output.timer.delay",
    }
)
# The set forms the driver uses that can be written back unchanged (Task 9), per
# channel and then for the unit. The master switch is written only OFF (output.state).
# Channel enables (channel.output, output.enable) are never written (ruling R24).
# OUTPut:PON, the unit's only one, is gone: fw 1.15-1.03 doesn't implement it, and
# its query wedged the 2230 (Task 10; ruling R26). The catalog refuses it now.
WRITE_BACK_PER_CHANNEL = (
    "instrument.select",
    "source.voltage",
    "source.current",
    "voltage.limit",
    "voltage.limit.state",
    "output.timer",
    "output.timer.delay",
)
WRITE_BACK_UNIT: tuple[str, ...] = ()
MASTER = "output.state"
# Queries whose spelling the manual doesn't settle (Task 8). They run last, so a wedge
# on one costs no other result.
DOUBTFUL = frozenset(
    {
        "STATUS:OPERATION:INSTRUMENT:ENABLE?",
        "VOLTAGE:LEVEL:TRIGGERED?",
        "SYSTEM:MODULE?",
        "DISPLAY?",
    }
)
# Never sent, whatever a catalog says: the self-test and remote key presses.
NEVER = frozenset({"*TST?", "SYSTEM:KEY?"})

# What a good reply looks like: alternatives split by "|", fields by ",". A field is
# a token below or literal text. Unlisted status queries are NR1; anything else TEXT.
EXPECT = {
    "common.idn": "TEXT",
    "common.ese": "NR1",
    "common.esr": "NR1",
    "common.sre": "NR1",
    "common.stb": "NR1",
    "common.opc": "1",
    "common.psc": "0|1",
    "display.state": "0|1|ON|OFF",
    "display.text": "TEXT",
    "fetch.current": "NR2",
    "fetch.voltage": "NR2",
    "fetch.power": "NR2",
    "measure.current": "NR2",
    "measure.voltage": "NR2",
    "measure.power": "NR2",
    "instrument.combine": "NONE|Series|Parallel",
    "instrument.couple": "TEXT",
    "channel.output": "0|1|ON|OFF",
    "output.enable": "Enabled|Disabled|0|1",
    "output.parallel": "0|1|ON|OFF",
    "output.series": "0|1|ON|OFF",
    "output.state": "0|1",
    "output.timer": "0|1",
    "output.timer.delay": "NR2",
    "source.voltage": "NR2",
    "source.current": "NR2",
    "source.voltage.step": "NR2",
    "source.current.step": "NR2",
    "source.current.triggered": "NR2",
    "source.voltage.level.triggered": "NR2",
    "voltage.limit": "NR2",
    "voltage.limit.state": "0|1|ON|OFF",
    "system.error": "ERROR",
    "system.module": "TEXT",
    "system.posetup": "RST|RCL0",
    "system.version": "NR2",
}
_TOKENS = {
    "NR1": r"[+-]?\d+",
    # A point is optional: the 2230 writes 0 among NR2 values (p. 2-21).
    "NR2": r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)",
    "NR3": r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+",
    "TEXT": r"[ -~]*",
    "ERROR": r'[+-]?\d+,".*"',
}
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_ERROR_CODE = re.compile(r"\s*([+-]?\d+)\s*,")


@dataclass
class ProbeItem:
    """One query, or one set that writes back what is there.

    ``wire`` is the exact text sent, arguments included. A set whose value is known
    only once ``read_first`` has read it shows ``<as {read_first} reads>`` there: the
    run renders the value read with ``render``, as the driver would, and reports the
    text it sent. ``channel`` is selected and confirmed before the item runs (None:
    the item isn't per channel). ``form`` is the catalog form; ``arg`` names a set's
    argument; ``value`` is the only value a set may write, or None for the value read.
    """

    entry_id: str
    kind: Literal["set", "query"]
    wire: str
    expect: str
    read_first: str | None = None
    channel: str | None = None
    form: Form | None = field(default=None, repr=False, compare=False)
    arg: str | None = None
    value: Any = None


def plan_probe(catalog: Catalog, layout: Layout = LAYOUT_2230) -> list[ProbeItem]:
    """The reviewed allowlist, in the order a run sends it.

    Every query form that isn't refused, with each channel argument and infix value;
    then, channel by channel, the per-channel queries and the write-backs; then the
    unit's write-backs and ``OUTPUT OFF``; then the doubtful spellings.
    """
    unit: list[ProbeItem] = []
    by_argument: list[ProbeItem] = []
    by_infix: list[ProbeItem] = []
    doubtful: list[ProbeItem] = []
    per_channel: list[tuple[Entry, str]] = []
    doubtful_per_channel: list[tuple[Entry, str]] = []
    for entry in catalog.entries:
        if entry.infixes:
            summary = re.fullmatch(
                r"status\.(?:operation|questionable)\.instrument\.isummary"
                r"\.(?:condition|enable|event)",
                entry.id,
            )
            if not (summary and entry.infixes == {"x": (1, len(LAYOUT_2230.channels))}):
                raise ValueError(f"{entry.id}: the probe expects a channel infix")
        form = entry.query
        if form is None or entry.refused is not None or form.refused is not None:
            continue
        if entry.id in PER_CHANNEL:
            if form.args or entry.infixes:
                raise ValueError(f"{entry.id}: a per-channel query takes no arguments")
            wire = render(form, {})
            if wire not in NEVER:
                target = doubtful_per_channel if wire in DOUBTFUL else per_channel
                target.append((entry, wire))
            continue
        for args in _query_arguments(entry, form, layout):
            wire = render(form, args)
            if wire in NEVER:
                continue
            expect = _expect(entry.id, layout)
            if args.get("channel") == "ALL":
                expect = ",".join([expect] * len(layout.channels))
            item = ProbeItem(entry.id, "query", wire, expect, form=form)
            if wire in DOUBTFUL:
                doubtful.append(item)
            elif entry.infixes:
                by_infix.append(item)
            elif args:
                by_argument.append(item)
            else:
                unit.append(item)

    def queries(pairs: list[tuple[Entry, str]], channel: str) -> list[ProbeItem]:
        return [
            ProbeItem(
                e.id, "query", w, _expect(e.id, layout), channel=channel, form=e.query
            )
            for e, w in pairs
        ]

    items = unit + by_argument + by_infix
    for channel in layout.channels:
        items += queries(per_channel, channel)
        items += [
            _write_back(catalog.entry(i), channel) for i in WRITE_BACK_PER_CHANNEL
        ]
    items += [_write_back(catalog.entry(i), None) for i in WRITE_BACK_UNIT]
    items.append(_master_off(catalog.entry(MASTER)))
    items += doubtful
    for channel in layout.channels:
        items += queries(doubtful_per_channel, channel)
    return items


def _expect(entry_id: str, layout: Layout) -> str:
    if entry_id == "instrument.select":
        return "|".join(layout.channels)
    if entry_id in EXPECT:
        return EXPECT[entry_id]
    return "NR1" if entry_id.startswith("status.") else "TEXT"


def _query_arguments(entry: Entry, form: Form, layout: Layout) -> list[dict[str, Any]]:
    """Every combination of channel infixes and required arguments on this layout."""
    names = sorted(entry.infixes)
    choices: list[list[Any]] = [
        list(range(low, high + 1))
        for low, high in (entry.infixes[name] for name in names)
    ]
    for arg in form.args:
        if arg.optional:
            continue
        if arg.type not in (ArgType.CHANNEL, ArgType.ENUM) or not arg.values:
            raise ValueError(f"{entry.id}: no concrete values for {arg.name}")
        names.append(arg.name)
        choices.append([value.upper() for value in arg.values])
    combinations = (dict(zip(names, values)) for values in itertools.product(*choices))
    return [
        args
        for args in combinations
        if _layout_refusal(entry, form, args, layout) is None
    ]


def _layout_refusal(
    entry: Entry, form: Form, args: dict[str, Any], layout: Layout
) -> str | None:
    """The catalog describes the family. Check its channel arguments and infixes
    against the channels this supply actually has."""
    channels = (*layout.channels, "ALL")
    for arg in form.args:
        if arg.type == ArgType.CHANNEL and arg.name in args:
            value = args[arg.name]
            if value.upper() not in channels:
                return f"{value} is outside the {layout.name} layout"
    for name in entry.infixes:  # Each catalog infix indexes a channel summary.
        if not 1 <= args[name] <= len(layout.channels):
            return f"channel infix {args[name]} is outside the {layout.name} layout"
    return None


def _write_back(entry: Entry, channel: str | None) -> ProbeItem:
    form, query = entry.set, entry.query
    if form is None or query is None or len(form.args) != 1:
        raise ValueError(f"{entry.id} can't be written back: it needs a set and query")
    if entry.refused is not None or form.refused is not None:
        raise ValueError(f"{entry.id}: the catalog refuses its set form")
    arg = form.args[0].name
    read_first = render(query, {})
    if entry.id == "instrument.select":
        value = channel
        wire = render(form, {arg: channel})
    else:
        value = None
        wire = f"{form.wire} <as {read_first} reads>"
    expect = f"no reply; {read_first} reads the same after"
    return ProbeItem(
        entry.id, "set", wire, expect, read_first, channel, form, arg, value
    )


def _master_off(entry: Entry) -> ProbeItem:
    form, query = entry.set, entry.query
    assert form is not None and query is not None
    read_first = render(query, {})
    wire = render(form, {"state": False})
    expect = f"no reply; {read_first} reads 0 after"
    return ProbeItem(
        entry.id, "set", wire, expect, read_first, None, form, "state", False
    )


def matches(expect: str, reply: str) -> bool:
    """Whether ``reply`` (trailing whitespace aside) is one of ``expect``'s forms."""
    text = reply.strip()
    for alternative in expect.split("|"):
        fields = alternative.split(",")
        pattern = r",\s*".join(_TOKENS.get(f, re.escape(f)) for f in fields)
        if re.fullmatch(pattern, text):
            return True
    return False


# A run


class _Inconclusive(Exception):
    """No reply, or I/O that failed partway: the transport is poisoned."""


class _BadReply(Exception):
    """A reply read to its end that breaks its contract; the transport is fine."""


class _Skip(Exception):
    """The item is not run, for the reason given."""


class _Stop(Exception):
    """The probe stops here, for the reason given."""


def run_probe(
    transport: Transport,
    items: list[ProbeItem],
    caps: dict,
    report: Callable[[dict], None],
    *,
    identity: Identity,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    catalog: Catalog | None = None,
    result: dict | None = None,
    keep_serials: bool = False,
    redact: _SerialRedactor | None = None,
) -> dict:
    """Run the probe on an open transport (opened with ``StbMode.NONE``).

    ``identity`` is what ``*IDN?`` must read before anything else is sent.
    ``caps`` are the node's USB488 capabilities and endpoints (``interface_caps``).
    ``report`` gets each record as it is made, with an ``event`` key; if it raises,
    the failure is recorded in ``report_failures`` and it isn't called again.
    ``catalog`` checks every text before it is sent (default: the committed 2230
    catalog). By default the report and callback records blank serials unless
    ``keep_serials`` is true. A caller supplying ``redact`` uses it when emitting
    records. The run adds serial information from ``*IDN?`` to the same redactor.

    Returns the report, a JSON-ready dict; ``stopped`` says why it stopped early, if it
    did, and a fault in the probe is recorded there with its ``traceback``. The report
    is built in ``result`` if one is given, so the caller still has it when a
    KeyboardInterrupt ends the run: the panel is handed back if that's safe, the
    interruption recorded, and the KeyboardInterrupt raised again.
    """
    if catalog is None:
        catalog = load_catalog(CATALOG_PATH)
    redactor = redact or _SerialRedactor(
        identity.serial, identity.usb_serial, keep_serials=keep_serials
    )

    def emit(record: dict) -> None:
        report(redactor.value(record) if redact is None else record)

    run = _Run(
        transport, caps, emit, clock, sleep, catalog, identity, result, redact=redactor
    )
    try:
        return run.run(items)
    finally:
        if redact is None:
            run.result.update(redactor.value(run.result))


class _Run:
    def __init__(
        self,
        transport,
        caps,
        report,
        clock,
        sleep,
        catalog,
        identity,
        result=None,
        *,
        redact: _SerialRedactor,
    ):
        self.t: Transport = transport
        self.identity: Identity = identity
        self.layout = identity.layout
        self.identity_accepted = False
        self.redact = redact
        self.caps = dict(caps)
        self.emit: Callable[[dict], None] | None = report
        self.clock = clock
        self.sleep = sleep
        self.catalog: Catalog = catalog
        self.result: dict[str, Any] = {} if result is None else result
        self.result |= {
            "identity": None,
            "channels": list(self.layout.channels),
            "capabilities": self.caps,
            "output_at_start": None,
            "errors_before": [],
            "status_byte": None,
            "original_selection": None,
            "selections": [],
            "items": [],
            "recoveries": [],
            "errors": [],
            "restored_selection": None,
            "local": False,
            "stopped": None,
            "complete": False,
            "report_failures": [],
        }
        # OUTPUT? read 0 and every channel measured below PROBE_OFF_VOLTS, and nothing
        # that could energize has been written since: only then may the supply be cleared
        # (Global Constraints; rulings R24, R25).
        self.known_off = False
        self.in_remote = False
        self.gone = False
        self.selected: str | None = None  # selected and confirmed
        self.bad_channels: set[str] = set()
        self.selection_broken = False
        self.combine: str | None = None  # what INSTRUMENT:COMBINE? read, or why not
        self.answered: set[tuple[str | None, str]] = set()  # (channel, query wire)
        self.inconclusive: set[str] = set()

    def run(self, items: list[ProbeItem]) -> dict:
        try:
            try:
                self._preconditions()
                self._errors_before()
                self._status_byte()
                self._enter_remote()
                for item in items:
                    self._item(item)
                self._finish()
                self.result["complete"] = True
            except _Stop as stop:
                self._stopped(str(stop))
            except Exception as error:  # noqa: BLE001 - recorded and returned (R25)
                # A fault in the probe: recorded, and it stops the run like any stop.
                self.result["traceback"] = traceback.format_exc()
                self._stopped(f"probe fault: {error!r}")
        except BaseException as error:
            # A KeyboardInterrupt, perhaps from the report callback: hand the panel
            # back if that's safe, keep the report, and let it end the run. Records
            # are emitted only once no reply is pending, so one raised there leaves
            # no reply half read.
            earlier = self.result["stopped"]
            self.result["stopped"] = f"interrupted: {error!r}" + (
                f"; it had stopped: {earlier}" if earlier else ""
            )
            self._hand_back()
            self._close_report(items)
            raise
        self._close_report(items)
        self._emit("finished", complete=self.result["complete"])
        return self.result

    def _close_report(self, items: list[ProbeItem]) -> None:
        """A record for every planned item, "not run" for those not reached, and the
        summary."""
        records = self.result["items"]
        for record in records:
            if record["outcome"] is None:
                record["outcome"] = "stopped"
        for item in items[len(records) :]:
            records.append(_record(item) | {"outcome": "not run"})
        self.result["summary"] = _summary(records)

    # I/O. Every exchange goes through these, which turn transport errors into the
    # probe's: _Inconclusive (poisoned), _BadReply, or _Stop.

    def _send(self, wire: str) -> None:
        if (refusal := self._refusal(wire)) is not None:
            raise _Stop(f"refused to send {wire!r}: {refusal}")
        if not self.identity_accepted and wire != IDN_Q:
            raise _Stop(f"refused to send {wire!r}: identity hasn't been accepted")
        with self._io(wire):
            self.t.send(wire, self.clock() + LINE.deadline_s)

    def _refusal(self, wire: str) -> str | None:
        """Why ``wire`` mustn't be sent, or None: anything but one message unit that
        parses to a catalog form within the layout, and any output-control write
        but OUTPUT OFF (rulings R24, R25)."""
        if (refusal := output_control_refusal(wire)) is not None:
            return refusal
        try:
            parsed = parse(self.catalog, wire)
        except CommandRefused as refused:
            return f"not one form the catalog allows: {refused.reason}"
        # This probe only writes independent settings back. The family
        # catalog also includes mode changes and the series voltage range.
        if parsed.entry.id.startswith("instrument.combine."):
            return "the probe never combines channels"
        if (
            parsed.entry.id == "source.voltage"
            and parsed.kind == "set"
            and parsed.args["volts"] > max(v for v, _ in self.layout.ratings)
        ):
            return "above the independent channels' voltage range"
        return _layout_refusal(parsed.entry, parsed.form, parsed.args, self.layout)

    def _receive(self, wire: str, contract: ReplyContract) -> str:
        with self._io(wire):
            raw = self.t.receive(contract, self.clock() + contract.deadline_s)
        reply = raw.decode("ascii", errors="backslashreplace")
        if wire.removeprefix(":").upper() == IDN_Q:
            self.redact.learn_idn(reply)
        return reply

    def _ask(self, wire: str, contract: ReplyContract = LINE) -> str:
        self._send(wire)
        return self._receive(wire, contract)

    def _stb(self) -> int:
        with self._io("READ_STB"):
            return self.t.read_stb(self.clock() + LINE.deadline_s)

    @contextmanager
    def _io(self, wire: str) -> Iterator[None]:
        try:
            yield
        except AmbiguousIO as error:
            raise _Inconclusive(f"{wire}: {error.detail}") from error
        except ContractViolation as error:
            raise _BadReply(f"{wire}: {error}") from error
        except DeviceGone as error:
            self.gone = True
            raise _Stop(f"the supply disconnected ({error}): {UNCERTAIN}") from error
        except TransportError as error:  # refused without I/O: a fault in the probe
            raise _Stop(f"{wire}: {error}: {UNCERTAIN}") from error

    # The steps

    def _preconditions(self) -> None:
        try:
            reply = self._ask(IDN_Q)
        except _Inconclusive as error:
            raise _Stop(f"{IDN_Q} didn't answer ({error}): {UNCERTAIN}") from None
        except _BadReply as error:
            raise _Stop(f"wrong identity: {error}") from None
        identity = _identity(reply, self.identity)
        self.result["identity"] = identity
        self._emit("identity", **identity)
        if not identity["matches"]:
            raise _Stop(f"wrong identity: {reply!r}: {identity['refusal']}")
        self.identity_accepted = True
        self.answered.add((None, IDN_Q))
        try:
            output = self._ask(OUTPUT_Q)
        except (_Inconclusive, _BadReply) as error:
            raise _Stop(f"{OUTPUT_Q} didn't answer ({error}): {UNCERTAIN}") from None
        self.result["output_at_start"] = output
        if output.strip() != "0":
            raise _Stop(
                f"{OUTPUTS_ON}: {OUTPUT_Q} read {output!r}; turn the master output off"
                " and run the probe again"
            )
        self.answered.add((None, OUTPUT_Q))
        # Ruling R25: OUTPUT? reports only the master, so measure every channel.
        try:
            reply = self._ask(MEASURE_ALL, MEASURE_LINE)
        except (_Inconclusive, _BadReply) as error:
            raise _Stop(f"{MEASURE_ALL} didn't answer ({error}): {UNCERTAIN}") from None
        volts = _volts(reply, self.layout)
        self.result["volts_at_start"] = volts
        if volts is None:
            raise _Stop(
                f"{MEASURE_ALL} read {reply!r}, not a voltage for each channel:"
                f" {UNCERTAIN}"
            )
        if live := _live(volts, self.layout.channels):
            raise _Stop(
                f"{OUTPUTS_ON}: {live} although {OUTPUT_Q} reads 0; turn the outputs off"
                " and run the probe again"
            )
        self.known_off = True

    def _errors_before(self) -> None:
        try:
            self.result["errors_before"] = self._drain("before the probe")
        except _Inconclusive as error:
            self._recover(ERROR_Q, str(error))
            raise _Stop(
                f"{ERROR_Q} didn't answer, so errors can't be attributed"
            ) from None
        self.answered.add((None, ERROR_Q))

    def _status_byte(self) -> None:
        """Whether a reply can be awaited by polling MAV (Design 5.2): MAV set by
        ``*IDN?``'s reply, and for the slow ``MEASURE:VOLTAGE? ALL`` clear at the first
        poll, set later, and clear once read. POLL if all hold, else NONE."""
        result: dict[str, Any] = {
            "mode": StbMode.NONE.name,
            "interrupt_in": self.caps.get("interrupt_in"),
            "idn": None,
            "measure": None,
        }
        self.result["status_byte"] = result
        try:
            self._send(IDN_Q)
            polls = self._poll_mav(LINE.deadline_s)
            reply = self._receive(IDN_Q, LINE)
            idn = result["idn"] = {"reply": reply, **_polled(polls)}
            self._send(MEASURE_ALL)
            polls = self._poll_mav(MEASURE_LINE.deadline_s)
            reply = self._receive(MEASURE_ALL, MEASURE_LINE)
            after = self._stb()
            self._measured_item(MEASURE_ALL, reply)
            measure = result["measure"] = {
                "reply": reply,
                "first_poll_mav": bool(polls[0][1] & MAV),
                **_polled(polls),
                "mav_after_read": bool(after & MAV),
            }
            if (
                idn["mav_seen"]
                and not measure["first_poll_mav"]
                and measure["mav_seen"]
                and not measure["mav_after_read"]
            ):
                result["mode"] = StbMode.POLL.name
        except _BadReply as error:
            result["problem"] = str(error)
        except _Inconclusive as error:
            result["problem"] = str(error)
            self._emit("status_byte", **result)
            self._recover("the status-byte check", str(error))
            return
        self._emit("status_byte", **result)

    def _poll_mav(self, limit_s: float) -> list[tuple[float, int]]:
        """READ_STB now and every 50 ms until MAV is set or ``limit_s`` has passed:
        (seconds since the first poll, status byte) for each poll."""
        start = self.clock()
        polls = []
        while True:
            stb = self._stb()
            polls.append((round(self.clock() - start, 3), stb))
            if stb & MAV or self.clock() - start >= limit_s:
                return polls
            self.sleep(POLL_INTERVAL_S)

    def _enter_remote(self) -> None:
        self.in_remote = True  # a recovery from here on re-enters remote
        try:
            self._send(REMOTE)
            self._drain(REMOTE)
        except _Inconclusive as error:
            self._recover(REMOTE, str(error))
        try:
            try:
                reply = self._ask(SELECT_Q)
            except _BadReply:
                reply = ""
            errors = self._drain(SELECT_Q)
        except _Inconclusive as error:
            self.selection_broken = True
            self._recover(SELECT_Q, str(error))
            return
        if reply.strip() in self.layout.channels and not errors:
            self.result["original_selection"] = reply.strip()
            self.answered.add((None, SELECT_Q))
        else:
            self.selection_broken = True

    def _item(self, item: ProbeItem) -> None:
        record = _record(item)
        self.result["items"].append(record)
        try:
            _check_allowed(item, self.catalog, self.layout)
            if item.wire in self.inconclusive:
                raise _Skip("no reply earlier in this run; not sent again")
            if item.channel is not None:
                self._select(item.channel)
            if item.kind == "query":
                self._query_item(item, record)
            else:
                self._set_item(item, record)
        except _Skip as skip:
            record["outcome"] = f"skipped: {skip}"
        except _Inconclusive as error:
            record["outcome"] = "inconclusive"
            record["detail"] = str(error)
            self.inconclusive.add(record["wire"])
            if item.wire == COMBINE_Q:
                self.combine = "<no reply>"
            self._emit("item", **record)
            self._recover(record["wire"], str(error))
            return
        except _Stop:
            record["outcome"] = "stopped"
            self._emit("item", **record)
            raise
        self._emit("item", **record)

    def _query_item(self, item: ProbeItem, record: dict) -> None:
        problem = None
        form = self.catalog.entry(item.entry_id).query
        assert form is not None  # _check_allowed parsed the wire to it
        try:
            reply = self._ask(item.wire, _contract(form))
            record["reply"] = reply
        except _BadReply as error:
            reply, problem = None, str(error)
        if item.wire == OUTPUT_Q and reply is not None:
            self._output_read(reply, f"as an item ({item.wire})")
        if item.entry_id == "measure.voltage" and reply is not None:
            self._measured_item(item.wire, reply)
        errors = record["errors"] = self._drain(item.wire)
        if errors:
            record["outcome"] = f"firmware error {_error_code(errors[0])}"
        elif problem is not None:
            record["outcome"] = "unexpected reply"
            record["detail"] = problem
        elif matches(item.expect, reply):
            record["outcome"] = "answered"
            self.answered.add((item.channel, item.wire))
        else:
            record["outcome"] = "unexpected reply"
        if item.wire == COMBINE_Q:
            answered = record["outcome"] == "answered"
            self.combine = reply.strip() if answered else f"<{record['outcome']}>"

    def _set_item(self, item: ProbeItem, record: dict) -> None:
        """Read the value, write the same value back, read it again, and check the
        error queue (Task 9, step 7)."""
        assert item.form is not None and item.arg is not None
        assert item.read_first is not None
        self._require_combine_none()
        if (item.channel, item.read_first) not in self.answered and (
            None,
            item.read_first,
        ) not in self.answered:
            raise _Skip(f"{item.read_first} hasn't answered cleanly in this run")
        try:
            before = self._ask(item.read_first)
        except _BadReply as error:
            self._drain(item.read_first)
            raise _Skip(
                f"{item.read_first}'s reply broke its contract: {error}"
            ) from None
        record["before"] = before
        if item.read_first == OUTPUT_Q:
            self._output_read(before, f"before {item.wire}")
        try:
            wire = self._render_write_back(item, before)
        except _Skip:
            self._drain(item.read_first)
            raise
        record["wire"] = wire
        energize = item.form.effect >= Effect.ENERGIZE
        selects = item.entry_id == "instrument.select"
        if energize:
            self.known_off = False  # until the output is confirmed off again
        if selects:
            self.selected = None  # until it reads back as it was (R25)
        self._send(wire)
        if energize:
            output, volts = self._confirm_off(f"after {wire}")
            record["output_after"], record["volts_after"] = output, volts
        after = record["after"] = self._ask(item.read_first)
        errors = record["errors"] = self._drain(wire)
        if errors:
            record["outcome"] = f"firmware error {_error_code(errors[0])}"
        elif after != before:
            record["outcome"] = "changed"
        else:
            record["outcome"] = "answered"
        if (
            selects
            and record["outcome"] == "answered"
            and after.strip() == item.channel
        ):
            self.selected = item.channel

    def _render_write_back(self, item: ProbeItem, before: str) -> str:
        """The set text that writes back the value ``before`` reads; _Skip if there is
        none, or if it isn't the one value the item may write. Fails closed: a value
        outside the catalog's range is reported, never written."""
        assert item.form is not None
        [argument] = [a for a in item.form.args if a.name == item.arg]
        value = _value_read(argument, before)
        if item.value is not None and value != item.value:
            raise _Skip(
                f"{item.read_first} reads {before!r}; {item.wire} would change it"
            )
        try:
            wire = render(item.form, {item.arg: value})
        except CommandRefused as refused:
            raise _Skip(f"not written back: {before!r}: {refused.reason}") from None
        if item.value is not None and wire != item.wire:
            raise _Skip(f"renders as {wire!r}, not the planned {item.wire!r}")
        return wire

    def _require_combine_none(self) -> None:
        if self.combine is None:
            self.combine = "<no reply>"
            try:
                reply = self._ask(COMBINE_Q)
            except _BadReply as error:
                self.combine = f"<{error}>"
            else:
                errors = self._drain(COMBINE_Q)
                self.combine = f"<error {errors[0]}>" if errors else reply.strip()
        if self.combine != "NONE":
            raise _Skip(f"{COMBINE_Q} read {self.combine!r}, not NONE: nothing written")

    def _select(self, channel: str) -> None:
        """Select ``channel`` and confirm it with INSTRUMENT:SELECT?; _Skip if that
        can't be done."""
        if self.selection_broken:
            raise _Skip(f"{SELECT_Q} hasn't answered, so no selection can be confirmed")
        if channel in self.bad_channels:
            raise _Skip(f"{channel} wasn't confirmed selected")
        if self.selected == channel:
            return
        self.selected = None
        wire = select(channel)
        entry: dict[str, Any] = {
            "channel": channel,
            "sent": wire,
            "reply": None,
            "confirmed": False,
            "errors": [],
        }
        self.result["selections"].append(entry)
        try:
            self._send(wire)
            try:
                reply = entry["reply"] = self._ask(SELECT_Q)
            except _BadReply as error:
                entry["detail"] = str(error)
                reply = ""
            entry["errors"] = self._drain(wire)
        except _Inconclusive as error:
            entry["detail"] = str(error)
            self.selection_broken = True
            self._emit("selection", **entry)
            self._recover(wire, str(error))
            raise _Skip(f"no reply while selecting {channel}") from None
        self._emit("selection", **entry)
        if reply.strip() != channel:
            self.bad_channels.add(channel)
            raise _Skip(
                f"{channel} wasn't confirmed selected: {SELECT_Q} read {reply!r}"
            )
        entry["confirmed"] = True
        self.selected = channel
        self.answered.add((channel, SELECT_Q))

    def _confirm_off(self, context: str) -> tuple[str, list[float]]:
        """Establish that the output is off: OUTPUT? reads 0, and every channel
        measures below PROBE_OFF_VOLTS (R25). Only then is it known off, so that the
        supply may be cleared. Anything else is an alarm; a reply that breaks its
        contract stops the run; no reply raises _Inconclusive while it isn't known off, so
        there is no clear."""
        try:
            output = self._ask(OUTPUT_Q)
        except _BadReply as error:
            raise _Stop(f"{OUTPUT_Q} {context}: {error}: {UNCERTAIN}") from None
        self._output_read(output, context)
        try:
            reply = self._ask(MEASURE_ALL, MEASURE_LINE)
        except _BadReply as error:
            raise _Stop(f"{MEASURE_ALL} {context}: {error}: {UNCERTAIN}") from None
        volts = _volts(reply, self.layout)
        if volts is None:
            raise _Stop(
                f"{MEASURE_ALL} read {reply!r} {context}, not a voltage for each"
                f" channel: {UNCERTAIN}"
            )
        if live := _live(volts, self.layout.channels):
            self._alarm(f"{live} {context}, although {OUTPUT_Q} reads 0")
        self.known_off = True
        return output, volts

    def _measured_item(self, wire: str, reply: str) -> None:
        """A MEASURE:VOLTAGE? item: any channel above PROBE_OFF_VOLTS is an alarm
        (R25)."""
        argument = wire.partition(" ")[2]
        channels = self.layout.channels if argument == "ALL" else (argument,)
        parts = [part.strip() for part in reply.split(",")]
        if len(parts) != len(channels) or not all(_NUMBER.fullmatch(p) for p in parts):
            return  # not a reading: the item's outcome says so
        if live := _live([float(part) for part in parts], channels):
            self._alarm(f"{live} (read by {wire}), although {OUTPUT_Q} reads 0")

    def _output_read(self, reply: str, context: str) -> None:
        """OUTPUT? has read ``reply``. Anything but 0, once the precondition has
        passed, is an alarm."""
        if reply.strip() != "0":
            self._alarm(f"{OUTPUT_Q} read {reply!r} {context}")

    def _alarm(self, detail: str) -> NoReturn:
        """An output may be on: turn the outputs off, then stop, without a clear."""
        self.known_off = False
        try:
            # Settings are ignored outside remote mode (bench run 1).
            self._send(REMOTE)
            self.in_remote = True
            self._send(OUTPUT_OFF)
            again = self._ask(OUTPUT_Q)
            detail += f"; sent {OUTPUT_OFF}; {OUTPUT_Q} then read {again!r}"
        except (_Inconclusive, _BadReply) as error:
            detail += f"; turning the outputs off failed: {error}"
        raise _Stop(f"{detail}: {UNCERTAIN}")

    def _recover(self, after: str, detail: str) -> None:
        """After no reply: clear, then *IDN?, OUTPUT? and the channel voltages must
        read as before; re-enter remote and record the error queue. Stops instead if
        the output isn't known off, or if any of that fails. The record keeps the
        reason for a stop, so an interrupt while it is reported doesn't lose it."""
        record: dict[str, Any] = {
            "after": after,
            "detail": detail,
            "cleared": False,
            "idn": None,
            "output": None,
            "volts": None,
            "errors": [],
            "stopped": None,
        }
        self.result["recoveries"].append(record)
        self.selected = None  # confirm it again before the next per-channel item
        try:
            if not self.known_off:
                raise _Stop(
                    f"no reply after {after}, and the output hasn't read 0 since the"
                    f" last write that could energize, so it isn't cleared: {UNCERTAIN}"
                )
            self.identity_accepted = False
            self.known_off = False
            try:
                self.t.clear(self.clock() + CLEAR_DEADLINE_S)
            except DeviceGone as error:
                self.gone = True
                raise _Stop(f"the supply disconnected ({error}): {UNCERTAIN}") from None
            except TransportError as error:
                raise _Stop(
                    f"the clear after {after} failed ({error}): {UNCERTAIN}"
                ) from None
            record["cleared"] = True
            try:
                idn = record["idn"] = self._ask(IDN_Q)
                identity = _identity(idn, self.identity)
                if not identity["matches"]:
                    raise _Stop(
                        f"after the clear, {IDN_Q} read {idn!r}: "
                        f"{identity['refusal']}: {UNCERTAIN}"
                    )
                self.identity_accepted = True
                context = f"after the clear that followed {after}"
                record["output"], record["volts"] = self._confirm_off(context)
                if self.in_remote:
                    self._send(REMOTE)
                record["errors"] = self._drain(f"the recovery after {after}")
            except (_Inconclusive, _BadReply) as error:
                raise _Stop(
                    f"after the clear that followed {after}, {error}: {UNCERTAIN}"
                ) from None
        except _Stop as stop:
            record["stopped"] = str(stop)
            raise
        finally:
            self._emit("recovery", **record)

    def _drain(self, context: str) -> list[str]:
        """Read SYSTEM:ERROR? until it reads 0: the errors it held, each recorded
        against ``context``."""
        errors = []
        for _ in range(MAX_ERROR_READS):
            try:
                reply = self._ask(ERROR_Q)
            except _BadReply as error:
                reply = f"<{error}>"
            code = _error_code(reply)
            if code == 0:
                return errors
            errors.append(reply)
            self.result["errors"].append({"after": context, "error": reply})
            if code is None:  # not an error reply: reading on might never end
                return errors
        raise _Stop(
            f"the error queue held over {MAX_ERROR_READS} errors after {context}"
        )

    def _finish(self) -> None:
        """Restore the selection, confirmed, and hand the panel back."""
        original = self.result["original_selection"]
        if original is not None:
            self.selected = None
            self.bad_channels.discard(original)
            try:
                self._select(original)
                confirmed = True
            except _Skip:
                confirmed = False
            self.result["restored_selection"] = {
                "channel": original,
                "confirmed": confirmed,
            }
        try:
            self._send(LOCAL)
            self.in_remote = False
            self.result["local"] = True
            self._drain(LOCAL)
        except _Inconclusive as error:
            self._recover(LOCAL, str(error))
            raise _Stop(f"no reply around {LOCAL}; recovered") from None

    def _stopped(self, reason: str) -> None:
        """Record why, hand the panel back, then report it."""
        self.result["stopped"] = reason
        self._hand_back()
        self._emit("stopped", reason=reason)

    def _hand_back(self) -> None:
        """Return an identified supply to local when its transport is usable.
        Never raises an Exception."""
        if (
            not self.identity_accepted
            or self.gone
            or self.t.poisoned
            or not self.in_remote
        ):
            return
        try:
            self._send(LOCAL)
        except Exception as error:  # noqa: BLE001 - record any failed hand-back
            self.result["local_failed"] = str(error)
        else:
            self.in_remote = False
            self.result["local"] = True

    def _emit(self, event: str, **fields: Any) -> None:
        """Pass a record to the caller's callback. Its failure (a print to a dropped
        ssh link, say) is recorded, and it isn't called again: it must never cost the
        run its clean-up."""
        if self.emit is None:
            return
        try:
            self.emit({"event": event, **fields})
        except Exception as error:  # noqa: BLE001 - the caller's code, recorded
            self.result["report_failures"].append(f"{event}: {error!r}")
            self.emit = None


def _shape_refusal(wire: str) -> str | None:
    """Why ``wire`` isn't one message unit as render() writes it, or None."""
    if ";" in wire:
        return "one message unit only: no ';'"
    if not _ONE_UNIT.fullmatch(wire):
        return "printable ASCII: a header, then at most one space and its arguments"
    return None


def output_control_refusal(wire: str) -> str | None:
    """Why the probe must never send ``wire``, or None (rulings R24, R25): anything
    but one message unit; any set of a channel enable; and the master switch with
    anything but OFF. Matched against the catalog's patterns, so short forms and
    optional nodes are caught too."""
    if (refusal := _shape_refusal(wire)) is not None:
        return refusal
    header, _, argument = wire.partition(" ")
    if header.endswith("?"):
        return None
    words = header.removeprefix(":").split(":")
    if any(match_pattern(p, words) is not None for p in _ENABLE_PATTERNS):
        return "channel enables are only read, never written"
    master = match_pattern(_MASTER_PATTERN, words) is not None
    if master and argument.upper() != "OFF":
        return "the master output is only ever written OFF"
    return None


def _check_allowed(item: ProbeItem, catalog: Catalog, layout: Layout) -> None:
    """The run's own check of the allowlist, whatever list it is given: each item
    must be what its own catalog entry says (R25)."""
    try:
        entry = catalog.entry(item.entry_id)
    except KeyError:
        raise _Skip(f"not allowed: no catalog entry {item.entry_id!r}") from None
    if item.channel is not None and item.channel not in layout.channels:
        raise _Skip(f"not allowed: {item.channel} is outside the {layout.name} layout")
    if item.kind == "query":
        if item.wire in NEVER:
            raise _Skip(f"not allowed: {item.wire!r} is never sent")
        if (refusal := _shape_refusal(item.wire)) is not None:
            raise _Skip(f"not allowed: {refusal}")
        try:
            parsed = parse(catalog, item.wire)
        except CommandRefused as refused:
            raise _Skip(f"not allowed: {refused.reason}") from None
        if parsed.kind != "query" or parsed.entry.id != item.entry_id:
            raise _Skip(f"not allowed: {item.wire!r} isn't a query of {item.entry_id}")
        if refusal := _layout_refusal(entry, parsed.form, parsed.args, layout):
            raise _Skip(f"not allowed: {refusal}")
        return
    allowed = WRITE_BACK_PER_CHANNEL + WRITE_BACK_UNIT + (MASTER,)
    if item.kind != "set" or item.entry_id not in allowed:
        raise _Skip(f"not allowed: {item.entry_id} isn't in the write-back allowlist")
    form, query = entry.set, entry.query
    if form is None or query is None or item.form != form:
        raise _Skip(f"not allowed: its form isn't {item.entry_id}'s set form")
    if item.arg is None or [arg.name for arg in form.args] != [item.arg]:
        raise _Skip(f"not allowed: {item.entry_id} takes no argument {item.arg!r}")
    if item.read_first != render(query, {}):
        raise _Skip(f"not allowed: its read_first isn't {item.entry_id}'s query")
    if item.entry_id == MASTER and item.value is not False:
        raise _Skip("not allowed: the master output is only ever written OFF")
    if item.entry_id in WRITE_BACK_PER_CHANNEL:
        if item.channel is None:
            raise _Skip("not allowed: a per-channel write-back needs its channel")
    elif item.channel is not None:
        raise _Skip("not allowed: a unit write-back has no channel")
    if item.entry_id == "instrument.select" and item.value != item.channel:
        raise _Skip("not allowed: a selection writes back its own channel only")
    if item.value is not None:
        try:
            wire = render(form, {item.arg: item.value})
        except (CommandRefused, TypeError, ValueError) as error:
            raise _Skip(
                f"not allowed: {item.value!r} doesn't render: {error}"
            ) from None
        if wire != item.wire:
            raise _Skip(
                f"not allowed: its value renders as {wire!r}, not {item.wire!r}"
            )
        if refusal := _layout_refusal(entry, form, {item.arg: item.value}, layout):
            raise _Skip(f"not allowed: {refusal}")


def _contract(form: Form) -> ReplyContract:
    return ReplyContract(
        ReplyKind.LINE, max_bytes=form.max_bytes, deadline_s=form.deadline_s
    )


def _record(item: ProbeItem) -> dict[str, Any]:
    return {
        "entry_id": item.entry_id,
        "kind": item.kind,
        "channel": item.channel,
        "wire": item.wire,
        "expect": item.expect,
        "read_first": item.read_first,
        "outcome": None,
        "reply": None,
        "errors": [],
    }


def _volts(reply: str, layout: Layout) -> list[float] | None:
    """MEASURE:VOLTAGE? ALL's reply as one voltage per channel, or None."""
    parts = [part.strip() for part in reply.split(",")]
    if len(parts) != len(layout.channels) or not all(
        _NUMBER.fullmatch(p) for p in parts
    ):
        return None
    volts = [float(part) for part in parts]
    return volts if all(math.isfinite(v) for v in volts) else None


def _live(volts: list[float], channels: tuple[str, ...]) -> str:
    """The channels that measure above PROBE_OFF_VOLTS, described; "" if none do."""
    return ", ".join(
        f"{channel} measures {value:g} V"
        for channel, value in zip(channels, volts)
        if abs(value) > PROBE_OFF_VOLTS
    )


def _value_read(argument: Argument, reply: str) -> Any:
    """The argument value a reply reads as; _Skip if it reads as none."""
    text = reply.strip()
    match argument.type:
        case ArgType.NUMBER if _NUMBER.fullmatch(text) and math.isfinite(float(text)):
            return float(text)
        case ArgType.BOOL if text.upper() in ("0", "1", "OFF", "ON"):
            return text.upper() in ("1", "ON")
        case ArgType.INT if re.fullmatch(r"[+-]?\d+", text):
            return int(text)
        case ArgType.ENUM | ArgType.CHANNEL if text:
            return text  # render checks it is one of the values
    raise _Skip(f"{reply!r} doesn't read as a {argument.type} for {argument.name}")


def _identity(reply: str, wanted: Identity) -> dict[str, Any]:
    """Record the supply's identity and check it against the table and bench file."""
    fields = [part.strip() for part in reply.split(",")]
    identity: dict[str, Any] = {"reply": reply, "usb_serial": wanted.usb_serial}
    refusal = None
    if len(fields) != len(IDN_FIELDS):
        refusal = f"{IDN_Q} must have four fields"
    else:
        maker, model, serial, firmware = fields
        identity.update(zip(IDN_FIELDS, fields))
        row = Keithley2230.row_for(maker, model)
        if not isinstance(row, SupplyRow):
            refusal = f"{maker} {model} is not listed in the Keithley 2220/2230 driver"
        elif row.layout != wanted.layout:
            actual = ", ".join(row.layout.channels)
            expected = ", ".join(wanted.layout.channels)
            refusal = f"{model}'s layout has {actual}; the bench file names {expected}"
        elif serial != wanted.serial:
            refusal = f"expected instrument serial {wanted.serial!r}"
        elif not firmware:
            refusal = f"{IDN_Q} must name a firmware version"
    if refusal is not None:
        identity["refusal"] = refusal
    return identity | {"matches": refusal is None}


def _error_code(reply: str) -> int | None:
    match = _ERROR_CODE.match(reply)
    return int(match[1]) if match else None


def _polled(polls: list[tuple[float, int]]) -> dict[str, Any]:
    seen = bool(polls[-1][1] & MAV)
    return {
        "mav_seen": seen,
        "mav_after_s": polls[-1][0] if seen else None,
        "polls": len(polls),
        "status_bytes": sorted({stb for _, stb in polls}),
    }


def _summary(records: list[dict]) -> dict[str, list[str]]:
    """Each outcome class, with the distinct wires that had it."""
    summary: dict[str, list[str]] = {}
    for record in records:
        outcome = record["outcome"] or "not run"
        key = outcome.split(":")[0] if outcome.startswith("skipped") else outcome
        label = f"{record['kind']} {record['wire']}"
        if record["channel"]:
            label += f" [{record['channel']}]"
        summary.setdefault(key, []).append(label)
    return summary


# The command line


def dry_run(
    items: list[ProbeItem], firmware: str | None = None, layout: Layout = LAYOUT_2230
) -> str:
    """Every message a run sends, in order, with what it expects and how it recovers.
    The serial ``*IDN?`` must read is the bench file's."""
    recover = (
        f"USBTMC clear, then {IDN_Q} must match again, {OUTPUT_Q} must read 0 and"
        f" {MEASURE_ALL} every channel within {PROBE_OFF_VOLTS} V of 0, then {REMOTE} and"
        f" {ERROR_Q} until 0; if any of that fails: stop ({UNCERTAIN})"
    )
    lines = [
        "Keithley 2220/2230 probe: dry run. No device is opened.",
        f"This shows the {layout.name} plan.",
        *([f"Report firmware annotation: {firmware}"] if firmware is not None else []),
        "",
        "Before the items (local mode):",
        (
            f"  {IDN_Q}: must name a model and maker from the driver table,"
            " <the unit's instrument_serial> and a firmware version. The model's"
            " channels must match the bench file's layout; else stop, nothing more sent"
        ),
        f"  {OUTPUT_Q}: must read 0 ({OUTPUTS_ON}); else stop, nothing more sent",
        (
            f"  {MEASURE_ALL}: every channel must measure within {PROBE_OFF_VOLTS} V of 0"
            f" ({OUTPUTS_ON}); else stop, nothing more sent"
        ),
        f"  {ERROR_Q} until it reads 0: the errors already queued",
        (
            f"  {IDN_Q}, polling READ_STB every 50 ms for MAV before the read; then"
            f" {MEASURE_ALL}: MAV clear at the first poll, set later, clear after the"
            " read -> POLL, else NONE"
        ),
        f"  {REMOTE}, {ERROR_Q}; {SELECT_Q}: the selection to restore at the end",
        "",
        "Rules for every item:",
        (
            "  - Every text is checked before it is sent: one message unit, no ';',"
            " single spaces, and it must parse to one form the catalog allows."
        ),
        f"  - After each one, {ERROR_Q} until it reads 0: an error is the item's.",
        "  - Queries: a 2 s contract, 5 s for MEASURE.",
        f"  - No reply: {recover}.",
        (
            f"  - [CHn]: first {select('CHn')}, confirmed by {SELECT_Q} reading CHn;"
            " not confirmed: that channel's items are skipped."
        ),
        (
            "  - Channel enables (CHANNEL:OUTPUT, OUTPUT:ENABLE) are only read, never"
            " written; nothing sends ON or 1 to an output-control form."
        ),
        (
            f"  - Sets: only if {COMBINE_Q} read NONE. Each reads its query first and"
            " writes back exactly that value, as render() writes it; a value the"
            " catalog refuses (say a 30.1 V limit) is reported, not written. Then the"
            " query again."
        ),
        (
            f"  - After a set marked ENERGIZE, {OUTPUT_Q} then {MEASURE_ALL} are read"
            f" before anything else. Not 0, or a channel above {PROBE_OFF_VOLTS} V: {REMOTE},"
            f" {OUTPUT_OFF}, {OUTPUT_Q}, then stop. No reply before both have read off:"
            f" stop without a clear ({UNCERTAIN})."
        ),
        (
            f"  - A {MEASURE_ALL.split(' ')[0]} reading above {PROBE_OFF_VOLTS} V on any"
            f" channel, anywhere: {REMOTE}, {OUTPUT_OFF}, {OUTPUT_Q}, then stop."
        ),
        (
            f"  - After a selection write-back, the channel counts as selected again only"
            f" once {SELECT_Q} reads it back."
        ),
        "",
        "Items:",
    ]
    for n, item in enumerate(items, 1):
        where = f"[{item.channel}] " if item.channel else ""
        lines.append(f"{n:4}. {where}{item.kind} {item.wire}")
        if item.kind == "query":
            lines.append(f"        expect {item.expect}; no reply: clear and recheck")
            continue
        assert item.form is not None
        if item.entry_id == MASTER:
            only = f"only if {item.read_first} reads 0"
        elif item.value is not None:
            only = f"only if {item.read_first} reads {item.wire.split(' ', 1)[1]}"
        else:
            only = f"writes back what {item.read_first} reads"
        if item.form.effect >= Effect.ENERGIZE:
            after = (
                f"{OUTPUT_Q} must then read 0 and {MEASURE_ALL} every channel off;"
                " no reply before they have: stop, no clear"
            )
        else:
            after = "no reply: clear and recheck"
        lines.append(f"        {item.form.effect.name}; {only}; {after}")
        lines.append(f"        then {item.read_first} again, unchanged")
    lines += [
        "",
        "After the items:",
        f"  {select('<the selection read at the start>')}, {SELECT_Q}, {ERROR_Q}",
        f"  {LOCAL}, {ERROR_Q}",
        "",
        "A stop or interruption hands the panel back if identity is accepted,",
        "I/O is unambiguous and the supply is present.",
        "The report goes to a file (--report; by default probe-2230-<UTC time>.json in",
        "the working directory) and to stdout; progress, one JSON line each, to stderr.",
        "",
    ]
    return "\n".join(lines)


def choose_unit(config: BenchConfig, name: str | None) -> UnitConfig:
    """Choose the named unit or the file's only unit with the Keithley family driver.
    Raise ConfigError if the choice is invalid or ambiguous."""
    if name is not None:
        unit = config.units.get(name)
        if unit is None:
            raise ConfigError(
                f"no unit {name!r}; its units are {', '.join(sorted(config.units))}"
            )
        if unit.driver != DRIVER:
            raise ConfigError(
                f"unit {name!r} has driver {unit.driver!r}, not {DRIVER!r}: the probe"
                " uses the Keithley 2220/2230 driver"
            )
        return unit
    found = sorted(u.name for u in config.units.values() if u.driver == DRIVER)
    if not found:
        raise ConfigError(f"no unit with driver {DRIVER}")
    if len(found) > 1:
        raise ConfigError(
            f"{len(found)} units with driver {DRIVER} ({', '.join(found)}): name one"
            " with --unit"
        )
    return config.units[found[0]]


def _version(text: str) -> str:
    if not text.strip() or text != text.strip():
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a firmware version as *IDN? prints it"
        )
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="probe_2230.py",
        description="Probe a Keithley 2220 or 2230 from the bench file, with its outputs off:"
        " which of the catalog's queries its firmware answers.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what a run sends, for the bench file's unit if --config or --unit"
        " is given; open no device",
    )
    parser.add_argument(
        "--config",
        type=Path,
        metavar="PATH",
        help=f"the bench file that names the supply (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--unit",
        metavar="NAME",
        help=f"the bench file's unit to probe (default: its only unit with driver"
        f" {DRIVER})",
    )
    parser.add_argument(
        "--firmware",
        type=_version,
        metavar="VERSION",
        help="annotate the report with this version alongside the firmware from *IDN?",
    )
    parser.add_argument(
        "--keep-serials",
        action="store_true",
        help="include instrument and USB serial numbers in the report and progress",
    )
    parser.add_argument(
        "--report",
        type=Path,
        metavar="PATH",
        help="also write the JSON report here (default: probe-2230-<UTC time>.json"
        " in the working directory)",
    )
    args = parser.parse_args(argv)
    redact = _SerialRedactor(keep_serials=args.keep_serials)
    try:
        catalog = load_catalog(CATALOG_PATH)
    except ConfigError as error:
        _say(f"probe: {error}", redact)
        return 1

    identity = None
    layout = LAYOUT_2230
    if not args.dry_run or args.config is not None or args.unit is not None:
        config_path = (args.config or DEFAULT_CONFIG).expanduser()
        try:
            unit = choose_unit(load_bench(config_path), args.unit)
        except ConfigError as error:
            text = str(error)
            where = "" if text.startswith(str(config_path)) else f"{config_path}: "
            _say(f"probe: {where}{text}", redact)
            return 1
        redact.add(unit.usb_serial)
        redact.add(unit.instrument_serial)
        layout = layout_for(unit.limits)
        if layout is None:
            _say(f"probe: {config_path}: unit {unit.name}: {NO_LAYOUT}", redact)
            return 1
        identity = Identity(unit.usb_serial, unit.instrument_serial, layout)
    items = plan_probe(catalog, layout)
    if args.dry_run:
        print(redact.text(dry_run(items, args.firmware, layout)), end="")
        return 0
    assert identity is not None
    usb_serial = identity.usb_serial

    started = datetime.now(UTC)
    path = args.report or Path(f"probe-2230-{started:%Y%m%dT%H%M%SZ}.json")
    try:
        node = find_usbtmc(VID, PIDS, usb_serial)
        if node is None:
            _say(
                f"probe: unit {unit.name}'s supply ({VID}:{'/'.join(PIDS)}, serial"
                f" {usb_serial}) was not found",
                redact,
            )
            return 1
        caps = interface_caps(node)
        transport = open_usbtmc(VID, PIDS, usb_serial, StbMode.NONE)
        if transport.usb_path != node.usb_path:
            _say("probe: the supply re-enumerated while it was found", redact)
            return 1
        transport.open()
    except (DiscoveryError, TransportError, OSError) as error:
        _say(f"probe: {error}", redact)
        return 1

    def progress(record: dict) -> None:
        # A failure here (a dropped ssh link) is recorded by the run, not raised.
        print(json.dumps(_shared(record, redact)), file=sys.stderr, flush=True)

    report: dict[str, Any] = {
        "probe": DRIVER,
        "date": started.isoformat(timespec="seconds"),
        "report_file": str(path),
    }
    if args.firmware is not None:
        report["firmware_override"] = args.firmware
    interrupted = False
    try:
        run_probe(
            transport,
            items,
            caps,
            progress,
            identity=identity,
            catalog=catalog,
            result=report,
            redact=redact,
        )
    except KeyboardInterrupt:
        interrupted = True  # the run has handed the panel back if it could
    finally:
        transport.close()
    written = _write_report(path, report, redact)
    _print_report(report, redact)
    if interrupted:
        return 130
    return 0 if report["complete"] and written else 1


def _write_stream(text: str, stream: TextIO | None) -> None:
    """Send preformatted text if the stream is still usable."""
    if stream is None:
        return
    try:
        stream.write(text)
        stream.flush()
    except BrokenPipeError:
        # Discard any buffered text when Python flushes at shutdown.
        with contextlib.suppress(AttributeError, OSError, ValueError):
            if not stream.closed:
                with open(os.devnull, "wb") as sink:
                    os.dup2(sink.fileno(), stream.fileno())
    except OSError, ValueError:
        pass


def _say(text: str, redact: _SerialRedactor) -> None:
    _write_stream(redact.text(text) + "\n", sys.stderr)


def _home_forms() -> list[str]:
    """The home directory as given, normalised and resolved, longest first: each
    form a shareable string may name it by. None for a home of ``/``, or when it
    can't be found."""
    try:
        home = Path.home()
    except RuntimeError, KeyError:
        return []
    forms = {str(home), os.path.normpath(home)}
    with contextlib.suppress(OSError, RuntimeError):
        forms.add(str(home.resolve()))
    return sorted((form for form in forms if form.rstrip("/")), key=len, reverse=True)


def _shared(value: Any, redact: _SerialRedactor) -> Any:
    """``value`` as it goes into the report or a progress record, which the user
    may share on a public issue. The home directory, which names the user, is shown
    as ``~``: every form of it (``_home_forms``) wherever it appears in a string,
    whatever follows it (a report path, a traceback's file paths, a fault's
    message), and a string that is a whole absolute path, such as the report's own,
    written through ``..``, from ``~`` when its normalised form lies in the home
    directory. Such a path is never resolved through a link: one that doesn't spell
    out the home directory doesn't name the user, so it is shown as typed. Serials
    are blanked last, unless kept, so no step before brings one back."""
    forms = _home_forms()

    def from_home(path: str) -> str | None:
        normal = os.path.normpath(path)
        for form in forms:
            if normal == form or normal.startswith(f"{form}/"):
                return "~" + normal[len(form) :]
        return None

    def mask(item: Any) -> Any:
        if isinstance(item, str):
            if os.path.isabs(item) and "\n" not in item:
                shown = from_home(item)
                if shown is not None:
                    return shown
            for form in forms:
                item = item.replace(form, "~")
            return item
        if isinstance(item, dict):
            return {mask(k): mask(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [mask(v) for v in item]
        return item

    return redact.value(mask(value))


def _write_report(path: Path, report: dict, redact: _SerialRedactor) -> bool:
    try:
        path.write_text(json.dumps(_shared(report, redact), indent=2) + "\n")
    except OSError as error:
        target = report["report_file"]
        reason = error.strerror or type(error).__name__
        _say(f"probe: couldn't write the report to {target}: {reason}", redact)
        return False
    record = {"event": "report_written", "path": report["report_file"]}
    _write_stream(json.dumps(_shared(record, redact)) + "\n", sys.stderr)
    return True


def _print_report(report: dict, redact: _SerialRedactor) -> None:
    _write_stream(json.dumps(_shared(report, redact), indent=2) + "\n", sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
