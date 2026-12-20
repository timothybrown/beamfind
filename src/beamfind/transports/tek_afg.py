"""Recover the Tektronix AFG2021's USBTMC link (bench, 2026-12-13).

A read without an answer leaves a request on the AFG. Every ordinary read
then adds another request while collecting an answer to the previous one.
Only the raw bulk-IN read lets a query spend a request without replacing it.
Reopening and a USBTMC clear both left the requests in place on the bench.

The resync never reads the status byte. The bench only saw the AFG answer
READ_STB while idle, the 2230 failed it with EIO while a reply waited, and a
stalled one takes 5 s. Where a reply may have been lost, the resync looks for
a queued transfer, then requests one and waits as long as the largest reply
takes at the slowest rate it allows. Every wait is taken from the time left
after the step before it.
"""

import math
from dataclasses import dataclass, field
from typing import Literal

from beamfind.transports.base import (
    AmbiguousIO,
    ClearAttempt,
    DeadlineExceeded,
    DeviceGone,
    TransportError,
)
from beamfind.transports.usbtmc import (
    EOM,
    MIN_TIMEOUT_MS,
    KernelPort,
    RawReadTimeout,
    UsbtmcTransport,
    _block_header,
    _describe,
)

# common.idn, pinned to the verified catalog form by the transport tests.
_IDN = "*IDN?"
_PROBE = (_IDN + "\n").encode("ascii")
_IDN_MAX = 256
# The largest reply seen on the bench, including its block header and LF.
# On a new connection the original request and header may both be lost.
_MAX_REPLY = 262153
# The bench read the largest reply in 0.82 s. Allow transfers at down to a
# seventh of that rate, about 45.7 kB/s: the largest then takes 5.74 s.
_SLOWEST_MS = 5740
_SLOWEST_RATE = _MAX_REPLY * 1000 / _SLOWEST_MS  # bytes per second
# A read request (12 bytes out) may take this long to be accepted.
_REQUEST_MS = 1000
# The successful resync waited 0.5 s for each raw identity transfer
# (usually there within 10 ms).
_PROBE_MS = 500
# Run 1 measured 977 ms after switching from AM to FM. A held request
# can still be waiting for a line, even the probe's, during that second.
_SLOW_LINE_S = 1.0
# After a wait, keep two writes and the empty check: the first probe may
# only answer the resync's own request, left held when nothing came.
_PROBES_RESERVE_MS = 2 * MIN_TIMEOUT_MS + _PROBE_MS


def _transfer_ms(size: int) -> int:
    """How long ``size`` bytes may take at the slowest rate allowed."""
    return math.ceil(size / _SLOWEST_RATE * 1000)


def _is_identity(reply: bytes) -> bool:
    """Whether ``reply`` has the form of an *IDN? reply: four fields of text."""
    line = reply.removesuffix(b"\n")
    return (
        reply.endswith(b"\n")
        and line.isascii()
        and line.count(b",") == 3
        and all(line.split(b","))
    )


class ResyncFailed(TransportError):
    """The resync started and didn't finish, so the link may be out of step.

    The transport stays poisoned. A device that went away during it raises
    DeviceGone instead, and a deadline that passed first DeadlineExceeded.
    """


@dataclass
class _PartialReply:
    """What a drain must still respect, even if the drain itself failed."""

    request: int = _MAX_REPLY  # what the last read request asked for
    data: bytearray = field(default_factory=bytearray)
    from_start: bool = True
    # A timeout can leave a transfer pending. Other I/O errors can also
    # mean the request never arrived. A probe must only be collected raw.
    state: Literal["idle", "pending", "uncertain", "attributes", "probe"] = "idle"

    def remaining(self) -> int:
        # The contract's cap only ends the caller's read. The rest of the reply
        # is still owed: drain to its block length, or else the family's bound.
        cap = _MAX_REPLY
        if self.from_start and self.data.startswith(b"#") and len(self.data) >= 2:
            count = self.data[1:2]
            if not count.isdigit() or len(self.data) >= 2 + int(count):
                start, length = _block_header(self.data)
                stop = start + length
                if len(self.data) == stop + 1 and not self.data.endswith(b"\n"):
                    raise ResyncFailed("only LF may follow an AFG block")
                cap = min(cap, stop + 1)
        return cap - len(self.data)


