"""The Tek MSO/DPO2000 family's session, errors and recovery (plan Task 15).

Two rigs: the class's conformance rig (``tests/scope/conformance.py``), a worker
around the simulated scope, for the hooks; and the App in simulate mode, whose
worker recovers a hung scope through the simulated USB link (``beamfind.sim.usb``),
for the recovery paths. Faults are injected through the simulated device, never
by wrapping its port: a scope unit takes only a plain ``SimKernelPort``.

Where each behaviour comes from: the bench (``docs/Instruments.md``, 2026-12-09 and
2026-12-13), the programmer manual (Prog, 077-0738-00) or the brief.
"""

import json
import re
from types import SimpleNamespace

import pytest
import test_server as srv
from conftest import FakeClock
from scope.conformance import READER, SERIAL, scope_rig, scope_unit
from scope_oracle import ScopeObserved, ScopeOracle, ScopeSequence

from beamfind import app as app_module
from beamfind.app import App
from beamfind.catalog.model import load_catalog
from beamfind.config import BenchConfig, ConfigError
from beamfind.instruments.base import Identity, ToolError
from beamfind.instruments.tek_mso2000 import (
    PREAMBLE_FIELDS,
    TEK_ROWS,
    TekMSO2000Family,
)
from beamfind.scope.types import ChannelChange
from beamfind.server import INSTRUCTIONS_PARAGRAPH_LIMIT, instructions_for
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.sim.usb import NO_KERNEL_LOG
from beamfind.transports.base import AmbiguousIO
from beamfind.workers import Health, Refused, UnitUnavailable

pytestmark = pytest.mark.anyio

FAMILY = TekMSO2000Family


def make_sim(*, clock, serial, model="MSO2024B", **options):
    """The family's simulated scope as a new one starts: headers on, so the tests
    go through on_connect."""
    [row] = [row for row in TEK_ROWS if row.idn_model == model]
    return SimMSO2000(
        model=model,
        serial=serial,
        channels=row.analog_channels,
        clock=clock,
        **options,
    )


def rig(tmp_path, **options):
    return scope_rig(FAMILY, make_sim, tmp_path, **options)


def commands(sim: SimMSO2000, connection: int | None = None) -> list[str]:
    """The messages the simulated scope received, on ``connection`` if given."""
    return [
        e.detail["text"]
        for e in sim.log
        if e.kind == "command"
        and (connection is None or e.detail["connection"] == connection)
    ]


def kinds(sim: SimMSO2000, kind: str) -> list:
    return [e for e in sim.log if e.kind == kind]


