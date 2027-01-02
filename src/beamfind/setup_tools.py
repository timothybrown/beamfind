"""Setup tools for the bench file.

- **bench_scan** (PASSIVE) lists USBTMC instruments from sysfs alone and matches
  them to loaded drivers and the bench file. For each it says what bench_identify would
  do, by that tool's own checks (``_may_be_asked``, ``_not_asked_again``) and in its
  words, and gives a request for support for one that Beamfind can't use. bench_status
  names those that could be added (``found_not_set_up``). It also lists USB-serial cables
  (``ttyUSB*``, ``ttyACM*`` with a USB device above them) from sysfs, with each
  node's group and whether the service's user can open it (``os.access``), and
  never opens one: what is at a cable's far end can't be told without sending it
  something.
- **bench_identify** (CONFIGURE) asks USBTMC instruments that aren't in the bench file
  who they are, and changes nothing else. ``_ask`` is the only caller of
  ``first_contact``: it decides whether a device may be asked, holds the device's lock
  (``DeviceLocks``), finds its node again, and keeps the record of what was asked
  (``SetupRecord``), under which one that gave no full answer isn't asked again, and one
  that did is answered for from the record until it's plugged in again.
- **bench_identify_port** (ENERGIZE, marked, and never under an arming grant) asks what's
  on one serial port, through the same ``_ask``. The user approves the cable, the driver,
  every line setting, what is sent and what opening the port does, and a call that
  differs in any of them opens nothing (``_OnPort``). With ``link`` the port is an
  AR488's, and the question goes to the instrument behind it (``_OnBoard``). Each call
  asks afresh, whatever is on record, since the instrument at a cable's far end can be
  changed unseen. With ``other_speeds``, one approval covers several baud rates, on one
  opening of the port.
- **bench_identify_network** (ENERGIZE, marked, and never under an arming grant) is in
  ``network_setup``: it asks a network adapter who it is, and listens once to the
  instrument behind it.
- **bench_file_read** (PASSIVE) shows the unit tables Beamfind last loaded or wrote.
- **bench_file_edit** (ENERGIZE, marked: the user approves each call in Claude
  Code's prompt, and an arming grant never covers it) adds, changes or removes one
  unit's table in the bench file through the writer (``BenchFile``). Nothing it
  writes reaches a running unit: the edit waits for a restart
  (``App.waiting_for_restart``), and a unit it removed only reads and turns off
  until then (``App.retiring``). Each edit compares ``before`` with the file's
  values as loaded, under the writer's lock, journals a ``bench_edit`` intent, and
  records its outcome; a refusal writes nothing and journals nothing.
- **An addition of a USB instrument is checked against the instrument**
  (``_check_against_instrument``) once it has passed every other check and before
  anything is journaled: the entry's own driver takes the ``*IDN?`` reply on record, as
  the connection after the restart would. One that hasn't answered since it was plugged
  in is asked once, through ``_ask``. That happens between two runs of the edit's steps,
  with neither the writer nor the setup tools' thread held, and the second run checks
  everything again. One that isn't asked again can't be added, since its worker would
  ask it. A serial instrument's addition, or its move to another port, never opens the
  port: it needs the answer that bench_identify_port got there (``_check_port``). One
  behind a network adapter needs what bench_identify_network heard (``_check_network``).
- **A removal of a unit with outputs** runs as an item on its worker, which reads
  every output off first (``Driver.outputs_not_off``), before anything touches the
  disk, so a stalled disk never holds back a turn-off queued behind it on that
  worker. An output that reads on is refused. Every other edit, and every
  read, runs in the setup tools' own thread (``App.setup_limiter``), never on the
  event loop.
- **One that can't be read can be removed too,** whatever Beamfind did with it: it's gone,
  broken or switched off, or an output never reads off. The call then gives what's known
  of each output (``_unread_words``) in ``without_reading_outputs``, so the user sees it in
  the prompt. ``_retire_unread`` compares it again just before the rename. Only a newer
  time of an off may differ. Its timers run until the restart, which it doesn't hold up
  (``UnitState.left_unread``).
- **An instrument Beamfind never controlled** may have its instrument serial changed: one
  that was wrong from the start. ``_check_never_controlled`` says when, first and again
  just before the rename, where ``App.retire_if`` settles the race with an identity that
  passes meanwhile. In doubt it refuses.
- **bench_restart** (CONFIGURE) runs ``App.restart`` (``daemon.restart_if_idle``):
  the service stops for systemd to start it again, which loads the bench file, but
  only if the file on disk is the one Beamfind loaded or wrote and the bench is
  idle, its own call aside. It's refused without systemd's socket activation, since
  nothing would start the service again, and while anything keeps the bench busy:
  each reason is listed, and a lease the caller holds is named as bench_release's
  to end. An instrument that can't be reached doesn't by itself keep it busy, and
  the result names it.
- **bench_file_edit with ``restart``** runs the same ``App.restart`` as its last step
  (``_restart_after``), once the entry is written and journaled and nothing of the edit
  is held any more. An edit that failed never gets there. Whatever keeps the bench from
  restarting, a failure in the check included, the edit stands and the call succeeds:
  the result's first words say that it's saved, and an error would invite it again.
"""

import asyncio
import grp
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from functools import cached_property, partial
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

import anyio.from_thread
import anyio.to_thread
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_serializer,
)

from beamfind.approval_text import checked_text_problem
from beamfind.bench_tools import NoArgs, outputs_of, outputs_on
from beamfind.benchfile import (
    NO_BENCH_FILE,
    BenchFileChanged,
    BenchFileRefused,
    RenamedButUnfinished,
    add_unit,
    describe_error,
    drop_unit_field,
    remove_unit,
    set_part,
    set_unit_field,
    set_wiring,
    unit_tables,
)
from beamfind.catalog.model import load_catalog
from beamfind.config import (
    AR488_LINK,
    AR488_LINK_IS,
    BAUD_RATES,
    BEHIND_ADAPTER,
    ENTRY_KINDS,
    LINE_FIELDS,
    NETWORK_FIELDS,
    NOTES,
    RESERVED_UNIT_NAMES,
    SERIAL_FIELDS,
    UNIT_NAME,
    Baud,
    BenchConfig,
    ConfigError,
    DataBits,
    FlowControl,
    GpibLink,
    Kind,
    LimitValue,
    Parity,
    Part,
    StopBits,
    UnitConfig,
    UsbId,
    UsbPort,
    Words,
    ipv4,
    usbgpib_link,
)
from beamfind.effects import Effect
from beamfind.first_contact import (
    NO_ACCESS,
    AnswerRefused,
    FirstContact,
    NoFullAnswer,
    NothingSent,
    Speeds,
    asks_alike,
    first_contact,
    gentlest,
    known_from,
    not_alike,
)
from beamfind.instruments.base import (
    NOT_REPORTED,
    SUPPORT_FORM,
    CallContext,
    Driver,
    Identity,
    ModelRow,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
    check_adapter,
    declared_sequence,
    flow_problem,
    known_by_cable,
    not_this_unit,
)
from beamfind.instruments.loader import load_drivers
from beamfind.journal import Journal, JournalError
from beamfind.leases import LeaseHeld, taken_back_cause
from beamfind.limits import LimitsError
from beamfind.scope.driver import DigitalScope
from beamfind.setup_record import Asked, RecordUnreadable
from beamfind.supply.base import SupplyDriver
from beamfind.transports import ar488
from beamfind.transports.base import DeviceGone, Transport, TransportError
from beamfind.transports.discovery import (
    USBGPIB_IDS,
    DeviceNode,
    DiscoveryError,
    ScannedNode,
    SysfsUsb,
    UsbDevice,
    _usb_device_above,
    check_usbgpib,
    find_serial,
    find_usbtmc,
    list_usbtmc,
    serial_matches,
    serial_on,
    usbgpib_problem,
    usbtmc_on,
    with_vid,
)
from beamfind.transports.open import Ar488, UsbGpib, kind_for, kind_of, kinds_of
from beamfind.transports.serial import OPEN_CLEAR_S, LineSettings
from beamfind.words import listed
from beamfind.workers import (
    TURN_OFF_UNTESTED,
    Authority,
    Cancelled,
    Health,
    Refused,
)

if TYPE_CHECKING:
    from beamfind.app import App
    from beamfind.workers import SequenceContext

log = logging.getLogger(__name__)

EDIT_WAITING = (
    "the bench file has an edit waiting for a restart: call bench_restart when the"
    " bench is idle, then try again"
)
EDIT_RUNNING = (
    "the bench file is being edited now (bench_file_edit): try again once that edit"
    " has finished"
)
EDIT_TOOL = "bench_file_edit"
WRITER_BUSY = (
    "another change to the bench file is under way now: try again once it has finished"
)
_PROMPT_ONLY = (
    "{} needs the user's approval in Claude Code's prompt for each call:"
    " an arming grant never covers it"
)
PROMPT_ONLY = _PROMPT_ONLY.format(EDIT_TOOL)
SERIALS_REFUSAL = (
    "to change an instrument's USB serial or driver, remove it and add it again"
)
CABLE_REFUSAL = "to change an instrument's USB-serial cable, remove it and add it again"
BOARD_REFUSAL = "to change the GPIB address behind {}, remove it and add it again"
LINK_REFUSAL = (
    "Another link leads to another instrument, and this one's outputs and timers go by it."
    " So remove the entry, and add it again with bench_identify_network."
)
ADAPTER_REFUSAL = (
    "to change an instrument's network adapter, remove it and add it again"
)
NOT_ACTIVATED = (
    "this service wasn't started by systemd's socket, so nothing would start it"
    " again: run beamfind restart on the lab machine"
)
RESTART_NEXT = (
    "Beamfind is restarting to load the bench file. Claude Code reconnects"
    " automatically within seconds. Check bench_status, then ask the user to type /mcp,"
    " pick beamfind and choose Reconnect to see a new instrument's tools."
)
LEFT_UNREAD = "Its outputs weren't read, so they may be on: look at the instrument."
CHECK_FAILED = "the check before the restart failed (the service log says why)"
# The real seconds a removal's item may take: a read of the unit, then the check,
# which builds the whole service over the edited file.
EDIT_DEADLINE_S = 60.0
LIMITS_UNAVAILABLE = "Until then the limits tools are unavailable."
# How an edit that doesn't restart ends its ``next``.
NOTES_COUNT = "These notes count from now on"
NO_RESTART = "so there's nothing to restart for."
DATES_REFUSAL = (
    "Beamfind writes wiring_dates itself. Correct or confirm a note with bench_wiring."
)
TO_APPLY = f" Call bench_restart when the bench is idle. {LIMITS_UNAVAILABLE}"
# A unit's fields, in the order its table and the changes list them.
_FIELDS = (
    "driver",
    "usb_vid",
    "usb_pid",
    "usb_serial",
    "usb_port",
    *NETWORK_FIELDS,
    "instrument_serial",
    "baud",
    "data_bits",
    "parity",
    "stop_bits",
    "flow_control",
    "current_jack",
    "unconfirmed",
    "fixture_revision",
    "timer_default_s",
    "wiring_date",
    "wiring_dates",
    "limits",
    "parts",
    "wiring",
)
_TABLES = ("limits", "parts", "wiring", "wiring_dates")
_IDENTITY = ("driver", "usb_serial")
# Changing the cable's IDs requires removal. Moving it to another port or
# changing the line settings takes effect at the next restart.
_CABLE = ("usb_vid", "usb_pid")
_TO_ADD = ("driver", "usb_serial", "instrument_serial", "wiring_date", "wiring")
# The effects, by name, of a journaled operation that surely energizes nothing. One
# that is DESTRUCTIVE may: that class is the stricter of the two.
_NOT_ENERGIZING = (Effect.PASSIVE.name, Effect.CONFIGURE.name)
_ABSENT = object()
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def removed_refusal(unit: str, *, outputs: bool = True, removed: bool = True) -> str:
    """Why an energizing commit on ``unit``, ``removed`` from the bench file or given
    another entry there, is refused (``App.authorize``); turning off is named only for
    a unit with ``outputs``."""
    what = "been removed from" if removed else "another entry in"
    return f"{unit} has {what} the bench file. {_still_usable(outputs)}"


def _still_usable(outputs: bool) -> str:
    """What a removed instrument can still do until the restart."""
    if outputs:
        return (
            "Until Beamfind restarts, you can still check its status and turn its"
            " outputs off."
        )
    return "Until Beamfind restarts, you can still check its status."


def _one_line(text: str) -> str:
    if not text.isprintable():
        raise ValueError("give one line of printable text")
    return text


# bench_scan

NOT_SEARCHED = (
    "bench_scan doesn't search the network. For an instrument on it, or behind an adapter,"
    " call bench_identify_network with the address that the user gives."
)


@dataclass(frozen=True)
class ScannedDevice(ScannedNode):
    driver: str | None
    models: list[str]
    unit: str | None
    can_open: bool | None  # as a serial port's
    can_be_asked: bool  # by bench_identify, now
    note: str  # what bench_identify would do, or why it wouldn't ask
    support_request: str | None  # ready to send, for one Beamfind can't use


class CableToAsk(ToolInput):
    """A USB-serial cable as bench_scan gives it. bench_identify_port refuses it once any
    of this has changed, so the prompt names the cable that is opened. Its name comes
    last, where a small window shows it: it's what tells a user that this is something
    else, such as a microcontroller board."""

    vid: UsbId
    pid: UsbId
    usb_serial: Annotated[StrictStr, AfterValidator(_one_line)] | None = Field(
        description="The cable's USB serial number, or null if it reports none"
    )
    usb_path: UsbPort
    devnum: StrictInt = Field(ge=1, description="It changes when it's plugged in again")
    name: StrictStr = Field(description="What the cable calls itself over USB")


@dataclass(frozen=True)
class ScannedSerialPort:
    """A USB-serial cable's node, from sysfs alone: nothing is sent to it, and it is
    never opened, so what is at its far end is unknown."""

    node: str
    usb_path: str
    vid: str
    pid: str
    manufacturer: str  # the cable's names over USB, not the instrument's
    product: str
    usb_serial: str | None  # None when the cable reports none
    group: str | None  # the node's group; None if the node can't be read
    can_open: bool | None  # read and write access, unknown if stat failed
    unit: str | None  # the bench file's unit with this cable, if any
    notes: list[str]
    cable: CableToAsk | None  # for bench_identify_port; None if it can't be named


# What bench_identify says of an instrument that nobody has confirmed, and what a new
# entry without the line is refused with, after naming the model and firmware
# (``_ask_about_manual``).
ASK_ABOUT_MANUAL = (
    "Ask the user whether they accept that. Only if they do, give `unconfirmed = true`"
    " in after. The line stays, and covers a later firmware that nobody has confirmed"
    " too."
)
# The one offer of a bench test, with the add, so that nothing has to remember it.
BENCH_TEST_OFFER = (
    "Nobody has confirmed this model and firmware yet. Offer the user a bench test, once:"
    " 10 to 15 minutes for the short version{}. A report of it is what gets them confirmed"
    " for everybody. If they say no, don't ask again. On a yes, tell them to type"
    " `/mcp__beamfind__bench_test {}` once setup is done, in the fresh conversation."
)


def _absent(value: object) -> bool:
    return value is None


# By driver and maker, "8500, 8502".
Models = dict[str, dict[str, str]]


class SupportedModels(BaseModel):
    """The models that one kind of link reaches with the same words in setup's prompts.
    Drivers share a row, since the whole answer has to fit into what Claude sees of it."""

    connects_by: str = Field(
        description="USB, serial cable or network. For one with link, sends names it"
    )
    models: Models = Field(description="By driver, and there by maker")
    sends: str | None = Field(
        None,
        exclude_if=_absent,
        description="Copy it into sends in bench_identify_port, or for one on the network"
        " in bench_identify_network",
    )
    note: str | None = Field(
        None, exclude_if=_absent, description="Copy it into note in the same call"
    )
    speeds: tuple[int, ...] | None = Field(
        None,
        exclude_if=_absent,
        description="The baud rates in its menu, the factory's first",
    )
    sends_with_other_speeds: str | None = Field(
        None,
        exclude_if=_absent,
        description="What sends is in bench_identify_port with other_speeds",
    )


class ScanResult(ToolResult):
    devices: list[ScannedDevice]
    serial_ports: list[ScannedSerialPort] = Field(default_factory=list)
    supported: list[SupportedModels] = Field(
        default_factory=list, description="The models Beamfind can use, by link"
    )
    tried: Models = Field(
        default_factory=dict,
        description="The models whose commands were tried on a real one of their family,"
        " with the firmware if that's all that is confirmed. Any other's come from its"
        " manual, and nobody has tried one",
    )
    bench_file: str = Field("", description="What state the bench file is in")

    def summary(self) -> str:
        count = len(self.devices)
        ports = len(self.serial_ports)
        if not count and not ports:
            return " ".join(self.notes)
        parts = [f"Found {count} USB instrument{'s' if count != 1 else ''}."]
        if ports:
            parts.append(
                f"Found {ports} USB-serial port{'s' if ports != 1 else ''}."
                " Beamfind opened no ports. For serial ports, it can match only the cable."
                " Check which instrument is connected to each cable."
            )
        units = [d.unit for d in [*self.devices, *self.serial_ports] if d.unit]
        if units:
            parts.append(f"USB details matched {', '.join(units)} in the bench file.")
        else:
            parts.append("No bench file entries matched.")
        advice = NO_ACCESS  # once in full
        for device in self.devices:
            if device.unit is None or device.can_open is False:
                named = _usb_name(device, device.models)
                note = device.note.replace(NO_ACCESS, advice)
                parts.append(f"{named} (USB path {device.usb_path}): {note}")
                if advice in note:
                    advice = "Beamfind isn't allowed to open this one yet either."
            if device.support_request is not None:
                parts.append(
                    "Its support_request is ready. The user can check it for serial"
                    " numbers and send it."
                )
        parts.append(self.bench_file)
        return " ".join(filter(None, parts))


def _claimed_by(app: App, vid: str, pid: str) -> dict[str, type[Driver]]:
    """The loaded drivers that list a USB device's IDs, by each name they go by."""
    return {
        name: cls
        for name, cls in app.driver_classes.items()
        if f"{vid}:{pid}".lower() in cls.usb_ids()
    }


def _scanned_device(app: App, node: ScannedNode) -> ScannedDevice:
    drivers = _claimed_by(app, node.vid, node.pid)
    _, can_open = _node_access(DEV_ROOT / Path(node.node).name)
    problem = said = before = None
    device = _usb_device(node)
    if device is None:
        problem = "Beamfind couldn't read its USB details. Call bench_scan again."
    else:
        try:
            asked_through = _may_be_asked(app, device)
            said = _not_asked_again(app, device)
            before = _said_before(app, device, asked_through)
            if not asks_alike(asked_through):
                problem = not_alike(asked_through)
        except NothingSent as e:
            problem = e.what
    if said is not None:
        problem = _BEFORE[said.outcome]
    found = problem  # what's known without asking
    if before is not None:
        when = f"It said who it is {_when(app, before[1])}."
        found = f"{when} bench_identify gives that again and sends it nothing."
    about = [found or "bench_identify can ask it who it is."]
    adapter = (node.vid, node.pid) == USBGPIB_IDS
    if (drivers or adapter) and can_open is False:
        about = [found, NO_ACCESS] if found else [NO_ACCESS]
    elif drivers and can_open is None:
        trying = found or "bench_identify can try to ask it who it is."
        about = [trying, _no_access(Path(node.node), None)]
    known = (cls.named_ids for cls in dict.fromkeys(app.driver_classes.values()))
    ids = f"{node.vid}:{node.pid}".lower()
    about += [named[ids] for named in known if ids in named]
    scanned = partial(
        ScannedDevice,
        **asdict(node),
        can_open=can_open,
        can_be_asked=can_open is not False
        and (problem is None or adapter and problem == _adapter_note(node.usb_serial))
        and not (adapter and usbgpib_problem(node.usb_serial)),
        note=" ".join(about),
    )
    if not drivers:
        request = None if device is None or adapter else _support_request(node)
        unit = _entry_for(app, app.file_config, device) if device and adapter else None
        return scanned(driver=None, models=[], unit=unit, support_request=request)

    # A drop-in can share USB IDs with a built-in driver.
    driver = next(iter(drivers))
    unit = None
    for entry in app.file_config.units.values():
        if entry.driver in drivers and serial_matches(
            node.usb_serial or None, entry.usb_serial
        ):
            driver = entry.driver
            unit = entry.name
            break
    # Two makes' or two kinds' drivers can list the same IDs, and only its answer tells.
    claim = dict.fromkeys(drivers.values()) if unit is None else (drivers[driver],)
    rows = (row for cls in claim for row in cls.rows_for_pid(node.pid))
    models = list(dict.fromkeys(row.idn_model for row in rows))
    unusable = said is not None and said.outcome == "not_usable"
    request = _support_request(node, said) if unusable else None
    return scanned(driver=driver, models=models, unit=unit, support_request=request)


