"""The UsbGpib of XyphroLabs, a GPIB adapter that's a USBTMC device with one instrument behind
it. Its own commands begin with ``!``.

It was written from the source of firmware V2.6 and of Linux's ``usbtmc`` driver. That source
has also run on a computer, with a pretend chip and instrument. Nobody has tried a real one
(``bench-sheets/untested/usbgpib.md``).

**Its version ends every message.** USB takes a message at once, and the adapter then tries to
hand it on with no time limit. So one that the instrument hasn't taken would look sent, and could
still arrive minutes later. The adapter does one thing after the other, so each message is
followed by ``!ver?``, and the version comes back once the instrument has the message.

**An abort ends a message or a reply that didn't come in time,** since closing the device tells
the adapter nothing. It throws away what the adapter holds and resets the bus (IFC), and is no
device clear. Linux names the wrong transfer in it, and so reports an error for one that worked.
What shows that it worked is the version, asked for again.

**A USBTMC clear is a device clear here,** which opens every relay of an HP 3488A. So none goes
out, nor a status poll, whatever the driver says.

**The pulse:** a message is for the adapter itself only right after an "indicator pulse", and
else for the instrument. So nothing that begins with ``!`` goes out before the USB device is
known to be a UsbGpib (``discovery.check_usbgpib``) and has had one.

**A message that broke off leaves its beginning in the instrument,** and the next one is glued
to it. After an abort that's the question who it is, which then gets no answer, so the next
call asks again.

After a lost reply the worker opens the device again, as a network connection (``networked``).
"""

import errno
import fcntl
import re
from collections.abc import Callable

from beamfind.transports.base import (
    ClearAttempt,
    DeadlineExceeded,
    DeviceGone,
    NothingHeard,
    ReplyContract,
    TransportError,
)
from beamfind.transports.usbtmc import (
    _IOC_NONE,
    FdKernelPort,
    KernelPort,
    StbMode,
    UsbtmcTransport,
    _describe,
    _ioc,
    _timeout_ms,
    _unwrap,
)

PULSE = _ioc(_IOC_NONE, 1, 0)  # INDICATOR_PULSE
ABORT = _ioc(_IOC_NONE, 4, 0)  # INITIATE_ABORT_BULK_IN, and what follows it
ASK = "!ver?"
# What opening it sends, as the audit log has it.
OPENING = f"an abort, {ASK}, !autoid? and !addr to the adapter"
# In older ones a read after an abort can give an old reply (its Updates.md, 2026-11-15).
OLDEST = (2, 5)
_VERSION = re.compile(r"V(\d+)\.(\d+)")
AUTOID_ON = (
    "this UsbGpib has AutoID on, so its USB serial number is whatever the instrument answered."
    ' Switch it off, as guide/bench-file.md says under "An instrument behind a UsbGpib"'
)
# What Linux says of an abort that worked, or of one that it couldn't follow to its end.
_DONE_ALL_THE_SAME = (errno.ENOMSG, errno.EAGAIN, errno.EPERM)
# untested: usbgpib-abort
RESET_S = 0.25  # after an abort: what comes before it's done is thrown away
TRIES = 3
_ANSWER_S = 1.0
# untested: usbgpib-own-commands
_BEGIN_S = 0.002  # for it to begin with a message, before the next one's pulse
SEND_S = 3.0  # how long the instrument may take for a message
_SHORTEST_S = 0.1  # the kernel takes no less (``MIN_TIMEOUT_MS``)
_SETTLE_S = 1.0  # of a listener's time, for the abort when nothing came
MOST_AT_ONCE = 1012  # bytes of a reply


class UsbGpibPort(FdKernelPort):
    """The port of a UsbGpib. No other instrument's can send these two."""

    def abort(self) -> None:
        """End the transfer under way."""
        self._call(fcntl.ioctl, self._fd, ABORT)

    def pulse(self) -> None:
        self._call(fcntl.ioctl, self._fd, PULSE)


