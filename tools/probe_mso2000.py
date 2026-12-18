"""Check two query spellings on a Tek MSO/DPO2000 or 2000B at the bench.

Run by hand with Beamfind's service stopped. First send *IDN? to check the
configured identity and determine the analog channel count. Then ask for
the waveform transfer encoding (DATa:ENCdg?) and each analog channel's
vertical position (CH<n>:POSition?). These are the headers to verify on
hardware before using their replies in the driver. See the Tektronix
MSO2000B and DPO2000B Series Programmer Manual, pp. 2-127 and 2-102.

Leave the scope's settings, including response headers, alone. Send no
USBTMC class requests. Stop without retrying or clearing the interface if
a reply is late, missing or not one nonblank line of printable ASCII.
An identity can only answer *IDN?. Every explicit channel position header
in a compound reply must match the query. Leave the encoding and position
values uninterpreted.
JSON preserves the raw bytes as Latin-1 text, including line endings.
By default blank serials and withhold an identity whose serial field
cannot be located safely. The report must be a new file.
"""

import argparse
import json
import os
import re
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from beamfind.config import IDN_FIELD, BenchConfig, ConfigError, UnitConfig, load_bench
from beamfind.daemon import DEFAULT_CONFIG
from beamfind.instruments.base import ToolError
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.transports.base import (
    AmbiguousIO,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.discovery import DiscoveryError, open_usbtmc
from beamfind.transports.usbtmc import NoClassRequests, StbMode

FAMILY = TekMSO2000Family
RAW = ReplyContract(ReplyKind.BINARY, deadline_s=2.0)
IDN = "*IDN?"
IDN_HEADER = re.compile(r"^ *:?\*?IDN\s+", re.IGNORECASE)
POSITION = re.compile(r" *:?(CH[0-9]+):POS(?:ITION)?(?:\s|$)", re.IGNORECASE)
# A Tek-style serial outside the serial field makes the reply unsafe to
# publish. This is only a redaction hint, never an identity requirement.
SERIAL_LIKE = re.compile(r"[A-Za-z][0-9]{6,}")
WITHHELD = "<identity withheld because the serial field is unclear>"
REPORT_EXISTS = (
    "The report path already exists. The report needs a new regular file. "
    "Pick a new name or omit --report for the timestamped default."
)


class InvalidReply(Exception):
    """The probe can no longer pair each reply with its query."""


class InvalidPath(Exception):
    """The config or report path cannot be used safely."""


class _BenchFile(Path):
    """Use load_bench's parser, restricting its one read to a regular file."""

    def read_bytes(self) -> bytes:
        flags = os.O_RDONLY | os.O_NOCTTY
        if not hasattr(os, "O_PATH"):
            # macOS fallback. Only the Linux bench path below pins the
            # target without opening it for I/O across the two checks.
            return self._read_checked(self, os.stat(self), flags | os.O_NONBLOCK)

        pin = os.open(self, os.O_PATH)
        try:
            return self._read_checked(f"/proc/self/fd/{pin}", os.fstat(pin), flags)
        finally:
            os.close(pin)

    @staticmethod
    def _read_checked(path: str | Path, expected: os.stat_result, flags: int) -> bytes:
        if not stat.S_ISREG(expected.st_mode):
            raise InvalidPath("The bench configuration must be a regular file")
        fd = os.open(path, flags)
        try:
            actual = os.fstat(fd)
            if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(
                expected, actual
            ):
                raise InvalidPath(
                    "The bench configuration must be the same regular file"
                )
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)


def choose_unit(config: BenchConfig, name: str | None) -> UnitConfig:
    scopes = [u for u in config.units.values() if u.driver == FAMILY.model]
    if name is not None:
        scopes = [u for u in scopes if u.name == name]
    if len(scopes) != 1:
        raise ConfigError(f"Select one {FAMILY.model} scope with --unit NAME")
    unit = scopes[0]
    if not unit.usb_serial.strip():
        raise ConfigError("The scope needs a USB serial number in the bench file")
    return unit


def queries(channels: int) -> list[str]:
    return ["DATa:ENCdg?", *(f"CH{n}:POSition?" for n in range(1, channels + 1))]


def looks_like_identity(reply: str) -> bool:
    reply = IDN_HEADER.sub("", reply)
    fields = [part.strip(FAMILY.idn_padding) for part in reply.split(",", 4)]
    # A listed maker and model can also give away a malformed identity.
    if len(fields) >= 2 and FAMILY.row_for(fields[0], fields[1]) is not None:
        return True
    return len(fields) == 4 and all(fields) and fields[0][0].isalpha()


