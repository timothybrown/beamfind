"""The bench file (Design 6): each unit's driver, serials, limits and declared wiring."""

import re
import tomllib
from datetime import date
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


class UnitConfig(_Model):
    name: str
    driver: str
    usb_serial: str
    instrument_serial: str
    fixture_revision: int = Field(1, strict=True)
    # Each channel's limits as the file spells them: the unit's driver checks them
    # (``Driver.validate_unit``) and resolves them (``Driver.policy``, ``ceilings``).
    limits: dict[str, dict[str, LimitValue]] = {}
    wiring: dict[str, str] = {}
    # When the wiring was declared (Design 6: declared wiring is dated); TOML's date
    # literal, such as 2026-12-09, loads as a date.
    wiring_date: date
    combine_allowed: Literal["none"] = "none"
    # Proposed as timer_s by the preview, so it must be a value output_on accepts.
    timer_default_s: int = Field(3600, ge=1, le=60000, strict=True)

    @field_validator("name")
    @classmethod
    def _check_name(cls, name: str) -> str:
        if not UNIT_NAME.fullmatch(name):
            raise ValueError(
                f"{name!r} isn't a unit name: use 2 to 16 lower-case letters and digits,"
                " starting with a letter"
            )
        if name in RESERVED_UNIT_NAMES:
            raise ValueError(f"{name!r} is reserved for the built-in {name}_ tools")
        return name

    @field_validator("instrument_serial")
    @classmethod
    def _check_instrument_serial(cls, serial: str) -> str:
        # Identity compares *IDN?'s third field with it, and a simulated unit sends it
        # as that field.
        if not IDN_FIELD.fullmatch(serial):
            raise ValueError(
                f"{serial!r} isn't an *IDN? serial: use the third field of the"
                " instrument's *IDN? reply, 1 to 64 printable ASCII characters with no"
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
                    f"units key {key!r} doesn't match the unit's name {unit.name!r}"
                )
        return self


def load_bench(path: Path) -> BenchConfig:
    """Read and check the bench file. A unit's name is its table key under [units]."""
    return load_bench_bytes(path)[0]


def load_bench_bytes(path: Path) -> tuple[BenchConfig, bytes]:
    """``load_bench``, also returning the bytes it parsed, from its one read: the
    hash the service records is of exactly what it loaded."""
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

    units = data.get("units")
    if isinstance(units, dict):
        for name, table in units.items():
            if isinstance(table, dict):
                if "name" in table:
                    raise ConfigError(
                        f"{path}: units.{name}.name: not allowed; a unit's name is its table key"
                    )
                table["name"] = name
    data.setdefault("state_dir", Path.home() / ".local" / "state" / "beamfind")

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
