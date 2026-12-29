"""Arming (Task 17; Design 9.2): a grant approved once, covering named channels within
a value envelope for at most 60 minutes, or until its session ends."""

import json
import math
import threading

import pytest
from conftest import FakeClock

from beamfind.arming import MAX_MINUTES, SUPERSEDED, Arming, Grant, Superseded
from beamfind.config import ChannelLimit
from beamfind.journal import public_id
from beamfind.words import UNTIL_SESSION_ENDS

A = "tok-a-6f1c2d"
B = "tok-b-93e0aa"
NO_GRANT = "no such grant (replaced or revoked)"


NOT_IN_GRANT = (
    "CH2 isn't in the grant, which must cover every output that the call turns on"
)


def limit(volts: float, amps: float) -> ChannelLimit:
    return ChannelLimit(volts=volts, amps=amps)


def envelope(volts: float = 5.0, amps: float = 0.5, unit: str = "supply"):
    return {unit: {"CH1": limit(volts, amps)}}


def values(volts: float, amps: float, channel: str = "CH1"):
    return {channel: limit(volts, amps)}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def arming(clock) -> Arming:
    return Arming(clock.monotonic, clock.monotonic)


def arm(arming: Arming, session: str = A, minutes: float = 30, **kwargs) -> Grant:
    since = {"since": kwargs["since"]} if "since" in kwargs else {}
    return arming.grant(
        session,
        kwargs.get("label", "bring-up"),
        kwargs.get("envelope", envelope()),
        minutes,
        kwargs.get("generations", {"supply": 1}),
        **since,
    )


def test_grant_records_what_was_approved(arming, clock):
    grant = arm(arming, minutes=30)
    assert grant.session == A
    assert grant.label == "bring-up"
    assert grant.envelope == envelope()
    assert grant.generations == {"supply": 1}
    assert grant.expires_monotonic == clock.now + 30 * 60
    assert arming.active(A) == grant
    assert arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5)) is None


# Minutes


@pytest.mark.parametrize("minutes", [60.001, 61, 240, math.inf])
def test_grant_longer_than_60_minutes_rejected(arming, minutes):
    with pytest.raises(ValueError):
        arm(arming, minutes=minutes)
    assert arming.active(A) is None
    assert arm(arming, minutes=MAX_MINUTES).expires_monotonic == 1000.0 + 3600


@pytest.mark.parametrize("minutes", [0, -0.0, -1, -math.inf, math.nan])
def test_nonpositive_minutes_rejected(arming, minutes):
    with pytest.raises(ValueError):
        arm(arming, minutes=minutes)
    assert arming.active(A) is None


@pytest.mark.parametrize("minutes", [0.5, 0.999, True, "30"])
def test_minutes_below_one_or_not_a_number_rejected(arming, minutes):
    with pytest.raises(ValueError):
        arm(arming, minutes=minutes)
    assert arming.active(A) is None


@pytest.mark.parametrize("end", ["bench_safe", "the session ends"])
def test_a_grant_until_the_session_ends_lasts_until_something_ends_it(
    arming, clock, end
):
    grant = arm(arming, minutes=UNTIL_SESSION_ENDS)
    clock.now += 24 * 3600

    def covers(timer_s):
        stated = values(5.0, 0.5)
        return arming.covers(grant.id, A, "supply", 1, stated, timer_s=timer_s)

    assert covers(60_000) is None
    assert "never allowed under an arming grant" in covers("none")
    [shown] = arming.snapshot()
    assert shown["seconds_left"] is None
    arming.revoke_all(end) if end == "bench_safe" else arming.revoke_session(A)
    assert covers(60) == NO_GRANT and arming.active(A) is None


# The envelope and generations


@pytest.mark.parametrize("bad", [{}, {"supply": {}}])
def test_empty_envelope_rejected(arming, bad):
    with pytest.raises(ValueError):
        arm(arming, envelope=bad)
    assert arming.active(A) is None


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
        {"supply": "CH1"},
        {"supply": {"CH1": None}},
    ],
)
def test_malformed_envelope_rejected(arming, bad):
    with pytest.raises(TypeError):
        arm(arming, envelope=bad)
    assert arming.active(A) is None


