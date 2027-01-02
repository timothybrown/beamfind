"""The bench file (Design 6): each unit's driver, serials, limits and declared wiring."""

import re
import tomllib
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

UNIT_NAME = re.compile(r"[a-z][a-z0-9]{1,15}")
# One field of an *IDN? reply as the instrument sends it: printable ASCII, with no
# spaces and no commas (which separate the fields), and no longer than a serial
# number gets (a simulated unit's reply must stay within a reply's limit).
IDN_FIELD = re.compile(r"[\x21-\x2b\x2d-\x7e]{1,64}")
# The words of the built-in tool prefixes bench_, capture_, command_ and job_.
RESERVED_UNIT_NAMES = frozenset({"bench", "capture", "command", "job"})

# The rates a serial unit's line can run at: the standard ones from 300 to 115200 baud.
BAUD_RATES = (300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)
# A serial instrument needs all these settings plus the cable's serial or port.
SERIAL_FIELDS = (
    "usb_vid",
    "usb_pid",
    "baud",
    "data_bits",
    "parity",
    "stop_bits",
    "flow_control",
)
# Those that must match the instrument's own.
LINE_FIELDS = SERIAL_FIELDS[2:]
# An instrument behind a network adapter needs these, and no other cable or serial. One on
# a network port of its own has only the first, and its own serial number.
NETWORK_FIELDS = ("address", "link", "gateway_serial")
# What the user has noted of how an instrument is connected.
NOTES = ("wiring", "wiring_date", "wiring_dates", "current_jack")
# The fields that are None unless the unit's driver uses them. None is never written
# into a unit's table, nor shown as a value.
OPTIONAL_FIELDS = (*SERIAL_FIELDS, "current_jack", "usb_port", *NETWORK_FIELDS)


@dataclass(frozen=True)
class EntryKind:
    """What an entry says of how its instrument is reached. ``needs`` are the fields that
    say it, ``may`` those that a driver of this kind can also take, and ``fixed`` those
    that are changed only by removing the instrument and adding it again."""

    connects_by: Literal["USB", "serial cable", "network", "AR488", "UsbGpib"]
    how: str
    needs: tuple[str, ...]
    may: tuple[str, ...]
    fixed: tuple[str, ...]

    def not_its(self, given: Iterable[str]) -> list[str]:
        """Which of ``given`` say how another kind of instrument is reached."""
        others = {"usb_serial", "instrument_serial", *OPTIONAL_FIELDS}
        return [name for name in given if name in others - {*self.needs, *self.may}]


# By the kind of link (``Link.kind``).
ENTRY_KINDS = {
    "usbtmc": EntryKind(
        "USB",
        "by USBTMC",
        needs=("usb_serial", "instrument_serial"),
        may=("current_jack",),
        fixed=("usb_serial",),
    ),
    "serial": EntryKind(
        "serial cable",
        "through a USB-serial cable",
        needs=("usb_serial", "instrument_serial", *SERIAL_FIELDS),
        may=("usb_port", "current_jack"),
        fixed=("usb_serial", "usb_vid", "usb_pid"),
    ),
    "network": EntryKind(
        "network",
        "by its own network port",
        needs=("address", "instrument_serial"),
        may=("current_jack",),
        fixed=(),
    ),
    "adapter": EntryKind(
        "network",
        "through a network adapter",
        needs=NETWORK_FIELDS,
        may=("current_jack",),
        fixed=("gateway_serial",),
    ),
    "ar488": EntryKind(
        "AR488",
        "through an AR488 on USB",
        needs=("usb_vid", "usb_pid", "link"),
        may=("usb_serial", "usb_port", "gateway_serial"),
        fixed=("usb_serial", "usb_vid", "usb_pid", "link", "gateway_serial"),
    ),
    "usbgpib": EntryKind(
        "UsbGpib",
        "through a UsbGpib on USB",
        needs=("usb_serial", "link"),
        may=(),
        fixed=("usb_serial", "link"),
    ),
}

Kind = Literal["usbtmc", "serial", "network", "adapter", "ar488", "usbgpib"]
# Those that lead to an instrument on a GPIB bus.
BEHIND_ADAPTER = frozenset({"adapter", "ar488", "usbgpib"})
# What a prompt says can fail between Beamfind and an instrument. Any other link is USB.
CAN_FAIL = {
    "network": ("the network",),
    "adapter": ("the network", "the GPIB adapter"),
    "ar488": ("USB", "the GPIB adapter"),
    "usbgpib": ("USB", "the GPIB adapter"),
}