class ScopeApp:
    """The App in simulate mode with one scope unit on ``sim``, on a fake clock,
    recording every simulated port it opens (the real ``SimKernelPort``s, neither
    subclassed nor wrapped)."""

    def __init__(self, tmp_path, monkeypatch, sim: SimMSO2000, clock: FakeClock):
        self.sim = sim
        self.clock = clock
        self.ports: list[SimKernelPort] = []

        def port(*args, **kwargs) -> SimKernelPort:
            built = SimKernelPort(*args, **kwargs)
            self.ports.append(built)
            return built

        monkeypatch.setattr(app_module, "SimKernelPort", port)
        self.app = App(
            BenchConfig(units={"scope": scope_unit(FAMILY)}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": sim},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )

    @property
    def worker(self):
        return self.app.workers["scope"]

    @property
    def driver(self) -> TekMSO2000Family:
        return self.app.drivers["scope"]

    async def run(self, fn, *, label: str = "test"):
        return await self.worker.submit(
            fn, label=label, authority=READER, writes=False, deadline_s=60.0
        )

    async def running(self):
        """One ``ACQuire:STATE?`` in a call of its own."""
        return await self.run(lambda ctx: self.driver.running(ctx))

    async def hang(self) -> AmbiguousIO:
        """Hang the scope (a read with nothing coming, as after a query about an off
        channel's record: bench 2026-12-13 13:10Z), then a call meets it; the
        call's error, once the worker's recovery has run."""
        self.sim.on_unanswered_read()
        with pytest.raises(AmbiguousIO) as raised:
            await self.running()
        return raised.value

    def class_requests(self) -> dict[str, int]:
        """Every clear and status-byte read, at the ports and at the device. The
        kernel port's interface has no abort request: none can be sent."""
        return {
            "clear_calls": sum(port.clear_calls for port in self.ports),
            "stb_calls": sum(port.stb_calls for port in self.ports),
            "sim clear": len(kinds(self.sim, "clear")),
            "sim read_stb": len(kinds(self.sim, "read_stb")),
        }


NO_CLASS_REQUESTS = {
    "clear_calls": 0,
    "stb_calls": 0,
    "sim clear": 0,
    "sim read_stb": 0,
}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def scope_app(tmp_path, monkeypatch, clock):
    def build(**options) -> ScopeApp:
        sim = make_sim(clock=clock.monotonic, serial=SERIAL, **options)
        return ScopeApp(tmp_path, monkeypatch, sim, clock)

    return build


# --- The untested notice -----------------------------------------------------------


def test_notice_text_for_an_unchecked_scope():
    row = FAMILY.row_for("TEKTRONIX", "DPO2002B")
    assert FAMILY.untested(Identity(row, SERIAL, "v1.56")) == (
        "Not yet checked on a bench: Beamfind's Tek MSO/DPO2000 driver has been"
        " checked only with an MSO2024B on firmware v1.56; this unit is model"
        " DPO2002B on firmware v1.56. The family shares one command set, so it"
        " should work; if the scope doesn't answer a query, Beamfind quarantines"
        " it and tries to recover it. If it works, or if you hit a bug, please"
        " say so at github.com/timothybrown/beamfind/issues."
    )


async def test_notice_in_three_places_only(scope_app):
    s = scope_app(firmware="v1.60")
    session = srv.new_session()
    async with srv.running(s.app, session):
        await srv.settle(s.app)
        notice = FAMILY.untested(s.worker.state.identity)
        assert notice is not None
        async with srv.connected(s.app, "legacy", session) as client:
            for reconnect in (False, True):
                if reconnect:
                    s.sim.power_cycle()
                args = {"unit": "scope", "command": "CH1:SCAle?"}
                first = await client.call_tool("command_query", args)
                later = await client.call_tool("command_query", args)
                status = await client.call_tool("scope_status")
                bench = await client.call_tool("bench_status")
                configure = await client.call_tool("scope_configure", {"run": False})
                for result in (first, later, status, bench, configure):
                    assert not result.is_error, srv.text(result)
                assert first.structured_content["notes"].count(notice) == 1
                assert status.structured_content["notices"].count(notice) == 1
                [unit] = bench.structured_content["units"]
                assert unit["notices"].count(notice) == 1
                for result in (first, status, bench):
                    assert json.dumps(result.structured_content).count(notice) == 1
                for result in (later, configure):
                    assert notice not in srv.text(result)
                    assert notice not in json.dumps(result.structured_content)


async def test_unchecked_model_carries_notice(scope_app):
    # Only the MSO2024B on v1.56 has been on the bench: any other row carries the
    # untested notice (the base's builder, untested_notice; its text is Task 26's).
    s = scope_app(model="DPO2002B")
    async with srv.running(s.app):
        await srv.settle(s.app)
        identity = s.worker.state.identity
        notices = list(s.worker.state.notices)
    assert s.worker.state.health is Health.OK
    assert identity.row.idn_model == "DPO2002B"
    notice = FAMILY.untested(identity)
    assert notice is not None and "DPO2002B" in notice
    assert notice in notices


async def test_checked_combination_has_no_notice(scope_app):
    s = scope_app()
    async with srv.running(s.app):
        await srv.settle(s.app)
        identity = s.worker.state.identity
        notices = list(s.worker.state.notices)
    assert identity.bench_checked
    assert FAMILY.untested(identity) is None
    assert not [n for n in notices if FAMILY.family_label in n]


# --- on_connect: headers off, and the panel ---------------------------------------


async def test_connect_turns_headers_off_first(tmp_path):
    # A new scope answers with headers on (sim); the read-backs take the bare
    # values headers off gives (bench 2026-12-13 12:52Z), so on_connect turns them
    # off before anything else it sends.
    async with rig(tmp_path) as r:
        assert r.sim.header is False
        assert r.received[:3] == ["*IDN?", "HEADer OFF", "LOCk?"]
        assert await r.call("stop_after") in ("sequence", "runstop")


async def test_header_off_is_not_a_write(tmp_path):
    # HEADer OFF is framing: in a call's own sequence it counts as no write of the
    # call's, so it leaves no lease (the worker's framing rule).
    async with rig(tmp_path) as r:

        def connect(ctx) -> bool:
            r.driver.on_connect(ctx)
            return ctx._wrote

        mark = len(r.received)
        assert await r.run(connect) is False
        assert r.received[mark : mark + 2] == ["HEADer OFF", "LOCk?"]


async def test_connect_releases_a_locked_panel_with_notice(scope_app):
    # LOCk? reads ALL while the panel is locked, and UNLock ALL releases it (Prog
    # 2-172, 2-348; the bench has read only NON).
    s = scope_app()
    s.sim.lock = "ALL"
    async with srv.running(s.app):
        await srv.settle(s.app)
        notices = list(s.worker.state.notices)
        assert await s.running() is False
    assert s.sim.lock == "NON"
    sent = commands(s.sim)
    assert sent[:5] == ["*IDN?", "HEADer OFF", "LOCk?", "UNLock ALL", "LOCk?"]
    [notice] = [n for n in notices if "panel" in n]
    assert "scope" in notice
    assert "locked" in notice and "released it" in notice
    assert "UNLock ALL" in notice


async def test_an_unlocked_panel_is_left_alone(scope_app):
    s = scope_app()
    async with srv.running(s.app):
        await srv.settle(s.app)
        notices = list(s.worker.state.notices)
    assert "UNLock ALL" not in commands(s.sim)
    assert not [n for n in notices if "panel" in n]


async def test_a_panel_that_stays_locked_is_never_reported_released(tmp_path):
    # Unknown isn't reported as unlocked: a lock the release didn't end, or one
    # that can't be read, gets a notice saying so, and set-up isn't complete.
    async with rig(tmp_path) as r:
        r.sim.lock = "ALL"
        r.tap.drop = lambda text: text == "UNLock ALL"  # the scope never took it

        def connect(ctx):
            r.driver.on_connect(ctx)

        with pytest.raises(ToolError, match="LOCk\\? read ALL"):
            await r.run(connect)
        [notice] = [n for n in r.worker.state.notices if "panel" in n]
        assert "released it" not in notice
        assert "still" in notice and "tries again" in notice
        r.tap.drop = None
        # A lock that can't be read is released too (UNLock ALL changes nothing
        # but the lock), and read again: still unread, so not complete either.
        r.tap.rewrite = garble("LOCk?")
        mark = len(r.received)
        with pytest.raises(ToolError, match="none of its known replies"):
            await r.run(connect)
        [notice] = [n for n in r.worker.state.notices if "panel" in n]
        assert "couldn't be read" in notice and "tries again" in notice
        assert r.received[mark : mark + 4] == [
            "HEADer OFF",
            "LOCk?",
            "UNLock ALL",
            "LOCk?",
        ]


def rule_8(r) -> list[str]:
    """The scope oracle's findings on rule 8 (a panel found locked at connect is
    unlocked on that connection) over every message the rig's scope took, with
    the LOCk? replies as the journal audited them."""
    taken = [e for e in r.sim.log if e.kind == "command"]
    locks = [e.detail["seq"] for e in taken if e.detail["text"] == "LOCk?"]
    replies = [
        row["reply"]
        for row in r.journal.recent_audit(500)  # oldest first
        if row.get("command") == "LOCk?"
    ]
    observed = ScopeObserved(
        "connect",
        sim_log=list(r.sim.log),
        sequences={
            "connect": ScopeSequence(
                kind="connect", commands=tuple(e.detail["seq"] for e in taken)
            )
        },
        replies=dict(zip(locks, replies, strict=True)),
    )
    findings = ScopeOracle(catalog=load_catalog(FAMILY.catalog_path())).check(observed)
    return [f for f in findings if f.startswith("Rule 8 ")]


async def test_a_locked_panel_is_read_with_headers_on_too(tmp_path):
    # A HEADer OFF the scope didn't take leaves headers on, and LOCk? then reads
    # ":LOC ALL" (the sim's form, as SET? writes it). That is still locked: it is
    # released on that connection.
    async with rig(tmp_path, initialize=False) as r:
        r.sim.lock = "ALL"
        r.tap.drop = lambda text: text == "HEADer OFF"
        await r.initialize()
        assert r.sim.header is True
        assert r.sim.lock == "NON"
        assert "UNLock ALL" in r.received
        [notice] = [n for n in r.worker.state.notices if "panel" in n]
        assert "released it" in notice
        assert rule_8(r) == []


async def test_a_release_that_didnt_take_is_tried_again_at_the_next_call(tmp_path):
    # One ignored UNLock ALL: set-up isn't complete, so the next call runs it again
    # and the panel is released then. (The rig's start-up is two calls: the
    # start-up item, then one that waits for it.)
    async with rig(tmp_path, initialize=False) as r:
        r.sim.lock = "ALL"
        ignored: list[str] = []

        def once(text: str) -> bool:
            if text == "UNLock ALL" and not ignored:
                ignored.append(text)
                return True
            return False

        r.tap.drop = once
        await r.initialize()
        first = r.received.index("UNLock ALL")
        assert r.received[first - 2 : first + 2] == [
            "HEADer OFF",
            "LOCk?",
            "UNLock ALL",
            "LOCk?",
        ]
        again = r.received.index("UNLock ALL", first + 1)
        assert r.received[again - 2 : again + 2] == [
            "HEADer OFF",
            "LOCk?",
            "UNLock ALL",
            "LOCk?",
        ]
        assert r.sim.lock == "NON"
        notices = [n for n in r.worker.state.notices if "panel" in n]
        assert len(notices) == 1 and "released it" in notices[0]
        assert not any("on_connect" in n for n in r.worker.state.notices)
        assert rule_8(r) == []


async def test_a_panel_that_stays_locked_is_tried_once_a_call(tmp_path):
    # While the scope ignores every UNLock ALL: one try a call, never a loop; a
    # read-only call goes on, with the notices saying so, and a call that writes
    # is refused.
    async with rig(tmp_path, initialize=False) as r:
        r.sim.lock = "ALL"
        r.tap.drop = lambda text: text == "UNLock ALL"
        await r.initialize()
        assert r.received.count("UNLock ALL") == 2  # start-up, then the wait
        [notice] = [n for n in r.worker.state.notices if "panel" in n]
        assert "still" in notice and "tries again" in notice
        assert any("on_connect" in n for n in r.worker.state.notices)
        for tries in (3, 4):
            running = await r.run(r.driver.running, writes=False)
            assert running is False
            assert r.received.count("UNLock ALL") == tries
        with pytest.raises(Refused, match="on_connect") as refused:
            await r.call("run")
        assert "bench_safe" not in refused.value.reason
        assert "outputs" not in refused.value.reason
        assert r.received.count("UNLock ALL") == 5
        assert "ACQuire:STATE RUN" not in r.received
        # The oracle sees the panel left locked (so rule_8 isn't vacuous).
        assert rule_8(r) != []


# --- Errors -------------------------------------------------------------------------


async def test_startup_logs_a_full_event_queue_without_quarantine(tmp_path, caplog):
    # Bench 2026-12-19. A full queue can easily exceed 4096 bytes.
    async with rig(tmp_path, initialize=False) as r:
        connection = r.sim.connection
        for i in range(127):  # plus Power on
            r.sim.handle(f"NOT:A:VALID:COMMAND:HEADER:{i}\n".encode())
        with caplog.at_level("INFO", logger="beamfind.workers"):
            await r.initialize()
        assert r.health is Health.OK and r.sim.connection == connection
        assert "notes on start-up" in caplog.text
        assert "401 Power on" in caplog.text
        assert caplog.text.count("113 Undefined header") == 127


async def test_collect_errors_reads_esr_then_allev(tmp_path):
    # *ESR? moves the events it summarizes to the queue, which ALLEv? then reads
    # and empties (Prog 2-147, 2-67): a new scope holds 401 "Power on" (bench
    # 2026-12-13). The worker runs collect_errors at the end of every sequence.
    async with rig(tmp_path, initialize=False) as r:
        first = await r.run(lambda ctx: SimpleNamespace(notes=[]))
        assert "401 Power on" in first.notes
        assert r.received[-2:] == ["*ESR?", "ALLEv?"]
        second = await r.run(lambda ctx: SimpleNamespace(notes=[]))
        assert second.notes == []
        assert r.received[-2:] == ["*ESR?", "ALLEv?"]
        assert await r.call("collect_errors") == []


class FakeCtx:
    """Each query answers the reply given for its entry; every one is recorded, and
    ``poison`` as the worker's does: it records why and raises AmbiguousIO."""

    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.sent: list[str] = []

    def query(self, entry_id: str, args=None, **kwargs) -> str:
        self.sent.append(entry_id)
        return self.replies[entry_id]

    def poison(self, reason: str):
        self.sent.append(f"poison: {reason}")
        raise AmbiguousIO("read", "", reason)


def test_collect_errors_parses_the_queue():
    d = FAMILY(scope_unit(FAMILY))
    ctx = FakeCtx(
        {
            "common.esr": "52",
            "events.all": (
                '2244,"Source waveform is not active; WFMOutpre:XZEro?",'
                '420,"Query UNTERMINATED"'
            ),
        }
    )
    assert d.collect_errors(ctx) == [
        "2244 Source waveform is not active; WFMOutpre:XZEro?",
        "420 Query UNTERMINATED",
    ]
    assert ctx.sent == ["common.esr", "events.all"]
    # The empty queue (bench 2026-12-13) gives none.
    empty = '0,"No events to report - queue empty"'
    assert d.collect_errors(FakeCtx({"common.esr": "0", "events.all": empty})) == []


def test_a_pending_event_is_noted_not_dropped():
    # Code 1: an event came after *ESR? read the register, so ALLEv? can't give it
    # yet (Prog p. 3-5; the sim's spelling). It isn't "no events": a note says one
    # is pending.
    pending = '1,"No events to report - new events pending *ESR?"'
    ctx = FakeCtx({"common.esr": "0", "events.all": pending})
    [note] = FAMILY(scope_unit(FAMILY)).collect_errors(ctx)
    assert "pending" in note and "next call" in note


async def test_an_event_between_the_two_reads_is_reported_as_pending(tmp_path):
    async with rig(tmp_path) as r:
        # A message the scope refuses arrives between *ESR? and ALLEv?: its event
        # is queued after *ESR? summarized the register.
        r.tap.before = lambda text: (
            r.sim.handle(b"NOTACOMMAND\n") if text == "ALLEv?" else None
        )
        first = await r.run(lambda ctx: SimpleNamespace(notes=[]), writes=False)
        r.tap.before = None
        assert any("pending" in note for note in first.notes), first.notes
        # The next call's read reports it.
        second = await r.run(lambda ctx: SimpleNamespace(notes=[]), writes=False)
        assert any(note.startswith("113 ") for note in second.notes), second.notes


@pytest.mark.parametrize(
    ("reply", "events"),
    [
        # The bench's text, with the header it names and a space at its end.
        (
            '100,"Command error; Command not allowed; :SET "',
            ["100 Command error; Command not allowed; :SET "],
        ),
        # Commas and semicolons inside the text, and a second event after it.
        (
            '2244,"Source waveform is not active; WFMOutpre:XZEro?",401,"Power on"',
            ["2244 Source waveform is not active; WFMOutpre:XZEro?", "401 Power on"],
        ),
        # Quotes inside the text, doubled (Prog p. 2-7, quoted strings, rule 3).
        (
            '113,"Undefined header; MESSage:SHOW ""hi"""',
            ['113 Undefined header; MESSage:SHOW "hi"'],
        ),
        # A doubled quote, a comma and a number inside one string never split it
        # into more events.
        (
            '151,"Invalid string data; :SAV:SETU ""run"",1,""csv""",401,"Power on"',
            ['151 Invalid string data; :SAV:SETU "run",1,"csv"', "401 Power on"],
        ),
        # Single quotes, the other quote a quoted string may use (rules 1 and 2).
        (
            "2225,'Measurement error, No waveform to measure'",
            ["2225 Measurement error, No waveform to measure"],
        ),
        ("2225,'It''s \"here\"'", ['2225 It\'s "here"']),
        # The manual's own example, with no comma between the two events (Prog
        # p. 2-67).
        (
            (
                ':ALLEV 2225,"Measurement error, No waveform to measure; "420,"Query'
                ' UNTERMINATED;"'
            ),
            [
                "2225 Measurement error, No waveform to measure; ",
                "420 Query UNTERMINATED;",
            ],
        ),
        # With headers on (a HEADer OFF that didn't take: the sim's form).
        (':ALLE 401,"Power on"', ["401 Power on"]),
        (':ALLEV 0,"No events to report - queue empty"', []),
        # A trailing space, as the scope ends some replies (bench).
        ('401,"Power on" ', ["401 Power on"]),
    ],
)
def test_the_event_queue_is_read_in_every_form_it_comes_in(reply, events):
    # So an ordinary event never takes the scope out of service.
    ctx = FakeCtx({"common.esr": "0", "events.all": reply})
    assert FAMILY(scope_unit(FAMILY)).collect_errors(ctx) == events
    assert ctx.sent == ["common.esr", "events.all"]


@pytest.mark.parametrize(
    ("esr", "queue", "sent", "problem"),
    [
        ("?", '0,"No events to report"', ["common.esr"], "\\*ESR\\? read '\\?'"),
        ("", '0,"No events to report"', ["common.esr"], "\\*ESR\\? read ''"),
        ("0", "garbage", ["common.esr", "events.all"], "ALLEv\\? read 'garbage'"),
        ("0", "", ["common.esr", "events.all"], "ALLEv\\? read ''"),
        ("0", '0,"unterminated', ["common.esr", "events.all"], "ALLEv"),
        ("0", '401,"Power on",x', ["common.esr", "events.all"], "ALLEv"),
        # A quote inside the text that isn't doubled ends the string early.
        (
            "0",
            '113,"Undefined header; MESSage:SHOW "hi""',
            ["common.esr", "events.all"],
            "ALLEv",
        ),
        ("0", "401,'Power on\"", ["common.esr", "events.all"], "ALLEv"),
        ("0", '401 "Power on"', ["common.esr", "events.all"], "ALLEv"),
        pytest.param(
            "0",
            "9" * 5000 + ',"Error"',
            ["common.esr", "events.all"],
            "ALLEv",
            id="event-code-beyond-integer-conversion-limit",
        ),
    ],
)
def test_an_error_reply_that_cant_be_parsed_poisons(esr, queue, sent, problem):
    # Never "no errors": a reply in neither form is ambiguous I/O (ctx.poison), so
    # nothing more is sent: no ALLEv? after an *ESR? that can't be read.
    ctx = FakeCtx({"common.esr": esr, "events.all": queue})
    with pytest.raises(AmbiguousIO, match=problem):
        FAMILY(scope_unit(FAMILY)).collect_errors(ctx)
    assert ctx.sent[:-1] == sent
    assert ctx.sent[-1].startswith("poison: ")


def garble(*texts: str, reply: bytes = b"?GARBLED?\n"):
    """A tap rewrite: the replies to ``texts`` read as ``reply``."""
    return lambda text: (lambda _: reply) if text in texts else None


async def test_an_unreadable_event_status_register_ends_all_io(tmp_path):
    # The worker's error read at the end of the call meets a reply it can't parse:
    # nothing more goes to the scope (no ALLEv?), and the unit is quarantined. The
    # call's own result stands, with the fault in its notes.
    async with rig(tmp_path) as r:
        r.tap.rewrite = garble("*ESR?")
        mark = len(r.received)
        result = await r.run(lambda ctx: SimpleNamespace(notes=[]), writes=False)
        assert r.received[mark:] == ["*ESR?"]
        assert r.health is Health.QUARANTINED
        assert any("'?GARBLED?'" in note for note in result.notes), result.notes
        with pytest.raises(UnitUnavailable):
            await r.run(lambda ctx: None, writes=False)
        assert r.received[mark:] == ["*ESR?"]


async def test_quoted_text_that_looks_like_events_is_one_event(tmp_path):
    # An echoed argument list inside the text, quotes doubled, is part of the one
    # event: no code is invented from it, and the scope stays in service.
    async with rig(tmp_path) as r:
        message = 'Invalid string data; :SAV:SETU "run",1,"csv"'
        doubled = message.replace('"', '""')
        reply = f'151,"{doubled}",401,"Power on"\n'.encode()
        r.tap.rewrite = garble("ALLEv?", reply=reply)
        result = await r.run(lambda ctx: SimpleNamespace(notes=[]), writes=False)
        assert result.notes == [f"151 {message}", "401 Power on"]
        assert r.health is Health.OK


async def test_an_unreadable_event_queue_ends_all_io(tmp_path):
    async with rig(tmp_path) as r:
        r.tap.rewrite = garble("ALLEv?", reply=b"garbage\n")
        mark = len(r.received)
        result = await r.run(lambda ctx: SimpleNamespace(notes=[]), writes=False)
        assert r.received[mark:] == ["*ESR?", "ALLEv?"]
        assert r.health is Health.QUARANTINED
        assert any("'garbage'" in note for note in result.notes), result.notes


def with_field(name: str, value: bytes):
    """A rewrite of a WAVFrm? reply with its preamble field ``name`` replaced."""

    def change(reply: bytes) -> bytes:
        head, block = reply.split(b";#", 1)
        parts = head.split(b";")
        parts[PREAMBLE_FIELDS.index(name)] = value
        return b";".join(parts) + b";#" + block

    return change


@pytest.mark.parametrize(
    "wire,change,field",
    [
        # A short length also shortens DATa:STOP. The block agrees with NR_PT
        # and the first reply but the transfer isn't the whole record.
        ("WFMOutpre:RECOrdlength?", lambda _: b"100000\n", "RECORDLENGTH"),
        ("WAVFrm?", with_field("COMPOSITION", b"SINGULAR_YT"), "COMPOSITION"),
    ],
)
async def test_transfer_must_agree_with_its_readbacks(tmp_path, wire, change, field):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: change if text == wire else None
        with pytest.raises(ToolError, match=field):
            await r.call("waveform_read", "CH1", width=1)
        assert "WAVFrm?" in r.sent
        assert r.health is Health.OK


@pytest.mark.parametrize(
    "wire,change",
    [
        ("WFMOutpre:FILTERFreq?", lambda _: b"20000000\n"),
        ("WFMOutpre:FILTERFreq?", lambda _: b"200000000.000000001\n"),
        ("WAVFrm?", with_field("FILTERFREQ", b"200000000.000000001")),
    ],
)
async def test_conflicting_filter_readings_leave_the_codes_intact(
    tmp_path, wire, change
):
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: change if text == wire else None
        raw = await r.call("waveform_read", "CH1", width=1)
        assert raw.filter_hz is None
        assert len(raw.codes) == 125_000


@pytest.mark.parametrize(
    "malform",
    [
        with_field("RECORDLENGTH", b"garbled"),
        with_field("ENCDG", b"BIN\x85"),
        with_field("NR_PT", b"9" * 5000),
        with_field("XUNIT", b'"s"\xa0'),
        with_field("WFID", b'"bad\x85id"'),
        lambda reply: as_ascii()(reply).replace(b"0,-1,", b"0,\x85-1,", 1),
        lambda reply: b"not a WAVFrm frame\n",  # no preamble, no block
        lambda reply: reply[:-11] + reply[-1:],  # the block cut short
        # A preamble field the conversion needs, in no form it takes.
        with_field("XINCR", b"garbled XINCR"),
        with_field("YMULT", b""),
        with_field("PT_OFF", b"zero"),
        with_field("XUNIT", b"s"),  # a unit is a quoted string
        with_field("ENCDG", b"B I N"),
        with_field("COMPOSITION", b'"COMPOSITE_YT"'),
    ],
    ids=[
        "record-length",
        "encoding-byte",
        "overlong-count",
        "unit-byte",
        "wfid-byte",
        "ascii-byte",
        "no-block",
        "short-block",
        "xincr",
        "ymult",
        "pt-off",
        "xunit",
        "encdg",
        "composition",
    ],
)
async def test_a_malformed_transfer_ends_all_io(tmp_path, malform):
    # A WAVFrm? reply in the wrong form: ambiguous I/O, so nothing follows it on
    # the transport, the error read included, and the unit is quarantined.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: malform if text == "WAVFrm?" else None
        with pytest.raises(AmbiguousIO, match="WAVFrm|preamble"):
            await r.call("waveform_read", "CH1", width=1)
        assert r.received[-1] == "WAVFrm?"
        assert r.health is Health.QUARANTINED


def as_ascii(count_change: int = 0, encdg: bytes = b"ASC"):
    """A rewrite of a WAVFrm? reply into the ASCII form a scope left on ASCIi
    sends (Prog 2-50, 2-127): the preamble with ENCDG ASC, then the curve as
    comma-separated whole numbers, ``count_change`` more than NR_PT says."""

    def change(reply: bytes) -> bytes:
        head, _ = reply.split(b";#", 1)
        parts = head.split(b";")
        parts[PREAMBLE_FIELDS.index("ENCDG")] = encdg
        points = int(parts[PREAMBLE_FIELDS.index("NR_PT")]) + count_change
        curve = b",".join(str(-(i % 7)).encode() for i in range(points))
        return b";".join(parts) + b";" + curve + b"\n"

    return change


@pytest.mark.parametrize("encdg", [b"ASC", b"ASCII"])
async def test_an_ascii_transfer_after_an_ignored_encoding_write_is_refused(
    tmp_path, encdg
):
    # A scope left on ASCII (by another program) that doesn't take DATa:ENCdg
    # RIBinary sends a complete, well-formed ASCII transfer. The catalog has no
    # bench-verified DATa:ENCdg? to read the encoding back first, so the transfer
    # itself shows it: refused, saying the write didn't take and no data was
    # kept, with the scope left in service.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.drop = lambda text: text.upper().startswith("DATA:ENCDG ")
        r.tap.rewrite = lambda text: (
            as_ascii(encdg=encdg) if text == "WAVFrm?" else None
        )
        with pytest.raises(ToolError, match="ASCII") as refused:
            await r.call("waveform_read", "CH1", width=1)
        assert "DATa:ENCdg" in str(refused.value) and "didn't take" in str(
            refused.value
        )
        assert r.traffic[-3:] == ["WAVFrm?", "*ESR?", "ALLEv?"]
        assert r.health is Health.OK


@pytest.mark.parametrize("count_change", [-1, 1])
async def test_an_ascii_transfer_of_the_wrong_length_ends_all_io(
    tmp_path, count_change
):
    # An ASCII curve that doesn't carry the NR_PT points its preamble says is a
    # reply in the wrong form.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: (
            as_ascii(count_change) if text == "WAVFrm?" else None
        )
        with pytest.raises(AmbiguousIO, match="ASC"):
            await r.call("waveform_read", "CH1", width=1)
        assert r.received[-1] == "WAVFrm?"
        assert r.health is Health.QUARANTINED


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BYT_OR", b"LSB"),  # another byte order: a family may decode it
        ("BN_FMT", b"RP"),
        ("XINCR", b"9.9000E+37"),  # a sentinel is NR3, not a malformed field
        ("XUNIT", b'"Hz"'),
    ],
)
async def test_a_well_formed_preamble_in_other_words_is_left_to_the_conversion(
    tmp_path, name, value
):
    # Only the form is waveform_read's to judge: a field in its form but with a
    # value the conversion doesn't take is to_waveform's refusal (a ToolError),
    # with the scope in service and its error read as usual.
    async with rig(tmp_path) as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()
        r.tap.rewrite = lambda text: (
            with_field(name, value) if text == "WAVFrm?" else None
        )
        raw = await r.call("waveform_read", "CH1", width=1)
        assert raw.preamble[name] == value.decode()
        assert r.traffic[-2:] == ["*ESR?", "ALLEv?"]
        assert r.health is Health.OK
        if name != "BYT_OR":  # width 1: the byte order doesn't matter
            with pytest.raises(ToolError, match=name):
                r.driver.to_waveform(raw)