@pytest.mark.parametrize("field", ["volts", "amps"])
@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0])
def test_envelope_limit_that_isnt_a_magnitude_rejected(arming, field, bad):
    channel = limit(5.0, 0.5)
    setattr(channel, field, bad)  # assignment isn't validated
    with pytest.raises(ValueError):
        arm(arming, envelope={"supply": {"CH1": channel}})


@pytest.mark.parametrize(
    "generations", [{}, {"supply": 0}, {"supply": True}, {"supply": "1"}]
)
def test_each_unit_needs_a_generation_of_at_least_one(arming, generations):
    with pytest.raises(ValueError, match="supply"):
        arm(arming, generations=generations)
    assert arming.active(A) is None


def test_grant_needs_a_session(arming):
    for session in (None, ""):
        with pytest.raises(ValueError, match="session"):
            arm(arming, session=session)


def test_grant_keeps_its_own_copy(arming):
    approved = envelope(5.0, 0.5)
    generations = {"supply": 1}
    grant = arm(arming, envelope=approved, generations=generations)
    approved["supply"]["CH1"].volts = 30.0
    approved["supply"]["CH2"] = limit(30.0, 5.0)
    generations["supply"] = 7
    grant.envelope["supply"]["CH1"].volts = 30.0
    grant.generations["supply"] = 7
    active = arming.active(A)
    active.envelope["supply"]["CH1"].amps = 5.0
    assert arming.covers(grant.id, A, "supply", 1, values(6.0, 0.5)) == (
        "CH1 6.0 V is above the grant's 5.0 V"
    )
    assert arming.covers(grant.id, A, "supply", 1, values(5.0, 0.6)) == (
        "CH1 0.6 A is above the grant's 0.5 A"
    )
    assert arming.covers(grant.id, A, "supply", 1, values(1.0, 0.1, "CH2")) == (
        NOT_IN_GRANT
    )
    assert arming.active(A).envelope == envelope(5.0, 0.5)


# covers


def test_expired_grant_not_covered(arming, clock):
    grant = arm(arming, minutes=30)
    clock.now = 1000.0 + 30 * 60 - 1
    assert arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5)) is None
    clock.now = 1000.0 + 30 * 60
    assert (
        arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5)) == "the grant expired"
    )
    assert arming.active(A) is None
    assert arming.snapshot() == []


def test_an_armed_timer_cannot_outlive_its_grant(arming, clock):
    """Ruling R76 (D2(a)): an armed call's timer_s is at most the seconds its grant
    has left when the commit asks; a timer of None (a call with no timer) isn't
    checked here."""
    grant = arm(arming, minutes=10)
    clock.now += 9 * 60  # 60 s left
    assert arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5), timer_s=60) is None
    reason = arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5), timer_s=61)
    assert reason is not None
    assert "timer_s, 61 s, would outlive the grant" in reason
    assert "60 s left" in reason
    clock.now += 0.5  # 59.5 s left
    reason = arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5), timer_s=60)
    assert reason is not None and "59.5 s left" in reason
    assert arming.covers(grant.id, A, "supply", 1, values(5.0, 0.5)) is None
    # The values are still checked first: a refusal names what's wrong with them.
    reason = arming.covers(grant.id, A, "supply", 1, values(6.0, 0.5), timer_s=1)
    assert reason is not None and "above the grant's" in reason
    assert arming.active(A) is not None  # a refused timer ends nothing


def test_each_channel_is_checked_against_its_own_limits(arming):
    grant = arm(
        arming,
        envelope={"supply": {"CH1": limit(5.0, 0.5), "CH2": limit(12.0, 1.0)}},
    )

    def check(stated: dict) -> str | None:
        return arming.covers(grant.id, A, "supply", 1, stated)

    assert check(values(6.0, 0.1, "CH2")) is None
    assert check(values(6.0, 0.1, "CH1")) == "CH1 6.0 V is above the grant's 5.0 V"
    assert check(values(1.0, 0.8, "CH2")) is None
    assert check(values(1.0, 0.8, "CH1")) == "CH1 0.8 A is above the grant's 0.5 A"
    assert check(values(13.0, 0.1, "CH2")) == "CH2 13.0 V is above the grant's 12.0 V"
    assert check(values(1.0, 1.5, "CH2")) == "CH2 1.5 A is above the grant's 1.0 A"
    assert check(values(5.0, 0.5, "CH1") | values(12.0, 1.0, "CH2")) is None
    assert check(values(5.0, 0.5, "CH1") | values(12.0, 1.1, "CH2")) == (
        "CH2 1.1 A is above the grant's 1.0 A"
    )