def _usb_device(node: ScannedNode) -> UsbDevice | None:
    """The device as setup's checks take it, or None if its details weren't read."""
    if not (node.vid and node.pid) or node.devnum is None:
        return None
    return UsbDevice(node.usb_path, node.vid, node.pid, node.usb_serial, node.devnum)


def _usb_name(node: ScannedNode, models: Sequence[str]) -> str:
    """What the instrument calls itself over USB, on one short line. An AFG2021 gives no
    name, so then it's the ``models`` its USB IDs stand for."""
    if names := _short_name(node.manufacturer, node.product):
        return names
    perhaps = f", perhaps {' or '.join(models[:3])}" if models else ""
    return f"USB instrument {node.vid}:{node.pid}{perhaps}"


def _short_name(*names: str) -> str:
    text = _printable(" ".join(filter(None, names)))
    return text if len(text) <= 40 else f"{text[:39]}…"


def _printable(text: str) -> str:
    return "".join(c for c in text if c.isprintable())


def _support_request(node: ScannedNode, said: Asked | None = None) -> str:
    """The support form's answers, for an instrument that no driver lists or whose answer
    can't be used (``said``). Only its USB IDs and names go in, and the maker, model and
    firmware on record. A USB name can hold the USB serial number, so that's taken out."""

    def public(*fields: str | None) -> str:
        text = _printable(", ".join(field for field in fields if field))
        serial = node.usb_serial
        # A shorter one could be part of any name.
        if len(serial) > 3:
            text = re.sub(re.escape(serial), "", text, flags=re.IGNORECASE)
        return text.strip()

    names = public(node.manufacturer, node.product) or "none"
    lines = [
        "Maker and model on its front panel: (please fill in)",
        f"USB vendor and product IDs: {node.vid}:{node.pid}",
        f"Manufacturer and product names reported over USB: {names}",
        "How does it connect? USB test and measurement standard (USBTMC)",
    ]
    if said is not None and said.model:
        answer = public(said.maker, said.model, said.firmware)
        lines.append(f"Maker, model and firmware in its *IDN? reply: {answer}")
    return "\n".join(
        [f"Please support this instrument. Send this at {SUPPORT_FORM}", *lines]
    )


def _on_usb(app: App, nodes: Sequence[ScannedNode]) -> dict[str, bool]:
    """Whether each of the bench file's USBTMC instruments is among ``nodes``, matched as
    its opener does. One behind a cable or an adapter of its own isn't named."""
    there = {}
    for name, worker in app.workers.items():
        cls = type(app.drivers[name])
        if kind_of(worker.unit, cls) != "usbtmc" or cls.vid is None:
            continue
        ids = {with_vid(cls.vid, pid) for pid in (*cls.pids(), *cls.other_ids)}
        there[name] = any(
            with_vid(node.vid, node.pid) in ids
            # One whose serial number wasn't read may be it.
            and serial_matches(node.usb_serial or None, worker.unit.usb_serial)
            or not node.usb_serial
            for node in nodes
        )
    return there


def on_usb(app: App) -> dict[str, bool]:
    """``_on_usb`` for what's there now, or nothing if that can't be told. It reads sysfs."""
    if app.scan_root is None:
        return {}
    notes: list[str] = []
    nodes = list_usbtmc(app.scan_root, notes=notes)
    skipped = any(note.startswith("Skipped ") for note in notes)
    return {} if skipped else _on_usb(app, nodes)


def found_not_set_up(app: App, on_usb: dict[str, bool] | None = None) -> str | None:
    """bench_status's line on the instruments plugged in by USB that setup could add:
    those ``_may_be_asked`` lets through. It reads sysfs and nothing else, so it names
    one that isn't asked again too. If all of them could be read, ``on_usb`` says which
    of the bench file's own are there (``_on_usb``)."""
    if app.scan_root is None:
        return None
    found = []
    notes: list[str] = []
    nodes = list_usbtmc(app.scan_root, notes=notes)
    unread = sum(note.startswith("Skipped ") for note in notes)
    for node in nodes:
        device = _usb_device(node)
        if device is None:
            unread += 1
            continue
        try:
            drivers = _may_be_asked(app, device)
        except NothingSent:
            continue
        models = [
            row.idn_model for cls in drivers for row in cls.rows_for_pid(node.pid)
        ]
        found.append(f"{_usb_name(node, models)} (USB path {node.usb_path})")
    if on_usb is not None and not unread:
        on_usb |= _on_usb(app, nodes)
    parts = []
    if found:
        more = [f"{len(found) - 3} more"] if len(found) > 3 else []
        parts.append(
            f"Found, not set up: {', '.join([*found[:3], *more])}. Ask Claude to set up"
            " the bench to see what Beamfind can use."
        )
    if unread:
        parts.append(
            f"Beamfind couldn't read the USB details of {unread}"
            f" instrument{'s' if unread != 1 else ''}."
        )
    return " ".join(parts) or None


def _by_maker(rows: Iterable[ModelRow], *, tried: bool = False) -> dict[str, str]:
    makers: dict[str, list[str]] = {}
    for row in rows:
        on = ", ".join(sorted(row.bench_checked - {NOT_REPORTED}))
        said = f" (on {on})" if tried and row.from_manual and on else ""
        makers.setdefault(row.idn_maker, []).append(row.idn_model + said)
    return {maker: ", ".join(models) for maker, models in makers.items()}


def _supported(app: App) -> tuple[list[SupportedModels], Models]:
    """The models by link and by the driver's name that an entry of theirs takes, since a
    family can have several, and those that were tried."""
    ways: dict[tuple, SupportedModels] = {}
    tried: Models = {}
    for cls in dict.fromkeys(app.driver_classes.values()):
        named: dict[str, list[ModelRow]] = {cls.model: []}
        for row in cls.models:
            if row.supported:
                named.setdefault(_driver_name(cls, row.idn_model), []).append(row)
        for name, rows in named.items():
            real = [row for row in rows if row.bench_checked or not row.from_manual]
            if real:
                tried[name] = _by_maker(real, tried=True)
        for kind in kinds_of(cls):
            for name, rows in named.items():
                way = SupportedModels(
                    connects_by=ENTRY_KINDS[kind].connects_by,
                    models={},
                    speeds=cls.menu_speeds.get(name) if kind == "serial" else None,
                    **(_words_for(cls, name, kind) or {}),
                )
                words = tuple(way.model_dump(exclude={"models"}).items())
                usable = [r for r in rows if kind != "usbtmc" or not r.not_by_usb]
                ways.setdefault(words, way).models[name] = _by_maker(usable)
    return list(ways.values()), tried


def _bench_file_state(app: App) -> str:
    if app.bench_file is None:
        return "Beamfind is running without a bench file."
    if (frozen := app.frozen_notice()) is not None:
        return f"Beamfind can't tell what's in the bench file: {frozen}."
    config, changed = app.bench_file.read_status(lambda: app.file_config)
    names = ", ".join(sorted(config.units))
    parts = [
        f"The bench file lists {names}."
        if names
        else "The bench file lists no instruments yet, so this is a first setup."
    ]
    if changed:
        parts.append(
            "The file on disk isn't the one Beamfind loaded. Leave that for the user to"
            " resolve."
        )
    if waiting := "; ".join(app.waiting_for_restart):
        parts.append(f"Edits are waiting for bench_restart: {waiting}.")
    return " ".join(parts)


# An AR488's line settings, whatever the instrument behind it has.
AR488_LINE = {name: getattr(ar488.LINE, name) for name in LINE_FIELDS}
AR488_LINE_IS = (
    "Its line settings are always 115200 baud, 8 data bits, no parity, 1 stop bit and no"
    " flow control."
)
# Where the serial nodes the scan names are, beside /sys.
DEV_ROOT = Path("/dev")
SERIAL_PORT_NOTE = (
    "Beamfind can't tell what's behind it. bench_scan sends it nothing. Ask"
    " the user which instrument the cable goes to. Use the cable's `vid`, `pid`"
    " and `usb_serial` for `usb_vid`, `usb_pid` and `usb_serial`."
    " For `korad_ka`, copy `usb_path` into `usb_port` in place of `usb_serial`."
    " Choose `dmm4020` for a DMM4020 or `fluke8808a` for an 8808A."
    " If the meter reports `FLUKE, 45`, use `fluke45`, including when it is"
    " emulating a Fluke 45."
)
NO_CABLE_SERIAL = "This cable reports no USB serial number."
# When to give the list, and its words with it.
GIVE_SPEEDS = (
    "If the port isn't a /dev/ttyACM one, that row has speeds and the user doesn't know"
    " which one is set, give the first as baud, the rest as other_speeds, and"
    " sends_with_other_speeds as sends."
)
ASK_THE_PORT = (
    "Once the user says what's on it, bench_identify_port can ask it who it is. Copy"
    " `node` into `port`, `cable` as it is, and `sends` and `note` from the row in"
    f" `supported` that lists its model. {GIVE_SPEEDS} If the user says it's an AR488, a"
    " GPIB adapter, ask for the instrument behind it and its GPIB address. Then take the row"
    f" whose `connects_by` is AR488, and give `link`. {AR488_LINE_IS}"
)


def _usb_port_note(app: App) -> str:
    models = sorted(
        {cls.model for cls in app.driver_classes.values() if cls.allow_usb_port}
    )
    if not models:
        return (
            "No loaded driver accepts `usb_port` to find a cable by its `usb_path`."
            " Use a cable with a USB serial number."
        )
    names = ", ".join(f"`{model}`" for model in models)
    return (
        "Ask the user which instrument the cable goes to."
        f" You can use `usb_port` with {names}."
        " To do so, copy `usb_path` into `usb_port`, `vid` into"
        " `usb_vid` and `pid` into `usb_pid`. Keep the cable in that port."
    )


def _usual_ids_note(app: App, vid: str, pid: str) -> str | None:
    """A hint at a family whose usual USB IDs a cable has."""
    for cls in app.driver_classes.values():
        usual = cls.serial_preview_settings or {}
        if (usual.get("usb_vid"), usual.get("usb_pid")) == (vid.lower(), pid.lower()):
            return (
                f"{cls.family_label} {cls.instrument_label}s usually have these USB IDs,"
                " and so do many other devices. Ask the user whether it's one."
            )
    return None


def _serial_port_note(app: App, entry: UnitConfig) -> str:
    """Only use an identity already checked on the matching connection."""
    driver = app.drivers.get(entry.name)
    if driver is None or not _own_aliases(type(driver)) or driver.unit != entry:
        return SERIAL_PORT_NOTE
    worker = app.workers.get(entry.name)
    identity = worker.state.identity if worker is not None else None
    if identity is None:
        return SERIAL_PORT_NOTE
    row = identity.row
    name = _driver_name(type(driver), row.idn_model)
    return (
        f"{entry.name} last reported {row.idn_maker}, {row.idn_model}."
        f' For that identity, use driver = "{name}". bench_scan sends it nothing.'
    )


def _own_aliases(cls: type[Driver]) -> Mapping[str, str]:
    """Its own names, as ``aliases`` are: a subclass doesn't answer to its parent's."""
    return vars(cls).get("aliases_by_model") or {}


def _driver_name(cls: type[Driver], model: str) -> str:
    """The name that ``cls`` goes by in the entry of an instrument of this ``model``."""
    return _own_aliases(cls).get(model, cls.model)


def _is_its_cable(entry: UnitConfig, cable: UsbDevice) -> bool:
    """Whether ``entry``'s connection would look for ``cable``: by its USB IDs, and its
    USB port or serial."""
    ids = (cable.vid.lower(), cable.pid.lower())
    if (entry.usb_vid, entry.usb_pid) != ids:
        return False
    if entry.usb_port is not None:
        return entry.usb_port == cable.usb_path
    return serial_matches(cable.serial or None, entry.usb_serial)


def _cable_to_ask(cable: UsbDevice, *names: str) -> CableToAsk | None:
    """``cable`` as bench_identify_port takes it, or None for one it can't: its devnum
    wasn't read (0), or its USB serial isn't one line of printable text."""
    try:
        return CableToAsk(
            name=_short_name(*names) or "no name",
            vid=cable.vid,
            pid=cable.pid,
            usb_serial=cable.serial or None,
            usb_path=cable.usb_path,
            devnum=cable.devnum,
        )
    except ValidationError:
        return None


def _ask_the_port_note(app: App, cable: UsbDevice) -> str:
    """What bench_identify_port would do with a cable that the bench file doesn't have,
    by its own check."""
    try:
        _cable_is_free(app, cable)
    except NothingSent as e:
        return e.what
    return ASK_THE_PORT


def _scanned_serial_ports(
    app: App, sysfs_root: Path, dev_root: Path
) -> list[ScannedSerialPort]:
    """The USB-serial nodes in sysfs, each with the USB device above it (the rule
    ``find_serial`` follows), its node's group and access, and the bench file's
    unit with that cable. Reads sysfs and stats each node; opens no node."""
    ttys = sysfs_root / "class" / "tty"
    units = app.file_config.units
    ports = []
    for entry in sorted([*ttys.glob("ttyUSB*"), *ttys.glob("ttyACM*")]):
        try:
            usb_device = _usb_device_above(entry / "device")
        except OSError:
            usb_device = None
        if usb_device is None:
            continue
        vid, pid, serial, devnum, manufacturer, product = (
            _sysfs_text(usb_device / name) or ""
            for name in (
                *("idVendor", "idProduct", "serial", "devnum"),
                *("manufacturer", "product"),
            )
        )
        if not (vid and pid):
            continue
        node = dev_root / entry.name
        number = int(devnum) if devnum.isdecimal() else 0
        cable = UsbDevice(usb_device.name, vid, pid, serial, number)
        unit = next((u.name for u in units.values() if _is_its_cable(u, cable)), None)
        group, can_open = _node_access(node)
        notes = []
        if can_open is not True:
            notes.append(_no_access(node, group))
        to_ask = _cable_to_ask(cable, manufacturer, product)
        if unit is None and to_ask is not None and can_open is not False:
            notes.append(_ask_the_port_note(app, cable))
        ports.append(
            ScannedSerialPort(
                node=str(node),
                usb_path=usb_device.name,
                vid=vid,
                pid=pid,
                manufacturer=manufacturer,
                product=product,
                usb_serial=serial or None,
                group=group,
                can_open=can_open,
                unit=unit,
                notes=notes,
                cable=to_ask,
            )
        )
    # Two ports can share the same cable identifiers.
    matches = Counter(port.unit for port in ports)
    for port in ports:
        if port.unit is not None and units[port.unit].usb_port is not None:
            note = f"The bench file lists this USB port for {port.unit}."
        elif not port.usb_serial:
            note = _usb_port_note(app)
        elif port.unit is not None and matches[port.unit] == 1:
            note = _serial_port_note(app, units[port.unit])
        else:
            note = SERIAL_PORT_NOTE
        port.notes.insert(0, note)
        if not port.usb_serial:
            port.notes.insert(0, NO_CABLE_SERIAL)
        if port.unit is None and (hint := _usual_ids_note(app, port.vid, port.pid)):
            port.notes.append(hint)
    return ports


def _sysfs_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError, UnicodeError:
        return None


def _node_access(node: Path) -> tuple[str | None, bool | None]:
    """The node's group (its name, or its number if it has none) and whether this
    process's user may read and write it, which ``os.access`` checks against the
    user's groups, so the uucp of Arch and the dialout of Debian, Ubuntu and Fedora
    both work. Neither opens it."""
    try:
        gid = os.stat(node).st_gid
    except OSError:
        return None, None
    try:
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = str(gid)
    return group, os.access(node, os.R_OK | os.W_OK)


def _no_access(node: Path, group: str | None) -> str:
    if group is None:
        return f"Beamfind couldn't read {node}, so it can't tell who may open it."
    return (
        f"The service's user can't open {node}: it needs the port's group, {group}."
        " Add the user to it, then reboot, or log out fully if lingering is off. Or have"
        " the user run `~/.local/bin/beamfind doctor` on the lab machine, which says"
        " what to paste."
    )


def _scan(app: App) -> ScanResult:
    supported, tried = _supported(app)
    result = partial(
        ScanResult,
        supported=supported,
        tried=tried,
        bench_file=_bench_file_state(app),
    )
    if app.scan_root is None:
        return result(
            devices=[],
            notes=[
                "Beamfind is running a simulation, so there are no real USB instruments to list."
            ],
        )
    notes = []
    nodes = list_usbtmc(app.scan_root, notes=notes)
    devices = [_scanned_device(app, node) for node in nodes]
    ports = _scanned_serial_ports(app, app.scan_root, DEV_ROOT)
    scan = result(devices=devices, serial_ports=ports, notes=notes)
    # USB-serial cables say nothing about usbtmc, so they never stand in for a USB
    # instrument here.
    if not devices:
        scan.notes.append(
            "No USB instruments were found. Check that each instrument is on and"
            " plugged in by USB. If one is still missing, the lab machine's USB"
            " instrument driver (usbtmc) may not be loaded."
        )
    scan.notes.append(NOT_SEARCHED)
    return scan


async def _bench_scan(call: CallContext, args: NoArgs) -> ScanResult:
    return await anyio.to_thread.run_sync(
        _scan, call.app, limiter=call.app.setup_limiter
    )


# bench_identify and bench_identify_port

REPLUG = (
    "Beamfind won't ask it again yet. Have the user unplug its USB cable and plug it in"
    " again. That's enough, and it leaves the outputs alone. Then call bench_scan and ask"
    " again."
)
IF_SILENT = (
    f"{REPLUG} If it's silent again, stop. Have the user check in the instrument's menu"
    " that USB is its remote interface, and that no other program is using it."
)
# Why one isn't asked again, by the outcome on record. A result that couldn't be written
# leaves "asking" too, without a stop.
_BEFORE = {
    "asking": (
        "Beamfind stopped while it was asking this one, or couldn't record the result, so"
        f" it can't tell whether the question finished. {IF_SILENT}"
    ),
    "unanswered": f"It gave no full answer when it was asked. {IF_SILENT}",
    "not_usable": (
        "It answered before, and Beamfind can't use the answer. Each question can leave"
        f" another error in an instrument. {REPLUG}"
    ),
}


class DeviceToAsk(ToolInput):
    driver: StrictStr | None = Field(
        None,
        description="Only for a UsbGpib: the driver for the instrument that the user says"
        " is behind it, such as hp3488a",
    )
    usb_path: UsbPort = Field(description="The instrument's usb_path in bench_scan")
    devnum: StrictInt = Field(
        ge=1,
        description="Its devnum in the same scan, which changes when it's replugged",
    )


class IdentifyArgs(ToolInput):
    devices: list[DeviceToAsk] = Field(
        min_length=1, max_length=16, description="The USB instruments to ask"
    )

    @field_validator("devices")
    @classmethod
    def _each_once(cls, devices: list[DeviceToAsk]) -> list[DeviceToAsk]:
        if len({device.usb_path for device in devices}) != len(devices):
            raise ValueError("name each instrument once")
        return devices


_FROM_THE_MENU = (
    "As in the instrument's own menu, or the factory's if the user doesn't know it"
)


# The arguments' order is the prompt's. A long prompt opens at its end, so what matters
# most comes last (tried in an 80 by 24 terminal).
class IdentifyPortArgs(ToolInput):
    note: StrictStr = Field(
        description="What opening the port does, in Beamfind's words: copy note from the"
        " row that lists the instrument's model in bench_scan's supported list"
    )
    sends: StrictStr = Field(
        description="All that is sent, in Beamfind's words: copy sends from the same row,"
        " or sends_with_other_speeds if you give other_speeds"
    )
    cable: CableToAsk = Field(
        description="Copy cable from the port's row in bench_scan's serial_ports"
    )
    flow_control: FlowControl = Field(description=_FROM_THE_MENU)
    stop_bits: StopBits = Field(description=_FROM_THE_MENU)
    parity: Parity = Field(description=_FROM_THE_MENU)
    data_bits: DataBits = Field(description=_FROM_THE_MENU)
    other_speeds: list[Baud] = Field(
        default_factory=list,
        max_length=len(BAUD_RATES),
        description="The baud rates to try after baud, in order, from speeds in the"
        " same row, for a user who doesn't know which is set",
    )
    link: GpibLink | None = Field(
        None,
        description="Only for an instrument behind an AR488: its GPIB address there, such"
        " as gpib0,22",
    )
    baud: Baud = Field(description=f"{_FROM_THE_MENU}. Tried first")
    driver: StrictStr = Field(
        description="The driver for what the user says is on the cable, such as dmm4020"
    )
    port: StrictStr = Field(description="The port's node in the same scan")


