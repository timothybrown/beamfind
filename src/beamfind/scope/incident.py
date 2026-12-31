"""How a scope comes back from a hang: a quarantine incident (``QuarantineIncident``).

A unit without outputs whose driver's ``quarantine_exit`` is ``"reenumeration"``
leaves a quarantine this way, since bench_safe never visits it. Its worker makes one
``HangRecovery`` and runs an incident on its own thread, in the item that met the
fault, right after recover:

- The transport is closed.
- The USB device is re-authorized once, if the driver asks for it
  (``reauthorize_on_quarantine``). Its start and end are journaled, synced, so
  start-up can finish one a dead run left half done.
- The worker waits up to ``REENUMERATION_WAIT_S`` for the link to be reset: a usbtmc
  node on the device, whose USB path and devnum aren't those of the faulted
  connection (read as it opened, or failing that, the first device found), as after a
  replug or power cycle, or which this incident's re-authorization completed on.
- A reset link gets one probe (open, identify, on_connect), during the wait or at a
  later call, counted against the link it actually opened, and only once that link
  reads as this unit's. An open that fails sends nothing and isn't one. Only an
  on_connect that completes with no fault makes the unit OK and ends the incident.

Nothing else reaches the device meanwhile: every call, bench_safe's included, is
refused unless it finds a reset link to probe, and a draining worker probes nothing.
"""

from dataclasses import dataclass, replace

from beamfind.journal import JournalError
from beamfind.transports.base import AmbiguousIO, DeviceGone, Transport
from beamfind.transports.discovery import (
    REAUTHORIZE_PAUSE_S,
    DiscoveryError,
    UsbDevice,
    serial_matches,
    with_vid,
)
from beamfind.workers import (
    PREPARE_S,
    PROBE,
    Health,
    InstrumentWorker,
    Priority,
    SequenceContext,
    _describe,
    _find,
    _Item,
    log,  # the worker's: the service log names it on each line
)

# Builder's numbers: how long a quarantine incident waits for its unit's USB link to
# be reset (``QuarantineIncident``), and how often it looks meanwhile.
REENUMERATION_WAIT_S = 10.0
REENUMERATION_POLL_S = 0.25
# How the standing notice of a quarantine incident begins: one stands at a time.
HANG_RECOVERY = "Recovery after a hang:"
# What the user can do about a quarantined unit that leaves a quarantine by
# re-enumeration, when its driver has no words of its own (``quarantine_next_step``).
REENUMERATION_NEXT_STEP = (
    "unplug it and plug it back in, or power-cycle it; the next call then checks it"
    " once and, if it answers, puts it back in service"
)


@dataclass(frozen=True)
class QuarantineIncident:
    """A quarantine on a unit that leaves it by re-enumeration (module docstring),
    from the fault to the probe that ends it. The worker replaces it as it goes, and
    drops it when the unit is OK again.

    ``device`` is the USB device of the link last found dead: the faulted
    connection's, read as it opened (or, if that read failed, the device found as
    the incident began), then each probed link's. A link is reset when a usbtmc node
    is on the device and either its USB path and devnum differ from ``device``'s,
    or ``reset_by_reauthorization``: this incident's re-authorization completed
    (identity checked, then 0 and 1 both written) on ``device``, and no probe has
    used it yet. With no ``device`` known, the first device a poll finds is taken as
    the dead link, since it may be the hung one: only a later change of USB path or
    devnum is a reset. ``reauthorized`` says the incident made its one attempt, and
    ``reauthorization`` how it went, in words. ``outcome`` is where its recovery
    stands, in words, for the refusals and the notice."""

    id: int
    started_wall: float
    device: UsbDevice | None
    reauthorized: bool
    outcome: str | None
    reset_by_reauthorization: bool = False
    reauthorization: str | None = None


