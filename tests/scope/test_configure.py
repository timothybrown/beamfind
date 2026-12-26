"""Configure through MCP, with faults injected at the simulated scope."""

import dataclasses
import errno
from decimal import Decimal

import pytest
import test_server as srv
from scope.bench import accept_unsnapped_gain, read, scope_bench  # noqa: F401 - bench fixture

from beamfind.effects import Effect

pytestmark = pytest.mark.anyio


async def configure(client, **args):
    result = await client.call_tool("scope_configure", args)
    assert not result.is_error, srv.text(result)
    return result.structured_content


async def refused(client, **args):
    result = await client.call_tool("scope_configure", args)
    assert result.is_error and "unknown tool" not in srv.text(result)
    return srv.text(result)


def settings(sent):
    return [wire for wire in sent if "?" not in wire and wire != "HEADer OFF"]


def observe_gains(tap):
    """Record actual simulated replies without changing their spelling."""
    gains = []

    def capture(raw):
        gains.append(raw.strip())
        return raw

    tap.rewrite = lambda wire: capture if wire == "CH1:PRObe:GAIN?" else None
    return gains


CHANNEL = {
    "enabled": True,
    "volts_per_div": 0.1234,
    "offset_v": -0.1,
    "position_div": 1.5,
    "coupling": "ac",
    "probe_ratio": 10,
    "bandwidth_limit": "20mhz",
}
TIMEBASE = {"seconds_per_div": 0.001, "delay_s": -0.01, "record_length": "1m"}
TRIGGER = {
    "source": "CH1",
    "level_v": 0.25,
    "slope": "falling",
    "mode": "normal",
    "holdoff_s": 1e-6,
}
ACQUISITION = {"mode": "average", "averages": 32}
PATTERN = {
    "type": "pattern",
    "pattern": {"D11": "low", "D8": "low"},
    "when": {"longer_than_s": 0.0002},
}
STATE = {
    "type": "state",
    "pattern": {"D11": "low"},
    "clock": {"line": "D8", "edge": "falling"},
}


async def test_configure_round_trip_reports_requested_and_accepted(bench):
    async with bench() as (client, sim, tap, app, _):
        spec = app.registry.get("scope_configure")
        assert (
            spec.effect is Effect.CONFIGURE and not spec.read_only and not spec.marked
        )
        assert spec.input_model.__name__ == "ConfigureIn"
        assert spec.output_model.__name__ == "ConfigureOut"
        tap.received.clear()
        result = await configure(
            client,
            channels={"CH1": CHANNEL},
            timebase=TIMEBASE,
            trigger=TRIGGER,
            acquisition=ACQUISITION,
            run=True,
        )
        for asked, got in [
            (CHANNEL, result["channels"]["CH1"]),
            (TIMEBASE, result["timebase"]),
            (TRIGGER | {"type": "edge"}, result["trigger"]),
            (ACQUISITION, result["acquisition"]),
        ]:
            for key, value in asked.items():
                assert got[key] == {
                    "requested": value,
                    "accepted": {"volts_per_div": 0.123, "level_v": 0.25092}.get(
                        key, value
                    ),
                }
        assert sim.running and result["run"] == {"requested": True, "accepted": True}
        assert tap.received[0] == "HEADer OFF"
        assert tap.received[-2:] == ["*ESR?", "ALLEv?"]
        writes = settings(tap.received)
        assert [w.split(":")[0] for w in writes] == (
            ["CH1"] * 6
            + ["SELect"]
            + ["HORizontal"] * 3
            + ["TRIGger"] * 6
            + ["ACQuire"] * 4
        )
        assert writes[-2:] == ["ACQuire:STOPAfter RUNSTOP", "ACQuire:STATE RUN"]
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["snapshot"] is unit["observed_at"] is None


async def test_a_moved_trace_says_if_its_trigger_level_moved(bench):
    """The scope holds an analog level to about the screen, which moves with the
    trace. A level asked for in the same call goes after the move."""
    async with bench() as (client, sim, tap, _, _):
        sim.channels["CH1"].scale, sim.trigger_source = 1.0, "CH1"
        await configure(client, trigger={"source": "CH1", "level_v": 3})
        result = await configure(client, channels={"CH1": {"position_div": 4}})
        assert result["channels"]["CH1"]["position_div"]["accepted"] == 4
        [note] = result["notes"]
        assert "CH1's trigger level changed from 3 V to 0.92 V" in note
        # The scope remembers the level asked for (bench 2026-12-23).
        result = await configure(client, channels={"CH1": {"position_div": -4}})
        assert "changed from 0.92 V to 3 V" in result["notes"][0]
        await configure(client, channels={"CH1": {"position_div": 4}})
        # At 0 divisions only the new scale holds the level: not the move's doing.
        result = await configure(
            client, channels={"CH1": {"volts_per_div": 0.1, "position_div": 0}}
        )
        [note] = result["notes"]
        assert "changed from 0.92 V to 0.492 V with these settings" in note
        # A source chosen in the same call brings a level nobody read before.
        sim.channels["CH2"].scale, sim.channels["CH2"].trigger_level = 1.0, 3.0
        result = await configure(
            client,
            channels={"CH2": {"position_div": 4}},
            trigger={"source": "CH2"},
        )
        assert result["notes"] == ["CH2's trigger level is 0.92 V after the move."]
        await configure(client, trigger={"source": "CH1"})
        sim.channels["CH1"].scale = 1.0
        tap.received.clear()
        result = await configure(
            client,
            channels={"CH1": {"position_div": -4}},
            trigger={"level_v": 3},
        )
        assert result["trigger"]["level_v"]["accepted"] == 3 and not result["notes"]
        assert [w.split(" ")[0] for w in settings(tap.received)] == [
            "CH1:POSition",
            "TRIGger:A:TYPe",
            "TRIGger:A:LEVel:CH1",
        ]
        status = await read(client)
        assert status["channels"]["CH1"]["position_div"] == -4
        text = await refused(client, channels={"CH1": {"position_div": 4.1}})
        assert "position_div" in text


@pytest.mark.parametrize(
    "args", [{"channels": {"CH3": {"enabled": True}}}, {"trigger": {"source": "CH4"}}]
)
async def test_channel_beyond_model_refused_before_io(bench, args):
    async with bench(model="DPO2002B", channels=2) as (client, _, tap, *_rest):
        tap.received.clear()
        assert "this model has 2 channels" in await refused(client, **args)
        assert not tap.received


@pytest.mark.parametrize(
    "args",
    [
        {"timebase": {"seconds_per_div": 1e-9}},
        {"timebase": {"seconds_per_div": 101}},
        {"trigger": {"holdoff_s": 19e-9}},
        {"trigger": {"holdoff_s": 8.1}},
        {"timebase": {"trigger_percent": 50}},
        {"timebase": {"record_length": 500}},
        {"channels": {"CH2": {"bandwidth_limit": "250mhz"}}},
        {"channels": {"CH2": {"impedance": "50ohm", "max_v": 1}}},
        {"trigger": {"source": "line", "level_v": 0.1}},
        {"channels": {"CH2": {"probe_ratio": 1e-320}}},
        {"channels": {"CH2": {"probe_ratio": 10, "offset_v": 251}}},
        {
            "channels": {
                "CH2": {"volts_per_div": 2, "probe_ratio": 10, "offset_v": 10.1}
            }
        },
        *(
            pytest.param({"digital": {"thresholds": {"D0-D7": v}}}, id=f"threshold-{v}")
            for v in (-20.01, 20.01, True)
        ),
        pytest.param({"trigger": {"source": "D0", "level_v": -21}}, id="line-level"),
        pytest.param(
            {
                "digital": {"thresholds": {"D8-D15": 1.4}},
                "trigger": {"source": "D15", "level_v": 1.4},
            },
            id="threshold-and-level",
        ),
        *(
            pytest.param(
                {"digital": {"lines": {"D1": {"enabled": True}, "D2": {"label": v}}}},
                id=f"label-{name}",
            )
            for name, v in {
                "quote": 'a"b',
                "too-long": "x" * 32,
                "semicolon": "x;y",
                "not-ascii": "µ",
                "delete": "\x7f",
                "newline": "\n",
            }.items()
        ),
        *(
            pytest.param({"trigger": trigger}, id=f"logic-{name}")
            for name, trigger in {
                "time-too-short": PATTERN | {"when": {"longer_than_s": 1e-9}},
                "time-too-long": PATTERN | {"when": {"longer_than_s": 4.01}},
                "time-not-a-number": PATTERN | {"when": {"longer_than_s": True}},
                "edge-source": PATTERN | {"source": "D0"},
                "clock-on-a-pattern": PATTERN | {"clock": STATE["clock"]},
                "when-on-a-state": STATE | {"when": "true"},
                "clock-in-the-pattern": STATE | {"pattern": {"D8": "high"}},
                "state-without-a-clock": {"type": "state", "pattern": {"D1": "low"}},
                "no-pattern": {"type": "pattern"},
                "no-type": {"pattern": {"D0": "high"}},
                "when-on-an-edge": {"type": "edge", "when": "true"},
            }.items()
        ),
    ],
)
async def test_static_limits_precede_all_io(bench, args):
    async with bench() as (client, _, tap, *_rest):
        tap.received.clear()
        args.setdefault("channels", {})["CH1"] = {"probe_ratio": 1}
        await refused(client, **args)
        assert not tap.received


async def test_offset_range_by_scale_and_ratio(bench):
    async with bench() as (client, sim, tap, app, _):
        sim.channels["CH1"].gain = 0.1
        sim.channels["CH1"].scale = 2
        text = await refused(client, channels={"CH1": {"offset_v": -11}})
        assert "offset" in text and "10" in text
        assert not settings(tap.received) and not app.leases.is_held("scope")
        # Prog 2-102. With 10× gain correction the lower band ends at
        # 2 V/div at the tip and the two offset limits are 10 and 250 V.
        gains = observe_gains(tap)
        for scale, offset in [(2, -10), (2.5, 250)]:
            result = await configure(
                client, channels={"CH1": {"volts_per_div": scale, "offset_v": offset}}
            )
            assert result["channels"]["CH1"]["offset_v"]["accepted"] == offset
        assert gains and set(gains) == {b"100.0000E-3"}