class NewEntry(BaseModel):
    """What setup knows of a new instrument's entry."""

    driver: str
    usb_serial: str
    instrument_serial: str


class NewSerialEntry(BaseModel):
    """The same for one on a serial cable, which is found by its USB serial or its USB
    port."""

    driver: str
    usb_vid: str
    usb_pid: str
    usb_serial: str | None = Field(None, exclude_if=lambda serial: serial is None)
    usb_port: str | None = Field(None, exclude_if=lambda port: port is None)
    baud: int
    data_bits: int
    parity: str
    stop_bits: int
    flow_control: str
    instrument_serial: str


class NewBoardEntry(BaseModel):
    """The same for one behind an AR488, which is found by its USB serial or its USB port. The
    instrument's own serial number, if it gives one, isn't checked."""

    driver: str
    usb_vid: str
    usb_pid: str
    usb_serial: str | None = Field(None, exclude_if=lambda serial: serial is None)
    usb_port: str | None = Field(None, exclude_if=lambda port: port is None)
    link: str


class NewAdapterEntry(BaseModel):
    """The same for one behind a UsbGpib."""

    driver: str
    usb_serial: str
    link: str


UNSUPPORTED = "Beamfind doesn't support the {} yet."
COPY_INTO_AFTER = (
    "Copy these into after in bench_file_edit. It also needs what add_also_needs names,"
    " or it's refused."
)


class AskedDevice(BaseModel):
    usb_path: str
    devnum: int
    product: str | None = Field(None, description="Its product name over USB")
    outcome: Literal["identified", "not_usable", "no_answer", "not_asked"]
    reason: str | None = Field(
        None, description="Why it wasn't asked, or wasn't identified"
    )
    maker: str | None = None
    model: str | None = None
    serial: str | None = None
    firmware: str | None = None
    tried_on_a_real_one: bool | None = Field(
        None,
        description="Whether Beamfind was tried on a real one of this model and firmware",
    )
    channels: list[str] = Field(
        default_factory=list,
        description="The model's channels. Ask the user what each is wired to.",
    )
    suggested_name: str | None = None
    add: NewEntry | NewAdapterEntry | None = Field(None, description=COPY_INTO_AFTER)
    add_also_needs: list[str] = Field(
        default_factory=list,
        description="The rest that after needs to add it. Ask the user for each.",
    )
    errors_read_and_removed: list[str] | None = Field(
        None,
        description="Errors that were in its error list. They were there before this"
        " question, and reading them removed them. Null if its list wasn't read.",
    )
    notes: list[str] = Field(default_factory=list)

    def taken_out(self) -> str | None:
        """What reading its error list removed, in words."""
        errors = "; ".join(self.errors_read_and_removed or ())
        if not errors:
            return None
        return (
            f"Beamfind read and removed these from its error list: {errors}. They"
            " were there before this question."
        )

    def where(self) -> str:
        product = f" ({self.product})" if self.product else ""
        return f"USB path {self.usb_path}{product}"

    def line(self) -> str:
        where = self.where()
        if self.outcome != "identified":
            what = " ".join(filter(None, (self.maker, self.model, self.firmware)))
            named = f" It says it's {what!r}." if what else ""
            head = f"{where}: {self.outcome.replace('_', ' ')}.{named} {self.reason}"
        else:
            tried = "" if self.tried_on_a_real_one else "not yet "
            head = (
                f"{where}: {self.maker} {self.model},"
                f" {f'serial {self.serial}' if self.serial else 'no serial number'},"
                f" firmware {self.firmware}, {tried}tried on a real one."
            )
        parts = [*filter(None, (head, self.taken_out())), *self.notes]
        if self.add is not None:
            check = "compare the serial number with the instrument's label or menus"
            if self.serial is None:
                check = (
                    "compare the model with its front, and check that this is its cable"
                )
            parts.append(
                f"To add it, first have the user {check}. If they differ, stop. Then ask for its"
                f" {', '.join(self.add_also_needs)}, and put them in after beside the"
                " values in add."
            )
        return " ".join(parts)


class AskedPort(AskedDevice):
    port: str
    product: str | None = Field(None, description="The cable's product name over USB")
    add: NewSerialEntry | NewBoardEntry | None = Field(
        None, description=COPY_INTO_AFTER
    )

    def where(self) -> str:
        return f"{self.port}, {super().where()}"


class IdentifyPortResult(ToolResult):
    asked: AskedPort

    def summary(self) -> str:
        return self.asked.line()


class IdentifyResult(ToolResult):
    devices: list[AskedDevice]

    def summary(self) -> str:
        return "\n".join(device.line() for device in self.devices)


@dataclass(frozen=True)
class _OnUsb:
    """How ``_ask`` finds a USB instrument, and what to say of one. ``named`` means the
    device with its USB path and devnum, or, for an addition, the very device that it
    found."""

    app: App
    named: DeviceToAsk | UsbDevice

    answer: ClassVar = AskedDevice
    line: ClassVar[None] = None  # no line settings: its answer on record stands for it
    link: ClassVar[None] = None
    via: ClassVar[None] = None
    settings: ClassVar[None] = None
    speeds: ClassVar[None] = None
    reports_no_serial: ClassVar = "it reports no USB serial number"
    another: ClassVar = "another instrument"
    if_silent: ClassVar = IF_SILENT
    if_unusable: ClassVar = "bench_scan has a request for support ready to send"
    if_unrecorded: ClassVar = REPLUG

    def find(self) -> tuple[UsbDevice, DeviceNode]:
        return _find_again(self.app.scan_root, self.named, usbtmc_on)

    def may_be_asked(self, device: UsbDevice) -> tuple[type[Driver], ...]:
        return _may_be_asked(self.app, device)

    def entry(self, device: UsbDevice, found: FirstContact) -> NewEntry:
        return NewEntry(
            driver=found.driver.model,
            usb_serial=device.serial,
            instrument_serial=found.identity.serial,
        )

    def look_up(self, driver: type[Driver], entry: NewEntry) -> None:
        """Look for the instrument as ``entry``'s connection would."""
        root = self.app.scan_root
        assert root is not None and driver.vid is not None
        pids = (*driver.pids(), *driver.other_ids)
        find_usbtmc(driver.vid, pids, entry.usb_serial, sysfs_root=root)


@dataclass(frozen=True)
class _OnAdapter(_OnUsb):
    """The same for the instrument behind a UsbGpib, through the driver that the call names.
    It's asked afresh each time, so that a wrong name can be put right."""

    named: DeviceToAsk

    via: ClassVar = UsbGpib()
    another: ClassVar = "another UsbGpib"
    if_silent: ClassVar = (
        "Ask the user whether the instrument is on, whether it's the one that driver is for,"
        " and whether nothing else is on that adapter. Then call bench_identify once more."
    )
    if_unusable: ClassVar = f"the user can ask for support at {SUPPORT_FORM}"
    if_unrecorded: ClassVar = "Call bench_identify again before adding it."

    @cached_property
    def link(self) -> str:
        link = usbgpib_link(self.find()[0].serial)
        assert link is not None
        return link

    @property
    def line(self) -> dict[str, str]:
        return {"link": self.link}

    def find(self) -> tuple[UsbDevice, DeviceNode]:
        device, node = super().find()
        root = self.app.scan_root
        assert root is not None
        if (device.vid, device.pid) != USBGPIB_IDS:
            raise NothingSent("It isn't a UsbGpib, so leave out driver.")
        try:
            check_usbgpib(node, root)
        except TransportError as e:
            raise NothingSent(f"{str(e)[:1].upper()}{str(e)[1:]}.") from e
        return device, node

    def may_be_asked(self, device: UsbDevice) -> tuple[type[Driver], ...]:
        _not_held(self.app, device)
        name = self.named.driver
        assert name is not None
        cls = _loaded(self.app, name)
        if "usbgpib" not in kinds_of(cls):
            raise NothingSent(
                f"The {name} driver can't reach its instrument through a UsbGpib."
            )
        return (cls,)

    def entry(self, device: UsbDevice, found: FirstContact) -> NewAdapterEntry:
        return NewAdapterEntry(
            driver=_driver_name(found.driver, found.identity.row.idn_model),
            usb_serial=device.serial,
            link=self.link,
        )

    def look_up(self, driver: type[Driver], entry: NewAdapterEntry) -> None:
        vid, pid = USBGPIB_IDS
        root = self.app.scan_root
        assert root is not None
        find_usbtmc(vid, (pid,), entry.usb_serial, sysfs_root=root)


def _loaded(app: App, name: str) -> type[Driver]:
    """The driver that a call names."""
    if (cls := app.driver_classes.get(name)) is None:
        raise NothingSent(
            f"Beamfind hasn't loaded a driver {name!r}. bench_scan lists the drivers under"
            " supported. One that was put in place since Beamfind started needs"
            " bench_restart first."
        )
    return cls


@dataclass(frozen=True)
class _OnPort:
    """The same for what's on a serial port, with what the user approved for this call.
    It's asked afresh each time: the cable's far end can be moved to another instrument,
    which its USB side doesn't show."""

    app: App
    args: IdentifyPortArgs

    reports_no_serial: ClassVar = "its cable reports no USB serial number"
    another: ClassVar = "another cable"
    if_unusable: ClassVar = f"the user can ask for support at {SUPPORT_FORM}"
    if_unrecorded: ClassVar = "Call bench_identify_port again before adding it."
    via: ClassVar[Ar488 | None] = None

    @property
    def link(self) -> str | None:
        return self.args.link

    @property
    def answer(self) -> Callable[..., AskedPort]:
        return partial(AskedPort, port=self.args.port)

    @property
    def named(self) -> UsbDevice:
        cable = self.args.cable
        serial = cable.usb_serial or ""
        return UsbDevice(cable.usb_path, cable.vid, cable.pid, serial, cable.devnum)

    @cached_property
    def speeds(self) -> Speeds | None:
        """Those to try, in order, or None for a call that gives one."""
        args = self.args
        return Speeds((args.baud, *args.other_speeds)) if args.other_speeds else None

    @property
    def line(self) -> dict[str, str | int]:
        """As the call gives it, and once one of several speeds has answered, at that
        one."""
        line = {name: getattr(self.args, name) for name in LINE_FIELDS}
        if self.speeds is not None and self.speeds.answered is not None:
            line["baud"] = self.speeds.answered
        return line

    @property
    def fields(self) -> dict[str, Any]:
        """What the driver's ``line_problem`` takes."""
        cable = self.args.cable
        return {"usb_vid": cable.vid, "usb_pid": cable.pid, **self.line}

    @property
    def if_silent(self) -> str:
        cls = self.app.driver_classes[self.args.driver]
        if cls.fixed_line:
            return (
                "Ask the user whether it's switched on, and whether this cable goes to it"
                " and is in firmly at both ends. Then call bench_identify_port once more,"
                " as before. It has no menu for its line settings."
            )
        untried = self.speeds is None and self.args.driver in cls.menu_speeds
        another = 4800 if self.args.baud == 9600 else 9600
        if cls.line_problem({**self.fields, "baud": another}) is None:
            differs = "If one differs, call bench_identify_port again with the menu's."
        else:
            differs = (
                "The driver takes no others than these, so if one differs, have the user"
                " set the instrument to match, and to SCPI if its menu has that. Then"
                " call bench_identify_port again as before."
            )
        return (
            "Ask the user whether it's switched on, whether it's on this cable, and what"
            f" its menu gives for the baud rate and the other line settings. {differs}"
            " If nothing differs, have the user close its menu, since an open one can keep"
            " it from answering, and ask it again."
            + (" Try several speeds only through other_speeds." if untried else "")
        )

    @property
    def settings(self) -> LineSettings:
        framing = self.app.driver_classes[self.args.driver].line_framing
        assert framing is not None
        return LineSettings(**self.line, framing=framing)

    def find(self) -> tuple[UsbDevice, DeviceNode]:
        root, args = self.app.scan_root, self.args
        assert root is not None
        node_of = partial(serial_on, dev_root=DEV_ROOT)
        device, node = _find_again(root, self.named, node_of)
        if str(node.path) != args.port:
            raise NothingSent(
                f"The cable at USB path {device.usb_path} is on {node.path} now, not"
                f" {args.port}. Call bench_scan again."
            )
        directory = root / "bus" / "usb" / "devices" / device.usb_path
        names = [_sysfs_text(directory / n) or "" for n in ("manufacturer", "product")]
        if _cable_to_ask(device, *names) != args.cable:
            raise NothingSent(
                f"The cable at USB path {device.usb_path} isn't named as the call names"
                " it. Copy cable from bench_scan."
            )
        return device, node

    def may_be_asked(self, device: UsbDevice) -> tuple[type[Driver], ...]:
        """The driver that the call names, or NothingSent with why the port isn't opened.
        Settings that can't work come before the words, so the user gets the real
        reason."""
        args = self.args
        cls = self._named_driver(device)
        kinds = kinds_of(cls)
        if "serial" not in kinds and "ar488" in kinds:
            raise NothingSent(
                f"The {args.driver} driver reaches its instrument through a GPIB adapter."
                " If this port is an AR488, give link too. An adapter on the network is"
                " bench_identify_network's to ask."
            )
        if "serial" not in kinds and "adapter" in kinds:
            raise NothingSent(
                f"The {args.driver} driver reaches its instrument through a network"
                " adapter. Ask it with bench_identify_network."
            )
        if "serial" not in kinds:
            raise NothingSent(
                f"The {args.driver} driver reaches its instrument by USB, not through a"
                " serial port. Ask it with bench_identify."
            )
        words = _port_words(cls, args.driver)
        if words is None:
            raise NothingSent(
                f"{not_alike([cls])} bench_file_edit adds it without that check."
            )
        if not (device.serial or cls.allow_usb_port):
            raise NothingSent(
                f"It couldn't be added: {self.reports_no_serial}, which the bench file"
                f" needs to find a {cls.instrument_label} with the {args.driver} driver."
                " It takes a cable that has one."
            )
        problem = flow_problem(cls, args.flow_control) or cls.line_problem(self.fields)
        if problem is None and self.speeds is not None:
            problem = _speeds_problem(cls, args, self.speeds.approved)
        if problem is not None:
            raise NothingSent(f"{problem[:1].upper()}{problem[1:].rstrip('.')}.")
        kind = "sends" if self.speeds is None else "sends_with_other_speeds"
        self._in_our_words(words[kind], words["note"])
        return (cls,)

    def _named_driver(self, device: UsbDevice) -> type[Driver]:
        """The driver that the call names, once the cable is known to be free."""
        _cable_is_free(self.app, device)
        return _loaded(self.app, self.args.driver)

    def _in_our_words(self, sends: str, note: str) -> None:
        if (self.args.sends, self.args.note) != (sends, note):
            raise NothingSent(
                "sends and note must be Beamfind's own words, which tell the user what"
                f" they approve. For {self.args.driver}, sends is {sends!r} and note"
                f" is {note!r}."
            )

    def entry(self, device: UsbDevice, found: FirstContact) -> NewSerialEntry:
        """It names the cable by its USB port if the cable has no serial, or if that number
        can be the same on another one of its kind."""
        driver = found.driver
        by_port = driver.allow_usb_port and (
            not device.serial or driver.known_by_its_cable
        )
        return NewSerialEntry(
            driver=_driver_name(found.driver, found.identity.row.idn_model),
            usb_vid=device.vid,
            usb_pid=device.pid,
            usb_serial=None if by_port else device.serial,
            usb_port=device.usb_path if by_port else None,
            **self.line,
            instrument_serial=found.identity.serial,
        )

    def look_up(self, driver: type[Driver], entry: NewSerialEntry) -> None:
        root = self.app.scan_root
        assert root is not None
        find_serial(
            entry.usb_vid,
            entry.usb_pid,
            entry.usb_serial,
            usb_port=entry.usb_port,
            sysfs_root=root,
        )


class _OnBoard(_OnPort):
    """The same for the instrument behind an AR488 on that port."""

    via: ClassVar = Ar488()
    another: ClassVar = "another board"
    if_silent: ClassVar = (
        "Ask the user whether the instrument is on, whether its GPIB address is the one in"
        " link, and whether nothing else is on that adapter. If the board didn't answer,"
        " ask whether it's an AR488 with firmware 0.53.20 or later, and close other"
        " programs that use its port. Then call bench_identify_port once more."
    )

    @property
    def line(self) -> dict[str, str | int]:
        assert self.link is not None
        return {**super().line, "link": self.link}

    def may_be_asked(self, device: UsbDevice) -> tuple[type[Driver], ...]:
        cls, name = self._named_driver(device), self.args.driver
        words = ar488_words(cls)
        if words is None:
            raise NothingSent(
                f"The {name} driver can't reach its instrument through an AR488. Leave out"
                " link for a cable that goes to the instrument itself."
            )
        if self.args.other_speeds or self.line != {**AR488_LINE, "link": self.link}:
            raise NothingSent(f"{AR488_LINE_IS} Give those, and no other_speeds.")
        if not AR488_LINK.fullmatch(self.link or ""):
            raise NothingSent(f"{AR488_LINK_IS.capitalize()}, not {self.link}.")
        self._in_our_words(words["sends"], words["note"])
        return (cls,)

    def entry(self, device: UsbDevice, found: FirstContact) -> NewBoardEntry:
        assert self.link is not None
        return NewBoardEntry(
            driver=_driver_name(found.driver, found.identity.row.idn_model),
            usb_vid=device.vid,
            usb_pid=device.pid,
            usb_serial=device.serial or None,
            usb_port=None if device.serial else device.usb_path,
            link=self.link,
        )


def _cable_is_free(app: App, cable: UsbDevice) -> None:
    """NothingSent, with why, for one that Beamfind has, or that is a USB instrument: that
    is bench_identify's to ask, which never asks a silent one again."""
    _not_held(app, cable)
    if _loaded_for(app, cable):
        raise NothingSent(
            "It's a USB instrument that Beamfind has a driver for, not a cable. Ask it"
            " with bench_identify."
        )


def _speeds_problem(
    cls: type[Driver], args: IdentifyPortArgs, approved: tuple[int, ...]
) -> str | None:
    """Why these speeds can't be tried on one approval, or None."""
    listed = cls.menu_speeds.get(args.driver)
    if listed is None:
        return f"the {args.driver} driver has no list of speeds: leave out other_speeds"
    if others := [str(speed) for speed in approved if speed not in listed]:
        return (
            f"the menu for {args.driver} has {', '.join(map(str, listed))}, not"
            f" {', '.join(others)}"
        )
    if len(set(approved)) != len(approved):
        return "give each speed once, and leave baud's own out of other_speeds"
    if Path(args.port).name.startswith("ttyACM"):
        return (
            f"{args.port} is a USB port that ignores the speed, so one try says it all:"
            " leave out other_speeds"
        )
    return None


def _port_words(cls: type[Driver], driver: str) -> dict[str, str] | None:
    """``sends`` and ``note`` in a prompt to open a serial port through ``cls`` by its name
    ``driver``, made from what it declares, or None if setup can't ask through it.
    One whose menu has several speeds has a ``sends_with_other_speeds`` too."""
    sequence, framing = declared_sequence(cls), cls.line_framing
    if sequence is None or framing is None:
        return None
    asks = f"{sequence.question} {'twice' if sequence.twice else 'once'}"
    if sequence.in_words:
        asks += f", {sequence.in_words}"
    if sequence.again_after:
        asks += ", and once more only if another message garbles the reply"
    if sequence.remote is not None:
        remote = load_catalog(cls.catalog_path()).entry(sequence.remote).set.wire
        asks += (
            f". If no whole reply comes, {remote}, which puts it in remote and changes no"
            f" output, and {sequence.question} once more"
        )
    elif sequence.again_if_silent:
        asks += ", and once more only if no whole reply comes"
    if sequence.error_list is not None:
        asks += ". Then it reads the instrument's error list, which empties it"
    sends = f"{asks}. Nothing else."
    if (byte := framing.clear_byte) is not None:
        name = "Ctrl-C" if byte == b"\x03" else f"The byte 0x{byte.hex()}"
        answered = "If that's answered, " if framing.prompts else "Then "
        sends = f"{name}. {answered}{sends}"
    if framing.lower_dtr_rts:
        note = (
            "Beamfind lowers DTR and RTS on this port. They may pulse as it opens, which"
            " resets some boards."
        )
    else:
        note = "Opening this port raises DTR and RTS, which resets some boards."
    words = {"sends": sends, "note": note}
    if listed := cls.menu_speeds.get(driver):  # which needs a clear byte (check_driver)
        words["sends_with_other_speeds"] = (
            f"{name} once at each speed, in this order: baud, then other_speeds. A"
            f" {cls.instrument_label} set to another speed gets it as noise. No speed is"
            f" tried after the first that's answered, which gets {asks}. Nothing else. It"
            f" can take about {OPEN_CLEAR_S:g} s for each speed, and 2 s for *IDN?."
            f" {listed[0]} 8N1 is the factory setting, not read from the menu."
        )
    return words