async def test_a_read_back_in_a_word_it_doesnt_know_is_only_not_read(tmp_path):
    # The boundary: a status read-back that came whole, in a word the family
    # doesn't know, is "not read", not ambiguous I/O. The scope stays in service,
    # and the error read follows as usual.
    async with rig(tmp_path) as r:
        r.tap.rewrite = garble("ACQuire:STATE?")
        assert await r.call("running") is None
        assert r.received[-3:] == ["ACQuire:STATE?", "*ESR?", "ALLEv?"]
        assert r.health is Health.OK


# --- Recovery -------------------------------------------------------------------------


async def test_recover_quarantines_with_no_io(tmp_path):
    async with rig(tmp_path) as r:
        error = AmbiguousIO("read", "ACQuire:STATE?", "no reply")

        def recover(ctx):
            mark = len(r.received)
            return r.driver.recover(ctx, error), r.received[mark:]

        health, sent = await r.run(recover)
    assert health is Health.QUARANTINED
    assert sent == []


def test_the_quarantine_settings():
    assert FAMILY.quarantine_exit == "reenumeration"
    assert FAMILY.reauthorize_on_quarantine is True
    step = FAMILY.quarantine_next_step
    assert "stopped answering" in step
    assert "re-authoriz" in step and "USB" in step
    assert "power-cycle" in step
    assert "bench_safe" not in step
    assert SERIAL not in step and not re.search(r"\d{5,}", step)


