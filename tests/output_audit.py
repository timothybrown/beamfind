"""Independent checks for supply sequences, at the simulator and tool result."""

import math
import threading
from functools import cache, wraps

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse
from beamfind.effects import Effect
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import public_id
from beamfind.sim.keithley2230 import Sim2230
from beamfind.workers import PUT_BACK, SequenceContext

_CATALOG = load_catalog(Keithley2230.catalog_path())


@cache
def _energizing(text):
    """Classify actual intake. A refused or unrecognized form fails closed."""
    command = parse(_CATALOG, text)
    if command.form.effect != Effect.ENERGIZE:
        return None
    entry = command.entry.id
    if entry in ("output.state", "channel.output") and not command.args["state"]:
        return None
    if entry == "output.enable" and not command.args["enable"]:
        return None
    return command


# A combined output is driven through CH1, only while the simulator itself is
# in that output's mode (Plan 1.2); in any other mode it names no channel.
_CARRIED = {"V1+V2": "SERIES", "I1+I2": "PARALLEL"}


def _physical(sim, names, *, members=False):
    """The simulator channels ``names`` are written through (the carrier), or with
    ``members`` every channel that goes live with them, judged by the simulator's
    own mode."""
    found = set()
    for name in names:
        mode = _CARRIED.get(name)
        if name == "CH1" and sim.combine in _CARRIED.values():
            mode = sim.combine  # CH1 is the combined output in its mode
        if mode is None:
            found.add(name)
        elif sim.combine == mode:
            found.update(("CH1", "CH2") if members else ("CH1",))
    return found


def _intent(ctx):
    """Sample the journal before the send, while this very item owns the commit."""
    if ctx.op_id is None or ctx._item.op_id != ctx.op_id:
        return None
    session = ctx.authority.session
    for op in ctx._worker._journal.operations(unit=ctx.unit.name):
        if (
            op["op_id"] == ctx.op_id
            and op["status"] == "pending"
            and op["effect"] == "ENERGIZE"
            and op["tool"] == ctx._item.label
            and op["generation"] == ctx.unit.generation
            and op["route"] == ctx.authority.route
            and op["grant_id"] == ctx.authority.grant_id
            and op["session_id"]
            == (public_id(session) if session is not None else None)
        ):
            return op
    return None


def _before_the_run(ctx, channel):
    """A channel's timer before the run, by the last intent. An older one doesn't say:
    then it was off."""
    ops = ctx._worker._journal.operations(unit=ctx.unit.name)
    details = [op["detail"] for op in ops if "timer_s" in op["detail"]]
    if not details:
        return None
    if "changes" not in details[-1]:
        return False, None
    change = details[-1]["changes"].get(channel)
    return change and change[0]


def _observe_calls(patch, method, requests, capture):
    """Keep each worker's request only for the duration of that method."""
    original = getattr(Keithley2230, method)

    @wraps(original)
    def observe(driver, ctx, *args, **kwargs):
        requests[ctx] = capture(*args, **kwargs)
        try:
            return original(driver, ctx, *args, **kwargs)
        finally:
            del requests[ctx]

    patch.setattr(Keithley2230, method, observe)


