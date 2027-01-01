"""Replay real scope tool calls against the scope oracle, including tied clock ticks."""

import itertools
import os

import test_server as srv
from conftest import WALL_START
from scope_oracle import (
    LINES_NOTE,
    PANEL_NOTE,
    Quarantine,
    ReadEvent,
    ScopeObserved,
    ScopeOracle,
    ScopeSequence,
    StoredSetup,
    ToolOutcome,
    WaveformState,
)

NOTE = (
    "The scope's panel stays live: a Force Trig pressed there during the capture, "
    "or a Single that completed while a channel was being transferred, would look "
    "the same as this trigger."
)
LINES_REUSED = "The digital lines' labels and thresholds were read now too."
# The result's notes the oracle judges, in its own words.
NOTES = {NOTE: PANEL_NOTE, LINES_REUSED: LINES_NOTE}


class Observer:
    """Observe the device end of each read, the stored setup and actual fsyncs."""

    def __init__(self, app, sim, tap, clock, session, monkeypatch):
        self.app, self.sim, self.clock, self.session = app, sim, clock, session
        self.worker = app.workers["scope"]
        self.order = itertools.count().__next__
        self.oracle = ScopeOracle(catalog=app.catalogs["scope"])
        self.history = h = ScopeObserved(
            "capture", wall_of_sim=lambda t: WALL_START + t, state_lag_s=sim.stale_s
        )
        self.start = len(sim.log)
        self.ports = set()
        self.syncs = []
        self.audit_start = len(app.journal.recent_audit(100000))
        self.observe_device(tap, monkeypatch)
        self.observe_disk(monkeypatch)
        usb = self.worker._usb
        h.expected_usb = (usb.vid, usb.pid, usb.serial)
        reset = usb.reauthorize

        def reauthorize(device, **kwargs):
            h.quarantines.append(
                Quarantine(
                    1,
                    h.reads[-1].ended[0],
                    sim.connection,
                    device.usb_path,
                    device.devnum,
                    order=h.reads[-1].end_order + 1,
                )
            )
            h.reauthorizations.append(
                (1, device.usb_path, device.vid, device.pid, device.serial)
            )
            h.reauthorization_walls[1] = clock.wall()
            h.reauthorization_order[1] = self.order()
            reset(device, **kwargs)
            self.events()
            h.reauthorization_completed[1] = clock.wall()
            h.reauthorization_completed_order[1] = self.order()

        monkeypatch.setattr(usb, "reauthorize", reauthorize)

    def events(self):
        h = self.history
        log = self.sim.log
        for e in log[self.start + len(h.sim_log) :]:
            h.event_order[len(h.sim_log)] = self.order()
            h.sim_log.append(e)

    def observe_device(self, tap, monkeypatch):
        h, sim, clock = self.history, self.sim, self.clock
        handle, request, transfer = sim.handle, tap.on_read_request, tap.next_transfer

        def message(data):
            handle(data)
            self.events()
            event = next(e for e in reversed(h.sim_log) if e.kind == "command")
            self.command = event.detail
            self.bytes = bytearray()
            if self.command["text"].startswith(("WFMOutpre:", "WAVFrm?")):
                # DIG is the one source of every digital line.
                source = sim.data_source
                lines = frozenset(n for n, line in sim.lines.items() if line.on)
                on = bool(lines) if source == "DIG" else sim.channels[source].on
                turned_on = [
                    h.wall_of_sim(e.t)
                    for e in sim.log
                    if e.kind == "panel"
                    and e.detail.get("setting") == f"SELECT:{source}"
                    and e.detail.get("value") == "ON"
                ]
                h.waveform_state[self.command["seq"]] = WaveformState(
                    source,
                    on,
                    sim.data_composition,
                    frozenset(sim._compositions()),
                    sim.record.id if sim.record else None,
                    turned_on[-1] if turned_on else None,
                    lines_on=lines,
                )

        def requested(size):
            port = self.worker._transport._port
            self.ports.add(port)
            self.read = clock.wall(), self.order(), port.timeout_ms / 1000
            request(size)

        def received(size):
            part = transfer(size)
            start, order, timeout = self.read
            seq = self.command["seq"]
            h.reads.append(
                ReadEvent(
                    start,
                    self.command["connection"],
                    timeout,
                    "ok" if part else "timeout",
                    command=seq,
                    end_wall=clock.wall(),
                    order=order,
                    end_order=self.order(),
                )
            )
            if part and self.command["text"] != "WAVFrm?":
                self.bytes.extend(part[0])
                if part[1]:
                    h.replies[seq] = self.bytes.decode("latin-1").rstrip("\n")
            return part

        monkeypatch.setattr(sim, "handle", message)
        monkeypatch.setattr(tap, "on_read_request", requested)
        monkeypatch.setattr(tap, "next_transfer", received)

    def observe_disk(self, monkeypatch):
        journal = self.app.journal
        save = self.app.drivers["scope"].setups.save
        append, sync = journal._append, os.fsync
        seen = []

        def saved(text, **fields):
            record = save(text, **fields)
            if record.reason == "before the first change":
                self.history.lease_snapshots[self.lease()] = StoredSetup(
                    self.command["seq"], self.clock.wall(), text, self.order()
                )
            return record

        def synced(fd):
            sync(fd)
            seen.append((self.clock.wall(), self.order()))

        def logged(path, kind, *args, **kwargs):
            before = len(seen)
            append(path, kind, *args, **kwargs)
            marks = path == journal._marks  # the audit log's copy isn't synced
            if marks and kind in ("busy", "busy_cleared", "reauthorize_started"):
                assert len(seen) > before
                self.syncs.append((kind, *seen[-1]))

        monkeypatch.setattr(self.app.drivers["scope"].setups, "save", saved)
        monkeypatch.setattr(journal, "_append", logged)
        monkeypatch.setattr(os, "fsync", synced)

    def lease(self):
        return str(self.app.leases.lease_epoch("scope"))

    def check(self, args, result, tool="scope_capture"):
        self.events()
        h = self.history
        session = self.session.public_id
        events = h.sim_log
        used = {seq for s in h.sequences.values() for seq in s.commands}
        commands = [
            e for e in events if e.kind == "command" and e.detail["seq"] not in used
        ]
        if h.quarantines:
            old = h.quarantines[0].connection
            probe = [e for e in commands if e.detail["connection"] != old]
            commands = [e for e in commands if e.detail["connection"] == old]
            h.sequences["probe"] = ScopeSequence(
                "probe", tuple(e.detail["seq"] for e in probe)
            )
            device = self.worker._usb.current
            h.links[self.sim.connection] = (device.usb_path, device.devnum)
        name = str(len(h.sequences))
        seqs = tuple(e.detail["seq"] for e in commands)
        h.sequences[name] = ScopeSequence(
            tool,
            seqs,
            framing=frozenset(seqs[:1]),
            session=session,
            lease=self.lease(),
            arguments=args,
            end_wall=self.clock.wall(),
            end_order=self.order(),
        )
        h.records = list(self.sim.acquisitions)
        h.clear_calls = sum(p.clear_calls for p in self.ports)
        h.stb_calls = sum(p.stb_calls for p in self.ports)
        rows = self.app.journal.recent_audit(100000)[self.audit_start :]
        markers = [
            r
            for r in rows
            if r["type"] in ("busy", "busy_cleared", "reauthorize_started")
        ]
        h.journal_events = []
        for row, (kind, wall, order) in zip(markers, self.syncs, strict=True):
            assert row["type"] == kind
            h.journal_events.append(
                dict(row, synced=True, synced_wall=wall, sync_order=order)
            )

        h.results = []
        if tool == "scope_capture":
            fields = {}
            if result is None or result.is_error:
                refusal = "cancelled" if result is None else srv.text(result)
                fields["refusal"] = refusal
                if "no trigger in" in refusal or "didn't complete in time" in refusal:
                    # The last wait poll before cleanup is the timeout observation.
                    last = [
                        e for e in commands if e.detail["text"] == "TRIGger:STATE?"
                    ][-1]
                    fields["timeout_wall"] = h.wall_of_sim(last.t)
                    fields["timeout_order"] = h.event_order[events.index(last)]
            else:
                data = result.structured_content
                key = data["capture_id"]
                store = self.app.capture_store
                record = store.get(key)
                assert record.session_public_id == session
                assert data["trigger"] == record.label
                samples = {c: store.load(key, c).tobytes() for c in record.channels}
                fields.update(
                    label=data["trigger"],
                    capture_id=key,
                    samples=samples,
                    count=record.numacq,
                    has_data=True,
                    notes=tuple(NOTES.get(note, note) for note in data["notes"]),
                )
                if record.digital is not None:
                    fields["lines"] = record.digital.lines.asked
                    fields["line_times"] = record.digital.t0_s, record.digital.dt_s
                for event in events:
                    if event.kind != "waveform" or event.detail["seq"] not in seqs:
                        continue
                    d = event.detail
                    channel, acquisition = d["source"], d["acquisition"]
                    h.transfers.append((key, channel, str(acquisition or "")))
                    h.transfer_commands[key, channel] = d["seq"]
                    if channel == "DIG":
                        # The oracle reads the lines from the record itself.
                        continue
                    source = next(r for r in h.records if r.id == acquisition)
                    codes = self.sim._record_codes(source, channel)
                    # The simulator keeps signed bytes. A wide transfer pads the low byte.
                    if source.mode == "AVE":
                        wide = bytearray(len(codes) * 2)
                        wide[::2] = codes
                        codes = bytes(wide)
                    h.record_codes[acquisition, channel] = codes
            h.results = [ToolOutcome(tool, session, name, **fields)]
        findings = self.oracle.check(h)
        assert not findings, findings