async def test_hang_quarantines_then_worker_reauthorizes_once(scope_app):
    # A hung scope stayed hung through waiting and a rebind; re-authorizing its USB
    # device brought it back as a new connection, its settings kept (bench
    # 2026-12-13 13:10Z and 13:36Z). The worker's quarantine incident re-authorizes
    # it once and probes the reset link: identity, then on_connect.
    s = scope_app()
    async with srv.running(s.app):
        await srv.settle(s.app)
        generation = s.worker.state.generation
        s.sim.channels["CH1"].scale = 2.0
        error = await s.hang()
        assert s.worker.state.health is Health.OK
        assert await s.running() is False
        after = s.worker.state.generation
    [reauthorization] = kinds(s.sim, "reauthorize")
    assert reauthorization.detail["was_hung"] and not reauthorization.detail["hung"]
    fault = error.fault
    assert "recover returned quarantined" in fault.tried
    assert "re-authorized its USB device at 1-1" in fault.tried
    assert "back in service" in fault.tried
    assert fault.kernel_lines == (NO_KERNEL_LOG,)  # the fault's kernel log lines
    assert after == generation + 1
    probe = commands(s.sim, reauthorization.detail["connection"])
    assert probe[:3] == ["*IDN?", "HEADer OFF", "LOCk?"]  # the new connection's
    assert "ACQuire:STATE?" in probe
    assert s.sim.header is False
    assert s.sim.channels["CH1"].scale == 2.0  # its settings kept
    assert s.class_requests() == NO_CLASS_REQUESTS