class _SerialRedactor:
    def __init__(self, keep_serials: bool):
        self.keep = keep_serials
        self.serials: set[str] = set()

    def learn_config(self, config: BenchConfig) -> None:
        # Validation errors can quote unit names and keys from the bench file.
        for unit in config.units.values():
            self.serials.add(unit.instrument_serial)
            if usb := unit.usb_serial.strip():
                self.serials.add(usb)

    def identity(self, reply: str) -> str:
        """Learn serials for the final pass, withholding ambiguous replies."""
        if self.keep:
            return reply
        line = IDN_HEADER.sub("", reply).removesuffix("\n").removesuffix("\r")
        # A damaged identity may be the only place we can learn a serial
        # echoed earlier. Join broken fields for learning only.
        joined = line.replace("\r", "").replace("\n", "")
        fields = [part.strip(FAMILY.idn_padding) for part in re.split("[,;]", joined)]
        candidates = SERIAL_LIKE.findall(joined)
        self.serials.update(candidates)
        known = len(fields) >= 2 and FAMILY.row_for(*fields[:2]) is not None
        # A Tek identity has a recognizable maker/model pair and its last
        # field, when present, carries the configuration or firmware tag.
        # For another maker require an unmistakable serial and version.
        tags = ("CF:", "FV:")
        if known:
            positioned = len(fields) == 3 or (
                len(fields) == 4 and fields[3].upper().startswith(tags)
            )
        else:
            positioned = (
                len(fields) == 4
                and SERIAL_LIKE.fullmatch(fields[2])
                and re.fullmatch(r"v?\d+(?:\.\d+)+", fields[3])
            )
        if (
            joined != line
            or ";" in joined
            or len(candidates) > 1
            or not positioned
            or not all(fields)
            or not IDN_FIELD.fullmatch(fields[2])
            or any(f.upper().startswith(tags) for f in fields[:3])
            or any(f.isdigit() for f in fields[:2])
            or (candidates and candidates[0] not in fields[2])
            or line.count(fields[2]) != 1
        ):
            # Shifted fields can hold a numeric or non-Tek serial too.
            self.serials.update(SERIAL_LIKE.findall(line))
            for field in fields[2:] if known else fields:
                for token in field.split():
                    if not token.upper().startswith(tags) and IDN_FIELD.fullmatch(
                        token
                    ):
                        self.serials.add(token)
            return WITHHELD
        self.serials.add(fields[2])
        return reply

    def visible(self, text: str) -> str:
        if self.keep or not self.serials:
            return text
        # A USB serial can contain the whole instrument serial.
        longest_first = sorted(self.serials, key=len, reverse=True)
        return re.sub(
            "|".join(map(re.escape, longest_first)),
            "<serial>",
            text,
            flags=re.IGNORECASE,
        )

    def error(self, message: str) -> str:
        # Argument and path errors can occur before the config is available.
        if self.keep:
            return message
        return SERIAL_LIKE.sub("<serial>", self.visible(message))


class _ProbeParser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse can quote any value here, before we know the serials.
        # Keep only an option name, never the remainder of the diagnostic.
        option = re.match(
            r"(?:unrecognized arguments:|argument|ambiguous option:) "
            r"(--[A-Za-z][A-Za-z-]*)(?=[ =:]|$)",
            message,
        )
        name = option[1] if option else "argument"
        super().error(f"invalid {name} (value withheld as <serial>)")