@pytest.mark.parametrize("wire", ["CH2:PRObe:GAIN?", "CH2:SCAle?"])
async def test_missing_offset_basis_stops_all_changes(bench, wire):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (lambda _: b"garbled\n") if w == wire else None
        text = await refused(
            client, channels={"CH1": {"enabled": True}, "CH2": {"offset_v": 2}}
        )
        assert "CH2" in text and "offset" in text
        assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize("bad", [False, True])
async def test_probe_ratio_refused_for_a_probe_that_sets_its_own(bench, bad):
    async with bench() as (client, sim, tap, *_rest):
        sim.channels["CH2"].probe_type = "TPP0101"
        if bad:
            tap.rewrite = lambda w: (
                (lambda _: b"garbled\n") if w == "CH2:PRObe:ID:TYPE?" else None
            )
        text = await refused(
            client, channels={"CH1": {"enabled": True}, "CH2": {"probe_ratio": 10}}
        )
        if bad:
            assert (
                "couldn't read" in text
                and "probe type" in text
                and "sets its own" not in text
            )
        else:
            assert "TPP0101" in text and "sets its own" in text
        assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize("field,value", TRIGGER.items())
async def test_trigger_field_sets_edge(bench, field, value):
    async with bench() as (client, sim, tap, *_rest):
        sim.trigger_type, sim.trigger_source = "VID", "CH1"
        result = await configure(client, trigger={field: value})
        if field in ("mode", "holdoff_s"):
            assert sim.trigger_type == "VID"
            assert not any("TYPe" in w for w in settings(tap.received))
            assert "type" not in result["trigger"]
        else:
            assert settings(tap.received)[0] == "TRIGger:A:TYPe EDGE"
            assert result["trigger"]["type"]["accepted"] == "edge"
        assert result["trigger"][field]["accepted"] == (
            0.26 if field == "level_v" else value
        )


@pytest.mark.parametrize("source", [b"LINE", b"UNKNOWN"])
async def test_level_needs_a_readable_channel_before_any_setting(bench, source):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: source + b"\n") if w == "TRIGger:A:EDGE:SOUrce?" else None
        )
        text = await refused(client, timebase=TIMEBASE, trigger={"level_v": 1})
        assert (
            "source" in text and ("line" if source == b"LINE" else "not read") in text
        )
        assert not settings(tap.received)


async def test_averages_must_be_power_of_two(bench):
    async with bench() as (client, _, tap, *_rest):
        tap.received.clear()
        for count in [1, 3, 513]:
            text = await refused(
                client, channels={"CH1": CHANNEL}, acquisition={"averages": count}
            )
            assert "2, 4, 8" in text and "512" in text
        assert not tap.received


async def test_aux_source_refused_with_the_reason(bench):
    async with bench() as (client, _, tap, *_rest):
        tap.received.clear()
        for name in ["aux", "AUX"]:
            text = await refused(client, trigger={"source": name})
            assert "no bench scope has an AUX input" in text and "level query" in text
        assert not tap.received


async def test_run_true_runs_continuously_and_false_stops(bench):
    async with bench() as (client, sim, tap, *_rest):
        sim.press_single()
        tap.received.clear()
        result = await configure(client, run=True)
        assert result["run"]["accepted"] is True and sim.running
        assert result["stop_after"]["accepted"] == "runstop"
        assert "trigger_state" not in result and "TRIGger:STATE?" not in tap.received
        tap.received.clear()
        result = await configure(client, run=False)
        assert result["run"]["accepted"] is False and not sim.running
        assert settings(tap.received) == ["ACQuire:STATE STOP"]


async def test_configure_saves_setup_first_in_lease(bench):
    async with bench() as (client, _, tap, app, _clock):
        tap.received.clear()
        await configure(client)
        await configure(
            client,
            channels={"CH1": {}},
            trigger={"mode": None},
            timebase={},
            acquisition={},
            run=None,
        )
        assert not tap.received and not app.leases.is_held("scope")
        await configure(client, run=False)
        await configure(client, run=True)
        assert tap.received[:5] == [
            "HEADer OFF",
            "SET?",
            "ACQuire:STOPAfter?",
            "ACQuire:STATE?",
            "ACQuire:STATE STOP",
        ]
        assert tap.received.count("SET?") == 1
        assert len(app.drivers["scope"].setups.list("scope")) == 1


async def test_garbled_replies_are_not_read_and_ignored_writes_are_not_echoed(bench):
    async with bench() as (client, sim, tap, *_rest):

        def garble(wire):
            if not any(w.startswith("CH1:OFFSet ") for w in tap.received):
                return None
            if wire.endswith("?") and wire not in {
                "SET?",
                "*ESR?",
                "ALLEv?",
                "CH1:PRObe:ID:TYPE?",
                "TRIGger:A:TYPe?",
                "TRIGger:A:EDGE:SOUrce?",
            }:
                return lambda _: b"BAD\n"

        tap.rewrite = garble
        result = await configure(
            client,
            channels={"CH1": CHANNEL},
            timebase=TIMEBASE,
            trigger=TRIGGER,
            acquisition=ACQUISITION,
            run=True,
        )
        for group in [
            result["channels"]["CH1"],
            result["timebase"],
            result["acquisition"],
            result["trigger"],
        ]:
            for key, pair in group.items():
                if key not in {"source", "type"}:
                    assert pair["accepted"] == "not read", key
        assert (
            result["run"]["accepted"] == result["stop_after"]["accepted"] == "not read"
        )
        tap.rewrite = lambda wire: (
            (lambda _: b"BAD\n") if wire == "TRIGger:A:TYPe?" else None
        )
        result = await configure(client, trigger=TRIGGER)
        assert result["trigger"]["type"]["accepted"] == "not read"
        assert result["trigger"]["source"]["accepted"] == "not read"
        tap.rewrite = None
        tap.drop = lambda wire: wire in {"ACQuire:STATE STOP", "SELect:CH1 OFF"}
        result = await configure(
            client, channels={"CH1": {"enabled": False}}, run=False
        )
        assert result["run"]["accepted"] is True and sim.running
        assert result["channels"]["CH1"]["enabled"]["accepted"] is True


async def test_later_probe_refusal_names_only_settings_already_sent(bench):
    async with bench() as (client, sim, tap, *_rest):

        def change_probe(wire):
            if wire == "SELect:CH1 ON":
                sim.channels["CH2"].probe_type = "TPP0101"

        tap.after = change_probe
        text = await refused(
            client,
            channels={"CH1": {"enabled": True}, "CH2": {"probe_ratio": 10}},
            run=True,
        )
        assert "TPP0101" in text and "SELect:CH1 ON" in text
        assert "no setting was changed" not in text
        assert settings(tap.received) == ["SELect:CH1 ON"]
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["snapshot"] is None


async def test_lost_readback_ends_io_and_lists_the_writes(bench):
    async with bench(reauthorize_recovers=False) as (client, sim, tap, *_rest):
        sent = []
        connection = sim.connection
        tap.before = lambda wire: (
            sent.append(wire) if sim.connection == connection else None
        )
        tap.drop = lambda wire: wire == "CH1:OFFSet?"
        text = await refused(
            client, channels={"CH1": {"enabled": True, "coupling": "ac"}}, run=True
        )
        assert sent[-1] == "CH1:OFFSet?" and "CH1:OFFSet?" in text
        assert "CH1:COUPling AC, SELect:CH1 ON" in text
        assert not any("STATE RUN" in w for w in sent)


async def test_ambiguous_write_is_not_confirmed(bench, monkeypatch):
    async with bench(reauthorize_recovers=False) as (client, sim, tap, *_rest):
        original = sim.bulk_out_fault

        def fault():
            if tap.received[-1] == "ACQuire:STOPAfter RUNSTOP":
                return errno.EPIPE
            return original()

        monkeypatch.setattr(sim, "bulk_out_fault", fault)
        text = await refused(client, run=True)
        assert "Settings sent before the failure: ACQuire:STOPAfter RUNSTOP" in text
        assert "Delivery uncertain: ACQuire:STATE RUN" in text


@pytest.mark.parametrize(
    "ratio,scale,volts,allowed,accepted",
    [
        (10, 2.001, 20, 2.019, 2.01),
        (None, 0.2001, 2, 0.2019, 0.201),
        # NR3 rounds this retry up to 2.01 before the scope truncates.
        (10, 2.009, 20, 2.0099999, 2.01),
    ],
)
async def test_offset_checks_truncated_scale_before_any_write(
    bench, ratio, scale, volts, allowed, accepted
):
    async with bench() as (client, sim, tap, *_):
        change = {"volts_per_div": scale, "offset_v": volts}
        if ratio is not None:
            change["probe_ratio"] = ratio
        channels = {"CH2": {"enabled": True}, "CH1": change}
        sim.channels["CH2"].on = False
        tap.received.clear()
        text = await refused(client, channels=channels)
        assert not settings(tap.received) and "SET?" not in tap.received, text
        assert not sim.channels["CH2"].on
        assert "exceeds" in text and "truncated" in text

        change["volts_per_div"] = allowed
        out = await configure(client, channels=channels)
        assert sim.channels["CH2"].on
        ch = out["channels"]["CH1"]
        assert ch["volts_per_div"]["accepted"] == accepted
        assert ch["offset_v"]["accepted"] == volts


