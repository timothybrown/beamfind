"""The shared service timer (``beamfind.service_timer``): the generator's timer
runs on it in the generator's own words."""

import json
import time

import pytest
from conftest import FakeClock

from beamfind import service_timer
from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.generator import driver as generator_driver
from beamfind.generator import timer as generator_timer
from beamfind.journal import Journal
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
from tests.test_server import running, settle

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
