"""The shared service timer (``beamfind.service_timer``): the generator's timer
runs on it in the generator's own words, and the App finds a timed driver by its
hook, ``Driver.service_timer``, never by its class."""

import inspect
import json
import time

import pytest
from conftest import FakeClock

from beamfind import service_timer
from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.generator import driver as generator_driver
from beamfind.generator import timer as generator_timer
from beamfind.generator.driver import GeneratorDriver
from beamfind.instruments.base import Driver
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.instruments.loader import load_drivers
from beamfind.journal import Journal
from beamfind.meter.driver import MeterDriver
from beamfind.scope.driver import ScopeDriver
from beamfind.service_timer import TimerHooks
from tests.generator import test_timer as generator_tests
from tests.generator.test_timer import (
    SERIAL,
    FakeCtx,
    Log,
    clock_text,
    fire,
    journal_op,
    make_book,
    standing,
    turn_on,
)
from tests.test_generator_grants import SleepingClock
from tests.test_server import running, settle, sim_on, wait_for

pytestmark = pytest.mark.anyio

OTHER_SERIAL = "7654321"
AFG_LIMITS = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
AFG_WIRING = {"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"}


def afg_app(tmp_path, unit_config, **clocks) -> App:
    """A simulated bench with one generator, ``afg``, on ``clocks``."""
    afg = unit_config(
        name="afg", driver="tek_afg", limits=AFG_LIMITS, wiring=AFG_WIRING
    )
    return App(
        BenchConfig(units={"afg": afg}, state_dir=tmp_path),
        simulate=True,
        hand_back_poll_s=None,
        **clocks,
    )


# What the generator's timer takes from the shared module as it is.
SHARED = (
    "END_RECORD",
    "END_RECORDS",
    "MAX_TIMER_S",
    "MIN_TIMER_S",
    "NOTICE_PREFIX",
    "RETRY_S",
    "TIMER_AUTHORITY",
    "TIMER_DETAIL",
    "TIMER_ITEM_S",
    "TIMER_LABEL",
    "Claim",
    "Obligation",
    "OffMark",
    "TimerAttempt",
    "TimerItem",
    "TimerPlan",
    "TimerStopped",
    "Wakeup",
    "replay",
    "run_due",
    "run_timer",
    "sync_notices",
    "timer_item",
)


class TimedSupply(Keithley2230):
    """The 2230's driver with a service timer of its own on CH1: not a
    generator, so only its hook can tell the App it is timed. Its turn-off
    records the channel and reads it off."""

    instrument_label = "supply"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.timer: service_timer.TimerBook | None = None
        self.state = None
        self.turned_off: list[tuple[str, bool]] = []

    def service_timer(self) -> TimerHooks:
        return TimerHooks(new_book=self._new_book, turn_off=self._turn_off)

    def _new_book(self, unit, state_dir, *, state, **options):
        self.state = state
        self.timer = service_timer.TimerBook(
            unit,
            self.unit.instrument_serial,
            ["CH1"],
            state_dir,
            instrument="supply",
            off_tool=f"{unit}_output_off",
            **options,
        )
        return self.timer

    def _turn_off(self, ctx, channel, *, emergency, sending):
        with sending():
            self.turned_off.append((channel, emergency))
        return "off"


def supply_app(tmp_path, unit_config, clock, **clocks) -> App:
    """A simulated bench with one supply, ``supply``, on ``clock``."""
    return App(
        BenchConfig(units={"supply": unit_config()}, state_dir=tmp_path),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
        **clocks,
    )