def _words_for(cls: type[Driver], driver: str, kind: Kind) -> dict[str, str] | None:
    """What the user approves before setup contacts one over this kind of link. None for
    USB, which asks nobody."""
    if kind == "serial":
        return _port_words(cls, driver)
    if kind == "ar488":
        return ar488_words(cls)
    return None if kind == "usbtmc" else network_words(cls, kind)


def ar488_words(cls: type[Driver]) -> dict[str, str] | None:
    """The same in a prompt to contact an instrument behind an AR488, or None if ``cls`` has no
    such link or setup can't ask through it."""
    if "ar488" not in kinds_of(cls) or declared_sequence(cls) is None:
        return None
    oldest = ".".join(map(str, ar488.OLDEST))
    return {
        "sends": (
            f"{ar488.ASK} to whatever is on this port, up to three times until it answers."
            f" Only if that's an AR488 with firmware {oldest} or later, questions and"
            " settings for the adapter itself, none of which it's told to save, and then"
            f" {cls.identity_question()} once to the instrument at link. Nothing else."
        ),
        "note": (
            "Opening this port restarts many of these boards. That resets the GPIB bus and"
            " ends remote control for a moment, so the instrument may go back to local."
            " Nothing else may be on that adapter."
        ),
    }


def network_words(cls: type[Driver], kind: Kind) -> dict[str, str] | None:
    """The same in a prompt to contact an instrument over a network, by its own port or
    through an adapter, or None if ``cls`` has no such link or setup can't ask by it."""
    asks = declared_sequence(cls) is not None or cls.first_listen is not None
    if kind not in kinds_of(cls) or not asks:
        return None
    if kind == "network":
        panel = " The question can put its panel in remote, which its {} key ends."
        panel = panel.format(key) if (key := cls.local_key) else ""
        return {
            "sends": (
                "*IDN? once, to whatever answers at this address, which should be the"
                " instrument. Nothing else."
            ),
            "note": (
                "Beamfind connects to this address on your network, whatever is there. If"
                f" another program is using the instrument, this can disturb it.{panel}"
            ),
        }
    if (listen := cls.first_listen) is None:
        question = cls.identity_question()
        then = f"{question} goes once to the instrument at link. Nothing else."
    else:
        then = (
            f"Beamfind listens once at link, for up to {listen.wait_s:g} s: the adapter"
            " asks the instrument there to talk. No message goes to that instrument."
        )
    return {
        "sends": (
            "*IDN? once, to whatever answers at this address, which should be the adapter."
            f" If that gives a serial number, {then}"
        ),
        "note": (
            "Beamfind connects to this address on your network, whatever is there. If"
            " another program is using the GPIB bus, this can disturb it or take a reading"
            " meant for it. Another instrument at that GPIB address may note an error."
        ),
    }


def _ask(
    app: App, session: str, asking: _OnUsb | _OnPort, notes: list[str]
) -> tuple[UsbDevice, FirstContact, float | None]:
    """Ask the one device that ``asking`` names who it is. This is the only caller of
    ``first_contact``, so every rule on what setup may send is here. A USB instrument that
    has said so since it was plugged in is sent nothing: its answer comes from the record,
    with the time it gave it. A serial port is always asked afresh, as each call has a yes
    of its own, and any try drops the answer that was on record.

    NothingSent, with why, unless it may be asked (``may_be_asked``): it's neither in the
    bench file nor a worker's, and for USB it isn't one that isn't asked again. ``notes``
    gets what couldn't be recorded. Everything is checked and sent under the device's
    lock, and again just before its port opens and once it's open. The first check is before the lock, so setup
    never takes the lock of an instrument that has an entry or a worker."""
    if app.scan_root is None:
        raise NothingSent(
            "Beamfind is running a simulation, so there's no real instrument to ask."
        )
    usb_path, devnum = asking.named.usb_path, asking.named.devnum
    afresh = asking.line is not None

    def still_wanted() -> None:
        try:
            anyio.from_thread.check_cancelled()
        except asyncio.CancelledError:  # so that what's on record is settled as ever
            raise NothingSent("The call was cancelled.") from None
        if app.draining:
            raise NothingSent("Beamfind is restarting. Ask it again once it's back.")

    asking.may_be_asked(asking.find()[0])
    with app.device_locks.held(usb_path, devnum):
        still_wanted()
        device, node = asking.find()
        drivers = asking.may_be_asked(device)
        if not afresh and (before := _said_before(app, device, drivers)) is not None:
            return device, *before
        record = app.setup_record
        # On record first, so that it stands whatever happens once a byte is out.
        try:
            before = record.begin(device, asking.find, again=afresh)
        except RecordUnreadable as e:
            raise _unreadable(record.path, e) from e
        except OSError as e:
            raise NothingSent(
                f"Beamfind couldn't write {record.path}, so it asked nothing:"
                f" {e.strerror or 'the disk may not have kept it'}."
            ) from e
        if not afresh and record.bars(before, device):
            raise NothingSent(_BEFORE[before.outcome])

        def still_the_one() -> None:
            still_wanted()
            if asking.find() != (device, node):
                raise DeviceGone(f"{node.path} is no longer the device at {usb_path}")
            asking.may_be_asked(device)  # an edit may have added it meanwhile

        def open_transport() -> Transport:
            if asking.via is not None:
                transport = asking.via.at(node, asking.link, still_the_one)
            else:
                asks = gentlest(drivers)
                transport = asks.transport_to(node, asking.settings, still_the_one)
            still_the_one()  # as late as it can be: opening a port can reset a board
            return transport

        keep = partial(_keep, app, device, notes=notes, then=asking.if_unrecorded)

        def audit(text: str, reply: bytes | None, errors: list[str]) -> None:
            try:
                app.setup_log.audit(session, usb_path, text, reply, errors)
            except JournalError as e:
                log.error(
                    "the audit log couldn't record %r at %s: %s", text, usb_path, e
                )
                notes.append(f"Setup's log couldn't record {text}: {e}")

        try:
            found = first_contact(
                drivers,
                open_transport,
                audit=audit,
                speeds=asking.speeds,
                before_next=still_the_one,
                kind="usbtmc" if asking.via is None else asking.via.kind,
            )
        except NothingSent:
            keep(None if afresh else before)
            raise
        except NoFullAnswer:
            keep(record.entry(device, "unanswered"))
            raise
        except AnswerRefused as e:
            said = {"maker": e.maker, "model": e.model, "firmware": e.firmware}
            keep(record.entry(device, "not_usable", **said))
            raise
        finally:
            if asking.speeds is not None:
                notes.extend(asking.speeds.notes)
        found_as = {
            "driver": found.driver.model,
            "reply": found.reply,
            "line": asking.line,
        }
        keep(record.entry(device, "found", **found_as, at=app.wall()))
        return device, found, None


def _said_before(
    app: App, device: UsbDevice, drivers: tuple[type[Driver], ...]
) -> tuple[FirstContact, float] | None:
    """What ``device`` said since it was plugged in, as ``drivers`` read it now, and when.
    NothingSent, with why, if the record can't be read."""
    said = _answer_on_record(app, device)
    found = None if said is None else known_from(drivers, said.reply)
    return None if found is None else (found, said.at)


def _answer_on_record(app: App, device: UsbDevice) -> Asked | None:
    record = app.setup_record
    try:
        return record.answer(device)
    except RecordUnreadable as e:
        raise _unreadable(record.path, e) from e


def _when(app: App, at: float) -> str:
    """The lab machine's time of day, with the date unless it's today's."""
    then, now = time.localtime(at), time.localtime(app.wall())
    clock = time.strftime("%H:%M", then)
    if then[:3] == now[:3]:
        return f"at {clock}"
    return f"on {time.strftime('%Y-%m-%d', then)} at {clock}"


def _not_asked_again(app: App, device: UsbDevice) -> Asked | None:
    """The entry on record that bars ``device``, for the scan. NothingSent, with why, if
    it's being asked now or the record can't be read."""
    record = app.setup_record
    try:
        entry = record.read(device)
        if record.bars(entry, device) and entry.outcome == "asking":
            if app.device_locks.busy(device.usb_path, device.devnum):
                raise NothingSent("Beamfind is asking it now. Call bench_scan again.")
            entry = record.read(device)  # settled before the lock was let go
    except RecordUnreadable as e:
        raise _unreadable(record.path, e) from e
    return entry if record.bars(entry, device) else None


def _unreadable(path: Path, error: RecordUnreadable) -> NothingSent:
    return NothingSent(
        f"Beamfind can't read {path}, which says what mustn't be asked again: {error}."
        " Have the user unplug the USB cable of each instrument that isn't in the bench"
        f" file and plug it in again, then ask the user to delete {path.name}."
    )


def _find_again(
    root: Path, named: DeviceToAsk | UsbDevice, node_of: Callable[..., DeviceNode]
) -> tuple[UsbDevice, DeviceNode]:
    """The device ``named`` means (``_OnUsb``), as sysfs has it now, and its node, by
    ``usbtmc_on`` or ``serial_on``."""
    path, devnum = named.usb_path, named.devnum
    try:
        device = SysfsUsb(root).device_at(path)
        if device is None or device.devnum != devnum:
            raise DeviceGone(f"USB path {path} no longer has device {devnum}")
        if isinstance(named, UsbDevice) and device != named:
            what = "instrument" if node_of is usbtmc_on else "device"
            raise DeviceGone(f"USB path {path} has another {what} now")
        return device, node_of(device, sysfs_root=root)
    except (DeviceGone, DiscoveryError, OSError, ValueError) as e:
        raise NothingSent(
            f"Beamfind couldn't find it again: {e}. Call bench_scan again."
        ) from e


def _keep(
    app: App, device: UsbDevice, entry: Asked | None, *, notes: list[str], then: str
) -> None:
    """Record ``entry`` in place of the ``asking`` that it began with. If that fails,
    ``notes`` says so, and what to do ``then``."""
    try:
        app.setup_record.settle(device, entry)
    except (OSError, RecordUnreadable) as e:
        log.error("couldn't record what came of asking %s: %s", device.usb_path, e)
        notes.append(
            f"Beamfind couldn't write the result in {app.setup_record.path}, so this one"
            f" counts as asked without an answer. {then}"
        )


def frozen(app: App) -> str | None:
    """Why setup can't tell what is in the bench file, or None."""
    if app.frozen_reason is None:
        return None
    return (
        "A change to the bench file didn't finish, so Beamfind can't tell what's in"
        " it. Have the user run `beamfind restart`, then ask again."
    )


def _not_held(app: App, device: UsbDevice) -> None:
    """NothingSent, with why, if the bench file or a worker has ``device``."""
    if (reason := frozen(app)) is not None:
        raise NothingSent(reason)
    if unit := _entry_for(app, app.file_config, device):
        raise NothingSent(
            "It has the USB IDs, and the USB serial or port, of"
            f" `{unit}`, which is in the bench file."
        )
    if unit := _entry_for(app, app.config, device):
        raise NothingSent(
            f"It was `{unit}`, which was removed from the bench file. Beamfind holds it"
            " until it restarts: call bench_restart, then ask again."
        )
    if unit := app.device_locks.opened_by(device.usb_path, device.devnum):
        raise NothingSent(f"Beamfind connects to it as `{unit}`.")


def _adapter_note(usb_serial: str) -> str:
    """What to do about a UsbGpib with this USB serial number."""
    if problem := usbgpib_problem(usb_serial):
        return f"{problem[:1].upper()}{problem[1:]}."
    address = (usbgpib_link(usb_serial) or "").partition(",")[2]
    return (
        "This is a UsbGpib, a GPIB adapter, with an instrument at GPIB address"
        f" {address} behind it. Ask the user which one that is, and whether nothing else"
        " is on the adapter. Then call bench_identify with its driver."
    )


def _may_be_asked(app: App, device: UsbDevice) -> tuple[type[Driver], ...]:
    """The drivers that claim ``device``, or NothingSent with why it isn't asked. That
    they all ask alike is ``first_contact``'s to check."""
    _not_held(app, device)
    if (device.vid, device.pid) == USBGPIB_IDS:
        raise NothingSent(_adapter_note(device.serial))
    drivers = _loaded_for(app, device)
    if not drivers:
        perhaps = {
            cls.unlisted_ids: None  # once each, in the drivers' order
            for cls in app.driver_classes.values()
            if cls.unlisted_ids
            and device.vid.lower() in {ids.partition(":")[0] for ids in cls.usb_ids()}
        }
        why = (
            f"Beamfind has no driver for it (USB IDs {device.vid}:{device.pid}), so it is"
            " never sent anything."
        )
        raise NothingSent(" ".join([why, *perhaps]))
    return drivers


def _entry_for(app: App, config: BenchConfig, device: UsbDevice) -> str | None:
    """The unit whose entry in ``config`` finds ``device`` by its USB IDs, and its serial
    or port: the bench file as it's filed now, or as loaded, whose workers run until a restart."""
    claimed = _claimed_by(app, device.vid, device.pid)
    for name, entry in config.units.items():
        if entry.usb_vid is not None:  # a serial instrument's, on a cable
            if _is_its_cable(entry, device):
                return name
            continue
        # A driver that lists no IDs, or isn't loaded since its entry was filed after
        # the start, could be for any. Then the serial alone decides.
        cls = app.driver_classes.get(entry.driver)
        lists_ids = cls is not None and cls.vid is not None
        if lists_ids and entry.driver not in claimed:
            continue
        if serial_matches(device.serial or None, entry.usb_serial):
            return name
    return None


def _identify_one(
    app: App,
    session: str,
    asking: _OnUsb | _OnPort,
    taken: set[str],
    unrecorded: list[str] | None = None,
) -> AskedDevice:
    """Ask one device and put what came of it in words. ``taken`` are the names that
    are in use. ``unrecorded`` gets the notes on what couldn't be recorded, which are
    also among the answer's."""
    notes: list[str] = [] if unrecorded is None else unrecorded
    named = asking.named
    answer = partial(
        asking.answer,
        usb_path=named.usb_path,
        devnum=named.devnum,
        product=_product(app, named),
    )
    try:
        device, found, at = _ask(app, session, asking, notes)
    except AnswerRefused as e:
        if e.error_left:
            notes.append(
                "One error from this question is still in the instrument's error list."
            )
        step = "" if e.next_step is None else f" Next step: {e.next_step}."
        if not e.no_name:
            step += f" If Beamfind doesn't support this model, {asking.if_unusable}."
        return answer(
            outcome="not_usable",
            reason=f"It answered, and Beamfind can't use the answer:"
            f" {e.what.rstrip('.')}.{step}",
            maker=e.maker,
            model=e.model,
            firmware=e.firmware,
            notes=notes,
        )
    except NoFullAnswer as e:
        reason = f"{e.what} {e.next_step or asking.if_silent}"
        if e.errors is not None:
            notes.append(
                "It stopped partway through its error list, so one more error may have"
                " been removed."
            )
        return answer(
            outcome="no_answer",
            reason=reason,
            errors_read_and_removed=e.errors,
            notes=notes,
        )
    except NothingSent as e:
        reason = " ".join(filter(None, (e.what, e.next_step)))
        return answer(outcome="not_asked", reason=reason, notes=notes)
    identity, driver = found.identity, found.driver
    # One that Beamfind can't use has a note of its own (``_cant_be_added``).
    untested = driver.untested(identity) if identity.row.supported else None
    notes = [*notes, *identity.notes, *([] if untested is None else [untested])]
    if at is not None:
        notes.insert(0, f"It answered this {_when(app, at)}. Nothing was sent now.")
    if found.unread is not None:
        notes.append(
            f"Beamfind couldn't read the list to its end ({found.unread.rstrip('.')}), so"
            " more may be there."
        )
    entry = asking.entry(device, found)
    problem = _cant_be_added(asking, found, entry)
    if problem is None:
        notes += _may_be_filed(app, found, entry)
    if problem is None and identity.unconfirmed:
        notes.append(f"It's {identity.named}. {_ask_about_manual(driver)}")
    if problem is None:
        notes[:0] = option_question(app, driver, identity)
    return answer(
        outcome="identified",
        maker=identity.row.idn_maker,
        model=identity.row.idn_model,
        # A Korad's own name can stand in for the number it doesn't give, and a 34401A's 0.
        serial=None
        if (driver.known_by_its_cable and "/" in identity.serial)
        or known_by_cable(driver, identity.serial)
        or identity.serial == "none"
        else identity.serial,
        firmware=identity.firmware,
        tried_on_a_real_one=identity.bench_checked,
        channels=list(identity.row.channel_names()),
        suggested_name=_suggested_name(driver, taken),
        add=entry if problem is None else None,
        add_also_needs=[] if problem is not None else _still_to_give(driver, identity),
        errors_read_and_removed=found.errors,
        notes=notes if problem is None else [*notes, problem],
    )


def _product(app: App, named: DeviceToAsk | UsbDevice) -> str | None:
    """The USB product name of the device the call means, if it's still there."""
    if app.scan_root is None:
        return None
    directory = app.scan_root / "bus" / "usb" / "devices" / named.usb_path
    if _sysfs_text(directory / "devnum") != str(named.devnum):
        return None
    return _sysfs_text(directory / "product") or None


def _still_to_give(driver: type[Driver], identity: Identity) -> list[str]:
    """What an entry needs that only the user knows, or decides."""
    limits = [] if driver.limits_model is None else ["limits"]
    jack = ["current_jack"] if getattr(driver, "current_jacks", None) else []
    line = ["unconfirmed"] if identity.unconfirmed else []
    wired = "parts" if driver.takes_parts else "wiring"
    return [wired, "wiring_date", *limits, *jack, *line]


def _cant_be_added(
    asking: _OnUsb | _OnPort, found: FirstContact, entry: NewEntry | NewSerialEntry
) -> str | None:
    """Why bench_file_edit would refuse ``entry``, or its connection couldn't find or use
    the instrument, or None."""
    app, model = asking.app, found.identity.row
    if not model.supported:
        return f"It can't be added: {UNSUPPORTED.format(model.idn_model)}"
    if name := filed_by_serial(app, found.driver, found.identity.serial):
        change = "remove that entry and add it again."
        filed = app.file_config.units[name]
        if isinstance(entry, NewSerialEntry) and _only_moved(filed, entry):
            change = "change that entry's usb_port."
        return (
            f"It's `{name}`, which the bench file has already, so don't add it again. To"
            f" use it here, {change}"
        )
    serial = entry.usb_serial
    if serial == "":
        return (
            f"It can't be added: {asking.reports_no_serial}, which the bench file needs"
            " to find it."
        )
    try:
        UnitFields.model_validate(entry.model_dump())
    except ValidationError:
        return (
            f"It can't be added: the bench file can't hold its USB serial {serial!r}."
        )
    if serial and (taken := _serial_taken(app.file_config, serial)):
        return f"It can't be added: {taken}"
    try:
        asking.look_up(found.driver, entry)
    except DiscoveryError:
        return (
            f"It can't be added while both are plugged in: {asking.another} reports the"
            " same USB serial number, so the bench file couldn't tell them apart."
        )
    except (OSError, ValueError) as e:
        return (
            "It can't be added yet: Beamfind couldn't check that no other instrument"
            f" plugged in has its USB serial number ({e})."
        )
    return None


def _only_moved(filed: UnitConfig, entry: NewSerialEntry) -> bool:
    """Whether a new ``usb_port`` is all that ``filed`` needs to find ``entry``'s cable. The
    USB IDs and the serial number of an entry's cable can't be changed."""
    ids = entry.usb_vid.lower(), entry.usb_pid.lower()
    by_port = filed.usb_port is not None and not filed.link
    return by_port and (filed.usb_vid, filed.usb_pid) == ids


