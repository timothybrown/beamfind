"""Exercise the bench probe through the simulated kernel and Tek scope only."""

import errno
import json
import os
import stat
from pathlib import Path

import pytest
from conftest import FakeClock
from scope.conformance import DeviceTap

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.transports.usbtmc import ClassRequestRefused, StbMode, UsbtmcTransport
from tools import probe_mso2000 as probe

SERIAL = "C000000"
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


@pytest.fixture(params=["linux", "fallback"])
def config_access(request, monkeypatch, tmp_path):
    if request.param == "fallback":
        monkeypatch.delattr(os, "O_PATH", raising=False)
    elif not hasattr(os, "O_PATH"):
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


@pytest.mark.parametrize("symlink", [False, True])
def test_config_never_connects_a_fifo_reader(
    config_access, tmp_path, monkeypatch, capsys, symlink
):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    path = tmp_path / "link" if symlink else fifo
    if symlink:
        path.symlink_to(fifo)
    original_open = os.open
    attempts = []

    def try_writer():
        try:
            writer = original_open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            attempts.append(error.errno)
        else:
            os.close(writer)
            attempts.append(None)

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        # Try while the probe still holds the descriptor, even if it
        # would immediately close it without reading.
        try_writer()
        return fd

    monkeypatch.setattr(os, "open", observe)
    refuse_config(path, monkeypatch, capsys)
    try_writer()
    assert attempts == [errno.ENXIO] * (2 if config_access == "linux" else 1)


@pytest.mark.parametrize("changed", [stat.ST_DEV, stat.ST_INO], ids=["device", "inode"])
def test_config_rechecks_the_file_before_reading(
    config_access, config, monkeypatch, capsys, changed
):
    original_open, fstat = os.open, os.fstat
    readers = []

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        if not flags & getattr(os, "O_PATH", 0):
            readers.append(fd)
        return fd

    def substitute(fd):
        info = fstat(fd)
        if fd in readers:
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0
            fields = list(info)
            fields[changed] += 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "open", observe)
    monkeypatch.setattr(os, "fstat", substitute)
    refuse_config(config, monkeypatch, capsys)
    assert len(readers) == 1


