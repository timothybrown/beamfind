"""Recover the Tektronix AFG2021's USBTMC link (bench, 2026-12-13).

A read without an answer leaves a request on the AFG. Every ordinary read
then adds another request while collecting an answer to the previous one.
Only the raw bulk-IN read lets a query spend a request without replacing it.
Reopening and a USBTMC clear both left the requests in place on the bench.

The status byte only spares the resync a wait on an idle link (the AFG read 0
while idle). If READ_STB fails, as the 2230's did while a reply waited, the
resync asks for a transfer instead and waits to see whether one comes.
"""

import math
from dataclasses import dataclass, field
from typing import Literal

from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    DeviceGone,
    TransportError,
)
from beamfind.transports.usbtmc import (
    EOM,
    MAV,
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
# Replies up to this length came within about 10 ms on the bench. Longer ones
# come at the waveform's rate (0.82 s for the largest).
_LONG_REPLY = 4096
# The successful resync waited 0.5 s for each raw identity transfer
# (usually there within 10 ms).
_PROBE_MS = 500
# READ_STB's control transfer ignores the descriptor timeout. The interrupt
# endpoint can then take the descriptor's own timeout as well.
_STB_MS = 5000 + MIN_TIMEOUT_MS
# Run 1 measured 977 ms after switching from AM to FM. A held request
# can still be waiting for a line, even the probe's, during that second.
_SLOW_LINE_S = 1.0
# Without the status byte, keep a write and an empty check for each of two
# probes: the first may only answer a request the resync left held.
_UNKNOWN_RESERVE_MS = 2 * (MIN_TIMEOUT_MS + _PROBE_MS)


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
    # READ_STB failed, so nobody knows if a reply waits (the 2230 fails it
    # with EIO while one does). A request then finds out.
    status_unknown: bool = False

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
    # Allow a short raw read, the fixed control timeout and the empty probe.
    clear_budget_s = 6.0
    _partial: _PartialReply | None = None
    _line_ready_by = 0.0
    _last_was_probe = True
    # READ_STB failed since the last resync that finished. A retry on a new
    # descriptor mustn't wait on the status byte again.
    _status_failed = False

    def open(self) -> None:
        self._attach_port()
        # A previous descriptor may have consumed the header. Even a valid
        # block prefix can just be the next few bytes of waveform samples.
        self._partial = _PartialReply(
            from_start=False, status_unknown=self._status_failed
        )
        self._line_ready_by = 0.0
        self._last_was_probe = True
        try:
            self.clear(float("inf"))
        except BaseException:
            self.close()
            raise

    def _write(
        self, port: KernelPort, message: bytes, command: str, deadline: float
    ) -> None:
        try:
            super()._write(port, message, command, deadline)
        except AmbiguousIO:
            # The write itself sent no read request. A previous query
            # could have been partly collected outside receive().
            self._partial = _PartialReply(from_start=self._partial is None)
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
        try:
            self._drain(port, end)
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
                if transfer is None:
                    # The AFG now has one unread reply. The next command
                    # interrupts it (-410), including the worker's own *IDN?.
                    self._line_ready_by = 0.0
                    self._status_failed = False
                    self.poisoned = False
                    self._why = ""
                    return
                self._finish(port, end, _PartialReply(state="probe"), transfer)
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
        if reply.status_unknown and not reply.data:
            # The status byte failed. Whatever a previous request did, one
            # more can only add a request that the probes then spend.
            self._request_unknown(port, end, reply, retry=True)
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
            elif not reply.from_start:
                self._drain_unknown(port, end, reply)
            return
        if reply.state == "probe":
            queued = self._raw(port, end, _PROBE_MS, left)
        elif reply.state == "uncertain" and (reply.data or not reply.from_start):
            # We know the reply needs another transfer. Either request
            # can supply it, just as on a reopened descriptor.
            queued = self._request_raw(port, end, reply)
        else:
            # Wait for the transfer the last request can still bring.
            expected = min(reply.request, left)
            wait_ms = self._drain_ms(end) if expected > _LONG_REPLY else MIN_TIMEOUT_MS
            queued = self._raw(port, end, wait_ms, left)
            if queued is None:
                if reply.data or not reply.from_start:
                    raise ResyncFailed("AFG raw read timed out before EOM")
                return  # No first transfer. The probe spends any held request.
        self._finish(port, end, reply, queued)

    def _drain_unknown(
        self, port: KernelPort, end: float, reply: _PartialReply
    ) -> None:
        """A previous read may have stopped between transfers or during one."""
        # A queued transfer can still arrive even on a deadline too short
        # for the fixed control timeout. Otherwise check status promptly.
        wait_ms = MIN_TIMEOUT_MS
        if self._remaining_ms(end) < _STB_MS + MIN_TIMEOUT_MS:
            wait_ms = self._drain_ms(end)
        queued = self._raw(port, end, wait_ms)
        if queued is None:
            if self._remaining_ms(end) < _STB_MS:
                raise ResyncFailed("AFG resync lacks the budget for READ_STB")
            port.set_timeout(MIN_TIMEOUT_MS)
            try:
                status = port.read_stb()
            except OSError as error:
                # DeviceGone isn't an OSError, so an unplug still ends here.
                self._status_failed = reply.status_unknown = True
                self._request_unknown(port, end, reply, error)
                return
            if not status & MAV:
                self._partial = None
                return
            # MAV cannot tell us whether the last request was sent. An
            # ordinary read could discard its reply on a tag mismatch.
            queued = self._request_raw(port, end, reply)
        self._finish(port, end, reply, queued)

    def _request_unknown(
        self,
        port: KernelPort,
        end: float,
        reply: _PartialReply,
        error: OSError | None = None,
        *,
        retry: bool = False,
    ) -> None:
        """Without the status byte, request a transfer and see if one comes.

        A transfer means a reply was waiting, so drain it as usual. If none
        comes in the wait, none was waiting, and the first probe's reply
        answers the request left held. Only a reply slower than the whole
        wait, several seconds against the bench's 0.82 s for the longest,
        could still be coming. Its probe write then meets an open reply.
        """
        wait_ms = self._remaining_ms(end) - _UNKNOWN_RESERVE_MS
        if wait_ms < MIN_TIMEOUT_MS:
            if not retry:
                why = f" (status byte: {_describe(error)})" if error else ""
                raise ResyncFailed(f"AFG resync lacks the time to request a reply{why}")
            # An earlier request may have its answer waiting by now. Take
            # what fits, keeping the time for one probe, as any drain does.
            wait_ms = self._drain_ms(end)
        left = reply.remaining()
        reply.state = "uncertain"
        port.set_timeout(wait_ms)
        reply.request = max(left, _IDN_MAX)
        port.request_read(reply.request)
        reply.state = "pending"
        queued = self._raw(port, end, wait_ms, left)
        if queued is not None:
            self._finish(port, end, reply, queued)

    def _request_raw(
        self, port: KernelPort, end: float, reply: _PartialReply
    ) -> tuple[bytes, bool]:
        """Allow either the old request or this one to supply the next piece.

        If the old request reaches EOM, the probes spend the spare request.
        """
        left = reply.remaining()
        if left <= 0:
            raise ResyncFailed("AFG reply reached its length before EOM")
        reply.state = "uncertain"
        port.set_timeout(self._drain_ms(end))
        # Even a request for the last few samples may end up answering
        # *IDN?. Give it room for that reply. Still cap the drain at left.
        reply.request = max(left, _IDN_MAX)
        port.request_read(reply.request)
        reply.state = "pending"
        transfer = self._raw(port, end, self._drain_ms(end), left)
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
