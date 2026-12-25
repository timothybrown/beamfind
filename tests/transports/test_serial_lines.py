"""Serial families that exchange lines without prompts."""

import errno
import sys
import termios
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import FakeClock

from beamfind.app import _sim_opener
from beamfind.instruments.base import Driver
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import (
    DeviceGone,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.open import Serial
from beamfind.transports.owon_oel import OwonOELTransport
from beamfind.transports.serial import LineFraming, LineSettings, open_serial_port

FRAMING = LineFraming(
    line_ending=b"\n", prompts=(), clear_byte=None, lower_dtr_rts=True
)
LINES = LineSettings(115200, 8, "none", 1, "none", FRAMING)


def test_the_opener_lowers_dtr_and_rts(monkeypatch):
    node = DeviceNode(Path("/dev/ttyUSB0"), "1-2", "1a86", "7523", "")
    port = Mock(dtr=True, rts=True)
    serial = Mock(return_value=port)
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=serial))
    flags = termios.CLOCAL | termios.CREAD

    def open_port():
        assert port.port == str(node.path)
        assert port.dtr is port.rts is False
        port.dtr = port.rts = True  # force the check immediately after open

    port.open.side_effect = open_port

    def get_attrs(fd):
        assert fd == port.fileno()
        assert port.dtr is port.rts is False
        return [0, 0, flags | termios.HUPCL, 0, 0, 0, []]

    set_attrs = Mock()
    monkeypatch.setattr(termios, "tcgetattr", get_attrs)
    monkeypatch.setattr(termios, "tcsetattr", set_attrs)
    assert open_serial_port(node, LINES) is port
    port.open.assert_called_once()
    options = serial.call_args.kwargs
    assert options["port"] is None
    assert options["exclusive"] is True
    assert (
        options["baudrate"],
        options["bytesize"],
        options["parity"],
        options["stopbits"],
    ) == (115200, 8, "N", 1)
    assert not any(options[key] for key in ("xonxoff", "rtscts", "dsrdtr"))
    set_attrs.assert_called_once_with(
        port.fileno(), termios.TCSANOW, [0, 0, flags, 0, 0, 0, []]
    )

    # The load opts in on each real open. Building a transport does no I/O.
    link = OwonOELTransport.for_node(node, LINES)
    serial.assert_called_once()
    link.open()
    assert (link.node, link.usb_path) == (str(node.path), node.usb_path)
    assert set_attrs.call_count == 2
    link.close()
    port.close.assert_called_once()
    port.close.reset_mock()

    set_attrs.side_effect = termios.error(errno.EIO, "I/O error")
    with pytest.raises(TransportError, match="EIO"):
        open_serial_port(node, LINES)
    port.close.assert_called_once()


def test_a_hung_up_port_reads_as_gone_not_as_silence():
    clock = FakeClock()
    device = Mock(gone=False)
    device.output.return_value = b""
    port = SimSerialPort(device, LINES, clock=clock.monotonic, sleep=clock.sleep)
    port.timeout = 1
    port.hung_up = True
    start = clock.now
    assert port.in_waiting > 0
    assert port.read(1) == b""
    assert port.in_waiting > 0
    assert clock.now == start

    link = OwonOELTransport(
        lambda: port, LINES, clock=clock.monotonic, sleep=clock.sleep
    )
    link.open()
    with pytest.raises(DeviceGone):
        link.send("INP?", start + 1)
    assert clock.now == start + 0.250
    assert port.writes == []
    assert link.poisoned
    link.close()

    port = SimSerialPort(device, LINES, clock=clock.monotonic, sleep=clock.sleep)
    link.open()
    link.send("INP?", start + 1)
    port.hung_up = True
    with pytest.raises(DeviceGone):
        link.receive(ReplyContract(ReplyKind.LINE), start + 1)
    with pytest.raises(DeviceGone):
        link.clear(start + 1)
    assert clock.now == start + 0.500  # only the two opening gaps elapsed
    assert link.poisoned

    # pyserial raises this even when a replacement cable already has the old name.
    port.hung_up = False
    port.read = Mock(
        side_effect=OSError("device reports readiness to read but returned no data")
    )
    with pytest.raises(DeviceGone):
        link.clear(start + 1)


def test_a_serial_family_gets_its_own_transport_in_simulation(unit_config):
    class Family(Driver):
        reached_by = (Serial(OwonOELTransport),)
        line_framing = FRAMING

    config = unit_config(
        name="load",
        driver="owon_oel",
        usb_vid="1a86",
        usb_pid="7523",
        baud=115200,
        data_bits=8,
        parity="none",
        stop_bits=1,
        flow_control="none",
    )
    clock = FakeClock()
    device = Mock(gone=False)
    device.output.return_value = b""
    opener = _sim_opener(
        device, Family, config, clock.monotonic, clock.sleep, usb_path="1-2"
    )
    first = opener()
    assert isinstance(first, OwonOELTransport)
    assert first.usb_path == "1-2"
    first.open()
    first.send("INP?", clock.now + 1)
    device.receive_bytes.assert_called_once_with(b"INP?\n", clock.now)
    device.output.assert_called_with(clock.now, LINES)
    first.close()
    second = opener()
    assert second is not first
    second.open()
    second.send("INP?", clock.now + 1)
    assert device.receive_bytes.call_count == 2
    second.close()