async def test_reauthorize_that_doesnt_recover_asks_for_power_cycle(scope_app):
    # The branch the bench hasn't shown: re-authorizing re-enumerates the scope but
    # leaves it hung (the sim's reauthorize_recovers=False). The probe fails, the
    # quarantine stands, and every refusal asks for a power cycle.
    s = scope_app(reauthorize_recovers=False)
    async with srv.running(s.app):
        await srv.settle(s.app)
        error = await s.hang()
        assert s.worker.state.health is Health.QUARANTINED
        with pytest.raises(UnitUnavailable) as refused:
            await s.running()
    assert len(kinds(s.sim, "reauthorize")) == 1
    assert "didn't pass" in error.fault.tried
    assert FAMILY.quarantine_next_step in error.fault.next_step
    assert FAMILY.quarantine_next_step in str(refused.value)
    assert "bench_safe" not in str(refused.value)
    assert s.class_requests() == NO_CLASS_REQUESTS


async def test_power_cycle_ends_quarantine_by_reenumeration(scope_app):
    # A power cycle keeps the settings and loses the acquisition (bench
    # 2026-12-09), and re-enumerates the scope on a new devnum: the next call
    # probes that link, and once on_connect has run, the unit is back.
    s = scope_app(reauthorize_recovers=False)
    async with srv.running(s.app):
        await srv.settle(s.app)
        await s.hang()
        assert s.worker.state.health is Health.QUARANTINED
        devnum = s.worker._usb.current.devnum
        s.sim.power_cycle()
        assert s.sim.header is True  # a power cycle turns headers on again
        assert await s.running() is False
        assert s.worker.state.health is Health.OK
        assert s.worker._usb.current.devnum == devnum + 1
    assert len(kinds(s.sim, "reauthorize")) == 1  # none for the power cycle
    [cycle] = kinds(s.sim, "power_cycle")
    after = commands(s.sim, cycle.detail["connection"])
    assert after[:3] == ["*IDN?", "HEADer OFF", "LOCk?"]
    assert s.sim.header is False
    assert s.class_requests() == NO_CLASS_REQUESTS


