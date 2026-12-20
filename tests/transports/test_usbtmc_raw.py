"""Sending definite-length blocks through USBTMC."""

import pytest
from conftest import FakeClock, ScriptedDevice

from beamfind.sim.kernel import SimKernelPort
from beamfind.transports import usbtmc
from beamfind.transports.base import AmbiguousIO, TransportError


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