def _may_be_filed(
    app: App, found: FirstContact, entry: NewEntry | NewSerialEntry | None = None
) -> list[str]:
    """For an instrument that only its cable tells from another of its kind: a note on each
    entry that may be the same one. For any, the same on each entry behind an adapter."""
    known = known_by_cable(found.driver, found.identity.serial)
    known = known and isinstance(entry, NewSerialEntry)
    notes = []
    for name, filed in app.file_config.units.items():
        cls = app.driver_classes.get(filed.driver)
        if cls is not found.driver or not (filed.link or (known and filed.usb_vid)):
            continue  # another's, or one on another link
        where = f"with the cable whose USB serial is {filed.usb_serial}"
        where = "behind an adapter" if filed.link else where
        step = f"remove `{name}` before you add this one"
        if filed.usb_port is not None and not filed.link:
            where = f"at USB port {filed.usb_port}"
            if _only_moved(filed, entry):
                step = "change its usb_port instead"
        what = cls.instrument_label
        notes.append(
            f"The bench file has `{name}` {where}. If this is that {what}, {step}."
        )
    return notes


def option_question(app: App, cls: type[Driver], identity: Identity) -> list[str]:
    """What to ask the user before the add, if this model can have two drivers."""
    pair, model = cls.option_pair, identity.row.idn_model
    names = (pair.without, pair.with_it) if pair else ()
    drivers = [app.driver_classes.get(name) for name in names]
    if not pair or not all(
        known and model in {row.idn_model for row in known.models} for known in drivers
    ):
        return []
    ask = f"Ask the user before you add it. {pair.ask}"
    named = f"If yes, its driver is {pair.with_it}, otherwise {pair.without}"
    return [f"{ask} {named}: change `driver` in add to that."]


def filed_by_serial(app: App, cls: type[Driver], serial: str) -> str | None:
    """The entry that gives this serial number for one of ``cls``' instruments."""
    models = {name: known.one_of() for name, known in app.driver_classes.items()}
    for name, filed in app.file_config.units.items():
        known = models.get(filed.driver), filed.instrument_serial
        if known == (cls.one_of(), serial) and not known_by_cable(cls, serial):
            return name
    return None


def _serial_taken(config: BenchConfig, serial: str) -> str | None:
    for name, other in config.units.items():
        if serial and other.usb_serial.strip() == serial:
            return f"{name} already uses USB serial {serial}. Each instrument needs its own."
    return None


def _suggested_name(driver: type[Driver], taken: set[str]) -> str:
    """What the instrument is, with a number if that name is ``taken``."""
    name = driver.suggested_name or driver.instrument_label
    if issubclass(driver, DigitalScope):
        name = "scope"
    elif issubclass(driver, SupplyDriver):
        name = "supply"
    elif not UNIT_NAME.fullmatch(name):
        name = "instrument"
    numbered = (f"{name}{n}" for n in count(2))
    return name if name not in taken else next(n for n in numbered if n not in taken)


async def _bench_identify(call: CallContext, args: IdentifyArgs) -> IdentifyResult:
    """One device after another, each in a thread of its own, so a call that's cancelled
    asks no further one."""
    app = call.app
    taken = {*app.config.units, *app.file_config.units}
    devices = []
    for named in args.devices:
        device = await anyio.to_thread.run_sync(
            _identify_one,
            app,
            call.authority.session,
            (_OnUsb if named.driver is None else _OnAdapter)(app, named),
            taken,
            limiter=app.identify_limiter,
        )
        if device.suggested_name is not None:
            taken.add(device.suggested_name)
        devices.append(device)
    return IdentifyResult(devices=devices)


async def _bench_identify_port(
    call: CallContext, args: IdentifyPortArgs
) -> IdentifyPortResult:
    app = call.app
    if call.authority.route != "prompt":
        raise ToolError(_PROMPT_ONLY.format("bench_identify_port"))
    asked = await anyio.to_thread.run_sync(
        _identify_one,
        app,
        call.authority.session,
        (_OnPort if args.link is None else _OnBoard)(app, args),
        {*app.config.units, *app.file_config.units},
        limiter=app.identify_limiter,
    )
    assert isinstance(asked, AskedPort)
    return IdentifyPortResult(asked=asked)


# bench_file_read


class ProposedLimits(ToolInput):
    driver: str
    limits: dict[str, dict[str, LimitValue]]


class ReadArgs(ToolInput):
    proposed: ProposedLimits | None = Field(
        None, description="The driver and first limits for an instrument to add"
    )


ABOUT_WIRING = (
    "Wiring is the user's dated note. Beamfind can't see a wire. Confirm it before you"
    " rely on it."
)


class BenchFileView(ToolResult):
    path: str
    changed_on_disk: bool
    waiting_for_restart: list[str]
    units: dict[str, dict]
    about_wiring: str = ABOUT_WIRING
    shown: list[str] = Field(
        default_factory=list,
        exclude_if=lambda lines: not lines,
        description="Copy these lines into shown when adding the instrument.",
    )
    unread: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda units: not units,
        description="For each instrument whose outputs Beamfind can't read now, the text"
        " for without_reading_outputs in bench_file_edit.",
    )


def _driver_class(app: App, model: str) -> type[Driver]:
    try:
        classes = load_drivers(app.drivers_dir)
    except ConfigError as e:
        raise ToolError(f"the drivers couldn't be loaded: {e}") from e
    if model not in classes:
        raise ToolError(
            f"there is no driver {model!r}; the drivers are {', '.join(sorted(classes))}"
        )
    return classes[model]


def _limit_lines(driver: Driver) -> list[str]:
    """Use the candidate's channel layout and policies, without opening a device."""
    if driver.limits_model is None:
        return []
    policies = {channel: driver.policy(channel) for channel in driver.unit.limits}
    return driver.limit_lines(policies=policies)


def _proposed_lines(app: App, proposed: ProposedLimits) -> list[str]:
    cls = _driver_class(app, proposed.driver)
    if cls.limits_model is None:
        raise ToolError(f"The {proposed.driver} driver takes no limits.")
    # Only the driver and limits determine the lines. The rest of the table
    # exists just to construct the driver and never reaches the bench file.
    usual = kinds_of(cls)[0]
    by_port = usual == "serial" and cls.allow_usb_port
    connection: dict[str, Any] = {"instrument_serial": "1234567"}
    if usual == "adapter":
        connection = {
            "address": "192.0.2.1",
            "link": "gpib0,1",
            "gateway_serial": "1234567",
        }
    elif usual == "network":
        connection["address"] = "192.0.2.1"
    elif by_port:
        connection["usb_port"] = "1-1"
    else:
        connection["usb_serial"] = "1234567"
    if usual == "serial" and cls.serial_preview_settings is not None:
        # IDs that no cable has, for a family whose cables have no usual ones.
        none = {"usb_vid": "0000", "usb_pid": "0000"}
        connection.update(none | cls.serial_preview_settings)
    config = UnitConfig(
        name="proposed",
        driver=proposed.driver,
        limits=proposed.limits,
        wiring_date=date.min,
        wiring={key: "" for key in cls.wiring_keys or ()},
        **connection,
    )
    try:
        return _limit_lines(cls(config, sleep=app.sleep))
    except (ConfigError, LimitsError) as e:
        raise ToolError(f"Couldn't show the proposed limits. {e}") from e


def _read_file(app: App, proposed: ProposedLimits | None) -> BenchFileView:
    file = app.bench_file
    if file is None:
        raise ToolError(NO_BENCH_FILE)
    config, changed = file.read_status(lambda: app.file_config)
    return BenchFileView(
        path=str(file.path),
        changed_on_disk=changed,
        waiting_for_restart=list(app.waiting_for_restart),
        units=unit_tables(config),
        shown=_proposed_lines(app, proposed) if proposed is not None else [],
        unread={
            name: _offer(app, name)
            for name in config.units
            if name in app.workers and name not in app.removed and _unread(app, name)
        },
    )


async def _bench_file_read(call: CallContext, args: ReadArgs) -> BenchFileView:
    return await anyio.to_thread.run_sync(
        _read_file, call.app, args.proposed, limiter=call.app.setup_limiter
    )


# bench_file_edit: the arguments


def _iso_date(value: object) -> object:
    """A date, or its JSON spelling YYYY-MM-DD: never a number or a time."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _DATE.fullmatch(value):
        return value
    raise ValueError("give the date as YYYY-MM-DD")


# A USB serial: printable ASCII, 1 to 64 characters, with no space around it.
UsbSerial = Annotated[
    str, Field(pattern=r"^[\x21-\x7e](?:[\x20-\x7e]{0,62}[\x21-\x7e])?$")
]
Channel = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_one_line)]
WiringText = Annotated[str, Field(max_length=200), AfterValidator(_one_line)]


class UnitFields(ToolInput):
    """An instrument's settings. Omit fields you aren't changing."""

    driver: str | None = Field(
        None, description="The driver's model, such as keithley2230"
    )
    usb_serial: UsbSerial | None = Field(
        None, description="The USB device's serial number"
    )
    usb_port: UsbPort | None = Field(
        None,
        description=(
            "Use the cable's usb_path from bench_scan instead of usb_serial"
            " if the driver supports finding it by port."
        ),
    )
    instrument_serial: str | None = Field(
        None, description="The third field of the instrument's *IDN? reply"
    )
    usb_vid: UsbId | None = Field(
        None, description="A serial instrument's cable's USB vendor ID, from bench_scan"
    )
    usb_pid: UsbId | None = Field(
        None,
        description="A serial instrument's cable's USB product ID, from bench_scan",
    )
    baud: Baud | None = Field(
        None, description="A serial instrument's baud rate, as set at its panel"
    )
    data_bits: DataBits | None = None
    parity: Parity | None = None
    stop_bits: StopBits | None = None
    flow_control: FlowControl | None = None
    address: Annotated[StrictStr, AfterValidator(ipv4)] | None = Field(
        None,
        description="The IPv4 address of a network adapter, or of an instrument with a"
        " network port of its own",
    )
    link: GpibLink | None = Field(
        None, description="An instrument's link behind that adapter, such as gpib0,1"
    )
    gateway_serial: StrictStr | None = Field(
        None, description="That adapter's serial number, from bench_identify_network"
    )
    current_jack: StrictStr | None = Field(
        None, description="Which current input is wired, for a meter"
    )
    unconfirmed: StrictBool | None = Field(
        None,
        description=(
            "True only if the user accepts that the commands come from the manual and"
            " nobody has confirmed them on this model and firmware. It stays, and covers"
            " a later firmware that nobody has confirmed. Leave it out unless Beamfind"
            " asks for it. An entry without it holds false, and false takes it out."
        ),
    )
    fixture_revision: StrictInt | None = None
    timer_default_s: StrictInt | None = Field(
        None,
        description="The timer a turn-on's preview proposes, in seconds. Use null in"
        " before if the entry has none. null in after takes it out.",
    )
    wiring_date: Annotated[date, BeforeValidator(_iso_date)] | None = Field(
        None, description="When the wiring was declared, as YYYY-MM-DD"
    )
    wiring_dates: dict[Channel, Annotated[date, BeforeValidator(_iso_date)]] | None = (
        Field(None, description="As bench_file_read gives it: Beamfind writes it")
    )
    limits: dict[str, dict[str, LimitValue]] | None = Field(
        None, description="Each channel's limits, as bench_file_read shows them"
    )
    parts: dict[Words, Part | None] | None = Field(
        None,
        description=(
            "A relay switch's parts, by the user's names. A selector has common, what's"
            " wired to its common, and positions, each with its relay's number or a"
            " list of them. A single relay has relay and joins. To add a part, give"
            " null for it in before, and to take one out, null in after."
        ),
    )
    wiring: dict[Channel, WiringText | None] | None = Field(
        None,
        description=(
            "What each channel is wired to, one line of at most 200 characters."
            " Use null in before only when adding a channel's first wiring entry."
        ),
    )


class CurrentFields(UnitFields):
    """An instrument's settings as the bench file holds them now. Omit fields you
    aren't changing."""

    # Checked for type only, then compared exactly with the file as loaded
    # (``_mismatches``): a valid file can hold a serial with spaces around it, or
    # wiring over several lines, which after's rules for new values refuse.
    usb_serial: str | None = Field(
        None, description="The USB device's serial number, as bench_file_read shows it"
    )
    wiring: dict[str, str | None] | None = Field(
        None,
        description=(
            "What each channel is wired to, as bench_file_read shows it. Use null"
            " only when adding a channel's first wiring entry."
        ),
    )


class EditArgs(ToolInput):
    instrument: str = Field(description="The instrument's name under [units]")
    before: CurrentFields | None = Field(
        None,
        description=(
            "Copy the current values from bench_file_read. Include all settings to"
            " remove an instrument or just the fields you want to change."
        ),
    )
    after: UnitFields | None = Field(
        None,
        description=(
            "Give all settings to add an instrument or the new values for the"
            " fields named in before."
        ),
    )
    shown: list[str] | None = Field(
        None,
        description=(
            "When adding a generator or a load, copy shown from bench_file_read with the"
            " proposed driver and limits. Omit it for changes and removals."
        ),
    )
    without_reading_outputs: str | None = Field(
        None,
        description=(
            "Only to remove an instrument whose outputs Beamfind can't read, such as one"
            " that's gone, broken or switched off. Copy its text from unread in"
            " bench_file_read, word for word. Beamfind tries to read the outputs once more"
            " first. If one reads on, the instrument isn't removed."
        ),
    )
    restart: StrictBool = Field(
        False,
        description=(
            "True restarts Beamfind once the entry is saved, if the bench is idle. That"
            " applies every waiting edit, another session's too, and disconnects every"
            " session. Their bridges reconnect by themselves. If the bench is busy, the"
            " entry stays saved, nothing restarts and the result says what to finish"
            " first. As with bench_restart, the check takes the panel of a load that"
            " nobody holds for a moment, and connecting again can lower a set voltage"
            " where a cap was asked for. Give it only with the last edit of a set, after"
            " telling the user."
        ),
    )
    reason: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Why, in one line"),
        AfterValidator(_one_line),
    ]

    @field_validator("instrument")
    @classmethod
    def _unit_name(cls, unit: str) -> str:
        if not UNIT_NAME.fullmatch(unit) or unit in RESERVED_UNIT_NAMES:
            raise ValueError(
                "an instrument's name is 2 to 16 lower-case letters and digits, starting"
                " with a letter, and not bench, capture, command or job"
            )
        return unit


