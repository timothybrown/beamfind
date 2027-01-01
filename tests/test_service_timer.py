"""The shared service timer (``beamfind.service_timer``): the generator's timer
runs on it in the generator's own words, and the App finds a timed driver by its
hook, ``Driver.service_timer``, never by its class."""

import inspect
import json
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind import service_timer
from beamfind.app import App
from beamfind.config import BenchConfig, load_bench
from beamfind.generator.driver import GeneratorDriver
from beamfind.instruments.base import Driver
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.instruments.loader import load_drivers
from beamfind.meter.driver import MeterDriver
from beamfind.scope.driver import DigitalScope
from beamfind.scope.with_generator import GeneratorScope
from beamfind.service_timer import TimerHooks
from tests.generator.test_timer import SERIAL, clock_text, make_book, turn_on
from tests.test_generator_grants import SleepingClock, call
from tests.test_server import new_session, running, settle, sim_on, wait_for

pytestmark = pytest.mark.anyio
EXAMPLES = Path(__file__).parents[1] / "deploy" / "examples"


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


def test_a_book_refuses_a_timer_for_another_instrument(tmp_path):
    clock = FakeClock()
    book = make_book(tmp_path, clock)
    stray = service_timer.TimerPlan(
        "7654321", ("CH1",), 60, clock.monotonic() + 60, clock.wall() + 60
    )
    refusal = "names serial 7654321. This generator has serial 1234567."
    with pytest.raises(ValueError, match=refusal):
        book.begin("op-1", stray)


def test_a_stopped_timer_says_automatic_turn_off_is_unavailable(tmp_path):
    clock, notices = FakeClock(), []

    def edit(change):
        notices[:] = change(list(notices))

    book = make_book(tmp_path, clock, edit_notices=edit)
    turn_on(book, "op-1", 60)
    due = clock_text(clock.wall() + 60)
    clock.sleep(60)
    book.stopped()
    assert notices == [
        (
            "afg's service timer stopped unexpectedly. Automatic turn-off is"
            " unavailable until the service restarts. Use afg_output_off or"
            " bench_safe and check the result."
        ),
        (  # and nothing about trying again
            f"Service timer: afg CH1 was due to turn off at {due}."
            " Beamfind has not confirmed a stop it sent."
        ),
    ]
    with pytest.raises(service_timer.TimerStopped, match="afg's service timer has"):
        book.plan(["CH1"], 60)


def test_an_unsaved_end_record_says_what_a_restart_may_do(tmp_path):
    def full(path, value):
        raise OSError("disk full")

    book = make_book(tmp_path, FakeClock(), write=full)
    turn_on(book, "op-1", 60)
    assert book.verified_off("CH1", book.before_off("CH1")) is True
    assert book.write_end_record() == (
        "Beamfind confirmed the stop on afg but could not save that confirmation"
        " (disk full). After a restart it may request another stop."
    )


def test_a_slow_write_never_leaves_an_older_end_record(tmp_path):
    # CH2 is read off, and its end written, while CH1's is still on its way to the disk.
    written = []

    def slow(path, value):
        if not written:
            written.append("begun")
            book.verified_off("CH2", book.before_off("CH2"))
            assert book.write_end_record() is None
        written.append([end["channel"] for end in value["ended"]])

    book = make_book(tmp_path, FakeClock(), channels=("CH1", "CH2"), write=slow)
    turn_on(book, "op-1", 60, channels=("CH1", "CH2"))
    book.verified_off("CH1", book.before_off("CH1"))
    assert not book.notices()  # CH2's timer ends nothing but CH2
    assert book.write_end_record() is None
    assert written == ["begun", ["CH1", "CH2"], ["CH1"], ["CH1", "CH2"]]


def test_a_stop_stands_until_it_is_read_off(tmp_path):
    """A turn-on that was under way as it was asked for doesn't end it, and the timer
    leaves it alone while its own call runs. No journal has it."""
    book = make_book(tmp_path, FakeClock())
    plan = book.plan(["CH1"], 600)
    book.begin("op-1", plan)
    going = book.stop_asked(["CH1"])
    book.settle("op-1", "done")
    assert book.stopping() == ["CH1"] and not book.claim_due() and not book.notices()
    assert "goes on trying to turn off CH1" in going(["CH1"])[0] and book.notices()
    assert [claim.channel for claim in book.claim_due()] == ["CH1"]
    assert book.pending_op("CH1") == "op-1"
    assert book.verified_off("CH1", book.before_off("CH1"))
    assert book.stopping()  # until the call, or the timer's own, trusts what was read
    assert going([]) == [] and book.earliest("CH1") is None
    assert book.write_end_record() is None
    assert json.loads(book.path.read_text())["ended"][0]["op_id"] == "op-1"
    book.stop_asked(["CH1"])(["CH1"])
    # A restart would forget it, and the output would stay on.
    assert book.notices() and "still trying to turn off" in str(book.busy_reasons())
    book.stop_over("CH1")
    book.stopped()  # then nothing would go on with one
    assert book.stop_asked(["CH1"])(["CH1"]) == []


def test_an_unreadable_timer_keeps_the_instrument_busy(tmp_path):
    book = make_book(tmp_path, FakeClock())
    book.restore(None, why="can't read it")
    assert book.busy_reasons() == [
        (
            "afg CH1 may have a timer pending (the journal couldn't be read at"
            " start). Use afg_output_off or bench_safe and check that CH1 reads off."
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
    # The generators declare the hook, and the scopes with one inside; the supply,
    # scope and meter drivers keep the base's.
    kinds = (GeneratorDriver, GeneratorScope, Keithley2230, DigitalScope, MeterDriver)
    seen = set()
    for cls in load_drivers(None).values():
        declared = inspect.getattr_static(cls, "service_timer")
        for kind in kinds:
            if issubclass(cls, kind):
                seen.add(kind)
                where = kind if kind in kinds[:2] else Driver
                assert declared is vars(where)["service_timer"], cls
                break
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


@pytest.mark.parametrize(
    ("name", "tool", "args"),
    [
        ("afg", "preview_output_on", {}),
        ("load", "preview_input_on", {"mode": "cc", "setpoint": 0.1}),
        ("supply", "preview_output_on", {"channels": ["CH1"]}),
    ],
)
async def test_a_preview_proposes_the_bench_files_timer(tmp_path, name, tool, args):
    example = {"afg": "generator", "load": "load", "supply": "supply-rigol"}[name]
    [unit] = load_bench(EXAMPLES / f"{example}.toml").units.values()
    clock, proposed = SleepingClock(), []
    for n, given in enumerate(({}, {"timer_default_s": 120})):
        unit = unit.model_copy(update=given)
        app = App(
            BenchConfig(units={name: unit}, state_dir=tmp_path / str(n)),
            simulate=True,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            boot=clock.boot,
        )
        session = new_session()
        async with running(app, session):
            await settle(app)
            if name == "afg":
                await call(app, session, "afg_configure", {"amplitude": 0.5})
            elif name == "supply":
                low = {"channel": "CH1", "volts": 1.0, "amps": 0.1}
                await call(app, session, "supply_configure", low)
            else:
                app.sims["load"].set_source(5, 0.2)
                clock.sleep(2)
            shown = await call(app, session, f"{name}_{tool}", args)
        proposed.append(shown.structured_content["arguments"]["timer_s"])
    assert proposed == ["none", 120]