def _same_link(a: UsbDevice, b: UsbDevice) -> bool:
    """Whether two USB devices are one link: the same USB path and devnum."""
    return (a.usb_path, a.devnum) == (b.usb_path, b.devnum)


def _link_text(device: UsbDevice) -> str:
    return f"devnum {device.devnum} at {device.usb_path}"


class HangRecovery:
    """One worker's recovery (module docstring), all of it on the worker's thread.

    The worker calls ``finish_reauthorization`` as it starts up, ``opened`` for each
    connection, ``begin`` when a fault quarantines the unit, ``probe_if_reset`` at
    each later call, and shows ``next_step`` with a refusal. The worker keeps the
    incident under way (``InstrumentWorker.incident``), its USB access and what every
    unit has: opening, identity, health, notices."""

    def __init__(self, worker: InstrumentWorker) -> None:
        self._worker = worker
        self._incidents = 0
        # The USB device of the last connection opened, read as it opened: an
        # incident's dead link.
        self.link: UsbDevice | None = None
        self._startup_checked = False

    @property
    def next_step(self) -> str:
        """What the user can do about the quarantined unit."""
        return self._worker._driver.quarantine_next_step or REENUMERATION_NEXT_STEP

    def begin(self, ctx: SequenceContext) -> str:
        """Begin a quarantine incident (``QuarantineIncident``) in the item that met
        the fault, right after recover quarantined the unit: close the transport,
        take the faulted connection's link as dead, re-authorize the USB device once
        (if the driver asks), wait up to ``REENUMERATION_WAIT_S`` for a reset link,
        and probe it if one comes. Returns what it did, in words, for the fault
        report."""
        worker = self._worker
        worker._close()
        with worker._lock:
            self._incidents += 1
            number = self._incidents
        faulted = self.link
        found, failure = self._find_device()
        incident = QuarantineIncident(
            id=number,
            started_wall=worker._wall(),
            device=faulted or found,
            reauthorized=False,
            outcome=None,
        )
        if worker._driver.reauthorize_on_quarantine:
            incident = self._reauthorize(incident, found, failure)
        worker._set_incident(incident)
        return self._outcome(incident, self._wait_and_probe(ctx))

    def _is_mine(self, device: UsbDevice) -> bool:
        """Whether ``device`` has this unit's USB IDs (its driver's vendor and one
        of its product IDs) and the bench file's serial, matched as discovery
        matches it (``serial_matches``)."""
        worker = self._worker
        vid = self._vid()
        return (
            vid is not None
            and with_vid(device.vid, device.pid)
            in {with_vid(vid, pid) for pid in self._pids()}
            and serial_matches(device.serial, worker.unit.usb_serial)
        )

    def _vid(self) -> str | None:
        """The driver's USB vendor ID: None when it lists no USB IDs, as a driver
        that opens its own transport may not, nor does a test's double."""
        return getattr(type(self._worker._driver), "vid", None)

    def _pids(self) -> tuple[str, ...]:
        """Its product IDs, and the others that bring their vendor's along."""
        driver = self._worker._driver
        return (*driver.pids(), *getattr(driver, "other_ids", ()))

    def _find_device(self) -> tuple[UsbDevice | None, str | None]:
        """The unit's USB device, wherever it is plugged in. (device, None) if found,
        (None, None) if the lookup found none, and (None, why) if it couldn't look:
        a failed lookup isn't an absent device."""
        worker = self._worker
        vid = self._vid()
        if worker._usb is None:
            return None, "the service has no USB access to it"
        if vid is None:
            return None, "its driver lists no USB IDs"
        try:
            device = worker._usb.find(vid, self._pids(), worker.unit.usb_serial)
        except Exception as e:  # noqa: BLE001 - a failed lookup, and why
            return None, _describe(e)
        return device, None

    def opened(self, transport: Transport) -> None:
        """Keep the USB device of a connection as it opens (``link``): the device on
        the transport's USB path now. None without USB access, or if it can't be
        read."""
        worker = self._worker
        self.link = None
        usb_path = getattr(transport, "usb_path", None)
        if worker._usb is None or usb_path is None:
            return
        try:
            self.link = worker._usb.device_at(usb_path)
        except Exception as e:  # noqa: BLE001 - unknown: no baseline
            log.warning(
                "%s: couldn't read the USB device at %s: %s",
                worker.unit.name,
                usb_path,
                _describe(e),
            )

    def _reauthorize(
        self,
        incident: QuarantineIncident,
        found: UsbDevice | None,
        failure: str | None,
    ) -> QuarantineIncident:
        """The incident's one re-authorization of the USB device, if it is the dead
        link's: its start and end journaled, synced, so a start-up can finish one
        this run leaves half done. One whose 1 may not have been written keeps its
        start pending for the next start-up. Returns the incident, with how it
        went."""
        worker = self._worker
        name = worker.unit.name
        dead = incident.device
        reset = False
        if worker._usb is None:
            result = (
                "re-authorization isn't available: the service has no USB access to it"
            )
        elif failure is not None:
            result = (
                f"not re-authorized: its USB device couldn't be looked up ({failure})"
            )
        elif found is None:
            result = "not re-authorized: no USB device has its IDs and serial now"
        elif dead is not None and not _same_link(found, dead):
            result = (
                f"not re-authorized: it has re-enumerated since (devnum {found.devnum}"
                f" at {found.usb_path})"
            )
        else:
            try:
                worker._journal.reauthorize_started(
                    name,
                    usb_path=found.usb_path,
                    vid=found.vid,
                    pid=found.pid,
                    serial=found.serial,
                    devnum=found.devnum,
                )
            except JournalError as e:
                result = (
                    f"not re-authorized: the journal couldn't record it first ({e})"
                )
            else:
                pending = False
                try:
                    worker._usb.reauthorize(found, sleep=worker._sleep)
                except Exception as e:  # noqa: BLE001 - reported; the quarantine stands
                    pending = getattr(e, "deauthorized", False)
                    result = (
                        f"re-authorizing its USB device at {found.usb_path} failed: {e}"
                    )
                else:
                    reset = True
                    result = (
                        f"re-authorized its USB device at {found.usb_path} (devnum"
                        f" {found.devnum}): 0 written to its authorized file, a"
                        f" {REAUTHORIZE_PAUSE_S:g} s pause, then 1"
                    )
                if pending:
                    worker._journal_notice(
                        f"{result}; its start stays in the journal, so the next"
                        " start-up writes 1 again"
                    )
                else:
                    self._end_reauthorization(result)
        log.warning("%s: %s", name, result)
        return replace(
            incident,
            reauthorized=True,
            reset_by_reauthorization=reset,
            reauthorization=result,
        )

    def _end_reauthorization(self, result: str) -> None:
        worker = self._worker
        try:
            worker._journal.reauthorize_finished(worker.unit.name, result)
        except JournalError as e:
            log.error(
                "%s: the journal couldn't record the re-authorization's end (%s); the"
                " next start-up authorizes the device again",
                worker.unit.name,
                e,
            )

    def _wait_and_probe(self, ctx: SequenceContext) -> str:
        """Wait up to ``REENUMERATION_WAIT_S`` on the worker's clock for a reset link,
        looking every ``REENUMERATION_POLL_S``, and probe it. A link whose open
        fails, before anything is sent, isn't probed: the wait looks again. A drain
        ends the wait, and no probe starts once it has begun. Returns what
        happened, in words, the latest step of the incident's outcome."""
        worker = self._worker
        if worker._usb is None:
            text = "its USB link can't be watched without USB access"
            self._stands(self._current_incident(), text)
            return text
        end = worker._clock() + REENUMERATION_WAIT_S
        unprobed: str | None = None
        while True:
            with worker._lock:
                draining = worker.draining
            if draining:
                text = (
                    "the wait for its USB link to be reset ended early: the service is"
                    " stopping"
                )
                break
            incident, device = self._reset_link()
            if device is not None:
                probed, text = self._probe(incident, device, ctx)
                if probed:
                    return text
                unprobed = text
            left = end - worker._clock()
            if left <= 0:
                text = (
                    f"its USB link wasn't reset within {REENUMERATION_WAIT_S:g} s of"
                    " the hang"
                    if unprobed is None
                    else f"{unprobed}, so it wasn't probed within"
                    f" {REENUMERATION_WAIT_S:g} s; the next call tries again"
                )
                break
            worker._sleep(min(REENUMERATION_POLL_S, left))
        self._stands(self._current_incident(), text)
        return text

    def _current_incident(self) -> QuarantineIncident:
        """The incident under way, as last stored (``_set_incident``)."""
        incident = self._worker.incident
        assert incident is not None
        return incident

    def _reset_link(self) -> tuple[QuarantineIncident, UsbDevice | None]:
        """The incident under way, and the unit's USB device if its link is reset:
        a usbtmc node is on it, and it is a reset link (``_is_reset``); otherwise
        None, as when the lookup fails. With no dead link known yet, the device
        found is taken as it, and isn't reset."""
        worker = self._worker
        incident = self._current_incident()
        usb = worker._usb
        device, _ = self._find_device()
        if usb is None or device is None:
            return incident, None
        if incident.device is None:
            incident = replace(incident, device=device)
            worker._set_incident(incident)
            log.warning(
                "%s: no dead link was known, so %s, the device found now, is taken as"
                " it",
                worker.unit.name,
                _link_text(device),
            )
            return incident, None
        try:
            if not usb.has_node(device):
                return incident, None
        except Exception as e:  # noqa: BLE001 - no node seen
            log.warning(
                "%s: couldn't look for its usbtmc node: %s", worker.unit.name, e
            )
            return incident, None
        return incident, (device if self._is_reset(incident, device) else None)

    @staticmethod
    def _is_reset(incident: QuarantineIncident, device: UsbDevice) -> bool:
        """Whether ``device``'s link is a reset one (``QuarantineIncident``): its USB
        path and devnum aren't the dead link's, or this incident's
        re-authorization completed on the dead link and no probe has used it. With
        no dead link known, nothing is."""
        dead = incident.device
        if dead is None:
            return False
        if _same_link(device, dead):
            return incident.reset_by_reauthorization and device == dead
        return True

    def probe_if_reset(self, ctx: SequenceContext) -> None:
        """At a later call on the quarantined unit: probe its link once, if it is
        reset. One whose open fails isn't probed, and the next call tries again."""
        worker = self._worker
        with worker._lock:
            incident = worker._incident
            draining = worker.draining
        if incident is None or draining:
            return
        incident, device = self._reset_link()
        if device is None:
            return
        probed, text = self._probe(incident, device, ctx)
        if not probed:
            self._stands(
                incident, f"{text}, so it wasn't probed; the next call tries again"
            )

    def _probe(
        self, incident: QuarantineIncident, device: UsbDevice, ctx: SequenceContext
    ) -> tuple[bool, str]:
        """Probe a reset link once, as the worker's own I/O (``PROBE``): open,
        identify and on_connect. Returns whether it was probed, and what happened,
        in words.

        It isn't probed, with nothing sent, if the worker is draining, before or
        once the open returns; if the open fails (udev may not yet have given a new
        node to the bench group); or if the link it opened, read as it opened, isn't
        a reset one (``device`` was replugged meanwhile) or isn't this unit's (its
        vendor, one of the driver's product IDs and the bench serial). Otherwise the
        probe counts against the link it opened: only an on_connect that completes,
        with no fault met on the way, makes the unit OK, under the new connection's
        generation, and ends the incident. If the set-up has to wait (``_may_set_up``),
        the identity alone does. Anything else closes the connection and leaves the unit
        quarantined, with that link counted as probed: only a new devnum gets the next
        probe. The item it runs in (``ctx``) gets the outcome as a note."""
        worker = self._worker
        with worker._lock:
            draining = worker.draining
        if draining:
            return False, "its reset USB link wasn't probed: the service is stopping"
        probe = _Item(
            fn=worker._generation,
            label=f"the probe of {worker.unit.name}'s reset USB link",
            authority=PROBE,
            writes=False,
            deadline_s=PREPARE_S,
            priority=Priority.NORMAL,
            allow_unhealthy=False,
            safe_epoch=worker.state.safe_epoch,
            loop=None,
            future=None,
        )
        pctx = SequenceContext(worker, probe, worker._clock() + PREPARE_S)
        pctx._stage = "open"
        pctx._opened = True
        try:
            worker._open()
        except Exception as e:  # noqa: BLE001 - nothing sent: not a probe
            worker._close()
            return False, (
                f"its reset USB link ({_link_text(device)}) couldn't be opened"
                f" ({_describe(e)})"
            )
        with worker._lock:
            draining = worker.draining
        opened = self.link
        if draining:
            why = "the service began stopping as its reset USB link was opened"
        elif opened is None:
            why = "the USB link opened for its probe couldn't be read"
        elif not self._is_mine(opened):
            why = (
                f"the USB link opened for its probe ({_link_text(opened)}) is another"
                f" device's: {opened.vid}:{opened.pid}, serial {opened.serial!r}"
            )
        elif not self._is_reset(incident, opened):
            why = (
                f"the USB link opened for its probe is {_link_text(opened)}, which"
                " isn't a reset link"
            )
        else:
            why = None
        if why is not None:
            worker._close()
            return False, why
        assert opened is not None
        link = _link_text(opened)
        try:
            pctx.deadline += worker._startup_wait()
            pctx._stage = "identify"
            with pctx._as_worker():
                identity = worker._driver.identify(pctx)
            worker._confirm_identity(identity)
            # A new firmware can be one that nobody has confirmed.
            sets_up = worker._may_set_up(ctx._item)
            if sets_up:
                pctx._stage = "on_connect"
                with pctx._as_worker():
                    worker._driver.on_connect(pctx)
            transport = worker._transport
            fault = pctx._gone or pctx._ambiguous
            if fault is None and (transport is None or transport.poisoned):
                fault = AmbiguousIO(
                    "read",
                    pctx._in_flight or "",
                    "the set-up left the transport needing recovery",
                )
            if fault is not None:
                raise fault
        except Exception as e:  # noqa: BLE001 - the probe failed; reported
            gone = pctx._gone or _find(e, DeviceGone)
            if gone is not None:
                worker._lost(probe, pctx, gone)
            else:
                worker._close()
            latest = (
                f"the probe of its reset USB link ({link}) didn't pass: {_describe(e)}"
            )
            ctx.note(f"{worker.unit.name} stays quarantined: {latest}")
            self._stands(
                replace(incident, device=opened, reset_by_reauthorization=False),
                latest,
            )
            return True, latest
        if sets_up:
            worker._on_connect_done = True
            worker._withdraw_connect_notice()
        generation = worker.state.generation
        back = (
            f"back in service on connection {generation}: its reset USB link ({link})"
            f" passed the identity check{' and set-up' if sets_up else ''}"
        )
        worker._set_health(Health.OK, back)
        worker._set_incident(None)
        self._stand_notice(None)
        ctx.note(f"{worker.unit.name} is {back}")
        return True, back

    def _outcome(self, incident: QuarantineIncident, latest: str) -> str:
        """Where an incident's recovery stands: its re-authorization, if any, and the
        latest step."""
        return "; ".join(p for p in (incident.reauthorization, latest) if p)

    def _stands(self, incident: QuarantineIncident, latest: str) -> None:
        """The incident goes on, its outcome ``latest``, with its standing notice."""
        incident = replace(incident, outcome=self._outcome(incident, latest))
        self._worker._set_incident(incident)
        self._stand_notice(incident.outcome)

    def _stand_notice(self, outcome: str | None) -> None:
        """Make "Recovery after a hang: <outcome>" the unit's one standing incident
        notice, or with None, withdraw it. The list is replaced, not changed."""
        worker = self._worker
        text = None if outcome is None else f"{HANG_RECOVERY} {outcome}"
        with worker._lock:
            notices = worker.state.notices
            kept = [n for n in notices if not n.startswith(HANG_RECOVERY)]
            if text is not None:
                kept.append(text)
            if kept != notices:
                worker.state.notices = kept
        if text is not None and text not in notices:
            worker._journal_notice(text)

    def finish_reauthorization(self) -> None:
        """Once, at start-up, before anything else (whether or not the driver
        re-authorizes now): if an earlier run journaled a re-authorization's start
        and not its end, it may have died with the device deauthorized, so write 1
        to its ``authorized`` file again, if the device there is still the one
        journaled and is this unit's. Its end is journaled then, so this happens
        once; but if the 1 couldn't be written, or the device couldn't even be read
        to try, the start stays pending for the next start-up. Without USB access it
        is left for a run with it, and in simulate mode (USB access that says it is
        ``simulated``) for the real service: nothing is written to the journal about
        it, only the log."""
        if self._startup_checked:
            return
        self._startup_checked = True
        worker = self._worker
        name = worker.unit.name
        try:
            pending = worker._journal.reauthorize_pending(name)
        except Exception as e:  # noqa: BLE001 - unreadable: logged, left alone
            log.warning(
                "%s: couldn't read whether a re-authorization was left half done: %s",
                name,
                _describe(e),
            )
            return
        if pending is None:
            return
        if worker._usb is None:
            log.warning(
                "%s: an earlier run left a re-authorization half done; without USB"
                " access it isn't finished",
                name,
            )
            return
        if getattr(worker._usb, "simulated", False):
            # The record names a real device, maybe still deauthorized, which only
            # the real sysfs can authorize: a simulated run leaves it, untouched.
            log.warning(
                "%s: an earlier run left a re-authorization of the USB device at %s"
                " half done; simulate mode left it for the real service, which"
                " finishes it at its next start-up",
                name,
                pending.get("usb_path"),
            )
            return
        device = UsbDevice(
            usb_path=pending["usb_path"],
            vid=pending["vid"],
            pid=pending["pid"],
            serial=pending["serial"],
            devnum=pending["devnum"],
        )
        if not self._is_mine(device):
            result = (
                f"not finished at start-up: the device it names ({device.usb_path}) has"
                f" IDs {device.vid}:{device.pid} and serial {device.serial!r}, which"
                f" aren't {name}'s"
            )
        else:
            try:
                worker._usb.authorize(device)
            except DiscoveryError as e:
                if e.deauthorized:
                    self._keep_pending(str(e))
                    return
                result = f"not finished at start-up: {e}"
            except Exception as e:  # noqa: BLE001 - it couldn't try: kept pending
                self._keep_pending(_describe(e))
                return
            else:
                result = (
                    f"finished at start-up: 1 written to the authorized file of its USB"
                    f" device at {device.usb_path} again"
                )
        self._end_reauthorization(result)
        worker._journal_notice(
            f"A re-authorization an earlier run left half done was {result}"
        )

    def _keep_pending(self, why: str) -> None:
        """A start-up couldn't finish a re-authorization an earlier run left half
        done, and the device may still be deauthorized: its start stays pending in
        the journal, for a later start-up."""
        self._worker._journal_notice(
            "A re-authorization an earlier run left half done couldn't be finished at"
            f" start-up: {why}; its start stays in the journal, so the next start-up"
            " tries again"
        )
