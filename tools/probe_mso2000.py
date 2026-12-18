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
Check the entire reply against the query, including every compound unit.
Withhold any reply outside these forms and stop. JSON preserves accepted
replies and their line endings, masking serials. Use --keep-serials to see
the original Latin-1 text, including the reply that stopped the run.
The report must be a new file.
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
from beamfind.numbers import parse_nr3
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
# Tek programmer manual pp. 2-127 and 2-102. A header, if present,
# belongs to the same query as the value, including the channel number.
ENCODING = re.compile(
    r"(?::?DATA?:ENC(?:DG)? +)?(?:ASC(?:II)?|R[IP]B(?:INARY)?|SR[IP](?:BINARY)?)",
    re.IGNORECASE,
)
POSITION = re.compile(r":?(CH[1-4]):POS(?:ITION)? +", re.IGNORECASE)
FIRMWARE = re.compile(r"(?:CF:[A-Za-z0-9._+-]+ +)?FV:[A-Za-z0-9._+-]+")
SERIAL_LIKE = re.compile(r"[A-Za-z][0-9]{6,}")
WITHHELD = "<reply withheld>"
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


def _measurement(query: str, part: str) -> bool:
    if query == "DATa:ENCdg?":
        return ENCODING.fullmatch(part) is not None
    if header := POSITION.match(part):
        if not query.startswith(header[1].upper() + ":"):
            return False
        part = part[header.end() :]
    try:
        parse_nr3(part)
    except ValueError:
        return False
    return True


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

    def expected(self, query: str, reply: str) -> bool:
        """Only a complete match can release any part of a reply."""
        if not re.fullmatch(r"[ -~]+\r?\n", reply):
            return False
        line = reply.rstrip("\r\n")
        if query != IDN:
            return all(_measurement(query, part.strip()) for part in line.split(";"))

        fields = [part.strip() for part in line.split(",")]
        if ";" in line or len(fields) != 4:
            return False
        maker, model, serial, firmware = fields
        if (
            FAMILY.row_for(maker, model) is None
            or not IDN_FIELD.fullmatch(serial)
            or serial.upper().startswith(("CF:", "FV:"))
            or not FIRMWARE.fullmatch(firmware)
            or SERIAL_LIKE.search(firmware)
            or len(SERIAL_LIKE.findall(serial)) > 1
        ):
            return False
        self.serials.add(serial)
        return True

    def learn_withheld(self, reply: str) -> None:
        """A late reply may identify a serial echoed earlier in the report.
        Join broken fields for learning only, never for accepting a reply."""
        joined = reply.replace("\r", "").replace("\n", "")
        self.serials.update(SERIAL_LIKE.findall(reply))
        for line in (joined, joined.replace(";", "")):
            self.serials.update(SERIAL_LIKE.findall(line))
            if "," not in line:
                continue
            fields = [part.strip() for part in re.split("[,;]", line)]
            if FAMILY.row_for(*fields[:2]) is not None:
                fields = fields[2:]
            for field in fields:
                for token in field.split():
                    if not token.upper().startswith(
                        ("CF:", "FV:", "*IDN", ":IDN")
                    ) and IDN_FIELD.fullmatch(token):
                        self.serials.add(token)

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
        expected = redact.expected(query, reply)
        if not expected and not redact.keep:
            redact.learn_withheld(reply)
            entry["reply"] = WITHHELD
        else:
            entry["reply"] = reply
        if not expected:
            raise InvalidReply(
                f"{query} reply didn't match the expected form. "
                "Rerun with --keep-serials to read it by hand."
            )
        if monotonic() > deadline:
            raise AmbiguousIO("read", query, "no answer within the deadline")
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
    invalid_reply = None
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
    except InvalidReply as error:
        # Only the fixed query and instructions. Candidate serials learned
        # from a bad reply must not rewrite the diagnostic or its marker.
        invalid_reply = str(error)
    except ConfigError as error:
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
    if invalid_reply is not None:
        report["error"] = invalid_reply
    elif "error" in report:
        report["error"] = redact.error(report["error"])
    if "unit" in report:
        report["unit"] = redact.visible(report["unit"])
    for entry in report["queries"]:
        if entry["reply"] not in (None, WITHHELD):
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
