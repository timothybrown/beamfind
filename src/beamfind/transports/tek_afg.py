"""Recover the Tektronix AFG2021's USBTMC link (bench, 2026-12-13).

A read without an answer leaves a request on the AFG. Every ordinary read
then adds another request while collecting an answer to the previous one.
Only the raw bulk-IN read lets a query spend a request without replacing it.
Reopening and a USBTMC clear both left the requests in place on the bench.
"""

import math
from dataclasses import dataclass, field

from beamfind.transports.base import AmbiguousIO, DeadlineExceeded, TransportError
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
# The largest reply seen on the bench, including its block header and LF.
# On a new connection the original request and header may both be lost.
_MAX_REPLY = 262153
# The full waveform took 0.82 s. The successful resync waited 0.5 s for
# each raw identity transfer (usually there within 10 ms).
_WAVEFORM_MS = 1200
_PROBE_MS = 500
# Run 1 measured 977 ms after switching from AM to FM. A held request
# can still be waiting for a line, even the probe's, during that second.
_SLOW_LINE_S = 1.0


@dataclass
class _PartialReply:
    """What a drain must still respect, even if the drain itself failed."""

    limit: int = _MAX_REPLY
    data: bytearray = field(default_factory=bytearray)
    from_start: bool = True
    check_attributes: bool = False
    raw_only: bool = False

    def remaining(self) -> int:
        cap = min(self.limit, _MAX_REPLY)
        if self.from_start and self.data.startswith(b"#") and len(self.data) >= 2:
            count = self.data[1:2]
            if not count.isdigit() or len(self.data) >= 2 + int(count):
                start, length = _block_header(self.data)
                stop = start + length
                if len(self.data) == stop + 1 and not self.data.endswith(b"\n"):
                    raise TransportError("only LF may follow an AFG block")
                cap = min(cap, stop + 1)
        return cap - len(self.data)


class TekAFGTransport(UsbtmcTransport):
    """Clear by resyncing. The worker still checks identity after open."""

    clear_text = f"AFG resync ({_IDN} with raw bulk-IN)"
    clear_budget_s = 5.0
    _partial: _PartialReply | None = None
    _line_ready_by = 0.0
    _failed_write_only = False

    def open(self) -> None:
        self._attach_port()
        self._partial = None
        self._failed_write_only = False
        try:
            self._resync(float("inf"), opening=True)
        except BaseException:
            self.close()
            raise

    def send(self, command: str, deadline: float) -> None:
        try:
            super().send(command, deadline)
        except AmbiguousIO:
            # A failed set on an aligned link queued no read. Keep the
            # drain if an earlier query could still have a reply open.
            self._failed_write_only = "?" not in command and self._partial is None
            raise
        if "?" in command:
            # Until receive tracks the bytes itself we have no header.
            self._partial = _PartialReply(from_start=False)

    def _read_message(self, port: KernelPort, max_bytes: int, end: float) -> bytes:
        self._partial = _PartialReply(max_bytes, check_attributes=True)
        self._line_ready_by = self._clock() + _SLOW_LINE_S
        reply = self._read_into(port, self._partial.data, max_bytes, end)
        self._partial = None
        self._line_ready_by = 0.0
        return reply

    def clear(self, deadline: float) -> None:
        self._resync(deadline, opening=False)

    def _resync(self, deadline: float, *, opening: bool) -> None:
        self._refuse_class_request("clear")
        port = self._require_open()
        self.poison("AFG resync did not finish")
        now = self._clock()
        end = min(deadline, now + self.clear_budget_s)
        if now >= end:
            raise DeadlineExceeded("deadline passed before the AFG resync")
        try:
            self._drain(port, end, opening)
            while True:
                # Stay poisoned throughout. Only this fixed query bypasses
                # _usable, and it never has an ordinary read after it.
                self._remaining_ms(end)
                self._write(port, _PROBE, _IDN, end)
                # Credit time already spent in the failed read and drain.
                # A shorter caller deadline mustn't turn a late reply into
                # evidence that the last probe found no request.
                delay_ms = math.ceil((self._line_ready_by - self._clock()) * 1000)
                transfer = self._raw(port, end, max(_PROBE_MS, delay_ms))
                if transfer is None:
                    # The AFG now has one unread reply. The next command
                    # interrupts it (-410), including the worker's own *IDN?.
                    self._partial = None
                    self._line_ready_by = 0.0
                    self.poisoned = False
                    self._why = ""
                    return
                self._finish(port, end, _PartialReply(raw_only=True), transfer)
        except OSError as error:
            raise TransportError(f"AFG resync failed: {_describe(error)}") from error

    def _remaining_ms(self, end: float) -> int:
        ms = int((end - self._clock()) * 1000)
        if ms < MIN_TIMEOUT_MS:
            raise TransportError("AFG resync exhausted its time budget")
        return ms

    def _raw(
        self, port: KernelPort, end: float, timeout_ms: int, size: int = _MAX_REPLY
    ) -> tuple[bytes, bool] | None:
        if size <= 0:
            raise TransportError("AFG reply reached its length before EOM")
        remaining = self._remaining_ms(end)
        port.set_timeout(min(timeout_ms, remaining))
        start = self._clock()
        try:
            data, eom = port.read_raw(size)
        except RawReadTimeout:
            if remaining < timeout_ms or self._clock() >= end:
                raise TransportError("AFG resync exhausted its time budget") from None
            return None
        if self._clock() == start:
            self._sleep(0.001)  # bound retries even on instant transfers
        return data, eom

    def _drain(self, port: KernelPort, end: float, opening: bool) -> None:
        """Finish an earlier reply before any probe can interrupt it."""
        if self._failed_write_only:
            self._failed_write_only = False
            return
        # A previous descriptor may have consumed the header. Even a valid
        # block prefix can just be the next few bytes of waveform samples.
        reply = self._partial or _PartialReply(from_start=not opening)
        left = reply.remaining()
        # MSG_IN_ATTR itself may have failed after the last read.
        if reply.check_attributes and reply.data and port.transfer_attributes() & EOM:
            self._partial = None
            return
        reply.check_attributes = False
        # A transfer for a timed-out request may still be on its way.
        wait_ms = _WAVEFORM_MS if reply.limit > 4096 else MIN_TIMEOUT_MS
        queued = self._raw(port, end, wait_ms, left)
        if queued is None and not reply.data and not reply.raw_only:
            if not opening:
                return
            # A previous descriptor can have stopped between transfers.
            # With no outstanding request, only MAV tells us a reply awaits
            # another read. Never speculate with a read on an idle AFG.
            port.set_timeout(self._remaining_ms(end))
            if not port.read_stb() & MAV:
                return
        self._finish(port, end, reply, queued)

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
            elif reply.raw_only:
                raise TransportError("AFG raw read timed out before EOM")
            else:
                left = reply.remaining()
                if left <= 0:
                    raise TransportError("AFG reply reached its length before EOM")
                port.set_timeout(self._remaining_ms(end))
                chunk = port.read(left)
                if not chunk:
                    raise TransportError("zero-length read draining the AFG reply")
                reply.data += chunk
                reply.check_attributes = True
                eom = port.transfer_attributes() & EOM
                reply.check_attributes = False
            left = reply.remaining()
            if left < 0 or (left == 0 and not eom):
                raise TransportError("AFG reply exceeded its declared length")
            if eom:
                self._partial = None
                return
            # Collect any other outstanding transfers before issuing a new
            # request for the rest of the old message.
            if queued is not None:
                wait_ms = _PROBE_MS if reply.raw_only else _WAVEFORM_MS
                queued = self._raw(port, end, wait_ms, left)