async def test_offset_rechecks_an_unexpected_scale(bench):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (lambda _: b"0.2\n") if w == "CH1:SCAle?" else None
        text = await refused(
            client, channels={"CH1": {"volts_per_div": 0.201, "offset_v": 2}}
        )
        assert "CH1:SCAle" in text and "offset" in text
        assert settings(tap.received) == ["CH1:SCAle 2.010000E-01"]


async def test_lost_probe_reply_says_why_no_ratio_was_set(bench):
    async with bench(reauthorize_recovers=False) as (client, _, tap, *_rest):
        tap.drop = lambda wire: wire == "CH2:PRObe:ID:TYPE?"
        text = await refused(client, channels={"CH2": {"probe_ratio": 10}})
        assert "couldn't read CH2's probe type" in text and "sets its own" not in text
        assert "SET?" not in tap.received and not settings(tap.received)


async def test_recovery_after_readback_qualifies_the_result(bench):
    async with bench() as (client, _sim, tap, app, _):
        state = app.workers["scope"].state
        old = state.generation
        tap.drop = lambda wire: wire == "*ESR?" and state.generation == old
        result = await configure(client, run=True)
        assert state.generation > old
        assert result["run"]["accepted"] is True
        assert any(
            "before" in note and "connection" in note and "scope_status" in note
            for note in result["notes"]
        )
        [unit] = (await read(client, "bench_status"))["units"]
        assert unit["snapshot"] is None


async def test_a_single_is_not_confirmed_as_continuous_run(bench):
    async with bench() as (client, sim, tap, *_rest):
        sim.press_single()
        tap.drop = lambda wire: wire == "ACQuire:STOPAfter RUNSTOP"
        result = await configure(client, run=True)
        assert result["stop_after"] == {"requested": "runstop", "accepted": "sequence"}
        assert any("continuous" in note for note in result["notes"])


@pytest.mark.parametrize(
    "channel",
    [
        # The wire scale is exactly 0.2 even though the float is slightly larger.
        {"probe_ratio": 1, "volts_per_div": 0.8 - 0.6, "offset_v": 2},
        # The requested boundary is 0.56 even though 0.2 * 2.8 rounds down.
        {"probe_ratio": 2.8, "volts_per_div": 0.56, "offset_v": -3},
        # The gain rounds up, so the rendered offset exceeds the limit.
        {"probe_ratio": 1.7, "volts_per_div": 0.1, "offset_v": 1.7},
        {"probe_ratio": 1.7, "offset_v": -42.5},
        # The rendered offset rounds up past the reciprocal of the wire gain.
        {"probe_ratio": 1.2345679, "volts_per_div": 0.1, "offset_v": 1.2345679},
        # Rounding the gain down brings the scale into the lower band.
        {"probe_ratio": 0.99999999, "volts_per_div": 0.2, "offset_v": 2},
    ],
)
async def test_offset_boundaries_precede_io(bench, channel):
    async with bench() as (client, _, tap, *_rest):
        tap.received.clear()
        text = await refused(client, channels={"CH1": channel})
        assert "CH1" in text and "offset" in text
        assert tap.received == []


async def test_offset_at_exact_upper_limit_is_allowed(bench):
    async with bench() as (client, _, tap, *_rest):
        accept_unsnapped_gain(tap)
        # Prog 2-102. The 25 V input limit is 25.325 V at 1.013×.
        # 25 * 1.013 rounds down as a binary float.
        gains = observe_gains(tap)
        change = {"probe_ratio": 1.013, "volts_per_div": 0.5, "offset_v": 25.325}
        result = await configure(client, channels={"CH1": change})
        assert gains and set(gains) == {b"987.1668E-3"}
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == 25.325


@pytest.mark.parametrize(
    "change,gain,scale",
    [
        ({"volts_per_div": 0.8 - 0.6, "offset_v": 2}, 1, 1),
        ({"probe_ratio": 2.8, "offset_v": 3}, 1, 0.2),
        ({"offset_v": 1.69999998}, 0.5882353, 0.1),
    ],
)
async def test_live_offset_checks_before_earlier_channels(bench, change, gain, scale):
    async with bench() as (client, sim, tap, *_rest):
        sim.channels["CH2"].gain = gain
        sim.channels["CH2"].scale = scale
        tap.received.clear()
        text = await refused(client, channels={"CH1": {"enabled": True}, "CH2": change})
        assert "offset" in text
        assert not settings(tap.received) and "SET?" not in tap.received


async def replug(client, sim, tap, app):
    sim.gone = True
    assert (await client.call_tool("scope_status", {})).is_error
    assert app.workers["scope"].state.identity is None
    sim.gone = False
    tap.received.clear()


@pytest.mark.parametrize("scale", [1e-9, 101])
async def test_impossible_timebase_after_replug(bench, scale):
    async with bench() as (client, sim, tap, app, _):
        await replug(client, sim, tap, app)
        text = await refused(client, timebase={"seconds_per_div": scale})
        assert "seconds_per_div" in text
        assert tap.received == []


@pytest.mark.parametrize(
    "args",
    [
        {"channels": {"CH4": {"enabled": True}}},
        {"trigger": {"source": "CH4"}},
        {"timebase": {"record_length": "1m"}},
        {"timebase": {"seconds_per_div": 0.05}},
        # In the row as written but outside it after NR3 rendering.
        {"timebase": {"seconds_per_div": 0.0099999999}},
        {"timebase": {"seconds_per_div": 0.1, "record_length": "100k"}},
    ],
)
async def test_one_model_must_support_the_whole_request(bench, monkeypatch, args):
    async with bench() as (client, sim, tap, app, _):
        await replug(client, sim, tap, app)
        driver = app.drivers["scope"]
        # Two rows with disjoint time ranges. The only one that could take
        # 0.1 s/div has a different length. Neither has CH4 or 1m.
        first, second = driver.models[:2]
        monkeypatch.setattr(
            driver,
            "models",
            (
                dataclasses.replace(
                    first,
                    seconds_per_div=(2e-9, 0.0099999999),
                    record_lengths=(100_000,),
                ),
                dataclasses.replace(
                    second, seconds_per_div=(0.1, 100), record_lengths=(200_000,)
                ),
            ),
        )
        await refused(client, **args)
        assert tap.received == []


async def test_new_identity_decides_a_model_dependent_request(bench):
    async with bench(model="DPO2002B", channels=2) as (client, sim, tap, app, _):
        await replug(client, sim, tap, app)
        await refused(client, timebase={"seconds_per_div": 1e-9})
        assert app.workers["scope"].state.identity is None and not tap.received
        text = await refused(client, trigger={"source": "CH3"})
        assert "this model has 2 channels" in text
        assert tap.received == ["*IDN?", "HEADer OFF", "LOCk?"]
        assert not app.leases.is_held("scope")
        result = await configure(client, trigger={"source": "CH2"})
        assert result["trigger"]["source"]["accepted"] == "CH2"


@pytest.mark.parametrize(
    "command", ["HOR:SCA 1e-9", "ACQ:NUMAV 3", "CH1:PRO:GAIN 0", "CH1:SCA 0"]
)
async def test_direct_impossible_setting_after_replug(bench, command):
    async with bench() as (client, sim, tap, app, _):
        await replug(client, sim, tap, app)
        result = await client.call_tool(
            "command_set", {"instrument": "scope", "command": command}
        )
        assert result.is_error, srv.text(result)
        assert tap.received == []


@pytest.mark.parametrize(
    "count", [1, 12500, 99999, 100001, 124999, 125001, 500000, 999999, 1000001, 1249999]
)
async def test_unknown_record_length_cannot_confirm_a_setting(bench, count):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: f"{count}\n".encode())
            if w == "HORizontal:RECOrdlength?"
            else None
        )
        result = await configure(client, timebase={"record_length": "1m"})
        assert result["timebase"]["record_length"] == {
            "requested": "1m",
            "accepted": "not read",
        }
        timebase = (await read(client))["timebase"]
        assert timebase["record_length_nominal"] is None
        assert timebase["record_length_actual"] is None
        assert timebase["seconds_per_div"] is not None


@pytest.mark.parametrize("reply", [b"19999999.9999999999", b"200000000.000000001"])
async def test_bandwidth_cannot_round_into_a_preset(bench, reply):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: reply + b"\n") if w == "CH1:BANdwidth?" else None
        )
        result = await configure(client, channels={"CH1": {"bandwidth_limit": "full"}})
        assert result["channels"]["CH1"]["bandwidth_limit"]["accepted"] == "not read"
        assert (await read(client))["channels"]["CH1"]["bandwidth_limit"] is None


@pytest.mark.parametrize(
    "wire,reply,section,field",
    [
        ("TRIGger:A:HOLDoff:TIMe?", b"8.0000000000000001", "trigger", "holdoff_s"),
        ("TRIGger:A:HOLDoff:TIMe?", b"1.99999999999999999e-8", "trigger", "holdoff_s"),
        ("HORizontal:SCAle?", b"100.0000000000000001", "timebase", "seconds_per_div"),
        ("HORizontal:SCAle?", b"1.99999999999999999e-9", "timebase", "seconds_per_div"),
    ],
)
async def test_reading_cannot_round_into_range(bench, wire, reply, section, field):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (lambda _: reply + b"\n") if w == wire else None
        result = await configure(client, **{section: {field: 0.001}})
        assert result[section][field]["accepted"] == "not read"
        assert (await read(client))[section][field] is None


@pytest.mark.parametrize("wire", ["CH1:PRObe:GAIN?", "CH1:SCAle?"])
async def test_offset_requires_a_reliable_live_basis(bench, wire):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: b"1.00000000000000001\n") if w == wire else None
        )
        text = await refused(client, channels={"CH1": {"offset_v": 0.5}})
        assert "couldn't read" in text and "offset" in text
        assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize("write_scale", [False, True])