def entry_kind(given: Iterable[str]) -> Kind:
    """The kind of link that an entry with these fields is for."""
    names = set(given)
    if "link" in names and names & {"usb_vid", "usb_pid", "usb_port"}:
        return "ar488"
    if {"link", "usb_serial"} <= names and not names & {"address", "gateway_serial"}:
        return "usbgpib"
    if names & {"link", "gateway_serial"}:
        return "adapter"
    if "address" in names:
        return "network"
    return "serial" if names & {"usb_port", *SERIAL_FIELDS} else "usbtmc"


# Limits are finite and not negative: a NaN limit would pass every comparison with a maximum.
# Strict, so true or "0.5" is refused; a TOML integer is still accepted.
Magnitude = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


def _absolute(path: Path) -> Path:
    """Expand a leading ~ or ~user, then insist on an absolute path."""
    try:
        expanded = path.expanduser()
    except RuntimeError as e:  # ~user for an unknown user, or no home directory
        raise ValueError(f"can't expand {str(path)!r}: {e}") from e
    if not expanded.is_absolute():
        raise ValueError(f"{str(path)!r} isn't an absolute path")
    return expanded


AbsolutePath = Annotated[Path, AfterValidator(_absolute)]


def ipv4(address: str) -> str:
    """Numbers only: a name could lead to another adapter tomorrow."""
    try:
        return str(IPv4Address(address))
    except ValueError as e:
        raise ValueError(
            f"{address!r} isn't an IPv4 address, such as 192.0.2.10"
        ) from e


def _one_of[T](allowed: tuple[T, ...]) -> AfterValidator:
    def check(value: T) -> T:
        if value not in allowed:
            raise ValueError(f"{value!r} isn't one of {', '.join(map(str, allowed))}")
        return value

    return AfterValidator(check)


# A USB vendor or product ID as sysfs shows it: four lower-case hex digits.
UsbId = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{4}$")]
# A sysfs device name, such as 1-6.6. Each hub adds a port number.
UsbPort = Annotated[
    str, Field(strict=True, pattern=r"^[1-9][0-9]*-[1-9][0-9]*(\.[1-9][0-9]*)*$")
]


# An address on a GPIB bus, as a VXI-11 adapter takes it (VXI-11.2, B.1.1 and B.1.2). One
# spelling for each, so that two entries for one instrument are found.
def _gpib_link(link: str) -> str:
    if not re.fullmatch(r"gpib(0|[1-9][0-9]?),(0|[1-9]|[12][0-9]|30)", link):
        raise ValueError(
            f"{link!r} isn't a link, such as gpib0,1: gpib and the bus number, a comma,"
            " and the instrument's address from 0 to 30, with no spaces"
        )
    return link


GpibLink = Annotated[StrictStr, AfterValidator(_gpib_link)]
# What an AR488 can call: it has one bus, and address 0 itself.
AR488_LINK = re.compile(r"gpib0,([1-9]|[12]\d|30)")
AR488_LINK_IS = "behind an AR488, link is gpib0 and an address from 1 to 30"
# A UsbGpib's USB serial number with its AutoID off: the instrument's address and all of the
# chip's own number. Shortened, two chips of one lot could have the same.
USBGPIB_SERIAL = re.compile(r"GPIB_(0[1-9]|[12]\d|30)_[0-9A-F]{20}")


def usbgpib_link(usb_serial: str) -> str | None:
    """Where the instrument behind the UsbGpib with this USB serial number is, or None."""
    found = USBGPIB_SERIAL.fullmatch(usb_serial.strip())
    return None if found is None else f"gpib0,{int(found[1])}"


# Strict, so true or "9600" is refused; each a TOML integer.
Baud = Annotated[int, Field(strict=True), _one_of(BAUD_RATES)]
DataBits = Annotated[int, Field(strict=True), _one_of((7, 8))]
StopBits = Annotated[int, Field(strict=True), _one_of((1, 2))]
Parity = Literal["none", "even", "odd"]
FlowControl = Literal["none", "xonxoff", "rtscts", "dsrdtr"]


class ConfigError(Exception):
    """A bench file that can't be used; the message names the file and the line or field."""


class _Model(BaseModel):
    # A misspelt key is an error, not ignored: a misspelt limits table would mean no limits.
    model_config = ConfigDict(extra="forbid")


