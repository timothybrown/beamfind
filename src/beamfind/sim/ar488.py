"""An AR488 at the far end of a ``SimSerialPort``, with pretend instruments behind it: the same
ones as at a link of ``SimGateway`` (``SimLinkDevice``).

It does what the source of firmware 0.53.46 does, which has run in an emulated board and in a
real Uno. What that doesn't settle is in ``tests/sim/assumptions/ar488.txt``.
"""

import errno
from collections.abc import Mapping

from beamfind.sim.vxi11 import SimLinkDevice
from beamfind.transports.ar488 import LINE
from beamfind.transports.serial import LineSettings

VERSION = "AR488 GPIB controller, ver. 0.53.46, 22/05/2026"
_DEFAULTS = {
    "mode": "1",
    "addr": "1",
    "auto": "0",
    "eoi": "0",
    "eos": "0",
    "eot_char": "0",
    "eot_enable": "0",
    "idn": "0",
    "srqauto": "0",
    "flags": "0",
    "read_tmo_ms": "1200",
}
_WAITING_MAX = 64  # bytes, while it does something else
_LINE_MAX = 128
STRAY = b"\xf0"  # from the USB chip, as the port sets its speed


class SimAr488:
    """``devices`` by their GPIB addresses. ``serial`` is its own number, ``saved`` what a
    restart brings back. ``restarts`` says whether DTR restarts it as it goes on, as on an Uno,
    ``boot_s`` for how long. That happens as the port opens, unless the plug came out with it
    open: then DTR was still on, and ``STRAY`` stands in front of the first line. ``adds`` are
    bytes that come 50 ms behind the next version, and ``unplugs`` the ones after which the
    cable is pulled out."""

    def __init__(
        self,
        devices: Mapping[int, SimLinkDevice],
        serial: str | None = None,
        *,
        version: str = VERSION,
        restarts: bool = True,
    ) -> None:
        self.devices = dict(devices)
        self.serial, self.version = serial or "000000000", version
        self.restarts = restarts
        self.saved = dict(_DEFAULTS)
        self.set = dict(self.saved)
        self.boot_s = 1.5
        self.adds = b""
        self.unplugs: bytes | None = None
        self.gone = False
        self.starts = 0
        self.told: list[str] = []  # each line for the adapter itself
        self.heard: list[tuple[int, bytes]] = []  # and each message to an address
        self._waiting = b""  # come and not looked at yet
        self._line = b""
        self._escaped = self._plain = False
        self._free_at = 0.0  # when it's done with what it does
        self._out: list[tuple[float, bytes]] = []

    # The port

    def port_opened(self, now: float) -> None:
        self._out.clear()
        if self.restarts:
            self.dtr_set(True, now)
            self.receive_bytes(STRAY, now)

    def dtr_set(self, on: bool, now: float) -> None:
        if not self.restarts:
            raise OSError(errno.ENOTTY, "no such line")
        before, self._dtr = self._dtr, on
        if before or not on:
            return
        self.starts += 1
        self.set, self._waiting, self._line = dict(self.saved), b"", b""
        self._escaped, self._free_at = False, now + self.boot_s
        self._boots_until = self._free_at
        for device in self.devices.values():
            if hasattr(device, "remote"):
                device.remote = False  # the remote line drops

    _boots_until, _dtr = 0.0, False

    def line_settings_match(self, settings: LineSettings) -> bool:
        return (settings.baud, settings.data_bits) == (LINE.baud, LINE.data_bits)

    def receive_bytes(self, data: bytes, now: float) -> None:
        if now < self._boots_until:
            return
        self._work(now)
        for byte in data:
            if self._free_at > now and len(self._waiting) >= _WAITING_MAX:
                continue  # its buffer is full, and the rest is lost
            self._waiting += bytes([byte])
            self._work(now)
        if self.unplugs is not None and self.unplugs in data:
            self.gone, self.unplugs = True, None

    def output(self, now: float, settings: LineSettings) -> bytes:
        self._work(now)
        came = b"".join(data for at, data in self._out if at <= now)
        self._out = [(at, data) for at, data in self._out if at > now]
        return came

    def _say(self, text: str | bytes) -> None:
        data = text if isinstance(text, bytes) else f"{text}\r\n".encode()
        self._out.append((self._free_at, data))

    # Its loop: one line after the other (``parseInput``, ``execCmd``)

    def _work(self, now: float) -> None:
        while self._waiting and self._free_at <= now:
            byte, self._waiting = self._waiting[:1], self._waiting[1:]
            self._free_at = max(self._free_at, now)
            if self._escaped:
                self._escaped = False
                self._plain |= byte == b"+" and len(self._line) < 2
                self._line += byte
            elif byte == b"\x1b":
                self._escaped = True
            elif byte in b"\r\n":
                line, self._line = self._line, b""
                own = line.startswith(b"++") and not self._plain
                self._plain = False
                if own:
                    self._command(line[2:].decode("latin-1"))
                elif line:
                    self._send(line)
            else:
                self._line += byte
            if len(self._line) >= _LINE_MAX:  # it goes out in pieces
                line, self._line = self._line, b""
                self._send(line)

    def _command(self, text: str) -> None:
        self.told.append(f"++{text}")
        name, _, value = text.strip().partition(" ")
        if text == "ver real":
            self._say(self.version)
            if self.adds:
                self._out.append((self._free_at + 0.05, self.adds))
                self.adds = b""
        elif text == "id serial":
            self._say(self.serial)
        elif text == "read eoi":
            self._read()
        elif name in self.set and value:
            self.set[name] = value
        elif name in self.set:
            self._say(self.set[name])
        else:
            self._say("Unrecognized command")

    @property
    def _patience(self) -> float:
        return int(self.set["read_tmo_ms"]) / 1000

    def _send(self, message: bytes) -> None:
        address = int(self.set["addr"])
        self.heard.append((address, message))
        device = self.devices.get(address)
        ends = {"1": b"\r", "2": b"\n", "3": b""}.get(self.set["eos"], b"\r\n")
        if device is not None and not device.hear(message + ends, True):
            return
        # Nobody took it. With others there it's one wait, on an empty bus three.
        others = any(a != address and not self._off(a) for a in self.devices)
        self._free_at += self._patience * (1 if others else 3)

    def _off(self, address: int) -> bool:
        return getattr(self.devices[address], "off", False)

    def _read(self) -> None:
        address = int(self.set["addr"])
        device = self.devices.get(address)
        said = None if device is None else device.say(65536, self._patience)
        if said is None:
            self._free_at += self._patience
            return
        after, data, end = said
        self._free_at += after
        self._say(data)
        if end and self.set["eot_enable"] == "1":
            self._say(self.set["eot_char"].encode())
        elif not end:
            self._free_at += self._patience