async def test_offset_uses_the_exact_reciprocal_of_the_live_gain(bench, write_scale):
    async with bench() as (client, _, tap, *_rest):
        # 1 / 0.00032 is exactly 3125. A binary division puts 625 V/div
        # above the first band's upper limit.
        replies = {"CH1:PRObe:GAIN?": b"3.2E-4\n", "CH1:SCAle?": b"625\n"}
        tap.rewrite = lambda w: (lambda _: replies[w]) if w in replies else None
        channel = {"offset_v": 3126}
        if write_scale:
            channel["volts_per_div"] = 626
        text = await refused(client, channels={"CH1": channel})
        assert "offset" in text and "3125" in text
        if write_scale:
            assert "CH1:SCAle" in text
            assert settings(tap.received) == ["CH1:SCAle 6.260000E+02"]
        else:
            assert not settings(tap.received) and "SET?" not in tap.received


async def test_live_gain_with_a_repeating_reciprocal(bench):
    async with bench() as (client, _, tap, *_rest):
        # The read scale times 1.1 is strictly above 0.2, even though it
        # equals 0.2 times the rounded, human-readable ratio.
        replies = {"CH1:PRObe:GAIN?": b"1.1\n", "CH1:SCAle?": b"0.18181818181818182\n"}
        tap.rewrite = lambda w: (lambda _: replies[w]) if w in replies else None
        result = await configure(client, channels={"CH1": {"offset_v": 1}})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == 1
        # Additional trailing zeroes on the same values change nothing.
        replies = {
            "CH1:PRObe:GAIN?": b"1.100000000000000000\n",
            "CH1:SCAle?": b"0.1818181818181818200\n",
        }
        result = await configure(client, channels={"CH1": {"offset_v": 1}})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == 1


@pytest.mark.parametrize("tool", ["scope_configure", "scope_status"])
@pytest.mark.parametrize(
    "gain,scale,volts,reply",
    [
        pytest.param(1, 0.5, 0.25, b"250.0000", id="lost-offset-exponent"),
        (1, 0.5, 24.99, b"25.000000000000001"),
        (0.1, 1.99, -9.99, b"-10.00001"),
        (0.1, 2.5, -249.99, b"-251"),
        # A valid decimal slightly over the limit mustn't be rendered again.
        (1, 0.199, 0.99, b"1.00000001"),
        # Just inside the lower band even at the largest possible gain.
        (0.00032, 624, 1, b"3126"),
    ],
)
async def test_offset_outside_read_band(bench, tool, gain, scale, volts, reply):
    async with bench() as (client, sim, tap, *_rest):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale, ch.offset = gain, scale, volts

        def rewrite(wire):
            if wire == "CH1:PRObe:GAIN?" and reply in (b"-10.00001", b"1.00000001"):
                return lambda _: f"{gain:.14f}\n".encode()
            if wire == "CH1:OFFSet?" and (
                tool == "scope_status"
                or any(w.startswith("CH1:OFFSet ") for w in tap.received)
            ):
                return lambda _: reply + b"\n"

        if reply == b"250.0000":
            # Losing only the offset exponent must fail with the bench's
            # ordinary 1.0000 gain reply, with no extra digits injected.
            assert rewrite("CH1:PRObe:GAIN?") is None
        tap.rewrite = rewrite
        if tool == "scope_configure":
            result = await configure(
                client, channels={"CH1": {"offset_v": volts, "enabled": True}}
            )
            channel = result["channels"]["CH1"]
            assert channel["offset_v"] == {"requested": volts, "accepted": "not read"}
            assert channel["enabled"]["accepted"] is True
        else:
            channel = (await read(client))["channels"]["CH1"]
            assert channel["offset_v"] is None
            assert channel["volts_per_div"] == scale
            assert channel["probe_ratio"] == pytest.approx(1 / gain)
            assert all(v is not None for k, v in channel.items() if k != "offset_v")


async def test_offset_with_only_a_known_gain(bench):
    async with bench() as (client, sim, tap, *_rest):
        ch = sim.channels["CH1"]
        ch.gain, ch.offset = 0.1, 251
        tap.rewrite = lambda w: (lambda _: b"?\n") if w == "CH1:SCAle?" else None
        channel = (await read(client))["channels"]["CH1"]
        assert channel["volts_per_div"] is None and channel["probe_ratio"] == 10
        assert channel["offset_v"] is None
        ch.offset = 250
        assert (await read(client))["channels"]["CH1"]["offset_v"] == 250
        tap.rewrite = lambda w: (lambda _: b"?\n") if w == "CH1:PRObe:GAIN?" else None
        channel = (await read(client))["channels"]["CH1"]
        assert channel["probe_ratio"] is None and channel["offset_v"] == 250


@pytest.mark.parametrize(
    "wire,section,field",
    [
        ("HORizontal:DELay:TIMe?", "timebase", "delay_s"),
        ("TRIGger:A:LEVel:CH1?", "trigger", "level_v"),
    ],
)
async def test_lossy_reply_cannot_confirm_a_setting(bench, wire, section, field):
    async with bench() as (client, sim, tap, *_rest):
        sim.trigger_source = "CH1"
        tap.rewrite = lambda w: (
            (lambda _: b"0.25000000000000001\n") if w == wire else None
        )
        result = await configure(client, **{section: {field: 0.25}})
        assert result[section][field]["accepted"] == "not read"
        assert (await read(client))[section][field] is None


@pytest.mark.parametrize("tool", ["scope_configure", "scope_status"])
async def test_scale_incompatible_with_gain(bench, tool):
    async with bench() as (client, sim, tap, *_rest):
        ch = sim.channels["CH1"]
        assert ch.gain == 1 and ch.scale == 0.5
        tap.rewrite = lambda w: (
            (lambda reply: reply.replace(b"500.0000E-3", b"500.0000"))
            if w == "CH1:SCAle?"
            else None
        )
        if tool == "scope_configure":
            result = await configure(
                client, channels={"CH1": {"volts_per_div": 0.5, "enabled": True}}
            )
            channel = result["channels"]["CH1"]
            assert channel["enabled"]["accepted"] is True
            assert channel["volts_per_div"]["accepted"] == "not read"
        else:
            channel = (await read(client))["channels"]["CH1"]
            assert channel["probe_ratio"] == 1
            assert channel["volts_per_div"] is None


@pytest.mark.parametrize("set_scale", [False, True])
async def test_bad_scale_cannot_authorize_offset(bench, set_scale):
    async with bench() as (client, sim, tap, *_rest):
        sim.channels["CH1"].scale = 0.1
        change = {"offset_v": 2}
        if set_scale:
            change["volts_per_div"] = 0.201
        tap.received.clear()

        def rewrite(wire):
            wrote_scale = any(w.startswith("CH1:SCAle ") for w in tap.received)
            if wire == "CH1:SCAle?" and wrote_scale == set_scale:
                if set_scale:
                    # Unexpected clamp, followed by a damaged scale reply.
                    sim.channels["CH1"].scale = 0.2
                tap.rewrite = None
                return lambda reply: reply.replace(b"E-3", b"")

        tap.rewrite = rewrite
        result = await client.call_tool(
            "scope_configure", {"channels": {"CH1": change}}
        )
        assert sim.channels["CH1"].scale <= 0.2
        assert not any(w.startswith("CH1:OFFSet ") for w in tap.received)
        assert result.is_error and "couldn't read CH1's scale" in srv.text(result)
        if set_scale:
            assert "CH1:SCAle 2.010000E-01" in srv.text(result)
        else:
            assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize(
    "gain,scale",
    [
        (1, 0.0019998),
        (1, 5.0001),
        (0.1, 0.0199999),
        (0.1, 50.0001),
        (2, 0.0009999),
        (2, 2.5002),
    ],
)
async def test_scale_limits_are_at_the_scope_input(bench, gain, scale):
    async with bench() as (client, sim, tap, *_rest):
        ch = sim.channels["CH2"]
        ch.gain, ch.scale = gain, scale
        channel = (await read(client))["channels"]["CH2"]
        assert channel["volts_per_div"] is None
        assert channel["probe_ratio"] == 1 / gain
        assert channel["offset_v"] == 0
        tap.received.clear()
        text = await refused(
            client, channels={"CH1": {"enabled": True}, "CH2": {"offset_v": 0.1}}
        )
        assert "CH2" in text and "scale" in text
        assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize(
    "gain,endpoint,reported",
    [
        (1, 0.002, 0.002),
        (1, 5, 5),
        (0.1, 0.002, 0.02),
        (0.1, 5, 50),
        # Gain and scale are both rounded in the scope's replies.
        (1 / 3, 0.002, 0.006),
        (1 / 23, 5, 115),
        (1 / 0.7, 5, 3.5),
        (3, 0.002, 0.0006666667),
        (3, 5, 1.6667),
    ],
)
async def test_reported_scale_endpoints_survive_rounding(
    bench, gain, endpoint, reported
):
    async with bench() as (client, sim, _tap, *_rest):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = gain, endpoint / gain
        assert (await read(client))["channels"]["CH1"]["volts_per_div"] == reported
        # The scope can clamp a scale request to an endpoint.
        request = ch.scale * (2 if endpoint == 5 else 0.5)
        result = await configure(client, channels={"CH1": {"volts_per_div": request}})
        assert result["channels"]["CH1"]["volts_per_div"]["accepted"] == reported


@pytest.mark.parametrize(
    "wire,field",
    [
        ("CH1:PRObe:GAIN?", "volts_per_div"),
        ("CH1:PRObe:GAIN?", "offset_v"),
        ("CH1:SCAle?", "offset_v"),
    ],
)
async def test_acceptance_requires_the_final_basis(bench, wire, field):
    async with bench() as (client, _, tap, *_rest):

        def rewrite(text):
            if text == wire and "SELect:CH1 ON" in tap.received:
                return lambda _: b"garbled\n"

        tap.rewrite = rewrite
        result = await configure(
            client, channels={"CH1": {field: 0.25, "enabled": True}}
        )
        channel = result["channels"]["CH1"]
        assert channel["enabled"]["accepted"] is True
        assert channel[field]["accepted"] == "not read"


