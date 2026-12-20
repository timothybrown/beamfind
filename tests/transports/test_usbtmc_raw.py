"""USBTMC bulk-IN without a request, and sending definite-length blocks."""

import ctypes
import errno
import fcntl
import os
import struct

import pytest
from conftest import FakeClock, ScriptedDevice

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.transports import usbtmc
from beamfind.transports.base import AmbiguousIO, DeviceGone, TransportError


def test_request_read_sends_only_the_usbtmc_request(monkeypatch, tmp_path):
    node = tmp_path / "usbtmc0"
    node.touch()
    packets = []
    written = 12

    def ioctl(fd, request, arg):
        if request == usbtmc.AUTO_ABORT:
            return 0
        assert request == (0xC0145B0D if struct.calcsize("P") == 8 else 0xC0105B0D)
        size, _, flags = struct.unpack_from("=III", arg)
        assert size == 12 and flags == 0
        address = struct.unpack_from("P", arg, 12)[0]
        packets.append(ctypes.string_at(address, size))
        struct.pack_into("=I", arg, 4, written)
        return 0

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    port = usbtmc.FdKernelPort(node)
    try:
        port.request_read(262153)
        assert packets == [b"\x02\x55\xaa\x00\x09\x00\x04\x00" + bytes(4)]
        written = 11
        with pytest.raises(OSError, match="short"):
            port.request_read(8192)
        assert len(packets) == 2
    finally:
        port.close()


def test_raw_collection_keeps_the_reply_to_an_older_request():
    clock = FakeClock()
    device = SimTekAFG(clock=clock.monotonic)
    port = SimKernelPort(device, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(100)
    with pytest.raises(TimeoutError):
        port.read(64)
    port.write(b"OUTPut1?\n")
    port.request_read(64)
    assert port.read_raw(64) == (b"0\n", True)
    assert device.requests_behind == 1
    port.write(b"*IDN?\n")
    assert port.read_raw(64)[0].startswith(b"TEKTRONIX,AFG2021,1234567,")
    assert device.requests_behind == 0
    assert port.read_calls == 1


def test_raw_read_sends_no_request(monkeypatch, tmp_path):
    # linux/usb/tmc.h: packed usbtmc_message, three u32s then a native pointer.
    node = tmp_path / "usbtmc0"
    node.touch()
    payload = b"0\n"
    packet = struct.pack("<BBBBIB3x", 2, 6, 249, 0, len(payload), 1) + payload
    failure = None
    calls = []

    def ioctl(fd, request, arg):
        if request == usbtmc.AUTO_ABORT:
            return 0
        calls.append(request)
        assert request == (0xC0145B0E if struct.calcsize("P") == 8 else 0xC0105B0E)
        size, _, flags = struct.unpack_from("=III", arg)
        assert size >= 12 + 64 and flags == 0
        address = struct.unpack_from("P", arg, 12)[0]
        if packet is not None:
            ctypes.memmove(address, packet, len(packet))
            struct.pack_into("=I", arg, 4, len(packet))
        if failure:
            raise OSError(failure, os.strerror(failure))
        return 0

    def ordinary_read(fd, size):
        pytest.fail("read would have queued a request")

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    monkeypatch.setattr(os, "read", ordinary_read)
    port = usbtmc.FdKernelPort(node)
    try:
        assert port.read_raw(64) == (payload, True)
        assert len(calls) == 1
        packet += b"\x00\x00"
        assert port.read_raw(64) == (payload, True)
        # The second held request in the bench run got just a header.
        packet = struct.pack("<BBBBIB3x", 2, 7, 248, 0, 0, 1)
        assert port.read_raw(64) == (b"", True)
        packet = struct.pack("<BBBBIB3x", 2, 8, 247, 0, 4, 0) + b"part"
        assert port.read_raw(64) == (b"part", False)
        packet = packet[:-1]
        with pytest.raises(OSError):
            port.read_raw(64)  # truncated transfer
        failure = errno.ETIMEDOUT
        with pytest.raises(TimeoutError) as caught:
            port.read_raw(64)
        assert not isinstance(caught.value, usbtmc.RawReadTimeout)
        packet = None  # no transferred count returned
        with pytest.raises(TimeoutError) as caught:
            port.read_raw(64)
        assert not isinstance(caught.value, usbtmc.RawReadTimeout)
        packet = b""
        with pytest.raises(usbtmc.RawReadTimeout):
            port.read_raw(64)
        failure = None
        with pytest.raises(OSError):
            port.read_raw(64)  # success with zero bytes isn't the bench timeout
        failure = errno.ENODEV
        with pytest.raises(DeviceGone):
            port.read_raw(64)
    finally:
        port.close()


def test_sim_kernel_raw_read_returns_a_queued_reply():
    clock = FakeClock()
    device = SimTekAFG(clock=clock.monotonic)
    port = SimKernelPort(device, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(200)
    with pytest.raises(TimeoutError):
        port.read(64)
    assert device.requests_behind == 1
    port.write(b"OUTPut1?\n")
    assert port.read_raw(64) == (b"0\n", True)
    assert port.transfer_attributes() == 0  # MSG_IN_ATTR belongs to ordinary reads
    start = clock.now
    with pytest.raises(usbtmc.RawReadTimeout) as caught:
        port.read_raw(64)
    assert caught.value.errno == errno.ETIMEDOUT
    assert clock.now - start == pytest.approx(0.2)
    assert device.requests_behind == 0
    assert port.read_calls == 1
    port.close()

    # With no sleep this descriptor times out while a reply is coming.
    # A fresh one draining it mustn't throw away the next reply as stale.
    old = SimKernelPort(device, clock=clock.monotonic)
    old.write(b"OUTPut1?\n")
    with pytest.raises(TimeoutError):
        old.read(64)
    old.close()
    port = SimKernelPort(device, clock=clock.monotonic, sleep=clock.sleep)
    assert port.read_raw(64) == (b"0\n", True)
    port.write(b"*IDN?\n")
    assert port.read(64).startswith(b"TEKTRONIX,AFG2021,1234567,")
    device.gone = True
    with pytest.raises(DeviceGone):
        port.read_raw(64)


def test_format_block_writes_a_definite_length_block():
    for payload, header in (
        (b"", b"#10"),
        (b"\xff\x00#\n", b"#14"),
        (bytes(range(10)), b"#210"),
        (bytes(range(256)) * 1024, b"#6262144"),
    ):
        block = usbtmc.format_block(payload)
        assert block == header + payload
        assert usbtmc._block_payload(block) == payload


def test_a_byte_send_counts_its_bytes():
    clock = FakeClock()
    device = ScriptedDevice({}, clock=clock.monotonic)
    port = SimKernelPort(device, clock=clock.monotonic)
    transport = usbtmc.UsbtmcTransport(
        lambda: port, usbtmc.StbMode.NONE, clock=clock.monotonic
    )
    transport.open()
    deadline = clock.now + 2
    message = b"DATA #14\x00\xff\n#"
    with pytest.raises(ValueError, match="ASCII"):
        transport.send("DATA \xff", deadline)
    transport.send_bytes(message, deadline)
    assert port.writes == [message]
    assert port.timeout_ms == 2000
    port.short_write_next = len(message) - 1
    with pytest.raises(AmbiguousIO, match=f"of {len(message)} bytes") as caught:
        transport.send_bytes(message, deadline)
    assert caught.value.phase == "write" and transport.poisoned
    assert "\\xff" not in str(caught.value)
    with pytest.raises(TransportError, match="needs recovery"):
        transport.send_bytes(message, deadline)
    assert port.writes == [message, message[:-1]]
