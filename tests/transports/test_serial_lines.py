"""Serial families that exchange lines without prompts."""

import errno
import sys
import termios
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import FakeClock

from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import TransportError
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.serial import LineFraming, LineSettings, open_serial_port

FRAMING = LineFraming(line_ending=b"\n", prompts=(), clear_byte=None)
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
    assert open_serial_port(node, LINES, lower_dtr_rts=True) is port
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

    set_attrs.side_effect = termios.error(errno.EIO, "I/O error")
    with pytest.raises(TransportError, match="EIO"):
        open_serial_port(node, LINES, lower_dtr_rts=True)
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