async def test_requested_ratio_cannot_validate_the_old_scale(bench):
    async with bench() as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: b"garbled\n") if w == "CH1:PRObe:GAIN?" else None
        )
        text = await refused(
            client, channels={"CH1": {"probe_ratio": 10, "offset_v": 1}}
        )
        assert "probe ratio" in text
        assert not settings(tap.received) and "SET?" not in tap.received


@pytest.mark.parametrize(
    "model,channels,full",
    [("DPO2002B", 2, 70), ("MSO2014", 4, 100), ("MSO2024B", 4, 200)],
)
async def test_bandwidth_cannot_exceed_the_identified_model(
    bench, model, channels, full
):
    async with bench(model=model, channels=channels) as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: f"{full}.0001E+6\n".encode()) if w == "CH1:BANdwidth?" else None
        )
        result = await configure(client, channels={"CH1": {"bandwidth_limit": "full"}})
        assert result["channels"]["CH1"]["bandwidth_limit"]["accepted"] == "not read"
        assert (await read(client))["channels"]["CH1"]["bandwidth_limit"] is None
        tap.rewrite = None
        assert (await read(client))["channels"]["CH1"]["bandwidth_limit"] == "full"


@pytest.mark.parametrize("reply", [b"AUX", b"EXT", b"CH3", b"D0"])
async def test_unavailable_trigger_source_cannot_confirm_a_setting(bench, reply):
    async with bench(model="DPO2002B", channels=2) as (client, _, tap, *_rest):
        tap.rewrite = lambda w: (
            (lambda _: reply + b"\n") if w == "TRIGger:A:EDGE:SOUrce?" else None
        )
        result = await configure(client, trigger={"source": "CH1", "slope": "rising"})
        assert result["trigger"]["source"]["accepted"] == "not read"
        assert result["trigger"]["slope"]["accepted"] == "rising"
        trigger = (await read(client))["trigger"]
        assert trigger["source"] is None and trigger["level_v"] is None
        tap.received.clear()
        await refused(client, trigger={"level_v": 1})
        assert not settings(tap.received) and "SET?" not in tap.received
        assert not any(":LEVel:" in w for w in tap.received)


async def test_change_ratio_and_offset_on_bench_ch2(bench):
    async with bench() as (client, sim, tap, *_):
        assert sim.channels["CH2"].scale == 0.002
        change = {"probe_ratio": 10, "offset_v": 0.1}
        result = await configure(client, channels={"CH2": change})
        ch = (await read(client))["channels"]["CH2"]
        assert ch["volts_per_div"] == 0.02 and ch["offset_v"] == 0.1
        assert result["channels"]["CH2"]["offset_v"]["accepted"] == 0.1
        tap.received.clear()
        text = await refused(client, channels={"CH2": {"offset_v": 10.0001}})
        assert "offset" in text and not settings(tap.received)


async def test_rendered_gain_with_truncated_scale_precedes_io(bench):
    async with bench() as (client, _, tap, *_):
        accept_unsnapped_gain(tap)
        change = {"probe_ratio": 11, "volts_per_div": 2.2001, "offset_v": 22}
        tap.received.clear()
        text = await refused(client, channels={"CH1": change})
        assert "rendered gain" in text and "truncated" in text
        assert not tap.received


@pytest.mark.parametrize("ratio", [2.3, 2.301])
async def test_truncated_scale_refusal_explains_gain_steps(bench, ratio):
    async with bench() as (client, _, tap, *_):
        tap.received.clear()
        change = {"probe_ratio": ratio, "volts_per_div": 0.4609, "offset_v": 3}
        text = await refused(client, channels={"CH1": change})
        assert not tap.received
        assert "truncated to 0.46 V/div" in text
        assert "may round the gain to a step Beamfind can't predict" in text
        assert "in its own call first" in text
        assert "scale and offset against the gain the scope kept" in text

        await configure(client, channels={"CH1": {"probe_ratio": ratio}})
        result = await configure(
            client, channels={"CH1": {"volts_per_div": 0.4609, "offset_v": 3}}
        )
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == 3


async def test_hidden_gain_digits_leave_the_offset_to_the_scope(bench):
    async with bench() as (client, sim, tap, *_):
        accept_unsnapped_gain(tap)
        change = {"offset_v": 22}
        first = {"probe_ratio": 11, "volts_per_div": 2.2}
        await configure(client, channels={"CH1": first})
        tap.received.clear()
        result = await client.call_tool(
            "scope_configure", {"channels": {"CH1": change}}
        )
        ch = sim.channels["CH1"]
        gain = Decimal(str(ch.gain))
        assert Decimal(str(ch.scale)) * gain <= Decimal("0.2")
        assert 22 * gain > 1
        # The reported gain 0.0909091 puts 2.2 V/div above the band
        # boundary. Only the scope can see the extra digits and refuse it.
        assert "CH1:OFFSet 2.200000E+01" in settings(tap.received)
        assert not result.is_error, srv.text(result)
        out = result.structured_content
        assert any("222 " in note for note in out["notes"])
        assert out["channels"]["CH1"]["offset_v"] == {"requested": 22, "accepted": 0}
        assert ch.offset == 0

        # The next three-digit scale establishes the wider band.
        ok = {"volts_per_div": 2.21, "offset_v": -22}
        result = await configure(client, channels={"CH1": ok})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == -22