class EditResult(ToolResult):
    # Only where the call asked for a restart. They come first (``_restart_first``).
    saved: str | None = Field(
        None, description="That the edit is saved, and whether Beamfind is restarting"
    )
    restarting: bool | None = None
    reasons: list[str] | None = Field(
        None, description="Everything that kept Beamfind from restarting"
    )
    unreached: list[str] | None = Field(
        None,
        description="Each instrument Beamfind couldn't reach before it restarted, and"
        " whether its outputs may be on. Tell the user",
    )
    left: list[str] | None = Field(
        None,
        description="Each output that's on or unknown and isn't Beamfind's. The restart"
        " leaves it as it is",
    )
    action: Literal["add", "change", "remove"]
    unit: str
    changes: list[str] = Field(
        description="One line for each value written: old → new, (absent) for none"
    )
    op_id: str
    history: str = Field(description="The copy kept of the file as it was before")
    waiting_for_restart: list[str] = Field(
        description="Every edit written since the service started"
    )
    next: str
    allow_rules: list[str] = Field(
        default_factory=list,
        description="Claude Code allow rules: bench_safe, the new instrument's own off"
        " tool if it has one, then its other unmarked tools",
    )

    @model_serializer(mode="wrap")
    def _restart_first(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """With a restart asked for, what came of it and what to do next go first, so
        that Claude reads them first and a cut summary keeps them. Without one, those
        fields are left out."""
        whole = handler(self)
        names = ("saved", "restarting", "reasons", "unreached", "left")
        first = {name: whole.pop(name) for name in names}
        if self.saved is None:
            return whole
        first = {name: value for name, value in first.items() if value is not None}
        return {**first, "next": whole.pop("next"), **whole}


# bench_file_edit: the steps


@dataclass(frozen=True)
class _Plan:
    """An edit whose arguments passed the field checks (step 3)."""

    action: Literal["add", "change", "remove"]
    unit: str
    before: dict[str, Any]
    after: dict[str, Any]
    # As the call gave them, for the journal.
    shown_before: dict[str, Any] | None
    shown_after: dict[str, Any] | None
    # An addition's driver, from the drivers the check loads.
    driver: type[Driver] | None = None
    shown: list[str] | None = None
    # Its serial changes: only for an instrument Beamfind never controlled
    # (``_check_never_controlled``).
    never_controlled: bool = False
    unread: str | None = None  # what the user approved to remove it unread


def _named(fields: UnitFields | None) -> dict[str, Any]:
    if fields is None:
        return {}
    named = {
        name: getattr(fields, name)
        for name in _FIELDS
        if getattr(fields, name) is not None
    }
    if "parts" in named:  # as the bench file has them
        named["parts"] = fields.model_dump(include={"parts"})["parts"]
    return named


def _as_json(fields: UnitFields | None) -> dict[str, Any] | None:
    if fields is None:
        return None
    dumped = fields.model_dump(mode="json")
    return {name: value for name, value in dumped.items() if value is not None}


def _action(args: EditArgs) -> Literal["add", "change", "remove"]:
    if args.before is None and args.after is None:
        raise ToolError(
            "give after to add an instrument, before to remove one, or both to change one"
        )
    if args.before is None:
        return "add"
    if args.after is None:
        return "remove"
    return "change"


def _planned(app: App, args: EditArgs, action: str) -> _Plan:
    """Step 3, the checks of the fields each action names. Reads no bench file."""
    unit = args.instrument
    before, after = _named(args.before), _named(args.after)
    tables = _as_json(args.before), _as_json(args.after)
    if args.without_reading_outputs is not None and action != "remove":
        raise ToolError("Give without_reading_outputs only to remove an instrument.")
    if action == "add":
        driver = _driver_class(app, after["driver"]) if "driver" in after else None
        try:
            picked = None if driver is None else kind_for(driver, after)
        except ConfigError as error:
            raise ToolError(f"to add {unit}: {error}") from None
        kind = None if picked is None else ENTRY_KINDS[picked]
        networked = picked in ("network", *BEHIND_ADAPTER)
        needed = (
            ("driver", *kind.needs, "wiring_date", "wiring") if networked else _TO_ADD
        )
        missing = [name for name in needed if name not in after]
        if driver is not None and driver.takes_parts and "wiring" in missing:
            missing.remove("wiring")  # its parts say it, and may come later
        if networked and (extra := kind.not_its(after)):
            raise ToolError(
                f"the {driver.model} driver reaches its instrument {kind.how}, so after"
                f" can't give {', '.join(extra)}"
            )
        by_port = driver is not None and driver.allow_usb_port and picked == "serial"
        if by_port or picked == "ar488":
            if ("usb_serial" in after) == ("usb_port" in after):
                raise ToolError(
                    f"to add {unit}, after needs exactly one of usb_serial and usb_port"
                )
            if "usb_port" in after and "usb_serial" in missing:
                missing.remove("usb_serial")
        elif driver is not None and "usb_port" in after:
            raise ToolError(
                f"The {driver.model} driver needs usb_serial and doesn't accept usb_port."
            )
        needs_limits = driver is not None and driver.limits_model is not None
        if needs_limits and "limits" not in after:
            missing.append("limits")
        if picked == "serial":
            missing.extend(name for name in SERIAL_FIELDS if name not in after)
        if missing:
            raise ToolError(f"to add {unit}, after needs {', '.join(missing)}")
        if driver is not None and kind is not None:
            extra = kind.not_its(after)
            unwired = "current_jack" in after and not getattr(
                driver, "current_jacks", None
            )
            if unwired and picked in ("usbtmc", "network", "adapter"):
                extra.append("current_jack")
            if extra:
                raise ToolError(
                    f"the {driver.model} driver reaches its instrument {kind.how}, so"
                    f" after can't give {', '.join(extra)}"
                )
        _no_absent(after, "after")
        return _Plan("add", unit, {}, after, *tables, driver, args.shown)
    if args.shown is not None:
        raise ToolError("Give shown only when adding an instrument.")
    if action == "remove":
        _no_absent(before, "before")
        return _Plan("remove", unit, before, {}, *tables)
    named = before.keys() | after.keys()
    if "limits" in named:
        raise ToolError(
            f"change limits with {unit}_limits_lower or {unit}_limits_raise"
        )
    if named & set(_IDENTITY):
        raise ToolError(SERIALS_REFUSAL)
    if named & set(_CABLE):
        raise ToolError(CABLE_REFUSAL)
    if "wiring_dates" in named:
        raise ToolError(DATES_REFUSAL)
    if "gateway_serial" in named:
        raise ToolError(ADAPTER_REFUSAL)
    filed = app.file_config.units.get(unit)
    if "link" in named and filed and filed.link and filed.address is None:
        by = "a UsbGpib" if filed.usb_vid is None else "an AR488"
        raise ToolError(BOARD_REFUSAL.format(by))
    if "link" in named and _has_outputs(app, unit):
        raise ToolError(LINK_REFUSAL)
    if "timer_default_s" in after:  # an entry may have none
        before.setdefault("timer_default_s", None)
    elif (
        "timer_default_s" in before and "timer_default_s" in args.after.model_fields_set
    ):
        # It's to go. Only a null that was given says so, and not a field left out.
        after["timer_default_s"] = tables[1]["timer_default_s"] = None
    if before.keys() != after.keys():
        raise ToolError(
            "before and after must name the same fields: before names"
            f" {', '.join(before) or 'none'}, after {', '.join(after) or 'none'}"
        )
    if "wiring" in before and before["wiring"].keys() != after["wiring"].keys():
        raise ToolError("before and after must name the same wiring channels")
    if "parts" in before and before["parts"].keys() != after["parts"].keys():
        raise ToolError("before and after must name the same parts")
    _no_absent(after, "after")
    if all(_same(before[name], after[name]) for name in before):
        raise ToolError("before and after are the same. There is nothing to change")
    touched = {*after.get("wiring", ()), *after}  # the user has seen these themselves
    if filed is not None and touched & filed.wiring_dates.keys():
        dates = {k: day for k, day in filed.wiring_dates.items() if k not in touched}
        after["wiring_dates"] = dates
    return _Plan(
        "change",
        unit,
        before,
        after,
        *tables,
        never_controlled="instrument_serial" in after,
    )


def _no_absent(fields: dict[str, Any], what: str) -> None:
    for channel, text in fields.get("wiring", {}).items():
        if text is None:
            raise ToolError(
                f"The wiring for {channel} is null in {what}. Use null only in"
                " before when adding wiring for a channel that has no entry yet."
            )


UNCHANGED = "The bench file is unchanged."
UNCHECKED = "Beamfind didn't check this entry against the instrument."


def _ask_about_manual(driver: type[Driver]) -> str:
    """``ASK_ABOUT_MANUAL``, with what matters most about one with outputs."""
    if not driver.output_bearing:
        return ASK_ABOUT_MANUAL
    each = " Every turn-on will ask them, and no grant covers it."
    return f"{TURN_OFF_UNTESTED} {ASK_ABOUT_MANUAL}{each if driver.turns_on else ''}"


def _check_accepted(driver: Driver, identity: Identity) -> list[str]:
    """Refuse a new entry whose limits don't fit its model, that leaves out ``unconfirmed
    = true`` where its instrument needs it, or gives it where it doesn't: there it would
    answer a question that hasn't been asked yet, such as the next firmware's. Returns notes
    for the result."""
    if problem := driver.limits_misfit(identity.row):
        raise ToolError(f"{UNCHANGED} {problem}.", next_step="give limits that fit it")
    given = driver.unit.unconfirmed
    if identity.unconfirmed and not given:
        raise ToolError(
            f"{UNCHANGED} This is {identity.named}.",
            next_step=_ask_about_manual(type(driver)),
        )
    if given and not identity.unconfirmed:
        row = identity.row
        raise ToolError(
            f"{UNCHANGED} The {row.idn_maker} {row.idn_model} on firmware"
            f" {identity.firmware} doesn't need `unconfirmed`.",
            next_step="leave it out of after",
        )
    if not given or driver.bench_sheet is None:
        return []
    on = driver.output_bearing and driver.turns_on
    each = ", and they approve every turn-on" if on else ""
    return [BENCH_TEST_OFFER.format(each, driver.unit.name)]


def _check_against_instrument(
    app: App, driver: Driver, *, adding: bool = True
) -> UsbDevice | list[str]:
    """Check a new entry, ``driver``'s, against what its instrument said since it was
    plugged in. Returns notes for the result, or the device if it must be asked first.
    ToolError if they differ, or if it can't be added now. Sends nothing. Only when
    ``adding`` must ``unconfirmed`` be given just where it's needed.

    The entry's own ``check_identity`` decides, as it will on the connection after the
    restart. An instrument that setup can't ask, since its driver declares no sequence or
    lists no USB IDs, or drivers that don't ask alike claim it, is added unchecked, which
    a note says, unless it has answered before or it's one that isn't asked again."""
    root = app.scan_root
    cls, entry = type(driver), driver.unit
    if root is None:  # a simulation
        return []
    kind = kind_of(entry, cls)
    if kind in ("serial", "ar488"):
        if declared_sequence(cls) is None:
            return [f"{UNCHECKED} {not_alike([cls])}"]
        identity = _check_port(app, driver, root)
        return _check_accepted(driver, identity) if adding else []
    if kind == "usbgpib":
        identity = _check_adapter(app, driver, root)
        return _check_accepted(driver, identity) if adding else []
    if kind in ("network", "adapter"):
        identity = _check_network(app, driver)
        known = entry.link and not cls.known_by_its_cable  # else by its name alone
        if known and (same := filed_by_serial(app, cls, identity.serial)):
            raise ToolError(f"{UNCHANGED} It's `{same}`, so first remove that entry.")
        return _check_accepted(driver, identity) if adding else []

    def finds(device: UsbDevice | None) -> bool:
        """Whether the entry's connection would find ``device``. With no USB IDs to go
        by, any device with its serial may be the one."""
        if device is None or not serial_matches(
            device.serial or None, entry.usb_serial
        ):
            return False
        ids = f"{device.vid}:{device.pid}".lower()
        return cls.vid is None or ids in cls.usb_ids()

    there = [device for device in map(_usb_device, list_usbtmc(root)) if finds(device)]
    if len(there) == 1:
        said = _answer_on_record(app, there[0])
        if said is not None:
            path = there[0].usb_path
            identity = _check_reply(driver, said.reply, path, ask="bench_identify")
            return _check_accepted(driver, identity) if adding else []
    loaded = [_loaded_for(app, device) for device in there]
    why = None
    if cls.vid is None:
        why = f"The {cls.model} driver lists no USB IDs."
    elif declared_sequence(cls) is None:
        why = not_alike([cls])
    elif len(loaded) == 1 and loaded[0] and not asks_alike(loaded[0]):
        why = not_alike(loaded[0])
    if why is not None:
        for device in there:
            if (said := _not_asked_again(app, device)) is not None:
                raise ToolError(f"{UNCHANGED} {_BEFORE[said.outcome]}")
        return [f"{UNCHECKED} {why}"]
    if not there:
        raise ToolError(
            f"{UNCHANGED} Beamfind can't find an instrument for the {cls.model} driver"
            f" with USB serial {entry.usb_serial} plugged in, so it can't check the"
            " entry.",
            next_step="have the user switch it on and connect its USB cable, then copy"
            " its usb_serial from bench_scan",
        )
    if len(there) > 1:
        paths = " and ".join(device.usb_path for device in there)
        raise ToolError(
            f"{UNCHANGED} The instruments at USB paths {paths} both report USB serial"
            f" {entry.usb_serial}, so the bench file couldn't tell them apart.",
            next_step="have the user leave only one of them plugged in",
        )
    [device] = there
    if unit := _entry_for(app, app.config, device):
        raise ToolError(
            f"{UNCHANGED} Restart Beamfind first. The instrument was `{unit}`, which"
            " was removed from the bench file, and Beamfind holds it until it"
            " restarts.",
            next_step="call bench_restart, then add it",
        )
    if cls.model not in _claimed_by(app, device.vid, device.pid):
        raise ToolError(
            f"{UNCHANGED} Beamfind hasn't loaded the {cls.model} driver yet, so it"
            " can't ask the instrument who it is.",
            next_step="call bench_restart, then add it",
        )
    return device


def _check_adapter(app: App, driver: Driver, root: Path) -> Identity:
    """Refuse the entry of an instrument behind a UsbGpib unless it has said who it is since
    the adapter was plugged in, through this driver. It asks nothing."""
    entry, (vid, pid) = driver.unit, USBGPIB_IDS
    try:
        node = find_usbtmc(vid, (pid,), entry.usb_serial, sysfs_root=root)
        device = None if node is None else SysfsUsb(root).device_at(node.usb_path)
    except (DiscoveryError, OSError, ValueError) as e:
        raise ToolError(f"{UNCHANGED} Beamfind can't find its UsbGpib: {e}") from e
    if device is None:
        raise ToolError(
            f"{UNCHANGED} Its UsbGpib isn't plugged in, or its instrument is off."
        )
    said, ask = _answer_on_record(app, device), f"bench_identify with {entry.driver}"
    if said is None or (said.driver, said.line) != (
        type(driver).model,
        {"link": entry.link},
    ):
        restart = ""
        if (
            _entry_for(app, app.config, device)
            or entry.driver not in app.driver_classes
        ):
            restart = "call bench_restart, which has to come first. Then "
        raise ToolError(
            f"{UNCHANGED} Beamfind adds an instrument behind a UsbGpib only once it has"
            " said who it is since it was switched on.",
            next_step=f"{restart}call {ask} as driver, and try again",
        )
    return _check_reply(driver, said.reply, device.usb_path, ask=ask)


def _check_port(app: App, driver: Driver, root: Path) -> Identity:
    """Refuse a serial instrument's entry unless what's on its port, asked through its
    driver with its line settings since the cable was plugged in, is what the entry says.
    It opens nothing: an addition's prompt doesn't show what opening the port does."""
    cls, entry = type(driver), driver.unit
    try:
        node = find_serial(
            entry.usb_vid,
            entry.usb_pid,
            entry.usb_serial or None,
            usb_port=entry.usb_port,
            sysfs_root=root,
            dev_root=DEV_ROOT,
        )
        cable = None if node is None else SysfsUsb(root).device_at(node.usb_path)
    except (DiscoveryError, OSError, ValueError) as e:
        raise ToolError(f"{UNCHANGED} Beamfind can't find its cable: {e}") from e
    if cable is None:
        raise ToolError(f"{UNCHANGED} Its USB-serial cable isn't plugged in.")
    # By its serial number here and by its port there, which the file alone can't show.
    other = _entry_for(app, app.file_config, cable)
    if entry.link is not None and other not in (None, entry.name):
        raise ToolError(
            f"{UNCHANGED} `{other}` and {entry.name} would be on one AR488, which can have"
            " one instrument for now."
        )
    said = _answer_on_record(app, cable)
    line = {name: getattr(entry, name) for name in LINE_FIELDS}
    if entry.link is not None:
        line = {**AR488_LINE, "link": entry.link}
    settings = ", ".join(f"{name} {value}" for name, value in line.items())
    ask = (
        f"bench_identify_port with port {node.path}, driver {entry.driver}, {settings}"
    )
    if said is None or said.driver != cls.model or said.line != line:
        unit = _entry_for(app, app.config, cable)
        restart = ""
        if unit is not None or entry.driver not in app.driver_classes:
            restart = "call bench_restart, which has to come first. Then "
        raise ToolError(
            f"{UNCHANGED} Beamfind adds a serial instrument, or moves it to another port,"
            " only once it has said who it is. Nothing has on the cable at USB path"
            f" {cable.usb_path} since it was plugged in, through the {entry.driver} driver"
            " with these line settings, or its last try gave no answer that Beamfind can"
            " use.",
            next_step=f"{restart}have the user switch the instrument on, then call {ask},"
            " and try again",
        )
    identity = _check_reply(driver, said.reply, cable.usb_path, ask=ask)
    row = identity.row
    if not row.supported:  # though its connection would take it, to turn it off
        raise ToolError(
            f"{UNCHANGED} {UNSUPPORTED.format(row.idn_model)}",
            next_step=f"the user can ask for support at {SUPPORT_FORM}",
        )
    return identity


def _check_network(app: App, driver: Driver) -> Identity:
    """Refuse the entry of an instrument on a network unless setup has heard it there,
    through its driver, since Beamfind started, and it, or its adapter, gave the serial
    number that the entry names. It opens nothing."""
    entry = driver.unit
    assert entry.address is not None
    said = app.network_answers.get((entry.address, entry.link))
    heard = said and app.driver_classes.get(said[0])
    if said is None or not heard or heard.one_of() != driver.one_of():
        raise ToolError(
            f"{UNCHANGED} Beamfind adds an instrument on a network, or moves it to"
            " another address or link, only once it has heard it there. It hasn't"
            f" heard {entry.link or 'it'} at {entry.address} through the {entry.driver} driver"
            " since it started, or the last try there failed.",
            next_step="call bench_identify_network with this address, link and driver,"
            " then try again",
        )
    _, adapter, instrument = said
    name, who = "gateway_serial", "adapter"
    if entry.link is None:
        name, who = "instrument_serial", "instrument"
    try:
        if instrument is not None:
            check_adapter(entry, adapter)
        return driver.check_identity(adapter if instrument is None else instrument)
    except ToolError as e:
        raise ToolError(
            f"{UNCHANGED} The entry's {name} is {getattr(entry, name)!r}, and the"
            f" {who} at {entry.address} answered {said[1].strip()!r}.",
            next_step=f"copy {name} from add in bench_identify_network's result."
            f" For another {who}, remove the instrument and add it again",
        ) from e


def _loaded_for(app: App, device: UsbDevice) -> tuple[type[Driver], ...]:
    """The loaded drivers that list ``device``'s IDs, once each: a driver can go by
    several names."""
    return tuple(dict.fromkeys(_claimed_by(app, device.vid, device.pid).values()))


def _check_reply(driver: Driver, reply: str, usb_path: str, *, ask: str) -> Identity:
    """Refuse the entry unless its own driver takes ``reply``, as on a connection. ``ask``
    is the call that gives the right values."""
    try:
        return driver.check_identity(reply)
    except Exception as e:  # any failure of the check counts, as it does there
        why = e.what if isinstance(e, ToolError) else describe_error(e)
        why = why.removeprefix(f"{not_this_unit(driver.unit.name)}: ")  # it isn't there
        raise ToolError(
            f"{UNCHANGED} The new entry gives instrument_serial"
            f" {driver.unit.instrument_serial!r}, and the instrument at USB path"
            f" {usb_path} answered {reply.strip()!r}. What doesn't fit: {why.rstrip('.')}.",
            next_step=f"call {ask} for the values to add it with, and compare"
            " them with the instrument's label",
        ) from e


def _ask_to_add(
    app: App, session: str, device: UsbDevice
) -> tuple[list[str], list[str]]:
    """Ask the instrument of an approved addition who it is, for the record. Returns
    notes for the result, and those of them that a refusal needs too: the errors that
    asking took out, and what couldn't be recorded. ToolError if it can't be asked or
    gave no usable answer."""
    unrecorded: list[str] = []
    asked = _identify_one(app, session, _OnUsb(app, device), set(), unrecorded)
    if asked.outcome != "identified":
        raise ToolError(f"{UNCHANGED} {asked.line()}")
    taken_out = [*filter(None, [asked.taken_out()])]
    # The add itself says whether the user's answer is there (``_check_accepted``).
    said = [note for note in asked.notes if ASK_ABOUT_MANUAL not in note]
    return [*taken_out, *said], [*taken_out, *unrecorded]


def _edit_in_thread(
    app: App,
    authority: Authority,
    args: EditArgs,
    action: str,
    unread: str | None = None,
) -> EditResult | UsbDevice:
    """Steps 2, 3 and 5 to 8, in the setup tools' thread. For an addition whose
    instrument must be asked first it returns that device, with nothing written.
    ``unread``: why the outputs of a removal couldn't be read just now."""
    with app.bench_edit(on_worker=False):
        app.check_writable_bench(edits_waiting_ok=True)
        plan = _planned(app, args, action)
        last_check = None
        if plan.never_controlled:
            _check_never_controlled(app, authority, plan)
            last_check = partial(_retire_never_controlled, app, authority, plan)
        if unread is not None:
            given = args.without_reading_outputs
            _check_unread(app, authority, plan, given, unread)
            plan = replace(plan, unread=given)
            last_check = partial(_retire_unread, app, authority, plan)
        return _write(app, authority, plan, args.reason, last_check=last_check)


def _remove_on_worker(
    app: App,
    authority: Authority,
    reason: str,
    plan: _Plan,
    driver: Driver,
    ctx: SequenceContext,
) -> EditResult:
    """A removal of a unit with outputs, as an item on its worker: step 2's checks
    of memory, then step 4 (nobody else holds the unit, the user hasn't taken it
    back, and every output reads off now), then, inside ``bench_edit``, step 2's
    check of the file and steps 5 to 8. It only reads the instrument. Nothing
    touches the disk until every output has read off, so a stalled disk never holds
    back a turn-off queued behind it on this worker."""
    unit = plan.unit
    app.check_bench_state(edits_waiting_ok=True)
    _check_holder(app, authority, plan)
    lines = driver.outputs_not_off(ctx)
    if lines:
        raise (ToolError if outputs_on(app, unit) else _NotRead)(
            f"Beamfind must confirm every switchable output is off before removing {unit}."
            f" {'; '.join(lines)}",
            next_step=(
                f"Use {unit}_{driver.turn_off_suffix} or bench_safe and verify off."
                f" Check {unit}_status, then try removing {unit} again."
            ),
        )
    _check_holder(app, authority, plan)
    ctx.check_cancelled()
    with app.bench_edit(on_worker=True):
        app.check_writable_bench(edits_waiting_ok=True)
        written = _write(app, authority, plan, reason, last_check=ctx.check_cancelled)
    assert isinstance(written, EditResult)  # only an addition may have to ask
    return written


class _NotRead(ToolError):
    """An instrument that answers, with an output that reads neither on nor off."""


_CANT_BE_READ = (Health.ABSENT, Health.QUARANTINED, Health.WEDGED)
_WHEN = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


def _unread(app: App, unit: str) -> bool:
    """Whether ``unit`` has outputs that Beamfind couldn't read when it last tried."""
    state = app.workers[unit].state
    outputs = outputs_of(app, unit) if app.drivers[unit].output_bearing else {}
    if state.health in _CANT_BE_READ:
        return bool(outputs) and state.health_since is not None  # it has been tried
    reads = set(outputs.values())
    return state.health is Health.OK and "unknown" in reads and "on" not in reads


def _still_timed(app: App, unit: str) -> list[str]:
    """What becomes of the timers and stops that a removed ``unit`` still has, or nothing."""
    if (book := app.timer_book(unit)) is None:
        return []
    names, going = outputs_of(app, unit), book.stopping()
    timed = [name for name in names if book.turns_off(name) or name in going]
    if not timed:
        return []
    goes_on = " restart. A timer goes on if the same entry is added again."
    still = f"Beamfind still means to turn {listed(timed)} off, and stops trying at the"
    return [still + goes_on]


def _unread_words(app: App, unit: str) -> str:
    """What the user approves to remove ``unit`` unread: what's known of each output, from
    memory alone, and what Beamfind can't do any more."""
    state, said = app.workers[unit].state, []
    for name in outputs_of(app, unit):
        if name in state.maybe_on:
            known = (
                "last read on, or was being turned on or changed with no reading since"
            )
        elif at := state.off_at.get(name):
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))
            known = f"last read off at {when}, and may have been turned on since"
        else:
            known = "hasn't read off since Beamfind started"
        said.append(f"{name} {known}.")
    if never := [*app.drivers[unit].fixed_outputs()]:
        said.append(f"{listed(never)} can't be read at all.")
    said += _still_timed(app, unit)
    return (
        f"Beamfind can't read {unit} now, so its outputs may be on. {' '.join(said)}"
        " After the restart Beamfind can't turn anything off on it."
    )


def _reads_on(app: App, unit: str) -> list[str]:
    """The outputs that read on while the link works. After a fault that's an old reading."""
    lost = app.workers[unit].state.health in _CANT_BE_READ
    return [] if lost else outputs_on(app, unit)


def _offer(app: App, unit: str) -> str:
    """``_unread_words``, which the call may give from now on."""
    now = _unread_words(app, unit)
    app.offered.setdefault(unit, set()).add(now)
    return now


def _still_so(app: App, unit: str, approved: str) -> bool:
    """Whether the words approved are Beamfind's own and still hold, with no output read on
    since. One may have read off again: then only its time differs."""
    now = _unread_words(app, unit)
    ours = approved in app.offered.get(unit, ())
    same = _WHEN.sub("", approved) == _WHEN.sub("", now)
    return ours and same and not _reads_on(app, unit)