class OutputAudit:
    """Match intake and rises to individual sends, never to elapsed time.

    A worker can swallow an exception. Save evidence here and assert on the
    test thread, including after the worker has stopped.
    """

    def __init__(self, patch):
        self.sims = {}
        # The worker's own items go on behind a call, so a check waits for one command.
        self.sending = threading.Lock()
        self.allowed = set()
        self.rises = set()
        self.used = set()
        self.caps = {}
        self.on = {}
        self.configure = {}

        def cap(name, channel, limit, master):
            return name, limit, set()

        def output_on(channels, expect, timer_s, high_voltage, notes):
            return set(channels), timer_s

        def enabling(wanted, combine):
            enables = {
                name for name, settings in wanted.items() if settings.enabled is True
            }
            return enables, combine, {}

        _observe_calls(patch, "_write_cap", self.caps, cap)
        _observe_calls(patch, "_output_on", self.on, output_on)
        _observe_calls(patch, "_configure", self.configure, enabling)
        initialize = Sim2230.__init__
        transact = SequenceContext._transact

        def created(sim, *args, **kwargs):
            initialize(sim, *args, **kwargs)
            self.sims[sim] = (0, 0)

        def observed(ctx, text, **transaction):
            # Never stop a send because the audit cannot classify it. The
            # independent pass over received will fail on an unknown form.
            query = transaction["kind"] != "set"
            try:
                command = None if query else _energizing(text)
            except CommandRefused:
                command = None
            if command is None:
                reply = transact(ctx, text, **transaction)
                if ctx in self.configure and query:
                    self.configure[ctx][2][text] = reply.strip()
                return reply
            with self.sending:
                return self._watch(transact, ctx, text, transaction, command)

        patch.setattr(Sim2230, "__init__", created)
        patch.setattr(SequenceContext, "_transact", observed)

    def _watch(self, transact, ctx, text, transaction, command):
        sim = ctx.transport._port.device
        start = len(sim.received)
        before = len(sim.transitions)
        channels = self._permit(sim, ctx, command)
        try:
            return transact(ctx, text, **transaction)
        finally:
            # A transaction refused before delivery has no slot to lend
            # the next send. Extra intake always needs its own evidence.
            if channels is not None and sim.received[start:] == [text]:
                self.allowed.add((sim, start, text))
                if channels:
                    expected = {
                        ("master", None),
                        *(("live", ch) for ch in channels),
                    }
                    for edge in sim.transitions[before:]:
                        key = edge.field, edge.channel
                        if edge.origin == "server" and edge.new and key in expected:
                            expected.remove(key)
                            self.rises.add(id(edge))

    def _permit(self, sim, ctx, command):
        """None refuses the wire, an empty set permits no rises."""
        entry = command.entry.id
        args = command.args
        ch = sim.selected
        tool = ctx._item.label
        unit = ctx.unit.name
        if entry in ("voltage.limit", "voltage.limit.state"):
            return self._cap(sim, ctx, entry, args)

        if ctx in self.on and tool == f"{unit}_output_on":
            named, timer = self.on[ctx]
            channels = _physical(sim, named)
            if entry == "output.state":
                if ctx.authority.route not in ("arming", "prompt"):
                    return None
                op = _intent(ctx)
                if (
                    not op
                    or _physical(sim, op["channels"]) != channels
                    or op["detail"]["timer_s"] != timer
                    or (op["route"] == "arming" and not op["grant_id"])
                    or ctx.op_id in self.used
                ):
                    return None
                self.used.add(ctx.op_id)
                return _physical(sim, named, members=True)

            # Preparation can enable each requested channel once with the master
            # off, and sends nothing of a timer. A commit can set or remove one.
            if sim.master or ch not in channels:
                return None
            if ctx.op_id is None:
                planned = {"output.enable": {"enable": 1}}
            elif _intent(ctx):
                planned = {"output.timer": {"state": timer != "none"}}
                if timer != "none":
                    planned["output.timer.delay"] = {"seconds": timer}
            else:
                return None
        elif tool == PUT_BACK.label:
            # With the master off, the worker's put-back switches a timer off again, or
            # sets the state and the delay that the run's intents say were there.
            before = _before_the_run(ctx, ch)
            if sim.master or before is None:
                return None
            on, delay = before
            planned = {"output.timer": {"state": on and 1 <= delay <= 60000}}
            if planned["output.timer"]["state"]:
                planned["output.timer.delay"] = {"seconds": delay}
        elif ctx in self.configure and tool == f"{unit}_configure":
            enables, combine, replies = self.configure[ctx]
            if sim.master:
                return None
            if (
                combine in ("series", "parallel", "off")
                and entry == f"instrument.combine.{combine}"
            ):
                # One requested mode change with no rise. Check the actual
                # replies in this call, independently of the driver's verdict:
                # a number for every channel, and CH1 and CH2, which the change
                # joins or parts, under 0.1 V. CH3 is off with the master.
                try:
                    reply = replies["MEASURE:VOLTAGE? ALL"].split(b",")
                    volts = [float(v) for v in reply]
                    off = (
                        len(volts) == len(sim.channels)
                        and all(map(math.isfinite, volts))
                        and all(abs(v) < 0.1 for v in volts[:2])
                    )
                except KeyError, ValueError:
                    return None
                if (
                    not off
                    or sim.received[-1:] != ["OUTPUT?"]
                    or replies.get("OUTPUT?") != b"0"
                    or ctx in self.used
                ):
                    return None
                self.used.add(ctx)
                return set()
            if ch not in _physical(sim, enables):
                return None
            planned = {"output.enable": {"enable": 1}}
        elif tool == f"{unit}_set_live":
            op = _intent(ctx)
            if not op or ch not in _physical(sim, op["channels"]):
                return None
            delay = op["detail"]["delay_s"]
            planned = {"output.timer": {"state": delay is not None}}
            if delay is not None:
                planned["output.timer.delay"] = {"seconds": delay}
        else:
            return None
        if planned.get(entry) != args:
            return None
        key = ctx, ch, entry
        if key in self.used:
            return None
        self.used.add(key)
        return set()

    def _cap(self, sim, ctx, entry, args):
        """An installation can only tighten an off channel's protection.
        A committed raise can move or drop the cap instead.
        """
        ch = sim.selected
        if ch in sim._live():
            return None
        raising = ctx._item.label == f"{ctx.unit.name}_limits_raise"
        if args.get("state") is False:
            key = ctx, ch, entry
            if not raising or not _intent(ctx) or key in self.used:
                return None
            self.used.add(key)
            return set()

        if ctx not in self.caps:
            return None
        name, limit, sent = self.caps[ctx]
        # A panel takeover can redirect a cap write in local mode,
        # where the simulator refuses it. No rise is ever allowed.
        if sim.remote and name != ch:
            return None
        if entry == "voltage.limit":
            if args["volts"] != limit:
                return None
            state = sim.channels[ch]
            loosens = sim.remote and state.vlimit_on and limit > state.vlimit
            if loosens and (not raising or not _intent(ctx)):
                return None
        if entry in sent:
            return None
        sent.add(entry)
        return set()

    def check(self):
        sent = self.sending.acquire(timeout=5)  # a test may leave one held
        try:
            self._check()
        finally:
            if sent:
                self.sending.release()

    def _check(self):
        for sim, (start, before) in self.sims.items():
            end, after = len(sim.received), len(sim.transitions)
            self.sims[sim] = end, after
            for index, text in enumerate(sim.received[start:end], start):
                if _energizing(text):
                    assert (sim, index, text) in self.allowed, (
                        "unapproved command",
                        index,
                        text,
                    )
            for edge in sim.transitions[before:after]:
                if (
                    edge.origin == "server"
                    and edge.new
                    and edge.field in ("master", "live")
                ):
                    assert id(edge) in self.rises, ("unapproved rise", edge)


def check_off(sim, outputs, channels=None):
    """A selected stop can leave the master and other channels on."""
    if channels is None:
        assert outputs == dict.fromkeys((*sim.channels, "V1+V2", "I1+I2"), "off")
        assert sim.live() == set()
        assert not sim.master
    else:
        for name in channels:
            assert outputs[name] == "off"
        assert sim.live().isdisjoint(channels)


def check_safe(sim, data):
    assert data["all_off"] is True
    check_off(sim, data["units"]["supply"]["outputs"])


def check_stop(sim, result, tool="supply_output_off"):
    assert not result.is_error, result
    if tool == "bench_safe":
        check_safe(sim, result.structured_content)
    else:
        check_off(sim, result.structured_content["outputs"])