@pytest.mark.parametrize(
    "scale,endpoint,inside", [(1, -10, -9.99999), (2.5, 250, 249.9998)]
)
async def test_live_gain_includes_the_offset_endpoint(bench, scale, endpoint, inside):
    async with bench() as (client, sim, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = 0.1, scale
        result = await configure(client, channels={"CH1": {"offset_v": endpoint}})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == endpoint
        assert ch.offset == endpoint
        await configure(client, channels={"CH1": {"offset_v": inside}})
        assert ch.offset == inside


@pytest.mark.parametrize(
    "scale,volts,rounded,bad",
    [
        (0.1, 1.499999, 1.5, b"1.5001"),
        (0.1, -1.499999, -1.5, b"-1.5000001"),
        (0.5, 37.49999, 37.5, b"37.5001"),
    ],
)
async def test_offset_rounded_at_the_limit(bench, scale, volts, rounded, bad):
    async with bench() as (client, sim, tap, *_):
        accept_unsnapped_gain(tap)
        change = {"probe_ratio": 1.5, "volts_per_div": scale, "offset_v": volts}
        result = await configure(client, channels={"CH1": change})
        ch = sim.channels["CH1"]
        assert Decimal(str(ch.gain)) * Decimal(str(abs(ch.offset))) < (
            1 if scale == 0.1 else 25
        )
        assert f"CH1:OFFSet {volts:.6E}" in tap.received
        got = result["channels"]["CH1"]["offset_v"]["accepted"]
        status = (await read(client))["channels"]["CH1"]["offset_v"]
        assert (got, status) == (rounded, rounded)
        tap.rewrite = lambda w: (lambda _: bad + b"\n") if w == "CH1:OFFSet?" else None
        assert (await read(client))["channels"]["CH1"]["offset_v"] is None
        result = await configure(client, channels={"CH1": {"offset_v": volts}})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == "not read"


async def test_possible_wider_band_can_explain_a_reading_but_not_authorize_it(bench):
    async with bench() as (client, sim, tap, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale, ch.offset = 1.000001, 0.2, 2
        channel = (await read(client))["channels"]["CH1"]
        assert channel["volts_per_div"] == 0.2 and channel["probe_ratio"] == 1
        assert channel["offset_v"] == 2
        text = await refused(client, channels={"CH1": {"offset_v": 2}})
        assert "exceeds" in text and "read scale 0.2" in text
        assert not settings(tap.received)


@pytest.mark.parametrize("wire", [None, "CH1:PRObe:GAIN?", "CH1:SCAle?"])
async def test_direct_offset_uses_read_gain_and_scale(bench, wire):
    async with bench() as (client, sim, tap, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = 0.09090909, 2.2
        tap.rewrite = lambda w: (lambda _: b"garbled\n") if w == wire else None
        result = await client.call_tool(
            "command_set", {"instrument": "scope", "command": "CH1:OFFS 22"}
        )
        if wire:
            assert result.is_error and "offset" in srv.text(result)
            assert "couldn't read" in srv.text(result)
            assert not settings(tap.received) and "SET?" not in tap.received
        else:
            assert not result.is_error, srv.text(result)
            assert "CH1:OFFSet 2.200000E+01" in settings(tap.received)
            assert any("222 " in error for error in result.structured_content["errors"])
            assert ch.offset == 0
        tap.rewrite = None
        result = await client.call_tool(
            "command_set", {"instrument": "scope", "command": "CH1:OFFS 10"}
        )
        assert not result.is_error and ch.offset == 10


@pytest.mark.parametrize(
    "gain,scale,reply",
    [
        (0.1, 2, b"-10.00001"),
        (1, 0.2, b"1.00000001"),
        (0.00032, 625, b"3126"),
    ],
)
async def test_boundary_reply_can_be_from_the_wider_band(bench, gain, scale, reply):
    async with bench() as (client, sim, tap, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = gain, scale
        tap.rewrite = lambda w: (
            (lambda _: reply + b"\n") if w == "CH1:OFFSet?" else None
        )
        result = await configure(client, channels={"CH1": {"offset_v": 0}})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == float(reply)
        assert (await read(client))["channels"]["CH1"]["offset_v"] == float(reply)
        tap.received.clear()
        await refused(client, channels={"CH1": {"offset_v": float(reply)}})
        assert not settings(tap.received)


@pytest.mark.parametrize("scale", [0.5, 0.51])
async def test_live_basis_must_be_covered_by_the_offset_table(
    bench, monkeypatch, scale
):
    async with bench() as (client, sim, tap, app, _):
        driver = app.drivers["scope"]
        monkeypatch.setattr(
            driver,
            "capabilities",
            dataclasses.replace(driver.capabilities, offset_ranges=((0.5, 25),)),
        )
        sim.channels["CH1"].scale = scale
        if scale == 0.5:
            await configure(client, channels={"CH1": {"offset_v": 0.1}})
        else:
            text = await refused(client, channels={"CH1": {"offset_v": 0.1}})
            assert "no offset range" in text and not settings(tap.received)
        sim.channels["CH1"].scale = 0.49
        await configure(client, channels={"CH1": {"offset_v": 0.1}})


async def test_zero_offset_needs_no_exponent_arithmetic(bench):
    async with bench() as (client, _, tap, *_):
        tap.rewrite = lambda w: (
            (lambda _: b"0E+99999999999999999999999\n") if w == "CH1:OFFSet?" else None
        )
        assert (await read(client))["channels"]["CH1"]["offset_v"] == 0


@pytest.mark.parametrize("old_scale", [None, b"?", b"500.0000", b"5.0000"])
@pytest.mark.parametrize("offset", [1, -0.99998])
async def test_replacement_scale_uses_the_live_gain_alone(bench, old_scale, offset):
    async with bench() as (client, sim, tap, *_):

        def rewrite(wire):
            if old_scale is not None and wire == "CH2:SCAle?":
                tap.rewrite = None
                return lambda _: old_scale + b"\n"

        tap.rewrite = rewrite
        change = {"volts_per_div": 0.1, "offset_v": 1.0001}
        text = await refused(client, channels={"CH1": {"enabled": True}, "CH2": change})
        assert not settings(tap.received) and "SET?" not in tap.received, text
        assert not sim.channels["CH1"].on
        assert "exceeds" in text
        tap.rewrite = rewrite
        change["offset_v"] = offset
        await configure(client, channels={"CH2": change})
        assert sim.channels["CH2"].offset == offset
        tap.rewrite = rewrite
        change["offset_v"] = 0.99995
        await configure(client, channels={"CH2": change})
        assert sim.channels["CH2"].offset == 0.99995


async def test_new_scale_checks_rendered_offset_with_unreadable_old_scale(bench):
    async with bench() as (client, sim, tap, *_):
        # 3.3333288 fits at the read gain, but the wire rounds to 3.333329.
        sim.channels["CH2"].gain = 0.3000004
        tap.rewrite = lambda w: (lambda _: b"?\n") if w == "CH2:SCAle?" else None
        change = {"volts_per_div": 0.1, "offset_v": 3.3333288}
        text = await refused(client, channels={"CH1": {"enabled": True}, "CH2": change})
        assert not settings(tap.received) and "SET?" not in tap.received, text
        assert "rendered offset" in text


async def test_requested_scale_is_not_a_reading(bench):
    async with bench() as (client, _, tap, *_):
        ch = (await read(client))["channels"]["CH1"]
        assert (ch["volts_per_div"], ch["probe_ratio"]) == (0.5, 1)
        change = {"volts_per_div": 0.1, "offset_v": 2}
        text = await refused(client, channels={"CH1": change})
        assert "requested scale 0.1 V/div" in text and "read gain" in text
        assert "requested offset" in text and "exceeds" in text and "1.0 V" in text
        assert "gain and scale at their reported precision" not in text
        assert not settings(tap.received) and "SET?" not in tap.received
        change["offset_v"] = 1
        result = await configure(client, channels={"CH1": change})
        assert result["channels"]["CH1"]["offset_v"]["accepted"] == 1


@pytest.mark.parametrize(
    "change,labels",
    [
        ({"offset_v": -26}, ("requested offset", "read gain", "read scale")),
        (
            {"probe_ratio": 2, "offset_v": 3},
            ("requested offset", "requested probe ratio", "read scale"),
        ),
        (
            {"probe_ratio": 2, "volts_per_div": 0.1, "offset_v": 3},
            ("requested offset", "requested probe ratio", "requested scale"),
        ),
        (
            {"probe_ratio": 1.7, "volts_per_div": 0.1, "offset_v": 1.7},
            ("rendered offset", "rendered gain", "rendered scale"),
        ),
        (
            {"probe_ratio": 1.7, "offset_v": -42.5},
            ("rendered offset", "rendered gain", "any scale"),
        ),
    ],
)
async def test_excessive_offset_names_the_source_of_each_value(bench, change, labels):
    async with bench() as (client, sim, tap, *_):
        sim.channels["CH1"].scale = 0.1
        text = await refused(client, channels={"CH1": change})
        assert "exceeds" in text and all(label in text for label in labels), text
        assert not settings(tap.received) and "SET?" not in tap.received


# Prog 2-102 and 2-105. The first band includes 200 mV/div at the input.
@pytest.mark.parametrize(
    "gain,scale,volts",
    [
        (1, 0.02, 1.0),
        (1, 0.02, -1.0),
        (0.1, 0.5, 10.0),
        (1, 1, 25.0),
    ],
)
async def test_offset_at_the_limit_with_live_gain(bench, gain, scale, volts):
    async with bench() as (client, sim, tap, *_):
        sim.channels["CH1"].gain = gain
        sim.channels["CH1"].scale = scale
        tap.received.clear()
        result = await configure(client, channels={"CH1": {"offset_v": volts}})
        got = result["channels"]["CH1"]["offset_v"]
        assert got == {"requested": volts, "accepted": volts}


async def test_offset_at_the_limit_with_ratio_and_scale(bench):
    async with bench() as (client, sim, tap, *_):
        tap.received.clear()
        change = {"probe_ratio": 10, "volts_per_div": 1, "offset_v": 10}
        result = await configure(client, channels={"CH1": change})
        assert result["channels"]["CH1"]["offset_v"] == {
            "requested": 10,
            "accepted": 10,
        }
        assert sim.channels["CH1"].offset == 10
        assert settings(tap.received) == [
            "CH1:PRObe:GAIN 1.000000E-01",
            "CH1:SCAle 1.000000E+00",
            "CH1:OFFSet 1.000000E+01",
        ]


@pytest.mark.parametrize(
    "path,sign,ratio,gain,reply,scale,limit",
    [
        ("live", -1, 1, 1, b"1.0000", 0.2, 1),  # Live settings at 200 mV/div.
        ("live", 1, 10, 0.1, b"100.0000E-3", 2.02, 250),  # Live above the band.
        ("ratio", -1, 10, 0.1, b"100.0000E-3", 2, 10),  # Ratio at 200 mV/div.
        ("ratio", 1, 1, 1, b"1.0000", 0.202, 25),  # Ratio at 202 mV/div.
        ("scale", -1, 1, 1, b"1.0000", 0.202, 25),  # Scale up across the band.
        ("scale", 1, 10, 0.1, b"100.0000E-3", 2, 10),  # Scale down to the limit.
        ("both", -1, 10, 0.1, b"100.0000E-3", 2.02, 250),  # Both at 202 mV/div.
        ("both", 1, 1, 1, b"1.0000", 0.2, 1),  # Both at the inclusive boundary.
        ("direct", -1, 10, 0.1, b"100.0000E-3", 2, 10),  # Direct at 200 mV/div.
        ("direct", 1, 1, 1, b"1.0000", 0.202, 25),  # Direct at 202 mV/div.
    ],
)
async def test_inclusive_offset_limits(
    bench, path, sign, ratio, gain, reply, scale, limit
):
    # At the band boundary and above it, in tip volts (Prog 2-102).
    async with bench() as (client, sim, tap, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = gain, scale
        if path in ("ratio", "both"):
            # Preserve the input V/div at the boundary under test.
            ch.gain = gain / 2
            ch.scale = float(
                Decimal(str(scale)) * Decimal(str(gain)) / Decimal(str(ch.gain))
            )
        if path in ("scale", "both"):
            ch.scale = 2.5 if scale in (0.2, 2) else 0.1
        volts = sign * limit
        gains = observe_gains(tap)
        tap.received.clear()
        if path == "direct":
            result = await client.call_tool(
                "command_set", {"instrument": "scope", "command": f"CH1:OFFSet {volts}"}
            )
            assert not result.is_error, srv.text(result)
            assert not result.structured_content["errors"]
            assert float(result.structured_content["after"]["CH1:OFFSet?"]) == volts
        else:
            change = {"offset_v": volts}
            if path in ("ratio", "both"):
                change["probe_ratio"] = ratio
            if path in ("scale", "both"):
                change["volts_per_div"] = scale
            result = await configure(client, channels={"CH1": change})
            assert result["channels"]["CH1"]["offset_v"] == {
                "requested": volts,
                "accepted": volts,
            }
        assert gains[-1] == reply
        assert (ch.gain, ch.scale, ch.offset) == (gain, scale, volts)
        writes = settings(tap.received)
        assert writes[-1] == f"CH1:OFFSet {volts:.6E}"
        assert tap.received.index("SET?") < tap.received.index(writes[0])


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize(
    "gain,scale,volts,tip",
    [
        (1, 0.02, 1.0001, 1),
        (1, 1, -26, 25),
        (0.1, 2, -10.01, 10),
        (0.1, 2.02, 250.01, 250),
    ],
)
async def test_certain_excess_names_the_tip_limit_before_save(
    bench, direct, gain, scale, volts, tip
):
    async with bench() as (client, sim, tap, app, _):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = gain, scale
        tap.received.clear()
        if direct:
            result = await client.call_tool(
                "command_set", {"instrument": "scope", "command": f"CH1:OFFSet {volts}"}
            )
            assert result.is_error
            text = srv.text(result)
        else:
            text = await refused(
                client, channels={"CH2": {"enabled": True}, "CH1": {"offset_v": volts}}
            )
        assert not settings(tap.received) and "SET?" not in tap.received
        assert not app.leases.is_held("scope")
        assert f"{tip} V at the probe tip" in text and "exceeds" in text
        assert "read gain" in text and "read scale" in text and "precision" not in text


@pytest.mark.parametrize(
    "ratio,scale,volts",
    [
        (1.7, 0.1, 1.7),
        (1.7, 1, -42.5),
        (2.8, 0.1, -2.8),
        (2.8, 1, 70),
    ],
)
async def test_rendered_gain_rules_out_endpoint_before_io(bench, ratio, scale, volts):
    async with bench() as (client, _, tap, *_):
        tap.received.clear()
        change = {"probe_ratio": ratio, "volts_per_div": scale, "offset_v": volts}
        text = await refused(client, channels={"CH1": change})
        assert not tap.received
        assert "rendered gain" in text and "rendered scale" in text
        assert "at the probe tip" in text and "precision" not in text


async def test_gain_and_offset_round_in_opposite_directions(bench):
    # At this ratio the wire gain is 0.999776. The requested 1.0002241 V
    # exceeds 1 V at the input, even though the offset rounds down to
    # 1.000224 V. Both comparisons are possible before changing the gain.
    async with bench() as (client, sim, tap, *_):
        accept_unsnapped_gain(tap)
        change = {"probe_ratio": 1.0002241, "volts_per_div": 0.1, "offset_v": 1.0002241}
        tap.received.clear()
        text = await refused(client, channels={"CH1": change})
        assert not tap.received, text
        assert "requested offset" in text and "rendered gain" in text
        change["offset_v"] = 1.000224
        out = await configure(client, channels={"CH1": change})
        assert sim.channels["CH1"].offset == 1.000224
        assert out["channels"]["CH1"]["offset_v"] == {
            "requested": 1.000224,
            "accepted": 1.0002,
        }


async def test_changed_gain_reply_lists_only_the_basis_writes(bench):
    # At 1 V/div the narrow band applies. 11 V fits at the wire gain of
    # 0.09090909 but exceeds 1 V at the input at the read gain of 0.0909091.
    async with bench() as (client, _, tap, *_):
        accept_unsnapped_gain(tap)
        gains = observe_gains(tap)
        change = {"probe_ratio": 11, "volts_per_div": 1, "offset_v": 11}
        text = await refused(client, channels={"CH1": change})
        assert gains == [b"90.9091E-3"]
        assert settings(tap.received) == [
            "CH1:PRObe:GAIN 9.090909E-02",
            "CH1:SCAle 1.000000E+00",
        ]
        assert "read gain" in text and "read scale" in text
        assert (
            "Settings sent before the failure: " + ", ".join(settings(tap.received))
            in text
        )


@pytest.mark.parametrize("scale", [0.5, 0.202])
async def test_gain_preserves_input_band_above_boundary(bench, scale):
    async with bench() as (client, sim, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = 1, scale
        await configure(client, channels={"CH1": {"probe_ratio": 10, "offset_v": 20}})
        assert (ch.gain, ch.scale, ch.offset) == (0.1, scale * 10, 20)


@pytest.mark.parametrize("earlier", [False, True])
async def test_gain_preserves_input_band_at_boundary_before_any_write(bench, earlier):
    async with bench() as (client, sim, tap, *_):
        ch = sim.channels["CH1"]
        ch.gain, ch.scale = 0.1, 2
        channels = {"CH2": {"enabled": True}} if earlier else {}
        channels["CH1"] = {"probe_ratio": 1, "offset_v": 2}
        tap.received.clear()
        text = await refused(client, channels=channels)
        assert "exceeds" in text
        assert not settings(tap.received) and "SET?" not in tap.received
        assert (ch.gain, ch.scale) == (0.1, 2)


async def test_gain_with_and_without_replacement_scale(bench):
    async with bench() as (client, sim, tap, *_):
        for ch in ("CH1", "CH2"):
            sim.channels[ch].gain, sim.channels[ch].scale = 1, 0.5
        change = {"probe_ratio": 10, "offset_v": 20}
        channels = {"CH1": change, "CH2": change | {"volts_per_div": 2}}
        tap.received.clear()
        assert "CH2" in await refused(client, channels=channels)
        assert not settings(tap.received)
        channels["CH2"]["volts_per_div"] = 2.02
        await configure(client, channels=channels)
        assert [sim.channels[ch].scale for ch in channels] == [5, 2.02]


async def test_snapped_gain_reports_partial_change_without_offset(bench):
    async with bench() as (client, sim, tap, *_):
        # At 0.5 input V/div, 60 V fits at 2.8x but exceeds 50 V at 2x.
        tap.received.clear()
        text = await refused(
            client, channels={"CH1": {"probe_ratio": 2.8, "offset_v": 60}}
        )
        assert settings(tap.received) == ["CH1:PRObe:GAIN 3.571429E-01"]
        assert sim.channels["CH1"].gain == 0.5
        assert (
            "exceeds" in text
            and "Settings sent before the failure: CH1:PRObe:GAIN" in text
        )


async def test_digital_thresholds_by_pod(bench):
    async with bench() as (client, sim, tap, *_):
        result = await configure(
            client, digital={"thresholds": {"D0-D7": 2.51, "D8-D15": "ecl"}}
        )
        assert result["digital"]["thresholds"] == {
            "D0-D7": {"requested": 2.51, "accepted": 2.52},
            "D8-D15": {"requested": "ecl", "accepted": -1.3},
        }
        assert any("D0-D7" in note and "2.52" in note for note in result["notes"])
        assert settings(tap.received) == [
            "D0:THREshold 2.510000E+00",
            "D8:THREshold -1.300000E+00",
        ]
        assert sim.lines["D7"].threshold == 2.52 and sim.lines["D15"].threshold == -1.3
        await configure(client, digital={"thresholds": {"D8-D15": "ttl"}})
        assert settings(tap.received)[-1] == "D8:THREshold 1.400000E+00"


async def test_digital_limits_and_conflicts_precede_writes(bench):
    async with bench() as (client, sim, tap, *_):
        args = {
            "channels": {"CH1": CHANNEL},
            "digital": {"thresholds": {"D8-D15": 1.4}},
        }
        sim.trigger_source = "D11"
        assert "D8-D15" in await refused(client, **args, trigger={"level_v": 1.4})
        await refused(client, channels={"CH1": CHANNEL}, trigger={"level_v": 21})
        assert not settings(tap.received)


async def test_digital_label_and_enable(bench):
    async with bench() as (client, sim, tap, *_):
        for label in ["L" * 31, "it's data", "", " "]:
            result = await configure(
                client, digital={"lines": {"D0": {"label": label, "enabled": True}}}
            )
            assert result["digital"]["lines"]["D0"] == {
                "label": {"requested": label, "accepted": label},
                "enabled": {"requested": True, "accepted": True},
            }
            enabled = result["digital"]["lines"]["D0"]["enabled"]
            assert enabled["accepted"] is True
            assert sim.lines["D0"].on and not sim.running
        assert "SELect:D0 ON" in tap.received
        tap.rewrite = lambda w: (lambda _: b"?\n") if w == "SELect:D0?" else None
        result = await configure(client, digital={"lines": {"D0": {"enabled": False}}})
        assert result["digital"]["lines"]["D0"]["enabled"]["accepted"] == "not read"


@pytest.mark.parametrize("cancel", [{}, {"digital": None}])
async def test_digital_with_stop_keeps_pending_arm(bench, cancel):
    async with bench() as (client, sim, tap, app, _):
        sim.trigger_source = "CH4"
        armed = await client.call_tool("scope_arm", {"channels": ["CH4"]})
        assert not armed.is_error, srv.text(armed)
        driver = app.drivers["scope"]
        pending = driver.pending_arm
        assert pending is not None
        tap.received.clear()
        for digital in [{}, {"lines": {"D0": {"enabled": True}}}]:
            assert "pending arm" in await refused(client, run=False, digital=digital)
            assert driver.pending_arm is pending and sim.running
        assert not settings(tap.received)
        await configure(client, run=False, **cancel)
        assert driver.pending_arm is None and not sim.running


async def test_digital_edge_and_channel_write_order(bench):
    async with bench() as (client, sim, tap, *_):
        result = await configure(
            client,
            channels={"CH1": {"enabled": True}},
            digital={
                "thresholds": {"D0-D7": 1.2},
                "lines": {"D8": {"enabled": True, "label": "clk"}},
            },
            trigger={"source": "D8", "slope": "falling", "level_v": 2.51},
        )
        assert settings(tap.received) == [
            "SELect:CH1 ON",
            "D0:THREshold 1.200000E+00",
            'D8:LABel "clk"',
            "SELect:D8 ON",
            "TRIGger:A:TYPe EDGE",
            "TRIGger:A:EDGE:SOUrce D8",
            "TRIGger:A:EDGE:SLOpe FALL",
            "TRIGger:A:LEVel:D8 2.510000E+00",
        ]
        assert result["trigger"]["source"]["accepted"] == "D8"
        assert result["trigger"]["level_v"] == {"requested": 2.51, "accepted": 2.52}
        assert any("D8-D15" in n and "eight" in n for n in result["notes"])
        assert sim.lines["D15"].threshold == 2.52
        result = await configure(client, trigger={"level_v": -1})
        assert result["trigger"]["level_v"]["accepted"] == -1
        assert sim.lines["D8"].threshold == -1
        tap.after = lambda w: (
            setattr(sim, "trigger_source", "CH2")
            if w.startswith("TRIGger:A:LEVel:D8 ")
            else None
        )
        result = await configure(client, trigger={"source": "D8", "level_v": 1})
        assert result["trigger"]["level_v"]["accepted"] == "not read"


async def test_digital_dpo_refusal_and_status(bench):
    async with bench(model="DPO2024B") as (client, sim, tap, *_):
        tap.received.clear()
        for args in [
            {"digital": {}},
            {"digital": {"lines": {"D1": {"enabled": True}}}},
            {"digital": {"thresholds": {"D0-D7": "ttl"}}},
            {"trigger": {"source": "D8"}},
            {"trigger": {"type": "pattern", "pattern": {"D0": "low"}}},
        ]:
            assert "DPO2024B" in await refused(
                client, channels={"CH1": CHANNEL}, **args
            )
        assert not tap.received
        sim.trigger_type = "LOG"
        status = await read(client)
        assert "digital" not in status and status["trigger"]["type"] == "logic"
        assert not any(
            "LOGI" in w or "DIGital" in w or ":D0" in w for w in tap.received
        )


@pytest.mark.parametrize("tool", ["scope_capture", "scope_arm"])
@pytest.mark.parametrize("source", ["D0", "digital"])
async def test_dpo_refuses_to_record_digital_lines(bench, tool, source):
    async with bench(model="DPO2024B") as (client, _, tap, *_):
        tap.received.clear()
        result = await client.call_tool(tool, {"channels": ["CH4", source]})
        assert result.is_error and "DPO2024B has no" in srv.text(result)
        assert not tap.received


LOGIC = "TRIGger:A:LOGIc:"
LOGIC_START = ["TRIGger:A:TYPe LOGIC", LOGIC + "CLAss LOGIC", LOGIC + "FUNCtion AND"]
NO_CLOCK = LOGIC + "INPut:CLOCk:SOUrce NONE"


def logic_inputs(low):
    return [LOGIC + f"INPut:D{i} {'LOW' if i in low else 'X'}" for i in range(16)] + [
        LOGIC + f"INPut:CH{i} X" for i in range(1, 5)
    ]


async def test_logic_pattern_then_state(bench):
    async with bench() as (client, sim, tap, *_):
        sim.trigger_source = "D8"
        result = await configure(client, trigger=PATTERN)
        assert settings(tap.received) == [
            *LOGIC_START,
            NO_CLOCK,
            *logic_inputs({8, 11}),
            LOGIC + "PATtern:WHEn MORETHAN",
            LOGIC + "PATtern:DELTatime 2.000000E-04",
            NO_CLOCK,
        ]
        assert result.get("notes", []) == []
        assert result["trigger"] == {
            key: {"requested": val, "accepted": val}
            for key, val in {
                "type": "pattern",
                "pattern": "D8=low D11=low",
                "when": "longer_than 0.0002",
            }.items()
        }
        tap.received.clear()
        result = await configure(client, trigger=STATE)
        assert settings(tap.received) == [
            *LOGIC_START,
            NO_CLOCK,
            LOGIC + "PATtern:WHEn TRUE",
            *logic_inputs({11}),
            LOGIC + "INPut:CLOCk:EDGE FALL",
            LOGIC + "INPut:CLOCk:SOUrce D8",
        ]
        assert result.get("notes", []) == []
        assert result["trigger"] == {
            key: {"requested": val, "accepted": val}
            for key, val in {
                "type": "state",
                "pattern": "D11=low",
                "clock": "D8 falling",
            }.items()
        }


STATE_ON_D11 = {
    "type": "state",
    "pattern": {"D8": "low"},
    "clock": {"line": "D11", "edge": "falling"},
}


@pytest.mark.parametrize(
    "earlier,trigger",
    [
        pytest.param(STATE, PATTERN, id="state-pattern"),
        pytest.param(PATTERN, STATE, id="pattern-state"),
        pytest.param(STATE, STATE_ON_D11, id="D8-D11"),
        pytest.param(STATE_ON_D11, STATE, id="D11-D8"),
        pytest.param("panel", PATTERN, id="panel-pattern"),
        pytest.param("setup", PATTERN, id="setup-pattern"),
    ],
)
async def test_logic_trigger_replaces_one_with_another_clock(bench, earlier, trigger):
    async with bench() as (client, sim, *_):
        if earlier == "panel":  # the clock is set under an edge trigger
            sim.turn(LOGIC + "INPut:D8", "HIGH")
            sim.turn(LOGIC + "INPut:CLOCk:SOUrce", "D8")
        elif earlier == "setup":
            await configure(client, trigger=STATE)
            saved = (await read(client, "scope_setup_snapshot"))["setup"]["id"]
            await configure(client, trigger={"source": "CH1"})
            out = await client.call_tool("scope_setup_restore", {"setup_id": saved})
            assert not out.is_error, srv.text(out)
        else:
            await configure(client, trigger=earlier)
        result = await configure(client, trigger=trigger)
        assert all(v["accepted"] == v["requested"] for v in result["trigger"].values())


@pytest.mark.parametrize(
    "field,value,setting",
    [
        ("logic_class", "SETH", "class"),
        ("logic_function", "OR", "function"),
        ("CH2", "HIGH", "CH2"),
        ("logic_when", "LESST", "condition"),
        ("D8", "HIGH", "D8"),
        ("D15", "LOW", "D15"),
        ("D11", "HIGH", "D11"),
        ("logic_clock", "NON", "clock source"),
        ("logic_edge", "RIS", "clock edge"),
        ("trigger_type", "EDG", "type"),
    ],
)
async def test_logic_panel_change_refused_before_run(bench, field, value, setting):
    async with bench() as (client, sim, tap, *_):

        def panel(wire):
            if wire == LOGIC + "INPut:CLOCk:SOUrce D8":
                if field.startswith("D"):
                    sim.logic_inputs[field] = value
                elif field == "CH2":
                    sim.logic_channels[field] = value
                else:
                    setattr(sim, field, value)

        tap.after = panel
        text = await refused(client, trigger=STATE, run=True)
        assert f"{setting} setting: the scope reported {value}" in text
        assert not sim.running and "ACQuire:STATE RUN" not in tap.received


LOGIC_TIMES = {
    "longer_than": LOGIC + "PATtern:DELTatime?",
    "shorter_than": LOGIC + "PATtern:DELTatime?",
    "holdoff": "TRIGger:A:HOLDoff:TIMe?",
}


@pytest.mark.parametrize(
    "trigger,kind,seconds,reply,accepted",
    [
        pytest.param(PATTERN, "longer_than", 8.680556e-6, None, 8.681e-6, id="us"),
        pytest.param(PATTERN, "longer_than", 0.00123456, None, 0.0012346, id="ms"),
        pytest.param(PATTERN, "shorter_than", 1 / 3, None, 0.3333333, id="third"),
        pytest.param(
            PATTERN, "longer_than", 0.0002, b"200.1000E-6\n", 0.0002001, id="step"
        ),
        pytest.param(PATTERN, "longer_than", 25e-9, None, 25e-9, id="ns"),
        pytest.param(
            PATTERN, "shorter_than", 2.5e-9, b"3.0000E-9\n", 3e-9, id="ns-step"
        ),
        pytest.param(PATTERN, "shorter_than", 2e-9, None, 2e-9, id="shortest"),
        pytest.param(PATTERN, "shorter_than", 4, None, 4, id="longest"),
        pytest.param(
            PATTERN, "holdoff", 0.00123456, None, 0.0012346, id="pattern-holdoff"
        ),
        pytest.param(STATE, "holdoff", 0.00123456, None, 0.0012346, id="state-holdoff"),
        pytest.param(
            PATTERN, "holdoff", 0.0002, b"199.9000E-6\n", 0.0001999, id="holdoff-step"
        ),
        pytest.param(
            STATE, "holdoff", 25e-9, b"24.0000E-9\n", 24e-9, id="holdoff-ns-step"
        ),
    ],
)
async def test_rounded_logic_time_is_accepted_with_a_note(
    bench, trigger, kind, seconds, reply, accepted
):
    async with bench() as (client, sim, tap, *_):
        if reply:
            tap.rewrite = lambda w: (
                (lambda _: reply) if w == LOGIC_TIMES[kind] else None
            )
        if kind == "holdoff":
            setting, change = "holdoff_s", {"holdoff_s": seconds}
            pair = {"requested": seconds, "accepted": accepted}
        else:
            setting, change = "when", {"when": {kind + "_s": seconds}}
            pair = {
                "requested": f"{kind} {seconds}",
                "accepted": f"{kind} {accepted}",
            }
        out = await configure(client, trigger=trigger | change, run=True)
        assert sim.running
        assert out["trigger"][setting] == pair
        notes = [n for n in out["notes"] if "read back as" in n]
        assert len(notes) == (accepted != seconds)
        for note in notes:
            assert ("holdoff" in note) == (kind == "holdoff")
            assert str(accepted) in note and str(seconds) in note


@pytest.mark.parametrize(
    ("kind", "seconds", "reply", "read"),
    [
        ("longer_than", 0.0002, b"5.0000E-3\n", "0.005"),
        ("holdoff", 0.0002, b"5.0000E-3\n", "0.005"),
        # A whole step off. The scope's own rounding is always less.
        ("longer_than", 25e-9, b"26.0000E-9\n", "2.6e-08"),
        ("holdoff", 25e-9, b"29.0000E-9\n", "2.9e-08"),
    ],
)
async def test_wrong_logic_time_is_refused_before_run(
    bench, kind, seconds, reply, read
):
    async with bench() as (client, sim, tap, *_):
        tap.rewrite = lambda w: (lambda _: reply) if w == LOGIC_TIMES[kind] else None
        trigger = PATTERN | {"when": {"longer_than_s": seconds}, "holdoff_s": seconds}
        text = await refused(client, trigger=trigger, run=True)
        name = "holdoff_s" if kind == "holdoff" else "time limit"
        assert f"{name} setting: the scope reported {read}, not {seconds} s" in text
        assert not sim.running and "ACQuire:STATE RUN" not in tap.received