@pytest.mark.parametrize("narrow_first", [True, False])
def test_each_unit_is_checked_against_its_own_limits(arming, narrow_first):
    narrow = {"supply": {"CH1": limit(5.0, 0.5)}}
    wide = {"load": {"CH1": limit(12.0, 1.0)}}
    approved = narrow | wide if narrow_first else wide | narrow
    grant = arm(arming, envelope=approved, generations={"supply": 1, "load": 3})

    def check(unit: str, generation: int, stated: dict) -> str | None:
        return arming.covers(grant.id, A, unit, generation, stated)

    assert check("load", 3, values(6.0, 0.8)) is None
    assert check("supply", 1, values(6.0, 0.1)) == (
        "CH1 6.0 V is above the grant's 5.0 V"
    )
    assert check("supply", 1, values(1.0, 0.8)) == (
        "CH1 0.8 A is above the grant's 0.5 A"
    )
    assert check("load", 3, values(13.0, 0.1)) == (
        "CH1 13.0 V is above the grant's 12.0 V"
    )
    assert check("load", 3, values(1.0, 1.5)) == "CH1 1.5 A is above the grant's 1.0 A"


@pytest.mark.parametrize("field", ["volts", "amps"])
@pytest.mark.parametrize("digits", [400, 5000])  # 5000: past repr's digit limit
def test_a_huge_value_is_not_a_finite_magnitude(arming, field, digits):
    huge = 10**digits
    grant = arm(arming)
    stated = limit(1.0, 0.1)
    setattr(stated, field, huge)
    reason = arming.covers(grant.id, A, "supply", 1, {"CH1": stated})
    assert reason is not None and "isn't a finite magnitude" in reason
    assert len(reason) < 200
    approved = limit(5.0, 0.5)
    setattr(approved, field, huge)
    with pytest.raises(ValueError, match="finite magnitude"):
        arm(arming, envelope={"supply": {"CH1": approved}})


def test_a_value_missing_a_field_is_not_covered(arming):
    grant = arm(arming)
    partial = ChannelLimit.model_construct(volts=1.0)  # no amps
    reason = arming.covers(grant.id, A, "supply", 1, {"CH1": partial})
    assert reason is not None and "CH1" in reason
    with pytest.raises(ValueError, match="finite magnitude"):
        arm(arming, envelope={"supply": {"CH1": partial}})


def test_value_outside_envelope_not_covered(arming):
    grant = arm(arming)

    def check(unit: str, stated: dict) -> str | None:
        return arming.covers(grant.id, A, unit, 1, stated)

    assert check("supply", values(5.0, 0.5)) is None  # the limits themselves
    assert check("supply", values(0.0, 0.0)) is None
    assert check("supply", values(6.0, 0.1)) == "CH1 6.0 V is above the grant's 5.0 V"
    assert check("supply", values(5.0004, 0.1)) == (
        "CH1 5.0004 V is above the grant's 5.0 V"
    )
    assert check("supply", values(5.0, 0.6)) == "CH1 0.6 A is above the grant's 0.5 A"
    assert check("supply", values(1.0, 0.1, "CH2")) == NOT_IN_GRANT
    assert check("supply", values(1.0, 0.1) | values(1.0, 0.1, "CH2")) == (NOT_IN_GRANT)
    assert check("afg", values(1.0, 0.1)) == "afg isn't in the grant"


@pytest.mark.parametrize("field", ["volts", "amps"])
@pytest.mark.parametrize("bad", [math.nan, math.inf, -0.5])
def test_values_that_arent_magnitudes_not_covered(arming, field, bad):
    grant = arm(arming)
    stated = limit(1.0, 0.1)
    setattr(stated, field, bad)
    reason = arming.covers(grant.id, A, "supply", 1, {"CH1": stated})
    assert reason is not None and "CH1" in reason