class UsbGpibTransport(UsbtmcTransport):
    """A Transport to the instrument at ``address``, alone behind the UsbGpib that
    ``open_port`` opens."""

    networked = True
    asks_behind = True  # so a relay switch is asked who it is at the start of each call
    alone = True  # on its bus, so asking again disturbs nobody else
    max_request = MOST_AT_ONCE

    def __init__(
        self, open_port: Callable[[], KernelPort], address: int, **how
    ) -> None:
        super().__init__(open_port, StbMode.NONE, **how)
        self.address = address
        self.opening_clear: ClearAttempt | None = None
        self._version = ""
        self.bar_class_requests("behind a UsbGpib a USBTMC clear resets the instrument")

    # Opening

    def open(self) -> None:
        self._attach_port()
        self.poisoned, self._why = False, ""
        self.opening_clear = ClearAttempt(OPENING)
        try:
            self._start()
        except (TransportError, OSError) as error:
            failed = error
            if isinstance(error, OSError):
                what = _describe(error)
                failed = TransportError(f"the UsbGpib at {self.node}: {what}")
            self.opening_clear = ClearAttempt(OPENING, failed)
            self.close()
            raise failed from error

    def _start(self) -> None:
        self._settle()
        found = _VERSION.fullmatch(self._version)
        assert found is not None
        if (int(found[1]), int(found[2])) < OLDEST:
            raise TransportError(
                f"the UsbGpib has firmware {self._version}, and ones before"
                f" V{OLDEST[0]}.{OLDEST[1]} can give an old reply for a new one. Load a"
                " newer one, as its manual says"
            )
        if (autoid := self._own("!autoid?", _ANSWER_S)) != "off":
            raise TransportError(f"{AUTOID_ON}. The adapter says {autoid!r}")
        # Another program can have left another address, until the adapter loses its power.
        port = self._require_open()
        port.pulse()
        port.write(f"!addr {self.address}\n".encode())
        self._sleep(_BEGIN_S)
        if self._own(ASK, _ANSWER_S) != self._version:
            raise TransportError("the UsbGpib is out of step. Unplug it once")

    def _settle(self) -> None:
        """End whatever the adapter does, and see that it answers in step again."""
        for _ in range(TRIES):
            self._abort()
            self._sleep(RESET_S)
            try:
                self._version = self._own(ASK, _ANSWER_S)
            except TimeoutError:
                continue
            if _VERSION.fullmatch(self._version):
                return
        raise TransportError(
            f"the UsbGpib at {self.node} didn't give its firmware's version. Unplug it once"
        )

    def _abort(self) -> None:
        try:
            self._require_open().abort()
        except OSError as error:
            if error.errno not in _DONE_ALL_THE_SAME:
                raise

    def _own(self, question: str, wait_s: float) -> str:
        """The adapter's answer to a question of its own."""
        port = self._require_open()
        port.set_timeout(_timeout_ms(wait_s))
        port.pulse()
        port.write(f"{question}\n".encode())
        return port.read(16).decode("latin-1")

    def let_go(self, deadline: float) -> None:
        """At the end of a call. Nobody else is on that bus, so the device stays open."""

    # Messages

    def _write(
        self, port: KernelPort, message: bytes, command: str, deadline: float
    ) -> None:
        patience = min(SEND_S, deadline - self._clock() - _BEGIN_S)
        if patience < _SHORTEST_S:
            raise DeadlineExceeded("no time for another message; nothing was sent")
        super()._write(port, message, command, deadline)
        try:
            self._sleep(_BEGIN_S)
            said = self._own(ASK, patience)
        except TimeoutError as error:
            detail = f"the instrument didn't take it in {patience:.0f} s"
            raise self._ambiguous("write", detail) from error
        except (OSError, DeviceGone) as error:
            raise self._ambiguous("write", str(error)) from error
        if said != self._version:
            raise self._ambiguous("write", f"{said[:32]!r} came in between")

    def _ambiguous(self, phase, detail):
        """Also ends what the adapter does, so that nothing arrives later."""
        error = super()._ambiguous(phase, detail)
        try:
            self._abort()
        except (OSError, TransportError) as failed:
            error.add_note(f"the abort failed too: {failed}")
        return error

    def listen(self, contract: ReplyContract, deadline: float) -> bytes:
        """What the instrument has to say, with no message to it."""
        port = self._usable()
        end = min(deadline - _SETTLE_S, self._clock() + contract.deadline_s)
        if (wait_s := end - self._clock()) <= 0:
            raise DeadlineExceeded("no time to listen")
        self._command = "a reading"
        data = bytearray()
        try:
            port.set_timeout(_timeout_ms(wait_s))
            try:
                whole = self._read_transfer(port, data, contract.max_bytes + 1)
            except TimeoutError:
                self._settle()
                raise NothingHeard(
                    "the instrument had nothing to say in time"
                ) from None
            if not whole:
                self._read_into(port, data, contract.max_bytes, end)
        except OSError as error:
            raise self._ambiguous("read", _describe(error)) from error
        return _unwrap(contract, bytes(data))

    def clear_for_stop(self, deadline: float) -> None:
        self._refuse_class_request("clear")
