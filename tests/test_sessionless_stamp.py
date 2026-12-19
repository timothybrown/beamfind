"""The sessionless stamp (Task 23): a stimulus no session sent, such as a hand-back
or a dead-man turn-off, counted as every session's own.

``App.sessionless_started`` marks such an item running and ``App.record_stimulus``
ends it and keeps its stamp, both under the reserved key ``EVERY_SESSION`` in the
App's own stimulus maps, never in the leases. Plan 2 has no sessionless item, so
these tests call the two writers directly, on a started App, and read back through
``stimulus_snapshot``.
"""

import re

import pytest
import test_server as srv
from conftest import FakeClock
from test_app_writes import finish

from beamfind.app import EVERY_SESSION, App, _session_hash

pytestmark = pytest.mark.anyio

SINCE_EVER = 0.0


@pytest.fixture
async def app(tmp_path):
    clock = FakeClock()
    built = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": srv.sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with srv.running(built):
        await srv.settle(built)
        yield built


def leases_of(app: App, unit: str) -> tuple:
    worker = app.workers[unit]
    return (
        app.leases.snapshot(),
        app.leases.lease_epoch(unit),
        app.leases.taken_back(unit),
        list(worker.state.notices),
    )


async def test_session_hash_is_64_lowercase_hex_and_never_the_reserved_key():
    for token in ["", "a", "session A", EVERY_SESSION, "x" * 1000]:
        key = _session_hash(token)
        assert re.fullmatch(r"[0-9a-f]{64}", key)
        assert key != EVERY_SESSION


async def test_sessionless_stamp_leaves_the_leases_unchanged(app):
    before = leases_of(app, "supply")
    assert before[0] == []
    app.sessionless_started("supply", label="dmm hand-back")
    assert leases_of(app, "supply") == before
    app.record_stimulus("supply", label="dmm hand-back", stimulus_wall=app.wall())
    after = leases_of(app, "supply")
    assert after == before
    assert after[0] == []  # no holder and no automatic lease
    assert after[2] is None  # no takeover
    assert not any("taken back" in n for n in after[3])


async def test_reserved_entry_is_every_sessions_own(app):
    a, b = srv.new_session("session A"), srv.new_session("session B")
    app.sessionless_started("supply", label="afg dead-man turn-off")
    for session in (a, b):
        running, last = app.stimulus_snapshot(session.token, "scope", SINCE_EVER)
        assert running == [("supply", "afg dead-man turn-off")]
        assert last is None
        assert app.running_elsewhere(session.token, "scope") == running
    app.record_stimulus("supply", label="afg dead-man turn-off", stimulus_wall=7.5)
    for session in (a, b):
        running, last = app.stimulus_snapshot(session.token, "scope", SINCE_EVER)
        assert running == []
        assert last == ("supply", 7.5, "afg dead-man turn-off")
        assert app.last_write_elsewhere(session.token, "scope", SINCE_EVER) == last


async def test_reserved_entry_excluded_on_its_own_unit(app):
    token = srv.new_session().token
    app.sessionless_started("supply", label="dmm hand-back")
    assert app.stimulus_snapshot(token, "supply", SINCE_EVER) == ([], None)
    app.record_stimulus("supply", label="dmm hand-back", stimulus_wall=7.5)
    assert app.stimulus_snapshot(token, "supply", SINCE_EVER) == ([], None)


async def test_reserved_stamp_filtered_by_since_wall(app):
    token = srv.new_session().token
    app.record_stimulus("supply", label="dmm hand-back", stimulus_wall=7.5)
    assert app.last_write_elsewhere(token, "scope", 7.5) == (
        "supply",
        7.5,
        "dmm hand-back",
    )
    assert app.last_write_elsewhere(token, "scope", 7.6) is None


async def test_record_stimulus_none_wrote_nothing(app):
    token = srv.new_session().token
    app.sessionless_started("supply", label="dmm hand-back")
    app.record_stimulus("supply", label="dmm hand-back", stimulus_wall=None)
    assert app.stimulus_snapshot(token, "scope", SINCE_EVER) == ([], None)


async def test_newest_wins_between_own_and_reserved_stamps(app):
    session = srv.new_session()
    token = session.token
    # The session's own newer stamp beats an older reserved one.
    app.record_stimulus("dmm", label="dmm hand-back", stimulus_wall=5.0)
    finish(app, token, "supply", 6.0, "supply_output_on")
    assert app.last_write_elsewhere(token, "scope", SINCE_EVER) == (
        "supply",
        6.0,
        "supply_output_on",
    )
    # And a newer reserved stamp beats the session's own older one.
    app.record_stimulus("dmm", label="dmm hand-back", stimulus_wall=8.0)
    assert app.last_write_elsewhere(token, "scope", SINCE_EVER) == (
        "dmm",
        8.0,
        "dmm hand-back",
    )
    # An older reserved stamp doesn't replace the newer one kept.
    app.record_stimulus("dmm", label="dmm hand-back", stimulus_wall=4.0)
    assert app.last_write_elsewhere(token, "scope", SINCE_EVER)[1] == 8.0


async def test_tie_goes_to_the_stamp_recorded_later(app):
    token = srv.new_session().token
    finish(app, token, "supply", 6.0, "supply_output_on")
    app.record_stimulus("dmm", label="dmm hand-back", stimulus_wall=6.0)
    assert app.last_write_elsewhere(token, "scope", SINCE_EVER)[0] == "dmm"
    finish(app, token, "supply", 6.0, "supply_output_off")
    assert app.last_write_elsewhere(token, "scope", SINCE_EVER) == (
        "supply",
        6.0,
        "supply_output_off",
    )