def test_no_values_or_wrong_values_not_covered(arming):
    grant = arm(arming)
    assert arming.covers(grant.id, A, "supply", 1, {}) is not None
    reason = arming.covers(grant.id, A, "supply", 1, {"CH1": {"volts": 1, "amps": 0}})
    assert reason is not None and "CH1" in reason


def test_other_session_not_covered(arming):
    grant = arm(arming, session=A)
    assert arming.covers(grant.id, B, "supply", 1, values(5.0, 0.5)) == (
        "another session's grant"
    )
    assert arming.active(B) is None


def test_unknown_grant_not_covered(arming):
    arm(arming)
    assert arming.covers("nonsense", A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.covers(None, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT


def test_replaced_grant_not_covered(arming):
    first = arm(arming, envelope=envelope(5.0, 0.5))
    other = arm(arming, session=B)
    second = arm(arming, envelope=envelope(3.0, 0.5))
    assert second.id != first.id
    assert arming.covers(first.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.covers(second.id, A, "supply", 1, values(5.0, 0.1)) == (
        "CH1 5.0 V is above the grant's 3.0 V"
    )
    assert arming.active(A).id == second.id
    assert arming.covers(other.id, B, "supply", 1, values(5.0, 0.5)) is None


@pytest.mark.parametrize(
    ("refused", "error"),
    [
        ({"minutes": 61}, ValueError),
        ({"minutes": math.nan}, ValueError),
        ({"envelope": {}}, ValueError),
        ({"envelope": {"supply": {}}}, ValueError),
        ({"generations": {"supply": 0}}, ValueError),
        ({"envelope": [], "minutes": 30}, TypeError),
        ({"label": None}, TypeError),
    ],
)
def test_refused_replacement_ends_the_earlier_grant(arming, refused, error):
    first = arm(arming)
    theirs = arm(arming, session=B)
    with pytest.raises(error):
        arm(arming, **refused)
    assert arming.covers(first.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.active(A) is None
    assert arming.covers(theirs.id, B, "supply", 1, values(1.0, 0.1)) is None


def test_replacement_refused_for_a_reconnection_ends_the_earlier_grant(arming):
    first = arm(arming, envelope=envelope(unit="afg"), generations={"afg": 1})
    arming.revoke_unit("supply", generation=3)  # leaves the afg grant
    with pytest.raises(ValueError, match="reconnected"):
        arm(arming, generations={"supply": 2})
    assert arming.covers(first.id, A, "afg", 1, values(1.0, 0.1)) == NO_GRANT


def test_a_grant_without_a_session_ends_nothing(arming):
    first = arm(arming)
    with pytest.raises(ValueError, match="session"):
        arm(arming, session="")
    assert arming.covers(first.id, A, "supply", 1, values(1.0, 0.1)) is None


def test_new_generation_not_covered(arming):
    grant = arm(
        arming,
        envelope=envelope() | envelope(unit="load"),
        generations={"supply": 1, "load": 4},
    )
    assert arming.covers(grant.id, A, "supply", 2, values(1.0, 0.1)) == (
        "supply reconnected since the grant"
    )
    # A new generation for a covered unit ends the whole grant.
    assert arming.covers(grant.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.covers(grant.id, A, "load", 4, values(1.0, 0.1)) == NO_GRANT
    assert arming.active(A) is None


# Revocation


def test_revoke_unit(arming):
    supply = arm(arming, session=A)
    afg = arm(arming, session=B, envelope=envelope(unit="afg"), generations={"afg": 2})
    arming.revoke_unit("supply")
    assert arming.covers(supply.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.active(A) is None
    assert arming.covers(afg.id, B, "afg", 2, values(1.0, 0.1)) is None


def test_revoke_unit_ends_a_grant_covering_several_units(arming):
    grant = arm(
        arming,
        envelope=envelope() | envelope(unit="afg"),
        generations={"supply": 1, "afg": 1},
    )
    arming.revoke_unit("afg")
    assert arming.covers(grant.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT


def test_grant_on_a_generation_already_replaced_rejected(arming):
    arming.revoke_unit("supply", generation=3)  # connection 3 opened
    with pytest.raises(ValueError, match="supply reconnected"):
        arm(arming, generations={"supply": 2})
    assert arming.active(A) is None
    grant = arm(arming, generations={"supply": 3})
    assert arming.covers(grant.id, A, "supply", 3, values(1.0, 0.1)) is None


def test_revoke_all(arming):
    first = arm(arming, session=A)
    second = arm(arming, session=B)
    arming.revoke_all("bench_safe")
    assert arming.covers(first.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.covers(second.id, B, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.snapshot() == []


def test_revoke_session(arming):
    mine = arm(arming, session=A)
    theirs = arm(arming, session=B)
    arming.revoke_session(A)
    arming.revoke_session("tok-never-seen")
    assert arming.covers(mine.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.covers(theirs.id, B, "supply", 1, values(1.0, 0.1)) is None


# Revocation while arming (Task 19 review round 1, ruling R46): bench_arm reads the
# epochs as it starts and grants only if nothing ended grants since.


def test_a_grant_asked_for_before_bench_safe_is_refused(arming):
    since = arming.epochs(A)
    theirs = arm(arming, session=B)
    arming.revoke_all("bench_safe")
    with pytest.raises(Superseded) as refused:
        arm(arming, since=since)
    assert str(refused.value) == SUPERSEDED
    assert isinstance(refused.value, ValueError)  # bench_arm's Refused
    assert refused.value.taken_back is False  # a newer bench_arm's grant may stand
    assert arming.active(A) is None
    assert arming.covers(theirs.id, B, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.snapshot() == []


def test_a_grant_asked_for_before_its_session_ended_is_refused(arming):
    """The bridge's goodbye (revoke_session) while bench_arm identifies its units,
    with no grant yet to end."""
    since = arming.epochs(A)
    arming.revoke_session(A)
    with pytest.raises(Superseded):
        arm(arming, since=since)
    assert arming.active(A) is None


def test_an_older_request_never_replaces_a_newer_grant(arming):
    """Two bench_arm calls from one session: each ends the earlier grant as it starts
    (revoke_session), then reads the epochs. The newer, narrowing one is granted
    first; the older, wider one is refused, and ends nothing (ruling R41: the user
    approved narrowing)."""
    arming.revoke_session(A)
    older = arming.epochs(A)
    arming.revoke_session(A)
    newer = arming.epochs(A)
    narrow = arm(arming, envelope=envelope(1.0, 0.1), since=newer)
    with pytest.raises(Superseded):
        arm(arming, envelope=envelope(5.0, 0.5), since=older)
    assert arming.active(A).id == narrow.id
    assert arming.covers(narrow.id, A, "supply", 1, values(1.0, 0.1)) is None


def test_a_new_grant_counts_as_a_change_for_an_older_request(arming):
    since = arming.epochs(A)
    first = arm(arming)
    with pytest.raises(Superseded):
        arm(arming, since=since)
    assert arming.active(A).id == first.id


def test_revoke_unit_changes_each_ended_grants_session(arming):
    mine = arm(arming, session=A)
    theirs = arm(
        arming, session=B, envelope=envelope(unit="afg"), generations={"afg": 2}
    )
    since_a, since_b = arming.epochs(A), arming.epochs(B)
    arming.revoke_unit("supply")
    with pytest.raises(Superseded):
        arm(arming, since=since_a)
    assert arming.covers(mine.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    # B's grant didn't cover the supply: its request still goes through.
    again = arm(
        arming,
        session=B,
        envelope=envelope(unit="afg"),
        generations={"afg": 2},
        since=since_b,
    )
    assert arming.covers(theirs.id, B, "afg", 2, values(1.0, 0.1)) == NO_GRANT
    assert arming.active(B).id == again.id


def test_another_sessions_changes_dont_refuse_a_request(arming):
    since = arming.epochs(A)
    arm(arming, session=B)
    arming.revoke_session(B)
    grant = arm(arming, since=since)
    assert arming.active(A).id == grant.id


# A takeover while arming (backlog 1; final review F9, Task 32 M3): each unit has a
# takeover epoch, which on_taken_back moves (revoke_unit's taken_back). It never
# moves back, so a reclaim before the grant doesn't let the request through.


def test_a_takeover_while_arming_refuses_the_grant(arming):
    """No grant existed for the takeover to end, and the unit may be reclaimed by
    the time the grant is made: the epoch the request read refuses it."""
    since = arming.epochs(A)
    arming.revoke_unit("supply", reason="the user took the panel back", taken_back=True)
    with pytest.raises(Superseded) as refused:
        arm(arming, since=since)
    reason = str(refused.value)
    assert "the user took supply's panel back while arming" in reason, reason
    assert "nothing was granted" in reason
    assert isinstance(refused.value, ValueError)  # bench_arm's Refused
    # Only with the global and session epochs unmoved: no newer bench_arm stands,
    # so bench_arm can say its own revoke ended the earlier grant (backlog 1's
    # review, Opus Minor 2).
    assert refused.value.taken_back is True
    assert arming.active(A) is None and arming.snapshot() == []
    # A request begun after the takeover (and its reclaim) goes through.
    grant = arm(arming, since=arming.epochs(A))
    assert arming.active(A).id == grant.id


def test_a_takeover_refuses_a_grant_covering_it_among_others(arming):
    both = {
        "supply": {"CH1": limit(5.0, 0.5)},
        "afg": {"CH1": limit(5.0, 0.5)},
    }
    generations = {"supply": 1, "afg": 1}
    since = arming.epochs(A)
    arming.revoke_unit("afg", taken_back=True)
    with pytest.raises(Superseded, match="afg's panel"):
        arm(arming, envelope=both, generations=generations, since=since)
    assert arming.active(A) is None


def test_a_takeover_of_another_unit_or_a_reconnection_doesnt_refuse(arming):
    """Only a takeover of a unit the envelope names refuses; a new connection
    generation moves no takeover epoch (its own check refuses an older one)."""
    since = arming.epochs(A)
    arming.revoke_unit("afg", taken_back=True)
    arming.revoke_unit("supply", generation=1)
    grant = arm(arming, since=since)
    assert arming.active(A).id == grant.id


def test_a_takeover_after_the_grant_ends_it(arming):
    since = arming.epochs(A)
    grant = arm(arming, since=since)
    arming.revoke_unit("supply", taken_back=True)
    assert arming.covers(grant.id, A, "supply", 1, values(1.0, 0.1)) == NO_GRANT
    assert arming.active(A) is None


def test_a_lost_unit_ends_its_grants_and_the_requests_for_one(arming):
    """A request may have recorded the connection that was lost. One begun after the
    loss goes through."""
    grant = arm(arming)
    since = arming.epochs(B)
    arming.revoke_unit("supply", lost=True, why="the supply couldn't be reached")
    # A call already running under the grant is told why, too.
    why = arming.covers(grant.id, A, "supply", 1, values(1.0, 0.1))
    assert "the approval ended because the supply couldn't be reached" in why
    with pytest.raises(Superseded, match="while arming, the supply couldn't be"):
        arm(arming, session=B, since=since)
    assert arming.snapshot() == []
    again = arm(arming, session=B, since=arming.epochs(B))
    assert arming.active(B).id == again.id


# What is shown


def test_snapshot_has_no_token(arming, clock):
    token = "secret-token-5d2c90b1"
    grant = arm(arming, session=token, minutes=10)
    clock.now += 90
    [entry] = arming.snapshot()
    assert entry == {
        "id": grant.id,
        "session_id": public_id(token),
        "label": "bring-up",
        "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
        "seconds_left": 600 - 90,
    }
    assert token not in json.dumps(arming.snapshot())
    assert token not in repr(grant) and token not in repr(arming.active(token))


def test_calls_from_threads(arming):
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def run(i: int) -> None:
        me = f"tok-thread-{i}"
        try:
            barrier.wait()
            for _ in range(200):
                grant = arm(arming, session=me)
                assert arming.covers(grant.id, me, "supply", 1, values(1.0, 0.1)) in (
                    None,
                    NO_GRANT,  # another thread's revoke_unit
                )
                arming.active(me)
                arming.snapshot()
                if i == 0:
                    arming.revoke_unit("supply")
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(arming.snapshot()) <= 8