class Notices:
    """An instrument's standing notices, edited as the worker's own edit does."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def edit(self, change) -> None:
        self.lines = change(list(self.lines))


async def test_the_generators_timer_tests_pass_from_the_new_module(tmp_path):
    # The generator's timer module, its driver and its tests hold the shared
    # module's own objects: the plan, the item, the loop, the replay, the records.
    for name in SHARED:
        assert getattr(generator_timer, name) is getattr(service_timer, name), name
    for name in (
        "NOTICE_PREFIX",
        "RETRY_S",
        "TIMER_AUTHORITY",
        "TIMER_DETAIL",
        "TimerStopped",
        "Wakeup",
        "replay",
        "run_due",
        "run_timer",
        "timer_item",
    ):
        assert getattr(generator_tests, name) is getattr(service_timer, name), name
    assert generator_driver.TimerPlan is service_timer.TimerPlan
    assert generator_driver.TimerStopped is service_timer.TimerStopped
    # The generator's book is the shared book: every method is the shared one's
    # but how it is made, which gives it the generator's words.
    book_class = generator_timer.TimerBook
    assert generator_tests.TimerBook is generator_driver.TimerBook is book_class
    assert issubclass(book_class, service_timer.TimerBook)
    own = {
        name
        for name, value in vars(book_class).items()
        if callable(value) and vars(service_timer.TimerBook).get(name) is not value
    }
    assert own <= {"__init__"}

    # One case of the generator's timer tests, run through them: a due timer
    # sends its OFF on the safe route, ends on the read of off and records that.
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock, log=log)
    turn_on(book, "op-1", 60)
    clock.sleep(60)
    attempts, submit = await fire(book, FakeCtx(identity_delegated=True), log, ["off"])
    assert [(a.channel, a.op_id, a.result) for a in attempts] == [
        ("CH1", "op-1", "off")
    ]
    assert submit.calls[0]["authority"] == service_timer.TIMER_AUTHORITY
    assert submit.calls[0]["allow_unhealthy"] is True
    assert log.kinds() == ["started", "OFF", "read", "stimulus", "end record"]
    assert standing(book) == []
    record = json.loads((tmp_path / "timer-ended-afg.json").read_text())
    assert record["ended"] == [{"serial": SERIAL, "channel": "CH1", "op_id": "op-1"}]
    # And across a restart: the journal's overdue timer stands again, due at once.
    restart = tmp_path / "restart"
    restart.mkdir()
    journal = Journal(restart)
    journal_op(journal, make_book(restart, clock), "op-2", 60, "done")
    clock.sleep(600)
    again = make_book(restart, clock)
    assert again.restore_from(journal) == []
    assert standing(again) == ["op-2"] and again.view("CH1")["overdue"] is True


async def test_the_generators_texts_are_unchanged(tmp_path, monkeypatch, unit_config):
    # Each text the generator's timer shows, as it read before the timer was
    # shared: status, notices, refusals, the journal's detail and the item's.
    clock, notices = FakeClock(), Notices()
    book = make_book(
        tmp_path, clock, channels=("CH1", "CH2"), edit_notices=notices.edit
    )
    plan = turn_on(book, "op-1", 60)
    turn_on(book, "op-2", 600, channels=("CH2",))
    due, later = clock_text(clock.wall() + 60), clock_text(clock.wall() + 600)
    assert plan.detail() == {
        "service_timer": {
            "serial": SERIAL,
            "channels": ["CH1"],
            "timer_s": 60,
            "deadline_wall": clock.wall() + 60,
        }
    }
    assert book.busy_reasons() == [
        (
            f"afg CH1's timer is pending until {due}."
            " Use afg_output_off or bench_safe and check that CH1 reads off."
        ),
        (
            f"afg CH2's timer is pending until {later}."
            " Use afg_output_off or bench_safe and check that CH2 reads off."
        ),
    ]
    clock.sleep(60)
    overdue = (
        f"Service timer: afg CH1 was due to turn off at {due}."
        " Beamfind has not confirmed a stop it sent."
    )
    assert book.busy_reasons()[0] == (
        f"afg CH1's timer was due at {due}. Beamfind has not confirmed a stop it"
        " sent. Use afg_output_off or bench_safe and check that CH1 reads off."
    )
    assert book.notices() == [
        (
            f"{overdue} It tries again after 10 s or on reconnection."
            " Use afg_output_off or bench_safe and check the result."
        )
    ]
    stray = generator_timer.TimerPlan(
        OTHER_SERIAL, ("CH1",), 60, clock.monotonic() + 60, clock.wall() + 60
    )
    with pytest.raises(ValueError) as raised:
        book.begin("op-3", stray)
    assert str(raised.value) == (
        "The timer names serial 7654321. This generator has serial 1234567."
    )
    # The item's own detail, for a read of off with no OFF sent.
    [attempt], _ = await fire(book, FakeCtx(), Log(), [("unsent", "off")])
    assert attempt.detail == "it read off, but no OFF was sent"
    assert attempt.result == "unknown"
    book.stopped()
    assert notices.lines == [
        (
            "afg's service timer stopped unexpectedly. Automatic turn-off is"
            " unavailable until the service restarts. Use afg_output_off or"
            " bench_safe and check the result."
        ),
        overdue,
    ]
    with pytest.raises(generator_timer.TimerStopped) as stopped:
        book.plan(["CH1"], 60)
    assert str(stopped.value) == "afg's service timer has stopped"

    # The end record that can't be written.
    def full(path, value):
        raise OSError("disk full")

    ended = make_book(tmp_path / "ended", clock, write=full)
    turn_on(ended, "op-4", 60)
    assert ended.verified_off("CH1", ended.before_off("CH1")) is True
    assert ended.write_end_record() == (
        "Beamfind confirmed the stop on afg but could not save that confirmation"
        " (disk full). After a restart it may request another stop."
    )

    # A journal naming a channel the instrument lacks.
    restored = make_book(tmp_path / "restored", clock)
    lacks = "operation C names CH9, which afg doesn't have"
    detail = {
        "serial": SERIAL,
        "channels": ["CH9"],
        "timer_s": 60,
        "deadline_wall": clock.wall() + 60,
    }
    operation = {"op_id": "C", "status": "done", "detail": {"service_timer": detail}}
    assert restored.restore([operation]) == [lacks]
    assert restored.notices() == [
        (
            "Service timer: afg CH1 may have a timer Beamfind can't see (the"
            f" journal couldn't be read at start: {lacks}). Use afg_output_off or"
            " bench_safe. Only a confirmed stop clears the timer."
        )
    ]
    assert restored.busy_reasons() == [
        (
            "afg CH1 may have a timer pending (the journal couldn't be read at"
            " start). Use afg_output_off or bench_safe and check that CH1 reads"
            " off."
        )
    ]

    # The clock: the start-up refusals, and a book with no clock of its own.
    boottime = (
        "Beamfind requires Linux CLOCK_BOOTTIME to count time spent in suspend"
        " for arming grants and generator timers."
    )
    assert generator_timer.BOOTTIME_REQUIRED == boottime
    custom = FakeClock()
    app = afg_app(
        tmp_path / "custom",
        unit_config,
        monotonic=custom.monotonic,
        sleep=custom.sleep,
        wall=custom.wall,
    )
    with pytest.raises(RuntimeError) as refused:
        await app.start()
    assert str(refused.value) == (
        "A generator timer needs an explicit boot clock with a custom monotonic clock."
    )
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)
    with pytest.raises(RuntimeError) as refused:
        generator_timer.suspend_counting_clock()
    assert str(refused.value) == boottime
    with pytest.raises(RuntimeError) as refused:
        generator_timer.TimerBook("afg", SERIAL, ["CH1"], tmp_path)
    assert str(refused.value) == boottime
    app = afg_app(tmp_path / "real", unit_config)
    with pytest.raises(RuntimeError) as refused:
        await app.start()
    assert str(refused.value) == boottime
    monkeypatch.undo()

    # The book the App makes for a generator, in the same words.
    clock = SleepingClock()
    app = afg_app(
        tmp_path / "app",
        unit_config,
        monotonic=clock.monotonic,
        boot=clock.boot,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    async with running(app):
        await settle(app)
        book = app.drivers["afg"].timer
        assert type(book) is generator_timer.TimerBook
        turn_on(book, "start", 600)
        at = clock_text(clock.wall() + 600)
        assert book.busy_reasons() == [
            (
                f"afg CH1's timer is pending until {at}."
                " Use afg_output_off or bench_safe and check that CH1 reads off."
            )
        ]


async def test_the_app_finds_a_timed_driver_by_its_hook(
    tmp_path, monkeypatch, unit_config
):
    monkeypatch.setattr(
        "beamfind.app.load_drivers", lambda drivers_dir: {"keithley2230": TimedSupply}
    )
    clock = SleepingClock()
    # Its timer needs a boot clock beside a custom monotonic one, as a generator's.
    unbooted = supply_app(tmp_path / "unbooted", unit_config, clock)
    with pytest.raises(RuntimeError) as refused:
        await unbooted.start()
    assert str(refused.value) == (
        "A supply timer needs an explicit boot clock with a custom monotonic clock."
    )

    app = supply_app(tmp_path, unit_config, clock, boot=clock.boot)
    driver = app.drivers["supply"]
    assert not isinstance(driver, GeneratorDriver)
    async with running(app):
        await settle(app)
        worker = app.workers["supply"]
        # Start-up asked the driver for its book, with its worker's state, and
        # runs its timer; the worker keeps turn-offs through a drain.
        book = driver.timer
        assert book is not None and book.clock == clock.boot
        assert driver.state is worker.state
        assert app._timed_units() == {"supply": book}
        assert len(app._timer_tasks) == 1
        assert worker._drain_turn_offs is True
        # Each new connection reaches its book.
        assert book.connections == worker.state.generation >= 1
        # A due timer is turned off through the hook's turn-off, which ends it.
        turn_on(book, "start", 1)
        clock.sleep(1)
        await wait_for(lambda: driver.turned_off)
        await settle(app)
        assert driver.turned_off == [("CH1", False)]
        assert book.pending_op("CH1") is None
        record = json.loads(book.path.read_text())
        assert record["ended"] == [
            {"serial": SERIAL, "channel": "CH1", "op_id": "start"}
        ]


async def test_a_driver_without_the_hook_gets_no_timer(tmp_path, unit_config):
    # The generators declare the hook; the supply, scope and meter drivers keep
    # the base's.
    kinds = (GeneratorDriver, Keithley2230, ScopeDriver, MeterDriver)
    seen = set()
    for cls in load_drivers(None).values():
        declared = inspect.getattr_static(cls, "service_timer")
        for kind in kinds:
            if issubclass(cls, kind):
                seen.add(kind)
                where = GeneratorDriver if kind is GeneratorDriver else Driver
                assert declared is vars(where)["service_timer"], cls
    assert seen == set(kinds)
    # A bench with no timed driver starts on a custom monotonic clock alone.
    clock = FakeClock()
    app = supply_app(tmp_path, unit_config, clock)
    driver = app.drivers["supply"]
    assert driver.service_timer() is None
    async with running(app):
        await settle(app)
        worker = app.workers["supply"]
        # Connected, with no book for the connection to reach, no timer loop
        # and the drain as before.
        assert worker.state.generation >= 1
        assert app._timed_units() == {}
        assert app._timer_tasks == [] and app._timer_supervisor is None
        assert worker._drain_turn_offs is False
    assert not list(tmp_path.glob("timer-ended-*.json"))