class ChannelLimit(_Model):
    """Numbers only, a channel's volts and amps: the values a commit or the journal
    carries, an arming grant's envelope, and a limit once its driver has resolved it
    (a "none" taken as the channel's rating). A bench file's limits tables are raw
    (``UnitConfig.limits``), checked by the unit's driver. Built with keywords."""

    volts: Magnitude
    amps: Magnitude


# One value in a channel's limits table, as TOML gives it: a number, a word such as
# "none", or a cap's flag. Strict, so each keeps its type for the driver to judge.
LimitValue = StrictBool | StrictInt | StrictFloat | StrictStr


def _shows_whole(words: str) -> str:
    """Nothing in it that a prompt wouldn't show, or that turns its text around."""
    if not words.isprintable():
        raise ValueError("use one line of printable characters")
    return words


# The user's words for a part of a relay switch and for what's wired to it.
Words = Annotated[
    StrictStr, Field(min_length=1, max_length=60), AfterValidator(_shows_whole)
]
RelayNumber = Annotated[StrictStr, Field(pattern=r"^[0-9]{1,4}$")]


class Part(_Model):
    """A part of a relay switch, in the user's words. A selector joins its ``common`` to one
    of its ``positions``, each with the relays that it closes, or to none. A ``relay``
    ``joins`` two things while it's closed. The driver checks the numbers."""

    common: Words | None = Field(None, exclude_if=lambda v: v is None)
    positions: dict[Words, RelayNumber | list[RelayNumber]] = Field(
        {}, exclude_if=lambda v: not v
    )
    relay: RelayNumber | None = Field(None, exclude_if=lambda v: v is None)
    joins: Words | None = Field(None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        given = {name for name, value in self if value}
        if given == {"common", "positions"}:
            if NOWHERE in self.positions:
                raise ValueError(f"a selector has {NOWHERE!r} by itself: name another")
            if any(not self.channels(name) for name in self.positions):
                raise ValueError("each position needs the number of a relay")
            relays = [{*self.channels(name)} for name in self.positions]
            if any(relays.count(each) > 1 for each in relays):
                raise ValueError("two positions have the same relays")
            return self
        if given == {"relay", "joins"}:
            return self
        raise ValueError(
            "a part is a selector, with common and positions, or one relay, with relay"
            " and joins"
        )

    @property
    def places(self) -> tuple[str, ...]:
        """What it can be set to, the one with nothing closed last."""
        if self.relay is not None:
            return "closed", "open"
        return *self.positions, NOWHERE

    def channels(self, place: str) -> list[str]:
        """The relays that are closed at ``place``."""
        if self.relay is not None:
            return [self.relay] if place == "closed" else []
        found = self.positions.get(place, [])
        return [found] if isinstance(found, str) else list(found)


NOWHERE = "none"  # a selector with nothing closed


def _unquoted(note: str) -> str:
    """``note`` with one plain ' for whatever could look like the end of a quotation."""
    likely = "\"＂″‴‶‷ʺ˝ˮ״❝❞〝〞〟〃'"
    plain = (
        "'" if c in likely or unicodedata.category(c) in ("Pi", "Pf") else c
        for c in note
    )
    return re.sub("'+", "'", "".join(plain))


class UnitConfig(_Model):
    name: str
    driver: str
    # Keep a string for callers that strip serials. None is a wildcard in USBTMC
    # discovery. A cable named by port has no serial to show or write.
    usb_serial: str = Field("", exclude_if=lambda serial: not serial)
    usb_port: UsbPort | None = None
    # Left out only beside NETWORK_FIELDS, where the adapter's serial stands in for it.
    instrument_serial: str = Field("", exclude_if=lambda serial: not serial)
    fixture_revision: int = Field(1, strict=True)
    # Each channel's limits as the file spells them: the unit's driver checks them
    # (``Driver.validate_unit``) and resolves them (``Driver.policy``, ``ceilings``).
    limits: dict[str, dict[str, LimitValue]] = {}
    wiring: dict[str, str] = {}
    # What a relay switch's relays are for, by the user's names. No other driver takes it.
    parts: dict[Words, Part] = Field({}, exclude_if=lambda parts: not parts)
    # When the wiring was declared (Design 6: declared wiring is dated); TOML's date
    # literal, such as 2026-12-09, loads as a date.
    wiring_date: date
    # Those of the notes on wiring that were written later, and of ``current_jack``
    # (bench_wiring). An older release refuses a file with these.
    wiring_dates: dict[str, date] = Field({}, exclude_if=lambda dates: not dates)
    # Proposed as timer_s by the preview, so it must be a value output_on accepts.
    # None: the class proposes its own.
    timer_default_s: int | None = Field(None, ge=1, le=60000, strict=True)
    # A serial unit's cable and line settings (SERIAL_FIELDS); None for a USBTMC
    # unit. The IDs are the cable's, as sysfs shows them, not the instrument's.
    usb_vid: UsbId | None = None
    usb_pid: UsbId | None = None
    # These must match the instrument's own settings, which are set at its panel.
    baud: Baud | None = None
    data_bits: DataBits | None = None
    parity: Parity | None = None
    stop_bits: StopBits | None = None
    flow_control: FlowControl | None = None
    # The adapter's IPv4 address, the instrument's address on its bus, and the third
    # field of the adapter's own *IDN? reply; None for a unit that isn't behind one.
    address: Annotated[StrictStr, AfterValidator(ipv4)] | None = None
    link: GpibLink | None = None
    gateway_serial: StrictStr | None = None
    # Which current input is wired, in words the unit's driver checks; None for a
    # unit whose driver doesn't use it.
    current_jack: StrictStr | None = None
    # Whether the user accepts that the commands come from the manual and nobody has
    # confirmed them on this model and firmware (``Identity.unconfirmed``), nor on any
    # later firmware that it gets. Ignored for any other instrument, so
    # a model that gets confirmed never stops anybody's service. Shown only when true.
    unconfirmed: bool = Field(False, strict=True, exclude_if=lambda given: not given)

    @model_validator(mode="before")
    @classmethod
    def _missing_serial(cls, fields: object) -> object:
        if isinstance(fields, dict) and not fields.keys() & {*NETWORK_FIELDS}:
            if "usb_vid" in fields and not fields.keys() & {
                "instrument_serial",
                *LINE_FIELDS,
            }:
                raise ValueError(
                    "it needs link, such as gpib0,9, for an instrument behind an AR488, or"
                    " instrument_serial and the line settings for one on a serial cable"
                )
            return {"instrument_serial": None, **fields}
        return fields

    def noted_on(self, key: str) -> date:
        """When the note on ``key``, or ``current_jack``, was written."""
        return self.wiring_dates.get(key, self.wiring_date)

    def who_noted(self, key: str) -> str:
        """Whose the note on ``key`` is, and its date. Only bench_wiring gives one a date
        of its own, and nobody asked the user about that text."""
        by = "Claude " if key in self.wiring_dates else ""
        return f"As {by}noted on {self.noted_on(key)}"

    def noted(self, text: str, key: str) -> str:
        """``text`` with the note on where ``key`` goes behind it. It's free text, and
        prompts show it, so it's in quotation marks, which it can't end itself."""
        if not (note := self.wiring.get(key)):
            return text
        stop = "." if text.endswith(".") else ""
        text = f"{text.removesuffix('.')}. {self.who_noted(key)}, it goes to:"
        return f'{text} "{_unquoted(note)}"{stop}'

    @property
    def known_as(self) -> str:
        """What a record on disk knows the instrument by: its serial number, or for one
        behind an adapter, which has none here, the adapter's and its address. An AR488 goes
        by its board's USB IDs, and its USB serial number or port, a UsbGpib by its own
        USB serial number."""
        adapter = self.gateway_serial or self.usb_serial.strip()
        if self.usb_vid is not None:
            cable = self.usb_serial.strip() or self.usb_port
            adapter = f"{self.usb_vid}:{self.usb_pid} {cable}"
        return self.instrument_serial or f"{adapter} {self.link}"

    @field_validator("usb_serial", "instrument_serial", mode="before")
    @classmethod
    def _required_serial(cls, value: object) -> object:
        # TOML has no null. The file reader uses None for a missing identifier
        # so this diagnostic keeps its place among the other field errors.
        if value is None:
            raise ValueError("Field required")
        return value

    @field_validator("name")
    @classmethod
    def _check_name(cls, name: str) -> str:
        if not UNIT_NAME.fullmatch(name):
            raise ValueError(
                f"{name!r} isn't an instrument name: use 2 to 16 lower-case letters and digits,"
                " starting with a letter"
            )
        if name in RESERVED_UNIT_NAMES:
            raise ValueError(f"{name!r} is reserved for the built-in {name}_ tools")
        return name

    @field_validator("instrument_serial", "gateway_serial")
    @classmethod
    def _check_idn_serial(cls, serial: str | None, info: ValidationInfo) -> str | None:
        # Identity compares *IDN?'s third field with it, and a simulated unit sends it
        # as that field.
        whose = "adapter" if info.field_name == "gateway_serial" else "instrument"
        if serial is not None and not IDN_FIELD.fullmatch(serial):
            raise ValueError(
                f"{serial!r} isn't an *IDN? serial: use the third field of the"
                f" {whose}'s *IDN? reply, 1 to 64 printable ASCII characters with no"
                " spaces or commas"
            )
        return serial


class BenchConfig(_Model):
    units: dict[str, UnitConfig]
    state_dir: AbsolutePath
    socket_path: AbsolutePath | None = None

    @model_validator(mode="after")
    def _keys_are_names(self) -> Self:
        for key, unit in self.units.items():
            if key != unit.name:
                raise ValueError(
                    f"the key {key!r} under [units] doesn't match the instrument's"
                    f" name {unit.name!r}"
                )
        return self

    @model_validator(mode="after")
    def _one_entry_for_each_link(self) -> Self:
        links = [(u.address, u.link) for u in self.units.values() if u.address]
        for (address, link), entries in Counter(links).items():
            if entries > 1:
                at = address if link is None else f"{address}, link {link}"
                raise ValueError(f"two instruments have address {at}")
        boards: dict[tuple, UnitConfig] = {}
        for unit in self.units.values():
            if unit.usb_vid is None and (unit.address or not unit.link):
                continue
            cable = unit.usb_vid, unit.usb_pid, unit.usb_serial.strip(), unit.usb_port
            other = boards.setdefault(cable, unit)
            if other is not unit and (other.link or unit.link):
                raise ValueError(
                    f"{other.name} and {unit.name} are on one"
                    f" {'UsbGpib' if unit.usb_vid is None else 'AR488'}, which can have one"
                    " instrument for now"
                )
        return self


def load_bench(path: Path) -> BenchConfig:
    """Check the file without loading drivers. Require a cable identifier here."""
    return _read_bench(path, defer_identifier=False)[0]


def load_bench_bytes(path: Path) -> tuple[BenchConfig, bytes]:
    """Read the service configuration and its exact bytes for the driver checks.

    The service checks each entry against its driver before it can be used.
    Only the driver knows which cable identifiers it can accept.
    """
    return _read_bench(path, defer_identifier=True)


def _read_bench(path: Path, *, defer_identifier: bool) -> tuple[BenchConfig, bytes]:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: can't read it: {e.strerror}") from e
    try:
        data = tomllib.loads(raw.decode())
    except UnicodeDecodeError as e:
        line = raw.count(b"\n", 0, e.start) + 1
        raise ConfigError(f"{path}, line {line}: not UTF-8 text") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}, line {e.lineno}, column {e.colno}: {e.msg}") from e

    missing_identifiers = []
    units = data.get("units")
    if isinstance(units, dict):
        for name, table in units.items():
            if isinstance(table, dict):
                if "name" in table:
                    raise ConfigError(
                        f"{path}: units.{name}.name: not allowed; an instrument's name is its table key"
                    )
                named_by = {"usb_serial", "usb_port", *NETWORK_FIELDS}
                if not table.keys() & named_by:
                    missing_identifiers.append(table)
                table["name"] = name
    data.setdefault("state_dir", Path.home() / ".local" / "state" / "beamfind")

    # Let the driver explain a single missing identifier. If there are other
    # errors, report them all in schema order before trying to load drivers.
    if defer_identifier and len(missing_identifiers) == 1:
        try:
            return BenchConfig.model_validate(data), raw
        except ValidationError:
            pass
    for table in missing_identifiers:
        table["usb_serial"] = None
    try:
        return BenchConfig.model_validate(data), raw
    except ValidationError as e:
        raise ConfigError(f"{path}: {_describe(e)}") from e


def _describe(error: ValidationError) -> str:
    """Each problem as "units.supply.usb_serial: Field required", joined with "; "."""
    problems = []
    for e in error.errors():
        where = ".".join(str(part) for part in e["loc"])
        problems.append(f"{where}: {e['msg'].removeprefix('Value error, ')}")
    return "; ".join(problems)
