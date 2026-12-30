"""A UsbGpib at the far end of a port of its own (``SimUsbGpibPort``), with pretend instruments behind it: the same
ones as at a link of ``SimGateway`` (``SimLinkDevice``).

It does what the source of firmware V2.6 does. What that doesn't settle is in
``tests/sim/assumptions/usbgpib.txt``.
"""

import errno
from collections.abc import Callable, Mapping

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.vxi11 import SimLinkDevice

_PIECE = 1012  # bytes of a reply in one transfer


class SimUsbGpibPort(SimKernelPort):
    """What ``UsbGpibPort`` adds, around a ``SimUsbGpib``."""

    device: SimUsbGpib

    def read(self, size: int) -> bytes:
        self.device.on_read_wait(self.timeout_ms / 1000)
        return super().read(size)

    def abort(self) -> None:
        """As Linux does it: an error can come back though the device did as asked."""
        self._check()
        if (code := self.device.abort()) is not None:
            raise OSError(code, "INITIATE_ABORT_BULK_IN")

    def pulse(self) -> None:
        self._check()
        self.device.pulse()


class SimUsbGpib:
    """``devices`` by their GPIB addresses. ``deaf_until`` is when they take a message again,
    ``cuts`` a message after which the plug is pulled. ``abort_says`` is what Linux makes of an
    abort, and the next one takes ``reset_s``."""

    stalled = False
    tracks_request_tags = True  # an answer to an older read is thrown away
    autoid = "off"
    abort_says: int | None = errno.ENOMSG
    reset_s = 0.05
    deaf_until = 0.0
    cuts: bytes | None = None

    def __init__(
        self,
        devices: Mapping[int, SimLinkDevice],
        *,
        clock: Callable[[], float],
        version: str = "V2.6",
    ) -> None:
        self.devices, self.clock, self.version = dict(devices), clock, version
        self.address = min(self.devices)  # the one that it has found by itself
        self.unplugged = False
        self.connection = 0
        self.told: list[str] = []  # each command for the adapter itself
        self.heard: list[tuple[int, bytes]] = []  # and each message to an address
        self.aborts = self.clears = 0
        self._armed = False  # by a pulse
        # Messages, and reads by tag and size
        self._todo: list[bytes | tuple[int, int]] = []
        self._doing: bytes | tuple[int, int] | None = None
        self._ready: tuple[int, float, bytes, bool] | None = None
        self._own = b""  # its answer to a command of its own
        self._tag, self._wait_s, self._look_at = 0, 0.0, 0.0
        self._reset_at: float | None = None

    @property
    def gone(self) -> bool:
        """It's on USB only while an instrument on its bus is on."""
        on = any(not getattr(device, "off", False) for device in self.devices.values())
        return self.unplugged or not on

    # What comes from the computer

    def handle(self, message: bytes) -> None:
        self._todo.append(message)
        self._work()
        if self.cuts is not None and message.startswith(self.cuts):
            self.unplugged, self.cuts = True, None

    def on_read_wait(self, seconds: float) -> None:
        self._wait_s = seconds

    def on_read_request(self, size: int) -> None:
        self._tag += 1
        self._todo.append((self._tag, min(size, _PIECE)))
        self._look_at = 0.0
        self._work()

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        self._work()
        if self._ready is None or self._ready[1] > self.clock():
            return None
        (tag, _, data, end), self._ready = self._ready, None
        return (data, end) if tag == self._tag else (b"", False)

    def reply_pending(self) -> bool:
        self._work()
        return self._ready is None or self._ready[1] > self.clock()

    def bulk_out_fault(self) -> None:
        return None

    def on_unanswered_read(self) -> None: ...

    def abort(self) -> int | None:
        self._work()
        self.aborts += 1
        if self._reset_at is None:
            self._reset_at, self.reset_s = self.clock() + self.reset_s, 0.05
        return self.abort_says

    def pulse(self) -> None:
        self._work()
        self._armed = True

    def clear(self) -> None:
        self.clears += 1

    def stb(self) -> int:
        raise AssertionError("a status poll went to a UsbGpib")

    # Its loop: one thing after the other (``TMC_Task``)

    def _work(self) -> None:
        now = self.clock()
        if self._reset_at is not None:
            if now < self._reset_at:
                return  # what comes meanwhile is thrown away with the rest
            self._todo, self._doing, self._ready = [], None, None
            self._own, self._reset_at = b"", None
        while self._doing is not None or self._todo:
            if self._doing is None:
                self._doing, self._ready = self._todo.pop(0), None
                if isinstance(self._doing, bytes) and self._for_itself(self._doing):
                    self._doing = None
                    continue
            if isinstance(self._doing, bytes):
                device = self.devices.get(self.address)
                if now < self.deaf_until or device is None:
                    return  # it tries on, for as long as it takes
                if device.hear(self._doing, True):
                    return
                self.heard.append((self.address, self._doing))
            elif not self._read(*self._doing, now):
                return
            self._doing = None

    def _for_itself(self, message: bytes) -> bool:
        armed, self._armed = self._armed, False
        if not (armed and message.startswith(b"!")):
            return False
        text = message.decode().strip()
        self.told.append(text)
        self._own = {"!ver?": self.version, "!autoid?": self.autoid}.get(
            text, ""
        ).encode()
        if text.startswith("!addr "):
            self.address = int(text.split()[1])
        return True

    def _read(self, tag: int, size: int, now: float) -> bool:
        if self._own:
            self._ready, self._own = (tag, now, self._own, True), b""
            return True
        device = self.devices.get(self.address)
        if device is None or now < self._look_at:
            return False
        # Asked to talk once, and looked at again when the computer has given up.
        wait_s, self._wait_s = self._wait_s, 0.0
        if (said := device.say(size, wait_s)) is None:
            self._look_at = now + wait_s
            return False
        after, data, end = said
        self._ready = (tag, self.clock() + after, data, end)
        return True