def run_probe(unit: UnitConfig, report: dict, redact: _SerialRedactor) -> None:
    driver = FAMILY(unit)
    driver.validate_unit(unit)
    report["unit"] = unit.name
    report["usb_serial"] = unit.usb_serial if redact.keep else "<serial>"
    link = NoClassRequests(
        open_usbtmc(FAMILY.vid, FAMILY.pids(), unit.usb_serial, StbMode.NONE),
        "The scope probe permits no USBTMC class requests",
    )

    def ask(query: str) -> str:
        entry = {"query": query, "reply": None}
        report["queries"].append(entry)
        link.send(query, monotonic() + RAW.deadline_s)
        deadline = monotonic() + RAW.deadline_s
        raw = link.receive(RAW, deadline)
        reply = raw.decode("latin-1")
        parts = reply.split(";")
        unexpected = False
        for i, part in enumerate(parts):
            expected = i == 0 and query == IDN
            if not expected and not looks_like_identity(part):
                continue
            # A semicolon can split the serial from its identity. Only a
            # separate position header unambiguously starts another reply.
            if any(not POSITION.match(unit) for unit in parts[i + 1 :]):
                parts[i:] = [redact.identity(";".join(parts[i:]))]
                unexpected = True
                break
            parts[i] = redact.identity(part)
            unexpected = not expected
        entry["reply"] = ";".join(parts)
        if monotonic() > deadline:
            raise AmbiguousIO("read", query, "no answer within the deadline")
        if unexpected:
            raise InvalidReply(f"{query} received an unexpected identity")
        if not raw.strip() or not re.fullmatch(rb"[ -~]+\r?\n", raw):
            raise InvalidReply(f"{query} expected one nonblank line of printable ASCII")
        for part in reply.split(";"):
            header = POSITION.match(part)
            if header and not query.startswith(header[1].upper() + ":"):
                raise InvalidReply(
                    f"{query} received an unexpected channel position header"
                )
        return reply

    link.open()
    try:
        identity = driver.check_identity(ask(IDN))
        for query in queries(identity.row.analog_channels):
            ask(query)
    finally:
        link.close()


def check_report_path(path: Path) -> None:
    """Refuse even dangling links before looking for the scope."""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise InvalidPath(f"Invalid report path ({error.strerror})") from error
    raise InvalidPath(REPORT_EXISTS)


def write_report(path: Path, text: str) -> None:
    # The name may have appeared during the probe. Never open an existing
    # object for writing, even briefly to check its type.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w") as output:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InvalidPath("The report must be a regular file")
        output.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = _ProbeParser(
        description="Probe a Tek MSO/DPO2000(B) by hand with Beamfind stopped."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, metavar="PATH")
    parser.add_argument("--unit", metavar="NAME", help="defaults to the only scope")
    parser.add_argument("--report", type=Path, metavar="PATH")
    parser.add_argument("--keep-serials", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        print(f"Send {IDN} and stop unless the scope matches the bench file.")
        for channels, name in [(2, "two"), (4, "four")]:
            print(f"For {name} analog channels send {', '.join(queries(channels))}.")
        return 0

    started = datetime.now(UTC)
    redact = _SerialRedactor(args.keep_serials)
    path = (
        args.report or Path(f"probe-mso2000-{started:%Y%m%dT%H%M%SZ}.json")
    ).expanduser()
    report = {
        "probe": FAMILY.model,
        "date": started.isoformat(timespec="seconds"),
        "complete": False,
        "queries": [],
    }
    try:
        check_report_path(path)
        try:
            config = load_bench(_BenchFile(args.config.expanduser()))
        except ConfigError:
            # A parser error can quote a serial from the file.
            raise ConfigError("Couldn't read the bench configuration") from None
        redact.learn_config(config)
        unit = choose_unit(config, args.unit)
        run_probe(unit, report, redact)
        report["complete"] = True
    except InvalidPath as error:
        report["error"] = redact.error(str(error))
        print(report["error"], file=sys.stderr)
        print(json.dumps(report, indent=2))
        return 1
    except (ConfigError, InvalidReply) as error:
        report["error"] = str(error)
    except ToolError:
        report["error"] = "*IDN? did not confirm the configured scope's identity"
    except AmbiguousIO as error:
        report["error"] = (
            f"{error.command} hung during the {error.phase}. "
            "You may need to replug the scope's USB cable."
        )
    except (DiscoveryError, TransportError, OSError) as error:
        # Discovery errors can include the USB serial.
        report["error"] = f"Scope communication failed ({type(error).__name__})"
    except KeyboardInterrupt:
        report["error"] = "Interrupted"

    # An unexpected identity can reveal a serial echoed in an earlier reply.
    if "error" in report:
        report["error"] = redact.error(report["error"])
    if "unit" in report:
        report["unit"] = redact.visible(report["unit"])
    for entry in report["queries"]:
        if entry["reply"] is not None:
            entry["reply"] = redact.visible(entry["reply"])
    text = json.dumps(report, indent=2) + "\n"
    try:
        write_report(path, text)
    except FileExistsError:
        message = REPORT_EXISTS
    except InvalidPath as error:
        message = str(error)
    except OSError as error:
        message = f"Couldn't write the report ({error.strerror})"
    else:
        return 0 if report["complete"] else 1
    finally:
        print(text, end="")
    print(redact.error(message), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
