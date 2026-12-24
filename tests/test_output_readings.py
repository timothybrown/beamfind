"""What the output classes keep of each output's last reading
(``beamfind.output.readings``), on an instrument whose outputs are read apart."""

import copy
from types import SimpleNamespace

from beamfind.output import readings
from beamfind.workers import UnitState


def test_a_reading_that_is_not_on_or_off_is_unknown_everywhere():
    state = UnitState("dual")
    odd = {"CH1": "OFF", "CH2": "1"}
    unknown = dict.fromkeys(odd, "unknown")
    readings.store(state, odd, odd, None, 1.0)
    shown = state.snapshot["channels"]
    assert {name: entry["live"] for name, entry in shown.items()} == unknown
    assert readings.not_idle(state, odd, trust_off=True) == unknown
    assert readings.not_off(odd) == [
        f"{name} reads unknown (not read off)" for name in odd
    ]


def test_reading_one_output_leaves_another_and_what_a_reader_holds_as_they_were():
    both = ["CH1", "CH2"]
    state = UnitState("dual")
    state.turned_on_by = {"CH2": "op-1"}
    readings.store(state, both, {"CH1": "off", "CH2": "on"}, None, 1.0)
    held = state.snapshot, state.turned_on_by
    as_read = copy.deepcopy(held)

    state.read_outputs({"CH1": "on"})  # its turn-on has begun, so it may be on
    readings.store(state, both, {"CH2": "off"}, None, 2.0)
    assert state.read_off == {"CH2"}  # CH1's reading of off is an old one
    assert readings.not_idle(state, both, trust_off=True) == {}
    assert state.turned_on_by == {}
    assert held == as_read

    held = state.snapshot
    as_read = copy.deepcopy(held)
    readings.refresh_timers(state, SimpleNamespace(pending_op=lambda name: "op-2"))
    assert state.snapshot != held == as_read
