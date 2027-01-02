"""What every approved change does around its writes (``beamfind.output.approved``), on
an instrument with two outputs that go live together."""

from types import SimpleNamespace

import pytest
from conftest import FakeClock

from beamfind.config import ChannelLimit
from beamfind.output.approved import ApprovedChange
from beamfind.service_timer import TimerBook

BOTH = ["CH1", "CH2"]
VALUES = dict.fromkeys(BOTH, ChannelLimit(volts=5.0, amps=1.0))


class Call:
    """What an approved change uses of its call's context."""

    unsent = False
    unit = SimpleNamespace(rewired=0)

    def __init__(self):
        self.commits = []
        self.outcome = "done"  # the worker's, for a call that says nothing

    def commit(self, effect, detail, values, *, timer_s):
        self.commits.append((detail, values))
        return "op-1"

    def set_outcome(self, status, detail):
        self.outcome = status


@pytest.fixture
def book(tmp_path):
    clock = FakeClock()
    return TimerBook(
        "dual",
        "1234567",
        BOTH,
        tmp_path,
        instrument="supply",
        off_tool="dual_output_off",
        clock=clock.monotonic,
        wall=clock.wall,
    )


@pytest.mark.parametrize(
    "raised,unsent,status",
    [
        (None, False, "done"),
        (KeyboardInterrupt(), False, "unknown"),
        (RuntimeError("the link was lost"), False, "unknown"),
        (RuntimeError("a stop ran first"), True, "failed"),
    ],
    ids=["done", "interrupted", "lost", "unsent"],
)
def test_a_change_settles_its_timer_once_as_the_worker_journals_it(
    book, raised, unsent, status
):
    settled, settle = [], book.settle
    book.settle = lambda op_id, how: settled.append((op_id, how)) or settle(op_id, how)
    call = Call()
    call.unsent = unsent
    try:
        with ApprovedChange(call, book) as change:
            change.commit(book.plan(BOTH, 60), {}, VALUES)
            change.outcome("done", {})
            if raised:
                raise raised
    except (KeyboardInterrupt, RuntimeError) as error:
        assert error is raised
    assert settled == [("op-1", status)]


def test_an_output_that_goes_live_unnamed_is_never_left_out_of_the_commit(book):
    # The call named CH1, and CH2 goes live with it.
    call, plan = Call(), book.plan(BOTH, 60)
    with pytest.raises(ValueError, match="CH2"), ApprovedChange(call, book) as change:
        change.commit(plan, {"channels": ["CH1"]}, {"CH1": VALUES["CH1"]})
    assert call.commits == [] and not any(map(book.obligations, BOTH))

    with ApprovedChange(call, book) as change:
        change.commit(plan, {"channels": ["CH1"]}, VALUES)
        assert [book.pending_op(name) for name in BOTH] == ["op-1", "op-1"]
    [(detail, values)] = call.commits
    assert detail["service_timer"]["channels"] == BOTH and values == VALUES
    # It gave no outcome: neither the timer nor the journal takes it for done.
    assert call.outcome == "unknown"