async def test_no_clear_abort_or_stb_ever_sent(scope_app):
    """Through every path above on one unit: a locked panel at connect, a hang that
    a re-authorization ends, one it doesn't, and the power cycle after it. A
    USBTMC clear sent to a busy MSO2024B hung its USB link until a power cycle
    (bench 2026-12-09), so neither a clear nor a status-byte read (READ_STB, a
    class request too) ever reaches the port, and no abort is asked for."""
    s = scope_app()
    s.sim.lock = "ALL"
    async with srv.running(s.app):
        await srv.settle(s.app)
        await s.hang()
        assert s.worker.state.health is Health.OK
        s.sim.reauthorize_recovers = False
        await s.hang()
        assert s.worker.state.health is Health.QUARANTINED
        s.sim.power_cycle()
        assert await s.running() is False
        assert s.worker.state.health is Health.OK
    assert len(kinds(s.sim, "reauthorize")) == 2
    assert len(s.ports) >= 4
    assert s.class_requests() == NO_CLASS_REQUESTS
    assert not any(hasattr(port, "abort") for port in s.ports)


# --- The bench file -----------------------------------------------------------------


def test_scope_refuses_limits_in_bench_file(tmp_path):
    # A scope has no outputs: a limit has nothing to bound. The bench file has
    # no combine key since Plan 1.2 (tests/test_config.py refuses one).
    limited = scope_unit(FAMILY, limits={"CH1": {"volts": 5.0, "amps": 0.1}})
    with pytest.raises(ConfigError, match="limits"):
        FAMILY(limited)
    with pytest.raises(ConfigError, match="limits"):
        App(BenchConfig(units={"scope": limited}, state_dir=tmp_path))
    FAMILY(scope_unit(FAMILY))  # no limits: accepted