class TekAFGTransport(UsbtmcTransport):
    """Clear by resyncing. The worker still checks identity after open."""

    clear_text = f"AFG resync ({_IDN} with raw bulk-IN)"
    opening_clear: ClearAttempt | None = None
    # A quick look for a queued transfer (0.1 s), a slow request (1 s), the
    # largest reply at the slowest rate (5.74 s) and the probes (0.7 s) make
    # 7.54 s. The rest is slack for the time each step itself takes.
    clear_budget_s = 7.6
    _partial: _PartialReply | None = None
    _line_ready_by = 0.0
    _last_was_probe = True
    _request_held = False
    # Set when a binary write may have been cut short. The AFG may still be
    # reading its block and take every probe as data, so silence proves
    # nothing: the resync asks for the probe's reply itself, and only an
    # identity reply shows the link is in step.
    _block_cut = False

    def open(self) -> None:
        self.opening_clear = None
        self._attach_port()
        # A previous descriptor may have consumed the header. Even a valid
        # block prefix can just be the next few bytes of waveform samples.
        self._partial = _PartialReply(from_start=False)
        self._line_ready_by = 0.0
        self._last_was_probe = True
        try:
            self.clear(float("inf"))
        except BaseException as error:
            self.opening_clear = ClearAttempt(self.clear_text, error)
            self.close()
            raise
        self.opening_clear = ClearAttempt(self.clear_text)

    def _write(
        self, port: KernelPort, message: bytes, command: str, deadline: float
    ) -> None:
        try:
            super()._write(port, message, command, deadline)
        except AmbiguousIO:
            # The write itself sent no read request. A previous query
            # could have been partly collected outside receive().
            self._partial = _PartialReply(from_start=self._partial is None)
            if command == "binary message":
                self._block_cut = True
            raise
        self._last_was_probe = False
        # A query alone leaves an unread reply. The next message can
        # interrupt it safely until a read actually issues a request.
        self._partial = _PartialReply() if "?" in command else None

    def poison(self, reason: str) -> None:
        # An external report of lost data can mean the header was already
        # consumed. Preserve any more specific evidence from a failed read.
        if not self.poisoned and not self._last_was_probe:
            self._partial = _PartialReply(from_start=False)
        super().poison(reason)

    def _read_message(self, port: KernelPort, max_bytes: int, end: float) -> bytes:
        self._partial = _PartialReply()
        reply = self._read_into(port, self._partial.data, max_bytes, end)
        self._partial = None
        self._line_ready_by = 0.0
        return reply

    def _read_transfer(self, port: KernelPort, data: bytearray, size: int) -> bool:
        reply = self._partial
        assert reply is not None and data is reply.data
        before = len(data)
        if not before:
            self._line_ready_by = self._clock() + _SLOW_LINE_S
        reply.state = "uncertain"
        reply.request = size
        try:
            eom = super()._read_transfer(port, data, size)
        except OSError as error:
            if len(data) > before:
                reply.state = "attributes"  # only MSG_IN_ATTR failed
            elif isinstance(error, TimeoutError):
                reply.state = "pending"
            raise
        reply.state = "idle"
        return eom

    def clear(self, deadline: float) -> None:
        self._refuse_class_request("clear")
        port = self._require_open()
        super().poison("AFG resync did not finish")
        now = self._clock()
        # Start one wait for the lost descriptor or header. A retry must
        # still get credit for time spent in the previous clear.
        if self._partial and not self._partial.from_start and not self._line_ready_by:
            self._line_ready_by = now + _SLOW_LINE_S
        end = min(deadline, now + self.clear_budget_s)
        if now >= end:
            raise DeadlineExceeded("deadline passed before the AFG resync")
        # Set when the drain's own request found no reply: it is still held.
        self._request_held = False
        try:
            self._drain(port, end)
            if self._block_cut and not self._request_held:
                port.set_timeout(min(_REQUEST_MS, self._remaining_ms(end)))
                port.request_read(_IDN_MAX)
                self._request_held = True
            self._last_was_probe = True
            while True:
                # Stay poisoned throughout. Only this fixed query bypasses
                # _usable, and it never has an ordinary read after it.
                self._remaining_ms(end)
                super()._write(port, _PROBE, _IDN, end)
                # A first transfer can outlast the drain and prevent the
                # write. Only retire that request once the write succeeds.
                self._partial = None
                # Credit time already spent in the failed read and drain.
                # A shorter caller deadline mustn't turn a late reply into
                # evidence that the last probe found no request.
                delay_ms = math.ceil((self._line_ready_by - self._clock()) * 1000)
                transfer = self._raw(port, end, max(_PROBE_MS, delay_ms))
                if transfer is None and self._block_cut:
                    # The probe may be part of the cut block. Another would
                    # only feed it, so stop here, still poisoned.
                    raise ResyncFailed(
                        "AFG gave no identity reply after an upload was cut"
                        " short: it may still be reading the block"
                    )
                if transfer is None and self._request_held:
                    # A silent probe: the AFG didn't answer the request the
                    # drain left held, so this empty read proves nothing.
                    continue
                if transfer is None:
                    # The AFG now has one unread reply. The next command
                    # interrupts it (-410), including the worker's own *IDN?.
                    self._line_ready_by = 0.0
                    self.poisoned = False
                    self._why = ""
                    return
                self._request_held = False
                probe = _PartialReply(state="probe")
                self._finish(port, end, probe, transfer)
                if _is_identity(probe.data):
                    self._block_cut = False
        except DeviceGone, ResyncFailed:
            raise
        except OSError as error:
            raise ResyncFailed(f"AFG resync failed: {_describe(error)}") from error
        except TransportError as error:
            # Such as an ambiguous probe write, or a reply that breaks framing.
            raise ResyncFailed(f"AFG resync failed: {error}") from error

    def _remaining_ms(self, end: float) -> int:
        ms = int((end - self._clock()) * 1000)
        if ms < MIN_TIMEOUT_MS:
            raise ResyncFailed("AFG resync exhausted its time budget")
        return ms

    def _drain_ms(self, end: float) -> int:
        # Reserve a write and the full empty check for the final probe.
        return max(MIN_TIMEOUT_MS, self._remaining_ms(end) - MIN_TIMEOUT_MS - _PROBE_MS)

    def _raw(
        self, port: KernelPort, end: float, timeout_ms: int, size: int = _MAX_REPLY
    ) -> tuple[bytes, bool] | None:
        if size <= 0:
            raise ResyncFailed("AFG reply reached its length before EOM")
        remaining = self._remaining_ms(end)
        port.set_timeout(min(timeout_ms, remaining))
        start = self._clock()
        try:
            data, eom = port.read_raw(size)
        except RawReadTimeout:
            if remaining < timeout_ms or self._clock() >= end:
                raise ResyncFailed("AFG resync exhausted its time budget") from None
            return None
        if self._clock() == start:
            self._sleep(0.001)  # bound retries even on instant transfers
        return data, eom

    def _drain(self, port: KernelPort, end: float) -> None:
        """Finish an earlier reply before any probe can interrupt it."""
        reply = self._partial
        if reply is None:
            queued = self._raw(port, end, MIN_TIMEOUT_MS)
            if queued is not None:
                late = _PartialReply(state="probe" if self._last_was_probe else "idle")
                self._finish(port, end, late, queued)
            return
        left = reply.remaining()
        if not reply.data and not reply.from_start:
            # Nothing says whether a reply waits, or where it stands.
            self._request_unknown(port, end, reply)
            return
        if reply.state == "attributes":
            if port.transfer_attributes() & EOM:
                self._partial = None
                return
            reply.state = "idle"
        if reply.state == "idle":
            if reply.data:
                # The preceding transfer completed without EOM. No next
                # request went out, so nothing can arrive by waiting.
                self._finish(port, end, reply, None)
            return
        if reply.state == "probe":
            queued = self._raw(port, end, _PROBE_MS, left)
        elif reply.state == "uncertain" and reply.data:
            # We know the reply needs another transfer. Either request
            # can supply it, just as on a reopened descriptor.
            queued = self._request_raw(port, end, reply)
        else:
            # Wait for the transfer the last request can still bring: all the
            # time left for a reply known to be open, else its length at the
            # slowest rate. A first transfer may never come, as for a query
            # the AFG doesn't answer.
            wait_ms = self._drain_ms(end)
            if not reply.data:
                expected = min(reply.request, left)
                wait_ms = min(wait_ms, max(MIN_TIMEOUT_MS, _transfer_ms(expected)))
            queued = self._raw(port, end, wait_ms, left)
            if queued is None:
                if reply.data:
                    raise ResyncFailed("AFG raw read timed out before EOM")
                return  # No first transfer. The probe spends any held request.
        self._finish(port, end, reply, queued)

    def _request_unknown(
        self, port: KernelPort, end: float, reply: _PartialReply
    ) -> None:
        """Find out whether a reply was lost, and drain it if so.

        A transfer already queued, or one a held request is about to bring,
        comes without a new request. Otherwise ask for one. If none comes
        within the time the largest reply takes at the slowest rate, none was
        waiting, and the probes must spend the request left held.
        """
        left = reply.remaining()
        queued = self._raw(port, end, MIN_TIMEOUT_MS, left)
        if queued is None:
            self._request(port, end, reply)
            # The request may have been slow. Wait only on the time now left.
            wait_ms = min(_SLOWEST_MS, self._remaining_ms(end) - _PROBES_RESERVE_MS)
            queued = self._raw(port, end, max(MIN_TIMEOUT_MS, wait_ms), left)
            if queued is None:
                if wait_ms < _SLOWEST_MS:
                    raise ResyncFailed(
                        "AFG resync lacks the budget to show no reply is coming"
                    )
                self._request_held = True
                return  # the probes spend the request, still owed until then
        self._finish(port, end, reply, queued)

    def _request(self, port: KernelPort, end: float, reply: _PartialReply) -> None:
        """Send a read request with no read, sized for what the reply owes."""
        left = reply.remaining()
        if left <= 0:
            raise ResyncFailed("AFG reply reached its length before EOM")
        reply.state = "uncertain"
        port.set_timeout(min(_REQUEST_MS, self._remaining_ms(end)))
        # Even a request for the last few samples may end up answering
        # *IDN?. Give it room for that reply. Still cap the drain at left.
        reply.request = max(left, _IDN_MAX)
        port.request_read(reply.request)
        reply.state = "pending"

    def _request_raw(
        self, port: KernelPort, end: float, reply: _PartialReply
    ) -> tuple[bytes, bool]:
        """Allow either the old request or this one to supply the next piece.

        If the old request reaches EOM, the probes spend the spare request.
        """
        self._request(port, end, reply)
        transfer = self._raw(port, end, self._drain_ms(end), reply.remaining())
        if transfer is None:
            raise ResyncFailed("AFG raw read timed out before EOM")
        return transfer

    def _finish(
        self,
        port: KernelPort,
        end: float,
        reply: _PartialReply,
        queued: tuple[bytes, bool] | None,
    ) -> None:
        self._partial = reply
        while True:
            if queued is not None:
                chunk, eom = queued
                reply.data += chunk
            elif reply.state == "probe":
                raise ResyncFailed("AFG raw read timed out before EOM")
            else:
                left = reply.remaining()
                if left <= 0:
                    raise ResyncFailed("AFG reply reached its length before EOM")
                port.set_timeout(self._drain_ms(end))
                eom = self._read_transfer(port, reply.data, left)
            left = reply.remaining()
            if left < 0 or (left == 0 and not eom):
                raise ResyncFailed("AFG reply exceeded its declared length")
            if eom:
                self._partial = None
                return
            if queued is not None:
                if reply.state == "probe":
                    queued = self._raw(port, end, _PROBE_MS, left)
                else:
                    queued = self._request_raw(port, end, reply)
