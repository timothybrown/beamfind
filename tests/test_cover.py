"""The cover a turn-on or a live change leaves its session (``beamfind.cover``):
the shared book judges it in its class's words, and the generator's refusals
read as they did before the cover became shared code."""

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from beamfind.cover import CoverBook, CoverReasons
from beamfind.generator.levels import Levels
from beamfind.generator.live import Cover
from beamfind.instruments.base import ToolError
from beamfind.workers import Authority
from tests.generator.test_generator_driver import ExampleFamily

ENVELOPE = Levels(-0.5, 0.5)


def _cover(**fields) -> Cover:
    return Cover(
        **{
            "channel": "CH1",
            "session": "token",
            "op_id": "op-1",
            "generation": 1,
            "safe_epoch": 0,
            "deadline": None,
            "envelope": ENVELOPE,
            "grant_id": None,
        }
        | fields
    )


def _context(session="token", *, generation=1, safe_epoch=0, grant_id=None, rewired=0):
    route = "prompt" if grant_id is None else "arming"
    return SimpleNamespace(
        authority=Authority(session, "label", route, grant_id=grant_id),
        unit=SimpleNamespace(
            generation=generation, safe_epoch=safe_epoch, rewired=rewired
        ),
    )


def _arming(grant_id):
    grant = None if grant_id is None else SimpleNamespace(id=grant_id)
    return SimpleNamespace(active=lambda session: grant)


# The shared book, in words and with an envelope that are the tests' own: it
# takes both from the instrument's class.
@dataclass(frozen=True)
class Bounds:
    volts: float
    amps: float


BOUNDS = Bounds(volts=6.0, amps=0.25)
REASONS = CoverReasons(
    missing="{channel} has no cover",
    other_session="{channel}'s cover is another session's",
    reconnected="{name} reconnected since {channel}'s cover",
    stopped="a stop ran since {channel}'s cover",
    deadline="{channel}'s deadline passed",
    grant_ended="{channel}'s grant ended",
)


def _at(now):
    return lambda: now


def _unread():
    raise AssertionError("the clock is read only to judge a deadline")


def test_a_cover_is_usable_only_by_its_session_on_its_connection():
    book = CoverBook[Bounds](REASONS)
    cover = book.covers["CH1"] = _cover(envelope=BOUNDS)

    def usable(ctx, channel="CH1"):
        return book.usable(ctx, channel, None, name="sink", clock=_unread)

    # Its session's token, whichever of that session's connections it calls on.
    assert usable(_context()) == (cover, "")
    assert usable(_context()) == (cover, "")
    assert usable(_context(), "CH2") == (None, "CH2 has no cover")
    # Another session may not use it, even on a new connection to the
    # instrument: the cover stands for its own session until judged for it.
    for ctx in (_context("other"), _context("other", generation=2)):
        assert usable(ctx) == (None, "CH1's cover is another session's")
        assert book.covers == {"CH1": cover}
    assert usable(_context()) == (cover, "")
    # A new connection to the instrument ends it, for every session.
    assert usable(_context(generation=2)) == (
        None,
        "sink reconnected since CH1's cover",
    )
    assert book.covers == {}
    assert usable(_context()) == (None, "CH1 has no cover")


# Each condition that ends a cover: what the cover holds, the caller's context
# (None when the class ends the cover itself, as a reading that isn't on or a
# turn-off does), the clock (None for none), the grant active for the session,
# and the reason. Where several hold, the first in the book's order gives it.
ENDINGS = {
    "ended by the class": ({}, None, _unread, None, "CH1 has no cover"),
    "reconnect": (
        {},
        {"generation": 2},
        _unread,
        None,
        "sink reconnected since CH1's cover",
    ),
    "bench_safe": (
        {},
        {"safe_epoch": 1},
        _unread,
        None,
        "a stop ran since CH1's cover",
    ),
    "deadline": ({"deadline": 100.0}, {}, _at(100.0), None, "CH1's deadline passed"),
    "no clock": ({"deadline": 100.0}, {}, None, None, "CH1's deadline passed"),
    "grant ended": (
        {"grant_id": "g1"},
        {"grant_id": "g1"},
        _unread,
        None,
        "CH1's grant ended",
    ),
    "grant replaced": (
        {"grant_id": "g1"},
        {"grant_id": "g1"},
        _unread,
        "g2",
        "CH1's grant ended",
    ),
    "reconnect before bench_safe": (
        {},
        {"generation": 2, "safe_epoch": 1},
        _unread,
        None,
        "sink reconnected since CH1's cover",
    ),
    "bench_safe before the deadline": (
        {"deadline": 100.0},
        {"safe_epoch": 1},
        _unread,
        None,
        "a stop ran since CH1's cover",
    ),
    "a changed wiring note": ({}, {"rewired": 1}, _unread, None, "CH1 has no cover"),
    "the deadline before the grant": (
        {"deadline": 100.0, "grant_id": "g1"},
        {"grant_id": "g1"},
        _at(100.0),
        None,
        "CH1's deadline passed",
    ),
}


