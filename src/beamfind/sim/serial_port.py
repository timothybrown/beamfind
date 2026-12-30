"""A serial port, simulated: the port ``open_serial_port`` would give the transport.

``SimSerialPort`` stands in for pyserial's ``Serial`` around a simulated device at the
far end of the cable (a ``SimLineDevice``, such as ``SimDMM4020``), so tests drive
the real ``SerialTransport``, as ``SimKernelPort`` does for USBTMC. What it models:

- **Reads follow pyserial's rules:** ``read(n)`` returns once ``n`` bytes have come,
  or with what came before ``timeout`` runs out (0: at once). While it waits it
  sleeps in steps of up to 10 ms, on ``sleep``, which must advance ``clock``. A
  sleep that wakes late never brings bytes that came after the deadline.
  ``in_waiting`` counts the bytes already there, and ``reset_input_buffer`` drops
  them. It opens with ``timeout`` and ``write_timeout`` at 0, as
  ``open_serial_port`` does.
- **Writes never block:** every byte reaches the device at once, so
  ``write_timeout`` is kept but never reached.
- **Line settings:** a byte crosses only if the port's settings (baud, data bits,
  parity, stop bits, flow control) match the device's when it is sent: a write while
  they differ never reaches the device, and what the device sent while they differed
  never arrives, even once they match again. Setting ``baudrate`` changes the port's.
  With ``xonxoff`` the bytes 0x11 and 0x13 never arrive.
- **Unplugging:** while ``device.gone`` is set, every call but ``close`` raises
  ``OSError(ENODEV)``, which the transport reports as the device gone. ``close``
  always works; a closed port refuses everything with ``EBADF``.
- **Hang-up:** set ``port.hung_up`` to leave this descriptor readable but
  returning no bytes, even if the instrument is back on another port.

For tests: ``writes`` holds the bytes of each write, and ``clear_calls`` counts the
Ctrl-C bytes (0x03) handed to the device.
"""

import errno
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Protocol

from beamfind.transports.serial import LineSettings

_WAIT_STEP_S = 0.01  # how often a waiting read looks for bytes
# A read with no timeout that finds nothing for this long fails the test, which would
# otherwise hang: the transport always sets a timeout.
BLOCK_LIMIT_S = 60.0
CTRL_C = 0x03
XON_XOFF = b"\x11\x13"


class SimLineDevice(Protocol):
    """A simulated instrument on a serial line, as the simulated port drives it.

    A device may optionally implement ``port_opened(now)``. Each new port calls
    it once at construction with the opening time on the shared clock. One may also have
    ``dtr_set(on, now)``, for the DTR line, which closing the port switches off. A device
    that's unplugged then doesn't hear of that.
    """

    gone: bool  # the cable is unplugged; tests set it, and clear it to plug it back

    def receive_bytes(self, data: bytes, now: float) -> None:
        """Take ``data``, arriving at ``now``."""
        ...

    def output(self, now: float, settings: LineSettings) -> bytes:
        """The bytes the device has sent by ``now`` and not yet given out, of those
        sent at line settings matching ``settings``; the others are lost."""
        ...

    def line_settings_match(self, settings: LineSettings) -> bool:
        """Whether a port at ``settings`` can talk to the device."""
        ...


class SimSerialPort:
    """A simulated serial port, open on ``device`` at ``settings``.

    ``clock`` is the clock the device runs on, and ``sleep`` must advance it: tests
    pass a FakeClock's ``monotonic`` and ``sleep`` to both.
    """

    closed = True  # until it's open
    _dtr = True

    def __init__(
        self,
        device: SimLineDevice,
        settings: LineSettings,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self.device = device
        self.settings = settings
        self.timeout: float | None = 0
        self.write_timeout: float | None = 0
        self.writes: list[bytes] = []
        self.clear_calls = 0
        self.closed = False
        self.hung_up = False
        self._clock = clock
        self._sleep = sleep
        self._received = bytearray()  # bytes come from the device and not yet read
        port_opened = getattr(device, "port_opened", None)
        if port_opened is not None:
            port_opened(clock())

    @property
    def dtr(self) -> bool:
        return self._dtr

    @dtr.setter
    def dtr(self, on: bool) -> None:
        if self.closed:  # it's how the line will be once the port opens
            self._dtr = on
            return
        self._check()
        self._set_dtr(on)

    def _set_dtr(self, on: bool) -> None:
        self._dtr = on
        if (dtr_set := getattr(self.device, "dtr_set", None)) is not None:
            dtr_set(on, self._clock())

    @property
    def baudrate(self) -> int:
        return self.settings.baud

    @baudrate.setter
    def baudrate(self, baud: int) -> None:
        self._check()
        self._take_output()  # what came before crossed at the speed before
        self.settings = replace(self.settings, baud=baud)

    @property
    def in_waiting(self) -> int:
        self._check()
        if self.hung_up:
            return 1  # signal readiness even though read will return no bytes
        self._take_output()
        return len(self._received)

    def write(self, data: bytes) -> int:
        self._check()
        if self.hung_up:
            raise OSError(errno.ENODEV, "the serial port hung up")
        data = bytes(data)
        self.writes.append(data)
        if self._linked():
            self.clear_calls += data.count(CTRL_C)
            self.device.receive_bytes(data, self._clock())
        return len(data)

    def read(self, size: int) -> bytes:
        self._check()
        start = self._clock()
        end = None if self.timeout is None else start + self.timeout
        while True:
            if self.hung_up:
                return b""
            # Only what arrived by the deadline, however late the sleep woke.
            self._take_output(end)
            if len(self._received) >= size:
                break
            now = self._clock()
            if end is not None and now >= end:
                break
            if end is None and now - start >= BLOCK_LIMIT_S:
                raise AssertionError(
                    f"a read with no timeout found nothing for {BLOCK_LIMIT_S} s"
                )
            self._sleep(_WAIT_STEP_S if end is None else min(_WAIT_STEP_S, end - now))
            self._check()  # the cable can be unplugged mid-read
        data = bytes(self._received[:size])
        del self._received[:size]
        return data

    def reset_input_buffer(self) -> None:
        self._check()
        self._take_output()
        self._received.clear()

    def close(self) -> None:
        if not (self.closed or self.device.gone or self.hung_up):
            with suppress(OSError):  # it may have no such line
                self._set_dtr(False)
        self.closed = True

    def _take_output(self, until: float | None = None) -> None:
        """Move what the device has sent by now, or by ``until`` if that is earlier,
        into the port; what it sent at other line settings is lost."""
        now = self._clock()
        when = now if until is None else min(now, until)
        came = self.device.output(when, self.settings)
        if self.settings.flow_control == "xonxoff":  # the tty takes these for itself
            came = came.translate(None, XON_XOFF)
        self._received += came

    def _linked(self) -> bool:
        return self.device.line_settings_match(self.settings)

    def _check(self) -> None:
        if self.closed:
            raise OSError(errno.EBADF, "the port is closed")
        if self.device.gone:
            raise OSError(errno.ENODEV, "No such device")
