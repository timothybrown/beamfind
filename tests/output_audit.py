"""Independent checks for supply sequences, at the simulator and tool result."""


def check_off(sim, outputs, channels=None):
    """A selected stop can leave the master and other channels on."""
    if channels is None:
        assert outputs == dict.fromkeys(sim.channels, "off")
        assert sim.live() == set()
        assert not sim.master
    else:
        for name in channels:
            assert outputs[name] == "off"
        assert sim.live().isdisjoint(channels)


def check_safe(sim, data):
    assert data["all_off"] is True
    check_off(sim, data["units"]["supply"]["outputs"])


def check_stop(sim, result, tool="supply_output_off"):
    assert not result.is_error, result
    if tool == "bench_safe":
        check_safe(sim, result.structured_content)
    else:
        check_off(sim, result.structured_content["outputs"])