@pytest.mark.parametrize(
    ("held", "context", "clock", "grant", "reason"),
    ENDINGS.values(),
    ids=ENDINGS.keys(),
)
def test_each_ending_condition_ends_it_with_its_reason(
    held, context, clock, grant, reason
):
    book = CoverBook[Bounds](REASONS)
    book.covers["CH1"] = _cover(envelope=BOUNDS, **held)
    other = book.covers["CH2"] = _cover(channel="CH2", envelope=BOUNDS)
    if context is None:
        book.end(["CH1"])
        context = {}
    ctx, arming = _context(**context), _arming(grant)
    assert book.usable(ctx, "CH1", arming, name="sink", clock=clock) == (None, reason)
    # Ended for every session; the other channel's cover stands.
    assert book.covers == {"CH2": other}
    assert book.usable(_context(), "CH1", arming, name="sink", clock=_at(0.0)) == (
        None,
        "CH1 has no cover",
    )
    assert book.usable(_context(), "CH2", None, name="sink", clock=_unread) == (
        other,
        "",
    )
    book.end()
    assert book.covers == {}


# Each way the generator's cover can't be used: the cover it holds (None for
# none), the caller's context, the service timer's clock (None for no timer),
# the grant active for the session, and the reason, as it reads today.
GENERATOR_REASONS = {
    "none": (
        None,
        {},
        None,
        None,
        "this session has no current approval to change CH1 while it is on",
    ),
    "another session": (
        {},
        {"session": "other"},
        None,
        None,
        "the approval for CH1 belongs to another session",
    ),
    "reconnect": (
        {},
        {"generation": 2},
        None,
        None,
        "wave reconnected since the range for CH1 was approved",
    ),
    "bench_safe": (
        {},
        {"safe_epoch": 1},
        None,
        None,
        "a stop ran since the range for CH1 was approved",
    ),
    "deadline": (
        {"deadline": 100.0},
        {},
        100.0,
        None,
        "CH1's timer deadline has passed",
    ),
    "no timer": (
        {"deadline": 100.0},
        {},
        None,
        None,
        "CH1's timer deadline has passed",
    ),
    "grant ended": (
        {"grant_id": "g1"},
        {"grant_id": "g1"},
        None,
        None,
        "the grant that authorized changes to CH1 has ended",
    ),
    "grant replaced": (
        {"grant_id": "g1"},
        {"grant_id": "g1"},
        None,
        "g2",
        "the grant that authorized changes to CH1 has ended",
    ),
}


@pytest.mark.parametrize(
    ("held", "context", "now", "grant", "reason"),
    GENERATOR_REASONS.values(),
    ids=GENERATOR_REASONS.keys(),
)
def test_the_generators_refusal_texts_are_unchanged(
    unit_config, held, context, now, grant, reason
):
    policy = {"low": -1, "high": 1, "load": "high_z"}
    driver = ExampleFamily(
        unit_config(name="wave", driver="wave", limits={"CH1": policy}, wiring={})
    )
    if now is not None:
        driver.timer = SimpleNamespace(clock=lambda: now)
    if held is not None:
        driver._covers()["CH1"] = _cover(**held)
    ctx, arming = _context(**context), _arming(grant)
    assert driver._usable_cover(ctx, "CH1", arming) == (None, reason)
    if held is not None:
        driver._covers()["CH1"] = _cover(**held)
    with pytest.raises(ToolError) as refused:
        driver._require_cover(ctx, "CH1", "on", arming)
    assert refused.value.what == f"CH1 is on and {reason}."
    assert refused.value.unit == "wave"
    assert refused.value.next_step == (
        "Preview a change with wave_preview_set_live, then use wave_set_live for"
        " approval. Otherwise use wave_output_off."
    )
    # The same cover, still standing, is the caller's to use.
    usable = _cover(**(held or {}) | {"generation": 1, "safe_epoch": 0})
    driver._covers()["CH1"] = usable
    driver.timer = SimpleNamespace(clock=lambda: 99.0)
    ctx = _context(grant_id=usable.grant_id)
    assert driver._usable_cover(ctx, "CH1", _arming(usable.grant_id)) == (usable, "")
