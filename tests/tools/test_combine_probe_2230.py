"""Session A's script against the simulated 2230: that it runs through, that it sends
OUTPUT ON only after the person at the bench types yes, that every combine and
enable goes out with the master read off, and that it ends with the outputs off."""

import pytest
from conftest import FakeClock

from beamfind.sim.keithley2230 import Sim2230
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from tools import combine_probe_2230 as combine
from tools import probe_2230 as probe

USB_SERIAL = "usb-1234567"
CAPS = {"interrupt_in": True}
COMBINE_WIRES = set(combine.COMBINE.values())


def run(*, answer: str = "yes", setup=None, at_prompt=None, sleep=None, **kwargs):
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic, loads={"CH1": 20.0})
    if setup is not None:
        setup(sim)
    transport = UsbtmcTransport(
        lambda: SimKernelPort(sim, clock=clock.monotonic, sleep=clock.sleep),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    transport.open()
    prompts: list[str] = []

    def confirm(text: str) -> bool:
        prompts.append(text)
        if at_prompt is not None:
            at_prompt(sim)
        return answer == "yes"

    report = combine.run_combine_probe(
        transport,
        CAPS,
        lambda record: None,
        identity=probe.Identity(USB_SERIAL, sim.serial),
        confirm=confirm,
        clock=clock.monotonic,
        sleep=clock.sleep if sleep is None else (lambda s: sleep(sim, clock, s)),
        **kwargs,
    )
    return report, sim, prompts


def writes(sim: Sim2230) -> list[str]:
    return [w for w in sim.received if "?" not in w]


def test_it_runs_through_and_ends_off_and_independent():
    report, sim, prompts = run()
    assert report["complete"], report["stopped"]
    assert [w for w in sim.received if w in COMBINE_WIRES][:4] == [
        combine.COMBINE[m] for m in ("SERIES", "NONE", "PARALLEL", "NONE")
    ]
    assert len(prompts) == 1 and combine.STOP_ACTION in prompts[0]
    assert writes(sim).count("OUTPUT ON") == 1
    assert not sim.master
    assert sim.combine == "NONE"
    assert not sim.remote
    assert report["live"]["outcome"]


def test_no_output_on_without_yes():
    report, sim, _ = run(answer="no")
    assert report["complete"], report["stopped"]
    assert "OUTPUT ON" not in sim.received
    assert report["live"]["outcome"].startswith("not started")


def test_skip_live_sends_no_output_on_and_asks_nothing():
    report, sim, prompts = run(live=False)
    assert report["complete"], report["stopped"]
    assert "OUTPUT ON" not in sim.received
    assert prompts == []


def test_it_refuses_to_start_combined():
    report, sim, _ = run(setup=lambda sim: sim.panel_combine("SERIES"))
    assert not report["complete"]
    assert "independent" in report["stopped"]
    assert not COMBINE_WIRES & set(sim.received)


def test_combines_and_enables_go_out_with_the_master_read_off():
    """Before each combine or enable 1, the last OUTPUT? since the previous write
    read 0: no write but a selection comes between that read and the send."""
    _, sim, _ = run(live=False)
    received = sim.received
    for i, wire in enumerate(received):
        if wire in COMBINE_WIRES or wire == "OUTPUT:ENABLE 1":
            before = received[:i]
            last_read = max(j for j, w in enumerate(before) if w == "OUTPUT?")
            between = [w for w in before[last_read + 1 :] if "?" not in w]
            assert all(w.startswith("INSTRUMENT:SELECT") for w in between), (
                wire,
                between,
            )


@pytest.mark.parametrize("end_series, mode", [(False, "NONE"), (True, "SERIES")])
def test_it_ends_in_the_mode_asked(end_series, mode):
    report, sim, _ = run(live=False, end_mode="SERIES" if end_series else "NONE")
    assert report["complete"], report["stopped"]
    assert sim.combine == mode


def test_no_output_on_if_series_drops_during_the_prompt():
    report, sim, _ = run(at_prompt=lambda sim: sim.panel_combine("NONE"))
    assert "OUTPUT ON" not in sim.received
    assert report["live"]["outcome"].startswith("not started")
    assert report["complete"], report["stopped"]  # A5 still puts everything back


def test_ctrl_c_while_live_clears_then_turns_off():
    def sleep(sim, clock, seconds):
        if sim.master:
            raise KeyboardInterrupt
        clock.sleep(seconds)

    sims: list[Sim2230] = []
    with pytest.raises(KeyboardInterrupt):
        run(setup=sims.append, sleep=sleep)
    (sim,) = sims
    assert sim.clears == 1
    assert "OUTPUT OFF" in sim.received[sim.received.index("OUTPUT ON") :]
    assert not sim.master