def _check_unread(
    app: App, authority: Authority, plan: _Plan, given: str | None, why: str = ""
) -> None:
    """Refuse unless nobody else holds the unit and the call gives what's known of it.
    ``why`` it couldn't be read."""
    unit = plan.unit
    _check_holder(app, authority, plan)
    if given is not None and _still_so(app, unit, given):
        return
    if on := _reads_on(app, unit):
        why = f"{unit} {listed(on)} reads on now."
    elif given is not None:
        why = "The text in without_reading_outputs isn't what Beamfind knows now."
    raise ToolError(
        f"{why} The bench file is unchanged.",
        unit=unit,
        next_step=f"have the user switch {unit} on and plug it in, turn it off with bench_safe"
        " and try again. If they want it gone without a reading, call this again with"
        f" without_reading_outputs set to this, word for word: {_offer(app, unit)}",
    )


def _retire_unread(app: App, authority: Authority, plan: _Plan) -> None:
    """The last step before the rename: the check again, then the unit retires, in one
    step with the commits that could turn it on."""
    given = plan.unread
    assert given is not None

    def holds(_: object = None) -> bool:
        return _still_so(app, plan.unit, given)

    _check_unread(app, authority, plan, given)
    if not app.retire_if(plan.unit, holds, unread=True):
        _check_unread(app, authority, plan, given)
        raise ToolError(f"{plan.unit} changed just now. The bench file is unchanged.")


def _check_holder(app: App, authority: Authority, plan: _Plan) -> None:
    """Refuse if another session holds the plan's unit (LeaseHeld) or the user took
    its panel back."""
    assert app.leases is not None
    unit = plan.unit
    app.leases.check_write(unit, authority.session)
    taken = app.leases.taken_back(unit)
    if taken is not None:
        raise ToolError(
            f"{taken_back_cause(unit, taken.get('detail'))}, so {_refused(plan)}"
            " until the user approves bench_reclaim"
        )


def _refused(plan: _Plan) -> str:
    if plan.action == "change":
        return "its serial number can't be changed"
    return "it can't be removed"


def _check_never_controlled(app: App, authority: Authority, plan: _Plan) -> None:
    """Refuse unless Beamfind never controlled the plan's unit under its entry, as far
    as its records show: it hasn't passed identity since the service started, no
    service timer stands for it, and the journal, read whole, has no energizing
    operation on it. Its holder is checked as for any removal. Sends nothing."""
    _check_holder(app, authority, plan)
    reason = app.controlled_since_start(plan.unit) or _operated(app, plan)
    if reason is not None:
        raise _controlled(app, plan, reason)


def _retire_never_controlled(app: App, authority: Authority, plan: _Plan) -> None:
    """The last step before the rename: every check again, then the unit retires,
    unless it has passed identity by now (``App.retire_if``)."""
    _check_never_controlled(app, authority, plan)
    if not app.retire_if(plan.unit, lambda state: not state.ever_identified):
        reason = app.controlled_since_start(plan.unit)
        assert reason is not None
        raise _controlled(app, plan, reason)


def _controlled(app: App, plan: _Plan, reason: str) -> ToolError:
    unit = plan.unit
    return ToolError(
        f"Beamfind may have controlled {unit}, so {_refused(plan)}: {reason}",
        next_step=f"remove {unit} and add it again",
    )


def _has_outputs(app: App, unit: str) -> bool:
    """By its loaded driver, or its filed entry's. An unknown one may have some."""
    driver = app.drivers.get(unit)
    entry = app.file_config.units.get(unit)
    if driver is None and entry is not None:
        driver = app.driver_classes.get(entry.driver)
    return driver is None or driver.output_bearing


def _operated(app: App, plan: _Plan) -> str | None:
    """Why an energizing operation may have been on the plan's unit, or None: one
    under its name or serials (loaded, filed or new), even failed; one without a serial,
    unless its name has another instrument's, loaded and filed (blind to one changed by
    hand, or a name reused for another instrument); or a journal that can't be read
    whole. An edit of the bench file sends nothing."""
    assert app.journal is not None

    def entered(name: str) -> list[str | None]:
        entries = (app.config.units.get(name), app.file_config.units.get(name))
        return [None if e is None else e.known_as for e in entries]

    unit = plan.unit
    serials = {*entered(unit), plan.after.get("instrument_serial")}
    try:
        operations = app.journal.operations(whole=True)
    except JournalError as e:
        return f"its journal can't be read whole ({e})"
    for op in operations:
        detail = op["detail"]
        if op["effect"] in _NOT_ENERGIZING or detail.get("kind") == "bench_edit":
            continue
        found = f"the journal has an operation on {{}} ({op['op_id']})"
        if op["unit"] == unit:
            return found.format(unit)
        found_on = _recorded_serials(detail) or entered(op["unit"])
        if None in found_on:
            return f"{found.format(op['unit'])} that doesn't say which serial it was on"
        if both := sorted(serials.intersection(found_on)):
            return found.format(f"serial {both[0]}")
    return None


def _recorded_serials(detail: dict[str, Any]) -> list[str]:
    """The instrument serials an operation recorded: a generator's and a load's turn-on
    or live change, with or without a timer, and a saved supply setup record theirs."""
    found = (detail.get("serial"), detail.get("instrument_serial"))
    return [serial for serial in found if isinstance(serial, str)]


def _check_shown(shown: list[str] | None, expected: list[str]) -> None:
    """Check an addition against the file as prepared, before journaling it."""
    mismatch = (
        "Copy these lines from bench_file_read into shown in this order.\n"
        + "\n".join(expected)
        if expected
        else "This instrument needs no shown lines. Omit shown."
    )
    if problem := checked_text_problem(shown or [], expected, mismatch=mismatch):
        raise ToolError(problem)


def _running_with(app: App, plan: _Plan) -> UnitConfig | None:
    """The running instrument's own entry with the notes on its wiring that the edit
    names, if it changes nothing else: those count at once. What waits for a restart
    goes on waiting, a note that isn't named too."""
    driver, after = app.drivers.get(plan.unit), plan.after
    if plan.action != "change" or driver is None or plan.unit in app.retiring:
        return None
    if any(
        name not in NOTES and not _same(plan.before.get(name), value)
        for name, value in after.items()
    ):
        return None
    unit = driver.unit
    notes = {name: after[name] for name in NOTES if name in after}
    if named := {*after.get("wiring", ()), *({"current_jack"} & after.keys())}:
        given = after.get("wiring_dates", unit.wiring_dates)
        dates = {k: day for k, day in unit.wiring_dates.items() if k not in named}
        notes["wiring_dates"] = dates | {k: given[k] for k in named if k in given}
    if "wiring" in notes:
        notes["wiring"] = unit.wiring | notes["wiring"]
    running = unit.model_copy(update=notes)
    if (
        "wiring_date" in after
    ):  # which would make a text look fresh that isn't the file's
        filed = app.file_config.units[plan.unit]
        wiring = filed.wiring | after.get("wiring", {})
        jack = after.get("current_jack", filed.current_jack)
        if (running.wiring, running.current_jack) != (wiring, jack):
            return None
    return running


def _write(
    app: App,
    authority: Authority,
    plan: _Plan,
    reason: str,
    *,
    last_check: Callable[[], None] | None,
    tool: str = EDIT_TOOL,
) -> EditResult | UsbDevice:
    """Steps 5 to 8: prepare, journal the intent, commit, record the outcome.
    ``last_check`` runs just before the rename, and refuses by raising. An addition is
    checked against its instrument before the intent (``_check_against_instrument``)."""
    file = app.bench_file
    journal = app.journal
    assert file is not None and journal is not None
    unit = plan.unit
    seen: dict[str, UnitConfig | None] = {}

    def edit(doc) -> None:
        if plan.action == "add":
            add_unit(doc, unit, plan.after)
        elif plan.action == "remove":
            remove_unit(doc, unit)
        else:
            for name, value in plan.after.items():
                if name == "wiring":
                    for channel, text in value.items():
                        set_wiring(doc, unit, channel, text)
                elif name == "parts":
                    for part, values in value.items():
                        set_part(doc, unit, part, values)
                elif value is False or value is None or value == {}:
                    # An older release refuses a file with a key it doesn't know, so
                    # `unconfirmed` is there only while it's true. A timer can go too.
                    drop_unit_field(doc, unit, name)
                else:
                    set_unit_field(doc, unit, name, value)

    try:
        candidate = file.prepare(
            "bench_edit",
            edit,
            in_force=app.file_config,
            allowed=partial(_allowed, app, plan, seen),
        )
    except (BenchFileChanged, BenchFileRefused, OSError) as e:
        raise ToolError(str(e)) from e
    if last_check is not None:
        candidate = replace(candidate, check_cancelled=last_check)
    new = candidate.config.units.get(unit)
    old = seen.get("old")
    limits, allow_rules = [], []
    notes: list[str] = []
    if plan.action == "add":
        driver, limits, allow_rules = _addition(app, plan, new)
        _check_shown(plan.shown, limits)
        checked = _check_against_instrument(app, driver)
        if isinstance(checked, UsbDevice):
            return checked
        notes = checked
    elif plan.action == "change" and _place(old) != _place(new):
        driver = _driver_class(app, new.driver)(new, sleep=app.sleep)
        checked = _check_against_instrument(app, driver, adding=False)
        assert isinstance(checked, list)  # only a USBTMC instrument is asked then
        notes = checked
    elif plan.action == "remove" and old is not None and old.limits:
        # An earlier edit may have added or replaced this instrument since startup.
        driver = app.drivers.get(unit)
        if driver is None or driver.unit != old:
            driver = _driver_class(app, old.driver)(old, sleep=app.sleep)
        limits = _limit_lines(driver)
    changes = _change_lines(old, new, limits)
    detail = {
        "kind": "bench_edit",
        "action": plan.action,
        "before": plan.shown_before,
        "after": plan.shown_after,
        **({} if plan.unread is None else {"without_reading_outputs": plan.unread}),
        "reason": reason,
        "sha256_before": candidate.sha256_before,
        "sha256_after": candidate.sha256_after,
    }
    op_id = journal.new_op_id()
    try:
        journal.intent(
            op_id,
            session=authority.session,
            label=authority.label,
            unit=unit,
            generation=0,
            effect=Effect.ENERGIZE if tool == EDIT_TOOL else Effect.CONFIGURE,
            route="prompt" if tool == EDIT_TOOL else "none",
            grant_id=None,
            channels=[],
            values={},
            detail=detail,
            tool=tool,
        )
    except JournalError as e:
        _journal_failed(journal, op_id, f"couldn't journal the intent: {e}")
        raise ToolError(
            "Beamfind couldn't record the planned change, so the bench file is"
            f" unchanged. {e}"
        ) from e
    status: Literal["done", "failed", "unknown"] = "unknown"
    outcome: dict[str, Any] = {"file": "unchanged"}
    try:
        running = _running_with(app, plan)
        written = app.commit_edit(candidate, op_id, unit, plan.action, running)
    except Cancelled:
        status, outcome["reason"] = "failed", "cancelled"
        raise
    except RenamedButUnfinished as e:
        outcome = {"file": "renamed", "reason": str(e)}
        raise ToolError(f"{app.frozen_notice()}") from e
    except (BenchFileChanged, BenchFileRefused, OSError, ToolError, LeaseHeld) as e:
        status, outcome["reason"] = "failed", str(e)
        if isinstance(e, (ToolError, LeaseHeld)):
            raise
        raise ToolError(str(e)) from e
    except BaseException as e:
        outcome = {"file": "unknown", "reason": describe_error(e)}
        raise
    else:
        status = "done"
        outcome = {"file": "written", "history": str(written.history)}
    finally:
        try:
            journal.outcome(op_id, status, outcome)
        except JournalError as e:
            log.error("couldn't journal the outcome of %s: %s", op_id, e)
            notes.append(f"Beamfind couldn't record the result of change {op_id}. {e}")
    if plan.action == "remove" and plan.unread is None and unit in app.workers:
        notes += _still_timed(app, unit)  # else the user has approved it
    next_step = _change(app, plan) + TO_APPLY
    if running is not None:
        more = TO_APPLY if app.waiting_for_restart else ""
        next_step = f"{NOTES_COUNT}.{more}" if more else f"{NOTES_COUNT}, {NO_RESTART}"
    return EditResult(
        action=plan.action,
        unit=unit,
        changes=changes,
        op_id=op_id,
        history=str(written.history),
        waiting_for_restart=list(app.waiting_for_restart),
        next=next_step,
        allow_rules=allow_rules,
        notes=notes,
    )


def _place(entry: UnitConfig) -> tuple[str | None, ...]:
    """Where an entry says its instrument is, if that can be changed."""
    return entry.usb_port, entry.address, entry.link


def _journal_failed(journal: Journal, op_id: str, reason: str) -> None:
    try:
        journal.outcome(op_id, "failed", {"reason": reason})
    except JournalError as e:
        log.error("couldn't journal operation %s as failed: %s", op_id, e)


def _allowed(
    app: App,
    plan: _Plan,
    seen: dict[str, UnitConfig | None],
    in_force: BenchConfig,
    candidate: BenchConfig,
) -> str | None:
    """Step 5's check, under the writer's lock, against the file's configuration as
    published there (``file_config``): ``before`` against its values as loaded, an
    addition's name and USB serial or any new port against the other instruments, and
    the candidate against the file with exactly this edit made."""
    current = app.file_config
    unit = plan.unit
    old = current.units.get(unit)
    seen["old"] = old
    if plan.action == "add":
        if old is not None:
            return f"{unit} is already in the bench file"
        taken = _serial_taken(current, plan.after.get("usb_serial", "").strip())
        if taken is not None:
            return taken
        try:
            added = UnitConfig.model_validate({"name": unit, **plan.after})
        except ValueError as e:
            return f"{unit}'s table isn't valid: {e}"
        units = {**current.units, unit: added}
    else:
        if old is None:
            return f"{unit} isn't in the bench file"
        problems = _mismatches(plan, old)
        if problems:
            return (
                "before doesn't match the bench file, so nothing was written: "
                + "; ".join(problems)
            )
        if plan.action == "remove":
            units = {name: kept for name, kept in current.units.items() if name != unit}
        else:
            tables = ("parts", "wiring")
            update = {name: v for name, v in plan.after.items() if name not in tables}
            if "parts" in plan.after:
                parts = old.model_dump()["parts"] if old.parts else {}
                parts |= plan.after["parts"]
                update["parts"] = {
                    name: Part.model_validate(values)
                    for name, values in parts.items()
                    if values is not None
                }
            if "wiring" in plan.after:
                update["wiring"] = old.wiring | plan.after["wiring"]
            units = {**current.units, unit: old.model_copy(update=update)}
    port = plan.after.get("usb_port")
    if port is not None and (old is None or old.usb_port != port):
        for name, other in current.units.items():
            if other.usb_port == port:
                return f"{name} already uses USB port {port}. Each instrument needs its own."
    if (running := _running_with(app, plan)) is not None:
        try:
            app.drivers[unit].check_notes(running)
        except ConfigError as e:
            return str(e)
    if candidate != current.model_copy(update={"units": units}):
        return (
            f"The edit for {unit} would also change other settings, so Beamfind"
            " left the file unchanged."
        )
    return None


def _mismatches(plan: _Plan, old: UnitConfig) -> list[str]:
    """Where ``before`` differs from ``old``, the unit as loaded. A removal's
    before is the whole table: every field, but limits or wiring the file leaves
    empty, and optional fields it leaves out (``OPTIONAL_FIELDS``)."""
    loaded = old.model_dump(exclude={"name"})
    given = plan.before
    problems = []
    if plan.action == "change":  # it isn't there unless it's true
        loaded.setdefault("unconfirmed", False)
    if plan.action == "remove":
        problems.extend(
            f"{name} is missing. To remove {plan.unit}, copy all its settings"
            " from bench_file_read into before"
            for name in _FIELDS
            if name not in given
            and not (name in _TABLES and not loaded.get(name))
            and loaded.get(name) is not None
        )
    for name, value in given.items():
        if name in ("parts", "wiring") and plan.action == "change":
            for channel, text in value.items():
                have = loaded.get(name, {}).get(channel, _ABSENT)
                if text is None:
                    if have is not _ABSENT:
                        problems.append(
                            f"{name}.{channel} is {_shown(have)} in the bench file,"
                            " not absent"
                        )
                elif have is _ABSENT or not _same(text, have):
                    problems.append(_differs(f"{name}.{channel}", have, text))
        else:
            problems.extend(_differences(name, value, loaded.get(name)))
    return problems


def _differences(path: str, given: object, loaded: object) -> list[str]:
    if isinstance(given, dict) and isinstance(loaded, dict):
        found = []
        for key, value in given.items():
            if key in loaded:
                found.extend(_differences(f"{path}.{key}", value, loaded[key]))
            else:
                found.append(_differs(f"{path}.{key}", _ABSENT, value))
        found.extend(
            f"{path}.{key} is {_shown(value)} in the bench file, and before leaves it"
            " out"
            for key, value in loaded.items()
            if key not in given
        )
        return found
    return [] if _same(given, loaded) else [_differs(path, loaded, given)]


def _differs(path: str, loaded: object, given: object) -> str:
    return f"{path} is {_shown(loaded)} in the bench file, not {_shown(given)}"


def _same(given: object, loaded: object) -> bool:
    """Whether two values are the same as loaded values: numbers by value (5 is
    5.0), but a boolean only as a boolean; dates, text and tables as themselves."""
    if isinstance(given, bool) or isinstance(loaded, bool):
        return type(given) is type(loaded) and given == loaded
    if isinstance(given, (int, float)) and isinstance(loaded, (int, float)):
        return given == loaded
    if isinstance(given, dict) and isinstance(loaded, dict):
        return given.keys() == loaded.keys() and all(
            _same(value, loaded[key]) for key, value in given.items()
        )
    return type(given) is type(loaded) and given == loaded


def _shown(value: object) -> str:
    if value is _ABSENT or value is None:
        return "(absent)"
    if isinstance(value, date):
        value = value.isoformat()
    return json.dumps(value, ensure_ascii=False, default=str)


def _change_lines(
    old: UnitConfig | None, new: UnitConfig | None, limits: list[str]
) -> list[str]:
    """One line for each value the edit changed, a table's by its key."""
    was = {} if old is None else old.model_dump(exclude={"name"})
    now = {} if new is None else new.model_dump(exclude={"name"})
    lines = []
    for name in _FIELDS:
        if name == "limits" and limits:
            for line in limits:
                a, b = ("(absent)", line) if old is None else (line, "(absent)")
                lines.append(f"limits: {a} → {b}")
            continue
        if name in _TABLES:
            before, after = was.get(name, {}), now.get(name, {})
            keys = [*before, *(key for key in after if key not in before)]
            pairs = [
                (f"{name}.{key}", before.get(key, _ABSENT), after.get(key, _ABSENT))
                for key in keys
            ]
        else:
            # An optional field a unit leaves out is None: absent, as in its table.
            pairs = [(name, _given(was, name), _given(now, name))]
        lines.extend(
            f"{path}: {_shown(a)} → {_shown(b)}"
            for path, a, b in pairs
            if (a is _ABSENT) != (b is _ABSENT)
            or (a is not _ABSENT and not _same(a, b))
        )
    return lines


def _given(fields: dict[str, Any], name: str) -> object:
    value = fields.get(name, _ABSENT)
    return _ABSENT if value is None else value


def _addition(
    app: App, plan: _Plan, unit: UnitConfig | None
) -> tuple[Driver, list[str], list[str]]:
    """The added instrument's driver, limit lines and Claude Code allow rules."""
    from beamfind.server import SERVER_NAME

    assert plan.driver is not None and unit is not None
    try:
        driver = plan.driver(unit, sleep=app.sleep)
        specs = driver.tool_specs(unit.name)
    except Exception as e:
        raise ToolError(
            f"Beamfind couldn't list the tools for {unit.name} using the"
            f" {plan.driver.model} driver. The bench file is unchanged."
            f" {describe_error(e)}"
        ) from e
    names = sorted(spec.name for spec in specs if not spec.marked)
    # The stops first: setup offers those before anything can be turned on.
    turn_off = f"{unit.name}_{driver.turn_off_suffix}"
    stops = ["bench_safe", *(name for name in names if name == turn_off)]
    names = [*stops, *(name for name in names if name != turn_off)]
    rules = [f"mcp__{SERVER_NAME}__{name}" for name in names]
    return driver, _limit_lines(driver), rules


