"""The cover a turn-on or a live change leaves its session: the generator's
refusals read as they did before the cover became shared code."""

from types import SimpleNamespace

import pytest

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


def _context(session="token", *, generation=1, safe_epoch=0, grant_id=None):
    route = "prompt" if grant_id is None else "arming"
    return SimpleNamespace(
        authority=Authority(session, "label", route, grant_id=grant_id),
        unit=SimpleNamespace(generation=generation, safe_epoch=safe_epoch),
    )


def _arming(grant_id):
    grant = None if grant_id is None else SimpleNamespace(id=grant_id)
    return SimpleNamespace(active=lambda session: grant)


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
        "bench_safe ran since the range for CH1 was approved",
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