def test_fifo_config_is_refused_without_consuming_a_byte(
    config, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "fifo"
    os.mkfifo(path)
    raw = config.read_bytes()
    # Leave valid TOML in the pipe. A direct Path.read_bytes would block
    # opening it once the writer has closed.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as reader:
        path.write_bytes(raw)
        monkeypatch.setattr(
            Path, "read_bytes", lambda self: pytest.fail("unchecked config read")
        )
        refuse_config(path, monkeypatch, capsys)
        assert reader.read() == raw


def test_config_descriptor_is_checked_before_reading_a_device(
    config, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "usbtmc0"
    path.symlink_to(config)
    node = config.stat()
    fstat = os.fstat
    checked = []

    def as_device(fd):
        info = fstat(fd)
        if os.path.samestat(info, node):
            if hasattr(os, "O_PATH"):
                with pytest.raises(OSError) as error:
                    os.read(fd, 1)
                assert error.value.errno == errno.EBADF
            else:
                assert os.lseek(fd, 0, os.SEEK_CUR) == 0
            checked.append(fd)
            return os.stat_result((stat.S_IFCHR, *info[1:]))
        return info

    monkeypatch.setattr(os, "fstat", as_device)
    refuse_config(path, monkeypatch, capsys)
    (fd,) = checked
    with pytest.raises(OSError):
        fstat(fd)


def test_symlink_config_uses_the_checked_file_even_if_retargeted(
    config_access, config, device, tmp_path, monkeypatch
):
    _, port = device()
    path = tmp_path / "bench"
    path.symlink_to(config)
    original_open, fstat, original_stat = os.open, os.fstat, os.stat
    opens = []
    inspected = []

    def inspect(name, *args, **kwargs):
        if name == path and not opens:
            inspected.append(name)
        return original_stat(name, *args, **kwargs)

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        if Path(name) == path or str(name).startswith("/proc/self/fd/"):
            opens.append((Path(name), flags, fd))
        return fd

    def retarget(fd):
        info = fstat(fd)
        if os.path.samestat(info, config.stat()):
            path.unlink()
            path.symlink_to(tmp_path / "missing")
        return info

    monkeypatch.setattr(os, "open", observe)
    monkeypatch.setattr(os, "stat", inspect)
    monkeypatch.setattr(os, "fstat", retarget)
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


@pytest.mark.parametrize("kind", ["file", "fifo", "symlink", "dangling symlink"])
def test_unsafe_report_path_stops_before_opening_anything(
    tmp_path, monkeypatch, capsys, kind
):
    path = tmp_path / "usbtmc0"
    target = tmp_path / "target"
    if kind == "file":
        path.write_text("keep this report")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        if kind == "symlink":
            target.write_text("untouched")
        path.symlink_to(target)

    def forbidden(*args):
        pytest.fail("opened a file or looked for the device")

    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(probe, "load_bench", forbidden)
    monkeypatch.setattr(probe, "open_usbtmc", forbidden)
    assert probe.main(["--report", str(path)]) != 0
    stdout, stderr = capsys.readouterr()
    assert "regular file" in stderr and "already exists" in stderr
    assert "new name" in stderr and "omit --report" in stderr
    assert not json.loads(stdout)["complete"]
    if kind == "file":
        assert path.read_text() == "keep this report"
    elif kind == "fifo":
        assert path.is_fifo()
    else:
        assert path.is_symlink()
        if kind == "symlink":
            assert target.read_text() == "untouched"
        else:
            assert not target.exists()


def test_report_never_opens_a_fifo_substituted_during_a_query(
    config, device, tmp_path, monkeypatch, capsys
):
    tap, port = device()
    path = tmp_path / "report"
    original_open = os.open
    opened = []

    def observe(name, flags, *args, **kwargs):
        fd = original_open(name, flags, *args, **kwargs)
        if Path(name) == path:
            opened.append(flags)
        return fd

    def substitute(query):
        if query == QUERIES[-1]:
            fifo.rename(path)

    # A waiting reader makes a mistaken write-open succeed immediately.
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with os.fdopen(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb") as reader:
        tap.after = substitute
        monkeypatch.setattr(os, "open", observe)
        assert probe.main(["--report", str(path)]) != 0
        wire(port, QUERIES)
        assert not opened and path.is_fifo() and reader.read() == b""
        assert "already exists" in capsys.readouterr().err


def test_report_does_not_follow_a_symlink_substituted_during_a_query(
    config, device, tmp_path, capsys
):
    tap, port = device()
    path = tmp_path / "report"
    target = tmp_path / "target"
    target.write_text("untouched")

    def substitute(query):
        if query == QUERIES[-1]:
            path.symlink_to(target)

    tap.after = substitute
    assert probe.main(["--report", str(path)]) != 0
    wire(port, QUERIES)
    assert target.read_text() == "untouched"
    assert "report" in capsys.readouterr().err


def test_report_checks_the_open_descriptor_before_writing(
    config, device, tmp_path, monkeypatch, capsys
):
    _, port = device()
    path = tmp_path / "report"
    original_open = os.open
    reader, writer = os.pipe()

    def substitute(name, *args, **kwargs):
        if Path(name) == path:
            return os.dup(writer)
        return original_open(name, *args, **kwargs)

    with os.fdopen(reader, "rb") as stream:
        with os.fdopen(writer, "wb"):
            monkeypatch.setattr(os, "open", substitute)
            assert probe.main(["--report", str(path)]) != 0
            wire(port, QUERIES)
            assert "regular file" in capsys.readouterr().err
        assert stream.read() == b""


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


def test_validation_error_masks_serials_in_unit_and_limit_names(
    config, monkeypatch, capsys
):
    # The driver quotes both names when refusing output limits on a scope.
    name = f"usb{SERIAL.lower()}"
    config.write_text(
        config.read_text()
        .replace("units.scope", f"units.{name}")
        .replace(f"usb-{SERIAL}", name)
        + f"\n[units.{name}.limits.{SERIAL}]\nvolts = 1.0\n"
    )
    monkeypatch.setattr(
        probe, "open_usbtmc", lambda *args: pytest.fail("device lookup")
    )
    path = Path("invalid.json")
    assert probe.main(["--report", str(path)]) != 0
    stdout, stderr = capsys.readouterr()
    assert stdout == path.read_text() and SERIAL not in (stdout + stderr).upper()
    report = json.loads(stdout)
    assert not report["complete"] and report["queries"] == []
    assert "unit <serial>" in report["error"]
    assert "limits" in report["error"] and report["error"].count("<serial>") == 2


def test_lowercase_unit_masks_configured_instrument_serial_before_match(
    config, device, capsys
):
    # Neither the USB serial nor the actual identity supplies this serial.
    config.write_text(
        config.read_text()
        .replace("units.scope", "units.c999999")
        .replace(f'instrument_serial = "{SERIAL}"', 'instrument_serial = "C999999"')
    )
    _, port = device()
    rejected_reply(port, "*IDN?", capsys, received_serial="c999999")
    assert json.loads(Path("refused.json").read_text())["unit"] == "<serial>"


def test_report_path_error_masks_serial_text_before_config_load(monkeypatch, capsys):
    def fail_check(path):
        raise probe.InvalidPath(f"unavailable report for {SERIAL}")

    monkeypatch.setattr(probe, "check_report_path", fail_check)
    assert probe.main([]) != 0
    stdout, stderr = capsys.readouterr()
    assert SERIAL not in stdout + stderr
    assert (
        json.loads(stdout)["error"]
        == stderr.strip()
        == "unavailable report for <serial>"
    )


def test_argument_error_masks_serial_text_before_config_load(capsys):
    with pytest.raises(SystemExit) as error:
        probe.main([f"--unexpected={SERIAL}"])
    assert error.value.code != 0
    stderr = capsys.readouterr().err
    assert SERIAL not in stderr and "<serial>" in stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--usb-serial", "1234567"],
        ["--usb-serial=1234567"],
        ["--keep-serials=1234567"],
        ["--unit", "scope", "1234567"],
    ],
)
def test_parser_never_echoes_an_argument_value(args, capsys):
    with pytest.raises(SystemExit) as error:
        probe.main(args)
    assert error.value.code == 2
    stdout, stderr = capsys.readouterr()
    assert not stdout and "1234567" not in stderr
    if len(args) < 3:
        assert args[0].split("=")[0] in stderr.split("error:")[-1]


@pytest.mark.parametrize("error_type", [OSError, probe.InvalidPath])
def test_report_write_errors_mask_configured_and_received_serials(
    config, device, monkeypatch, capsys, error_type
):
    tap, port = device()
    tap.rewrite = lambda query: lambda raw: raw.replace(SERIAL.encode(), b"C999999")

    def fail_write(path, text):
        message = f"could not save usb-{SERIAL} or C999999"
        if error_type is OSError:
            raise OSError(errno.EIO, message)
        raise error_type(message)

    monkeypatch.setattr(probe, "write_report", fail_write)
    assert probe.main([]) != 0
    wire(port, ["*IDN?"])
    stdout, stderr = capsys.readouterr()
    assert SERIAL not in stdout + stderr and "C999999" not in stdout + stderr
    assert "could not save <serial> or <serial>" in stderr


def test_default_report_masks_serials_echoed_outside_the_idn_field(
    config, device, capsys
):
    tap, port = device()
    tap.rewrite = lambda query: (
        (lambda raw: f"usb-{SERIAL} {SERIAL}\n".encode() + raw)
        if query == "DATa:ENCdg?"
        else None
    )
    reply, error = rejected_reply(port, "DATa:ENCdg?", capsys)
    assert_withheld(reply, error)


def rejected_reply(port, query, capsys, *, received_serial=None):
    """The bad reply ends the run. Check both copies of the report."""
    path = Path("refused.json")
    assert probe.main(["--report", str(path)]) != 0
    wire(port, QUERIES[: QUERIES.index(query) + 1])
    stdout, stderr = capsys.readouterr()
    assert stdout == path.read_text() and SERIAL not in stdout + stderr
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
        "TEKTRONIX,MSO2024B,C999999,FV:v1.56\n",
        "OTHER,MODEL,C999999,1.23\r\n",
        "TEKTRONIX,MSO2024B,extra,C999999,FV:v1.56\n",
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
    reply, error = rejected_reply(port, bad, capsys, received_serial="C999999")
    assert_withheld(reply, error)


@pytest.mark.parametrize(
    "identity",
    [
        "TEKTRONIX,MSO2024B, mismatch ,CF:91.1CT FV:v1.56 mismatch\r\n",
        "TEKTRONIX,MSO2024B,mismatch,FV:v1.56\nJUNK mismatch\n",
        "TEKTRONIX,MSO2024B,mismatch\n",
    ],
)
def test_mismatched_serial_is_masked_everywhere_in_the_identity(
    config, device, capsys, identity
):
    tap, port = device()
    tap.rewrite = lambda query: lambda raw: identity.encode()
    assert_withheld(*rejected_reply(port, "*IDN?", capsys, received_serial="mismatch"))


@pytest.mark.parametrize("field,echo", [("\nC999999", ""), ("C99\r\n9999", " C999999")])
def test_received_identity_is_withheld_across_line_breaks(
    config, device, capsys, field, echo
):
    tap, port = device()
    identity = f"TEKTRONIX,MSO2024B,{field},FV:v1.56{echo}\n"
    tap.rewrite = lambda query: lambda raw: identity.encode()
    reply, error = rejected_reply(port, "*IDN?", capsys, received_serial="C999999")
    assert_withheld(reply, error)


@pytest.mark.parametrize(
    "identity",
    [
        "*IDN TEKTRONIX,MSO2024B,C999999,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C999999,FV:v1.56,extra\n",
        "C999999\n",
        "TEKTRONIX,C999999,FV:v1.56\n",
        "TEKTRONIX,MSO2024B, ,FV:v1.56 C999999\n",
        "TEKTRONIX,MSO2024B,extra,C999999,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,C999999\nJUNK,FV:v1.56 C999999\n",
        "TEKTRONIX,C999999,MSO2024B,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,FV:v1.56,C999999\n",
        "TEKTRONIX,MSO2024B,FV:v1.56,1234567\n",
        "TEKTRONIX,otherSerial,MSO2024B,FV:v1.56\n",
        "TEKTRONIX,MSO2024B,extra,otherSerial\n",
        "TEKTRONIX,MSO2024B,C999999,FV:v1.56 C999999\n",
        "TEKTRONIX,MSO2024B,C999999,FV:v1.56 C888888\n",
        "TEKTRONIX,MSO2024B,C999999/C999999,FV:v1.56\n",
    ],
)
def test_ambiguous_identity_is_only_shown_with_keep_serials(
    config, device, capsys, identity
):
    tap, port = device()
    tap.rewrite = lambda query: lambda raw: identity.encode()
    assert_withheld(*rejected_reply(port, "*IDN?", capsys, received_serial="C999999"))

    tap, port = device()
    tap.rewrite = lambda query: lambda raw: identity.encode()
    path = Path("unmasked.json")
    assert probe.main(["--keep-serials", "--report", str(path)]) != 0
    wire(port, ["*IDN?"])
    stdout = capsys.readouterr().out
    assert stdout == path.read_text()
    assert json.loads(stdout)["queries"][0]["reply"] == identity


@pytest.mark.parametrize(
    "tail,serial",
    [
        (",;C999999,FV:v1.56", "C999999"),
        (",C999999,FV:v1.56;:CH4:POS 0", "C999999"),
        (",;:CH4:POS C999999,FV:v1.56", "C999999"),
        (",FV:v1.56;1234567", "1234567"),
        (";C999999,FV:v1.56", "C999999"),
        (",C999999,FV:v1.56;C888888", "C888888"),
    ],
)
def test_broken_identity_is_withheld_as_a_whole(config, device, capsys, tail, serial):
    tap, port = device()
    identity = f"TEKTRONIX,MSO2024B{tail}\n"
    tap.rewrite = lambda query: lambda raw: identity.encode()
    reply, error = rejected_reply(port, "*IDN?", capsys, received_serial=serial)
    assert_withheld(reply, error)


def test_late_identity_masks_its_serial_in_earlier_readings(config, device, capsys):
    tap, port = device()
    replies = {
        "CH1:POSition?": b"1234567\n",
        "CH4:POSition?": b"TEKTRONIX,MSO2024B,1234567,FV:v1.56\n",
    }
    tap.rewrite = lambda query: lambda raw: replies.get(query, raw)
    assert_withheld(
        *rejected_reply(port, "CH4:POSition?", capsys, received_serial="1234567")
    )
    report = json.loads(Path("refused.json").read_text())
    assert report["queries"][0]["reply"].startswith("TEKTRONIX,MSO2024B,<serial>,")
    assert report["queries"][2]["reply"] == "<serial>\n"


@pytest.mark.parametrize(
    "tail,echo",
    [
        ("C99\r\n9999,FV:v1.56", "C999999"),
        ("C99;9999,FV:v1.56", "C999999"),
        ("123;4567,FV:v1.56", "1234567"),
        ("FV:v1.56,1234567", "1234567"),
        (";C999999,FV:v1.56", "C999999"),
        ("FV:v1.56;1234567", "1234567"),
        ("C888888,C999999,FV:v1.56", "c888888 C999999"),
        ("C888888/C999999,FV:v1.56", "c888888 C999999"),
        ("extra,1234567,FV:v1.56", "1234567"),
    ],
)
def test_withheld_identity_masks_all_earlier_candidates(
    config, device, capsys, tail, echo
):
    # The unit name can echo a Tek serial. Only a number can also occur as
    # a valid position, so use that for the earlier wire echo.
    unit = "scope" if echo.isdigit() else echo.replace(" ", "").lower()
    config.write_text(config.read_text().replace("units.scope", "units." + unit))
    tap, port = device()
    replies = {
        "CH1:POSition?": b"1234567\n" if echo.isdigit() else b"0\n",
        "CH4:POSition?": f"TEKTRONIX,MSO2024B,{tail}\n".encode(),
    }
    tap.rewrite = lambda query: lambda raw: replies.get(query, raw)
    assert_withheld(
        *rejected_reply(port, "CH4:POSition?", capsys, received_serial=echo)
    )
    report = json.loads(Path("refused.json").read_text())
    if echo.isdigit():
        assert report["queries"][2]["reply"] == "<serial>\n"
    else:
        assert report["unit"] == "<serial>" * len(echo.split())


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
        ("DATa:ENCdg?", "control"),  # Embedded NUL
        ("CH4:POSition?", "extra line"),  # Second line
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
