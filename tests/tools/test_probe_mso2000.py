"""Exercise the bench probe through the simulated kernel and Tek scope only."""

import errno
import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path

import pytest
from conftest import FakeClock
from scope.conformance import DeviceTap

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.transports.usbtmc import ClassRequestRefused, StbMode, UsbtmcTransport
from tools import probe_mso2000 as probe

# Tek patterns require a letter before the digits. Vary only that prefix
# when the configured and received candidates need to differ.
SERIAL = "1234567"
MIN_TEK_SERIAL = f"C{SERIAL[:6]}"
QUERIES = [
    "*IDN?",
    "DATa:ENCdg?",
    "CH1:POSition?",
    "CH2:POSition?",
    "CH3:POSition?",
    "CH4:POSition?",
]


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".config/beamfind/bench.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"""state_dir = "{tmp_path}/state"
[units.scope]
driver = "tek_mso2000"
usb_serial = "usb-{SERIAL}"
instrument_serial = "{SERIAL}"
wiring_date = 2026-12-13
"""
    )
    return path


@pytest.fixture
def device(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(probe, "monotonic", clock.monotonic)

    def connect(model="MSO2024B", channels=4):
        sim = SimMSO2000(
            clock=clock.monotonic, serial=SERIAL, model=model, channels=channels
        )
        tap = DeviceTap(sim)
        port = SimKernelPort(tap, clock=clock.monotonic, sleep=clock.sleep)

        def opener(vid, pids, usb_serial, stb_mode):
            assert vid == TekMSO2000Family.vid and pids == TekMSO2000Family.pids()
            assert usb_serial == f"usb-{SERIAL}" and stb_mode is StbMode.NONE
            return UsbtmcTransport(
                lambda: port, stb_mode, clock=clock.monotonic, sleep=clock.sleep
            )

        monkeypatch.setattr(probe, "open_usbtmc", opener)
        return tap, port

    return connect


def wire(port, expected):
    assert port.writes == [(command + "\n").encode() for command in expected]
    assert port.read_calls == port.write_calls == len(expected)
    assert port.clear_calls == port.stb_calls == 0 and port._closed


@pytest.mark.parametrize("request_name", ["clear", "read_stb"])
def test_probe_bars_class_requests_inside_the_open_transport(
    config, device, monkeypatch, request_name
):
    _, port = device()
    send = UsbtmcTransport.send

    def attempt_request(link, command, deadline):
        with pytest.raises(ClassRequestRefused):
            getattr(link, request_name)(deadline)
        send(link, command, deadline)

    monkeypatch.setattr(UsbtmcTransport, "send", attempt_request)
    assert probe.main([]) == 0
    wire(port, QUERIES)


@pytest.mark.parametrize("model,channels", [("DPO2002B", 2), ("MSO2024B", 4)])
@pytest.mark.parametrize("headers", [False, True])
def test_exact_queries_and_raw_replies(
    config, device, capsys, tmp_path, model, channels, headers
):
    tap, port = device(model, channels)
    tap.device.header = headers
    replies = []

    def observe(raw):
        replies.append(raw.decode("latin-1"))
        return raw

    tap.rewrite = lambda command: observe
    path = tmp_path / "report.json"
    assert (
        probe.main(["--config", str(config), "--report", str(path), "--keep-serials"])
        == 0
    )
    queries = QUERIES[: 2 + channels]
    wire(port, queries)
    out = capsys.readouterr().out
    assert out == path.read_text()
    report = json.loads(out)
    assert report["complete"] and report["usb_serial"] == f"usb-{SERIAL}"
    assert report["queries"] == [
        {"query": q, "reply": reply} for q, reply in zip(queries, replies, strict=True)
    ]
    assert SERIAL in replies[0] and all(reply.endswith("\n") for reply in replies)
    assert tap.device.header is headers


def test_default_config_and_report_blank_serials(config, device, capsys, tmp_path):
    _, port = device()
    assert probe.main([]) == 0
    wire(port, QUERIES)
    (path,) = tmp_path.glob("probe-mso2000-????????T??????Z.json")
    stdout, stderr = capsys.readouterr()
    assert stdout == path.read_text() and SERIAL not in stdout + stderr
    report = json.loads(stdout)
    assert report["usb_serial"] == "<serial>"
    assert ",<serial>," in report["queries"][0]["reply"]


def refuse_config(path, monkeypatch, capsys):
    monkeypatch.setattr(
        probe, "open_usbtmc", lambda *args: pytest.fail("device lookup")
    )
    report = path.with_suffix(".json")
    assert probe.main(["--config", str(path), "--report", str(report)]) != 0
    stdout, stderr = capsys.readouterr()
    assert SERIAL not in stdout + stderr
    result = json.loads(stdout)
    assert not result["complete"] and result["queries"] == []
    assert "regular file" in result["error"] and not report.exists()


@pytest.fixture
def config_access(request, monkeypatch, tmp_path):
    if request.param == "fallback":
        monkeypatch.delattr(os, "O_PATH", raising=False)
    elif request.param == "linux" and not hasattr(os, "O_PATH"):
        # On macOS stand in for a Linux metadata handle with a directory
        # descriptor. Only a reopen through /proc can read the target.
        monkeypatch.setattr(os, "O_PATH", 1 << 40, raising=False)
        original_open, fstat, close = os.open, os.fstat, os.close
        pins = {}

        def pin(name, flags, *args, **kwargs):
            if flags & os.O_PATH:
                target = Path(name).resolve(strict=True)
                fd = original_open(tmp_path, os.O_RDONLY)
                pins[fd] = target
                return fd
            for fd, target in pins.items():
                if str(name) == f"/proc/self/fd/{fd}":
                    name = target
                    break
            return original_open(name, flags, *args, **kwargs)

        def unpin(fd):
            pins.pop(fd, None)
            close(fd)

        monkeypatch.setattr(os, "open", pin)
        monkeypatch.setattr(os, "close", unpin)
        monkeypatch.setattr(
            os, "fstat", lambda fd: pins[fd].stat() if fd in pins else fstat(fd)
        )
    return request.param


@pytest.mark.parametrize(
    "config_access,kind",
    [
        ("linux", "fifo"),
        ("fallback", "fifo"),
        ("linux", "linked fifo"),
        ("fallback", "linked fifo"),
        ("native", "buffered fifo"),
        ("linux", "changed device"),
        ("fallback", "changed device"),
        ("linux", "changed inode"),
        ("fallback", "changed inode"),
        ("native", "character device"),
        ("linux", "retargeted link"),
        ("fallback", "retargeted link"),
    ],
    indirect=["config_access"],
)
def test_bench_file_path(
    config_access, kind, config, device, tmp_path, monkeypatch, capsys
):
    if kind == "buffered fifo":
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        raw = config.read_bytes()
        # A direct read would block once the writer closes.
        with os.fdopen(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb") as reader:
            fifo.write_bytes(raw)
            monkeypatch.setattr(
                Path, "read_bytes", lambda self: pytest.fail("unchecked config read")
            )
            refuse_config(fifo, monkeypatch, capsys)
            assert reader.read() == raw
        return

    original_open, fstat, original_stat = os.open, os.fstat, os.stat
    if kind in ("fifo", "linked fifo"):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        path = fifo
        if kind == "linked fifo":
            path = tmp_path / "link"
            path.symlink_to(fifo)
        attempts = []

        def try_writer():
            try:
                writer = original_open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as error:
                attempts.append(error.errno)
            else:
                os.close(writer)
                attempts.append(None)

        def check_reader(name, flags, *args, **kwargs):
            fd = original_open(name, flags, *args, **kwargs)
            # Catch even a reader that closes immediately without reading.
            try_writer()
            return fd

        monkeypatch.setattr(os, "open", check_reader)
        refuse_config(path, monkeypatch, capsys)
        try_writer()
        assert attempts == [errno.ENXIO] * (2 if config_access == "linux" else 1)
        return

    path = config
    if kind in ("retargeted link", "character device"):
        path = tmp_path / "usbtmc0"
        path.symlink_to(config)
    node = config.stat()
    opens = []
    readers = []
    inspected = []
    checked = []

    def inspect(name, *args, **kwargs):
        if name == path and not opens:
            inspected.append(name)
        return original_stat(name, *args, **kwargs)

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        if not flags & getattr(os, "O_PATH", 0):
            readers.append(fd)
        if Path(name) == path or str(name).startswith("/proc/self/fd/"):
            opens.append((Path(name), flags, fd))
        return fd

    def substitute(fd):
        info = fstat(fd)
        if kind in ("changed device", "changed inode"):
            if fd not in readers:
                return info
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0
            fields = list(info)
            fields[stat.ST_DEV if kind == "changed device" else stat.ST_INO] += 1
            return os.stat_result(fields)

        if not os.path.samestat(info, node):
            return info
        if kind == "retargeted link":
            path.unlink()
            path.symlink_to(tmp_path / "missing")
            return info

        # A Linux metadata handle cannot be read. The fallback reader
        # must still be at byte zero when the descriptor is checked.
        if hasattr(os, "O_PATH"):
            with pytest.raises(OSError) as error:
                os.read(fd, 1)
            assert error.value.errno == errno.EBADF
        else:
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0
        checked.append(fd)
        return os.stat_result((stat.S_IFCHR, *info[1:]))

    monkeypatch.setattr(os, "open", observe)
    monkeypatch.setattr(os, "stat", inspect)
    monkeypatch.setattr(os, "fstat", substitute)
    if kind != "retargeted link":
        refuse_config(path, monkeypatch, capsys)
        if kind == "character device":
            (fd,) = checked
            with pytest.raises(OSError):
                fstat(fd)
        else:
            assert len(readers) == 1
        return

    _, port = device()
    assert probe.main(["--config", str(path)]) == 0
    assert not path.exists()
    if config_access == "linux":
        assert opens[0][:2] == (path, os.O_PATH)
        assert opens[1][:2] == (
            Path(f"/proc/self/fd/{opens[0][2]}"),
            os.O_RDONLY | os.O_NOCTTY,
        )
    else:
        assert inspected == [path]
        assert opens[0][:2] == (path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    wire(port, QUERIES)


@pytest.mark.parametrize("old", [b"TEKTRONIX", b"MSO2024B", SERIAL.encode()])
def test_identity_mismatch_stops_and_masks_the_received_serial(
    config, device, capsys, old
):
    tap, port = device()
    tap.rewrite = lambda command: lambda raw: raw.replace(old, b"mismatch")
    assert probe.main([]) == 1
    wire(port, ["*IDN?"])
    stdout, stderr = capsys.readouterr()
    assert SERIAL not in stdout + stderr
    if old == SERIAL.encode():
        assert "mismatch" not in stdout + stderr
    report = json.loads(stdout)
    assert not report["complete"] and "*IDN?" in report["error"]


@pytest.mark.parametrize("hung", QUERIES)
def test_unanswered_query_is_the_last_message(config, device, capsys, tmp_path, hung):
    tap, port = device()
    tap.drop = lambda query: query == hung
    path = tmp_path / "hung.json"
    assert probe.main(["--report", str(path)]) == 1
    wire(port, QUERIES[: QUERIES.index(hung) + 1])
    assert port.clock() >= 1000 + 2
    stdout, stderr = capsys.readouterr()
    assert stdout == path.read_text() and SERIAL not in stdout + stderr
    report = json.loads(stdout)
    assert not report["complete"] and hung in report["error"]
    assert "replug" in report["error"] and "USB cable" in report["error"]
    assert report["queries"][-1] == {"query": hung, "reply": None}


def test_dry_run_opens_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        probe, "open_usbtmc", lambda *args: pytest.fail("device lookup")
    )
    monkeypatch.setattr(
        probe, "load_bench", lambda *args: pytest.fail("bench file opened")
    )
    assert probe.main(["--dry-run"]) == 0
    plan = capsys.readouterr().out
    assert all(query in plan for query in QUERIES)
    assert "two" in plan and "four" in plan and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "when,kind",
    [
        ("before", "file"),
        ("before", "fifo"),
        ("before", "symlink"),
        ("before", "dangling symlink"),
        ("last query", "fifo"),
        ("last query", "symlink"),
        ("open", "pipe"),
    ],
)
def test_report_path(config, device, tmp_path, monkeypatch, capsys, when, kind):
    path = tmp_path / "usbtmc0"
    target = tmp_path / "target"
    # A late replacement waits under another name until the last query.
    entry = tmp_path / "replacement" if when == "last query" else path
    if kind == "file":
        entry.write_text("keep this report")
    elif kind == "fifo":
        os.mkfifo(entry)
    elif kind in ("symlink", "dangling symlink"):
        if kind == "symlink":
            target.write_text("untouched")
        entry.symlink_to(target)

    def forbidden(*args, **kwargs):
        pytest.fail("opened a file or looked for the device")

    def replace_path(query):
        if query == QUERIES[-1]:
            entry.rename(path)

    original_open = os.open
    opened = []

    def observe(name, flags, *args, **kwargs):
        if Path(name) == path and kind == "pipe":
            return os.dup(writer.fileno())
        fd = original_open(name, flags, *args, **kwargs)
        if Path(name) == path:
            opened.append(flags)
        return fd

    with ExitStack() as files:
        if when == "before":
            monkeypatch.setattr(os, "open", forbidden)
            monkeypatch.setattr(probe, "load_bench", forbidden)
            monkeypatch.setattr(probe, "open_usbtmc", forbidden)
        else:
            tap, port = device()
            if when == "last query":
                tap.after = replace_path
                if kind == "fifo":
                    # A waiting reader makes a mistaken write-open succeed.
                    fd = os.open(entry, os.O_RDONLY | os.O_NONBLOCK)
                    reader = files.enter_context(os.fdopen(fd, "rb"))
            else:
                read_fd, write_fd = os.pipe()
                reader = files.enter_context(os.fdopen(read_fd, "rb"))
                writer = files.enter_context(os.fdopen(write_fd, "wb"))
            monkeypatch.setattr(os, "open", observe)

        assert probe.main(["--report", str(path)]) != 0
        stdout, stderr = capsys.readouterr()
        if when == "before":
            assert "regular file" in stderr and "already exists" in stderr
            assert "new name" in stderr and "omit --report" in stderr
            assert not json.loads(stdout)["complete"]
        else:
            wire(port, QUERIES)
            if kind == "pipe":
                assert "regular file" in stderr
                writer.close()
                assert reader.read() == b""
            elif kind == "fifo":
                assert "already exists" in stderr
                assert not opened and reader.read() == b""
            else:
                assert "report" in stderr

    if kind == "file":
        assert path.read_text() == "keep this report"
    elif kind == "fifo":
        assert path.is_fifo()
    elif kind in ("symlink", "dangling symlink"):
        assert path.is_symlink()
        if kind == "symlink":
            assert target.read_text() == "untouched"
        else:
            assert not target.exists()


def test_ambiguous_units_require_a_named_scope(config, device, capsys):
    tap, port = device()
    text = config.read_text()
    config.write_text(
        text + text[text.index("[units.") :].replace("units.scope", "units.other")
    )
    assert probe.main([]) == 1 and not tap.received
    first = capsys.readouterr().out
    assert "--unit" in first
    (path,) = Path.cwd().glob("probe-mso2000-*.json")
    assert probe.main(["--unit", "scope", "--report", "named.json"]) == 0
    assert path.read_text() == first
    wire(port, QUERIES)


@pytest.mark.parametrize(
    "failure,args",
    [
        ("argument", ["--usb-serial", SERIAL]),
        ("argument", [f"--usb-serial={SERIAL}"]),
        ("argument", [f"--keep-serials={SERIAL}"]),
        ("argument", ["--unit", "scope", SERIAL]),
        ("report path", []),
        ("validation", ["--report", "invalid.json"]),
        (OSError, []),
        (probe.InvalidPath, []),
    ],
)
def test_serials_are_masked_in_errors(
    config, device, monkeypatch, capsys, failure, args
):
    if failure == "argument":
        with pytest.raises(SystemExit) as error:
            probe.main(args)
        assert error.value.code == 2
        stdout, stderr = capsys.readouterr()
        assert not stdout and SERIAL not in stderr and "<serial>" in stderr
        if len(args) < 3:
            assert args[0].split("=")[0] in stderr.split("error:")[-1]
        return

    if failure in (OSError, probe.InvalidPath):
        tap, port = device()
        received = f"C{SERIAL}"
        tap.rewrite = lambda query: (
            lambda raw: raw.replace(SERIAL.encode(), received.encode())
        )

        def fail_write(path, text):
            message = f"could not save usb-{SERIAL} or {received}"
            if failure is OSError:
                raise OSError(errno.EIO, message)
            raise failure(message)

        monkeypatch.setattr(probe, "write_report", fail_write)
        assert probe.main([]) != 0
        wire(port, ["*IDN?"])
        stdout, stderr = capsys.readouterr()
        assert SERIAL not in stdout + stderr and received not in stdout + stderr
        assert ",<serial>," in json.loads(stdout)["queries"][0]["reply"]
        assert "could not save <serial> or <serial>" in stderr
        return

    monkeypatch.setattr(
        probe, "open_usbtmc", lambda *args: pytest.fail("device lookup")
    )
    if failure == "report path":
        # Only the Tek letter-and-digits pattern is known before config load.
        def fail_check(path):
            raise probe.InvalidPath(f"unavailable report for {MIN_TEK_SERIAL}")

        monkeypatch.setattr(probe, "check_report_path", fail_check)
    else:
        # The driver quotes both names when refusing output limits on a scope.
        name = f"usb{SERIAL}"
        config.write_text(
            config.read_text()
            .replace("units.scope", f"units.{name}")
            .replace(f"usb-{SERIAL}", name)
            + f"\n[units.{name}.limits.{SERIAL}]\nvolts = 1.0\n"
        )

    assert probe.main(args) != 0
    stdout, stderr = capsys.readouterr()
    assert SERIAL not in (stdout + stderr).upper()
    report = json.loads(stdout)
    assert not report["complete"] and report["queries"] == []
    if failure == "report path":
        assert MIN_TEK_SERIAL not in stdout + stderr
        assert report["error"] == stderr.strip() == "unavailable report for <serial>"
    else:
        assert stdout == Path("invalid.json").read_text()
        assert "scope <serial>" in report["error"]
        assert "limits" in report["error"] and report["error"].count("<serial>") == 2


def rejected_reply(port, query, capsys, *, received_serial=None):
    """The bad reply ends the run. Check both copies of the report."""
    path = Path("refused.json")
    assert probe.main(["--report", str(path)]) != 0
    wire(port, QUERIES[: QUERIES.index(query) + 1])
    stdout, stderr = capsys.readouterr()
    # Both the minimum Tek candidate and the full serial contain these digits.
    assert stdout == path.read_text() and SERIAL[:6] not in stdout + stderr
    if received_serial is not None:
        assert received_serial not in stdout + stderr
    report = json.loads(stdout)
    assert not report["complete"] and query in report["error"]
    assert [item["query"] for item in report["queries"]] == QUERIES[
        : QUERIES.index(query) + 1
    ]
    return report["queries"][-1]["reply"], report["error"]


def assert_withheld(reply, error):
    assert reply == probe.WITHHELD and "withheld" in reply
    assert "didn't match the expected form" in error
    assert "--keep-serials" in error and "by hand" in error


@pytest.mark.parametrize(
    "bad,tail",
    [
        # Bare identity after a position.
        ("CH4:POSition?", "TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Bare identity after an encoding.
        ("DATa:ENCdg?", "TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Padded lowercase header.
        ("CH4:POSition?", "  :idn  TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Star header.
        ("DATa:ENCdg?", "*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Colon header.
        ("CH4:POSition?", ":IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Separator in place of the first comma.
        ("DATa:ENCdg?", "*IDN TEKTRONIX;MSO2024B,C1234567,FV:v1.56"),
        # Separator after the first comma.
        ("CH4:POSition?", ":IDN TEKTRONIX,;MSO2024B,1234567,FV:v1.56"),
        # Split serial.
        ("DATa:ENCdg?", "*IDN TEKTRONIX,MSO2024B,C12;34567,FV:v1.56"),
        # Foreign identity with a detached serial.
        ("CH4:POSition?", "*IDN OTHER,MODEL,;C1234567,1.23"),
        # Detached header.
        ("DATa:ENCdg?", "*IDN;TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Echoed query.
        ("CH4:POSition?", "*IDN? TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Identity between valid position readings.
        ("CH4:POSition?", "*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56;:CH4:POS 0"),
        # Another candidate after the next reading.
        (
            "CH4:POSition?",
            "*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56;:CH4:POS 0;1234567",
        ),
        # Two identities.
        (
            "DATa:ENCdg?",
            (
                "*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56;"
                "*IDN TEKTRONIX,MSO2024B,1234567,FV:v1.56"
            ),
        ),
        # Position header inside the identity.
        ("CH4:POSition?", "*IDN TEKTRONIX,MSO2024B,;:CH4:POS C1234567,FV:v1.56"),
        # Tab before the header.
        ("DATa:ENCdg?", "\t*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
        # Second line.
        ("CH4:POSition?", "\r\n*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56"),
    ],
)
def test_identity_inside_compound_reply_stops_the_probe(
    config, device, capsys, bad, tail
):
    tap, port = device()
    prefix = ":DAT:ENC RIB" if bad == "DATa:ENCdg?" else ":CH4:POS 0"
    damaged = f"{prefix};{tail}\n".encode()
    tap.rewrite = lambda query: (lambda raw: damaged) if query == bad else None
    reply, error = rejected_reply(port, bad, capsys, received_serial="C1234567")
    assert_withheld(reply, error)
    assert "1234567" not in Path("refused.json").read_text()


@pytest.mark.parametrize(
    "query,text",
    [
        ("DATa:ENCdg?", "UNKNOWN;OTHER"),  # No valid encoding
        ("DATa:ENCdg?", "RIB;OTHER;RPBinary"),  # Invalid middle encoding
        (
            "DATa:ENCdg?",
            "RIB;reply,withheld,form,--keep-serials",
        ),  # Tokens from the diagnostic
        ("DATa:ENCdg?", "RIB;:CH4:POS 0"),  # Position after encoding
        ("DATa:ENCdg?", "RIB;"),  # Empty final unit
        (
            "CH4:POSition?",
            ":CH4:POS unknown;ch4:position +1/2 div",
        ),  # Invalid first value with a matching header
        ("CH4:POSition?", "unknown"),  # Bare non-number
        ("CH4:POSition?", "+1/2 div"),  # Fraction with units
        (
            "CH4:POSition?",
            "0;1.23;unknown;:CH4:POS -2.0000E-1",
        ),  # Invalid middle position
        ("CH4:POSition?", "0.5 V"),  # Decimal with units
        ("CH4:POSition?", "1;:DATA:ENCDG RIB"),  # Encoding after position
        ("CH4:POSition?", ":CH4:POS\t0"),  # Tab after header
        ("CH4:POSition?", ":CH4:POS 0\r;1"),  # Carriage return inside the line
    ],
)
def test_whole_reply_must_match_its_query(config, device, capsys, query, text):
    tap, port = device()
    tap.rewrite = lambda q: (lambda raw: (text + "\n").encode()) if q == query else None
    assert_withheld(*rejected_reply(port, query, capsys))

    tap, port = device()
    tap.rewrite = lambda q: (lambda raw: (text + "\n").encode()) if q == query else None
    assert probe.main(["--keep-serials", "--report", "raw.json"]) == 1
    wire(port, QUERIES[: QUERIES.index(query) + 1])
    out = capsys.readouterr().out
    assert out == Path("raw.json").read_text()
    report = json.loads(out)
    assert not report["complete"] and report["queries"][-1]["reply"] == text + "\n"


@pytest.mark.parametrize("firmware", ["CF:91.1CT FV:v1.56", "FV:v1.56"])
@pytest.mark.parametrize(
    "encoding,position",
    [
        ("RIBINARY", "-1.25E+0"),
        (":DAT:ENC RIB;:DATA:ENCDG RPBinary", "0;1.23;2.5;:CH4:POS -2.0000E-1"),
        ("dat:encdg ASC;data:enc ASCII", "CH4:position +1; .5; -2.;+1e-2"),
    ],
)
def test_bench_forms_preserve_the_whole_masked_reply(
    config, device, capsys, firmware, encoding, position
):
    tap, port = device()
    replies = {
        "*IDN?": f"TEKTRONIX,MSO2024B,{SERIAL},{firmware} \n",
        "DATa:ENCdg?": encoding + "\n",
        "CH4:POSition?": position + "\r\n",
    }
    tap.rewrite = lambda query: (
        lambda raw: replies[query].encode() if query in replies else raw
    )
    assert probe.main(["--report", "valid.json"]) == 0
    wire(port, QUERIES)
    stdout, stderr = capsys.readouterr()
    assert stdout == Path("valid.json").read_text() and SERIAL not in stdout + stderr
    report = json.loads(stdout)
    assert report["complete"]
    for entry in report["queries"]:
        if entry["query"] in replies:
            assert entry["reply"] == replies[entry["query"]].replace(SERIAL, "<serial>")


@pytest.mark.parametrize("bad", QUERIES[1:])
@pytest.mark.parametrize(
    "identity",
    [
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56\n",
        "OTHER,MODEL,C1234567,1.23\r\n",
        "TEKTRONIX,MSO2024B,extra,C1234567,FV:v1.56\n",
    ],
)
def test_unexpected_identity_stops_the_probe(config, device, capsys, bad, identity):
    tap, port = device()

    def rewrite(query):
        if query == bad:
            return lambda raw: identity.encode()
        if query == "DATa:ENCdg?":
            return lambda raw: b"RIB;ASC\n"
        if query == "CH1:POSition?":
            return lambda raw: b":CH1:POS +0.5\n"
        return None

    tap.rewrite = rewrite
    reply, error = rejected_reply(port, bad, capsys, received_serial="C1234567")
    assert_withheld(reply, error)


@pytest.mark.parametrize(
    "identity",
    [
        # Repeated or truncated mismatch and line breaks around the serial.
        "TEKTRONIX,MSO2024B, mismatch ,CF:91.1CT FV:v1.56 mismatch\r\n",
        "TEKTRONIX,MSO2024B,mismatch,FV:v1.56\nJUNK mismatch\n",
        "TEKTRONIX,MSO2024B,mismatch\n",
        "TEKTRONIX,MSO2024B,\nC1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C12\r\n34567,FV:v1.56 C1234567\n",
        # Unexpected header, field count, order or competing candidates.
        "*IDN TEKTRONIX,MSO2024B,C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56,extra\n",
        "C1234567\n",
        "TEKTRONIX,C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B, ,FV:v1.56 C1234567\n",
        "TEKTRONIX,MSO2024B,extra,C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C1234567\nJUNK,FV:v1.56 C1234567\n",
        "TEKTRONIX,C1234567,MSO2024B,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,FV:v1.56,C1234567\n",
        "TEKTRONIX,MSO2024B,FV:v1.56,1234567\n",
        "TEKTRONIX,otherSerial,MSO2024B,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,extra,otherSerial\n",
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56 C1234567\n",
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56 D1234567\n",
        f"TEKTRONIX,MSO2024B,{MIN_TEK_SERIAL}/{MIN_TEK_SERIAL},FV:v1.56\n",
        # Compound separators can break fields or hide more candidates.
        "TEKTRONIX,MSO2024B,;C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56;:CH4:POS 0\n",
        "TEKTRONIX,MSO2024B,;:CH4:POS C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,FV:v1.56;1234567\n",
        "TEKTRONIX,MSO2024B;C1234567,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C1234567,FV:v1.56;D1234567\n",
    ],
)
def test_only_keep_serials_reveals_an_ambiguous_identity(
    config, device, capsys, identity
):
    tap, port = device()
    tap.rewrite = lambda query: lambda raw: identity.encode()
    # rejected_reply already excludes the digits in every Tek candidate.
    token = "otherSerial" if "otherSerial" in identity else "mismatch"
    assert_withheld(*rejected_reply(port, "*IDN?", capsys, received_serial=token))

    tap, port = device()
    tap.rewrite = lambda query: lambda raw: identity.encode()
    path = Path("unmasked.json")
    assert probe.main(["--keep-serials", "--report", str(path)]) != 0
    wire(port, ["*IDN?"])
    stdout = capsys.readouterr().out
    assert stdout == path.read_text()
    assert json.loads(stdout)["queries"][0]["reply"] == identity


@pytest.mark.parametrize(
    "query,tail,echo",
    [
        ("*IDN?", None, "T1234567"),
        ("DATa:ENCdg?", None, "1234567"),
        ("CH4:POSition?", "1234567,FV:v1.56", "1234567"),
        ("CH4:POSition?", "C12\r\n34567,FV:v1.56", "C1234567"),
        ("CH4:POSition?", "C12;34567,FV:v1.56", "C1234567"),
        ("CH4:POSition?", "123;4567,FV:v1.56", "1234567"),
        ("CH4:POSition?", "FV:v1.56,1234567", "1234567"),
        ("CH4:POSition?", ";C1234567,FV:v1.56", "C1234567"),
        ("CH4:POSition?", "FV:v1.56;1234567", "1234567"),
        ("CH4:POSition?", "D1234567,C1234567,FV:v1.56", "d1234567 C1234567"),
        (
            "CH4:POSition?",
            f"D{SERIAL[:6]}/{MIN_TEK_SERIAL},FV:v1.56",
            f"d{SERIAL[:6]} {MIN_TEK_SERIAL}",
        ),
        ("CH4:POSition?", "extra,1234567,FV:v1.56", "1234567"),
    ],
)
def test_serials_are_masked_in_earlier_report_fields(
    config, device, capsys, query, tail, echo
):
    # Prefix the configured identity so the bare numeric position cannot be
    # masked until the late identity arrives. Unit names echo letters in lowercase.
    unit = "scope" if echo.isdigit() else echo.replace(" ", "").lower()
    config.write_text(
        config.read_text()
        .replace("units.scope", "units." + unit)
        .replace(f'instrument_serial = "{SERIAL}"', f'instrument_serial = "T{SERIAL}"')
    )
    tap, port = device()

    def rewrite(command):
        if command == "*IDN?" and query != "*IDN?":
            return lambda raw: raw.replace(SERIAL.encode(), f"T{SERIAL}".encode())
        if command == query == "DATa:ENCdg?":
            return lambda raw: f"usb-{SERIAL} T{SERIAL}\n".encode() + raw
        if command == "CH1:POSition?":
            return lambda raw: b"1234567\n" if echo.isdigit() else b"0\n"
        if command == "CH4:POSition?":
            return lambda raw: f"TEKTRONIX,MSO2024B,{tail}\n".encode()
        return None

    tap.rewrite = rewrite
    reply, error = rejected_reply(port, query, capsys, received_serial=echo)
    report = json.loads(Path("refused.json").read_text())
    if query == "*IDN?":
        assert ",<serial>," in reply
    else:
        assert_withheld(reply, error)
        assert report["queries"][0]["reply"].startswith("TEKTRONIX,MSO2024B,<serial>,")
    if not echo.isdigit():
        assert report["unit"] == "<serial>" * len(echo.split())
    elif query == "CH4:POSition?":
        assert report["queries"][2]["reply"] == "<serial>\n"


@pytest.mark.parametrize("late", QUERIES)
def test_reply_delivered_after_deadline_stops_the_probe(config, device, capsys, late):
    tap, port = device()
    received = []

    def deliver_late(raw):
        # The final read delivers a complete message, but returns too late.
        port.sleep(2.01)
        received.append(raw.decode("latin-1"))
        return raw

    tap.rewrite = lambda query: deliver_late if query == late else None
    reply, error = rejected_reply(port, late, capsys)
    assert "replug" in error and "USB cable" in error
    assert reply == received[0].replace(SERIAL, "<serial>")


def test_identity_without_firmware_stops_the_probe(config, device, capsys):
    tap, port = device()
    tap.rewrite = lambda query: lambda raw: raw.replace(b"FV:", b"missing:")
    reply, error = rejected_reply(port, "*IDN?", capsys)
    assert_withheld(reply, error)


@pytest.mark.parametrize(
    "bad,fault",
    [
        ("*IDN?", "binary"),  # Outside ASCII
        ("CH2:POSition?", "control"),  # Embedded NUL
        ("CH3:POSition?", "extra line"),  # Second line
        ("CH1:POSition?", "no terminator"),  # Missing LF
        ("*IDN?", "blank"),  # Missing identity fields
        ("DATa:ENCdg?", "blank"),  # Empty encoding
        ("CH4:POSition?", "blank"),  # Empty number
    ],
)
def test_reply_must_be_one_printable_ascii_line(config, device, capsys, bad, fault):
    tap, port = device()

    def malformed(raw):
        return {
            "binary": raw[:-1] + b"\xff\n",
            "control": raw[:-1] + b"\x00\n",
            "extra line": raw + b"JUNK\n",
            "blank": b"   \r\n",
            "no terminator": raw[:-1],
        }[fault]

    tap.rewrite = lambda query: malformed if query == bad else None
    assert_withheld(*rejected_reply(port, bad, capsys))


@pytest.mark.parametrize(
    "bad,header",
    [
        ("*IDN?", ":CH{}:POSITION"),  # Position instead of identity
        ("DATa:ENCdg?", "ch{}:Pos"),  # Position instead of encoding
        ("CH1:POSition?", ":CH{}:POSITION"),  # Full header for a later channel
        ("CH2:POSition?", "ch{}:Pos"),  # Short CH1 header on CH2
        ("CH3:POSition?", ":CH{}:POSITION"),  # Full CH1 header on CH3
        ("CH4:POSition?", "ch{}:Pos"),  # Short header for an earlier channel
    ],
)
def test_position_header_must_match_the_query(config, device, capsys, bad, header):
    tap, port = device()
    other = 2 if bad == "CH1:POSition?" else 1
    wrong = header.format(other) + " 1.25\r\n"
    unusual = {
        "DATa:ENCdg?": "RPB\r\n",
        "CH1:POSition?": ":CH1:POS +.5\n",
        "CH2:POSition?": "ch2:Position -2.0\r\n",
        "CH3:POSition?": "3.0E-2\n",
    }

    def rewrite(query):
        if query == bad:
            return lambda raw: wrong.encode()
        if query in unusual:
            return lambda raw: unusual[query].encode()
        return None

    tap.rewrite = rewrite
    reply, error = rejected_reply(port, bad, capsys)
    assert_withheld(reply, error)
    recorded = json.loads(Path("refused.json").read_text())["queries"]
    for entry in recorded[1:-1]:
        assert entry["reply"] == unusual[entry["query"]]


@pytest.mark.parametrize(
    "bad,compound",
    [
        ("*IDN?", f"TEKTRONIX,MSO2024B,{SERIAL},FV:v1.56;:CH1:POSITION 0\n"),
        ("DATa:ENCdg?", "NEW_ENCODING;CH2:POS 12\n"),
        ("CH1:POSition?", ":CH1:POSITION 0;:CH2:POSITION 1\n"),
        ("CH2:POSition?", "unknown;   ch4:pOs +1/2;:CH2:POSITION 0\r\n"),
        ("CH3:POSition?", "CH3:POS 2;CH3:POS 3;:CH1:POS 4\n"),
        ("CH4:POSition?", "unsettled;:CH2:POSITION;CH4:POS 3\n"),
    ],
)
def test_wrong_position_header_anywhere_in_a_compound_reply_stops_the_probe(
    config, device, capsys, bad, compound
):
    tap, port = device()
    # Previous replies have matching headers and allowed values.
    earlier = {
        "DATa:ENCdg?": "RIB;ASCII\n",
        "CH1:POSition?": ":CH1:POS 0;ch1:position +.5\r\n",
    }

    def rewrite(query):
        if query == bad:
            return lambda raw: compound.encode()
        if query in earlier:
            return lambda raw: earlier[query].encode()
        return None

    tap.rewrite = rewrite
    reply, error = rejected_reply(port, bad, capsys)
    assert_withheld(reply, error)