# --- The instructions paragraph -------------------------------------------------------


HARD_CODED_UNIT = re.compile(r"\b(?:supply|scope|meter|generator)_[a-z]")


def test_the_instructions_paragraph():
    paragraph = FAMILY.instructions_paragraph
    assert 0 < len(paragraph.strip()) <= INSTRUCTIONS_PARAGRAPH_LIMIT
    assert paragraph.startswith("Tek MSO/DPO2000 scopes:")
    flat = " ".join(paragraph.split())
    for words in (
        "<unit>_capture",  # the capture flow
        "<unit>_arm",  # arm, then the stimulus, then fetch
        "<unit>_fetch",
        'record="on_screen"',  # the record on screen
        "<unit>_screenshot",
        "never",  # never a clear
        "clear",
        "power-cycle",
    ):
        assert words in flat, words
    assert not HARD_CODED_UNIT.search(paragraph)
    assert paragraph in instructions_for([FAMILY])


async def test_filter_above_model_bandwidth_is_unread_even_if_repeated(tmp_path):
    async with rig(tmp_path, model="DPO2002B") as r:
        await r.call("channel_set", "CH1", ChannelChange(enabled=True))
        r.sim.acquire()

        def rewrite(text):
            if text == "WFMOutpre:FILTERFreq?":
                return lambda _: b"100000000\n"
            if text == "WAVFrm?":
                return with_field("FILTERFREQ", b"100000000")

        r.tap.rewrite = rewrite
        raw = await r.call("waveform_read", "CH1", width=1)
        assert raw.filter_hz is None and len(raw.codes) == 125_000