def _change(app: App, plan: _Plan) -> str:
    """What a written edit changed, and what that means until the restart."""
    unit = plan.unit
    if plan.action == "add":
        change = f"{unit} is in the bench file. Its tools load at the next restart."
    elif plan.action == "remove":
        driver = app.drivers.get(unit)
        if driver is None:
            change = (
                f"Removed {unit} from the bench file. Beamfind never loaded it, so"
                " it has no tools to use."
            )
        elif plan.unread is not None:
            change = f"Removed {unit} from the bench file. {_still_usable(True)} {LEFT_UNREAD}"
        else:
            change = (
                f"Removed {unit} from the bench file."
                f" {_still_usable(driver.output_bearing)}"
            )
    else:
        change = f"{unit} keeps its current settings until the restart."
        if plan.never_controlled:
            change += " After it, every call still needs a reply with the new serial."
            if _has_outputs(app, unit):
                change += f" {_never_controlled(unit)}"
    return change


def _never_controlled(unit: str) -> str:
    return (
        f"As far as its records show, Beamfind never controlled {unit}'s outputs under"
        " this entry. This edit didn't read them, so they could be on: look at the"
        " instrument."
    )


async def _bench_file_edit(call: CallContext, args: EditArgs) -> EditResult:
    done = await _edit(call, args)
    # Only an edit that was written gets here, with nothing of it still held.
    if args.restart and done.waiting_for_restart:
        await _restart_after(call, done)
    return done


async def _restart_after(call: CallContext, done: EditResult) -> None:
    """The last step of a written edit whose call asked for a restart: bench_restart's
    own (``App.restart``), counting out this one call. ``done`` then says that the edit
    is saved, whether Beamfind is restarting, and what to do next. Never an error: the
    edit stands whatever happens here."""
    app = call.app
    answer: dict[str, Any] = {"restarting": False, "reasons": [CHECK_FAILED]}
    release = ""
    try:
        if app.restart is None:
            answer["reasons"] = [NOT_ACTIVATED]
        else:
            answer = await app.restart(session=call.session, own_call=EDIT_TOOL)
        if not answer["restarting"]:
            me = call.session.public_id
            if release := await _to_give_back(app, me, answer["reasons"]):
                release = f" {release}"
    except Exception:
        log.exception("%s: the edit is saved, but its restart check failed", EDIT_TOOL)
    unit = done.unit
    warned = LEFT_UNREAD if done.action == "remove" else _never_controlled(unit)
    change, unread, _ = done.next.removesuffix(TO_APPLY).partition(f" {warned}")
    done.restarting = answer["restarting"]
    done.waiting_for_restart = list(app.waiting_for_restart)
    saved = {
        "add": f"{unit} is saved in the bench file",
        "change": f"The change to {unit} is saved in the bench file",
        "remove": f"{unit} is removed from the bench file",
    }[done.action]
    if done.restarting:
        done.saved = f"{saved}, and Beamfind is restarting to apply it.{unread}"
        done.unreached = answer.get("unreached", [])
        done.left = answer.get("left", [])
        done.next = RESTART_NEXT
        return
    done.saved = (
        f"{saved}, but Beamfind hasn't restarted to apply it. Don't send it again."
        f"{unread}"
    )
    done.reasons = answer["reasons"]
    done.next = (
        "Tell the user what reasons lists, and wait until it has ended."
        f"{release} Then call bench_restart."
        f" {LIMITS_UNAVAILABLE} A command that a reason gives for the lab machine is"
        f" the user's to run, not yours. {change}"
    )


async def _edit(call: CallContext, args: EditArgs) -> EditResult:
    """bench_file_edit's own work: the file written and journaled, or an error."""
    app = call.app
    if call.authority.route != "prompt":
        raise ToolError(PROMPT_ONLY)
    action, unread = _action(args), None
    worker = app.workers.get(args.instrument)
    driver = app.drivers.get(args.instrument)
    if (
        action == "remove"
        and worker is not None
        and driver is not None
        and driver.output_bearing
        and args.instrument not in app.removed  # else added since, and never used
    ):
        plan = _planned(app, args, action)  # a removal's checks read nothing
        try:
            return await worker.submit(
                partial(
                    _remove_on_worker, app, call.authority, args.reason, plan, driver
                ),
                label="bench_file_edit",
                authority=call.authority,
                writes=False,
                deadline_s=EDIT_DEADLINE_S,
                only_reads_outputs=True,
            )
        except Cancelled, LeaseHeld, Refused:  # nobody tried to read it
            raise
        except Exception as error:  # whatever its link raises, as for an empty USB port
            if isinstance(error, _NotRead):
                unread = error.what
            elif _unread(app, args.instrument) and not app.draining:
                why = str(error).partition("\n")[0].rstrip(".")
                unread = f"Beamfind can't read {args.instrument} now: {why}."
            else:
                raise
    edit = partial(_edit_in_thread, app, call.authority, args, action, unread)
    done = await anyio.to_thread.run_sync(edit, limiter=app.setup_limiter)
    if isinstance(done, EditResult):
        return done
    # An addition whose instrument must be asked first.
    ask = partial(_ask_to_add, app, call.authority.session, done)
    notes, needed = await anyio.to_thread.run_sync(ask, limiter=app.identify_limiter)
    try:
        done = await anyio.to_thread.run_sync(edit, limiter=app.setup_limiter)
        if isinstance(done, UsbDevice):
            raise ToolError(
                f"{UNCHANGED} The instrument was plugged in again as Beamfind asked it,"
                " or its answer couldn't be recorded.",
                next_step="call bench_scan, then try again",
            )
    except ToolError as e:
        what = " ".join([f"{e.what.rstrip('.')}.", *needed])
        raise ToolError(what, next_step=e.next_step) from e
    done.notes = [*notes, *done.notes]
    return done


# bench_wiring


class WiringArgs(ToolInput):
    instrument: str = Field(description="The instrument's name under [units]")
    wiring: dict[Channel, WiringText] = Field(
        default_factory=dict,
        description='The notes to write, such as {"CH1": "scope CH2"}',
    )
    current_jack: StrictStr | None = Field(
        None, description="For a meter whose entry has it: the jack that's wired"
    )


class WiringResult(ToolResult):
    said: str
    wiring: dict[str, str] = Field(description="All its notes, each with its date")
    history: str = Field(description="The copy kept of the file as it was before")


async def _bench_wiring(call: CallContext, args: WiringArgs) -> WiringResult:
    write = partial(_write_notes, call.app, call.authority, args)
    return await anyio.to_thread.run_sync(write, limiter=call.app.setup_limiter)


def _write_notes(app: App, authority: Authority, args: WiringArgs) -> WiringResult:
    """The notes as given, with today's date. Nothing is asked of the instrument, so
    neither its being off nor the user at its panel matters."""
    unit = args.instrument
    after: dict[str, Any] = {"wiring": dict(args.wiring)} if args.wiring else {}
    if args.current_jack is not None:
        after["current_jack"] = args.current_jack
    if not after:
        raise ToolError("Give the notes to write, or current_jack.")
    with app.bench_edit(on_worker=False):
        app.check_writable_bench(edits_waiting_ok=True)
        assert app.leases is not None
        app.leases.check_write(unit, authority.session)
        filed, driver = app.file_config.units.get(unit), app.drivers.get(unit)
        if filed is None:
            raise ToolError(f"{unit} isn't in the bench file")
        if driver is None or unit in app.retiring:  # added since the service started
            driver = _driver_class(app, filed.driver)(filed, sleep=app.sleep)
        names = list(dict.fromkeys([*filed.wiring, *driver.places_to_note()]))
        if unknown := [name for name in args.wiring if name not in names]:
            raise ToolError(
                f"{unit} has no note for {listed(unknown)}. Its notes are {listed(names)}."
            )
        if "current_jack" in after and filed.current_jack is None:
            raise ToolError(f"{unit}'s entry has no current_jack")
        before: dict[str, Any] = {"current_jack": filed.current_jack}
        before["wiring"] = {name: filed.wiring.get(name) for name in args.wiring}
        before = {name: before[name] for name in after}
        worker = app.workers.get(unit)
        count = worker.state.rewired if worker else 0
        today = date.fromtimestamp(app.wall())
        dates = dict.fromkeys([*args.wiring, *(after.keys() - {"wiring"})], today)
        after["wiring_dates"] = filed.wiring_dates | dates
        if before | {"wiring_dates": filed.wiring_dates} == after:
            raise ToolError(f"{unit}'s notes say that already, with today's date.")
        shown = {k: v for k, v in after.items() if k != "wiring_dates"}
        plan = _Plan("change", unit, before, after, before, shown)
        done = _write(app, authority, plan, "", last_check=None, tool="bench_wiring")
        assert isinstance(done, EditResult)
        now = app.file_config.units[unit]
    said = [f"{name} goes to {text}" for name, text in args.wiring.items()]
    if args.current_jack is not None:
        said.append(f"current_jack is {args.current_jack}")
    if not done.next.startswith(NOTES_COUNT):
        ends = "They count once Beamfind has restarted."
    elif worker.state.rewired != count:
        ends = f"They count from now on. Every approval that covered {unit} has ended."
    else:
        ends = "Nothing else has changed, so approvals stand."
    notes = now.wiring | (
        {"current_jack": now.current_jack} if now.current_jack else {}
    )
    return WiringResult(
        said=f"{unit}'s notes as of {today}: {', '.join(said)}. {ends}",
        notes=done.notes,
        wiring={name: f"{text} ({now.noted_on(name)})" for name, text in notes.items()},
        history=done.history,
    )


# bench_restart


class RestartResult(ToolResult):
    applies: list[str] = Field(description="The bench file edits the restart loads")
    unreached: list[str] = Field(
        description="Each instrument Beamfind couldn't reach, and whether its outputs"
        " may be on. Tell the user"
    )
    left: list[str] = Field(
        description="Each output that's on or unknown and isn't Beamfind's. The restart"
        " leaves it as it is"
    )
    next: str


async def _bench_restart(call: CallContext, args: NoArgs) -> RestartResult:
    app = call.app
    restart = app.restart
    if restart is None:
        raise ToolError(NOT_ACTIVATED)
    answer = await restart(session=call.session)
    if not answer["restarting"]:
        raise await _restart_refused(app, call.session.public_id, answer["reasons"])
    return RestartResult(
        applies=list(app.waiting_for_restart),
        unreached=answer.get("unreached", []),
        left=answer.get("left", []),
        next=RESTART_NEXT,
    )


async def _restart_refused(app: App, me: str, reasons: list[str]) -> ToolError:
    """The refusal listing every reason, and, if one is a lease or a grant of the
    caller's, how bench_release ends it."""
    release = await _to_give_back(app, me, reasons)
    return ToolError(
        f"Beamfind can't restart now: {'; '.join(reasons)}",
        next_step=f"{release} Then try bench_restart again." if release else None,
    )


async def _to_give_back(app: App, me: str, reasons: list[str]) -> str:
    """What bench_release has to end for the caller: its leases and its grant among
    ``reasons``, or nothing."""
    said = []
    if held := await _held_by(app, me, reasons):
        said.append(f"This session holds {', '.join(held)}: call bench_release.")
    mine = [g["id"] for g in app.arming.snapshot() if g["session_id"] == me]
    if any(r.startswith(f"arming grant {i} ") for r in reasons for i in mine):
        said.append(
            "This session has an arming grant. Only once its whole test is over, call"
            " bench_release with end_approval=true, naming any instrument. During a"
            " test, tell the user before you give it up."
        )
    return " ".join(said)


async def _held_by(app: App, me: str, reasons: list[str]) -> list[str]:
    """The instruments whose lease is among ``reasons`` and is the caller's, so one
    that bench_release can end, as it counts them."""
    if not any(": held by " in reason for reason in reasons):
        return []  # nor does the answer wait on leases that couldn't be read
    assert app.leases is not None
    entries = await app.lease_call(app.leases.snapshot)
    return sorted(
        {
            e["unit"]
            for e in entries
            if e["holder_id"] == me
            and e["until_epoch"] is not None
            and any(r.startswith(f"{e['unit']}: held by ") for r in reasons)
        }
    )


def setup_tool_specs(app: App) -> list[ToolSpec]:
    """The setup tools for the bench's registry."""
    return [
        ToolSpec(
            name="bench_scan",
            title="List USB instruments and serial cables",
            description=(
                "List USB instruments and USB-serial cables on the lab machine"
                " without sending them anything. Only instruments using the USB"
                " test and measurement standard (USBTMC) appear. The models"
                " listed are possibilities. Use the USB serial number for setup."
                " Don't assume it matches the instrument's own serial number."
                " Each one's note says whether bench_identify can ask it who it is,"
                " and if not, why and what to do. support_request is text the user can"
                " send to ask for support."
                " bench_scan lists USB-serial cables separately without opening"
                " their ports. It can't identify the instrument at the other end."
                " It also lists the supported models and the bench file's state."
            ),
            input_model=NoArgs,
            output_model=ScanResult,
            effect=Effect.PASSIVE,
            read_only=True,
            always_load=False,
            handler=_bench_scan,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_identify",
            title="Ask USB instruments who they are",
            description=(
                "Ask USB instruments that aren't in the bench file who they are, so they"
                " can be added. First ask the user whether any other program is using"
                " them. Name each by its usb_path and devnum from bench_scan. The result"
                " gives each one's model, serial number and firmware, whether Beamfind was"
                " tried on a real one, a suggested name, and what to add it with and still"
                " ask the user for. Nothing is set or turned on. Beamfind sends only what it needs to"
                " identify the model. For a Tektronix AFG2021 that takes about six seconds"
                " and also reads its error list, which empties it: the result gives any"
                " errors that were there. An instrument that doesn't answer in full, or"
                " whose answer Beamfind can't use, isn't asked again until its USB cable is"
                " unplugged and plugged in again. This never asks an instrument in the bench"
                " file, one that no driver lists or anything on a serial cable. For a UsbGpib,"
                " a GPIB adapter that bench_scan names, first ask the user which instrument is"
                " behind it, and give its driver. Another driver asks another question, so name"
                " one only if the user did. One that has"
                " answered since it was plugged in isn't asked twice: the result gives its"
                " earlier answer and when that was."
            ),
            input_model=IdentifyArgs,
            output_model=IdentifyResult,
            effect=Effect.CONFIGURE,
            read_only=False,
            always_load=False,
            handler=_bench_identify,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_identify_port",
            title="Ask what's on a serial port who it is",
            description=(
                "Open one serial port and ask what's on it who it is."
                " The user approves each call in Claude Code. Beamfind opens that port,"
                " sends what sends says, closes it, and turns nothing on. It can't tell"
                " what's on a cable, and opening a port or sending to it can reset or"
                " disturb a board, so first ask the user what's on the cable, and whether"
                " any other program uses the port. Take the line settings from the"
                " instrument's own menu. For any that the user doesn't know, offer the"
                " factory's and say that's what it is. Copy port (its node) and"
                " cable from serial_ports in bench_scan, and sends and note from the row"
                f" in supported that lists the instrument's model. {GIVE_SPEEDS}"
                " One approval then covers them all."
                " Give the arguments in the order listed, so that what matters most is"
                " nearest the choices in the prompt. A port that"
                " the bench file or a connection has is refused, and so is any call whose"
                " cable has changed or whose sends or note differ. The result gives the"
                " model, serial number and firmware, a suggested name, and what to add it"
                " with and still ask the user for. bench_file_edit needs this answer"
                " before it adds a serial instrument or moves it to another port, with the"
                " same cable, driver and line settings. If there's no answer, do what"
                " reason says: another call needs another approval."
            ),
            input_model=IdentifyPortArgs,
            output_model=IdentifyPortResult,
            effect=Effect.ENERGIZE,
            read_only=False,
            always_load=False,
            handler=_bench_identify_port,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_file_read",
            title="Show Beamfind's copy of the instrument settings",
            description=(
                "Show the instrument settings Beamfind last loaded or saved."
                " The result includes the file path, edits awaiting restart and whether"
                " the file changed on disk. Hand edits appear only after a restart. This sends"
                " nothing to any instrument. To preview a new generator's or load's limits,"
                " give its driver and limits in proposed."
            ),
            input_model=ReadArgs,
            output_model=BenchFileView,
            effect=Effect.PASSIVE,
            read_only=True,
            always_load=False,
            handler=_bench_file_read,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_file_edit",
            title="Edit an instrument's bench settings",
            description=(
                "Add, change or remove one instrument in the bench file."
                " Until restart, Beamfind blocks all limits tools and refuses to turn"
                " on outputs of removed instruments. The user approves each edit in"
                " Claude Code. To add an instrument, put all its settings in after"
                " and omit before. Copy any"
                " shown lines from bench_file_read for the proposed limits. A USB"
                " instrument must be plugged in: its entry is refused if it isn't what the"
                " instrument says it is. If it hasn't said so since it was plugged in, the"
                " add asks it once, as bench_identify does. An instrument on a serial"
                " cable must have answered bench_identify_port first, and one on the"
                " network, or behind an adapter there, bench_identify_network. To remove"
                " an instrument, turn its outputs off, copy all its settings from"
                " bench_file_read into before and omit after. If it can't be read, such as one"
                " that's gone or broken, without_reading_outputs says how. Correct"
                " wiring and current_jack with bench_wiring. To change parts,"
                " wiring_date, fixture_revision, timer_default_s or a"
                " serial instrument's usb_port or line settings, or a network one's address or"
                " link, copy the current values from"
                " bench_file_read into before and put the new values for the same"
                " fields in after. Change limits only with the instrument's limits"
                " tools. To correct a wrong instrument_serial, change it the same way."
                " That works only if the instrument hasn't passed its identity check"
                " since Beamfind started, no timer stands for it and the journal shows no"
                " energizing operation on it. To change any other serial, the"
                " driver or a cable's USB IDs, remove the instrument and add it again."
                " Settings stay in effect until Beamfind restarts: set restart, or call"
                " bench_restart. Only notes on wiring count at once. After a removal or a"
                " corrected serial, use only readings and turn-offs until then. Beamfind"
                " blocks changes that need approval even under a grant, but some settings"
                " can still change."
            ),
            input_model=EditArgs,
            output_model=EditResult,
            effect=Effect.ENERGIZE,
            read_only=False,
            always_load=False,
            handler=_bench_file_edit,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_wiring",
            title="Correct what an instrument is connected to",
            description=(
                "Write down what an instrument's channels, sockets and current jack are"
                " connected to, as the user tells you, with today's date. It counts at"
                " once, without a restart, also while the instrument is off, and sends"
                " nothing to it. Give only the notes that changed or that the user has"
                " just confirmed, by their names in bench_file_read. Never write what you"
                " only suppose. A changed note ends every approval that covers the"
                " instrument. Limits, a relay switch's parts and addresses aren't notes:"
                " they have tools of their own."
            ),
            input_model=WiringArgs,
            output_model=WiringResult,
            effect=Effect.CONFIGURE,
            read_only=False,
            always_load=False,
            handler=_bench_wiring,
            unit=None,
            targets=lambda args: [],
        ),
        ToolSpec(
            name="bench_restart",
            title="Restart Beamfind",
            description=(
                "Restart Beamfind to load the new instrument list and settings."
                " A restart waits for what Beamfind itself is doing: a call that runs, a"
                " reservation, an arming grant, a timer, a stop under way, an instrument"
                " set aside after a fault, and an output that Beamfind turned on or changed"
                " live. An output that the user turned on stays as it is, and an instrument"
                " that's switched off holds nothing up. The result names both. Never turn"
                " off the user's output for a restart. Checking and restarting"
                " take the panel of a load or a Keithley supply that nobody holds for a"
                " moment, which can cancel an entry there. Use bench_release to"
                " give back any instrument this session holds, and with end_approval to"
                " end its arming grant, but only once its whole test is over: during a"
                " test, tell the user first. The service stops and"
                " closes its connections to the instruments. When it starts again,"
                " it reconnects to each instrument in the bench file, checks its"
                " identity and applies the file's settings, including approved limits."
                " A requested voltage cap can lower the voltage setting on a channel"
                " that's off. If the file was edited by hand, only the user should"
                " run beamfind restart on the lab machine. After Claude Code"
                " reconnects automatically, check bench_status. Ask the user to"
                " type /mcp, pick beamfind and choose Reconnect to see new tools."
            ),
            input_model=NoArgs,
            output_model=RestartResult,
            effect=Effect.CONFIGURE,
            read_only=False,
            always_load=False,
            handler=_bench_restart,
            unit=None,
            targets=lambda args: [],
        ),
    ]
